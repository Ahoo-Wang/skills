#!/usr/bin/env python3
"""Shared slice.json validator, working-tree snapshotter, and path-scope checker.

Exit codes:
  0  - valid / in scope
  2  - scope violation (forbidden path or outside allowed_paths)
  64 - invalid CLI usage or invalid/malformed slice.json
  1  - internal error (e.g. unreadable baseline or git failure)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys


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
        match_desc = is_forbidden or had_trailing
        self.regex = glob_to_re(self.pat, match_desc) if (self.pat and self.has_glob) else None

    def matches(self, path: str) -> bool:
        if self.pat == "":
            return True
        # Literal match FIRST (exact path or directory prefix), handling literal brackets like app/[post-id]/page.tsx.
        if path == self.pat or path.startswith(self.pat + "/"):
            return True
        if self.regex is not None:
            return self.regex.match(path) is not None
        return False


def load_slice(slice_path: str) -> tuple[list[CompiledPattern], list[CompiledPattern]]:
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

    return allowed, forbidden


def check_paths(paths: list[str], allowed: list[CompiledPattern], forbidden: list[CompiledPattern]) -> list[str]:
    violations: list[str] = []
    for raw_p in sorted(set(paths)):
        p = norm_git_path(raw_p)
        if any(pat.matches(p) for pat in forbidden):
            violations.append(f"FORBIDDEN_PATH: {p}")
        elif not any(pat.matches(p) for pat in allowed):
            violations.append(f"OUTSIDE_ALLOWED_PATHS: {p}")
    return violations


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
            ["git", "-C", repo_root, "-c", "core.quotePath=false", "status", "--porcelain=v1", "-z", "-uall"] + extra_args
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


def main() -> int:
    if len(sys.argv) < 2:
        sys.stderr.write("Usage: slice-check.py <validate|check-stdin|snapshot|check-run> ...\n")
        return 64

    cmd = sys.argv[1]
    if cmd == "validate":
        if len(sys.argv) != 3:
            return 64
        load_slice(sys.argv[2])
        return 0

    if cmd == "check-stdin":
        if len(sys.argv) != 3:
            return 64
        allowed, forbidden = load_slice(sys.argv[2])
        raw = sys.stdin.buffer.read()
        paths = [x.decode("utf-8", "surrogateescape") for x in raw.split(b"\0") if x]
        violations = check_paths(paths, allowed, forbidden)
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
                    ["git", "-C", repo_root, "-c", "core.quotePath=false", "diff", "--no-renames", "--name-only", "-z", before_head, after_head]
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

    sys.stderr.write(f"ERROR: unknown subcommand '{cmd}'\n")
    return 64


if __name__ == "__main__":
    sys.exit(main())
