from __future__ import annotations
# What a dashboard shows of a repository (`cofleet.py dashboard`): its lanes, the runs that go on, what waits for somebody, what was spent and how
# the last runs went. It only reads: it makes no directory, no lock file and no receipt, and asks no backend. Nothing here releases a change either,
# that is for `verify` alone.

import contextlib
import functools
import os

from cofleet import base, gitio, outcome, policy, receipts, retro, runs, status, work_ops
from cofleet.base import SwarmError

SCHEMA, LIVE_SCHEMA = "cofleet/dashboard-v1", "cofleet/dashboard-live-v1"
MAX_BRANCH_SCANS = 20  # branches without a worktree that one call looks at, for each of them takes many calls of git
# What waits for somebody, the most urgent first: for as long as one of the first is there, nobody can go by the rest.
DECISIONS = ("corrupt_receipt", "main_broken", "crashed_run", "escalate_human", "stalled_run", "unknown_lane", "coverage_gap", "ready_to_ship")
ASKED = {"escalate_human": "escalate_human", "inspect_coverage_gap": "coverage_gap", "ready_to_ship": "ready_to_ship"}  # which steps are for a person
# The holds behind the reason of such a step, when that is not the code of the hold itself. Of several the first that is there comes first.
BEHIND = {
    "no_base_gates": ("gates_missing",), "dispute_impasse": ("open_blocking",),
    "independent_reviewer_unavailable": ("partial_review", "review_missing", "second_family_missing"),
}
MARKS = {"gates": lambda name: name if name == "*" else status._mark("gate", name)}  # what stands for a name with --redact; "*" is none
# Where a lane stands, by the first step that has to be taken.
STAGES = {
    "inspect_corrupt_receipt": "blocked", "resolve_main_broken": "blocked", "escalate_human": "blocked", "inspect_coverage_gap": "blocked",
    "inspect_worktree": "editing", "run_architect": "design", "fix_findings": "rework", "stop_the_line_rework": "rework", "fix_gate": "rework",
    "resolve_conflict": "rework", "run_review": "review", "run_delta": "review", "run_dispute_round": "review", "run_gate": "gates",
    "wait_active_run": "running", "ready_to_ship": "ready",
}
# Only what is named in these lists is taken over. So what somebody adds elsewhere one day is not shown before they have thought of --redact.
LANE_KEYS = (
    "path", "branch", "worktree_id", "head_sha", "detached", "bare", "missing", "error", "target_ref", "inferred_base", "ahead", "holds",
    "blocking_trees", "rework_limit", "changed_paths", "active_implement_lock", "next_actions",
)
RUN_KEYS = (
    "run_id", "kind", "state", "source", "backend", "mode", "scope", "worktree_id", "head_sha", "started_ns", "last_output_ns", "elapsed_sec", "quiet_sec",
)
FINDING_KEYS, ANOMALY_KEYS = ("uid", "severity", "family"), ("code", "severity", "count", "value")
SECTIONS = ("main_broken", "unmerged_shipped", "overlaps", "uncompared", "corrupt_receipts")


@contextlib.contextmanager
def hidden(redact: bool):
    """With `redact` an error comes out with its code alone: its text may name a path, a branch or a repository, and nobody can tell for each one."""
    try:
        yield
    except Exception as error:
        if not redact:
            raise
        code = error.code if isinstance(error, SwarmError) else "internal"
        raise SwarmError(code, "what went wrong is hidden by --redact; the same call without it tells") from None


# What lies on disk


def _read(store: receipts.Store) -> status.Loaded:
    """All of it below one shared lock: nobody writes a receipt meanwhile, so no run is there twice, or not at all. A run puts into its record how it has
    ended before it lets go of its lock, so the records are read after the locks. What could not be read of the designs is passed on as it is:
    whoever read them once more later would do so without the lock."""
    corrupt, bad_links = [], []
    with store.shared_locked():
        ledger, delivery = store.load(is_locked=True), outcome.load_delivery(store, is_locked=True)
        looked = runs.look(store, work_ops.load_work_runs(store, []))
        work_runs, impl_links = work_ops.load_work_runs(store, corrupt), work_ops.load_impl_links(store, bad_links)
        try:
            design_links = work_ops.load_design_links(store)
        except SwarmError as error:
            design_links = error
    return status.Loaded(ledger, delivery, looked, work_runs, corrupt, (impl_links, bad_links), design_links)


