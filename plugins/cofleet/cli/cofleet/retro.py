from __future__ import annotations
# Observability & self-iteration evaluation engine (`cofleet.py retro`): computes delivery quality, spend & waste,
# multi-backend ROI, convergence friction, version comparisons, and calibrated `--strict` anomaly alerts purely from
# immutable receipts (`receipts/` + `ship-receipts/`). Only the attribution of spend to branches goes by the place records beside them too.

import contextlib
import math
import os
from dataclasses import dataclass

from cofleet import base, gitio, outcome, policy, receipts, work_ops
from cofleet.base import SwarmError, parse_json

HOUR_NS = 3600 * 10**9
DAY_NS = 24 * HOUR_NS
UNION_LAST_N = 50
UNION_WINDOW_NS = 24 * HOUR_NS
LOCAL_PREFIXES = ("originless/", "local/")
LOCAL_SLUGS = ("originless-", "local-")
CHURN_ROUNDS = 4
MIN_GREEN_SAMPLE = 5
MIN_WAIVER_SAMPLE = 5
MIN_GATE_SAMPLE = 5
GATE_FAIL_THRESHOLD = 0.30
WAIVER_ALERT_HOLDS = ("gates_missing", "coverage_gap")
CANARY_PRS = 10  # merged PRs of each version, below which a comparison says nothing
GREEN_DROP = 5  # percentage points, whole so that nothing is rounded
ESCAPE_WINDOW, ESCAPE_LIMIT = 20, 2  # of so many merged PRs, so many that CI has failed although the gates had passed here
# A run with one of these gave no answer. The last three are of gates; one that "failed" did say something about the change.
NON_OK_OUTCOMES = frozenset(("timeout", "invalid", "backend_failed", "interrupted", "scope_violation", "conflict", "mutated", "spawn_failed"))
STAGES = ("architect", "implement", "review", "gate")
RUN_KINDS = frozenset(STAGES)
PAID_KINDS = ("review", "architect", "implement")
STORED = ("core", "delivery", "corrupt", "places", "bad_places")  # the lists that `_load_store` gives, in this order
TOP_BRANCHES = 20  # so many are told one by one, and the others as one sum
USUAL_BRANCHES = ("main", "master", "HEAD")  # those that `status --redact` names too, so that the two can be compared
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
    redact: bool = False


def _json_files(folder: str) -> list:
    """The paths of all receipts below the folder of a repository."""
    subs = [os.path.join(folder, sub) for sub in ("receipts", "ship-receipts")]
    return [os.path.join(sub, name) for sub in subs if os.path.isdir(sub)
            for name in sorted(os.listdir(sub)) if name.endswith(".json") and not name.startswith(".")]


def _peek_repo_id(paths: list) -> str | None:
    """Read repo_id from the first valid JSON receipt."""
    for path in paths:
        with contextlib.suppress(OSError, ValueError):
            with open(path, "rb") as handle:
                obj = parse_json(handle.read())
            if isinstance(obj, dict) and isinstance(obj.get("repo_id"), str) and obj["repo_id"]:
                return obj["repo_id"]
    return None


def _load_store(store: receipts.Store, include_local: bool) -> tuple:
    """Return the lists of STORED. The places, each with its repo_id, are read after the receipts: every run notes its place before it has a
    receipt, so no receipt is found here whose place is not there yet. One that cannot be read is no corrupt receipt, and holds nothing."""
    core, deliv, bad_places = store.load(), outcome.load_delivery(store), []
    places = [(store.repo_id, place) for place in work_ops.load_places(store, bad_places).values()]
    drop_override = (not include_local) and ("COFLEET_STATE_DIR" not in os.environ)
    keep = lambda r: not (drop_override and r.get("state_overridden"))
    return [r for r in core.receipts if keep(r)], [r for r in deliv.receipts if keep(r)], core.corrupt + deliv.corrupt, places, bad_places


def _here(cwd: str, settings: dict, root: str) -> tuple:
    repo = gitio.open_repo(cwd)
    return repo, receipts.Store(gitio.repo_id(repo, settings["host_aliases"])[0], root=root)


def _collect_single(cwd: str, opts: RetroOptions, settings: dict, root: str) -> dict:
    repo, store = _here(cwd, settings, root)
    sync_res = outcome.sync_outcomes(repo, store, host_aliases=settings.get("host_aliases")) if opts.sync else None
    is_left_out = store.repo_id.startswith(LOCAL_PREFIXES) and not opts.include_local
    found = [[] for _ in STORED] if is_left_out else _load_store(store, opts.include_local)
    return dict(zip(STORED, found), repos_scanned=int(not is_left_out), repos_excluded=int(is_left_out), sync=sync_res, here=store.repo_id)


def _collect_global(cwd: str, opts: RetroOptions, settings: dict, root: str) -> dict:
    data = {"core": [], "delivery": [], "corrupt": [], "places": [], "bad_places": [], "repos_scanned": 0, "repos_excluded": 0, "sync": None, "here": None}
    with contextlib.suppress(SwarmError):  # also outside of a repository, and when its forge does not answer
        repo, store = _here(cwd, settings, root)
        data["here"] = store.repo_id
        data["sync"] = outcome.sync_outcomes(repo, store, host_aliases=settings.get("host_aliases")) if opts.sync else None
    repos_dir = os.path.join(root, "repos")
    for slug in sorted(os.listdir(repos_dir)) if os.path.isdir(repos_dir) else ():
        folder = os.path.join(repos_dir, slug)
        paths = _json_files(folder)
        if not paths:
            continue
        rid = _peek_repo_id(paths)
        # Nobody but the folder says where an unreadable receipt is from, and a receipt may lie about the folder that it is in.
        is_wrong = rid is not None and os.path.realpath(receipts.Store(rid, root=root).folder) != os.path.realpath(folder)
        is_local = slug.startswith(LOCAL_SLUGS) if rid is None else rid.startswith(LOCAL_PREFIXES) and not is_wrong
        if is_local and not opts.include_local:
            data["repos_excluded"] += 1
            continue
        data["repos_scanned"] += 1
        if rid is None or is_wrong:
            data["corrupt"].append("%s: %s" % (folder, "repo_id mismatch (%s)" % rid if is_wrong else "unreadable receipts"))
            continue
        for name, found in zip(STORED, _load_store(receipts.Store(rid, root=root), opts.include_local)):
            data[name].extend(found)
    return data


