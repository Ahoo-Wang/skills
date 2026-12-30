from __future__ import annotations
# Read-only, offline repository status across all linked worktrees (`swarm.py status`): worktree cleanliness & holds,
# blocking trees n/4, active/stale run locks & crashed work-runs, armed main-broken targets, unmerged local shipped PRs,
# and pairwise changed-path overlaps across active local worktrees.

import os

from ahoo_swarm import base, gitio, outcome, policy, receipts, review, work_ops
from ahoo_swarm.base import SwarmError, sha256


def _worktree_id(path: str) -> str:
    return sha256(os.path.realpath(path).encode("utf-8", "surrogateescape"))[:16]


def _ahead_count(root: str, target_tip: str, head_sha: str) -> int:
    if not target_tip or not head_sha:
        return 0
    out = gitio.line(root, "rev-list", "--count", target_tip + ".." + head_sha)
    return int(out) if out.isdigit() else 0


def _blocking_trees(line: policy.Lineage) -> int:
    return len({r["subject"]["head_tree"] for r in line.reviews if any(f["blocking"] for f in r["body"]["finding_index"])})


def _armed_main_broken(ledger: receipts.Ledger) -> list:
    latest = {}
    for rec in ledger.of("main_broken"):
        latest[rec["body"]["target_ref"]] = rec
    return [
        {"target_ref": ref, "reason": rec["body"]["reason"], "created_ns": rec["created_ns"]}
        for ref, rec in sorted(latest.items())
        if rec["body"]["action"] == "armed"
    ]


def _unmerged_shipped(repo: gitio.Repo, deliv: outcome.DeliveryLedger, target_tip: str) -> list:
    shipped_by_pr = {}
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
        if target_tip and gitio.attempt(repo.root, "merge-base", "--is-ancestor", b["head_sha"], target_tip)[0] == 0:
            continue
        found.append({
            "pr_number": b["pr_number"], "branch": b["branch"], "head_sha": b["head_sha"],
            "pr_url": b["pr_url"], "forge": b["forge"], "forge_repo": b["forge_repo"], "created_ns": rec["created_ns"],
        })
    return found


def _classify_locks(store: receipts.Store) -> tuple:
    locks = receipts.run_locks(store.runs)
    active = [entry["name"] for entry in locks if entry["active"]]
    stale = [entry["name"] for entry in locks if not entry["active"]]
    active_set = set(active)
    active_wr, crashed_wr = [], []
    for rec in work_ops.load_work_runs(store):
        rid, wt_id = rec.get("run_id") or "", rec.get("worktree_id") or ""
        info = {"run_id": rid, "worktree_id": wt_id, "worktree_path": rec.get("worktree_path"),
                "session_id": rec.get("session_id"), "started_ns": rec.get("started_ns")}
        if (rid + ".lock") in active_set or ("wt-" + wt_id + ".lock") in active_set:
            active_wr.append(info)
        else:
            crashed_wr.append(info)
    return {"active": active, "stale": stale}, {"active": active_wr, "crashed": crashed_wr}, active_set


def _inspect_worktree(wt: gitio.Worktree, store: receipts.Store, settings: dict, ledger: receipts.Ledger,
                      base_ref: str | None, active_locks: set, crashed_by_wt: dict) -> dict:
    wt_id = _worktree_id(wt.path) if not wt.missing else sha256(wt.path.encode("utf-8", "surrogateescape"))[:16]
    entry = {
        "path": wt.path, "branch": wt.branch, "head_sha": wt.head, "bare": wt.bare, "detached": wt.detached,
        "missing": wt.missing, "dirty": "", "ahead": 0, "worktree_id": wt_id,
        "holds": [], "blocking_trees": 0, "rework_limit": policy.REWORK_LIMIT, "changed_paths": [],
        "active_implement_lock": ("wt-" + wt_id + ".lock") in active_locks,
        "crashed_work_run": crashed_by_wt.get(wt_id),
    }
    if wt.missing or wt.bare:
        return entry
    entry["dirty"] = gitio.dirt(wt.path)
    try:
        wt_repo = gitio.open_repo(wt.path)
        _, tip = gitio.resolve_target(wt_repo, base_ref)
        entry["ahead"] = _ahead_count(wt_repo.root, tip, wt.head)
        subject = gitio.load_subject(wt_repo, base_ref)
    except SwarmError:
        return entry
    situation = review.load_situation(wt_repo, store, settings, subject, ledger=ledger)
    verdict = policy.evaluate(situation)
    line = policy.Lineage(situation)
    entry["holds"] = [{"code": h.code, "text": h.text} for h in verdict.holds]
    entry["blocking_trees"] = _blocking_trees(line)
    entry["rework_limit"] = policy.REWORK_LIMIT + line.raises("rework_cap")
    entry["changed_paths"] = sorted(c["path"] for c in subject.data["changed"])
    return entry


