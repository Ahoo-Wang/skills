#!/usr/bin/env python3
"""Antigravity lifecycle hooks of the circuit breaker and the T2-T4 routing guard.

breaker-hook.sh starts this with the event as its argument and the payload on stdin:
  pre-tool-use     refuse edits and commands that an open breaker, the guard of a slice or the push gate forbids, and
                   whatever writes the state of the swarm past its scripts
  post-tool-use    count failing test runs on a branch that has a slice, and open a breaker when a command has written
                   production code that the guard would have refused to edit
  pre-invocation   tell the model what is open, once per turn and again after every change; who coordinates
                   gets one line about the other branches, only when that changes

This is the second layer. claude-run.sh and ship-gate.sh decide for themselves before they pay or push, so
whatever this hook cannot read, parse or judge is allowed: it prints `{}` and exits with 0. For the same
reason it never answers `allow`, which would skip the permission prompt of the user. There are two exceptions. One is a
raw `git push` where a swarm works: what the push gate cannot judge is not pushed. The other is a command line that
nobody can parse, or a program that a shell is fed with, when the line mentions what is protected.

Standard library only (Python 3.9+), and runs under `python3 -B -I -S`.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # before circuit-breaker.py is loaded: never leave __pycache__ in the plugin

import json
import os
import re
import time

PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(PLUGIN_ROOT, "skills", "claude-collab", "scripts")

LOCK_TIMEOUT = 1.0
SWARM_MODEL = "gemini-4-neon-high"
ROLES = ("architect", "review", "rereview", "implement", "audit")
DECISION_RANK = {"ask": 1, "force_ask": 2, "deny": 3}

STATE_FILE = ".ahoo-cb-hook-state"
MAX_CONVERSATIONS = 50
REPEAT_AFTER = 25

MAX_WORKTREES = 4  # in which the production code is watched while a command runs
LEASE_MAX_AGE = 6 * 3600
BASELINE_MAX_AGE = 24 * 3600

_breaker_module = None
_push_gate_module = None


def _load(name: str, file: str):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, file))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _breaker():
    """circuit-breaker.py as a module. Loaded late: many calls are answered without it."""
    global _breaker_module
    if _breaker_module is None:
        _breaker_module = _load("circuit_breaker", "circuit-breaker.py")
    return _breaker_module


def _push_gate():
    """push-gate.py as a module, loaded late as well."""
    global _push_gate_module
    if _push_gate_module is None:
        _push_gate_module = _load("push_gate", "push-gate.py")
    return _push_gate_module


def _note(exc: BaseException) -> None:
    sys.stderr.write("breaker-hook: allowed, because of %s: %s\n" % (type(exc).__name__, str(exc)[:200]))


def _attempt(function, *args):
    """What a function returns, or None when it fails: a question without an answer must not silence the others."""
    try:
        return function(*args)
    except Exception as exc:
        _note(exc)
        return None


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


def _cwd(payload: dict, args: dict | None = None) -> str:
    base = _text(payload, "cwd") or next(iter(_workspaces(payload)), "")
    own = _text(args, "Cwd", "cwd")
    return _join(base, own) if own else base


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


def _settle(cb, ctx: dict) -> None:
    """Close shell_write_bypass once what a command has written is undone. Unless that is open, git is not asked."""
    gitdir, branch, root = ctx["git_common_dir"], ctx["branch"], ctx["worktree_root"]
    _attempt(lambda: cb.settle_shell_writes(gitdir, branch, root, lock_timeout=LOCK_TIMEOUT))


# --------------------------------------------------------------------------------------------------
# Shell command lines. They are parsed as commands: a text that only mentions one must not count.
# --------------------------------------------------------------------------------------------------

# Marks put into the text between the scanner and shlex. They are removed from the input first.
_OP, _REDIRECT, _SUBST = "\x01", "\x02", "\x03"
_VAR, _QUOTED_VAR = "\x04", "\x05"  # in front of a variable that the shell expands, so not in '$X' or \$X
_MARKS_RE = re.compile("[\x01-\x05]")

_OPERATOR_RE = re.compile(r"&&|\|\||\|&|;;&?|;&|[;&|()\n]")
_REDIRECT_RE = re.compile(r"&>>?|<<<|<<-?|<>|<&|<|>>|>\||>&|>")
_REDIRECT_FD_RE = re.compile(r"\d+(?=[<>])")
_HEREDOC_WORD_RE = re.compile(r"""[ \t]*((?:'[^'\n]*'|"[^"\n]*"|\\.|[^\s;&|()<>'"\\])+)""")
_ASSIGNMENT_RE = re.compile(r"\A([A-Za-z_]\w*)=(.*)\Z", re.DOTALL)
_SUBST_RE = re.compile(_SUBST + r"(\d+)" + _SUBST)
_SUBST_WORD_RE = re.compile(r"\$" + _SUBST_RE.pattern + r"\Z")  # `$(...)` or `<(...)`, and nothing else
_BODY_RE = re.compile(_SUBST + r"h(\d+)" + _SUBST)  # where the text of a here-document is
_ANSI_RE = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.DOTALL)
_ANSI_ESCAPE_RE = re.compile(
    r"\\(?:x([0-9A-Fa-f]{1,2})|u([0-9A-Fa-f]{1,4})|U([0-9A-Fa-f]{1,8})|([0-7]{1,3})|c(.)|(.))", re.DOTALL
)
_ANSI_LETTERS = {
    "a": "\a", "b": "\b", "e": "\x1b", "E": "\x1b", "f": "\f", "n": "\n", "r": "\r", "t": "\t", "v": "\v",
    "\\": "\\", "'": "'", '"': '"', "?": "?",
}
_NAME_RE = re.compile(r"\$(?:([A-Za-z_]\w*)|\{([A-Za-z_]\w*)\})")
_MARKED_VAR_RE = re.compile("([%s%s])" % (_VAR, _QUOTED_VAR) + _NAME_RE.pattern)

_KEYWORDS = ("{", "!", "if", "then", "elif", "else", "while", "until", "do")
_GROUP_ENDS = ("}", "done", "fi", "esac")
_PIPES = ("|", "|&")
_MAX_DEPTH = 4


class _Malformed(ValueError):
    """The command line cannot be parsed, so nothing is said about it."""


def _is_literal(value: str) -> bool:
    return bool(value) and "$" not in value and "`" not in value


def _join(directory: str, path: str) -> str:
    return os.path.normpath(os.path.join(directory, os.path.expanduser(path)))


def _ansi_text(body: str) -> str:
    """What stands between the quotes of `$'...'`, as the shell reads it."""

    def value(m) -> str:
        code = m.group(1) or m.group(2) or m.group(3)
        if code or m.group(4):
            number = int(code, 16) if code else int(m.group(4), 8) & 255
            return chr(number) if number < 0xD800 or 0xDFFF < number < 0x110000 else ""
        if m.group(5):
            return chr(ord(m.group(5)) & 31)
        return _ANSI_LETTERS.get(m.group(6), m.group())

    # A NUL ends the word, and the marks of this module must not come in by way of an escape.
    return _MARKS_RE.sub("", _ANSI_ESCAPE_RE.sub(value, body).split("\0")[0])


def _is_arithmetic(text: str, i: int) -> bool:
    """Whether the `((` in front of `i` begins arithmetic, in which `<<` and `>` compute something.

    Without a `))` that closes it, these are two subshells. So they are when words stand side by side, which no
    arithmetic allows: some shells run `((git push))`. A path or an option of several letters behind a word is one, too.
    """
    start, level = i, 0
    while i < len(text) and level < 64:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c in "'\"":
            i = text.find(c, i + 1)
            if i < 0:
                return False
        elif c == "(":
            level += 1
        elif c == ")" and level > 0:
            level -= 1
        elif c == ")":
            inside = re.sub(r"\$\([^()]*\)|\$\{[^{}]*\}|`[^`]*`", "", text[start:i])
            return text.startswith("))", i) and not re.search(r"\w\s+(?:[A-Za-z_/.]|-[A-Za-z]{2,})", inside)
        i += 1
    return False


def _scan_body(text: str, i: int, arithmetic: bool, scripts: list, depth: int, quoted: bool) -> tuple[str, int]:
    """Skip the inside of `${...}` or `$((...))`: (what stands for it, index behind it).

    The shell runs the commands in it, as those of `${x:-$(git push)}`, so a reference to each is kept.
    """
    refs, level, in_quotes = "", 2 if arithmetic else 1, False
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "`" or text.startswith(("$(", "${"), i):
            word, i = _scan_expansion(text, i, scripts, depth + 1, quoted or in_quotes)
            refs += "".join("$" + m.group() for m in _SUBST_RE.finditer(word))
            continue
        ansi = _ANSI_RE.match(text, i) if c == "$" and not (arithmetic or quoted or in_quotes) else None
        if ansi:
            i = ansi.end()
            continue
        if arithmetic:
            level += {"(": 1, ")": -1}.get(c, 0)
        elif c == '"':
            in_quotes = not in_quotes
        elif c == "'" and not quoted and not in_quotes:
            i = text.find("'", i + 1)
            if i < 0:
                break
        elif c == "}" and not in_quotes:
            level = 0
        i += 1
        if level == 0:
            return "$_" + refs, i
    raise _Malformed("unclosed expansion")


def _scan_expansion(text: str, i: int, scripts: list, depth: int, quoted: bool) -> tuple[str, int]:
    """(what stands for the expansion at `i`, index behind it). The commands in it are added to `scripts`."""
    if depth > 20:
        raise _Malformed("nested too deeply")
    if text.startswith("${", i):
        plain = _NAME_RE.match(text, i)
        if plain:
            return (_QUOTED_VAR if quoted else _VAR) + plain.group(), plain.end()
        return _scan_body(text, i + 2, False, scripts, depth, quoted)
    if text.startswith("$((", i) and _is_arithmetic(text, i + 3):
        return _scan_body(text, i + 3, True, scripts, depth, quoted)
    if text[i] == "`":
        body = re.compile(r"((?:[^`\\]|\\.)*)`", re.DOTALL).match(text, i + 1)
        if not body:
            raise _Malformed("unclosed backtick")
        inner = _scan(re.sub(r"\\([`\\$])", r"\1", body.group(1)), 0, False, scripts, depth + 1)[0]
        i = body.end()
    else:
        inner, i = _scan(text, i + 2, True, scripts, depth + 1)
    scripts.append(inner)
    return "$%s%d%s" % (_SUBST, len(scripts) - 1, _SUBST), i


def _heredoc_references(body: str, scripts: list, depth: int) -> str:
    """References to the commands in a here-document whose delimiter is not quoted, because the shell runs them."""
    refs, i = "", 0
    while True:
        m = re.compile(r"\\|`|\$[({]").search(body, i)
        if not m:
            return refs
        if m.group() == "\\":
            i = m.end() + 1
            continue
        word, i = _scan_expansion(body, m.start(), scripts, depth + 1, True)
        refs += "".join("$" + ref.group() for ref in _SUBST_RE.finditer(word))


def _behind_heredocs(text: str, i: int, pending: list, scripts: list, out: list, depth: int) -> int:
    """The index behind the bodies of the here-documents that were announced on the line before `i`.

    Each body goes to its place in `scripts`, and what the shell runs in it behind the word in `out` that stands for it.
    """
    for delimiter, strips_tabs, is_quoted, body_at, word_at in pending:
        lines: list[str] = []
        while True:
            if i >= len(text):
                raise _Malformed("unclosed here-document")
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            line = text[i:end].rstrip("\r")
            line = line.lstrip("\t") if strips_tabs else line
            i = end + 1
            if line == delimiter:
                break
            lines.append(line + "\n")
        scripts[body_at] = "".join(lines)
        if not is_quoted:
            out[word_at] += _heredoc_references(scripts[body_at], scripts, depth)
    return min(i, len(text))


def _scan(text: str, i: int, nested: bool, scripts: list, depth: int = 0) -> tuple[str, int]:
    """Rewrite shell text so that shlex can split it: (rewritten text, index behind it).

    Operators and redirections become marked words, which quoted ones cannot be mistaken for. Comments,
    line continuations and arithmetic disappear, and substitutions and here-documents become a reference into `scripts`.
    With `nested` the text ends at the parenthesis that closes the substitution it is in.
    """
    if depth > 20:
        raise _Malformed("nested too deeply")
    out: list[str] = []
    # (delimiter, whether tabs are stripped, whether it was quoted, index of the body in `scripts`, of its word in `out`)
    heredocs: list[tuple[str, bool, bool, int, int]] = []
    parens, quoted, in_word = 0, False, False
    while i < len(text):
        c = text[i]
        if c == "\\":
            if text[i + 1 : i + 2] != "\n":
                out.append(text[i : i + 2])
                in_word = True
            i += 2
            continue
        if c == "`" or text.startswith(("$(", "${"), i) or (not quoted and text.startswith(("<(", ">("), i)):
            word, i = _scan_expansion(text, i, scripts, depth, quoted)
            out.append(word)
            in_word = True
            continue
        if c == "$" and _NAME_RE.match(text, i):
            out.append((_QUOTED_VAR if quoted else _VAR) + c)
            in_word = True
            i += 1
            continue
        if not quoted and text.startswith("$'", i):
            ansi = _ANSI_RE.match(text, i)
            if not ansi:
                raise _Malformed("unclosed quote")
            out.append("'%s'" % _ansi_text(ansi.group(1)).replace("'", "'\\''"))
            in_word = True
            i = ansi.end()
            continue
        if not quoted and text.startswith('$"', i):
            i += 1  # a text to be translated, which is quoted like any other
            continue
        if quoted or c == '"':
            quoted = quoted != (c == '"')
            out.append(c)
            in_word = True
            i += 1
            continue
        if c == "'":
            end = text.find("'", i + 1)
            if end < 0:
                raise _Malformed("unclosed quote")
            out.append(text[i : end + 1])
            in_word = True
            i = end + 1
            continue
        if c == "#" and not in_word:
            end = text.find("\n", i)
            i = len(text) if end < 0 else end
            continue
        if nested and c == ")" and parens == 0:
            if heredocs:
                raise _Malformed("unclosed here-document")
            return "".join(out), i + 1
        if not in_word and text.startswith("((", i) and _is_arithmetic(text, i + 2):
            word, i = _scan_body(text, i + 2, True, scripts, depth, False)
            out.append(" : %s " % word)  # a command that does nothing but run what is substituted in it
            continue

        fd = None if in_word else _REDIRECT_FD_RE.match(text, i)
        redirect = _REDIRECT_RE.match(text, fd.end() if fd else i)
        if redirect:
            i = redirect.end()
            in_word = False
            if redirect.group() in ("<<", "<<-"):
                word = _HEREDOC_WORD_RE.match(text, i)
                if not word:
                    raise _Malformed("here-document without a delimiter")
                delimiter = re.sub(r"""\\(.)|\$(?=['"])|['"]""", lambda m: m.group(1) or "", word.group(1))
                is_quoted = re.search(r"""[\\'"]""", word.group(1)) is not None
                scripts.append("")
                out += [" %s<< " % _REDIRECT, "%sh%d%s" % (_SUBST, len(scripts) - 1, _SUBST), " "]
                heredocs.append((delimiter, redirect.group() == "<<-", is_quoted, len(scripts) - 1, len(out) - 2))
                i = word.end()
            else:
                out.append(" %s%s " % (_REDIRECT, redirect.group()))
            continue
        operator = _OPERATOR_RE.match(text, i)
        if operator:
            i = operator.end()
            in_word = False
            parens += {"(": 1, ")": -1}.get(c, 0)
            out.append(" %s%s " % (_OP, ";" if c == "\n" else operator.group()))
            if c == "\n" and heredocs:
                i, heredocs = _behind_heredocs(text, i, heredocs, scripts, out, depth), []
            continue
        out.append(c)
        in_word = not c.isspace()
        i += 1
    if quoted or nested or heredocs:
        raise _Malformed("unclosed quote, substitution or here-document")
    return "".join(out), i


class _Command:
    """A simple command, with the directory and the environment that the commands before it have left."""

    __slots__ = (
        "argv", "env", "variables", "cwd", "sure", "before", "after", "keyword", "nested", "redirects", "stdin_bodies",
        "inside", "fed", "gated", "dropped", "env_cleared",
    )

    def __init__(
        self, argv, env, variables, cwd, sure, before="", after="", keyword=False, nested=False, redirects=(),
        stdin_bodies=(), inside=None, fed=False, gated=False, dropped=frozenset(), env_cleared=False,
    ) -> None:
        self.argv, self.env = argv, env  # `env` holds only what the command line itself sets
        self.variables = variables  # those of the shell, which only `eval` still sees
        self.cwd, self.sure = cwd, sure  # not sure after `cd "$DIR"`: `cwd` is then the last one known
        self.before, self.after = before, after  # the operators around it
        self.keyword, self.nested = keyword, nested  # behind `if`, `!` and the like; in a substitution
        self.redirects = redirects  # (operator, the word behind it), without here-documents
        self.stdin_bodies = stdin_bodies  # the texts of its here-documents and here-strings
        self.inside = {} if inside is None else inside  # {reference: the commands of that substitution}, one for all of a line
        # Whether more arguments come from elsewhere: behind these (True), or in place of a text among them (that text).
        self.fed = fed
        self.gated = gated  # `circuit-breaker.py test` runs it
        # What it does not get of the environment outside of the line: the names that `unset` and `env -u` took away, and
        # whether `env -i` took all of it. `env` cannot tell, because it never had these.
        self.dropped, self.env_cleared = dropped, env_cleared

    def but(self, argv: list, env: dict | None = None, cwd: str | None = None) -> "_Command":
        env, cwd = self.env if env is None else env, self.cwd if cwd is None else cwd
        return _Command(
            argv, env, self.variables, cwd, self.sure, self.before, self.after, self.keyword, self.nested, self.redirects,
            self.stdin_bodies, self.inside, self.fed, self.gated, self.dropped, self.env_cleared,
        )

    @property
    def program(self) -> str:
        """Its name in small letters: a Mac starts `Circuit-Breaker.py` and `GIT` as well."""
        return os.path.basename(self.argv[0]).lower() if self.argv else ""


_UNKNOWN = "$"  # what a variable holds of which only the shell knows the value
_PLAIN_NAME_RE = re.compile(r"[A-Za-z_]\w*\Z")
_DECLARERS = ("export", "declare", "typeset", "readonly", "local")
# Builtins that put what they read into the variables that they name: their options with a value.
_FILLERS = {"read": ("adinNptu", ()), "mapfile": ("dnOsuCc", ()), "readarray": ("dnOsuCc", ())}


def _behind_builtin(argv: list) -> list:
    """The command behind `builtin` and `command`, by which the shell runs a builtin of its own all the same."""
    while argv and argv[0] in ("builtin", "command"):
        opts, rest = _options(argv[1:])
        if not rest or any(name in ("-v", "-V") for name, _ in opts):
            break  # it does nothing, or only asks where a command is
        argv = rest
    return argv


def _filled_names(argv: list) -> list[str]:
    """The variables that a builtin gives a value that only the shell knows: `read X`, `printf -v X`, `for X in ...`."""
    name, args, found = argv[0] if argv else "", argv[1:], []
    if name in ("for", "select"):  # `for ((` names none, and some shells take several
        found = [word for word in args[: args.index("in") if "in" in args else 1] if _PLAIN_NAME_RE.match(word)]
    elif name == "getopts":
        found = _options(args)[1][1:2]
    elif name == "printf":
        found = [value for option, value in _options(args, "v")[0] if option == "-v"]
    elif name in _FILLERS:
        opts, words = _options(args, *_FILLERS[name])
        found = [value for option, value in opts if option == "-a"] + words
    return [word.partition("[")[0] for word in found]


def _declared_name(word: str) -> str:
    """The variable that a word of `export` and the like is about: `X`, `X=1`, `X+=1`, `X[0]=1`."""
    return word.partition("=")[0].rstrip("+").partition("[")[0]


def _is_open_name(name: str) -> bool:
    """Whether only the shell knows which variables this names: `$(echo X)`, `${Y:-X}`, `{X,Y}`. An option names none."""
    return not _PLAIN_NAME_RE.match(name) and not name.startswith(("-", "+"))


class _State:
    """What `cd`, `export`, `unset` and the builtins that fill a variable change for the commands behind them."""

    def __init__(
        self, cwd: str, sure: bool, env: dict, variables: dict, inside: dict | None = None,
        dropped: frozenset = frozenset(), env_cleared: bool = False,
    ) -> None:
        self.cwd, self.sure, self.env, self.variables = cwd, sure, env, variables
        self.inside = {} if inside is None else inside  # as in _Command, and never a copy
        self.dropped, self.env_cleared = dropped, env_cleared  # as in _Command

    def copy(self) -> "_State":
        return _State(
            self.cwd, self.sure, dict(self.env), dict(self.variables), self.inside, self.dropped, self.env_cleared
        )

    def expand(self, word: str) -> str:
        """Put in the variables that the command line itself has set. All others stay as they are written."""

        def value(m) -> str:
            name = m.group(2) or m.group(3)
            known = self.variables.get(name, self.env.get(name, _UNKNOWN))
            return m.group()[1:] if "$" in known or "`" in known else known

        return _MARKED_VAR_RE.sub(value, word)

    def words(self, word: str) -> list[str]:
        """The same as arguments: `$X` is split into words, and is none when it is empty, unless it is quoted."""
        text = self.expand(word)
        m = _MARKED_VAR_RE.fullmatch(word)
        return text.split() if m and m.group(1) == _VAR else [text]

    def apply(self, argv: list, assigned: dict) -> None:
        if not argv:
            self.variables.update(assigned)
            self.env.update((k, v) for k, v in assigned.items() if k in self.env)
            return
        argv = _behind_builtin(argv)
        for name in _filled_names(argv):
            self.variables[name] = _UNKNOWN
            if name in self.env:
                self.env[name] = _UNKNOWN
        if argv[0] in ("cd", "pushd"):
            targets = [a for a in argv[1:] if a not in ("-L", "-P", "-e", "-@", "--")]
            target = targets[0] if targets else "~"
            if target == "-" or not _is_literal(target):
                self.sure = False
            else:
                self.cwd = _join(self.cwd, target)
                self.sure = self.sure or os.path.isabs(os.path.expanduser(target))
        elif argv[0] == "popd":
            self.sure = False
        elif argv[0] in _DECLARERS:
            for word in argv[1:]:
                m = _ASSIGNMENT_RE.match(word)
                name = _declared_name(word)
                if m:
                    self.variables[name] = m.group(2)
                elif _is_open_name(name):
                    self.variables[name] = _UNKNOWN  # for _judge_environment(), which asks of a later command as well
                if argv[0] == "export" and name in self.variables:
                    self.env[name] = self.variables[name]
        elif argv[0] == "unset":
            self.dropped = self.dropped | _unset_names(argv)
            for word in argv[1:]:
                self.env.pop(word, None)
                self.variables.pop(word, None)


def _parse(
    text: str, cwd: str, sure: bool = True, env: dict | None = None, variables: dict | None = None,
    dropped: frozenset = frozenset(), env_cleared: bool = False,
) -> list[_Command]:
    """The simple commands of a command line in order; raises ValueError when it cannot be parsed."""
    scripts: list[str] = []
    clean = _scan(_MARKS_RE.sub("", text), 0, False, scripts)[0]
    commands: list[_Command] = []
    state = _State(cwd, sure, dict(env or {}), dict(variables or {}), None, dropped, env_cleared)
    _collect(clean, scripts, state, False, commands)
    # `{ bash; } <<EOF`: what is fed to a group, any command in it may read.
    loose = [body for c in commands if not c.argv or c.argv[0] in _GROUP_ENDS for body in c.stdin_bodies]
    for c in commands if loose else ():
        if not c.stdin_bodies and c.before not in _PIPES:
            c.stdin_bodies = tuple(loose)
    return commands


def _collect(clean: str, scripts: list, state: _State, nested: bool, commands: list) -> None:
    import shlex

    outer: list[_State] = []  # what holds again behind the subshells around the current command
    words: list[str] = []
    before = ""
    for token in shlex.split(clean, posix=True) + [_OP + ";"]:
        if not token.startswith(_OP):
            words.append(token)
            continue
        op = token[len(_OP) :]
        if words:
            _collect_one(words, before, op, scripts, state, nested, commands)
            words, before = [], op
        elif op not in (";", "("):  # a line break or `(` behind an operator: that one still counts
            before = op
            if op != ")" and commands:
                commands[-1].after = op  # `( ... ) |` pipes the last command as well
        if op == "(":
            outer.append(state.copy())
        elif op == ")" and outer:
            state = outer.pop()


def _collect_one(
    words: list, before: str, after: str, scripts: list, state: _State, nested: bool, commands: list
) -> None:
    for word in words:
        for ref in _SUBST_RE.findall(word):
            start = len(commands)
            _collect(scripts[int(ref)], scripts, state.copy(), True, commands)
            state.inside[ref] = commands[start:]
    plain, redirects, bodies, op = [], [], [], ""
    for word in words:
        if word.startswith(_REDIRECT):
            op = word[len(_REDIRECT) :]
        elif op == "<<":
            bodies.append(scripts[int(_BODY_RE.match(word).group(1))])
            op = ""
        elif op:
            redirects.append((op, state.expand(word)))  # a file, or the number of another descriptor
            bodies += [state.expand(word)] if op == "<<<" else []
            op = ""
        else:
            plain.append(word)
    start = 0
    while start < len(plain) and (plain[start] in _KEYWORDS or plain[start] == "function"):
        start += 2 if plain[start] == "function" else 1  # `function NAME { ... }`: what it does counts where it is defined
    keyword, assigned = start > 0, {}
    while start < len(plain):
        m = _ASSIGNMENT_RE.match(plain[start])
        if not m:
            break
        assigned[m.group(1)] = state.expand(m.group(2))
        start += 1
    argv = [part for word in plain[start:] for part in state.words(word)]
    env, variables = dict(state.env, **assigned), dict(state.variables)
    commands.append(
        _Command(
            argv, env, variables, state.cwd, state.sure, before, after, keyword, nested, tuple(redirects), tuple(bodies),
            state.inside, dropped=state.dropped, env_cleared=state.env_cleared,
        )
    )
    if before != "||":  # in `cd DIR || exit` the first one is assumed to have worked
        state.apply(argv, assigned)


