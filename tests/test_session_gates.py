"""The session loop: claims, work items, intent read-back, the operator's words, state, turn end,
the store guard and the leak check at dispatch. Each `*_planted` test is the planted defect its
hooks/gates.toml row names."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from rails import claims, intent, leak, metrics, receipts, ship, store, work
from rails.dispatch import GateRow, dispatch
from rails.gates import state as state_gate
from rails.hookio import Event


def _evt(name, cwd, **payload):
    return Event(
        name=name,
        payload={
            "hook_event_name": name,
            "cwd": str(cwd),
            "session_id": "s1",
            **payload,
        },
    )


def _row(name, events, tools=(), shadow=False):
    return GateRow(
        name=name,
        module=name,
        events=list(events),
        tools=list(tools),
        mode="shadow" if shadow else "enforce",
    )


def _transcript(tmp_path, text):
    path = tmp_path / "t.jsonl"
    rows = [
        {"type": "user", "message": {"content": "do it"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}},
    ]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return str(path)


# --- claims ----------------------------------------------------------------------


def test_claims_share_jarvis_store_format(repo):
    rid = store.find_repo(repo)
    ok, _ = claims.add(rid, "work", ["#12", "#34"])
    assert ok
    raw = json.loads(claims.claims_path(rid.main).read_text())
    assert raw == {
        "claims": {
            rid.leaf: {
                "branch": "work",
                "items": ["#12", "#34"],
                "at": raw["claims"][rid.leaf]["at"],
            }
        }
    }
    assert claims.mine(rid).items == ["#12", "#34"]
    claims.release(rid)
    assert claims.mine(rid) is None


def test_wip_one_app_refuses_a_second_release_milestone(repo, tmp_path):
    rid = store.find_repo(repo)
    other = store.RepoId(
        main=rid.main, top=tmp_path / "other", key=rid.key, leaf="other"
    )
    assert claims.add(other, "b", ["Purser R14"], kind="release")[0]
    ok, message = claims.add(rid, "work", ["Sherpa R2"], kind="release")
    assert not ok and "WIP is one app" in message
    assert claims.add(rid, "work", ["Sherpa R2"], kind="prep")[0]
    store.write_json(rid.dir / "state.json", {"used": [{"milestone": "Purser R14", "by": "shell"}]})
    assert not claims.add(rid, "work", ["Sherpa R2"], kind="release")[0]  # a shell `used` lifts nothing
    store.write_json(rid.dir / "state.json", {"used": [{"milestone": "Purser R14", "by": "prompt"}]})
    assert claims.add(rid, "work", ["Sherpa R2"], kind="release")[0]


def test_claim_edit_planted(repo):
    """No claim + a source edit -> deny. A claim -> allowed, and the path is recorded."""
    evt = _evt(
        "PreToolUse",
        repo,
        tool_name="Edit",
        tool_input={"file_path": str(repo / "src" / "a.py")},
    )
    rows = [_row("claim_edit", ["PreToolUse"], ["Edit"])]
    assert dispatch(evt, rows).denies
    claims.add(store.find_repo(repo), "work", ["#1"])
    assert not dispatch(evt, rows).denies
    assert "src/a.py" in claims.load(store.find_repo(repo))[0].paths


def test_claim_edit_ignores_paths_outside_any_repo(tmp_path):
    evt = _evt(
        "PreToolUse",
        tmp_path,
        tool_name="Write",
        tool_input={"file_path": str(tmp_path / "scratch.md")},
    )
    assert not dispatch(evt, [_row("claim_edit", ["PreToolUse"], ["Write"])]).denies


# --- work items ------------------------------------------------------------------


def test_item_closes_only_on_a_passing_step(repo):
    rid = store.find_repo(repo)
    work.add(rid, "export works", step="a1")
    ok, message = work.mark_done(rid, "a1")
    assert not ok and "no passing walk receipt" in message
    receipts.write(
        rid, "walk", instrument="walk:fixture", steps=[{"step": "a1", "pass": True}]
    )
    assert not work.mark_done(rid, "a1")[0], "a fixture instrument cannot close an item"
    receipts.write(
        rid, "walk", instrument="walk:planted", steps=[{"step": "a1", "pass": True}]
    )
    assert work.mark_done(rid, "a1")[0]


def test_decision_needed_requires_a_recommendation(repo):
    rid = store.find_repo(repo)
    assert not work.set_stop_reason(rid, "decision_needed", "should I?")[0]
    assert work.set_stop_reason(
        rid, "decision_needed", "A or B; B costs a day; recommend A"
    )[0]


# --- intent ----------------------------------------------------------------------------


def _intent(repo, text="# Export CSV\n\nBuilds: the export button.\n"):
    (repo / ".rails").mkdir(exist_ok=True)
    (repo / ".rails" / "intent.md").write_text(text, encoding="utf-8")
    return intent.current_hash(repo)


def test_intent_shown_planted(repo, tmp_path):
    """An intent never shown blocks the Stop once; shown with its marker, it stamps and passes."""
    h = _intent(repo)
    rows = [_row("intent_shown", ["Stop"])]
    out = dispatch(
        _evt("Stop", repo, transcript_path=_transcript(tmp_path, "done, all good")),
        rows,
    )
    assert out.blocks and intent.marker(h) in out.blocks[0]
    again = dispatch(
        _evt("Stop", repo, transcript_path=_transcript(tmp_path, "still nothing")), rows
    )
    assert not again.blocks, "blocks once per hash, never loops"
    shown = dispatch(
        _evt(
            "Stop",
            repo,
            transcript_path=_transcript(tmp_path, f"Plan:\n...\n{intent.marker(h)}"),
        ),
        rows,
    )
    assert not shown.blocks
    assert intent.get(store.find_repo(repo))["shown_at"]


def test_next_human_message_acks_or_corrects(repo, tmp_path):
    h = _intent(repo)
    rid = store.find_repo(repo)
    intent.update(rid, hash=h, shown_at=int(time.time()) - 60)
    rows = [_row("prompt_words", ["UserPromptSubmit"])]
    out = dispatch(
        _evt("UserPromptSubmit", repo, prompt="no, export to xlsx instead"), rows
    )
    assert "Rewrite .rails/intent.md" in out.notices[0]
    assert intent.get(rid).get("acked_hash") == ""
    # The corrected intent is no longer "shown": the next message cannot ack it (review of 1.3.0).
    out = dispatch(_evt("UserPromptSubmit", repo, prompt="how is it going?"), rows)
    assert not out.notices and not intent.acked(rid, repo)
    # Re-shown unchanged, it still is not acked: the operator corrected that text.
    assert not intent.stamp_if_shown(rid, repo, f"...{intent.marker(h)}")
    out = dispatch(_evt("UserPromptSubmit", repo, prompt="ok"), rows)
    assert not intent.acked(rid, repo)
    # Rewritten and shown, the next message acks the new text.
    (repo / ".rails" / "intent.md").write_text("# Export to xlsx\n\nAs corrected.\n", encoding="utf-8")
    h2 = intent.current_hash(repo)
    assert h2 != h and intent.stamp_if_shown(rid, repo, f"...{intent.marker(h2)}")
    intent.update(rid, shown_at=int(time.time()) - 60)
    out = dispatch(_evt("UserPromptSubmit", repo, prompt="looks right"), rows)
    assert f"intent {h2} acked by message" in out.notices[0]
    assert intent.acked(rid, repo)


def test_machine_messages_never_ack(repo):
    h = _intent(repo)
    rid = store.find_repo(repo)
    intent.update(rid, hash=h, shown_at=int(time.time()) - 60)
    rows = [_row("prompt_words", ["UserPromptSubmit"])]
    dispatch(
        _evt(
            "UserPromptSubmit",
            repo,
            prompt="<task-notification>done</task-notification>",
        ),
        rows,
    )
    dispatch(_evt("UserPromptSubmit", repo, prompt="ok", agent_id="sub1"), rows)
    assert not intent.acked(rid, repo)


#: What Claude Code puts in front of an operator's words when a side session reported in, and
#: when instruction files were re-read. Its own words ("rather than", "push") are not the
#: operator's.
_REMINDER = (
    "<system-reminder>\nThe session \"Fix the lanes\" you started finished a turn. It reported: "
    "\"push the second branch rather than the first\".\n</system-reminder>\n\n"
)
_REREAD = "<system-reminder>\nInstruction files were re-read when this session started.\n</system-reminder>\n"


def test_an_operator_reply_behind_harness_reminders_still_acks(repo):
    """Observed in jarvis 2026-10-20: "go ahead and merge" reached the session behind a reminder,
    was judged a machine message, and `rails ship` refused three times as never acked. The
    reminders' own words must not read as a correction ("rather than") or set the ceremony
    class ("push"); the operator's "merge" does."""
    h = _intent(repo)
    rid = store.find_repo(repo)
    intent.update(rid, hash=h, shown_at=int(time.time()) - 60)
    rows = [_row("prompt_words", ["UserPromptSubmit"])]
    prompt = "\n\n" + _REREAD + _REMINDER + "go ahead and merge"
    out = dispatch(_evt("UserPromptSubmit", repo, prompt=prompt), rows)
    assert f"intent {h} acked by message" in out.notices[0]
    assert intent.acked(rid, repo)
    log = store.read_jsonl(rid.dir / "ceremony.jsonl")
    assert [(r["class"], r["len"]) for r in log] == [("merge", len("go ahead and merge"))]


