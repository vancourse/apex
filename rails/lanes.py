"""lanes.toml: which checks a diff needs, declared once, read by the laptop and by CI.

The same file answers two questions on two machines:

* on the laptop, ``rails check`` runs the lanes the diff selects;
* in CI, the verifier demands a ``success`` status for exactly those lanes on
  the head SHA.

So "what ran locally" and "what CI demands" cannot drift apart: they are one
function of one file (``rails check --quick`` and the gate, under a pre-merge set).
CI reads the file from the PR's BASE branch when it exists there, so a PR cannot
weaken its own requirement by editing it; the marker a PR needs is read from the
same copy (``check.pr_needs_full``).

Schema::

    [settings]
    base = "origin/master"            # the diff is HEAD against merge-base(HEAD, base)
    status_prefix = "rails/"          # commit status context = prefix + lane name
    all_lanes_on = ["rails/lanes.toml"]   # a change here selects every lane
    gate_workflow = "pr-gate.yml"     # re-run by `rails post` if it finished before the statuses landed
    trunk_revert = "propose"          # a trunk culprit's revert PR: "auto" (armed) | "propose" | "off"

    [[lane]]
    name = "suite"
    always = false                    # true: selected on every diff
    paths = ["apps/**", "*.py"]       # globs over repo-relative POSIX paths
    paths_ignore = ["**/*.md"]
    command = ["uv", "run", "pytest", "-q"]   # argv, never a shell string
    env = { DATABASE_URL = "..." }
    timeout_min = 20
    quick = false                     # pre-merge: `rails check --quick` runs it, the PR gate requires it
    needs = ["postgres"]              # prerequisites: docker | postgres | node | pnpm | uv
    advisory_until = "2026-10-20"     # optional: runs and reports, gates nothing, until this date
    lock = "suite"                    # optional: wait for this machine-wide lock first; the wait is outside timeout_min
    lock_when = ["uv", "run", "python", "sized.py"]   # with lock: asked first; exit 3 saying "lock not needed: <why>" runs it without
    trunk_command = ["uv", "run", "pytest", "-q"]   # optional: what `rails trunk` runs on the base tip after merges
    trunk_rerun = ["uv", "run", "pytest", "-q"]     # with trunk_command: reruns failed test ids (appended)
    trunk_timeout_min = 120           # with trunk_command: its timeout (default: twice timeout_min)

**Pre-merge lanes** (1.10.0). A file that marks any gating (not advisory) lane ``quick``
names its pre-merge set: those lanes, where the diff selects them, are all a pull request must pass before it
merges. ``rails check --quick`` runs them; ``rails ship`` and a push to an open PR take
their marker; the PR gate requires them alone. Every other lane runs after merge
(``rails trunk``, for a lane with ``trunk_command``) or by hand (``rails check``). A file
with no quick lane gates as before 1.10: every selected lane, and the full marker.

Globs: ``**`` spans any number of path segments (including none), ``*`` and
``?`` stay inside one segment, a trailing ``/`` matches everything under that
directory. Stdlib only — this module is also run by the CI verifier.
"""

from __future__ import annotations

import datetime as _dt
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

#: A lane lock's name: it becomes a file name in the rails store, so a plain word only.
LOCK_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
#: Windows resolves these to devices whatever their extension, so `nul.lock` locks nothing.
_DOS_DEVICES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{n}" for n in range(1, 10)}
    | {f"LPT{n}" for n in range(1, 10)}
)


#: The one `lock_when` answer that runs a lane without its lock: exit 3 AND a last line
#: that starts with `LOCK_DECLINED_SAYS`, followed by why. The exit alone is not enough:
#: on Windows a raised signal exits 3 (an abort under faulthandler, which pytest
#: installs), as does pytest's internal error, and a crash must never read as "no lock
#: needed" (both voices, review of 3572777). A `lock_when` prints that line last and
#: exits at once.
LOCK_DECLINED = 3
LOCK_DECLINED_SAYS = "lock not needed:"
#: What `rails trunk` may do with a culprit's PR: open an armed revert, open one for a
#: person to arm, or only report.
TRUNK_REVERT = ("auto", "propose", "off")


def valid_lock_name(name: str) -> bool:
    return bool(LOCK_NAME.fullmatch(name)) and name.split(".")[0].upper() not in _DOS_DEVICES