def _option_at(args: list, i: int, short: str, long: tuple) -> tuple[list, int]:
    """([(name, value)] of the option, or of the joined short ones, at `i`; the index behind them and a value)."""
    arg, found = args[i], []
    i += 1
    if arg.startswith("--"):
        name, eq, value = arg.partition("=")
        if not eq and name in long:
            value = args[i] if i < len(args) else ""
            i += 1
        return [(name, value)], i
    for n, letter in enumerate(arg[1:], 2):
        if letter in short:
            value = arg[n:]
            if not value:
                value = args[i] if i < len(args) else ""
                i += 1
            found.append(("-" + letter, value))
            break
        found.append(("-" + letter, ""))
    return found, i


def _options(args: list, short: str = "", long: tuple = ()) -> tuple[list, list]:
    """Split off the leading options: ([(name, value)], the rest). `short` and `long` are those with a value."""
    found, i = [], 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        if args[i] == "--":
            i += 1
            break
        options, i = _option_at(args, i, short, long)
        found += options
    return found, args[i:]


def _unset_names(argv: list) -> frozenset:
    """The variables that `unset` takes away, also by their only element: `unset 'X[0]'`."""
    return frozenset(word.partition("[")[0] for word in _options(argv[1:])[1])


def _operands(args: list, short: str = "", long: tuple = ()) -> tuple[list, list]:
    """The same for a program that takes options behind its operands as well: ([(name, value)], the operands)."""
    found, words, i = [], [], 0
    while i < len(args):
        if args[i] == "--":
            return found, words + args[i + 1 :]
        if args[i] == "-" or not args[i].startswith("-"):
            words.append(args[i])
            i += 1
        else:
            options, i = _option_at(args, i, short, long)
            found += options
    return found, words


# Programs that run the command in their arguments: the options in front of it that take a value.
_WRAPPERS = {
    "nohup": ("", ()),
    "setsid": ("", ()),
    "builtin": ("", ()),
    "command": ("", ()),
    "exec": ("a", ()),
    "time": ("fo", ()),
    "nice": ("n", ("--adjustment",)),
    "caffeinate": ("tw", ()),
    "stdbuf": ("ioe", ("--input", "--output", "--error")),
    "xargs": (
        "IJLnPsEdaRS",
        ("--max-args", "--max-procs", "--max-chars", "--arg-file", "--delimiter", "--process-slot-var"),
    ),
    "env": ("uCPS", ("--unset", "--chdir", "--split-string")),
    "sudo": (
        "ugChprtTUDR",
        ("--user", "--group", "--close-from", "--host", "--prompt", "--role", "--type", "--command-timeout",
         "--other-user", "--chdir", "--chroot"),
    ),
    "doas": ("uC", ()),
    "flock": ("wEc", ("--wait", "--timeout", "--conflict-exit-code", "--command")),
    # That of BSD and of util-linux; -F and -k are no more than switches in the one, and unknown to the other.
    "script": (
        "ctTEIOBmo",
        ("--command", "--echo", "--log-in", "--log-out", "--log-io", "--log-timing", "--logging-format", "--output-limit"),
    ),
    "watch": ("nqs", ("--interval", "--equexit", "--shotsdir")),  # -d may have a value, but only a joined one
}
_PARALLEL_OPTIONS = (
    "jPaSNnLsIECJ",
    ("--jobs", "--max-procs", "--procs", "--arg-file", "--sshlogin", "--sshloginfile", "--slf", "--max-args",
     "--max-replace-args", "--max-chars", "--colsep", "--joblog", "--results", "--tmpdir", "--delay", "--timeout",
     "--retries", "--halt", "--halt-on-error", "--wd", "--workdir", "--env", "--tagstring", "--load",
     "--memfree", "--memsuspend", "--nice", "--block", "--recstart", "--recend", "--basefile", "--transferfile",
     "--return", "--profile", "--rpl", "--compress-program", "--header", "--limit"),
)
MAX_PARALLEL = 256  # how many commands of one `parallel` are written out


def _started(program: str, args: list) -> list[str]:
    """The command that `flock`, `script` or `watch` starts. What is a whole line goes to a shell."""
    opts, rest = _options(args, *_WRAPPERS[program])
    if program == "watch":
        # It makes one line of all its arguments, unless it is told not to.
        is_plain = not rest or any(name in ("-x", "--exec") for name, _ in opts)
        return rest if is_plain else ["sh", "-c", " ".join(rest)]
    lines = [value for name, value in opts if name in ("-c", "--command")]
    if not lines:
        rest = rest[1:]  # behind the lock, or the file that gets the typescript
        if rest[:1] in (["-c"], ["--command"]):
            lines = rest[1:2]
        elif rest[:1] == ["--"]:
            rest = rest[1:]
    return ["sh", "-c", lines[-1]] if lines else rest


def _parallel_lines(args: list) -> list[str]:
    """The command lines that `parallel` makes of its template and of the arguments behind each `:::`."""
    import itertools
    import shlex

    opts, rest = _options(args, *_PARALLEL_OPTIONS)
    words, groups, is_file = [], [], False
    for word in rest:
        if word in (":::", ":::+", "::::", "::::+"):
            is_file = word.startswith("::::")
            groups.append(["$_"] if is_file else [])  # only the shell knows what is in a file
        elif not groups:
            words.append(word)
        elif not is_file:
            groups[-1].append(word)
    template = " ".join(words)
    for name, value in opts:
        if name == "-I" and value:
            template = template.replace(value, "{}")

    def filled(values: tuple) -> str:
        if not template:
            return " ".join(values)  # each of them is a command itself

        def quoted(value: str, how: str) -> str:
            if value == "$_":
                return value
            value = os.path.dirname(value) if how == "//" else os.path.basename(value) if how.startswith("/") else value
            return shlex.quote(os.path.splitext(value)[0] if how.endswith(".") else value)

        def put(m) -> str:
            at = int(m.group(1) or 0)
            chosen = values if not at else values[at - 1 : at] or ("$_",)
            return " ".join(quoted(value, m.group(2)) for value in chosen)

        line, count = re.subn(r"\{(\d*)(//|/\.|/|\.|)\}", put, template)
        return line if count else line + "".join(" " + quoted(value, "") for value in values)

    lines = []
    # Without `:::` the arguments come by the standard input.
    for values in itertools.product(*(groups or [["$_"]])):
        if len(lines) == MAX_PARALLEL:
            raise _Malformed("too many commands")
        lines.append(filled(values))
    return lines


def _replaced_text(own: list, opts: list) -> str:
    """The text in a command that `xargs` puts its input in place of, as by `-I %`; "" when that comes behind it.

    `own` are the arguments in front of that command: `-i.bak` behind it is an option of `sed`.
    """
    marks = [value or "{}" for name, value in opts if name in ("-I", "-J", "-i", "--replace")]
    marks += [arg[2:] for arg in own if re.match(r"-i.", arg)]  # `-i%`, which looks like two options
    return marks[-1] if marks else ""


def _is_known(cmd: _Command, word: str) -> bool:
    """Whether a word of a command is just what it says: neither the shell nor `xargs` puts anything in."""
    return _is_literal(word) and not (isinstance(cmd.fed, str) and cmd.fed in word)


def _env_long(word: str) -> str:
    """A long option of `env` that takes a value, by its full name: for GNU its beginning will do, as in `--sp=...`."""
    name, eq, value = word.partition("=")
    return next((known for known in _WRAPPERS["env"][1] if len(name) > 2 and known.startswith(name)), name) + eq + value


def _env_options(args: list) -> tuple[list, list]:
    """_options() for `env`, which reads the text behind `-S` as more of its own arguments, and a `-` alone as `-i`."""
    import shlex

    found, i = [], 0
    while i < len(args) and args[i].startswith("-") and args[i] != "--":
        if args[i] == "-":
            options, i = [("-i", "")], i + 1
        else:
            word = _env_long(args[i]) if args[i].startswith("--") else args[i]
            options, i = _option_at(args[:i] + [word] + args[i + 1 :], i, *_WRAPPERS["env"])
        name, value = options[-1]
        if name in ("-S", "--split-string"):
            try:
                words = shlex.split(value)
            except ValueError:
                words = value.split()
            options, args, i = options[:-1], words + args[i:], 0
        found += options
    rest = args[i + 1 :] if args[i : i + 1] == ["--"] else args[i:]
    return (found + [("-i", "")], rest[1:]) if rest[:1] == ["-"] else (found, rest)


def _unwrap(cmd: _Command) -> _Command:
    """The command behind `env`, `sudo`, `timeout` and the like."""
    while cmd.argv:
        program, args = cmd.program, cmd.argv[1:]
        if program in ("env", "sudo"):
            opts, rest = _env_options(args) if program == "env" else _options(args, *_WRAPPERS[program])
            env, cwd, dropped, env_cleared = dict(cmd.env), cmd.cwd, cmd.dropped, cmd.env_cleared
            for name, value in opts:
                if name in ("-C", "-D", "--chdir") and _is_literal(value) and (program, name) != ("sudo", "-C"):
                    cwd = _join(cwd, value)
                elif program == "sudo":
                    continue
                elif name in ("-i", "--ignore-environment"):
                    env, env_cleared = {}, True
                elif name in ("-u", "--unset"):
                    env.pop(value, None)
                    dropped = dropped | {value}
                elif name.startswith("--") and name not in _WRAPPERS["env"][1]:
                    env_cleared = True  # it may be `--ignore-e`, which GNU takes for the whole word
            while rest and "=" in rest[0]:  # also of a name that only the shell knows: `env $(echo X)=1`
                name, _, value = rest[0].partition("=")
                env[name] = value
                rest = rest[1:]
            cmd = cmd.but(rest, env, cwd)
            cmd.dropped, cmd.env_cleared = dropped, env_cleared
        elif program in ("flock", "script", "watch"):
            cmd = cmd.but(_started(program, args))
        elif program in _WRAPPERS:
            opts, rest = _options(args, *_WRAPPERS[program])
            if program == "command" and any(name in ("-v", "-V") for name, _ in opts):
                rest = []  # only asks where it is
            is_cleared = program == "exec" and any(name == "-c" for name, _ in opts)  # it does what `env -i` does
            cmd = cmd.but(rest, {} if is_cleared else None)
            cmd.env_cleared = cmd.env_cleared or is_cleared
            if program == "xargs":
                cmd.fed = _replaced_text(args[: len(args) - len(rest)], opts) or True
        elif program in ("timeout", "gtimeout"):
            cmd = cmd.but(_options(args, "ks", ("--kill-after", "--signal"))[1][1:])
        elif program == "arch":  # of macOS: runs a program as one of another processor
            rest, env = args, dict(cmd.env)
            while rest and rest[0].startswith("-"):
                if rest[0] == "-e" and "=" in "".join(rest[1:2]):
                    env.update([rest[1].split("=", 1)])
                rest = rest[2 if rest[0] in ("-arch", "-d", "-e") else 1 :]
            cmd = cmd.but(rest, env)
        elif program == "coproc":  # behind it a command, or a group that may have a name
            rest = args[1:] if args[1:2] == ["{"] else args
            while rest and rest[0] in _KEYWORDS:
                rest = rest[1:]
            cmd = cmd.but(rest)
        else:
            break
    return cmd


_SHELLS = ("bash", "sh", "zsh", "dash", "ksh", "csh", "tcsh", "fish")
_SHELL_OPTIONS = ("oO", ("--rcfile", "--init-file"))
_PYTHON_OPTIONS = ("WXcm", ("--check-hash-based-pycs",))
_STDIN_NAMES = ("-", "/dev/stdin", "/dev/fd/0", "/proc/self/fd/0")
_FD_PATH_RE = re.compile(r"\A(?:/dev|/proc/self)/fd/\d+\Z")  # what the shell has opened for it, as by `3<<EOF`


def _shell_options(args: list) -> tuple[list, list]:
    """_options() for a shell, which takes back by `+` what `-` sets: `bash +x +o posix -c '...'`. `+x` keeps its sign,
    but nothing takes `-c` back: `bash +c '...'` runs that line as well. A `+` alone is an option that sets nothing."""
    found, i = [], 0
    while i < len(args) and args[i][:1] in ("-", "+") and args[i] != "-":
        if args[i] == "+":
            i += 1
            continue
        if args[i] == "--":
            i += 1
            break
        sign = args[i][0]
        options, i = _option_at(args, i, *_SHELL_OPTIONS)
        found += [(name if sign == "-" or name == "-c" else sign + name[1:], value) for name, value in options]
    return found, args[i:]


def _shell_line(cmd: _Command) -> str | None:
    """The command line that a shell is given by `-c`, or None."""
    opts, rest = _shell_options(cmd.argv[1:]) if cmd.program in _SHELLS else ([], [])
    return rest[0] if rest and any(name == "-c" for name, _ in opts) else None


def _reads_program(cmd: _Command) -> bool:
    """Whether a shell or an interpreter takes its program from an open file, or from a substitution as a file."""
    program, args = cmd.program, cmd.argv[1:]
    if program in _SHELLS:
        opts, rest = _shell_options(args)
        names = {name for name, _ in opts}
        if names & {"-c", "-n", "--version", "--help"}:
            return False
        rest = [] if "-s" in names else rest
    elif program in ("source", "."):
        rest = args or ["no file"]
    elif _is_python(program):
        opts, rest = _options(args, *_PYTHON_OPTIONS)
        if {name for name, _ in opts} & {"-c", "-m", "-V", "-h", "--version", "--help"}:
            return False
    elif program in _AWKS:
        files = [value for name, value in _options(args, *_AWK_OPTIONS)[0] if name in ("-f", "--file")]
        return any(name in _STDIN_NAMES or _FD_PATH_RE.match(name) for name in files)
    elif program == "parallel":  # without a command of its own, each line that it reads is one
        opts, rest = _options(args, *_PARALLEL_OPTIONS)
        if any(name in ("-a", "--arg-file", "-h", "--help", "-V", "--version") for name, _ in opts):
            return False
    elif program in _SCRIPT_RUNNERS:
        if _inline_codes(cmd) or any(arg in ("-v", "-h", "--version", "--help", "--test") for arg in args):
            return False
        rest = [arg for arg in args if arg == "-" or not arg.startswith("-")]
    else:
        return False
    if not rest or rest[0] in _STDIN_NAMES:
        return True
    return bool(_FD_PATH_RE.match(rest[0]) or _SUBST_WORD_RE.match(rest[0]))


def _eval_text(cmd: _Command) -> str:
    """What `eval` reads as a command line."""
    return " ".join(_options(cmd.argv[1:])[1])


def _is_open_text(cmd: _Command, text: str) -> bool:
    """Whether a text becomes a command only with what the line itself does not say: a substitution, `$1`, or a variable
    that is not set here or that such a thing is in."""

    def known(m) -> str:
        name = m.group(1) or m.group(2)
        value = cmd.variables.get(name, cmd.env.get(name, "$"))
        return m.group() if "$" in value or "`" in value else ""

    rest = _NAME_RE.sub(known, text)
    return "$" in rest or "`" in rest


def _executed(cmd: _Command, depth: int = 0) -> list[_Command]:
    """What a command runs in the end, also behind an interpreter: `bash -c '...'`, `python3 script.py`.

    A shell or an interpreter that reads its program from elsewhere stands for itself, unless that is a here-document. So
    does a shell whose line holds a substitution, next to the commands of that line: what comes out of it may be more.
    `trap`, `alias` and `circuit-breaker.py test` stand next to what they run sooner or later, and `source` next to its
    file, which may be called like a program that only reads.
    """
    cmd = _unwrap(cmd)

    def script(text: str, variables: dict | None = None, bodies: tuple = ()) -> list[_Command]:
        inner = []
        if depth < _MAX_DEPTH:
            inner = _parse(text, cmd.cwd, cmd.sure, cmd.env, variables, cmd.dropped, cmd.env_cleared)
        for c in inner:
            if bodies and not c.stdin_bodies and c.before not in _PIPES:
                c.stdin_bodies = bodies  # `bash -c bash <<EOF`
            if isinstance(cmd.fed, str):
                c.fed = cmd.fed  # `xargs -I % sh -c 'rm %'`
        return [found for c in inner for found in _executed(c, depth + 1)]

    def with_gate(run: _Command) -> list[_Command]:
        """`circuit-breaker.py test -- CMD` runs CMD as well, whatever that is."""
        args = run.argv[1:]
        if run.program != "circuit-breaker.py" or args[:1] != ["test"] or "--" not in args:
            return [run]
        behind = args[args.index("--") + 1 :]
        runs = _executed(run.but(behind), depth) if behind else []
        for found in runs:
            found.gated = True
        return [run] + runs

    if cmd.program == "eval":
        text = _eval_text(cmd)
        runs = script(text, cmd.variables, cmd.stdin_bodies)
        return [cmd] + runs if _is_open_text(cmd, text) else runs
    if cmd.program == "trap":
        args = cmd.argv[2:] if cmd.argv[1:2] == ["--"] else cmd.argv[1:]
        # With one argument, `-` or nothing for a command it only takes a trap back, and -l and -p print something.
        is_set = len(args) > 1 and args[0] not in ("", "-") and not re.match(r"-[lp]+\Z", args[0])
        return [cmd] + (script(args[0], cmd.variables) if is_set else [])
    if cmd.program == "alias":
        values = [word.partition("=")[2] for word in _options(cmd.argv[1:])[1] if "=" in word]
        runs = [run for value in values for run in script(value, cmd.variables)]
        for run in runs:
            run.fed = run.fed or True  # whoever uses it says what follows
        return [cmd] + runs
    if cmd.program in _SHELLS + ("source", ".", "parallel") and _reads_program(cmd):
        return [run for body in cmd.stdin_bodies for run in script(body, cmd.variables)] if cmd.stdin_bodies else [cmd]
    if cmd.program in ("source", "."):
        rest = _options(cmd.argv[1:])[1]
        return [cmd] + (with_gate(cmd.but(rest)) if rest else [])
    if cmd.program == "parallel":
        runs = [run for line in _parallel_lines(cmd.argv[1:]) for run in script(line)]
        if not {":::", ":::+"} & set(cmd.argv) or {"::::", "::::+"} & set(cmd.argv):
            for run in runs:
                run.fed = run.fed or "$_"  # what _parallel_lines() writes for an argument that it does not know
        return runs or [cmd]
    if cmd.program in _SHELLS:
        opts, rest = _shell_options(cmd.argv[1:])
        names = {name for name, _ in opts}
        if "-c" in names:
            runs = script(rest[0], None, cmd.stdin_bodies) if rest else []
            return [cmd] + runs if rest and _SUBST_RE.search(rest[0]) else runs
        return [] if "-n" in names else [cmd.but(rest)]  # `-n` only checks the syntax
    if _is_python(cmd.program) and not _reads_program(cmd):
        opts, rest = _options(cmd.argv[1:], *_PYTHON_OPTIONS)
        return [cmd] if any(name in ("-c", "-m") for name, _ in opts) else with_gate(cmd.but(rest))
    return with_gate(cmd)


def _is_python(program: str) -> bool:
    return re.match(r"python(?:3(?:\.\d+)?)?\Z", program.lower()) is not None


# --------------------------------------------------------------------------------------------------
# What a command writes, as far as its arguments tell
# --------------------------------------------------------------------------------------------------

# How far a command reaches from a path that it names.
_LINKED = -1  # it only makes a link that leads there
_ITSELF = 0  # it writes the path, or something below it that is named as well
_INTO = 1  # it may replace what a directory of git has in it
_BELOW = 2  # it takes everything below with it

_WRITING = (">", ">>", ">|", "&>", "&>>", "<>")
_GLOB_RE = re.compile(r"[*?\[]")

# Programs that write every file they name: their short and long options with a value.
_FILE_PROGRAMS = {
    "rm": ("", ()), "rmdir": ("", ()), "unlink": ("", ()),
    "shred": ("ns", ("--iterations", "--size", "--random-source")),
    "truncate": ("sr", ("--size", "--reference")),
    "touch": ("tdrA", ("--date", "--reference", "--time")),
    "mkdir": ("m", ("--mode",)),
    "chmod": ("", ()), "chown": ("", ()), "chgrp": ("", ()), "chflags": ("", ()),
    "tee": ("", ()), "sponge": ("", ()),
    "ed": ("p", ("--prompt",)), "ex": ("cSu", ()), "vi": ("cSu", ()), "vim": ("cSu", ("--cmd",)), "nano": ("", ()),
}
_REMOVERS = ("rm", "rmdir", "unlink", "shred")
_MODE_FIRST = ("chmod", "chown", "chgrp", "chflags")
_MODE_OPTIONS = frozenset(("-r", "-w", "-x", "-X", "-s", "-t", "-u", "-g", "-o", "-a"))  # `chmod -w FILE`
_INTO_OPTION = ("tS", ("--target-directory", "--suffix"))
# Programs that write the last path they name, or into it.
_COPIERS = {
    "cp": _INTO_OPTION, "mv": _INTO_OPTION, "ln": _INTO_OPTION,
    "install": ("mogtSBfhlMN", ("--mode", "--owner", "--group", "--target-directory", "--suffix", "--strip-program")),
    "rsync": (
        "efBTM",
        ("--rsh", "--filter", "--exclude", "--include", "--exclude-from", "--include-from", "--files-from", "--temp-dir",
         "--partial-dir", "--backup-dir", "--suffix", "--log-file", "--block-size", "--bwlimit", "--timeout", "--port",
         "--password-file", "--max-size", "--min-size", "--compare-dest", "--copy-dest", "--link-dest", "--chmod",
         "--chown", "--out-format", "--info", "--debug", "--rsync-path", "--modify-window", "--max-delete"),
    ),
    "ditto": ("", ("--arch", "--bom", "--zlibCompressionLevel")),
    "scp": ("PiocFlSJDX", ()),
}
_SORT_OPTIONS = ("oktST", ("--output", "--key", "--field-separator", "--buffer-size", "--temporary-directory", "--parallel"))
_SED_OPTIONS = ("ef", ("--expression", "--file", "--line-length"))
_SCRIPT_RUNNERS = ("perl", "ruby", "node", "nodejs", "bun")
_AWKS = ("awk", "gawk", "mawk", "nawk")
_AWK_OPTIONS = ("Fvfi", ("--field-separator", "--assign", "--file", "--include"))
_SED_IN_PLACE_RE = re.compile(r"-[nErsuzal]*[iI]|--i")
_PERL_IN_PLACE_RE = re.compile(r"-[acnpsStTuUwWXl0-7]*i")  # -i, -pi, -0777pi

# Programs that write what they fetch or unpack: their short and long options with a value.
_CURL_OPTIONS = (
    "AbcCdDeEFHKmoPQrtTuUwxXyYz",
    ("--output", "--output-dir", "--dump-header", "--cookie-jar", "--trace", "--trace-ascii", "--stderr", "--etag-save",
     "--etag-compare", "--libcurl", "--hsts", "--alt-svc", "--url", "--request", "--header", "--data", "--data-raw",
     "--data-ascii", "--data-binary", "--data-urlencode", "--json", "--form", "--form-string", "--user", "--user-agent",
     "--referer", "--cookie", "--config", "--proxy", "--noproxy", "--proxy-user", "--upload-file", "--write-out", "--range",
     "--max-time", "--connect-timeout", "--retry", "--retry-delay", "--retry-max-time", "--limit-rate", "--max-filesize",
     "--max-redirs", "--cert", "--key", "--cacert", "--capath", "--ciphers", "--resolve", "--connect-to", "--interface",
     "--continue-at", "--time-cond", "--unix-socket", "--oauth2-bearer", "--netrc-file"),
)
_CURL_FILES = (
    "-D", "-c", "--dump-header", "--cookie-jar", "--trace", "--trace-ascii", "--stderr", "--etag-save", "--libcurl",
    "--hsts", "--alt-svc",
)
_WGET_OPTIONS = (
    "aoeiBtOTwQPUlADRIX",
    ("--output-document", "--output-file", "--append-output", "--directory-prefix", "--save-cookies", "--load-cookies",
     "--input-file", "--execute", "--tries", "--timeout", "--wait", "--user-agent", "--header", "--post-data", "--post-file",
     "--body-data", "--body-file", "--method", "--user", "--password", "--referer", "--level", "--accept", "--reject",
     "--base", "--quota", "--limit-rate", "--domains", "--ca-certificate", "--certificate", "--private-key"),
)
_TAR_OPTIONS = (
    "bCfFgHIKLNTVX",
    ("--directory", "--cd", "--file", "--exclude", "--exclude-from", "--files-from", "--strip-components", "--transform",
     "--use-compress-program", "--owner", "--group", "--mode", "--mtime", "--format", "--blocking-factor", "--newer",
     "--starting-file", "--suffix", "--listed-incremental", "--label"),
)
_CPIO_OPTIONS = ("DEFOICHMR", ("--directory", "--file", "--pattern-file", "--format", "--io-size", "--message", "--owner"))
_PATCH_OPTIONS = (
    "BdDFgioprVxYz",
    ("--directory", "--output", "--input", "--strip", "--reject-file", "--prefix", "--basename-prefix", "--suffix", "--fuzz",
     "--ifdef", "--get", "--version-control", "--reject-format", "--quoting-style", "--read-only", "--debug"),
)

_FIND_RUN = ("-exec", "-execdir", "-ok", "-okdir")
_FIND_PRINT = ("-fprint", "-fprint0", "-fprintf", "-fls")

_GIT_OPTIONS = ("Cc", ("--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix", "--attr-source"))
# The subcommands that write the files they name, with their options that take a value.
_GIT_WRITERS = {
    "checkout": ("bB", ("--conflict", "--orphan", "--pathspec-from-file")),
    "restore": ("s", ("--source", "--conflict", "--pathspec-from-file")),
    "rm": ("", ("--pathspec-from-file",)),
    "mv": ("", ()),
    "apply": ("pC", ("--exclude", "--include", "--directory", "--whitespace")),
}