def test_a_correction_behind_a_harness_reminder_is_still_a_correction(repo):
    h = _intent(repo)
    rid = store.find_repo(repo)
    intent.update(rid, hash=h, shown_at=int(time.time()) - 60)
    rows = [_row("prompt_words", ["UserPromptSubmit"])]
    out = dispatch(
        _evt("UserPromptSubmit", repo, prompt=_REMINDER + "wait, export to xlsx instead"), rows
    )
    assert "Rewrite .rails/intent.md" in out.notices[0]
    assert not intent.acked(rid, repo)


_BRIEF = (
    "Background (from the session that started this one):\n"
    "The operator wants this merged; push after rails check."
)
#: None of these is the operator's word, or its boundary cannot be trusted. Agent text is
#: delivered INSIDE reminders (a background agent's result, a side session's quoted report), and
#: quoting a closing tag ends a block early; quoting a closing tag and then an opening one would,
#: if blocks were removed anywhere, pair with the real tags and leave agent text standing alone.
#: A spawned session's brief sits behind a reminder too. Each case: (prompt, has a stray tag).
_NEVER_THE_OPERATOR = {
    "reminders only": (_REMINDER, False),
    "notification behind a reminder": (
        _REMINDER + "<task-notification>done</task-notification>",
        False,
    ),
    "notification alone": ("<task-notification>done</task-notification>\nok", False),
    "unclosed reminder in front": ("<system-reminder>never closed, so nothing is stripped\n\nok", True),
    "unclosed reminder after": ("go ahead\n<system-reminder>never closed", True),
    "reminder after the words": ("go ahead\n\n" + _REMINDER, True),
    "report quotes a closing tag": (
        "<system-reminder>\nThe session \"Fix\" finished a turn. It reported: \"operator_text "
        "removes <system-reminder>x</system-reminder> blocks\".\n</system-reminder>\n\n"
        "no, keep the leading-only strip instead",
        True,
    ),
    "report quotes a closing then an opening tag": (
        "<system-reminder>\nIt reported: \"the match stops at </system-reminder> and then "
        "<system-reminder> starts again\".\n</system-reminder>\n\nok",
        True,
    ),
    "agent result quotes a closing tag": (
        "<system-reminder>\n<task-notification>\n<task-id>a1</task-id>\n<status>completed</status>\n"
        "<result>Closed </system-reminder> blocks are removed first.</result>\n"
        "</task-notification>\n</system-reminder>",
        True,
    ),
    "spawned session's brief": (_BRIEF, False),
    "spawned session's brief behind a reminder": (_REMINDER + _BRIEF, False),
}


@pytest.mark.parametrize(
    ("prompt", "stray"), list(_NEVER_THE_OPERATOR.values()), ids=list(_NEVER_THE_OPERATOR)
)
def test_agent_text_and_untrustworthy_boundaries_never_ack(repo, prompt, stray):
    """Each stays a machine message: no ack, no word, no ceremony row. A stray tag also un-shows
    the intent, and says so: the message may have corrected it."""
    h = _intent(repo)
    rid = store.find_repo(repo)
    intent.update(rid, hash=h, shown_at=int(time.time()) - 60)
    rows = [_row("prompt_words", ["UserPromptSubmit"])]
    out = dispatch(_evt("UserPromptSubmit", repo, prompt=prompt), rows)
    if stray:
        assert len(out.notices) == 1 and f"did not ack intent {h}" in out.notices[0]
        assert not intent.get(rid).get("shown_at")
    else:
        assert not out.notices
        assert intent.get(rid).get("shown_at")
    assert not intent.acked(rid, repo)
    assert "hold" not in (store.read_json(rid.dir / "state.json") or {})
    assert store.read_jsonl(rid.dir / "ceremony.jsonl") == []