def _observe(store: receipts.Store) -> status.Loaded:
    """Everything as of one moment. Without the file of the lock nobody has written here yet, and none is made for a look. When one has come while
    there was nothing to hold, its owner may have been half done, so all is read once more."""
    had_lock = os.path.lexists(store.lock)
    found = _read(store)
    return found if had_lock or not os.path.lexists(store.lock) else _read(store)


def _corrupt(seen: status.Loaded) -> list:
    """Every file, or folder, that nobody can go by."""
    unread = [str(seen.design_links)] if isinstance(seen.design_links, SwarmError) else []
    return [*seen.ledger.corrupt, *seen.delivery.corrupt, *seen.corrupt, *seen.impl_links[1], *unread]


def _runs_of(store: receipts.Store, seen: status.Loaded, now_ns: int) -> list:
    return runs.live(store, seen.ledger, seen.work_runs, seen.impl_links[0], seen.looked, now_ns)


# The branches that no worktree has


def _told(seen: status.Loaded) -> set:
    """The branches that a receipt or a link names, and those that had heads/ before their name for a tag also without it."""
    names = {r["subject"]["branch"] for r in seen.ledger.receipts if r["subject"]} | {link["branch"] for link in seen.impl_links[0]}
    return names | {name[len("heads/"):] for name in names if name and name.startswith("heads/")}


def _branches(repo: gitio.Repo, tip: str, told: set) -> tuple:
    """([the branches without a worktree to look at], how many more there are). Those that were worked on here come first, and then the latest. What the
    target has in its history is done, and without a target there is nothing to hold them against."""
    wanted = ("--no-merged=" + tip,) if tip else ()
    form = "--format=%(refname)%00%(objectname)%00%(worktreepath)"
    listed = gitio.text(gitio.git(repo.root, "for-each-ref", "--sort=-committerdate", form, *wanted, "refs/heads/")).split("\n")
    rows = [row.split("\0") for row in listed if row.count("\0") == 2]
    found = [gitio.Worktree("", oid, ref[len("refs/heads/"):], False, False, False) for ref, oid, place in rows if not place]
    found = sorted((one for one in found if one.branch not in status.USUAL_BRANCHES), key=lambda one: one.branch not in told)
    limit = MAX_BRANCH_SCANS if tip else 0
    return found[:limit], len(found[limit:])


def _is_open(repo: gitio.Repo, entry: dict, fact: tuple | None, told: set) -> bool:
    """Whether a branch without a worktree is still to be delivered. One that changes nothing is not, nor one whose work its target has by now, as after
    a squash, nor one that has no history in common with it and that nobody has worked on here, as that of a website."""
    if fact is None:
        return entry["error"] is not None and (entry["error"] != "ambiguous_merge_base" or entry["branch"] in told)
    subject = fact[0].subject
    return not gitio.delivered(repo.root, subject, [{"id": "", "subject": subject}])


def _survey(repo: gitio.Repo, store: receipts.Store, settings: dict, base_ref: str | None, seen: status.Loaded) -> tuple:
    """(the report of `status` with the open branches beside its worktrees, what each verdict goes by, how many branches nobody has looked at). Every
    target is resolved once, so that all lanes are held against the same one."""
    resolve, facts, told = functools.lru_cache(maxsize=None)(functools.partial(gitio.resolve_target, repo)), {}, _told(seen)
    try:
        tip = resolve(base_ref)[1]
    except SwarmError:
        tip = ""
    beside, left_out = _branches(repo, tip, told)
    report = status.examine(repo, store, settings, base_ref, loaded=seen, seen=facts, resolve=resolve, beside=beside)
    taken = {wt["branch"] for wt in report["worktrees"]}  # one may have been checked out since the branches were listed
    branches = [one for one in report["branches"] if one["branch"] not in taken and _is_open(repo, one, facts.get(("", one["branch"])), told)]
    return dict(report, branches=branches, corrupt_receipts=_corrupt(seen)), facts, left_out


# The lanes


