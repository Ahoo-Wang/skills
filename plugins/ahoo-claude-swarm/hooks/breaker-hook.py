#!/usr/bin/env python3
"""Antigravity lifecycle hooks of the circuit breaker and the T2-T4 routing guard.

breaker-hook.sh starts this with the event as its argument and the payload on stdin:
  pre-tool-use     refuse edits and commands that an open breaker, the guard of a slice or the push gate forbids, and
                   whatever writes the state of the swarm past its scripts
  pre-invocation   tell the model what is open, once per turn and again after every change; who coordinates
                   gets one line about the other branches, only when that changes

A command line is judged by what is written there: no aliases, no here-documents, and no program that writes files by itself.
That is enough against mistakes, and it is no fence: claude-run.sh, ship-gate.sh and the pre-push hook of git decide for
themselves before anything is paid, shipped or pushed. So whatever this hook cannot read, parse or judge is allowed: it prints
`{}` and exits with 0. For the same reason it never answers `allow`, which would skip the permission prompt of the user. There
are two exceptions: a raw `git push` where a swarm works, and a line that nobody can parse and that mentions what is protected.

circuit-breaker.py takes longer to load than all of this. Nothing loads it before the file system shows that a swarm works.

Standard library only (Python 3.9+), and runs under `python3 -B -I -S`.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # before circuit-breaker.py is loaded: never leave __pycache__ in the plugin

import fnmatch
import functools
import itertools
import json
import os
import re

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(PLUGIN_ROOT, "skills", "claude-collab", "scripts")

LOCK_TIMEOUT = 1.0
SWARM_MODEL = "gemini-4-neon-high"
ROLES = ("architect", "review", "rereview", "implement", "audit")
DECISION_RANK = {"ask": 1, "force_ask": 2, "deny": 3}

STATE_FILE = ".ahoo-cb-hook-state"
MAX_CONVERSATIONS = 50
REPEAT_AFTER = 25


@functools.lru_cache(maxsize=None)
def _breaker():
    """circuit-breaker.py as a module."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("circuit_breaker", os.path.join(SCRIPTS, "circuit-breaker.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _note(exc: BaseException, answer: str = "allowed") -> None:
    sys.stderr.write("breaker-hook: %s, because of %s: %s\n" % (answer, type(exc).__name__, str(exc)[:200]))


# --------------------------------------------------------------------------------------------------
# Payload
# --------------------------------------------------------------------------------------------------


def _text(source, *names: str) -> str:
    """The first of these fields that holds a non-empty string."""
    if isinstance(source, dict):
        for name in names:
            value = source.get(name)
            if isinstance(value, str) and value.strip():
                return value
    return ""


def _number(value) -> int:
    """An integer of the payload. Protojson leaves out a zero and writes 64-bit numbers as strings."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _tool_call(payload: dict) -> tuple[str, dict]:
    call = payload.get("toolCall")
    args = call.get("args") if isinstance(call, dict) else None
    return _text(call, "name"), args if isinstance(args, dict) else {}


def _workspaces(payload: dict) -> list[str]:
    paths = payload.get("workspacePaths")
    return [p for p in paths if isinstance(p, str) and p] if isinstance(paths, list) else []


def _join(directory: str, path: str) -> str:
    return os.path.normpath(os.path.join(directory, os.path.expanduser(path)))


def _cwd(payload: dict, args: dict | None = None) -> str:
    base = _text(payload, "cwd") or next(iter(_workspaces(payload)), "")
    own = _text(args, "Cwd", "cwd")
    return _join(base, own) if own else base


def _edit_target(args: dict) -> str:
    return _text(args, "Path", "path", "TargetFile", "target_file", "file_path")


def _command_line(args: dict) -> str:
    return _text(args, "CommandLine", "commandLine", "command")


def _context(cb, path: str) -> dict | None:
    """The checkout that holds `path`. A relative one would be looked up below the directory of this hook."""
    return cb.resolve_git_context(path) if os.path.isabs(path) else None


def _session_context(cb, payload: dict, cwd: str) -> dict | None:
    """The checkout of the working directory; outside of any, the first workspace with swarm state."""
    ctx = _context(cb, cwd)
    if ctx is None:
        found = [c for c in (_context(cb, p) for p in _workspaces(payload)) if c]
        ctx = next((c for c in found if cb.has_swarm_state(c["git_common_dir"])), None)
    return ctx


def _inspect(cb, ctx: dict) -> dict:
    return cb.inspect_scope(ctx["git_common_dir"], branch=ctx["branch"], cwd=ctx["worktree_root"])


def _blocking_breaker(cb, gitdir: str, info: dict, with_repo: bool) -> dict | None:
    """The blocking breaker that applies to an inspected scope, or None. Corrupt state blocks nothing here."""
    worst = info["breaker"]
    if not info["blocking"]:
        return None
    if not worst["corrupt"] and (with_repo or worst["scope_key"] != "repo"):
        return worst
    # Corrupt state and the breaker of the repository outrank that of the scope, which may be open as well.
    for breaker in cb.list_open_breakers(gitdir):
        if breaker["corrupt"] or breaker["level"] != "block":
            continue
        if breaker["scope_key"] == "repo":
            if with_repo:
                return breaker
        elif breaker["breaker_file"] == info["breaker_file"] or breaker["scope_key"] == info["scope_key"]:
            return breaker
        elif breaker["breaker_file"] in (info.get("inherited") or ()):  # HEAD carries a commit that was stopped there
            return breaker
    return None


# --------------------------------------------------------------------------------------------------
# Where a swarm works, and what is protected. Only the file system is asked: neither git nor circuit-breaker.py.
# --------------------------------------------------------------------------------------------------

_STATE_NAMES = (  # in $GITDIR/collab; everything else in there, like runs/, may be written
    "breakers", "slices", "evidence", "sessions", "critics", "push-tokens", "telemetry", ".prodfp", ".tickets",
    "main-broken.json",
)
_ACTIVITY = tuple(name for name in _STATE_NAMES if name[0] != ".") + ("claims", "runs")
_PRIVATE_LISTS = ("private-denylist.txt", "leak-allowlist.txt")  # in ~/.gemini/config
_PRIVATE_LABELS = ("gemini/config", *_PRIVATE_LISTS)
_HOOK_MARKER = b"# ahoo-claude-swarm pre-push gate v1"  # the second line of the hook that `install-hooks` writes


def _head(path: str) -> bytes:
    try:
        with open(path, "rb") as f:
            return f.read(4096)
    except (OSError, ValueError):
        return b""


@functools.lru_cache(maxsize=None)
def _dirs_around(directory: str) -> tuple[str, str, str] | None:
    """(git_dir, git_common_dir, git_dir as spelled) of the repository that a path lies in by its letters: no link is
    followed on the way up, so `.git/collab/breakers` lies in `.git` wherever it leads."""
    dot, git_dir = os.path.join(directory, ".git"), ""
    if os.path.isdir(dot):
        git_dir = dot if os.path.lexists(os.path.join(dot, "HEAD")) else ""
    elif os.path.isfile(dot):
        text = os.fsdecode(_head(dot)).strip()
        git_dir = os.path.join(directory, text[len("gitdir:") :].strip()) if text.startswith("gitdir:") else ""
    elif os.path.isfile(os.path.join(directory, "HEAD")):  # a path in the git directory itself
        git_dir = directory if any(os.path.exists(os.path.join(directory, n)) for n in ("objects", "commondir")) else ""
    if git_dir:
        spelled, git_dir = os.path.normpath(git_dir), os.path.realpath(git_dir)
        common = os.fsdecode(_head(os.path.join(git_dir, "commondir"))).strip()
        return git_dir, os.path.realpath(os.path.join(git_dir, common)), spelled
    holder = os.path.dirname(directory)
    return None if holder == directory else _dirs_around(holder)


def _find_git_dirs(start_path: str) -> tuple[str, str, str] | None:
    """The same for the place that a path leads to, which need not exist; or None."""
    return _dirs_around(os.path.realpath(start_path)) if os.path.isabs(start_path) else None


def _leads_anywhere(path: str) -> bool:
    """Whether a path is a pattern of the shell with no repository around it, like `../*/`: it may lead into any that lies
    there, also into the one that it is written in."""
    return re.search(r"[*?\[]", path) is not None and _find_git_dirs(path) is None


def _has_collab_activity(git_common_dir: str, git_dir: str) -> bool:
    """Whether a swarm works in a repository, or it is an isolated tree in which the work of one is reviewed."""
    collab = os.path.join(git_common_dir, "collab")
    if os.path.lexists(collab) and not os.access(collab, os.R_OK | os.X_OK):
        return True  # what nobody can read is not known to be empty
    places = [os.path.join(git_dir, "collab-gitdir")] + [os.path.join(collab, name) for name in _ACTIVITY]
    return any(map(os.path.lexists, places))


def _is_our_hook(path: str) -> bool:
    lines = _head(path).split(b"\n", 2) if os.path.isfile(path) else []
    return len(lines) > 1 and lines[1].rstrip(b"\r") == _HOOK_MARKER


def _is_active(path: str) -> bool:
    found = _find_git_dirs(path)
    return found is not None and _has_collab_activity(found[1], found[0])


def _is_guarded(path: str) -> bool:
    """Whether a swarm works around a path, or our push gate is installed there. In any other repository, the
    configuration, the hooks and the refs of git are nobody's business here."""
    found = _find_git_dirs(path)
    return found is not None and (_is_active(path) or _is_our_hook(os.path.join(found[1], "hooks", "pre-push")))


def _swarm_at(path: str) -> tuple:
    """circuit-breaker.py and the checkout around a path where a swarm works; else (None, None), and nothing is loaded."""
    return (_breaker(), _context(_breaker(), path)) if _is_active(path) else (None, None)


def _user_paths() -> list[tuple[str, str]]:
    """What the user alone changes: (path, label)."""
    config = os.path.join(os.environ.get("XDG_CONFIG_HOME") or "~/.config", "git", "config")
    found = [("~/.gemini/config", "gemini/config")] + [("~/.gemini/config/" + name, name) for name in _PRIVATE_LISTS]
    found += [(path, "git/global-config") for path in ("~/.gitconfig", "~/.config/git/config", config)]
    return [(os.path.expanduser(path), label) for path, label in found]


@functools.lru_cache(maxsize=None)
def _user_places() -> list[tuple[str, str]]:
    """The same wherever a link leads: (path in small letters, label)."""
    return [(p.lower(), label) for path, label in _user_paths() for p in (path, os.path.realpath(path))]


def _is_like(name: str, pattern: str) -> bool:
    try:
        return fnmatch.fnmatchcase(name, pattern)
    except re.error:  # `[z-a]` finds nothing
        return False


def _matches(name: str, pattern: str) -> bool:
    """As in the shell, `*` finds no name that begins with a dot."""
    if name == pattern or not ("*" in pattern or "?" in pattern or "[" in pattern):
        return name == pattern
    return _is_like(name, pattern) and (name[:1] != "." or pattern[:1] == ".")


def _depth(place: str, parts: list[str]) -> int | None:
    """How far below a path a place lies: 0 when they are the same, and less when the path lies in the place. None when
    they are apart. The parts of the path may be patterns of the shell."""
    names = place.split("/")
    return len(names) - len(parts) if all(map(_matches, names, parts)) else None


@functools.lru_cache(maxsize=None)
def _linked_state(git_dir: str) -> list[tuple[str, str]]:
    """Where the state in a guarded git directory lies when a link leads there: (path in small letters, label)."""
    collab = os.path.join(git_dir, "collab")
    is_moved = os.path.islink(collab)
    paths = [(os.path.join(collab, name), "collab/" + name) for name in _STATE_NAMES]
    linked = [(collab, "collab")] if is_moved else []
    linked += [(path, label) for path, label in paths if is_moved or os.path.islink(path)]
    return [(os.path.realpath(path).lower(), label) for path, label in linked] if linked and _is_guarded(git_dir) else []


_MAX_ENTRIES = 64  # of a directory of the state; more of them would only make this hook slow
_SAMPLES = {"evidence": ("x.json", "x.log"), "critics": ("x.json", "x.report"), "telemetry": ("x.jsonl",)}  # others: x.json


def _laid_out(path: str) -> list[tuple[str, str]]:
    """A place as `find` comes to it, which follows no link, and what it leads to when it is one: (path, type as behind
    `-type`). Empty when nothing is there."""
    path = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
    places = dict.fromkeys((path, os.path.realpath(path)))
    return [(p, "l" if os.path.islink(p) else "d" if os.path.isdir(p) else "f") for p in places if os.path.lexists(p)]


def _entries(directory: str) -> list[tuple[str, str]]:
    """The same for what lies in a directory at any depth. Of a full one, only as much as is read in no time."""
    found, left = [], [directory]
    while left and len(found) < _MAX_ENTRIES:
        try:
            with os.scandir(left.pop(0)) as entries:
                for entry in itertools.islice(entries, _MAX_ENTRIES - len(found)):
                    kind = "l" if entry.is_symlink() else "d" if entry.is_dir() else "f"
                    found.append((entry.path, kind))
                    left += [entry.path] if kind == "d" else []
        except OSError:  # it is gone, or nobody may read it
            continue
    return found


