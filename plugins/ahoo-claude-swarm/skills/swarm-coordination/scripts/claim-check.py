#!/usr/bin/env python3
"""Compares paths and patterns with the live claims of other branches in $GITDIR/collab/claims.

ship-gate.sh asks whether a change touches what somebody else has claimed, and claim.sh whether a new claim does. What
a pattern means is decided by slice-check.py, so that a claim covers the same paths as a slice contract would.

A claim counts while it has not expired, names paths, and belongs to another branch. A lock without claim.json is only
reported: whoever is about to write it checks for itself afterwards.

Exit codes:
  0  - no other live claim is touched
  75 - at least one is; each is a line on stdout
  1  - a claim cannot be read, so nobody can tell
  64 - wrong call, or a pattern that is none

Standard library only (Python 3.9+), and runs under `python3 -B -I -S`.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin

import importlib.util
import json
import os
import time

USAGE = """Usage: claim-check.py <command> ...

  conflicts --claims-dir DIR --branch BRANCH                         check NUL-separated changed paths from stdin
  overlap --claims-dir DIR --bucket BUCKET --branch BRANCH -- PATTERN...
                                                                     check the patterns that BUCKET is about to claim
"""
EX_OK, EX_ERROR, EX_USAGE, EX_HOLD = 0, 1, 64, 75


class UsageError(Exception):
    """Wrong call; exit 64."""


class ClaimUnreadable(Exception):
    """What is claimed cannot be told; exit 1."""


def _load_slice_check():
    here = os.path.dirname(os.path.realpath(__file__))
    path = os.path.join(here, "..", "..", "claude-collab", "scripts", "slice-check.py")
    spec = importlib.util.spec_from_file_location("_slice_check", os.path.normpath(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


slice_check = _load_slice_check()


def norm_branch(name) -> str:
    """The short name of a branch, as norm_branch() of circuit-breaker.py makes it: at most one prefix goes."""
    text = name.strip() if isinstance(name, str) else ""
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if text.startswith(prefix):
            return text[len(prefix) :]
    return text


def _shown(value) -> str:
    """A field of a message: whatever a claim or a file name holds, it stays on its line."""
    text = value if isinstance(value, str) else ""
    return "".join(ch if ch.isprintable() else "?" for ch in text)


def _say(stream, line: str) -> None:
    stream.buffer.write((line + "\n").encode("utf-8", "replace"))
    stream.flush()


# --------------------------------------------------------------------------------------------------
# Claims
# --------------------------------------------------------------------------------------------------


def _read_claim(path: str) -> dict | None:
    """The content of a claim.json, or None when there is none; raises ClaimUnreadable."""
    if not os.path.lexists(path):
        return None
    try:
        with open(path, "rb") as f:
            data = json.loads(f.read().decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        if not os.path.lexists(path):
            return None  # released meanwhile
        raise ClaimUnreadable(path)
    if not isinstance(data, dict):
        raise ClaimUnreadable(path)
    return data


def _is_expired(claim: dict, now: float) -> bool:
    expires_at = claim.get("expires_at")
    return isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool) and expires_at < now


def live_claims(claims_dir: str, branch: str, own_bucket: str = "") -> list[dict]:
    """The claims that count against `branch`, as [{bucket, owner, branch, patterns}] by bucket, without `own_bucket`."""
    try:
        buckets = sorted(os.listdir(claims_dir))
    except FileNotFoundError:
        return []
    except OSError:
        raise ClaimUnreadable(claims_dir)
    own_branch, now, found = norm_branch(branch), time.time(), []
    for bucket in buckets:
        entry = os.path.join(claims_dir, bucket)
        if not os.path.isdir(entry) or (own_bucket and bucket == own_bucket):
            continue
        path = os.path.join(entry, "claim.json")
        claim = _read_claim(path)
        if claim is None:
            _say(sys.stderr, "NOTE: orphaned claim lock without claim.json: %s" % _shown(bucket))
            continue
        if _is_expired(claim, now) or norm_branch(claim.get("branch")) == own_branch:
            continue
        paths = claim.get("paths")
        if paths is None or paths == []:
            continue
        if not isinstance(paths, list):
            raise ClaimUnreadable(path)
        try:
            patterns = [(raw, slice_check.CompiledPattern(raw, is_forbidden=False)) for raw in paths]
        except ValueError:
            raise ClaimUnreadable(path)
        found.append({"bucket": bucket, "owner": claim.get("owner"), "branch": claim.get("branch"), "patterns": patterns})
    return found


def _named(claim: dict) -> str:
    return "bucket=%s owner=%s branch=%s" % (_shown(claim["bucket"]), _shown(claim["owner"]), _shown(claim["branch"]))


# --------------------------------------------------------------------------------------------------
# Two patterns
# --------------------------------------------------------------------------------------------------


def literal_prefix(pattern: str) -> str:
    """The leading segments of a normalized pattern before the first one with a wildcard; "" when it names no place."""
    segments = []
    for segment in pattern.split("/"):
        if any(ch in segment for ch in "*?["):
            break
        segments.append(segment)
    return "/".join(segments)


def _contains(place: str, other: str) -> bool:
    return other == place or other.startswith(place + "/")


def overlaps(a, b) -> bool:
    """Whether two compiled patterns may mean the same path. In doubt they do: whoever claims can name narrower ones."""
    if any(p.pat == "" or p.pat.startswith("**") for p in (a, b)):
        return True
    if a.matches(b.pat) or b.matches(a.pat):
        return True
    place_a, place_b = literal_prefix(a.pat), literal_prefix(b.pat)
    if place_a and place_b:
        return _contains(place_a, place_b) or _contains(place_b, place_a)
    if not place_a and not place_b:
        return "**" in a.pat or "**" in b.pat
    return a.matches(place_b) if place_b else b.matches(place_a)


# --------------------------------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------------------------------


def cmd_conflicts(options: dict, patterns: list[str]) -> int:
    # Before anything can fail: git still writes to this pipe, and must not die of its being closed.
    changed = sorted({slice_check.norm_git_path(p) for p in slice_check.read_stdin_paths()})
    if patterns:
        raise UsageError("conflicts takes the changed paths from stdin")
    lines = [
        "CLAIM_CONFLICT %s path=%s" % (_named(claim), _shown(path))
        for claim in live_claims(options["--claims-dir"], options["--branch"])
        for path in changed
        if any(pattern.matches(path) for _, pattern in claim["patterns"])
    ]
    for line in lines:
        _say(sys.stdout, line)
    return EX_HOLD if lines else EX_OK


def cmd_overlap(options: dict, patterns: list[str]) -> int:
    if not patterns:
        raise UsageError("overlap needs at least one pattern behind --")
    requested = []
    for raw in patterns:
        try:
            requested.append((raw, slice_check.CompiledPattern(raw, is_forbidden=False)))
        except ValueError as exc:
            raise UsageError("invalid path pattern: %s" % exc)
    lines = [
        "CLAIM_OVERLAP %s existing=%s requested=%s" % (_named(claim), _shown(theirs), _shown(ours))
        for claim in live_claims(options["--claims-dir"], options["--branch"], options["--bucket"])
        for theirs, claimed in claim["patterns"]
        for ours, wanted in requested
        if overlaps(claimed, wanted)
    ]
    for line in lines:
        _say(sys.stdout, line)
    return EX_HOLD if lines else EX_OK


COMMANDS = {
    "conflicts": (cmd_conflicts, ("--claims-dir", "--branch")),
    "overlap": (cmd_overlap, ("--claims-dir", "--bucket", "--branch")),
}


def _parse(args: list[str], names: tuple[str, ...]) -> tuple[dict, list[str]]:
    """({option: value}, what is behind `--`). Every option has to be there, once and with a value."""
    options: dict = {}
    while args and args[0] != "--":
        name = args[0]
        if name not in names or name in options or len(args) < 2 or not args[1]:
            raise UsageError("unexpected, repeated or incomplete argument: %s" % name)
        options[name], args = args[1], args[2:]
    absent = [name for name in names if name not in options]
    if absent:
        raise UsageError("missing " + ", ".join(absent))
    return options, args[1:]


def main(argv: list[str]) -> int:
    if argv in (["-h"], ["--help"]):
        sys.stdout.write(USAGE)
        return EX_OK
    if not argv or argv[0] not in COMMANDS:
        sys.stderr.write(USAGE)
        return EX_USAGE
    command, names = COMMANDS[argv[0]]
    try:
        return command(*_parse(argv[1:], names))
    except UsageError as exc:
        _say(sys.stderr, "ERROR: %s" % _shown(str(exc)))
        return EX_USAGE
    except ClaimUnreadable as exc:
        _say(sys.stderr, "ERROR: unreadable claim file: %s" % _shown(str(exc)))
        return EX_ERROR


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
