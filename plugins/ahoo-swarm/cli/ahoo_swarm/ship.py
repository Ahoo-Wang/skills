from __future__ import annotations
# Canonical Safe PR Delivery (`ship`): checks everything, pushes once if the remote branch is still what was checked, and writes a
# `shipped` receipt. `--plan` only checks. Strict fast-forward default, zero `.git/hooks/` mutation, zero `git push --dry-run`.

import contextlib
import os
import re
import tempfile
from dataclasses import dataclass
from urllib.parse import urlsplit

from ahoo_swarm import base, config, forge, gitio, outcome, policy, receipts, review, risk, schema, ship_scan, waive
from ahoo_swarm.base import SwarmError, canonical, parse_json, say, sha256
from ahoo_swarm.forge import DeliveryError

DEFAULT_PLAN_TTL_SEC = 300
SHOWN_COMMITS = 20
BASE_BRANCHES = frozenset(("main", "master"))
BINDING_KEYS = (
    "schema_version", "repo_id", "push_url", "forge", "forge_repo", "branch", "target_ref", "target_tip",
    "expected_old_remote_sha", "head_sha", "head_tree", "pr_number", "pr_action", "title_digest", "body_digest",
    "labels", "effective_risk", "review_receipt_ids", "gate_receipt_ids", "waiver_ids", "force_rewrite",
    "auto_merge_requested", "overlap_waived", "overlaps",
)


@dataclass(frozen=True)
class ShipRequest:
    base: str | None = None
    risk: str | None = None
    title: str = ""
    body: str | None = None
    body_file: str | None = None
    labels: tuple = ()
    update_pr: int | None = None
    force_rewrite: bool = False
    auto_merge: bool = False
    waive_overlap: str | None = None
    overlap_prs: tuple = ()
    expect_head: str | None = None
    expect_plan: str | None = None
    argv: tuple = ()


def _short_branch(ref: str) -> str:
    if ref.startswith("refs/remotes/origin/"):
        return ref[len("refs/remotes/origin/"):]
    if ref.startswith("refs/remotes/"):
        raise SwarmError("usage", "target ref %s is not on origin; ship targets origin branches only" % ref)
    for prefix in ("refs/heads/", "origin/"):
        if ref.startswith(prefix):
            return ref[len(prefix):]
    return ref


def _plans_dir(store: receipts.Store) -> str:
    return outcome.ensure_store_dirs(store, "plans")


def _plan_ttl_ns() -> int:
    given = (os.environ.get("AHOO_SWARM_TEST_PLAN_TTL_SEC") or "").strip()
    if given:
        if not re.match(r"^[1-9][0-9]{0,5}\Z", given):
            raise SwarmError("usage", "AHOO_SWARM_TEST_PLAN_TTL_SEC must be a positive integer")
        return int(given) * 10**9
    return DEFAULT_PLAN_TTL_SEC * 10**9


def _single_push_url(repo: gitio.Repo) -> tuple:
    """Return (raw_push_url, normalized_push_url) for origin, refusing multi-push-URL remotes."""
    code, out, _ = gitio.attempt(repo.root, "remote", "get-url", "--push", "--all", "origin", user_config=True)
    if code != 0:
        raise SwarmError("usage", "remote origin has no push URL")
    urls = [line.strip() for line in gitio.text(out).splitlines() if line.strip()]
    if not urls:
        raise SwarmError("usage", "remote origin has no push URL")
    if len(urls) > 1:
        raise DeliveryError("multi_push_url", "remote origin has %d push URLs; refuse ambiguous push" % len(urls))
    return urls[0], forge.normalize_push_url(urls[0])


def _remote_refs(repo: gitio.Repo, remote_url: str, branch: str, base_short: str) -> tuple:
    """Read-only ls-remote query against the exact push URL: (remote_branch_sha, remote_base_sha)."""
    code, out, err = gitio.attempt(
        repo.root, "ls-remote", remote_url, "refs/heads/" + branch, "refs/heads/" + base_short, user_config=True,
    )
    if code != 0:
        detail = err.decode("utf-8", "replace").strip().splitlines()[:1]
        raise SwarmError("api_error", "git ls-remote push URL failed%s" % (": " + detail[0] if detail else ""))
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
    if gitio.attempt(repo.root, "merge-base", "--is-ancestor", remote_sha, head_sha)[0] == 0:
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


