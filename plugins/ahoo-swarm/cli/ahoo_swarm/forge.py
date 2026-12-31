from __future__ import annotations
# Multi-forge adapter for GitHub (`gh`) and minimal Gitea (`gt`). Strictly stdlib Python 3.9+, never through a shell,
# and Gitea NEVER uses `--auto` scheduled auto-merge or timeline scraping.

import json
import os
import re
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

from ahoo_swarm import base, gitio, proc
from ahoo_swarm.base import BACKEND, HELD, USAGE, SwarmError

DELIVERY_CODES = {
    **dict.fromkeys(("pr_overlap", "plan_drift", "base_moved", "plan_expired", "non_fast_forward",
                     "remote_head_unseen", "pr_state_invalid", "hook_modified", "open_legacy_findings",
                     "legacy_hook_active"), (HELD, "held", False)),
    **dict.fromkeys(("multi_push_url", "push_to_base_branch", "detached_head", "forge_ambiguous", "pr_not_found"),
                    (USAGE, "refused", False)),
    "push_failed": (BACKEND, "failed", False),
}
LEGACY_HOOK_MARKER = "# ahoo-claude-swarm pre-push gate v1"
LEGACY_HOOK_DELEGATE = (
    'h=$(git rev-parse --git-common-dir)/hooks/pre-push; [ ! -x "$h" ] || [ "$h" -ef "$0" ] || "$h" "$@" || exit $?'
)
LEGACY_HOOK_DELEGATE_PREFIX = LEGACY_HOOK_DELEGATE.partition(";")[0]


def _read_hook_text(path: str) -> str:
    if not os.path.isfile(path):
        return ""
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read(1 << 20)
    except OSError:
        return ""


def legacy_push_gate_paths(repo: gitio.Repo) -> list:
    """Return active legacy `ahoo-claude-swarm` pre-push gate paths (ignoring inert delegate lines when common hook is absent)."""
    common_hook = os.path.join(repo.common_dir, "hooks", "pre-push")
    common_active = os.access(common_hook, os.X_OK) and LEGACY_HOOK_MARKER in _read_hook_text(common_hook)
    found = [common_hook] if common_active else []
    candidates = []
    hooks_path = gitio.line(repo.root, "config", "--get", "core.hooksPath", user_config=True)
    if hooks_path:
        resolved = hooks_path if os.path.isabs(hooks_path) else os.path.join(repo.root, hooks_path)
        candidates.append(os.path.join(resolved, "pre-push"))
    candidates.append(os.path.join(repo.root, ".husky", "pre-push"))
    for path in dict.fromkeys(candidates):
        if os.path.realpath(path) == os.path.realpath(common_hook):
            continue
        text = _read_hook_text(path)
        if not text:
            continue
        if (LEGACY_HOOK_MARKER in text and os.access(path, os.X_OK)) or (LEGACY_HOOK_DELEGATE_PREFIX in text and common_active):
            found.append(path)
    return found

REAL_FAILURE_CONCLUSIONS = frozenset(("FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE"))
CANCELLED_CONCLUSIONS = frozenset(("CANCELLED",))
PASSED_CONCLUSIONS = frozenset(("SUCCESS",))
PENDING_STATUSES = frozenset(("QUEUED", "IN_PROGRESS", "WAITING", "PENDING", "REQUESTED"))
REAL_FAILURE_STATES = frozenset(("FAILURE", "ERROR"))
PASSED_STATES = frozenset(("SUCCESS",))
GITEA_WILD = {"**": ".*", "*": "[^/]*", "?": "[^/]"}


class DeliveryError(SwarmError):
    """Error for delivery/migration subcodes not yet registered in base.CODES."""

    def __init__(self, code: str, message: str, receipt: str | None = None):
        if code in base.CODES:
            super().__init__(code, message, receipt)
            return
        Exception.__init__(self, message)
        self.code, self.receipt = code, receipt
        self.exit, self.outcome, self.retryable = DELIVERY_CODES[code]


@dataclass(frozen=True)
class ForgeCapabilities:
    name: str
    supports_sha_pinned_auto_merge: bool


@dataclass(frozen=True)
class PullRequest:
    number: int
    state: str  # "OPEN" | "CLOSED" | "MERGED"
    head: str
    base: str
    head_sha: str
    cross_repo: bool
    auto_merge: bool
    url: str
    merged_at: str | None = None


