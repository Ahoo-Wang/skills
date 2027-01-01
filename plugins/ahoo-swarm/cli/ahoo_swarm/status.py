from __future__ import annotations
# Read-only, offline repository status across all linked worktrees (`swarm.py status`): worktree cleanliness, holds & next
# steps, blocking trees n/4, active/idle/stale locks & crashed work-runs, armed main-broken targets, unmerged local shipped
# PRs, and pairwise changed-path overlaps across active local worktrees.

import os

from ahoo_swarm import base, gitio, outcome, policy, receipts, review, work_ops
from ahoo_swarm.base import SwarmError, sha256

REDACTED = "<redacted>"
USUAL_BRANCHES = ("main", "master", "HEAD")  # their names say nothing about the work
PLAIN = ("action", "reviewer", "mode", "reason", "findings", "runs", "merged", "early_stop", "optional")  # what a step says without a name of anything
NOT_BESIDE_EDITS = ("ready_to_ship", "run_gate")  # these are about what is committed, and refused as long as something is not


def _worktree_id(path: str) -> str:
    return sha256(os.path.realpath(path).encode("utf-8", "surrogateescape"))[:16]


def _ahead_count(root: str, target_tip: str, head_sha: str) -> int:
    if not target_tip or not head_sha:
        return 0
    out = gitio.line(root, "rev-list", "--count", target_tip + ".." + head_sha)
    return int(out) if out.isdigit() else 0


def _armed_main_broken(ledger: receipts.Ledger) -> list:
    latest = {rec["body"]["target_ref"]: rec for rec in ledger.of("main_broken")}
    return [
        {"target_ref": ref, "reason": rec["body"]["reason"], "created_ns": rec["created_ns"]}
        for ref, rec in sorted(latest.items())
        if rec["body"]["action"] == "armed"
    ]


def _unmerged_shipped(repo: gitio.Repo, deliv: outcome.DeliveryLedger) -> list:
    """The PRs that are not known to have ended, and whose own target does not have them, as it was fetched last. When that target is
    not here nobody can tell, and another branch says nothing about it."""
    shipped_by_pr, tips = {}, {}
    for rec in deliv.of("shipped"):
        b = rec["body"]
        shipped_by_pr[(b["forge"], b["forge_repo"], b["pr_number"])] = rec
    terminal = {
        (r["body"]["forge"], r["body"]["forge_repo"], r["body"]["pr_number"])
        for r in deliv.of("outcome")
        if r["body"]["source"] == "forge" and r["body"]["terminal_state"] in ("merged", "closed")
    }
    found = []
    for key, rec in sorted(shipped_by_pr.items(), key=lambda kv: kv[1]["created_ns"]):
        if key in terminal:
            continue
        b = rec["body"]
        ref = b.get("target_ref") or ""
        if ref not in tips:
            tips[ref] = gitio.line(repo.root, "rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}")
        if tips[ref] and gitio.attempt(repo.root, "merge-base", "--is-ancestor", b["head_sha"], tips[ref])[0] == 0:
            continue
        found.append({
            "pr_number": b["pr_number"], "branch": b["branch"], "head_sha": b["head_sha"],
            "pr_url": b["pr_url"], "forge": b["forge"], "forge_repo": b["forge_repo"], "created_ns": rec["created_ns"],
        })
    return found


def _classify_locks(store: receipts.Store, corrupt: list) -> tuple:
    """(locks, work-runs, the names of the locks that are held). What nobody can read among the work-runs goes to `corrupt`. The lock of a
    worktree stays when nobody holds it, and is idle then; that of a run goes with it, so one that nobody holds was left by a crash."""
    locks: dict = {"active": [], "idle": [], "stale": []}
    for name in (name for name in receipts._listed(store.runs) if name.endswith(".lock")):
        is_held = receipts._is_held(os.path.join(store.runs, name))
        locks["active" if is_held else "idle" if name.startswith("wt-") else "stale"].append(name)
    active_set = set(locks["active"])
    active_wr, crashed_wr = [], []
    for rec in work_ops.load_work_runs(store, corrupt):
        rid, wt_id = rec.get("run_id") or "", rec.get("worktree_id") or ""
        info = {"run_id": rid, "worktree_id": wt_id, "worktree_path": rec.get("worktree_path"),
                "session_id": rec.get("session_id"), "started_ns": rec.get("started_ns")}
        if (rid + ".lock") in active_set or ("wt-" + wt_id + ".lock") in active_set:
            active_wr.append(info)
        else:
            crashed_wr.append(info)
    return locks, {"active": active_wr, "crashed": crashed_wr}, active_set


