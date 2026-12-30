from __future__ import annotations
# Canonical Safe PR Delivery (`ship`): plan/execute with deterministic plan_digest, strict fast-forward default,
# CAS `--force-rewrite`, zero `.git/hooks/` mutation, zero `git push --dry-run`, and automatic `shipped` receipts.

import contextlib
import os
import re
import tempfile
from dataclasses import dataclass

from ahoo_swarm import base, config, forge, gitio, outcome, policy, receipts, risk, schema, ship_scan, waive
from ahoo_swarm.base import SwarmError, canonical, parse_json, private_dir, say, sha256
from ahoo_swarm.forge import DeliveryError

DEFAULT_PLAN_TTL_SEC = 300
BASE_BRANCHES = frozenset(("main", "master"))
BINDING_KEYS = (
    "schema_version", "repo_id", "push_url", "forge", "forge_repo", "branch", "target_ref", "target_tip",
    "expected_old_remote_sha", "head_sha", "head_tree", "pr_number", "pr_action", "title_digest", "body_digest",
    "effective_risk", "review_receipt_ids", "gate_receipt_ids", "waiver_ids", "force_rewrite", "auto_merge_requested",
    "overlap_waived",
)


@dataclass(frozen=True)
class ShipRequest:
    base: str | None = None
    risk: str | None = None
    title: str = ""
    body_file: str | None = None
    labels: tuple = ()
    update_pr: int | None = None
    force_rewrite: bool = False
    auto_merge: bool = False
    waive_overlap: str | None = None
    expect_head: str | None = None
    expect_plan: str | None = None
    argv: tuple = ()


def _short_branch(ref: str) -> str:
    for prefix in ("refs/remotes/origin/", "refs/heads/", "origin/"):
        if ref.startswith(prefix):
            return ref[len(prefix):]
    return ref


def _plans_dir(store: receipts.Store) -> str:
    return private_dir(os.path.join(store.folder, "plans"))


def _plan_ttl_ns() -> int:
    given = (os.environ.get("AHOO_SWARM_TEST_PLAN_TTL_SEC") or "").strip()
    if given:
        if not re.match(r"^[1-9][0-9]{0,5}\Z", given):
            raise SwarmError("usage", "AHOO_SWARM_TEST_PLAN_TTL_SEC must be a positive integer")
        return int(given) * 10**9
    return DEFAULT_PLAN_TTL_SEC * 10**9


def _single_push_url(repo: gitio.Repo) -> str:
    code, out, _ = gitio.attempt(repo.root, "remote", "get-url", "--push", "--all", "origin", user_config=True)
    if code != 0:
        raise SwarmError("usage", "remote origin has no push URL")
    urls = [line.strip() for line in gitio.text(out).splitlines() if line.strip()]
    if not urls:
        raise SwarmError("usage", "remote origin has no push URL")
    if len(urls) > 1:
        raise DeliveryError("multi_push_url", "remote origin has %d push URLs; refuse ambiguous push" % len(urls))
    return forge.normalize_push_url(urls[0])


def _remote_refs(repo: gitio.Repo, branch: str, base_short: str) -> tuple:
    """Read-only ls-remote query returning (remote_branch_sha_or_empty, remote_base_sha_or_empty)."""
    code, out, err = gitio.attempt(
        repo.root, "ls-remote", "origin", "refs/heads/" + branch, "refs/heads/" + base_short, user_config=True,
    )
    if code != 0:
        detail = err.decode("utf-8", "replace").strip().splitlines()[:1]
        raise SwarmError("api_error", "git ls-remote origin failed%s" % (": " + detail[0] if detail else ""))
    refs = {}
    for row in gitio.text(out).splitlines():
        parts = row.split()
        if len(parts) >= 2:
            refs[parts[1]] = parts[0]
    return refs.get("refs/heads/" + branch, ""), refs.get("refs/heads/" + base_short, "")