@functools.lru_cache(maxsize=None)
def _state_files(git_dir: str) -> list[tuple[str, str]]:
    """What is protected in a guarded git directory: (path, type), but for collab/runs and whatever else may be written. In a
    directory with too many files for that, samples stand for the others. An isolated review tree has no state."""
    if not _is_guarded(git_dir) or os.path.lexists(os.path.join(git_dir, "collab-gitdir")):
        return []
    found = _laid_out(os.path.join(git_dir, "collab"))
    for name in [*(os.path.join("collab", name) for name in _STATE_NAMES), "hooks", "config", "config.worktree"]:
        places = _laid_out(os.path.join(git_dir, name))
        found += places
        for directory in (path for path, kind in places if kind == "d"):
            entries = _entries(directory)
            samples = _SAMPLES.get(os.path.basename(name), ("x.json",)) if len(entries) == _MAX_ENTRIES else ()
            found += entries + [(os.path.join(directory, sample), "f") for sample in samples]
    return found


def _common_dirs(places: list[str]) -> list[str]:
    """The common git directories of the repositories around these places."""
    return list(dict.fromkeys(found[1] for found in map(_find_git_dirs, places) if found))


def _state_in(parts: list[str], is_guarded: bool) -> str:
    """The protected state that a path is or lies in, by its parts behind a git directory, which may be patterns of the
    shell; else "". Where nothing is guarded, only collab is protected."""
    first, *rest = parts
    if _matches("collab", first) and (first == "collab" or is_guarded):
        named = [name for name in _STATE_NAMES if rest and _matches(name, rest[0])]
        if named or not rest:
            return "/".join(["collab"] + named[:1])
    if is_guarded and _matches("hooks", first):
        return "hooks/pre-push" if rest[:1] == ["pre-push"] else "git/hooks"
    names = ("config", "config.worktree") if is_guarded and not rest else ()
    return next(("git/" + name for name in names if _matches(name, first)), "")


def _protected(path: str, is_guarded: bool, near=(), is_removed: bool = False) -> str:
    """The protected state that an absolute path is or lies in, by a label like collab/breakers; else "".

    Its parts may be patterns of the shell. `is_guarded` says whether that is asked in a guarded repository, where the
    configuration that the user has for all of them counts as well. `near` are the git directories that the session works
    with: no path tells by itself that a link in one of them leads to it. When the path `is_removed`, whatever lies in it
    goes as well, so then it may also be a directory around protected state, like the checkout.
    """
    holder, name = os.path.split(path.rstrip("/") or "/")
    beside = os.path.join(os.path.realpath(holder), name)  # a link as such, where it lies
    takes_all = is_removed and not os.path.islink(path)  # of a link, only the link goes

    def is_hit(depth: int | None) -> bool:
        return depth is not None and (depth == 0 or takes_all and depth > 0)

    for spelled in dict.fromkeys(map(os.path.normpath, (path, beside, os.path.realpath(path)))):
        parts = spelled.lower().rstrip("/").split("/")
        for place, label in _user_places():
            if (is_guarded or label in _PRIVATE_LABELS) and is_hit(_depth(place, parts)):
                return label
        git_dirs = dict.fromkeys([*(_dirs_around(spelled) or ()), *(_find_git_dirs(spelled) or ()), *near])
        for git_dir in git_dirs:
            depth = _depth(git_dir.lower(), parts)
            if depth is None:
                continue
            if depth >= 0:
                # Whoever replaces, fills or removes all of it does so with the state. An isolated tree in which work is
                # reviewed has none, only a note that says where it is, and is removed when the review is done.
                is_borrowed = depth > 0 and os.path.lexists(os.path.join(git_dir, "collab-gitdir"))
                if is_hit(depth) and not is_borrowed and _is_guarded(git_dir):
                    return "collab"
                continue
            label = _state_in(parts[depth:], _is_guarded(git_dir))
            if label:
                return label
        for place, label in (row for git_dir in git_dirs for row in _linked_state(git_dir)):
            depth = _depth(place, parts)
            if is_hit(depth) or depth is not None and depth < 0 and label != "collab":
                return label
        if parts[-1] == "pre-push" and _is_our_hook(spelled):  # wherever core.hooksPath leads
            return "hooks/pre-push"
    return ""


_STATE_TEXT_RE = re.compile(
    r"collab\W{1,8}(%s)(?![\w-])|(%s)" % ("|".join(map(re.escape, _STATE_NAMES)), "|".join(map(re.escape, _PRIVATE_LISTS)))
)
_GIT_TEXTS = (
    (r"hooks\W{1,8}pre-push", "hooks/pre-push"), (r"\.git\W{1,8}hooks\b", "git/hooks"), (r"\.git\W{1,8}config\b", "git/config"),
    (r"\.gitconfig\b", "git/global-config"), (r"core\.hookspath", "core.hooksPath"),
)


def _named_state(text: str, is_guarded: bool) -> str:
    """The protected state that a text names, when only the shell or another program knows the path; else ""."""
    low = text.lower()
    m = _STATE_TEXT_RE.search(low)
    if m:
        return "collab/" + m.group(1) if m.group(1) else m.group(2)
    return next((label for pattern, label in _GIT_TEXTS if is_guarded and re.search(pattern, low)), "")


# --------------------------------------------------------------------------------------------------
# Command lines
# --------------------------------------------------------------------------------------------------

_DOUBLE = r"\"[^\"\\]*(?:\\.[^\"\\]*)*\""
_TOKEN_RE = re.compile(  # a simple `$(...)`, `<(...)` or NAME=(...) belongs to its word
    r"(?P<gap>(?:[ \t\r]|\\\n)+|#[^\n]*)|(?P<sent>(?:\d+(?=[<>]))?(?:&>>?|<<<|<<-?|<>|<&|>>|>\||>&|[<>](?!\()))"
    r"|(?P<op>&&|\|\|?&?|;;?&?|[&()\n])|(?P<word>(?:[$<>]\([^()]*\)|(?<==)\([^()]*\)|`[^`]*`|\$'(?:[^'\\]|\\.)*'|'[^']*'|"
    + _DOUBLE + r"|\\(?:[^\n]|\Z)|\$|[^ \t\r\n;&|()<>`'\"\\$]+)+)",
    re.DOTALL,
)
_QUOTED_RE = re.compile("(" + _DOUBLE + r")|'[^']*'|\$'((?:[^'\\]|\\.)*)'|\\.", re.DOTALL)
_INNERMOST_RE = re.compile(r"[$<>]\(([^()]*)\)|`([^`]*)`")
_HEREDOC_RE = re.compile(r"(?<!<)<<(-?)(?!<)[ \t]*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\?([\w.-]+))")
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_]\w*=")
_VARIABLE_RE = re.compile(r"\$(?:(\w+|[@*])|\{(\w+|[@*])\})")
_PWD_RE = re.compile(r"\$\(\s*pwd(?:\s+-[LP])?\s*\)|`\s*pwd(?:\s+-[LP])?\s*`")
_BRACES_RE = re.compile(r"(?<!\$)\{([^{},]*(?:,[^{},]*)+)\}")
_MAX_SPELLINGS = 64
_MAX_CALLS = 512  # with more commands than that, a loop of the line goes round no more
_MAX_PATH = 4096  # what is longer names no file

_KEYWORDS = ("{", "!", "if", "then", "elif", "else", "while", "until", "do")
_SHELLS = ("bash", "sh", "zsh", "dash", "ksh", "source", ".")
_PYTHON_RE = re.compile(r"python[\d.]*\Z")
_SHELL_TEXT_RE = re.compile(r"-[A-Za-z]*[cn]")  # the next word is the program, or the script is only checked
_PYTHON_TEXT_RE = re.compile(r"-[BIESsuvOqbdPx]*[cm]")
# What starts the command behind its options, and the options of those that take a value.
_WRAPPERS = {
    "env": "uCS", "nohup": "", "timeout": "ks", "gtimeout": "ks", "nice": "n", "time": "fo", "sudo": "ughpCDRTrt",
    "command": "", "builtin": "", "exec": "a", "xargs": "aEIJLnPRSsd", "stdbuf": "ioe", "caffeinate": "tw", "setsid": "",
    "uv": "pwifPC", "poetry": "CP", "npx": "pcw",
}
_RUNNERS = ("uv", "poetry")  # they start a command only behind `run`
_LONG_VALUES = frozenset(
    "--unset --chdir --split-string --signal --kill-after --adjustment --user --group --arg-file --delimiter --max-args "
    "--max-procs --max-chars --process-slot-var --input --output --error --directory --project --package --python --with "
    "--with-requirements --with-editable --extra --only-group --no-group --env-file --index --index-url --default-index "
    "--extra-index-url --find-links --cache-dir --config-file --workspace --call".split()
)


def _is_literal(value: str) -> bool:
    return bool(value) and "$" not in value and "`" not in value


def _at_home(word: str) -> str:
    return os.path.expanduser(re.sub(r"\A\$(?:HOME|\{HOME\})(?=/|\Z)", "~", word))


def _spellings(word: str) -> list[str]:
    """`a/{b,c}` as the shell writes it out, in its order. What would become too many words is one pattern: `a/*`."""
    done, left = [], [word]
    while left:
        current = left.pop(0)
        m = _BRACES_RE.search(current)
        if m is None:
            done.append(current)
            continue
        parts = m.group(1).split(",")
        if len(done) + len(left) + len(parts) > _MAX_SPELLINGS:
            return [re.sub(r"(?<!\$)\{.*\}", "*", word, count=1, flags=re.DOTALL)]
        left[:0] = [current[: m.start()] + part + current[m.end() :] for part in parts]
    return done


class _Call:
    """A command: its words, the files that its output goes to, its directory, and what the line has done to its environment.
    Without words, it is what the next commands of a line begin with."""

    def __init__(self, cwd, sure=True, env=(), own=(), cleared=False, argv=(), targets=(), pattern="") -> None:
        self.cwd, self.sure = cwd, sure  # not sure: only the shell knows where `cd "$DIR"` went
        self.pattern = pattern  # where `cd ../*/` or `cd "$DIR/x"` went, as it is written; `cwd` is still the one before
        self.env, self.own, self.cleared = dict(env), dict(own), cleared  # None: taken away; own: not exported
        self.argv, self.targets = list(argv), list(targets)

    def but(self, argv=(), targets=()) -> _Call:
        return _Call(self.cwd, self.sure, self.env, self.own, self.cleared, argv, targets, self.pattern)

    @property
    def program(self) -> str:
        return self.name_of(self.argv[0] if self.argv else "")

    def name_of(self, word: str) -> str:
        """The name of a program in small letters, also of `CB=.../circuit-breaker.py; python3 "$CB" status`."""
        return os.path.basename(self.filled_in(word)).lower()

    def filled_in(self, word: str) -> str:
        """A word with the values that the line itself gives to `$NAME` and `${NAME}`, and with the directory for `$PWD` and
        `$(pwd)` as long as it is known. What only the shell knows stays."""
        here = self.cwd if self.sure and os.path.isabs(self.cwd) else None

        def value_of(m) -> str:
            name = m.group(1) or m.group(2)
            value = self.env.get(name, self.own.get(name, here if name == "PWD" else None))
            return m.group() if value is None else value

        text = word if here is None else _PWD_RE.sub(lambda m: here, word)
        text = _VARIABLE_RE.sub(value_of, text) if "$" in text else text
        return text if len(text) <= _MAX_PATH else word

    def words_of(self, text: str) -> list[str]:
        """What the shell makes of a word as it is written. A known variable that stands there alone and without quotes becomes
        each word of its value, or none: `GIT="git -C /w"; $GIT push`."""
        value = self.filled_in(text) if _VARIABLE_RE.fullmatch(text) else text
        return [_unquote(text)] if value == text or "$" in value or "`" in value else value.split()

    def literal(self, word: str) -> str:
        """A word with its variables filled in, when the line gives a value to each. A text with blanks, like the program behind
        `bash -c`, stays for whoever reads it."""
        text = word if re.search(r"\s", word) else self.filled_in(word)
        return text if _is_literal(text) else word

    def bind(self, name: str, value: str) -> None:
        (self.env if name in self.env else self.own)[name] = value

    def path_of(self, word: str) -> str:
        """Where a word leads from the directory of the command. When only the shell knows where that path begins, it is a mere
        text, which still says what it names: `$(git rev-parse --git-dir)/collab/slices`."""
        word = _at_home(word)
        base = self.pattern if not self.sure else self.cwd if _is_literal(word) else ""
        return word if word[:1] in ("$", "`", "~") else os.path.join(base, word)

    def go(self, word: str) -> None:
        word = _at_home(self.filled_in(word))
        text = self.path_of(word)
        if word == "-" or not _is_literal(text):
            self.sure, self.pattern = False, "" if word == "-" else text
            return
        place = _join(self.pattern or self.cwd, word)
        is_sure = self.sure or bool(self.pattern) or os.path.isabs(word)
        if _leads_anywhere(place):
            self.sure, self.pattern = False, place if is_sure else ""
        else:
            self.cwd, self.sure, self.pattern = place, is_sure, ""


def _without_bodies(line: str) -> str:
    """A command line without the text of its here-documents, which is no command. One without its end stays."""
    kept, ends = [], []
    for row in line.split("\n"):
        if not ends:
            kept.append(row)
            ends = [(dash, single or double or bare) for dash, single, double, bare in _HEREDOC_RE.findall(row)]
        elif (row.lstrip("\t") if ends[0][0] else row) == ends[0][1]:
            del ends[0]
    return line if ends else "\n".join(kept)


def _unquote(text: str) -> str:
    import shlex

    def plain(m) -> str:  # $'it\'s' is unknown to shlex
        return m.group() if m.group(2) is None else shlex.quote(re.sub(r"\\(.)", r"\1", m.group(2), flags=re.DOTALL))

    return "".join(shlex.split(_QUOTED_RE.sub(plain, text))) if re.search(r"['\"\\]", text) else text


