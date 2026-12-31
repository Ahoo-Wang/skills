from __future__ import annotations
# Observability & self-iteration evaluation engine (`swarm.py retro`): computes delivery quality, spend & waste,
# multi-backend ROI, convergence friction, version comparisons, and calibrated `--strict` anomaly alerts purely from
# immutable receipts (`receipts/` + `ship-receipts/`).

import math
import os
from dataclasses import dataclass

from ahoo_swarm import base, config, gitio, outcome, receipts
from ahoo_swarm.base import SwarmError, parse_json

HOUR_NS = 3600 * 10**9
DAY_NS = 24 * HOUR_NS
UNION_LAST_N = 50
UNION_WINDOW_NS = 24 * HOUR_NS
LOCAL_PREFIXES = ("originless/", "local/")
LOCAL_SLUGS = ("originless-", "local-")
CHURN_ROUNDS = 4
MIN_GREEN_SAMPLE = 5
WAIVER_ALERT_HOLDS = ("gates_missing", "coverage_gap")
# A run with one of these gave no answer. The last three are of gates; one that "failed" did say something about the change.
NON_OK_OUTCOMES = frozenset(("timeout", "invalid", "backend_failed", "interrupted", "scope_violation", "conflict", "mutated", "spawn_failed"))
STAGES = ("architect", "implement", "review", "gate")
RUN_KINDS = frozenset(STAGES)
# Conservative per-million-token fallback rates when a timed-out run has partial usage but no final total_cost_usd.
PARTIAL_RATES = {"input_tokens": 15.0, "output_tokens": 75.0, "cache_read_tokens": 1.5, "cache_creation_tokens": 18.75}


@dataclass(frozen=True)
class RetroOptions:
    all_repos: bool = False
    since_days: float | None = None
    sync: bool = False
    strict: bool = False
    compare_versions: tuple | None = None
    include_local: bool = False


def _is_local_id(repo_id: str) -> bool:
    return repo_id.startswith(LOCAL_PREFIXES)


def _is_local_slug(slug: str) -> bool:
    return slug.startswith(LOCAL_SLUGS)


def _peek_repo_id(folder: str) -> str | None:
    """Read repo_id from the first valid JSON receipt in receipts/ or ship-receipts/."""
    for sub in ("receipts", "ship-receipts"):
        sub_dir = os.path.join(folder, sub)
        if not os.path.isdir(sub_dir):
            continue
        for name in sorted(n for n in os.listdir(sub_dir) if n.endswith(".json") and not n.startswith(".")):
            try:
                with open(os.path.join(sub_dir, name), "rb") as handle:
                    obj = parse_json(handle.read())
                if isinstance(obj, dict) and isinstance(obj.get("repo_id"), str) and obj["repo_id"]:
                    return obj["repo_id"]
            except (OSError, ValueError):
                continue
    return None


def _has_json_files(folder: str) -> bool:
    for sub in ("receipts", "ship-receipts"):
        sub_dir = os.path.join(folder, sub)
        if os.path.isdir(sub_dir) and any(n.endswith(".json") and not n.startswith(".") for n in os.listdir(sub_dir)):
            return True
    return False


def _load_store(store: receipts.Store, include_local: bool) -> tuple:
    """Return (core_receipts, delivery_receipts, corrupt_list)."""
    core, deliv = store.load(), outcome.load_delivery(store)
    drop_override = (not include_local) and ("AHOO_SWARM_STATE_DIR" not in os.environ)
    keep = lambda r: not (drop_override and r.get("state_overridden"))
    return [r for r in core.receipts if keep(r)], [r for r in deliv.receipts if keep(r)], core.corrupt + deliv.corrupt


def _collect_single(cwd: str, opts: RetroOptions, settings: dict, root: str) -> dict:
    repo = gitio.open_repo(cwd)
    rid, _ = gitio.repo_id(repo, settings["host_aliases"])
    store = receipts.Store(rid, root=root)
    sync_res = outcome.sync_outcomes(repo, store, host_aliases=settings.get("host_aliases")) if opts.sync else None
    if _is_local_id(rid) and not opts.include_local:
        return {"core": [], "delivery": [], "corrupt": [], "repos_scanned": 0, "repos_excluded": 1, "sync": sync_res}
    core, deliv, bad = _load_store(store, opts.include_local)
    return {"core": core, "delivery": deliv, "corrupt": bad, "repos_scanned": 1, "repos_excluded": 0, "sync": sync_res}