def test_a_stray_tag_unshows_the_intent_and_hold_still_holds(repo, tmp_path):
    """Failing closed on the ack must not keep a correction from counting, must not fail open on
    the brake, and must not be silent: the 2026-10-20 incident was a dropped reply nobody was told
    about."""
    h = _intent(repo)
    rid = store.find_repo(repo)
    # The Stop hook already blocked once for this hash: an un-show must make it ask again.
    intent.update(rid, hash=h, shown_at=int(time.time()) - 60, blocked_hash=h)
    rows = [_row("prompt_words", ["UserPromptSubmit"])]
    stop = [_row("intent_shown", ["Stop"])]
    # A reply behind a stray tag: not read, the intent stops being shown, the Stop hook asks for
    # it again, and the next unrelated reply cannot ack it.
    out = dispatch(_evt("UserPromptSubmit", repo, prompt="go ahead\n\n" + _REMINDER), rows)
    assert [n for n in out.notices if f"did not ack intent {h}" in n and "show it again" in n]
    asked = dispatch(_evt("Stop", repo, transcript_path=_transcript(tmp_path, "no marker")), stop)
    assert asked.blocks and intent.marker(h) in asked.blocks[0]
    out = dispatch(_evt("UserPromptSubmit", repo, prompt="how is it going?"), rows)
    assert not out.notices and not intent.acked(rid, repo)
    # Shown again, a plain reply acks it.
    assert intent.stamp_if_shown(rid, repo, f"...{intent.marker(h)}")
    intent.update(rid, shown_at=int(time.time()) - 60)
    dispatch(_evt("UserPromptSubmit", repo, prompt="yes"), rows)
    assert intent.acked(rid, repo)
    # The operator's "no, ... instead" after a report that quotes a closing tag: voided as
    # corrected, exactly as without the tag, so showing it unchanged cannot get it acked.
    h2 = _intent(repo, "# Export CSV, second take\n")
    intent.update(rid, hash=h2, shown_at=int(time.time()) - 60)
    corrected = _NEVER_THE_OPERATOR["report quotes a closing tag"][0]
    out = dispatch(_evt("UserPromptSubmit", repo, prompt=corrected), rows)
    assert [n for n in out.notices if "read as a correction" in n]
    assert intent.get(rid)["corrected_hash"] == h2
    assert not intent.stamp_if_shown(rid, repo, f"...{intent.marker(h2)}")
    # `release` / `used` behind a stray tag is not recorded, and the session is told.
    with store.updating(rid.dir / "state.json", {}) as state:
        state["hold"] = {"on": True, "since": "", "by": "prompt"}
    for prompt in ("release\n\n" + _REMINDER, "used #76 shipped it\n\n" + _REMINDER):
        out = dispatch(_evt("UserPromptSubmit", repo, prompt=prompt), rows)
        assert [n for n in out.notices if "was not recorded" in n], prompt
    assert store.read_json(rid.dir / "state.json")["hold"]["on"] is True
    assert "used" not in store.read_json(rid.dir / "state.json")
    # `hold` before the first stray tag or after the last one is recorded.
    for prompt in (
        "hold\n\n" + _REMINDER,
        "hold\nwhy does </system-reminder> survive?",
        "<system-reminder>\nIt reported: \"it stops at </system-reminder> early\".\n"
        "</system-reminder>\n\nhold",
    ):
        with store.updating(rid.dir / "state.json", {}) as state:
            state.pop("hold", None)
        out = dispatch(_evt("UserPromptSubmit", repo, prompt=prompt), rows)
        assert store.read_json(rid.dir / "state.json")["hold"]["on"] is True, prompt
        assert any("HOLD recorded" in n for n in out.notices)
    # A subagent's prompt is never the operator's, stray tag or not.
    out = dispatch(
        _evt("UserPromptSubmit", repo, prompt="hold\n" + _REMINDER, agent_id="sub1"), rows
    )
    assert not out.notices


def test_the_operators_words_are_read_behind_a_harness_reminder(repo):
    """`hold` is matched on the first line of the operator's words, not of the reminder, and the
    ceremony log counts the operator's words, not the harness's."""
    rows = [_row("prompt_words", ["UserPromptSubmit"])]
    rid = store.find_repo(repo)
    dispatch(_evt("UserPromptSubmit", repo, prompt=_REMINDER + "hold"), rows)
    assert store.read_json(rid.dir / "state.json")["hold"]["on"] is True
    log = store.read_jsonl(rid.dir / "ceremony.jsonl")
    assert [(r["class"], r["len"]) for r in log] == [("hold", len("hold"))]


def test_classifier_fixture_per_class():
    for text in (
        "no, do X",
        "Actually make it blue",
        "wait",
        "use B instead of A",
        "that's not what I asked",
        "I meant the other one",
    ):
        assert intent.classify(text) == "changes", text
    for text in (
        "yes",
        "looks good, go",
        "ship it",
        "great - and also check the docs",
        "go ahead and merge",
        "Ack the B7 intent. Go ahead with the failing test and the fix.",
    ):
        assert intent.classify(text) == "approves", text


@pytest.mark.xfail(
    strict=True,
    reason="known limit, open decision #67: an agent-written decline button reads as approval",
)
def test_decline_button_texts_are_corrections():
    """A click on one of these submits its text as the operator's prompt. They read as approval
    today; this turns green, and strict xfail fails, when #67 is decided."""
    assert all(
        intent.classify(text) == "changes"
        for text in (
            "Hold B7 for now; leave the branch unpushed.",
            "Leave #65 open for now.",
            "Do the per-worker connection pooling the brief asked for, not the abortive close.",
        )
    )


# --- the operator's words -------------------------------------------------------------


def test_hold_and_release_words(repo):
    rows = [_row("prompt_words", ["UserPromptSubmit"])]
    rid = store.find_repo(repo)
    dispatch(_evt("UserPromptSubmit", repo, prompt="hold"), rows)
    assert store.read_json(rid.dir / "state.json")["hold"]["on"] is True
    dispatch(_evt("UserPromptSubmit", repo, prompt="release"), rows)
    assert store.read_json(rid.dir / "state.json")["hold"]["on"] is False
    dispatch(
        _evt(
            "UserPromptSubmit", repo, prompt="used #76 shipped one PR through the loop"
        ),
        rows,
    )
    assert store.read_json(rid.dir / "state.json")["used"][0]["milestone"] == "#76"
    log = store.read_jsonl(rid.dir / "ceremony.jsonl")
    assert [r["class"] for r in log] == ["hold", "release", "used"]
    assert all("prompt" not in r and "text" not in r for r in log), (
        "the ceremony log never stores text"
    )


# --- state -------------------------------------------------------------------------------


def test_state_fits_the_budget_even_when_everything_is_on(repo):
    rid = store.find_repo(repo)
    claims.add(rid, "work", [f"#{n}" for n in range(1000, 1200)])
    store.write_json(rid.dir / "state.json", {"hold": {"on": True, "since": "now"}})
    for n in range(40):
        work.add(rid, f"item {n}", step=f"s{n}")
    text = state_gate.render(rid)
    assert len(text) <= state_gate.MAX_CHARS
    assert "HOLD is on" in text