def _substituted(text: str) -> list[str]:
    """The commands in the `$(...)`, `<(...)` and backquotes of a word, the innermost first."""
    found = []
    text = _QUOTED_RE.sub(lambda m: re.sub(r"\\.", "", m.group(1) or "", flags=re.DOTALL), text)
    m = _INNERMOST_RE.search(text)
    while m:
        found.append(m.group(1) or m.group(2) or "")
        text = text[: m.start()] + "$_" + text[m.end() :]
        m = _INNERMOST_RE.search(text)
    return found


def _behind_keywords(words: list) -> int:
    """Where a command itself begins, behind keywords and the `function NAME` in front of a body."""
    i = 0
    while i < len(words) and (words[i] in _KEYWORDS or words[i] == "function"):
        i += 2 if words[i] == "function" else 1
    return min(i, len(words))


def _loop_of(scope: _Call, words: list) -> tuple[str, list[str]] | None:
    """The variable of the loop that a command begins, and the values that it gets one after another, or None. Too many of
    them become patterns: one for each directory that they lie in, or a single one."""
    i = _behind_keywords(words)
    if words[i : i + 1] not in (["for"], ["select"]):
        return ("", []) if "while" in words[:i] or "until" in words[:i] else None
    if words[i + 2 : i + 3] != ["in"]:
        return "", []
    values = list(dict.fromkeys(value for word in words[i + 3 :] for value in _spellings(scope.filled_in(word))))
    if len(values) > _MAX_SPELLINGS:
        values = list(dict.fromkeys(os.path.join(os.path.dirname(value), "*") for value in values))
    return words[i + 1], values if len(values) <= _MAX_SPELLINGS else [os.path.commonprefix(values) + "*"]


def _parse(line: str, scope: _Call, depth: int = 0) -> list[_Call]:
    """The commands of a line, those in a `for` loop once for each value. Raises ValueError when a quote is left open."""
    calls: list[_Call] = []
    loops: list[tuple] = []  # of each that is open: its variable, the values still to come, and where its body begins
    scopes, words, targets, sent, at = [], [], [], "", 0  # sent: an operator like `>` that waits for its file
    while depth < 5 and at <= len(line):
        m = _TOKEN_RE.match(line, at) if at < len(line) else None
        if m is None and at < len(line):
            raise ValueError("a quote is left open")
        kind, text = (m.lastgroup, m.group()) if m else ("op", "\n")
        at += len(text)
        if kind == "sent":
            sent = text
        elif kind == "word":
            for inner in _substituted(text):
                calls += _parse(inner, scope.but(), depth + 1)
            if not sent:
                words += scope.words_of(text)
            elif ">" in sent:
                targets.append(_unquote(text))
            sent = ""
        elif kind == "op":
            if words or targets:
                calls += _calls_of(scope, words, targets, depth)
            loop, is_done = _loop_of(scope, words), words[:1] == ["done"]
            words, targets, sent = [], [], ""
            if loop:
                name, values = loop
                loops.append((name, values, at))
                if values:
                    scope.bind(name, values.pop(0))
            elif is_done and loops:
                name, values, start = loops[-1]
                if values and len(calls) < _MAX_CALLS:
                    scope.bind(name, values.pop(0))
                    at = start
                    continue
                loops.pop()
            if text == "(":
                scopes.append(scope)
                scope = scope.but()
            elif text == ")" and scopes:
                scope = scopes.pop()
    return calls


def _calls_of(scope: _Call, words: list, targets: list, depth: int) -> list[_Call]:
    """A command without what stands before it, and what it runs in turn. `cd`, `export` and the like change the scope."""
    call, given = scope.but(words, targets), {}
    del call.argv[: _behind_keywords(call.argv)]
    while call.argv and _ASSIGNMENT_RE.match(call.argv[0]):
        name, _, value = call.argv.pop(0).partition("=")
        call.env[name] = given[name] = call.filled_in(value)
    if not call.argv:
        scope.own.update(given)  # one that is exported already stays so
        scope.env.update((name, value) for name, value in given.items() if name in scope.env or name in _HOME_VARIABLES)
        return [call]
    call.argv = [scope.literal(word) for word in call.argv]  # not by what this command itself sets: `A=1 echo "$A"`
    _unwrap(call)
    program, args = call.program, call.argv[1:]
    names = [arg for arg in args if not arg.startswith("-")]
    if program in ("cd", "pushd", "popd"):
        scope.go("-" if "-" in args or program == "popd" else "".join(names[:1]) or "~")
    elif program in ("export", "declare", "typeset", "readonly", "local", "unset"):
        for name, eq, value in (arg.partition("=") for arg in names):
            name = name.partition("[")[0]
            value = scope.filled_in(value) if eq else scope.own.get(name, "")
            call.env[name] = scope.env[name] = None if program == "unset" else value
    elif program == "eval":
        return [call] + _parse(" ".join(args), scope, depth + 1)
    elif program in _SHELLS:
        i, option = _behind_options(args, _SHELL_TEXT_RE, "oO")
        inner, given = call.but(), args[i + 1 :]
        if given:  # `sh -c 'rm "$1"' _ FILE`
            every = " ".join(given[1:])
            inner.own.update({"@": every, "*": every, **{str(n): word for n, word in enumerate(given)}})
        return [call] + (_parse(args[i], inner, depth + 1) if "c" in option and i < len(args) else [])
    elif program == "circuit-breaker.py" and args[:1] == ["test"] and "--" in args and depth < 5:
        return [call] + _calls_of(call.but(), args[args.index("--") + 1 :], [], depth + 1)
    elif program in _FINDERS and depth < 5:
        return [call] + _started_by_find(call, depth + 1)
    return [call]


_FINDERS = ("find", "gfind")
_FIND_RUNS = ("-exec", "-execdir", "-ok", "-okdir")
_FIND_WRITES = ("-delete", "-fprint", "-fprint0", "-fprintf", "-fls")
_FIND_SAME = {"-not": "!", "-or": "-o", "-and": "-a"}
# These take a word, which is no test itself: `-name -delete`, `-regex '('`. `-fprintf` takes two.
_FIND_VALUED_RE = re.compile(
    r"-(?:i?(?:name|path|wholename|regex|lname)|x?type|(?:max|min)depth|[acmB](?:min|time|newer)|newer(?:[aBcm][aBcmt])?|size|"
    r"perm|user|group|uid|gid|links|inum|samefile|fstype|flags|used|context|regextype|files0-from|xattrname|printf|fprint0?|"
    r"fls)\Z"
)


def _find_starts(args: list) -> tuple[list[str], int]:
    """The paths that find begins at, and where its expression does. Without any it begins at `.`, or not at all."""
    starts, i = [], 0
    while i < len(args) and re.match(r"-(?:[EHLPXdsx]+|O\d*|[Df]|-)\Z", args[i]):
        starts += args[i + 1 : i + 2] if args[i] == "-f" else []
        i += 2 if args[i] in ("-D", "-f") else 1
    while i < len(args) and args[i][:1] != "-" and args[i] not in ("(", ")", "!", ","):
        starts.append(args[i])
        i += 1
    return starts or ["."], i


def _end_of_run(args: list, i: int) -> int:
    """Where the command behind the `-exec` at this place ends: at `;`, or at a `+` behind `{}`."""
    return next((j for j in range(i + 1, len(args)) if args[j] == ";" or args[j - 1 : j + 1] == ["{}", "+"]), len(args))


def _find_steps(args: list) -> list[tuple[str, list[str]]]:
    """The expression of find: each test, action and operator with the words that belong to it. What does nothing, as `-a`, is
    left out, and `-d` in front of the paths is one of them."""
    i = _find_starts(args)[1]
    steps = [("-d", [])] if any(re.match(r"-[EHLPXsx]*d[EHLPXdsx]*\Z", arg) for arg in args[:i]) else []
    while i < len(args):
        name = _FIND_SAME.get(args[i], args[i])
        is_level = name == "-depth" and re.match(r"[-+]?\d+\Z", "".join(args[i + 1 : i + 2]))  # of BSD
        end = i + 1 + (2 if name == "-fprintf" else 1 if is_level or _FIND_VALUED_RE.match(name) else 0)
        if name in _FIND_RUNS:
            end = _end_of_run(args, i)
        steps += [(name, args[i + 1 : end])] if name != "-a" else []
        i = end + 1 if name in _FIND_RUNS else end
    return steps


def _started_by_find(call: _Call, depth: int = 1) -> list[_Call]:
    """The commands that find runs on what it finds."""
    runs = [words for name, words in _find_steps(call.argv[1:]) if name in _FIND_RUNS]
    return [started for words in runs for started in _calls_of(call.but(), words, [], depth)]


def _behind_options(args: list, ends, valued: str) -> tuple[int, str]:
    """Where the first word behind the options of an interpreter is, and the option that ends them, if one does."""
    i = 0
    while i < len(args) and args[i][:1] in ("-", "+") and len(args[i]) > 1:
        is_long = args[i].startswith("--")
        if not is_long and ends.match(args[i]):
            return i + 1, args[i]
        i += 2 if not is_long and args[i][-1] in valued else 1
    return i, ""


def _unwrap(call: _Call) -> None:
    """Take away what only starts another command, and the interpreter in front of a script."""
    import shlex

    while call.program in _WRAPPERS:
        program, rest = call.program, call.argv[1:]
        if program == "command" and "".join(rest[:1]) in ("-v", "-V"):
            return  # it only looks for one
        starts_nothing, takes_variables = program in _RUNNERS, program in ("env", "sudo")
        while rest and (
            rest[0][:1] == "-" or starts_nothing and rest[0] == "run" or takes_variables and _ASSIGNMENT_RE.match(rest[0])
        ):
            word = rest.pop(0)
            if word == "run":
                starts_nothing = False
                continue
            name, eq, value = word.partition("=")
            if word[:1] != "-":
                call.env[name] = value
                continue
            if word == "--":
                break
            takes_value = name in _LONG_VALUES and not eq
            if word[:2] != "--":
                i = next((i for i, letter in enumerate(word) if letter in _WRAPPERS[program]), len(word))
                call.cleared = call.cleared or program == "env" and (word == "-" or "i" in word[:i])
                name, value, takes_value = "-" + word[i : i + 1], word[i + 1 :], i + 1 == len(word)
            if takes_value:
                value = rest.pop(0) if rest else ""
            if program == "env":
                call.cleared = call.cleared or name.startswith("--ignore-e")
                if name in ("-u", "--unset"):
                    call.env[value] = None
                elif name in ("-C", "--chdir"):
                    call.go(value)
                elif name in ("-S", "--split-string"):
                    rest = shlex.split(value) + rest
            elif name == "--directory" or program == "poetry" and name == "-C":
                call.go(value)
        if starts_nothing:
            return  # `uv sync`
        call.argv = rest[1:] if program in ("timeout", "gtimeout") else rest
    if call.program in _SHELLS or _PYTHON_RE.match(call.program):
        kinds = (_SHELL_TEXT_RE, "oO") if call.program in _SHELLS else (_PYTHON_TEXT_RE, "WX")
        i, option = _behind_options(call.argv[1:], *kinds)
        if not option and call.argv[i + 1 :] and call.argv[i + 1] != "-":
            call.argv = call.argv[i + 1 :]


# --------------------------------------------------------------------------------------------------
# PreToolUse
# --------------------------------------------------------------------------------------------------

_EDIT_TOOLS = ("edit_file", "write_file")
# The rule that a denial goes on record under, by how its reason begins, when that names none itself.
_DENIAL_RULES = (("PROTECTED_STATE", "protected_state"), ("PUSH_GATE", "push_gate"), ("MAIN_BROKEN", "main_broken"))


def _decision(kind: str, reason: str) -> dict:
    return {"decision": kind, "reason": reason}


def pre_tool_use(payload: dict) -> dict:
    name, args = _tool_call(payload)
    judge = {"swarm": _pre_swarm, "run_command": _pre_command}.get(name) or (_pre_edit if name in _EDIT_TOOLS else None)
    result = judge(payload, args) if judge else {}
    if result.get("decision") == "deny":
        _record_denial(payload, name, args, result.get("reason") or "")
    return result


def _denial_meta(reason: str) -> tuple[str, str | None, str]:
    """(rule, required action, scope) of a denial, by the first line of its reason. The scope is "" when it names none."""
    first = reason.partition("\n")[0]
    if first.startswith(("CIRCUIT_BREAKER_GUARD ", "CIRCUIT_BREAKER_OPEN ")):
        fields = dict(re.findall(r" (rule|required_action|scope)=(\S+)", first))
        return fields.get("rule") or "hook_guard", fields.get("required_action"), fields.get("scope") or ""
    return next((rule for head, rule in _DENIAL_RULES if first.startswith(head)), "hook_guard"), None, ""


def _record_denial(payload: dict, tool: str, args: dict, reason: str) -> None:
    """Put a denial on record where a swarm works: the name of the tool, and nothing of what it was to do.

    Whatever goes wrong here changes nothing about the answer.
    """
    try:
        if os.environ.get("AHOO_SWARM_NO_TELEMETRY") == "1":
            return
        cwd = _cwd(payload, args)
        places = [_join(cwd, _edit_target(args))] if tool in _EDIT_TOOLS else []
        places += [cwd, *_workspaces(payload), *_named_places(_command_line(args), cwd)]
        cb, ctx = _swarm_at(next(filter(_is_active, places), ""))
        if ctx is not None:
            rule, required_action, scope_key = _denial_meta(reason)
            scope_key = scope_key or ("branch:" + ctx["branch"] if ctx.get("branch") else "repo")
            cb.record_hook_denial(ctx["git_common_dir"], scope_key, rule, required_action, tool)
    except Exception:
        pass


