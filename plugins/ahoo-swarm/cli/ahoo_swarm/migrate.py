from __future__ import annotations
# Safe migrator from legacy `ahoo-claude-swarm` to `ahoo-swarm`: read-only preview by default; `--apply` requires
# user confirmation (hook ticket or TTY), creates timestamped backups, restores chained hooks preserving mode,
# refuses to overwrite user-modified hooks, protects `.git/collab/` with open findings, and never touches denylist/allowlist.

import os
import re
import secrets
import shutil
import stat
import time

from ahoo_swarm import base, gitio, outcome, receipts, waive
from ahoo_swarm.base import account_home, config_dir, parse_json
from ahoo_swarm.forge import DeliveryError

HOOK_MARKER = "# ahoo-claude-swarm pre-push gate v1"
CHAINED_NAME = "pre-push.ahoo-chained"
HOOK_DELEGATE = (
    'h=$(git rev-parse --git-common-dir)/hooks/pre-push; [ ! -x "$h" ] || [ "$h" -ef "$0" ] || "$h" "$@" || exit $?'
)
UNINSTALL_CMD = "agy plugin uninstall ahoo-claude-swarm"

# Canonical body of the legacy pre-push hook (with the single `gate=...` line normalized).
EXPECTED_PREFIX = (
    "#!/bin/sh",
    HOOK_MARKER,
    "# Written by `circuit-breaker.py install-hooks`, which replaces it. A hook of your own goes into pre-push.ahoo-chained",
    "# beside this file: it runs first, and stops the push when it fails.",
)
EXPECTED_SUFFIX = (
    "export GIT_NO_REPLACE_OBJECTS=1",
    "",
    "# All readers get what git says about the push, which can be read only once.",
    "input=$(cat)",
    "feed() {",
    '  if [ -n "$input" ]; then',
    "    printf '%s\\n' \"$input\"",
    "  else",
    "    printf ''",
    "  fi",
    "}",
    "",
    "can_judge=",
    'if command -v python3 >/dev/null 2>&1 && [ -f "$gate" ]; then',
    "  can_judge=1",
    "fi",
    "",
    'chained=$(dirname -- "$0")/pre-push.ahoo-chained',
    "start_ts=",
    'if [ -x "$chained" ] && [ ! -d "$chained" ]; then',
    "  # The other hook may take longer than a token lasts. So the token is looked at before, and used up behind it, as of",
    "  # the time when that began.",
    '  if [ -n "$can_judge" ]; then',
    '    start_ts=$(date +%s 2>/dev/null || echo "")',
    '    feed | python3 -B -I -S "$gate" pre-push --check-only --remote "$1" --url "$2" || exit $?',
    "  fi",
    '  feed | "$chained" "$1" "$2" || exit $?',
    "fi",
    "",
    'if [ -n "$can_judge" ]; then',
    "  case $start_ts in",
    '    \'\' | *[!0-9]*) feed | python3 -B -I -S "$gate" pre-push --remote "$1" --url "$2" ;;',
    '    *) feed | python3 -B -I -S "$gate" pre-push --started-at "$start_ts" --remote "$1" --url "$2" ;;',
    "  esac",
    "  exit $?",
    "fi",
    "",
    "# Nobody can judge this push. That matters only where a swarm works.",
    "gitdir=$(git rev-parse --git-common-dir 2>/dev/null) || gitdir=",
    '[ -n "$gitdir" ] || gitdir=${GIT_DIR:-.git}',
    'if [ -f "$gitdir/collab-gitdir" ]; then',
    '  gitdir=$(cat "$gitdir/collab-gitdir")',
    "fi",
    'if [ ! -d "$gitdir" ]; then',
    '  echo "PUSH_GATE ref=- reason=gate_unavailable" >&2',
    '  echo "Next: python3 or $gate is missing, and the git directory was not found. Tell the user." >&2',
    "  exit 1",
    "fi",
    'if [ -e "$gitdir/collab" ] && { [ ! -r "$gitdir/collab" ] || [ ! -x "$gitdir/collab" ]; }; then',
    '  echo "PUSH_GATE ref=- reason=collab_unreadable" >&2',
    '  echo "Next: $gitdir/collab is not readable/searchable; fix permissions and push with ship.sh." >&2',
    "  exit 1",
    "fi",
    'for entry in "$gitdir"/collab/*; do',
    '  [ -e "$entry" ] || [ -L "$entry" ] || continue',
    '  echo "PUSH_GATE ref=- reason=gate_unavailable" >&2',
    '  echo "Next: python3 or $gate is missing, so nobody can check the push token. Run install-hooks of the" >&2',
    '  echo "circuit-breaker.py that is installed now, and push with ship.sh." >&2',
    "  exit 1",
    "done",
    "exit 0",
)


