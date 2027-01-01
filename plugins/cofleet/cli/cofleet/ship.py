from __future__ import annotations
# Canonical Safe PR Delivery (`ship`): checks everything, pushes once if the remote branch is still what was checked, and writes a
# `shipped` receipt. `--plan` only checks. Strict fast-forward default, zero `.git/hooks/` mutation, zero `git push --dry-run`.

import contextlib
import os
import re
import shlex
import signal
import tempfile
from dataclasses import dataclass
from urllib.parse import urlsplit

from cofleet import base, forge, gitio, outcome, policy, receipts, review, schema, ship_scan
from cofleet.base import SwarmError, canonical, parse_json, say, sha256
from cofleet.forge import DeliveryError

DEFAULT_PLAN_TTL_SEC = 300
SHOWN_COMMITS = 20
SYNC_SECONDS = 15.0
LEGACY_HOOK = b"# ahoo-claude-swarm pre-push gate v1"
LEGACY_DELEGATE = b"h=$(git rev-parse --git-common-dir)/hooks/pre-push"  # the line of that plugin by which a hook elsewhere runs it
BASE_BRANCHES = frozenset(("main", "master"))
BINDING_KEYS = (
    "schema_version", "repo_id", "push_url", "forge", "forge_repo", "branch", "target_ref", "target_tip", "expected_old_remote_sha",
    "head_sha", "head_tree", "pr_number", "pr_action", "title_digest", "body_digest", "labels", "effective_risk", "review_receipt_ids",
    "gate_receipt_ids", "waiver_ids", "force_rewrite", "auto_merge_requested", "overlap_waived", "overlaps",
)
# What a `shipped` receipt has under the same name as the plan.
SHIPPED_KEYS = ("forge", "forge_repo", "pr_action", "branch", "target_ref", "target_tip", "head_sha", "head_tree", "force_rewrite",
                "effective_risk", "review_receipt_ids", "gate_receipt_ids", "waiver_ids", "plan_digest", "overlap_waived")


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
    expect_head: str | None = None
    expect_plan: str | None = None


def _short_branch(ref: str) -> str:
    if ref.startswith("refs/remotes/origin/"):
        return ref[len("refs/remotes/origin/"):]
    if ref.startswith("refs/remotes/"):
        raise SwarmError("usage", "target ref %s is not on origin; ship targets origin branches only" % ref)
    return next((ref[len(prefix):] for prefix in ("refs/heads/", "origin/") if ref.startswith(prefix)), ref)


def _plans_dir(store: receipts.Store) -> str:
    return outcome.ensure_store_dirs(store, "plans")


def _plan_ttl_ns() -> int:
    given = (os.environ.get("COFLEET_TEST_PLAN_TTL_SEC") or "").strip() or str(DEFAULT_PLAN_TTL_SEC)
    if not re.match(r"^[1-9][0-9]{0,5}\Z", given):
        raise SwarmError("usage", "COFLEET_TEST_PLAN_TTL_SEC must be a positive integer")
    return int(given) * 10**9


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
    code, out, err = gitio.attempt(repo.root, "ls-remote", remote_url, "refs/heads/" + branch, "refs/heads/" + base_short, user_config=True)
    if code != 0:
        detail = err.decode("utf-8", "replace").strip().splitlines()[:1]
        raise SwarmError("api_error", "git ls-remote push URL failed%s" % (": " + detail[0] if detail else ""))
    refs = {parts[1]: parts[0] for parts in map(str.split, gitio.text(out).splitlines()) if len(parts) >= 2}
    return refs.get("refs/heads/" + branch, ""), refs.get("refs/heads/" + base_short, "")


def _hook_text(hook: str) -> bytes:
    """What is in a hook, or nothing when git would not run it."""
    with contextlib.suppress(OSError):
        if os.path.isfile(hook) and os.access(hook, os.X_OK):
            with open(hook, "rb") as handle:
                return handle.read(1 << 20)
    return b""