def _named_places(line: str, cwd: str) -> list[str]:
    """Whatever may be a path among the first words of a line."""
    words = [word for word in re.split(r"[\s'\"\\;|&()<>`=,]+", line)[:200] if word]
    return [_join(cwd, word[2:] if word.startswith("-C") else word) for word in words]


def _pre_edit(payload: dict, args: dict) -> dict:
    target = _edit_target(args)
    if not target:
        return {}
    directory = _cwd(payload, args)
    # In any repository, and before the git directory is exempted: this is what the other answers rest on.
    written = os.path.join(directory, os.path.expanduser(target))  # with its `..`, which may stand behind a link
    places = [directory, *_workspaces(payload)]
    is_guarded = any(map(_is_guarded, places))
    label = _protected(written, is_guarded, _common_dirs(places)) if os.path.isabs(written) else ""
    if label:
        return _refuse_state(label)
    target = _join(directory, target)
    cb, ctx = _swarm_at(target)
    if ctx is None or not cb.has_swarm_state(ctx["git_common_dir"]):
        return {}
    gitdir, root = ctx["git_common_dir"], ctx["worktree_root"]
    artifacts = _text(payload, "artifactDirectoryPath") or None
    # Prompts, receipts and artifacts are how one gets out of an open breaker.
    for private in {gitdir, ctx["git_dir"]}:
        if cb.classify_path(target, root, private, artifacts)[1] in ("gitdir", "artifact_dir", "outside_worktree"):
            return {}

    info = _inspect(cb, ctx)
    # The breaker of the repository is about the Claude CLI, and says nothing against an edit.
    breaker = _blocking_breaker(cb, gitdir, info, with_repo=False)
    if breaker is not None:
        return _decision("deny", cb.format_breaker_directive(breaker))
    active, guard = info["slice"] or info.get("settled") or {}, info.get("guard")
    # A T1 slice asks for no run, but its change may be none of T1 any more, also when a review has closed the slice
    # meanwhile. No command is asked that: it takes git.
    may_outgrow = bool(active) and not active.get("routed") and cb.tier_rank(active.get("tier") or "") < cb.ROUTED_MIN_TIER
    if not guard and not may_outgrow:
        return {}
    if not cb.classify_path(target, root, gitdir, artifacts, active.get("test_paths"))[0]:
        return {}
    if not guard:  # nothing is stored about it: whoever takes back what was too much may go on
        guard = cb.floor_guard(gitdir, ctx, info, target)
    elif info["routing_required"]:
        # From now on, lowering the tier in the slice file does not help any more.
        cb.record_guard_touch(gitdir, ctx["branch"], info["slice"], lock_timeout=LOCK_TIMEOUT, cwd=root)
    return _decision("deny", guard["message"]) if guard else {}


def _pre_swarm(payload: dict, args: dict) -> dict:
    model, cwd = _text(args, "model", "Model").strip(), _cwd(payload, args)
    if not model or model == SWARM_MODEL or not any(map(_is_active, [cwd, *_workspaces(payload)])):
        return {}
    cb = _breaker()
    ctx = _session_context(cb, payload, cwd)
    if ctx is None or not cb.has_slices_or_claims(ctx["git_common_dir"]):
        return {}
    reason = "Swarm model %s differs from the locked default %s and requires user approval."
    return _decision("ask", reason % (cb.sanitize_message_token(model), SWARM_MODEL))


def _pre_command(payload: dict, args: dict) -> dict:
    """The strictest answer to any of the commands of a line, each judged by itself."""
    line, cwd, worst = _without_bodies(_command_line(args)), _cwd(payload, args), {}
    try:
        calls = _parse(line, _Call(cwd))
    except ValueError:
        return _judge_unparsed(line, cwd)
    for call in calls:
        try:
            found = _judge_call(call, [cwd, *_workspaces(payload)])
        except Exception as exc:  # a question without an answer must not silence the others
            _note(exc)
            continue
        if DECISION_RANK.get(found.get("decision"), 0) > DECISION_RANK.get(worst.get("decision"), 0):
            worst = found
    return worst


# What a line may not mention that nobody can parse, in small letters: in any repository, and next to circuit-breaker.py.
_GUARDED_WORDS_RE = re.compile(
    r"private-deny|leak-allow|hookspath|pre-push|\.git/(?:config|hooks)|ahoo_swarm_(?:skip_push|test_|pass_env|required_)"
    r"|git_(?:graft_file|replace_ref|shallow_file)|" + _STATE_TEXT_RE.pattern
)
_CB_PRIVATE_RE = re.compile(r"push-token\s+issue|\brecord\b(?!-)|preflight|doctor-passed|install-hooks")


def _judge_unparsed(line: str, cwd: str) -> dict:
    """What the shell may understand and this hook does not. Refused only when it mentions what is guarded."""
    text = line.lower() + "\n" + re.sub(r"\\\n|[\\'\"]", "", line.lower())  # pu''sh is push
    is_private = "circuit-breaker" in text and _CB_PRIVATE_RE.search(text)
    if "circuit-breaker" in text and re.search(r"\boverride\b", text) and not is_private:
        return _decision(
            "force_ask",
            "This command line could not be parsed, and it mentions circuit-breaker.py override, which only the user can "
            "decide on. Write it as a simpler command, or let the user give an explicit confirmation.",
        )
    if not is_private and not _GUARDED_WORDS_RE.search(text):
        is_push = re.search(r"\bgit\b", text) and re.search(r"\b(?:push|send-pack)\b", text)
        if not is_push or not any(map(_is_active, [cwd, *_named_places(line, cwd)])):
            return {}
    return _decision(
        "deny",
        "Command line could not be parsed safely and mentions a protected operation or path; rewrite as a simpler command.",
    )


def _judge_call(call: _Call, places: list[str]) -> dict:
    """The answer to one command of a session that works in these places."""
    is_guarded, near = _is_guarded(call.cwd), _common_dirs([call.cwd, *places])
    label = _written_state(call.but(targets=call.targets), is_guarded, near)
    if not label and is_guarded and call.program != "git" and _moves_hooks(call):
        label = "core.hooksPath"
    if label:
        return _refuse_state(label)
    name = next((name for name in _USER_VARIABLES if name in call.env), "")
    name = name or (_moved_home(call) if call.program in _HOME_READERS else "")
    if name:
        return _refuse_variable(name)
    judge = _JUDGES.get(call.program)
    found = judge(call) if judge else {}
    if not call.argv or found.get("decision") == "deny" or _is_own_script(call) or _is_reading(call):
        return found
    label = _written_state(call, is_guarded, near)
    if not label and call.program in _FINDERS:
        label = _found_state(call, is_guarded, near)
    if label:
        return _refuse_state(label)
    return max([found, *_judge_started(call)], key=lambda answer: DECISION_RANK.get(answer.get("decision"), 0))


_TEST_RUNNERS = ("pytest", "py.test", "unittest", "jest", "vitest", "mocha")


def _judge_started(call: _Call) -> list[dict]:
    """The answers to circuit-breaker.py where another program is given it with what to do, and may well start it."""
    starts = [i for i, word in enumerate(call.argv) if i and call.name_of(word) == "circuit-breaker.py"]
    return [_judge_circuit_breaker(call.but(call.argv[i:])) for i in starts if not _runs_tests(call, call.argv[:i])]


def _runs_tests(call: _Call, words: list) -> bool:
    """Whether a command that begins with these words runs tests, as `pytest`, `python3 -m pytest` and `pnpm exec jest` do.
    A script that it names is one to test, and is not started: `pytest tests/circuit-breaker.py -k override`."""
    for before, word in zip(["", *words], words):
        if call.name_of(word) in _TEST_RUNNERS and (before == "-m" or before[:1] != "-"):
            return True
    return call.program in ("node", "nodejs") and any(word.startswith("--test") for word in words)


# --------------------------------------------------------------------------------------------------
# Protected state and variables on a command line
# --------------------------------------------------------------------------------------------------

_READERS = frozenset(
    "ls cat head tail less more grep egrep fgrep rg jq stat file wc diff cmp comm cut tr nl column od strings tac du readlink "
    "realpath basename dirname pwd echo printf test [ [[ man which type command shasum sha1sum sha256sum md5 md5sum cksum : "
    "true false cd pushd popd export declare typeset readonly local unset set eval read for case select } done fi esac "
    "hexdump bat shellcheck".split()
)
_READERS_UNLESS = {  # they only read as long as no word matches
    "sed": r"-[nErsuz]*[iI]|--in-place", "yq": r"-[A-Za-z]*i|--in-?place", "tree": r"-o",
}
_GIT_READS = frozenset(
    "status log diff show rev-parse rev-list branch for-each-ref show-ref merge-base merge-tree ls-remote ls-files ls-tree "
    "cat-file blame grep reflog check-ignore remote help version".split()
)
# The scripts of this plugin, which write its state by right. Any project may have others by the names of the second ones.
_OWN_SCRIPTS = (
    "circuit-breaker.py", "claude-run.sh", "ship.sh", "ship-gate.sh", "leak-scan.sh", "slice-check.py", "push-gate.py",
    "doctor.sh", "review-tree.sh", "claim-check.py", "change-evidence.py",
)
_GENERIC_SCRIPTS = ("claim.sh", "record-outcome.sh", "sync-outcomes.sh", "reconcile.sh", "retro.sh", "kpi.sh")
_INTERPRETERS = ("node", "nodejs", "bun", "perl", "ruby")  # and Python
# Their options behind which a program text stands, or in one word with it, and those by which what it prints replaces a file.
_CODE_TEXT_RE = re.compile(
    r"python[\d.]* -[BIESsuvOqbdPx]*c|(?:node|nodejs|bun) (?:-p?e|-p|--(?:eval|print)(?![\w-]))|perl -[0-7acflnpsStTuUwWX]*[eE]"
    r"|ruby -[0-7alnpsSUvwW]*e"
)
_IN_PLACE_RE = re.compile(r"(?:perl|ruby) -[0-7acflnpsStTuUvwWX]*i")
# How a program text in any of them writes or removes a file, or runs another program or text: by the mode of an `open`, which
# is a word of its own or, in Perl, stands in front of the file, and by the names of calls.
_WRITE_CALL_RE = re.compile(
    r"""\bopen\w*\b[^;\n]{0,300}?(?:[,=]\s*['"][rbt]*[wax+][bt+]*['":]|,\s*['"]\s*(?:\+?>|\+<|\|-|-\|))"""
    r"""|\bopen\s*\(?\s*['"]\s*\||\bO_(?:WRONLY|RDWR|CREAT|TRUNC|APPEND)"""
    r"""|(?<!stdout)(?<!stderr)(?<!STDOUT)(?<!STDERR)(?<!stdout\.buffer)\.(?:bin)?write\b"""
    r"""|(?:write|append|copy)File|write_(?:text|bytes)|createWriteStream|(?:rm|cp|link|utimes|exec|spawn)Sync|\b(?:rm|cp)\s*\("""
    r"""|\b(?:unlink|renames?|truncate|rmdir|mkdir|chmod|chown|symlink|popen|system)(?:Sync)?\b|rmtree|remove_tree|link_to"""
    r"""|\.touch\b|\bos\.(?:remove|replace|makedirs|link|utime|exec|spawn|posix_spawn)|shutil|subprocess|child_process|runpy"""
    r"""|inplace|FileUtils|File\.delete|\bqx\b|%x\W|(?<![.\w])(?:exec|eval|spawn)\b\s*[('"]"""
)

_USER_VARIABLES = (
    "AHOO_SWARM_SKIP_PUSH_GATE", "AHOO_SWARM_TEST_HOME", "AHOO_SWARM_PASS_ENV", "AHOO_SWARM_REQUIRED_CHECKS",
    "AHOO_SWARM_TEST_LIMIT", "GIT_GRAFT_FILE", "GIT_REPLACE_REF_BASE", "GIT_SHALLOW_FILE",
)
# Whoever sets HOME for one of these has it read other lists and write its records elsewhere, and with the others git or gh
# asks another configuration or repository. To take them away does the same.
_HOME_READERS = ("ship.sh", "ship-gate.sh", "leak-scan.sh", "circuit-breaker.py")
_HOME_VARIABLES = ("HOME", "XDG_CONFIG_HOME", "GH_REPO")


def _written_state(call: _Call, is_guarded: bool, near) -> str:
    """The protected state that a command sends its output to, writes or takes away, as far as its words tell; else ""."""

    def first(call: _Call, words: list, removed=()) -> str:
        return next(filter(None, (_label(call, word, is_guarded, near, word in removed) for word in words)), "")

    label = first(call, [word for target in call.targets for word in _spellings(target)])
    if label or not call.argv or _is_own_script(call) or _is_reading(call):
        return label
    writer = call.but([word for arg in call.argv for word in _spellings(arg)])
    writer = _behind_git_options(writer) if call.program == "git" else writer
    stated = _awk_outputs(call.argv[1:]) if call.program == "awk" else None  # `{a, b}` is no brace expansion there
    removed = _removed_paths(writer)
    words = [*writer.targets, *(_written_paths(writer) if stated is None else stated), *removed]
    label = _coded_state(call, is_guarded) or first(writer, words, removed)
    return "" if call.program == "mkdir" and label in ("collab", "gemini/config") else label


def _is_own_script(call: _Call) -> bool:
    """Whether a command is a script of this plugin. A file by one of the generic names has to lie where a plugin has it."""
    path = os.path.realpath(_join(call.cwd, call.argv[0]))
    is_elsewhere = os.path.lexists(path) and not re.search(r"/skills/[^/]+/scripts/[^/]+\Z", path)
    return call.program in _OWN_SCRIPTS or call.program in _GENERIC_SCRIPTS and not is_elsewhere