def _steps(entry: dict, found: list) -> list:
    """The next steps for a worktree. `found` are those of its change, which is what is committed: what else goes on there comes first, and
    then it is not ready, whatever its receipts say. Of one that nobody could look at, only that is known."""
    if entry["holds"] is None:
        return [{"action": "inspect_worktree"}]
    if entry["active_implement_lock"]:
        return [{"action": "wait_active_run", "reason": "implement"}]  # what it writes makes another change
    reason = "crashed_work_run" if entry["crashed_work_run"] else "dirty" if entry["dirty"] else None
    return [{"action": "inspect_worktree", "reason": reason}, *(one for one in found if one["action"] not in NOT_BESIDE_EDITS)] if reason else found


def _look_at(wt: gitio.Worktree, store: receipts.Store, settings: dict, ledger: receipts.Ledger, base_ref: str | None, entry: dict) -> list:
    """Fill in what is known about the change of a worktree, and give its next steps. Without a target from the caller it is looked at against
    the one that its own receipts name, for against another one it would answer for the work that it stands on."""
    entry["dirty"] = gitio.dirt(wt.path)
    if entry["dirty"]:  # work that overlaps with that of others as well, also before the first commit of a branch
        entry["changed_paths"] = entry["uncommitted"] = gitio.dirty_paths(wt.path)
    wt_repo = gitio.open_repo(wt.path)
    entry["inferred_base"] = None if base_ref else review.recorded_target(wt_repo, wt.branch, ledger.receipts)
    target = base_ref or entry["inferred_base"]
    entry["target_ref"], tip = gitio.resolve_target(wt_repo, target)
    entry["ahead"] = _ahead_count(wt_repo.root, tip, wt.head)
    subject = gitio.load_subject(wt_repo, target)
    situation = review.load_situation(wt_repo, store, settings, subject, ledger=ledger)
    verdict, line = policy.evaluate(situation), policy.Lineage(situation)
    entry["holds"] = [{"code": h.code, "text": h.text} for h in verdict.holds]
    entry["blocking_trees"], entry["rework_limit"] = len(line.blocking_trees()), line.rework_limit()
    entry["changed_paths"] = sorted({*entry["uncommitted"], *(c["path"] for c in subject.data["changed"])})
    return policy.next_actions(situation, verdict)


def _inspect_worktree(wt: gitio.Worktree, store: receipts.Store, settings: dict, ledger: receipts.Ledger,
                      base_ref: str | None, active_locks: set, crashed_by_wt: dict) -> dict:
    wt_id = _worktree_id(wt.path) if not wt.missing else sha256(wt.path.encode("utf-8", "surrogateescape"))[:16]
    entry = {
        "path": wt.path, "branch": wt.branch, "head_sha": wt.head, "bare": wt.bare, "detached": wt.detached,
        "missing": wt.missing, "dirty": "", "ahead": 0, "worktree_id": wt_id, "target_ref": None, "inferred_base": None,
        "holds": [], "error": None, "blocking_trees": 0, "rework_limit": policy.REWORK_LIMIT, "changed_paths": [], "uncommitted": [],
        "active_implement_lock": ("wt-" + wt_id + ".lock") in active_locks,
        "crashed_work_run": crashed_by_wt.get(wt_id),
    }
    found: list = []
    if wt.missing or wt.bare:
        entry["holds"] = None  # there is nothing to look at, which is no error, and not the same as nothing that holds it
    else:
        try:
            found = _look_at(wt, store, settings, ledger, base_ref, entry)
        except SwarmError as error:
            if error.exit == base.CONFIG:
                raise  # settings that count for every worktree alike
            if error.code != "empty_change":
                # Nobody knows what holds it, which is not the same as nothing. Nor is it compared, and a part of its paths would look so.
                entry.update(holds=None, error=error.code, changed_paths=[])
    return dict(entry, next_actions=_steps(entry, found))


def _stands_on(repo: gitio.Repo, high: dict, low: dict, shared: list) -> bool:
    """Whether one worktree has all that was done to these paths in another one. What is not committed there is nowhere else."""
    if not high["head_sha"] or not low["head_sha"] or set(low["uncommitted"]).intersection(shared):
        return False
    return gitio.attempt(repo.root, "merge-base", "--is-ancestor", low["head_sha"], high["head_sha"])[0] == 0