def _check_branch_safety(repo: gitio.Repo, subject: dict, base_short: str) -> str:
    branch = subject["branch"]
    if not branch:
        raise DeliveryError("detached_head", "cannot ship from a detached HEAD; checkout a feature branch first")
    default_ref = gitio.line(repo.root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    forbidden = BASE_BRANCHES | {base_short} | ({_short_branch(default_ref)} if default_ref else set())
    if branch in forbidden:
        raise DeliveryError("push_to_base_branch", "refusing to ship directly from protected/base branch %s" % branch)
    return branch


def _check_remote_history(repo: gitio.Repo, branch: str, head_sha: str, remote_sha: str, force_rewrite: bool) -> None:
    if not remote_sha:
        return
    is_ff = gitio.attempt(repo.root, "merge-base", "--is-ancestor", remote_sha, head_sha)[0] == 0
    if is_ff:
        return
    if not force_rewrite:
        raise DeliveryError(
            "non_fast_forward",
            "remote %s is at %s (not an ancestor of HEAD); rebase/fetch or pass --force-rewrite" % (branch, remote_sha[:12]),
        )
    local_remote = gitio.line(repo.root, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/" + branch + "^{commit}")
    if local_remote != remote_sha:
        raise DeliveryError(
            "remote_head_unseen",
            "remote %s moved to unseen commit %s (local origin/%s is %s); run git fetch origin first"
            % (branch, remote_sha[:12], branch, local_remote[:12] if local_remote else "missing"),
        )


def _check_merge_clean(repo: gitio.Repo, target_tip: str, head_sha: str) -> None:
    code, _, err = gitio.attempt(repo.root, "merge-tree", "--write-tree", target_tip, head_sha)
    if code != 0:
        detail = err.decode("utf-8", "replace").strip().splitlines()[:1]
        raise SwarmError("merge_conflict", "HEAD conflicts with target branch%s" % (": " + detail[0] if detail else ""))


def _load_situation(repo: gitio.Repo, store: receipts.Store, settings: dict, subject: gitio.Subject, declared_risk: str | None):
    data = subject.data
    declared = config.load_repo_config(gitio.base_file(repo.root, data["target_tip"], config.REPO_CONFIG))
    ledger = store.load()
    landed = receipts.with_earlier_states(ledger.receipts, gitio.delivered(repo.root, data, ledger.receipts), data)
    host = settings["host"]
    return policy.Situation(
        subject=data, receipts=ledger.receipts, states=ledger.states, corrupt=ledger.corrupt,
        floor=risk.diff_risk_floor(gitio.risk_changes(repo, subject), declared.high_risk_paths),
        declared=declared_risk, gates=declared.gates, config_oid=declared.oid,
        run_cap=settings["review"]["run_cap"], host_family=host["family"] if host["enabled"] else None,
        delivered_ids=landed,
    )


def _evidence_ids(situation: policy.Situation) -> tuple:
    line = policy.Lineage(situation)
    reviews = sorted(r["id"] for r in line.approvals())
    gates = sorted(r["id"] for r in line.all if r["kind"] == "gate" and line.same_tree(r) and r["body"]["outcome"] == "passed")
    waivers = sorted(w["id"] for w in line.waivers if line.same_tree(w))
    return reviews, gates, waivers


def _check_pr_target(adapter: forge.Forge, base_short: str, branch: str, req: ShipRequest) -> tuple:
    """Return (pr_action, pr_number, existing_pr_or_none)."""
    if req.update_pr is not None:
        existing = adapter.view_pr(req.update_pr)
        if existing.state != "OPEN" or existing.cross_repo or existing.head != branch or existing.base != base_short:
            raise DeliveryError("pr_state_invalid", "PR #%d is not an OPEN same-repo PR for %s -> %s" % (req.update_pr, branch, base_short))
        return "update", existing.number, existing
    existing = adapter.find_open_pr(base_short, branch)
    if existing is not None:
        return "reuse", existing.number, existing
    if not req.title.strip():
        raise SwarmError("usage", "creating a new PR requires --title")
    if not req.body_file:
        raise SwarmError("usage", "creating a new PR requires --body-file")
    return "create", None, None


def _check_overlaps(repo: gitio.Repo, adapter: forge.Forge, base_short: str, branch: str, subject: dict,
                    effective_risk: str, req: ShipRequest, store: receipts.Store) -> tuple:
    changed = {item["path"] for item in subject["changed"]}
    open_prs = adapter.list_open_prs_with_files(base_short, exclude_branch=branch, limit=500)
    overlaps, warnings = [], []
    for pr in open_prs:
        shared = sorted(changed.intersection(pr.files))
        if not shared and not pr.truncated:
            continue
        stacked = bool(pr.head_sha) and gitio.attempt(repo.root, "merge-base", "--is-ancestor", pr.head_sha, subject["head_sha"])[0] == 0
        overlaps.append({"pr": pr.number, "files": shared, "stacked": stacked, "truncated": pr.truncated})
        if stacked:
            say("ahoo-swarm: note: PR #%d is a stacked ancestor of HEAD; overlap allowed" % pr.number)
    blocking = [item for item in overlaps if not item["stacked"]]
    overlap_waived = False
    if blocking:
        summary = "; ".join("#%d (%s)" % (o["pr"], "truncated" if o["truncated"] else ", ".join(o["files"][:5])) for o in blocking)
        if effective_risk == "high":
            if req.waive_overlap and len(req.waive_overlap.strip()) >= waive.MIN_REASON:
                text = "ahoo-swarm ship --waive-overlap\n  repository: %s\n  branch:     %s\n  overlaps:   %s\n  reason:     %s" % (
                    store.repo_id, branch, summary, req.waive_overlap.strip(),
                )
                waive.confirm(list(req.argv), text, repo.root)
                overlap_waived = True
                warnings.append("high-risk open-PR overlap waived by user: %s" % summary)
            else:
                raise DeliveryError("pr_overlap", "high-risk change overlaps open PR(s): %s" % summary)
        else:
            warnings.append("routine change overlaps open PR(s): %s" % summary)
            say("ahoo-swarm: warning: open-PR overlap: %s" % summary)
    return overlaps, warnings, overlap_waived


def _plan_digest(plan: dict) -> str:
    return sha256(canonical({key: plan[key] for key in BINDING_KEYS}))


def _evaluate_plan(repo: gitio.Repo, store: receipts.Store, settings: dict, req: ShipRequest, adapter: forge.Forge | None) -> tuple:
    """Validate everything and return (plan_dict, subject, adapter, existing_pr, body_bytes)."""
    dirty = gitio.dirt(repo.root)
    if dirty:
        raise SwarmError("worktree_dirty", "worktree is not clean: %s" % dirty)
    subject = gitio.load_subject(repo, req.base)
    data = subject.data
    base_short = _short_branch(data["target_ref"])
    branch = _check_branch_safety(repo, data, base_short)
    push_url = _single_push_url(repo)
    _check_merge_clean(repo, data["target_tip"], data["head_sha"])
    situation = _load_situation(repo, store, settings, subject, req.risk)
    verdict = policy.evaluate(situation)
    if verdict.holds:
        raise SwarmError(verdict.holds[0].code, "%d holds: %s" % (len(verdict.holds), ", ".join(h.code for h in verdict.holds)))
    scan_report = ship_scan.scan_range(repo, data["merge_base"], data["head_sha"], branch=branch, title=req.title, body_file=req.body_file)
    for warn in scan_report.warnings:
        say("ahoo-swarm: warning: " + warn)
    if not scan_report.ok:
        raise SwarmError("pre_disclosure_secret", "leak scan blocked delivery: %s" % "; ".join(scan_report.findings[:5]))
    remote_branch_sha, remote_base_sha = _remote_refs(repo, branch, base_short)
    if remote_base_sha and remote_base_sha != data["target_tip"]:
        raise DeliveryError("base_moved", "remote %s moved from %s to %s; run git fetch origin first"
                            % (base_short, data["target_tip"][:12], remote_base_sha[:12]))
    _check_remote_history(repo, branch, data["head_sha"], remote_branch_sha, req.force_rewrite)
    client = adapter or forge.open_forge(repo.root, push_url=push_url)
    forge_repo = client.repo_slug()
    pr_action, pr_number, existing = _check_pr_target(client, base_short, branch, req)
    overlaps, warnings, overlap_waived = _check_overlaps(repo, client, base_short, branch, data, verdict.risk, req, store)
    body_bytes = None
    if req.body_file is not None:
        with open(req.body_file, "rb") as handle:
            body_bytes = handle.read()
    reviews, gates, waivers = _evidence_ids(situation)
    now = base.now_ns()
    plan = {
        "schema_version": 1, "repo_id": store.repo_id, "push_url": push_url,
        "forge": client.capabilities.name, "forge_repo": forge_repo, "branch": branch,
        "target_ref": data["target_ref"], "target_tip": data["target_tip"],
        "expected_old_remote_sha": remote_branch_sha, "head_sha": data["head_sha"], "head_tree": data["head_tree"],
        "pr_number": pr_number, "pr_action": pr_action,
        "title_digest": sha256(req.title.encode("utf-8")) if req.title else None,
        "body_digest": sha256(body_bytes) if body_bytes is not None else None,
        "effective_risk": verdict.risk, "review_receipt_ids": reviews, "gate_receipt_ids": gates, "waiver_ids": waivers,
        "force_rewrite": req.force_rewrite, "auto_merge_requested": req.auto_merge, "overlap_waived": overlap_waived,
        "overlaps": overlaps, "warnings": warnings, "created_ns": now, "expires_ns": now + _plan_ttl_ns(),
    }
    plan["plan_digest"] = _plan_digest(plan)
    wrong = schema.check(plan, "plan.schema.json")
    if wrong:
        raise SwarmError("internal", "ship plan invalid: %s" % "; ".join(wrong[:3]))
    return plan, subject, client, existing, base_short


def create_plan(repo: gitio.Repo, store: receipts.Store, settings: dict, req: ShipRequest,
                adapter: forge.Forge | None = None) -> dict:
    """Validate and save a delivery plan without pushing or mutating the forge."""
    plan, _, _, _, _ = _evaluate_plan(repo, store, settings, req, adapter)
    folder = _plans_dir(store)
    path = os.path.join(folder, plan["plan_digest"] + ".json")
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    base.durable_write(folder, plan["plan_digest"] + ".json", canonical(plan) + b"\n")
    return plan


def _load_saved_plan(store: receipts.Store, digest: str) -> tuple:
    if not re.match(r"^[0-9a-f]{64}\Z", digest):
        raise SwarmError("usage", "--expect-plan must be a 64-hex SHA-256 digest")
    path = os.path.join(_plans_dir(store), digest + ".json")
    try:
        with open(path, "rb") as handle:
            saved = parse_json(handle.read())
    except (OSError, ValueError):
        raise DeliveryError("plan_drift", "no saved plan matches %s; run ship without --expect-plan first" % digest[:12])
    if not isinstance(saved, dict) or schema.check(saved, "plan.schema.json") or saved.get("plan_digest") != digest:
        raise DeliveryError("plan_drift", "saved plan %s is invalid; re-plan first" % digest[:12])
    if base.now_ns() > saved["expires_ns"]:
        raise DeliveryError("plan_expired", "plan %s expired; run ship without --expect-plan to create a fresh plan" % digest[:12])
    return saved, path


def _required_check_names_ok(checks: forge.RequiredChecks) -> bool:
    if not checks.determined or not checks.names:
        return False
    raw = (os.environ.get("AHOO_SWARM_REQUIRED_CHECKS") or "").strip()
    if not raw:
        return True
    wanted = [item.strip() for item in raw.split(",") if item.strip()]
    return set(wanted).issubset(checks.names)


def _push_ref(repo: gitio.Repo, branch: str, head_sha: str, old_sha: str, force_rewrite: bool) -> None:
    refspec = "%s:refs/heads/%s" % (head_sha, branch)
    if not old_sha:
        args = ["push", "--force-with-lease=refs/heads/%s:" % branch, "origin", refspec]
    elif force_rewrite:
        args = ["push", "--force-with-lease=refs/heads/%s:%s" % (branch, old_sha), "origin", refspec]
    else:
        args = ["push", "origin", refspec]
    code, _, err = gitio.attempt(repo.root, *args, user_config=True)
    if code != 0:
        detail = err.decode("utf-8", "replace").strip().splitlines()[:2]
        raise DeliveryError("push_failed", "git push failed%s" % (": " + " ".join(detail) if detail else ""))
    actual, _ = _remote_refs(repo, branch, branch)
    if actual != head_sha:
        raise DeliveryError("push_failed", "remote %s is %s after push, expected %s" % (branch, actual[:12] or "missing", head_sha[:12]))


def _post_update_comment(client: forge.Forge, pr_number: int, plan: dict) -> None:
    text = (
        "Updated PR head to `%s` (tree `%s`, risk `%s`, reviews=%d, gates=%d).\n"
        % (plan["head_sha"][:12], plan["head_tree"][:12], plan["effective_risk"],
           len(plan["review_receipt_ids"]), len(plan["gate_receipt_ids"]))
    )
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
        handle.write(text)
        comment_path = handle.name
    try:
        client.comment_pr(pr_number, comment_path)
    except SwarmError as error:
        say("ahoo-swarm: warning: update comment failed: %s" % error)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(comment_path)


def _configure_auto_merge(client: forge.Forge, pr_number: int, base_short: str, plan: dict) -> tuple:
    if not plan["auto_merge_requested"]:
        return "open_manual", []
    if not client.capabilities.supports_sha_pinned_auto_merge:
        say("ahoo-swarm: note: %s does not support SHA-pinned auto-merge; leaving PR #%d open for manual or post-CI merge"
            % (client.capabilities.name, pr_number))
        return "open_manual", []
    checks = client.required_status_checks(base_short, plan["forge_repo"])
    if not _required_check_names_ok(checks):
        say("ahoo-swarm: note: required status checks not confirmed on %s; leaving PR #%d open" % (base_short, pr_number))
        return "open_manual", list(checks.names)
    live = client.view_pr(pr_number)
    if live.state != "OPEN" or live.cross_repo or live.head != plan["branch"] or live.base != base_short or live.head_sha != plan["head_sha"]:
        raise DeliveryError("pr_state_invalid", "PR #%d changed before enabling auto-merge" % pr_number)
    mode = client.enable_auto_merge(pr_number, plan["head_sha"])
    return mode, list(checks.names)


def _disable_auto_if_active(client: forge.Forge, existing: forge.PullRequest | None) -> None:
    if existing is None or not existing.auto_merge or not client.capabilities.supports_sha_pinned_auto_merge:
        return
    client.disable_auto_merge(existing.number)
    rechecked = client.view_pr(existing.number)
    if rechecked.state != "OPEN" or rechecked.auto_merge:
        raise DeliveryError("pr_state_invalid", "could not confirm auto-merge disabled on PR #%d before push" % existing.number)


def _sync_pr_after_push(client: forge.Forge, base_short: str, req: ShipRequest, live_plan: dict) -> forge.PullRequest:
    if live_plan["pr_action"] == "create":
        return client.create_pr(base_short, live_plan["branch"], req.title, req.body_file, labels=req.labels)
    pr = client.view_pr(live_plan["pr_number"])
    if pr.state != "OPEN":
        raise DeliveryError("pr_state_invalid", "PR #%d is no longer OPEN after push (%s)" % (pr.number, pr.state))
    if live_plan["pr_action"] == "update":
        _post_update_comment(client, pr.number, live_plan)
    return pr


def execute_plan(repo: gitio.Repo, store: receipts.Store, settings: dict, req: ShipRequest,
                 adapter: forge.Forge | None = None) -> tuple:
    """Execute a verified delivery plan, push once, create/update PR, and write an immutable `shipped` receipt."""
    if not req.expect_head or not req.expect_plan:
        raise SwarmError("usage", "executing a ship plan requires both --expect-head and --expect-plan")
    saved, saved_path = _load_saved_plan(store, req.expect_plan)
    live_plan, subject, client, existing, base_short = _evaluate_plan(repo, store, settings, req, adapter)
    if live_plan["head_sha"] != req.expect_head:
        raise DeliveryError("plan_drift", "HEAD drifted: expected %s, got %s" % (req.expect_head[:12], live_plan["head_sha"][:12]))
    if live_plan["plan_digest"] != req.expect_plan:
        changed = [k for k in BINDING_KEYS if saved.get(k) != live_plan.get(k)]
        raise DeliveryError("plan_drift", "plan inputs drifted (%s); re-plan before shipping" % ", ".join(changed))
    _disable_auto_if_active(client, existing)
    _push_ref(repo, live_plan["branch"], live_plan["head_sha"], live_plan["expected_old_remote_sha"], live_plan["force_rewrite"])
    pr = _sync_pr_after_push(client, base_short, req, live_plan)
    merge_mode, required_checks = _configure_auto_merge(client, pr.number, base_short, live_plan)
    key = (live_plan["forge"], live_plan["forge_repo"], pr.number)
    prior_ships = [r for r in outcome.load_delivery(store).of("shipped")
                   if (r["body"]["forge"], r["body"]["forge_repo"], r["body"]["pr_number"]) == key]
    body = {
        "forge": live_plan["forge"], "forge_repo": live_plan["forge_repo"], "pr_number": pr.number, "pr_url": pr.url,
        "pr_action": live_plan["pr_action"], "branch": live_plan["branch"], "target_ref": live_plan["target_ref"],
        "target_tip": live_plan["target_tip"], "head_sha": live_plan["head_sha"], "head_tree": live_plan["head_tree"],
        "prev_remote_sha": live_plan["expected_old_remote_sha"], "force_rewrite": live_plan["force_rewrite"],
        "merge_mode": merge_mode, "required_checks": required_checks, "effective_risk": live_plan["effective_risk"],
        "review_receipt_ids": live_plan["review_receipt_ids"], "gate_receipt_ids": live_plan["gate_receipt_ids"],
        "waiver_ids": live_plan["waiver_ids"], "plan_digest": live_plan["plan_digest"], "first_ship": not prior_ships,
    }
    receipt_path = outcome.append_delivery(store, "shipped", subject.data, body)
    with contextlib.suppress(OSError):
        os.unlink(saved_path)
    return body, receipt_path