def _collect_data(cwd: str, opts: RetroOptions, settings: dict) -> dict:
    """Discover target stores, optionally run outcome sync, and load immutable receipts."""
    root = base.state_root()
    data = (_collect_global if opts.all_repos else _collect_single)(cwd, opts, settings, root)
    for name in ("core", "delivery"):
        data[name].sort(key=lambda r: (r["created_ns"], r["id"]))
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
    for r in (r for r in core if r["kind"] in PAID_KINDS):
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
    return [(r, *costs[(r["repo_id"], r["id"])]) for r in core if r["kind"] in PAID_KINDS and (r["repo_id"], r["id"]) in costs]


def _pr_key(receipt: dict) -> tuple:
    return (receipt["repo_id"], *outcome._pr_key(receipt))


def _partition_delivery(deliv: list) -> tuple:
    """({PR: its shipped receipts}, {PR: how it ended, by the last receipt}, {PR: whether a defect got out, by the last that says so})"""
    shipped_by_pr, forge_out, human_defect = {}, {}, {}
    for r in deliv:
        b, key = r["body"], _pr_key(r)
        if r["kind"] == "shipped":
            shipped_by_pr.setdefault(key, []).append(r)
        elif r["kind"] == "outcome" and b["source"] == "forge" and b["terminal_state"] in ("merged", "closed"):
            forge_out[key] = b
        elif r["kind"] == "outcome" and b["source"] == "human" and b["escaped_defect"] is not None:
            human_defect[key] = b["escaped_defect"]
    return shipped_by_pr, forge_out, human_defect


def _unsynced(shipped_by_pr: dict, forge_out: dict, now_ns: int, known_open: set) -> list:
    """The repositories of the PRs that were shipped more than an hour ago, one for each PR of which nobody knows what became."""
    return [k[0] for k, grp in shipped_by_pr.items() if k not in forge_out and k not in known_open and now_ns - grp[0]["created_ns"] > HOUR_NS]


def _shipped_flags(shipped_by_pr: dict, forge_out: dict) -> tuple:
    updated = sum(1 for k, grp in shipped_by_pr.items()
                  if any(a["body"]["head_sha"] != b["body"]["head_sha"] for a, b in zip(grp, grp[1:]))
                  or (k in forge_out and (forge_out[k]["ship_update_count"] or 0) > 0))
    overlaps = sum(1 for grp in shipped_by_pr.values()
                   if any((r["body"].get("overlap_count") or 0) > 0 or r["body"].get("overlap_waived") for r in grp))
    return updated, overlaps


def _delivery_metrics(deliv: list, now_ns: int, known_open: set | None = None, synced_only: set | None = None) -> dict:
    """A rate counts only the PRs of which the answer is known, and is None when there are none: no answer is not a good one."""
    shipped_by_pr, forge_out, human_defect = _partition_delivery(deliv)
    merged_keys = [k for k, b in forge_out.items() if b["terminal_state"] == "merged"]
    green, ci, matched = ([b[name] for b in forge_out.values() if b[name] is not None]
                          for name in ("first_push_green", "ci_real_failures", "first_ship_sha_matched"))
    updated_prs, overlaps = _shipped_flags(shipped_by_pr, forge_out)
    unsynced = [rid for rid in _unsynced(shipped_by_pr, forge_out, now_ns, known_open or set()) if synced_only is None or rid in synced_only]
    labels = [human_defect[k] for k in merged_keys if k in human_defect]
    return {
        "shipped_prs": len(shipped_by_pr), "merged_prs": len(merged_keys),
        "closed_unmerged_prs": len(forge_out) - len(merged_keys),
        "first_push_green_sample": len(green), "first_push_green_rate": _rate(sum(1 for x in green if x), len(green)),
        "real_ci_failure_rate": _rate(sum(1 for x in ci if x > 0), len(ci)),
        "first_ship_sha_matched_rate": _rate(sum(1 for x in matched if x), len(matched)),
        "ship_update_rate": _rate(updated_prs, len(shipped_by_pr)),
        "escaped_defects": sum(1 for k, has_escaped in human_defect.items() if has_escaped and k in shipped_by_pr),
        "escaped_defect_rate": _rate(sum(labels), len(labels)),
        "defect_label_coverage": _rate(len(labels), len(merged_keys)),
        "unsynced_shipped_prs": len(unsynced),
        "open_pr_overlap_rate": _rate(overlaps, len(shipped_by_pr)),
    }


def _open_escapes(deliv: list) -> int:
    """The PRs with a defect that got out, of which nobody has recorded a root cause since, or taken it back. That does not get better with
    age, so it goes by all receipts that there are."""
    is_open: dict = {}
    for r in (r for r in deliv if r["kind"] == "outcome" and r["body"]["source"] == "human"):
        if r["body"]["root_cause"] or r["body"]["escaped_defect"] is not None:
            is_open[_pr_key(r)] = r["body"]["escaped_defect"] is True and not r["body"]["root_cause"]
    return sum(is_open.values())


def _spend_metrics(core: list, merged_prs: int, cost_map: dict | None = None) -> dict:
    costs = _dedup_costs(core, cost_map)
    total = round(sum(c for _, c, _ in costs), 6)
    timeout_usd = round(sum(c for r, c, _ in costs if r["body"].get("outcome") == "timeout"), 6)
    non_ok_usd = round(sum(c for r, c, _ in costs if r["body"].get("outcome") in NON_OK_OUTCOMES), 6)
    return {
        "total_usd": total,
        "usd_per_merged_pr": round(total / merged_prs, 4) if merged_prs > 0 else None,
        "timeout_waste_usd": timeout_usd,
        "timeout_waste_pct": round(100.0 * timeout_usd / total, 2) if total > 0 else 0.0,
        "non_ok_waste_usd": non_ok_usd,
        "non_ok_waste_pct": round(100.0 * non_ok_usd / total, 2) if total > 0 else 0.0,
        "estimated_partial_usd": round(sum(c for _, c, est in costs if est), 6),
    }


