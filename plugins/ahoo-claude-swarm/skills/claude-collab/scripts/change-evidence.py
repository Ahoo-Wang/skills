#!/usr/bin/env python3
"""What a change says about itself: the lowest tier that it can have, and whether it needs a design first.

circuit-breaker.py loads this file by its path, and only when a slice is at stake. Nothing in here starts a process or
writes anything: the caller says which production files have changed, as {path: {"grade", "lines"}}. The grade is "prod"
or "sensitive:<kind>", and `lines` are the changed lines, or None when nobody can count them.

Standard library only (Python 3.9+), and runs under `python3 -B -I -S`.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin

import fnmatch
import os
import re

TINY_LINES = 10  # up to here a change of one file is trivial
FLOOR_FILES = 8  # production files from which on a change is one across files
FLOOR_LINES = 400  # changed lines above which it is one as well
RELOCK_FILES = 3  # new production files that an implement run no longer stands for
RELOCK_LINES = 200  # and the changed lines on top of its own above which it does not

MANIFESTS = (
    "package.json", "pom.xml", "Cargo.toml", "pyproject.toml", "go.mod", "build.gradle", "build.gradle.kts",
    "settings.gradle", "settings.gradle.kts", "Makefile", "GNUmakefile", "pnpm-workspace.yaml",
)
# The kinds of sensitive configuration that make a change T3, and those that ask for a design as well.
FLOOR_KINDS = ("ci", "infra", "control", "security")
DESIGN_KINDS = ("control", "security", "infra")

SURFACE_TOKENS = frozenset(
    "auth authn authz oauth oauth2 oidc saml rbac acl crypto cipher security permission permissions "
    "lock locks mutex lease semaphore concurrency concurrent statemachine fsm consensus replication "
    "migration migrations protocol codec serializer serialization".split()
)
SURFACE_EXTENSIONS = ("proto", "avsc")

# As in circuit-breaker.py, which decides with them what is a test.
TEST_DIRS = frozenset(
    "test tests __tests__ __mocks__ e2e spec specs fixtures testdata test_data testing".split()
)
TEST_DIR_SUFFIXES = (".tests", ".test", "-test", "-tests", "_test", "_tests")
DOC_DIRS = ("docs", "doc")

_WORD_RE = re.compile(r"[A-Z]+(?![a-z])\d*|[A-Z]?[a-z]+\d*|\d+")


def _beside():
    """cb/paths.py beside this file, for whoever does not bring along what it knows of a path."""
    scripts = os.path.dirname(os.path.abspath(__file__))
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    from cb import paths

    return paths


def _default_sensitive_kind(path: str) -> str:
    return _beside().sensitive_kind(path)


def _default_is_production(path: str) -> bool:
    return _beside().classify_path(path)[0]


# --------------------------------------------------------------------------------------------------
# What a path says
# --------------------------------------------------------------------------------------------------


def path_tokens(path: str) -> list[str]:
    """The words of a path in small letters: src/AuthService.ts gives src, auth, service and ts."""
    text = re.sub(r"[oO]Auth", "Oauth", path)  # one word, whatever its capitals say
    return [word.lower() for part in re.split(r"[/._-]+", text) for word in _WORD_RE.findall(part)]


def _extension(path: str) -> str:
    base = path.rsplit("/", 1)[-1].lower()
    return base.rpartition(".")[2] if "." in base else ""


def surface_token(path: str) -> str:
    """What makes a path one of a surface that has to be designed, or ""."""
    extension = _extension(path)
    if extension in SURFACE_EXTENSIONS:
        return extension
    tokens = path_tokens(path)
    for token in tokens:
        for word in (token, token.rstrip("0123456789")):
            if word in SURFACE_TOKENS:
                return word
    return "statemachine" if "state" in tokens and "machine" in tokens else ""


def literal_prefix(pattern) -> str:
    """The leading segments of a slice pattern before the first one with a wildcard; "" when it names no place."""
    segments: list[str] = []
    for segment in pattern.split("/") if isinstance(pattern, str) else []:
        if any(ch in segment for ch in "*?["):
            break
        if segment not in ("", "."):
            segments.append(segment)
    return "/".join(segments)


def _can_match_in(pattern: str, directory: str) -> bool:
    """Whether a slice pattern with wildcards can match something in a directory."""
    folder = directory.split("/")
    for n, segment in enumerate(pattern.split("/")):
        if n == len(folder):
            return True
        head, deep, _ = segment.partition("**")
        if folder[n] != segment and not fnmatch.fnmatchcase(folder[n], head + "*" if deep else segment):
            return False
        if deep:
            return True
    return False


def patterns_meet(a, b, root: str) -> bool:
    """Whether two patterns that slice-check.py has compiled may match the same path. What has no wildcard is a directory
    when a slash ends it, or when it has no suffix and is no file below `root`."""

    def holds(outer: str, inner: str) -> bool:
        return not outer or inner == outer or inner.startswith(outer + "/")

    one, other = (literal_prefix(x.pat) if x.has_glob else x.pat for x in (a, b))
    if a.has_glob == b.has_glob:
        return holds(one, other) or holds(other, one)
    wild, plain = (a, b) if a.has_glob else (b, a)
    is_file = "." in os.path.basename(plain.pat).lstrip(".") or os.path.isfile(os.path.join(root, plain.pat))
    inside = (plain.had_trailing or not is_file) and _can_match_in(wild.pat, plain.pat)
    return inside or wild.matches(plain.pat) or holds(plain.pat, literal_prefix(wild.pat))


def module_of(rel: str, root: str) -> str:
    """The nearest directory above a file, but below the root, that holds a build manifest; "." without one."""
    parts = rel.split("/")[:-1] if root else []
    while parts:
        directory = os.path.join(root, *parts)
        if any(os.path.isfile(os.path.join(directory, name)) for name in MANIFESTS):
            return "/".join(parts)
        parts.pop()
    return "."


# --------------------------------------------------------------------------------------------------
# What a change says
# --------------------------------------------------------------------------------------------------


def _kind(info: dict) -> str:
    """The kind of sensitive configuration that a file is, or ""."""
    grade = info.get("grade") or ""
    return grade[len("sensitive:") :] if grade.startswith("sensitive:") else ""


def _spread(files: dict[str, dict], root: str) -> tuple[int, int]:
    """(how many modules with a manifest of their own, how many top-level directories) the code of a change is in."""
    code = [rel for rel, info in files.items() if not _kind(info)]
    modules = {module_of(rel, root) for rel in code} - {"."}
    return len(modules), len({rel.split("/")[0] for rel in code if "/" in rel})


def _is_tiny(files: dict[str, dict]) -> bool:
    """Whether the whole change is one file with a few lines."""
    if len(files) != 1:
        return False
    lines = next(iter(files.values())).get("lines")
    return lines is not None and lines <= TINY_LINES


def tier_floor(files: dict[str, dict], root: str) -> tuple[int, list[str]]:
    """(the lowest rank that a change with these production files can have, 1 to 3; why it is not a lower one)."""
    if not files:
        return 1, []
    reasons = []
    for rel, info in sorted(files.items()):
        if _kind(info) in FLOOR_KINDS:
            reasons.append("sensitive_config:%s:%s" % (_kind(info), rel))
    modules, tops = _spread(files, root)
    if modules >= 2:
        reasons.append("%d modules" % modules)
    if tops >= 3:
        reasons.append("%d top-level directories" % tops)
    if len(files) >= FLOOR_FILES:
        reasons.append("%d production files" % len(files))
    changed = sum(info["lines"] for info in files.values() if info.get("lines") is not None)
    if changed > FLOOR_LINES:
        reasons.append("%d changed lines" % changed)
    if reasons:
        return 3, reasons

    if len(files) > 1:
        return 2, ["%d production files" % len(files)]
    rel, info = next(iter(files.items()))
    if _kind(info):
        return 2, ["sensitive_config:%s:%s" % (_kind(info), rel)]
    if info.get("lines") is None:
        return 2, ["nobody can count the lines of %s" % rel]
    if info["lines"] > TINY_LINES:
        return 2, ["%d changed lines" % info["lines"]]
    place = next((part for part in rel.lower().split("/")[:-1] if part in ("hooks", "scripts")), "")
    return (2, ["%s is in a %s directory" % (rel, place)]) if place else (1, [])


def architect_evidence(files: dict[str, dict], root: str) -> list[str]:
    """Why a change with these production files needs a design, or []. One file with a few lines never does."""
    if not files or _is_tiny(files):
        return []
    sensitive, surfaces = [], []
    for rel, info in sorted(files.items()):
        kind = _kind(info)
        if kind in DESIGN_KINDS:
            sensitive.append("sensitive_config:%s:%s" % (kind, rel))
        token = "" if kind else surface_token(rel)
        if token:
            surfaces.append("surface:%s:%s" % (token, rel))
    modules, tops = _spread(files, root)
    spread = modules if modules >= 3 else tops if tops >= 4 else 0
    return sensitive + surfaces + (["module_spread:%d" % spread] if spread else [])


def _is_apart(prefix: str) -> bool:
    """Whether a pattern allows nothing but documents or tests."""
    segments = prefix.lower().split("/")
    return segments[0] in DOC_DIRS or any(s in TEST_DIRS or s.endswith(TEST_DIR_SUFFIXES) for s in segments)


def _names_one_path(pattern: str) -> bool:
    """Whether a pattern has no wildcard, and does not say of itself that it is a directory."""
    return not any(ch in pattern for ch in "*?[") and not pattern.endswith("/")


def declared_evidence(contract: dict, sensitive_kind_fn=None, classify_path_fn=None) -> list[str]:
    """Why a slice needs a design by what its contract says already, or []. "explicit" counts at every tier.

    `sensitive_kind_fn` says what kind of sensitive configuration a path is, and `classify_path_fn` whether it is
    production code. A single file that is none, like yarn.lock or SECURITY.md, is no surface, whatever it is called.
    """
    kind_of, is_production = sensitive_kind_fn or _default_sensitive_kind, classify_path_fn or _default_is_production
    reasons = ["explicit"] if contract.get("requires_architect") is True else []
    patterns = contract.get("allowed_paths")
    for pattern in patterns if isinstance(patterns, list) else []:
        prefix = literal_prefix(pattern)
        if not prefix or _is_apart(prefix):
            continue
        # The pattern may mean a directory, and some rules are about what is in one.
        kind = next((k for k in map(kind_of, (prefix, prefix + "/x")) if k in DESIGN_KINDS), "")
        if kind:
            reasons.append("sensitive_config:%s:%s" % (kind, prefix))
        elif _names_one_path(pattern) and not is_production(prefix):
            continue
        extension = _extension(pattern)
        token = surface_token(prefix) or (extension if extension in SURFACE_EXTENSIONS else "")
        if token:
            reasons.append("surface:%s:%s" % (token, prefix))
    return list(dict.fromkeys(reasons))


def relock_reason(files: dict[str, dict], implemented: dict | None) -> str:
    """Why a change has outgrown the implement run that `implemented` was noted down after, or "".

    `implemented` is {"head", "files": {path: lines}}. With `more` some of its files were left out, and then nobody can
    tell what is new. A file whose lines nobody could count then adds none now: a large one that was not tracked has all
    of its lines counted once it is committed, and is still the same.
    """
    if not isinstance(implemented, dict) or not isinstance(implemented.get("files"), dict) or implemented.get("more"):
        return ""
    known = implemented["files"]
    new = sorted(rel for rel in files if rel not in known)
    sensitive = next((rel for rel in new if _kind(files[rel])), "")
    if sensitive:
        return "new sensitive_config file %s" % sensitive
    if len(new) >= RELOCK_FILES:
        return "%d new production files" % len(new)
    uncounted = {rel for rel, lines in known.items() if lines is None}
    added = sum(
        max(0, info["lines"] - known.get(rel, 0))
        for rel, info in files.items()
        if info.get("lines") is not None and rel not in uncounted
    )
    return "%d more changed lines" % added if added > RELOCK_LINES else ""


if __name__ == "__main__":
    sys.stderr.write("ERROR: circuit-breaker.py loads this file; it has no command of its own\n")
    sys.exit(64)
