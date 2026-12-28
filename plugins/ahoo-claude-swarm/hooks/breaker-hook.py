#!/usr/bin/env python3
"""Antigravity lifecycle hooks of the circuit breaker and the T3/T4 routing guard.

breaker-hook.sh starts this with the event as its argument and the payload on stdin:
  pre-tool-use     refuse edits and commands that an open breaker or an unrouted T3/T4 slice forbids
  post-tool-use    count failing test runs on a branch that has a slice
  pre-invocation   tell the model what is open, once per turn and again after every change; who coordinates
                   gets one line about the other branches, only when that changes

This is the second layer. claude-run.sh and ship-gate.sh decide for themselves before they pay or push, so
whatever this hook cannot read, parse or judge is allowed: it prints `{}` and exits with 0. For the same
reason it never answers `allow`, which would skip the permission prompt of the user.

Standard library only (Python 3.9+), and runs under `python3 -B -I -S`.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True  # before circuit-breaker.py is loaded: never leave __pycache__ in the plugin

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

_breaker_module = None


def _breaker():
    """circuit-breaker.py as a module. Loaded late: many calls are answered without it."""
    global _breaker_module
    if _breaker_module is None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("circuit_breaker", os.path.join(SCRIPTS, "circuit-breaker.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _breaker_module = module
    return _breaker_module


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
    return None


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
_NAME_RE = re.compile(r"\$(?:([A-Za-z_]\w*)|\{([A-Za-z_]\w*)\})")
_MARKED_VAR_RE = re.compile("([%s%s])" % (_VAR, _QUOTED_VAR) + _NAME_RE.pattern)

_KEYWORDS = ("{", "!", "if", "then", "elif", "else", "while", "until", "do")
_MAX_DEPTH = 4


class _Malformed(ValueError):
    """The command line cannot be parsed, so nothing is said about it."""


def _is_literal(value: str) -> bool:
    return bool(value) and "$" not in value and "`" not in value


def _join(directory: str, path: str) -> str:
    return os.path.normpath(os.path.join(directory, os.path.expanduser(path)))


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
    if text.startswith("$((", i):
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


def _behind_heredocs(text: str, i: int, pending: list) -> int:
    """The index behind the bodies of the here-documents that were announced on the line before `i`."""
    for delimiter, strips_tabs in pending:
        line = None
        while line != delimiter:
            if i >= len(text):
                raise _Malformed("unclosed here-document")
            end = text.find("\n", i)
            end = len(text) if end < 0 else end
            line = text[i:end].rstrip("\r")
            line = line.lstrip("\t") if strips_tabs else line
            i = end + 1
    return min(i, len(text))


def _scan(text: str, i: int, nested: bool, scripts: list, depth: int = 0) -> tuple[str, int]:
    """Rewrite shell text so that shlex can split it: (rewritten text, index behind it).

    Operators and redirections become marked words, which quoted ones cannot be mistaken for. Comments,
    line continuations and here-documents disappear, and substitutions become a reference into `scripts`.
    With `nested` the text ends at the parenthesis that closes the substitution it is in.
    """
    if depth > 20:
        raise _Malformed("nested too deeply")
    out: list[str] = []
    heredocs: list[tuple[str, bool]] = []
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

        fd = None if in_word else _REDIRECT_FD_RE.match(text, i)
        redirect = _REDIRECT_RE.match(text, fd.end() if fd else i)
        if redirect:
            i = redirect.end()
            in_word = False
            if redirect.group() in ("<<", "<<-"):
                word = _HEREDOC_WORD_RE.match(text, i)
                if not word:
                    raise _Malformed("here-document without a delimiter")
                delimiter = re.sub(r"""\\(.)|['"]""", lambda m: m.group(1) or "", word.group(1))
                heredocs.append((delimiter, redirect.group() == "<<-"))
                i = word.end()
                out.append(" ")
            else:
                out.append(" %s " % _REDIRECT)
            continue
        operator = _OPERATOR_RE.match(text, i)
        if operator:
            i = operator.end()
            in_word = False
            parens += {"(": 1, ")": -1}.get(c, 0)
            out.append(" %s%s " % (_OP, ";" if c == "\n" else operator.group()))
            if c == "\n" and heredocs:
                i, heredocs = _behind_heredocs(text, i, heredocs), []
            continue
        out.append(c)
        in_word = not c.isspace()
        i += 1
    if quoted or nested or heredocs:
        raise _Malformed("unclosed quote, substitution or here-document")
    return "".join(out), i


class _Command:
    """A simple command, with the directory and the environment that the commands before it have left."""

    __slots__ = ("argv", "env", "variables", "cwd", "sure", "before", "after", "keyword", "nested")

    def __init__(self, argv, env, variables, cwd, sure, before="", after="", keyword=False, nested=False) -> None:
        self.argv, self.env = argv, env  # `env` holds only what the command line itself sets
        self.variables = variables  # those of the shell, which only `eval` still sees
        self.cwd, self.sure = cwd, sure  # not sure after `cd "$DIR"`: `cwd` is then the last one known
        self.before, self.after = before, after  # the operators around it
        self.keyword, self.nested = keyword, nested  # behind `if`, `!` and the like; in a substitution

    def but(self, argv: list, env: dict | None = None, cwd: str | None = None) -> "_Command":
        env, cwd = self.env if env is None else env, self.cwd if cwd is None else cwd
        return _Command(argv, env, self.variables, cwd, self.sure, self.before, self.after, self.keyword, self.nested)

    @property
    def program(self) -> str:
        return os.path.basename(self.argv[0]) if self.argv else ""


class _State:
    """What `cd` and `export` change for the commands behind them."""

    def __init__(self, cwd: str, sure: bool, env: dict, variables: dict) -> None:
        self.cwd, self.sure, self.env, self.variables = cwd, sure, env, variables

    def copy(self) -> "_State":
        return _State(self.cwd, self.sure, dict(self.env), dict(self.variables))

    def expand(self, word: str) -> str:
        """Put in the variables that the command line itself has set. All others stay as they are written."""

        def value(m) -> str:
            name = m.group(2) or m.group(3)
            known = self.variables.get(name, self.env.get(name, "$"))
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
        elif argv[0] in ("cd", "pushd"):
            targets = [a for a in argv[1:] if a not in ("-L", "-P", "-e", "-@", "--")]
            target = targets[0] if targets else "~"
            if target == "-" or not _is_literal(target):
                self.sure = False
            else:
                self.cwd = _join(self.cwd, target)
                self.sure = self.sure or os.path.isabs(os.path.expanduser(target))
        elif argv[0] == "popd":
            self.sure = False
        elif argv[0] in ("export", "declare", "typeset", "readonly", "local"):
            for word in argv[1:]:
                m = _ASSIGNMENT_RE.match(word)
                if m:
                    self.variables[m.group(1)] = m.group(2)
                name = m.group(1) if m else word
                if argv[0] == "export" and name in self.variables:
                    self.env[name] = self.variables[name]
        elif argv[0] == "unset":
            for word in argv[1:]:
                self.env.pop(word, None)
                self.variables.pop(word, None)


def _parse(
    text: str, cwd: str, sure: bool = True, env: dict | None = None, variables: dict | None = None
) -> list[_Command]:
    """The simple commands of a command line in order; raises ValueError when it cannot be parsed."""
    scripts: list[str] = []
    clean = _scan(_MARKS_RE.sub("", text), 0, False, scripts)[0]
    commands: list[_Command] = []
    _collect(clean, scripts, _State(cwd, sure, dict(env or {}), dict(variables or {})), False, commands)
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
            _collect(scripts[int(ref)], scripts, state.copy(), True, commands)
    plain, skip = [], False
    for word in words:
        if skip or word == _REDIRECT:
            skip = word == _REDIRECT  # and with it the word behind, which is the file
        else:
            plain.append(word)
    start = 0
    while start < len(plain) and plain[start] in _KEYWORDS:
        start += 1
    keyword, assigned = start > 0, {}
    while start < len(plain):
        m = _ASSIGNMENT_RE.match(plain[start])
        if not m:
            break
        assigned[m.group(1)] = state.expand(m.group(2))
        start += 1
    argv = [part for word in plain[start:] for part in state.words(word)]
    env, variables = dict(state.env, **assigned), dict(state.variables)
    commands.append(_Command(argv, env, variables, state.cwd, state.sure, before, after, keyword, nested))
    if before != "||":  # in `cd DIR || exit` the first one is assumed to have worked
        state.apply(argv, assigned)


def _options(args: list, short: str = "", long: tuple = ()) -> tuple[list, list]:
    """Split off the leading options: ([(name, value)], the rest). `short` and `long` are those with a value."""
    found, i = [], 0
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        arg = args[i]
        i += 1
        if arg == "--":
            break
        if arg.startswith("--"):
            name, eq, value = arg.partition("=")
            if not eq and name in long:
                value = args[i] if i < len(args) else ""
                i += 1
            found.append((name, value))
            continue
        for n, letter in enumerate(arg[1:], 2):
            if letter in short:
                value = arg[n:]
                if not value:
                    value = args[i] if i < len(args) else ""
                    i += 1
                found.append(("-" + letter, value))
                break
            found.append(("-" + letter, ""))
    return found, args[i:]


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
}