def _is_reading(call: _Call) -> bool:
    program, args = call.program, call.argv[1:]
    if program == "git":
        rest = _git_call(args)[1]
        if rest[:1] == ["config"]:
            return not _writes_config(rest[1:])
        return not rest or rest[0] in _GIT_READS and not any(arg.startswith("--output") for arg in rest)
    if program in _FINDERS:  # it reads when all that it starts does, as in `find .git/collab -exec cat {} +`
        started = [c for c in _started_by_find(call) if c.argv or c.targets]
        is_quiet = all(set(c.targets) <= {"/dev/null"} and _is_reading(c) for c in started)
        return is_quiet and not any(name in _FIND_WRITES for name, _ in _find_steps(args))
    if program == "awk":
        return _awk_outputs(args) == []
    if program in _READERS_UNLESS:
        return not any(re.match(_READERS_UNLESS[program], arg) for arg in args)
    if (program in _INTERPRETERS or _PYTHON_RE.match(program)) and _is_given_text(call):
        writes = any(map(_WRITE_CALL_RE.search, _codes_of(call))) or any(_IN_PLACE_RE.match(program + " " + arg) for arg in args)
        return not writes
    if _PYTHON_RE.match(program):
        i, option = _behind_options(args, _PYTHON_TEXT_RE, "WX")
        files = [arg for arg in args[i + 1 :] if not arg.startswith("-")]
        return "m" in option and (args[i : i + 1] == ["py_compile"] or args[i : i + 1] == ["json.tool"] and len(files) < 2)
    return program in _READERS or program in _SHELLS  # what a shell runs is judged by itself


def _behind_git_options(call: _Call) -> _Call:
    """A git command without the options of git itself. They say where it works, so `--git-dir=.git` names no file that it
    writes. A worktree that they name is where its files go."""
    opts, rest = _git_call(call.argv[1:])
    settings = [value.partition("=") for name, value in opts if name == "-c"]
    trees = [value for name, value in opts if name == "--work-tree"]
    trees += [value for name, _, value in settings if name.lower() == "core.worktree"]
    moved = call.but([call.argv[0], *rest], trees)
    for value in (value for name, value in opts if name == "-C" and value):
        moved.go(value)
    return moved


# What follows these is left alone, or is the repository that a program works for.
_LEFT_ALONE_RE = re.compile(r"(?:--(?:exclude|ignore|skip)(?:-(?:dirs?|patterns?))?|--git-dir|GIT_DIR)\Z")
_FIND_TESTS = ("-path", "-ipath", "-wholename", "-iwholename", "-name", "-iname")
_FIND_ALWAYS = frozenset(  # what is true for every file, among it all actions but the commands that find starts
    "-true -print -print0 -printf -ls -prune -quit -d -depth -maxdepth -mindepth -xdev -mount -x -follow -noleaf -daystart -warn "
    "-nowarn -ignore_readdir_race -noignore_readdir_race -regextype -delete -fprint -fprint0 -fprintf -fls".split()
)


def _touched(call: _Call) -> list[str]:
    """The arguments of a command but for what it leaves alone: `tar --exclude=.git`, `find . -path ./.git -prune -o ...`."""
    args, pruned, is_find = call.argv[1:], 0, call.program in _FINDERS
    for i, arg in enumerate(args if is_find else ()):
        if arg == "-prune" and next((word for word in args[i + 1 :] if word != ")"), "") in ("-o", "-or"):
            pruned = i  # any test before that names what is left out

    def is_left_alone(i: int) -> bool:
        option = args[i - 1] if i else ""
        if is_find and option in _FIND_TESTS:
            return i < pruned or next((word for word in reversed(args[: i - 1]) if word != "("), "") in ("!", "-not")
        return bool(_LEFT_ALONE_RE.match(option) or _LEFT_ALONE_RE.match(args[i].partition("=")[0]))

    return [arg for i, arg in enumerate(args) if not is_left_alone(i)]


def _find_test(name: str, value: str, shown: str, kind: str, depth: int) -> int:
    """What a test of find says of a file, which it prints as `shown`: 2 is yes, 0 is no, and 1 that nobody knows here."""
    if name in _FIND_TESTS:
        text = shown if name.endswith(("path", "wholename")) else os.path.basename(shown.rstrip("/"))
        text, value = (text.lower(), value.lower()) if name[1] == "i" else (text, value)
        if not _is_literal(value) or re.search(r"\\|\[[\^:]", value):  # what is in the variable, or Python reads otherwise
            return 1
        return 2 if _is_like(text, value) else 0
    if name == "-type" or name == "-xtype" and kind != "l":
        return 2 if kind in value.split(",") else 0
    if name == "-depth" and value:
        level = int(value.lstrip("+-"))
        return 2 if (depth > level if value[0] == "+" else depth < level if value[0] == "-" else depth == level) else 0
    return 2 if name in _FIND_ALWAYS else 0 if name == "-false" else 1


def _find_effects(steps: list, shown: str, kind: str, depth: int) -> tuple[list, bool]:
    """The `-delete` and `-exec` steps that find may come to for a file, and whether it surely goes no deeper there."""
    effects, is_pruned, left = [], False, list(steps)

    # Each of these takes how surely find comes there, and gives how surely it is true: both as _find_test() says it.
    def one(reach: int) -> int:
        nonlocal is_pruned
        name, words = left.pop(0)
        if name == "!":
            return 2 - one(reach) if left else 0
        if name == "(":
            value = either(reach)
            del left[:1]
            return value
        is_pruned = is_pruned or name == "-prune" and reach == 2
        if reach and (name == "-delete" or name in _FIND_RUNS):
            effects.append((name, words))
        return _find_test(name, "".join(words[:1]), shown, kind, depth)

    def both(reach: int) -> int:
        value = 2
        while left and left[0][0] not in ("-o", ",", ")"):
            value = min(value, one(min(reach, value)))
        return value

    def either(reach: int) -> int:
        value = both(reach)
        while left and left[0][0] != ")":
            is_list = left.pop(0)[0] == ","
            value = both(reach) if is_list else max(value, both(min(reach, 2 - value)))
        return value

    either(2)
    return effects, is_pruned


def _places_below(call: _Call, start: str, is_guarded: bool, near) -> list[list[tuple[str, str, str]]]:
    """For each protected place below a start path of find the way there, from that path on: (path, type, as find prints it)."""
    word = _at_home(call.filled_in(start))
    path = call.path_of(word)
    if not _is_literal(path) or not os.path.isabs(path):
        return []
    path, found = os.path.realpath(path), []
    places = [row for git_dir in dict.fromkeys([*near, *_common_dirs([path])]) for row in _state_files(git_dir)]
    places += [row for p, label in _user_paths() if is_guarded or label in _PRIVATE_LABELS for row in _laid_out(p)]
    parts = path.lower().rstrip("/").split("/")
    for place, kind in places:
        depth = _depth(place.lower(), parts)
        if depth is None or depth < 0:
            continue
        names = place.split("/")
        top, below = "/".join(names[: len(names) - depth]) or "/", names[len(names) - depth :]
        shown = top if re.search(r"[*?\[]", word) else word
        way = [(os.path.join(top, *below[:i]), "d", os.path.join(shown, *below[:i])) for i in range(depth)]
        found.append([*way, (place, kind, os.path.join(shown, *below))])
    return found


def _found_state(call: _Call, is_guarded: bool, near) -> str:
    """The protected state below the start paths of find that it deletes, or hands to a command that writes it; else ""."""
    args = call.argv[1:]
    steps = _find_steps(args)
    if not any(name == "-delete" or name in _FIND_RUNS and "{}" in " ".join(words) for name, words in steps):
        return ""
    # `-delete` implies `-depth`: what a directory holds comes before it, so there `-prune` keeps nothing.
    is_deep = any(name in ("-delete", "-d") or name == "-depth" and not words for name, words in steps)
    levels = {name: int(words[0]) for name, words in steps if name in ("-mindepth", "-maxdepth") and "".join(words).isdigit()}
    judged = set()

    def label_of(name: str, words: list, path: str, kind: str) -> str:
        if name == "-delete":  # which takes a directory only when it is empty
            return _protected(path, is_guarded, near) if kind != "d" else ""
        key = (" ".join(words), os.path.dirname(path), kind)
        if key in judged or "{}" not in key[0]:
            return ""
        judged.add(key)  # one file stands for all others in its directory
        started = _calls_of(call.but(), [word.replace("{}", path) for word in words], [], 3)
        return next(filter(None, (_written_state(c, is_guarded, near) for c in started)), "")

    for start in (word for given in _find_starts(args)[0] for word in _spellings(given)):
        is_left = {}  # by path: whether find goes no deeper there
        for way in _places_below(call, start, is_guarded, near):
            for depth, (path, kind, shown) in enumerate(way[: levels.get("-maxdepth", len(way)) + 1]):
                if path not in is_left and depth >= levels.get("-mindepth", 0):
                    effects, is_pruned = _find_effects(steps, shown, kind, depth)
                    is_left[path] = is_pruned and not is_deep
                    label = next(filter(None, (label_of(*effect, path, kind) for effect in effects)), "")
                    if label:
                        return label
                if is_left.get(path):
                    break
    return ""


def _options_of(args: list, valued: str, long_valued=()) -> tuple[list, list]:
    """The options of a command, each with its value or "", and its other words. A value belongs to the letters in `valued`
    and to the names in `long_valued`, which may be cut short."""
    options, words, rest = [], [], list(args)
    while rest:
        word = rest.pop(0)
        if word == "--":
            words += rest
            break
        if word[:1] != "-" or word == "-":
            words.append(word)
            continue
        name, eq, value = word.partition("=")
        takes_value = not eq and any(known.startswith(name) for known in long_valued)
        if word[:2] != "--" and not takes_value:  # `-czf FILE`: each letter is an option, up to the first with a value
            i = next((i for i, letter in enumerate(word) if letter in valued), len(word))
            options += [("-" + letter, "") for letter in word[1:i]]
            if i == len(word):
                continue
            name, value, takes_value = "-" + word[i], word[i + 1 :], i + 1 == len(word)
        options.append((name, rest.pop(0) if takes_value and rest else value))
    return options, words


def _stated_outputs(program: str, args: list) -> list[str] | None:
    """What a program writes that has a place of its own for that, and only reads its other words. None for all others."""
    if program in ("sort", "base64"):
        options = _options_of(args, "koStT" if program == "sort" else "biow", ("--output",))[0]
        return [value for name, value in options if name == "-o" or name.startswith("--o")]
    if program == "uniq":  # uniq [INPUT [OUTPUT]]
        return _options_of(args, "fsw", ("--skip-fields", "--skip-chars", "--check-chars"))[1][1:2]
    if program == "xxd":  # xxd [INFILE [OUTFILE]], with -r as well; it takes no letters together
        return _options_of(args, "", ("-cols", "-groupsize", "-len", "-name", "-offset", "-seek"))[1][1:2]
    if program == "scp":
        return _options_of(args, "cDFiJloPSX")[1][-1:]
    judge = {"tar": _tar_outputs, "zip": _zip_outputs, "rsync": _rsync_outputs}.get(program)
    return judge(args) if judge else None


_RSYNC_VALUED = (
    "--exclude --include --filter --exclude-from --include-from --files-from --rsh --rsync-path --log-file --log-file-format "
    "--out-format --backup-dir --partial-dir --temp-dir --compare-dest --copy-dest --link-dest --suffix --bwlimit --timeout "
    "--port --password-file --max-size --min-size --max-delete --chmod --chown".split()
)


def _rsync_call(args: list) -> tuple[list, list]:
    """The options and the paths of rsync. With --dry-run or --list-only it copies and removes nothing, so then there are no
    paths."""
    options, words = _options_of([arg for arg in args if arg not in ("--backup", "--partial")], "BefMT", _RSYNC_VALUED)
    is_dry = any(name == "-n" or name.startswith(("--dry", "--list-o")) for name, _ in options)
    return options, [] if is_dry else words


def _rsync_outputs(args: list) -> list[str]:
    """Where rsync puts its files, also the log and the backups. With one path alone it only lists what is there."""
    options, words = _rsync_call(args)
    return [value for name, value in options if name in ("--log-file", "--backup-dir")] + words[1:][-1:]


def _rsync_removed(call: _Call) -> list[str]:
    """What rsync takes away: with --delete whatever only the destination has, in the directories that it copies, and with
    --remove-source-files the sources. A `.git` that lies right there and is excluded stays, but for --delete-excluded."""
    options, words = _rsync_call(call.argv[1:])
    names, found = [name for name, _ in options], []
    if any(name.startswith("--del") and not name.startswith("--delay") for name in names):
        for source in words[:-1]:
            name = os.path.basename(source.rpartition(":")[2])  # `x/` fills the destination itself
            is_itself = name in ("", ".", "..") or not _is_literal(name)
            found.append(os.path.join(words[-1], "" if is_itself else name, ""))
    if any(name.startswith("--remove-s") for name in names):
        found += words[:-1]
    if any(name.startswith("--delete-e") for name in names) or not _is_git_excluded(options):
        return found
    return [place for place in found if not os.path.lexists(os.path.join(call.cwd, _at_home(call.filled_in(place)), ".git"))]


def _is_git_excluded(options: list) -> bool:
    """Whether the first rule of rsync that fits `.git` excludes it."""
    rules = [name[2:] + " " + value for name, value in options if name in ("--include", "--exclude", "-f", "--filter")]
    for rule in rules:
        m = re.match(r"(?:filter )? ?(-|\+|P|include|exclude|protect)[ _](.+)", rule)
        if m and _is_like(".git", re.sub(r"\A(?:\*\*)?/|/\**\Z", "", m.group(2))):
            return m.group(1) not in ("+", "include")
    return False