def _behind_husky(hook: str) -> tuple:
    """(the hook that a wrapper of Husky runs, what is in it). Husky leads git to .husky/_, and what lies there runs the file of the same name
    one directory up by `sh`, also when that one may not be executed."""
    folder, name = os.path.split(hook)
    own = os.path.join(os.path.dirname(folder), name)
    if os.path.basename(folder) == "_" and _hook_text(hook) and os.path.isfile(own):
        with contextlib.suppress(OSError), open(own, "rb") as handle:
            return own, handle.read(1 << 20)
    return own, b""


def _check_no_legacy_hook(repo: gitio.Repo) -> None:
    """The gate of ahoo-claude-swarm refuses every push but its own. It is looked for where git takes the hook of our push from, also by
    core.hooksPath and behind Husky, and in the hooks of the repository when the hook there runs them by the line that this plugin gave for that.
    All are only read: somebody may have added checks of their own to them, so whoever has put the gate there takes it away."""
    hook = os.path.join(repo.root, gitio.line(repo.root, "rev-parse", "--git-path", "hooks/pre-push", user_config=True))
    text, shared, by = _hook_text(hook), os.path.join(repo.common_dir, "hooks", "pre-push"), ""
    own, behind = _behind_husky(hook)
    if LEGACY_HOOK in text:
        gate = hook
    elif LEGACY_HOOK in behind:
        gate, by = own, ", because %s calls it" % shlex.quote(hook)
    elif LEGACY_DELEGATE in text + behind and LEGACY_HOOK in _hook_text(shared):
        gate, by = shared, ", because %s calls it" % shlex.quote(hook if LEGACY_DELEGATE in text else own)
    else:
        return
    chained = gate + ".ahoo-chained"
    then = "put your own hook from before back in its place: %s" % shlex.quote(chained) if os.path.lexists(chained) else "remove that file"
    raise DeliveryError("legacy_hook_active", "the pre-push gate of ahoo-claude-swarm is still active%s. Look at it first:\ncat %s\n"
                        "Keep a copy elsewhere if it has checks of your own. Then %s, and ship again" % (by, shlex.quote(gate), then))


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
        raise DeliveryError("non_fast_forward", "remote %s is at %s (not an ancestor of HEAD); rebase/fetch or pass --force-rewrite"
                            % (branch, remote_sha[:12]))
    local_remote = gitio.line(repo.root, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/" + branch + "^{commit}")
    if local_remote != remote_sha:
        raise DeliveryError("remote_head_unseen", "remote %s moved to unseen commit %s (local origin/%s is %s); run git fetch origin first"
                            % (branch, remote_sha[:12], branch, local_remote[:12] if local_remote else "missing"))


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


def _evidence_ids(situation: policy.Situation, risk: str) -> tuple:
    line = policy.Lineage(situation)
    first, second = line.votes(risk)
    # A delta run is no approval of its own: it counts together with the very vote beside it, and with no other one.
    stands_on = [first, second] if any(vote and vote["body"]["mode"] == "delta" for vote in (first, second)) else line.approvals()
    reviews = sorted({r["id"] for r in stands_on if r})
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


def _overlap_text(overlaps: list) -> str:
    return "; ".join("#%d (%s)" % (o["pr"], "truncated" if o["truncated"] else ", ".join(o["files"][:5])) for o in overlaps)


def _check_overlaps(repo: gitio.Repo, adapter: forge.Forge, base_short: str, branch: str, subject: dict, risk: str, auto_merge: bool) -> tuple:
    """(open PRs that change the same files, warnings). The PR may be opened beside these, for a person or a rebase to settle. What must
    not happen is that a change of high risk lands beside one of them with nobody looking."""
    changed = {item["path"] for item in subject["changed"]}
    overlaps = []
    for pr in adapter.list_open_prs_with_files(base_short, exclude_branch=branch, limit=500):
        shared = sorted(changed.intersection(pr.files))
        if not shared and not pr.truncated:
            continue
        stacked = bool(pr.head_sha) and gitio.attempt(repo.root, "merge-base", "--is-ancestor", pr.head_sha, subject["head_sha"])[0] == 0
        overlaps.append({"pr": pr.number, "files": shared, "stacked": stacked, "truncated": pr.truncated})
        if stacked:
            say("cofleet: note: PR #%d is a stacked ancestor of HEAD; overlap allowed" % pr.number)
    overlaps.sort(key=lambda item: (item["pr"], item["files"], item["truncated"]))
    blocking = [item for item in overlaps if not item["stacked"]]
    if blocking and risk == "high" and auto_merge:
        raise DeliveryError("pr_overlap", "high-risk change overlaps open PR(s): %s; ship it without --auto-merge, or once these are closed"
                            % _overlap_text(blocking))
    return overlaps, ["%s change overlaps open PR(s): %s" % (risk, _overlap_text(blocking))] if blocking else []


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
    _check_clean(repo)
    _check_no_legacy_hook(repo)
    subject = gitio.load_subject(repo, req.base)
    data = subject.data
    base_short = _short_branch(data["target_ref"])
    branch = _check_branch_safety(repo, data, base_short)
    raw_push_url, push_url = _single_push_url(repo)
    _check_merge_clean(repo, data["target_tip"], data["head_sha"])
    situation = review.load_situation(repo, store, settings, subject, req.risk)
    verdict = policy.evaluate(situation)
    if verdict.holds:
        texts = "".join("\n  %s: %s" % (hold.code, hold.text) for hold in verdict.holds)
        raise SwarmError(verdict.holds[0].code, "%d holds:%s" % (len(verdict.holds), texts))
    title, body_bytes = _commit_defaults(repo, data, req, given)
    labels = tuple(sorted(set(req.labels)))
    scan_report = ship_scan.scan_range(repo, data["merge_base"], data["head_sha"], branch=branch, title=title, body_bytes=body_bytes, labels=labels)
    for warn in scan_report.warnings:
        say("cofleet: warning: " + warn)
    if not scan_report.ok:
        raise SwarmError("pre_disclosure_secret", "leak scan blocked delivery: %s" % "; ".join(scan_report.findings[:5]))
    remote_branch_sha, warnings = _remote_state(repo, data, branch, base_short, raw_push_url, req, direct)
    client = adapter or forge.open_forge(repo.root, push_url=raw_push_url, host_aliases=settings.get("host_aliases"))
    forge_repo = client.repo_slug()
    _check_forge_repo_matches(push_url, forge_repo)
    pr_action, pr_number, existing, kept = _check_pr_target(client, base_short, branch, req, title, body_bytes)
    is_new = pr_action == "create"  # only then does the PR get what was scanned for it
    overlaps, overlapping = _check_overlaps(repo, client, base_short, branch, data, verdict.risk, req.auto_merge)
    warnings += kept + overlapping + [n for n in verdict.notes if n.startswith("auto_gate_advisory: ")]
    for warn in warnings:
        say("cofleet: warning: " + warn)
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
        "force_rewrite": req.force_rewrite, "auto_merge_requested": req.auto_merge,
        "overlap_waived": False,  # nobody is asked any more; the schema still has it
        "overlaps": overlaps, "warnings": warnings, "created_ns": now, "expires_ns": now + _plan_ttl_ns(),
    }
    plan["plan_digest"] = _plan_digest(plan)
    wrong = schema.check(plan, "plan.schema.json")
    if wrong:
        raise SwarmError("internal", "ship plan invalid: %s" % "; ".join(wrong[:3]))
    return plan, saved, subject, client, existing, base_short, raw_push_url, title, body_bytes