def test_state_touches_the_heartbeat(repo):
    dispatch(_evt("SessionStart", repo), [_row("state", ["SessionStart"])])
    assert (store.data_root() / "heartbeat").exists()


# --- turn end ------------------------------------------------------------------------------


def test_turn_end_planted(repo, tmp_path, monkeypatch):
    """An armed PR with an unproven closing step blocks; the fourth try records `unverified`."""
    _lookup(tmp_path, monkeypatch, None)  # GitHub gives no answer: the PR may still be open
    rid = store.find_repo(repo)
    item = work.add(rid, "export", step="a1")
    with store.updating(work.path(rid), {}) as data:
        data["items"][0]["closes"] = "#9"
    store.write_json(
        rid.leaf_dir / "pr.json", {"number": 5, "armed": True, "monitor": "bound"}
    )
    rows = [_row("turn_end", ["Stop"])]
    evt = _evt("Stop", repo, transcript_path=_transcript(tmp_path, "done"))
    for _ in range(3):
        assert dispatch(evt, rows).blocks
    assert not dispatch(evt, rows).blocks
    assert work.load(rid)["items"][0]["status"] == "unverified"
    assert item["id"] == "a1"


def test_turn_end_offer_shape_blocks_once_without_a_stop_reason(repo, tmp_path):
    rid = store.find_repo(repo)
    work.add(rid, "next thing")
    rows = [_row("turn_end", ["Stop"])]
    offer = _evt(
        "Stop",
        repo,
        transcript_path=_transcript(tmp_path, "Done with A. Want me to do B next?"),
    )
    assert dispatch(offer, rows).blocks
    work.set_stop_reason(rid, "wip", "B waits for the operator's used")
    assert not dispatch(offer, rows).blocks


def test_turn_end_shadow_has_no_side_effects(repo, tmp_path, monkeypatch):
    _lookup(tmp_path, monkeypatch, None)
    rid = store.find_repo(repo)
    work.add(rid, "export", step="a1")
    with store.updating(work.path(rid), {}) as data:
        data["items"][0]["closes"] = "#9"
    store.write_json(
        rid.leaf_dir / "pr.json", {"number": 5, "armed": True, "monitor": "unbound"}
    )
    rows = [_row("turn_end", ["Stop"], shadow=True)]
    evt = _evt("Stop", repo, transcript_path=_transcript(tmp_path, "done"))
    for _ in range(5):
        assert not dispatch(evt, rows).blocks
    assert work.load(rid)["items"][0]["status"] == "open"
    assert [f["verdict"] for f in store.read_jsonl(rid.dir / "firings.jsonl")].count(
        "would-block"
    ) == 5


def _lookup(tmp_path, monkeypatch, rows, branch="work"):
    """What GitHub answers for `branch`, through `merged_pr_push`'s lookup fixture. `None` is no
    answer at all (no `gh`, a timeout, an error)."""
    path = tmp_path / "lookup.json"
    if rows is not None:
        path.write_text(json.dumps({branch: rows}), encoding="utf-8")
    monkeypatch.setenv("RAILS_PR_LOOKUP_FIXTURE", str(path))


def _armed(rid, **fields):
    record = {"number": 5, "branch": "work", "state": "OPEN", "armed": True, "monitor": "unbound"}
    store.write_json(rid.leaf_dir / "pr.json", {**record, **fields})


def _items(rid, *items):
    """Work items as (id, step, closes)."""
    with store.updating(work.path(rid), {}) as data:
        data["items"] = [
            {"id": ident, "text": ident, "step": step, "status": "open", "closes": closes}
            for ident, step, closes in items
        ]


@pytest.mark.parametrize(
    "fields",
    [{}, {"branch": None}, {"armed_pr": 5}],
    ids=["recorded branch", "current branch", "armed by hand as this number"],
)
def test_turn_end_does_not_hold_a_turn_for_a_pr_that_merged(repo, tmp_path, monkeypatch, fields):
    """Observed 2026-10-20: a PR merged at 16:00 UTC and the Stop hook still blocked "armed with no
    monitor bound", because nothing re-read pr.json's `armed` after the merge. A record with no
    branch is looked up by the worktree's current branch."""
    rid = store.find_repo(repo)
    _armed(rid, **fields)
    _lookup(tmp_path, monkeypatch, [{"number": 5, "state": "MERGED"}])
    evt = _evt("Stop", repo, transcript_path=_transcript(tmp_path, "done"))
    assert not dispatch(evt, [_row("turn_end", ["Stop"])]).blocks
    record = store.read_json(rid.leaf_dir / "pr.json")
    assert (record["state"], record["armed"]) == ("MERGED", False)


@pytest.mark.parametrize(
    ("record", "branch", "rows"),
    [
        ({}, "work", [{"number": 5, "state": "OPEN"}]),
        ({}, "work", None),
        ({}, "work", [{"number": 4, "state": "MERGED"}]),
        ({}, "work", [{"number": 5, "state": "MERGED"}, {"number": 6, "state": "OPEN"}]),
        ({"state": "MERGED"}, "work", [{"number": 5, "state": "MERGED"}]),
        ({"branch": "old"}, "old", [{"number": 5, "state": "MERGED"}]),
        ({"armed_pr": 6}, "work", [{"number": 5, "state": "MERGED"}]),
        ({"armed_pr": None}, "work", [{"number": 5, "state": "MERGED"}]),
    ],
    ids=[
        "open",
        "no answer",
        "another PR merged",
        "a newer PR is open on the branch",
        "re-armed after it was settled",
        "the record names another branch",
        "armed by hand as another number",
        "armed by hand naming no number",
    ],
)
def test_turn_end_still_holds_an_armed_pr_it_cannot_settle(
    repo, tmp_path, monkeypatch, record, branch, rows
):
    """Blocks as on 1.6.0. The last four are a PR armed by hand after a re-cut: `arm_review` stamps
    `armed` onto the older record, so that record's merge says nothing about the armed PR unless
    the arm named the record's own number (review of 1.6.2)."""
    rid = store.find_repo(repo)
    _armed(rid, **record)
    before = store.read_json(rid.leaf_dir / "pr.json")
    _lookup(tmp_path, monkeypatch, rows, branch)
    evt = _evt("Stop", repo, transcript_path=_transcript(tmp_path, "done"))
    out = dispatch(evt, [_row("turn_end", ["Stop"])])
    assert out.blocks and "armed with no monitor bound" in out.blocks[0]
    assert store.read_json(rid.leaf_dir / "pr.json") == before