def _is_on(run: dict, entry: dict, subject: dict) -> bool:
    """Whether a run is about a lane: by its worktree when that is known, else by its branch, and by its commit when it has none."""
    if run["worktree_id"]:
        return run["worktree_id"] == entry["worktree_id"]
    if run["branch"]:
        return run["branch"] in (subject.get("branch"), entry["branch"])
    return run["head_sha"] is not None and run["head_sha"] == entry["head_sha"]


def _stage(entry: dict, own: list, is_sent: bool) -> str:
    if entry["crashed_work_run"]:
        return "crashed"
    if entry["active_implement_lock"] or any(run["state"] != "crashed" for run in own):
        return "running"
    if entry["holds"] is None:
        return "unknown"
    if is_sent:
        return "shipped"
    steps = [STAGES[one["action"]] for one in entry["next_actions"] if one["action"] in STAGES and not one.get("optional")]
    return steps[0] if steps else "idle"


def _lane_id(entry: dict) -> str:
    """The same in every call, with --redact and without it."""
    return "wt:" + entry["worktree_id"] if entry["path"] else status._mark("branch", entry["branch"])


def _lane(entry: dict, shown: dict, fact: tuple | None, rows: list, sent: set, redact: bool) -> dict:
    """A worktree, or a branch without one. `entry` is what `status` says of it, and `shown` the same as it may be shown."""
    situation, verdict, line = fact or (None, None, None)
    own = [run for run in rows if _is_on(run, entry, situation.subject if situation else {})]
    findings = status.open_findings(line) if line else []
    return dict(
        {key: shown[key] for key in LANE_KEYS},
        lane_id=_lane_id(entry),
        kind="worktree" if entry["path"] else "branch", stage=_stage(entry, own, entry["head_sha"] in sent), dirty=bool(entry["dirty"]),
        risk=verdict.risk if verdict else None, runs=[run["run_id"] for run in own], changed_path_count=len(entry["changed_paths"]),
        findings=[{key: one[key] for key in FINDING_KEYS} for one in findings] if redact else findings,
    )


def _lanes(report: dict, shown: dict, facts: dict, rows: list, redact: bool) -> list:
    sent = {pr["head_sha"] for pr in report["unmerged_shipped"]}
    pairs = [pair for name in ("worktrees", "branches") for pair in zip(report[name], shown[name])]
    return [_lane(entry, seen, facts.get((entry["path"], entry["branch"])), rows, sent, redact) for entry, seen in pairs]


def _run(row: dict, redact: bool) -> dict:
    if not redact:
        return row
    gate = status._mark("gate", row["gate_id"]) if row["gate_id"] else None
    return dict({key: row[key] for key in RUN_KEYS}, branch=status._redact_branch(row["branch"]), gate_id=gate, log_path=None)


# What waits for somebody


def _offer(step: dict, fact: tuple, redact: bool) -> dict | None:
    """All that a call of `waive` has to name to let go what a step asks a person about, or None when they cannot let that go. It names the whole commit,
    for --expect-head, and each approval by itself with the gaps that it leaves open: `waive` wants all of these named, and only after somebody has
    seen them. Which holds there are is asked of the same function by which `waive` goes."""
    situation, verdict, line = fact
    reason, present = "coverage_gap" if step["action"] == "inspect_coverage_gap" else step.get("reason"), policy.waivable(situation)
    hold = next((code for code in BEHIND.get(reason, (reason,)) if code in present), None)
    if hold is None:
        return None
    gaps = policy.gaps_by_vote(line, verdict.risk) if hold == "coverage_gap" else {}
    gates = sorted(present[hold]) if hold == "gates_missing" else []
    return {
        "hold": hold, "head_sha": situation.subject["head_sha"],
        "finding_uids": sorted(step.get("findings") or present[hold]) if hold == "open_blocking" else [],
        "gate_ids": [MARKS["gates"](name) for name in gates] if redact else gates, "review_ids": sorted(gaps),
        "review_gaps": [{"review_id": name, "gaps": [status.REDACTED] * len(own) if redact else list(own)} for name, own in sorted(gaps.items())],
    }


def _ask(lane: dict, fact: tuple | None, redact: bool, add) -> None:
    """What a lane wants of a person. Its other steps are for whoever works on it."""
    if lane["error"]:
        add("unknown_lane", "nobody could look at it (%s), so nobody knows what holds it" % lane["error"], lane["lane_id"], reason=lane["error"])
    for step in lane["next_actions"]:
        kind = ASKED.get(step["action"])
        if kind is None or step.get("optional") or (kind == "ready_to_ship" and lane["stage"] == "shipped"):
            continue
        more = {key: step[key] for key in ("reason", "command") if key in step}
        offer = _offer(step, fact, redact) if fact and kind != "ready_to_ship" else None
        add(kind, step.get("why") or policy.action_text(step), lane["lane_id"], waive=offer, **more)