def _sync_cwd_if_repo(cwd: str, settings: dict, root: str) -> tuple:
    try:
        repo = gitio.open_repo(cwd)
        rid, _ = gitio.repo_id(repo, settings["host_aliases"])
        return rid, outcome.sync_outcomes(repo, receipts.Store(rid, root=root), host_aliases=settings.get("host_aliases"))
    except SwarmError:
        return None, None


def _collect_global(cwd: str, opts: RetroOptions, settings: dict, root: str) -> dict:
    synced_rid, sync_res = _sync_cwd_if_repo(cwd, settings, root) if opts.sync else (None, None)
    repos_dir = os.path.join(root, "repos")
    names = sorted(os.listdir(repos_dir)) if os.path.isdir(repos_dir) else []
    core_all, deliv_all, corrupt_all, scanned, excluded = [], [], [], 0, 0
    for slug in names:
        folder = os.path.join(repos_dir, slug)
        if not os.path.isdir(folder) or not _has_json_files(folder):
            continue
        rid = _peek_repo_id(folder)
        if rid is None:
            if not opts.include_local and _is_local_slug(slug):
                excluded += 1
                continue
            scanned += 1
            corrupt_all.append("%s: unreadable receipts" % folder)
            continue
        store = receipts.Store(rid, root=root)
        if os.path.realpath(store.folder) != os.path.realpath(folder):
            scanned += 1
            corrupt_all.append("%s: repo_id mismatch (%s)" % (folder, rid))
            continue
        if not opts.include_local and _is_local_id(rid):
            excluded += 1
            continue
        scanned += 1
        c, d, bad = _load_store(store, opts.include_local)
        core_all.extend(c)
        deliv_all.extend(d)
        corrupt_all.extend(bad)
    return {
        "core": core_all, "delivery": deliv_all, "corrupt": corrupt_all,
        "repos_scanned": scanned, "repos_excluded": excluded, "sync": sync_res, "synced_repo_id": synced_rid,
    }


def _collect_data(cwd: str, opts: RetroOptions, settings: dict) -> dict:
    """Discover target stores, optionally run outcome sync, and load immutable receipts."""
    root = base.state_root()
    data = _collect_global(cwd, opts, settings, root) if opts.all_repos else _collect_single(cwd, opts, settings, root)
    data["core"].sort(key=lambda r: (r["created_ns"], r["id"]))
    data["delivery"].sort(key=lambda r: (r["created_ns"], r["id"]))
    data["global_active_runs"] = receipts.active_runs(root)
    return data


def _percentile(values: list, pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(math.ceil(pct / 100.0 * len(ordered))) - 1))
    return ordered[idx]


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 4) if den > 0 else None