def _where(receipt: dict, place: dict) -> str | None:
    """On which branch a run was: by the subject of its receipt, also when that says that it was on none, and only without a subject by its place
    record. One on no branch goes by its worktree, and None is for what nobody knows. No branch has a colon in its name, so a worktree is never
    taken for one."""
    if receipt["kind"] == "architect" and work_ops.is_reconstructed_design(place, receipt):
        place = {}  # the branch in it may be that of the `implement` run that made it up
    worktree = place.get("worktree_id") or receipt["body"].get("worktree_id")
    branch = (place if receipt["subject"] is None else receipt["subject"]).get("branch")
    return branch or ("wt:" + worktree if worktree else None)


def _redact_where(label: str) -> str:
    """A branch gets the mark that it has in `status --redact`."""
    if label.startswith("wt:"):
        return _tag("wt", label[len("wt:"):], 8)
    return label if label in USUAL_BRANCHES else _tag("branch", label, 8)


def _sum_usd(runs: list) -> float:
    return round(sum(usd for _, usd in runs), 6)


def _branch_row(repo_id: str, label: str, runs: list, opts: RetroOptions) -> dict:
    """The numbers of a branch. `runs` has the (receipt, USD) of each run on it."""
    row = {"repo": _repo_label(repo_id, opts.redact)} if opts.all_repos else {}
    return dict(
        row, branch=_redact_where(label) if opts.redact else label, runs=len(runs), usd=_sum_usd(runs), duration_ms=_total_ms([r["body"] for r, _ in runs]),
        by_kind={kind: _sum_usd([run for run in runs if run[0]["kind"] == kind]) for kind in PAID_KINDS})


def _attribution(costs: list, raw: dict, opts: RetroOptions) -> dict:
    """What was spent on each branch. `costs` has of each run only what it has added to its session, so a session that went over two branches
    counts for both with its own part, and all parts together are the `total_usd` of the spend."""
    places = {(repo_id, place["run_id"]): place for repo_id, place in raw["places"]}
    by_label: dict = {}
    for r, usd, _ in costs:
        label = _where(r, places.get((r["repo_id"], r["id"]), {}))
        by_label.setdefault((r["repo_id"], label), []).append((r, usd))
    lost = [run for (_, label), runs in by_label.items() if label is None for run in runs]
    rows = [_branch_row(repo_id, label, runs, opts) for (repo_id, label), runs in by_label.items() if label is not None]
    rows.sort(key=lambda row: (-row["usd"], -row["runs"], row["branch"], row.get("repo", "")))
    known, unknown, others = round(sum(row["usd"] for row in rows), 6), _sum_usd(lost), [row["usd"] for row in rows[TOP_BRANCHES:]]
    return {
        "attributed_usd": known, "unattributed_usd": unknown,
        "unattributed_pct": round(100.0 * unknown / (known + unknown), 2) if known + unknown > 0 else None,
        "unattributed_runs": len(lost), "unreadable_records": len(raw["bad_places"]),
        "other_branches": {"count": len(others), "usd": round(sum(others), 6)}, "by_branch": rows[:TOP_BRANCHES],
    }


def _has_material_gap(body: dict) -> bool:
    if body.get("coverage", {}).get("not_checkable"):
        return True
    return any(g.get("material") for g in (body.get("report") or {}).get("not_checked", []))


def _cache_hit_pct(bodies: list, *, inclusive: bool = False) -> float | None:
    """The share of all prompts that came from the cache. Codex counts the cached ones as input tokens too, whatever model answers; Claude Code does not."""
    total_read = total = 0
    for b in bodies:
        usage = b.get("usage") or {}
        fresh, read, made = (usage.get(k, 0) for k in ("input_tokens", "cache_read_tokens", "cache_creation_tokens"))
        has_cached = inclusive or b.get("family") == "openai" or b.get("read_evidence") == "shell_heuristic"
        total_read, total = total_read + read, total + (max(fresh, read + made) if has_cached else fresh + read + made)
    return round(100.0 * total_read / total, 2) if total > 0 else None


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
    """(share of all runs that ran out of time, the numbers of each stage). A gate that failed gave an answer, and not the one that is wanted."""
    stages = {kind: _run_stats([r["body"] for r in core if r["kind"] == kind])[1] for kind in STAGES}
    gates = [r["body"] for r in core if r["kind"] == "gate"]
    endings = [b.get("outcome") for b in gates]
    failed_ms = sum(ms for b in gates if b.get("outcome") != "passed"
                    for ms in (b.get("duration_ms"),) if isinstance(ms, int) and not isinstance(ms, bool) and ms > 0)
    stages["gate"].update(passed_runs=endings.count("passed"), failed_runs=endings.count("failed"),
                          fail_rate=_rate(endings.count("failed"), len(gates)), failed_duration_ms=failed_ms)
    timeouts, runs = (sum(stage[key] for stage in stages.values()) for key in ("timeout_runs", "runs"))
    return _rate(timeouts, runs), stages


def _one_backend_stats(bodies: list, backend: str = "") -> dict:
    """What a backend finds goes by the runs that gave an answer: one that was refused at once found nothing, and proves nothing."""
    valid, stats = _run_stats(bodies)
    r1 = [b for b in valid if b["mode"] == "blind"]
    r1_blockers = sum(1 for b in r1 for f in b["finding_index"] if f["blocking"])
    approved_blind = [b for b in r1 if b["outcome"] == "approved"]
    return dict(
        stats, invalid_runs=sum(1 for b in bodies if b.get("outcome") == "invalid"),
        blocking_findings=sum(1 for b in valid for f in b["finding_index"] if f["blocking"]),
        blockers_per_r1=round(r1_blockers / len(r1), 3) if r1 else None,
        cache_hit_pct=_cache_hit_pct(valid, inclusive=(backend == "codex")),
        material_coverage_gap_rate=_rate(sum(1 for b in approved_blind if _has_material_gap(b)), len(approved_blind)),
    )


def _backend_metrics(core: list, all_core: list | None = None) -> dict:
    started_backend = {r["id"]: r["body"]["backend"] for r in (all_core if all_core is not None else core) if r["kind"] == "started"}
    grouped: dict = {}
    for b in (r["body"] for r in core if r["kind"] == "review"):
        fallback = "host" if b["source"] == "host" else ("codex" if b["family"] == "openai" or b.get("read_evidence") == "shell_heuristic" else "claude")
        grouped.setdefault(started_backend.get(b["run_id"]) or fallback, []).append(b)
    return {name: _one_backend_stats(bodies, backend=name) for name, bodies in sorted(grouped.items())}