def _overlaps(repo: gitio.Repo, worktrees: list) -> list:
    active = [w for w in worktrees if not w["missing"] and not w["bare"] and w["changed_paths"]]
    found = []
    for idx, left in enumerate(active):
        left_set = set(left["changed_paths"])
        for right in active[idx + 1:]:
            shared = sorted(left_set & set(right["changed_paths"]))
            if not shared:
                continue
            found.append({
                "worktrees": [left["branch"] or left["path"], right["branch"] or right["path"]],
                "paths": shared, "stacked": _stands_on(repo, right, left, shared) or _stands_on(repo, left, right, shared),
            })
    return found


def _mark(kind: str, name: str, size: int = 12) -> str:
    """The same for the same name in every call, so that one look can be compared with the next."""
    return "%s:%s" % (kind, sha256(name.encode("utf-8", "surrogateescape"))[:size])


def _redact_branch(name: str | None) -> str | None:
    return name if name is None or name in USUAL_BRANCHES else _mark("branch", name, 8)


def _redact_ref(ref: str | None) -> str | None:
    """A target stays readable only when it is a usual one of origin or of the repository itself."""
    usual = any(ref == prefix + name for prefix in ("refs/remotes/origin/", "refs/heads/") for name in USUAL_BRANCHES)
    return ref if usual else _redact_branch(ref)


def _redact_label(label: str, marks: dict) -> str:
    """A worktree goes by its branch, or by its path when it has none, and that by its id. No branch has a name that begins with a slash."""
    return (marks.get(label) or "wt:" + _worktree_id(label)) if label.startswith("/") else _redact_branch(label)


def _redact_run(run: dict) -> dict:
    return dict(run, worktree_path="wt:" + run["worktree_id"], session_id=REDACTED if run["session_id"] else None)


def _redact_worktree(wt: dict) -> dict:
    return dict(
        wt, path="wt:" + wt["worktree_id"], branch=_redact_branch(wt["branch"]), dirty="dirty" if wt["dirty"] else "",
        changed_paths=[], changed_paths_count=len(wt["changed_paths"]),
        holds=None if wt["holds"] is None else [{"code": h["code"], "text": REDACTED} for h in wt["holds"]],
        crashed_work_run=_redact_run(wt["crashed_work_run"]) if wt["crashed_work_run"] else None,
        target_ref=_redact_ref(wt.get("target_ref")), inferred_base=_redact_ref(wt.get("inferred_base")),
        next_actions=[{key: one[key] for key in PLAIN if key in one} for one in wt.get("next_actions", ())],
    )


def redact_sync(sync: dict) -> dict:
    """What a sync of outcomes says, with the same marks. Its receipts are paths, and how many there are stands beside them."""
    prs = [(_mark("repo", rid), name, _mark("forge_repo", slug), number) for rid, name, slug, number in sync["open_prs"]]
    return dict(sync, open_prs=prs, receipts=[], **{name: [REDACTED] * len(sync.get(name, ())) for name in ("errors", "notes")})


def redact_report(report: dict) -> dict:
    """The report without what it is that somebody works on: a hash for each name, and a number for the paths."""
    marks = {path: "wt:" + wt["worktree_id"] for wt in report["worktrees"] for path in (wt["path"], os.path.realpath(wt["path"]))}
    return dict(
        report,
        repo_id=_mark("repo", report["repo_id"]) if report["repo_id"] else report["repo_id"],
        target_ref=_redact_ref(report["target_ref"]),
        worktrees=[_redact_worktree(wt) for wt in report["worktrees"]],
        work_runs={state: [_redact_run(run) for run in runs] for state, runs in report["work_runs"].items()},
        main_broken=[dict(m, target_ref=_redact_ref(m["target_ref"]), reason=REDACTED) for m in report["main_broken"]],
        unmerged_shipped=[dict(p, branch=_redact_branch(p["branch"]), forge_repo=_mark("forge_repo", p["forge_repo"]), pr_url=None)
                          for p in report["unmerged_shipped"]],
        overlaps=[dict(o, worktrees=[_redact_label(label, marks) for label in o["worktrees"]], paths=[], path_count=len(o["paths"]))
                  for o in report["overlaps"]],
        uncompared=[dict(u, worktree=_redact_label(u["worktree"], marks)) for u in report["uncompared"]],
        corrupt_receipts=["<redacted:%d>" % number for number, _ in enumerate(report["corrupt_receipts"], 1)],
    )