@dataclass(frozen=True)
class OpenPrFiles:
    number: int
    head: str
    head_sha: str
    files: tuple
    truncated: bool = False


@dataclass(frozen=True)
class RequiredChecks:
    determined: bool
    names: tuple


@dataclass(frozen=True)
class PrOutcomeInfo:
    number: int
    state: str
    head_sha: str
    merged_at: str | None
    commit_count: int | None
    ci_real_failures: int | None
    ci_cancelled: int | None
    ci_pending: int | None
    checks_known: bool
    ci_passed: int | None = None  # in memory only: the outcome receipt (schema v1) does not hold it


def _resolve_binary(name: str, env_key: str) -> str:
    override = (os.environ.get(env_key) or "").strip()
    if override:
        found = override if os.path.isabs(override) else proc.find_binary(override)
        if found and os.path.isfile(found) and os.access(found, os.X_OK):
            return found
        raise SwarmError("backend_missing", "%s=%s is not an executable file" % (env_key, override))
    found = proc.find_binary(name)
    if not found:
        raise SwarmError("backend_missing", "%s CLI not found in an absolute PATH entry" % name)
    return found


def _parse_json_stream(raw: bytes) -> list:
    """Parse one or more concatenated JSON values (e.g. from `gh api --paginate`)."""
    text = raw.decode("utf-8", "replace").strip()
    if not text:
        return []
    decoder, values, pos, length = json.JSONDecoder(), [], 0, len(text)
    while pos < length:
        while pos < length and text[pos].isspace():
            pos += 1
        if pos >= length:
            break
        try:
            item, pos = decoder.raw_decode(text, pos)
        except ValueError as error:
            raise SwarmError("api_error", "invalid JSON from forge CLI: %s" % error)
        values.append(item)
    return values


def _parse_one_json(raw: bytes, label: str):
    items = _parse_json_stream(raw)
    if len(items) != 1:
        raise SwarmError("api_error", "expected one JSON value from %s, got %d" % (label, len(items)))
    return items[0]


def _host_of_url(url: str) -> str:
    text = (url or "").strip()
    if not text or text.startswith(("/", "./", "../", "file://")):
        return ""
    if "://" in text:
        try:
            return (urlsplit(text).hostname or "").lower()
        except ValueError:
            return ""
    match = re.match(r"(?:[^@/:\s]+@)?(\[[^\]/]+\]|[^:/\s]+):(.+)\Z", text, re.DOTALL)
    return match.group(1).strip("[]").lower() if match else ""


def normalize_push_url(url: str) -> str:
    """Canonical URL without credentials or trailing `.git`."""
    text = (url or "").strip()
    if "://" in text:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
        port = ":%d" % parts.port if parts.port else ""
        path = parts.path.rstrip("/")
        path = path[:-4] if path.endswith(".git") else path
        return "%s://%s%s%s" % (parts.scheme.lower(), host, port, path)
    match = re.match(r"(?:[^@/:\s]+@)?(\[[^\]/]+\]|[^:/\s]+):(.+)\Z", text, re.DOTALL)
    if match:
        path = "/" + match.group(2).lstrip("/").rstrip("/")
        path = path[:-4] if path.endswith(".git") else path
        return "ssh://%s%s" % (match.group(1).strip("[]").lower(), path)
    return text[:-4] if text.endswith(".git") else text.rstrip("/")


def _env_for_forge() -> dict:
    return {k: v for k, v in proc.scrub(os.environ).items() if k != "GH_REPO"}


def _probe_host_in_gh(root: str, host: str) -> bool:
    gh = proc.find_binary("gh")
    if not gh:
        return False
    code, _, _ = proc.capture([gh, "auth", "status", "--hostname", host], root, _env_for_forge(), timeout=15.0)
    return code == 0


def _probe_host_in_gt(root: str, host: str) -> bool:
    gt = proc.find_binary("gt")
    if not gt:
        return False
    code, out, _ = proc.capture([gt, "--no-input", "auth", "status", "--json", "host"], root, _env_for_forge(), timeout=15.0)
    if code != 0:
        return False
    try:
        rows = _parse_one_json(out, "gt auth status")
    except SwarmError:
        return False
    if not isinstance(rows, list):
        return False
    for row in rows:
        raw = str((row or {}).get("host") or "").lower()
        cleaned = re.sub(r"^https?://", "", raw).split("/", 1)[0].split(":", 1)[0]
        if cleaned == host:
            return True
    return False