_TAR_VALUED = "bfgCIKNTVX"


def _tar_outputs(args: list) -> list[str] | None:
    """The archive that tar makes, and nothing when it only looks into one. None when it unpacks, which writes anywhere."""
    if args and args[0][:1] != "-":  # `tar czf FILE src`: the values follow in the order of their letters
        rest, head = args[1:], []
        for letter in args[0]:
            head += ["-" + letter, *([rest.pop(0)] if letter in _TAR_VALUED and rest else [])]
        args = head + rest
    options = _options_of(args, _TAR_VALUED, ("--file", "--listed-incremental"))[0]
    names = {name for name, _ in options}
    if names & {"-x", "--extract", "--get", "--remove-files"}:
        return None
    if names & {"-c", "-r", "-u", "-A", "--create", "--append", "--update", "--concatenate", "--catenate", "--delete"}:
        return [value for name, value in options if name in ("-f", "--file", "-g", "--listed-incremental", "--index-file")]
    return [] if names & {"-t", "-d", "--list", "--diff", "--compare"} else None


def _zip_outputs(args: list) -> list[str]:
    """The archive that zip makes, and with -m also what it takes away into that."""
    kept, is_pattern = [], False
    for arg in args:
        if arg[:1] == "-" and arg != "-":  # behind -x and -i stand patterns, up to the next option or `@`
            is_pattern = re.fullmatch(r"-(?:[A-Za-z0-9]*[xi]|-(?:ex|in)clude)", arg) is not None
        elif is_pattern:
            is_pattern = arg != "@"
            continue
        kept.append(arg)
    options, words = _options_of(kept, "bnPstO", ("-tt", "--out", "--output-file", "--password", "--temp-path"))
    is_moving = any(name in ("-m", "--move") for name, _ in options)
    return (words if is_moving else words[:1]) + [value for name, value in options if name == "-O" or name.startswith("--ou")]


_AWK_PART_RE = re.compile(r'"(?:[^"\\]|\\.)*"|\|\||>=|>>?\s*"([^"\\]*)"[ \t]*(?=[;}\n#]|\Z)|.', re.DOTALL)


def _awk_outputs(args: list) -> list[str] | None:
    """The files that awk writes by `print > "FILE"`. None when only awk knows: `> FILENAME`, a pipe, system(), inplace."""
    found = []
    for arg in args:
        if re.match(r"(?:-i)?inplace\Z", arg):
            return None
        for writer in re.finditer(r"\b(?:printf?\b|system\s*\()", arg):
            if writer.group().startswith("system"):
                return None
            depth = 0
            for m in _AWK_PART_RE.finditer(arg, writer.end()):
                part = m.group()
                if part in (";", "}"):
                    break
                depth += (part in ("(", "[")) - (part in (")", "]"))
                if part == "|" or part[0] == ">" and part != ">=" and depth <= 0 and m.group(1) is None:
                    return None
                if part[0] == ">" and part != ">=" and depth <= 0:
                    found.append(m.group(1))
                    break
    return found


def _copied_paths(call: _Call) -> list[str]:
    """Where cp, mv and install put their files, in a directory each under its own name, and what mv takes away. It is the
    directory itself when only its content is named (`x/.`), or when nobody can tell the name."""
    long_valued = ("--target-directory", "--suffix", "--mode", "--owner", "--group")
    options, words = _options_of(call.argv[1:], "BfgmoSt" if call.program == "install" else "tS", long_valued)
    names = [name for name, _ in options]
    if call.program == "install" and ("-d" in names or "--directory" in names):
        return words
    into = [value for name, value in options if name == "-t" or name.startswith("--t")]
    sources, target = (words, into[-1]) if into else (words[:-1], "".join(words[-1:]))
    taken = sources if call.program == "mv" else []
    is_whole = any(name == "-T" or name.startswith(("--no-t", "--pa")) for name in names)
    path = os.path.join(call.cwd, _at_home(call.filled_in(target)))
    if is_whole or not (into or target.endswith("/") or len(sources) > 1 or os.path.isdir(path)):
        return [word for word in (*taken, target) if word]
    found = []
    for source in map(call.filled_in, sources):
        name = os.path.basename(source if call.program == "cp" else source.rstrip("/"))  # `cp -R x/` may copy what is in x
        is_known = _is_literal(name) and name not in (".", "..") and "{}" not in name
        found.append(os.path.join(target, name) if is_known else target)
    return [word for word in (*taken, *(found or [target])) if word]


def _removed_paths(call: _Call) -> list[str]:
    """What `rm`, `mv` and rsync take from its place, with all that lies in it. Where `mv` puts it is none of that."""
    if call.program == "rsync":
        return _rsync_removed(call)
    if call.program not in ("rm", "mv"):
        return []
    options, words = _options_of(call.argv[1:], "tS", ("--target-directory", "--suffix"))
    has_target = any(name == "-t" or name.startswith("--t") for name, _ in options)
    return words if call.program == "rm" or has_target else words[:-1]


def _written_paths(call: _Call) -> list[str]:
    """`FILE`, and the one in `-oFILE`, `--output=FILE` and `of=FILE`. Of what is copied, packed or sorted, only where it
    goes."""
    stated = _stated_outputs(call.program, call.argv[1:])
    if stated is not None:
        return [word for word in stated if word]
    if call.program in ("cp", "mv", "install"):
        return _copied_paths(call)
    args, found = _touched(call), []
    kind = args.pop(0) if call.program == "git" and args else ""
    if kind in ("fetch", "pull", "push"):
        return []  # these name a repository, like ../other/.git, and no file
    if kind == "clone":
        args = [arg for arg in args if not arg.startswith("-")][-1:]
    for arg in args:
        name, _, value = arg.partition("=")
        found += [value if not re.search(r"\s", name) else "", arg if arg[:1] != "-" else arg[2:] if arg[:2] != "--" else ""]
    return [word for word in dict.fromkeys(found) if word]


# What a `$(...)` runs that gives the git directory, or makes an absolute path of it. Those in it are `$GITDIR` or `$` by then.
_GIT_DIR_ASKED_RE = re.compile(
    r"[^|;&]*rev-parse\b[^|;&]*--(?:absolute-)?git-(?:common-)?dir(?![\w=-])(?:[^|;&]|\|\||\|\s*(?:head|tail)\b)*"
    r"|\s*cd\s[^|;&]*\$GITDIR\s*&&\s*pwd\b[^|;&]*"
)
_GIT_DIR_TEXT_RE = re.compile(r"(?:(?:\A|/)\.git|\$\{?(?:\w*_)?git_?(?:common_?)?dir\}?)(?=/|\Z)", re.IGNORECASE)
_NEW_PLACE_RE = re.compile(r"(?:\$\(|`)\s*mktemp\b")


def _label(call: _Call, word: str, is_guarded: bool, near=(), is_removed: bool = False) -> str:
    """The protected state that a word of a command names, or "". A variable that the line sets counts by its value, and by
    its name when only that tells something: `GITDIR=$(...)`. What mktemp has just made holds no state."""
    filled = call.filled_in(word)
    if _NEW_PLACE_RE.match(call.path_of(filled)):
        return ""
    forms = (filled,) if _is_literal(filled) else dict.fromkeys((filled, word))
    return next(filter(None, (_label_of(call, form, is_guarded, near, is_removed) for form in forms)), "")


def _label_of(call: _Call, word: str, is_guarded: bool, near, is_removed: bool) -> str:
    path = call.path_of(word)
    if _is_literal(path) and os.path.isabs(path):
        return _protected(path, is_guarded, near, is_removed)
    return next(filter(None, (_told_state(text, is_guarded) for text in dict.fromkeys((path, word)))), "")


def _told_state(text: str, is_guarded: bool) -> str:
    """The protected state that a path names when only the shell knows where it begins; else ""."""
    if re.search(r"(?:\.git|git-(?:common-)?dir\)|git_?dir\}?)/+collab/*\Z", text, re.IGNORECASE):
        return "collab"

    def given(m) -> str:  # what is in there is judged by itself
        return "$GITDIR" if _GIT_DIR_ASKED_RE.fullmatch(m.group(1) or m.group(2) or "") else "$"

    bare, count = text, 1
    while count:
        bare, count = re.subn(r"\$\(([^()]*)\)|`([^`]*)`", given, bare)
    if re.search(r"\s", bare):
        return ""
    bare = os.path.normpath(bare)
    for m in _GIT_DIR_TEXT_RE.finditer(bare):
        inside = bare[m.end() + 1 :].lower()
        label = _state_in(inside.split("/"), is_guarded) if inside else "collab" if is_guarded else ""
        if label:
            return label
    return _named_state(bare, is_guarded)


def _codes_of(call: _Call) -> list[str]:
    """The program texts behind `python3 -c`, `node -e`, `perl -ne` and the like."""
    found = []
    for option, following in zip(call.argv[1:], [*call.argv[2:], ""]):
        m = _CODE_TEXT_RE.match(call.program + " " + option)
        if m:
            found.append(m.string[m.end() :].lstrip("=") or following)
    return found


def _is_given_text(call: _Call) -> bool:
    """Whether an interpreter runs a program text that can be read here. Behind a word that is no option it runs a script, and
    only the shell knows a text in a variable or from `$(...)`. In Perl and Ruby, backquotes run a command."""
    options = itertools.takewhile(lambda arg: arg[:1] == "-", call.argv[1:])
    is_text = any(_CODE_TEXT_RE.match(call.program + " " + option) for option in options)
    unread = r"\$(?:\w+|\{.*\}|\(.*\))\Z|`" if call.program not in ("perl", "ruby") else r"\$\w+\Z|.*`"
    return is_text and not any(re.match(unread, code, re.DOTALL) for code in _codes_of(call))


def _coded_state(call: _Call, is_guarded: bool) -> str:
    """The protected state that such a program text names and writes, or ""."""
    return next(filter(None, (_named_state(code, is_guarded) for code in _codes_of(call) if _WRITE_CALL_RE.search(code))), "")


def _refuse_state(label: str) -> dict:
    return _decision(
        "deny",
        "PROTECTED_STATE target=%s\n"
        "Reason: this is protected state of the swarm. Its scripts alone write what is in collab/ of the git directory, "
        "and only the user decides on the private lists, on the configuration, the remote and the hooks of "
        "git, and on refs that say what the trunk is or that replace a commit.\n"
        "Next: use the subcommand of %s that is there for it (slice-init, record-critic, main-broken, install-hooks, "
        "status), and write files of your own to collab/runs. If the state itself is wrong, report it to the user."
        % (label, _script("circuit-breaker.py")),
    )


def _moves_hooks(call: _Call, settings=()) -> bool:
    """Whether git is told to look for its hooks elsewhere, by these settings or by the environment."""
    named = [v or "" for k, v in call.env.items() if k == "GIT_CONFIG_PARAMETERS" or k.startswith("GIT_CONFIG_KEY_")]
    return any("hookspath" in setting.lower() for setting in [*settings, *named])


def _moved_home(call: _Call) -> str:
    """The variable that the line has changed for a command whose answer rests on it, or ""."""
    cleared = "AHOO_SWARM_REQUIRED_CHECKS" if call.program == "ship.sh" else "HOME"
    return next((name for name in _HOME_VARIABLES if name in call.env), cleared if call.cleared else "")


def _refuse_variable(name: str) -> dict:
    hint = "ship.sh pushes what was reviewed."
    if name == "AHOO_SWARM_PASS_ENV":
        hint = "claude-run.sh passes on only the variables that claude needs, unless the user names more in AHOO_SWARM_PASS_ENV."
    elif name == "AHOO_SWARM_TEST_LIMIT":
        hint = "claude-run.sh runs with the limit for tests that is set outside of this session, or with its default."
    return _decision(
        "deny",
        "%s is a decision of the user, who sets it outside of this session. Run the command without touching it: neither set "
        "nor unset it, nor clear the environment, as `env -i` does.\nNext: %s" % (name, hint),
    )


# --------------------------------------------------------------------------------------------------
# What the scripts of this plugin, git and claude are asked to do
# --------------------------------------------------------------------------------------------------


def _judge_circuit_breaker(call: _Call) -> dict:
    words = [arg for arg in call.argv[1:] if not arg.startswith("-")]
    if words[:2] == ["push-token", "issue"]:
        return _decision(
            "deny",
            "Only ship-gate.sh issues push tokens, after all of its checks have passed.\n"
            "Next: push the reviewed commit with ship.sh, which runs that gate.",
        )
    if words[:1] in (["preflight"], ["record"], ["doctor-passed"]):
        return _decision(
            "deny",
            "circuit-breaker.py %s is for the scripts alone: claude-run.sh asks it before a run and tells it what came of "
            "that, and doctor.sh closes the breaker of the repository once its checks have passed.\n"
            "Next: start the run with claude-run.sh, or doctor.sh when the Claude CLI is in question." % words[0],
        )
    if words[:1] == ["install-hooks"] and any(arg == "-f" or arg.startswith("--f") for arg in call.argv[1:]):
        return _decision(
            "force_ask",
            "circuit-breaker.py install-hooks --force moves another pre-push hook aside, or writes one where "
            "core.hooksPath leads out of this repository. That requires explicit confirmation by the user.",
        )
    if words[:1] != ["override"]:
        return {}
    return _decision(
        "force_ask",
        "circuit-breaker.py override waives a circuit breaker or the T2-T4 routing guard. "
        "Only the user can decide that, so it requires explicit confirmation.",
    )