def _redirect_targets(cmd: _Command) -> list[str]:
    """The words behind the redirections that write; `2>&1` and `3>&-` name no file."""
    return [
        word for op, word in cmd.redirects
        if op in _WRITING or (op == ">&" and not re.match(r"(?:\d+-?|-)\Z", word))
    ]


def _git_options(cmd: _Command) -> tuple[list, list]:
    """(options of git itself, the subcommand and its arguments)."""
    return _options(cmd.argv[1:], *_GIT_OPTIONS)


def _git_configs(opts: list) -> list[tuple[str, str]]:
    """What a git command sets for itself by -c and --config-env: (key in small letters, value if it is known)."""
    found = []
    for name, value in opts:
        if name in ("-c", "--config-env"):
            key, _, setting = value.partition("=")
            found.append((key.lower(), setting if name == "-c" else ""))
    return found


# What makes git run a program, read another configuration, or take something else for origin. In small letters.
_DANGEROUS_KEYS = frozenset((
    "core.fsmonitor", "core.hookspath", "core.pager", "core.editor", "core.sshcommand", "core.askpass", "diff.external",
    "sequence.editor", "credential.helper", "include.path", "core.gitproxy", "gpg.program",
))
_DANGEROUS_KEY_RE = re.compile(
    r"(?:alias|uploadpack|includeif)\..*|filter\..*\.(?:clean|smudge|process)|merge\..*\.driver"
    r"|remote\..*\.(?:fetch|url|pushurl)|url\..*\.(?:insteadof|pushinsteadof)|credential\..*\.helper"
    r"|gpg\..*\.program|diff\..*\.(?:textconv|command)|(?:difftool|mergetool|browser)\..*\.cmd", re.DOTALL
)
# Sections that hold such keys, as --rename-section and --remove-section name them.
_DANGEROUS_SECTION_RE = re.compile(
    r"remote\.origin|(?:include|includeif|core|url|filter|merge|credential|alias|gpg|diff|difftool|mergetool|browser)"
    r"(?:\..*)?", re.DOTALL
)


def _is_dangerous_git_config_key(key: str) -> bool:
    low = key.lower()
    return low in _DANGEROUS_KEYS or _DANGEROUS_KEY_RE.fullmatch(low) is not None


def _is_rerouting_key(key: str) -> bool:
    """Whether a key leads git past its hooks, or to a file that may say anything: that is refused in any repository."""
    low = key.lower()
    return low in ("core.hookspath", "include.path") or low.startswith("includeif.")


def _has_dangerous_config(opts: list) -> bool:
    return any(_is_dangerous_git_config_key(key) for key, _ in _git_configs(opts))


# The variables by which git runs another program, or reads another file.
_GIT_PROGRAM_VARIABLES = (
    "GIT_CONFIG", "GIT_SSH_COMMAND", "GIT_SSH", "GIT_PROXY_COMMAND", "GIT_EXEC_PATH", "GIT_SHALLOW_FILE",
    "GIT_EXTERNAL_DIFF", "GIT_ASKPASS", "SSH_ASKPASS", "XDG_CONFIG_HOME", "HOME",
)
# Those that do so as well, but for these values, which only leave something out.
_GIT_BENIGN_VALUES = {
    "GIT_CONFIG_GLOBAL": ("/dev/null",),
    "GIT_CONFIG_SYSTEM": ("/dev/null",),
    "GIT_PAGER": ("", "cat", "/bin/cat", "/usr/bin/cat"),
    "GIT_EDITOR": ("true", ":", "/usr/bin/true", "/bin/true"),
    "GIT_SEQUENCE_EDITOR": ("true", ":", "/usr/bin/true", "/bin/true"),
    "PAGER": ("", "cat", "/bin/cat", "/usr/bin/cat"),
    "EDITOR": ("true", ":", "/usr/bin/true", "/bin/true"),
    "VISUAL": ("true", ":", "/usr/bin/true", "/bin/true"),
}
# Those of them that are exported already, so that `HOME=/x; git status` changes them for git as well.
_EXPORTED_VARIABLES = ("HOME", "XDG_CONFIG_HOME", "EDITOR", "VISUAL", "PAGER")


def _parameter_keys(text: str) -> list[str]:
    """The keys that GIT_CONFIG_PARAMETERS may set: "" stands for one that nobody can read.

    The name of a section may hold a `=`, so each beginning of an entry that ends before one may be its key.
    """
    import shlex

    if not _is_literal(text):
        return [""] if text else []
    try:
        entries = shlex.split(text)
    except ValueError:
        return [""]
    return [entry[: m.start()] for entry in entries for m in re.finditer("=", entry)] + [e for e in entries if "=" not in e]


def _env_tamper(env: dict) -> tuple[str, bool]:
    """(what the environment of a git command leads it astray by, whether that is refused in any repository); ("", False)
    when it does not."""
    found = []
    for name, value in env.items():
        keys = [value] if name.startswith("GIT_CONFIG_KEY_") else []
        if name == "GIT_CONFIG_PARAMETERS":
            keys = _parameter_keys(value)
        elif name in _GIT_PROGRAM_VARIABLES or (name in _GIT_BENIGN_VALUES and value not in _GIT_BENIGN_VALUES[name]):
            found.append((name, False))
        for key in keys:
            if not _is_literal(key):
                found.append((name, False))
            elif _is_dangerous_git_config_key(key):
                found.append((key, _is_rerouting_key(key)))
    return max(found, key=lambda what: what[1], default=("", False))


def _git_env_tamper(cmd: _Command) -> tuple[str, bool]:
    """_env_tamper() for all that a git command gets from the line, also without an `export`."""
    exported = {name: cmd.variables[name] for name in _EXPORTED_VARIABLES if name in cmd.variables}
    return _env_tamper({**exported, **cmd.env})


_CONFIG_OPTIONS = ("f", ("--file", "--blob", "--type", "--default", "--comment", "--value", "--url"))
_CONFIG_VERBS = {  # those of newer versions of git: `git config set KEY VALUE`
    "list": "read", "get": "read", "set": "set", "unset": "set", "edit": "edit",
    "rename-section": "section", "remove-section": "section",
}


def _config_call(args: list) -> tuple[str, list, set]:
    """(what `git config` does: read, set, edit or section; the words that this is about; the names of its options)."""
    opts, words = _options(args, *_CONFIG_OPTIONS)  # behind the key even `--get` is a value
    verb = _CONFIG_VERBS.get(words[0] if words else "", "")
    if verb:
        more, words = _options(words[1:], *_CONFIG_OPTIONS)
        opts += more
    names = {name for name, _ in opts}
    if verb:
        return verb, words, names
    if "-e" in names or _is_given(names, "--edit"):
        return "edit", words, names
    if _is_given(names, "--rename-section", "--remove-section"):
        return "section", words, names
    if _is_given(names, "--add", "--replace-all", "--unset", "--unset-all"):
        return "set", words, names
    if "-l" in names or _is_given(names, "--list") or any(name.startswith("--get") for name in names):
        return "read", words, names
    return "set" if len(words) > 1 else "read", words, names


def _is_given(names, *options: str) -> bool:
    """Whether one of these long options is among `names`, also in a shorter form that git takes for it."""
    return any(len(name) > 3 and option.startswith(name) for name in names for option in options)


def _program_targets(cmd: _Command) -> list[tuple[str, str, int]]:
    """[(directory that it starts from, or "" when only the shell knows, path as it is written, how far it reaches)]."""
    program, args, here = cmd.program, cmd.argv[1:], cmd.cwd if cmd.sure else ""
    plain = program[1:] if program[:1] == "g" else ""  # gsed, grm: the GNU programs of Homebrew
    if plain in _FILE_PROGRAMS or plain in _COPIERS or plain in ("sed", "dd", "find", "sort", "tar", "cpio", "patch"):
        program = plain
    if program in _FILE_PROGRAMS:
        opts, words = _operands(args, *_FILE_PROGRAMS[program])
        names = {name for name, _ in opts}
        reach = _BELOW if program in _REMOVERS else _ITSELF
        if program in _MODE_FIRST:
            # Without its mode a directory shuts away all that is in it.
            reach = _BELOW if names & {"-R", "--recursive"} else _INTO
            if "--reference" not in names and not (program == "chmod" and names & _MODE_OPTIONS):
                words = words[1:]
        return [(here, word, reach) for word in words]
    if program in _COPIERS:
        return _copy_targets(program, args, here)
    if program == "sed" and any(_SED_IN_PLACE_RE.match(arg) for arg in args):
        opts, words = _operands(args, *_SED_OPTIONS)
        words = [word for word in words if word]  # `-i ''`
        has_script = any(name in ("-e", "-f", "--expression", "--file") for name, _ in opts)
        return [(here, word, _ITSELF) for word in (words if has_script else words[1:])]
    if program in ("perl", "ruby") and any(_PERL_IN_PLACE_RE.match(arg) for arg in args):
        code = _inline_code(cmd).split("\0")
        return [(here, arg, _ITSELF) for arg in args if arg and not arg.startswith("-") and arg not in code]
    if program in _AWKS:
        opts, words = _operands(args, *_AWK_OPTIONS)
        in_place = any(name in ("-i", "--include") and value == "inplace" for name, value in opts)
        return [(here, word, _ITSELF) for word in words[1:]] if in_place else []
    if program == "dd":
        return [(here, arg[len("of=") :], _ITSELF) for arg in args if arg.startswith("of=")]
    if program == "sort":
        opts = _operands(args, *_SORT_OPTIONS)[0]
        return [(here, value, _ITSELF) for name, value in opts if name in ("-o", "--output")]
    if program == "find":
        return _find_targets(cmd, here)
    if program == "git":
        return _git_targets(cmd, here)
    if program == "curl":
        return _curl_targets(args, here)
    if program == "wget":
        return _wget_targets(args, here)
    if program in ("tar", "bsdtar"):
        return _tar_targets(args, here)
    if program == "unzip":
        opts, words = _operands(args, "dP")
        if {name for name, _ in opts} & {"-l", "-v", "-t", "-p", "-Z", "-z", "-h"}:
            return []  # it lists, tests or prints
        return _unpacked([value for name, value in opts if name == "-d"], words[1:], here)
    if program == "cpio":
        opts, words = _operands(args, *_CPIO_OPTIONS)
        names = {name for name, _ in opts}
        if names & {"-p", "--pass-through"}:
            return [(here, word, _INTO) for word in words]
        if names & {"-i", "--extract"}:
            return _unpacked([value for name, value in opts if name in ("-D", "--directory")], words, here)
        return [(here, value, _ITSELF) for name, value in opts if name in ("-O", "-F", "--file")]
    if program == "patch":
        opts, words = _operands(args, *_PATCH_OPTIONS)
        directory = next((value for name, value in opts if name in ("-d", "--directory")), "")
        files = words[:1] + [value for name, value in opts if name in ("-o", "--output", "-r", "--reject-file")]
        found = [(here, os.path.join(directory, word), _ITSELF) for word in files if word != "-"]
        return found + [(here, directory or ".", _INTO)]
    return []


def _unpacked(directories: list, members: list, here: str) -> list[tuple[str, str, int]]:
    """What an archive may write that is unpacked in these directories, else where the command works."""
    found = []
    for directory in directories or ["."]:
        found += [(here, directory, _INTO)] + [(here, os.path.join(directory, member), _INTO) for member in members]
    return found


def _url_file(url: str) -> str:
    """The name under which a file is saved that is fetched from a URL, or ""."""
    path = re.split(r"[?#]", url)[0].partition("://")
    name = (path[2] or path[0]).partition("/")[2].rstrip("/").rpartition("/")[2]
    return name if name not in (".", "..") else ""


def _curl_targets(args: list, here: str) -> list[tuple[str, str, int]]:
    opts, words = _operands(args, *_CURL_OPTIONS)
    names = {name for name, _ in opts}
    directory = next((value for name, value in reversed(opts) if name == "--output-dir"), "")
    outputs = [value for name, value in opts if name in ("-o", "--output")]
    if names & {"-O", "--remote-name", "--remote-name-all"}:
        outputs += [_url_file(url) for url in words + [value for name, value in opts if name == "--url"]]
    found = [(here, directory, _INTO)] if directory else []
    found += [(here, os.path.join(directory, output), _ITSELF) for output in outputs if output not in ("", "-")]
    return found + [(here, value, _ITSELF) for name, value in opts if name in _CURL_FILES and value not in ("", "-")]


def _wget_targets(args: list, here: str) -> list[tuple[str, str, int]]:
    opts, words = _operands(args, *_WGET_OPTIONS)
    files = ("-O", "--output-document", "-o", "--output-file", "-a", "--append-output", "--save-cookies")
    found = [(here, value, _ITSELF) for name, value in opts if name in files and value not in ("", "-")]
    directory = next((value for name, value in reversed(opts) if name in ("-P", "--directory-prefix")), "")
    found += [(here, directory, _INTO)] if directory else []
    if not any(name in ("-O", "--output-document") for name, _ in opts):
        found += [(here, os.path.join(directory, name), _ITSELF) for name in map(_url_file, words) if name]
    return found


def _tar_targets(args: list, here: str) -> list[tuple[str, str, int]]:
    opts, rest = [], args
    if args and not args[0].startswith("-"):  # `tar xfC FILE DIR`: the values stand behind all of the letters
        rest = args[1:]
        for letter in args[0]:
            takes = letter in _TAR_OPTIONS[0]
            opts.append(("-" + letter, "".join(rest[:1]) if takes else ""))
            rest = rest[1:] if takes else rest
    more, words = _operands(rest, *_TAR_OPTIONS)
    opts += more
    names = {name for name, _ in opts}
    if names & {"-x", "--extract", "--get"}:
        places: list[str] = []
        for name, value in opts:
            if name in ("-C", "--directory", "--cd"):
                places.append(os.path.join(places[-1] if places else "", value))  # each is relative to the one before
        places += [value for name, value in opts if name == "--one-top-level" and value]
        return _unpacked(places, words, here)
    if not names & {"-c", "--create", "-r", "--append", "-u", "--update", "-A", "--catenate", "--concatenate", "--delete"}:
        return []
    found = [(here, value, _ITSELF) for name, value in opts if name in ("-f", "--file") and value not in ("", "-")]
    return found + ([(here, word, _BELOW) for word in words] if "--remove-files" in names else [])


def _copy_targets(program: str, args: list, here: str) -> list[tuple[str, str, int]]:
    opts, words = _operands(args, *_COPIERS[program])
    names = {name for name, _ in opts}
    if program == "install" and names & {"-d", "--directory"}:
        return [(here, word, _ITSELF) for word in words]
    has_into = program in ("cp", "mv", "ln", "install")  # the -t of rsync is about times
    into = [value for name, value in opts if name == "--target-directory" or (name == "-t" and has_into)]
    if into:
        sources, target = words, into[-1]
    elif len(words) > 1:
        sources, target = words[:-1], words[-1]
    else:
        sources, target = words, "." if program == "ln" else ""
    found = []
    if program in ("mv", "ln"):
        found = [(here, source, _BELOW if program == "mv" else _LINKED) for source in sources]
    if not target:
        return found
    is_whole = program in ("mv", "ln", "rsync", "ditto") or names & {"-r", "-R", "-a", "--recursive", "--archive"}
    reach = _INTO if is_whole else _ITSELF
    if program == "rsync" and any(name.startswith("--del") for name in names):
        reach = _BELOW
    found.append((here, target, reach))
    full = os.path.join(here, os.path.expanduser(target))
    is_known = _is_literal(target) and os.path.isabs(full)
    if into or len(sources) > 1 or target.endswith("/") or not is_known or os.path.isdir(full):
        for source in sources:
            name = os.path.basename(source.rstrip("/"))
            if name not in ("", ".", "..") and not (program == "rsync" and source.endswith("/")):
                found.append((here, target.rstrip("/") + "/" + name, reach))
    return found


def _find_actions(cmd: _Command) -> tuple[list, list, list, bool]:
    """(where `find` starts, the commands that it runs, the files that it prints to, whether it deletes)."""
    args, i, starts = cmd.argv[1:], 0, []
    while i < len(args) and re.match(r"-[HLPEXdsx]+\Z|-O\d", args[i]):
        i += 1
    while i < len(args) and not args[i].startswith("-") and args[i] not in ("(", ")", "!", ","):
        starts.append(args[i])
        i += 1
    runs, prints, deletes = [], [], False
    while i < len(args):
        arg = args[i]
        i += 1
        if arg in _FIND_RUN:
            end = i
            while end < len(args) and args[end] != ";" and not (args[end] == "+" and args[end - 1] == "{}"):
                end += 1
            run = cmd.but(args[i:end])
            run.redirects = ()  # those are of `find`
            try:
                runs += _executed(run)
            except ValueError:
                runs.append(run)
            i = end + 1
        elif arg in _FIND_PRINT:
            prints += args[i : i + 1]
            i += 1
        elif arg == "-delete":
            deletes = True
    return starts or ["."], runs, prints, deletes


def _find_spares_state(args: list) -> bool:
    """Whether `find` takes only names that nothing protected has, as in `find . -name '*.pyc' -delete`."""
    import fnmatch

    patterns = [args[i + 1].lower() for i, arg in enumerate(args[:-1]) if arg in ("-name", "-iname")]
    branches = 1 + sum(arg in ("-o", "-or", ",") for arg in args)
    if len(patterns) != branches or any(arg in ("!", "-not") for arg in args) or not all(map(_is_literal, patterns)):
        return False
    names = _STATE_NAMES + _PRIVATE_LISTS + ("pre-push", "hooks", "collab", ".git", ".lock")
    names += ("config", "config.worktree", ".gitconfig")
    names += ("s-1.json", "branch-x-0123456789ab.json", "0123456789ab-test-0123456789ab.log", "x.report", "x.jsonl")
    names += ("01234567-89ab-4def-8123-456789abcdef",)
    return not any(fnmatch.fnmatchcase(name, pattern) for pattern in patterns for name in names)


def _find_targets(cmd: _Command, here: str) -> list[tuple[str, str, int]]:
    starts, runs, prints, deletes = _find_actions(cmd)
    found = [(here, name, _ITSELF) for name in prints]
    for run in runs:
        found += [target for target in _program_targets(run) if "{}" not in target[1]]
    if deletes or prints or not all(map(_is_read_only, runs)):
        reach = _ITSELF if _find_spares_state(cmd.argv[1:]) else _BELOW
        found += [(here, start, reach) for start in starts]
    return found


def _git_targets(cmd: _Command, here: str) -> list[tuple[str, str, int]]:
    opts, rest = _git_options(cmd)
    name = rest[0] if rest else ""
    if name not in _GIT_WRITERS:
        return []
    for option, value in opts:
        if option == "-C":
            here = _join(here, value) if _is_literal(value) and (here or os.path.isabs(value)) else ""
    opts, words = _operands(rest[1:], *_GIT_WRITERS[name])
    words = [re.sub(r"\A:(?:/|\([^)]*\))", "", word) for word in words]
    if name == "apply":
        directory = next((value for option, value in opts if option == "--directory"), "")
        included = [(here, value, _ITSELF) for option, value in opts if option == "--include"]
        return [(here, word, _ITSELF) for word in words] + included + [(here, directory or ".", _INTO)]
    if name == "mv" and len(words) > 1:
        return [(here, word, _BELOW) for word in words[:-1]] + [(here, words[-1], _INTO)]
    return [(here, word, _BELOW if name in ("rm", "mv") else _ITSELF) for word in words]


def _inline_code(cmd: _Command) -> str:
    """The program text that an interpreter is given on the command line; several ones with a NUL between them."""
    return "\0".join(_inline_codes(cmd) + (list(cmd.stdin_bodies) if cmd.stdin_bodies and _reads_program(cmd) else []))


def _inline_codes(cmd: _Command) -> list[str]:
    """The program texts among the arguments of an interpreter."""
    program, args = cmd.program, cmd.argv[1:]
    if _is_python(program):
        return [value for name, value in _options(args, *_PYTHON_OPTIONS)[0] if name == "-c"]
    if program in _AWKS:
        opts, words = _options(args, *_AWK_OPTIONS)
        codes = [value for name, value in opts if name in ("-v", "--assign")]
        return codes + ([] if any(name in ("-f", "--file") for name, _ in opts) else words[:1])
    if program in ("perl", "ruby"):
        option = re.compile(r"-[A-Za-z0-7]*?[eE](.*)\Z", re.DOTALL)
    elif program in ("node", "nodejs", "bun"):
        option = re.compile(r"(?:-p?e|-p|--eval|--print)(?:=(.*))?\Z", re.DOTALL)
    else:
        return []
    codes = []
    for i, arg in enumerate(args):
        m = option.match(arg)
        if m:
            codes.append(m.group(1) or "".join(args[i + 1 : i + 2]))
    return codes


_MODE_RE = r"""['"](?:[rbtU]{0,2}[wax][rbt+]{0,3}|[rbtU]{1,2}\+[bt]?)['"]"""
_WRITE_CALL_RE = re.compile(
    # open(path, "w"), open(path, mode="a"), and as Perl does it: open(F, ">", $path), open(F, ">$path").
    r"""\bopen\b[^;\n]{0,300}?(?:[,=]\s*""" + _MODE_RE + r"""|['"]\s*(?:\+?>|\+<))"""
    r"""|\bos\.(?:open|replace)\s*\(|\.replace\s*\([^,()]*\)"""  # Path.replace(other), and not str.replace(old, new)
    r"""|\b(?:write_text|write_bytes|writeFile(?:Sync)?|appendFile(?:Sync)?|createWriteStream|unlink(?:Sync)?|remove"""
    r"""|rmdir(?:Sync)?|rmSync|rmtree|rename(?:Sync)?|f?truncate(?:Sync)?|l?chmod(?:Sync)?|copyFile(?:Sync)?|symlink(?:_to)?"""
    r"""|hardlink_to|touch|(?:File|IO)\.(?:write|binwrite|delete)|system|popen|exec(?:File)?Sync|spawn(?:Sync)?)"""
    r"""\b(?:\s*\(|\s+['"$])"""
    r"""|\bfs(?:\.promises)?\.rm\s*\(|\bshutil\.\w+\s*\(|\bFileUtils\b|\bsubprocess\b"""
)
_AWK_WRITE_RE = re.compile(r">|\||\bsystem\s*\(")
# What a program starts others with: subprocess, os.system(), child_process.exec(), `...`, %x{...}, qx(...).
_SPAWN_RE = re.compile(
    r"\b(?:subprocess|system|popen\w*|spawn\w*|exec\w*|check_call|check_output|child_process|qx)\b|`|%x", re.IGNORECASE
)
_CODE_PUSH_RE = re.compile(r"""(?:\A|[ /'"])git (?:[^ ]+ ){0,8}?(?:push|send-pack|http-push)(?:[ '"]|\Z)""")

# Programs that leave every file alone. What is missing here costs a look at the worktree before and after, and may not be
# given protected files, not even to read them.
_READERS = frozenset(
    "ls cat head tail wc grep egrep fgrep zgrep rg ag ack echo printf pwd cd pushd popd true false : test [ [[ stat file du "
    "df date whoami id uname hostname which type whereis printenv set unset export declare typeset readonly local shift "
    "return exit break continue alias unalias sleep ps pgrep diff cmp comm cut tr nl fold paste join column basename dirname "
    "realpath readlink jq tree less more md5 md5sum shasum sha1sum sha256sum cksum od hexdump strings seq expr bc man "
    "whatis history wait jobs clear trap ulimit umask tac rev zcat gzcat bzcat xzcat sha512sum b2sum read "
    "for case select in done fi esac } then else".split()
)
_SYSTEM_DIRS = ("", "/bin", "/usr/bin", "/usr/local/bin", "/opt/homebrew/bin")
_GIT_READS = frozenset(
    "status log show diff rev-parse rev-list ls-files ls-tree ls-remote cat-file blame annotate describe merge-base "
    "name-rev shortlog grep reflog for-each-ref show-ref show-branch var version help check-ignore check-attr "
    "count-objects whatchanged diff-tree diff-index diff-files range-diff cherry fsck".split()
)
_GIT_PRINTERS = frozenset("log show diff whatchanged diff-tree diff-index diff-files range-diff reflog".split())
# These leave behind what the repository has, or what they were told: no way to write new production code.
_GIT_SAFE = frozenset(
    "checkout switch stash pull fetch merge rebase reset restore commit add branch tag worktree clean cherry-pick revert "
    "submodule".split()
)


def _is_read_only(cmd: _Command) -> bool:
    if any(word != "/dev/null" for word in _redirect_targets(cmd)):
        return False
    if not cmd.argv:
        return True
    program, args = cmd.program, cmd.argv[1:]
    if program == "circuit-breaker.py":  # but its `test` runs whatever stands behind it
        return next((arg for arg in args if not arg.startswith("-")), "") != "test"
    if os.path.dirname(cmd.argv[0]) not in _SYSTEM_DIRS:
        return False
    if program == "git":
        return _is_git_read(cmd)
    if program == "find":
        _, runs, prints, deletes = _find_actions(cmd)
        return not deletes and not prints and all(map(_is_read_only, runs))
    if program == "sort":
        return not any(name == "-o" or name.startswith("--o") for name, _ in _operands(args, *_SORT_OPTIONS)[0])
    if program == "uniq":
        return len(_operands(args, "fsw", ("--skip-fields", "--skip-chars", "--check-chars"))[1]) < 2
    if program == "xxd":  # the second file is what it writes; its options are too odd to tell their values from files
        return sum(not arg.startswith("-") for arg in args) < 2
    if program == "yq":  # in place or split into files, also as in `yq -Pi`
        return not any(re.match(r"-[A-Za-z]*[is]|--(?:in|sp)", arg) for arg in args)
    if program == "sed":
        opts, words = _operands(args, *_SED_OPTIONS)
        if any(_SED_IN_PLACE_RE.match(arg) for arg in args) or any(name in ("-f", "--file") for name, _ in opts):
            return False
        scripts = [value for name, value in opts if name in ("-e", "--expression")] or words[:1]
        return all(re.match(r"[\d,$;~+\s!{}pdq=]*\Z", script) for script in scripts)  # `w` and `e` are not among them
    if program in ("tree", "rg"):  # the one writes to a file, and the other runs a program on each
        return not any(arg.startswith("-o" if program == "tree" else "--pre") for arg in args)
    return program in _READERS