def _resolve_ssh_host(root: str, host: str) -> str:
    ssh = proc.find_binary("ssh")
    if not ssh or not host:
        return host
    code, out, _ = proc.capture([ssh, "-G", host], root, _env_for_forge(), timeout=5.0)
    if code != 0:
        return host
    for line in out.decode("utf-8", "replace").splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "hostname":
            return parts[1].strip().lower() or host
    return host


def _resolve_host(root: str, push_url: str | None, host_aliases: dict | None) -> str:
    url = push_url if push_url is not None else gitio.line(root, "remote", "get-url", "origin", user_config=True)
    raw = _host_of_url(url)
    if not raw:
        return ""
    aliases = {k.lower(): v.lower() for k, v in (host_aliases or {}).items()}
    return aliases.get(raw, _resolve_ssh_host(root, raw))


def detect_forge_name(root: str, push_url: str | None = None, host_aliases: dict | None = None) -> str:
    override = (os.environ.get("AHOO_SWARM_FORGE") or "").strip().lower()
    if override:
        if override in ("github", "gitea"):
            return override
        raise SwarmError("usage", "unsupported AHOO_SWARM_FORGE=%s (expected github or gitea)" % override)
    host = _resolve_host(root, push_url, host_aliases)
    if not host or host in ("github.com", "ssh.github.com") or host.endswith(".github.com"):
        return "github"
    if host == "gitea.com" or host.endswith(".gitea.com"):
        return "gitea"
    in_gh, in_gt = _probe_host_in_gh(root, host), _probe_host_in_gt(root, host)
    if in_gh and not in_gt:
        return "github"
    if in_gt and not in_gh:
        return "gitea"
    raise DeliveryError("forge_ambiguous", "cannot detect forge for host %s; set AHOO_SWARM_FORGE=github|gitea" % host)


def _match_gitea_glob(pattern: str, branch: str) -> bool | None:
    if not pattern or any(ch in pattern for ch in "{}[]"):
        return None
    parts = re.split(r"(\*\*|\*|\?)", pattern)
    regex = "".join(GITEA_WILD.get(part) or re.escape(part) for part in parts)
    return re.match(regex + r"\Z", branch) is not None


class Forge:
    """Base interface implemented by GitHubForge and GiteaForge."""

    capabilities: ForgeCapabilities

    def __init__(self, root: str, binary: str):
        self.root, self.binary = root, binary

    def _run(self, args: list, timeout: float = 60.0) -> tuple:
        return proc.capture([self.binary, *args], self.root, _env_for_forge(), timeout=timeout)

    def _must(self, args: list, label: str, timeout: float = 60.0) -> bytes:
        code, out, err = self._run(args, timeout=timeout)
        if code != 0:
            detail = err.decode("utf-8", "replace").strip().splitlines()[:1]
            raise SwarmError("api_error", "%s failed (exit %s)%s" % (label, code, ": " + detail[0] if detail else ""))
        return out


