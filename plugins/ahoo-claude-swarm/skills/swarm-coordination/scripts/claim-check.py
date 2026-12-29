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
import re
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


# Pairs of places in two patterns that are looked at before they count as overlapping.
MAX_STATES = 50_000


def _alphabet(*patterns: str) -> frozenset:
    """Characters that stand for all others: patterns that tell none of these apart tell no two characters apart.

    Every class is made of ranges that begin at one of them, or right behind one. No path is taken to hold a `*` or a `?`,
    or else `*.json` would share one with `*/src/**`, below a directory of that very name.
    """
    codes = {ord(ch) + step for text in patterns for ch in text + "/" for step in (-1, 0, 1)}
    return frozenset(chr(code) for code in codes if 0 < code <= sys.maxunicode) - {"*", "?"}


class _Automaton:
    """All paths that a compiled pattern matches, as places with the characters that lead from one to the next.

    It reads a pattern as glob_to_re() and CompiledPattern.matches() of slice-check.py do: `**` crosses a `/` and `*` does
    not, a `[` that begins no class is an ordinary character, and the text of a pattern matches itself and what is below it.
    """

    def __init__(self, compiled, alphabet: frozenset) -> None:
        self.steps: list = []  # for each place [(characters, next place)]
        self.skips: list = []  # for each place the places that are reached without a character
        self.any, self.name = alphabet, alphabet - {"/"}
        start, self.end, below = self._place(), self._place(), self._place()
        self.ends = {self.end, below}
        self.steps[self.end].append((frozenset("/"), below))
        self.steps[below].append((self.any, below))
        text = self._place()
        self.skips[start].append(text)
        self.skips[self._text(text, compiled.pat)].append(self.end)
        if compiled.has_glob:
            glob = self._place()
            self.skips[start].append(glob)
            last = self._glob(glob, compiled.pat)
            if compiled.descends:
                self.skips[last].append(self.end)
            else:
                self.ends.add(last)

    def _place(self) -> int:
        self.steps.append([])
        self.skips.append([])
        return len(self.steps) - 1

    def _then(self, at: int, characters: frozenset) -> int:
        there = self._place()
        self.steps[at].append((characters, there))
        return there

    def _text(self, at: int, text: str) -> int:
        for ch in text:
            at = self._then(at, frozenset(ch))
        return at

    def _many(self, at: int, characters: frozenset) -> int:
        there = self._place()
        self.skips[at].append(there)
        self.steps[there].append((characters, there))
        return there

    def _glob(self, at: int, pat: str) -> int:
        i = 0
        while i < len(pat):
            if pat.startswith("**/", i):
                there = self._place()
                self.skips[at].append(there)
                self.steps[self._many(at, self.any)].append((frozenset("/"), there))
                at, i = there, i + 3
            elif pat.startswith("**", i):
                at, i = self._many(at, self.any), i + 2
            elif pat[i] == "*":
                at, i = self._many(at, self.name), i + 1
            elif pat[i] == "?":
                at, i = self._then(at, self.name), i + 1
            else:
                stop, accepted = self._char_class(pat, i) if pat[i] == "[" else (0, None)
                if accepted is None:
                    at, i = self._then(at, frozenset(pat[i])), i + 1
                    continue
                there = self._then(at, accepted)
                self.skips[self._text(at, pat[i:stop])].append(there)  # such a name may also be meant as it is written
                at, i = there, stop
        return at

    def _char_class(self, pat: str, i: int) -> tuple:
        """(the index behind the class that begins at `i`, the characters in it), or (0, None) when none begins there."""
        j = i + 1
        if pat[j : j + 1] in ("!", "^"):
            j += 1
        j = pat.find("]", j + 1 if pat[j : j + 1] == "]" else j)
        body = slice_check.compile_char_class(pat[i + 1 : j]) if j >= 0 else None
        if body is None:
            return 0, None
        try:
            found = re.compile("[" + body + "]", re.DOTALL)
        except re.error:
            return 0, None
        return j + 1, frozenset(ch for ch in self.any if found.match(ch))


def _share_a_path(a, b) -> bool:
    """Whether some path is matched by both of two compiled patterns, or nobody can tell with a reasonable effort."""
    alphabet = _alphabet(a.pat, b.pat)
    left, right = _Automaton(a, alphabet), _Automaton(b, alphabet)
    # A place in each, and whether a segment begins here: no path has an empty one.
    seen, waiting = {(0, 0, True)}, [(0, 0, True)]
    while waiting:
        if len(seen) > MAX_STATES:
            return True
        x, y, is_fresh = waiting.pop()
        if x in left.ends and y in right.ends and not is_fresh:
            return True
        found = [(there, y, is_fresh) for there in left.skips[x]] + [(x, there, is_fresh) for there in right.skips[y]]
        for ours, x_next in left.steps[x]:
            for theirs, y_next in right.steps[y]:
                both = ours & theirs
                if both - {"/"}:
                    found.append((x_next, y_next, False))
                if "/" in both and not is_fresh:
                    found.append((x_next, y_next, True))
        new = [state for state in dict.fromkeys(found) if state not in seen]
        seen.update(new)
        waiting += new
    return False


def overlaps(a, b) -> bool:
    """Whether two compiled patterns may mean the same path. In doubt they do: whoever claims can name narrower ones."""
    if any(p.pat == "" or p.pat.startswith("**") for p in (a, b)):
        return True
    place_a, place_b = literal_prefix(a.pat), literal_prefix(b.pat)
    # Who claims something in the very place of the other means the same place, although no path may be matched by both:
    # `src/*` has no file of `src/api/**`, nor has `src-*` one of `src-a/**`.
    if place_a and place_b:
        if _contains(place_a, place_b) or _contains(place_b, place_a):
            return True
    elif (place_b and a.matches(place_b)) or (place_a and b.matches(place_a)):
        return True
    return _share_a_path(a, b)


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