def _is_git_read(cmd: _Command) -> bool:
    opts, rest = _git_options(cmd)
    if _has_dangerous_config(opts) or _git_env_tamper(cmd)[0]:
        return False
    name, args = rest[0] if rest else "", rest[1:]
    if name == "config":
        return _config_call(args)[0] == "read"
    if name == "remote":
        return _operands(args)[1][:1] in ([], ["show"], ["get-url"])
    if name in _GIT_PRINTERS and any(arg.startswith(("-o", "--ou")) for arg in args):
        return False
    return not name or name in _GIT_READS


def _is_safe_git(cmd: _Command) -> bool:
    """Whether it is a git command that changes files only to what the repository has for them."""
    if cmd.program != "git" or os.path.dirname(cmd.argv[0]) not in _SYSTEM_DIRS:
        return False
    opts, rest = _git_options(cmd)
    if not rest or rest[0] not in _GIT_SAFE or _has_dangerous_config(opts) or _git_env_tamper(cmd)[0]:
        return False
    if rest[0] == "rebase" and any(arg.startswith(("-x", "--ex")) for arg in rest[1:]):
        return False
    return not (rest[0] == "submodule" and "foreach" in rest)


# --------------------------------------------------------------------------------------------------
# Protected state: what only the scripts of this plugin write, or only the user
# --------------------------------------------------------------------------------------------------

_STATE_NAMES = (  # in $GITDIR/collab; everything else in there, like runs/, may be written
    "breakers", "slices", "evidence", "sessions", "critics", "push-tokens", "telemetry", ".prodfp", ".tickets",
    "main-broken.json",
)
_PRIVATE_LISTS = ("private-denylist.txt", "leak-allowlist.txt")  # in ~/.gemini/config
_CODE_STATE_RE = {
    name: re.compile(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])") for name in _STATE_NAMES
}
_USER_VARIABLES = (
    "AHOO_SWARM_SKIP_PUSH_GATE", "AHOO_SWARM_TEST_HOME", "AHOO_SWARM_PASS_ENV", "AHOO_SWARM_REQUIRED_CHECKS",
    "GIT_GRAFT_FILE", "GIT_REPLACE_REF_BASE",
)
# Whoever sets HOME for one of these has it read other lists and write its records elsewhere, and with the others git or gh
# asks another configuration or repository. To take them away does the same.
_HOME_READERS = ("ship.sh", "ship-gate.sh", "leak-scan.sh", "circuit-breaker.py")
_HOME_VARIABLES = ("HOME", "XDG_CONFIG_HOME", "GH_REPO")
# What these scripts may be given for git: it only leaves out a configuration.
_HARMLESS_GIT_VARIABLES = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}

# What a line may not mention that nobody can judge: in any repository, and where a swarm works. In small letters.
_GUARDED_WORDS_RE = re.compile(
    r"private-deny|leak-allow|hookspath|pre-push|\.git/(?:config|hooks)|%s|collab\W{1,8}(?:%s)"
    % ("|".join(map(str.lower, _USER_VARIABLES)), "|".join(map(re.escape, _STATE_NAMES)))
)
_GUARDED_CALLS_RE = re.compile(r"push-token|install-hooks|\boverride\b")
# What only the scripts of this plugin may ask of circuit-breaker.py. The words are common ones, so they count only next to
# its name: `record` as in "the record of the slice" is none of _SWARM_WORDS_RE.
_CB_PRIVATE_RE = re.compile(r"push-token\s+issue|\brecord\b(?!-)|preflight|doctor-passed")
_SWARM_WORDS_RE = re.compile(
    r"\bpush\b|send-pack|collab|\breplace\b|symbolic-ref|update-ref|set-head|ahoo_swarm_|" + _GUARDED_CALLS_RE.pattern
)
# The names in a patch that are worth a closer look.
_PATCH_PATH_RE = re.compile(r"^(?:\+\+\+|---|\*\*\*|Index:|rename to|copy to|diff --git) +(.+)$", re.MULTILINE)
_PATCH_WORDS_RE = re.compile(
    r"\.git/|collab|pre-push|private-deny|leak-allow|config|" + "|".join(map(re.escape, _STATE_NAMES))
)
MAX_PATCH_BYTES = 4 * 1024 * 1024


def _identity(path: str) -> tuple[int, int] | None:
    """What a path is, whatever it is called."""
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    return info.st_dev, info.st_ino


def _is_our_hook(path: str) -> bool:
    try:
        return os.path.isfile(path) and _push_gate().is_our_pre_push_hook(path)
    except Exception:  # without push-gate.py there is no such hook either
        return False


def _is_protected_repo(cb, git_dir: str) -> bool:
    """Whether a repository takes part in a swarm or has our push gate. In any other, the configuration, the hooks and
    the refs of git are nobody's business here."""
    return cb.has_swarm_state(git_dir) or _is_our_hook(os.path.join(git_dir, "hooks", "pre-push"))


def _globbed(name: str, pattern: str) -> bool:
    """Whether the shell finds a name by one part of a pattern, both in small letters."""
    import fnmatch

    return fnmatch.fnmatchcase(name, pattern) and (pattern.startswith(".") or not name.startswith("."))


def _braces(word: str) -> list[str]:
    """`a/{b,c}` as the shell writes it out."""
    if "{" not in word:
        return [word]
    done, left = [], [word]
    while left and len(done) + len(left) < 64:
        current = left.pop()
        m = re.search(r"(?<!\$)\{([^{}]*,[^{}]*)\}", current)
        if m:
            left += [current[: m.start()] + part + current[m.end() :] for part in m.group(1).split(",")]
        else:
            done.append(current)
    return done + left


# Where a line asks for the git directory: `"$(git rev-parse --git-common-dir)"/config`, `"$GIT_DIR"/hooks`.
_GIT_DIR_RE = re.compile(r"--(?:absolute-)?git-(?:common-)?dir\b|\bGIT_(?:COMMON_)?DIR\b")
# A variable that is given just that directory, and not a path in it: `GD=$(git rev-parse --git-dir)`.
_GIT_DIR_ASSIGN_RE = re.compile(
    r"\b([A-Za-z_]\w*)\s*=\s*['\"]?"
    r"(?:\$\([^)\n]*--(?:absolute-)?git-(?:common-)?dir\b[^)\n]*\)"
    r"|`[^`\n]*--(?:absolute-)?git-(?:common-)?dir\b[^`\n]*`"
    r"|\$\{?GIT_(?:COMMON_)?DIR\}?)"
    r"/*['\"]?(?=\s|[;&|)\n]|\Z)"
)


def _named_state(word: str, reach: int, line: str = "") -> str:
    """The protected state that a path names by its last parts, when only the shell knows where it begins.

    In the git directory any pattern counts that may find such a name. Elsewhere only one that says at least `col` does:
    `rm "$TMPDIR"/c*` is about something else.
    """
    parts = [part for part in word.lower().split("/") if part not in ("", ".")]
    in_git_dir = _GIT_DIR_RE.search(line) is not None
    git_dir_vars = {"git_dir", "git_common_dir"}  # in small letters, like the parts
    if in_git_dir:
        git_dir_vars.update(m.group(1).lower() for m in _GIT_DIR_ASSIGN_RE.finditer(line))

    def is_named(name: str, part: str) -> bool:
        return part == name or (_GLOB_RE.search(part) is not None and _globbed(name, part))

    for i, part in enumerate(parts):
        holder, is_last = parts[i - 1] if i else "", i + 1 == len(parts)
        var_match = _NAME_RE.fullmatch(holder)
        is_in_git = (
            holder == ".git"
            or (var_match is not None and (var_match.group(1) or var_match.group(2)) in git_dir_vars)
            or (in_git_dir and _SUBST_WORD_RE.fullmatch(holder) is not None)
        )
        says_enough = part == "collab" or is_in_git or len(re.match(r"[^*?\[\]]*", part).group()) >= 3
        if says_enough and is_named("collab", part):
            if is_last and reach != _ITSELF:
                return "collab"
            for name in () if is_last else _STATE_NAMES:
                if _globbed(name, parts[i + 1]):
                    return "collab/" + name
        if is_in_git and is_named("hooks", part):
            return "hooks/pre-push" if parts[i + 1 : i + 2] == ["pre-push"] else "git/hooks"
        for name in ("config", "config.worktree") if is_in_git and is_last else ():
            if is_named(name, part):
                return "git/" + name
    for name in _PRIVATE_LISTS:
        if parts[-1:] == [name]:
            return name
    return "hooks/pre-push" if parts[-2:] == ["hooks", "pre-push"] else ""


# The configuration of the user, which holds in every repository: ~/.gitconfig and ~/.config/git/config. In small letters.
_GLOBAL_CONFIG_RE = re.compile(r"(?:\A|/)(?:\.gitconfig|git/config)/*\Z")


def _global_configs() -> list[str]:
    """Where git looks for that configuration, whether it is there or not."""
    places = [os.path.expanduser("~/.gitconfig"), os.path.expanduser("~/.config/git/config")]
    if os.environ.get("XDG_CONFIG_HOME"):
        places.append(os.path.join(os.environ["XDG_CONFIG_HOME"], "git", "config"))
    return [os.path.normpath(place) for place in places if os.path.isabs(place)]


class _Table:
    """The protected paths of some repositories and of the user, by their names and by what they are."""

    def __init__(self, places: frozenset) -> None:
        gits = [path for kind, path in places if kind == "git"]
        guarded = [path for kind, path in places if kind == "guarded"]  # those of _is_protected_repo()
        entries: dict = {}  # path: label
        for git_dir in guarded:
            entries.update((os.path.join(git_dir, name), "git/" + name) for name in ("config", "config.worktree", "hooks"))
        # A label that begins with git/ holds no directory above it: else nobody could move anything in $HOME.
        entries.update((place, "git/global-config") for place in (_global_configs() if guarded else ()))
        for git_dir in gits:
            entries.update((os.path.join(git_dir, "collab", name), "collab/" + name) for name in _STATE_NAMES)
            hook = os.path.join(git_dir, "hooks", "pre-push")
            if _is_our_hook(hook):
                entries[hook] = "hooks/pre-push"
        config = os.path.expanduser("~/.gemini/config")
        if os.path.isabs(config):
            entries.update((os.path.join(config, name), name) for name in _PRIVATE_LISTS)
        for path, label in list(entries.items()):
            entries.setdefault(os.path.realpath(path), label)

        self.names: dict = {}  # path in small letters: (label, whether it exists)
        self.identities: dict = {}  # of what exists: its label
        self.children: dict = {}  # of a directory that holds protected names: {name in small letters: label}
        # Path in small letters, or identity, of what holds state: (whether it is there for nothing else, label).
        self.above: dict = {}
        # These decide over the guards whatever is in them by now: a link to one is another way in, and without its mode
        # nobody sees what it holds.
        inner = [(git_dir, "git") for git_dir in guarded] + [(config, "gemini/config")] * os.path.isabs(config)
        inner += [(os.path.join(git_dir, "collab"), "collab") for git_dir in gits]
        inner += [(os.path.join(git_dir, "hooks"), "hooks") for git_dir in guarded]
        for path, label in inner:
            self._hold(path, True, label)
        for path, label in entries.items():
            exists = os.path.lexists(path)
            self.names[path.lower()] = (label, exists)
            own, holder = _identity(path), _identity(os.path.dirname(path))
            if own is not None:
                self.identities[own] = label
            if holder is not None:
                self.children.setdefault(holder, {})[os.path.basename(path).lower()] = label
            current = path
            # Who removes a whole repository loosens nothing by that its config goes, too, unless it has more to lose.
            while exists and not label.startswith("git/") and current != os.path.dirname(current):
                current = os.path.dirname(current)
                self._hold(current, any(current == g or current.startswith(g + "/") for g in gits), label)

    def _hold(self, directory: str, is_inner: bool, label: str) -> None:
        for key in (directory.lower(), _identity(directory)):
            if key is not None and not self.above.get(key, (False, ""))[0]:
                self.above[key] = (is_inner, label)

    def match(self, path: str, reach: int) -> str:
        """The label of what a normal absolute path is, lies in or, by its `reach`, holds; else ""."""
        current = path.lower()
        while True:
            if current in self.names:
                return self.names[current][0]
            if current == os.path.dirname(current):
                break
            current = os.path.dirname(current)
        # A hard link, or another way to spell a name that the file system takes for the same.
        current, below = path, ""
        while True:
            identity = _identity(current)
            if identity is not None:
                label = self.identities.get(identity) or self.children.get(identity, {}).get(below)
                if label:
                    return label
            holder, name = os.path.split(current)
            if holder == current:
                break
            current, below = holder, name.lower()
        if reach != _ITSELF:
            is_inner, label = self.above.get(path.lower()) or self.above.get(_identity(path)) or (False, "")
            if is_inner or reach == _BELOW:
                return label
        return ""


class _Protected:
    """Finds protected state in paths, around a working directory and wherever else they lead. Never starts git."""

    def __init__(self, cb, cwd: str) -> None:
        self.cb, self.around, self.tables = cb, {}, {}
        self.base = self._places(os.path.realpath(cwd)) if os.path.isabs(cwd) else frozenset()
        kinds = {kind for kind, _ in self.base}
        self.is_guarded = "guarded" in kinds or "git" not in kinds  # outside of any, a name may be that of any other

    def _repository(self, directory: str) -> frozenset:
        """What a directory has to do with a repository: {("root", path), ("git", path), ...}, or nothing.

        The git directories of a repository that _is_protected_repo() are there as ("guarded", path) as well.
        """
        dot, root, git_dir = os.path.join(directory, ".git"), directory, ""
        if os.path.isdir(dot):
            git_dir = dot if os.path.lexists(os.path.join(dot, "HEAD")) else ""
        elif os.path.isfile(dot):
            text = self.cb._read_text(dot).strip()
            git_dir = os.path.join(directory, text[len("gitdir:") :].strip()) if text.startswith("gitdir:") else ""
        elif os.path.isfile(os.path.join(directory, "HEAD")) and (
            os.path.isdir(os.path.join(directory, "objects")) or os.path.isfile(os.path.join(directory, "commondir"))
        ):
            root, git_dir = "", directory
        if not git_dir:
            return frozenset()
        git_dir = os.path.realpath(git_dir)
        shared = self.cb._read_text(os.path.join(git_dir, "commondir")).strip()
        gits = {git_dir, self.cb._common_dir(git_dir), os.path.realpath(os.path.join(git_dir, shared))}
        is_guarded = any(_is_protected_repo(self.cb, path) for path in gits)
        kinds = ("git", "guarded") if is_guarded else ("git",)
        return frozenset([(kind, path) for kind in kinds for path in gits] + ([("root", os.path.realpath(root))] if root else []))

    def _places(self, start: str) -> frozenset:
        """The same for the nearest repository around a path, which need not exist."""
        walked, current = [], start
        while current not in self.around:
            found, holder = self._repository(current), os.path.dirname(current)
            if found or holder == current:
                self.around[current] = found
                break
            walked.append(current)
            current = holder
        for path in walked:
            self.around[path] = self.around[current]
        return self.around[current]

    def _table(self, path: str) -> _Table:
        places = self.base | self._places(path)
        if places not in self.tables:
            self.tables[places] = _Table(places)
        return self.tables[places]

    def find(self, path: str, reach: int = _ITSELF) -> str:
        """What a path, as it is written, touches: a label like collab/breakers, or ""."""
        if not os.path.isabs(path):
            return ""
        path = "/" + path.strip("/")
        holder, name = os.path.split(path)
        resolved = os.path.normpath(os.path.join(os.path.realpath(holder), name))  # a link itself, where it lies
        for spelled in dict.fromkeys((os.path.normpath(path), resolved, os.path.realpath(path))):
            label = self._table(spelled).match(spelled, reach)
            if label:
                return label
        return "hooks/pre-push" if _is_our_hook(path) else ""  # wherever core.hooksPath leads

    def _find_glob(self, path: str, reach: int) -> str:
        """The same for a pattern, part by part. It need not find anything yet, unless it is about what holds state."""
        parts = os.path.normpath("/" + path.strip("/")).split("/")[1:]
        first = next(i for i, part in enumerate(parts) if _GLOB_RE.search(part))
        start = "/" + "/".join(parts[:first])
        for base in dict.fromkeys((start, os.path.realpath(start))):
            have = [part for part in base.lower().split("/") if part] + [part.lower() for part in parts[first:]]
            table = self._table(base)
            for name, (label, exists) in table.names.items():
                want = name.split("/")[1:]
                if len(have) < len(want) and not (reach == _BELOW and exists and not label.startswith("git/")):
                    continue
                if all(map(_globbed, want, have)):
                    return label
            for name, (is_inner, label) in table.above.items() if reach != _ITSELF else ():
                want = name.split("/")[1:] if is_inner and isinstance(name, str) else []
                if want and len(want) == len(have) and all(map(_globbed, want, have)):
                    return label
        return ""

    def _named(self, word: str, reach: int, line: str) -> str:
        """_named_state(), but for the hooks of a repository in which no swarm works: those are nobody's business here."""
        label = _named_state(word, reach, line)
        return "" if label == "git/hooks" and not self.is_guarded else label

    def judge(self, directory: str, word: str, reach: int, line: str) -> str:
        """The same for a word of a command line that works in `directory`, which is "" when only the shell knows it."""
        for spelled in _braces(word):
            if not _is_literal(spelled):
                label = self._named(spelled, reach, line)
                if not label and self.is_guarded and _GLOBAL_CONFIG_RE.search(spelled.lower()):
                    label = "git/global-config"  # "$HOME/.gitconfig"
            else:
                full = os.path.join(directory, os.path.expanduser(spelled))
                if os.path.isabs(full):
                    label = self._find_glob(full, reach) if _GLOB_RE.search(os.path.normpath(full)) else ""
                    label = label or self.find(full, reach)
                else:
                    label = self._named(spelled, reach, line)
                    first = os.path.normpath(spelled).split("/")[0].lower()
                    if not label and first in _STATE_NAMES and "collab" in line.lower():
                        label = "collab/" + first
            if label:
                return label
        return ""

    def named_in(self, code: str, directory: str) -> str:
        """The protected state that the text of a program names, or that it runs in."""
        low = code.lower()
        for name in _PRIVATE_LISTS:
            if name in low:
                return name
        if re.search(r"hooks\W{1,8}pre-push", low):
            return "hooks/pre-push"
        # In a repository that is not guarded, only its own one may be written: whose another path leads to, nobody knows.
        configs = re.findall(r"([^\s'\"`(=,]*)\.git\W{1,8}config\b", low)
        if configs and (self.is_guarded or set(configs) - {"", "./"}):
            return "git/config"
        if self.is_guarded and re.search(r"\.git\W{1,8}hooks\b", low):
            return "git/hooks"
        if self.is_guarded and re.search(r"\.gitconfig\b|\.config\W{1,8}git\W{1,8}config\b", low):
            return "git/global-config"
        if "core.hookspath" in low:
            return "core.hooksPath"
        if "collab" in low or os.path.basename(directory).lower() == "collab":
            for name in _STATE_NAMES:
                if _CODE_STATE_RE[name].search(low):
                    return "collab/" + name
        return self.find(directory) if directory else ""


def _refuse_state(label: str) -> dict:
    return _decision(
        "deny",
        "PROTECTED_STATE target=%s\n"
        "Reason: this is protected state of the swarm. Its scripts alone write what is in collab/ of the git directory, "
        "and only the user decides on the private lists, on the configuration, the remote and the hooks of "
        "git, and on refs that say what the trunk is or that replace a commit.\n"
        "Next: use the subcommand of %s that is there for it (slice-init, record-critic, main-broken, install-hooks, "
        "status), and write files of your own to collab/runs. If the state itself is wrong, report it to the user.%s"
        % (label, _script("circuit-breaker.py"), _INSTEAD.get(label, "")),
    )


# What does the same as a setting that is refused, for those that are in daily use.
_INSTEAD = {
    "core.pager": "\nWithout a pager: git --no-pager ...",
    "GIT_PAGER": "\nWithout a pager: git --no-pager ...",
    "core.editor": "\nWithout an editor: GIT_EDITOR=true git ...",
    "GIT_EDITOR": "\nWithout an editor: GIT_EDITOR=true git ...",
    "sequence.editor": "\nWithout an editor: GIT_SEQUENCE_EDITOR=true git ...",
    "GIT_SEQUENCE_EDITOR": "\nWithout an editor: GIT_SEQUENCE_EDITOR=true git ...",
    "PAGER": "\nWithout a pager: git --no-pager ...",
    "EDITOR": "\nWithout an editor: GIT_EDITOR=true git ...",
    "VISUAL": "\nWithout an editor: GIT_EDITOR=true git ...",
}


def _judge_redirects(state: _Protected, line: str, cmd: _Command) -> dict:
    for word in _redirect_targets(cmd):
        label = state.judge(cmd.cwd if cmd.sure else "", word, _ITSELF, line)
        if label:
            return _refuse_state(label)
    return {}


_GUARDED_REFS = ("refs/remotes/origin/", "refs/replace")


def _guarded_ref(name: str) -> str:
    """The name of a ref that tells what the trunk is or that replaces a commit, or "" when it does neither.

    Of a pattern, as `refs/*` in a refspec, whether it reaches one of them.
    """
    low = name.lower()
    full = "refs/" + low if low.startswith("remotes/") else low
    start, star, _ = full.partition("*")
    is_guarded = full.startswith(_GUARDED_REFS) or (star and any(ref.startswith(start) for ref in _GUARDED_REFS))
    return name if is_guarded else ""


def _moved_ref(line: str, cmd: _Command) -> str:
    """The guarded ref that a git command is told to write, and not by the configuration of the remote alone; else ""."""
    rest = _git_options(cmd)[1]
    kind, args = rest[0] if rest else "", rest[1:]
    # When only the shell knows which ref it is, the line may still say what it is about.
    mentioned = re.search(r"refs/(?:remotes/origin|replace)\b\S*", line, re.IGNORECASE)
    unknown = mentioned.group() if mentioned else ""
    if kind == "replace":
        is_listing = {"-l", "--list", "-h", "--help"} & set(args) or all(arg.startswith("--format") for arg in args)
        return "" if is_listing else "refs/replace"
    if kind in ("update-ref", "symbolic-ref"):
        opts, words = _operands(args, "m")
        names = {name for name, _ in opts}
        if "--stdin" in names:
            return unknown
        if kind == "symbolic-ref" and len(words) < 2 and not names & {"-d", "--delete"}:
            return ""  # it only asks
        return "".join(_guarded_ref(word) if _is_literal(word) else unknown for word in words[:1])
    if kind == "remote":
        opts, words = _operands(args)
        names = {name for name, _ in opts}
        if words[:1] != ["set-head"]:
            return ""
        if len(words) == 2 and names & {"-a", "--auto"} and not names & {"-d", "--delete"}:
            return ""  # the remote says what its default branch is
        remote = "".join(words[1:2])
        return "refs/remotes/origin/HEAD" if remote == "origin" or not _is_literal(remote) else ""
    if kind in ("fetch", "pull"):
        with_value = ("--depth", "--deepen", "--shallow-since", "--refmap", "--upload-pack", "--negotiation-tip")
        opts, words = _operands(args, "jo", with_value)
        # `git fetch origin main` writes what the configuration says. With a target of its own, a refspec may give a branch
        # of origin any commit, like that of a pull request.
        specs = words[1:] + [value for name, value in opts if name == "--refmap"]
        return next(filter(None, (_guarded_ref(spec.partition(":")[2]) for spec in specs)), "")
    return ""


def _changed_config(args: list, is_protected: bool) -> str:
    """The setting that `git config` changes and that is not for a model to change, or ""."""
    kind, words, names = _config_call(args)
    if kind == "read":
        return ""
    # What is set for the user or the computer holds in every repository.
    is_held = is_protected or _is_given(names, "--global", "--system")
    if kind == "edit":
        return "git/config" if is_held else ""
    if kind == "section":
        return next((word for word in words[:2] if is_held and _DANGEROUS_SECTION_RE.fullmatch(word.lower())), "")
    key = words[0] if words else ""
    if key and not _is_literal(key):
        return "git/config" if is_protected else ""  # only the shell knows which one
    is_refused = _is_dangerous_git_config_key(key) and (is_held or _is_rerouting_key(key))
    return key if is_refused else ""


def _changed_remote(args: list) -> str:
    """remote.origin when `git remote` makes it another one, or none; else ""."""
    words = _operands(args)[1]
    if words[:1] not in (["set-url"], ["remove"], ["rm"], ["rename"]):
        return ""
    names = words[1:3] if words[0] == "rename" else words[1:2]
    return "remote.origin" if any(name == "origin" or not _is_literal(name) for name in names) else ""


def _changed_repository(cb, line: str, cmd: _Command) -> str:
    """The setting, the remote or the ref that a git command changes although others rest on it, or ""."""
    opts, rest = _git_options(cmd)
    kind, args = rest[0] if rest else "", rest[1:]
    ctx = _git_context(cb, cmd, opts)
    is_protected = ctx is not None and _is_protected_repo(cb, ctx["git_common_dir"])
    for key, _ in _git_configs(opts):
        if _is_dangerous_git_config_key(key) and (is_protected or _is_rerouting_key(key)):
            return key
    tampered, is_rerouted = _git_env_tamper(cmd)
    if tampered and (is_protected or is_rerouted):
        return tampered
    if kind == "config":
        return _changed_config(args, is_protected)
    ref = _moved_ref(line, cmd)
    if not is_protected:
        return ref if "refs/replace" in ref.lower() else ""
    return ref or (_changed_remote(args) if kind == "remote" else "")