class GitHubForge(Forge):
    capabilities = ForgeCapabilities(name="github", supports_sha_pinned_auto_merge=True)

    def __init__(self, root: str, binary: str | None = None):
        super().__init__(root, binary or _resolve_binary("gh", "AHOO_SWARM_GH_BIN"))

    def repo_slug(self) -> str:
        data = _parse_one_json(self._must(["repo", "view", "--json", "nameWithOwner"], "gh repo view"), "gh repo view")
        slug = data.get("nameWithOwner") if isinstance(data, dict) else ""
        if not isinstance(slug, str) or "/" not in slug:
            raise SwarmError("api_error", "gh repo view returned no nameWithOwner")
        return slug

    def _to_pr(self, obj: dict) -> PullRequest:
        if not isinstance(obj, dict) or not isinstance(obj.get("number"), int):
            raise SwarmError("api_error", "malformed GitHub PR object")
        state = str(obj.get("state") or "").upper()
        if state not in ("OPEN", "CLOSED", "MERGED"):
            raise SwarmError("api_error", "unknown GitHub PR state: %s" % state)
        return PullRequest(
            number=obj["number"], state=state, head=str(obj.get("headRefName") or ""),
            base=str(obj.get("baseRefName") or ""), head_sha=str(obj.get("headRefOid") or ""),
            cross_repo=bool(obj.get("isCrossRepository")), auto_merge=obj.get("autoMergeRequest") is not None,
            url=str(obj.get("url") or ""), merged_at=obj.get("mergedAt") or None,
        )

    def find_open_pr(self, base_branch: str, head_branch: str) -> PullRequest | None:
        fields = "number,state,headRefName,baseRefName,headRefOid,isCrossRepository,autoMergeRequest,url,mergedAt"
        raw = self._must(["pr", "list", "--state", "open", "--base", base_branch, "--head", head_branch, "--limit", "10", "--json", fields], "gh pr list")
        rows = _parse_one_json(raw, "gh pr list")
        if not isinstance(rows, list):
            raise SwarmError("api_error", "gh pr list did not return a list")
        for row in rows:
            pr = self._to_pr(row)
            if pr.head == head_branch and not pr.cross_repo:
                return pr
        return None

    def view_pr(self, pr_number: int) -> PullRequest:
        fields = "number,state,headRefName,baseRefName,headRefOid,isCrossRepository,autoMergeRequest,url,mergedAt"
        raw = self._must(["pr", "view", str(pr_number), "--json", fields], "gh pr view")
        return self._to_pr(_parse_one_json(raw, "gh pr view"))

    def _paginated_pr_files(self, slug: str, pr_number: int, expected: int) -> tuple:
        code, out, _ = self._run(["api", "--paginate", "repos/%s/pulls/%d/files" % (slug, pr_number)])
        if code != 0:
            return (), True
        pages = _parse_json_stream(out)
        if not pages or any(not isinstance(page, list) for page in pages):
            return (), True
        objs = [item for page in pages for item in page if isinstance(item, dict)]
        names = sorted({name for item in objs for name in (item.get("filename"), item.get("previous_filename")) if isinstance(name, str) and name})
        return tuple(names), len(objs) < expected

    def list_open_prs_with_files(self, base_branch: str, exclude_branch: str | None = None, limit: int = 500) -> list:
        fields = "number,headRefName,headRefOid,isCrossRepository,changedFiles,files"
        raw = self._must(["pr", "list", "--state", "open", "--base", base_branch, "--limit", str(limit), "--json", fields], "gh pr list")
        rows = _parse_one_json(raw, "gh pr list")
        if not isinstance(rows, list):
            raise SwarmError("api_error", "gh pr list did not return a list")
        slug, found = None, []
        for row in rows:
            head = str(row.get("headRefName") or "")
            if exclude_branch and head == exclude_branch and not bool(row.get("isCrossRepository")):
                continue
            inline = [item.get("path") for item in (row.get("files") or []) if isinstance(item, dict) and item.get("path")]
            expected = int(row.get("changedFiles") or len(inline))
            if expected > len(inline):
                slug = slug or self.repo_slug()
                files, truncated = self._paginated_pr_files(slug, int(row["number"]), expected)
            else:
                files, truncated = tuple(sorted(set(inline))), False
            found.append(OpenPrFiles(int(row["number"]), head, str(row.get("headRefOid") or ""), files, truncated))
        return found

    def create_pr(self, base_branch: str, head_branch: str, title: str, body_file: str, labels: tuple = ()) -> PullRequest:
        args = ["pr", "create", "--base", base_branch, "--head", head_branch, "--title", title, "--body-file", body_file]
        for label in labels:
            args += ["--label", label]
        out = self._must(args, "gh pr create").decode("utf-8", "replace").strip()
        match = re.search(r"/pull/(\d+)", out)
        if not match:
            raise SwarmError("api_error", "cannot parse PR number from gh pr create output")
        return self.view_pr(int(match.group(1)))

    def comment_pr(self, pr_number: int, body_file: str) -> None:
        self._must(["pr", "comment", str(pr_number), "--body-file", body_file], "gh pr comment")

    def disable_auto_merge(self, pr_number: int) -> None:
        self._must(["pr", "merge", str(pr_number), "--disable-auto"], "gh pr merge --disable-auto")

    def _protection_checks(self, repo_slug: str, enc: str) -> tuple:
        code, out, err = self._run(["api", "repos/%s/branches/%s/protection/required_status_checks" % (repo_slug, enc)])
        if code == 0:
            obj = _parse_one_json(out, "branch protection")
            if isinstance(obj, dict):
                names = {c.get("context") for c in (obj.get("checks") or []) if isinstance(c, dict) and c.get("context")}
                names.update(c for c in (obj.get("contexts") or []) if isinstance(c, str) and c)
                return True, names
        return (b"Branch not protected" in err or b"404" in err), set()

    def _ruleset_checks(self, repo_slug: str, enc: str) -> tuple:
        code, out, _ = self._run(["api", "--paginate", "repos/%s/rules/branches/%s" % (repo_slug, enc)])
        if code != 0:
            return False, set()
        pages = _parse_json_stream(out)
        if not pages or any(not isinstance(page, list) for page in pages):
            return False, set()
        names = set()
        for rule in (item for page in pages for item in page if isinstance(item, dict)):
            if rule.get("type") == "required_status_checks":
                checks = (rule.get("parameters") or {}).get("required_status_checks") or []
                names.update(c.get("context") for c in checks if isinstance(c, dict) and c.get("context"))
        return True, names

    def required_status_checks(self, base_branch: str, repo_slug: str) -> RequiredChecks:
        enc = quote(base_branch, safe="")
        prot_ok, prot_names = self._protection_checks(repo_slug, enc)
        rules_ok, rule_names = self._ruleset_checks(repo_slug, enc)
        return RequiredChecks(determined=prot_ok and rules_ok, names=tuple(sorted(prot_names | rule_names)))

    def enable_auto_merge(self, pr_number: int, expected_head_sha: str) -> str:
        self._must(["pr", "merge", str(pr_number), "--auto", "--squash", "--match-head-commit", expected_head_sha], "gh pr merge --auto")
        return "auto_merge_pinned"

    def _classify_checks(self, rollup: list) -> tuple:
        failures, cancelled, pending, passed = 0, 0, 0, 0
        for item in rollup:
            if not isinstance(item, dict):
                continue
            conclusion = str(item.get("conclusion") or "").upper()
            status = str(item.get("status") or "").upper()
            state = str(item.get("state") or "").upper()
            if conclusion in REAL_FAILURE_CONCLUSIONS or state in REAL_FAILURE_STATES:
                failures += 1
            elif conclusion in CANCELLED_CONCLUSIONS:
                cancelled += 1
            elif status in PENDING_STATUSES or state in ("PENDING",):
                pending += 1
            elif conclusion in PASSED_CONCLUSIONS or state in PASSED_STATES:
                passed += 1
        return failures, cancelled, pending, passed

    def query_pr_outcome(self, pr_number: int, repo_slug: str) -> PrOutcomeInfo:
        fields = "number,state,headRefOid,mergedAt,commits,statusCheckRollup"
        data = _parse_one_json(self._must(["pr", "view", str(pr_number), "--json", fields], "gh pr view"), "gh pr view")
        if not isinstance(data, dict):
            raise SwarmError("api_error", "malformed GitHub PR outcome object")
        state = str(data.get("state") or "").upper()
        if state not in ("OPEN", "CLOSED", "MERGED"):
            raise SwarmError("api_error", "unknown GitHub PR state: %s" % state)
        commits = data.get("commits")
        commit_count = len(commits) if isinstance(commits, list) else None
        rollup = data.get("statusCheckRollup")
        if isinstance(rollup, list) and rollup:
            failures, cancelled, pending, passed = self._classify_checks(rollup)
            return PrOutcomeInfo(pr_number, state, str(data.get("headRefOid") or ""), data.get("mergedAt") or None,
                                 commit_count, failures, cancelled, pending, True, passed)
        return PrOutcomeInfo(pr_number, state, str(data.get("headRefOid") or ""), data.get("mergedAt") or None,
                             commit_count, None, None, None, False, None)