@dataclass
class Lane:
    name: str
    command: list[str] = field(default_factory=list)
    always: bool = False
    paths: list[str] = field(default_factory=list)
    paths_ignore: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    timeout_min: float = 30
    quick: bool = False
    needs: list[str] = field(default_factory=list)
    advisory_until: str = ""  # ISO date: runs and reports, but gates nothing, until then
    # A machine-wide lock taken before the lane runs: every worktree and repo on the box
    # whose lane names the same lock runs it one at a time. Empty: no lock.
    lock: str = ""
    # With `lock`: an argv run in the worktree before the lock is waited for. Exit
    # `LOCK_DECLINED` with a last line `LOCK_DECLINED_SAYS <why>` runs the lane without
    # the lock (a selection small enough to share the box); any other answer, a timeout
    # or a command that cannot start takes it.
    lock_when: list[str] = field(default_factory=list)
    # A trunk lane also runs on the base branch's tip after merges (`rails trunk`), pooled
    # over every merge since the last pass. `trunk_rerun` is the argv that reruns the
    # failed test ids it reports, to tell a flake from a culprit and to bisect.
    trunk_command: list[str] = field(default_factory=list)
    trunk_rerun: list[str] = field(default_factory=list)
    trunk_timeout_min: float = 0  # 0: twice timeout_min

    @property
    def trunk(self) -> bool:
        return bool(self.trunk_command)

    def on_trunk(self) -> "Lane":
        """This lane as `rails trunk` runs it: its trunk argv and timeout, the same env,
        and no colour (the runner parses pytest's summary lines)."""
        return Lane(
            name=self.name,
            command=list(self.trunk_command),
            env={**self.env, "PY_COLORS": "0"},
            timeout_min=self.trunk_timeout_min or 2 * self.timeout_min,
            needs=list(self.needs),
        )

    def advisory(self, today: "_dt.date | None" = None) -> bool:
        """True while this lane is advisory. A lane that has never been green on the
        machine that runs it reports before it gates, and only until a fixed date:
        an advisory lane with no date is a reporting job nobody reads."""
        if not self.advisory_until:
            return False
        today = today or _dt.date.today()
        try:
            return today < _dt.date.fromisoformat(self.advisory_until)
        except ValueError:
            return False


@dataclass
class LaneConfig:
    lanes: list[Lane]
    base: str = "origin/main"
    status_prefix: str = "rails/"
    all_lanes_on: list[str] = field(default_factory=list)
    gate_workflow: str = ""  # the PR workflow file `rails post` re-runs when it finished early
    trunk_revert: str = "propose"  # what `rails trunk` does with a culprit: auto | propose | off

    def lane(self, name: str) -> Lane:
        for lane in self.lanes:
            if lane.name == name:
                return lane
        raise KeyError(name)

    def context(self, lane: Lane | str) -> str:
        return self.status_prefix + (lane if isinstance(lane, str) else lane.name)

    def premerge(self, today: "_dt.date | None" = None) -> bool:
        """Whether the lanes marked ``quick`` are this repo's pre-merge set (see the module
        docstring). False for a file with no quick lane that gates today: an advisory lane
        gates nothing, so a file whose quick lanes are all advisory gates every selected
        lane, as before 1.10 (review of 1.10.0: otherwise it would require nothing)."""
        return any(lane.quick and not lane.advisory(today) for lane in self.lanes)


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    pattern = pattern.strip().removeprefix("./")
    if pattern.endswith("/"):
        pattern += "**"
    out = []
    i = 0
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
            continue
        if pattern.startswith("**", i):
            out.append(".*")
            i += 2
            continue
        if c == "*":
            out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
        i += 1
    return re.compile("^" + "".join(out) + "$")


def _matches(path: str, patterns: Iterable[str]) -> bool:
    return any(glob_to_regex(p).match(path) for p in patterns)