def examine(repo: gitio.Repo, store: receipts.Store, settings: dict, base_ref: str | None = None, redact: bool = False) -> dict:
    """Inspect all worktrees, locks, holds, main-broken targets, unmerged shipped PRs, and overlaps offline."""
    ledger = store.load()
    deliv = outcome.load_delivery(store)
    try:
        target_ref, target_tip = gitio.resolve_target(repo, base_ref)
    except SwarmError:
        target_ref, target_tip = None, ""
    corrupt = ledger.corrupt + deliv.corrupt
    locks, work_runs, active_set = _classify_locks(store, corrupt)
    crashed_by_wt = {rec["worktree_id"]: rec for rec in work_runs["crashed"] if rec.get("worktree_id")}
    wts = [
        _inspect_worktree(wt, store, settings, ledger, base_ref, active_set, crashed_by_wt)
        for wt in gitio.list_worktrees(repo.root)
    ]
    overlaps = _overlaps(repo, wts)
    for wt in wts:
        del wt["uncommitted"]  # that was for the comparison; `dirty` and `changed_paths` say it to others
    report = {
        "repo_id": store.repo_id, "target_ref": target_ref, "target_tip": target_tip,
        "worktrees": wts, "locks": locks, "work_runs": work_runs,
        "main_broken": _armed_main_broken(ledger),
        "unmerged_shipped": _unmerged_shipped(repo, deliv),
        "overlaps": overlaps,
        "uncompared": [{"worktree": wt["branch"] or wt["path"], "error": wt["error"]} for wt in wts if wt["error"]],
        "corrupt_receipts": corrupt,
    }
    return redact_report(report) if redact else report


def _verdict(wt: dict) -> tuple:
    """(what is said of a worktree that has no flag, what holds it or why nobody knows)"""
    if wt["error"]:
        return "?", "error=" + wt["error"]
    if wt["holds"] is None:
        return "?", "holds=unknown"
    return "ok", "holds=" + (",".join(h["code"] for h in wt["holds"]) or "clean")


def _label(wt: dict) -> str:
    return wt["branch"] or ("detached" if wt["detached"] else ("bare" if wt["bare"] else "?"))


def _next_lines(wt: dict) -> list:
    """What can be done next in a worktree, and against which target when nobody but its receipts has said so."""
    onto = " (onto %s, by its last receipt)" % wt["inferred_base"] if wt.get("inferred_base") else ""
    return ["next:     %s%s: %s" % (_label(wt), onto, policy.action_text(one)) for one in wt.get("next_actions", ())]


def _wt_line(wt: dict) -> str:
    flags = []
    if wt["missing"]:
        flags.append("MISSING")
    if wt["dirty"]:
        flags.append("dirty(%s)" % wt["dirty"])
    if wt["ahead"]:
        flags.append("+%d" % wt["ahead"])
    if wt["blocking_trees"]:
        flags.append("blocking=%d/%d" % (wt["blocking_trees"], wt["rework_limit"]))
    if wt["active_implement_lock"]:
        flags.append("implement-active")
    if wt["crashed_work_run"]:
        flags.append("CRASHED(%s)" % wt["crashed_work_run"]["run_id"])
    state, found = _verdict(wt)
    return "worktree: %s (%s) [%s] %s %s" % (_label(wt), (wt["head_sha"] or "-")[:12], " ".join(flags) or state, found, wt["path"])


def _overlap_line(o: dict) -> str:
    shared = ", ".join(o["paths"][:5]) or "%d paths" % o["path_count"]  # only a redacted report has no paths, and their number instead
    return "overlap:  %s <-> %s%s: %s" % (o["worktrees"][0], o["worktrees"][1], " [stacked]" if o["stacked"] else "", shared)


def render(report: dict) -> str:
    rows = ["status:   %s (target=%s)" % (report["repo_id"], report["target_ref"] or "unknown")]
    rows += [row for wt in report["worktrees"] for row in (_wt_line(wt), *_next_lines(wt))]
    locks, wrs = report["locks"], report["work_runs"]
    if locks["active"] or locks["stale"]:
        rows.append("locks:    active=%d stale=%d (%s)" % (
            len(locks["active"]), len(locks["stale"]), ", ".join(locks["active"] + locks["stale"])[:120]))
    if wrs["crashed"]:
        rows += ["crashed:  %s wt=%s session=%s" % (r["run_id"], r["worktree_id"], r["session_id"] or "unknown") for r in wrs["crashed"]]
    rows += ["broken:   %s (%s)" % (m["target_ref"], m["reason"]) for m in report["main_broken"]]
    rows += ["shipped:  PR #%d %s (%s) %s" % (p["pr_number"], p["branch"], p["head_sha"][:12], p["pr_url"] or "-") for p in report["unmerged_shipped"]]
    rows += [_overlap_line(o) for o in report["overlaps"]]
    rows += ["overlap:  unknown for %s, which was not compared (error=%s)" % (u["worktree"], u["error"]) for u in report["uncompared"]]
    rows += ["corrupt:  " + msg for msg in report["corrupt_receipts"]]
    return "\n".join(rows)