def create_plan(repo: gitio.Repo, store: receipts.Store, settings: dict, req: ShipRequest, adapter: forge.Forge | None = None) -> dict:
    """Validate and save a delivery plan without pushing or mutating the forge."""
    plan = _evaluate_plan(repo, store, settings, req, adapter)[0]
    base.durable_write(_plans_dir(store), plan["plan_digest"] + ".json", canonical(plan) + b"\n", replace=True)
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
    raw = (os.environ.get("COFLEET_REQUIRED_CHECKS") or "").strip()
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
        say("cofleet: warning: git push succeeded for %s, but post-push ls-remote verification failed" % branch)
        raise
    if actual != head_sha:
        raise DeliveryError("push_failed", "remote %s is %s after push, expected %s" % (branch, actual[:12] or "missing", head_sha[:12]))


@contextlib.contextmanager
def _text_file(data: bytes):
    """The path of a file with this text, which the CLI of a forge takes from there. Only its owner can read it, and it is gone afterwards."""
    fd, path = tempfile.mkstemp(prefix="ahoo-body-", suffix=".md")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        yield path
    finally:
        with contextlib.suppress(OSError):
            os.unlink(path)


def _post_update_comment(client: forge.Forge, pr_number: int, plan: dict) -> None:
    text = "Updated PR head to `%s` (tree `%s`, risk `%s`, reviews=%d, gates=%d).\n" % (
        plan["head_sha"][:12], plan["head_tree"][:12], plan["effective_risk"], len(plan["review_receipt_ids"]), len(plan["gate_receipt_ids"]))
    try:
        with _text_file(text.encode("utf-8")) as path:
            client.comment_pr(pr_number, path)
    except SwarmError as error:
        say("cofleet: warning: update comment failed: %s" % error)