def _decisions(payload: dict, crashed: list, facts: dict | None = None) -> list:
    """What waits for somebody, by DECISIONS and then in the order of the lanes. It is made of what is shown already, so it tells no more than that, but
    for `waive`: what the user may let go, by what the verdict of a lane goes by. `facts` has that for each id of a lane."""
    found, facts, redact = [], facts or {}, bool(payload.get("redacted"))

    def add(kind: str, text: str, lane_id: str | None = None, **more) -> None:
        found.append(dict({"priority": DECISIONS.index(kind) + 1, "kind": kind, "lane_id": lane_id, "text": text, "waive": None}, **more))

    if payload["corrupt_receipts"]:
        add("corrupt_receipt", "%d file(s) cannot be read, and nobody knows what they held" % len(payload["corrupt_receipts"]))
    for one in payload["main_broken"]:
        add("main_broken", "%s is marked as broken: %s" % (one["target_ref"], one["reason"]))
    for run in crashed:
        add("crashed_run", "implement run %s did not end cleanly; inspect its worktree, then run implement there again, which says how to go on" % run["run_id"],
            "wt:" + run["worktree_id"], run_id=run["run_id"])
    for run in (run for run in payload["live"]["runs"] if run["state"] == "stalled"):
        add("stalled_run", "%s run %s has said nothing for %d minutes, and should have been cut off by now" % (
            run["kind"], run["run_id"], run["quiet_sec"] // 60), run_id=run["run_id"])
    for lane in payload["lanes"]:
        _ask(lane, facts.get(lane["lane_id"]), redact, add)
    return sorted(found, key=lambda one: one["priority"])


# Spend and health


def _spend(seen: status.Loaded, rows: list, summary: dict, corrupt: list) -> dict:
    """What was spent, as far as anybody can tell. A run that names no cost, one that was killed before its receipt, and one whose receipt nobody can read
    have cost something too: with any of these the sum is the least that it can be."""
    killed = {run["id"] for run in seen.ledger.of("started") if run["body"]["source"] == "cli" and seen.ledger.states[run["id"]] == "abandoned"}
    lost = killed | {run["run_id"] for run in rows if run["state"] == "crashed" and run["kind"] != "gate"}
    return dict(summary["spend"], lost_runs=len(lost), is_lower_bound=bool(summary["spend"]["uncosted_runs"] or lost or corrupt))


def _health(summary: dict, corrupt: list, redact: bool) -> dict:
    """What `retro` would warn of. What nobody can read may hold more of it, so then this is the least as well."""
    found = [{key: one[key] for key in ANOMALY_KEYS if key in one} for one in summary["anomalies"]] if redact else summary["anomalies"]
    return {"anomalies": found, "corrupt_receipts": len(corrupt), "is_lower_bound": bool(corrupt)}


def _head(schema: str, store: receipts.Store, now_ns: int, redact: bool) -> dict:
    return {"schema": schema, "generated_ns": now_ns, "redacted": bool(redact),
            "repo_id": status._mark("repo", store.repo_id) if redact else store.repo_id}


def live(store: receipts.Store, *, now_ns: int | None = None, redact: bool = False) -> dict:
    """Only the runs that go on, for whoever asks every few seconds. It calls no git."""
    with hidden(redact):
        now, seen = base.now_ns() if now_ns is None else now_ns, _observe(store)
        rows = [_run(row, redact) for row in _runs_of(store, seen, now)]
        return dict(_head(LIVE_SCHEMA, store, now, redact), runs=rows, corrupt_receipts=len(_corrupt(seen)))


def examine(repo: gitio.Repo, store: receipts.Store, settings: dict, base_ref: str | None = None, redact: bool = False, *,
            now_ns: int | None = None) -> dict:
    """All that a dashboard shows, by what was on disk at one moment. With `redact` names are hashes and texts are left out."""
    with hidden(redact):
        now, seen = base.now_ns() if now_ns is None else now_ns, _observe(store)
        report, facts, left_out = _survey(repo, store, settings, base_ref, seen)
        shown, rows, corrupt = status.redact_report(report) if redact else report, _runs_of(store, seen, now), report["corrupt_receipts"]
        summary = retro.summarize(seen.ledger.receipts, seen.delivery.receipts, now)
        payload = dict(
            _head(SCHEMA, store, now, redact), target={"ref": shown["target_ref"], "tip": shown["target_tip"]},
            lanes=_lanes(report, shown, facts, rows, redact), unscanned_branches=left_out, live={"runs": [_run(row, redact) for row in rows]},
            **{name: shown[name] for name in SECTIONS},
            delivery=summary["delivery"], spend=_spend(seen, rows, summary, corrupt), health=_health(summary, corrupt, redact),
        )
        by_lane = {_lane_id(entry): facts.get((entry["path"], entry["branch"])) for name in ("worktrees", "branches") for entry in report[name]}
        return dict(payload, decisions=_decisions(payload, shown["work_runs"]["crashed"], by_lane))


# For people


def _lane_row(lane: dict) -> str:
    holds = "unknown" if lane["holds"] is None else ",".join(hold["code"] for hold in lane["holds"]) or "none"
    more = [" blocking=%d/%d" % (lane["blocking_trees"], lane["rework_limit"])] if lane["blocking_trees"] else []
    more += [" findings=%d" % len(lane["findings"])] if lane["findings"] else []
    more += [" (no worktree)"] if lane["kind"] == "branch" else []
    return "lane:      %s [%s] risk=%s holds=%s%s" % (lane["branch"] or lane["path"], lane["stage"], lane["risk"] or "unknown", holds, "".join(more))


def _run_line(run: dict) -> str:
    about = " ".join(str(run[key]) for key in ("backend", "mode", "gate_id", "branch") if run[key])
    return "run:       %s %s [%s]%s for %ss, silent for %ss" % (
        run["kind"], run["run_id"], run["state"], " " + about if about else "", *("?" if run[key] is None else run[key] for key in ("elapsed_sec", "quiet_sec")))


def _sums(payload: dict) -> list:
    spend, delivery, health = payload["spend"], payload["delivery"], payload["health"]
    rows = ["spend:     %s$%.2f in all, $%.2f of it for runs without a result%s" % (
        "at least " if spend["is_lower_bound"] else "", spend["total_usd"], spend["non_ok_waste_usd"],
        " (%d runs name no cost, %d left no receipt)" % (spend["uncosted_runs"], spend["lost_runs"]) if spend["is_lower_bound"] else "")]
    rows.append("delivery:  shipped=%d merged=%d first_push_green=%s unsynced=%d" % tuple(
        delivery[key] for key in ("shipped_prs", "merged_prs", "first_push_green_rate", "unsynced_shipped_prs")))
    rows += ["anomaly:   [%s] %s" % (one["severity"], one.get("message") or one["code"]) for one in health["anomalies"]]
    return rows


def render(payload: dict) -> str:
    """A payload of `examine`, or of `live`, for people."""
    if payload["schema"] == LIVE_SCHEMA:
        return "\n".join(["live:      " + payload["repo_id"], *map(_run_line, payload["runs"])])
    names = {lane["lane_id"]: lane["branch"] or lane["path"] for lane in payload["lanes"]}
    rows = ["dashboard: %s (target=%s)" % (payload["repo_id"], payload["target"]["ref"] or "unknown")]
    rows += ["decide:    %s%s: %s" % (one["kind"], " (%s)" % names.get(one["lane_id"], one["lane_id"]) if one["lane_id"] else "", one["text"])
             for one in payload["decisions"]]
    rows += [*map(_lane_row, payload["lanes"]), *map(_run_line, payload["live"]["runs"])]
    if payload["unscanned_branches"]:
        rows.append("lane:      %d more branches without a worktree, at which nobody has looked" % payload["unscanned_branches"])
    rows += ["shipped:   PR #%d %s" % (pr["pr_number"], pr["branch"]) for pr in payload["unmerged_shipped"]]
    rows += [status._overlap_line(one) for one in payload["overlaps"]]
    rows += ["corrupt:   " + text for text in payload["corrupt_receipts"]]
    return "\n".join(rows + _sums(payload))