def _unwrap(cmd: _Command) -> _Command:
    """The command behind `env`, `sudo`, `timeout` and the like."""
    while cmd.argv:
        program, args = cmd.program, cmd.argv[1:]
        if program in ("env", "sudo"):
            opts, rest = _options(args, *_WRAPPERS[program])
            env, cwd = dict(cmd.env), cmd.cwd
            for name, value in opts:
                if name in ("-C", "-D", "--chdir") and _is_literal(value) and (program, name) != ("sudo", "-C"):
                    cwd = _join(cwd, value)
                elif program == "sudo":
                    continue
                elif name in ("-i", "--ignore-environment"):
                    env = {}
                elif name in ("-u", "--unset"):
                    env.pop(value, None)
                elif name in ("-S", "--split-string"):
                    rest = value.split() + rest
            while rest and _ASSIGNMENT_RE.match(rest[0]):
                name, _, value = rest[0].partition("=")
                env[name] = value
                rest = rest[1:]
            cmd = cmd.but(rest, env, cwd)
        elif program in _WRAPPERS:
            opts, rest = _options(args, *_WRAPPERS[program])
            if program == "command" and any(name in ("-v", "-V") for name, _ in opts):
                rest = []  # only asks where it is
            cmd = cmd.but(rest)
        elif program in ("timeout", "gtimeout"):
            cmd = cmd.but(_options(args, "ks", ("--kill-after", "--signal"))[1][1:])
        else:
            break
    return cmd