def _judge_internal(call: _Call) -> dict:
    """What another script of this plugin loads or starts, and nobody else has to call, in no repository."""
    if call.program == "push-gate.py":
        reason = (
            "push-gate.py is no command: circuit-breaker.py loads it, and ship-gate.sh alone issues push tokens.\n"
            "Next: push the reviewed commit with ship.sh, or ask %s push-token verify." % _script("circuit-breaker.py")
        )
    else:
        reason = (
            "claude-exec.py is no command: it is the internal launcher of claude-run.sh, and to call it directly bypasses the "
            "sandbox, the receipt and the circuit breaker of a run.\n"
            "Next: %s <role> -C <worktree> -p <prompt.md> -o <outdir>" % _script("claude-run.sh")
        )
    return _decision("deny", reason)


def _read_json(path: str):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, RecursionError):
        return {}


def _judge_claude_run(call: _Call) -> dict:
    role, rest, given = "".join(call.argv[1:2]), call.argv[2:], {}
    while rest and rest[0].startswith("-"):  # each of its options takes a value
        word = rest.pop(0)
        given[word[:2]] = word[2:] or (rest.pop(0) if rest else "")
    directory = given.get("-C", "")
    target = _join(call.cwd, directory) if _is_literal(directory) else call.cwd
    # What only the shell knows is left to claude-run.sh, which asks again before it pays.
    sure = call.sure if not directory else _is_literal(directory) and (call.sure or os.path.isabs(directory))
    cb, ctx = _swarm_at(target)
    if ctx is None:
        return {}
    gitdir = ctx["git_common_dir"]
    synthetic = call.env.get("AHOO_SWARM_NO_TELEMETRY") == "1"
    if synthetic and cb.has_slices_or_claims(gitdir):
        return _decision(
            "deny",
            "AHOO_SWARM_NO_TELEMETRY=1 marks a synthetic run, which no circuit breaker counts. This repository has "
            "slices or claims, so its runs are real: call claude-run.sh without that variable.",
        )
    if role not in ROLES:
        return {}
    branch, slice_id, base, resume, slice_file, out_dir = (
        given[flag] if _is_literal(given.get(flag, "")) else "" for flag in ("-B", "-S", "-M", "-r", "-l", "-o")
    )
    joined_slice = _join(call.cwd, slice_file) if slice_file else ""
    own_run = _join(call.cwd, out_dir) if out_dir and (call.sure or os.path.isabs(out_dir)) else ""
    if joined_slice and not slice_id:
        slice_id = _text(_read_json(joined_slice), "slice_id") or os.path.splitext(os.path.basename(joined_slice))[0]
    # In an unknown worktree another branch may be checked out than here: only the one that is named counts.
    directory = target if sure or not branch else ""
    kept = dict(os.environ)
    if synthetic:
        os.environ["AHOO_SWARM_NO_TELEMETRY"] = "1"  # judge the run as what it claims to be
    try:
        res = cb.check_preflight_decision(
            gitdir, role, branch=branch, slice_id=slice_id, cwd=directory, base_ref=base, resume=resume,
            slice_path=joined_slice if joined_slice and os.path.isfile(joined_slice) else "", own_run=own_run,
        )
    finally:
        if synthetic:
            os.environ.clear()
            os.environ.update(kept)
    # What it would trip is not stored yet, so nobody could resolve it: claude-run.sh opens that breaker, free of charge.
    if res["allow"] or res["exit_code"] != 76 or res["rule"] == "state_corrupt" or res["tripped"]:
        return {}
    if res["rule"] == "slice_missing" and "-o" in given and not own_run:
        # Only the shell knows where this run writes to, and that alone is no swarm yet. Where there is nothing but
        # runs, claude-run.sh decides: its preflight knows the directory, and asks before it pays.
        try:
            collab_entries = [n for n in os.listdir(os.path.join(gitdir, "collab")) if not n.startswith(".")]
        except OSError:
            collab_entries = []
        if set(collab_entries) <= {"runs"}:
            return {}
    if res["rule"] in ("tier_routing", "architect_routing", "slice_missing") and not sure:
        return {}
    return _decision("deny", res["message"])


def _branch_breaker(cb, ctx: dict, branch: str) -> dict | None:
    """The breaker that holds `branch`, checked out or not. That of the repository holds every one."""
    gitdir = ctx["git_common_dir"]
    info = _inspect(cb, ctx) if branch == ctx["branch"] else cb.inspect_scope(gitdir, branch=branch)
    return _blocking_breaker(cb, gitdir, info, with_repo=True)


def _judge_ship(call: _Call) -> dict:
    """ship-gate.sh reads main-broken.json itself, and knows the base that it has to be compared with."""
    cb, ctx = _swarm_at(call.cwd)
    breaker = _branch_breaker(cb, ctx, ctx["branch"]) if ctx else None
    return _decision("deny", cb.format_breaker_directive(breaker)) if breaker else {}


def _judge_claude(call: _Call) -> dict:
    args = call.argv[1:]
    headless = any(a in ("-p", "--print", "--bare", "--bg") or a.startswith("--print=") for a in args)
    cb, ctx = _swarm_at(call.cwd) if headless or "ultrareview" in args else (None, None)
    if ctx is None or not cb.has_slices_or_claims(ctx["git_common_dir"]):
        return {}
    if headless:
        return _decision(
            "deny",
            "This repository has slices or claims, so Claude runs in it only by way of claude-run.sh: a raw headless "
            "claude has no sandbox, no receipt and no circuit breaker.\nNext: %s <role> -C <worktree> -p <prompt.md> "
            "-o <outdir>" % _script("claude-run.sh"),
        )
    return _decision(
        "ask", "claude ultrareview is a paid cloud review outside of claude-run.sh and requires user confirmation."
    )


def _git_call(args: list) -> tuple[list, list]:
    """The options of git itself, each with its value, and its subcommand with what follows."""
    opts, rest = [], list(args)
    while rest and rest[0].startswith("-"):
        word = rest.pop(0)
        name, eq, value = (word[:2], word[2:], word[2:]) if word[:2] in ("-C", "-c") else word.partition("=")
        if not eq and name in ("-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"):
            value = rest.pop(0) if rest else ""
        opts.append((name, value))
    return opts, rest


def _git_places(call: _Call, opts: list) -> tuple[str, str, str]:
    """The git directory, if one is named, the directory and the worktree that a git command works in. One that may be
    anywhere, as in `git -C ../*/`, counts as the directory that the command is called in."""
    named, moved = dict(opts), call.but()
    for value in (value for name, value in opts if name == "-C" and _is_literal(value)):
        moved.go(value)
    # git takes both as relative to the directory that -C leads to.
    target, git_dir = moved.cwd, named.get("--git-dir") or call.env.get("GIT_DIR") or ""
    git_dir = _join(target, git_dir) if _is_literal(git_dir) else ""
    return "" if _leads_anywhere(git_dir) else git_dir, target, _join(target, named.get("--work-tree", ""))


def _git_context(cb, places: tuple) -> dict | None:
    git_dir, target, work_tree = places
    if os.path.isabs(git_dir) and os.path.isfile(os.path.join(git_dir, "HEAD")):
        return cb.context_of_git_dir(git_dir, work_tree)
    # It may be the file `.git` of a linked worktree as well.
    return _context(cb, git_dir) if git_dir else _context(cb, target) or _context(cb, work_tree)


def _judge_git(call: _Call) -> dict:
    opts, rest = _git_call(call.argv[1:])
    kind, args, places = "".join(rest[:1]), rest[1:], _git_places(call, opts)
    moves_hooks = _moves_hooks(call, [value for name, value in opts if name in ("-c", "--config-env")])
    is_push = kind in ("push", "send-pack", "http-push") or kind == "subtree" and "push" in args
    if is_push and args[:1] not in (["-h"], ["--help"]) and any(map(_is_active, places)):
        try:
            found = _judge_push(_breaker(), call, args, places, moves_hooks)
        except Exception as exc:  # the one question of this hook to which no answer is a no
            _note(exc, "push refused")
            reason = "PUSH_GATE ref=- reason=internal_error\nNext: push the reviewed commit with ship.sh, and report this."
            found = _decision("deny", reason)
        if found:
            return found
    is_guarded = any(map(_is_guarded, places))
    if is_push and is_guarded and _moved_home(call):
        return _refuse_variable(_moved_home(call))
    label = "core.hooksPath" if moves_hooks else _changed_setting(kind, args)
    # What is set for the user or the computer holds in every repository.
    is_global = label == "core.hooksPath" and any(arg in ("--global", "--system") for arg in args)
    return _refuse_state(label) if label and (is_guarded or is_global) else {}


def _judge_push(cb, call: _Call, args: list, places: tuple, moves_hooks: bool) -> dict:
    """A raw push past ship.sh. What is open is said first, because that has to be resolved whoever pushes."""
    ctx = _git_context(cb, places)
    if ctx is None:
        return {}
    gitdir, words = ctx["git_common_dir"], [arg for arg in args if not arg.startswith("-")]
    sides = [re.split(r"[~^]|@\{", side)[0] for word in words for side in word.lstrip("+").split(":")]
    names = [cb.norm_branch(re.sub(r"\Aheads/", "", side)) for side in sides if _is_literal(side)]
    breaker = next(filter(None, (_branch_breaker(cb, ctx, name) for name in dict.fromkeys([ctx["branch"], *names]))), None)
    # Every branch, or one that nobody here knows.
    is_open = any(arg.startswith(("--al", "--mir", "--br")) or arg in (":", "+:") or re.search(r"[*$`]", arg) for arg in args)
    if breaker is None and is_open:
        breaker = next((b for b in cb.list_open_breakers(gitdir) if b["level"] == "block" and not b["corrupt"]), None)
    if breaker is not None:
        return _decision("deny", cb.format_breaker_directive(breaker))
    marker = os.path.join(gitdir, "collab", "main-broken.json")
    if os.path.isfile(marker) and call.env.get("AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX") != "1":
        row = _read_json(marker)
        said = tuple(cb.sanitize_message_token(_text(row, key)) for key in ("base", "sha", "owner"))
        return _decision(
            "deny",
            "MAIN_BROKEN base=%s sha=%s owner=%s\n" % said
            + "Reason: collab/main-broken.json in the common git directory says that the base branch is broken.\n"
            "Next: wait until its owner has mended it. Only for the push that mends it, ship the fix with "
            "AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1 ship.sh ...",
        )
    if not cb.has_swarm_state(gitdir):
        return {}
    is_bypass = moves_hooks or any(arg.startswith("--no-ver") for arg in args)
    return _decision(
        "deny",
        "PUSH_GATE ref=- reason=%s\n"
        "Reason: raw git push is blocked in swarm-active repositories; ship.sh enforces ship-gate.sh, review receipts, and "
        "single-use push tokens.\n"
        "Next: push the reviewed commit with ship.sh (pass AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1 only for a P0 unblock PR)."
        % ("hooks_bypassed" if is_bypass else "raw_push_forbidden"),
    )


_CONFIG_VALUED = ("--type", "--default", "--file", "-f", "--blob")


def _writes_config(args: list) -> bool:
    words = [arg for before, arg in zip(["", *args], args) if not arg.startswith("-") and before not in _CONFIG_VALUED]
    if any(arg.startswith(("--get", "--list")) or arg == "-l" for arg in args) or words[:1] in (["get"], ["list"]):
        return False
    options = ("--unset", "--add", "--replace", "--edit", "--remove", "--rename")
    return len(words) > 1 or words == ["edit"] or any(arg == "-e" or arg.startswith(options) for arg in args)


def _changed_setting(kind: str, args: list) -> str:
    """The setting or the ref that a git command changes although others rest on it, or ""."""
    words, given = [arg for arg in args if not arg.startswith("-")], set(args)
    if kind == "config" and _writes_config(args):
        return "core.hooksPath" if any(word.lower() == "core.hookspath" for word in words) else ""
    if kind == "remote" and words[:2] == ["set-head", "origin"]:
        # With --auto, the remote says what its default branch is.
        return "" if len(words) == 2 and given & {"-a", "--auto"} else "refs/remotes/origin/HEAD"
    if kind == "replace":
        return "refs/replace" if words and not given & {"-l", "--list"} else ""
    if kind == "update-ref" or kind == "symbolic-ref" and (len(words) > 1 or given & {"-d", "--delete"}):
        named = "\n".join(words).lower()
        return next((ref for ref in ("refs/remotes/origin/HEAD", "refs/replace") if ref.lower() in named), "")
    return ""


_JUDGES = {
    "circuit-breaker.py": _judge_circuit_breaker, "push-gate.py": _judge_internal, "claude-exec.py": _judge_internal,
    "claude-run.sh": _judge_claude_run, "ship.sh": _judge_ship, "ship-gate.sh": _judge_ship, "claude": _judge_claude,
    "git": _judge_git,
}


# --------------------------------------------------------------------------------------------------
# PreInvocation
# --------------------------------------------------------------------------------------------------

_NEXT_STEP = {
    "implement": "stop patching and reviewing this scope, and hand all open findings to one implement run",
    "architect": "stop patching, implementing and reviewing this scope, and let the architect redesign it",
    "doctor": "start no Claude role anywhere in this repository until doctor.sh passes",
}


# On these, and on what origin/HEAD names, a session coordinates unless it has a slice or a breaker of its own.
_DEFAULT_BRANCHES = frozenset(("main", "master", "develop"))


def _is_default_branch(cb, gitdir: str, branch: str) -> bool:
    """Whether `branch` is one that a repository usually has as its default, or the one that origin/HEAD names."""
    if branch in _DEFAULT_BRANCHES:
        return True
    origin = os.path.join(gitdir, "refs", "remotes", "origin", "HEAD")
    try:
        with open(origin, "r", encoding="utf-8", errors="surrogateescape") as f:
            head = f.read().strip()
    except OSError:
        head = ""
    name = cb.norm_branch(head[len("ref:") :]) if head.startswith("ref:") else ""
    # With the reftable format there is no such file, and only git knows.
    return branch == (name or cb.norm_branch(_origin_head(gitdir)))