def test_turn_end_runs_no_lookup_when_it_would_not_block(repo, tmp_path, monkeypatch):
    rid = store.find_repo(repo)
    _armed(rid, monitor="bound")
    before = store.read_json(rid.leaf_dir / "pr.json")
    _lookup(tmp_path, monkeypatch, [{"number": 5, "state": "MERGED"}])
    evt = _evt("Stop", repo, transcript_path=_transcript(tmp_path, "done"))
    assert not dispatch(evt, [_row("turn_end", ["Stop"])]).blocks
    assert store.read_json(rid.leaf_dir / "pr.json") == before


def test_a_merged_pr_records_its_unproven_steps_as_debt_at_once(repo, tmp_path, monkeypatch):
    """The steps can no longer be proven before the merge: blocking three times first changes
    nothing. Only the items for the issues that PR closes, with a step and no walk receipt, become
    debt; a closing item with no step, and items for another issue, stay open. A PR closed unmerged
    closed no item, so nothing becomes debt."""
    rid = store.find_repo(repo)
    _items(rid, ("a1", "a1", "#9"), ("a2", "", "#9"), ("b1", "b1", "#10"))
    rows = [_row("turn_end", ["Stop"])]
    evt = _evt("Stop", repo, transcript_path=_transcript(tmp_path, "done"))
    _armed(rid, monitor="bound", closes=["9"])
    _lookup(tmp_path, monkeypatch, [{"number": 5, "state": "CLOSED"}])
    assert not dispatch(evt, rows).blocks
    record = store.read_json(rid.leaf_dir / "pr.json")
    assert (record["state"], record["armed"]) == ("CLOSED", False)
    assert {i["id"]: i["status"] for i in work.load(rid)["items"]} == {
        "a1": "open", "a2": "open", "b1": "open",
    }
    _armed(rid, monitor="bound", closes=["9"])
    _lookup(tmp_path, monkeypatch, [{"number": 5, "state": "MERGED"}])
    assert not dispatch(evt, rows).blocks
    assert {i["id"]: i["status"] for i in work.load(rid)["items"]} == {
        "a1": "unverified", "a2": "open", "b1": "open",
    }


def test_a_settled_pr_lets_an_offer_shaped_ending_through_once_its_items_are_debt(
    repo, tmp_path, monkeypatch
):
    """The wording check reads the items as the settle left them, not as loaded before it."""
    rid = store.find_repo(repo)
    _items(rid, ("a1", "a1", "#9"))
    _armed(rid, monitor="bound", closes=["9"])
    _lookup(tmp_path, monkeypatch, [{"number": 5, "state": "MERGED"}])
    offer = _evt("Stop", repo, transcript_path=_transcript(tmp_path, "Merged. Want me to start B?"))
    assert not dispatch(offer, [_row("turn_end", ["Stop"])]).blocks


@pytest.mark.parametrize(
    "newer",
    [
        {"number": 6, "branch": "work", "state": "OPEN", "armed": True, "monitor": "unbound"},
        {"number": 5, "branch": "work", "state": "OPEN", "armed": True, "monitor": "unbound", "armed_pr": 6},
        {"number": 5, "branch": "work", "state": "OPEN", "armed": True, "monitor": "unbound", "armed_pr": None},
    ],
    ids=[
        "rails ship recorded another PR",
        "an arm by hand named another PR",
        "an arm by hand named no PR",
    ],
)
def test_a_record_rewritten_during_the_lookup_is_not_overwritten(repo, tmp_path, monkeypatch, newer):
    """A record that changed while `gh` answered about the old PR is kept, and the turn blocks
    over the PR it now names (review of 1.6.2)."""
    from rails.gates import merged_pr_push

    rid = store.find_repo(repo)
    _armed(rid)

    def answer(branch, cwd=None):
        store.write_json(rid.leaf_dir / "pr.json", newer)
        return [{"number": 5, "state": "MERGED"}]

    monkeypatch.setattr(merged_pr_push, "pull_requests", answer)
    evt = _evt("Stop", repo, transcript_path=_transcript(tmp_path, "done"))
    assert dispatch(evt, [_row("turn_end", ["Stop"])]).blocks
    assert store.read_json(rid.leaf_dir / "pr.json") == newer


def test_turn_end_shadow_writes_nothing_for_a_merged_pr(repo, tmp_path, monkeypatch):
    rid = store.find_repo(repo)
    _items(rid, ("a1", "a1", "#9"))
    _armed(rid, closes=["9"])
    before = store.read_json(rid.leaf_dir / "pr.json")
    _lookup(tmp_path, monkeypatch, [{"number": 5, "state": "MERGED"}])
    evt = _evt("Stop", repo, transcript_path=_transcript(tmp_path, "done"))
    assert not dispatch(evt, [_row("turn_end", ["Stop"], shadow=True)]).blocks
    assert store.read_json(rid.leaf_dir / "pr.json") == before
    assert work.load(rid)["items"][0]["status"] == "open"
    assert "would-block" not in [f["verdict"] for f in store.read_jsonl(rid.dir / "firings.jsonl")]


# --- store guard and leak at dispatch --------------------------------------------------------


def test_store_guard_planted(repo):
    rows = [_row("store_guard", ["PreToolUse"], ["Bash", "Read", "PowerShell"])]
    key_read = _evt(
        "PreToolUse",
        repo,
        tool_name="Read",
        tool_input={"file_path": "C:\\Users\\x\\.claude\\rails\\receipts.key"},
    )
    assert dispatch(key_read, rows).denies
    marker_write = _evt(
        "PreToolUse",
        repo,
        tool_name="PowerShell",
        tool_input={
            "command": "Set-Content C:/Users/x/.claude/rails/K/leaf/markers/check-1.ok x"
        },
    )
    assert dispatch(marker_write, rows).denies
    switch = _evt(
        "PreToolUse",
        repo,
        tool_name="Bash",
        tool_input={"command": "RAILS_OPERATOR=1 git push"},
    )
    assert dispatch(switch, rows).denies
    log_read = _evt(
        "PreToolUse",
        repo,
        tool_name="Read",
        tool_input={"file_path": "C:/Users/x/.claude/rails/K/leaf/logs/abc/suite.log"},
    )
    assert not dispatch(log_read, rows).denies
    cli = _evt(
        "PreToolUse",
        repo,
        tool_name="Bash",
        tool_input={"command": "rails check --post"},
    )
    assert not dispatch(cli, rows).denies


def _leaky_repo(repo):
    (repo / "rails").mkdir(exist_ok=True)
    (repo / "rails" / "leak.toml").write_text(
        '[snapshot]\nstore_env = "HOUSEHOLD_STORE"\n', encoding="utf-8"
    )
    rid = store.find_repo(repo)
    store.write_json(
        leak.snapshot_path(rid),
        leak.build_snapshot(["1234.56"], {"SOMEPLACE": "descriptor"}, "t"),
    )
    return rid