def _patched_state(state: _Protected, line: str, cmd: _Command) -> str:
    """The protected state that a patch writes, as far as anybody can read it; else ""."""
    here, files, directory = cmd.cwd if cmd.sure else "", [], ""
    places = [here]
    if cmd.program in ("patch", "gpatch"):
        opts, words = _operands(cmd.argv[1:], *_PATCH_OPTIONS)
        files = words[1:2] + [value for name, value in opts if name in ("-i", "--input")]
        directory = next((value for name, value in opts if name in ("-d", "--directory")), "")
        given = next((value for name, value in opts if name in ("-p", "--strip")), "")
        strips = [int(given)] if given.isdigit() else [0, 1, 99]  # without -p it takes the last part of the name
    elif cmd.program == "git" and _git_options(cmd)[1][:1] in (["apply"], ["am"]):
        given_dirs, rest = _git_options(cmd)
        for name, value in given_dirs:
            if name == "-C":
                here = _join(here, value) if _is_literal(value) and (here or os.path.isabs(value)) else ""
        opts, files = _operands(rest[1:], "pC", _GIT_WRITERS["apply"][1])
        directory = next((value for name, value in opts if name == "--directory"), "")
        given = next((value for name, value in opts if name == "-p"), "")
        strips = [int(given)] if given.isdigit() else [1]
        # `rename to` names a file without the prefix, and all names count from the root of the worktree.
        strips.append(max(strips[0] - 1, 0))
        places = [here] + [path for kind, path in state.base if kind == "root"]
    else:
        return ""

    texts = list(cmd.stdin_bodies)
    for word in files + [word for op, word in cmd.redirects if op == "<"]:
        full = os.path.join(here, os.path.expanduser(word))
        if _is_literal(word) and os.path.isabs(full):
            texts.append(_small_file(full))
    if cmd.before in _PIPES and not any(texts):
        found = _GUARDED_WORDS_RE.search(_plain(line))
        return found.group() if found else ""
    for path in dict.fromkeys(path for text in texts for path in _patched_paths(text, strips)):
        for place in places:
            label = state.judge(place, os.path.join(directory, path), _ITSELF, line)
            if label:
                return label
    return ""


def _small_file(path: str) -> str:
    try:
        if os.path.isfile(path) and os.path.getsize(path) <= MAX_PATCH_BYTES:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                return f.read()
    except (OSError, ValueError):
        pass
    return ""


def _patched_paths(text: str, strips: list) -> list[str]:
    """The files that a patch names and that may be protected, without the first parts of their names."""
    found: dict = {}
    for m in _PATCH_PATH_RE.finditer(text):
        name = m.group(1).split("\t")[0].strip()
        for word in dict.fromkeys([name] + name.split()):
            word = word.strip('"')
            if not _PATCH_WORDS_RE.search(word.lower()):
                continue
            parts = [part for part in word.split("/") if part]
            found.update(("/".join(parts[min(strip, len(parts) - 1) :]), None) for strip in strips)
    return list(found)[:200]


def _judge_writes(state: _Protected, line: str, cmd: _Command) -> dict:
    """Whether a command writes protected state, by what it names or by the program text that it holds."""
    if cmd.program == "git":
        label = _changed_repository(state.cb, line, cmd)
        if label:
            return _refuse_state(state.cb.sanitize_message_token(label))
    for directory, word, reach in _program_targets(cmd):
        label = state.judge(directory, word, reach, line)
        if label:
            return _refuse_state(label)
    label = _patched_state(state, line, cmd)
    if label:
        return _refuse_state(label)
    code = _inline_code(cmd)
    if code and (_AWK_WRITE_RE if cmd.program in _AWKS else _WRITE_CALL_RE).search(code):
        label = state.named_in(code, cmd.cwd if cmd.sure else "")
        if label:
            return _refuse_state(label)
    for directory, word, reach in _unknown_targets(cmd, code):
        label = state.judge(directory, word, reach, line)
        if label:
            return _refuse_state(label)
    return {}


# The scripts of this plugin, which write its state by right. Any project may have others by the names of the second ones.
_GENERIC_SCRIPTS = ("claim.sh", "record-outcome.sh", "sync-outcomes.sh", "reconcile.sh", "retro.sh", "kpi.sh")
_OWN_SCRIPTS = (
    "circuit-breaker.py", "claude-run.sh", "ship.sh", "ship-gate.sh", "leak-scan.sh", "slice-check.py", "push-gate.py",
    "doctor.sh", "eval-replay.sh", "review-tree.sh",
) + _GENERIC_SCRIPTS
_SCRIPT_PLACE_RE = re.compile(r"/skills/[^/]+/scripts/[^/]+/*\Z")


def _is_own_script(cmd: _Command) -> bool:
    """Whether a command is a script of this plugin. A file by one of the generic names has to lie where a plugin has it."""
    if cmd.program not in _GENERIC_SCRIPTS:
        return cmd.program in _OWN_SCRIPTS
    word = cmd.argv[0]
    if not _is_literal(word):
        return _SCRIPT_PLACE_RE.search(word) is not None
    places = [os.path.join(cmd.cwd, os.path.expanduser(word))]
    if "/" not in word:
        import shutil

        places.append(shutil.which(word) or "")
    # What is nowhere cannot run either, so only a file that is there and lies elsewhere is another one.
    return all(_SCRIPT_PLACE_RE.search(os.path.realpath(place)) for place in places if place and os.path.lexists(place))



# Programs of which _program_targets() or _executed() tells what they write.
_GNU_MODELED = frozenset(_FILE_PROGRAMS) | frozenset(_COPIERS) | frozenset(
    "sed dd find sort tar cpio patch".split()
)
_MODELED = _GNU_MODELED | frozenset(_AWKS) | frozenset(_SHELLS) | frozenset(
    "bsdtar curl wget unzip source . eval parallel".split()
)
_PACKED_RE = re.compile(r"\.(?:gz|bz2|xz|zst|lz4)\Z", re.IGNORECASE)
MAX_PATH = 4096


def _unknown_targets(cmd: _Command, code: str) -> list[tuple[str, str, int]]:
    """Whatever may be a path among the arguments of a program of which nobody here knows what it does with them.

    `code` is the program text that it is given: one that writes nothing only reads the files behind it.
    """
    program, args, here = cmd.program, cmd.argv[1:], cmd.cwd if cmd.sure else ""
    is_gnu_modeled = program[:1] == "g" and program[1:] in _GNU_MODELED  # gsed, grm, not gunzip
    alone = cmd.but(cmd.argv)
    alone.redirects = ()  # `cat FILE > COPY` only reads that file, and _judge_redirects() looks at the other
    if program in _MODELED or is_gnu_modeled or _is_own_script(cmd) or _is_read_only(alone):
        return []
    if program == "git":
        opts, rest = _git_options(cmd)
        if _is_safe_git(cmd) or not rest or rest[0] in _GIT_WRITERS:
            return []
        for name, value in opts:
            if name == "-C":
                here = _join(here, value) if _is_literal(value) and (here or os.path.isabs(value)) else ""
        args = rest[1:]
    elif code:
        if not _WRITE_CALL_RE.search(code):
            return []
        codes = _inline_codes(cmd)
        args = [arg for arg in args if arg not in codes]
    elif _is_python(program) and args[:2] == ["-m", "json.tool"] and len(_operands(args[2:], "", ("--indent",))[1]) < 2:
        return []  # it prints what it reads
    # In an unknown directory a name alone, as in `npm run collab`, is no path to anything.
    return [(here, word, _INTO if here or ".git" in word.lower() else _ITSELF) for word in _possible_paths(args)]


def _possible_paths(args: list) -> list[str]:
    """`FILE`, and the one in `-oFILE`, `--output=FILE` and `of=FILE`, also as it is called when it is unpacked."""
    found = []
    for arg in args:
        name, eq, value = arg.partition("=")
        if not arg.startswith("-"):
            found.append(arg)
        elif arg[1:2] != "-":
            found.append(arg[2:])
        if eq and not re.search(r"\s", name):
            found.append(value)
    found += [_PACKED_RE.sub("", word) for word in found if _PACKED_RE.search(word)]
    return [word for word in dict.fromkeys(found) if 0 < len(word) <= MAX_PATH]


# --------------------------------------------------------------------------------------------------
# PreToolUse
# --------------------------------------------------------------------------------------------------


def _decision(kind: str, reason: str) -> dict:
    return {"decision": kind, "reason": reason}


_EDIT_TOOLS = ("edit_file", "write_file")


def pre_tool_use(payload: dict) -> dict:
    name, args = _tool_call(payload)
    result: dict = {}
    if name in _EDIT_TOOLS:
        result = _pre_edit(payload, args)
    elif name == "swarm":
        result = _pre_swarm(payload, args)
    elif name == "run_command":
        result = _pre_command(payload, args)
    if result.get("decision") == "deny":
        _record_denial(payload, name, args, result.get("reason") or "")
    return result


def _edit_target(args: dict) -> str:
    return _text(args, "Path", "path", "TargetFile", "target_file", "file_path")


def _command_line(args: dict) -> str:
    return _text(args, "CommandLine", "commandLine", "command")


# The rule that a denial goes on record under, by how its reason begins, when that names none itself.
_DENIAL_RULES = (("PROTECTED_STATE", "protected_state"), ("PUSH_GATE", "push_gate"), ("MAIN_BROKEN", "main_broken"))


def _denial_meta(reason: str) -> tuple[str, str | None, str]:
    """(rule, required action, scope) of a denial, by the first line of its reason. The scope is "" when it names none."""
    first = reason.partition("\n")[0]
    if first.startswith(("CIRCUIT_BREAKER_GUARD ", "CIRCUIT_BREAKER_OPEN ")):

        def field(name: str) -> str | None:
            m = re.search(r" %s=(\S+)" % name, first)
            return m.group(1) if m else None

        return field("rule") or "hook_guard", field("required_action"), field("scope") or ""
    return next((rule for head, rule in _DENIAL_RULES if first.startswith(head)), "hook_guard"), None, ""


def _record_denial(payload: dict, tool: str, args: dict, reason: str) -> None:
    """Put a denial on record where a swarm works: the name of the tool, and nothing of what it was to do.

    Whatever goes wrong here changes nothing about the answer.
    """
    try:
        if os.environ.get("AHOO_SWARM_NO_TELEMETRY") == "1":
            return
        cb, cwd, ctx = _breaker(), _cwd(payload, args), None
        target = _edit_target(args) if tool in _EDIT_TOOLS else ""
        if target:
            ctx = _context(cb, _join(cwd, target))
        if ctx is None:
            ctx = _session_context(cb, payload, cwd)
        line = _command_line(args) if tool == "run_command" else ""
        if ctx is None and line:
            ctx = next(iter(_worktrees(cb, payload, cwd, _attempt(_commands, line, cwd))), None)
        if ctx is None:
            return
        rule, required_action, scope_key = _denial_meta(reason)
        scope_key = scope_key or ("branch:" + ctx["branch"] if ctx.get("branch") else "repo")
        cb.record_hook_denial(ctx["git_common_dir"], scope_key, rule, required_action, tool)
    except Exception:
        pass


def _pre_edit(payload: dict, args: dict) -> dict:
    target = _edit_target(args)
    if not target:
        return {}
    directory = _cwd(payload, args)
    written = os.path.join(directory, os.path.expanduser(target))  # with its `..`, which may stand behind a link
    target = _join(directory, target)
    cb = _breaker()
    # In any repository, and before the git directory is exempted: this is what the other answers rest on.
    label = _Protected(cb, directory).find(written)
    if label:
        return _refuse_state(label)
    ctx = _context(cb, target)
    if ctx is None or not cb.has_swarm_state(ctx["git_common_dir"]):
        return {}
    gitdir, root = ctx["git_common_dir"], ctx["worktree_root"]
    artifacts = _text(payload, "artifactDirectoryPath") or None
    # Prompts, receipts and artifacts are how one gets out of an open breaker.
    for private in {gitdir, ctx["git_dir"]}:
        if cb.classify_path(target, root, private, artifacts)[1] in ("gitdir", "artifact_dir", "outside_worktree"):
            return {}

    _settle(cb, ctx)
    info = _inspect(cb, ctx)
    # The breaker of the repository is about the Claude CLI, and says nothing against an edit.
    breaker = _blocking_breaker(cb, gitdir, info, with_repo=False)
    if breaker is not None:
        return _decision("deny", cb.format_breaker_directive(breaker))
    active = info["slice"] or info.get("settled") or {}
    is_guarded = bool(info.get("guard"))
    # A T1 slice asks for no run, but its change may be none of T1 any more, also when a review has closed the slice
    # meanwhile. No command is asked that: it takes git.
    may_outgrow = bool(active) and not active.get("routed") and cb.tier_rank(active.get("tier") or "") < cb.ROUTED_MIN_TIER
    if not is_guarded and not may_outgrow:
        return {}
    if not cb.classify_path(target, root, gitdir, artifacts, active.get("test_paths"))[0]:
        return {}
    if is_guarded:
        return _refuse_production(cb, ctx, info)
    # Nothing is stored about it: whoever takes back what was too much may go on.
    guard = cb.floor_guard(gitdir, ctx, info, target)
    return _decision("deny", guard["message"]) if guard is not None else {}


def _refuse_production(cb, ctx: dict, info: dict) -> dict:
    """The answer of the guard to whoever is about to write production code."""
    if info["routing_required"]:
        # From now on, lowering the tier in the slice file does not help any more.
        cb.record_guard_touch(
            ctx["git_common_dir"], ctx["branch"], info["slice"], lock_timeout=LOCK_TIMEOUT, cwd=ctx["worktree_root"]
        )
    return _decision("deny", info["guard"]["message"])


def _pre_swarm(payload: dict, args: dict) -> dict:
    model = _text(args, "model", "Model").strip()
    if not model or model == SWARM_MODEL:
        return {}
    cb = _breaker()
    ctx = _session_context(cb, payload, _cwd(payload, args))
    if ctx is None or not cb.has_slices_or_claims(ctx["git_common_dir"]):
        return {}
    reason = "Swarm model %s differs from the locked default %s and requires user approval."
    return _decision("ask", reason % (cb.sanitize_message_token(model), SWARM_MODEL))


def _pre_command(payload: dict, args: dict) -> dict:
    line = _command_line(args)
    if not line:
        return {}
    cwd = _cwd(payload, args)
    commands = _attempt(_commands, line, cwd)
    cb = _breaker()
    # First, because a breaker that is settled by now must not refuse this command.
    guarded = _attempt(_guarded_worktrees, cb, payload, cwd, commands) or []
    if commands is None:
        worst = _attempt(_judge_unparsed, cb, line, cwd) or {}
    else:
        worst = _judge_line(cb, line, cwd, commands)
    if worst.get("decision") != "deny" and guarded and commands is not None:
        worst = _stricter(worst, _attempt(_judge_production, cb, payload, commands, guarded))
    if worst.get("decision") != "deny" and guarded and _may_write(commands):
        _attempt(_take_baselines, cb, payload, line, cwd, guarded)
    return worst


def _with_runs(parsed: list[_Command]) -> list[tuple[_Command, list[_Command]]]:
    """Each command with what it runs in the end. Raises ValueError when that cannot be told."""
    return [(outer, _executed(outer)) for outer in parsed]


def _commands(line: str, cwd: str) -> list[tuple[_Command, list[_Command]]]:
    return _with_runs(_parse(line, cwd))


def _stricter(worst: dict, found: dict | None) -> dict:
    if found and DECISION_RANK[found["decision"]] > DECISION_RANK.get(worst.get("decision"), 0):
        return found
    return worst


def _judge_line(cb, line: str, cwd: str, commands: list) -> dict:
    """The strictest answer to any of the commands, each judged by itself."""
    worst: dict = {}
    state = _attempt(_Protected, cb, cwd)
    for outer, inner in commands:
        if state is not None:
            worst = _stricter(worst, _attempt(_judge_redirects, state, line, outer))
        for cmd in inner:
            if state is not None and cmd.redirects is not outer.redirects:
                worst = _stricter(worst, _attempt(_judge_redirects, state, line, cmd))
            for run in _attempt(_aliased, cmd) or [cmd]:
                worst = _stricter(worst, _judge_run(cb, state, line, run))
        if worst.get("decision") == "deny":
            return worst
    if state is not None:  # last, because it takes all of the commands together
        worst = _stricter(worst, _attempt(_judge_indirect, state, line, cwd, commands))
    return worst


def _judge_run(cb, state: _Protected | None, line: str, run: _Command, depth: int = 0) -> dict:
    """The strictest answer to one command, and to those that `find` or an unknown program runs for it."""
    worst = _attempt(_judge_environment, run, line) or {}
    if run.program == "circuit-breaker.py":
        worst = _stricter(worst, _attempt(_judge_circuit_breaker, run, line))
    elif run.program in _JUDGES:
        worst = _stricter(worst, _attempt(_JUDGES[run.program], run))
    worst = _stricter(worst, _attempt(_judge_open_git, cb, line, run))
    worst = _stricter(worst, _attempt(_judge_program, cb, run))
    worst = _stricter(worst, _attempt(_judge_fed, cb, line, run))
    worst = _stricter(worst, _attempt(_judge_wrapped_push, cb, state, line, run, depth))
    if state is not None:
        worst = _stricter(worst, _attempt(_judge_writes, state, line, run))
    if run.program in ("find", "gfind") and depth < _MAX_DEPTH:
        for started in (_attempt(_find_actions, run) or ([], []))[1]:
            for found in _attempt(_aliased, started) or [started]:
                worst = _stricter(worst, _judge_run(cb, state, line, found, depth + 1))
    return worst


# --------------------------------------------------------------------------------------------------
# Files that a command writes and that are named elsewhere on the line: `for f in FILE; do rm "$f"; done`,
# `rm $(echo FILE)`, `echo FILE | xargs rm`. Only the words count that can get there: to read protected state on the same
# line, and to write something else, stays allowed.
# --------------------------------------------------------------------------------------------------

# A substitution, a variable, or an argument of a function or a script. `$_` stands for any longer `${...}`.
_EXPANSION_RE = re.compile(r"\$(?:%s(\d+)%s|\{?([A-Za-z_]\w*)\}?|([0-9@*]))" % (_SUBST, _SUBST))
MAX_FILLED = 1024  # ways to read one command that are looked at
# They print what is in the files that they are given, and not what these are called.
_CONTENT_PRINTERS = ("cat", "tac", "head", "tail", "sort", "uniq", "cut", "nl", "fold", "rev", "strings", "zcat", "gzcat")
_FILTERS = ("jq", "yq", "sed", "gsed") + _AWKS  # so do these, but for the text of their program


def _words_of(texts: list) -> list[str]:
    """Each text as a whole and word by word, as `xargs` and `read` take it apart, without options."""
    words = [word for text in texts for word in [text] + re.split(r"[\s'\"]+|\\[0nrt]", text)]
    return [word for word in dict.fromkeys(words) if 0 < len(word) <= MAX_PATH and not word.startswith("-")]


def _printed(cmd: _Command) -> list[str]:
    """The words that a command may print because it was given them, and not because they are in some file."""
    program, args = cmd.program, cmd.argv[1:]
    if program in _CONTENT_PRINTERS:
        args = []
    elif program in _FILTERS:
        is_given = any(arg.startswith(("--arg", "--assign", "-v")) for arg in args)
        is_given = is_given or (program in ("jq", "yq") and any(re.match(r"-[A-Za-z]*n|--null", arg) for arg in args))
        if not is_given:
            args = [arg for arg in args if not arg.startswith("-")][:1]
    return _words_of(args + list(cmd.stdin_bodies))


class _Sources:
    """Where the words come from that only the shell puts into a command, as far as the line itself has them."""

    def __init__(self, commands: list) -> None:
        self.outers = [outer for outer, _ in commands]
        self.flat = [(n, run) for n, (outer, inner) in enumerate(commands) for run in inner or [outer]]
        self.first: dict = {}  # of each outer command the first of those that it runs, by its place in `flat`
        for i, (n, _) in enumerate(self.flat):
            self.first.setdefault(n, i)
        every = self.outers + [run for _, run in self.flat]
        self.functions = {cmd.argv[0] for cmd in every if len(cmd.argv) == 1 and cmd.after == "("}  # `name() { ... }`
        self.known: dict = {}

    def feeding(self, at: int) -> list[_Command]:
        """The commands that print what this one reads, by one pipe behind the other."""
        found, i, is_nested = [], at, self.flat[at][1].nested
        while True:
            n, cmd = self.flat[i]
            if cmd.before not in _PIPES:
                i = self.first[n]  # what feeds a script feeds the commands in it
                if self.outers[n].before not in _PIPES:
                    return found
            i -= 1
            while i > 0 and self.flat[i][1].nested and not is_nested:
                i -= 1  # that of a substitution, which stands in front of its command
            if i < 0:
                return found
            found.append(self.flat[i][1])
            if found[-1].argv and found[-1].argv[0] in _GROUP_ENDS:
                return found + [run for _, run in self.flat[:i]]  # `{ ...; } |`: where the group begins is not known here

    def _named(self, name: str) -> list[tuple]:
        """[(text, whether it is all that the variable holds, the substitutions that it refers to)]; `_` is any of them."""
        found, is_any = [], name == "_"
        for i, (_, cmd) in enumerate(self.flat):
            for known in (cmd.variables, cmd.env):
                given = [value for key, value in known.items() if (is_any or key == name) and value != _UNKNOWN]
                found += [(value, True, cmd.inside) for value in given]
            program, args = cmd.program, cmd.argv[1:]
            if program in ("for", "select") and args and (is_any or args[0] == name):
                found += [(word, True, cmd.inside) for word in (args[2:] if args[1:2] == ["in"] else ["$@"])]
            elif program in ("read", "mapfile", "readarray") and (is_any or name in args or name in ("REPLY", "MAPFILE")):
                found += [(word, False, source.inside) for source in self.feeding(i) for word in _printed(source)]
                found += [(word, False, cmd.inside) for word in _words_of(list(cmd.stdin_bodies))]
                ends = [cmd] + [outer for outer in self.outers if outer.argv and outer.argv[0] in _GROUP_ENDS]
                # `done < <(...)`; what is in a file that is only named, nobody knows here.
                opened = [(word, end) for end in ends for op, word in end.redirects if op == "<" and _SUBST_RE.search(word)]
                found += [(word, False, end.inside) for word, end in opened]
            elif is_any and i and cmd.before == "(" and not self.flat[i - 1][1].argv:  # `a=(FILE ...)`
                found += [(word, True, cmd.inside) for word in cmd.argv]
        return found

    def _positional(self, at: int) -> list[tuple]:
        """The same for `$1` and `$@`: of `set`, of a function, or of the script that the command is a part of."""
        n, own = self.flat[at]
        found = []
        for _, cmd in self.flat:
            args = cmd.argv[1:]
            if cmd.program == "set":
                words = args[args.index("--") + 1 :] if "--" in args else [arg for arg in args if arg[:1] not in ("-", "+")]
                found += [(word, True, cmd.inside) for word in words]
            elif cmd.argv and cmd.argv[0] in self.functions:
                found += [(word, True, cmd.inside) for word in args]
        script = _unwrap(self.outers[n])
        if _shell_line(script) is not None or script.program in _SHELLS:
            line = _shell_line(script)
            words = _shell_options(script.argv[1:])[1]
            found += [(word, True, script.inside) for word in words if word != line and word[:1] != "-"]
            if script.fed:
                sources = self.feeding(self.first[n])
                found += [(word, False, source.inside) for source in sources for word in _printed(source)]
                found += [(word, False, script.inside) for word in _words_of(list(script.stdin_bodies))]
        return found

    def values(self, token: str, at: int, inside: dict) -> list[tuple[str, bool]]:
        """[(what an expansion in a command may be, whether it is just that)]. Raises ValueError when there is too much."""
        key = (token, at, id(inside))
        if key not in self.known:
            self.known[key] = []  # a variable that is made of itself ends there
            ref, name, _ = _EXPANSION_RE.fullmatch(token).groups()
            if ref:
                raw = [(word, False, cmd.inside) for cmd in inside.get(ref, ()) for word in _printed(cmd)]
            else:
                raw = self._named(name) if name else self._positional(at)
            found: dict = {}
            for text, is_exact, where in raw:
                for (one,), is_sure in self.filled([text], at, where):
                    found[one] = found.get(one, False) or (is_exact and is_sure)
                if len(found) > MAX_FILLED:
                    raise _Malformed("too many words")
            self.known[key] = list(found.items())
        return self.known[key]

    def filled(self, texts: list, at: int, inside: dict) -> list[tuple[list, bool]]:
        """[(these texts with something in place of each expansion, whether they are just that)], in every combination."""
        import itertools
        import math

        tokens = list(dict.fromkeys(m.group() for text in texts for m in _EXPANSION_RE.finditer(text)))
        options = [self.values(token, at, inside) + [(token, True)] for token in tokens]
        if math.prod(map(len, options)) > MAX_FILLED:
            raise _Malformed("too many combinations")
        ways = []
        for chosen in itertools.product(*options):
            put = {token: text for token, (text, _) in zip(tokens, chosen)}
            words = [_EXPANSION_RE.sub(lambda m: put[m.group()], text) for text in texts]
            ways.append((words, all(is_exact for _, is_exact in chosen)))
        return ways

    def ways(self, at: int, redirects: list, is_fed: bool) -> list[tuple[list, list, bool]]:
        """[(the words of a command, those of its redirections, whether they are just that)]."""
        cmd = self.flat[at][1]
        ways = [(cmd.argv, redirects, True)]
        if is_fed:
            raw = [(word, source.inside) for source in self.feeding(at) for word in _printed(source)]
            raw += [(word, cmd.inside) for word in _words_of(list(cmd.stdin_bodies))]
            words = list(dict.fromkeys(one for word, where in raw for (one,), _ in self.filled([word], at, where)))
            each = words + ["_"]  # some name in the directory that it works in
            if isinstance(cmd.fed, str):
                ways = [
                    ([arg.replace(cmd.fed, word) for arg in cmd.argv], [r.replace(cmd.fed, word) for r in redirects], False)
                    for word in each
                ]
            else:
                ways = [(cmd.argv + [word for word in words if not re.search(r"\s", word)], redirects, False)]
                ways += [(cmd.argv + [word], redirects, False) for word in each]
        found = []
        for argv, written, is_exact in ways:
            for texts, is_sure in self.filled(argv + written, at, cmd.inside):
                found.append((texts[: len(argv)], texts[len(argv) :], is_exact and is_sure))
            if len(found) > MAX_FILLED:
                raise _Malformed("too many words")
        return found