def _executed(cmd: _Command, depth: int = 0) -> list[_Command]:
    """What a command runs in the end, also behind an interpreter: `bash -c '...'`, `python3 script.py`."""
    cmd = _unwrap(cmd)

    def script(text: str, variables: dict | None = None) -> list[_Command]:
        inner = _parse(text, cmd.cwd, cmd.sure, cmd.env, variables) if depth < _MAX_DEPTH else []
        return [found for c in inner for found in _executed(c, depth + 1)]

    if cmd.program == "eval":
        return script(" ".join(_options(cmd.argv[1:])[1]), cmd.variables)
    if cmd.program in ("bash", "sh", "zsh", "dash"):
        opts, rest = _options(cmd.argv[1:], "oO", ("--rcfile", "--init-file"))
        names = {name for name, _ in opts}
        if "-c" in names:
            return script(rest[0]) if rest else []
        # `-n` only checks the syntax, and `-s` reads the script from elsewhere.
        return [] if names & {"-n", "-s"} else [cmd.but(rest)]
    if _is_python(cmd.program):
        opts, rest = _options(cmd.argv[1:], "WXcm")
        return [cmd] if any(name in ("-c", "-m") for name, _ in opts) else [cmd.but(rest)]
    return [cmd]


def _is_python(program: str) -> bool:
    return re.match(r"python(?:3(?:\.\d+)?)?\Z", program) is not None


# --------------------------------------------------------------------------------------------------
# PreToolUse
# --------------------------------------------------------------------------------------------------


def _decision(kind: str, reason: str) -> dict:
    return {"decision": kind, "reason": reason}


def pre_tool_use(payload: dict) -> dict:
    name, args = _tool_call(payload)
    if name in ("edit_file", "write_file"):
        return _pre_edit(payload, args)
    if name == "swarm":
        return _pre_swarm(payload, args)
    if name == "run_command":
        return _pre_command(payload, args)
    return {}