def _work_line_key(receipt: dict) -> tuple:
    subj = receipt.get("subject") or {}
    return (receipt["repo_id"], subj.get("branch") or subj.get("head_tree") or receipt["id"], subj.get("target_ref") or "")


def _waiver_metrics(waivers: list, lines_seen: set, shipped_prs: int, merged_prs: int) -> dict:
    """How often the user had to let something go. The sample of a rate is the pieces of work that there were, waived or not."""
    waived_lines: dict = {}
    for w in waivers:
        waived_lines.setdefault(w["body"]["hold"], set()).add(_work_line_key(w))
    holds, methods = ([w["body"]["hold"] for w in waivers], [w["body"]["confirmation"]["method"] for w in waivers])
    sample = max(shipped_prs, len(lines_seen.union(*waived_lines.values())))
    return {
        "waivers_per_merged_pr": _rate(len(waivers), merged_prs), "waiver_sample": sample,
        "waiver_counts_by_hold": {hold: holds.count(hold) for hold in sorted(waived_lines)},
        "waiver_rate_by_hold": {hold: _rate(len(waived_lines[hold]), sample) for hold in sorted(waived_lines)},
        "confirmation_methods": {method: methods.count(method) for method in ("hook", "tty")},
    }


def _holding_reviews(core_all: list) -> set:
    """The ids of the reviews that held their tree, as `policy` counts them for the `rework_cap`. A finding that a dispute on that very tree has
    shown to be none holds nothing, but whoever wanted another approach is not answered by that."""
    by_repo, authors, found = {}, {}, set()
    for r in core_all:
        by_repo.setdefault(r["repo_id"], []).append(r)
        if r["kind"] == "started":
            authors.setdefault(_work_line_key(r), set()).update(r["body"]["authors"])
    for r in (r for r in core_all if r["kind"] == "review" and r.get("subject")):
        is_asked, wrote = r["body"]["outcome"] != "redesign_required", authors.get(_work_line_key(r), set())
        if any(not (is_asked and receipts.is_taken_back(uid, r, by_repo[r["repo_id"]], wrote)) for uid, _ in receipts.blocking(r)):
            found.add(r["id"])
    return found


def _held_trees(core: list, holding: set) -> dict:
    """{line of work that was reviewed: {tree: when a review first held it}}, the trees in the order of these reviews."""
    found: dict = {}
    for r in (r for r in core if r["kind"] == "review" and r.get("subject")):
        trees = found.setdefault(_work_line_key(r), {})
        if r["id"] in holding:
            trees.setdefault(r["subject"]["head_tree"], r["created_ns"])
    return found


def _rework_limits(core_all: list, held: dict) -> dict:
    """{line of work: how many held trees end it}, as by `policy.Lineage.rework_limit`: a design for a rework lifts that by itself, once for each
    time that one came after another tree was held. A waiver of the user does not count here, because it says that the limit was reached."""
    after: dict = {}
    for r in (r for r in core_all if r["kind"] == "architect" and r["body"]["outcome"] == "ok" and policy.REWORK_GUIDE in r["body"]["input_sha256"]):
        key = _work_line_key(r)
        after.setdefault(key, set()).add(sum(1 for at in held.get(key, {}).values() if at < r["created_ns"]))
    return {key: policy.REWORK_LIMIT + policy.LIFT * min(policy.MAX_LIFTS, len(after.get(key, set()) - {0})) for key in held}


def _convergence_metrics(core: list, delivery: dict, core_all: list) -> dict:
    """The friction in `core`. What was disputed or designed anew, and how many trees were held before, is told by all receipts: the limit was hit
    here when a tree in `core` is the one that reached it, or a later one."""
    holding = _holding_reviews(core_all)
    trees_by_line, held = _held_trees(core, holding), _held_trees(core_all, holding)
    counts, limits = [len(trees) for trees in trees_by_line.values()], _rework_limits(core_all, held)
    capped = sum(1 for key, trees in trees_by_line.items() if not trees.keys().isdisjoint(list(held[key])[limits[key] - 1:]))
    waived = _waiver_metrics([r for r in core if r["kind"] == "waiver"], set(trees_by_line), delivery["shipped_prs"], delivery["merged_prs"])
    return dict(
        waived, blocking_trees_per_pr={"p50": _percentile(counts, 50), "p95": _percentile(counts, 95), "max": max(counts, default=0)},
        rework_cap_hits=max(waived["waiver_counts_by_hold"].get("rework_cap", 0), capped), open_pr_overlap_rate=delivery["open_pr_overlap_rate"],
    )


def _union_window(core: list, now_ns: int) -> list:
    """Union window `(last 50 runs) U (last 24h)` so high-volume activity cannot age out recent safety alerts."""
    runs = [r for r in core if r["kind"] in RUN_KINDS]
    recent = [r for r in runs if r["created_ns"] >= now_ns - UNION_WINDOW_NS]
    merged = {r["id"]: r for r in (*runs[-UNION_LAST_N:], *recent)}
    return sorted(merged.values(), key=lambda r: (r["created_ns"], r["id"]))


def _alert(code: str, message: str, severity: str = "warning", **facts) -> dict:
    return {"code": code, "severity": severity, **facts, "message": message}


def _safety_alerts(window: list, corrupt_count: int, open_escapes: int = 0) -> list:
    reasons = [reason for r in window for reason in set(r["body"].get("reasons") or ())]
    checks = [(code, reasons.count(code)) for code in ("isolation_violation", "model_mismatch", "model_unconfirmed", "effort_mismatch")] + [
        ("corrupt_receipt", corrupt_count),
        ("gate_mutated_tree", sum(1 for r in window if r["kind"] == "gate" and r["body"].get("outcome") == "mutated")),
        ("scope_violated", sum(1 for r in window if r["kind"] == "implement" and r["body"].get("scope_violated") is True)),
        ("cleanup_unconfirmed", sum(1 for r in window if r["body"].get("cleanup") == "unconfirmed")),
    ]
    alerts = [_alert(code, "%s=%d in safety window" % (code, count), "critical", count=count) for code, count in checks if count > 0]
    if open_escapes:
        alerts.append(_alert("escaped_defect", "escaped_defect=%d without a recorded root cause, however old" % open_escapes, "critical", count=open_escapes))
    return alerts