def _overlaps(repo: gitio.Repo, worktrees: list) -> list:
    active = [w for w in worktrees if not w["missing"] and not w["bare"] and w["changed_paths"]]
    found = []
    for idx, left in enumerate(active):
        left_set = set(left["changed_paths"])
        for right in active[idx + 1:]:
            shared = sorted(left_set & set(right["changed_paths"]))
            if not shared:
                continue
            stacked = bool(left["head_sha"] and right["head_sha"]) and (
                gitio.attempt(repo.root, "merge-base", "--is-ancestor", left["head_sha"], right["head_sha"])[0] == 0
                or gitio.attempt(repo.root, "merge-base", "--is-ancestor", right["head_sha"], left["head_sha"])[0] == 0
            )
            found.append({
                "worktrees": [left["branch"] or left["path"], right["branch"] or right["path"]],
                "paths": shared, "stacked": stacked,
            })
    return found


def examine(repo: gitio.Repo, store: receipts.Store, settings: dict, base_ref: str | None = None) -> dict:
    """Inspect all worktrees, locks, holds, main-broken targets, unmerged shipped PRs, and overlaps offline."""
    ledger = store.load()
    deliv = outcome.load_delivery(store)
    try:
        target_ref, target_tip = gitio.resolve_target(repo, base_ref)
    except SwarmError:
        target_ref, target_tip = None, ""
    locks, work_runs, active_set = _classify_locks(store)
    crashed_by_wt = {rec["worktree_id"]: rec for rec in work_runs["crashed"] if rec.get("worktree_id")}
    wts = [
        _inspect_worktree(wt, store, settings, ledger, base_ref, active_set, crashed_by_wt)
        for wt in gitio.list_worktrees(repo.root)
    ]
    return {
        "repo_id": store.repo_id, "target_ref": target_ref, "target_tip": target_tip,
        "worktrees": wts, "locks": locks, "work_runs": work_runs,
        "main_broken": _armed_main_broken(ledger),
        "unmerged_shipped": _unmerged_shipped(repo, deliv, target_tip),
        "overlaps": _overlaps(repo, wts),
        "corrupt_receipts": ledger.corrupt + deliv.corrupt,
    }


def _wt_line(wt: dict) -> str:
    label = wt["branch"] or ("detached" if wt["detached"] else ("bare" if wt["bare"] else "?"))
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
    holds = ",".join(h["code"] for h in wt["holds"]) or "clean"
    return "worktree: %s (%s) [%s] holds=%s %s" % (
        label, (wt["head_sha"] or "-")[:12], " ".join(flags) or "ok", holds, wt["path"],
    )


def render(report: dict) -> str:
    rows = ["status:   %s (target=%s)" % (report["repo_id"], report["target_ref"] or "unknown")]
    rows += [_wt_line(wt) for wt in report["worktrees"]]
    locks, wrs = report["locks"], report["work_runs"]
    if locks["active"] or locks["stale"]:
        rows.append("locks:    active=%d stale=%d (%s)" % (
            len(locks["active"]), len(locks["stale"]), ", ".join(locks["active"] + locks["stale"])[:120]))
    if wrs["crashed"]:
        rows += ["crashed:  %s wt=%s session=%s" % (r["run_id"], r["worktree_id"], r["session_id"] or "unknown") for r in wrs["crashed"]]
    rows += ["broken:   %s (%s)" % (m["target_ref"], m["reason"]) for m in report["main_broken"]]
    rows += ["shipped:  PR #%d %s (%s) %s" % (p["pr_number"], p["branch"], p["head_sha"][:12], p["pr_url"]) for p in report["unmerged_shipped"]]
    rows += ["overlap:  %s <-> %s%s: %s" % (
        o["worktrees"][0], o["worktrees"][1], " [stacked]" if o["stacked"] else "", ", ".join(o["paths"][:5]))
        for o in report["overlaps"]]
    rows += ["corrupt:  " + msg for msg in report["corrupt_receipts"]]
    return "\n".join(rows)
