#!/usr/bin/env python3
"""Auto-trigger circuit breaker and T3/T4 complexity routing guard for claude-run.sh.

`preflight` decides before a paid run whether the role may start, `record` feeds the outcome back into
the state machine, and the other subcommands inspect or resolve what is stored.

State lives in `$GITDIR/collab/` (shared by all linked worktrees, impossible to commit):
  breakers/_repo.json            breaker of the whole repository (CLI integrity; cleared by doctor.sh)
  breakers/<slug>-<hash>.json    one file per scope (branch, else slice, else session)
  telemetry/breaker_events.jsonl every transition

Writers take breakers/.lock; every JSON file is replaced atomically, so readers take no lock.

Exit codes:
  0  - allowed / recorded / clear
  64 - invalid usage or ambiguous scope
  75 - HOLD (`gate` only)
  76 - refused or tripped: do what `required_action` says
  1  - internal error (state not readable, not lockable or not writable; nothing to override)

Standard library only (Python 3.9+), and runs under `python3 -B -I -S`. The functions under
"Helpers for hooks" are the interface for breaker-hook.py, which loads this file by its path.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # before any sibling module is loaded: never leave __pycache__ in the plugin

import json
import os
import re
import time

SCHEMA = 1
EX_ERROR = 1
EX_USAGE = 64
EX_HOLD = 75
EX_REFUSED = 76

ROLES = ("architect", "review", "rereview", "implement", "audit")
REVIEW_ROLES = ("review", "rereview")
INTEGRITY_STATUSES = ("wrong_model", "tree_modified")

# What a stored blocking breaker refuses, by its required_action. Any other action
# (`doctor`, or none for state_corrupt) refuses every role.
REFUSED_ROLES = {
    "implement": ("review", "rereview"),
    "architect": ("implement", "review", "rereview"),
}
ACTION_RANK = {"implement": 1, "architect": 2, "doctor": 3}
LEVEL_RANK = {"directive": 1, "block": 2}

MAX_SESSION_ALIASES = 20
MAX_STALLS = 2
MAX_ROUNDS = 3
RED_DIRECTIVE = 2
RED_BLOCK = 4
CLI_LOCK_TIMEOUT = 5.0

SCRIPT_PATH = os.path.abspath(__file__)
SCRIPT_DIR = os.path.dirname(SCRIPT_PATH)
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT_DIR)))


class UsageError(Exception):
    """Wrong call; exit 64."""


class StateUnavailable(Exception):
    """The breaker state could not be locked or written; exit 1."""


# --------------------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------------------


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _warn(text: str) -> None:
    sys.stderr.write(text.rstrip("\n") + "\n")


def _clone(value):
    return json.loads(json.dumps(value))


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
            return f.read()
    except OSError:
        return ""


def _is_synthetic() -> bool:
    return os.environ.get("AHOO_SWARM_NO_TELEMETRY", "0") == "1"


def norm_branch(name) -> str:
    """Short branch name: without refs/heads/, refs/remotes/origin/ or origin/."""
    b = name.strip() if isinstance(name, str) else ""
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if b.startswith(prefix):
            return b[len(prefix) :]
    return b


def tier_rank(tier) -> int:
    """The digit after `T` (any case); 0 for a missing or unknown tier."""
    m = re.match(r"\s*[Tt](\d)", tier) if isinstance(tier, str) else None
    return int(m.group(1)) if m else 0


def _git(cwd: str, *args: str) -> bytes | None:
    """Output of a read-only git command, or None when it failed."""
    import subprocess

    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", "-C", cwd or ".", "-c", "core.quotePath=false", *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=60,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _git_line(cwd: str, *args: str) -> str:
    out = _git(cwd, *args)
    return out.decode("utf-8", "surrogateescape").strip() if out else ""


def atomic_write_json(path: str, obj, mode: int = 0o666) -> None:
    """Replace `path` by way of a synced temporary file in the same directory.

    Any other `mode` than the default holds exactly, whatever the umask is, and before the first byte is written.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, ".tmp-%d-%d-%s" % (os.getpid(), time.time_ns(), os.path.basename(path)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            if mode != 0o666:
                os.fchmod(f.fileno(), mode)
            f.write(json.dumps(obj, indent=2) + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --------------------------------------------------------------------------------------------------
# Git context without a git process (hooks run this on every tool call)
# --------------------------------------------------------------------------------------------------


def resolve_git_context(start_path: str) -> dict | None:
    """Find the worktree that holds `start_path` (which need not exist).

    Returns {worktree_root, git_dir, git_common_dir, branch}, or None outside of a repository.
    `git_dir` belongs to this worktree alone; `git_common_dir` is the $GITDIR that holds `collab/`.
    `branch` is "" on a detached HEAD, unless review-tree.sh has left a `collab-branch` there.
    """
    cur = os.path.realpath(start_path or ".")
    while True:
        dot = os.path.join(cur, ".git")
        git_dir = ""
        if os.path.isdir(dot):
            if os.path.lexists(os.path.join(dot, "HEAD")):
                git_dir = os.path.realpath(dot)
        elif os.path.isfile(dot):
            text = _read_text(dot).strip()
            if text.startswith("gitdir:"):
                git_dir = os.path.realpath(os.path.join(cur, text[len("gitdir:") :].strip()))
        if git_dir:
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent
    return context_of_git_dir(git_dir, cur)


def context_of_git_dir(git_dir: str, worktree_root: str) -> dict:
    """The context of a git directory that is known already, as `git --git-dir` names it."""
    git_dir = os.path.realpath(git_dir)
    branch = ""
    head = _read_text(os.path.join(git_dir, "HEAD")).strip()
    if head.startswith("ref:"):
        ref = head[len("ref:") :].strip()
        # With the reftable format the file HEAD is a stub, and only git knows the branch.
        branch = _git_line(worktree_root, "branch", "--show-current") if ref == "refs/heads/.invalid" else norm_branch(ref)
    if not branch:
        branch = norm_branch(_read_text(os.path.join(git_dir, "collab-branch")))
    return {
        "worktree_root": worktree_root,
        "git_dir": git_dir,
        "git_common_dir": _common_dir(git_dir),
        "branch": branch,
    }


def _common_dir(git_dir: str) -> str:
    rel = _read_text(os.path.join(git_dir, "commondir")).strip()
    return os.path.realpath(os.path.join(git_dir, rel)) if rel else os.path.realpath(git_dir)


def _list_names(directory: str, suffix: str = "") -> list[str]:
    try:
        return sorted(n for n in os.listdir(directory) if not n.startswith(".") and n.endswith(suffix))
    except OSError:
        return []


def has_swarm_state(git_common_dir: str) -> bool:
    """Whether this repository takes part in the collaboration at all (cheap first question of a hook)."""
    return bool(_list_names(os.path.join(git_common_dir, "collab")))


def has_slices_or_claims(git_common_dir: str) -> bool:
    """Whether a slice contract or a hotspot claim exists."""
    collab = os.path.join(git_common_dir, "collab")
    return bool(_list_names(os.path.join(collab, "slices"), ".json") or _list_names(os.path.join(collab, "claims")))


# --------------------------------------------------------------------------------------------------
# Production or test: the seven-step path classifier
# --------------------------------------------------------------------------------------------------

NON_SOURCE_EXTENSIONS = frozenset(
    # Documents, then data and configuration, lock files, and images, fonts and other assets.
    "md mdx markdown rst adoc asciidoc txt pdf log "
    "json jsonc json5 jsonl ndjson yaml yml toml xml ini cfg conf properties plist csv tsv "
    "lock lockfile sum mod "
    "png jpg jpeg gif svg webp ico bmp tiff avif woff woff2 ttf otf eot mp3 mp4 webm wav".split()
)
NON_SOURCE_NAMES = frozenset(
    "license licence notice readme changelog authors contributing copying codeowners .git .env .ds_store "
    ".gitattributes .gitmodules .gitkeep .editorconfig .mailmap .tool-versions .python-version .node-version "
    "gradlew gradlew.bat mvnw mvnw.cmd gemfile gemfile.lock".split()
)
# LICENSE-APACHE, LICENSE.MIT, license-mit and .env.local. But license.ts and license-check.py are code.
NON_SOURCE_NAME_RE = re.compile(r"\A(?:LICEN[CS]E[-.][\w.-]+|licen[cs]e-[\w-]+|\.env\.[\w.-]+)\Z")
BUILD_CONFIG_RE = re.compile(
    r"(?:\.gradle\.kts|\.gradle|\.sbt|\.cmake|\.mk|\.dockerfile"
    r"|\A\.[\w.-]+rc(?:\.[cm]?[jt]s)?|\A\.[\w.-]*ignore"
    r"|\A(?:gnu)?makefile|\Adockerfile(?:\.[\w-]+)?|\Ajenkinsfile)\Z"
)
# `*.config.ts` configures a tool at the root of the repository, or below it when it is named after one.
JS_CONFIG_RE = re.compile(r"\.config\.[cm]?[jt]s\Z")
JS_TOOLS = frozenset(
    "astro babel commitlint craco cypress docusaurus drizzle esbuild eslint gatsby jest karma knip lint-staged metro "
    "next nuxt playwright postcss prettier quasar release remix rolldown rollup rsbuild rspack storybook stylelint "
    "svelte tailwind tsdown tsup turbo typedoc uno unocss vite vitest vue wdio webpack".split()
)
JVM_LAYOUT_RE = re.compile(r"(?:^|/)src/([^/]+)/(?:java|kotlin|scala|groovy|resources)/")
TEST_DIRS = frozenset(
    "test tests __tests__ __mocks__ e2e spec specs fixtures testdata test_data testing".split()
)
TEST_DIR_SUFFIXES = (".tests", ".test", "-test", "-tests", "_test", "_tests")
TEST_NAME_GLOBS = (
    "*.test.* *.spec.* *.tests.* *_test.go *_test.py *_test.rs *_test.rb *_spec.rb test_*.py conftest.py "
    "*Test.kt *Tests.kt *Spec.kt *Test.java *Tests.java *Spec.java *Test.scala *Spec.scala "
    "*Test.groovy *Spec.groovy *Tests.cs *Test.cs *Test.swift *Tests.swift *Test.php *Test.cpp *Test.cc"
).split()
_TEST_NAME_RE = re.compile(
    "|".join("\\A" + ".*".join(re.escape(part) for part in glob.split("*")) + "\\Z" for glob in TEST_NAME_GLOBS)
    + r"|[a-z0-9]IT\.(?:java|kt)\Z",  # UserServiceIT.java, but neither AUDIT.java nor SPLIT.java
    re.DOTALL,
)

_slice_check_module = None


def _slice_check():
    """slice-check.py, loaded only when test_paths have to be compiled; None when that fails."""
    global _slice_check_module
    if _slice_check_module is None:
        import importlib.util

        try:
            spec = importlib.util.spec_from_file_location("_slice_check", os.path.join(SCRIPT_DIR, "slice-check.py"))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        except Exception as exc:  # the caller then treats every path as if test_paths were absent
            _warn("WARNING: slice-check.py cannot be loaded, test_paths are ignored: %s" % exc)
            return None
        _slice_check_module = module
    return _slice_check_module


def _matches_test_paths(rel: str, test_paths) -> bool:
    patterns = [p for p in (test_paths or []) if isinstance(p, str)]
    module = _slice_check() if patterns else None
    if module is None:
        return False
    for raw in patterns:
        try:
            compiled = module.CompiledPattern(raw, is_forbidden=False)
        except ValueError:
            continue
        # `**`, `*`, `**/*.kt` or `.` would declare the whole repository a test.
        if any(seg and not any(ch in seg for ch in "*?[") for seg in compiled.pat.split("/")) and compiled.matches(rel):
            return True
    return False


def _relative_to(path: str, root: str | None) -> str | None:
    """`path` below `root` ("" for the root itself), or None when it is elsewhere."""
    if not root:
        return None
    for p, r in ((path, os.path.normpath(root)), (os.path.realpath(path), os.path.realpath(root))):
        if p == r:
            return ""
        if p.startswith(r.rstrip("/") + "/"):
            return p[len(r.rstrip("/")) + 1 :]
    return None


def classify_path(
    path: str,
    worktree_root: str | None = None,
    gitdir: str | None = None,
    artifact_dir: str | None = None,
    test_paths: list[str] | None = None,
) -> tuple[bool, str]:
    """(is production source, which step decided). A relative path is relative to `worktree_root`.

    Pass `worktree_root` with an absolute path: without it, directories above the repository count too.
    """
    # 1. Runtime state, artifacts and everything outside of the guarded worktree.
    absolute = os.path.isabs(path)
    full = os.path.normpath(path if absolute else os.path.join(worktree_root or "", path))
    if absolute or worktree_root:
        # A worktree may lie below the git directory (.git/collab/wt/x). What is in it is no runtime state.
        if _relative_to(full, gitdir) is not None and (
            not worktree_root
            or _relative_to(os.path.normpath(worktree_root), gitdir) is None
            or _relative_to(full, worktree_root) is None
        ):
            return False, "gitdir"
        # An artifact directory that contains the worktree would exempt all of it.
        if _relative_to(full, artifact_dir) is not None and (
            not worktree_root or _relative_to(os.path.normpath(worktree_root), artifact_dir) is None
        ):
            return False, "artifact_dir"
    if worktree_root:
        inside = _relative_to(full, worktree_root)
        if inside is None:
            return False, "outside_worktree"
        rel = inside
    else:
        rel = full.lstrip("/")
        if rel == ".." or rel.startswith("../"):
            return False, "outside_worktree"
    base = os.path.basename(rel)
    lower = base.lower()

    # 2. Documents, data, configuration, and build scripts.
    ext = lower.rpartition(".")[2] if "." in lower.lstrip(".") else ""
    if ext in NON_SOURCE_EXTENSIONS or lower in NON_SOURCE_NAMES or NON_SOURCE_NAME_RE.search(base):
        return False, "non_source"
    if BUILD_CONFIG_RE.search(lower):
        return False, "build_config"
    if JS_CONFIG_RE.search(lower) and ("/" not in rel or lower.split(".")[0] in JS_TOOLS):
        return False, "build_config"

    # 3. What the slice declares to be tests.
    if _matches_test_paths(rel, test_paths):
        return False, "test_paths"

    # 4. JVM source sets. Final: src/main/kotlin/app/spec/Spec.kt is production, whatever steps 5 and 6 say.
    m = JVM_LAYOUT_RE.search(rel)
    if m:
        source_set = m.group(1).lower()
        if source_set.startswith("test") or source_set.endswith("test") or source_set == "it":
            return False, "jvm_test_source_set"
        return True, "jvm_source_set"

    # 5. Test directories.
    for seg in rel.lower().split("/")[:-1]:
        if seg in TEST_DIRS or seg.endswith(TEST_DIR_SUFFIXES):
            return False, "test_directory"

    # 6. Test file names.
    if _TEST_NAME_RE.search(base):
        return False, "test_name"

    # 7. Anything else.
    return True, "production"


def is_production_source(
    path: str,
    worktree_root: str | None = None,
    gitdir: str | None = None,
    artifact_dir: str | None = None,
    test_paths: list[str] | None = None,
) -> bool:
    """Whether a change of `path` is what T3/T4 slices leave to an `implement` run."""
    return classify_path(path, worktree_root, gitdir, artifact_dir, test_paths)[0]


# --------------------------------------------------------------------------------------------------
# State files
# --------------------------------------------------------------------------------------------------


def _collab(gitdir: str, *parts: str) -> str:
    return os.path.join(gitdir, "collab", *parts)


def _breakers_dir(gitdir: str) -> str:
    return _collab(gitdir, "breakers")


def _repo_path(gitdir: str) -> str:
    return os.path.join(_breakers_dir(gitdir), "_repo.json")


def _scope_file_name(scope_key: str) -> str:
    import hashlib

    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", scope_key).strip("-.")[:60]
    return "%s-%s.json" % (slug, hashlib.sha256(scope_key.encode("utf-8", "surrogateescape")).hexdigest()[:12])


def scope_path(gitdir: str, scope_key: str) -> str:
    return os.path.join(_breakers_dir(gitdir), _scope_file_name(scope_key))


def _fresh_implement() -> dict:
    return {"pending": None, "fix_ok": False, "stalls": 0}


def _fresh_fixes() -> dict:
    """Fix runs in a row whose review was blocked again. A gate that passes says nothing against these."""
    return {"unreviewed": False, "blocked": 0}


def _fresh_tests() -> dict:
    return {"last": None, "reds": 0, "head": None, "fp": None}


def _new_scope_state(scope_key: str) -> dict:
    return {
        "schema": SCHEMA,
        "scope_key": scope_key,
        "aliases": [scope_key],
        "seq": 0,
        "cycle_id": 1,
        "reset_seq": 0,  # how many of the cycles an implement or architect run has begun, and no review
        "implement": _fresh_implement(),
        "fixes": _fresh_fixes(),
        "rounds": [],
        "tests": _fresh_tests(),
        "slices": {},
        "current_slice": None,
        "breaker": None,
        "updated_at": None,
    }


def _new_repo_state() -> dict:
    return {"schema": SCHEMA, "scope_key": "repo", "seq": 0, "breaker": None, "updated_at": None}


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _need(ok: bool, what: str) -> None:
    if not ok:
        raise ValueError("malformed field: " + what)


def _checked_state(data, template: dict) -> dict:
    """Fill in what is missing, and raise ValueError on what this version cannot evaluate."""
    if not isinstance(data, dict):
        raise ValueError("root is not an object")
    if not _is_int(data.get("schema")) or data["schema"] != SCHEMA:
        raise ValueError("unsupported schema %r" % (data.get("schema"),))
    st = dict(template)
    st.update(data)
    _need(isinstance(st["scope_key"], str) and _is_int(st["seq"]), "scope_key or seq")
    br = st["breaker"]
    if br is not None:
        _need(isinstance(br, dict), "breaker")
        _need(br.get("level") in LEVEL_RANK and br.get("required_action") in ACTION_RANK, "breaker level or action")
        _need(_is_int(br.get("trip_seq")), "breaker trip_seq")
    if "rounds" not in template:
        return st
    _need(_is_int(st["cycle_id"]) and _is_int(st["reset_seq"]), "cycle_id or reset_seq")
    _need(isinstance(st["aliases"], list) and all(isinstance(a, str) for a in st["aliases"]), "aliases")
    for field in ("implement", "fixes", "tests"):
        _need(isinstance(st[field], dict), field)
        st[field] = dict(template[field], **st[field])
    counters = (st["implement"]["stalls"], st["fixes"]["blocked"], st["tests"]["reds"])
    _need(all(_is_int(n) for n in counters), "counters")
    _need(isinstance(st["slices"], dict) and all(isinstance(s, dict) for s in st["slices"].values()), "slices")
    _need(isinstance(st["rounds"], list), "rounds")
    for rnd in st["rounds"]:
        _need(isinstance(rnd, dict) and isinstance(rnd.get("reviews"), dict) and "subject" in rnd, "round")
        for review in rnd["reviews"].values():
            _need(isinstance(review, dict) and isinstance(review.get("blockers"), list), "review")
            _need(all(isinstance(b, dict) and "id" in b and "file" in b for b in review["blockers"]), "blockers")
    return st


def _load_entry(path: str, template: dict) -> dict:
    """{path, state, corrupt, scope_key}: `state` is None when the file is missing or corrupt."""
    entry = {"path": path, "state": None, "corrupt": None, "scope_key": template["scope_key"]}
    raw = b""
    try:
        with open(path, "rb") as f:
            raw = f.read()
        entry["state"] = _checked_state(json.loads(raw.decode("utf-8")), template)
        entry["scope_key"] = entry["state"]["scope_key"]
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError) as exc:
        entry["corrupt"] = "%s" % (exc or type(exc).__name__)
        if template["scope_key"] != "repo":
            # Name the scope if the file still says which one it is; its name holds the hash to check that.
            m = re.search(r'"scope_key"\s*:\s*("(?:[^"\\]|\\.)*")', raw.decode("utf-8", "replace"))
            try:
                key = json.loads(m.group(1)) if m else ""
            except ValueError:
                key = ""
            name = os.path.basename(path)
            entry["scope_key"] = key if key and _scope_file_name(key) == name else "file:" + name
    return entry


def _load_repo(gitdir: str) -> dict:
    return _load_entry(_repo_path(gitdir), _new_repo_state())


def _load_scopes(gitdir: str) -> list[dict]:
    directory = _breakers_dir(gitdir)
    names = [n for n in _list_names(directory, ".json") if not n.startswith("_")]
    return [_load_entry(os.path.join(directory, n), _new_scope_state("")) for n in names]


def _entry_at(entries: list[dict], path: str) -> dict | None:
    return next((e for e in entries if e["path"] == path), None)


class _Lock:
    """Exclusive lock over all breaker files of a repository, held for a few milliseconds."""

    def __init__(self, gitdir: str, timeout: float) -> None:
        self.gitdir, self.timeout, self.fd = gitdir, timeout, -1

    def __enter__(self) -> "_Lock":
        import fcntl

        path = os.path.join(_breakers_dir(self.gitdir), ".lock")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self.fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
        except OSError as exc:
            raise StateUnavailable("cannot open breaker lock: %s" % exc)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except (BlockingIOError, InterruptedError):
                if time.monotonic() >= deadline:
                    os.close(self.fd)
                    raise StateUnavailable("breaker lock is held by another process (waited %.1fs)" % self.timeout)
                time.sleep(0.02)
            except OSError as exc:
                os.close(self.fd)
                raise StateUnavailable("cannot lock breaker state: %s" % exc)

    def __exit__(self, *_exc) -> None:
        os.close(self.fd)  # closing releases the lock


def _save_state(path: str, st: dict, loaded_seq: int) -> None:
    """Write one revision: `seq` grows by exactly one, which trip() may have done already."""
    if st["seq"] == loaded_seq:
        st["seq"] += 1
    st["updated_at"] = _now()
    try:
        atomic_write_json(path, st)
    except OSError as exc:
        raise StateUnavailable("cannot write breaker state: %s" % exc)


# --------------------------------------------------------------------------------------------------
# Telemetry
# --------------------------------------------------------------------------------------------------


def _plugin_version() -> str:
    for rel in ("plugin.json", ".antigravity-plugin/plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json"):
        text = _read_text(os.path.join(PLUGIN_ROOT, rel))
        if text:
            try:
                return str(json.loads(text).get("version") or "unknown")
            except (ValueError, AttributeError):
                return "unknown"
    return "unknown"


def _repo_name(gitdir: str) -> str:
    return os.path.basename(os.path.dirname(gitdir.rstrip("/")))


def _redact_paths(text: str) -> str:
    text = re.sub(r"\S*[/\\]\S*", "<path>", text)
    return re.sub(r"[\w-]+(?:\.[\w-]+)*\.[A-Za-z][A-Za-z0-9]{0,9}\b", "<path>", text)


def _append_line(path: str, line: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
    try:
        os.write(fd, line.encode("utf-8") + b"\n")
    finally:
        os.close(fd)


def _event(event: str, scope_key: str, actor: str, reason: str = "", info: dict | None = None, seq: int = 0) -> dict:
    info = info or {}
    return {
        "event": event,
        "scope_key": scope_key,
        "rule": info.get("rule"),
        "required_action": info.get("required_action"),
        "round": info.get("round") or 0,
        "seq": seq,
        "actor": actor,
        "reason": reason,
    }


def _log_event(gitdir: str, ev: dict, must: bool = False) -> None:
    """Append to the ledger of the repository, then mirror it, without paths, to the global one.

    Best effort, except with `must`: then a ledger that cannot be written raises StateUnavailable.
    """
    row = {
        "ts": _now(),
        "plugin_version": _plugin_version(),
        "repo": _repo_name(gitdir),
        "scope_key": ev["scope_key"],
        "event": ev["event"],
        "rule": ev["rule"],
        "required_action": ev["required_action"],
        "round": ev["round"],
        "seq": ev["seq"],
        "actor": ev["actor"],
        "reason": ev["reason"],
    }
    try:
        _append_line(_collab(gitdir, "telemetry", "breaker_events.jsonl"), json.dumps(row))
    except OSError as exc:
        if must:
            raise StateUnavailable("cannot write breaker telemetry: %s" % exc)
        _warn("WARNING: breaker event not logged: %s" % exc)
    state_dir = os.environ.get("AHOO_SWARM_STATE_DIR") or ""
    if not state_dir and os.environ.get("HOME"):
        state_dir = os.path.join(os.environ["HOME"], ".gemini/config/state/ahoo-claude-swarm")
    if not state_dir:
        return
    row["reason"] = _redact_paths(row["reason"])
    if row["scope_key"].startswith("file:"):
        row["scope_key"] = "unknown"
    try:
        _append_line(os.path.join(state_dir, "breaker_events.jsonl"), json.dumps(row))
    except OSError:
        pass


# --------------------------------------------------------------------------------------------------
# State machine
# --------------------------------------------------------------------------------------------------


def converged(rnd: dict) -> bool:
    """Every review of the round approved, and none has an open blocker. A review without -s never does."""
    return bool(rnd["reviews"]) and all(
        r.get("verdict") == "approved" and not r["blockers"] for r in rnd["reviews"].values()
    )


def open_blockers(rnd: dict) -> list[tuple[str, dict]]:
    return [(sid, b) for sid, r in rnd["reviews"].items() for b in r["blockers"]]


def regressed(prev: dict, cur: dict) -> str | None:
    """Why the second round is no progress over the first one, or None."""
    p, c = open_blockers(prev), open_blockers(cur)
    if not c:
        return None
    if len(c) >= len(p):
        return "round2_no_progress"
    files = {b["file"] for _, b in p if b["file"]}  # two findings that name no file are not in the same one

    def introduced(sid: str, b: dict) -> bool:
        old = prev["reviews"].get(sid)
        return old is None or b["id"] not in {x["id"] for x in old["blockers"]}

    if 2 * len(c) > len(p) and any(b["file"] in files and introduced(sid, b) for sid, b in c):
        return "round2_same_file"
    return None


def route(st: dict, rule: str) -> str:
    """Who has to act: the architect when the design is in question or an `implement` fix did not help."""
    if rule in ("escalate_architecture", "implement_stall") or st["implement"]["fix_ok"]:
        return "architect"
    return "implement"


def trip(
    st: dict, rule: str, action: str, level: str, reason: str = "", receipt: str | None = None
) -> dict:
    """Open the breaker, or tighten an open one. Neither its level nor its action is ever lowered."""
    st["seq"] += 1
    rounds = st.get("rounds") or []
    new = {
        "rule": rule,
        "required_action": action,
        "level": level,
        "round": len(rounds),
        "open_blocking": len(open_blockers(rounds[-1])) if rounds else 0,
        "trip_seq": st["seq"],
        "opened_at": _now(),
        "receipt": receipt,
        "reason": reason or rule,
    }
    old = st["breaker"]
    if old is not None:
        new["opened_at"] = old.get("opened_at") or new["opened_at"]
        if LEVEL_RANK[old["level"]] > LEVEL_RANK[level]:
            new["level"] = old["level"]
        if ACTION_RANK[old["required_action"]] > ACTION_RANK[action]:
            # The rule has to explain the action that is still required.
            for field in ("required_action", "rule", "reason", "receipt"):
                new[field] = old.get(field)
    st["breaker"] = new
    return new


def _new_cycle(st: dict) -> None:
    st["cycle_id"] += 1
    st["rounds"] = []
    st["implement"] = _fresh_implement()
    st["fixes"] = _fresh_fixes()
    st["tests"] = _fresh_tests()


def _is_blocking(breaker: dict | None) -> bool:
    return breaker is not None and breaker["level"] == "block"


def _add_aliases(st: dict, aliases: list[str]) -> None:
    """Remember the names of this scope: all branches and slices, and the newest sessions."""
    merged = [a for a in st["aliases"] if a not in aliases or not a.startswith("session:")]
    merged += [a for a in aliases if a not in merged]
    sessions = [a for a in merged if a.startswith("session:")]
    dropped = set(sessions[:-MAX_SESSION_ALIASES])
    st["aliases"] = [a for a in merged if a not in dropped]


# --------------------------------------------------------------------------------------------------
# Slices and complexity routing
# --------------------------------------------------------------------------------------------------


def _slice_info(path: str) -> dict:
    """What the guard needs of a slice file; raises OSError or ValueError."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
        mtime_ns = os.fstat(f.fileno()).st_mtime_ns
    if not isinstance(data, dict):
        raise ValueError("root must be a JSON object")
    sid = data.get("slice_id")
    tests = data.get("test_paths")
    base_sha = data.get("base_sha")
    return {
        "slice_id": sid if isinstance(sid, str) and sid else os.path.basename(path)[: -len(".json")],
        "branch": norm_branch(data.get("branch")),
        "tier": data.get("tier") if isinstance(data.get("tier"), str) else "",
        "test_paths": [p for p in tests if isinstance(p, str)] if isinstance(tests, list) else [],
        "base_sha": base_sha.strip() if isinstance(base_sha, str) else "",
        "file": path,
        "mtime_ns": mtime_ns,
    }


def load_slices(gitdir: str) -> tuple[list[dict], list[str]]:
    """The readable slice files of $GITDIR/collab/slices, and a warning for each of the others."""
    directory = _collab(gitdir, "slices")
    found, warnings = [], []
    for name in _list_names(directory, ".json"):
        try:
            found.append(_slice_info(os.path.join(directory, name)))
        except (OSError, ValueError, RecursionError) as exc:
            warnings.append("WARNING: slice file %s ignored: %s" % (sanitize_message_token(name), exc))
    return found, warnings


def _claimable(info: dict, branches: set) -> bool:
    """An explicit claim counts unless the slice says that it belongs to another branch."""
    return not info["branch"] or not branches or info["branch"] in branches


def _on_branch(info: dict, branches: set) -> bool:
    return bool(info["branch"]) and info["branch"] in branches


def _needs_routing(st: dict, slice_id: str) -> bool:
    entry = st["slices"].get(slice_id) or {}
    return tier_rank(entry.get("tier")) >= 3 and not entry.get("routed")


def _locked_slice(st: dict) -> str:
    """The unrouted T3/T4 slice that holds this scope until it is implemented or waived, or ""."""
    current = st["current_slice"]
    return current if current and _needs_routing(st, current) else ""


def _live_slice(live: list[dict], branches: set, slice_id: str) -> dict | None:
    """The slice file that a claim by id means: one of this branch before any other, then the newest."""
    named = [s for s in live if s["slice_id"] == slice_id and _claimable(s, branches)]
    return max(named, key=lambda s: (_on_branch(s, branches), s["mtime_ns"])) if named else None


def _stored_slice(st: dict, slice_id: str) -> dict | None:
    """A slice whose file cannot be used, for _touch_slice() to fill in from its snapshot; None without one."""
    if slice_id not in st["slices"]:
        return None
    return {"slice_id": slice_id, "branch": "", "tier": "", "test_paths": [], "base_sha": "", "file": None, "mtime_ns": 0}


def select_active_slice(
    st: dict, live: list[dict], branches: set, slice_file: dict | None = None, slice_id: str = ""
) -> dict | None:
    """The slice that the guard looks at, as its live description, or None."""

    def is_open(sid: str) -> bool:
        return not st["slices"].get(sid, {}).get("closed") or _needs_routing(st, sid)

    matching = [s for s in live if _on_branch(s, branches) and is_open(s["slice_id"])]
    current = st["current_slice"]

    def current_info() -> dict | None:
        if not current or not is_open(current):
            return None
        for info in matching:
            if info["slice_id"] == current:
                return info
        # Its file is gone, lies elsewhere or names another branch by now. The snapshot holds: neither to
        # delete a contract nor to move it away lowers a tier.
        return _stored_slice(st, current)

    # Once a T3/T4 slice is active and unrouted, claiming another slice cannot release the branch from it.
    if _locked_slice(st):
        if slice_file is not None and slice_file["slice_id"] == current and _claimable(slice_file, branches):
            return slice_file
        return current_info()

    if slice_file is not None and _claimable(slice_file, branches):
        return slice_file
    named = _live_slice(live, branches, slice_id) if slice_id else None
    if named is not None:
        return named

    found = current_info()
    if found is not None:
        return found
    if not matching:
        return None
    return min(matching, key=lambda s: (tier_rank(s["tier"]), -s["mtime_ns"], s["slice_id"]))


def _implemented_before(gitdir: str, slice_id: str, branches: set) -> bool:
    """Whether the run ledger has an `implement` of this slice from before its first touch.

    A run without a slice id counts for its branch, unless its receipt says which slice it was routed to.
    """
    for line in _read_text(_collab(gitdir, "telemetry", "runs.jsonl")).splitlines():
        if '"implement"' not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("role") != "implement" or row.get("status") != "ok":
            continue
        cb = row.get("circuit_breaker") if isinstance(row.get("circuit_breaker"), dict) else {}
        if cb.get("synthetic") is True:
            continue
        routing = cb.get("routing") if isinstance(cb.get("routing"), dict) else {}
        label = row.get("slice_id") or routing.get("slice_id")
        if label == slice_id or (not label and norm_branch(row.get("branch")) in branches - {""}):
            return True
    return False


def _touch_slice(st: dict, info: dict, gitdir: str, branches: set, set_current: bool = True) -> dict:
    """Snapshot the slice in `st` (which the caller may or may not save), and describe it.

    From the first touch on, the tier can only be raised, and `test_paths` stay what they were.
    Without `set_current`, the slice that holds the scope goes on holding it.
    """
    sid = info["slice_id"]
    entry = st["slices"].get(sid)
    if entry is None:
        routed = "implement" if _implemented_before(gitdir, sid, branches) else None
        entry = {"tier": info["tier"], "routed": routed, "closed": False}
        st["slices"][sid] = entry
    elif tier_rank(info["tier"]) > tier_rank(entry.get("tier")):
        entry["tier"] = info["tier"]
    if not isinstance(entry.get("test_paths"), list):  # a new entry, or one that an older version has written
        entry["test_paths"] = list(info.get("test_paths") or [])
    if set_current:
        st["current_slice"] = sid
    return {
        "slice_id": sid,
        "tier": entry.get("tier") or "",
        "routed": entry.get("routed"),
        "closed": bool(entry.get("closed")),
        "live_tier": info["tier"],
        "test_paths": entry["test_paths"],
        "base_sha": info.get("base_sha") or "",
        "file": info.get("file"),
    }


def routing_required(active: dict | None) -> bool:
    """Whether production changes of this slice still need an `implement` run (or a waiver)."""
    return active is not None and tier_rank(active["tier"]) >= 3 and not active["routed"]


def _change_base(ctx: dict, base_ref: str, slice_base: str, dirty: bool = False) -> str:
    """The commit that this change starts from, or "" when that is not certain.

    A named base branch (-M <branch> or gate --base <branch>) stands on its own, except the current branch
    itself. A local one that holds HEAD needs a remote-tracking branch to confirm it, because `git branch tmp`
    makes one of any commit. Relative revisions and raw commits (HEAD, HEAD^) can only widen the change, never
    hide commits.
    """
    del dirty  # uncommitted files never prove that HEAD has no committed production changes below it
    root = ctx["worktree_root"]

    def merge_base(ref: str) -> str:
        return _git_line(root, "merge-base", ref, "HEAD") if ref and not ref.startswith("-") else ""

    def full_name(ref: str) -> str:
        if not ref or ref.startswith("-") or ref in ("HEAD", "@"):
            return ""
        return _git_line(root, "rev-parse", "--verify", "--quiet", "--symbolic-full-name", ref)

    def is_remote_base(full: str) -> bool:
        """Whether this is a remote-tracking branch, and not the one of the current branch."""
        short = "/".join(full.split("/")[3:])  # what follows refs/remotes/<remote>/
        return full.startswith("refs/remotes/") and not (short and short == ctx["branch"])

    def is_base_branch(ref: str) -> bool:
        full = full_name(ref)
        local = full[len("refs/heads/") :] if full.startswith("refs/heads/") else ""
        if not is_remote_base(full) and (not local or local == ctx["branch"]):
            return False
        if given != head:
            return True
        if not ctx["branch"]:
            return False  # a detached HEAD does not tell whether this is the branch under review itself
        remotes = [full_name(local + "@{upstream}"), "refs/remotes/origin/" + local] if local else [full]
        return any(is_remote_base(remote) and merge_base(remote) == given for remote in remotes)

    head = _git_line(root, "rev-parse", "--verify", "--quiet", "HEAD")
    given = merge_base(base_ref)
    if base_ref and not given:
        _warn("WARNING: base %s has no merge base with HEAD" % sanitize_message_token(base_ref))
        return ""
    if is_base_branch(base_ref):
        return given
    trunks = ["refs/remotes/origin/HEAD", "refs/remotes/origin/main", "refs/remotes/origin/master"]
    if ctx["branch"] not in ("main", "master"):
        trunks += ["refs/heads/main", "refs/heads/master"]
    trunk = next((found for found in map(merge_base, trunks) if found), "")
    # What the trunk holds is no part of this change, however old the base is that somebody has noted down.
    noted = [] if trunk else [slice_base, _read_text(os.path.join(ctx["git_dir"], "collab-base")).strip()]
    known = [found for found in [trunk, given] + [merge_base(ref) for ref in noted] if found]
    if not known:
        return ""
    base = _git_line(root, "merge-base", "--octopus", *known)  # the oldest of them
    if given == head or (base == head and not trunk):
        # HEAD as its own base is valid only when a trunk confirms it or HEAD has no parent.
        if base != head or (not trunk and _git_line(root, "rev-parse", "--verify", "--quiet", "HEAD^")):
            return ""
    return base


def _changed_files(cwd: str, base_ref: str, slice_base: str = "") -> tuple[str, list[str] | None]:
    """(worktree root, paths changed since the merge base, uncommitted ones included).

    The list is None when git cannot tell, which the guard has to treat as a production change.
    """
    ctx = resolve_git_context(cwd)
    if ctx is None:
        return "", None
    root = ctx["worktree_root"]
    status = _git(root, "status", "--porcelain=v1", "--no-renames", "-z", "-uall")
    base = _change_base(ctx, base_ref, slice_base, bool(status)) if status is not None else ""
    diff = _git(root, "diff", "--no-renames", "--name-only", "-z", base, "HEAD") if base else None
    if diff is None:
        return root, None
    changed = [p for p in diff.split(b"\0") if p] + [t[3:] for t in status.split(b"\0") if len(t) > 3]
    return root, sorted({p.decode("utf-8", "surrogateescape") for p in changed})


# --------------------------------------------------------------------------------------------------
# One view of all state that concerns a run
# --------------------------------------------------------------------------------------------------


def _breaker_info(path: str, scope_key: str, breaker: dict | None, corrupt: str | None = None) -> dict:
    """The flat description of an open breaker, or of a corrupt file, that every reader here works with."""
    if corrupt is not None:
        breaker = {"rule": "state_corrupt", "level": "block", "reason": corrupt}
    info = {"scope_key": scope_key, "breaker_file": path, "corrupt": corrupt is not None}
    for field in ("rule", "required_action", "level", "round", "open_blocking", "trip_seq", "opened_at", "receipt", "reason"):
        info[field] = breaker.get(field)
    info["round"] = info["round"] or 0
    info["open_blocking"] = info["open_blocking"] or 0
    return info


def _entry_info(entry: dict | None) -> dict | None:
    if entry is None:
        return None
    if entry["corrupt"] is not None:
        return _breaker_info(entry["path"], entry["scope_key"], None, entry["corrupt"])
    breaker = entry["state"]["breaker"] if entry["state"] else None
    return _breaker_info(entry["path"], entry["scope_key"], breaker) if breaker else None


def _strictest(infos: list[dict]) -> dict | None:
    """state_corrupt and doctor before architect before implement; what blocks before what only directs."""
    if not infos:
        return None
    return max(
        infos,
        key=lambda i: (LEVEL_RANK[i["level"]], 3 if i["corrupt"] else ACTION_RANK[i["required_action"]], i["corrupt"]),
    )


def _run(
    branch: str = "", slice_id: str = "", slice_file: dict | None = None, resume: str = "", session_id: str = "",
    role: str = "", tier: str = "", cwd: str = "", base: str = "", synthetic: bool = False, claimed_branch: str = "",
) -> dict:
    """The identity of a run (or of a question about one), with the branch and slice already resolved."""
    return {
        "role": role, "branch": norm_branch(branch), "claimed_branch": claimed_branch, "slice_id": slice_id,
        "slice_file": slice_file, "resume": resume, "session_id": session_id, "tier": tier, "cwd": cwd, "base": base,
        "synthetic": synthetic,
    }


def _resolve_run(gitdir: str, branch: str, slice_id: str, slice_path: str, cwd: str, **more) -> dict:
    """Fill in the branch from the checkout, else from `branch` or the slice file, and the slice id from its file.

    A run works on what is checked out in `cwd`. Another `branch` (-B) does not move it to another scope: it
    is kept as `claimed_branch`, whose open breakers apply as well. Without `cwd` only `branch` counts.
    """
    slice_file, claimed, branch = None, "", norm_branch(branch)
    if slice_path:
        try:
            slice_file = _slice_info(os.path.abspath(slice_path))
        except (OSError, ValueError, RecursionError) as exc:
            raise UsageError("invalid slice file (%s): %s" % (slice_path, exc))
        slice_id = slice_id or slice_file["slice_id"]
    ctx = resolve_git_context(cwd or ".") if cwd or not branch else None
    # A checkout of another repository says nothing about this one, and a detached HEAD has no branch.
    if ctx and ctx["branch"] and ctx["git_common_dir"] == os.path.realpath(gitdir):
        claimed, branch = branch if branch != ctx["branch"] else "", ctx["branch"]
    if not branch and slice_file is not None:
        branch = slice_file["branch"]
    if not branch and slice_id:
        named = [s for s in load_slices(gitdir)[0] if s["slice_id"] == slice_id and s["branch"]]
        branch = max(named, key=lambda s: s["mtime_ns"])["branch"] if named else ""
    return _run(branch, slice_id, slice_file, cwd=cwd, claimed_branch=claimed, **more)


def _view(gitdir: str, run: dict, alias_fallback: bool = False) -> dict:
    """Read all breaker files once and work out which ones concern this run.

    Keys: scope_key ("" when unknown), path, state (a private copy, or None when that file is corrupt),
    loaded (its JSON before this run touched it), infos (open breakers that apply), claimed (the files of
    those that apply only because of the branch that -B claims), active, warnings, ambiguous.
    `alias_fallback` lets commands without a session find the scope of a renamed branch.
    """
    repo, scopes = _load_repo(gitdir), _load_scopes(gitdir)
    own = ["%s:%s" % (kind, value) for kind, value in (("branch", run["branch"]), ("slice", run["slice_id"])) if value]
    sid = run["resume"] or run["session_id"]
    aliases = own + (["session:" + sid] if sid else [])

    def having(alias: str) -> list[dict]:
        hits = [e for e in scopes if e["state"] and alias in e["state"]["aliases"]]
        return sorted(hits, key=lambda e: e["state"]["updated_at"] or "")

    resumed = having("session:" + run["resume"]) if run["resume"] else []
    scope_key = own[0] if own else (aliases[0] if aliases else "")
    path = scope_path(gitdir, scope_key) if scope_key else ""
    if resumed:
        scope_key, path = resumed[-1]["scope_key"], resumed[-1]["path"]
    elif alias_fallback and own and _entry_at(scopes, path) is None and having(own[0]):
        hit = having(own[0])[-1]
        scope_key, path = hit["scope_key"], hit["path"]

    warnings, infos, claimed = [], [_entry_info(repo)], set()
    claimed_key = "branch:" + run["claimed_branch"] if run["claimed_branch"] else ""
    if claimed_key:
        names = (sanitize_message_token(run["claimed_branch"]), sanitize_message_token(run["branch"]))
        warnings.append("WARNING: branch %s is not the one checked out: this counts for %s" % names)
    for e in scopes:
        info = _entry_info(e)
        known = e["state"]["aliases"] if e["state"] else []
        if e["path"] == path or set(aliases) & set(known):
            infos.append(info)
        elif claimed_key and (claimed_key in known or e["path"] == scope_path(gitdir, claimed_key)):
            infos.append(info)
            claimed.add(e["path"])
        elif e["corrupt"] is not None:
            warnings.append(
                "WARNING: breaker state of another scope is corrupt: %s (see `circuit-breaker.py status`)"
                % sanitize_message_token(os.path.basename(e["path"]))
            )
    everything = [_entry_info(e) for e in [repo] + scopes]

    entry = _entry_at(scopes, path)
    st = None
    if scope_key and not (entry and entry["corrupt"] is not None):
        st = _clone(entry["state"]) if entry else _new_scope_state(scope_key)
    view = {
        "scope_key": scope_key, "path": path, "state": st, "loaded": json.dumps(st),
        "infos": [i for i in infos if i], "claimed": claimed, "active": None, "branches": set(), "warnings": warnings,
        "ambiguous": not own and not resumed and any(i and i["level"] == "block" for i in everything),
        "aliases": aliases,
    }
    if st is None:
        return view

    branches = {run["branch"]} if run["branch"] else set()
    if (resumed or alias_fallback or not branches) and scope_key.startswith("branch:"):
        branches.add(scope_key[len("branch:") :])
    live, slice_warnings = load_slices(gitdir)
    warnings += slice_warnings
    slice_file = run["slice_file"]
    foreign = slice_file is not None and not _claimable(slice_file, branches)
    if foreign:
        warnings.append("WARNING: slice file ignored, it belongs to another branch than this run")
    info = select_active_slice(st, live, branches, slice_file, run["slice_id"])
    # Claiming another slice does not release the scope from the one that holds it. But an implement run works on
    # what it claims: that slice gets the credit, and no other one does when it is not known here.
    locked, claim = _locked_slice(st), slice_file["slice_id"] if slice_file else run["slice_id"]
    superseded = bool(locked and claim and claim != locked)
    aside = superseded and run["role"] == "implement"
    if aside and slice_file:
        info = None if foreign else slice_file
    elif aside:
        info = _live_slice(live, branches, claim) or _stored_slice(st, claim)
    if info is not None:
        view["active"] = _touch_slice(st, info, gitdir, branches, set_current=not aside)
    if superseded and (info is None or not (aside or foreign)):
        text = "WARNING: slice %s is superseded by locked unrouted %s slice %s on this branch"
        if aside:
            text = "WARNING: slice %s is not known on this branch: the run counts for no slice, and %s slice %s stays unrouted"
        warnings.append(text % tuple(map(sanitize_message_token, (claim, st["slices"][locked]["tier"], locked))))
    view["branches"] = branches
    return view


# --------------------------------------------------------------------------------------------------
# Preflight
# --------------------------------------------------------------------------------------------------


def _unrouted_change(gitdir: str, run: dict, active: dict | None, evidence: dict) -> str:
    """Why this change still needs an `implement` run, or ""."""
    if not routing_required(active):
        return ""
    if "changed" not in evidence:
        evidence["changed"] = _changed_files(run["cwd"], run["base"], active["base_sha"])
    root, changed = evidence["changed"]
    if changed is None:
        return "cannot determine the base of this change; pass -M <base>"
    production = [p for p in changed if is_production_source(p, root, gitdir, None, active["test_paths"])]
    if not production:
        return ""
    more = " and %d more" % (len(production) - 1) if len(production) > 1 else ""
    what = "%s slice changes production code (%s%s) without an implement run"
    return what % (active["tier"], production[0], more)


def _evaluate(gitdir: str, run: dict, evidence: dict) -> dict:
    """Decide on a run without writing anything.

    Returns {view, allow, state, tripped, info, reason}. `info` describes what refused; the state in
    `view` holds what preflight has to save. `evidence` caches the changed files between two calls,
    so that git does not run while the lock is held.
    """
    view = _view(gitdir, run)
    st, active, role = view["state"], view["active"], run["role"]
    decision = {"view": view, "allow": True, "state": "CLOSED", "tripped": False, "info": None, "reason": ""}

    def refuse(state: str, info: dict, tripped: bool = False) -> dict:
        decision.update(allow=False, state=state, info=info, reason=info["reason"], tripped=tripped)
        return decision

    if view["ambiguous"]:
        raise UsageError("ambiguous scope; pass -B <branch>")

    worst = _strictest(view["infos"])
    if worst is not None:
        decision.update(state="OPEN", info=worst, reason=worst["reason"])
        if worst["level"] == "block" and role in REFUSED_ROLES.get(worst["required_action"], ROLES):
            # Refused before it touched anything: what stays to be saved is what was there.
            view["state"] = json.loads(view["loaded"])
            return refuse("OPEN", worst)
    if run["synthetic"] or st is None:
        return decision

    def guard(rule: str, action: str, reason: str) -> dict:
        info = _breaker_info(view["path"], view["scope_key"], {"rule": rule, "required_action": action, "reason": reason})
        info.update(round=len(st["rounds"]), slice_id=active["slice_id"] if active else "", tier=active["tier"] if active else "")
        return refuse("GUARD", info)

    if role == "implement" and st["implement"]["pending"] is not None:
        last = st["tests"]["last"]
        if last == "red":
            # One red counts once: not again for a retry that never got to work, nor after an override.
            st["implement"]["pending"] = None
            st["implement"]["stalls"] += 1
            if st["implement"]["stalls"] >= MAX_STALLS:
                reason = "implement left the tests red %d times" % st["implement"]["stalls"]
                trip(st, "implement_stall", "architect", "block", reason)
                return refuse("OPEN", _breaker_info(view["path"], view["scope_key"], st["breaker"]), tripped=True)
        elif last != "pass":
            return guard("implement_unverified", "verify", "the last implement run was neither tested nor reviewed")

    why = _unrouted_change(gitdir, run, active, evidence) if role in REVIEW_ROLES else ""
    return guard("tier_routing", "implement", why) if why else decision


def _routing_field(active: dict | None) -> dict | None:
    return {k: active[k] for k in ("slice_id", "tier", "routed")} if active else None


def _circuit_field(
    phase: str, synthetic: bool, state: str, view: dict, info: dict | None, reason: str, tripped: bool = False
) -> dict:
    """The `circuit_breaker` object of receipt.json."""
    st = view.get("state")
    return {
        "phase": phase,
        "synthetic": synthetic,
        "state": state,
        "tripped": tripped,
        "rule": info["rule"] if info else None,
        "required_action": info["required_action"] if info else None,
        "round": len(st["rounds"]) if st else (info["round"] if info else 0),
        "cycle_id": st["cycle_id"] if st else 1,
        "reason": reason,
        "scope_key": view.get("scope_key") or None,
        "breaker_file": (info or {}).get("breaker_file") or view.get("path") or None,
        "routing": _routing_field(view.get("active")),
    }


def _refused_receipt(args, gitdir: str, run: dict, circuit: dict) -> dict:
    """receipt.json of a run that never started, with the fields that claude-run.sh writes."""
    row = {
        "ts": _now(), "plugin_version": _plugin_version(), "repo": _repo_name(gitdir), "branch": run["branch"],
        "slice_id": run["slice_id"], "tier": run["tier"] or "unspecified", "role": run["role"],
        "status": "breaker_refused", "scope_violated": None, "scope_check": None, "verdict": None,
        "session_id": run["resume"] or run["session_id"], "model": args.model, "effort": args.effort,
        "tree": None, "patch_id": None, "resume_gap_sec": None, "duration_ms": 0, "session_cost_usd": 0,
        "input_tokens": 0, "cache_read_tokens": 0, "cache_creation_tokens": 0, "cache_hit_pct": None,
        "output_tokens": 0, "thinking_tokens": 0, "actual_models": [], "open_blocking": None,
        "findings_total": None, "findings_confirmed": None, "findings_suspected": None,
    }
    row["circuit_breaker"] = circuit
    return row


def cmd_preflight(args) -> int:
    gitdir = _cli_gitdir(args)
    if not gitdir:
        # Nothing to guard and nowhere to store it: the run goes on, and its receipt says so.
        atomic_write_json(args.ticket, {"schema": SCHEMA, "unavailable": "not a git repository", "role": args.role})
        return 0
    synthetic = _is_synthetic()
    run = _resolve_run(
        gitdir, args.branch, args.slice, args.slice_file, args.cwd or os.getcwd(),
        role=args.role, tier=args.tier, base=args.base, resume=args.resume, session_id=args.session_id,
        synthetic=synthetic,
    )
    evidence: dict = {}
    decision = _evaluate(gitdir, run, evidence)

    def changed(d: dict) -> bool:
        return not synthetic and json.dumps(d["view"]["state"]) != d["view"]["loaded"]

    try:
        if changed(decision):
            with _Lock(gitdir, CLI_LOCK_TIMEOUT):
                decision = _evaluate(gitdir, run, evidence)  # again, on what is there now
                if changed(decision):
                    view = decision["view"]
                    _save_state(view["path"], view["state"], json.loads(view["loaded"])["seq"])
    except StateUnavailable as exc:
        # Refuse before paying: the outcome of this run could not be counted either.
        circuit = _circuit_field("preflight", synthetic, "UNAVAILABLE", decision["view"], None, str(exc))
        atomic_write_json(args.receipt, _refused_receipt(args, gitdir, run, circuit), mode=0o600)
        raise

    view, info = decision["view"], decision["info"]
    for text in view["warnings"]:
        _warn(text)
    if not decision["allow"]:
        circuit = _circuit_field("preflight", synthetic, decision["state"], view, info, decision["reason"], decision["tripped"])
        atomic_write_json(args.receipt, _refused_receipt(args, gitdir, run, circuit), mode=0o600)
        if not synthetic:
            seq = view["state"]["seq"] if view["state"] else 0
            for event in (["trip"] if decision["tripped"] else []) + ["refuse"]:
                _log_event(gitdir, _event(event, info["scope_key"], "runner:" + run["role"], info["reason"], info, seq))
        _warn(_refusal_message(decision["state"], info))
        return EX_REFUSED

    active = view["active"]
    atomic_write_json(
        args.ticket,
        {
            "schema": SCHEMA,
            "gitdir": gitdir,
            "role": run["role"],
            "synthetic": synthetic,
            "scope_key": view["scope_key"],
            "breaker_file": view["path"],
            "cycle_id": view["state"]["cycle_id"] if view["state"] else 1,
            "reset_seq": view["state"]["reset_seq"] if view["state"] else 0,
            "aliases": view["aliases"],
            "session_id": run["resume"] or run["session_id"],
            "cwd": os.path.realpath(run["cwd"]),
            "routing": _routing_field(active),
            # Blocking breakers of the same branch, slice or session that are stored under another scope.
            # They refused other roles, so the run that they asked for has to be able to resolve them.
            "related": [
                {"file": os.path.basename(i["breaker_file"]), "trip_seq": i["trip_seq"]}
                for i in view["infos"]
                if not i["corrupt"] and i["level"] == "block" and i["scope_key"] != "repo" and i["breaker_file"] != view["path"]
                # A design can be made from any checkout, but a fix only where its branch is checked out.
                and (run["role"] == "architect" or i["breaker_file"] not in view["claimed"])
            ],
            "issued_at": _now(),
        },
    )
    return 0


# --------------------------------------------------------------------------------------------------
# Record
# --------------------------------------------------------------------------------------------------


def _norm_finding_file(name, cwd: str) -> str:
    """The file of a finding as a path below the worktree: without its line, `./` and the -C directory."""
    f = re.sub(r"(?::\d+)+\Z", "", name.strip()) if isinstance(name, str) else ""
    for root in (cwd, os.path.realpath(cwd)) if cwd else ():
        if f.startswith(root.rstrip("/") + "/"):
            f = f[len(root.rstrip("/")) + 1 :]
            break
    while f.startswith("./"):
        f = f[2:]
    return f


def _read_review(raw, receipt: dict, cwd: str, receipt_path: str) -> dict:
    """What the state keeps of a review: verdict, open blockers and where the rest is."""
    output = raw.get("structured_output") if isinstance(raw, dict) else None
    output = output if isinstance(output, dict) else {}
    findings = output.get("findings")
    if isinstance(findings, list):
        blockers = [
            {"id": str(f.get("id")), "file": _norm_finding_file(f.get("file"), cwd)}
            for f in findings
            if isinstance(f, dict) and f.get("status") == "open" and f.get("severity") != "minor"
        ]
        total = len(findings)
    else:
        # Without the findings only their number is known. It must not get lost.
        count = receipt.get("open_blocking")
        blockers = [{"id": "unlisted-%d" % (n + 1), "file": ""} for n in range(count if _is_int(count) else 0)]
        total = receipt.get("findings_total") if _is_int(receipt.get("findings_total")) else 0
    verdict = output.get("verdict", receipt.get("verdict"))
    return {
        "verdict": verdict if isinstance(verdict, str) else None,
        "blockers": blockers,
        "findings_total": total,
        "receipt": receipt_path,
        "ts": _now(),
    }


def _record_review(st: dict, active: dict | None, sid: str, review: dict, subject: str, log) -> bool:
    """Count a finished review; True when it tripped the breaker."""
    rounds = st["rounds"]
    if rounds and rounds[-1]["subject"] == subject:
        rounds[-1]["reviews"][sid] = review
    else:
        if rounds and converged(rounds[-1]):
            _new_cycle(st)
            rounds = st["rounds"]
        rounds.append({"subject": subject, "reviews": {sid: review}})
    slice_entry = st["slices"].get(active["slice_id"]) if active else None

    if converged(rounds[-1]):
        if st["breaker"] is not None and not _is_blocking(st["breaker"]):
            log("clear", "review approved", st["breaker"])
            st["breaker"] = None
        st["implement"]["pending"] = None
        if slice_entry is not None:
            slice_entry["closed"] = tier_rank(slice_entry.get("tier")) < 3 or bool(slice_entry.get("routed"))
        return False

    if slice_entry is not None:
        slice_entry["closed"] = False
    if st["implement"]["pending"] == "fix":
        st["implement"]["stalls"] += 1
    st["implement"]["pending"] = None
    if st["fixes"]["unreviewed"]:
        st["fixes"] = {"unreviewed": False, "blocked": st["fixes"]["blocked"] + 1}

    rule = None
    if any(r.get("verdict") == "escalate_architecture" for r in rounds[-1]["reviews"].values()):
        rule = "escalate_architecture"
    elif max(st["implement"]["stalls"], st["fixes"]["blocked"]) >= MAX_STALLS:
        rule = "implement_stall"
    elif len(rounds) >= MAX_ROUNDS:
        rule = "round3_non_convergence"
    elif len(rounds) == 2:
        rule = regressed(rounds[0], rounds[1])
    if rule is None:
        return False
    counts = " -> ".join(str(len(open_blockers(r))) for r in rounds)
    log("trip", "", trip(st, rule, route(st, rule), "block", "open blockers per round: " + counts, review["receipt"]))
    return True


def _record_implement(st: dict, active: dict | None, receipt: dict, receipt_path: str, resolved_related: bool, log) -> bool:
    """Count a finished implement run; True when it tripped the breaker."""
    is_scope = receipt.get("status") == "scope_violation" or receipt.get("scope_violated") is True
    try:
        paid = float(receipt.get("session_cost_usd") or 0) > 0
    except (TypeError, ValueError):
        paid = False
    if not (is_scope or paid or receipt.get("status") in ("ok", "timeout")):
        return False  # it never got to work, so it did not stall either
    if st["rounds"] and converged(st["rounds"][-1]) and st["breaker"] is None and not resolved_related:
        # What follows an approved review builds something new. It is no fix, and inherits no stall.
        st["rounds"], st["implement"], st["fixes"] = [], _fresh_implement(), _fresh_fixes()

    if receipt.get("status") == "ok":
        fixes_something = bool(st["rounds"]) or st["breaker"] is not None or st["implement"]["fix_ok"] or resolved_related
        if st["breaker"] is not None:
            log("clear", "implement finished", st["breaker"])
            st["breaker"] = None
        st["cycle_id"] += 1
        st["reset_seq"] += 1
        st["rounds"] = []
        st["tests"] = _fresh_tests()
        st["implement"]["pending"] = "fix" if fixes_something else "build"
        st["fixes"]["unreviewed"] = fixes_something
        if fixes_something:
            st["implement"]["fix_ok"] = True
        if active:
            st["slices"][active["slice_id"]]["routed"] = "implement"
        return False

    st["implement"]["stalls"] += 1
    stalls = st["implement"]["stalls"]
    if is_scope:
        action = "architect" if stalls >= MAX_STALLS else route(st, "scope_violation")
        breaker = trip(st, "scope_violation", action, "block", "implement left its slice", receipt_path)
    elif stalls >= MAX_STALLS:
        reason = "implement ended without a result %d times (last: %s)" % (stalls, receipt.get("status"))
        breaker = trip(st, "implement_stall", "architect", "block", reason, receipt_path)
    else:
        return False
    log("trip", "", breaker)
    return True


def _record_architect(st: dict, active: dict | None, resolved_related: bool, log) -> None:
    """A new design starts over, but only when a breaker had asked for it."""
    if st["breaker"] is None and not resolved_related:
        return
    if st["breaker"] is not None:
        log("clear", "architect finished", st["breaker"])
        st["breaker"] = None
    st["reset_seq"] += 1
    _new_cycle(st)
    if active:
        st["slices"][active["slice_id"]]["routed"] = None


def _resolve_related(gitdir: str, ticket: dict, role: str, events: list) -> bool:
    """Clear the breakers that preflight found under another scope of this work, if `role` is their action."""
    resolved = False
    for rel in ticket.get("related") or []:
        entry = _load_entry(os.path.join(_breakers_dir(gitdir), os.path.basename(rel["file"])), _new_scope_state(""))
        st = entry["state"]
        breaker = st["breaker"] if st else None
        if breaker is None or breaker["trip_seq"] != rel["trip_seq"]:
            continue
        if role == "implement" and breaker["required_action"] != "implement":
            continue
        loaded_seq = st["seq"]
        st["breaker"] = None
        st["reset_seq"] += 1
        _new_cycle(st)
        if role == "implement":
            st["implement"]["fix_ok"] = True
        _save_state(entry["path"], st, loaded_seq)
        events.append(_event("clear", st["scope_key"], "runner:" + role, role + " finished", breaker, st["seq"]))
        resolved = True
    return resolved


def _record_locked(
    gitdir: str, ticket: dict, receipt: dict, raw, subject: str, receipt_path: str
) -> tuple[int, dict, dict | None]:
    """Apply a finished run to the state. Returns the exit code, the `circuit_breaker` field and its breaker."""
    role, status = ticket["role"], receipt.get("status")
    sid = str(receipt.get("session_id") or ticket.get("session_id") or "")
    actor = "runner:" + role
    scope_key = ticket.get("scope_key") or ("session:" + sid if sid else "")
    if not scope_key:
        raise StateUnavailable("neither the ticket nor the receipt names a scope")
    name = os.path.basename(ticket.get("breaker_file") or "") or _scope_file_name(scope_key)
    path = os.path.join(_breakers_dir(gitdir), name)
    entry = _load_entry(path, _new_scope_state(scope_key))
    view = {"scope_key": scope_key, "path": path, "state": entry["state"], "active": None}
    events: list = []

    def finish(code: int, tripped: bool, info: dict | None, reason: str = "") -> tuple[int, dict, dict | None]:
        for ev in events:
            _log_event(gitdir, ev)
        reason = reason or (info["reason"] if info else "")
        return code, _circuit_field("record", False, "OPEN" if info else "CLOSED", view, info, reason, tripped), info

    # The CLI ran another model or wrote where it must not: nothing it says can be trusted, in any scope.
    if status in INTEGRITY_STATUSES:
        repo = _load_repo(gitdir)
        if repo["corrupt"] is None:
            rst = repo["state"] or _new_repo_state()
            loaded_seq = rst["seq"]
            breaker = trip(rst, "cli_integrity", "doctor", "block", status, receipt_path)
            _save_state(repo["path"], rst, loaded_seq)
            repo["state"] = rst
            events.append(_event("trip", "repo", actor, status, breaker, rst["seq"]))
        return finish(EX_REFUSED, repo["corrupt"] is None, _entry_info(repo))

    if entry["corrupt"] is not None:
        return finish(EX_REFUSED, False, _entry_info(entry))
    st = entry["state"] or _new_scope_state(scope_key)
    loaded_seq = st["seq"]
    view["state"] = st

    def log(event: str, reason: str, breaker: dict | None) -> None:
        events.append(_event(event, scope_key, actor, reason or (breaker or {}).get("reason") or "", breaker, st["seq"]))

    # The slice that preflight chose. Its snapshot is there, unless the state file was moved aside meanwhile.
    active = ticket.get("routing")
    if active:
        st["slices"].setdefault(active["slice_id"], {"tier": active["tier"], "routed": active["routed"], "closed": False})
        view["active"] = active

    names = [a for a in ticket.get("aliases") or [] if not a.startswith("session:")]
    _add_aliases(st, names + (["session:" + sid] if sid else []))
    stale = False
    if st["cycle_id"] != ticket.get("cycle_id"):
        if role in REVIEW_ROLES:
            if st["reset_seq"] != ticket.get("reset_seq", 0):
                stale = True
            else:
                # Only reviews were counted since: the first one of a new tree began the cycle that this one belongs to.
                stale = not st["rounds"] or st["rounds"][-1]["subject"] != subject
        elif role == "implement":
            stale = st["reset_seq"] != ticket.get("reset_seq", 0)
    ok = status == "ok"
    tripped, reason = False, ""
    if role in REVIEW_ROLES and not ok:
        reason = "not counted: status %s" % status
    elif stale:
        reason = "not counted: it belongs to cycle %s, now is %s" % (ticket.get("cycle_id"), st["cycle_id"])
        log("stale", reason, None)
    elif role in REVIEW_ROLES:
        review = _read_review(raw, receipt, ticket.get("cwd") or "", receipt_path)
        tripped = _record_review(st, active, sid, review, subject, log)
    elif role == "implement":
        escalated = _is_blocking(st["breaker"]) and st["breaker"]["required_action"] == "architect"
        if ok and escalated:
            reason = "escalated to the architect while implement was running"
        else:
            related = ok and _resolve_related(gitdir, ticket, role, events)
            tripped = _record_implement(st, active, receipt, receipt_path, related, log)
    elif role == "architect" and ok:
        _record_architect(st, active, _resolve_related(gitdir, ticket, role, events), log)

    _save_state(path, st, loaded_seq)
    for ev in events:
        if ev["scope_key"] == scope_key:
            ev["seq"] = st["seq"]
    if active:
        view["active"] = dict(st["slices"][active["slice_id"]], slice_id=active["slice_id"])
    info = _entry_info({"path": path, "state": st, "corrupt": None, "scope_key": scope_key})
    if tripped:
        return finish(EX_REFUSED, True, info, reason)
    # Tripped by another run meanwhile: a run that finished says so as well. One that failed by itself does
    # not: its status is the news, and claude-run.sh exits with 1 for that.
    blocked = [i for i in (info, _entry_info(_load_repo(gitdir))) if i and i["level"] == "block"]
    if blocked and ((ok and role in REVIEW_ROLES + ("implement",)) or (stale and role == "implement")):
        return finish(EX_REFUSED, False, _strictest(blocked), reason)
    return finish(0, False, info, reason)


def cmd_record(args) -> int:
    receipt_path = os.path.abspath(args.receipt)
    try:
        with open(receipt_path, "r", encoding="utf-8", errors="surrogateescape") as f:
            receipt = json.load(f)
        if not isinstance(receipt, dict):
            raise ValueError("root is not an object")
    except (OSError, ValueError) as exc:
        raise StateUnavailable("cannot read receipt %s: %s" % (receipt_path, exc))

    def store(circuit: dict) -> None:
        receipt["circuit_breaker"] = circuit
        try:
            atomic_write_json(receipt_path, receipt, mode=0o600)
        except OSError as exc:
            raise StateUnavailable("cannot write receipt %s: %s" % (receipt_path, exc))

    synthetic = _is_synthetic()
    try:
        with open(args.ticket, "r", encoding="utf-8") as f:
            ticket = json.load(f)
        if not isinstance(ticket, dict) or ticket.get("role") not in ROLES:
            raise ValueError("not a ticket of preflight")
    except (OSError, ValueError) as exc:
        reason = "cannot read ticket: %s" % exc
        store(_circuit_field("record", synthetic, "UNAVAILABLE", {}, None, reason))
        raise StateUnavailable(reason)
    synthetic = synthetic or ticket.get("synthetic") is True
    if ticket.get("unavailable"):
        store(_circuit_field("record", synthetic, "UNAVAILABLE", {}, None, ticket["unavailable"]))
        return 0

    view = {"scope_key": ticket.get("scope_key"), "path": ticket.get("breaker_file"), "active": ticket.get("routing")}
    if synthetic:
        entry = _load_entry(view["path"], _new_scope_state(view["scope_key"])) if view["path"] else None
        info = _entry_info(entry)
        view["state"] = entry["state"] if entry else None
        reason = info["reason"] if info else "synthetic run, not counted"
        store(_circuit_field("record", True, "OPEN" if info else "CLOSED", view, info, reason))
        return 0

    raw = None
    if args.raw:
        try:
            with open(args.raw, "r", encoding="utf-8", errors="surrogateescape") as f:
                raw = json.load(f)
        except (OSError, ValueError) as exc:
            _warn("WARNING: findings not readable, counting them by the receipt: %s" % exc)
    try:
        with _Lock(ticket["gitdir"], CLI_LOCK_TIMEOUT):
            code, circuit, info = _record_locked(ticket["gitdir"], ticket, receipt, raw, args.subject, receipt_path)
    except StateUnavailable as exc:
        store(_circuit_field("record", False, "UNAVAILABLE", view, None, str(exc)))
        raise
    store(circuit)
    if code == EX_REFUSED:
        _warn(format_breaker_directive(info))
    return code


# --------------------------------------------------------------------------------------------------
# Messages. They reach a model as instructions, so names that others chose are reduced to plain tokens.
# --------------------------------------------------------------------------------------------------


def sanitize_message_token(text: str, max_len: int = 80) -> str:
    """One word without quotes, spaces, control characters or shell syntax."""
    token = re.sub(r"[^A-Za-z0-9_./:@+=,#-]+", "_", str(text or ""))
    if len(token) > max_len:
        token = token[: max(0, max_len - 3)] + "..."
    return token or "-"


def _sanitize_text(text, max_len: int = 200) -> str:
    """One line of plain text."""
    line = re.sub(r"[^\w ./:@+=,#()%-]+", " ", str(text or ""))
    line = re.sub(r" {2,}", " ", line).strip()
    return line if len(line) <= max_len else line[: max_len - 3] + "..."


def _scope_argument(info: dict) -> str:
    """How to name the scope in a command: by its key, or by its file when the key is no plain word."""
    key = info.get("scope_key") or ""
    if key and sanitize_message_token(key, 1000) == key:
        return key
    return "file:" + os.path.basename(info.get("breaker_file") or "")


def _script(name: str) -> str:
    import shlex

    return shlex.quote(os.path.join(SCRIPT_DIR, name))


def _resolve_commands(info: dict) -> list[str]:
    """What resolves a breaker, best first. The last one is a decision of the user."""
    scope = _scope_argument(info)
    flag = {"branch": "-B ", "slice": "-S ", "session": "-r "}.get(scope.partition(":")[0])
    target = " " + flag + scope.partition(":")[2] if flag else ""
    action = info.get("required_action")
    commands = []
    if action in ("implement", "architect"):
        commands.append("%s %s%s -C <worktree> -p <prompt.md> -o <outdir>" % (_script("claude-run.sh"), action, target))
    elif action == "doctor":
        commands.append(_script("doctor.sh"))
    commands.append("%s override --scope %s --reason <why>" % (_script("circuit-breaker.py"), scope))
    return commands


_NEXT_STEP = {
    "implement": "Stop patching and reviewing this scope. Hand all open findings to one implement run",
    "architect": "Stop patching, implementing and reviewing this scope. Have the architect redesign it, "
    "with the refuted patches and their counterexamples",
    "doctor": "The Claude CLI ran another model or changed a read-only tree. Start no role until doctor.sh passes",
}


def format_breaker_directive(info: dict) -> str:
    """The instruction for a stored breaker: an info of this module, or a dict that holds one as `breaker`."""
    if isinstance(info.get("breaker"), dict):
        info = dict(info, **info["breaker"])  # it may be stored under another scope than the one asked for
    action = info.get("required_action")
    head = "CIRCUIT_BREAKER_%s scope=%s rule=%s required_action=%s round=%s open_blocking=%s" % (
        "DIRECTIVE" if info.get("level") == "directive" else "OPEN",
        sanitize_message_token(info.get("scope_key")),
        sanitize_message_token(info.get("rule")),
        action or "none",
        info.get("round") or 0,
        info.get("open_blocking") or 0,
    )
    commands = _resolve_commands(info)
    lines = [head, "Reason: " + _sanitize_text(info.get("reason"))]
    if len(commands) > 1:
        lines.append("Next: %s: %s" % (_NEXT_STEP[action], commands[0]))
    else:
        lines.append("Next: the stored state cannot be evaluated, so no run may start. Report it to the user.")
    lines.append("Only when the user explicitly decides to waive it: " + commands[-1])
    return "\n".join(lines)


def format_routing_directive(info: dict) -> str:
    """The instruction for a T3/T4 slice without an implement run: an inspect_scope() result or a guard info."""
    nested = info.get("slice") if isinstance(info.get("slice"), dict) else {}
    slice_id = info.get("slice_id") or nested.get("slice_id")
    lines = [
        "CIRCUIT_BREAKER_GUARD scope=%s rule=tier_routing required_action=implement slice=%s tier=%s"
        % (
            sanitize_message_token(info.get("scope_key")),
            sanitize_message_token(slice_id),
            sanitize_message_token(info.get("tier") or nested.get("tier")),
        )
    ]
    if info.get("reason"):
        lines.append("Reason: " + _sanitize_text(info["reason"]))
    commands = _resolve_commands(dict(info, required_action="implement"))
    lines.append(
        "Next: leave the production code of a T3/T4 slice to an implement run (tests, docs and build files need none): "
        + commands[0]
    )
    waive = "%s --slice %s" % (commands[-1], sanitize_message_token(slice_id))
    lines.append("Only when the user explicitly decides to waive it: " + waive)
    return "\n".join(lines)


def _refusal_message(state: str, info: dict) -> str:
    if state != "GUARD":
        return format_breaker_directive(info)
    if info["rule"] == "tier_routing":
        return format_routing_directive(info)
    return "\n".join(
        [
            "CIRCUIT_BREAKER_GUARD scope=%s rule=%s required_action=verify round=%s"
            % (sanitize_message_token(info["scope_key"]), info["rule"], info["round"]),
            "Reason: " + _sanitize_text(info["reason"]),
            "Next: run the gates on it: %s test -- <gate command>, or start a review." % _script("circuit-breaker.py"),
        ]
    )


# --------------------------------------------------------------------------------------------------
# Helpers for hooks
# --------------------------------------------------------------------------------------------------


def inspect_scope(
    gitdir: str,
    branch: str = "",
    slice_id: str = "",
    cwd: str | None = None,
    record_touch: bool = False,
    lock_timeout: float = 1.0,
) -> dict:
    """What applies to a branch or slice right now. With `cwd`, the branch that is checked out there comes first.

    Keys: scope_key, breaker_file, state (CLOSED, OPEN), blocking, corrupt, breaker (the strictest one, or
    None), rule, required_action, level, round, open_blocking, reason, cycle_id, implement, tests, slice
    ({slice_id, tier, routed, closed, live_tier, test_paths, file} or None), routing_required, warnings.
    With `record_touch` a slice that needs routing is snapshotted, so that its tier cannot be lowered any more.
    """
    run = _resolve_run(gitdir, branch, slice_id, "", cwd or "")
    view = _view(gitdir, run, alias_fallback=True)
    st, info = view["state"], _strictest(view["infos"])
    if record_touch and routing_required(view["active"]):
        record_guard_touch(gitdir, run["branch"], view["active"], lock_timeout)
    result = {
        "scope_key": view["scope_key"],
        "breaker_file": view["path"],
        "state": "OPEN" if info else "CLOSED",
        "blocking": bool(info and info["level"] == "block"),
        "corrupt": bool(info and info["corrupt"]),
        "breaker": info,
        "round": len(st["rounds"]) if st else 0,
        "cycle_id": st["cycle_id"] if st else 1,
        "implement": st["implement"] if st else _fresh_implement(),
        "tests": st["tests"] if st else _fresh_tests(),
        "slice": view["active"],
        "routing_required": routing_required(view["active"]),
        "warnings": view["warnings"],
    }
    for field in ("rule", "required_action", "level", "open_blocking", "reason"):
        result[field] = info[field] if info else None
    return result


def record_guard_touch(gitdir: str, branch: str, slice_info: dict, lock_timeout: float = 1.0) -> dict | None:
    """Snapshot a slice (the `slice` of inspect_scope) at its first touch by a hook that denies an edit.

    Returns its stored entry {tier, routed, closed}, or None when there is nothing to store or no way to.
    """
    branch = norm_branch(branch)
    if _is_synthetic() or not slice_info or not (branch or slice_info.get("slice_id")):
        return None
    run = _run(branch, slice_info["slice_id"])
    try:
        with _Lock(gitdir, lock_timeout):
            view = _view(gitdir, run, alias_fallback=True)
            st = view["state"]
            if st is None:
                return None
            sid = slice_info["slice_id"]
            if view["active"] is None or view["active"]["slice_id"] != sid:
                live = dict(slice_info, tier=slice_info.get("live_tier") or slice_info.get("tier") or "")
                _touch_slice(st, live, gitdir, view["branches"], set_current=not _locked_slice(st))
            if json.dumps(st) != view["loaded"]:
                _save_state(view["path"], st, json.loads(view["loaded"])["seq"])
            return st["slices"][sid]
    except StateUnavailable:
        return None


_TEST_CLASS_REASONS = frozenset({"test_paths", "jvm_test_source_set", "test_directory", "test_name"})


def _is_non_test_worktree_path(rel: str, root: str, gitdir: str | None, test_paths: list[str] | None) -> bool:
    _, reason = classify_path(rel, root, gitdir, None, test_paths)
    return reason not in _TEST_CLASS_REASONS


def _non_test_worktree_fingerprint(
    cwd: str, gitdir: str | None = None, test_paths: list[str] | None = None
) -> tuple[str, str, str]:
    """(HEAD, repo_root, sha256 of uncommitted non-test files). Never the same twice when git cannot tell."""
    import hashlib

    head = _git_line(cwd, "rev-parse", "--verify", "--quiet", "HEAD")
    root = _git_line(cwd, "rev-parse", "--show-toplevel")
    status = _git(root, "status", "--porcelain=v1", "--no-renames", "-z", "-uall") if root else None
    if status is None:
        return head, root, "unknown-%d" % time.time_ns()
    digest = hashlib.sha256()
    non_test_dirty: list[tuple[bytes, bytes]] = []
    for item in status.split(b"\0"):
        if len(item) < 4:
            continue
        code = item[:2]
        raw_rel = item[3:]
        rel = raw_rel.decode("utf-8", "surrogateescape")
        if not _is_non_test_worktree_path(rel, root, gitdir, test_paths):
            continue
        non_test_dirty.append((code, raw_rel))
    non_test_dirty.sort()
    for code, raw_rel in non_test_dirty:
        digest.update(code + b"\0" + raw_rel + b"\0")
        full = os.path.join(os.fsencode(root), raw_rel)
        try:
            info = os.lstat(full)
            if os.path.islink(full):
                digest.update(b"L:" + os.readlink(full) + b"\0")
            elif os.path.isfile(full) and info.st_size <= 1 << 20:
                with open(full, "rb") as f:
                    digest.update(b"F:" + hashlib.sha256(f.read()).digest() + b"\0")
            else:
                digest.update(b"M:%d:%d\0" % (info.st_size, info.st_mtime_ns))
        except OSError:
            digest.update(b"X\0")
    return head, root, digest.hexdigest()


def _committed_non_test_changed(
    root: str, old_head: str, new_head: str, gitdir: str | None, test_paths: list[str] | None
) -> bool:
    if not root or not new_head or old_head == new_head:
        return False
    if not old_head:
        out = _git(root, "-c", "core.quotePath=false", "ls-tree", "-r", "-z", "--name-only", new_head)
    else:
        out = _git(root, "-c", "core.quotePath=false", "diff", "--no-renames", "--name-only", "-z", old_head, new_head)
    if out is None:
        return True
    for raw in out.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8", "surrogateescape")
        if _is_non_test_worktree_path(rel, root, gitdir, test_paths):
            return True
    return False


def record_hook_test_result(
    gitdir: str, branch: str, cwd: str, is_red: bool, lock_timeout: float = 1.0
) -> dict | None:
    """Count what a hook saw of a test command.

    The first red is free: it is the failing test one starts from. After it every red where a non-test
    file changed counts, and the second trips a directive (`neon_test_stall`), the fourth a block. A run
    without errors resets the counter, but closes nothing: a hook does not see what a pipe swallowed.
    `circuit-breaker.py test` does.

    Returns {scope_key, last, reds, baseline, counted, tripped, breaker}, or None when nothing was stored.
    """
    branch = norm_branch(branch)
    if not branch or _is_synthetic():
        return None
    try:
        with _Lock(gitdir, lock_timeout):
            view = _view(gitdir, _run(branch), alias_fallback=True)
            if view["state"] is None:
                return None
            test_paths = view["active"]["test_paths"] if view["active"] else None
            head, root, fp = _non_test_worktree_fingerprint(cwd, gitdir, test_paths) if is_red else ("", "", "")
            st = json.loads(view["loaded"])  # a test run is not work on a slice: leave the slices alone
            tests = st["tests"]
            result = {"baseline": False, "counted": False, "tripped": False}
            events = []
            if not is_red:
                tests.update(reds=0, head=None, fp=None)
                if tests["last"] == "red":
                    tests["last"] = None  # not red any more, but not proven either
            else:
                if tests["fp"] is None:
                    # The failing test that the next step starts from. It says nothing against the last one, so
                    # `last` stays what it was.
                    result["baseline"] = True
                    tests.update(reds=0, head=head, fp=fp)
                else:
                    tests["last"] = "red"
                    non_test_changed = (tests["fp"] != fp) or _committed_non_test_changed(
                        root, tests.get("head") or "", head, gitdir, test_paths
                    )
                    if non_test_changed:
                        result["counted"] = True
                        tests.update(reds=tests["reds"] + 1, head=head, fp=fp)
                        reds = tests["reds"]
                        level = "block" if reds >= RED_BLOCK else "directive" if reds >= RED_DIRECTIVE else ""
                        old = st["breaker"]
                        if level and (old is None or LEVEL_RANK[old["level"]] < LEVEL_RANK[level]):
                            rule = "neon_test_stall"
                            breaker = trip(st, rule, route(st, rule), level, "tests still red after %d fixes" % reds)
                            events.append(("trip", breaker["reason"], breaker))
                            result["tripped"] = True
            if json.dumps(st) != view["loaded"]:
                _save_state(view["path"], st, json.loads(view["loaded"])["seq"])
                events.insert(0, ("test", "red" if is_red else "no error seen", None))
            for event, reason, breaker in events:
                _log_event(gitdir, _event(event, view["scope_key"], "hook", reason, breaker, st["seq"]))
    except StateUnavailable:
        return None
    result.update(
        scope_key=view["scope_key"],
        last=tests["last"],
        reds=tests["reds"],
        breaker=_breaker_info(view["path"], view["scope_key"], st["breaker"]) if st["breaker"] else None,
    )
    return result


def check_preflight_decision(
    gitdir: str, role: str, branch: str = "", slice_id: str = "", cwd: str | None = None, base_ref: str = "",
    resume: str = "",
) -> dict:
    """What `preflight` would say now, without storing anything.

    Returns {allow, exit_code, state, tripped, rule, required_action, scope_key, breaker_file, reason, message}.
    With `tripped` it is `preflight` itself that would open the breaker: nothing is stored yet that an
    architect run or an override could resolve, so whoever asks here has to let `preflight` say no.
    """
    result = {"allow": True, "exit_code": 0, "state": "CLOSED", "tripped": False, "rule": None, "required_action": None}
    result.update(scope_key=None, breaker_file=None, reason="", message="")
    try:
        if role not in ROLES:
            raise UsageError("unknown role: " + sanitize_message_token(role))
        synthetic = _is_synthetic()
        run = _resolve_run(
            gitdir, branch, slice_id, "", cwd or "", role=role, base=base_ref, resume=resume, synthetic=synthetic
        )
        decision = _evaluate(gitdir, run, {})
    except UsageError as exc:
        result.update(allow=False, exit_code=EX_USAGE, state="UNAVAILABLE", reason=str(exc), message="ERROR: %s" % exc)
        return result
    info = decision["info"]
    result.update(state=decision["state"], tripped=decision["tripped"])
    result.update(scope_key=decision["view"]["scope_key"], breaker_file=decision["view"]["path"])
    if info is not None:
        result.update({k: info[k] for k in ("rule", "required_action", "scope_key", "breaker_file", "reason")})
    if not decision["allow"]:
        result.update(allow=False, exit_code=EX_REFUSED, message=_refusal_message(decision["state"], info))
    return result


def list_open_breakers(gitdir: str) -> list[dict]:
    """Every open breaker and corrupt file, the repository first; each with the commands that resolve it."""
    infos = [_entry_info(e) for e in [_load_repo(gitdir)] + _load_scopes(gitdir)]
    return [dict(i, state="OPEN", resolve=_resolve_commands(i)) for i in infos if i]


# --------------------------------------------------------------------------------------------------
# Other subcommands
# --------------------------------------------------------------------------------------------------


def _cli_gitdir(args) -> str:
    """The common git directory from --gitdir, --cwd or the current directory; "" outside of a repository."""
    if args.gitdir:
        if not os.path.isdir(args.gitdir):
            raise UsageError("no such directory: --gitdir %s" % args.gitdir)
        return _common_dir(args.gitdir)
    ctx = resolve_git_context(args.cwd or os.getcwd())
    return ctx["git_common_dir"] if ctx else ""


def _need_gitdir(args) -> str:
    gitdir = _cli_gitdir(args)
    if not gitdir:
        raise UsageError("not inside a git repository; pass --gitdir or --cwd")
    return gitdir


def _need_text(value: str, flag: str) -> str:
    if not value or not value.strip():
        raise UsageError("%s must not be empty" % flag)
    return value.strip()


def cmd_gate(args) -> int:
    gitdir = _cli_gitdir(args)
    if not gitdir:
        return 0
    run = _resolve_run(gitdir, args.branch, args.slice, "", args.cwd or os.getcwd(), base=args.base)
    view = _view(gitdir, run, alias_fallback=True)
    if view["ambiguous"]:
        raise UsageError("ambiguous scope; pass --branch <branch>")
    for text in view["warnings"]:
        _warn(text)
    worst = _strictest(view["infos"])
    if worst is not None and worst["level"] == "block":
        print("HOLD: circuit breaker is OPEN")
        print(format_breaker_directive(worst))
        return EX_HOLD
    # However the review came about: production code of a T3/T4 slice does not ship without its implement run.
    active = view["active"]
    why = _unrouted_change(gitdir, run, active, {})
    if why:
        print("HOLD: T3/T4 slice without an implement run")
        about = {"scope_key": view["scope_key"], "breaker_file": view["path"], "reason": why}
        print(format_routing_directive(dict(about, slice_id=active["slice_id"], tier=active["tier"])))
        return EX_HOLD
    return 0


def cmd_repo_ticket(args) -> int:
    gitdir = _cli_gitdir(args)
    entry = _load_repo(gitdir) if gitdir else None
    breaker = entry["state"]["breaker"] if entry and entry["state"] else None
    trip_seq = breaker["trip_seq"] if breaker else 0
    corrupt = bool(entry and entry["corrupt"] is not None)
    if corrupt:
        _warn("WARNING: %s is corrupt; doctor.sh cannot clear it" % entry["path"])
    if args.json:
        print(json.dumps({"open": breaker is not None or corrupt, "trip_seq": trip_seq, "corrupt": corrupt}))
    else:
        print(trip_seq)
    return 0


def cmd_doctor_passed(args) -> int:
    """Compare and clear: a doctor that started before the latest trip proves nothing about it."""
    gitdir = _cli_gitdir(args)
    if not gitdir or not os.path.lexists(_repo_path(gitdir)):
        print("NOTHING_TO_CLEAR")
        return 0
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        entry = _load_repo(gitdir)
        info = _entry_info(entry)
        if info is None:
            print("NOTHING_TO_CLEAR")
            return 0
        if info["corrupt"] or info["trip_seq"] != args.trip_seq:
            why = "state is corrupt"
            if not info["corrupt"]:
                why = "it tripped again (trip_seq %d, not %d)" % (info["trip_seq"], args.trip_seq)
            print("STILL_OPEN repo: " + why)
            _warn(format_breaker_directive(info))
            return 0
        st = entry["state"]
        loaded_seq = st["seq"]
        st["breaker"] = None
        _save_state(entry["path"], st, loaded_seq)
        _log_event(gitdir, _event("clear", "repo", "doctor", "doctor passed", info, st["seq"]))
    print("CLEARED repo")
    return 0


def cmd_status(args) -> int:
    gitdir = _cli_gitdir(args)
    rows = list_open_breakers(gitdir) if gitdir else []
    if gitdir and not args.open:
        for entry in [_load_repo(gitdir)] + _load_scopes(gitdir):
            st = entry["state"]
            if st is None or st["breaker"] is not None:
                continue
            row = {"scope_key": st["scope_key"], "breaker_file": entry["path"], "state": "CLOSED", "corrupt": False}
            if "rounds" in st:
                row.update(
                    round=len(st["rounds"]), cycle_id=st["cycle_id"], implement=st["implement"], tests=st["tests"],
                    slices=st["slices"], current_slice=st["current_slice"],
                )
            rows.append(row)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0
    for row in rows:
        scope = sanitize_message_token(row["scope_key"])
        if row["state"] == "CLOSED":
            detail = ""
            if "implement" in row:
                detail = " round=%d cycle=%d stalls=%d" % (row["round"], row["cycle_id"], row["implement"]["stalls"])
            print("CLOSED  %s%s" % (scope, detail))
            continue
        print(
            "%-7s %s rule=%s required_action=%s level=%s round=%d open_blocking=%d since=%s"
            % (
                "CORRUPT" if row["corrupt"] else "OPEN", scope, row["rule"], row["required_action"] or "none",
                row["level"], row["round"], row["open_blocking"], row["opened_at"] or "?",
            )
        )
        print("        file: %s" % row["breaker_file"])
        print("        reason: %s" % _sanitize_text(row["reason"]))
        for command in row["resolve"]:
            print("        resolve: %s" % command)
    if not rows:
        print("NO_OPEN_BREAKERS" if args.open else "NO_BREAKERS")
    return 0


def cmd_test(args) -> int:
    import subprocess

    if not args.command:
        raise UsageError("test needs a command: circuit-breaker.py test -- CMD...")
    cwd = args.cwd or os.getcwd()
    gitdir = _cli_gitdir(args)
    try:
        code = subprocess.run(args.command, cwd=cwd).returncode
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        # The gate did not run, so it says nothing about the code.
        _warn("ERROR: cannot run %s: %s" % (args.command[0], exc))
        return 127 if isinstance(exc, FileNotFoundError) else 126
    code = 128 - code if code < 0 else code
    if _is_synthetic():
        return code
    # From here on nothing may change the exit code: the caller asked for that of the command.
    try:
        run = _resolve_run(gitdir, args.branch, args.slice, "", cwd) if gitdir else _run()
        if not run["branch"] and not run["slice_id"]:
            _warn("WARNING: test result not recorded: unknown scope, pass --branch <branch>")
            return code
        with _Lock(gitdir, CLI_LOCK_TIMEOUT):
            view = _view(gitdir, run, alias_fallback=True)
            if view["state"] is None:
                raise StateUnavailable("breaker state of this scope is corrupt")
            st = json.loads(view["loaded"])
            events = [("test", "pass" if code == 0 else "red (exit %d)" % code, None)]
            if code == 0:
                st["tests"] = dict(_fresh_tests(), last="pass")
                st["implement"]["pending"] = None  # it is verified; st["fixes"] still waits for the review
                if not _is_blocking(st["breaker"]):
                    st["implement"]["stalls"] = 0
                    if st["breaker"] is not None:
                        events.append(("clear", "tests pass", st["breaker"]))
                        st["breaker"] = None
            else:
                st["tests"]["last"] = "red"
            _save_state(view["path"], st, st["seq"])
            for event, reason, breaker in events:
                _log_event(gitdir, _event(event, view["scope_key"], "cli:test", reason, breaker, st["seq"]))
    except (StateUnavailable, UsageError) as exc:
        _warn("WARNING: test result not recorded: %s" % exc)
    return code


def _scope_entry(gitdir: str, key: str) -> dict:
    """The state file that --scope names, which need not exist for a branch, slice or session."""
    key = _need_text(key, "--scope")
    if key == "repo":
        return _load_repo(gitdir)
    kind, _, value = key.partition(":")
    if kind == "file" and re.match(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\.json\Z", value):
        entry = _entry_at(_load_scopes(gitdir), os.path.join(_breakers_dir(gitdir), value))
        if entry is None:
            raise UsageError("no such breaker file: " + value)
        return entry
    if kind not in ("branch", "slice", "session") or not value.strip():
        raise UsageError("--scope must be repo, branch:<name>, slice:<id>, session:<id> or file:<name>.json")
    key = "branch:" + norm_branch(value) if kind == "branch" else key
    path = scope_path(gitdir, key)
    scopes = _load_scopes(gitdir)
    entry = _entry_at(scopes, path)
    if entry is None:
        hits = [e for e in scopes if e["state"] and key in e["state"]["aliases"]]
        entry = max(hits, key=lambda e: e["state"]["updated_at"] or "") if hits else None
    return entry or {"path": path, "state": None, "corrupt": None, "scope_key": key}


def _scope_of_slice(gitdir: str, slice_id: str, entry: dict) -> dict:
    """Where the routing of a slice is checked, and so has to be waived: in the scope of the branch it is worked on.

    `entry` is that of `slice:<id>`, which holds breakers of the slice, but seldom the slice itself.
    """

    def unrouted(e: dict) -> bool:
        return e["state"] is not None and not e["state"]["slices"].get(slice_id, {"routed": True}).get("routed")

    if unrouted(entry):
        return entry
    live = [s for s in load_slices(gitdir)[0] if s["slice_id"] == slice_id and s["branch"]]
    named = _scope_entry(gitdir, "branch:" + max(live, key=lambda s: s["mtime_ns"])["branch"]) if live else entry
    if unrouted(named):
        return named
    touched = [e for e in _load_scopes(gitdir) if unrouted(e)]  # before its file was deleted or moved to `named`
    return max(touched, key=lambda e: e["state"]["updated_at"] or "") if touched else named


def cmd_arm(args) -> int:
    gitdir = _need_gitdir(args)
    reason = _need_text(args.reason, "--reason")
    if args.scope == "repo":
        raise UsageError("the repository breaker is armed by claude-run.sh and cleared by doctor.sh")
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        entry = _scope_entry(gitdir, args.scope)
        if entry["corrupt"] is not None:
            raise StateUnavailable("breaker state is corrupt and blocks already: %s" % entry["path"])
        st = entry["state"] or _new_scope_state(entry["scope_key"])
        loaded_seq = st["seq"]
        breaker = trip(st, "manual", args.action, args.level, reason)
        _save_state(entry["path"], st, loaded_seq)
        _log_event(gitdir, _event("arm", st["scope_key"], "cli:arm", reason, breaker, st["seq"]))
    print("ARMED %s required_action=%s level=%s" % (st["scope_key"], breaker["required_action"], breaker["level"]))
    return 0


def cmd_override(args) -> int:
    """Waive one thing: the open breaker, else the corrupt file, else the routing of an active T3/T4 slice.

    The event comes first: what cannot be put on record is not waived.
    """
    reason = _need_text(args.reason, "--reason")
    gitdir = _need_gitdir(args)
    kind, _, value = args.scope.strip().partition(":")
    slice_id = args.slice or (value.strip() if kind == "slice" else "")

    def record(scope_key: str, info: dict, seq: int) -> None:
        _log_event(gitdir, _event("override", scope_key, "cli:override", reason, info, seq), must=True)

    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        entry = _scope_entry(gitdir, args.scope)
        info, st, key = _entry_info(entry), entry["state"], entry["scope_key"]
        if info is not None and info["corrupt"]:
            record(key, info, 0)
            aside = "%s.corrupt.%s" % (entry["path"], time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
            if os.path.lexists(aside):
                aside += "-%d" % time.time_ns()
            try:
                os.replace(entry["path"], aside)
            except OSError as exc:
                raise StateUnavailable("cannot move the corrupt state aside: %s" % exc)
            print("OVERRIDDEN %s: corrupt state moved to %s" % (sanitize_message_token(key), aside))
            return 0
        if info is not None:
            record(key, info, st["seq"] + 1)
            loaded_seq = st["seq"]
            st["breaker"] = None  # the counters stay: the next blocked review trips again
            _save_state(entry["path"], st, loaded_seq)
            print("OVERRIDDEN %s: %s cleared" % (sanitize_message_token(key), info["rule"]))
            return 0
        if key != "repo":
            if kind == "slice":
                entry = _scope_of_slice(gitdir, slice_id, entry)
                st, key = entry["state"], entry["scope_key"]
                if entry["corrupt"] is not None:
                    raise StateUnavailable("breaker state of %s is corrupt: %s" % (sanitize_message_token(key), entry["path"]))
            st = st or _new_scope_state(key)
            loaded_seq = st["seq"]
            branches = {a[len("branch:") :] for a in st["aliases"] if a.startswith("branch:")}
            live = load_slices(gitdir)[0]
            if slice_id:  # this one and no other, even while another slice holds the scope and goes on holding it
                found = _live_slice(live, branches, slice_id) or _stored_slice(st, slice_id)
            else:
                found = select_active_slice(st, live, branches)
            held = _locked_slice(st) not in ("", found["slice_id"]) if found else False
            active = _touch_slice(st, found, gitdir, branches, set_current=not held) if found else None
            if routing_required(active):
                waived = {"rule": "tier_routing", "required_action": "implement", "round": len(st["rounds"])}
                record(key, waived, st["seq"] + 1)
                st["slices"][active["slice_id"]]["routed"] = "waived"
                _save_state(entry["path"], st, loaded_seq)
                names = (sanitize_message_token(key), sanitize_message_token(active["slice_id"]))
                print("OVERRIDDEN %s: slice %s may go without implement" % names)
                return 0
    _warn("ERROR: nothing to override in scope %s: no open breaker and no unrouted T3/T4 slice" % sanitize_message_token(key))
    return EX_ERROR


def cmd_main_broken(args) -> int:
    gitdir = _need_gitdir(args)
    path = _collab(gitdir, "main-broken.json")
    try:
        old = json.loads(_read_text(path) or "null")
    except ValueError:
        old = None
    old = old if isinstance(old, dict) else {}
    info = {"rule": "main_broken"}
    if args.main_broken_command == "arm":
        row = {
            "base": norm_branch(_need_text(args.base, "--base")),
            "sha": _need_text(args.sha, "--sha"),
            "symptom": _need_text(args.symptom, "--symptom"),
            "owner": _need_text(args.owner, "--owner"),
            "armed_at": _now(),
        }
        with _Lock(gitdir, CLI_LOCK_TIMEOUT):
            try:
                atomic_write_json(path, row)
            except OSError as exc:
                raise StateUnavailable("cannot write %s: %s" % (path, exc))
            _log_event(gitdir, _event("arm", "base:" + row["base"], "cli:main-broken", row["symptom"], info))
        print("ARMED main-broken base=%s sha=%s owner=%s" % (row["base"], row["sha"], row["owner"]))
        if old:
            print("REPLACED sha=%s owner=%s" % (sanitize_message_token(old.get("sha")), sanitize_message_token(old.get("owner"))))
        return 0
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        try:
            os.unlink(path)
        except FileNotFoundError:
            print("NOT_ARMED main-broken")
            return 0
        except OSError as exc:
            raise StateUnavailable("cannot remove %s: %s" % (path, exc))
        _log_event(gitdir, _event("clear", "base:" + norm_branch(old.get("base")), "cli:main-broken", args.reason, info))
    print("CLEARED main-broken")
    return 0


# --------------------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------------------


def _parser():
    import argparse

    class Parser(argparse.ArgumentParser):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, allow_abbrev=False, **kwargs)

        def error(self, message: str) -> None:
            self.print_usage(sys.stderr)
            self.exit(EX_USAGE, "ERROR: %s\n" % message)

    parser = Parser(
        prog="circuit-breaker.py",
        description="Circuit breaker and T3/T4 routing guard of claude-run.sh.",
        epilog="Exit codes: 0 allowed, 64 usage or ambiguous scope, 75 HOLD (gate), 76 refused or tripped, 1 internal error.",
    )
    commands = parser.add_subparsers(dest="command_name", metavar="COMMAND", required=True)

    def add(name: str, handler, text: str, scope: bool = False):
        p = commands.add_parser(name, help=text, description=text)
        p.set_defaults(handler=handler)
        p.add_argument("--gitdir", default="", help="common git directory (default: that of --cwd)")
        p.add_argument("--cwd", default="", help="worktree to work on (default: current directory)")
        if scope:
            p.add_argument("--branch", default="", help="branch of the scope (default: the one checked out)")
            p.add_argument("--slice", default="", help="slice id")
        return p

    p = add("preflight", cmd_preflight, "Decide before a run whether the role may start.", scope=True)
    p.add_argument("--role", required=True, choices=ROLES)
    for flag, text in (
        ("--slice-file", "slice.json that the run claims"),
        ("--tier", "tier label for the receipt"),
        ("--base", "base to diff against"),
        ("--resume", "session that is resumed"),
        ("--session-id", "session that is started"),
        ("--model", "model label for the receipt"),
        ("--effort", "effort label for the receipt"),
    ):
        p.add_argument(flag, default="", help=text)
    p.add_argument("--ticket", required=True, help="written when the run may start; `record` needs it")
    p.add_argument("--receipt", required=True, help="receipt.json, written when the run is refused")

    p = commands.add_parser("record", help="Feed the outcome of a run back.", description="Feed the outcome of a run back.")
    p.set_defaults(handler=cmd_record)
    p.add_argument("--ticket", required=True, help="what preflight wrote")
    p.add_argument("--subject", required=True, help="reviewed tree, with a fingerprint when it was dirty")
    p.add_argument("--receipt", required=True, help="receipt.json, which gets the field circuit_breaker")
    p.add_argument("--raw", default="", help="raw.json with the structured output")

    p = add("gate", cmd_gate, "Exit 75 while a blocking breaker or the T3/T4 guard applies to the branch.", scope=True)
    p.add_argument("--base", default="", help="base to diff against")
    p = add("repo-ticket", cmd_repo_ticket, "Print the trip_seq of the open repository breaker, or 0.")
    p.add_argument("--json", action="store_true")
    p = add("doctor-passed", cmd_doctor_passed, "Clear the repository breaker if it has not tripped again since.")
    p.add_argument("--trip-seq", type=int, required=True, help="what repo-ticket printed before the doctor ran")
    p = add("status", cmd_status, "List breakers, corrupt files and what resolves them.")
    p.add_argument("--open", action="store_true", help="only what is open or corrupt")
    p.add_argument("--json", action="store_true")
    p = add("test", cmd_test, "Run a gate command, record pass or red, and exit with its code.", scope=True)
    p.usage = "circuit-breaker.py test [--gitdir GITDIR] [--cwd CWD] [--branch BRANCH] [--slice SLICE] -- CMD..."
    p = add("arm", cmd_arm, "Open a breaker by hand.")
    p.add_argument("--scope", required=True, help="branch:<name>, slice:<id>, session:<id> or file:<name>.json")
    p.add_argument("--action", required=True, choices=("implement", "architect"))
    p.add_argument("--level", default="block", choices=("block", "directive"))
    p.add_argument("--reason", required=True)
    p = add("override", cmd_override, "Waive a breaker, a corrupt file or the routing of a slice; a decision of the user.")
    p.add_argument("--scope", required=True, help="repo, branch:<name>, slice:<id>, session:<id> or file:<name>.json")
    p.add_argument("--reason", required=True)
    p.add_argument("--slice", default="", help="slice to waive, when no breaker is open")

    p = commands.add_parser("main-broken", help="Mark a base branch as broken, or as mended.")
    nested = p.add_subparsers(dest="main_broken_command", metavar="arm|clear", required=True)
    for name in ("arm", "clear"):
        q = nested.add_parser(name)
        q.set_defaults(handler=cmd_main_broken)
        q.add_argument("--gitdir", default="")
        q.add_argument("--cwd", default="")
        if name == "arm":
            for flag in ("--base", "--sha", "--symptom", "--owner"):
                q.add_argument(flag, required=True)
        else:
            q.add_argument("--reason", default="")
    return parser


def main(argv: list[str]) -> int:
    command: list[str] = []
    if argv[:1] == ["test"] and "--" in argv:
        split = argv.index("--")
        argv, command = argv[:split], argv[split + 1 :]
    args = _parser().parse_args(argv)
    args.command = command
    try:
        return args.handler(args)
    except UsageError as exc:
        _warn("ERROR: %s" % exc)
        return EX_USAGE
    except (StateUnavailable, OSError) as exc:
        _warn("ERROR: circuit breaker unavailable: %s" % exc)
        return EX_ERROR


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