def _timeout_alerts(window: list, cost_map: dict | None = None) -> list:
    alerts, run_count = [], len(window)
    late = [r["kind"] for r in window if r["body"].get("outcome") == "timeout"]
    by_kind = {kind: late.count(kind) for kind in ("gate", "implement", "review", "architect") if kind in late}
    timeout_rate = len(late) / run_count if run_count > 0 else 0.0
    if timeout_rate > 0.05:
        shares = ", ".join("%s=%d" % pair for pair in by_kind.items())
        alerts.append(_alert("timeout_rate", "timeout_rate %.1f%% exceeds 5%% (%d/%d; %s)" % (timeout_rate * 100, len(late), run_count, shares),
                             value=round(timeout_rate, 4), by_kind=by_kind))
    spend = _spend_metrics(window, 0, cost_map)
    if spend["timeout_waste_pct"] > 10.0:
        alerts.append(_alert("timeout_waste_pct", "timeout_waste_pct %.1f%% exceeds 10%% ($%.2f)" % (
            spend["timeout_waste_pct"], spend["timeout_waste_usd"]), value=spend["timeout_waste_pct"]))
    return alerts


def _failure_alerts(window: list) -> list:
    """Runs that came to nothing. They often cost nothing either, so no other number shows them."""
    alerts = []
    for code, ending in (("backend_failed", "backend_failed"), ("invalid_run", "invalid")):
        failed = [r["body"].get("reasons") or ["unknown"] for r in window if r["body"].get("outcome") == ending]
        if failed:
            named = [reason for reasons in failed for reason in reasons]
            top = sorted(set(named), key=lambda reason: (-named.count(reason), reason))[:3]
            alerts.append(_alert(code, "%s=%d in safety window (%s)" % (
                code, len(failed), ", ".join("%s=%d" % (reason, named.count(reason)) for reason in top)), count=len(failed)))
    return alerts


def _has_failed(body: dict) -> bool:
    """Whether CI has found a real failure in a merged PR. As long as other checks go on nobody knows how many there will be, but one that has
    failed by its name is one already."""
    failures = body["ci_real_failures"]
    return failures > 0 if failures is not None else (body["note"] or "").startswith("failed checks: ")


def _gate_escape_alerts(deliv: list, core=()) -> list:
    """What CI has found in a commit although its gates had passed here. Once can happen; again, and that check belongs into a gate. The last
    PRs are those that were merged last, in whatever order somebody has asked about them. A pass that was carried from another commit does not
    count, and a gate whose receipt is not in `core` is taken to have run on the commit that was shipped."""
    shipped_by_pr, forge_out, _ = _partition_delivery(deliv)
    gate_heads = {(r["repo_id"], r["id"]): (r["subject"] or {}).get("head_sha") for r in core if r["kind"] == "gate"}
    merged = [r for r in deliv if r["body"] is forge_out.get(_pr_key(r)) and r["body"]["terminal_state"] == "merged"]
    last = sorted(merged, key=lambda r: (outcome._merged_ns(r), r["created_ns"]))[-ESCAPE_WINDOW:]
    count = sum(1 for r in last if _has_failed(r["body"]) and any(sent["body"]["head_sha"] == r["body"]["final_head_sha"] and any(
        gate_heads.get((sent["repo_id"], gid), sent["body"]["head_sha"]) == r["body"]["final_head_sha"] for gid in sent["body"]["gate_receipt_ids"])
        for sent in shipped_by_pr.get(_pr_key(r), ())))
    text = "%d of the last %d merged PR(s) had real CI failures after their local gates had passed" % (count, len(last))
    return [_alert("recurring_gate_escape", text, count=count)] if count >= ESCAPE_LIMIT else []


def _tag(prefix: str, text: str, size: int = 12) -> str:
    return "%s:%s" % (prefix, base.sha256(text.encode("utf-8", "surrogateescape"))[:size])


def _repo_label(repo_id: str, redact: bool) -> str:
    return _tag("repo", repo_id) if redact else repo_id


def _total_ms(bodies: list) -> int:
    """How long runs took, all together. Nobody measures that of a host: its number is the time from the export to the import."""
    told = [b.get("duration_ms") for b in bodies if b.get("source") != "host"]
    return sum(ms for ms in told if isinstance(ms, int) and not isinstance(ms, bool) and ms > 0)


def _top_counts(names: list, limit: int = 3) -> tuple:
    """({name: count} for the top `limit` entries, formatted summary)."""
    top = sorted(set(names), key=lambda name: (-names.count(name), name))[:limit]
    return {name: names.count(name) for name in top}, ", ".join("%s=%d" % (name, names.count(name)) for name in top)


def _gate_label(name: str, redact: bool) -> str:
    return _tag("gate", name) if redact else name


def _repo_gate_alert(rid: str, rows: list, *, all_repos: bool, redact: bool) -> dict | None:
    failed = [r["body"] for r in rows if r["body"].get("outcome") == "failed"]
    rate = len(failed) / len(rows) if rows else 0.0
    if len(rows) < MIN_GATE_SAMPLE or rate <= GATE_FAIL_THRESHOLD:
        return None
    waste_ms = _total_ms(failed)
    by_gate, gates_txt = _top_counts([_gate_label(b.get("gate_id") or "unknown", redact) for b in failed])
    label = _repo_label(rid, redact) if all_repos else ""
    where = " in %s" % label if label else ""
    msg = "gate_fail_rate %.1f%% exceeds %d%%%s (%d/%d, %.1fm wasted; %s)" % (
        rate * 100, int(GATE_FAIL_THRESHOLD * 100), where, len(failed), len(rows), waste_ms / 60000.0, gates_txt)
    extra = {"repo": label} if label else {}
    return _alert("gate_fail_rate", msg, value=round(rate, 4), count=len(failed), runs=len(rows), wasted_ms=waste_ms, by_gate=by_gate, **extra)