def _dropped_commits(repo: gitio.Repo, data: dict, remote_sha: str) -> list:
    """The commits that a rewrite takes from the remote branch: the target does not have them, and no commit of HEAD makes the same
    patch. An author can make two in one second, so who made one and when proves nothing. One without a patch of its own, as a merge
    or an empty one, is told too, because nobody can say that it is still there. What the target has is left out before the limit counts,
    or it would hide the others. Among ours it stays: a commit that landed by a rebase is found there, by its patch."""
    head = data["head_sha"]
    left = gitio._commits(repo.root, head, remote_sha, data["target_tip"])
    if len(left) >= gitio.MAX_COMMITS:
        return left  # there may be more than these, and nobody has looked at those
    ours, dropped = [commit["patch_id"] for commit in gitio._commits(repo.root, remote_sha, head)], []
    for commit in left:
        if commit["patch_id"] and commit["patch_id"] in ours:
            ours.remove(commit["patch_id"])  # each of ours stands for only one of theirs
        else:
            dropped.append(commit)
    return dropped


def _remote_state(repo: gitio.Repo, data: dict, branch: str, base_short: str, raw_push_url: str, req: ShipRequest, direct: bool) -> tuple:
    """(commit of the branch on the remote or "", warnings). Who ships without a plan has not seen what a rewrite drops, so it may not."""
    remote_sha, remote_base_sha = _remote_refs(repo, raw_push_url, branch, base_short)
    if not remote_base_sha:
        raise DeliveryError("base_moved", "target branch %s does not exist on push remote" % base_short)
    if remote_base_sha != data["target_tip"]:
        raise DeliveryError("base_moved", "remote %s moved from %s to %s; run git fetch origin first"
                            % (base_short, data["target_tip"][:12], remote_base_sha[:12]))
    _check_remote_history(repo, branch, data["head_sha"], remote_sha, req.force_rewrite)
    dropped = _dropped_commits(repo, data, remote_sha) if req.force_rewrite and remote_sha else []
    if not dropped:
        return remote_sha, []
    shown = ["%s %s" % (commit["sha"][:12], gitio.line(repo.root, "log", "-1", "--no-show-signature", "--format=%s", commit["sha"], "--"))
             for commit in dropped[:SHOWN_COMMITS]] + ["..."] * (len(dropped) > SHOWN_COMMITS)
    count = "%d%s" % (len(dropped), "+" if len(dropped) >= gitio.MAX_COMMITS else "")  # then nobody has counted the rest
    text = "the rewrite drops %s commit(s) of remote %s: %s" % (count, branch, "; ".join(shown))
    if direct:
        raise DeliveryError("non_fast_forward", text + ". To drop them, run ship --plan and pass its digest with --expect-plan")
    return remote_sha, [text]


def _check_merge_clean(repo: gitio.Repo, target_tip: str, head_sha: str) -> None:
    code, _, err = gitio.attempt(repo.root, "merge-tree", "--write-tree", target_tip, head_sha)
    if code != 0:
        detail = err.decode("utf-8", "replace").strip().splitlines()[:1]
        raise SwarmError("merge_conflict", "HEAD conflicts with target branch%s" % (": " + detail[0] if detail else ""))


def _load_situation(repo: gitio.Repo, store: receipts.Store, settings: dict, subject: gitio.Subject, declared_risk: str | None):
    return review.load_situation(repo, store, settings, subject, declared_risk)


def _evidence_ids(situation: policy.Situation, risk: str) -> tuple:
    line = policy.Lineage(situation)
    first, second = line.votes(risk)
    # A delta run is no approval of its own: it counts together with the very vote beside it, and with no other one.
    stands_on = [first, second] if any(vote and vote["body"]["mode"] == "delta" for vote in (first, second)) else line.approvals()
    reviews = sorted({r["id"] for r in stands_on})
    waivers = sorted(w["id"] for w in line.waivers if line.same_tree(w))
    return reviews, sorted(policy.gate_evidence(situation, risk)), waivers