def _indirect_state(state: _Protected, line: str, commands: list) -> str:
    """The protected state that some command writes by a word from elsewhere on the line, or ""."""
    sources, seen = _Sources(commands), set()
    for at, (n, cmd) in enumerate(sources.flat):
        outer, here = sources.outers[n], cmd.cwd if cmd.sure else ""
        redirects = _redirect_targets(cmd)
        if sources.first[n] == at and outer.redirects is not cmd.redirects:
            redirects = redirects + _redirect_targets(outer)  # `bash -c '...' >"$OUT"`
        named = [word for _, word, _ in _program_targets(cmd) + _unknown_targets(cmd, _inline_code(cmd))]
        is_fed = bool(cmd.fed) and not _is_read_only(cmd)
        if not is_fed and all(_is_known(cmd, word) for word in named + redirects):
            continue
        for argv, written, is_exact in sources.ways(at, redirects, is_fed):
            run = cmd.but(argv)
            code = _inline_code(run)
            targets = _program_targets(run) + _unknown_targets(run, code) + [(here, word, _ITSELF) for word in written]
            for directory, word, reach in targets:
                # What a command prints may as well be the place where it has looked, and `find . | xargs rm` does not
                # remove all that is in there.
                target = (directory, word, reach if is_exact else min(reach, _INTO))
                if target in seen:
                    continue
                seen.add(target)
                label = state.judge(*target, line)
                if label:
                    return label
            if is_fed and code and _WRITE_CALL_RE.search(code):
                label = state.named_in(code, here)
                if label:
                    return label
    return ""


def _judge_indirect(state: _Protected, line: str, cwd: str, commands: list) -> dict:
    try:
        label = _indirect_state(state, line, commands)
    except (ValueError, RecursionError):  # too much to look at: then the words alone decide, as for what cannot be parsed
        return _judge_unparsed(state.cb, line, cwd)
    return _refuse_state(label) if label else {}


# --------------------------------------------------------------------------------------------------
# What nobody can take apart: a line that cannot be parsed, and a program that comes out of another command. There the
# words alone decide, because what is hidden may be anything.
# --------------------------------------------------------------------------------------------------


def _plain(line: str) -> str:
    """A command line in small letters, as it is written and without what the shell would remove: pu''sh is push."""
    low = line.lower()
    return low + "\n" + re.sub(r"\\\n|[\\'\"]", "", low)


def _in_swarm(cb, line: str, directory: str) -> bool:
    """Whether a swarm works in the repository around a directory, or around some path that the line names."""
    words = [word for word in re.split(r"[\s'\"\\;|&()<>`=,]+", line)[:200] if word]
    places = [directory] + [_join(directory, word[2:] if word.startswith("-C") else word) for word in words]
    for place in list(dict.fromkeys(places))[:100]:
        ctx = _context(cb, place) if place == directory or os.path.lexists(place) else None
        if ctx is not None and cb.has_swarm_state(ctx["git_common_dir"]):
            return True
    return False


def _mentions_guarded(text: str) -> bool:
    """Whether a text of _plain() names what is guarded in any repository."""
    if _GUARDED_WORDS_RE.search(text):
        return True
    return "circuit-breaker" in text and bool(_GUARDED_CALLS_RE.search(text) or _CB_PRIVATE_RE.search(text))


def _judge_unparsed(cb, line: str, cwd: str) -> dict:
    """What the shell may understand and this hook does not. Refused only when it mentions what is guarded."""
    text = _plain(line)
    if "circuit-breaker" in text and re.search(r"\boverride\b", text) and not _CB_PRIVATE_RE.search(text):
        return _decision(
            "force_ask",
            "This command line could not be parsed, and it mentions circuit-breaker.py override, which only the user can "
            "decide on. Write it as a simpler command, or let the user give an explicit confirmation.",
        )
    if not _mentions_guarded(text):
        is_push = re.search(r"\bgit\b", text) and re.search(r"\b(?:push|send-pack)\b", text)
        if not is_push or not _in_swarm(cb, line, cwd):
            return {}
    return _decision(
        "deny",
        "Command line could not be parsed safely and mentions a protected operation or path; rewrite as a simpler command.",
    )


def _is_fed(cmd: _Command) -> bool:
    """Whether a shell or an interpreter gets its program, or a part of it, out of another command or of an open file."""
    if cmd.program == "eval":
        return _is_open_text(cmd, _eval_text(cmd))
    codes = _inline_codes(cmd)
    if cmd.program in _AWKS:  # the values of its variables come first, and are no program
        opts = _options(cmd.argv[1:], *_AWK_OPTIONS)[0]
        codes = codes[sum(name in ("-v", "--assign") for name, _ in opts) :]
    if any(_SUBST_RE.search(code) for code in codes + [_shell_line(cmd) or ""]):
        return True
    if cmd.stdin_bodies or not _reads_program(cmd):
        return False
    is_named = any(_SUBST_WORD_RE.match(arg) or _FD_PATH_RE.match(arg) for arg in cmd.argv[1:])
    return cmd.before in _PIPES or is_named or any(op in ("<", "<&") for op, _ in cmd.redirects)


def _judge_fed(cb, line: str, cmd: _Command) -> dict:
    """A program that nobody can read here: refused only when the line mentions what is guarded."""
    if not _is_fed(cmd):
        return {}
    text = _plain(line)
    if not _mentions_guarded(text) and not (_SWARM_WORDS_RE.search(text) and _in_swarm(cb, line, cmd.cwd)):
        return {}
    return _decision(
        "deny",
        "%s gets its program from another command here, so nobody can tell what it runs, and the line mentions a protected "
        "operation or path.\nNext: write the commands out directly as plain shell commands." % cmd.program,
    )


def _refuse_hidden_push(cb, detail: str) -> dict:
    refusals = [{"ref": "-", "reason": "unresolved_ref", "detail": detail}]
    return _decision("deny", _push_gate().format_refusals(cb, refusals))


_PUSH_KINDS = ("push", "send-pack", "http-push")
_PUSH_TEXT_RE = re.compile(r"push(?!d\b)|send-pack|http-push")


def _judge_open_git(cb, line: str, cmd: _Command) -> dict:
    """A git command of which the line does not say what it does, as `git "$@"` and `echo push | xargs git`, or whose
    push gets more arguments from elsewhere. Refused where a swarm works, when the line mentions a push."""
    rest = _git_options(cmd)[1] if cmd.program == "git" else []
    if cmd.program != "git" or not (rest or cmd.fed):
        return {}
    if rest and _is_known(cmd, rest[0]):
        is_open = rest[0] in _PUSH_KINDS and (cmd.fed is True or not all(_is_known(cmd, arg) for arg in rest if cmd.fed))
    else:
        is_open = bool(rest) or cmd.fed is True
    if not is_open or not _PUSH_TEXT_RE.search(_plain(line)) or not _in_swarm(cb, line, cmd.cwd):
        return {}
    return _refuse_hidden_push(cb, "only the shell knows what this git command does, and the line mentions a push")


# The command lines of the forges. What stands behind their options is text, as in `gh pr create --title "git push ..."`.
_FORGE_PROGRAMS = ("gh", "glab", "gt", "tea")


# What is judged as well behind a program that nobody here knows, next to an interpreter, a shell that is given commands,
# and what _unwrap() takes off.
_LAUNCHED = (
    "circuit-breaker.py", "push-gate.py", "git", "ship.sh", "ship-gate.sh", "leak-scan.sh", "claude-run.sh", "claude-exec.py",
    "claude",
)
_LAUNCHABLE_WRAPPERS = frozenset(_WRAPPERS) | frozenset(("timeout", "gtimeout", "arch", "coproc"))
# Modules of Python that start none of the programs that their arguments name.
_PLAIN_MODULES = ("py_compile", "json.tool", "pytest", "unittest")
MAX_LAUNCHED = 16  # how many commands among the arguments of one program are looked at


def _may_launch(cmd: _Command) -> bool:
    """Whether a program may start what its arguments name, and nothing else here looks at that. Python does so only by a
    module: `python3 -m pipenv run git push`."""
    program = cmd.program
    if _is_python(program):
        # The first of these two ends the options of Python itself: a `-c` behind `-m MODULE` is one of the module.
        opts = _options(cmd.argv[1:], *_PYTHON_OPTIONS)[0]
        name, module = next((opt for opt in opts if opt[0] in ("-c", "-m")), ("", ""))
        return name == "-m" and module not in _PLAIN_MODULES
    return program not in _MODELED and not (program[:1] == "g" and program[1:] in _GNU_MODELED)


def _is_launchable(cmd: _Command, i: int) -> bool:
    """Whether a command that is worth a look may begin at this word of another one."""
    base = os.path.basename(cmd.argv[i]).lower()
    if base in _SHELLS:
        has_line = any(name == "-c" for name, _ in _shell_options(cmd.argv[i + 1 :])[0])
        return has_line or bool(cmd.stdin_bodies) or cmd.before in _PIPES or _reads_program(cmd.but(cmd.argv[i:]))
    if base in _AWKS or base == "parallel":
        return True
    return base in _LAUNCHED or base in _LAUNCHABLE_WRAPPERS or base in _SCRIPT_RUNNERS or _is_python(base)


def _judge_launched(cb, state: _Protected | None, line: str, cmd: _Command, depth: int) -> dict:
    """The strictest answer to what a program may start of which nobody here knows that it does: `uv run git push`."""
    if not _may_launch(cmd):
        return {}
    worst, runs = {}, []
    starts = [i for i in range(1, len(cmd.argv)) if _is_launchable(cmd, i)]
    if len(starts) > MAX_LAUNCHED:  # too much to look at: then the words alone decide, as for what cannot be parsed
        return _judge_unparsed(cb, line, cmd.cwd)
    for i in starts:
        try:
            runs += _executed(cmd.but(cmd.argv[i:]))
        except (ValueError, RecursionError):
            worst = _stricter(worst, _judge_unparsed(cb, line, cmd.cwd))
    for arg in cmd.argv[1:] if cmd.program == "tmux" else ():
        if arg.startswith("-") or not re.search(r"\s", arg):
            continue
        try:
            runs += _executed(cmd.but(["sh", "-c", arg]))  # it gives such a text to a shell
        except (ValueError, RecursionError):
            pass  # or it is the title of a session, which may be any text
    for found in [one for run in runs for one in _attempt(_aliased, run) or [run]]:
        worst = _stricter(worst, _judge_run(cb, state, line, found, depth + 1))
    return worst


def _judge_wrapped_push(cb, state: _Protected | None, line: str, cmd: _Command, depth: int = 0) -> dict:
    """What a program starts of which nobody here knows that it does, and above all a push: `unbuffer git push`,
    `uv run circuit-breaker.py override`, `tmux new "git push"`."""
    if cmd.program == "git" or cmd.program in _READERS or _is_read_only(cmd):
        return {}
    if _is_own_script(cmd) or cmd.program in _FORGE_PROGRAMS:
        return {}  # their words are text, quoted or not: `record-outcome.sh -N first git push rejected`
    worst = _judge_launched(cb, state, line, cmd, depth) if depth < _MAX_DEPTH else {}
    args = cmd.argv[1:]
    gits = [i for i, arg in enumerate(args) if os.path.basename(arg).lower() == "git"]
    behind = [_options(args[i + 1 :], *_GIT_OPTIONS)[1] for i in gits]
    is_push = any(rest[:1] and rest[0] in _PUSH_KINDS for rest in behind)
    if not is_push:
        # Elsewhere the words may be text: what is a program itself, others here judge, and a test only has it in its name.
        is_text = cmd.program in ("sed", "gsed") or _runs_tests(cmd.argv)
        if is_text or _inline_codes(cmd) or _shell_line(cmd) is not None:
            return worst
        is_push = any(_CODE_PUSH_RE.search(arg) for arg in args)
    if not is_push or not _in_swarm(cb, line, cmd.cwd):
        return worst
    detail = "%s starts this push, so nobody can tell which commit it is about" % cmd.program
    return _stricter(_refuse_hidden_push(cb, detail), worst)


# The scripts that decide over the guards or start claude, and what stands between the parts of a text that a program puts
# together.
_GUARD_SCRIPT_RE = re.compile(r"(?:circuit-breaker|push-gate|claude-exec)\.py", re.IGNORECASE)
# Without `.py` the name counts only as that of a module: other files, as k8s/circuit-breaker.yaml, are called so as well.
_GUARD_MODULE_RE = re.compile(r"(?:circuit-breaker|push-gate|claude-exec)", re.IGNORECASE)
# Modules of Python that run or load another one that their arguments name.
_RUNNER_MODULES = frozenset((
    "runpy", "cProfile", "profile", "trace", "pdb", "bdb", "timeit", "pydoc", "doctest", "coverage",
))
# `importlib` counts within a word as well: Python has the same machinery as _frozen_importlib.
_MODULE_LOADER_RE = re.compile(
    r"\b(?:runpy|pkgutil|pydoc|meta_path|__import__|import_module|find_spec|find_module|load_module|exec_module|get_loader|find_loader|safeimport)\b|run_module|importlib",
    re.IGNORECASE,
)
_TEXT_SEAM_RE = re.compile(r"""['"]\s*\+?\s*['"]""")


def _names_guard_script(cmd: _Command) -> bool:
    """Whether Python is given a program or a module, and with it one of these scripts, which it may run in itself: as in
    `python3 -m runpy circuit-breaker.py override`. There no command shows what the script is asked for. The
    _PLAIN_MODULES run none of them, and a name without `.py` counts as any argument only behind the _RUNNER_MODULES."""
    if not _is_python(cmd.program):
        return False
    args = cmd.argv[1:]
    opts = _options(args, *_PYTHON_OPTIONS)[0]
    first = next((opt for opt in opts if opt[0] in ("-c", "-m")), ("", ""))
    if not first[0] and not cmd.stdin_bodies and not _reads_program(cmd):
        return False
    if first[0] == "-m" and first[1] in _PLAIN_MODULES:
        return False
    # Also behind another module, as in `python3 -m cProfile -o FILE -m circuit-breaker`, and in a package.
    modules = [value for name, value in opts + list(zip(args, args[1:])) if name == "-m"]
    # And as any argument of a module that runs others: `-m runpy circuit-breaker`, `-m trace --module=push-gate`.
    if first[0] == "-m" and first[1].partition(".")[0] in _RUNNER_MODULES:
        modules += args + [arg[2:] for arg in args if arg.startswith("-m") and len(arg) > 2]
        modules += [arg.partition("=")[2] for arg in args if arg.startswith("--") and "=" in arg]
    if any(_GUARD_MODULE_RE.fullmatch(module.rpartition(".")[2]) for module in modules):
        return True
    texts = [_inline_code(cmd)] + args
    texts += [_TEXT_SEAM_RE.sub("", text) for text in texts]
    if any(_MODULE_LOADER_RE.search(text) for text in texts) and any(_GUARD_MODULE_RE.search(text) for text in texts):
        return True
    return any(_GUARD_SCRIPT_RE.search(text) for text in texts)


def _judge_program(cb, cmd: _Command) -> dict:
    """What the program text of an interpreter starts, as far as its words tell."""
    if _names_guard_script(cmd):
        return _decision(
            "deny",
            "A program text or a module of Python names circuit-breaker.py, push-gate.py or claude-exec.py here, and nobody can "
            "tell what it asks of them: some of that is for the scripts or the user alone.\n"
            "Next: call %s with its subcommand as a command of its own, start claude with claude-run.sh, and read these files "
            "with cat or grep." % _script("circuit-breaker.py"),
        )
    code = _inline_code(cmd)
    if not code or not (_AWK_WRITE_RE if cmd.program in _AWKS else _SPAWN_RE).search(code):
        return {}
    name = next((name for name in _USER_VARIABLES if name in code), "")
    if name:
        return _refuse_variable(name)
    words = " ".join(re.findall(r"[\w./:@=+-]+", code))
    call = re.search(r"\S*circuit-breaker\.py\b.*", words, re.IGNORECASE)
    worst = _judge_circuit_breaker(cmd.but(call.group().split())) if call else {}
    if _CODE_PUSH_RE.search(words) and _in_swarm(cb, code, cmd.cwd):
        detail = "a program text starts this push, so nobody can tell which commit it is about"
        worst = _stricter(worst, _refuse_hidden_push(cb, detail))
    return worst


def _mentioned(line: str, names: tuple, whole: bool = False) -> str:
    """The first of these variables that a line mentions, if only by its beginning, as in `${!AHOO_SWARM_@}`; else "".

    With `whole` it has to be a word of its own, because HOME is a part of many others.
    """
    text = re.sub(r"\\\n|[\\'\"]", "", line)
    starts = tuple(re.findall(r"\$\{!(\w+)[@*]\}", text))
    for name in names:
        is_named = re.search(r"(?<!\w)%s(?!\w)" % name, text) if whole else name.lower() in text.lower()
        if is_named or name.startswith(starts):
            return name
    return ""


def _judge_environment(cmd: _Command, line: str) -> dict:
    """The variables that loosen or skip a guard are for the user to set, outside of what a model runs. To take away what the
    user has set there is no different: without AHOO_SWARM_REQUIRED_CHECKS, ship.sh asks for no check by its name.

    A name that only the shell knows, as in `unset $(echo NAME)`, may be any that the line mentions.
    """
    names, dropped = set(cmd.env) | set(_filled_names(cmd.argv)), cmd.dropped
    if cmd.argv[:1] and cmd.argv[0] in _DECLARERS:
        names.update(map(_declared_name, cmd.argv[1:]))
    elif cmd.argv[:1] == ["unset"]:
        dropped = dropped | _unset_names(cmd.argv)
    name = next((name for name in _USER_VARIABLES if name in names or name in dropped), "")
    if not name and any(map(_is_open_name, names | dropped)):
        name = _mentioned(line, _USER_VARIABLES)
    if not name and cmd.program in _HOME_READERS:
        # HOME is exported already, so that `HOME=/x; ship.sh` changes it for the script as well. So may the others be.
        changed = names | dropped | set(cmd.variables)
        name = next((name for name in _HOME_VARIABLES if name in changed), "")
        given = (one for one in sorted(names) if one.startswith("GIT_"))  # to take one of these away leads nothing astray
        name = name or next((one for one in given if cmd.env.get(one, "") != _HARMLESS_GIT_VARIABLES.get(one)), "")
        if not name and any(map(_is_open_name, changed)):
            name = _mentioned(line, _HOME_VARIABLES, whole=True) or next(iter(re.findall(r"\bGIT_\w+", line)), "")
        if not name and cmd.env_cleared:
            name = "AHOO_SWARM_REQUIRED_CHECKS" if cmd.program == "ship.sh" else "HOME"
    return _refuse_variable(name) if name else {}


def _refuse_variable(name: str) -> dict:
    hint = "ship.sh pushes what was reviewed."
    if name == "AHOO_SWARM_PASS_ENV":
        hint = "claude-run.sh passes on only the variables that claude needs, unless the user names more in AHOO_SWARM_PASS_ENV."
    return _decision(
        "deny",
        "%s is a decision of the user, who sets it outside of this session. Run the command without touching it: neither set "
        "nor unset it, nor clear the environment, as `env -i` does.\nNext: %s" % (name, hint),
    )


# --------------------------------------------------------------------------------------------------
# Production code that a command writes past the guard: what its arguments tell is refused before it runs, and what
# they do not is found by comparing the worktree before and after.
# --------------------------------------------------------------------------------------------------


def _worktrees(cb, payload: dict, cwd: str, commands: list | None) -> list[dict]:
    """The checkouts with swarm state that a command line is about: that of the session, then those that it names."""
    found: dict = {}
    seen: set = set()

    def add(ctx: dict | None) -> None:
        if ctx is not None and len(found) < MAX_WORKTREES and cb.has_swarm_state(ctx["git_common_dir"]):
            found.setdefault(ctx["worktree_root"], ctx)

    add(_session_context(cb, payload, cwd))
    for outer, inner in commands or ():
        for cmd in inner or [outer]:
            for directory in _directories(cmd):
                if directory not in seen and len(seen) < 64 and len(found) < MAX_WORKTREES:
                    seen.add(directory)
                    add(_context(cb, directory))
    return list(found.values())


def _directories(cmd: _Command) -> list[str]:
    """Where a command works, and where the files are that it writes, as far as it names them."""
    here = cmd.cwd if cmd.sure else ""
    found = [here]
    if cmd.program == "git":
        for name, value in _git_options(cmd)[0]:
            if name == "-C" and _is_literal(value):
                here = _join(here, value)
                found.append(here)
    elif cmd.program == "claude-run.sh":
        value = dict(_options(cmd.argv[2:], "poCrmebstTSBMla")[0]).get("-C", "")
        found += [_join(here, value)] if _is_literal(value) else []
    targets = [(directory, word) for directory, word, _ in _program_targets(cmd)]
    targets += [(cmd.cwd if cmd.sure else "", word) for word in _redirect_targets(cmd)]
    for directory, word in targets:
        if _is_literal(word):
            found.append(os.path.dirname(os.path.join(directory, os.path.expanduser(word))))
    return [directory for directory in dict.fromkeys(found) if os.path.isabs(directory)]


def _guarded_worktrees(cb, payload: dict, cwd: str, commands: list | None) -> list[tuple[dict, dict]]:
    """[(checkout, what applies there)] for those in which production code may not be written now."""
    guarded = []
    for ctx in _worktrees(cb, payload, cwd, commands):
        _settle(cb, ctx)
        info = _attempt(_inspect, cb, ctx)
        if info and info.get("guard"):
            guarded.append((ctx, info))
    return guarded


def _judge_production(cb, payload: dict, commands: list, guarded: list) -> dict:
    """Refuse what names production code of a guarded worktree as a file that it writes, or hides behind a run."""
    artifacts = _text(payload, "artifactDirectoryPath") or None
    asks = [20]  # how often git may be asked whether a file is ignored: this has to be quick
    for outer, inner in commands:
        targets = []
        for cmd in [outer] + [c for c in inner if c.redirects is not outer.redirects and not c.gated]:
            targets += [(cmd.cwd if cmd.sure else "", word, _ITSELF) for word in _redirect_targets(cmd)]
        for cmd in inner:
            for run in _attempt(_aliased, cmd) or [cmd]:
                refused = _judge_plumbing(cb, run, guarded)
                if refused:
                    return refused
            # A directory is no code, a patch is only read, and `find` does not say what it will find. What a gate writes
            # while it is tested, the comparison afterwards tells, as for any other test.
            if cmd.gated or cmd.program in ("claude-run.sh", "mkdir", "rmdir", "find") or _is_safe_git(cmd):
                continue
            if cmd.program == "git" and _git_options(cmd)[1][:1] == ["apply"]:
                continue
            targets += _program_targets(cmd)
        for directory, word, reach in targets:
            for spelled in _braces(word):
                full = os.path.normpath(os.path.join(directory, os.path.expanduser(spelled)))
                if reach == _LINKED or not _is_literal(spelled) or _GLOB_RE.search(spelled) or not os.path.isabs(full):
                    continue
                for ctx, info in guarded:
                    if _is_production(cb, ctx, info, full, reach, artifacts, asks):
                        return _refuse_production(cb, ctx, info)

    runs = [cmd for outer, inner in commands for cmd in _ran(outer, inner)]
    if any(cmd.program == "claude-run.sh" and cmd.argv[1:2] == ["implement"] for cmd in runs):
        if not all(cmd.program == "claude-run.sh" or _is_read_only(cmd) for cmd in runs):
            return _decision(
                "deny",
                "claude-run.sh implement is what writes the production code of this branch, and nobody could tell its "
                "changes from those of the other commands on the same line.\n"
                "Next: run it on its own, and the other commands before or after it.",
            )
    return {}


def _judge_plumbing(cb, cmd: _Command, guarded: list) -> dict:
    """Refuse to make a commit or a tree of objects where production code may not be written now.

    No worktree changes by that, and the commit may be merged from anywhere: all worktrees of a repository have the same
    objects.
    """
    opts, rest = _git_options(cmd) if cmd.program == "git" else ([], [])
    if rest[:1] not in (["commit-tree"], ["mktree"]):
        return {}
    own = _git_context(cb, cmd, opts)
    for ctx, info in guarded:
        if own is not None and own["git_common_dir"] == ctx["git_common_dir"]:
            return _refuse_production(cb, ctx, info)
    return {}


def _is_production(cb, ctx: dict, info: dict, path: str, reach: int, artifacts: str | None, asks: list) -> bool:
    """Whether to write a path changes production code of this checkout that git would see."""
    root, gitdir = ctx["worktree_root"], ctx["git_common_dir"]
    tests = (info["slice"] or {}).get("test_paths")
    for private in {gitdir, ctx["git_dir"]}:
        if cb.classify_path(path, root, private, artifacts, tests)[1] in ("gitdir", "artifact_dir", "outside_worktree"):
            return False
    own = cb.resolve_git_context(path)
    if own is None or own["worktree_root"] != root:  # another repository inside of this one
        return False
    if os.path.isdir(path) and not os.path.islink(path):
        if reach != _BELOW:
            return False
        listing = ("--literal-pathspecs", "ls-files", "-z", "--", cb._relative_to(path, root) or ".")
        names = [os.fsdecode(raw) for raw in (cb._git(root, *listing) or b"").split(b"\0") if raw]
        return any(cb.classify_path(name, root, gitdir, artifacts, tests)[0] for name in names)
    if not cb.classify_path(path, root, gitdir, artifacts, tests)[0]:
        return False
    asks[0] -= 1
    return asks[0] >= 0 and cb._git(root, "check-ignore", "-q", "--", path) is None


