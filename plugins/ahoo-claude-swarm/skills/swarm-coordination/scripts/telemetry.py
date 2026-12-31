#!/usr/bin/env python3
"""The telemetry ledgers of the swarm: joins them with the forge, records outcomes in them and reports on them.

  telemetry.py kpi     kpi.sh              live KPIs
  telemetry.py retro   retro.sh            retrospective, alerts and the canary comparison
  telemetry.py sync    sync-outcomes.sh    joins merged PRs with runs and ship events into synced_prs.jsonl
  telemetry.py record  record-outcome.sh   appends the outcome of a slice to outcomes.jsonl

The ledgers are JSONL files in `$GITDIR/collab/telemetry/`, mirrored to one directory for all repositories:
AHOO_SWARM_STATE_DIR as it is, where the empty string means nowhere, else `.gemini/config/state/ahoo-claude-swarm` in HOME.
Nothing is mirrored from here into HOME when the repository is in a directory for temporary files, unless HOME is in one as
well: that is a test or a scratch copy.

A line that is no JSON object is skipped with a warning. Synthetic rows count nowhere, and what nobody knows (null) counts
neither way.

An outcome comes from record-outcome.sh. For a merged PR that nobody has recorded, kpi and retro derive a baseline from its
row in synced_prs.jsonl when they read it. It is never written down, it gives way to a recorded outcome of the same slice or
PR, and it says nothing about escaped defects: it neither settles one nor hides a slice that waits for its outcome.

Exit codes: 0; 64 for a wrong call; 1 when something could not be read, locked or written, or for a breach under --strict.
When git or the forge fails, theirs. Standard library only (Python 3.9+), and runs under `python3 -B -I -S`.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin

import calendar
import contextlib
import datetime
import fcntl
import json
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
import time

EX_ERROR = 1
EX_USAGE = 64

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT_DIR)))
FORGE_SH = os.path.join(PLUGIN_ROOT, "skills/pr-delivery/scripts/forge.sh")
BREAKER_PY = os.path.join(PLUGIN_ROOT, "skills/claude-collab/scripts/circuit-breaker.py")

TIERS = ("T1-trivial", "T2-localized", "T3-cross-file", "T4-high-risk")
UNSPECIFIED = "unspecified"
SHORT_TIERS = {"T1": TIERS[0], "T2": TIERS[1], "T3": TIERS[2], "T4": TIERS[3]}
REVIEW_ROLES = ("review", "rereview")

ALERT_RUNS = 50  # the alerts about runs look at that many of the last ones, and at all of the last day
ALERT_SEC = 24 * 3600
RECENT_OUTCOMES = 20
RECENT_PUSHES = 10
CHURN_ROUNDS = 4  # from so many review rounds on, a slice was reworked too often
CHURN_OUTCOMES = 20
GATE_RULES = ("push_gate", "implement_unverified")  # a denial under one of these is that of a gate
CACHE_TTL_SEC = 3600
CANARY_SLICES = 10
LISTED_SLICES = 10  # that section 0C shows
PENDING_SEC = 24 * 3600  # after the merge, checks that have not concluded are unknown

LOCK_TRIES = 5
LOCK_PAUSE = 0.2
LOCK_STALE_SEC = 120  # after which nobody holds the directory any more that an older version has made as its lock
SYNC_STALE_SEC = 300.0
MAX_TIMEOUT = 24 * 3600.0
STOP_PATIENCE = 1.0  # seconds that a command of the forge gets to end; ship.sh kills a sync 2 s after it has stopped it

COUNT = re.compile(r"\A(?:0|[1-9][0-9]{0,14})\Z")
AMOUNT = re.compile(r"\A(?:0|[1-9][0-9]{0,14})(?:\.[0-9]+)?\Z")
TREE = re.compile(r"\A[0-9a-f]{40,64}\Z")
TIMESTAMP = re.compile(
    r"\A([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(?:\.[0-9]+)?(?:Z|([+-])([0-9]{2}):([0-9]{2}))\Z"
)


class Failure(Exception):
    """Ends the script with this text on stderr, if there is any, and this exit code."""

    def __init__(self, text: str, code: int = EX_ERROR) -> None:
        super().__init__(text)
        self.text = text
        self.code = code


def complain(text: str) -> None:
    """Say it on stderr, behind everything that the report has said so far."""
    sys.stdout.flush()
    sys.stderr.write(text.rstrip("\n") + "\n")
    sys.stderr.flush()


# --------------------------------------------------------------------------------------------------
# Values
# --------------------------------------------------------------------------------------------------


def text(value) -> str:
    return value if isinstance(value, str) else ""


def number(value):
    """The value when it is a finite number, else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:
        return None


def numbers(rows, field: str) -> list:
    """What the rows know of a field."""
    found = (number(row.get(field)) for row in rows)
    return [value for value in found if value is not None]


def that_know(rows, *fields: str) -> list:
    """The rows that know all of these fields: a ratio of two sums is one of the same rows."""
    return [row for row in rows if all(number(row.get(field)) is not None for field in fields)]


def pr_number(value) -> int:
    """The number of a PR, or 0 when it is none."""
    found = number(value)
    return int(found) if found is not None and found > 0 and found == int(found) else 0


def half_up(value):
    """To the next whole number, and a half away from zero, as `round` in C. That of Python goes to the even one."""
    if not math.isfinite(value):
        return value
    whole = math.floor(abs(value))
    if abs(value) - whole >= 0.5:
        whole += 1
    return -whole if value < 0 else whole


def tidy(value):
    """A whole number as int, so that it is written as 100 and not as 100.0."""
    return int(value) if isinstance(value, float) and value.is_integer() else value


def scaled(value, scale: int):
    return tidy(half_up(value * scale) / scale)


def usd(value):
    return scaled(value, 100)


def percent(part, whole):
    return tidy(half_up(part * 1000 / whole) / 10) if whole else None


def mean(values: list, scale: int):
    """The average of what is known; None when nothing is."""
    return tidy(half_up(sum(values) * scale / len(values)) / scale) if values else None


def pct_true(values):
    """The share of true among known values, in percent; None without any."""
    known = [value for value in values if value is not None]
    return percent(sum(value is True for value in known), len(known))


def parse_ts(value):
    """The epoch seconds of an ISO 8601 time with Z or an offset, without its fraction; None when it is none."""
    found = TIMESTAMP.match(text(value))
    if not found:
        return None
    try:
        when = datetime.datetime(*(int(part) for part in found.groups()[:6]))
    except ValueError:
        return None
    sign, hours, minutes = found.groups()[6:]
    offset = int(hours) * 3600 + int(minutes) * 60 if sign else 0
    return calendar.timegm(when.timetuple()) - (-offset if sign == "-" else offset)


def norm_tier(value) -> str:
    """The name of a tier. Older rows have it short (T2); what is no tier at all is unspecified."""
    name = text(value).strip()
    return name if name in TIERS else SHORT_TIERS.get(name.upper(), UNSPECIFIED)


def grouped(rows, key) -> list:
    """The rows by their key, in the order of the keys."""
    groups = {}
    for row in rows:
        groups.setdefault(key(row), []).append(row)
    return [groups[name] for name in sorted(groups)]


# --------------------------------------------------------------------------------------------------
# Rows
# --------------------------------------------------------------------------------------------------


def is_synthetic(row: dict) -> bool:
    breaker = row.get("circuit_breaker")
    return row.get("synthetic") is True or (isinstance(breaker, dict) and breaker.get("synthetic") is True)


def is_escape(row: dict) -> bool:
    return row.get("escaped_defect") is True or (number(row.get("escaped_defects")) or 0) > 0


def is_untrusted(row: dict) -> bool:
    return row.get("status") in ("wrong_model", "tree_modified")


def routing_of(row: dict) -> dict:
    """What the circuit breaker found active on the branch of a run."""
    breaker = row.get("circuit_breaker")
    routing = breaker.get("routing") if isinstance(breaker, dict) else None
    return routing if isinstance(routing, dict) else {}


def slice_of(row: dict) -> str:
    """The slice that a row names, else the one of its routing."""
    return text(row.get("slice_id")) or text(routing_of(row).get("slice_id"))


def tier_of(row: dict) -> str:
    """The tier that a row names, else the one of its routing; empty without any."""
    named = (norm_tier(row.get("tier")), norm_tier(routing_of(row).get("tier")))
    return next((tier for tier in named if tier != UNSPECIFIED), "")


def forge_of(row: dict, default: str = "github") -> str:
    return text(row.get("forge")) or default


def last_named(names) -> str:
    return next((name for name in reversed(list(names)) if name), "")


def session_of(row: dict) -> str:
    return text(row.get("session_id"))


def cost_of(row: dict):
    """What the session of a run had cost by then, which is cumulative."""
    return number(row.get("session_cost_usd")) or 0


def with_deltas(runs: list) -> list:
    """Copies of the runs, in their order, with `_delta_cost_usd`: what each has added to the cost of its session.

    That is by how much it exceeds the maximum of the earlier runs, and never less than 0: a run that timed out says 0.
    It needs every run of a session. Ask it for the whole ledger, and pick those of a slice, a PR or a role afterwards;
    then a session that was resumed for something else is not counted twice.
    """
    found = [dict(row) for row in runs]
    sessions = {}
    for idx, row in enumerate(found):
        sessions.setdefault(session_of(row) or idx, []).append(row)
    for rows in sessions.values():
        rows.sort(key=lambda row: text(row.get("ts")))  # of the same time: as the ledger has them
        highest = 0
        for row in rows:
            row["_delta_cost_usd"] = max(cost_of(row) - highest, 0)
            highest = max(highest, cost_of(row))
    return found