def _pre_edit(payload: dict, args: dict) -> dict:
    target = _text(args, "Path", "path", "TargetFile", "target_file", "file_path")
    if not target:
        return {}
    target = _join(_cwd(payload, args), target)
    cb = _breaker()
    ctx = _context(cb, target)
    if ctx is None or not cb.has_swarm_state(ctx["git_common_dir"]):
        return {}
    gitdir, root = ctx["git_common_dir"], ctx["worktree_root"]
    artifacts = _text(payload, "artifactDirectoryPath") or None
    # Prompts, slices, receipts and artifacts are how one gets out of an open breaker.
    for private in {gitdir, ctx["git_dir"]}:
        if cb.classify_path(target, root, private, artifacts)[1] in ("gitdir", "artifact_dir", "outside_worktree"):
            return {}

    info = _inspect(cb, ctx)
    # The breaker of the repository is about the Claude CLI, and says nothing against an edit.
    breaker = _blocking_breaker(cb, gitdir, info, with_repo=False)
    if breaker is not None:
        return _decision("deny", cb.format_breaker_directive(breaker))
    if info["routing_required"]:
        tests = (info["slice"] or {}).get("test_paths")
        if cb.classify_path(target, root, gitdir, artifacts, tests)[0]:
            # From now on, lowering the tier in the slice file does not help any more.
            cb.record_guard_touch(gitdir, ctx["branch"], info["slice"], lock_timeout=LOCK_TIMEOUT)
            return _decision("deny", cb.format_routing_directive(info))
    return {}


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
    line = _text(args, "CommandLine", "commandLine", "command")
    if not any(word in line for word in ("claude", "push", "ship", "circuit-breaker")):
        return {}
    worst: dict = {}
    for cmd in [found for c in _parse(line, _cwd(payload, args)) for found in _executed(c)]:
        judge = _JUDGES.get(cmd.program)
        found = judge(cmd) if judge else {}
        if found and DECISION_RANK[found["decision"]] > DECISION_RANK.get(worst.get("decision"), 0):
            worst = found
    return worst