def _classify_hook(path: str) -> str:
    if not os.path.lexists(path):
        return "absent"
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return "symlink"
    with open(path, "rb") as handle:
        text = handle.read(1 << 20).decode("utf-8", "replace")
    lines = [line.rstrip("\r") for line in text.splitlines()]
    if len(lines) < 2 or lines[1] != HOOK_MARKER:
        return "foreign"
    if len(lines) == len(EXPECTED_PREFIX) + 1 + len(EXPECTED_SUFFIX):
        if tuple(lines[:4]) == EXPECTED_PREFIX and lines[4].startswith("gate=") and tuple(lines[5:]) == EXPECTED_SUFFIX:
            return "legacy_unmodified"
    return "legacy_modified"


def _find_shared_delegates(repo: gitio.Repo) -> list:
    candidates = []
    hooks_path = gitio.line(repo.root, "config", "--get", "core.hooksPath", user_config=True)
    if hooks_path:
        resolved = hooks_path if os.path.isabs(hooks_path) else os.path.join(repo.root, hooks_path)
        candidates.append(os.path.join(resolved, "pre-push"))
    husky = os.path.join(repo.root, ".husky", "pre-push")
    if husky not in candidates:
        candidates.append(husky)
    found = []
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                content = handle.read(1 << 20)
        except OSError:
            continue
        if HOOK_DELEGATE.partition(";")[0] in content or HOOK_MARKER in content:
            found.append(path)
    return found