def by_session(rows: list, value) -> list:
    """The highest value of each session, and that of every row without one."""
    highest = {}
    for idx, row in enumerate(rows):
        name = session_of(row) or idx
        highest[name] = max(highest.get(name, value(row)), value(row))
    return list(highest.values())


def confirmed_pct(runs: list):
    """The share of findings that were confirmed, over the runs that had any."""
    found = [row for row in runs if (number(row.get("findings_total")) or 0) > 0]
    return percent(sum(numbers(found, "findings_confirmed")), sum(numbers(found, "findings_total")))


# --------------------------------------------------------------------------------------------------
# Places
# --------------------------------------------------------------------------------------------------


def git_line(*args: str) -> str:
    """What git says, or nothing when it fails."""
    try:
        done = subprocess.run(["git", *args], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        return ""
    return os.fsdecode(done.stdout).strip() if done.returncode == 0 else ""


def need_gitdir() -> str:
    done = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], stdout=subprocess.PIPE)
    if done.returncode:  # git has said why
        raise Failure("", done.returncode if done.returncode > 0 else EX_ERROR)
    return os.fsdecode(done.stdout).rstrip("\n")


def repo_name(gitdir: str) -> str:
    return os.path.basename(os.path.dirname(gitdir))


def default_base() -> str:
    """The branch that origin/HEAD names, else main."""
    found = git_line("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    return (found[len("origin/") :] if found.startswith("origin/") else found) or "main"


def telemetry_dir(gitdir: str) -> str:
    return os.path.join(gitdir, "collab/telemetry")


def state_dir() -> str:
    """The directory with the ledgers of all repositories, or nothing. An empty AHOO_SWARM_STATE_DIR is a decision."""
    if "AHOO_SWARM_STATE_DIR" in os.environ:
        return os.environ["AHOO_SWARM_STATE_DIR"]
    home = os.environ.get("HOME")
    return os.path.join(home, ".gemini/config/state/ahoo-claude-swarm") if home else ""


def is_temp_path(path: str) -> bool:
    """Whether a path lies in a directory for temporary files. The same as _is_temp_path in circuit-breaker.py."""
    bases = ["/tmp", "/private/tmp", "/var/folders", "/private/var/folders", os.environ.get("TMPDIR") or ""]
    with contextlib.suppress(OSError):
        found = tempfile.gettempdir()
        if os.path.realpath(found) != os.path.realpath(os.getcwd()):  # its last resort, which is no such directory
            bases.append(found)
    real = os.path.realpath(path)
    for base in (os.path.realpath(base) for base in bases if base):
        if real == base or real.startswith(base + os.sep):
            return True
    return False


def mirror_dir(gitdir: str) -> str:
    """state_dir() for who writes there from this repository."""
    found = state_dir()
    if found and "AHOO_SWARM_STATE_DIR" not in os.environ and is_temp_path(gitdir) and not is_temp_path(os.environ["HOME"]):
        return ""
    return found


def ledger_dirs(gitdir: str) -> list:
    """Where this repository writes its rows: its own directory, and the mirror when that is another one. Else each row would
    be in the same ledger twice, and a sync would wait for its own lock."""
    place, mirror = telemetry_dir(gitdir), mirror_dir(gitdir)
    is_other = bool(mirror) and os.path.realpath(mirror) != os.path.realpath(place)
    return [place, mirror] if is_other else [place]


def plugin_version() -> str:
    for rel in (".antigravity-plugin/plugin.json", "plugin.json"):
        try:
            with open(os.path.join(PLUGIN_ROOT, rel), "rb") as f:
                manifest = parse_object(f.read())
        except OSError:
            continue
        if manifest and text(manifest.get("version")):
            return manifest["version"]
    return "unknown"


# --------------------------------------------------------------------------------------------------
# Ledgers
# --------------------------------------------------------------------------------------------------


def _no_constant(name: str):
    raise ValueError("%s is no JSON" % name)


def parse_object(data: bytes):
    """The JSON object that these bytes hold, or None."""
    try:
        found = json.loads(data.decode("utf-8", "replace"), parse_constant=_no_constant)
    except (ValueError, RecursionError):
        return None
    return found if isinstance(found, dict) else None


def json_line(row: dict) -> bytes:
    # What is no text (a name with broken bytes) becomes an escape, which JSON knows as well.
    return json.dumps(row, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "backslashreplace")


def lines_of(data: bytes) -> list:
    return [line for line in data.split(b"\n") if line.strip()]


class Ledger:
    """The rows of a JSONL file, and what of it could not be read. One that is not there has none, and lacks nothing."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.rows = []
        self.skipped = 0  # lines that are no JSON object
        self.unreadable = False
        self.broken = False  # it holds something, and nothing of it can be used
        if not path or not os.path.exists(path):
            return
        try:
            if not os.path.isfile(path):
                raise OSError("not a file")
            with open(path, "rb") as f:
                found = [parse_object(line) for line in lines_of(f.read())]
        except OSError:
            self.unreadable = self.broken = True
            return
        self.rows = [row for row in found if row is not None]
        self.skipped = len(found) - len(self.rows)
        self.broken = self.skipped > 0 and not self.rows

    def warn_skipped(self) -> None:
        if self.skipped:
            complain("WARN: skipped %d malformed line(s) in %s" % (self.skipped, self.path))


def need_rows(path: str) -> list:
    """The rows of a ledger for who decides by them: if it cannot be read, they must not look as if they did not exist."""
    ledger = Ledger(path)
    if ledger.unreadable:
        raise Failure("ERROR: cannot read %s" % path)
    ledger.warn_skipped()
    return ledger.rows


def append_lines(path: str, lines: list) -> None:
    """Append in one write. A torn last line gets its end first, so that no row fuses with it."""
    data = b"".join(line + b"\n" for line in lines)
    with open(path, "a+b", buffering=0) as f:
        if f.seek(0, os.SEEK_END):
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                data = b"\n" + data
        while data:
            data = data[f.write(data) :]


# --------------------------------------------------------------------------------------------------
# Reports: what kpi and retro share
# --------------------------------------------------------------------------------------------------


class Reports:
    """The ledgers of this repository, or with `is_global` those of all repositories, without what does not count."""

    def __init__(self, is_global: bool) -> None:
        self.is_global = is_global
        self.excluded = []
        self.place = ""  # the directory of the ledgers, if there is one
        self.repo = ""
        if not is_global:
            gitdir = need_gitdir()
            self.place, self.repo = telemetry_dir(gitdir), repo_name(gitdir)
            return
        self.place = state_dir()
        if not self.place:
            is_decided = "AHOO_SWARM_STATE_DIR" in os.environ
            missing = "AHOO_SWARM_STATE_DIR is empty" if is_decided else "neither AHOO_SWARM_STATE_DIR nor HOME is set"
            complain("WARN: %s, so there is no global telemetry to read" % missing)
        # Nobody but the user knows which repositories are no real work, so nothing is left out by what its name looks like.
        names = (name.strip() for name in os.environ.get("AHOO_SWARM_KPI_EXCLUDE_REPOS", "").split(","))
        self.excluded = [name for name in names if name]
        if self.excluded:
            complain("NOTE: excluding repos from global KPIs via AHOO_SWARM_KPI_EXCLUDE_REPOS: %s" % ", ".join(self.excluded))

    def ledger(self, name: str) -> Ledger:
        ledger = Ledger(os.path.join(self.place, name + ".jsonl") if self.place else "")
        if ledger.unreadable:
            complain("WARN: cannot read %s" % ledger.path)
        ledger.warn_skipped()
        ledger.rows = [row for row in ledger.rows if not is_synthetic(row) and row.get("repo") not in self.excluded]
        return ledger

    def unsynced_shipped(self, ships: list, synced: list) -> int:
        """How many PRs were shipped that synced_prs.jsonl does not know: they are open, or nobody has synced them yet."""

        def key(row: dict) -> tuple:
            where = (forge_of(row), text(row.get("repo"))) if self.is_global else (forge_of(row),)
            return where + (pr_number(row.get("pr")),)

        shipped = {key(row) for row in ships if row.get("event") == "SHIPPED" and pr_number(row.get("pr"))}
        return len(shipped - {key(row) for row in synced})


def recorded_outcomes(outcomes: list) -> list:
    """What record-outcome.sh has written, and no baseline that somebody has put into the ledger."""
    return [row for row in outcomes if row.get("source") != "forge"]


def derived_outcomes(synced: list, recorded: list) -> list:
    """A baseline outcome for each merged PR of which nobody has recorded any, neither for its slice nor for itself."""
    slices = {(text(row.get("repo")), text(row.get("slice_id"))) for row in recorded if text(row.get("slice_id"))}
    prs = {(text(row.get("repo")), pr_number(row.get("pr"))) for row in recorded if pr_number(row.get("pr"))}
    found = []
    for row in synced:
        repo, slice_id, pr = text(row.get("repo")), text(row.get("slice_id")), pr_number(row.get("pr"))
        if (repo, slice_id) in slices or (repo, pr) in prs:
            continue
        green = row.get("first_push_green_inferred")
        found.append({
            "source": "forge",
            "ts": text(row.get("ts")),
            "plugin_version": text(row.get("plugin_version")) or "unknown",
            "repo": repo,
            "slice_id": slice_id,
            "tier": norm_tier(row.get("tier")),
            "pr": pr,
            "impl_combo": "forge-synced",
            "reviewer_combo": "forge-synced",
            "review_rounds": number(row.get("review_rounds")),
            "blockers_found": None,
            "blockers_confirmed": None,
            "first_push_green": green if isinstance(green, bool) else None,
            "ci_failure_class": "none",
            "escaped_defect": None,
            "escaped_defects": None,
            "dirty_conflict": None,
            "review_wait_min": None,
            "wall_clock_min": None,
            "total_claude_usd": number(row.get("total_claude_usd")),
            "conflict_files": [],
            "note": "",
        })
    return found


def show(value) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False))


def heading(title: str) -> None:
    print("\n=== %s ===" % title)


def sync_first() -> None:
    """Run sync-outcomes.sh for the default branch. When it fails, the report goes on with what there is."""
    base = default_base()
    complain("Syncing merged PRs against base '%s'..." % base)
    try:
        code = subprocess.call([os.path.join(SCRIPT_DIR, "sync-outcomes.sh"), base], stdout=2)
    except OSError:
        code = EX_ERROR
    if code:
        complain("WARN: sync-outcomes.sh failed; showing cached telemetry")


# --------------------------------------------------------------------------------------------------
# kpi
# --------------------------------------------------------------------------------------------------


def cmd_kpi(args: list) -> int:
    unknown = [arg for arg in args if arg not in ("--global", "--sync")]
    if unknown:
        raise Failure("Usage: kpi.sh [--global] [--sync]", EX_USAGE)
    if "--sync" in args:
        if git_line("rev-parse", "--git-common-dir"):
            sync_first()
        else:
            complain("WARN: --sync requires running inside a git repository; showing cached telemetry")

    reports = Reports("--global" in args)
    if not reports.is_global:
        scope = "REPO (%s)" % reports.repo
    else:
        scope = "GLOBAL (%s)" % reports.place if reports.place else "GLOBAL"
    names = ("runs", "outcomes", "synced_prs", "breaker_events", "ship_events")
    runs, outcomes, synced, events, ships = (reports.ledger(name).rows for name in names)
    recorded = recorded_outcomes(outcomes)
    counted = (("breaker_refusals", "refuse"), ("breaker_trips", "trip"), ("total_denials", "deny"), ("overrides", "override"))
    guardrails = {name: sum(row.get("event") == event for row in events) for name, event in counted}
    # What a gate has held back says nothing of the commands that the hook refuses.
    guardrails["hook_denials"] = sum(row.get("event") == "deny" and row.get("rule") not in GATE_RULES for row in events)

    print("=== CLAUDE RECEIPT METRICS [%s] ===" % scope)
    if runs:
        show(kpi_of_runs(runs, guardrails))
    else:
        print("NO_RUNS_YET")

    heading("SLICE DELIVERY OUTCOMES [%s]" % scope)
    delivered = recorded + derived_outcomes(synced, recorded)
    if delivered:
        show(kpi_of_outcomes(delivered))
    else:
        print("NO_OUTCOMES_YET")

    heading("FORGE SYNCED PR TRUTH [%s]" % scope)
    unsynced = reports.unsynced_shipped(ships, synced)
    if synced:
        show(kpi_of_synced(synced, unsynced))
    else:
        print("NO_SYNCED_PRS_YET")
        if unsynced:
            print("unsynced_shipped_prs=%d" % unsynced)

    if not runs and any(guardrails.values()):
        heading("GUARDRAIL METRICS [%s]" % scope)
        show(guardrails)
    return 0


def kpi_of_runs(runs: list, guardrails: dict) -> dict:
    def with_status(name: str) -> int:
        return sum(row.get("status") == name for row in runs)

    rereviews = [row for row in runs if row.get("role") == "rereview"]
    cached = sum(numbers(rereviews, "cache_read_tokens"))
    asked = cached + sum(numbers(rereviews, "cache_creation_tokens")) + sum(numbers(rereviews, "input_tokens"))
    costs = by_session(runs, cost_of)
    return {
        "total_runs": len(runs),
        "unique_sessions": len(costs),
        "ok_runs": with_status("ok"),
        "refused_runs": with_status("refused"),
        "wrong_model_runs": with_status("wrong_model"),
        "tree_modified_runs": with_status("tree_modified"),
        "confirmed_finding_pct": confirmed_pct(runs),
        "total_cost_usd": usd(sum(costs)),
        # There to be looked at, and no target: a run is not worse for having cost more.
        "informational": {"rereview_cache_hit_pct": percent(cached, asked)},
        "guardrails": guardrails,
    }


def kpi_of_outcomes(outcomes: list) -> dict:
    conflicts = [row.get("dirty_conflict") for row in outcomes]
    timed = that_know(outcomes, "wall_clock_min", "review_wait_min")
    priced = that_know(outcomes, "blockers_confirmed", "total_claude_usd")
    confirmed, spent = sum(numbers(priced, "blockers_confirmed")), sum(numbers(priced, "total_claude_usd"))
    return {
        "total_slices": len(outcomes),
        "first_push_green_pct": pct_true(row.get("first_push_green") for row in outcomes),
        "escaped_defects": sum(map(is_escape, outcomes)),
        "dirty_conflict_pct": pct_true(conflicts),
        "review_wait_pct": percent(sum(numbers(timed, "review_wait_min")), sum(numbers(timed, "wall_clock_min"))),
        "informational": {
            "avg_review_rounds": mean(numbers(outcomes, "review_rounds"), 100),
            "cost_per_confirmed_blocker_usd": usd(spent / confirmed) if confirmed else None,
        },
    }


def kpi_of_synced(synced: list, unsynced: int) -> dict:
    greens = [row.get("first_push_green_inferred") for row in synced]
    holds = numbers(synced, "ship_holds")
    return {
        "synced_prs": len(synced),
        "unknown_first_push_prs": greens.count(None),
        "first_push_green_inferred_pct": pct_true(greens),
        "avg_commits_per_pr": mean(numbers(synced, "commits_count"), 100),
        "total_ship_holds": tidy(sum(holds)) if holds else None,
        "total_claude_usd": usd(sum(numbers(synced, "total_claude_usd"))),
        "unsynced_shipped_prs": unsynced,
    }


# --------------------------------------------------------------------------------------------------
# retro
# --------------------------------------------------------------------------------------------------

RETRO_USAGE = "Usage: retro.sh [--global] [--sync] [--strict] [--compare-versions OLD NEW]"
NO_OUTCOMES = "NO_OUTCOMES_RECORDED"
NO_RUNS = "NO_RUNS_RECORDED"


def cmd_retro(args: list) -> int:
    is_global = do_sync = is_strict = False
    old = new = ""
    rest = list(args)
    while rest:
        arg = rest.pop(0)
        if arg == "--global":
            is_global = True
        elif arg == "--sync":
            do_sync = True
        elif arg == "--strict":
            is_strict = True
        elif arg == "--compare-versions" and len(rest) >= 2:
            old, new = rest.pop(0), rest.pop(0)
        else:
            raise Failure(RETRO_USAGE, EX_USAGE)
    if do_sync:
        if not state_dir() and "AHOO_SWARM_STATE_DIR" not in os.environ:
            complain("WARN: --sync needs AHOO_SWARM_STATE_DIR or HOME; showing cached telemetry")
        elif git_line("rev-parse", "--git-common-dir"):
            sync_first()
        else:
            complain("WARN: --sync requires running inside a git repository; showing cached telemetry")

    reports = Reports(is_global)
    names = ("outcomes", "runs", "synced_prs", "breaker_events", "ship_events")
    outcome_ledger, run_ledger, synced_ledger, breaker_ledger, ship_ledger = (reports.ledger(name) for name in names)
    runs, synced = run_ledger.rows, synced_ledger.rows
    recorded = recorded_outcomes(outcome_ledger.rows)  # in the order in which they were recorded
    delivered = recorded + derived_outcomes(synced, recorded)
    now = time.time()
    watched, rework = in_alert_window(runs, now), rework_alerts(delivered, breaker_ledger.rows, now)

    line = "=" * 60
    print("%s\n  EMPIRICAL SELF-ITERATION RETROSPECTIVE [%s]\n%s" % (line, "GLOBAL" if is_global else "REPO (%s)" % reports.repo, line))

    heading("0. ANOMALY & IMMEDIATE SELF-CORRECTION TRIGGERS")
    unsynced = reports.unsynced_shipped(ship_ledger.rows, synced)
    anomalies = 0
    if recorded or any(row.get("first_push_green_inferred") is not None for row in synced):
        alerts = outcome_alerts(recorded, synced)
        show(dict(alerts, unsynced_shipped_prs=unsynced))
        anomalies += alerts["escaped_defects_alert"] + alerts["low_first_push_green_alert"] + bool(alerts["recurring_gate_escapes"])
    else:
        print(NO_OUTCOMES)
    if runs:
        alerts = run_alerts(runs, watched)
        show(alerts)
        # low_cache_hit_info is about cost alone, so it is no anomaly.
        anomalies += alerts["wrong_model_alert"] + alerts["tree_modified_alert"] + alerts["scope_violation_alert"]
    if delivered or breaker_ledger.rows:
        show(rework)
        anomalies += rework["rework_churn_alert"]
    print("anomalies_detected=%d" % anomalies)
    print("unsynced_shipped_prs=%d" % unsynced)

    heading("0B. CIRCUIT BREAKER EVENTS (BY RULE)")
    if breaker_ledger.broken:
        print("BREAKER_EVENTS_UNREADABLE (%s)" % breaker_ledger.path)
    elif breaker_ledger.rows:
        show(events_by_rule(breaker_ledger.rows))
    else:
        print("NO_BREAKER_EVENTS_RECORDED")

    # A baseline is no outcome that somebody has recorded, so it takes no slice off this list.
    waiting = unrecorded_slices(runs, recorded, is_global)
    if waiting:
        heading("0C. UNRECORDED APPROVED SLICES")
        show(waiting[:LISTED_SLICES])
        # record-outcome.sh reads the runs of the repository that it is run in.
        where = " inside each slice's repo directory" if is_global else ""
        hint = "Hint: run record-outcome.sh -s <slice_id> -T <tier> -B <branch> -c <impl_combo> -r <reviewer_combo>%s to record each slice outcome." % where
        if len(waiting) > LISTED_SLICES:
            hint += " Showing %d most recent of %d unrecorded slices." % (LISTED_SLICES, len(waiting))
        print(hint)

    def section(title: str, rows: list, found, nothing: str) -> None:
        heading(title)
        if rows:
            show(found(rows))
        else:
            print(nothing)

    section("1. STRATIFIED IMPLEMENTATION A/B (tier x impl_combo)", delivered, by_implementer, NO_OUTCOMES)
    section("2. STRATIFIED REVIEWER A/B (tier x reviewer_combo)", delivered, by_reviewer, NO_OUTCOMES)
    section("3. RECURRING CONFLICT HOTSPOT FILES (>= 2 => NEW BUCKET)", recorded, conflict_files, NO_OUTCOMES)
    priced = with_deltas(runs)
    section("4. PER-ROLE COST P50 / P95 (DELTA & SESSION)", priced, by_role, NO_RUNS)
    section("4B. PER-MODEL x ROLE BREAKDOWN", priced, by_model, NO_RUNS)
    section("4C. FORGE SYNCED PR TRUTH (OBJECTIVE)", synced, by_tier, "NO_SYNCED_PRS_RECORDED")
    if not synced and not do_sync:
        print("Hint: run retro.sh --sync (or sync-outcomes.sh) to populate forge PR truth.")
    if old and new:
        # Whether a version stays is decided by what somebody has looked at, so a baseline does not vote.
        section("5. CANARY VERSION COMPARISON (%s vs %s)" % (old, new), recorded, lambda rows: compare_versions(rows, old, new), NO_OUTCOMES)

    if not is_strict:
        return 0
    # Both ledgers are looked at, and what the other rows say as well, before this fails.
    breaches = strict_faults("outcomes.jsonl", outcome_ledger) + strict_faults("runs.jsonl", run_ledger)
    escaped, untrusted = unresolved_escapes(recorded), sum(map(is_untrusted, watched))
    if escaped or untrusted:
        breaches.append(
            "%d unresolved escaped defect(s) in all outcomes, %d wrong_model/tree_modified run(s) in the last %d runs or 24h"
            % (escaped, untrusted, ALERT_RUNS)
        )
    # Rework churn is an anomaly to be looked at, and no breach: many rounds may be what a hard change has needed.
    for breach in breaches:
        complain("STRICT_BREACH: " + breach)
    return EX_ERROR if breaches else 0


def strict_faults(name: str, ledger: Ledger) -> list:
    """That nobody knows what the lines of a ledger were that were left out."""
    if ledger.broken:
        return ["%s holds nothing that can be read, so nobody can tell what it would say (%s)" % (name, ledger.path)]
    if ledger.skipped:
        return ["%s holds %d malformed line(s), and nobody can tell what they would say (%s)" % (name, ledger.skipped, ledger.path)]
    return []


def in_alert_window(rows: list, now: float) -> list:
    """The last runs or events, and all of the last day: a busy day pushes no bad one out of sight."""

    def is_recent(row: dict) -> bool:
        when = parse_ts(row.get("ts"))
        return when is not None and now - when <= ALERT_SEC

    first = max(0, len(rows) - ALERT_RUNS)
    return [row for idx, row in enumerate(rows) if idx >= first or is_recent(row)]


def rework_alerts(delivered: list, events: list, now: float) -> dict:
    """Whether the work goes round in circles: slices that took many reviews, or implement runs that got nowhere."""
    latest = sorted(delivered, key=lambda row: text(row.get("ts")))[-CHURN_OUTCOMES:]
    high_rounds = [row for row in latest if (number(row.get("review_rounds")) or 0) >= CHURN_ROUNDS]
    watched = in_alert_window([event for event in events if event.get("event") != "test"], now)
    stall_trips = sum(event.get("event") == "trip" and event.get("rule") == "implement_stall" for event in watched)
    return {
        "rework_churn_alert": bool(high_rounds or stall_trips),
        "high_review_rounds_count": len(high_rounds),
        "high_review_rounds": [
            {
                "repo": text(row.get("repo")), "slice_id": text(row.get("slice_id")), "pr": row.get("pr"),
                "review_rounds": row.get("review_rounds"),
            }
            for row in high_rounds[-10:]
        ],
        "implement_stall_trips": stall_trips,
    }


def unresolved_escapes(recorded: list) -> int:
    """How many escapes have no later outcome of the same slice that says what has settled them. An outcome settles what came
    before it, and not what it reports itself."""

    def key(row: dict) -> tuple:
        return (text(row.get("repo")), text(row.get("slice_id")))

    settled_at = {key(row): idx for idx, row in enumerate(recorded) if text(row.get("escape_resolution")).strip()}
    return sum(is_escape(row) and idx >= settled_at.get(key(row), -1) for idx, row in enumerate(recorded))


def outcome_alerts(recorded: list, synced: list) -> dict:
    # By the time of the merge: a sync appends the PRs as the forge lists them, which is the newest one first.
    merged = sorted((row for row in synced if row.get("first_push_green_inferred") is not None), key=lambda row: text(row.get("ts")))
    known = [row["first_push_green_inferred"] for row in merged]
    source = "synced_prs"
    if not known:
        source = "outcomes"
        known = [row["first_push_green"] for row in recorded if row.get("first_push_green") is not None]
    green = pct_true(known[-RECENT_PUSHES:])
    recent = recorded[-RECENT_OUTCOMES:]
    classes = {}
    for row in recent:
        found = row.get("ci_failure_class")
        if row.get("first_push_green") is False and found not in ("none", "flake", "main_regression"):
            name = found if isinstance(found, str) else None
            classes[name] = classes.get(name, 0) + 1
    unresolved = unresolved_escapes(recorded)
    return {
        "escaped_defects_alert": unresolved > 0,
        "unresolved_escapes": unresolved,
        "escaped_defects_count": sum(map(is_escape, recorded)),
        "escaped_defects_recent_count": sum(map(is_escape, recent)),
        "first_push_green_source": source,
        "last10_first_push_green_pct": green,
        "low_first_push_green_alert": len(known) >= 5 and green < 90,
        "recurring_gate_escapes": [{"class": name, "count": classes[name]} for name in sorted(classes, key=text) if classes[name] >= 2],
    }


def run_alerts(runs: list, watched: list) -> dict:
    rereviews = [row for row in runs if row.get("role") == "rereview"]
    expired = [row for row in rereviews if (number(row.get("resume_gap_sec")) or 0) > CACHE_TTL_SEC]
    hits = numbers((row for row in rereviews if (number(row.get("resume_gap_sec")) or 0) <= CACHE_TTL_SEC), "cache_hit_pct")
    hit_pct = mean(hits, 10)
    return {
        "wrong_model_alert": any(row.get("status") == "wrong_model" for row in watched),
        "tree_modified_alert": any(row.get("status") == "tree_modified" for row in watched),
        "scope_violation_alert": any(row.get("status") == "scope_violation" or row.get("scope_violated") is True for row in watched),
        "rereview_avg_cache_hit_pct": hit_pct,
        "rereview_expired_ttl_runs": len(expired),
        "low_cache_hit_info": hit_pct is not None and hit_pct < 65,
    }


def events_by_rule(events: list) -> list:
    counted = (("trips", "trip"), ("refusals", "refuse"), ("denials", "deny"), ("overrides", "override"), ("clears", "clear"), ("arms", "arm"), ("stale", "stale"))

    def rule_of(row: dict) -> str:
        return row["rule"] if isinstance(row.get("rule"), str) else UNSPECIFIED

    found = []
    # A gate run ("test") is no transition of a breaker.
    for rows in grouped((row for row in events if row.get("event") != "test"), rule_of):
        counts = {name: sum(row.get("event") == event for row in rows) for name, event in counted}
        found.append(dict({"rule": rule_of(rows[0])}, **counts, total=len(rows)))
    return sorted(found, key=lambda row: -row["total"])  # as many each: by name, as they are


def unrecorded_slices(runs: list, recorded: list, is_global: bool) -> list:
    """Slices whose latest review approved them without an open blocker, and that have no outcome; the latest one first."""

    def key(row: dict, slice_id: str) -> tuple:
        # Slice names are unique within a repository only.
        return (text(row.get("repo")), slice_id) if is_global else (slice_id,)

    done = {key(row, text(row.get("slice_id"))) for row in recorded}
    # A review of any other status (wrong_model, tree_modified, timeout) says nothing about the slice.
    reviews = [row for row in runs if row.get("role") in REVIEW_ROLES and row.get("status") == "ok" and slice_of(row)]
    found = []
    for rows in grouped(reviews, lambda row: key(row, slice_of(row))):
        rows.sort(key=lambda row: text(row.get("ts")))  # of the same time: as the ledger has them
        last = rows[-1]
        is_open = last.get("open_blocking") is not None and number(last["open_blocking"]) != 0
        if last.get("verdict") != "approved" or is_open or key(last, slice_of(last)) in done:
            continue
        found.append({
            "repo": last_named(text(row.get("repo")) for row in rows),
            "slice_id": slice_of(last),
            "tier": last_named(map(tier_of, rows)) or UNSPECIFIED,
            "branch": last_named(text(row.get("branch")) for row in rows),
            "last_ts": text(last.get("ts")),
        })
    found.sort(key=lambda row: (row["repo"], row["slice_id"]))
    found.sort(key=lambda row: row["last_ts"], reverse=True)  # which keeps the order of those of the same time
    return found


def count_review_rounds(runs: list) -> int:
    """How many states of the code the finished reviews among these runs have judged. Those of one tree are one round, in
    whatever order they came in, and one that names no tree stands for itself."""
    judged = [row for row in runs if row.get("role") in REVIEW_ROLES and row.get("status") == "ok"]
    return len({text(row.get("tree")) if TREE.match(text(row.get("tree"))) else idx for idx, row in enumerate(judged)})


def by_implementer(outcomes: list) -> list:
    return [
        {
            "tier": norm_tier(rows[0].get("tier")),
            "combo": rows[0].get("impl_combo"),
            "slices": len(rows),
            "first_push_green_pct": pct_true(row.get("first_push_green") for row in rows),
            "avg_review_rounds": mean(numbers(rows, "review_rounds"), 100),
            "escaped_defects": sum(map(is_escape, rows)),
            "avg_wall_min": mean(numbers(rows, "wall_clock_min"), 10),
            "avg_claude_usd": mean(numbers(rows, "total_claude_usd"), 100),
        }
        for rows in grouped(outcomes, lambda row: (norm_tier(row.get("tier")), text(row.get("impl_combo"))))
    ]


def by_reviewer(outcomes: list) -> list:
    def total(rows: list, field: str):
        known = numbers(rows, field)
        return tidy(sum(known)) if known else None

    return [
        {
            "tier": norm_tier(rows[0].get("tier")),
            "reviewer": rows[0].get("reviewer_combo"),
            "slices": len(rows),
            "blockers_confirmed": total(rows, "blockers_confirmed"),
            "blockers_found": total(rows, "blockers_found"),
            "escaped_defects": sum(map(is_escape, rows)),
            "first_push_green_pct": pct_true(row.get("first_push_green") for row in rows),
        }
        for rows in grouped(outcomes, lambda row: (norm_tier(row.get("tier")), text(row.get("reviewer_combo"))))
    ]


def conflict_files(outcomes: list) -> list:
    counts = {}
    for row in outcomes:
        files = row.get("conflict_files")
        if row.get("dirty_conflict") is True and isinstance(files, list):
            for name in filter(text, files):
                counts[name] = counts.get(name, 0) + 1
    return [
        {"file": name, "conflicts": counts[name], "promote_to_hotspot_bucket": counts[name] >= 2}
        for name in sorted(counts, key=lambda name: (-counts[name], name))
    ]


def percentile(values: list, share: int):
    ordered = sorted(values)
    return ordered[max(math.ceil(len(ordered) * share / 100), 1) - 1]


def by_role(priced: list) -> list:
    found = []
    for rows in grouped(priced, lambda row: text(row.get("role"))):
        deltas = [row["_delta_cost_usd"] for row in rows]
        sessions = by_session(rows, cost_of)
        found.append({
            "role": rows[0].get("role"),
            "runs": len(rows),
            "sessions": len(sessions),
            "delta_p50_usd": usd(percentile(deltas, 50)),
            "delta_p95_usd": usd(percentile(deltas, 95)),
            "session_p95_usd": usd(percentile(sessions, 95)),
        })
    return found


def by_model(priced: list) -> list:
    return [
        {
            "role": rows[0].get("role"),
            "model": rows[0].get("model"),
            "runs": len(rows),
            "sessions": len(by_session(rows, cost_of)),
            "avg_dur_s": half_up(sum(numbers(rows, "duration_ms")) / len(rows) / 1000),
            "avg_thinking_tokens": half_up(sum(numbers(rows, "thinking_tokens")) / len(rows)),
            "avg_delta_usd": usd(sum(row["_delta_cost_usd"] for row in rows) / len(rows)),
            "confirmed_finding_pct": confirmed_pct(rows),
        }
        for rows in grouped(priced, lambda row: (text(row.get("role")), text(row.get("model"))))
    ]


def by_tier(synced: list) -> list:
    found = []
    for rows in grouped(synced, lambda row: norm_tier(row.get("tier"))):
        greens = [row.get("first_push_green_inferred") for row in rows]
        found.append({
            "tier": norm_tier(rows[0].get("tier")),
            "merged_prs": len(rows),
            "unknown_first_push_prs": greens.count(None),
            "first_push_green_inferred_pct": pct_true(greens),
            "avg_commits": mean(numbers(rows, "commits_count"), 100),
            "avg_review_rounds": mean(numbers(rows, "review_rounds"), 100),
            "avg_claude_usd": mean(numbers(rows, "total_claude_usd"), 100),
        })
    return found


def compare_versions(recorded: list, old: str, new: str) -> dict:
    def summary(version: str) -> dict:
        rows = [row for row in recorded if row.get("plugin_version") == version]
        # Several outcomes of one slice are one slice. The name of a slice is unique within its repository only, and a row
        # without one stands for itself.
        slices = {(text(row.get("repo")), text(row.get("slice_id"))) if text(row.get("slice_id")) else idx for idx, row in enumerate(rows)}
        return {
            "slices": len(slices),
            "escaped_defects": sum(map(is_escape, rows)),
            "first_push_green_pct": pct_true(row.get("first_push_green") for row in rows),
            "avg_review_rounds": mean(numbers(rows, "review_rounds"), 100),
            "avg_claude_usd": mean(numbers(rows, "total_claude_usd"), 100),
        }

    baseline, canary = summary(old), summary(new)
    before, after = baseline["first_push_green_pct"], canary["first_push_green_pct"]
    if canary["escaped_defects"] > 0:
        verdict = "ROLLBACK_RECOMMENDED (Tier 0 safety floor breached: escaped_defects > 0)"
    elif canary["slices"] < CANARY_SLICES:
        verdict = "INSUFFICIENT_DATA (need >=10 canary slices)"
    elif before is None or after is None:
        verdict = "INSUFFICIENT_DATA (need known first_push_green for baseline and canary)"
    elif before - after > 5:
        verdict = "ROLLBACK_RECOMMENDED (Tier 1 regression: first_push_green_pct dropped >5 pp)"
    else:
        verdict = "PROMOTE_ELIGIBLE (passes lexicographic quality-first checks)"
    return {"baseline_version": old, "canary_version": new, "baseline": baseline, "canary": canary, "verdict": verdict}


# --------------------------------------------------------------------------------------------------
# sync: signals, the forge and the locks
# --------------------------------------------------------------------------------------------------

_held_back = {"depth": 0, "signal": 0}


def _on_signal(signum: int, _frame) -> None:
    if _held_back["depth"]:
        _held_back["signal"] = signum
    else:
        raise SystemExit(128 + signum)


def catch_signals() -> None:
    """Have a signal end the script by an exception, so that it stops what it has started."""
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        if signal.getsignal(signum) != signal.SIG_IGN:  # as under nohup
            signal.signal(signum, _on_signal)


@contextlib.contextmanager
def uninterrupted():
    """A signal waits until this block is through: it leaves no process that nobody knows of, and no half of a change."""
    _held_back["depth"] += 1
    try:
        yield
    finally:
        _held_back["depth"] -= 1
        if _held_back["signal"] and not _held_back["depth"]:
            signum, _held_back["signal"] = _held_back["signal"], 0
            raise SystemExit(128 + signum)


def _end_group(proc: subprocess.Popen) -> None:
    """Stop a process that leads a group of its own, and all others in it."""
    for signum in (signal.SIGTERM, signal.SIGKILL):
        end = time.monotonic() + STOP_PATIENCE
        while True:
            proc.poll()  # until then the group has a member in any case
            try:
                os.killpg(proc.pid, signum)
            except OSError:  # nobody is left
                return
            if time.monotonic() >= end:
                break
            time.sleep(0.02)
            signum = 0 if signum == signal.SIGTERM else signum  # ask once, and then only look


class Forge:
    """forge.sh, whose calls together may take until the deadline.

    One that is empty or was cut short says nothing and exits 0. That is no answer, and must not pass for one."""

    def __init__(self, timeout: float | None) -> None:
        self.timeout = timeout
        self.deadline = None if timeout is None else time.monotonic() + timeout

    def ask(self, *args: str) -> str:
        proc = None
        try:
            left = None if self.deadline is None else max(self.deadline - time.monotonic(), 0)
            with uninterrupted():
                # In a session of its own, so that what it starts can be stopped with it.
                proc = subprocess.Popen(["bash", FORGE_SH, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, start_new_session=True)
            found, _ = proc.communicate(timeout=left)
        except subprocess.TimeoutExpired:
            raise Failure("ERROR: the forge has not answered within %s s (forge.sh %s)" % (tidy(self.timeout), args[0]))
        finally:
            if proc is not None and proc.returncode is None:
                with uninterrupted():
                    _end_group(proc)
        if proc.returncode:  # it has said why
            raise Failure("", proc.returncode if proc.returncode > 0 else EX_ERROR)
        return found.decode("utf-8", "replace").rstrip("\n")

    def detect(self) -> str:
        said = self.ask("detect").strip()
        if said not in ("github", "gitea"):
            raise Failure("ERROR: %s has named neither github nor gitea as the forge; is the plugin installed completely?" % FORGE_SH)
        return said

    def merged_prs(self, name: str, base: str, limit: str) -> list:
        said = self.ask("list-merged-prs", name, base, limit)
        if not said.strip():  # without any merged PR it is `[]`
            raise Failure("ERROR: the forge has answered nothing instead of a list of merged PRs")
        try:
            prs = json.loads(said)
        except (ValueError, RecursionError):
            prs = {}
        prs = [] if prs is None else prs
        if not isinstance(prs, list) or not all(isinstance(pr, dict) and pr_number(pr.get("number")) for pr in prs):
            raise Failure("ERROR: the forge has answered something else than a list of merged PRs")
        return prs


def take_lock(path: str) -> int:
    """Lock this file, and return its descriptor: to close it, or to end in whatever way, gives the lock back.

    The file stays: whoever removed it could leave two processes with a lock each, one on the old file and one on a new one.
    """
    given = os.environ.get("AHOO_SWARM_SYNC_LOCK_TRIES", "")
    for attempt in range(int(given) if COUNT.match(given) and given != "0" else LOCK_TRIES):
        if attempt:
            time.sleep(LOCK_PAUSE)
        try:
            fd = _open_lock(path)
        except IsADirectoryError:
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            os.close(fd)
    raise Failure("ERROR: timed out waiting for lock: %s" % path)


def _open_lock(path: str) -> int:
    """Open a lock file. An older version has made a directory as its lock: a stale one gives way to the file."""
    try:
        return os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    except IsADirectoryError:
        with contextlib.suppress(FileNotFoundError):  # somebody else has removed it just now
            if time.time() - os.path.getmtime(path) < LOCK_STALE_SEC:
                raise
        shutil.rmtree(path, ignore_errors=True)
    return os.open(path, os.O_RDWR | os.O_CREAT, 0o666)


# --------------------------------------------------------------------------------------------------
# sync: which run belongs to which PR
# --------------------------------------------------------------------------------------------------
#
# A ship event that names a PR belongs to that PR only. The name of a branch can be used again, so an event of a branch
# counts only when it names no PR.
#
# A sync gives a run to at most one PR: the one that shipped its tree, else one of its branch, else one of its slice when no
# PR has its branch. It never belongs to a PR that shipped another slice or merged before the run.
# By branch a PR gets the runs up to its merge, so that rework after its SHIPPED event counts; while it has not merged, those
# up to that event. By slice alone it gets those up to its SHIPPED event (its merge when there is none), because a later run
# can be the start of a follow-up PR that has not shipped yet, and would be counted again there.
# Of several PRs the one that shipped first gets the run, also when another one merges first. Only a run that names no slice
# goes to a merged PR of its branch first.
#
# A row that is synced already does not learn that a run of it went to another PR, because that one shipped or merged only
# later (a run on a branch that no PR had, taken for a renamed one; a run that names no slice): --refresh corrects it when
# the limit covers that row. --refresh recomputes only the PRs that the forge lists; the other rows stay and keep their runs.


class Join:
    """The merged PRs of a forge, and every other PR that can own a run: those that are synced already, wait for their checks
    or have not merged. Without these their runs would go to another PR."""

    def __init__(self, forge: str, prs: list, ships: list, synced: list, is_refresh: bool) -> None:
        self.forge = forge
        merged = {pr_number(pr["number"]): pr for pr in prs}
        ships = [row for row in ships if forge_of(row, forge) == forge]
        rows = {pr_number(row.get("pr")): row for row in synced if forge_of(row) == forge}
        # --refresh recomputes the PRs that the forge lists, so it does not rely on their rows.
        rows = {pr: row for pr, row in rows.items() if pr and not (is_refresh and pr in merged)}
        shipped = {pr_number(row.get("pr")) for row in ships if row.get("event") == "SHIPPED"} - {0}
        named, unnamed = {}, {}  # the events by their PR, and those that name none by their branch
        for row in ships:
            if pr_number(row.get("pr")):
                named.setdefault(pr_number(row["pr"]), []).append(row)
            elif row.get("pr") is None and text(row.get("branch")):
                unnamed.setdefault(row["branch"], []).append(row)
        self.catalog = {}
        for pr in sorted({*merged, *rows, *shipped}):
            branch = text(merged[pr].get("headRefName")) if pr in merged else ""
            self.catalog[pr] = self._entry(pr, merged.get(pr), rows.get(pr), named.get(pr, []), unnamed.get(branch, []))
        self.by_tree, self.by_branch, self.by_slice = (self._by_name(field) for field in ("trees", "branches", "slices"))

    @staticmethod
    def _entry(pr: int, merged: dict | None, row: dict | None, named: list, unnamed: list) -> dict:
        row = row or {}
        # What the PR shipped. The holds and rejects among its events come before there is a PR, and never name one.
        shipped = named or unnamed
        slices = {slice_of(event) for event in shipped} - {""}
        times = [parse_ts(event.get("ts")) for event in shipped if event.get("event") == "SHIPPED"]
        times = [when for when in times if when is not None]
        merged_ts = parse_ts((merged or {}).get("mergedAt"))
        if merged_ts is None:
            merged_ts = parse_ts(row.get("ts"))
        branches = [(merged or {}).get("headRefName"), row.get("branch")] + [event.get("branch") for event in shipped]
        return {
            "pr": pr,
            "is_merged": merged is not None or bool(row),
            "shipped": shipped,
            "events": named + unnamed,
            "branches": set(map(text, branches)) - {""},
            "trees": {text(event.get("tree")) for event in shipped} - {""},
            "slices": slices or {text(row.get("slice_id"))} - {""},
            "merged_ts": merged_ts,
            "boundary_ts": max(times) if times else merged_ts,
        }

    def _by_name(self, field: str) -> dict:
        """The PRs by each of these names, so that a run does not have to look at every PR."""
        found = {}
        for entry in self.catalog.values():
            for name in entry[field]:
                found.setdefault(name, []).append(entry)
        return found

    def owner_of(self, run: dict) -> int:
        """The one PR that a run belongs to, or 0. A slice or a time that is missing rules nothing out."""
        slice_id, when, branch = slice_of(run), parse_ts(run.get("ts")), text(run.get("branch"))

        def is_compatible(entry: dict) -> bool:
            return not slice_id or not entry["slices"] or slice_id in entry["slices"]

        def is_by(entry: dict, field: str) -> bool:
            return when is None or entry[field] is None or when <= entry[field]

        def until_shipped(entry: dict) -> bool:
            return is_by(entry, "merged_ts") and is_by(entry, "boundary_ts")

        def earliest(entries: list) -> int:
            order = sorted(entries, key=lambda entry: (entry["boundary_ts"] is None, entry["boundary_ts"] or 0, entry["pr"]))
            return order[0]["pr"] if order else 0

        found = [entry for entry in self.by_tree.get(text(run.get("tree")), []) if is_compatible(entry) and is_by(entry, "merged_ts")]
        if found:
            return earliest(found)
        found = [
            entry
            for entry in self.by_branch.get(branch, [])
            if is_compatible(entry) and (is_by(entry, "merged_ts") if entry["merged_ts"] is not None else until_shipped(entry))
        ]
        if found:
            # Rather a PR that names the slice of the run; for a run without a slice, rather one that merged.
            rather = [entry for entry in found if (slice_id in entry["slices"] if slice_id else entry["is_merged"])]
            return earliest(rather or found)
        # On no branch, or on one that no PR has, because it was renamed. Not up to the merge: a run after SHIPPED can be the
        # start of a follow-up PR that has not shipped yet.
        if slice_id and branch not in self.by_branch:
            return earliest([entry for entry in self.by_slice.get(slice_id, []) if until_shipped(entry)])
        return 0


def is_unconcluded(check) -> bool:
    """Whether a check run (status, conclusion) or a commit status (state) is still to report its result."""
    if not isinstance(check, dict):
        return False
    return (
        text(check.get("status")).upper() in ("IN_PROGRESS", "QUEUED", "PENDING", "WAITING", "REQUESTED")
        or text(check.get("state")).upper() in ("PENDING", "EXPECTED")
        or (("conclusion" in check or "status" in check) and not text(check.get("conclusion")))
    )


def join_prs(join: Join, prs: list, runs: list, seen: set, repo: str, slug: str, now: float) -> tuple:
    """The new rows of synced_prs.jsonl, and how many PRs still wait for their checks."""
    runs_of = {}
    # The costs before the PRs: a session that was resumed for another PR costs each what its own runs have added.
    for run in with_deltas([row for row in runs if not is_synthetic(row)]):
        owner = join.owner_of(run)
        if owner:
            runs_of.setdefault(owner, []).append(run)

    rows, waiting = [], 0
    for pr in prs:
        number_of = pr_number(pr["number"])
        if number_of in seen:
            continue
        entry, own = join.catalog[number_of], runs_of.get(number_of, [])
        shipped, events = entry["shipped"], entry["events"]
        if not own and not events:
            continue
        checks = pr.get("statusCheckRollup")
        is_open = isinstance(checks, list) and any(map(is_unconcluded, checks))
        merged_ts = parse_ts(pr.get("mergedAt"))
        # A synced row is not recomputed, so it waits; but not for ever, and then its checks are unknown.
        if is_open and (merged_ts is None or now - merged_ts < PENDING_SEC):
            waiting += 1
            continue
        failed = None
        if isinstance(checks, list) and not is_open:
            failed = sum(isinstance(check, dict) and check.get("conclusion") in ("FAILURE", "TIMED_OUT") for check in checks)
        # An update is no first push: a PR that is known only from updates leaves open whether its first push was green.
        pushed = [text(event.get("sha")) for event in shipped if event.get("event") == "SHIPPED" and event.get("action") != "update"]
        first_sha = next(filter(None, pushed), "")
        is_first = bool(first_sha) and first_sha == pr.get("headRefOid")
        versions = [text(found[-1].get("plugin_version")) for found in (shipped, events, own) if found]
        rows.append({
            "ts": pr.get("mergedAt"),
            "repo": repo,
            "repo_slug": slug or None,
            "forge": join.forge,
            "pr": number_of,
            "branch": pr.get("headRefName"),
            "plugin_version": next(filter(None, versions), "unknown"),
            "slice_id": last_named(map(slice_of, shipped)) or last_named(map(slice_of, own)),
            "tier": last_named(map(tier_of, shipped)) or last_named(map(tier_of, own)) or UNSPECIFIED,
            "commits_count": len(pr["commits"]) if isinstance(pr.get("commits"), list) else None,
            "files_changed": len(pr["files"]) if isinstance(pr.get("files"), list) else None,
            "ship_holds": sum(event.get("event") == "HOLD" for event in events),
            "ship_rejects": sum(event.get("event") == "REJECT" for event in events),
            "claude_runs": len(own),
            "review_rounds": count_review_rounds(own),
            "total_claude_usd": usd(sum(run["_delta_cost_usd"] for run in own)),
            "ci_failed_checks": failed,
            "first_ship_sha_matched": is_first,
            "first_push_green_inferred": failed == 0 and is_first if first_sha and failed is not None else None,
        })
    return rows, waiting


# --------------------------------------------------------------------------------------------------
# sync
# --------------------------------------------------------------------------------------------------

SYNC_USAGE = "Usage: sync-outcomes.sh [--refresh] [--if-stale] [--timeout SEC] [base-branch] [limit=25]"


def cmd_sync(args: list) -> int:
    is_refresh = if_stale = False
    timeout, positional, rest = None, [], list(args)
    while rest:
        arg = rest.pop(0)
        if arg == "--refresh":
            is_refresh = True
        elif arg == "--if-stale":
            if_stale = True
        elif arg == "--timeout" and rest and AMOUNT.match(rest[0]) and float(rest[0]) > 0:
            timeout = min(float(rest.pop(0)), MAX_TIMEOUT)
        elif arg.startswith("-"):
            raise Failure(SYNC_USAGE, EX_USAGE)
        else:
            positional.append(arg)
    base, limit = [given or default for given, default in zip(positional + [""] * 2, ("main", "25"))]
    if len(positional) > 2 or not COUNT.match(limit) or limit == "0":
        raise Failure(SYNC_USAGE, EX_USAGE)

    gitdir = need_gitdir()
    place = telemetry_dir(gitdir)
    synced_file = os.path.join(place, "synced_prs.jsonl")
    if if_stale and not is_refresh and is_fresh(synced_file):
        print("SYNCED 0 new PRs (fresh)")
        return 0

    catch_signals()
    places = ledger_dirs(gitdir)
    for name in places:
        os.makedirs(name, exist_ok=True)
    forge = Forge(timeout)
    forge_name = forge.detect()
    slug = forge.ask("repo-slug", forge_name)
    prs = forge.merged_prs(forge_name, base, limit)

    locks = []
    try:
        # Always in this order, so that two syncs do not wait for each other.
        for name in places:
            locks.append(take_lock(os.path.join(name, ".synced_prs.lock")))
        runs, ships, synced = (need_rows(os.path.join(place, name + ".jsonl")) for name in ("runs", "ship_events", "synced_prs"))
        seen = set() if is_refresh else {pr_number(row.get("pr")) for row in synced if forge_of(row) == forge_name}
        join = Join(forge_name, prs, ships, synced, is_refresh)
        rows, waiting = join_prs(join, prs, runs, seen, repo_name(gitdir), slug, time.time())
        ledgers = [os.path.join(name, "synced_prs.jsonl") for name in places]
        with uninterrupted():
            if rows and is_refresh:
                replace_rows(ledgers, rows)
            elif rows:
                append_rows(ledgers, rows)
            elif os.path.isfile(synced_file):  # it is up to date as of now, for --if-stale
                with contextlib.suppress(OSError):
                    os.utime(synced_file)
    finally:
        for fd in locks:
            os.close(fd)

    note = "%d skipped pending checks" % waiting if waiting else ""
    if rows:
        print("SYNCED %d merged PR(s) -> %s%s" % (len(rows), synced_file, " (%s)" % note if note else ""))
    else:
        print("SYNCED 0 new PRs (%s)" % (note or "up to date"))
    return 0


def is_fresh(path: str) -> bool:
    """Whether the last sync was not long ago. A time ahead of the clock counts by its distance as well."""
    given = os.environ.get("AHOO_SWARM_SYNC_STALE_SEC", "")
    stale_sec = float(given) if AMOUNT.match(given) else SYNC_STALE_SEC
    try:
        return os.path.isfile(path) and abs(time.time() - os.path.getmtime(path)) < stale_sec
    except OSError:
        return False


def append_rows(ledgers: list, rows: list) -> None:
    # All before the first one: a row in one ledger alone would never get into the other.
    for path in ledgers:
        if os.path.exists(path) and not (os.path.isfile(path) and os.access(path, os.R_OK | os.W_OK)):
            raise Failure("ERROR: cannot append to %s" % path)
    for path in ledgers:
        append_lines(path, list(map(json_line, rows)))


def replace_rows(ledgers: list, rows: list) -> None:
    """Put the rows in the place of those of the same PRs. All others stay as they are, byte for byte: older PRs, those of
    other bases, forges and repositories. If one ledger cannot be read as a whole, none is touched."""
    forge, repo, slug = rows[0]["forge"], rows[0]["repo"], rows[0]["repo_slug"]
    renewed = {row["pr"] for row in rows}

    def is_same_repo(row: dict) -> bool:
        return row["repo_slug"] == slug if slug and row.get("repo_slug") else row.get("repo") == repo

    def kept(path: str, is_shared: bool) -> list:
        if not os.path.exists(path):
            return []
        try:
            with open(path, "rb") as f:
                lines = lines_of(f.read())
        except OSError:
            raise Failure("ERROR: cannot read %s" % path)
        found = []
        for line in lines:
            row = parse_object(line)
            if row is None:
                raise Failure("ERROR: malformed JSON in %s; left untouched" % path)
            is_old = forge_of(row) == forge and pr_number(row.get("pr")) in renewed
            if not is_old or (is_shared and not is_same_repo(row)):
                found.append(line)
        return found

    fresh = list(map(json_line, rows))
    texts = [(path, b"".join(line + b"\n" for line in kept(path, idx > 0) + fresh)) for idx, path in enumerate(ledgers)]
    prepared = []
    try:
        for path, data in texts:
            fd, temp = tempfile.mkstemp(prefix=".synced_prs.", dir=os.path.dirname(path))
            prepared.append((temp, path))
            with os.fdopen(fd, "wb") as f:
                f.write(data)
        while prepared:
            os.replace(*prepared[0])
            prepared.pop(0)
    finally:
        for temp, _ in prepared:
            with contextlib.suppress(OSError):
                os.unlink(temp)


# --------------------------------------------------------------------------------------------------
# record
# --------------------------------------------------------------------------------------------------

RECORD_USAGE = """\
Usage: record-outcome.sh -s SLICE -c COMBO -r REVIEWER [-T TIER] [-V VERSION] [-p PR] [-n ROUNDS] [-f BLOCKERS_FOUND] [-k BLOCKERS_CONFIRMED] [-g FIRST_PUSH_GREEN] [-x CI_CLASS] [-e ESCAPED] [-R ESCAPE_RESOLUTION] [-d DIRTY] [-w WAIT_MIN] [-m WALL_MIN] [-u USD] [-H HOTSPOTS_CSV] [-N NOTE] [-B BRANCH]
  -T TIER: T1-trivial | T2-localized | T3-cross-file | T4-high-risk | unspecified (default T2-localized)
  -c COMBO: neon-direct (T1 only) | neon+opus-xhigh | opus-arch+opus-xhigh
  -r REVIEWER: opus-xhigh | dual(opus-xhigh+neon-high) | neon-fallback | none
  -g, --first-push-green FIRST_PUSH_GREEN: true | false (default: unknown)
  -x CI_CLASS: none | flake | main_regression | <exact-gate-escape> (default none)
  -e, --escaped-defects ESCAPED: true | false | <number of escaped defects> (default: unknown)
  -R ESCAPE_RESOLUTION: what has settled the escaped defects recorded for SLICE before, such as "fixed in PR #99";
     until then retro.sh --strict fails
  -d DIRTY: true | false (default false)
  -w WAIT_MIN: minutes spent waiting for review (default 0); with any other value pass -m WALL_MIN too, because an
     omitted -m is the run time of Claude only, without the wait
  -n, -f, -m, -u: when omitted, computed from the runs of SLICE in telemetry/runs.jsonl (without any: 1, 0, 0, 0)
  -B BRANCH: for these, also count the runs on BRANCH that name no slice, neither in slice_id nor in
     circuit_breaker.routing.slice_id"""
RECORD_FLAGS = "scrTVpnfkgxeRdwmuHNB"
RECORD_LONG = {"--first-push-green": "g", "--escaped-defects": "e"}
BOOLS = {"true": True, "false": False}


def record_flags(args: list) -> dict:
    """What was given for each flag, the last one if it is there twice. Every flag takes a value, which may look like another
    flag, and nothing but flags and their values is expected."""
    given, rest = {}, list(args)
    while rest:
        arg = rest.pop(0)
        if arg.startswith("--"):
            name, is_attached, value = arg.partition("=")
            flag = RECORD_LONG.get(name, "")
        else:
            flag, value = (arg[1:2], arg[2:]) if arg.startswith("-") else ("", "")
            is_attached = value
        if not flag or flag not in RECORD_FLAGS or not (is_attached or rest):
            raise Failure(RECORD_USAGE, EX_USAGE)
        given[flag] = value if is_attached else rest.pop(0)
    return given


def metrics_of(runs: list, slice_id: str, branch: str) -> dict:
    """What the runs of a slice say of its outcome. With a branch, those on it that name no slice are its runs as well.
    A field that is missing keeps its default."""
    own = [
        row
        for row in with_deltas([row for row in runs if not is_synthetic(row)])
        if slice_of(row) == slice_id or (branch and not slice_of(row) and text(row.get("branch")) == branch)
    ]
    reviews = [row for row in own if row.get("role") in REVIEW_ROLES]
    found = {
        "total_claude_usd": usd(sum(row["_delta_cost_usd"] for row in own)),
        "wall_clock_min": tidy(half_up(sum(numbers(own, "duration_ms")) * 10 / 60000) / 10),
        # The rounds of a resumed session repeat what it reported before: it counts with its maximum.
        "blockers_found": tidy(sum(by_session(reviews, lambda row: number(row.get("open_blocking")) or 0))),
    }
    rounds = count_review_rounds(reviews)
    if rounds:
        found["review_rounds"] = rounds
    return found


def cmd_record(args: list) -> int:
    given = record_flags(args)
    slice_id, combo, reviewer = (given.get(flag, "") for flag in "scr")
    if not (slice_id and combo and reviewer):
        raise Failure(RECORD_USAGE, EX_USAGE)

    # Everything is looked at before anything is written.
    def refuse(flag: str, what: str) -> None:
        raise Failure("ERROR: -%s takes %s, not '%s'\n%s" % (flag, what, given[flag], RECORD_USAGE), EX_USAGE)

    def count(flag: str, default: int) -> int:
        if flag in given and not COUNT.match(given[flag]):
            refuse(flag, "a non-negative integer")
        return int(given.get(flag, default))

    def amount(flag: str):
        if flag in given and not AMOUNT.match(given[flag]):
            refuse(flag, "a non-negative number")
        return tidy(float(given.get(flag, 0)))

    def flagged(flag: str, default):
        if flag in given and given[flag] not in BOOLS:
            refuse(flag, "true or false")
        return BOOLS[given[flag]] if flag in given else default

    tier = given.get("T", "T2-localized")
    if tier not in TIERS + (UNSPECIFIED,):
        refuse("T", "%s or %s" % (", ".join(TIERS), UNSPECIFIED))
    pr, rounds, found, confirmed = count("p", 0), count("n", 1), count("f", 0), count("k", 0)
    is_dirty = flagged("d", False)
    wait_min, wall_min, spent = amount("w"), amount("m"), amount("u")
    is_green = flagged("g", None)  # when nobody has said, it is unknown
    escaped = None
    if "e" in given:
        if given["e"] in BOOLS:
            escaped = int(BOOLS[given["e"]])
        elif COUNT.match(given["e"]):
            escaped = int(given["e"])
        else:
            refuse("e", "true, false or a non-negative integer")

    gitdir = need_gitdir()
    place, places = telemetry_dir(gitdir), ledger_dirs(gitdir)
    for name in places:
        os.makedirs(name, exist_ok=True)

    # The metrics that were omitted come from the runs of the slice. A flag that was passed always wins.
    measured = {"total_claude_usd": spent, "wall_clock_min": wall_min, "review_rounds": rounds, "blockers_found": found}
    passed = {name for name, flag in (("total_claude_usd", "u"), ("wall_clock_min", "m"), ("review_rounds", "n"), ("blockers_found", "f")) if flag in given}
    if len(passed) < len(measured):
        runs = Ledger(os.path.join(place, "runs.jsonl")).rows
        measured.update((name, value) for name, value in metrics_of(runs, slice_id, given.get("B", "")).items() if name not in passed)

    version = given.get("V") or plugin_version()
    row = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "plugin_version": version,
        "repo": repo_name(gitdir),
        "slice_id": slice_id,
        "tier": tier,
        "pr": pr,
        "impl_combo": combo,
        "reviewer_combo": reviewer,
        "review_rounds": measured["review_rounds"],
        "blockers_found": measured["blockers_found"],
        "blockers_confirmed": confirmed,
        "first_push_green": is_green,
        "ci_failure_class": given.get("x", "none"),
        "escaped_defect": None if escaped is None else escaped > 0,
        "escaped_defects": escaped,
        "dirty_conflict": is_dirty,
        "review_wait_min": wait_min,
        "wall_clock_min": measured["wall_clock_min"],
        "total_claude_usd": measured["total_claude_usd"],
        "conflict_files": [name for name in re.split(r"[,\n]", given.get("H", "")) if name],
        "note": given.get("N", ""),
    }
    if given.get("R"):
        row["escape_resolution"] = given["R"]
    for name in places:
        append_lines(os.path.join(name, "outcomes.jsonl"), [json_line(row)])
    print("RECORDED %s (tier=%s, v=%s) -> %s" % (slice_id, tier, version, os.path.join(place, "outcomes.jsonl")))

    if "m" not in given and wait_min > row["wall_clock_min"]:
        complain(
            "WARN: -w %s exceeds the auto-filled wall_clock_min %s, which is the run time of Claude without the wait; "
            "pass -m <wall_min> with -w" % (wait_min, row["wall_clock_min"])
        )
    # A broken base holds the pushes of every lane, so arming it stays a decision of the coordinator: only say how.
    if row["ci_failure_class"] == "main_regression" and not os.path.isfile(os.path.join(gitdir, "collab/main-broken.json")):
        base = default_base()
        sha = git_line("rev-parse", "--short", "origin/" + base) or git_line("rev-parse", "--short", "HEAD") or "<sha>"
        complain(
            "NOTE: main-broken.json is not armed (not auto-armed by record-outcome.sh). To hold pushes until fixed, run:\n"
            '  python3 -B -I -S "%s" main-broken arm --base "%s" --sha "%s" --symptom "<symptom>" --owner "<owner>"' % (BREAKER_PY, base, sha)
        )
    return 0


# --------------------------------------------------------------------------------------------------


COMMANDS = {"kpi": cmd_kpi, "retro": cmd_retro, "sync": cmd_sync, "record": cmd_record}


def main(args: list) -> int:
    for stream in (sys.stdout, sys.stderr):  # whatever the locale is
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        if not args or args[0] not in COMMANDS:
            raise Failure("Usage: telemetry.py kpi|retro|sync|record [args]", EX_USAGE)
        code = COMMANDS[args[0]](args[1:])
        sys.stdout.flush()
        return code
    except Failure as failure:
        if failure.text:
            complain(failure.text)
        return failure.code
    except KeyboardInterrupt:
        return 128 + signal.SIGINT
    except BrokenPipeError:  # nobody reads the report any more
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return EX_ERROR
    except OSError as exc:
        complain("ERROR: %s" % exc)
        return EX_ERROR


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