def _judge_circuit_breaker(cmd: _Command) -> dict:
    if next((a for a in cmd.argv[1:] if not a.startswith("-")), "") != "override":
        return {}
    return _decision(
        "force_ask",
        "circuit-breaker.py override waives a circuit breaker or the T3/T4 routing guard. "
        "Only the user can decide that, so it requires explicit confirmation.",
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


def _push_arguments(args: list) -> tuple[list, list]:
    """(names of the options, remote and refspecs) of `git push`, which takes options behind the refspecs as well."""
    names, words = [], []
    while args:
        opts, args = _options(args, "o", ("--repo", "--receive-pack", "--exec", "--push-option", "--recurse-submodules"))
        names += [name for name, _ in opts]
        words += args[:1]
        args = args[1:]
    return names, words


def _pushed(args: list, current: str) -> tuple[list, bool, bool]:
    """(branches that a push reads or writes, whether it pushes all of them, whether some cannot be told)."""
    names, words = _push_arguments(args)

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


def _judge_git(cmd: _Command) -> dict:
    opts, rest = _options(
        cmd.argv[1:],
        "Cc",
        ("--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix", "--attr-source"),
    )
    if rest[:1] != ["push"]:
        return {}
    cb = _breaker()
    ctx = _git_context(cb, cmd, opts)
    if ctx is None:
        return {}
    gitdir = ctx["git_common_dir"]
    branches, everything, unknown = _pushed(rest[1:], ctx["branch"])
    breaker = next(filter(None, (_branch_breaker(cb, ctx, branch) for branch in branches)), None)
    hint = ""
    if breaker is None and (everything or unknown):
        blocking = (b for b in cb.list_open_breakers(gitdir) if b["level"] == "block" and not b["corrupt"])
        breaker = next(blocking, None)
        hint = "" if everything else "\nIf the push is for another branch, name that one literally: a hook cannot expand it."
    if breaker is not None:
        return _decision("deny", cb.format_breaker_directive(breaker) + hint)
    marker = os.path.join(gitdir, "collab", "main-broken.json")
    if not os.path.isfile(marker) or cmd.env.get("AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX") == "1":
        return {}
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
    program, args = os.path.basename(argv[0]) if argv else "", argv[1:]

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
        module = dict(_options(args, "WXcm")[0]).get("-m", "")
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
    name, args = _tool_call(payload)
    line = _text(args, "CommandLine", "commandLine", "command")
    if name != "run_command" or not line:
        return {}
    commands = [c for c in _parse(line, _cwd(payload, args)) if not c.nested]
    if not commands:
        return {}
    # The error is that of the whole line: it tells about the tests only when nothing else could have failed.
    last = commands.pop()
    if last.keyword or not last.sure or last.before in ("|", "|&", "||") or last.after in ("|", "|&", "&"):
        return {}
    if any(c.keyword or (c.argv and c.argv[0] not in _PRELUDE) for c in commands):
        return {}
    last = _unwrap(last)
    runner = _runs_tests(last.argv)
    if not runner or not os.path.isdir(last.cwd):  # without the directory it was the `cd` that failed
        return {}
    error = payload.get("error")
    if error:
        m = re.search(r"exit (?:status|code) (\d+)", error) if isinstance(error, str) else None
        code = int(m.group(1)) if m else 0
        # pytest exits with 2 to 5 when it was interrupted, was called wrongly or found no tests.
        if code in _NO_VERDICT or (runner == "pytest" and code != 1):
            return {}
    cb = _breaker()
    ctx = _context(cb, last.cwd)
    # Only a branch with a slice takes part. Anywhere else a hook leaves no trace.
    if ctx is None or not ctx["branch"] or _inspect(cb, ctx)["slice"] is None:
        return {}
    cb.record_hook_test_result(
        ctx["git_common_dir"], ctx["branch"], ctx["worktree_root"], is_red=bool(error), lock_timeout=LOCK_TIMEOUT
    )
    return {}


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


def _origin_head(gitdir: str) -> str:
    """The full name of the ref that origin/HEAD points to, as git tells it, or "" when it does not in time."""
    import subprocess

    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX")}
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
    """What the slice of this branch waits for: a design (T4), then an implement run (T3 and T4)."""
    if active.get("stage") == "architect_routing":
        names = (_scope_label("branch:" + branch), _token(active["slice_id"]), _token(active["tier"]))
        return [
            "CIRCUIT_BREAKER_GUARD scope=%s rule=architect_routing required_action=architect slice=%s tier=%s" % names,
            "Now: this T4 slice has no design yet. Neither edit its production code nor start an implement run.",
            "Next: " + _run_command("architect", ("-B", branch), ("-S", active["slice_id"])),
        ]
    return [
        "CIRCUIT_BREAKER_GUARD scope=%s rule=tier_routing required_action=implement slice=%s tier=%s"
        % (_scope_label("branch:" + branch), _token(active["slice_id"]), _token(active["tier"])),
        "Now: do not edit the production code of this T3/T4 slice yourself. It comes from one implement run. Write the "
        "prompt for that, and add tests or docs if they help.",
        "Next: " + _run_command("implement", ("-B", branch), ("-S", active["slice_id"])),
    ]


def pre_invocation(payload: dict) -> dict:
    cb = _breaker()
    ctx = _session_context(cb, payload, _cwd(payload))
    if ctx is None or not cb.has_swarm_state(ctx["git_common_dir"]):
        return {}
    gitdir, branch = ctx["git_common_dir"], ctx["branch"]
    scope = _inspect(cb, ctx)
    found = cb.list_open_breakers(gitdir)
    # The branch, and the slice that is active on it, which may have a breaker of its own.
    own_keys = {scope["scope_key"]}
    own_files = {scope["breaker_file"], (scope["breaker"] or {}).get("breaker_file")}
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
        text = "CIRCUIT BREAKER CLEARED, T3/T4 ROUTING SATISFIED scope=%s: breaker cleared and routing satisfied."
    elif prev.get("had_breaker"):
        text = "CIRCUIT BREAKER CLEARED scope=%s: what was reported open here is cleared."
    else:
        text = "T3/T4 ROUTING SATISFIED scope=%s: routing satisfied, production code may be edited again."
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
        sys.stderr.write("breaker-hook: allowed, because of %s: %s\n" % (type(exc).__name__, str(exc)[:200]))
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