def _create_pr_from_bytes(client: forge.Forge, base_short: str, branch: str, title: str,
                          body_bytes: bytes, labels: tuple, head_sha: str) -> forge.PullRequest:
    with _text_file(body_bytes) as path:
        pr = client.create_pr(base_short, branch, title, path, labels=labels)
    if pr.head_sha and pr.head_sha != head_sha:
        raise DeliveryError("pr_state_invalid", "created PR #%d head %s != planned %s" % (pr.number, pr.head_sha[:12], head_sha[:12]))
    return pr


def _configure_auto_merge(repo: gitio.Repo, client: forge.Forge, pr_number: int, base_short: str, plan: dict, subject_data: dict) -> tuple:
    """Return (merge_mode, required_checks, error_message_or_none)."""
    if not plan["auto_merge_requested"]:
        return "open_manual", [], None
    if not client.capabilities.supports_sha_pinned_auto_merge:
        say("cofleet: note: %s does not support SHA-pinned auto-merge; leaving PR #%d open for manual or post-CI merge"
            % (client.capabilities.name, pr_number))
        return "open_manual", [], None
    check_names: list = []
    try:
        checks = client.required_status_checks(base_short, plan["forge_repo"])
        check_names = list(checks.names)
        if not _required_check_names_ok(checks):
            say("cofleet: note: required status checks not confirmed on %s; leaving PR #%d open" % (base_short, pr_number))
            return "open_manual", check_names, None
        live = client.view_pr(pr_number)
        allowed_shas = {plan["head_sha"], plan["expected_old_remote_sha"]} - {""}
        if live.state != "OPEN" or live.cross_repo or live.head != plan["branch"] or live.base != base_short or live.head_sha not in allowed_shas:
            return "auto_merge_failed", check_names, "PR #%d changed before enabling auto-merge" % pr_number
        if plan["effective_risk"] == "high":
            overlaps, overlapping = _check_overlaps(repo, client, base_short, plan["branch"], subject_data, "high", False)
            plan["overlaps"] = overlaps
            if overlapping:
                raise DeliveryError("pr_overlap", overlapping[0] + "; auto-merge refused")
        return client.enable_auto_merge(pr_number, plan["head_sha"]), check_names, None
    except SwarmError as error:
        say("cofleet: note: push succeeded but auto-merge stayed OFF on PR #%d: %s" % (pr_number, error))
        return "auto_merge_failed", check_names, str(error)