def _estimate_usd(body: dict) -> tuple:
    """Return (usd_amount, is_estimated) for a review/architect/implement receipt body."""
    cost = body.get("cost_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool):
        return float(cost), False
    usage = body.get("usage")
    is_claude = body.get("family") in (None, "claude") and body.get("backend") in (None, "claude")
    if is_claude and isinstance(usage, dict) and usage.get("cost_estimated_from_partial") is True:
        total = sum(usage.get(k, 0) * rate / 1_000_000.0 for k, rate in PARTIAL_RATES.items())
        if total > 0:
            return round(total, 6), True
    return 0.0, False


def _dedup_cost_map(core: list) -> dict:
    """Return {(repo_id, id): (incremental_usd, is_estimated)} computed once on full sorted core receipts.
    Partial-usage estimates come from a single run's own messages and are added in full without differencing."""
    by_session: dict = {}
    out = {}
    for r in core:
        if r["kind"] not in ("review", "architect", "implement"):
            continue
        usd, est = _estimate_usd(r["body"])
        told = r["body"].get("cost_usd")
        is_told = isinstance(told, (int, float)) and not isinstance(told, bool)  # a run that names no cost says nothing about its session
        if r["kind"] == "implement" and is_told and r["body"].get("session_id"):
            sid = (r["repo_id"], r["body"]["session_id"])
            prev = by_session.get(sid, 0.0)
            delta = usd - prev if usd >= prev else usd
            by_session[sid] = usd
            out[(r["repo_id"], r["id"])] = (round(delta, 6), False)
        else:
            out[(r["repo_id"], r["id"])] = (round(usd, 6), est)
    return out


def _dedup_costs(core: list, cost_map: dict | None = None) -> list:
    costs = _dedup_cost_map(core) if cost_map is None else cost_map
    return [(r, *costs[(r["repo_id"], r["id"])]) for r in core
            if r["kind"] in ("review", "architect", "implement") and (r["repo_id"], r["id"]) in costs]


def _partition_delivery(deliv: list) -> tuple:
    shipped_by_pr, forge_out, human_defect = {}, {}, {}
    for r in deliv:
        b = r["body"]
        key = (r["repo_id"], b["forge"], b["forge_repo"], b["pr_number"])
        if r["kind"] == "shipped":
            shipped_by_pr.setdefault(key, []).append(r)
        elif r["kind"] == "outcome" and b["source"] == "forge" and b["terminal_state"] in ("merged", "closed"):
            forge_out[key] = b
        elif r["kind"] == "outcome" and b["source"] == "human" and b["escaped_defect"] is not None:
            human_defect[key] = b["escaped_defect"]
    return shipped_by_pr, forge_out, human_defect


def _shipped_flags(shipped_by_pr: dict, forge_out: dict, now_ns: int, known_open: set, synced_only: set | None = None) -> tuple:
    updated = sum(1 for k, grp in shipped_by_pr.items()
                  if any(a["body"]["head_sha"] != b["body"]["head_sha"] for a, b in zip(grp, grp[1:]))
                  or (k in forge_out and (forge_out[k]["ship_update_count"] or 0) > 0))
    unsynced = sum(1 for k, grp in shipped_by_pr.items()
                   if k not in forge_out and k not in known_open
                   and (synced_only is None or k[0] in synced_only)
                   and now_ns - grp[0]["created_ns"] > HOUR_NS)
    overlaps = sum(1 for grp in shipped_by_pr.values()
                   if any((r["body"].get("overlap_count") or 0) > 0 or r["body"].get("overlap_waived") for r in grp))
    return updated, unsynced, overlaps


def _delivery_metrics(deliv: list, now_ns: int, known_open: set | None = None, synced_only: set | None = None) -> dict:
    shipped_by_pr, forge_out, human_defect = _partition_delivery(deliv)
    merged_keys = [k for k, b in forge_out.items() if b["terminal_state"] == "merged"]
    green_known = [b["first_push_green"] for b in forge_out.values() if b["first_push_green"] is not None]
    ci_known = [b["ci_real_failures"] for b in forge_out.values() if b["ci_real_failures"] is not None]
    matched_known = [b["first_ship_sha_matched"] for b in forge_out.values() if b["first_ship_sha_matched"] is not None]
    updated_prs, unsynced, overlaps = _shipped_flags(shipped_by_pr, forge_out, now_ns, known_open or set(), synced_only=synced_only)
    escaped = sum(1 for k in merged_keys if human_defect.get(k) is True)
    return {
        "shipped_prs": len(shipped_by_pr), "merged_prs": len(merged_keys),
        "closed_unmerged_prs": len(forge_out) - len(merged_keys),
        "first_push_green_sample": len(green_known),
        "first_push_green_rate": _rate(sum(1 for x in green_known if x), len(green_known)),
        "real_ci_failure_rate": _rate(sum(1 for x in ci_known if x > 0), len(ci_known)),
        "first_ship_sha_matched_rate": _rate(sum(1 for x in matched_known if x), len(matched_known)),
        "ship_update_rate": _rate(updated_prs, len(shipped_by_pr)),
        "escaped_defects": escaped,
        "escaped_defect_rate": _rate(escaped, len(merged_keys)),
        "unsynced_shipped_prs": unsynced,
        "open_pr_overlap_rate": _rate(overlaps, len(shipped_by_pr)),
    }


def _spend_metrics(core: list, merged_prs: int, cost_map: dict | None = None) -> dict:
    costs = _dedup_costs(core, cost_map)
    total = round(sum(c for _, c, _ in costs), 6)
    timeout_usd = round(sum(c for r, c, _ in costs if r["body"].get("outcome") == "timeout"), 6)
    non_ok_usd = round(sum(c for r, c, _ in costs if r["body"].get("outcome") in NON_OK_OUTCOMES), 6)
    est_usd = round(sum(c for _, c, est in costs if est), 6)
    return {
        "total_usd": total,
        "usd_per_merged_pr": round(total / merged_prs, 4) if merged_prs > 0 else None,
        "timeout_waste_usd": timeout_usd,
        "timeout_waste_pct": round(100.0 * timeout_usd / total, 2) if total > 0 else 0.0,
        "non_ok_waste_usd": non_ok_usd,
        "non_ok_waste_pct": round(100.0 * non_ok_usd / total, 2) if total > 0 else 0.0,
        "estimated_partial_usd": est_usd,
    }


def _has_material_gap(body: dict) -> bool:
    if body.get("coverage", {}).get("not_checkable"):
        return True
    return any(g.get("material") for g in (body.get("report") or {}).get("not_checked", []))


def _cache_hit_pct(bodies: list) -> float | None:
    cache_read = sum((b.get("usage") or {}).get("cache_read_tokens", 0) for b in bodies)
    denom = sum((b.get("usage") or {}).get(k, 0) for b in bodies for k in ("input_tokens", "cache_read_tokens", "cache_creation_tokens"))
    return round(100.0 * cache_read / denom, 2) if denom > 0 else None


def _run_stats(bodies: list) -> tuple:
    """(the runs that gave an answer, the numbers of all). Only from the former can be told how long a run takes, and nobody
    measures that of a host."""
    valid = [b for b in bodies if b.get("outcome") not in NON_OK_OUTCOMES]
    timeouts = sum(1 for b in bodies if b.get("outcome") == "timeout")
    told = [b["duration_ms"] for b in valid if b.get("source") != "host" and isinstance(b.get("duration_ms"), int)]
    durations = [ms for ms in told if not isinstance(ms, bool) and ms > 0]
    return valid, {
        "runs": len(bodies), "ok_runs": len(valid), "non_ok_runs": len(bodies) - len(valid),
        "timeout_runs": timeouts, "timeout_rate": _rate(timeouts, len(bodies)),
        "duration_ms_p50": _percentile(durations, 50), "duration_ms_p95": _percentile(durations, 95),
    }


def _stage_metrics(core: list) -> tuple:
    """(share of all runs that ran out of time, the numbers of each stage)"""
    stages = {kind: _run_stats([r["body"] for r in core if r["kind"] == kind])[1] for kind in STAGES}
    timeouts, runs = (sum(stage[key] for stage in stages.values()) for key in ("timeout_runs", "runs"))
    return _rate(timeouts, runs), stages


def _one_backend_stats(bodies: list) -> dict:
    """What a backend finds goes by the runs that gave an answer: one that was refused at once found nothing, and proves nothing."""
    valid, stats = _run_stats(bodies)
    r1 = [b for b in valid if b["mode"] == "blind"]
    r1_blockers = sum(1 for b in r1 for f in b["finding_index"] if f["blocking"])
    approved_blind = [b for b in r1 if b["outcome"] == "approved"]
    return dict(
        stats, invalid_runs=sum(1 for b in bodies if b.get("outcome") == "invalid"),
        blocking_findings=sum(1 for b in valid for f in b["finding_index"] if f["blocking"]),
        blockers_per_r1=round(r1_blockers / len(r1), 3) if r1 else None,
        cache_hit_pct=_cache_hit_pct(valid),
        material_coverage_gap_rate=_rate(sum(1 for b in approved_blind if _has_material_gap(b)), len(approved_blind)),
    )


def _backend_metrics(core: list) -> dict:
    started_backend = {r["id"]: r["body"]["backend"] for r in core if r["kind"] == "started"}
    grouped: dict = {}
    for r in core:
        if r["kind"] != "review":
            continue
        b = r["body"]
        name = started_backend.get(b["run_id"]) or ("host" if b["source"] == "host" else ("codex" if b["family"] == "openai" else "claude"))
        grouped.setdefault(name, []).append(b)
    return {name: _one_backend_stats(bodies) for name, bodies in sorted(grouped.items())}


def _work_line_key(receipt: dict) -> tuple:
    subj = receipt.get("subject") or {}
    return (receipt["repo_id"], subj.get("branch") or subj.get("head_tree") or receipt["id"], subj.get("target_ref") or "")


def _convergence_metrics(core: list, deliv: list, open_pr_overlap_rate: float | None) -> dict:
    trees_by_line: dict = {}
    lines_seen: set = set()
    for r in core:
        if r["kind"] != "review" or not r.get("subject"):
            continue
        key = _work_line_key(r)
        lines_seen.add(key)
        if any(f["blocking"] for f in r["body"]["finding_index"]):
            trees_by_line.setdefault(key, set()).add(r["subject"]["head_tree"])
    counts = [len(trees_by_line.get(k, ())) for k in lines_seen]
    waivers = [r for r in core if r["kind"] == "waiver"]
    hold_counts: dict = {}
    waived_lines: dict = {}
    for w in waivers:
        h = w["body"]["hold"]
        hold_counts[h] = hold_counts.get(h, 0) + 1
        waived_lines.setdefault(h, set()).add(_work_line_key(w))
    shipped_keys = {(r["repo_id"], r["body"]["forge"], r["body"]["forge_repo"], r["body"]["pr_number"])
                    for r in deliv if r["kind"] == "shipped"}
    all_waived = {k for s in waived_lines.values() for k in s}
    denom = max(len(shipped_keys), len(lines_seen), len(all_waived))
    waiver_rates = {h: _rate(len(waived_lines[h]), denom) for h in sorted(hold_counts)}
    rework_hits = max(hold_counts.get("rework_cap", 0), sum(1 for n in counts if n >= CHURN_ROUNDS))
    return {
        "blocking_trees_per_pr": {
            "p50": _percentile(counts, 50), "p95": _percentile(counts, 95), "max": max(counts) if counts else 0,
        },
        "rework_cap_hits": rework_hits,
        "waiver_counts_by_hold": dict(sorted(hold_counts.items())),
        "waiver_rate_by_hold": waiver_rates,
        "open_pr_overlap_rate": open_pr_overlap_rate,
    }


def _union_window(core: list, now_ns: int) -> list:
    """Union window `(last 50 runs) U (last 24h)` so high-volume activity cannot age out recent safety alerts."""
    runs = [r for r in core if r["kind"] in RUN_KINDS]
    last_n = runs[-UNION_LAST_N:]
    cutoff = now_ns - UNION_WINDOW_NS
    recent = [r for r in runs if r["created_ns"] >= cutoff]
    merged = {r["id"]: r for r in (*last_n, *recent)}
    return sorted(merged.values(), key=lambda r: (r["created_ns"], r["id"]))


def _safety_alerts(window: list, corrupt_count: int, escaped_defects: int = 0) -> list:
    alerts = []
    checks = (
        ("isolation_violation", sum(1 for r in window if "isolation_violation" in r["body"].get("reasons", ()))),
        ("model_mismatch", sum(1 for r in window if "model_mismatch" in r["body"].get("reasons", ()))),
        ("model_unconfirmed", sum(1 for r in window if "model_unconfirmed" in r["body"].get("reasons", ()))),
        ("effort_mismatch", sum(1 for r in window if "effort_mismatch" in r["body"].get("reasons", ()))),
        ("routing_conflict", sum(1 for r in window if "routing_conflict" in r["body"].get("reasons", ()))),
        ("corrupt_receipt", corrupt_count),
        ("gate_mutated_tree", sum(1 for r in window if r["kind"] == "gate" and r["body"].get("outcome") == "mutated")),
        ("scope_violated", sum(1 for r in window if r["kind"] == "implement" and r["body"].get("scope_violated") is True)),
        ("cleanup_unconfirmed", sum(1 for r in window if r["body"].get("cleanup") == "unconfirmed")),
        ("escaped_defect", escaped_defects),
    )
    for code, count in checks:
        if count > 0:
            alerts.append({"code": code, "severity": "critical", "count": count, "message": "%s=%d in safety window" % (code, count)})
    return alerts


def _timeout_alerts(window: list, cost_map: dict | None = None) -> list:
    alerts, run_count = [], len(window)
    late = [r["kind"] for r in window if r["body"].get("outcome") == "timeout"]
    by_kind = {kind: late.count(kind) for kind in ("gate", "implement", "review", "architect") if kind in late}
    timeout_rate = len(late) / run_count if run_count > 0 else 0.0
    if timeout_rate > 0.05:
        shares = ", ".join("%s=%d" % pair for pair in by_kind.items())
        alerts.append({"code": "timeout_rate", "severity": "warning", "value": round(timeout_rate, 4), "by_kind": by_kind,
                       "message": "timeout_rate %.1f%% exceeds 5%% (%d/%d; %s)" % (timeout_rate * 100, len(late), run_count, shares)})
    win_spend = _spend_metrics(window, 0, cost_map)
    if win_spend["timeout_waste_pct"] > 10.0:
        alerts.append({"code": "timeout_waste_pct", "severity": "warning", "value": win_spend["timeout_waste_pct"],
                       "message": "timeout_waste_pct %.1f%% exceeds 10%% ($%.2f)" % (win_spend["timeout_waste_pct"], win_spend["timeout_waste_usd"])})
    return alerts


def _failure_alerts(window: list) -> list:
    """Runs that came to nothing. They often cost nothing either, so no other number shows them."""
    alerts = []
    for code, ending in (("backend_failed", "backend_failed"), ("invalid_run", "invalid")):
        failed = [r["body"].get("reasons") or ["unknown"] for r in window if r["body"].get("outcome") == ending]
        if failed:
            named = [reason for reasons in failed for reason in reasons]
            top = sorted(set(named), key=lambda reason: (-named.count(reason), reason))[:3]
            alerts.append({"code": code, "severity": "warning", "count": len(failed), "message": "%s=%d in safety window (%s)" % (
                code, len(failed), ", ".join("%s=%d" % (reason, named.count(reason)) for reason in top))})
    return alerts


def _operational_alerts(window: list, delivery: dict, convergence: dict, global_active: int, cost_map: dict | None = None) -> list:
    alerts = _timeout_alerts(window, cost_map) + _failure_alerts(window)
    fpg, n_fpg = delivery["first_push_green_rate"], delivery["first_push_green_sample"]
    if n_fpg >= MIN_GREEN_SAMPLE and fpg is not None and fpg < 0.80:
        alerts.append({"code": "first_push_green_rate", "severity": "warning", "value": fpg,
                       "message": "first_push_green_rate %.1f%% below 80%% (n=%d)" % (fpg * 100, n_fpg)})
    max_trees = convergence["blocking_trees_per_pr"]["max"]
    if max_trees >= CHURN_ROUNDS:
        alerts.append({"code": "churn_rounds", "severity": "warning", "value": max_trees,
                       "message": "blocking_trees=%d reached churn threshold >=%d" % (max_trees, CHURN_ROUNDS)})
    if delivery["unsynced_shipped_prs"] > 0:
        alerts.append({"code": "unsynced_shipped_prs", "severity": "warning", "value": delivery["unsynced_shipped_prs"],
                       "message": "%d shipped PR(s) older than 1h lack terminal outcome receipts" % delivery["unsynced_shipped_prs"]})
    for hold in WAIVER_ALERT_HOLDS:
        rate = convergence["waiver_rate_by_hold"].get(hold)
        if rate is not None and rate > 0.15:
            alerts.append({"code": "waiver_rate_" + hold, "severity": "warning", "value": rate,
                           "message": "%s waiver rate %.1f%% exceeds 15%%" % (hold, rate * 100)})
    if global_active >= 4:
        alerts.append({"code": "global_active_runs", "severity": "warning", "value": global_active,
                       "message": "global_active_runs=%d (>=4 concurrent CLI runs across host)" % global_active})
    return alerts


def _timeout_tips(by_kind: dict) -> list:
    """What helps depends on what ran out of time."""
    tips = []
    if "gate" in by_kind:
        tips.append("Raise gate timeout_sec in .ahoo-swarm.json / repos.json (or pass `swarm.py gate --timeout SEC`) and limit "
                    "concurrent heavy builds/reviews on the host.")
    if "implement" in by_kind:
        tips.append("Split oversized implement slices or use `swarm.py implement --continue-run` for legitimate 60m+ tasks.")
    if "review" in by_kind or "architect" in by_kind:
        tips.append("Reduce diff size per PR or raise `swarm.py review/architect --timeout SEC`.")
    return tips or ["Split oversized tasks or raise the timeout of the stage that ran out of time."]


def _recommendations(anomalies: list) -> list:
    tips = {
        "scope_violated": "Tighten implement --contract allowed_paths/forbidden_paths and inspect violating_paths before continuing.",
        "isolation_violation": "Inspect run logs immediately and halt affected backend until tool/sandbox isolation is verified.",
        "cleanup_unconfirmed": "Find and end what a run has left behind; only then inspect the worktree and pass `swarm.py implement --recover-crashed`.",
        "routing_conflict": "Run `swarm.py doctor --live` and align the provider/base_url settings of the backend with config.json.",
        "backend_failed": "Run `swarm.py doctor --live` for login and quota, and inspect the logs of the failed runs before retrying.",
        "invalid_run": "Settle the named reasons before running again: an invalid run approves nothing, however little it cost.",
        "timeout_waste_pct": "Investigate timed-out runs in logs and avoid undersized tasks/timeouts that burn tokens without a result.",
        "first_push_green_rate": "Align target-branch .ahoo-swarm.json gates (and merged_argv) with required CI checks.",
        "churn_rounds": "Invoke swarm.py architect before further rework and route high-risk fixes through swarm.py implement.",
        "unsynced_shipped_prs": "Run `swarm.py retro --sync` (or `swarm.py outcome sync`) so merged PR telemetry stays current.",
        "waiver_rate_gates_missing": "Fix or add target-branch .ahoo-swarm.json gates (or merged_argv) to stop recurring gate waivers.",
        "waiver_rate_coverage_gap": "Reduce oversized/binary changed files or refine prompts to eliminate recurring material coverage gaps.",
        "global_active_runs": "Limit concurrent heavy write branches to 2-3 per repo to avoid rate limits and PR overlaps.",
        "corrupt_receipt": "Inspect corrupt receipt files listed in doctor output; never edit receipts manually.",
        "escaped_defect": "Run root-cause analysis on escaped defect PRs and strengthen regression tests and target-branch gates.",
    }
    found = []
    for a in anomalies:
        found += _timeout_tips(a.get("by_kind") or {}) if a["code"] == "timeout_rate" else [tips[a["code"]]] if a["code"] in tips else []
    return found


def _pr_version_map(deliv: list) -> dict:
    """Credit each PR to the cli_version of its first shipped receipt (fallback: earliest receipt for that PR)."""
    first_ship, first_any = {}, {}
    for r in deliv:
        key = (r["repo_id"], r["body"]["forge"], r["body"]["forge_repo"], r["body"]["pr_number"])
        ver = str(r.get("cli_version") or "")
        first_any.setdefault(key, ver)
        if r["kind"] == "shipped" and key not in first_ship:
            first_ship[key] = ver
    return {key: first_ship.get(key, ver) for key, ver in first_any.items()}


def _version_snapshot(core: list, deliv: list, version: str, now_ns: int, cost_map: dict | None = None) -> dict:
    matches = lambda v: v == version or str(v or "").startswith(version)
    vc = [r for r in core if matches(r.get("cli_version"))]
    pr_ver = _pr_version_map(deliv)
    vd = [r for r in deliv if matches(pr_ver.get((r["repo_id"], r["body"]["forge"], r["body"]["forge_repo"], r["body"]["pr_number"])))]
    d = _delivery_metrics(vd, now_ns)
    s = _spend_metrics(vc, d["merged_prs"], cost_map)
    c = _convergence_metrics(vc, vd, d["open_pr_overlap_rate"])
    runs = [r for r in vc if r["kind"] in RUN_KINDS]
    timeouts = sum(1 for r in runs if r["body"].get("outcome") == "timeout")
    return {
        "version": version, "runs": len(runs), "shipped_prs": d["shipped_prs"], "merged_prs": d["merged_prs"],
        "first_push_green_rate": d["first_push_green_rate"],
        "blocking_trees_p50": c["blocking_trees_per_pr"]["p50"], "blocking_trees_max": c["blocking_trees_per_pr"]["max"],
        "timeout_rate": _rate(timeouts, len(runs)), "usd_per_merged_pr": s["usd_per_merged_pr"],
    }


def _compare_versions(core: list, deliv: list, old_ver: str, new_ver: str, now_ns: int, cost_map: dict | None = None) -> dict:
    old = _version_snapshot(core, deliv, old_ver, now_ns, cost_map)
    new = _version_snapshot(core, deliv, new_ver, now_ns, cost_map)
    delta = {}
    for key in ("first_push_green_rate", "blocking_trees_p50", "blocking_trees_max", "timeout_rate", "usd_per_merged_pr"):
        delta[key] = round(new[key] - old[key], 4) if old[key] is not None and new[key] is not None else None
    return {"old": old, "new": new, "delta": delta}


def _window_delivery_receipts(deliv_all: list, win_cutoff: int) -> list:
    """All delivery receipts for PRs with any shipped/outcome event at or after win_cutoff (preserving linked shipped receipts)."""
    active_prs = {
        (r["repo_id"], r["body"]["forge"], r["body"]["forge_repo"], r["body"]["pr_number"])
        for r in deliv_all if r["created_ns"] >= win_cutoff
    }
    return [r for r in deliv_all if (r["repo_id"], r["body"]["forge"], r["body"]["forge_repo"], r["body"]["pr_number"]) in active_prs]


def evaluate(cwd: str, settings: dict, opts: RetroOptions, *, now_ns: int | None = None) -> dict:
    """Compute full retro telemetry, union-window anomaly alerts, optional version comparison, and recommendations."""
    now = base.now_ns() if now_ns is None else now_ns
    raw = _collect_data(cwd, opts, settings)
    core_all, deliv_all = raw["core"], raw["delivery"]
    cost_map = _dedup_cost_map(core_all)
    if opts.since_days is not None:
        cutoff = now - int(opts.since_days * DAY_NS)
        core = [r for r in core_all if r["created_ns"] >= cutoff]
        deliv = _window_delivery_receipts(deliv_all, cutoff)
    else:
        core, deliv = core_all, deliv_all
    known_open = {tuple(item) for item in (raw["sync"] or {}).get("open_prs", ())}
    synced_only = ({raw["synced_repo_id"]} if opts.all_repos and opts.sync and raw.get("synced_repo_id") else None)
    delivery = _delivery_metrics(deliv, now, known_open=known_open, synced_only=synced_only)
    spend = _spend_metrics(core, delivery["merged_prs"], cost_map)
    backends_stats = _backend_metrics(core)
    timeout_rate, stages = _stage_metrics(core)
    convergence = _convergence_metrics(core, deliv, delivery["open_pr_overlap_rate"])
    window = _union_window(core_all, now)
    win_cutoff = min([now - UNION_WINDOW_NS, *(r["created_ns"] for r in window)])
    win_waivers = [r for r in core_all if r["kind"] == "waiver" and r["created_ns"] >= win_cutoff]
    win_deliv = _window_delivery_receipts(deliv_all, win_cutoff)
    win_delivery = _delivery_metrics(win_deliv, now, known_open=known_open, synced_only=synced_only)
    win_convergence = _convergence_metrics(window + win_waivers, win_deliv, win_delivery["open_pr_overlap_rate"])
    anomalies = (
        _safety_alerts(window, len(raw["corrupt"]), win_delivery["escaped_defects"])
        + _operational_alerts(window, win_delivery, win_convergence, raw["global_active_runs"], cost_map)
    )
    result = {
        "scope": "global" if opts.all_repos else "repo",
        "repos_scanned": raw["repos_scanned"], "repos_excluded": raw["repos_excluded"],
        "corrupt_receipts": len(raw["corrupt"]), "global_active_runs": raw["global_active_runs"],
        "since_days": opts.since_days, "safety_window_runs": len(window),
        "sync": raw["sync"], "delivery": delivery, "spend": spend, "backends": backends_stats,
        "timeout_rate": timeout_rate, "stages": stages,
        "convergence": convergence, "anomalies": anomalies, "recommendations": _recommendations(anomalies),
    }
    if opts.compare_versions:
        result["version_comparison"] = _compare_versions(
            core_all, deliv_all, opts.compare_versions[0], opts.compare_versions[1], now, cost_map,
        )
    return result


def render(report: dict) -> str:
    d, s, c = report["delivery"], report["spend"], report["convergence"]
    rows = [
        "retro (%s): repos=%d (excluded=%d) active_runs=%d safety_window=%d" % (
            report["scope"], report["repos_scanned"], report["repos_excluded"], report["global_active_runs"], report["safety_window_runs"]),
        "delivery:   shipped=%d merged=%d first_push_green=%s real_ci_fail=%s updates=%s unsynced=%d" % (
            d["shipped_prs"], d["merged_prs"], d["first_push_green_rate"], d["real_ci_failure_rate"],
            d["ship_update_rate"], d["unsynced_shipped_prs"]),
        "spend:      total=$%.2f usd_per_merged_pr=%s timeout_waste=$%.2f (%.1f%%) non_ok_waste=$%.2f (%.1f%%)" % (
            s["total_usd"], s["usd_per_merged_pr"], s["timeout_waste_usd"], s["timeout_waste_pct"],
            s["non_ok_waste_usd"], s["non_ok_waste_pct"]),
        "converge:   blocking_trees p50=%s p95=%s max=%d rework_cap_hits=%d overlap_rate=%s" % (
            c["blocking_trees_per_pr"]["p50"], c["blocking_trees_per_pr"]["p95"], c["blocking_trees_per_pr"]["max"],
            c["rework_cap_hits"], c["open_pr_overlap_rate"]),
        "stages:     timeout_rate=%s" % report["timeout_rate"],
    ]
    rows += ["stage[%s]: runs=%d non_ok=%d timeouts=%d timeout_rate=%s p50=%sms p95=%sms" % (
        name, one["runs"], one["non_ok_runs"], one["timeout_runs"], one["timeout_rate"], one["duration_ms_p50"], one["duration_ms_p95"])
        for name, one in report["stages"].items() if one["runs"]]
    for name, b in report["backends"].items():
        rows.append("backend[%s]: runs=%d non_ok=%d (invalid=%d timeouts=%d) blockers=%d blockers/r1=%s p50=%sms cache_hit=%s%% gap_rate=%s" % (
            name, b["runs"], b["non_ok_runs"], b["invalid_runs"], b["timeout_runs"], b["blocking_findings"], b["blockers_per_r1"],
            b["duration_ms_p50"], b["cache_hit_pct"], b["material_coverage_gap_rate"]))
    if "version_comparison" in report:
        vc = report["version_comparison"]
        rows.append("compare:    %s -> %s delta=%s" % (vc["old"]["version"], vc["new"]["version"], vc["delta"]))
    rows += ["anomaly[%s]: %s" % (a["severity"], a["message"]) for a in report["anomalies"]]
    rows += ["recommend:  " + tip for tip in report["recommendations"]]
    return "\n".join(rows)
