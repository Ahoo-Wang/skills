#!/usr/bin/env python3
"""Shared slice.json validator, working-tree snapshotter, and path-scope checker.

circuit-breaker.py loads this file by its path for the patterns, the tiers and the acceptance gates of a slice.

Exit codes:
  0  - valid / in scope
  2  - scope violation (forbidden path or outside allowed_paths)
  64 - invalid CLI usage or invalid/malformed slice.json
  1  - internal error (e.g. unreadable baseline or git failure)
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin

import hashlib
import json
import os
import re
import stat
import subprocess

USAGE = """Usage: slice-check.py <command> ...

  validate [--strict] SLICE                      check a slice contract; --strict requires slice_id, branch, tier, and non-empty acceptance_gates for T3/T4
  check-stdin SLICE                              check NUL-separated paths from stdin against the paths of a slice
  check-union SLICE [SLICE ...]                  the same against all slices of a branch: forbidden by none, allowed by one of them
  snapshot CWD SLICE OUT                         write the state of the working tree to OUT
  check-run CWD BEFORE BEFORE_HEAD SLICE         check what changed since that snapshot
  fingerprint CWD                                print one SHA-256 of HEAD and of all that is not committed on top of it
"""

# An untracked file that is larger stands in a fingerprint with its size and time alone.
MAX_HASHED_BYTES = 64 * 1024 * 1024


def norm_git_path(p: str) -> str:
    while p.startswith("./"):
        p = p[2:]
    if p == ".":
        return ""
    return p.rstrip("/")


def norm_pattern(raw: str) -> tuple[str, bool]:
    """Normalize a slice pattern; returns (normalized_pattern, had_trailing_slash).

    Rejects bare '/', empty strings, or any '..' path segment with ValueError.
    """
    if not isinstance(raw, str) or raw.strip() == "":
        raise ValueError("pattern must be a non-empty string")
    if raw == "/":
        raise ValueError("bare '/' is not allowed; use '**' or '.' for repository root")
    had_trailing = raw.endswith("/")
    p = raw[1:] if raw.startswith("/") else raw
    # Collapse repeated '/' and '/./' segments without rewriting backslashes.
    parts: list[str] = []
    for seg in p.split("/"):
        if seg == "" or seg == ".":
            continue
        if seg == "..":
            raise ValueError(f"parent traversal '..' is not allowed in pattern: {raw!r}")
        parts.append(seg)
    if not parts:
        if raw.startswith("/"):
            raise ValueError(f"root-only slash pattern {raw!r} is not allowed; use '**' or '.' for repository root")
        return "", True
    return "/".join(parts), had_trailing


def compile_char_class(cls: str) -> str | None:
    """Translate a glob [...] body into a warning-free regex character class body,
    or return None if it contains an invalid range (e.g. [post-id], [a---b]).
    """
    neg = ""
    k = 0
    if cls.startswith(("!", "^")):
        neg = "^"
        k = 1
    parts: list[str] = []
    n = len(cls)
    while k < n:
        if k + 2 < n and cls[k + 1] == "-":
            lo, hi = cls[k], cls[k + 2]
            if ord(lo) > ord(hi):
                return None
            parts.append(re.escape(lo) + "-" + re.escape(hi))
            k += 3
        else:
            parts.append(re.escape(cls[k]))
            k += 1
    if not parts:
        return None
    return neg + "".join(parts)


def glob_to_re(pat: str, match_descendants: bool) -> re.Pattern[str]:
    i, n, out = 0, len(pat), ["\\A"]
    while i < n:
        c = pat[i]
        if c == "*":
            if i + 1 < n and pat[i + 1] == "*":
                if i + 2 < n and pat[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = i + 1
            if j < n and pat[j] in ("!", "^"):
                j += 1
            if j < n and pat[j] == "]":
                j += 1
            while j < n and pat[j] != "]":
                j += 1
            if j >= n:
                out.append("\\[")
                i += 1
            else:
                cls = pat[i + 1 : j]
                # Translate glob [...] with explicit single-char / lo-hi range parsing so valid POSIX ranges
                # (e.g. [--0], [+--], [!--0]) match accurately without Python FutureWarning on [[...slug]],
                # while invalid ranges (e.g. [post-id], [a---b]) fall back to literal '[' without over-matching.
                cls_safe = compile_char_class(cls)
                if cls_safe is None:
                    out.append("\\[")
                    i += 1
                else:
                    try:
                        re.compile("[" + cls_safe + "]", re.DOTALL)
                        out.append("(?:" + "[" + cls_safe + "]" + "|" + re.escape(pat[i : j + 1]) + ")")
                        i = j + 1
                    except re.error:
                        out.append("\\[")
                        i += 1
        else:
            out.append(re.escape(c))
            i += 1
    out.append("(?:/.*)?\\Z" if match_descendants else "\\Z")
    return re.compile("".join(out), re.DOTALL)


class CompiledPattern:
    def __init__(self, raw: str, is_forbidden: bool) -> None:
        self.pat, had_trailing = norm_pattern(raw)
        self.has_glob = any(ch in self.pat for ch in ("*", "?", "["))
        # Forbidden globs and explicit directory globs (trailing '/') always match descendants;
        # allowed globs without a trailing '/' match the exact path (so 'src/*' does not widen to '**').
        self.descends = is_forbidden or had_trailing  # claim-check.py asks for this as well
        self.regex = glob_to_re(self.pat, self.descends) if (self.pat and self.has_glob) else None

    def matches(self, path: str) -> bool:
        if self.pat == "":
            return True
        # Literal match FIRST (exact path or directory prefix), handling literal brackets like app/[post-id]/page.tsx.
        if path == self.pat or path.startswith(self.pat + "/"):
            return True
        if self.regex is not None:
            return self.regex.match(path) is not None
        return False


# What a slice contract may hold besides its paths. Any other tier counts as T4-high-risk where it is enforced.
TIERS = {"T1-trivial": 1, "T2-localized": 2, "T3-cross-file": 3, "T4-high-risk": 4}
SLICE_ID_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,99}\Z")
GATE_ID_RE = re.compile(r"\A[a-z0-9][a-z0-9._-]{0,63}\Z")
SHELL_SYNTAX = set("|&;<>()`$*?[]{}~#!" + "\n\r\\")
ASSIGNMENT_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*=")


def gate_digest(argv: list[str]) -> str:
    """The identity of a gate command: evidence of another command proves nothing about this one."""
    text = json.dumps(argv, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def split_command(text: str) -> list[str] | None:
    """The argv of a plain command line, or None when it needs a shell or is no command at all."""
    import shlex

    if SHELL_SYNTAX & set(text):
        return None
    try:
        argv = shlex.split(text)
    except ValueError:
        return None
    if argv and ASSIGNMENT_RE.match(argv[0]):
        if all(ASSIGNMENT_RE.match(word) for word in argv):
            return None  # `env A=1` without a command passes whatever the code does
        argv = ["env"] + argv
    return argv if argv and argv[0].strip() else None


def legacy_gate(text: str) -> dict:
    """A gate that is written as a plain string. Its `argv` is None when only a shell could run it."""
    text = text.strip()
    digest = hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()
    return {"id": "legacy-" + digest[:12], "argv": split_command(text), "legacy": True}


def parse_gates(data: dict) -> list[dict]:
    """The acceptance gates of a slice as [{id, argv, legacy}]; raises ValueError on a malformed one."""
    raw = data.get("acceptance_gates")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("acceptance_gates must be an array")
    gates = []
    for n, item in enumerate(raw):
        where = "acceptance_gates[%d]" % n
        if isinstance(item, str):
            if not item.strip():
                raise ValueError(where + " must not be blank")
            gate = legacy_gate(item)
        else:
            if not isinstance(item, dict) or set(item) != {"id", "argv"}:
                raise ValueError(where + " must be an object with exactly the keys id and argv")
            gid, argv = item["id"], item["argv"]
            if not isinstance(gid, str) or not GATE_ID_RE.match(gid):
                raise ValueError(where + ".id must match [a-z0-9][a-z0-9._-]{0,63}")
            if gid.startswith("legacy-"):
                raise ValueError(where + ".id must not start with legacy-, which names plain strings")
            if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv) or not argv[0].strip():
                raise ValueError(where + ".argv must be a non-empty array of non-empty strings")
            gate = {"id": gid, "argv": list(argv), "legacy": False}
        if any("\0" in word for word in gate["argv"] or []):
            raise ValueError(where + " must not hold a NUL character")
        gate_digest(gate["argv"] or [])  # raises on text that cannot be encoded, before anything relies on it
        gates.append(gate)
    ids = [g["id"] for g in gates]
    twice = sorted({i for i in ids if ids.count(i) > 1})
    if twice:
        raise ValueError("acceptance_gates ids must be unique: " + ", ".join(twice))
    return gates


def check_contract(data: dict, strict: bool = False) -> list[str]:
    """What load_slice() does not look at: identity, tier, gates and test paths.

    Returns warnings, and raises ValueError on what is malformed. With `strict` every field that identifies
    the slice has to be there as well, and a gate when it is T3 or T4.
    """
    warnings: list[str] = []
    for key in ("slice_id", "branch"):
        if key not in data:
            if strict:
                raise ValueError(key + " is required")
            continue
        if not isinstance(data[key], str):
            raise ValueError(key + " must be a string")
        if not data[key].strip() and (strict or key == "slice_id"):
            raise ValueError(key + " must not be empty")
    if strict and not SLICE_ID_RE.match(data["slice_id"]):
        raise ValueError("slice_id must match [A-Za-z0-9][A-Za-z0-9._-]{0,99}")
    if "tier" not in data:
        if strict:
            raise ValueError("tier is required")
        warnings.append("tier is missing: the slice is treated as T4-high-risk")
    elif not isinstance(data["tier"], str) or data["tier"] not in TIERS:
        raise ValueError("tier must be one of " + ", ".join(TIERS))
    gates = parse_gates(data)
    rank = TIERS[data["tier"]] if "tier" in data else 4
    if rank >= 3 and not gates:
        if strict:
            raise ValueError("acceptance_gates must be non-empty for %s" % data.get("tier", "T4-high-risk"))
        warnings.append("acceptance_gates is empty; T3/T4 slices require at least one acceptance gate to ship")
    legacy = [g["id"] for g in gates if g["legacy"]]
    if legacy:
        warnings.append("acceptance_gates holds plain strings; write them as {id, argv} (now %s)" % ", ".join(legacy))
    test_paths = data.get("test_paths")
    if test_paths is not None:
        if not isinstance(test_paths, list):
            raise ValueError("test_paths must be an array of non-empty strings")
        for raw in test_paths:
            norm_pattern(raw)
    if "requires_architect" in data and not isinstance(data["requires_architect"], bool):
        raise ValueError("requires_architect must be a boolean")
    return warnings


def load_slice(slice_path: str) -> tuple[list[CompiledPattern], list[CompiledPattern]]:
    return load_slice_file(slice_path)[1:]


def load_slice_file(slice_path: str) -> tuple[dict, list[CompiledPattern], list[CompiledPattern]]:
    """(content, allowed patterns, forbidden patterns); exits with 64 when the file cannot be used."""
    try:
        with open(slice_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as exc:
        sys.stderr.write(f"ERROR: invalid slice file ({slice_path}): {exc}\n")
        sys.exit(64)

    if not isinstance(data, dict):
        sys.stderr.write(f"ERROR: invalid slice file ({slice_path}): root must be a JSON object\n")
        sys.exit(64)

    if "allowed_paths" not in data:
        sys.stderr.write(f"ERROR: invalid slice file ({slice_path}): allowed_paths is required (use [\"**\"] for unrestricted)\n")
        sys.exit(64)

    raw_allowed = data["allowed_paths"]
    if not isinstance(raw_allowed, list) or len(raw_allowed) == 0:
        sys.stderr.write(f"ERROR: invalid slice file ({slice_path}): allowed_paths must be a non-empty array of non-empty strings\n")
        sys.exit(64)

    raw_forbidden = data.get("forbidden_paths")
    if raw_forbidden is None:
        raw_forbidden = []
    elif not isinstance(raw_forbidden, list):
        sys.stderr.write(f"ERROR: invalid slice file ({slice_path}): forbidden_paths must be an array of non-empty strings\n")
        sys.exit(64)

    try:
        allowed = [CompiledPattern(x, is_forbidden=False) for x in raw_allowed]
        forbidden = [CompiledPattern(x, is_forbidden=True) for x in raw_forbidden]
    except Exception as exc:
        sys.stderr.write(f"ERROR: invalid slice file ({slice_path}): {exc}\n")
        sys.exit(64)

    return data, allowed, forbidden


def validate(args: list[str]) -> int:
    paths = [a for a in args if a != "--strict"]
    strict = len(paths) < len(args)
    if len(paths) != 1 or len(args) > 2 or paths[0].startswith("--"):
        sys.stderr.write(USAGE)
        return 64
    path = paths[0]
    data = load_slice_file(path)[0]
    try:
        warnings = check_contract(data, strict=strict)
    except ValueError as exc:
        sys.stderr.write(f"ERROR: invalid slice file ({path}): {exc}\n")
        return 64
    for text in warnings:
        sys.stderr.write(f"WARNING: slice file {path}: {text}\n")
    return 0


def check_paths(paths: list[str], allowed: list[CompiledPattern], forbidden: list[CompiledPattern]) -> list[str]:
    violations: list[str] = []
    for raw_p in sorted(set(paths)):
        p = norm_git_path(raw_p)
        if any(pat.matches(p) for pat in forbidden):
            violations.append(f"FORBIDDEN_PATH: {p}")
        elif not any(pat.matches(p) for pat in allowed):
            violations.append(f"OUTSIDE_ALLOWED_PATHS: {p}")
    return violations


def _slice_label(data: dict, path: str) -> str:
    """How a message names a slice: by its id and file, or by its file alone."""
    sid = data.get("slice_id")
    return f"{sid} ({path})" if isinstance(sid, str) and sid else path


def check_union(paths: list[str], slices: list[tuple[str, list[CompiledPattern], list[CompiledPattern]]]) -> list[str]:
    """As check_paths(), for several slices as (label, allowed, forbidden): what one allows, any other may forbid."""
    labels = ", ".join(label for label, _, _ in slices)
    violations: list[str] = []
    for p in sorted({norm_git_path(raw_p) for raw_p in paths}):
        forbidding = [label for label, _, forbidden in slices if any(pat.matches(p) for pat in forbidden)]
        if forbidding:
            violations.append(f"FORBIDDEN_PATH: {p} (slice {forbidding[0]})")
        elif not any(pat.matches(p) for _, allowed, _ in slices for pat in allowed):
            violations.append(f"OUTSIDE_ALLOWED_PATHS: {p} (slices: {labels})")
    return violations


def read_stdin_paths() -> list[str]:
    return [x.decode("utf-8", "surrogateescape") for x in sys.stdin.buffer.read().split(b"\0") if x]


def git_toplevel(cwd: str) -> str:
    return subprocess.check_output(
        ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
        stderr=subprocess.PIPE,
    ).decode("utf-8", "surrogateescape").strip()


def hash_path(repo_root: str, rel: str, code: str) -> str:
    full = os.path.join(repo_root, rel)
    if os.path.islink(full):
        return f"link:{code}:{os.readlink(full)}"
    if os.path.isfile(full):
        h = hashlib.sha256()
        with open(full, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return f"file:{code}:{h.hexdigest()}"
    if os.path.isdir(full):
        return f"dir:{code}"
    return f"missing:{code}"


def snapshot_repo(cwd: str, forbidden: list[CompiledPattern]) -> dict[str, str]:
    repo_root = git_toplevel(cwd)
    res: dict[str, str] = {}

    def scan(extra_args: list[str], only_forbidden: bool) -> None:
        out = subprocess.check_output(
            ["git", "-C", repo_root, "-c", "core.quotePath=false", "status", "--porcelain=v1", "-z", "-uall", "--ignore-submodules=none"]
            + extra_args
        )
        tokens = out.split(b"\0")
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            i += 1
            if not tok:
                continue
            code = tok[:2].decode("ascii", "replace")
            rel = tok[3:].decode("utf-8", "surrogateescape")
            paths = [rel]
            if code[0] in ("R", "C") or code[1] in ("R", "C"):
                if i < len(tokens) and tokens[i]:
                    paths.append(tokens[i].decode("utf-8", "surrogateescape"))
                    i += 1
            for p in paths:
                np = norm_git_path(p)
                if only_forbidden and not any(pat.matches(np) for pat in forbidden):
                    continue
                res[np] = hash_path(repo_root, p, code)

    scan([], only_forbidden=False)
    if forbidden:
        # `--ignored=traditional` with `-uall` lists individual files inside gitignored directories
        # (e.g. `secrets/prod.env`), while filtering to forbidden_paths avoids hashing build output.
        scan(["--ignored=traditional"], only_forbidden=True)
    return res


def head_commit(repo_root: str) -> str:
    """The commit that is checked out, "" before the first one; raises RuntimeError when git cannot tell."""

    def ask(*args: str) -> tuple[int, str]:
        proc = subprocess.run(["git", "-C", repo_root, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        return proc.returncode, proc.stdout.decode("utf-8", "surrogateescape").strip()

    code, sha = ask("rev-parse", "--verify", "--quiet", "HEAD")
    if code == 0 and sha:
        return sha
    ref = ask("symbolic-ref", "-q", "HEAD")[1]
    if not ref or ask("show-ref", "--verify", "--quiet", ref)[0] == 0:
        raise RuntimeError("HEAD cannot be resolved, and is no branch without a commit either")
    return ""


def untracked_paths(status: bytes) -> list[bytes]:
    """The untracked files in the output of `git status --porcelain=v2 -z`, sorted."""
    found: list[bytes] = []
    entries = iter(status.split(b"\0"))
    for entry in entries:
        if entry.startswith(b"2 "):
            next(entries, None)  # the old name of a file that was renamed, which may look like anything
        elif entry.startswith(b"? "):
            found.append(entry[2:])
    return sorted(found)


def hash_untracked(repo_root: str, rel: str) -> str:
    """hash_path(), but a very large file is not read."""
    try:
        info = os.lstat(os.path.join(repo_root, rel))
        if stat.S_ISREG(info.st_mode) and info.st_size > MAX_HASHED_BYTES:
            return f"large:{info.st_size}:{info.st_mtime_ns}"
    except FileNotFoundError:
        pass  # it is gone meanwhile, and hash_path() has a word for that
    return hash_path(repo_root, rel, "?")


def fingerprint(cwd: str) -> str:
    """The SHA-256 of what a worktree holds: its commit, what git says has changed since, and every untracked file."""
    repo_root = git_toplevel(cwd)
    env = dict(os.environ, GIT_OPTIONAL_LOCKS="0")

    def git(*args: str) -> bytes:
        command = ["git", "-C", repo_root, "-c", "core.quotePath=false", *args]
        return subprocess.check_output(command, stderr=subprocess.PIPE, env=env)

    head = head_commit(repo_root)
    status = git("status", "--porcelain=v2", "-z", "-uall", "--ignore-submodules=none")
    # Before the first commit, everything is compared with the empty tree, which git knows without storing it.
    against = "HEAD" if head else git("hash-object", "-t", "tree", os.devnull).decode("ascii").strip()
    flags = ("--no-ext-diff", "--no-textconv", "--no-relative", "--no-renames", "--ignore-submodules=none")
    parts = [head.encode("ascii"), status, git("diff", *flags, against, "--")]
    for raw in untracked_paths(status):
        parts += [raw, hash_untracked(repo_root, raw.decode("utf-8", "surrogateescape")).encode("utf-8", "surrogateescape")]
    digest = hashlib.sha256()
    for part in parts:
        digest.update(b"%d:" % len(part))  # so that no part can pass for the end of the one before
        digest.update(part)
    return digest.hexdigest()


def main() -> int:
    if len(sys.argv) < 2:
        sys.stderr.write(USAGE)
        return 64

    cmd = sys.argv[1]
    if cmd in ("-h", "--help") or sys.argv[2:] in (["-h"], ["--help"]):
        sys.stdout.write(USAGE)
        return 0

    if cmd == "validate":
        return validate(sys.argv[2:])

    if cmd == "check-stdin":
        if len(sys.argv) != 3:
            return 64
        data, allowed, forbidden = load_slice_file(sys.argv[2])
        slice_label = _slice_label(data, sys.argv[2])
        violations = check_paths(read_stdin_paths(), allowed, forbidden)
        if violations:
            sys.stderr.write(f"REJECT: slice scope violation ({slice_label}):\n" + "\n".join(violations) + "\n")
            return 2
        return 0

    if cmd == "check-union":
        if len(sys.argv) < 3:
            return 64
        slices = []
        for sp in sys.argv[2:]:
            data, allowed, forbidden = load_slice_file(sp)
            slices.append((_slice_label(data, sp), allowed, forbidden))
        violations = check_union(read_stdin_paths(), slices)
        if violations:
            sys.stderr.write("REJECT: slice scope violation:\n" + "\n".join(violations) + "\n")
            return 2
        return 0

    if cmd == "snapshot":
        if len(sys.argv) != 5:
            return 64
        cwd, slice_path, out_path = sys.argv[2], sys.argv[3], sys.argv[4]
        _, forbidden = load_slice(slice_path)
        try:
            snap = snapshot_repo(cwd, forbidden)
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(snap, f)
        except Exception as exc:
            sys.stderr.write(f"ERROR: failed to snapshot repo for slice check: {exc}\n")
            return 1
        return 0

    if cmd == "check-run":
        if len(sys.argv) != 6:
            return 64
        cwd, before_path, before_head, slice_path = sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]
        allowed, forbidden = load_slice(slice_path)
        try:
            with open(before_path, "r", encoding="utf-8") as f:
                before_map = json.load(f)
            after_map = snapshot_repo(cwd, forbidden)
            repo_root = git_toplevel(cwd)
            touched = {
                k for k in (set(before_map.keys()) | set(after_map.keys()))
                if before_map.get(k) != after_map.get(k)
            }
            after_head_proc = subprocess.run(
                ["git", "-C", repo_root, "rev-parse", "--verify", "--quiet", "HEAD"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            after_head = after_head_proc.stdout.decode().strip() if after_head_proc.returncode == 0 else ""
            if before_head and not after_head:
                raise RuntimeError("HEAD is no longer resolvable after run")
            if not before_head and not after_head:
                sym = subprocess.run(
                    ["git", "-C", repo_root, "symbolic-ref", "-q", "HEAD"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                ref = sym.stdout.decode().strip() if sym.returncode == 0 else ""
                if not ref:
                    raise RuntimeError("HEAD is neither a valid commit nor a symbolic unborn branch")
                ref_exists = subprocess.run(
                    ["git", "-C", repo_root, "show-ref", "--verify", "--quiet", ref],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                ).returncode == 0
                if ref_exists:
                    raise RuntimeError(f"symbolic HEAD {ref} exists yet failed rev-parse")
            if before_head and after_head and before_head != after_head:
                diff_out = subprocess.check_output(
                    ["git", "-C", repo_root, "-c", "core.quotePath=false", "diff", "--no-relative", "--no-renames", "--ignore-submodules=none"]
                    + ["--name-only", "-z", before_head, after_head]
                )
                for item in diff_out.split(b"\0"):
                    if item:
                        touched.add(norm_git_path(item.decode("utf-8", "surrogateescape")))
            elif not before_head and after_head:
                # Repository had no initial commit before the run and the run created commit(s) on HEAD.
                tree_out = subprocess.check_output(
                    ["git", "-C", repo_root, "-c", "core.quotePath=false", "ls-tree", "-r", "-z", "--name-only", after_head]
                )
                for item in tree_out.split(b"\0"):
                    if item:
                        touched.add(norm_git_path(item.decode("utf-8", "surrogateescape")))
        except Exception as exc:
            sys.stderr.write(f"ERROR: failed to evaluate slice scope: {exc}\n")
            return 1

        violations = check_paths(sorted(touched), allowed, forbidden)
        if violations:
            sys.stderr.write("SCOPE_VIOLATION:\n" + "\n".join(violations) + "\n")
            return 2
        return 0

    if cmd == "fingerprint":
        if len(sys.argv) != 3:
            sys.stderr.write(USAGE)
            return 64
        try:
            print(fingerprint(sys.argv[2]))
        except Exception as exc:
            sys.stderr.write(f"ERROR: failed to fingerprint the worktree: {exc}\n")
            return 1
        return 0

    sys.stderr.write(f"ERROR: unknown subcommand '{cmd}'\n")
    return 64


if __name__ == "__main__":
    sys.exit(main())