def _default_base_tip(repo: gitio.Repo) -> str:
    for ref in (gitio.line(repo.root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"),
                "refs/remotes/origin/main", "refs/remotes/origin/master", "refs/heads/main", "refs/heads/master"):
        if ref:
            tip = gitio.line(repo.root, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
            if tip:
                return tip
    return ""


def _is_branch_merged(repo: gitio.Repo, branch: str, base_tip: str) -> bool:
    if not branch or not base_tip:
        return False
    branch_tip = gitio.line(repo.root, "rev-parse", "--verify", "--quiet", "refs/heads/" + branch + "^{commit}")
    if not branch_tip:
        return False
    return gitio.attempt(repo.root, "merge-base", "--is-ancestor", branch_tip, base_tip)[0] == 0


def _branch_from_scope(data: dict) -> str | None:
    if isinstance(data.get("branch"), str) and data["branch"]:
        return data["branch"]
    candidates = [data.get("scope_key")] + (data.get("aliases") if isinstance(data.get("aliases"), list) else [])
    for item in candidates:
        if isinstance(item, str) and item.startswith("branch:") and len(item) > len("branch:"):
            return item[len("branch:"):]
    return None


def _ledger_open_count(data: dict) -> int:
    ledger = data.get("findings_ledger")
    if ledger is not None and not isinstance(ledger, (dict, list)):
        return 1
    entries = list(ledger.values()) if isinstance(ledger, dict) else (ledger or [])
    if not entries:
        return int(data.get("open_blocking") or 0)
    return sum(1 for item in entries if isinstance(item, dict) and str(item.get("status") or "open").lower() == "open")


def _breaker_status(path: str, name: str) -> dict | None:
    try:
        with open(path, "rb") as handle:
            data = parse_json(handle.read())
    except (OSError, ValueError):
        return {"file": name, "branch": None, "open_findings": 1, "unreadable": True}
    if not isinstance(data, dict):
        return {"file": name, "branch": None, "open_findings": 1, "unreadable": True}
    open_count = _ledger_open_count(data)
    tripped = bool(data.get("breaker") is not None or data.get("tripped") or data.get("blocking") or data.get("state") == "open")
    if open_count <= 0 and not tripped:
        return None
    branch = None if name == "_repo.json" else _branch_from_scope(data)
    return {"file": name, "branch": branch, "open_findings": max(open_count, 1), "unreadable": False}


def _open_breaker_findings(repo: gitio.Repo, collab_dir: str) -> list:
    breakers_dir = os.path.join(collab_dir, "breakers")
    if not os.path.isdir(breakers_dir):
        return []
    base_tip, found = _default_base_tip(repo), []
    for name in sorted(n for n in os.listdir(breakers_dir) if n.endswith(".json")):
        entry = _breaker_status(os.path.join(breakers_dir, name), name)
        if entry and not (entry["branch"] and _is_branch_merged(repo, entry["branch"], base_tip)):
            found.append(entry)
    return found


def _preserved_user_configs() -> list:
    roots = [config_dir()]
    if not os.environ.get("AHOO_SWARM_CONFIG_DIR"):
        roots.append(os.path.join(account_home(), ".gemini", "config"))
    found = []
    for folder in dict.fromkeys(roots):
        for name in ("private-denylist.txt", "leak-allowlist.txt"):
            path = os.path.join(folder, name)
            if os.path.isfile(path):
                found.append(path)
    return found


def _inspect_chained(path: str) -> tuple:
    if not os.path.lexists(path):
        return "absent", None
    info = os.lstat(path)
    if stat.S_ISLNK(info.st_mode):
        return "symlink", None
    if stat.S_ISREG(info.st_mode):
        return "file", oct(stat.S_IMODE(info.st_mode))
    return "other", None


def inspect_repo(repo: gitio.Repo) -> dict:
    """Read-only inspection of legacy `ahoo-claude-swarm` artifacts in this repository."""
    hooks_dir = os.path.join(repo.common_dir, "hooks")
    hook_path = os.path.join(hooks_dir, "pre-push")
    chained_path = os.path.join(hooks_dir, CHAINED_NAME)
    collab_dir = os.path.join(repo.common_dir, "collab")
    hook_status = _classify_hook(hook_path)
    chained_kind, chained_mode = _inspect_chained(chained_path)
    delegates = _find_shared_delegates(repo)
    collab_present = os.path.isdir(collab_dir)
    open_findings = _open_breaker_findings(repo, collab_dir) if collab_present else []
    preserved = _preserved_user_configs()
    warnings = []
    if hook_status in ("legacy_modified", "foreign", "symlink"):
        warnings.append("pre-push hook is %s; migrate --apply will refuse to overwrite it" % hook_status)
    if chained_kind == "other":
        warnings.append("%s is neither a regular file nor a symlink; migrate --apply will refuse" % chained_path)
    if delegates:
        warnings.append("shared/Husky pre-push delegate found (%s); remove the legacy delegate line manually" % ", ".join(delegates))
    if open_findings:
        names = ", ".join("%s (%d open)" % (item["branch"] or item["file"], item["open_findings"]) for item in open_findings)
        warnings.append("unmerged legacy collab/breakers have open findings: %s" % names)
    return {
        "hook_path": hook_path, "hook_status": hook_status,
        "chained_path": chained_path if chained_kind != "absent" else None,
        "chained_kind": chained_kind, "chained_mode": chained_mode,
        "shared_delegates": delegates, "collab_dir": collab_dir if collab_present else None,
        "open_findings": open_findings, "preserved_configs": preserved,
        "warnings": warnings, "uninstall_reminder": UNINSTALL_CMD,
    }


def _copy_to_backup(backup_dir: str, src: str, name: str) -> None:
    dst = os.path.join(backup_dir, name)
    if os.path.islink(src):
        os.symlink(os.readlink(src), dst)
    elif os.path.isdir(src):
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst)


def _validate_apply(info: dict, remove_collab: bool, force_remove_collab: bool) -> list:
    hook_status = info["hook_status"]
    if hook_status in ("legacy_modified", "symlink"):
        raise DeliveryError("hook_modified", "pre-push hook at %s is %s; refusing to overwrite user changes" % (info["hook_path"], hook_status))
    if hook_status == "foreign" and info["chained_path"]:
        raise DeliveryError("hook_modified", "pre-push hook at %s is not the legacy gate; refusing to overwrite with chained hook" % info["hook_path"])
    if info["chained_kind"] == "other":
        raise DeliveryError("hook_modified", "chained hook %s is not a file or symlink" % info["chained_path"])
    if remove_collab and info["open_findings"] and not force_remove_collab:
        raise DeliveryError("open_legacy_findings", "refusing to delete .git/collab with open findings on unmerged branches; pass --force-remove-collab to override")
    actions = []
    if hook_status == "legacy_unmodified":
        actions.append("restore %s -> %s" % (CHAINED_NAME, info["hook_path"]) if info["chained_path"] else "remove legacy %s" % info["hook_path"])
    if remove_collab and info["collab_dir"]:
        actions.append("backup and remove %s" % info["collab_dir"])
    return actions


def _apply_hook_change(info: dict, backup_dir: str) -> str:
    _copy_to_backup(backup_dir, info["hook_path"], "pre-push")
    if info["chained_kind"] == "symlink":
        _copy_to_backup(backup_dir, info["chained_path"], CHAINED_NAME)
        os.replace(info["chained_path"], info["hook_path"])
        return "restored symlink pre-push from %s" % CHAINED_NAME
    if info["chained_kind"] == "file":
        mode = stat.S_IMODE(os.lstat(info["chained_path"]).st_mode)
        _copy_to_backup(backup_dir, info["chained_path"], CHAINED_NAME)
        os.replace(info["chained_path"], info["hook_path"])
        os.chmod(info["hook_path"], mode)
        return "restored pre-push from %s (mode %s)" % (CHAINED_NAME, oct(mode))
    os.unlink(info["hook_path"])
    return "removed legacy pre-push hook"


def apply_migration(repo: gitio.Repo, store: receipts.Store, argv: list, *,
                    remove_collab: bool = False, force_remove_collab: bool = False) -> dict:
    """Safely remove legacy hooks (restoring chained hook), back up artifacts, and preserve user configs."""
    info = inspect_repo(repo)
    actions = _validate_apply(info, remove_collab, force_remove_collab)
    summary = (
        "ahoo-swarm migrate --apply\n  repository: %s\n  actions:    %s\n  preserved:  %s"
        % (store.repo_id, "; ".join(actions) if actions else "nothing to change",
           ", ".join(info["preserved_configs"]) if info["preserved_configs"] else "none")
    )
    confirmation = waive.confirm(argv, summary, repo.root)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(4)
    backup_dir = outcome.ensure_store_dirs(store, "migration-backups", stamp)
    applied = []
    if info["hook_status"] == "legacy_unmodified":
        applied.append(_apply_hook_change(info, backup_dir))
    if remove_collab and info["collab_dir"]:
        _copy_to_backup(backup_dir, info["collab_dir"], "collab")
        shutil.rmtree(info["collab_dir"])
        applied.append("removed .git/collab (backed up)")
    return dict(info, applied=applied, backup_dir=backup_dir, confirmation=confirmation)


def render(info: dict, applied: bool = False) -> str:
    rows = [
        "migrate:    %s" % ("applied" if applied else "preview (read-only; pass --apply to modify)"),
        "pre-push:   %s (%s)" % (info["hook_status"], info["hook_path"]),
        "chained:    %s" % (("%s (mode %s)" % (info["chained_path"], info["chained_mode"])) if info["chained_path"] else "none"),
        "collab:     %s" % (info["collab_dir"] or "absent"),
        "preserved:  %s" % (", ".join(info["preserved_configs"]) if info["preserved_configs"] else "none found"),
    ]
    if applied:
        rows.append("backup:     %s" % info.get("backup_dir", ""))
        rows += ["applied:    " + item for item in info.get("applied", [])]
    rows += ["delegate:   " + path for path in info["shared_delegates"]]
    rows += ["warning:    " + warn for warn in info["warnings"]]
    rows.append("next:       after verifying ahoo-swarm, run: %s" % info["uninstall_reminder"])
    return "\n".join(rows)