class GiteaForge(Forge):
    """Minimal Gitea adapter (`gt --no-input`): strictly NO `--auto` scheduled auto-merge and NO timeline scraping."""

    capabilities = ForgeCapabilities(name="gitea", supports_sha_pinned_auto_merge=False)

    def __init__(self, root: str, binary: str | None = None):
        super().__init__(root, binary or _resolve_binary("gt", "AHOO_SWARM_GT_BIN"))

    def _run(self, args: list, timeout: float = 60.0) -> tuple:
        return proc.capture([self.binary, "--no-input", *args], self.root, _env_for_forge(), timeout=timeout)

    def repo_slug(self) -> str:
        data = _parse_one_json(self._must(["repo", "view", "--json", "full_name"], "gt repo view"), "gt repo view")
        slug = data.get("full_name") if isinstance(data, dict) else ""
        if not isinstance(slug, str) or "/" not in slug:
            raise SwarmError("api_error", "gt repo view returned no full_name")
        return slug

    def _is_cross_repo(self, obj: dict, slug: str) -> bool:
        head_repo = obj.get("head_repo")
        repo_name = head_repo.get("full_name", "") if isinstance(head_repo, dict) else str(head_repo or "")
        return bool(repo_name) and (not slug or repo_name.lower() != slug.lower())

    def _to_pr(self, obj: dict, slug: str) -> PullRequest:
        if not isinstance(obj, dict) or not isinstance(obj.get("number"), int):
            raise SwarmError("api_error", "malformed Gitea PR object")
        state = "MERGED" if obj.get("merged") is True else str(obj.get("state") or "").upper()
        if state not in ("OPEN", "CLOSED", "MERGED"):
            raise SwarmError("api_error", "unknown Gitea PR state: %s" % state)
        return PullRequest(
            number=obj["number"], state=state, head=str(obj.get("head") or ""), base=str(obj.get("base") or ""),
            head_sha=str(obj.get("head_sha") or ""), cross_repo=self._is_cross_repo(obj, slug), auto_merge=False,
            url=str(obj.get("url") or ""), merged_at=obj.get("merged_at") or None,
        )

    def find_open_pr(self, base_branch: str, head_branch: str) -> PullRequest | None:
        raw = self._must(["pr", "list", "--state", "open", "--base", base_branch, "--limit", "500",
                          "--json", "number,state,merged,head,base,head_sha,head_repo,url,merged_at"], "gt pr list")
        rows = _parse_one_json(raw, "gt pr list")
        if rows is None:
            return None
        if not isinstance(rows, list):
            raise SwarmError("api_error", "gt pr list did not return a list or null")
        slug = self.repo_slug()
        for row in rows:
            pr = self._to_pr(row, slug)
            if pr.head == head_branch and not pr.cross_repo:
                return pr
        return None

    def view_pr(self, pr_number: int) -> PullRequest:
        raw = self._must(["pr", "view", str(pr_number), "--json", "number,state,merged,head,base,head_sha,head_repo,url,merged_at"], "gt pr view")
        return self._to_pr(_parse_one_json(raw, "gt pr view"), self.repo_slug())

    def _pr_files(self, slug: str, pr_number: int) -> tuple:
        code, out, _ = self._run(["api", "--paginate", "repos/%s/pulls/%d/files" % (slug, pr_number)])
        if code != 0:
            return (), True
        pages = _parse_json_stream(out)
        if not pages or any(page is not None and not isinstance(page, list) for page in pages):
            return (), True
        objs = [item for page in pages if isinstance(page, list) for item in page if isinstance(item, dict)]
        names = sorted({name for item in objs for name in (item.get("filename"), item.get("previous_filename")) if isinstance(name, str) and name})
        return tuple(names), False

    def list_open_prs_with_files(self, base_branch: str, exclude_branch: str | None = None, limit: int = 500) -> list:
        raw = self._must(["pr", "list", "--state", "open", "--base", base_branch, "--limit", str(limit),
                          "--json", "number,head,head_sha,head_repo"], "gt pr list")
        rows = _parse_one_json(raw, "gt pr list")
        if rows is None:
            return []
        if not isinstance(rows, list):
            raise SwarmError("api_error", "gt pr list did not return a list or null")
        slug, found = self.repo_slug(), []
        for row in rows:
            head = str(row.get("head") or "")
            if exclude_branch and head == exclude_branch and not self._is_cross_repo(row, slug):
                continue
            files, truncated = self._pr_files(slug, int(row["number"]))
            found.append(OpenPrFiles(int(row["number"]), head, str(row.get("head_sha") or ""), files, truncated))
        return found

    def create_pr(self, base_branch: str, head_branch: str, title: str, body_file: str, labels: tuple = ()) -> PullRequest:
        args = ["pr", "create", "--base", base_branch, "--head", head_branch, "--title", title, "--body-file", body_file, "--json", "number,url"]
        for label in labels:
            args += ["--label", label]
        obj = _parse_one_json(self._must(args, "gt pr create"), "gt pr create")
        if not isinstance(obj, dict) or not isinstance(obj.get("number"), int):
            raise SwarmError("api_error", "gt pr create returned no PR number")
        return self.view_pr(obj["number"])

    def comment_pr(self, pr_number: int, body_file: str) -> None:
        self._must(["pr", "comment", str(pr_number), "--body-file", body_file], "gt pr comment")

    def disable_auto_merge(self, pr_number: int) -> None:
        return None  # minimal Gitea never schedules auto-merge

    def _gitea_rule_checks(self, rule: dict) -> RequiredChecks:
        checks = rule.get("status_checks") if rule.get("status_check_required") else []
        if checks is None:
            return RequiredChecks(True, ())
        if not isinstance(checks, list) or not all(isinstance(x, str) for x in checks):
            return RequiredChecks(False, ())
        return RequiredChecks(True, tuple(sorted({x for x in checks if x})))

    def required_status_checks(self, base_branch: str, repo_slug: str) -> RequiredChecks:
        code, out, _ = self._run(["branch", "protection", "list", "--json", "rule,status_check_required,status_checks"])
        if code != 0:
            return RequiredChecks(False, ())
        rules = _parse_one_json(out, "gt branch protection list")
        if rules is not None and not isinstance(rules, list):
            return RequiredChecks(False, ())
        for rule in rules or ():
            matched = _match_gitea_glob(str((rule or {}).get("rule") or ""), base_branch)
            if matched is None:
                return RequiredChecks(False, ())
            if matched:
                return self._gitea_rule_checks(rule)
        return RequiredChecks(True, ())

    def enable_auto_merge(self, pr_number: int, expected_head_sha: str) -> str:
        raise SwarmError("usage", "gitea does not support SHA-pinned auto-merge; leave PR open for manual or post-CI merge")

    def merge_pr_now(self, pr_number: int, expected_head_sha: str) -> str:
        """Immediate post-CI head-matched squash merge ONLY (never `--auto`)."""
        pr = self.view_pr(pr_number)
        if pr.state != "OPEN" or pr.head_sha != expected_head_sha:
            raise DeliveryError("pr_state_invalid", "Gitea PR #%d is not OPEN at %s" % (pr_number, expected_head_sha))
        self._must(["pr", "merge", str(pr_number), "--squash", "--match-head-commit", expected_head_sha, "--yes"], "gt pr merge")
        return "merged_immediate"

    def _commit_statuses(self, repo_slug: str, head_sha: str) -> tuple:
        if not head_sha:
            return None, None, None, None, False
        code, out, _ = self._run(["api", "repos/%s/commits/%s/status" % (repo_slug, head_sha)])
        if code != 0:
            return None, None, None, None, False
        data = _parse_one_json(out, "gt commit status")
        statuses = data.get("statuses") if isinstance(data, dict) else None
        if not isinstance(statuses, list) or not statuses:
            return None, None, None, None, False
        failures = sum(1 for s in statuses if isinstance(s, dict) and str(s.get("status") or "").lower() in ("failure", "error"))
        pending = sum(1 for s in statuses if isinstance(s, dict) and str(s.get("status") or "").lower() == "pending")
        passed = sum(1 for s in statuses if isinstance(s, dict) and str(s.get("status") or "").lower() == "success")
        return failures, 0, pending, passed, True

    def _paginated_commits(self, repo_slug: str, pr_number: int) -> int | None:
        code, out, _ = self._run(["api", "--paginate", "repos/%s/pulls/%d/commits" % (repo_slug, pr_number)])
        if code != 0:
            return None
        pages = _parse_json_stream(out)
        if not pages or any(page is not None and not isinstance(page, list) for page in pages):
            return None
        return sum(len(page) for page in pages if isinstance(page, list))

    def query_pr_outcome(self, pr_number: int, repo_slug: str) -> PrOutcomeInfo:
        pr = self.view_pr(pr_number)
        commit_count = self._paginated_commits(repo_slug, pr_number)
        failures, cancelled, pending, passed, known = self._commit_statuses(repo_slug, pr.head_sha)
        return PrOutcomeInfo(pr_number, pr.state, pr.head_sha, pr.merged_at, commit_count, failures, cancelled, pending, known, passed)


def open_forge(root: str, push_url: str | None = None, name: str | None = None, host_aliases: dict | None = None) -> Forge:
    kind = name or detect_forge_name(root, push_url, host_aliases=host_aliases)
    return GitHubForge(root) if kind == "github" else GiteaForge(root)