def _disable_auto_if_active(client: forge.Forge, existing: forge.PullRequest | None) -> bool:
    if existing is None or not existing.auto_merge or not client.capabilities.supports_sha_pinned_auto_merge:
        return False
    client.disable_auto_merge(existing.number)
    try:
        rechecked = client.view_pr(existing.number)
    except SwarmError:
        say("cofleet: warning: auto-merge was disabled on PR #%d, but rechecking PR state failed" % existing.number)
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


class _TooLate(BaseException):
    """The time of the sync is over. A SwarmError would be taken for what the forge says about one PR, and the next one be asked about."""


def _too_late(*_) -> None:
    raise _TooLate("no answer within %d seconds" % SYNC_SECONDS)


def _sync_outcomes(repo: gitio.Repo, store: receipts.Store, settings: dict, adapter: forge.Forge | None) -> None:
    """Learn what became of the PRs that were shipped before. This one is out and has its receipt, so a failure here is told, and no more."""
    if os.environ.get("COFLEET_SKIP_POST_SHIP_SYNC") == "1":
        return
    try:
        before = signal.signal(signal.SIGALRM, _too_late)
        try:
            signal.setitimer(signal.ITIMER_REAL, SYNC_SECONDS)
            trouble = "; ".join(outcome.sync_outcomes(repo, store, adapter, settings.get("host_aliases"))["errors"][:3])
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, before or signal.SIG_DFL)
    except (Exception, KeyboardInterrupt, _TooLate) as error:
        trouble = str(error) or type(error).__name__
    if trouble:
        say("cofleet: note: the PR is shipped, but its outcome sync is not complete (%s); run cofleet.py outcome sync later" % trouble)


def execute_plan(repo: gitio.Repo, store: receipts.Store, settings: dict, req: ShipRequest, adapter: forge.Forge | None = None) -> tuple:
    """Check everything, push once, create/update PR, and write an immutable `shipped` receipt. Only --expect-plan needs a saved plan."""
    live_plan, saved, subject, client, existing, base_short, raw_push_url, title, body_bytes = _evaluate_plan(
        repo, store, settings, req, adapter, direct=req.expect_plan is None)
    _check_expected(req, saved, live_plan)
    auto_disabled = _disable_auto_if_active(client, existing)
    try:
        _check_unmoved(repo, saved, live_plan["head_sha"])
        _push_ref(repo, raw_push_url, live_plan["branch"], live_plan["head_sha"], live_plan["expected_old_remote_sha"])
    except SwarmError:
        if auto_disabled and existing is not None:
            say("cofleet: warning: auto-merge was disabled on PR #%d before push failed; re-enable it or retry ship" % existing.number)
        raise
    pr = _sync_pr_after_push(client, base_short, title, live_plan, body_bytes)
    merge_mode, required_checks, auto_err = _configure_auto_merge(repo, client, pr.number, base_short, live_plan, subject.data)
    key = (live_plan["forge"], live_plan["forge_repo"], pr.number)
    body = dict(
        {name: live_plan[name] for name in SHIPPED_KEYS}, pr_number=pr.number, pr_url=pr.url, prev_remote_sha=live_plan["expected_old_remote_sha"],
        merge_mode=merge_mode, required_checks=required_checks, overlap_count=sum(1 for item in live_plan["overlaps"] if not item.get("stacked")),
        first_ship=all(outcome._pr_key(shipped) != key for shipped in outcome.load_delivery(store).of("shipped")),
    )
    receipt_path = outcome.append_delivery(store, "shipped", subject.data, body)
    if saved is not None:
        with contextlib.suppress(OSError, SwarmError):
            os.unlink(os.path.join(_plans_dir(store), saved["plan_digest"] + ".json"))
    _sync_outcomes(repo, store, settings, adapter)
    if auto_err:
        raise DeliveryError("pr_state_invalid", "pushed PR #%d but auto-merge failed: %s" % (pr.number, auto_err), receipt=receipt_path)
    return body, receipt_path