def _check_forge_repo_matches(push_url: str, forge_repo: str) -> None:
    if "://" not in push_url:
        return
    path, slug = urlsplit(push_url).path.strip("/").lower(), forge_repo.strip("/").lower()
    if path and path != slug and not path.endswith("/" + slug):
        raise SwarmError("usage", "push URL repository %s does not match forge repository %s" % (path, forge_repo))


def _given_text(req: ShipRequest) -> bool:
    """Whether the caller says anything that only a new PR takes."""
    return bool(req.title.strip() or req.labels) or (req.body, req.body_file) != (None, None)


def _check_pr_target(adapter: forge.Forge, base_short: str, branch: str, req: ShipRequest, title: str, body: bytes | None) -> tuple:
    """Return (pr_action, pr_number, existing_pr_or_none, warnings)."""
    if req.update_pr is not None:
        if _given_text(req):
            raise SwarmError("usage", "--title, --body, --body-file and --label apply only when creating a new PR, not with --update")
        existing = adapter.view_pr(req.update_pr)
        if existing.state != "OPEN" or existing.cross_repo or existing.head != branch or existing.base != base_short:
            raise DeliveryError("pr_state_invalid", "PR #%d is not an OPEN same-repo PR for %s -> %s" % (req.update_pr, branch, base_short))
        return "update", existing.number, existing, []
    existing = adapter.find_open_pr(base_short, branch)
    if existing is not None:
        text = "PR #%d is already open for %s; its title, body and labels stay as they are" % (existing.number, branch)
        return "reuse", existing.number, existing, [text] if _given_text(req) else []
    if not title.strip():
        raise SwarmError("usage", "creating a new PR requires --title, unless the branch has a single commit")
    if body is None:
        raise SwarmError("usage", "creating a new PR requires --body or --body-file, unless the branch has a single commit")
    return "create", None, None, []


def _commit_defaults(repo: gitio.Repo, data: dict, req: ShipRequest, body: bytes | None) -> tuple:
    """(title, body) of a new PR: as the caller gives them, and else as the commit has them when the branch has only one."""
    title = req.title
    if req.update_pr is not None or len(data["commits"]) != 1 or (title.strip() and body is not None):
        return title, body
    subject, _, rest = gitio.git(repo.root, "log", "-1", "--no-show-signature", "--format=%s%x00%b", data["head_sha"], "--").partition(b"\0")
    return title if title.strip() else gitio.text(subject), rest.strip(b"\n") if body is None else body


def _blocking_signature(overlaps: list) -> list:
    return sorted(
        ((o["pr"], tuple(sorted(o["files"])), bool(o["truncated"])) for o in overlaps if not o.get("stacked")),
        key=lambda item: item[0],
    )


def _confirm_overlap(repo: gitio.Repo, store: receipts.Store, req: ShipRequest, saved: dict | None) -> None:
    """Take the user's word on --waive-overlap before anything slow: what the hook has asked counts for one hour only, and any other
    command that Antigravity runs ends it before that. The hook does not learn of a no, so a prompt that was refused or abandoned leaves
    its ticket until then. A saved plan that has their word needs no other one, because _resolve_overlap_hold compares what overlaps
    with that plan."""
    if req.waive_overlap is None and not req.overlap_prs:
        return
    if req.waive_overlap is None or not req.overlap_prs:
        raise SwarmError("usage", "--waive-overlap REASON and --overlap-pr N need each other: a waiver is about the PRs that it names")
    reason = req.waive_overlap.strip()
    if len(reason) < waive.MIN_REASON:
        raise SwarmError("usage", "--waive-overlap needs at least %d characters that say why" % waive.MIN_REASON)
    if saved is not None and saved["overlap_waived"]:
        return
    text = "ahoo-swarm ship --waive-overlap\n  repository: %s\n  branch:     %s\n  overlaps:   %s\n  reason:     %s" % (
        store.repo_id, gitio.line(repo.root, "symbolic-ref", "--short", "--quiet", "HEAD"),
        ", ".join("#%d" % number for number in sorted(set(req.overlap_prs))), reason,
    )
    waive.confirm(list(req.argv), text, repo.root)


def _overlap_text(overlaps: list) -> str:
    return "; ".join("#%d (%s)" % (o["pr"], "truncated" if o["truncated"] else ", ".join(o["files"][:5])) for o in overlaps)