def _gate_alerts(window: list, *, all_repos: bool = False, redact: bool = False) -> list:
    """Per-repo gate failure rate so a healthy repo never masks a broken one, plus immediate spawn_failed alerts."""
    by_repo, spawned = {}, []
    for r in (r for r in window if r["kind"] == "gate"):
        by_repo.setdefault(r["repo_id"], []).append(r)
        if r["body"].get("outcome") == "spawn_failed":
            spawned.append(_gate_label(r["body"].get("gate_id") or "unknown", redact))
    alerts = [a for rid, rows in sorted(by_repo.items()) for a in (_repo_gate_alert(rid, rows, all_repos=all_repos, redact=redact),) if a]
    if spawned:
        by_gate, gates_txt = _top_counts(spawned)
        alerts.append(_alert("gate_spawn_failed", "gate_spawn_failed=%d in safety window (%s)" % (len(spawned), gates_txt),
                             count=len(spawned), by_gate=by_gate))
    return alerts


def _operational_alerts(window: list, delivery: dict, convergence: dict, cost_map: dict | None = None,
                        *, all_repos: bool = False, redact: bool = False) -> list:
    alerts = _timeout_alerts(window, cost_map) + _failure_alerts(window) + _gate_alerts(window, all_repos=all_repos, redact=redact)
    fpg, n_fpg = delivery["first_push_green_rate"], delivery["first_push_green_sample"]
    if n_fpg >= MIN_GREEN_SAMPLE and fpg is not None and fpg < 0.80:
        alerts.append(_alert("first_push_green_rate", "first_push_green_rate %.1f%% below 80%% (n=%d)" % (fpg * 100, n_fpg), value=fpg))
    max_trees = convergence["blocking_trees_per_pr"]["max"]
    if max_trees >= CHURN_ROUNDS:
        alerts.append(_alert("churn_rounds", "blocking_trees=%d reached churn threshold >=%d" % (max_trees, CHURN_ROUNDS), value=max_trees))
    unsynced = delivery["unsynced_shipped_prs"]
    if unsynced > 0:
        alerts.append(_alert("unsynced_shipped_prs", "%d shipped PR(s) older than 1h lack terminal outcome receipts" % unsynced, value=unsynced))
    for hold in WAIVER_ALERT_HOLDS if convergence["waiver_sample"] >= MIN_WAIVER_SAMPLE else ():
        rate = convergence["waiver_rate_by_hold"].get(hold)
        if rate is not None and rate > 0.15:
            alerts.append(_alert("waiver_rate_" + hold, "%s waiver rate %.1f%% exceeds 15%% (n=%d)" % (
                hold, rate * 100, convergence["waiver_sample"]), value=rate))
    return alerts


def _timeout_tips(by_kind: dict) -> list:
    """What helps depends on what ran out of time."""
    tips = []
    if "gate" in by_kind:
        tips.append("Raise gate timeout_sec in .cofleet.json (or pass `cofleet.py gate --timeout SEC`) and limit "
                    "concurrent heavy builds/reviews on the host.")
    if "implement" in by_kind:
        tips.append("Split oversized implement slices or use `cofleet.py implement --continue-run` for legitimate 60m+ tasks.")
    if "review" in by_kind or "architect" in by_kind:
        tips.append("Reduce diff size per PR or raise `cofleet.py review/architect --timeout SEC`.")
    return tips or ["Split oversized tasks or raise the timeout of the stage that ran out of time."]


def _recommendations(anomalies: list) -> list:
    tips = {
        "scope_violated": "Tighten implement --contract allowed_paths/forbidden_paths and inspect violating_paths before continuing.",
        "isolation_violation": "Inspect run logs immediately and halt affected backend until tool/sandbox isolation is verified.",
        "cleanup_unconfirmed": "Find and end what a run has left behind; only then inspect the worktree and pass `cofleet.py implement --recover-crashed`.",
        "backend_failed": "Run `cofleet.py doctor --live` for login and quota, and inspect the logs of the failed runs before retrying.",
        "invalid_run": "Settle the named reasons before running again: an invalid run approves nothing, however little it cost.",
        "timeout_waste_pct": "Investigate timed-out runs in logs and avoid undersized tasks/timeouts that burn tokens without a result.",
        "first_push_green_rate": "Align target-branch .cofleet.json gates (and merged_argv) with required CI checks.",
        "recurring_gate_escape": "Promote the CI checks that failed (the note of each outcome receipt names them) to local gates in .cofleet.json.",
        "churn_rounds": "Invoke cofleet.py architect before further rework and route high-risk fixes through cofleet.py implement.",
        "unsynced_shipped_prs": "Run `cofleet.py retro --sync` (or `cofleet.py outcome sync`) so merged PR telemetry stays current.",
        "waiver_rate_gates_missing": "Fix or add target-branch .cofleet.json gates (or merged_argv) to stop recurring gate waivers.",
        "waiver_rate_coverage_gap": "Reduce oversized/binary changed files or refine prompts to eliminate recurring material coverage gaps.",
        "gate_fail_rate": "Inspect failing gate logs (OOM, missing dependencies, or flaky tests); narrow paths or tune resources in "
                          ".cofleet.json or set gate.max_concurrent in ~/.config/cofleet/config.json.",
        "gate_spawn_failed": "Check that the gate executable is on PATH or declare explicit argv/merged_argv in target-branch .cofleet.json.",
        "corrupt_receipt": "Inspect corrupt receipt files listed in doctor output; never edit receipts manually.",
        "escaped_defect": "Find the root cause of each escaped defect, add a regression test or gate for it, and record it with "
                          "`cofleet.py outcome record --pr N --root-cause TEXT`.",
    }
    found = []
    for a in anomalies:
        found += _timeout_tips(a.get("by_kind") or {}) if a["code"] == "timeout_rate" else [tips[a["code"]]] if a["code"] in tips else []
    return found


def _pr_version_map(deliv: list) -> dict:
    """Credit each PR to the cli_version of its first shipped receipt (fallback: earliest receipt for that PR)."""
    first_ship, first_any = {}, {}
    for r in deliv:
        ver = str(r.get("cli_version") or "")
        first_any.setdefault(_pr_key(r), ver)
        if r["kind"] == "shipped":
            first_ship.setdefault(_pr_key(r), ver)
    return {**first_any, **first_ship}