def _ran(outer: _Command, inner: list[_Command]) -> list[_Command]:
    """What a command runs, without losing an interpreter that reads its program from elsewhere, as `python3 <<EOF`.

    A shell that stands next to the commands of its line, as _executed() has it, adds nothing to them.
    """
    found = [cmd for cmd in inner if _shell_line(cmd) is None] or inner or [outer]
    return [outer if not cmd.argv and _unwrap(outer).argv else cmd for cmd in found]


def _may_write(commands: list | None) -> bool:
    """Whether a line may change files in a way that its arguments do not tell. One that nobody can parse may."""
    if commands is None:
        return True
    for outer, inner in commands:
        for cmd in _ran(outer, inner):
            if cmd.program == "claude-run.sh" or _is_read_only(cmd):
                continue
            if not _is_safe_git(cmd) or _is_stashing(cmd) or _is_bringing(cmd):
                return True
            if any(word != "/dev/null" for word in _redirect_targets(cmd)):
                return True
        if not _is_read_only(outer.but([])) and not any(cmd.program == "claude-run.sh" for cmd in inner):
            return True  # `bash -c '...' > FILE`
    return False


def _is_stashing(cmd: _Command) -> bool:
    """Whether a git command puts files away in a stash, or takes them out: neither of them is what HEAD has."""
    rest = _git_options(cmd)[1] if cmd.program == "git" else []
    return rest[:1] == ["stash"] and rest[1:2] not in (["list"], ["show"], ["drop"], ["clear"])


_GIT_BRINGERS = ("merge", "cherry-pick", "reset", "checkout", "switch", "rebase", "revert", "pull", "restore")
# These do so only when they are told where to start: their options that take a value.
_GIT_STARTERS = {
    "branch": ("u", ("--set-upstream-to", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at", "--sort",
                     "--format")),
    "tag": ("mFu", ("--message", "--file", "--local-user", "--contains", "--no-contains", "--merged", "--no-merged",
                    "--points-at", "--sort", "--format", "--cleanup", "--trailer")),
    "worktree": ("bB", ("--reason",)),
}


def _is_bringing(cmd: _Command) -> bool:
    """Whether a git command may bring a commit here that somebody has made up elsewhere, out of nothing but objects."""
    rest = _git_options(cmd)[1] if cmd.program == "git" else []
    if rest[:1] and rest[0] in _GIT_BRINGERS:
        return True
    if not rest or rest[0] not in _GIT_STARTERS or (rest[0] == "worktree" and rest[1:2] != ["add"]):
        return False
    args = rest[2:] if rest[0] == "worktree" else rest[1:]
    return len(_operands(args, *_GIT_STARTERS[rest[0]])[1]) > 1


def _baseline_path(payload: dict, ctx: dict, cwd: str, line: str) -> str:
    key = _digest(_text(payload, "conversationId") or "-", ctx["worktree_root"], cwd, line)[:24]
    # The dot keeps it from being a sign of a swarm by itself.
    return os.path.join(ctx["git_common_dir"], "collab", ".prodfp", key + ".json")


def _take_baselines(cb, payload: dict, line: str, cwd: str, guarded: list) -> None:
    """Note down what the production code of each guarded worktree is, for the same call of post_tool_use().

    With it goes what git has by now, in commits and in stashes: whatever comes from there, the command has not written.
    """
    for ctx, info in guarded:
        gitdir, root = ctx["git_common_dir"], ctx["worktree_root"]
        tests = (info["slice"] or {}).get("test_paths")
        fingerprint = cb.production_fingerprint(root, gitdir, tests)
        if fingerprint is None:
            continue
        path = _baseline_path(payload, ctx, cwd, line)
        _drop_old_baselines(cb, os.path.dirname(path))
        stashes = _stashes(cb, root)
        row = {
            "schema": 1, "guard": info["guard"], "branch": ctx["branch"], "test_paths": tests,
            "implementing": _is_implementing(cb, gitdir, root), "fingerprint": fingerprint,
            "stash": stashes[0] if stashes else "", "stashes": stashes,
            "tips": _tips(cb, root, fingerprint["head"], stashes), "elsewhere": _other_heads(cb, ctx),
        }
        cb.atomic_write_json(path, row, mode=0o600)


def _stashes(cb, root: str) -> list[str]:
    """The commits of all entries of the stash, the newest first."""
    newest = cb._git_line(root, "rev-parse", "--verify", "--quiet", "refs/stash")
    if not newest:
        return []
    older = cb._git_line(root, "log", "--walk-reflogs", "--no-show-signature", "--format=%H", "refs/stash", "--").split()
    return list(dict.fromkeys([newest] + older))


def _stashed_production(
    cb, ctx: dict, old: dict, known: list, tests: list | None, blobs: dict
) -> list[tuple[str, str]]:
    """[(production file, digest)] of what a command has put into the stash, unless it was like that before it.

    `known` are the entries that were there already: when a newer one is gone, they are no news. `blobs` gets the ids that
    git has for these: {(file, digest): id}.
    """
    gitdir, root, spots, indexes = ctx["git_common_dir"], ctx["worktree_root"], [], set()
    for stash in _stashes(cb, root):
        if stash in known:
            continue
        index, untracked = stash + "^2", stash + "^3"
        indexes.add(index)
        listings = [
            (stash, cb._git(root, "diff", *cb.NAME_FLAGS, stash + "^1", stash)),
            (index, cb._git(root, "diff", *cb.NAME_FLAGS, stash + "^1", index)),
        ]
        if cb._head(root, untracked):  # what was not tracked is a commit of its own
            listings.append((untracked, cb._git(root, "ls-tree", "-r", "-z", "--name-only", untracked)))
        for place, listing in listings:
            names = [raw.decode("utf-8", "surrogateescape") for raw in (listing or b"").split(b"\0") if raw]
            spots += [(place, rel) for rel in names if cb.classify_path(rel, root, gitdir, None, tests)[0]]
    held, found = _digests(cb, root, spots), []
    objects = _objects(cb, root, spots)
    for place, rel in spots:
        digest = held.get((place, rel), cb.GONE)
        # What was only in the index before, nobody has noted down. But a file that was clean was so there as well.
        if rel not in old or (place not in indexes and old[rel] != digest):
            found.append((rel, digest))
            blobs[(rel, digest)] = objects.get((place, rel), "")
    return found


# --- What git has got while a command ran ---


def _reflog(cb, root: str, ref: str) -> list[tuple[str, str]]:
    """[(commit, what has brought the ref there)] for the newest entries of a reflog."""
    log = ("log", "--walk-reflogs", "--no-show-signature", "-n", "200", "--format=%H %gs", ref, "--")
    rows = (row.partition(" ")[::2] for row in cb._git_line(root, *log).splitlines())
    return [(sha, action) for sha, action in rows if cb._is_full_sha(sha)]


def _commits_beside(cb, root: str, known: list) -> list[str] | None:
    """The commits that some ref or reflog has, the newest first, and neither a remote nor the `known` ones."""
    # git applies a `--not` among its arguments to none of the names that it reads from its standard input, so that each
    # of them needs a caret. They are read from there because a repository may have more refs than a command line holds.
    names = "".join("^%s\n" % sha for sha in known).encode("ascii")
    listing = ("rev-list", "--ignore-missing", "--all", "--reflog", "--not", "--remotes", "--stdin")
    out = cb._git(root, *listing, data=names)
    return None if out is None else out.decode("ascii", "replace").split()


def _tips(cb, root: str, head: str | None, stashes: list) -> list[str]:
    """Commits from which all can be reached that a repository has by now."""
    refs = cb._git_line(root, "for-each-ref", "--format=%(objectname)").split()
    listed = refs + [head] + [sha for sha, _ in _reflog(cb, root, "HEAD")] + stashes
    tips = [sha for sha in dict.fromkeys(listed) if cb._is_full_sha(sha)]
    # An older entry, or the reflog of another ref or worktree, may have more: what was amended away long ago is no news.
    return list(dict.fromkeys(tips + (_commits_beside(cb, root, tips) or [])))


def _other_heads(cb, ctx: dict) -> list[str]:
    """What git calls HEAD of each other worktree of this repository."""
    own = ctx["git_dir"]
    shared = cb._read_text(os.path.join(own, "commondir")).strip()
    common = os.path.realpath(os.path.join(own, shared)) if shared else own
    linked = os.path.join(common, "worktrees")
    names = ["worktrees/" + name for name in cb._list_names(linked) if os.path.realpath(os.path.join(linked, name)) != own]
    return [name + "/HEAD" for name in (["main-worktree"] if common != own else []) + names]


def _made_commits(cb, root: str, base: dict, head: str) -> list[str]:
    """The commits that have come to be since the baseline `base`, but for those of a remote. `head` is HEAD now."""
    known = [sha for sha in base["tips"] + [base["fingerprint"].get("head")] if cb._is_full_sha(sha)]
    old, own = set(known), {}  # `own` are those that HEAD was on: whether they were made there
    for sha, action in _reflog(cb, root, "HEAD"):
        if sha not in old:
            own[sha] = own.get(sha, False) or action.startswith("commit")
    found = _commits_beside(cb, root, known)
    if found is None:
        found = [head] if head and head not in old else []
    others = base.get("elsewhere") or []
    if found and others:
        # Meanwhile others commit in their worktrees, which all have the same refs. That is not what this command did.
        theirs = [sha for ref in others for sha in [cb._head(root, ref)] + [sha for sha, _ in _reflog(cb, root, ref)]]
        rest = _commits_beside(cb, root, known + [sha for sha in theirs if cb._is_full_sha(sha)])
        kept = set(found if rest is None else rest) | set(own)
        found = [sha for sha in found if sha in kept]
    # What was committed here is not of a remote, even when a ref has it by now that is called like one.
    made = [sha for sha, is_made in own.items() if is_made]
    return sorted(dict.fromkeys(made + found), key=lambda sha: sha not in own)


def _listed_commits(cb, root: str, commits: list) -> dict[str, tuple[str, list, list]]:
    """{commit: (its tree, its parents, the files that it changes)}; of a merge those that differ from all its parents."""
    if not commits:
        return {}
    # Nobody knows this mark, so that no name of a file passes for the line in front of the files of a commit.
    mark = "\x1e" + os.urandom(8).hex()
    log = ("-c", "log.showRoot=true", "log", "--no-walk=unsorted", "--no-show-signature", "--cc", *cb.NAME_FLAGS)
    out = cb._git(root, *log, "--format=" + mark + "%H %T %P", *commits, "--")
    rows: dict = {}
    names: list[str] = []
    is_first = False
    for raw in (out or b"").split(b"\0"):
        text = raw.decode("utf-8", "surrogateescape")
        if text.lstrip("\n").startswith(mark):
            sha, tree, *parents = text.lstrip("\n")[len(mark) :].split()
            names, is_first = [], True
            rows[sha] = (tree, parents, names)
        elif text:
            names.append(text[1:] if is_first and text.startswith("\n") else text)
            is_first = False
    return rows


def _asked(cb, root: str, option: str, names: list) -> bytes:
    """What `git cat-file` says of these objects."""
    text = "".join(name + "\n" for name in names)
    return (cb._git(root, "cat-file", option, data=text.encode("utf-8", "surrogateescape")) or b"") if names else b""


def _objects(cb, root: str, spots: list) -> dict[tuple[str, str], str]:
    """{(commit, path): the id of the blob that is there}, without those that are no file and no link."""
    spots = [spot for spot in dict.fromkeys(spots) if spot[0]]
    plain = [spot for spot in spots if "\n" not in spot[1]]
    objects = {}
    for spot, row in zip(plain, _asked(cb, root, "--batch-check", ["%s:%s" % spot for spot in plain]).split(b"\n")):
        fields = row.split(b" ")
        if len(fields) == 3 and fields[1] == b"blob" and fields[2].isdigit():
            objects[spot] = fields[0].decode("ascii", "replace")
    for spot in spots:
        if "\n" in spot[1]:  # git reads a name up to the end of the line
            fields = (cb._tracked_entry(root, *spot) or b"").split(b" ")
            if fields[1:2] == [b"blob"]:
                objects[spot] = fields[2].decode("ascii", "replace")
    return objects


def _digests(cb, root: str, spots: list) -> dict[tuple[str, str], str]:
    """{(commit, path): SHA-256 of what a file or a link holds in that commit}, without those that are none there."""
    import hashlib

    objects = _objects(cb, root, spots)
    # Most of the stashes have the same files.
    wanted, held, at = list(dict.fromkeys(objects.values())), {}, 0
    out = _asked(cb, root, "--batch", wanted)
    for name in wanted:
        end = out.find(b"\n", at)
        if end < 0:
            break
        fields, at = out[at:end].split(b" "), end + 1
        if len(fields) == 3 and fields[2].isdigit():
            size = int(fields[2])
            held[name] = hashlib.sha256(out[at : at + size]).hexdigest()
            at += size + 1
    return {spot: held[name] for spot, name in objects.items() if name in held}


def _committed_production(cb, ctx: dict, base: dict, after: dict, blobs: dict) -> list[tuple[str, object, bool]]:
    """[(production file, digest, whether HEAD does not have that commit at its tip)] of what new commits hold.

    Not counted is what was there before the command: what HEAD or the worktree had, what a merge takes from its parents,
    and a commit that is only replayed, as by `git rebase` or `git cherry-pick`. `blobs` is as in _stashed_production().
    """
    root, gitdir, before = ctx["worktree_root"], ctx["git_common_dir"], base["fingerprint"]
    old, first, last, tests = before["files"], before["head"] or "", after["head"] or "", base.get("test_paths")
    rows = _listed_commits(cb, root, _made_commits(cb, root, base, last)[: cb.MAX_PATCHES])
    if not rows:
        return []
    for stash in _stashes(cb, root):  # a stash is a commit, too, with one for its index and one for what was not tracked
        if stash in rows and stash not in (base.get("stashes") or []):
            parents = rows.pop(stash)[1]
            for sha, above in zip(parents[1:], (parents[:1], [])):
                if sha in rows and rows[sha][1] == above:
                    del rows[sha]

    tree = cb._head(root, first + "^{tree}") if first else ""
    spots = [
        (sha, rel) for sha, row in rows.items() if not tree or row[0] != tree  # only the message is another one
        for rel in row[2] if cb.classify_path(rel, root, gitdir, None, tests)[0]
    ]
    held = _digests(cb, root, spots + [(first, rel) for _, rel in spots])
    found = []
    for sha, rel in spots:
        digest, was = held.get((sha, rel), cb.GONE), held.get((first, rel), cb.GONE)
        if digest == was == cb.GONE:  # gone again, or a submodule, which is no file
            digest, was = (cb._tracked_entry(root, commit, rel) for commit in (sha, first))
        if digest == was or old.get(rel) == digest:
            continue
        # The same, when git stores a file otherwise than it writes it, as with other line ends.
        if sha == last and rel in old and rel not in after["files"] and cb._content_digest(root, rel) == old[rel]:
            continue
        if len(rows[sha][1]) > 1 and _is_plain_merge(cb, root, sha, rel):
            continue
        found.append((sha, rel, digest))
    singles = list(dict.fromkeys(sha for sha, _, _ in found if len(rows[sha][1]) < 2))
    replayed = _replayed(cb, root, first, base["tips"], singles)
    found = [claim for claim in found if claim[0] not in replayed]
    objects = _objects(cb, root, [(sha, rel) for sha, rel, _ in found])
    blobs.update(((rel, digest), objects.get((sha, rel), "")) for sha, rel, digest in found)
    return [(rel, digest, sha != last) for sha, rel, digest in found]


def _is_plain_merge(cb, root: str, merge: str, rel: str) -> bool:
    """Whether a merge has each part of a file as one of its parents has it.

    A list of names does not tell: it holds every file that both sides have changed, also when git has merged it by itself.
    """
    show = ("diff-tree", "--cc", "-p", "-r", "--no-commit-id", "--no-ext-diff", "--no-textconv", merge, "--", rel)
    return cb._git(root, "--literal-pathspecs", *show) == b""


def _replayed(cb, root: str, head: str, tips: list, commits: list) -> set[str]:
    """Those of these commits whose patch a commit has as well that `head` is made of, or any other of the `tips`."""
    mine = cb._patch_ids_by_commit(root, "--no-walk", *commits) if commits else []
    others = [sha for sha in tips if cb._is_full_sha(sha)][:1000]  # as many as a command line surely holds
    found: set = set()
    # Its own history by itself: among all others, git might not get to it before it has listed enough commits.
    for revisions in ([head] if head else [], ["--ignore-missing"] + others if others else []):
        if revisions and any(sha not in found for _, sha in mine):
            earlier = set(cb._commit_patch_ids(root, *revisions))
            found.update(sha for patch_id, sha in mine if patch_id in earlier)
    return found


def _worktree_blobs(cb, root: str, names: list) -> dict[str, str]:
    """{file: the id that git would give to what it holds now}, without links and what is no file."""
    plain = [rel for rel in names if "\n" not in rel and os.path.isfile(os.path.join(root, rel))]
    plain = [rel for rel in plain if not os.path.islink(os.path.join(root, rel))]
    if not plain:
        return {}
    data = "".join(rel + "\n" for rel in plain).encode("utf-8", "surrogateescape")
    ids = (cb._git(root, "hash-object", "--stdin-paths", data=data) or b"").decode("ascii", "replace").split()
    return dict(zip(plain, ids)) if len(ids) == len(plain) else {}


def _known_blobs(cb, root: str, tips: list, names: list) -> set[tuple[str, str]]:
    """{(file, blob id)} of all that the history of some commits has ever had for these files.

    The same as `git log -1 --find-object=<id> <tips> -- <file>` for each, by one walk for many of them.
    """
    data = "".join(sha + "\n" for sha in tips if cb._is_full_sha(sha)).encode("ascii")
    if not data:
        return set()  # without any commit git would take HEAD, which has the new ones
    log = ("--literal-pathspecs", "-c", "log.showRoot=true", "log", "--ignore-missing", "--stdin", "--no-show-signature")
    log += ("--no-ext-diff", "--no-renames", "--no-abbrev", "--raw", "-z", "--format=", "--")
    found: set = set()
    for i in range(0, len(names), 200):
        rows = iter((cb._git(root, *log, *names[i : i + 200], data=data) or b"").split(b"\0"))
        for row in rows:  # `:<mode> <mode> <id> <id> <status>`, and behind it the file
            fields = row.strip(b"\n").split(b" ")
            if len(fields) == 5 and fields[0].startswith(b":"):
                rel = next(rows, b"").decode("utf-8", "surrogateescape")
                found.update((rel, blob.decode("ascii", "replace")) for blob in fields[2:4])
    return found


def _not_known(cb, root: str, tips: list, claims: list, blobs: dict) -> list:
    """The claims but for those whose content git had for the same file before: nobody has written that now."""
    names = list(dict.fromkeys(rel for rel, digest, _ in claims if blobs.get((rel, digest)) and "\n" not in rel))
    known = _known_blobs(cb, root, tips, names) if names else set()
    return [claim for claim in claims if (claim[0], blobs.get((claim[0], claim[1])) or "-") not in known]


def _not_stashed(cb, root: str, stashes: list, claims: list) -> list:
    """The claims but for those that an entry of the stash accounts for: `git stash pop` only brings back what it has."""
    names = list(dict.fromkeys(rel for rel, _, _ in claims))
    stashes = stashes[:50]
    held = _digests(cb, root, [(stash + end, rel) for stash in stashes for end in ("", "^1", "^3") for rel in names])

    def is_known(rel: str, digest) -> bool:
        for stash in stashes:
            kept, was, untracked = (held.get((stash + end, rel), cb.GONE) for end in ("", "^1", "^3"))
            if digest == untracked != cb.GONE or digest == kept != was:
                return True
        return False

    return [claim for claim in claims if not is_known(claim[0], claim[1])]


def _drop_old_baselines(cb, directory: str) -> None:
    """A command that never ran, or never came back, leaves its baseline behind."""
    for name in cb._list_names(directory, ".json"):
        path = os.path.join(directory, name)
        try:
            if time.time() - os.stat(path).st_mtime > BASELINE_MAX_AGE:
                os.unlink(path)
        except OSError:
            pass


def _is_implementing(cb, gitdir: str, root: str) -> bool:
    """Whether an implement run is at work in a worktree: then the production code that changes is its own."""
    directory = os.path.dirname(cb._lease_path(gitdir, 0))
    for name in cb._list_names(directory, ".json"):
        path = os.path.join(directory, name)
        try:
            with open(path, "r", encoding="utf-8") as f:
                row = json.load(f)
            began = os.stat(path).st_mtime
        except (OSError, ValueError, RecursionError):
            continue
        if not isinstance(row, dict):
            continue
        began = row["ts_unix"] if cb._is_int(row.get("ts_unix")) else began
        place = _text(row, "cwd")
        ctx = _context(cb, place) if place else None
        if ctx is not None and ctx["worktree_root"] != root:
            continue
        if time.time() - began < LEASE_MAX_AGE and _is_alive(row.get("pid")):
            return True
    return False


def _is_alive(pid) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True  # it belongs to somebody else
    except (OSError, OverflowError):
        return False
    return True


def _check_production(cb, payload: dict, ctx: dict, cwd: str, line: str) -> None:
    """After a command: open a breaker when it has written production code, or close one when it has undone that."""
    gitdir, root = ctx["git_common_dir"], ctx["worktree_root"]
    path = _baseline_path(payload, ctx, cwd, line)
    if not os.path.lexists(path):
        _settle(cb, ctx)
        return
    try:
        with open(path, "r", encoding="utf-8") as f:
            base = json.load(f)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    if base.get("implementing") or _is_implementing(cb, gitdir, root):
        return
    before, tests = base["fingerprint"], base.get("test_paths")
    after = cb.production_fingerprint(root, gitdir, tests)
    if after is None:
        return
    claims = _written_production(cb, ctx, base, after)
    artifacts = _text(payload, "artifactDirectoryPath") or None
    if artifacts:
        claims = [c for c in claims if cb.classify_path(c[0], root, gitdir, artifacts, tests)[1] != "artifact_dir"]
    if claims:
        cb.record_shell_write_bypass(
            gitdir, base.get("branch") or ctx["branch"], root, base.get("guard"), before, after,
            sorted({rel for rel, _, _ in claims}), lock_timeout=LOCK_TIMEOUT, parked=any(parked for _, _, parked in claims),
        )
    else:
        _settle(cb, ctx)


def _written_production(cb, ctx: dict, base: dict, after: dict) -> list[tuple[str, object, bool]]:
    """[(production file, what it holds, whether git keeps that beside HEAD)] for what a command has written.

    Where the content comes from decides, and not what the command is called: whatever git had before is not written now,
    wherever it is brought to, and what a command has written stays that, wherever git puts it away.
    """
    root, before = ctx["worktree_root"], base["fingerprint"]
    old, first = before["files"], before["head"] or ""
    # A file that is only in `old` is back to what HEAD has. When a commit made it so, that one is looked at below.
    dirty = [(rel, digest) for rel, digest in after["files"].items() if old.get(rel) != digest]
    if first != (after["head"] or ""):  # `git reset --soft HEAD~1` leaves in the worktree what was committed
        had = _digests(cb, root, [(first, rel) for rel, _ in dirty])
        dirty = [(rel, digest) for rel, digest in dirty if had.get((first, rel), cb.GONE) != digest]
    claims: list = [(rel, digest, False) for rel, digest in dirty]
    held = _attempt(_worktree_blobs, cb, root, [rel for rel, _ in dirty]) or {}
    blobs = {(rel, digest): held.get(rel, "") for rel, digest in dirty}  # {(file, digest): the id of that blob}
    if isinstance(base.get("tips"), list):
        claims += _attempt(_committed_production, cb, ctx, base, after, blobs) or []
    stashes = base.get("stashes")
    if isinstance(stashes, list):
        stashed = _attempt(_stashed_production, cb, ctx, old, stashes, base.get("test_paths"), blobs) or []
        claims += [(rel, digest, True) for rel, digest in stashed]
        rest = _attempt(_not_stashed, cb, root, stashes, claims)
        claims = claims if rest is None else rest
    if claims and isinstance(base.get("tips"), list):
        rest = _attempt(_not_known, cb, root, base["tips"], claims, blobs)
        claims = claims if rest is None else rest
    if after["hidden"] and not before["hidden"]:
        claims += [(rel, "", False) for rel in _hidden_files(cb, root) or ["<hidden-index>"]]
    return claims


def _hidden_files(cb, root: str) -> list[str]:
    """The files that git was told to say nothing about, by --assume-unchanged or --skip-worktree."""
    found = []
    for item in (cb._git(root, "ls-files", "-v", "-z") or b"").split(b"\0"):
        tag, rel = item[:1].decode("ascii", "replace"), item[2:].decode("utf-8", "surrogateescape")
        if rel and (tag.islower() or (tag == "S" and os.path.lexists(os.path.join(root, rel)))):
            found.append(rel)
    return found[:100]


# --------------------------------------------------------------------------------------------------
# What the scripts of this plugin, git and claude are asked to do
# --------------------------------------------------------------------------------------------------


def _judge_circuit_breaker(cmd: _Command, line: str = "") -> dict:
    words = [arg for arg in cmd.argv[1:] if not arg.startswith("-")]  # also behind `--`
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
    # As many words as it takes to know what this call does.
    needed = 2 if words[:1] == ["push-token"] else 1
    is_cut_off = cmd.fed is True and len(words) < needed
    if is_cut_off or not all(_is_known(cmd, word) for word in words[:needed]):
        text = _plain(line)
        if re.search(r"\boverride\b", text) and not _CB_PRIVATE_RE.search(text):
            return _decision(
                "force_ask",
                "Only the shell knows what circuit-breaker.py is asked for here, and the line mentions override, which only the "
                "user can decide on. Write the subcommand out, or let the user give an explicit confirmation.",
            )
        return _decision(
            "deny",
            "Only the shell knows what circuit-breaker.py is asked for here, and some of its subcommands are for the scripts "
            "or the user alone.\nNext: write the subcommand out.",
        )
    if words[:1] == ["install-hooks"] and any(arg in ("--force", "-f") for arg in cmd.argv[1:]):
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