# As in circuit-breaker.py: they point git elsewhere, or change what it says.
_GIT_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_DIFF_OPTS", "GIT_EXTERNAL_DIFF",
    "GIT_REPLACE_REF_BASE", "GIT_GRAFT_FILE", "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR",
    "GIT_SHALLOW_FILE",
)


def _origin_head(gitdir: str) -> str:
    """The full name of the ref that origin/HEAD points to, as git tells it, or "" when it does not in time."""
    import subprocess

    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            ["git", "--git-dir", gitdir, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=env,
            timeout=2,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return proc.stdout.decode("utf-8", "surrogateescape").strip() if proc.returncode == 0 else ""


def _token(value, max_len: int = 80) -> str:
    """A name that others chose, as one plain word. This text reaches the model without any tool call."""
    token = re.sub(r"[^A-Za-z0-9._/@+-]+", "_", str(value or ""))
    return (token if len(token) <= max_len else token[: max_len - 3] + "...") or "-"


def _scope_label(scope_key) -> str:
    kind, colon, name = str(scope_key or "").partition(":")
    return "%s:%s" % (_token(kind), _token(name)) if colon else _token(kind)


def _script(name: str) -> str:
    import shlex

    return shlex.quote(os.path.join(SCRIPTS, name))


def _run_command(role: str, *flags: tuple) -> str:
    """How to start `role`. A name that is no plain word is left out: the checkout says it as well."""
    named = "".join(" %s %s" % (f, v) for f, v in flags if f and v and _token(v) == v and not v.startswith("-"))
    return "%s %s%s -C <worktree> -p <prompt.md> -o <outdir>" % (_script("claude-run.sh"), role, named)


def _breaker_lines(breaker: dict, gitdir: str) -> list[str]:
    """Rule, counters and next step of a breaker. Never its reason or a finding: those are free text."""
    action = breaker["required_action"]
    lines = [
        "CIRCUIT_BREAKER_%s scope=%s rule=%s required_action=%s round=%d open_blocking=%d"
        % (
            "DIRECTIVE" if breaker["level"] == "directive" else "OPEN",
            _scope_label(breaker["scope_key"]),
            _token(breaker["rule"]),
            _token(action),
            _number(breaker["round"]),
            _number(breaker["open_blocking"]),
        )
    ]
    if action == "doctor":
        command = _script("doctor.sh")
    else:
        kind, _, name = breaker["scope_key"].partition(":")
        command = _run_command(action, ({"branch": "-B", "slice": "-S", "session": "-r"}.get(kind), name))
    lines.append("Next: %s: %s" % (_NEXT_STEP[action], command))
    receipt = breaker["receipt"]
    if isinstance(receipt, str) and receipt:
        inside = receipt.startswith(gitdir + "/")
        where = " (in the common git directory)" if inside else ""
        lines.append("Receipt%s: %s" % (where, _token(receipt[len(gitdir) + 1 :] if inside else receipt)))
    return lines


def _summary_line(breakers: list[dict]) -> str:
    """The breakers of other branches in one line, for who coordinates. Their next steps are for their workers."""
    items = []
    for b in breakers:
        directive = ", directive" if b["level"] == "directive" else ""
        names = (_scope_label(b["scope_key"]), _token(b["rule"]), _token(b["required_action"]), _number(b["round"]))
        items.append("%s (%s -> %s, r%d%s)" % (names + (directive,)))
    return "CIRCUIT_BREAKER_SUMMARY open=%d: %s" % (len(items), ", ".join(items))


def _main_broken_lines(gitdir: str) -> list[str]:
    """What main-broken.json says, which holds every branch. Never its symptom: that is free text."""
    marker = os.path.join(gitdir, "collab", "main-broken.json")
    if not os.path.isfile(marker):
        return []
    try:
        with open(marker, "r", encoding="utf-8") as f:
            row = json.load(f)
    except (OSError, ValueError, RecursionError):
        row = {}
    # _text finds nothing in a row that is no object.
    return [
        "MAIN_BROKEN base=%s sha=%s owner=%s" % tuple(_token(_text(row, key)) for key in ("base", "sha", "owner")),
        "Next: collab/main-broken.json in the common git directory says that the base branch is broken; "
        "wait until its owner has mended it (only the fix push may set AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1).",
    ]


def _routing_lines(branch: str, active: dict) -> list[str]:
    """What the slice of this branch waits for: a design (T4, or a lower tier that asks for one), then an implement run
    (T2 to T4)."""
    if active.get("stage") == "architect_routing":
        names = (_scope_label("branch:" + branch), _token(active["slice_id"]), _token(active["tier"]))
        now = "this slice requires an architect design first"
        if str(active.get("tier") or "").startswith("T4"):
            now = "this T4 slice has no design yet"
        return [
            "CIRCUIT_BREAKER_GUARD scope=%s rule=architect_routing required_action=architect slice=%s tier=%s" % names,
            "Now: %s. Neither edit its production code nor start an implement run." % now,
            "Next: " + _run_command("architect", ("-B", branch), ("-S", active["slice_id"])),
        ]
    return [
        "CIRCUIT_BREAKER_GUARD scope=%s rule=tier_routing required_action=implement slice=%s tier=%s"
        % (_scope_label("branch:" + branch), _token(active["slice_id"]), _token(active["tier"])),
        "Now: do not edit the production code of this T2-T4 slice yourself. It comes from one implement run. Write the "
        "prompt for that, and add tests or docs if they help.",
        "Next: " + _run_command("implement", ("-B", branch), ("-S", active["slice_id"])),
    ]


def pre_invocation(payload: dict) -> dict:
    if not any(map(_is_active, [_cwd(payload), *_workspaces(payload)])):
        return {}
    cb = _breaker()
    ctx = _session_context(cb, payload, _cwd(payload))
    if ctx is None or not cb.has_swarm_state(ctx["git_common_dir"]):
        return {}
    gitdir, branch = ctx["git_common_dir"], ctx["branch"]
    scope = _inspect(cb, ctx)
    found = cb.list_open_breakers(gitdir)
    # The branch, the slice that is active on it, which may have a breaker of its own, and the scopes whose stopped
    # commits it carries.
    own_keys = {scope["scope_key"]}
    own_files = {scope["breaker_file"], (scope["breaker"] or {}).get("breaker_file")} | set(scope.get("inherited") or ())
    if scope["slice"] is not None:
        slice_key = "slice:" + scope["slice"]["slice_id"]
        own_keys.add(slice_key)
        own_files.add(cb.scope_path(gitdir, slice_key))

    def is_own(b: dict) -> bool:
        return b["scope_key"] in own_keys or b["breaker_file"] in own_files

    # A state file alone says nothing: it stays when its breaker is closed. And `scope["breaker"]` is only the
    # strictest one, so that of the repository may hide that of the branch.
    has_own_breaker = any(b["scope_key"] != "repo" and is_own(b) for b in found)
    works = bool(branch) and (scope["slice"] is not None or has_own_breaker)
    # Who coordinates sees all scopes. Any other branch sees its own, even when nothing is known about it yet.
    is_coordinator = not works and (not branch or _is_default_branch(cb, gitdir, branch))
    if not is_coordinator:
        # Before anything else: what is open or corrupt elsewhere is not the business of this branch.
        found = [b for b in found if b["scope_key"] == "repo" or is_own(b)]
    breakers = [b for b in found if not b["corrupt"]]
    repo_breakers = [b for b in breakers if b["scope_key"] == "repo"]
    scoped = [b for b in breakers if b["scope_key"] != "repo"]
    own_breakers, sibling_breakers = ([], scoped) if is_coordinator else (scoped, [])
    main_broken = _main_broken_lines(gitdir)
    routing = works and scope["routing_required"]

    lines = [line for b in repo_breakers for line in _breaker_lines(b, gitdir)]
    lines += main_broken
    lines += [line for b in own_breakers for line in _breaker_lines(b, gitdir)]
    if routing:
        lines += _routing_lines(branch, scope["slice"])
    has_direct = bool(lines)  # something that this session itself has to act on
    if sibling_breakers:
        lines.append(_summary_line(sibling_breakers))
    if has_direct:
        lines.append("Only the user can waive this.")
    now = {
        "fingerprint": _digest(gitdir, *lines) if lines else "",
        "view": _digest(gitdir, branch),
        "scope_label": _scope_label("branch:" + branch if branch else "repo"),
        "had_breaker": bool(breakers or main_broken),
        "had_routing": bool(routing),
        "invocation_num": _number(payload.get("invocationNum")),
        "initial_num_steps": _number(payload.get("initialNumSteps")),
    }
    # What cannot be read any more is not known to be cleared.
    may_clear = len(breakers) == len(found)
    summary_only = bool(sibling_breakers) and not has_direct
    text = _debounced(payload, now, "\n".join(lines), may_clear, summary_only)
    return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]} if text else {}


def _digest(*parts: str) -> str:
    import hashlib

    return hashlib.sha256("\0".join(parts).encode("utf-8", "surrogateescape")).hexdigest()


def _debounced(payload: dict, now: dict, text: str, may_clear: bool, summary_only: bool = False) -> str:
    """The text to inject at this invocation, or "". Remembers per conversation what was said last.

    With `summary_only` the text asks nothing of this session, so it is repeated only when it changes.
    """
    conversation = _text(payload, "conversationId") or "-"
    candidates = _state_candidates(payload)
    conversations = _read_conversations(candidates)
    prev = conversations.get(conversation)
    prev = prev if isinstance(prev, dict) else {}
    number, steps = now["invocation_num"], now["initial_num_steps"]

    if not now["fingerprint"]:
        if not prev.get("fingerprint") or not may_clear:
            return ""
        entry = dict(now, last_injected_invocation=number, invocations_since_inject=0)
        saved = _save_conversation(candidates, conversations, conversation, entry)
        # After a change of branch or repository, what was said before may still be open there.
        return _cleared_text(prev) if saved and prev.get("view") == now["view"] else ""

    last_number, last_steps = _number(prev.get("invocation_num")), _number(prev.get("initial_num_steps"))
    last_injected = _number(prev.get("last_injected_invocation"))
    since = _number(prev.get("invocations_since_inject")) + 1
    new_turn = number < last_number or (number == 0 and steps > last_steps)
    compacted = steps < last_steps
    due = number - last_injected >= REPEAT_AFTER or since >= REPEAT_AFTER
    changed = prev.get("fingerprint") != now["fingerprint"]
    inject = changed or (not summary_only and (new_turn or compacted or due))
    entry = dict(
        now,
        last_injected_invocation=number if inject else last_injected,
        invocations_since_inject=0 if inject else since,
    )
    if not _save_conversation(candidates, conversations, conversation, entry):
        inject = number <= 1  # without a memory, only at the beginning of a turn
    return text if inject else ""


def _cleared_text(prev: dict) -> str:
    label = _scope_label(prev.get("scope_label"))
    if prev.get("had_breaker") and prev.get("had_routing"):
        text = "CIRCUIT BREAKER CLEARED, T2-T4 ROUTING SATISFIED scope=%s: breaker cleared and routing satisfied."
    elif prev.get("had_breaker"):
        text = "CIRCUIT BREAKER CLEARED scope=%s: what was reported open here is cleared."
    else:
        text = "T2-T4 ROUTING SATISFIED scope=%s: routing satisfied, production code may be edited again."
    return text % label


def _state_candidates(payload: dict) -> list[str]:
    paths = []
    artifacts = _text(payload, "artifactDirectoryPath")
    if os.path.isabs(artifacts):
        paths.append(os.path.join(artifacts, "scratch", STATE_FILE + ".json"))
    if os.environ.get("PLUGIN_DATA"):
        paths.append(os.path.join(os.environ["PLUGIN_DATA"], STATE_FILE + ".json"))
    directory = os.environ.get("TMPDIR")
    if not directory:
        import tempfile

        try:
            directory = tempfile.gettempdir()
        except OSError:  # it found no directory that can be written
            return paths
    paths.append(os.path.join(directory, "%s-%d.json" % (STATE_FILE, os.getuid())))
    return paths


def _read_conversations(candidates: list[str]) -> dict:
    for path in candidates:
        try:
            with open(path, "r", encoding="utf-8") as f:
                if os.fstat(f.fileno()).st_uid != os.getuid():
                    continue  # a shared temporary directory: somebody else could silence the hook
                found = json.load(f)["conversations"]
            if isinstance(found, dict):
                return found
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            continue
    return {}


def _save_conversation(candidates: list[str], conversations: dict, conversation: str, entry: dict) -> bool:
    """Write to the first candidate that can be written; False when none can."""
    conversations.pop(conversation, None)
    conversations[conversation] = entry  # the newest last
    kept = dict(list(conversations.items())[-MAX_CONVERSATIONS:])
    text = json.dumps({"schema": 1, "conversations": kept}) + "\n"
    for path in candidates:
        tmp = "%s.%d.tmp" % (path, os.getpid())
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except OSError:
            continue
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, path)
            return True
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return False


# --------------------------------------------------------------------------------------------------

_EVENTS = {"pre-tool-use": pre_tool_use, "pre-invocation": pre_invocation}


def main(argv: list[str]) -> int:
    result: dict = {}
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))
        if argv[1:] and argv[1] in _EVENTS and isinstance(payload, dict):
            result = _EVENTS[argv[1]](payload)
    except Exception as exc:  # whatever it is, the tool call of the user must not fail because of it
        _note(exc)
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
