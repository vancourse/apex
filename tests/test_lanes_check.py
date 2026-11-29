"""lanes.toml selection, the `rails check` runner, markers and the CI verifier's arithmetic."""

from __future__ import annotations

import io
import json
import os
import signal
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path

import pytest

from rails import check, lanes, receipts, store, verify


def test_glob_semantics():
    rx = lanes.glob_to_regex
    assert rx("apps/**").match("apps/purser/src/a.py")
    assert rx("apps/**/frontend/**").match("apps/purser/frontend/src/a.tsx")
    assert rx("apps/*/frontend/").match("apps/purser/frontend/src/a.tsx")
    assert not rx("apps/*/frontend/**").match("apps/purser/src/frontend.py")
    assert rx("**/*.md").match("README.md")
    assert rx("**/*.md").match("docs/x/y.md")
    assert not rx("*.md").match("docs/y.md")
    assert rx("./uv.lock").match("uv.lock")


CONFIG = """
[settings]
base = "origin/main"
all_lanes_on = ["lanes.toml"]
[[lane]]
name = "checks"
always = true
quick = true
command = ["true"]
[[lane]]
name = "backend"
paths = ["src/**", "*.py"]
paths_ignore = ["**/*.md"]
command = ["true"]
[[lane]]
name = "frontend"
paths = ["frontend/"]
command = ["true"]
"""


def test_select_reports_every_skip():
    cfg = lanes.loads(CONFIG)
    sel = lanes.select(cfg, ["src/app/x.py"])
    assert [l.name for l in sel.selected] == ["checks", "backend"]
    assert [(l.name, why) for l, why in sel.skipped] == [
        ("frontend", "no changed path matches its globs")
    ]
    assert [l.name for l in lanes.select(cfg, ["src/notes.md"]).selected] == ["checks"]
    assert [l.name for l in lanes.select(cfg, ["lanes.toml"]).selected] == [
        "checks",
        "backend",
        "frontend",
    ]
    assert [l.name for l in lanes.select(cfg, ["src/x.py"], quick=True).selected] == [
        "checks"
    ]


def test_command_must_be_argv():
    with pytest.raises(ValueError):
        lanes.loads('[[lane]]\nname = "x"\ncommand = "pytest -q"\n')


def _write_lanes(top: Path, py: str, fail_backend: bool = False) -> None:
    code = "import sys; sys.exit(3)" if fail_backend else "print('ok')"
    (top / "lanes.toml").write_text(
        f"""
[settings]
base = "origin/main"
[[lane]]
name = "checks"
always = true
quick = true
command = ["{py}", "-c", "print('lint ok')"]
[[lane]]
name = "backend"
paths = ["src/**"]
command = ["{py}", "-c", "{code}"]
""",
        encoding="utf-8",
    )


def test_check_green_writes_full_marker(repo, commit, py):
    _write_lanes(repo, py)
    sha = commit(repo, "src/a.py", "x = 1\n")
    out = io.StringIO()
    assert check.check(repo, out=out) == 0, out.getvalue()
    rid = store.find_repo(repo)
    assert receipts.has_marker(rid, sha, full=True)
    rows = receipts.read(rid, "lane", sha=sha)
    assert {r["lane"] for r in rows} == {"checks", "backend"}
    assert all(receipts.valid(r) for r in rows)


def test_planted_failing_lane_leaves_no_marker(repo, commit, py):
    _write_lanes(repo, py, fail_backend=True)
    sha = commit(repo, "src/a.py", "x = 1\n")
    out = io.StringIO()
    assert check.check(repo, out=out) == 1
    assert "FAIL  backend" in out.getvalue()
    rid = store.find_repo(repo)
    assert not receipts.has_marker(rid, sha, full=True)
    assert not receipts.has_marker(rid, sha, full=False)


def test_quick_marker_never_satisfies_full(repo, commit, py):
    _write_lanes(repo, py)
    sha = commit(repo, "src/a.py", "x = 1\n")
    assert check.check(repo, quick=True, out=io.StringIO()) == 0
    rid = store.find_repo(repo)
    assert receipts.has_marker(rid, sha, full=False)
    assert not receipts.has_marker(rid, sha, full=True)