def _version_snapshot(core: list, deliv: list, version: str, now_ns: int, cost_map: dict | None = None) -> dict:
    """The numbers of a version. Whether PRs were green at once is asked of the merged ones alone: one that was closed tells nothing of a release."""
    vc = [r for r in core if str(r.get("cli_version") or "").startswith(version)]
    pr_ver = _pr_version_map(deliv)
    own = [r for r in deliv if pr_ver[_pr_key(r)].startswith(version)]
    d, ended = _delivery_metrics(own, now_ns), _partition_delivery(own)[1].values()
    green = [b["first_push_green"] for b in ended if b["terminal_state"] == "merged" and b["first_push_green"] is not None]
    trees = _convergence_metrics(vc, d, core)["blocking_trees_per_pr"]
    runs = [r for r in vc if r["kind"] in RUN_KINDS]
    return {
        "version": version, "runs": len(runs), "shipped_prs": d["shipped_prs"], "merged_prs": d["merged_prs"],
        "escaped_defects": d["escaped_defects"], "first_push_green_rate": _rate(sum(green), len(green)),
        "first_push_green_count": sum(green), "first_push_green_sample": len(green),
        "blocking_trees_p50": trees["p50"], "blocking_trees_max": trees["max"],
        "timeout_rate": _rate(sum(1 for r in runs if r["body"].get("outcome") == "timeout"), len(runs)),
        "usd_per_merged_pr": _spend_metrics(vc, d["merged_prs"], cost_map)["usd_per_merged_pr"],
    }


def _check_versions(versions: tuple | None) -> None:
    if versions and (versions[0].startswith(versions[1]) or versions[1].startswith(versions[0])):
        raise SwarmError("usage", "--compare-versions needs the beginnings of two versions, of which neither begins with the other: the same PRs "
                         "would count for both of %r and %r" % versions)


def _verdict(old: dict, new: dict) -> str:
    """Whether to go back to the old version. For that one defect that got out is enough, and nothing else is before both have been used for
    CANARY_PRS that were merged, and it is known of MIN_GREEN_SAMPLE of each whether they were green at once: that nobody knows is no sign."""
    if new["escaped_defects"] > 0:
        return "ROLLBACK_RECOMMENDED"
    old_n, new_n = old["first_push_green_sample"], new["first_push_green_sample"]
    if min(old["merged_prs"], new["merged_prs"]) < CANARY_PRS or min(old_n, new_n) < MIN_GREEN_SAMPLE:
        return "INSUFFICIENT_DATA"
    drop = old["first_push_green_count"] * new_n - new["first_push_green_count"] * old_n  # of old_n * new_n: the rates are rounded, and this is not
    return "ROLLBACK_RECOMMENDED" if 100 * drop > GREEN_DROP * old_n * new_n else "PROMOTE_ELIGIBLE"


def _compare_versions(core: list, deliv: list, old_ver: str, new_ver: str, now_ns: int, cost_map: dict | None = None) -> dict:
    old, new = (_version_snapshot(core, deliv, version, now_ns, cost_map) for version in (old_ver, new_ver))
    delta = {}
    for key in ("first_push_green_rate", "blocking_trees_p50", "blocking_trees_max", "timeout_rate", "usd_per_merged_pr"):
        delta[key] = round(new[key] - old[key], 4) if old[key] is not None and new[key] is not None else None
    return {"old": old, "new": new, "delta": delta, "verdict": _verdict(old, new)}


def _window_delivery_receipts(deliv_all: list, win_cutoff: int) -> list:
    """All delivery receipts for PRs with any shipped/outcome event at or after win_cutoff (preserving linked shipped receipts)."""
    active_prs = {_pr_key(r) for r in deliv_all if r["created_ns"] >= win_cutoff}
    return [r for r in deliv_all if _pr_key(r) in active_prs]


def evaluate(cwd: str, settings: dict, opts: RetroOptions, *, now_ns: int | None = None) -> dict:
    """Compute full retro telemetry, union-window anomaly alerts, optional version comparison, and recommendations."""
    now = base.now_ns() if now_ns is None else now_ns
    _check_versions(opts.compare_versions)
    raw = _collect_data(cwd, opts, settings)
    core_all, deliv_all = raw["core"], raw["delivery"]
    cost_map = _dedup_cost_map(core_all)
    core, deliv = core_all, deliv_all
    if opts.since_days is not None:
        cutoff = now - int(opts.since_days * DAY_NS)
        core, deliv = [r for r in core_all if r["created_ns"] >= cutoff], _window_delivery_receipts(deliv_all, cutoff)
    known_open = {tuple(item) for item in (raw["sync"] or {}).get("open_prs", ())}
    synced_only = {raw["here"]} if opts.all_repos and raw["sync"] is not None else None
    delivery = _delivery_metrics(deliv, now, known_open=known_open, synced_only=synced_only)
    timeout_rate, stages = _stage_metrics(core)
    window = _union_window(core_all, now)
    win_cutoff = min([now - UNION_WINDOW_NS, *(r["created_ns"] for r in window)])
    win_waivers = [r for r in core_all if r["kind"] == "waiver" and r["created_ns"] >= win_cutoff]
    win_delivery = _delivery_metrics(_window_delivery_receipts(deliv_all, win_cutoff), now, known_open=known_open, synced_only=synced_only)
    anomalies = (
        _safety_alerts(window, len(raw["corrupt"]), _open_escapes(deliv_all))
        + _operational_alerts(window, win_delivery, _convergence_metrics(window + win_waivers, win_delivery, core_all), cost_map,
                              all_repos=opts.all_repos, redact=opts.redact)
        + _gate_escape_alerts(deliv_all, core_all)
    )
    elsewhere = [rid for rid in _unsynced(*_partition_delivery(deliv_all)[:2], now, known_open) if rid != raw["here"]]
    result = {
        "scope": "global" if opts.all_repos else "repo",
        "repos_scanned": raw["repos_scanned"], "repos_excluded": raw["repos_excluded"],
        "corrupt_receipts": len(raw["corrupt"]), "global_active_runs": raw["global_active_runs"],
        "since_days": opts.since_days, "safety_window_runs": len(window),
        # Only the repository that somebody stands in has a forge to ask, also with --global.
        "sync": raw["sync"], "sync_scope": "cwd_only", "cross_repo_unsynced_prs": len(elsewhere) if opts.all_repos else None,
        "delivery": delivery, "spend": _spend_metrics(core, delivery["merged_prs"], cost_map), "backends": _backend_metrics(core, core_all),
        "attribution": _attribution(_dedup_costs(core, cost_map), raw, opts),
        "timeout_rate": timeout_rate, "stages": stages,
        "convergence": _convergence_metrics(core, delivery, core_all), "anomalies": anomalies, "recommendations": _recommendations(anomalies),
    }
    if opts.compare_versions:
        result["version_comparison"] = _compare_versions(core_all, deliv_all, *opts.compare_versions, now, cost_map)
    return result