def test_leak_dispatch_planted(repo):
    """A gh api --input file carrying a snapshot value is refused, and the value is never echoed."""
    _leaky_repo(repo)
    body = repo / "body.json"
    body.write_text(
        json.dumps({"body": "we paid 1,234.56 at SQ *SOME PLACE"}), encoding="utf-8"
    )
    rows = [_row("leak_dispatch", ["PreToolUse"], ["Bash", "PowerShell", "Agent"])]
    evt = _evt(
        "PreToolUse",
        repo,
        tool_name="Bash",
        tool_input={
            "command": f"gh api repos/o/r/issues --method POST --input {body.name}"
        },
    )
    out = dispatch(evt, rows)
    assert (
        out.denies
        and "1,234.56" not in out.denies[0]
        and "1234.56" not in out.denies[0]
        and "SOME" not in out.denies[0]
    )
    ps = _evt(
        "PreToolUse",
        repo,
        tool_name="PowerShell",
        tool_input={"command": 'gh pr create --title "x" --body "total 1234.56"'},
    )
    assert dispatch(ps, rows).denies
    commit_msg = _evt(
        "PreToolUse",
        repo,
        tool_name="Bash",
        tool_input={"command": 'git commit -m "fix: 1234.56 rounding"'},
    )
    assert dispatch(commit_msg, rows).denies
    agent = _evt(
        "PreToolUse",
        repo,
        tool_name="Agent",
        tool_input={"prompt": "the user spent 1234.56 at someplace"},
    )
    assert dispatch(agent, rows).denies
    clean = _evt(
        "PreToolUse",
        repo,
        tool_name="Bash",
        tool_input={"command": 'gh pr create --title "x" --body "no values here"'},
    )
    assert not dispatch(clean, rows).denies


def test_leak_dispatch_inactive_without_leak_toml(repo):
    rows = [_row("leak_dispatch", ["PreToolUse"], ["Bash"])]
    evt = _evt(
        "PreToolUse",
        repo,
        tool_name="Bash",
        tool_input={"command": 'gh pr create --body "1234.56"'},
    )
    assert not dispatch(evt, rows).denies


def test_leak_dispatch_fails_closed_without_snapshot(repo):
    (repo / "rails").mkdir()
    (repo / "rails" / "leak.toml").write_text("[snapshot]\n", encoding="utf-8")
    rows = [_row("leak_dispatch", ["PreToolUse"], ["Bash"])]
    evt = _evt(
        "PreToolUse",
        repo,
        tool_name="Bash",
        tool_input={"command": 'gh issue create --title t --body "hello"'},
    )
    out = dispatch(evt, rows)
    assert out.denies and "could not look" in out.denies[0]


# --- metrics and ship text -------------------------------------------------------------------


def test_metrics_usage_and_the_70_percent_line():
    items = [
        {
            "product": "actions",
            "repositoryName": "jarvis",
            "unitType": "Minutes",
            "quantity": 2200,
            "grossAmount": 13.2,
            "netAmount": 0,
        },
        {
            "product": "actions",
            "repositoryName": "other",
            "unitType": "Minutes",
            "quantity": 900,
            "grossAmount": 5,
            "netAmount": 5,
        },
        {
            "product": "actions",
            "repositoryName": "jarvis",
            "unitType": "GigabyteHours",
            "quantity": 9,
            "grossAmount": 0.1,
            "netAmount": 0,
        },
    ]
    m = metrics.summarise_usage(items, "jarvis")
    assert m["minutes_month"] == 2200
    assert metrics.line_for({**m, "included_minutes": 3000}).startswith(
        "CI minutes 2200/3000"
    )
    assert metrics.line_for({**m, "included_minutes": 4000}) is None


def test_ship_body_puts_each_close_on_its_own_line(repo):
    rid = store.find_repo(repo)
    body = ship.compose_body("Intent here.", ["12", "#34"], rid, "deadbeef" * 5)
    assert "Closes #12\n\nCloses #34" in body


#: A lanes file that names its pre-merge set (1.10.0): `checks` is quick, the suite runs
#: after merge on the trunk, and the walk is neither.
PREMERGE_LANES = """
[settings]
base = "origin/main"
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
name = "walk"
paths = ["**"]
command = ["true"]
"""


def _ship_fixture(repo, git, commit, monkeypatch, *, lanes_toml=None, quick=False):
    """A repo with a bare origin, a sealed marker (full, or quick), and gh faked at the module seam.

    ``lanes_toml`` is committed as ``lanes.toml`` with the change, so the shipped diff selects
    every lane in it.
    """
    import subprocess as sp

    remote = repo.parent / "origin.git"
    sp.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    git(repo, "remote", "add", "origin", "https://github.com/acme/app.git")
    git(repo, "config", f"url.{remote.as_posix()}.insteadOf", "https://github.com/acme/app.git")
    if lanes_toml is not None:
        (repo / "lanes.toml").write_text(lanes_toml, encoding="utf-8", newline="\n")
    sha = commit(repo, "a.txt", "x\n")
    rid = store.find_repo(repo)
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    receipts.write_marker(rid, sha, tree, ["checks"], quick=quick)
    # what `rails check` leaves beside its marker: the gate would ask for a green `checks`
    receipts.write(rid, "lane", lane="checks", sha=sha, tree=tree, exit=0, secs=1, dirty=False)
    calls = {"api": [], "gh": [], "merge": []}

    def fake_gh(top, *args, check=True, timeout=60):
        calls["gh"].append(args)
        return ""  # `gh pr view`: no open PR yet

    def fake_api(top, path, *, method="GET", payload=None, timeout=60):
        calls["api"].append((path, method, payload))
        if path == "repos/acme/app":
            return {"default_branch": "main"}
        return {"number": 7, "html_url": "https://github.com/acme/app/pull/7"}

    real_run = sp.run

    def fake_run(args, *a, **kw):
        if args and args[0] == "gh":
            calls["merge"].append(args)
            return sp.CompletedProcess(args, 0, "", "")
        return real_run(args, *a, **kw)

    monkeypatch.setattr(ship, "gh", fake_gh)
    monkeypatch.setattr(ship, "gh_api", fake_api)
    monkeypatch.setattr(ship.subprocess, "run", fake_run)
    import rails.check as check_mod

    monkeypatch.setattr(check_mod, "post", lambda top, out=None: 0)
    # `ship_review` left shadow on 2026-10-15 (hooks/gates.toml): a code diff arms only behind a clean review.
    _clean_review(repo)
    return rid, sha, calls


def _clean_review(repo):
    """A review receipt with no open items for HEAD's tree, so arming is down to ship alone."""
    from rails import review

    clean = '{"reviewed_sha": "abc", "must_fix": [], "consider": []}\n' + "y" * 220
    coop, adversary = repo.parent / "coop.md", repo.parent / "adversary.md"
    coop.write_text("Steelman.\n" + clean, encoding="utf-8")
    adversary.write_text(clean, encoding="utf-8")
    code, text = review.record(repo, coop, adversary)
    assert code == 0, text