def parse(data: dict[str, Any]) -> LaneConfig:
    settings = data.get("settings", {})
    lanes = []
    seen = set()
    for raw in data.get("lane", []):
        name = raw["name"]
        if name in seen:
            raise ValueError(f"lane {name!r} declared twice")
        if name == "trunk":
            raise ValueError("lane name 'trunk' is reserved: `rails trunk` posts rails/trunk")
        seen.add(name)
        command = raw.get("command", [])
        if isinstance(command, str):
            raise ValueError(
                f"lane {name!r}: command must be an argv list, not a shell string"
            )
        lock = raw.get("lock", "")
        if not isinstance(lock, str):
            raise ValueError(f"lane {name!r}: lock must be a string, not {lock!r}")
        if lock and not valid_lock_name(lock):
            raise ValueError(
                f"lane {name!r}: lock {lock!r} must be a plain word "
                "(letters, digits, '.', '_' or '-', at most 64, not a Windows device name)"
            )
        lock_when = raw.get("lock_when", [])
        if not isinstance(lock_when, list):
            raise ValueError(
                f"lane {name!r}: lock_when must be an argv list, not {lock_when!r}"
            )
        if lock_when and not lock:
            raise ValueError(f"lane {name!r}: lock_when needs a lock")
        for key in ("trunk_command", "trunk_rerun"):
            if isinstance(raw.get(key, []), str):
                raise ValueError(
                    f"lane {name!r}: {key} must be an argv list, not a shell string"
                )
        if raw.get("trunk_rerun") and not raw.get("trunk_command"):
            raise ValueError(f"lane {name!r}: trunk_rerun needs a trunk_command")
        if not isinstance(raw.get("quick", False), bool):
            # it decides the PR gate since 1.10.0: `quick = "false"` must not read as true
            raise ValueError(f"lane {name!r}: quick must be true or false, not {raw['quick']!r}")
        lanes.append(
            Lane(
                name=name,
                command=[str(part) for part in command],
                always=bool(raw.get("always", False)),
                paths=list(raw.get("paths", [])),
                paths_ignore=list(raw.get("paths_ignore", [])),
                env={str(k): str(v) for k, v in raw.get("env", {}).items()},
                timeout_min=float(raw.get("timeout_min", 30)),
                quick=bool(raw.get("quick", False)),
                needs=list(raw.get("needs", [])),
                advisory_until=str(raw.get("advisory_until", "")),
                lock=lock,
                lock_when=[str(part) for part in lock_when],
                trunk_command=[str(part) for part in raw.get("trunk_command", [])],
                trunk_rerun=[str(part) for part in raw.get("trunk_rerun", [])],
                trunk_timeout_min=float(raw.get("trunk_timeout_min", 0)),
            )
        )
    trunk_revert = str(settings.get("trunk_revert", "propose"))
    if trunk_revert not in TRUNK_REVERT:
        raise ValueError(
            f"settings.trunk_revert must be one of {', '.join(TRUNK_REVERT)}, not {trunk_revert!r}"
        )
    return LaneConfig(
        lanes=lanes,
        base=settings.get("base", "origin/main"),
        status_prefix=settings.get("status_prefix", "rails/"),
        all_lanes_on=list(settings.get("all_lanes_on", [])),
        gate_workflow=str(settings.get("gate_workflow", "")),
        trunk_revert=trunk_revert,
    )


def load(path: Path) -> LaneConfig:
    with open(path, "rb") as handle:
        return parse(tomllib.load(handle))


def loads(text: str) -> LaneConfig:
    return parse(tomllib.loads(text))


@dataclass
class Selection:
    selected: list[Lane]
    skipped: list[tuple[Lane, str]]  # (lane, reason)


def select(config: LaneConfig, changed: list[str], *, quick: bool = False) -> Selection:
    """The lanes a diff touching `changed` needs, with a reason for every skip."""
    changed = [p.replace("\\", "/") for p in changed]
    everything = any(_matches(p, config.all_lanes_on) for p in changed)
    selected: list[Lane] = []
    skipped: list[tuple[Lane, str]] = []
    for lane in config.lanes:
        if quick and not lane.quick:
            skipped.append((lane, "not a --quick lane"))
            continue
        if lane.always or everything:
            selected.append(lane)
            continue
        hits = [
            p
            for p in changed
            if _matches(p, lane.paths) and not _matches(p, lane.paths_ignore)
        ]
        if hits:
            selected.append(lane)
        else:
            skipped.append((lane, "no changed path matches its globs"))
    return Selection(selected=selected, skipped=skipped)