def summarize(core: list, deliv: list, now_ns: int) -> dict:
    """Delivery, spend and anomalies as `evaluate` has them, by the receipts of one repository that somebody has read already. What could not be read
    or still goes on is for the caller to add. `uncosted_runs` are the paid runs that name no cost, so that nobody takes the sum for all of it."""
    core, deliv = (sorted(rows, key=lambda r: (r["created_ns"], r["id"])) for rows in (core, deliv))
    cost_map, delivery, window = _dedup_cost_map(core), _delivery_metrics(deliv, now_ns), _union_window(core, now_ns)
    since = min([now_ns - UNION_WINDOW_NS, *(r["created_ns"] for r in window)])
    waivers = [r for r in core if r["kind"] == "waiver" and r["created_ns"] >= since]
    recent = _delivery_metrics(_window_delivery_receipts(deliv, since), now_ns)
    friction = _convergence_metrics(window + waivers, recent, core)
    paid = [r["body"] for r in core if r["kind"] in PAID_KINDS and r["body"].get("source") != "host"]
    uncosted = sum(1 for body in paid if body["cost_usd"] is None and not _estimate_usd(body)[1])
    return {
        "delivery": delivery, "spend": dict(_spend_metrics(core, delivery["merged_prs"], cost_map), uncosted_runs=uncosted),
        "anomalies": _safety_alerts(window, 0, _open_escapes(deliv)) + _operational_alerts(window, recent, friction, cost_map)
        + _gate_escape_alerts(deliv, core),
    }


def _attribution_line(a: dict) -> str:
    """All of it in one line, with the three branches that have cost the most."""
    top = ["%s=$%.2f" % ("@".join(filter(None, (row["branch"], row.get("repo")))), row["usd"]) for row in a["by_branch"][:3]]
    return "attrib:     attributed=$%.2f unattributed=$%.2f (%s%%, runs=%d) unreadable_records=%d branches=%d top=%s" % (
        a["attributed_usd"], a["unattributed_usd"], a["unattributed_pct"], a["unattributed_runs"], a["unreadable_records"],
        len(a["by_branch"]) + a["other_branches"]["count"], ",".join(top) or "none")


def render(report: dict) -> str:
    d, s, c = report["delivery"], report["spend"], report["convergence"]
    counts = lambda found: ",".join("%s=%d" % pair for pair in found.items()) or "none"
    rows = [
        "retro (%s): repos=%d (excluded=%d) active_runs=%d safety_window=%d" % (
            report["scope"], report["repos_scanned"], report["repos_excluded"], report["global_active_runs"], report["safety_window_runs"]),
        "delivery:   shipped=%d merged=%d first_push_green=%s real_ci_fail=%s updates=%s unsynced=%d" % (
            d["shipped_prs"], d["merged_prs"], d["first_push_green_rate"], d["real_ci_failure_rate"],
            d["ship_update_rate"], d["unsynced_shipped_prs"]),
        "defects:    escaped=%d rate=%s label_coverage=%s" % (d["escaped_defects"], d["escaped_defect_rate"], d["defect_label_coverage"]),
        "spend:      total=$%.2f usd_per_merged_pr=%s timeout_waste=$%.2f (%.1f%%) non_ok_waste=$%.2f (%.1f%%)" % (
            s["total_usd"], s["usd_per_merged_pr"], s["timeout_waste_usd"], s["timeout_waste_pct"],
            s["non_ok_waste_usd"], s["non_ok_waste_pct"]),
        _attribution_line(report["attribution"]),
        "converge:   blocking_trees p50=%s p95=%s max=%d rework_cap_hits=%d overlap_rate=%s" % (
            c["blocking_trees_per_pr"]["p50"], c["blocking_trees_per_pr"]["p95"], c["blocking_trees_per_pr"]["max"],
            c["rework_cap_hits"], c["open_pr_overlap_rate"]),
        "waivers:    per_merged_pr=%s by_hold=%s confirmed_by=%s" % (
            c["waivers_per_merged_pr"], counts(c["waiver_counts_by_hold"]), counts(c["confirmation_methods"])),
        "stages:     timeout_rate=%s" % report["timeout_rate"],
    ]
    if report["cross_repo_unsynced_prs"]:
        rows.append("sync:       only this repository can be synced from here; %d shipped PR(s) of others are not" % report["cross_repo_unsynced_prs"])
    rows += ["stage[%s]: runs=%d non_ok=%d timeouts=%d timeout_rate=%s p50=%sms p95=%sms%s" % (
        name, one["runs"], one["non_ok_runs"], one["timeout_runs"], one["timeout_rate"], one["duration_ms_p50"], one["duration_ms_p95"],
        " passed=%d failed=%d fail_rate=%s fail_time=%.1fm" % (
            one["passed_runs"], one["failed_runs"], one["fail_rate"], one["failed_duration_ms"] / 60000.0) if name == "gate" else "")
        for name, one in report["stages"].items() if one["runs"]]
    for name, b in report["backends"].items():
        rows.append("backend[%s]: runs=%d non_ok=%d (invalid=%d timeouts=%d) blockers=%d blockers/r1=%s p50=%sms cache_hit=%s%% gap_rate=%s" % (
            name, b["runs"], b["non_ok_runs"], b["invalid_runs"], b["timeout_runs"], b["blocking_findings"], b["blockers_per_r1"],
            b["duration_ms_p50"], b["cache_hit_pct"], b["material_coverage_gap_rate"]))
    if "version_comparison" in report:
        vc = report["version_comparison"]
        rows.append("compare:    %s -> %s verdict=%s delta=%s" % (vc["old"]["version"], vc["new"]["version"], vc["verdict"], vc["delta"]))
    rows += ["anomaly[%s]: %s" % (a["severity"], a["message"]) for a in report["anomalies"]]
    rows += ["recommend:  " + tip for tip in report["recommendations"]]
    return "\n".join(rows)