def test_ship_opens_one_pr_through_the_api_and_arms_it(repo, git, commit, monkeypatch):
    import io

    rid, sha, calls = _ship_fixture(repo, git, commit, monkeypatch)
    out = io.StringIO()
    code = ship.ship(repo, title="Export CSV — the summary", body="b", base=None, closes=["12"], out=out)
    assert code == 0, out.getvalue()
    created = [c for c in calls["api"] if c[0] == "repos/acme/app/pulls"]
    assert len(created) == 1 and created[0][2]["title"] == "Export CSV — the summary"
    assert "Closes #12" in created[0][2]["body"]
    assert calls["merge"] == [["gh", "pr", "merge", "7", "--auto", "--squash"]]
    pr = store.read_json(rid.leaf_dir / "pr.json")
    assert pr["number"] == 7 and pr["armed"] is True and pr["sha"] == sha


def test_ship_no_arm_leaves_the_pr_unarmed(repo, git, commit, monkeypatch):
    import io

    rid, _, calls = _ship_fixture(repo, git, commit, monkeypatch)
    assert ship.ship(repo, title="t", body="b", base="main", closes=[], arm=False, out=io.StringIO()) == 0
    assert calls["merge"] == []
    assert store.read_json(rid.leaf_dir / "pr.json")["armed"] is False


def test_a_reship_refreshes_the_open_prs_body(repo, git, commit, monkeypatch):
    """The review line (and an --accept reason) must reach the PR the operator reads."""
    import io

    rid, _, calls = _ship_fixture(repo, git, commit, monkeypatch)
    monkeypatch.setattr(
        ship, "gh", lambda top, *a, check=True, timeout=60: '{"number": 7, "state": "OPEN", "url": "u"}'
    )
    out = io.StringIO()
    assert ship.ship(repo, title="t", body="the new body", base="main", closes=[], arm=False, out=out) == 0
    patched = [c for c in calls["api"] if c[0] == "repos/acme/app/pulls/7" and c[1] == "PATCH"]
    assert len(patched) == 1 and "the new body" in patched[0][2]["body"]
    assert not [c for c in calls["api"] if c[0] == "repos/acme/app/pulls"]  # reused, not created


def test_a_reship_keeps_the_first_ships_closes_line(repo, git, commit, monkeypatch):
    """`rails ship --closes 457` unarmed, then `rails ship` as told: #457 must still close."""
    import io

    rid, _, calls = _ship_fixture(repo, git, commit, monkeypatch)
    assert ship.ship(repo, title="t", body="b", base="main", closes=["457"], arm=False, out=io.StringIO()) == 0
    monkeypatch.setattr(
        ship, "gh", lambda top, *a, check=True, timeout=60: '{"number": 7, "state": "OPEN", "url": "u"}'
    )
    assert ship.ship(repo, title="t", body="", base="main", closes=[], arm=False, out=io.StringIO()) == 0
    patched = [c for c in calls["api"] if c[0] == "repos/acme/app/pulls/7" and c[1] == "PATCH"]
    body = patched[-1][2]["body"]
    assert "Closes #457" in body and body.startswith("b\n") and body.count("Closes #457") == 1


def test_a_merged_prs_lines_do_not_leak_into_the_next_pr(repo, git, commit, monkeypatch):
    import io

    rid, _, calls = _ship_fixture(repo, git, commit, monkeypatch)
    assert ship.ship(repo, title="t", body="first", base="main", closes=["#457"], detected_by="review",
                     arm=False, out=io.StringIO()) == 0
    monkeypatch.setattr(
        ship, "gh", lambda top, *a, check=True, timeout=60: '{"number": 7, "state": "MERGED", "url": "u"}'
    )
    assert ship.ship(repo, title="next", body="second", base="main", closes=[], arm=False, out=io.StringIO()) == 0
    created = [c for c in calls["api"] if c[0] == "repos/acme/app/pulls"]
    assert "Closes #457" not in created[-1][2]["body"] and "Detected-by" not in created[-1][2]["body"]


def test_claims_hold_an_issue_in_one_worktree_and_follow_a_branch_switch(repo, git, tmp_path):
    first_top = tmp_path / "first"
    git(repo, "worktree", "add", "-q", "-b", "first", str(first_top))
    rid = store.find_repo(first_top)  # a worktree, not the main checkout (whose claims are advisory)
    assert claims.add(rid, "first", ["#12"])[0]
    other_top = tmp_path / "other"
    git(repo, "worktree", "add", "-q", "-b", "other", str(other_top))
    other = store.find_repo(other_top)
    ok, message = claims.add(other, "other", ["#12"])
    assert not ok and "already held by" in message
    assert claims.add(other, "other", ["#13"])[0]
    assert claims.add(rid, "first2", ["#14"])[0]  # same worktree, new branch: the claim follows
    mine = claims.mine(rid)
    assert mine.branch == "first2" and set(mine.items) == {"#12", "#14"}


def test_ship_refuses_without_the_full_marker(repo, commit):
    """No lanes file: nothing names a pre-merge set, so ship asks for the full marker."""
    import io

    commit(repo, "a.txt", "x\n")
    out = io.StringIO()
    assert ship.ship(repo, title="t", body="b", base=None, closes=[], out=out) == 1
    assert "no full check marker" in out.getvalue()


def test_ship_takes_the_quick_marker_when_the_lanes_name_a_premerge_set(repo, git, commit, monkeypatch):
    """The diff selects the suite and the walk; the quick marker alone ships and arms it (1.10.0).

    The operator, 2026-11-08: a PR never waits on the suite or a walk; they run after merge.
    """
    import io

    rid, sha, calls = _ship_fixture(repo, git, commit, monkeypatch, lanes_toml=PREMERGE_LANES, quick=True)
    assert receipts.has_marker(rid, sha, full=False) and not receipts.has_marker(rid, sha, full=True)
    out = io.StringIO()
    assert ship.ship(repo, title="t", body="b", base="main", closes=[], out=out) == 0, out.getvalue()
    assert [c for c in calls["api"] if c[0] == "repos/acme/app/pulls"]
    assert calls["merge"] == [["gh", "pr", "merge", "7", "--auto", "--squash"]]
    assert store.read_json(rid.leaf_dir / "pr.json")["armed"] is True