def _judge_push_gate_cli(cmd: _Command) -> dict:
    """push-gate.py is a part of circuit-breaker.py and of this hook, which load it: nobody else has to call it."""
    return _decision(
        "deny",
        "push-gate.py is no command: circuit-breaker.py loads it, and ship-gate.sh alone issues push tokens.\n"
        "Next: push the reviewed commit with ship.sh, or ask %s push-token verify." % _script("circuit-breaker.py"),
    )


def _judge_claude_exec_cli(cmd: _Command) -> dict:
    """claude-exec.py is a part of claude-run.sh, which starts it: nobody else has to call it, in no repository."""
    return _decision(
        "deny",
        "claude-exec.py is no command: it is the internal launcher of claude-run.sh, and to call it directly bypasses the "
        "sandbox, the receipt and the circuit breaker of a run.\n"
        "Next: %s <role> -C <worktree> -p <prompt.md> -o <outdir>" % _script("claude-run.sh"),
    )


def _judge_claude_run(cmd: _Command) -> dict:
    args = cmd.argv[1:]
    role = args[0] if args else ""
    given = dict(_options(args[1:], "poCrmebstTSBMla")[0])
    directory = given.get("-C", "")
    target = _join(cmd.cwd, directory) if _is_literal(directory) else cmd.cwd
    # What only the shell knows is left to claude-run.sh, which asks again before it pays.
    sure = cmd.sure if not directory else _is_literal(directory) and (cmd.sure or os.path.isabs(directory))
    cb = _breaker()
    ctx = _context(cb, target)
    if ctx is None:
        return {}
    gitdir = ctx["git_common_dir"]
    synthetic = cmd.env.get("AHOO_SWARM_NO_TELEMETRY") == "1"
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
    joined_slice = _join(cmd.cwd, slice_file) if slice_file else ""
    own_run = _join(cmd.cwd, out_dir) if out_dir and (cmd.sure or os.path.isabs(out_dir)) else ""
    if joined_slice and not slice_id:
        slice_id = _slice_id_of(joined_slice)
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
    if res["allow"] or res["exit_code"] != 76 or res["rule"] == "state_corrupt":
        return {}
    if res["tripped"]:
        # Nothing is stored yet, so nobody could resolve it: claude-run.sh opens this breaker, free of charge.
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


def _slice_id_of(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            found = _text(json.load(f), "slice_id")
    except (OSError, ValueError, RecursionError):
        found = ""
    return found or os.path.splitext(os.path.basename(path))[0]


def _branch_breaker(cb, ctx: dict, branch: str) -> dict | None:
    """The breaker that holds `branch`, checked out or not. That of the repository holds every one."""
    gitdir = ctx["git_common_dir"]
    info = cb.inspect_scope(gitdir, branch=branch) if branch else _inspect(cb, ctx)
    return _blocking_breaker(cb, gitdir, info, with_repo=True)


def _judge_ship(cmd: _Command) -> dict:
    """ship-gate.sh reads main-broken.json itself, and knows the base that it has to be compared with."""
    cb = _breaker()
    ctx = _context(cb, cmd.cwd)
    breaker = _branch_breaker(cb, ctx, ctx["branch"]) if ctx else None
    return _decision("deny", cb.format_breaker_directive(breaker)) if breaker else {}


def _git_context(cb, cmd: _Command, opts: list) -> dict | None:
    """The checkout that a git command works on, by its -C, --git-dir and --work-tree."""
    target, git_dir, work_tree = cmd.cwd, cmd.env.get("GIT_DIR", ""), ""
    for name, value in opts:
        if name == "-C" and _is_literal(value):
            target = _join(target, value)
        elif name == "--git-dir":
            git_dir = value
        elif name == "--work-tree":
            work_tree = value
    # git takes both as relative to the directory that -C leads to.
    work_tree = _join(target, work_tree) if _is_literal(work_tree) else target
    if _is_literal(git_dir):
        git_dir = _join(target, git_dir)
        if os.path.isabs(git_dir) and os.path.isfile(os.path.join(git_dir, "HEAD")):
            return cb.context_of_git_dir(git_dir, work_tree)
        return _context(cb, git_dir)  # the file `.git` of a linked worktree
    return _context(cb, target) or _context(cb, work_tree)


_PUSH_ALL = ("--all", "--branches", "--mirror")


def _push_arguments(args: list) -> tuple[list, list, str | None]:
    """(names of the options, remote and refspecs, value of --repo or None) of `git push`, which takes options behind the
    refspecs as well."""
    names, words, repo = [], [], None
    while args:
        opts, args = _options(args, "o", ("--repo", "--receive-pack", "--exec", "--push-option", "--recurse-submodules"))
        names += [name for name, _ in opts]
        repo = next((value for name, value in reversed(opts) if name in ("--repo", "--rep")), repo)  # git takes both
        words += args[:1]
        args = args[1:]
    return names, words, repo


def _push_remote(cb, place: str, opts: list, branch: str) -> str:
    """The remote that `git push` takes when it is given none, or "" when only the environment knows it."""
    pattern = r"^(remote\.pushdefault|branch\..*\.(pushremote|remote))$"
    rows = cb._git_line(place, "config", "--get-regexp", pattern).splitlines()
    known = {key: value for key, _, value in (row.partition(" ") for row in rows)}
    given = dict(_git_configs(opts))  # by `git -c`, with its keys in small letters
    for key in ("branch.%s.pushremote" % branch, "remote.pushdefault", "branch.%s.remote" % branch):
        if key.lower() in given:
            return given[key.lower()]
        if known.get(key):
            return known[key]
    return "origin"


def _pushed(args: list, current: str) -> tuple[list, bool, bool]:
    """(branches that a push reads or writes, whether it pushes all of them, whether some cannot be told)."""
    names, words, _ = _push_arguments(args)

    def given(*options: str) -> bool:
        return any(option.startswith(name) for name in names for option in options)  # git takes `--mir`, too

    def branch_of(ref: str) -> str:
        ref = re.split(r"[~^]|@\{", ref)[0]  # feat/x~0 is what feat/x is
        if ref in ("", "@", "HEAD"):
            return current
        return ref[len("heads/") :] if ref.startswith("heads/") else _breaker().norm_branch(ref)

    everything, unknown, branches = given(*_PUSH_ALL), False, []
    deletes = "-d" in names or given("--delete")
    for spec in words[1:]:
        if spec.startswith("^"):
            continue
        source, colon, target = spec[spec.startswith("+") :].partition(":")
        if not _is_literal(spec) or re.match(r"[0-9a-f]{7,64}\Z", source):
            unknown = True
            branches.append(current)
        elif "*" in spec or not (source or target):  # `:` pushes all branches that both sides have
            everything = True
        elif not deletes and source:
            branches.append(branch_of(source))
        if target or not colon:
            branches.append(branch_of(target or source))
    return list(dict.fromkeys(b for b in branches if _is_literal(b))) or [current], everything, unknown


# What git runs by itself, so that no alias can stand for it.
_GIT_COMMANDS = _GIT_READS | _GIT_SAFE | frozenset(_GIT_WRITERS) | frozenset(
    "am archive bisect bugreport bundle check-mailmap check-ref-format checkout-index citool clone column commit-graph "
    "commit-tree filter-branch symbolic-ref update-ref "
    "config credential daemon describe diagnose difftool fast-export fast-import fetch-pack fmt-merge-msg format-patch "
    "gc get-tar-commit-id gui hash-object help hook http-push init init-db instaweb interpret-trailers mailinfo mailsplit "
    "maintenance merge-file merge-index merge-tree mergetool mktag mktree multi-pack-index notes pack-objects pack-refs "
    "patch-id prune prune-packed push read-tree receive-pack remote repack replace replay request-pull rerere send-email "
    "send-pack show-index sparse-checkout stage stripspace subtree unpack-file unpack-objects update-index "
    "update-server-info upload-archive upload-pack verify-commit verify-pack verify-tag write-tree".split()
)


def _aliased(cmd: _Command, depth: int = 0) -> list[_Command]:
    """What a git command stands for: the commands of its alias, or itself."""
    opts, rest = _git_options(cmd) if cmd.program == "git" and depth < _MAX_DEPTH else ([], [])
    name = rest[0] if rest else ""
    if name in _GIT_COMMANDS or not re.match(r"[\w.-]+\Z", name):
        return [cmd]
    given = [value for key, value in _git_configs(opts) if key == "alias." + name.lower()]
    root = cmd.cwd
    if not given:
        cb = _breaker()
        ctx = _git_context(cb, cmd, opts)
        if ctx is None or not cb.has_swarm_state(ctx["git_common_dir"]):
            return [cmd]
        root = ctx["worktree_root"]
        given = [cb._git_line(root, "config", "--get", "alias." + name)]
    import shlex

    try:
        if given[-1].startswith("!"):  # a command line of the shell, which gets the other arguments behind it
            line = " ".join([given[-1][1:]] + [shlex.quote(arg) for arg in rest[1:]])
            parsed = _parse(line, root, cmd.sure, cmd.env, None, cmd.dropped, cmd.env_cleared)
            runs = [run for c in parsed for run in _executed(c)]
        else:
            words = shlex.split(given[-1])
            runs = [cmd.but(cmd.argv[: len(cmd.argv) - len(rest)] + words + rest[1:])] if words else []
    except ValueError:
        return [cmd]
    return [found for run in runs for found in _aliased(run, depth + 1)] or [cmd]


_UNGATED_PUSHES = ("send-pack", "http-push", "subtree")


def _push_refusals(cb, cmd: _Command, opts: list, kind: str, args: list, ctx: dict) -> list[dict]:
    """Why the push gate refuses a raw push, as judge_push() says it. What only the pre-push hook can tell is its to say."""
    gate = _push_gate()
    names, words, repo = _push_arguments(args)
    refusals: list[dict] = []

    def refuse(ref: str, reason: str, detail: str) -> list[dict]:
        refusals.append({"ref": ref or "-", "reason": reason, "detail": detail})
        return refusals

    def given(*options: str) -> bool:
        return any(option.startswith(name) for name in names for option in options)  # git takes `--mir`, too

    if kind != "push":
        return refuse("-", "unsupported_push", "git %s pushes what no pre-push hook and no token can hold" % kind)
    if "-h" in names or "--help" in names:
        return refusals
    is_unhooked = any(key == "core.hookspath" for key, _ in _git_configs(opts))
    homes = {"HOME", "XDG_CONFIG_HOME"}  # an editor or a pager turns no hook off
    is_unhooked = is_unhooked or any(
        name.startswith("GIT_CONFIG") or name in homes for name in set(cmd.env) | (set(cmd.variables) & homes)
    )
    if is_unhooked or any(name.startswith("--no-v") and "--no-verify".startswith(name) for name in names):
        return refuse("-", "hooks_bypassed", "a push has to pass the pre-push hook, so nothing may turn it off or away")
    if given(*_PUSH_ALL):
        return refuse("-", "all_refs", "name the one branch that is pushed")

    around = cb.resolve_git_context(ctx["worktree_root"])
    place = ctx["worktree_root"] if around and around["git_dir"] == ctx["git_dir"] else ctx["git_dir"]
    remote = words[0] if words else repo if repo is not None else _push_remote(cb, place, opts, ctx["branch"])
    if not _is_literal(remote):
        return refuse("-", "unresolved_ref", "only the shell knows which remote is pushed to: name it literally")
    url = remote
    if not re.search(r"[:/]", remote) and not remote.startswith("."):  # else it is a URL or a path itself
        url = cb._git_line(place, "remote", "get-url", "--push", remote) or cb._git_line(place, "remote", "get-url", remote)
        url = (url or remote).partition("\n")[0]

    def object_of(name: str) -> str:
        return cb._head(place, name)

    updates: list[dict] = []
    tags = ["refs/tags/*"] if given("--tags", "--follow-tags") else []
    is_deleting, specs = "-d" in names or given("--delete"), words[1:]
    if not specs and not is_deleting and not given("--tags"):  # with --tags alone git pushes no branch
        if not ctx["branch"]:
            return refuse("HEAD", "unresolved_ref", "HEAD is on no branch")
        specs = ["refs/heads/%s:refs/heads/%s" % (ctx["branch"], ctx["branch"])]
    i = 0
    while i < len(specs):
        spec = specs[i]
        i += 1
        if spec == "tag" and i < len(specs):  # `git push origin tag v1`
            spec = "refs/tags/" + specs[i]
            i += 1
        if spec.startswith("^"):
            continue
        source, colon, target = spec[spec.startswith("+") :].partition(":")
        if not _is_literal(spec) or source.startswith("-") or target.startswith("-"):
            refuse(target or source, "unresolved_ref", "only the shell knows what is pushed: name the branch literally")
        elif "*" in spec or not (source or target):
            refuse(target or source, "all_refs", "name the one branch that is pushed")
        elif is_deleting or not source:
            name = target or source
            if not name.startswith(("refs/", "heads/", "tags/")):
                is_branch = object_of("refs/heads/" + name) or object_of("refs/remotes/%s/%s" % (remote, name))
                name = ("heads/" if is_branch or not object_of("refs/tags/" + name) else "tags/") + name
            ref = name if name.startswith("refs/") else "refs/" + name
            if ref.startswith("refs/tags/"):
                refuse(ref, "tag_delete_forbidden", "what was published under a tag stays there")
            else:
                updates.append({"local_ref": "(delete)", "local_sha": "0" * 40, "remote_ref": ref, "remote_sha": ""})
        else:
            if source in ("@", "HEAD"):
                full = "refs/heads/" + ctx["branch"] if ctx["branch"] else ""
                sha = object_of("HEAD")
            else:
                short = source[len("refs/") :] if source.startswith("refs/") else source
                ways = [short] if short.startswith(("heads/", "tags/")) else ["heads/" + source, "tags/" + source]
                full = next(("refs/" + way for way in ways if object_of("refs/" + way)), "")
                full = full or (source if source.startswith("refs/") else "")
                sha = object_of(full or source)
            if not colon or not target:
                ref = full
            elif target.startswith("refs/"):
                ref = target
            elif target.startswith(("heads/", "tags/")):
                ref = "refs/" + target
            else:
                ref = ("refs/tags/" if full.startswith("refs/tags/") else "refs/heads/") + target
            if ref.startswith("refs/tags/"):
                tags.append(ref)
            elif not ref or not sha:
                refuse(ref or source, "unresolved_ref", "there is no such branch here")
            else:
                updates.append({"local_ref": full or source, "local_sha": sha, "remote_ref": ref, "remote_sha": ""})
    if tags:
        # Whether a tag is merged, only the remote can say, and only the hook of git has the time to ask it.
        hook = cb._git_line(place, "rev-parse", "--path-format=absolute", "--git-path", "hooks/pre-push")
        if not (os.path.isabs(hook) and _is_our_hook(hook) and os.access(hook, os.X_OK)):
            for ref in tags:
                refuse(ref, "tag_needs_hook", "tags are judged by the pre-push hook: circuit-breaker.py install-hooks")
    found = gate.judge_push(cb, ctx["git_common_dir"], place, updates, consume=False, remote=remote, url=url)
    return refusals + found["refusals"]


def _judge_git(cmd: _Command) -> dict:
    opts, rest = _git_options(cmd)
    kind = rest[0] if rest else ""
    if kind != "push" and (kind not in _UNGATED_PUSHES or (kind == "subtree" and "push" not in rest[1:])):
        return {}
    cb = _breaker()
    ctx = _git_context(cb, cmd, opts)
    if ctx is None:
        return {}
    gitdir = ctx["git_common_dir"]
    if kind == "subtree":
        branches, everything, unknown = [ctx["branch"]], False, True  # it pushes commits that it makes up
    else:
        branches, everything, unknown = _pushed(rest[1:], ctx["branch"])
    breaker =next(filter(None, (_branch_breaker(cb, ctx, branch) for branch in branches)), None)
    hint = ""
    if breaker is None and (everything or unknown):
        blocking = (b for b in cb.list_open_breakers(gitdir) if b["level"] == "block" and not b["corrupt"])
        breaker = next(blocking, None)
        hint = "" if everything else "\nIf the push is for another branch, name that one literally: a hook cannot expand it."
    if breaker is not None:
        return _decision("deny", cb.format_breaker_directive(breaker) + hint)
    marker = os.path.join(gitdir, "collab", "main-broken.json")
    if not os.path.isfile(marker) or cmd.env.get("AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX") == "1":
        return _judge_push_gate(cb, cmd, opts, kind, rest[1:], ctx)
    try:
        with open(marker, "r", encoding="utf-8") as f:
            row = json.load(f)
    except (OSError, ValueError, RecursionError):
        row = {}
    names = tuple(cb.sanitize_message_token(_text(row, key)) for key in ("base", "sha", "owner"))
    return _decision(
        "deny",
        "MAIN_BROKEN base=%s sha=%s owner=%s\n" % names
        + "Reason: collab/main-broken.json in the common git directory says that the base branch is broken.\n"
        "Next: wait until its owner has mended it. Only for the push that mends it, put "
        "AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1 in front of the command.",
    )


def _judge_push_gate(cb, cmd: _Command, opts: list, kind: str, args: list, ctx: dict) -> dict:
    if not cb.has_swarm_state(ctx["git_common_dir"]):
        return {}
    try:
        refusals = _push_refusals(cb, cmd, opts, kind, args, ctx)
        text = _push_gate().format_refusals(cb, refusals) if refusals else ""
    except Exception as exc:  # the one question of this hook to which no answer is a no
        sys.stderr.write("breaker-hook: push refused, because of %s: %s\n" % (type(exc).__name__, str(exc)[:200]))
        text = "PUSH_GATE ref=- reason=internal_error\nNext: push the reviewed commit with ship.sh, and report this."
    return _decision("deny", text) if text else {}


def _judge_claude(cmd: _Command) -> dict:
    args = cmd.argv[1:]
    headless = any(a in ("-p", "--print", "--bare", "--bg") or a.startswith("--print=") for a in args)
    if not headless and "ultrareview" not in args:
        return {}
    cb = _breaker()
    ctx = _context(cb, cmd.cwd)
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


_JUDGES = {
    "circuit-breaker.py": _judge_circuit_breaker,
    "push-gate.py": _judge_push_gate_cli,
    "claude-exec.py": _judge_claude_exec_cli,
    "claude-run.sh": _judge_claude_run,
    "ship.sh": _judge_ship,
    "ship-gate.sh": _judge_ship,
    "git": _judge_git,
    "claude": _judge_claude,
}


# --------------------------------------------------------------------------------------------------
# PostToolUse
# --------------------------------------------------------------------------------------------------

_PRELUDE = ("cd", "export", "set", "source", ".")
_JS_RUNNERS = ("jest", "vitest", "mocha", "ava", "tap")
# These say nothing about the code: timeout, not executable, not found, interrupted, killed, terminated.
_NO_VERDICT = (0, 124, 126, 127, 130, 137, 143)


def _runs_tests(argv: list) -> str:
    """`pytest` or `other` when this is a known test runner, else an empty string."""
    program, args = os.path.basename(argv[0]).lower() if argv else "", argv[1:]

    def words(*with_value: str) -> list:
        """The arguments that are neither options nor, behind one of `with_value`, the value of one."""
        found, skip = [], False
        for arg in args:
            if skip:
                skip = False
            elif arg.startswith("-"):
                skip = arg in with_value
            else:
                found.append(arg)
        return found

    def is_test(word: str) -> bool:
        return word == "test" or word.startswith("test:")

    ok = False
    if program in ("pytest", "py.test"):
        return "pytest"
    if _is_python(program):
        module = dict(_options(args, *_PYTHON_OPTIONS)[0]).get("-m", "")
        if module == "pytest":
            return "pytest"
        ok = module == "unittest"
    elif program in ("npm", "pnpm", "yarn", "bun"):
        short = {"npm": ("-C", "-w"), "pnpm": ("-C", "-F")}.get(program, ())
        rest = words("--prefix", "--workspace", "--filter", "--dir", "--cwd", *short)
        if program == "yarn" and rest[:1] == ["workspace"]:
            rest = rest[2:]
        first, second = (rest + ["", ""])[:2]
        if first == "exec":
            ok = second in _JS_RUNNERS
        elif first in ("run", "run-script"):
            ok = is_test(second) or second in ("vitest", "jest")
        else:
            ok = is_test(first) or first in ("t", "vitest", "jest")
    elif program == "npx":
        rest = words("-p", "--package")
        ok = rest[:2] == ["playwright", "test"] or (rest + [""])[0] in _JS_RUNNERS
    elif program in _JS_RUNNERS or program in ("rspec", "phpunit", "ctest"):
        ok = True
    elif program == "node":
        ok = "--test" in args
    elif program in ("gradle", "gradlew"):
        tasks = words("-x", "--exclude-task", "-p", "--project-dir", "-b", "-c", "-g", "-I", "--init-script", "--tests")
        ok = any("test" in task.lower() or "check" in task.lower() for task in tasks)
    elif program in ("mvn", "mvnw"):
        goals = words("-f", "--file", "-P", "-T", "-s", "-pl", "--projects", "-rf")
        ok = any(goal in ("test", "verify", "integration-test") for goal in goals)
    elif program == "cargo":
        ok = [w for w in words() if not w.startswith("+")][:1] in (["test"], ["nextest"])
    elif program in ("go", "dotnet", "swift", "mix", "zig"):
        ok = words("-C")[:1] == ["test"]
    elif program == "make":
        ok = any(target in ("test", "check") for target in words("-C", "-f", "-j"))
    elif program == "sbt":
        ok = any(re.match(r"(?:\S*/)?test(?:Only|Quick)?\b", task) for task in words())
    elif program == "bundle" and args[:1] == ["exec"]:
        return _runs_tests(args[1:])
    elif program == "rake":
        ok = any(is_test(task) for task in words("-f"))
    return "other" if ok else ""


def post_tool_use(payload: dict) -> dict:
    """Always answers {}: the command has run already, and what it has done is told by pre_invocation()."""
    name, args = _tool_call(payload)
    line = _command_line(args)
    if name != "run_command" or not line:
        return {}
    cwd = _cwd(payload, args)
    parsed = _attempt(_parse, line, cwd)
    if parsed is not None:
        _attempt(_count_tests, payload, [c for c in parsed if not c.nested])
    cb = _breaker()
    # The same worktrees as in _pre_command(), or the baselines would not be found.
    commands = _attempt(_with_runs, parsed) if parsed is not None else None
    for ctx in _attempt(_worktrees, cb, payload, cwd, commands) or ():
        _attempt(_check_production, cb, payload, ctx, cwd, line)
    return {}


def _tested(commands: list[_Command]) -> tuple[list[str], str]:
    """(the kinds of test runners that a line is about, the directory that the last of them works in); ([], "") for none.

    The error is that of the whole line: it tells about the tests only when nothing else could have failed. So behind the
    _PRELUDE there may be nothing but test runners, each behind the `&&` of the one before. Or there is one whose output
    goes to `tee` or `cat`, when `set -o pipefail` stands in front of it: without that its verdict is lost.
    """
    start = next((i for i, c in enumerate(commands) if c.argv and c.argv[0] not in _PRELUDE), len(commands))
    prelude, rest = commands[:start], commands[start:]
    if not rest or any(c.keyword or c.before in _PIPES + ("||",) or c.after in _PIPES + ("||", "&") for c in prelude):
        return [], ""
    if any(c.keyword or not c.sure for c in rest):
        return [], ""
    if rest[0].before in _PIPES + ("||",) or rest[-1].after in _PIPES + ("&",):
        return [], ""

    pipefail = False
    for c in prelude:
        for option in _shell_options(c.argv[1:])[0] if c.argv[:1] == ["set"] else ():
            if option in (("-o", "pipefail"), ("+o", "pipefail")):
                pipefail = option[0] == "-o"
        if c.after == ")":
            pipefail = False  # what is set in a subshell ends with it

    runs = [_unwrap(c) for c in rest]
    kinds = [_runs_tests(run.argv) for run in runs]
    if not kinds[0] or not os.path.isdir(runs[0].cwd):  # without the directory it was the `cd` that failed
        return [], ""
    if len(rest) == 2 and rest[0].after in _PIPES and rest[1].before in _PIPES:
        behind = runs[1]
        files = [arg for arg in behind.argv[1:] if arg != "-" and not arg.startswith("-")]
        passes_on = behind.program == "tee" or (behind.program == "cat" and not files)
        return (kinds[:1], runs[0].cwd) if pipefail and passes_on else ([], "")
    if any(one.after != "&&" or other.before != "&&" for one, other in zip(rest, rest[1:])):
        return [], ""
    is_known = all(kinds) and all(os.path.isdir(run.cwd) for run in runs)
    return (kinds, runs[-1].cwd) if is_known else ([], "")


def _count_tests(payload: dict, commands: list[_Command]) -> None:
    """Count a failing test run, or a passing one, for the branch that it was about."""
    runners, target_cwd = _tested(commands)
    if not runners:
        return
    error = payload.get("error")
    if error:
        m = re.search(r"exit (?:status|code) (\d+)", error) if isinstance(error, str) else None
        code = int(m.group(1)) if m else 0
        # pytest exits with 2 to 5 when it was interrupted, was called wrongly or found no tests.
        if code in _NO_VERDICT or ("pytest" in runners and code != 1):
            return
    cb = _breaker()
    ctx = _context(cb, target_cwd)
    # Only a branch with a slice takes part. Anywhere else a hook leaves no trace.
    if ctx is None or not ctx["branch"] or _inspect(cb, ctx)["slice"] is None:
        return
    cb.record_hook_test_result(
        ctx["git_common_dir"], ctx["branch"], ctx["worktree_root"], is_red=bool(error), lock_timeout=LOCK_TIMEOUT
    )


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
    cb = _breaker()
    ctx = _session_context(cb, payload, _cwd(payload))
    if ctx is None or not cb.has_swarm_state(ctx["git_common_dir"]):
        return {}
    gitdir, branch = ctx["git_common_dir"], ctx["branch"]
    _settle(cb, ctx)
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

_EVENTS = {"pre-tool-use": pre_tool_use, "post-tool-use": post_tool_use, "pre-invocation": pre_invocation}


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