def test_dirty_tree_refused(repo, commit, py):
    _write_lanes(repo, py)
    commit(repo, "src/a.py", "x = 1\n")
    (repo / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
    out = io.StringIO()
    assert check.check(repo, out=out) == 2
    assert "uncommitted" in out.getvalue()


def test_single_lane_run_writes_no_marker(repo, commit, py):
    _write_lanes(repo, py)
    sha = commit(repo, "src/a.py", "x = 1\n")
    assert check.check(repo, only=["backend"], out=io.StringIO()) == 0
    assert not receipts.has_marker(store.find_repo(repo), sha, full=True)


def test_tampered_marker_is_not_a_marker(repo, commit, py):
    _write_lanes(repo, py)
    sha = commit(repo, "src/a.py", "x = 1\n")
    check.check(repo, out=io.StringIO())
    rid = store.find_repo(repo)
    path = receipts.marker_path(rid, sha, quick=False)
    body = json.loads(path.read_text())
    body["lanes"] = ["checks", "backend", "everything"]
    path.write_text(json.dumps(body))
    assert not receipts.has_marker(rid, sha, full=True)


def test_receipt_seal_detects_rewording(repo):
    rid = store.find_repo(repo)
    row = receipts.write(rid, "lane", lane="x", exit=1)
    assert receipts.valid(row)
    row["exit"] = 0
    assert not receipts.valid(row)


def test_forged_receipt_flagged_only_without_a_witness(repo, monkeypatch):
    rid = store.find_repo(repo)
    monkeypatch.setenv("CLAUDECODE", "1")
    receipts.write(rid, "lane", lane="x", exit=0)
    assert len(receipts.forged(rid, since=0)) == 1
    store.append_jsonl(
        rid.dir / "firings.jsonl",
        {
            "ts": int(__import__("time").time()) + 1,
            "leaf": rid.leaf,
            "gate": "receipt_writer",
            "verdict": "rails-cmd",
        },
    )
    assert receipts.forged(rid, since=0) == []


def test_missing_prerequisite_fails_the_lane_with_its_reason(monkeypatch):
    lane = lanes.Lane(name="db", needs=["postgres"])
    monkeypatch.setenv("DATABASE_URL", "postgresql://u:p@127.0.0.1:1/x")
    assert "not a code failure" in check.missing_prerequisite(lane)


def _fake_postgres(reply: bytes) -> tuple[socket.socket, int]:
    """A listener that reads one startup packet and answers it with `reply`."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)

    def serve() -> None:
        try:
            conn, _ = server.accept()
        except OSError:
            return
        with conn:
            conn.recv(1024)
            if reply:
                conn.sendall(reply)

    threading.Thread(target=serve, daemon=True).start()
    return server, server.getsockname()[1]


def _error_response(sqlstate: str, message: str) -> bytes:
    body = b"SFATAL\0C" + sqlstate.encode() + b"\0M" + message.encode() + b"\0\0"
    return b"E" + struct.pack("!I", len(body) + 4) + body


def test_a_postgres_that_is_starting_up_is_a_missing_prerequisite(monkeypatch):
    """#2668: a restarting Postgres accepts the TCP connection and refuses every session
    (SQLSTATE 57P03, "the database system is starting up"). Every test then errors, so a
    probe run then is no answer, not a failure: it must not pass a TCP-only check."""
    server, port = _fake_postgres(_error_response("57P03", "the database system is starting up"))
    with server:
        monkeypatch.setenv("DATABASE_URL", f"postgresql://u:p@127.0.0.1:{port}/x")
        why = check.missing_prerequisite(lanes.Lane(name="db", needs=["postgres"]))
    assert why and "Postgres" in why and "not a code failure" in why


def test_an_error_without_a_sqlstate_is_no_answer(monkeypatch):
    """The postmaster's fork failure is a bare v2 message, no SQLSTATE: pg_isready reads it
    as no response, and so does this (coop, review of 5437359)."""
    server, port = _fake_postgres(b"Ecould not fork new process for connection: Resource busy\n\0")
    with server:
        monkeypatch.setenv("DATABASE_URL", f"postgresql://u:p@127.0.0.1:{port}/x")
        assert check.missing_prerequisite(lanes.Lane(name="db", needs=["postgres"]))


def test_a_postgres_with_no_free_connection_slot_is_a_missing_prerequisite(monkeypatch):
    """#2673 (3): "too many clients" (SQLSTATE 53300) is a server that refuses every new
    session; pg_isready calls it up, but a probe run then fails every test from load."""
    server, port = _fake_postgres(_error_response("53300", "sorry, too many clients already"))
    with server:
        monkeypatch.setenv("DATABASE_URL", f"postgresql://u:p@127.0.0.1:{port}/x")
        why = check.missing_prerequisite(lanes.Lane(name="db", needs=["postgres"]))
    assert why and "not a code failure" in why


def test_the_postgres_probe_reads_the_auth_request_before_it_closes(monkeypatch):
    """#2673 (5): a probe that closes on an unread authentication request resets the
    connection, and Postgres logs a reset for every probe. Read to its end, the close is
    a plain end of stream."""
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.bind(("127.0.0.1", 0))
    server.listen(1)
    seen: dict[str, object] = {}

    def serve() -> None:
        conn, _ = server.accept()
        with conn:
            conn.recv(1024)
            conn.sendall(b"R" + struct.pack("!II", 8, 3))  # asks for a password
            conn.settimeout(10)
            try:
                seen["after"] = conn.recv(1)
            except OSError as exc:
                seen["after"] = exc

    worker = threading.Thread(target=serve, daemon=True)
    worker.start()
    with server:
        monkeypatch.setenv("DATABASE_URL", f"postgresql://u:p@127.0.0.1:{server.getsockname()[1]}/x")
        assert check.missing_prerequisite(lanes.Lane(name="db", needs=["postgres"])) is None
        worker.join(15)
    assert seen.get("after") == b"", seen


def test_a_listener_that_closes_without_answering_is_not_postgres(monkeypatch):
    server, port = _fake_postgres(b"")
    with server:
        monkeypatch.setenv("DATABASE_URL", f"postgresql://u:p@127.0.0.1:{port}/x")
        assert check.missing_prerequisite(lanes.Lane(name="db", needs=["postgres"]))


@pytest.mark.parametrize(
    "reply",
    [
        b"R" + struct.pack("!II", 8, 3),  # asks for a password: it takes sessions
        _error_response("28P01", "password authentication failed"),
        _error_response("3D000", 'database "x" does not exist'),
    ],
    ids=["auth-request", "bad-password", "no-database"],
)
def test_a_postgres_that_answers_a_startup_packet_is_up(monkeypatch, reply):
    """As `pg_isready` reads it: any answer but "cannot connect now" means the server takes
    sessions. A wrong password or database is the lane's own failure to report."""
    server, port = _fake_postgres(reply)
    with server:
        monkeypatch.setenv("DATABASE_URL", f"postgresql://u:p@127.0.0.1:{port}/x")
        assert check.missing_prerequisite(lanes.Lane(name="db", needs=["postgres"])) is None


# --- a stopped lane stops everything it started --------------------------------


def _system32(exe: str) -> str:
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", exe)


def _alive(pid: int) -> bool:
    if os.name == "nt":
        listed = subprocess.run(
            [_system32("tasklist.exe"), "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            capture_output=True,
            text=True,
            errors="replace",
        ).stdout
        return f'"{pid}"' in listed
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:  # killed, but a zombie until its new parent reaps it
        stat = Path(f"/proc/{pid}/stat").read_text()
        return stat.rsplit(")", 1)[1].split()[0] != "Z"
    except OSError:
        return True


def _gone_within(pid: int, secs: float) -> bool:
    deadline = time.monotonic() + secs
    while _alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.2)
    return True


def _reap(pid: int) -> None:
    """A failing test must not leave its planted sleeper behind."""
    if not _alive(pid):
        return
    if os.name == "nt":
        subprocess.run([_system32("taskkill.exe"), "/F", "/PID", str(pid)], capture_output=True)
    else:
        os.kill(pid, signal.SIGKILL)


def _planted_tree(tmp_path: Path, py: str, timeout_s: float):
    """A lane whose child starts a grandchild that sleeps 60 s, the way `uv run` starts pytest.

    On POSIX the grandchild leads its own session (as Playwright starts a browser), so a
    process-group kill would miss it; Windows ignores the flag. The pid lands by rename,
    so a reader never sees an empty file. The child's own pid goes to `child.pid` beside it."""
    pid_file = tmp_path / "grandchild.pid"
    child = (
        "import os, subprocess, sys, time; "
        f"open({str(tmp_path / 'child.pid')!r}, 'w').write(str(os.getpid())); "
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "start_new_session=True); "
        f"open({str(pid_file)!r} + '.tmp', 'w').write(str(p.pid)); "
        f"os.replace({str(pid_file)!r} + '.tmp', {str(pid_file)!r}); "
        "time.sleep(60)"
    )
    lane = lanes.Lane(name="slow", command=[py, "-c", child], timeout_min=timeout_s / 60)
    return lane, pid_file


def test_a_timed_out_lane_stops_every_process_it_started(tmp_path, py):
    """The lane's child is a launcher (`uv run`). Killing only it left pytest and its workers
    running ~9 minutes past a 60-minute timeout, beside another session's suite (2026-10-09)."""
    assert _alive(os.getpid()), "the liveness probe cannot see a live process here"
    lane, pid_file = _planted_tree(tmp_path, py, timeout_s=6)
    log_path = tmp_path / "logs" / "slow.log"
    code, _ = check.run_lane(lane, tmp_path, log_path)
    assert pid_file.is_file(), "the planted child never started its grandchild"
    pid = int(pid_file.read_text())
    try:
        assert _gone_within(pid, 3), f"grandchild {pid} outlived the lane's timeout"
    finally:
        _reap(pid)
    log = log_path.read_text(encoding="utf-8")
    assert code == 124
    assert "RAILS: lane timed out after" in log
    assert ("taskkill /T /F exit" if os.name == "nt" else "of the lane's") in log, log


def test_a_tree_kill_that_fails_says_so_and_still_stops_the_lane(tmp_path, py, monkeypatch):
    """When taskkill or `ps` cannot do its part, the log says the tree may have survived."""
    if os.name == "nt":
        real_run = subprocess.run

        def taskkill_fails(argv, *args, **kwargs):
            if str(argv[0]).lower().endswith("taskkill.exe"):
                return subprocess.CompletedProcess(argv, 128, "ERROR: refused", "")
            return real_run(argv, *args, **kwargs)

        monkeypatch.setattr(check.subprocess, "run", taskkill_fails)
        expected = "taskkill /T /F exit 128: ERROR: refused"
    else:
        monkeypatch.setattr(check, "_descendants", lambda pid: None)
        expected = "could not read the process table (`ps`); stopped only the lane's own process"
    # A short sleep: with taskkill faked, a launcher's real python would outlive the lane.
    lane = lanes.Lane(
        name="slow", command=[py, "-c", "import time; time.sleep(10)"], timeout_min=2 / 60
    )
    log_path = tmp_path / "slow.log"
    assert check.run_lane(lane, tmp_path, log_path)[0] == 124
    log = log_path.read_text(encoding="utf-8")
    assert expected in log, log


@pytest.mark.skipif(os.name != "posix", reason="POSIX freezes the tree before the kill")
def test_a_lane_still_forking_at_the_timeout_leaves_nothing_behind(tmp_path, py):
    """A child started between the listing and the kill would be re-parented to init
    when its parent dies, and no parent-pid walk could find it again."""
    pids = tmp_path / "children"
    spawner = (
        "import subprocess, time\n"
        f"out = open({str(pids)!r}, 'a')\n"
        "while True:\n"
        "    out.write(f'{subprocess.Popen([\"sleep\", \"60\"]).pid}\\n'); out.flush()\n"
        "    time.sleep(0.005)\n"
    )
    lane = lanes.Lane(name="forks", command=[py, "-c", spawner], timeout_min=1.5 / 60)
    assert check.run_lane(lane, tmp_path, tmp_path / "forks.log")[0] == 124
    # Complete lines only: a pid cut short by the kill would name some other process.
    started = [int(line) for line in pids.read_text().split("\n")[:-1]]
    assert started, "the planted lane never started a child"
    try:
        deadline = time.monotonic() + 5  # SIGKILL lands asynchronously
        left = started
        while left and time.monotonic() < deadline:
            left = [pid for pid in left if _alive(pid)]
            time.sleep(0.2)
        assert not left, f"{len(left)} of {len(started)} children outlived the lane"
    finally:
        for pid in started:
            _reap(pid)


@pytest.mark.skipif(os.name != "posix", reason="POSIX freezes the tree before the kill")
def test_ctrl_c_during_the_freeze_leaves_nothing_stopped(tmp_path, py, monkeypatch):
    """A stopped process ignores everything but SIGKILL and SIGCONT; an interrupted
    freeze must not strand the lane frozen."""
    real = check._descendants
    walks: list[int] = []

    def interrupted_second_walk(pid):
        walks.append(pid)
        if len(walks) == 2:
            raise KeyboardInterrupt
        return real(pid)

    monkeypatch.setattr(check, "_descendants", interrupted_second_walk)
    lane, pid_file = _planted_tree(tmp_path, py, timeout_s=3)
    with pytest.raises(KeyboardInterrupt):
        check.run_lane(lane, tmp_path, tmp_path / "slow.log")
    assert len(walks) == 2 and pid_file.is_file()
    pid = int(pid_file.read_text())
    root = int((tmp_path / "child.pid").read_text())
    try:
        assert _gone_within(pid, 3), f"grandchild {pid} left frozen by an interrupted kill"
        assert _gone_within(root, 3), f"lane root {root} left frozen by an interrupted kill"
    finally:
        _reap(pid)
        _reap(root)


@pytest.mark.skipif(os.name != "posix", reason="process groups")
def test_a_lane_stays_in_rails_process_group(tmp_path, py):
    """Ctrl+C, a hangup and a kill aimed at the caller's group must still reach the lane
    itself; a lane in its own session is stopped only if rails lives to stop it."""
    out = tmp_path / "pgid"
    lane = lanes.Lane(
        name="pgid",
        command=[py, "-c", f"import os; open({str(out)!r}, 'w').write(str(os.getpgid(0)))"],
        timeout_min=1,
    )
    assert check.run_lane(lane, tmp_path, tmp_path / "pgid.log")[0] == 0
    assert int(out.read_text()) == os.getpgid(0)


# --- verifier arithmetic (CI side) --------------------------------------------


def _st(state, tree="abcdef123456789"):
    return {"state": state, "description": f"tree={tree[:12]} 10s rails-1.0.0 local"}


#: CONFIG with no lane marked quick: no pre-merge set, so every selected lane gates (before 1.10).
CONFIG_NO_QUICK = CONFIG.replace("quick = true\n", "")

#: A pre-merge set (1.10.0): checks and frontend are quick; the suite runs after merge on the
#: trunk; the walk is neither.
PREMERGE = """
[settings]
base = "origin/main"
all_lanes_on = ["lanes.toml"]
[[lane]]
name = "checks"
always = true
quick = true
command = ["true"]
[[lane]]
name = "suite"
paths = ["**"]
command = ["true"]
trunk_command = ["true"]
[[lane]]
name = "frontend"
paths = ["frontend/"]
quick = true
command = ["true"]
[[lane]]
name = "walk"
paths = ["frontend/e2e/"]
command = ["true"]
trunk_command = ["true"]
"""


def test_verifier_requires_only_the_premerge_lanes_the_diff_selects():
    """The diff selects all four; the gate asks for the two pre-merge ones (operator 2026-11-08)."""
    cfg = lanes.loads(PREMERGE)
    changed = ["src/x.py", "frontend/a.ts", "frontend/e2e/b.spec.ts"]
    assert [l.name for l in lanes.select(cfg, changed).selected] == ["checks", "suite", "frontend", "walk"]
    needed = verify.required(cfg, changed)
    assert [l.name for l in needed] == ["checks", "frontend"]
    tree = "abcdef1234567890"
    quick_only = {"rails/checks": _st("success", tree), "rails/frontend": _st("success", tree)}
    assert verify.evaluate(cfg, needed, quick_only, tree) == ([], ["rails/checks", "rails/frontend"])
    assert [l.name for l in verify.required(cfg, ["src/x.py"])] == ["checks"]  # frontend not selected


def test_an_edit_to_the_lanes_file_requires_only_the_premerge_set():
    """`all_lanes_on` selects every lane; the gate still asks only the pre-merge ones."""
    cfg = lanes.loads(PREMERGE)
    assert [l.name for l in verify.required(cfg, ["lanes.toml"])] == ["checks", "frontend"]
    assert [l.name for l in verify.required(cfg, None)] == ["checks", "frontend"]  # 3,000+ files


def test_pr_needs_full_reads_the_committed_base_copy(repo, git, commit):
    """The marker a PR needs comes from the lanes file the gate reads, never the working tree."""
    assert check.pr_needs_full(repo) is True  # no lanes file anywhere
    commit(repo, "lanes.toml", PREMERGE)
    assert check.pr_needs_full(repo) is False  # the base has none: an adoption PR's own copy
    (repo / "lanes.toml").write_text(CONFIG_NO_QUICK, encoding="utf-8", newline="\n")
    assert check.pr_needs_full(repo) is False  # an uncommitted edit changes nothing
    commit(repo, "lanes.toml", CONFIG_NO_QUICK)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")  # the base marks no lane quick
    commit(repo, "lanes.toml", PREMERGE)
    assert check.pr_needs_full(repo) is True  # a PR cannot name its own pre-merge set
    assert check.pr_needs_full(repo, "HEAD~1") is True
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    assert check.pr_needs_full(repo) is True  # the base already contains HEAD: not this PR's base
    commit(repo, "src/b.py", "y = 2\n")
    assert check.pr_needs_full(repo) is False
    commit(repo, "lanes.toml", "[[lane]\nname = ")
    assert check.pr_needs_full(repo) is True  # does not parse: fail closed
    commit(repo, "lanes.toml", PREMERGE.replace('base = "origin/main"', 'base = "origin/nowhere"'))
    assert check.pr_needs_full(repo) is True  # the base does not resolve: fail closed
    commit(repo, "lanes.toml", PREMERGE.replace('base = "origin/main"', 'base = "HEAD"'))
    assert check.pr_needs_full(repo) is True  # not a remote-tracking ref: a PR may not be its own base


def _premerge_repo(repo, git, commit, py, monkeypatch, *, suite_exit=9):
    """A repo whose base (origin/main) names a pre-merge set - checks quick, suite not - and a
    commit on top that selects both, checked in full and quick, with post's gh call captured."""
    text = f"""
[settings]
base = "origin/main"
[[lane]]
name = "checks"
always = true
quick = true
command = ["{py}", "-c", "print('ok')"]
[[lane]]
name = "suite"
always = true
command = ["{py}", "-c", "import sys; sys.exit({suite_exit})"]
"""
    commit(repo, "lanes.toml", text)
    git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    sha = commit(repo, "src/a.py", "x = 1\n")
    check.check(repo, out=io.StringIO())  # suite runs and its receipt says what it said
    assert check.check(repo, quick=True, out=io.StringIO()) == 0
    posted = []
    monkeypatch.setattr(check, "origin_slug", lambda top: "acme/app")
    monkeypatch.setattr(
        check, "gh_api", lambda top, path, method="GET", payload=None: posted.append(payload)
    )
    return text, sha, posted


def _problems(rid, repo, sha):
    return check.gate_problems(rid, repo, sha)


def test_a_dirty_green_run_does_not_hide_the_clean_red_before_it(repo, git, commit, py, monkeypatch):
    """latest_by used to keep the dirty row and then drop it, so the clean red went unseen."""
    text, sha, posted = _premerge_repo(repo, git, commit, py, monkeypatch)
    rid = store.find_repo(repo)
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    receipts.write(rid, "lane", lane="suite", sha=sha, tree=tree, exit=0, secs=1, dirty=True)
    assert _problems(rid, repo, sha) == ["suite: failed"]
    assert check.post(repo, out=io.StringIO(), rerun=False) == 0
    assert [p["state"] for p in posted if p["context"] == "rails/suite"] == ["failure"]


def test_a_pr_that_drops_a_base_quick_lane_is_told_before_the_gate_is(repo, git, commit, py, monkeypatch):
    """The quick marker proves the PR's own quick set; the gate asks the base's (review of 1.10.0)."""
    text, _, _ = _premerge_repo(repo, git, commit, py, monkeypatch, suite_exit=0)
    sha = commit(repo, "lanes.toml", text.replace("quick = true\n", ""))
    rid = store.find_repo(repo)
    receipts.write_marker(rid, sha, git(repo, "rev-parse", "HEAD^{tree}"), [], quick=True)
    assert not check.pr_needs_full(repo)  # the base names a pre-merge set
    assert _problems(rid, repo, sha) == ["checks: required before merge and not run on this commit"]


def _gate_on(text, posted, tree, changed):
    """What the verifier says about what `rails post` actually sent."""
    cfg = lanes.loads(text)
    statuses = {p["context"]: {"state": p["state"], "description": p["description"]} for p in posted}
    needed = verify.required(cfg, changed)
    return verify.evaluate(cfg, needed, statuses, tree, lanes.select(cfg, changed).selected)


def test_what_post_sends_for_a_red_suite_fails_the_gate_and_holds_ship(repo, git, commit, py, monkeypatch):
    """One rule on both sides: ship refuses what the gate would fail (review of 1.10.0)."""
    text, sha, posted = _premerge_repo(repo, git, commit, py, monkeypatch)
    rid = store.find_repo(repo)
    assert receipts.has_marker(rid, sha, full=False) and not check.pr_needs_full(repo)
    assert check.post(repo, out=io.StringIO(), rerun=False) == 0
    problems, ok = _gate_on(text, posted, git(repo, "rev-parse", "HEAD^{tree}"), ["src/a.py"])
    assert ok == ["rails/checks"] and [p.split(":")[0] for p in problems] == ["rails/suite"]
    assert _problems(rid, repo, sha) == ["suite: failed"]
    # a lane that could not run here: post sends a failure, so ship counts it too
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    receipts.write(rid, "lane", lane="suite", sha=sha, tree=tree, exit=125, secs=0, dirty=False)
    posted.clear()
    assert check.post(repo, out=io.StringIO(), rerun=False) == 0
    assert _gate_on(text, posted, tree, ["src/a.py"])[0] and _problems(rid, repo, sha) == ["suite: could not run"]


def test_a_pr_cannot_hide_a_red_suite_by_marking_it_advisory(repo, git, commit, py, monkeypatch):
    """Advisory is read from the copy the gate reads, not the PR's own (review of 1.10.0)."""
    text, _, posted = _premerge_repo(repo, git, commit, py, monkeypatch)
    edited = text.replace('name = "suite"\n', 'name = "suite"\nadvisory_until = "2999-01-01"\n')
    sha = commit(repo, "lanes.toml", edited)
    check.check(repo, out=io.StringIO())
    assert check.check(repo, quick=True, out=io.StringIO()) == 0
    rid = store.find_repo(repo)
    assert _problems(rid, repo, sha) == ["suite: failed"]
    assert check.post(repo, out=io.StringIO(), rerun=False) == 0
    assert "rails/suite" in [p["context"] for p in posted]  # not withheld
    problems, _ = _gate_on(text, posted, git(repo, "rev-parse", "HEAD^{tree}"), ["src/a.py", "lanes.toml"])
    assert [p.split(":")[0] for p in problems] == ["rails/suite"]


def test_a_file_whose_quick_lanes_are_all_advisory_gates_every_selected_lane():
    """An advisory lane gates nothing, so it cannot switch a file to the pre-merge rule."""
    import datetime as dt

    cfg = lanes.loads(
        '[[lane]]\nname = "checks"\nalways = true\nquick = true\nadvisory_until = "2999-01-01"\ncommand = ["true"]\n'
        '[[lane]]\nname = "suite"\nalways = true\ncommand = ["true"]\n'
    )
    assert not cfg.premerge()
    assert [l.name for l in verify.required(cfg, ["src/x.py"])] == ["suite"]
    after = dt.date(2999, 1, 2)
    assert cfg.premerge(after) and [l.name for l in verify.required(cfg, ["src/x.py"], today=after)] == ["checks"]


def test_quick_must_be_a_bool():
    with pytest.raises(ValueError, match="quick must be true or false"):
        lanes.loads('[[lane]]\nname = "x"\nquick = "false"\ncommand = ["true"]\n')


def test_a_red_status_on_a_lane_the_gate_does_not_require_still_fails_it():
    """A PR does not wait on the suite; it does not merge over one that ran red here either."""
    cfg = lanes.loads(PREMERGE)
    changed = ["src/x.py"]
    needed = verify.required(cfg, changed)
    selected = lanes.select(cfg, changed).selected
    tree = "abcdef1234567890"
    statuses = {"rails/checks": _st("success", tree), "rails/suite": _st("failure", tree)}
    problems, ok = verify.evaluate(cfg, needed, statuses, tree, selected)
    assert ok == ["rails/checks"] and len(problems) == 1 and problems[0].startswith("rails/suite: failure")
    stale = {**statuses, "rails/suite": _st("failure", "999999999999")}
    assert verify.evaluate(cfg, needed, stale, tree, selected) == ([], ["rails/checks"])  # another tree
    green = {**statuses, "rails/suite": _st("success", tree)}
    assert verify.evaluate(cfg, needed, green, tree, selected) == ([], ["rails/checks"])


def test_verifier_requires_every_selected_lane():
    """With no lane marked quick, every selected lane gates, as before 1.10."""
    cfg = lanes.loads(CONFIG_NO_QUICK)
    needed = verify.required(cfg, ["src/x.py"])
    tree = "abcdef1234567890"
    ok = {"rails/checks": _st("success", tree), "rails/backend": _st("success", tree)}
    assert verify.evaluate(cfg, needed, ok, tree) == (
        [],
        ["rails/checks", "rails/backend"],
    )
    missing = {"rails/checks": _st("success", tree)}
    problems, _ = verify.evaluate(cfg, needed, missing, tree)
    assert problems == ["rails/backend: missing"]
    failed = {**ok, "rails/backend": _st("failure", tree)}
    assert verify.evaluate(cfg, needed, failed, tree)[0][0].startswith(
        "rails/backend: failure"
    )
    other_tree = {**ok, "rails/backend": _st("success", "999999999999")}
    assert "another tree" in verify.evaluate(cfg, needed, other_tree, tree)[0][0]


def test_verifier_treats_unlistable_diff_as_every_lane():
    cfg = lanes.loads(CONFIG_NO_QUICK)
    assert [l.name for l in verify.required(cfg, None)] == [
        "checks",
        "backend",
        "frontend",
    ]


def test_advisory_lane_reports_but_does_not_gate_until_its_date(repo, commit, py):
    import datetime as dt

    (repo / "lanes.toml").write_text(
        f"""
[settings]
base = "origin/main"
[[lane]]
name = "checks"
always = true
command = ["{py}", "-c", "print('ok')"]
[[lane]]
name = "image"
always = true
advisory_until = "2999-01-01"
command = ["{py}", "-c", "import sys; sys.exit(9)"]
""",
        encoding="utf-8",
    )
    sha = commit(repo, "src/a.py", "x = 1\n")
    out = io.StringIO()
    assert check.check(repo, out=out) == 0, out.getvalue()
    assert "ADVISORY image" in out.getvalue()
    assert receipts.has_marker(store.find_repo(repo), sha, full=True)
    cfg = lanes.load(repo / "lanes.toml")
    assert [l.name for l in verify.required(cfg, ["src/a.py"])] == ["checks"]
    after = dt.date(2999, 1, 2)
    assert [l.name for l in verify.required(cfg, ["src/a.py"], today=after)] == ["checks", "image"]


def test_an_advisory_lane_without_a_parseable_date_gates():
    lane = lanes.Lane(name="x", advisory_until="soon")
    assert lane.advisory() is False


def test_post_skips_an_advisory_lane_that_is_not_green(repo, commit, py, monkeypatch):
    (repo / "lanes.toml").write_text(
        f"""
[settings]
base = "origin/main"
[[lane]]
name = "checks"
always = true
command = ["{py}", "-c", "print('ok')"]
[[lane]]
name = "image"
always = true
advisory_until = "2999-01-01"
command = ["{py}", "-c", "import sys; sys.exit(9)"]
""",
        encoding="utf-8",
    )
    commit(repo, "src/a.py", "x = 1\n")
    check.check(repo, out=io.StringIO())
    posted = []
    monkeypatch.setattr(check, "origin_slug", lambda top: "acme/app")
    monkeypatch.setattr(check, "gh_api", lambda top, path, method="GET", payload=None: posted.append(payload["context"]))
    out = io.StringIO()
    assert check.post(repo, out=out, rerun=False) == 0
    assert posted == ["rails/checks"]
    assert "advisory and not green; not posted" in out.getvalue()