def _resolve_overlap_hold(effective_risk: str, blocking: list, req: ShipRequest, saved: dict | None) -> tuple:
    """Return (overlap_waived, warnings), unless the user has not let every one of these overlaps go."""
    summary = _overlap_text(blocking)
    if effective_risk != "high":
        return False, ["routine change overlaps open PR(s): %s" % summary]
    if saved and saved["overlap_waived"] and _blocking_signature(blocking) != _blocking_signature(saved["overlaps"]):
        raise DeliveryError("plan_drift", "open-PR overlaps changed after plan confirmation (%s); re-plan first" % summary)
    if req.waive_overlap is None:
        raise DeliveryError("pr_overlap", "high-risk change overlaps open PR(s): %s; only the user can let that go, with --waive-overlap "
                            "and --overlap-pr for each" % summary)
    unnamed = [o for o in blocking if o["pr"] not in req.overlap_prs]
    if unnamed:
        raise DeliveryError("pr_overlap", "high-risk change overlaps open PR(s) that no --overlap-pr names: %s" % _overlap_text(unnamed))
    return True, ["high-risk open-PR overlap waived by user: %s" % summary]


def _check_overlaps(repo: gitio.Repo, adapter: forge.Forge, base_short: str, branch: str, subject: dict,
                    effective_risk: str, req: ShipRequest, saved: dict | None) -> tuple:
    changed = {item["path"] for item in subject["changed"]}
    overlaps = []
    for pr in adapter.list_open_prs_with_files(base_short, exclude_branch=branch, limit=500):
        shared = sorted(changed.intersection(pr.files))
        if not shared and not pr.truncated:
            continue
        stacked = bool(pr.head_sha) and gitio.attempt(repo.root, "merge-base", "--is-ancestor", pr.head_sha, subject["head_sha"])[0] == 0
        overlaps.append({"pr": pr.number, "files": shared, "stacked": stacked, "truncated": pr.truncated})
        if stacked:
            say("ahoo-swarm: note: PR #%d is a stacked ancestor of HEAD; overlap allowed" % pr.number)
    overlaps.sort(key=lambda item: (item["pr"], item["files"], item["truncated"]))
    blocking = [item for item in overlaps if not item["stacked"]]
    if not blocking:
        return overlaps, [], False
    overlap_waived, warnings = _resolve_overlap_hold(effective_risk, blocking, req, saved)
    return overlaps, warnings, overlap_waived


def _plan_digest(plan: dict) -> str:
    return sha256(canonical({key: plan[key] for key in BINDING_KEYS}))


def _check_clean(repo: gitio.Repo) -> None:
    dirty = gitio.dirt(repo.root)
    if dirty:
        raise SwarmError("worktree_dirty", "worktree is not clean: %s" % dirty)


def _check_expiry(saved: dict | None) -> None:
    if saved is not None and base.now_ns() > saved["expires_ns"]:
        raise DeliveryError("plan_expired", "plan %s expired; run ship --plan to create a fresh plan" % saved["plan_digest"][:12])