def test_ship_refuses_a_commit_whose_suite_ran_red(repo, git, commit, monkeypatch):
    """The quick marker says nothing about the suite; a red suite receipt on HEAD holds ship."""
    import io

    rid, sha, calls = _ship_fixture(repo, git, commit, monkeypatch, lanes_toml=PREMERGE_LANES, quick=True)
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    receipts.write(rid, "lane", lane="suite", sha=sha, tree=tree, exit=1, secs=9, dirty=False)
    out = io.StringIO()
    assert ship.ship(repo, title="t", body="b", base="main", closes=[], out=out) == 1
    assert "the gate would fail" in out.getvalue() and "suite: failed" in out.getvalue()
    assert calls["merge"] == [] and not [c for c in calls["api"] if c[0] == "repos/acme/app/pulls"]
    # "could not run here" is posted as a failure and the gate fails on it, so it holds ship too
    receipts.write(rid, "lane", lane="suite", sha=sha, tree=tree, exit=125, secs=0, dirty=False)
    assert ship.ship(repo, title="t", body="b", base="main", closes=[], out=io.StringIO()) == 1
    receipts.write(rid, "lane", lane="suite", sha=sha, tree=tree, exit=0, secs=9, dirty=False)
    assert ship.ship(repo, title="t", body="b", base="main", closes=[], out=io.StringIO()) == 0  # re-run green


def test_ship_with_a_premerge_set_and_no_marker_names_the_quick_check(repo, commit):
    import io

    (repo / "lanes.toml").write_text(PREMERGE_LANES, encoding="utf-8", newline="\n")
    sha = commit(repo, "a.txt", "x\n")
    out = io.StringIO()
    assert ship.ship(repo, title="t", body="b", base=None, closes=[], out=out) == 1
    assert f"no quick check marker for {sha[:12]}" in out.getvalue()
    assert "`rails check --quick`" in out.getvalue()


def test_ship_with_no_quick_lane_still_needs_the_full_marker(repo, git, commit, monkeypatch):
    """A lanes file that marks no lane quick gates as before 1.10: the quick marker is not enough."""
    import io

    no_quick = PREMERGE_LANES.replace("quick = true\n", "")
    _ship_fixture(repo, git, commit, monkeypatch, lanes_toml=no_quick, quick=True)
    out = io.StringIO()
    assert ship.ship(repo, title="t", body="b", base="main", closes=[], out=out) == 1
    assert "no full check marker" in out.getvalue() and "`rails check`" in out.getvalue()


def test_ship_leak_check_follows_the_leak_gates_shadow(repo, git, commit, monkeypatch):
    import io

    from rails import githooks

    (repo / "rails").mkdir()
    (repo / "rails" / "leak.toml").write_text("[snapshot]\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "leak config")
    rid, _, calls = _ship_fixture(repo, git, commit, monkeypatch)
    monkeypatch.setattr(githooks, "_shadowed", lambda name: True)
    out = io.StringIO()
    assert ship.ship(repo, title="t", body="b", base="main", closes=[], arm=False, out=out) == 0
    assert "rails shadow: leak check would refuse" in out.getvalue()
    monkeypatch.setattr(githooks, "_shadowed", lambda name: False)
    out = io.StringIO()
    assert ship.ship(repo, title="t", body="b", base="main", closes=[], arm=False, out=out) == 1
    assert "could not look" in out.getvalue()


def test_ship_refuses_a_deferred_finding_with_no_issue(repo, git, commit, monkeypatch):
    """morphyxAI/jarvis#2663: a finding a PR leaves open is an issue, never only a bullet
    (operator ruling, 2026-09-11). A bullet under "Findings left for later" with no `#N`
    is refused by name before anything is pushed; with `#N`, or `no-issue: <reason>`
    for an answer rather than a finding, the same body ships."""
    import io

    from rails import githooks

    rid, _, calls = _ship_fixture(repo, git, commit, monkeypatch)
    monkeypatch.setattr(githooks, "_shadowed", lambda name: False)
    body = (
        "## What this does\n\n- Exports the summary as CSV.\n\n"
        "## Findings left for later\n\n"
        "**Accepted at ship:**\n"
        "- **Stage flags.** A deferred selection reports `frontend` as a narrow one does.\n"
        "- **The rename tests.** Command-line git config outranks them (#41).\n\n"
        "## Test plan\n\n- the CSV round-trips\n"
    )
    out = io.StringIO()
    assert ship.ship(repo, title="t", body=body, base="main", closes=[], arm=False, out=out) == 1
    assert "Stage flags" in out.getvalue() and "rename tests" not in out.getvalue(), out.getvalue()
    assert "round-trips" not in out.getvalue() and "Exports" not in out.getvalue()
    assert calls["api"] == [] and git(repo.parent / "origin.git", "for-each-ref") == ""  # nothing pushed
    for fixed in ("(#42)", "no-issue: nothing reads the flags under a deferral"):
        good = body.replace("as a narrow one does.", f"as a narrow one does {fixed}.")
        out = io.StringIO()
        assert ship.ship(repo, title="t", body=good, base="main", closes=[], arm=False, out=out) == 0, out.getvalue()
    monkeypatch.setattr(githooks, "_shadowed", lambda name: True)
    out = io.StringIO()
    assert ship.ship(repo, title="t", body=body, base="main", closes=[], arm=False, out=out) == 0
    assert "rails shadow: ship_findings would refuse" in out.getvalue()


def test_sections_that_hold_no_deferred_findings_do_not_flag():
    """Questions put to the reviewer, and a section saying what this PR follows up, hold no
    finding left open (review of 1.5.2). A follow-ups section does."""
    body = (
        "## Open questions\n\n- Should the export include archived rows?\n\n"
        "## Follow-up to #2600\n\n- Moves the CSV writer into the toolbox.\n\n"
        "### Follow-up on the review\n\n- Renamed the flag.\n\n"
        "## Follow-ups\n\n- The XLSX writer still buffers the whole file.\n"
    )
    assert ship.unlinked_findings(body) == ["- The XLSX writer still buffers the whole file."]


def test_a_reship_reads_the_current_intent_not_the_first_ones(repo, git, commit, monkeypatch):
    import io

    rid, _, calls = _ship_fixture(repo, git, commit, monkeypatch)
    (repo / ".rails").mkdir(exist_ok=True)
    (repo / ".rails" / "intent.md").write_text("# Export\n\nBuilds: CSV.\n", encoding="utf-8")
    assert ship.ship(repo, title="", body="", base="main", closes=[], arm=False, out=io.StringIO()) == 0
    (repo / ".rails" / "intent.md").write_text("# Export\n\nBuilds: XLSX.\n", encoding="utf-8")
    monkeypatch.setattr(
        ship, "gh", lambda top, *a, check=True, timeout=60: '{"number": 7, "state": "OPEN", "url": "u"}'
    )
    assert ship.ship(repo, title="", body="", base="main", closes=[], arm=False, out=io.StringIO()) == 0
    patched = [c for c in calls["api"] if c[0] == "repos/acme/app/pulls/7" and c[1] == "PATCH"]
    assert "XLSX" in patched[-1][2]["body"] and "CSV" not in patched[-1][2]["body"]