def _check_unmoved(repo: gitio.Repo, saved: dict | None, head_sha: str) -> None:
    """Refuse when what was checked is not what is here any more. The checks ask the forge, and that can take its time."""
    head = gitio.line(repo.root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if head != head_sha:
        raise DeliveryError("plan_drift", "HEAD moved from %s to %s while it was checked; ship again" % (head_sha[:12], head[:12] or "nothing"))
    _check_clean(repo)
    _check_expiry(saved)


def _evaluate_plan(repo: gitio.Repo, store: receipts.Store, settings: dict, req: ShipRequest, adapter: forge.Forge | None,
                   direct: bool = False) -> tuple:
    """Validate everything and return (plan_dict, saved_plan, subject, client, existing_pr, base_short, raw_push_url, title, body_bytes)."""
    given = ship_scan.read_body(req.body, req.body_file)  # before all else: stdin can take for ever, and what was looked up before is old then
    saved = _load_saved_plan(store, req.expect_plan)
    _confirm_overlap(repo, store, req, saved)
    _check_clean(repo)
    legacy = forge.legacy_push_gate_paths(repo)
    if legacy:
        raise DeliveryError(
            "legacy_hook_active",
            "active ahoo-claude-swarm pre-push gate blocks ship (%s); run `swarm.py migrate` then `swarm.py migrate --apply` first"
            % ", ".join(legacy),
        )
    subject = gitio.load_subject(repo, req.base)
    data = subject.data
    base_short = _short_branch(data["target_ref"])
    branch = _check_branch_safety(repo, data, base_short)
    raw_push_url, push_url = _single_push_url(repo)
    _check_merge_clean(repo, data["target_tip"], data["head_sha"])
    situation = _load_situation(repo, store, settings, subject, req.risk)
    verdict = policy.evaluate(situation)
    if verdict.holds:
        texts = "".join("\n  %s: %s" % (hold.code, hold.text) for hold in verdict.holds)
        raise SwarmError(verdict.holds[0].code, "%d holds:%s" % (len(verdict.holds), texts))
    title, body_bytes = _commit_defaults(repo, data, req, given)
    labels = tuple(sorted(set(req.labels)))
    scan_report = ship_scan.scan_range(
        repo, data["merge_base"], data["head_sha"], branch=branch, title=title, body_bytes=body_bytes, labels=labels,
    )
    for warn in scan_report.warnings:
        say("ahoo-swarm: warning: " + warn)
    if not scan_report.ok:
        raise SwarmError("pre_disclosure_secret", "leak scan blocked delivery: %s" % "; ".join(scan_report.findings[:5]))
    remote_branch_sha, warnings = _remote_state(repo, data, branch, base_short, raw_push_url, req, direct)
    client = adapter or forge.open_forge(repo.root, push_url=raw_push_url, host_aliases=settings.get("host_aliases"))
    forge_repo = client.repo_slug()
    _check_forge_repo_matches(push_url, forge_repo)
    pr_action, pr_number, existing, kept = _check_pr_target(client, base_short, branch, req, title, body_bytes)
    is_new = pr_action == "create"  # only then does the PR get what was scanned for it
    overlaps, overlapping, overlap_waived = _check_overlaps(repo, client, base_short, branch, data, verdict.risk, req, saved)
    warnings += kept + overlapping
    for warn in warnings:
        say("ahoo-swarm: warning: " + warn)
    reviews, gates, waivers = _evidence_ids(situation, verdict.risk)
    now = base.now_ns()
    plan = {
        "schema_version": 1, "repo_id": store.repo_id, "push_url": push_url,
        "forge": client.capabilities.name, "forge_repo": forge_repo, "branch": branch,
        "target_ref": data["target_ref"], "target_tip": data["target_tip"],
        "expected_old_remote_sha": remote_branch_sha, "head_sha": data["head_sha"], "head_tree": data["head_tree"],
        "pr_number": pr_number, "pr_action": pr_action,
        "title_digest": sha256(title.encode("utf-8", "surrogateescape")) if is_new else None,
        "body_digest": sha256(body_bytes) if is_new else None,
        "labels": list(labels) if is_new else [],
        "effective_risk": verdict.risk, "review_receipt_ids": reviews, "gate_receipt_ids": gates, "waiver_ids": waivers,
        "force_rewrite": req.force_rewrite, "auto_merge_requested": req.auto_merge, "overlap_waived": overlap_waived,
        "overlaps": overlaps, "warnings": warnings, "created_ns": now, "expires_ns": now + _plan_ttl_ns(),
    }
    plan["plan_digest"] = _plan_digest(plan)
    wrong = schema.check(plan, "plan.schema.json")
    if wrong:
        raise SwarmError("internal", "ship plan invalid: %s" % "; ".join(wrong[:3]))
    return plan, saved, subject, client, existing, base_short, raw_push_url, title, body_bytes


def create_plan(repo: gitio.Repo, store: receipts.Store, settings: dict, req: ShipRequest,
                adapter: forge.Forge | None = None) -> dict:
    """Validate and save a delivery plan without pushing or mutating the forge."""
    plan = _evaluate_plan(repo, store, settings, req, adapter)[0]
    folder = _plans_dir(store)
    base.durable_write(folder, plan["plan_digest"] + ".json", canonical(plan) + b"\n", replace=True)
    return plan


def _load_saved_plan(store: receipts.Store, digest: str | None) -> dict | None:
    """The plan that the caller has looked at, or None when they name none."""
    if digest is None:
        return None
    if not re.match(r"^[0-9a-f]{64}\Z", digest):
        raise SwarmError("usage", "--expect-plan must be a 64-hex SHA-256 digest")
    path = os.path.join(_plans_dir(store), digest + ".json")
    try:
        with open(path, "rb") as handle:
            saved = parse_json(handle.read())
    except (OSError, ValueError):
        raise DeliveryError("plan_drift", "no saved plan matches %s; run ship --plan first" % digest[:12])
    if not isinstance(saved, dict) or schema.check(saved, "plan.schema.json") or saved.get("plan_digest") != digest:
        raise DeliveryError("plan_drift", "saved plan %s is invalid; re-plan first" % digest[:12])
    _check_expiry(saved)
    return saved


def _required_check_names_ok(checks: forge.RequiredChecks) -> bool:
    if not checks.determined or not checks.names:
        return False
    raw = (os.environ.get("AHOO_SWARM_REQUIRED_CHECKS") or "").strip()
    if not raw:
        return True
    wanted = [item.strip() for item in raw.split(",") if item.strip()]
    return set(wanted).issubset(checks.names)


def _push_ref(repo: gitio.Repo, raw_push_url: str, branch: str, head_sha: str, old_sha: str) -> None:
    """Push one commit if the branch is still at `old_sha`, or still not there when that is "". Git takes a lease as leave to rewrite,
    so what keeps the work of others is _check_remote_history, which has looked at this very `old_sha`."""
    lease = "--force-with-lease=refs/heads/%s:%s" % (branch, old_sha)
    code, _, err = gitio.attempt(repo.root, "push", "--no-follow-tags", "--recurse-submodules=no", lease, "origin",
                                 "%s:refs/heads/%s" % (head_sha, branch), user_config=True)
    if code != 0:
        detail = err.decode("utf-8", "replace").strip().splitlines()[:2]
        raise DeliveryError("push_failed", "git push failed%s" % (": " + " ".join(detail) if detail else ""))
    try:
        actual, _ = _remote_refs(repo, raw_push_url, branch, branch)
    except SwarmError:
        say("ahoo-swarm: warning: git push succeeded for %s, but post-push ls-remote verification failed" % branch)
        raise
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


def _create_pr_from_bytes(client: forge.Forge, base_short: str, branch: str, title: str,
                          body_bytes: bytes, labels: tuple, head_sha: str) -> forge.PullRequest:
    fd, temp_path = tempfile.mkstemp(prefix="ahoo-body-", suffix=".md")
    try:
        os.chmod(temp_path, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(body_bytes)
        pr = client.create_pr(base_short, branch, title, temp_path, labels=labels)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temp_path)
    if pr.head_sha and pr.head_sha != head_sha:
        raise DeliveryError("pr_state_invalid", "created PR #%d head %s != planned %s" % (pr.number, pr.head_sha[:12], head_sha[:12]))
    return pr


def _configure_auto_merge(client: forge.Forge, pr_number: int, base_short: str, plan: dict) -> tuple:
    """Return (merge_mode, required_checks, error_message_or_none)."""
    if not plan["auto_merge_requested"]:
        return "open_manual", [], None
    if not client.capabilities.supports_sha_pinned_auto_merge:
        say("ahoo-swarm: note: %s does not support SHA-pinned auto-merge; leaving PR #%d open for manual or post-CI merge"
            % (client.capabilities.name, pr_number))
        return "open_manual", [], None
    check_names: list = []
    try:
        checks = client.required_status_checks(base_short, plan["forge_repo"])
        check_names = list(checks.names)
        if not _required_check_names_ok(checks):
            say("ahoo-swarm: note: required status checks not confirmed on %s; leaving PR #%d open" % (base_short, pr_number))
            return "open_manual", check_names, None
        live = client.view_pr(pr_number)
        allowed_shas = {plan["head_sha"], plan["expected_old_remote_sha"]} - {""}
        if live.state != "OPEN" or live.cross_repo or live.head != plan["branch"] or live.base != base_short or live.head_sha not in allowed_shas:
            return "auto_merge_failed", check_names, "PR #%d changed before enabling auto-merge" % pr_number
        mode = client.enable_auto_merge(pr_number, plan["head_sha"])
        return mode, check_names, None
    except SwarmError as error:
        say("ahoo-swarm: note: push succeeded but auto-merge stayed OFF on PR #%d: %s" % (pr_number, error))
        return "auto_merge_failed", check_names, str(error)


def _disable_auto_if_active(client: forge.Forge, existing: forge.PullRequest | None) -> bool:
    if existing is None or not existing.auto_merge or not client.capabilities.supports_sha_pinned_auto_merge:
        return False
    client.disable_auto_merge(existing.number)
    try:
        rechecked = client.view_pr(existing.number)
    except SwarmError:
        say("ahoo-swarm: warning: auto-merge was disabled on PR #%d, but rechecking PR state failed" % existing.number)
        raise
    if rechecked.state != "OPEN" or rechecked.auto_merge:
        raise DeliveryError("pr_state_invalid", "could not confirm auto-merge disabled on PR #%d before push" % existing.number)
    return True


def _sync_pr_after_push(client: forge.Forge, base_short: str, title: str, live_plan: dict, body_bytes: bytes | None) -> forge.PullRequest:
    if live_plan["pr_action"] == "create":
        return _create_pr_from_bytes(client, base_short, live_plan["branch"], title, body_bytes or b"", tuple(live_plan["labels"]), live_plan["head_sha"])
    pr = client.view_pr(live_plan["pr_number"])
    if pr.state != "OPEN":
        raise DeliveryError("pr_state_invalid", "PR #%d is no longer OPEN after push (%s)" % (pr.number, pr.state))
    if live_plan["pr_action"] == "update":
        _post_update_comment(client, pr.number, live_plan)
    return pr


def _check_expected(req: ShipRequest, saved: dict | None, live: dict) -> None:
    """Refuse when this is not what the caller has looked at. An empty value was given too, as by a variable that is not set."""
    if req.expect_head is not None and live["head_sha"] != req.expect_head:
        raise DeliveryError("plan_drift", "HEAD drifted: expected %s, got %s" % (req.expect_head[:12] or "nothing", live["head_sha"][:12]))
    if saved is not None and live["plan_digest"] != req.expect_plan:
        changed = [k for k in BINDING_KEYS if saved.get(k) != live.get(k)]
        raise DeliveryError("plan_drift", "plan inputs drifted (%s); re-plan before shipping" % ", ".join(changed))


def execute_plan(repo: gitio.Repo, store: receipts.Store, settings: dict, req: ShipRequest,
                 adapter: forge.Forge | None = None) -> tuple:
    """Check everything, push once, create/update PR, and write an immutable `shipped` receipt. Only --expect-plan needs a saved plan."""
    live_plan, saved, subject, client, existing, base_short, raw_push_url, title, body_bytes = _evaluate_plan(
        repo, store, settings, req, adapter, direct=req.expect_plan is None,
    )
    _check_expected(req, saved, live_plan)
    auto_disabled = _disable_auto_if_active(client, existing)
    try:
        _check_unmoved(repo, saved, live_plan["head_sha"])
        _push_ref(repo, raw_push_url, live_plan["branch"], live_plan["head_sha"], live_plan["expected_old_remote_sha"])
    except SwarmError:
        if auto_disabled and existing is not None:
            say("ahoo-swarm: warning: auto-merge was disabled on PR #%d before push failed; re-enable it or retry ship" % existing.number)
        raise
    pr = _sync_pr_after_push(client, base_short, title, live_plan, body_bytes)
    merge_mode, required_checks, auto_err = _configure_auto_merge(client, pr.number, base_short, live_plan)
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
        "overlap_count": sum(1 for item in live_plan["overlaps"] if not item.get("stacked")),
        "overlap_waived": bool(live_plan["overlap_waived"]),
    }
    receipt_path = outcome.append_delivery(store, "shipped", subject.data, body)
    if saved is not None:
        with contextlib.suppress(OSError, SwarmError):
            os.unlink(os.path.join(_plans_dir(store), saved["plan_digest"] + ".json"))
    if auto_err:
        raise DeliveryError("pr_state_invalid", "pushed PR #%d but auto-merge failed: %s" % (pr.number, auto_err), receipt=receipt_path)
    return body, receipt_path
