from __future__ import annotations
# Claude Code as a reviewer: a new session for each run, that can read the snapshot and do nothing else. What it did is
# taken from its events, not from what it says about itself.

import json
import os
import re
import stat
import tempfile
import unicodedata

from ahoo_swarm import backends, config, proc, schema
from ahoo_swarm.backends import LaunchSpec, Probe, ReadResult, RunRequest, ViewIndex
from ahoo_swarm.base import SwarmError, parse_json

TOOLS = ("Read", "Grep", "Glob")
# What says where each of them looks: a place, and a pattern for the names below it.
PLACES = {"Read": ("file_path", None), "Grep": ("path", "glob"), "Glob": ("path", "pattern")}
# A pattern that may lead out of its place, also by one of its alternatives: {..,x}/*. One from the root or a home always counts.
ESCAPING = re.compile(r"(?:\A|[{(,|])[/~]|(?:\A|[/{(,|])\.\.(?:[/}),|]|\Z)")
SESSION = re.compile(r"\A[A-Za-z0-9_-]+\Z")
SPILLED = re.compile(r"\A[A-Za-z0-9_-]+\.(?:txt|json)\Z")  # a result that was too long for the model, as Claude Code names its file
# What the model gets in place of such a result. The path is in the second line, which has these very words and no others; behind the
# empty one after it comes the result itself, where a file of the snapshot may say whatever it likes.
PERSISTED = re.compile(r"\A<persisted-output>\r?\nOutput too large \([^)\r\n]+\)\. Full output saved to: ([^\r\n]+)")
ALLOWED = frozenset(TOOLS + ("StructuredOutput",))
AUTH_FACTS = ("loggedIn", "authMethod", "apiProvider", "subscriptionType")  # the rest names the account
# How it signs in, over which gateway or cloud, and who pays for it. That is the user's own affair, and goes along as it is.
PREFIXES = ("ANTHROPIC_", "CLAUDE_CODE_", "AWS_", "GOOGLE_", "CLOUD_ML_", "CLOUDSDK_", "AZURE_")
# What would make a reviewer think less than it is asked to, or tie it to the window in which somebody works.
CAPS = frozenset(("MAX_THINKING_TOKENS", "CLAUDE_CODE_DISABLE_THINKING", "CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING",
                  "CLAUDE_CODE_EFFORT_LEVEL", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT"))
# The program and its settings are found by the environment alone: what was checked about them has to hold for the child.
FOUND_BY = frozenset(("PATH", "HOME", "CLAUDE_CONFIG_DIR"))
# No other model may step in without a word, and nothing that another session has learned.
FIXED = dict.fromkeys(("CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK", "CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK", "CLAUDE_CODE_DISABLE_AUTO_MEMORY"), "1")
NUMBERED = re.compile(r"\s*(\d+)(?:\u2192|\t)")
OPAQUE = re.compile(r"arn:aws[\w-]*:bedrock:(?!.*claude-)")  # an inference profile, whose name does not say what it runs
# Published Anthropic/Bedrock/Vertex Claude model IDs (custom Foundry/gateway deployments stay exact).
ALIAS = re.compile(r"\A(opus|sonnet|haiku|fable)(?:\[1m\])?\Z")
BEDROCK = re.compile(r"\A(?:[a-z0-9_.-]+/)*(?:arn:aws[\w-]*:bedrock:[^/]+/)?(?:[a-z]{2,6}(?:-[a-z0-9]+)?\.)?anthropic\.(claude-[a-z0-9.-]+?)(?:-v\d+(?::\d+)?)?(?:\[1m\])?\Z")
GATEWAY = re.compile(r"\A(?:[a-z0-9_.-]+/)*(?:anthropic|vertex_ai)/(?=claude-)")  # how a gateway names whose model it passes on, or from where
CLAUDE_ID = re.compile(r"\A(claude-(?:opus|sonnet|haiku|fable|[0-9])[a-z0-9.-]*?)(?:-\d{8}|@(?:default|\d{8}))?(?:\[1m\])?\Z")
DOTTED = re.compile(r"\Aclaude-(?:(?:opus|sonnet|haiku|fable)-\d+\.\d+|\d+\.\d+-(?:opus|sonnet|haiku))\Z")  # the version of a published one, as gateways write it
LIMITED = re.compile(r"rate.?limit|usage limit|hit your .*limit|overloaded", re.IGNORECASE)
PROBE_SECONDS, USAGE_SECONDS, USAGE_LINE = 12.0, 10.0, 4 * 1024 * 1024
AUTOCOMPACT_TOKENS = "900k"  # left to itself it compacts a window of 1M before it is half full, which takes minutes and evicts the cache
ADVERTISES_AUTOCOMPACT = re.compile(rb"(?m)^[ \t]{0,4}(?:-[A-Za-z0-9],[ \t]*)?--autocompact(?:[ \t]*[=<\[]|,[ \t]*-[A-Za-z0-9]|[ \t]{2,}|[ \t]*$)")  # as an option of its own, not within a sentence
_AUTOCOMPACT: dict = {}  # (path, time, size) of a build: whether its --help names that flag
WINDOWS = ("five_hour", "seven_day")
# The names of a receipt, and those of the API.
TOKENS = {"input_tokens": "input_tokens", "output_tokens": "output_tokens",
          "cache_read_tokens": "cache_read_input_tokens", "cache_creation_tokens": "cache_creation_input_tokens"}


def child_env() -> dict:
    """Claude Code puts the variables of its settings over the environment, so they do that here too."""
    own = {key: value for key, value in config.claude_env(os.environ).items() if key not in FOUND_BY}
    return dict({key: value for key, value in backends.child_env(PREFIXES, own).items() if key not in CAPS}, **FIXED)


def autocompact_argv(binary: str, env: dict | None = None) -> list:
    """What lets a session fill its window before it is compacted, or nothing for a build whose --help does not name the flag: that one
    would refuse to start with it. Each build is asked until it has answered once. One that fails, or is too late, goes without this time."""
    try:
        found = os.stat(binary)
        key = (binary, found.st_mtime_ns, found.st_size)
        if key not in _AUTOCOMPACT:
            with tempfile.TemporaryDirectory(prefix="ahoo-swarm-probe-") as folder:
                code, out, _ = proc.capture([binary, "--help"], folder, env or child_env(), timeout=PROBE_SECONDS)
            if code != 0:  # also None, when it did not end in time
                return []
            _AUTOCOMPACT[key] = bool(ADVERTISES_AUTOCOMPACT.search(out))
    except OSError:
        return []
    return ["--autocompact", AUTOCOMPACT_TOKENS] if _AUTOCOMPACT[key] else []


def normalize(model: str) -> str:
    """Canonical Claude model name for known Anthropic/Bedrock/Vertex/gateway forms; custom deployment names stay exact."""
    alias = ALIAS.match(model)
    if alias:
        return alias.group(1)
    bedrock = BEDROCK.match(model)
    name = bedrock.group(1) if bedrock else GATEWAY.sub("", model)
    match = CLAUDE_ID.match(name)
    found = match.group(1) if match else model
    return found.replace(".", "-") if DOTTED.match(found) else found


def is_same_model(asked: str, seen: str) -> bool:
    """Whether the model that answered is the one that was asked for. An alias such as opus stands for its family, and no other name does."""
    if asked == seen:  # a deployment of Foundry has whatever name the user gave it
        return True
    wanted, got = normalize(asked), normalize(seen)
    if OPAQUE.match(asked):  # the receipt has both names, and more than that nobody can compare
        return got.startswith("claude-")
    return wanted == got or (bool(ALIAS.match(asked)) and got.startswith("claude-%s-" % wanted))


def _plain(path: str) -> str:
    """A path without the prefix that a Mac puts before its temporary directories."""
    path = os.path.normpath(path)
    return path[len("/private"):] if path.startswith(("/private/var/", "/private/tmp/")) else path


def _expanded(path: str) -> str:
    """A path as a tool takes it. No snapshot has a ~ at its top."""
    return os.path.expanduser(path) if path.split("/")[0] == "~" else path


def _inside(path, root: str) -> str | None:
    """The path below the snapshot that a tool was given, "" for the snapshot itself, or None when it leads elsewhere."""
    if not isinstance(path, str) or not path:
        return None
    full, top = _plain(os.path.join(root, _expanded(path))), _plain(root)
    return unicodedata.normalize("NFC", full[len(top) + 1:]) if (full + "/").startswith(top + "/") else None


def _settings_dir() -> str:
    """Where Claude Code keeps what is its own, by the environment that it is given. Without a slash at the end, behind which a link
    would not show as one."""
    return os.path.normpath(config.claude_dir(os.environ))


def _names(path: str) -> set:
    """What a path is called, with one slash behind it, also for /: as it is given, and where its links lead. In one form for all that
    a Mac takes for the same name."""
    names = [path]
    try:
        names += [os.path.realpath(path), os.path.realpath(os.path.normpath(path))]  # a tool may take a/link/.. for a
    except ValueError:
        pass  # with a NUL in it, it is the name of nothing
    return {unicodedata.normalize("NFC", _plain(name)).casefold().rstrip("/") + "/" for name in names}


def _projects_names() -> set:
    """What projects/ of Claude Code is called, where the files of all sessions are."""
    return _names(os.path.join(_settings_dir(), "projects"))


def _in_settings_projects(place, root: str) -> bool:
    """Whether a place is projects/ of Claude Code or lies in it. That is never a part of the snapshot or the worktree, also when the
    settings lie there."""
    if not isinstance(place, str) or not place:
        return False
    tops = _projects_names()
    return any(name.startswith(top) for name in _names(os.path.join(root, _expanded(place))) for top in tops)


def _holds_settings_projects(place, root: str) -> bool:
    """Whether projects/ of Claude Code is a place or lies below it, so that a search there comes upon what any session was given.
    Without a place that is `root`, where a search begins when it names none."""
    target = root if not isinstance(place, str) or not place else os.path.join(root, _expanded(place))
    tops = _projects_names()
    return any(top.startswith(name) for name in _names(target) for top in tops)


def check_settings_root(root: str) -> None:
    """Stop before Claude Code runs in a directory that has its projects/ in it, or that lies in there itself: every search of the whole
    would be a violation, or whatever it looks at, and that would show only after the run was paid for."""
    if _holds_settings_projects(None, root) or _in_settings_projects(root, root):
        raise SwarmError("config_invalid", "projects/ of Claude Code (in CLAUDE_CONFIG_DIR, or else in HOME/.claude) and the working directory "
                         "lie one inside the other; move CLAUDE_CONFIG_DIR outside the repository, or the repository out of projects/")


def _slug(root: str) -> str:
    """The name below projects/ that Claude Code gives to the directory in which it runs."""
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(root))


def _match_project_parts(parts: list, slug: str, session_id: str | None, any_session: bool, transcript: bool) -> bool:
    if transcript:
        return isinstance(session_id, str) and bool(SESSION.match(session_id)) and parts == [slug, session_id + ".jsonl"]
    return (len(parts) == 4 and parts[::2] == [slug, "tool-results"] and bool(SPILLED.match(parts[3]))
            and bool(SESSION.match(parts[1])) and (any_session or parts[1] == session_id))


def _spill_chain(place: str, session_id: str | None, root: str, *, any_session: bool = False, transcript: bool = False) -> list | None:
    """Every step down to a spilled tool result or persisted session transcript in `root`, or None."""
    place, folder = _expanded(place), _settings_dir()
    if not os.path.isabs(place) or ".." in place.split("/"):
        return None
    top, full = _plain(os.path.join(folder, "projects")), _plain(place)
    parts = full[len(top) + 1:].split("/") if full.startswith(top + "/") else []
    if not _match_project_parts(parts, _slug(root), session_id, any_session, transcript):
        return None
    chain = [folder, os.path.join(folder, "projects")]  # from the settings, and never from the path that the model gave
    for part in parts:
        chain.append(os.path.join(chain[-1], part))
    return chain


def _own_output(place: str, session_id: str | None, root: str, announced=frozenset(), *, any_session: bool = True, transcript: bool = False) -> bool:
    """Whether a place is a file of this session (spilled result, or own persisted transcript) with no link on the way to it."""
    chain = _spill_chain(place, session_id, root, any_session=any_session, transcript=transcript)
    is_announced = not transcript and chain is not None and chain[-1] in announced
    if not is_announced and _spill_chain(place, session_id, root, transcript=transcript) is None:
        return False
    for depth, step in enumerate(chain):
        try:
            mode = os.lstat(step).st_mode
        except FileNotFoundError:
            return is_announced and depth > 0
        except OSError:
            return False
        if not (stat.S_ISREG(mode) if step == chain[-1] else stat.S_ISDIR(mode)):
            return False
        if depth and os.path.realpath(step) != os.path.join(os.path.realpath(chain[depth - 1]), os.path.basename(step)):
            return False
    return True


def _leads_out(pattern: str, place: str, root: str) -> bool:
    """Whether a pattern may bring back what lies outside of the snapshot, by its own words or by a link that it names."""
    plain = pattern.replace("\\", "")
    named = os.path.join(place, re.split(r"[*?\[{(]", plain, maxsplit=1)[0])  # before any wildcard
    return bool(ESCAPING.search(plain)) or _in_settings_projects(named, root) or _holds_settings_projects(os.path.dirname(named), root)


def _own_place(name: str, place: str, pattern: str, root: str, session_id: str | None, announced, any_session: bool) -> bool:
    if name == "Read" and _own_output(place, session_id, root, announced, any_session=any_session):
        return True
    return (not any_session and name in ("Read", "Grep") and not (pattern and ESCAPING.search(pattern.replace("\\", "")))
            and _own_output(place, session_id, root, any_session=False, transcript=True))


def _stray(name: str, given: dict, root: str, session_id: str | None = None, announced=frozenset(), *, any_session: bool = True) -> str | None:
    """What a tool was given that leads out of the snapshot, its place or its pattern, or None."""
    place, pattern = (value if isinstance(value, str) else "" for value in map(given.get, PLACES.get(name, (None, None))))
    if name in ("Grep", "Glob") and _holds_settings_projects(place, root):
        return place or pattern or root
    if place and (_in_settings_projects(place, root) or _inside(place, root) is None):
        return None if _own_place(name, place, pattern, root, session_id, announced, any_session) else place
    return pattern if pattern and _leads_out(pattern, place, root) else None


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    blocks = content if isinstance(content, list) else []
    return "\n".join(b["text"] for b in blocks if isinstance(b, dict) and isinstance(b.get("text"), str))


class _Spills:
    """The files in which Claude Code says that it put results of this session. Without persistence they lie below an id that no event
    names, and are gone when the process ends, so that what it said at the time is all that shows whose they were."""

    def __init__(self):
        self.paths: set = set()
        self.calls: set = set()  # the ids of what the session itself has asked for

    def asked(self, tool_use_id) -> None:
        if isinstance(tool_use_id, str) and tool_use_id:
            self.calls.add(tool_use_id)

    def told(self, session_id: str | None, event: dict, block: dict, root: str, *, any_session: bool = True) -> None:
        """Take note of a file, when the result of a call of this very session names it in its head. A file of the worktree can come back
        in the same words: where sessions are kept, `any_session` has to be off, or it would open what another session was given."""
        if not session_id or event.get("session_id") != session_id:  # to the letter: one with a blank around it is another one
            return
        if block.get("type") != "tool_result" or block.get("is_error") or block.get("tool_use_id") not in self.calls:
            return
        head = PERSISTED.match(_text_of(block.get("content")))
        chain = _spill_chain(head.group(1), session_id, root, any_session=any_session) if head else None
        if chain:
            self.paths.add(chain[-1])


def _is_count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _tokens(usage) -> dict:
    """The tokens that a message or a result names, or nothing when it names none."""
    given = usage if isinstance(usage, dict) else {}
    found = {name: given[key] for name, key in TOKENS.items() if _is_count(given.get(key)) and given[key] >= 0}
    return dict(dict.fromkeys(TOKENS, 0), **found) if found else {}


def _lines_in(content: str) -> int:
    """How many lines a text has. The line end of the last one begins no other."""
    return content.count("\n") + (not content.endswith("\n") and content != "")


def _returned(event: dict, block: dict) -> tuple | None:
    """(first, last) of the lines that a Read gave back. What cannot be told counts as nothing."""
    detail = event.get("tool_use_result")
    file = detail.get("file") if isinstance(detail, dict) else None
    if isinstance(file, dict) and _is_count(file.get("startLine")) and _is_count(file.get("numLines")):
        count = file["numLines"]
        if isinstance(file.get("content"), str):
            count = min(count, _lines_in(file["content"]))
        return (file["startLine"], file["startLine"] + count - 1) if file["startLine"] >= 1 and count >= 1 else None
    # The numbers have to follow one another: whatever comes after the file has none.
    first = last = None
    for line in _text_of(block.get("content")).split("\n"):
        match = NUMBERED.match(line)
        number = int(match.group(1)) if match else None
        if number is None or (last is not None and number != last + 1):
            break
        first, last = first if first is not None else number, number
    return (first, last) if first else None


def merge(ranges: list) -> list:
    """Ranges of lines in order, those that touch as one."""
    out: list = []
    for first, last in sorted(ranges):
        if out and first <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], last)
        else:
            out.append([first, last])
    return out


class _Stream:
    """What the events of one run add up to."""

    def __init__(self, view: ViewIndex):
        self.view = view
        self.init: dict | None = None
        self.session_id: str | None = None  # the first that is named; none that comes later replaces it
        self.results: list = []
        self.models: set = set()
        self.tools: set = set()
        self.asked: dict = {}  # tool_use id: path below the snapshot
        self.outside: dict = {}  # tool_use id: tool and path or pattern, when that leads out of the snapshot
        self.escaped: list = []  # those of them that were not refused
        self.spills = _Spills()
        self.read: set = set()  # the paths of which something came back, also of a file without a line
        self.ranges: dict = {}
        self.turns: dict = {}  # id of a message, or a number for one without: its tokens

    def add(self, raw: bytes) -> None:
        try:
            event = parse_json(raw)
        except ValueError:
            return  # a line that was cut, or a note for people
        if not isinstance(event, dict):
            return
        kind, session = event.get("type"), event.get("session_id")
        if self.session_id is None and isinstance(session, str) and session.strip():
            self.session_id = session  # to the letter: one with a blank around it is another one
        if kind == "system" and event.get("subtype") == "init" and self.init is None:
            self.init = event
        elif kind == "result":
            self.results.append(event)
        elif kind in ("assistant", "user") and isinstance(event.get("message"), dict):
            blocks = event["message"].get("content")
            blocks = [block for block in blocks if isinstance(block, dict)] if isinstance(blocks, list) else []
            (self._assistant if kind == "assistant" else self._user)(event, blocks)

    def _assistant(self, event: dict, blocks: list) -> None:
        model = event["message"].get("model")
        # Claude Code itself speaks as <synthetic>, for example about an error. A blank name is kept as "": it names nobody.
        if event.get("parent_tool_use_id") is None and isinstance(model, str) and model != "<synthetic>":
            self.models.add(model.strip())
        if model != "<synthetic>":
            self._count(event["message"])
        for block in blocks:
            if block.get("type") != "tool_use":
                continue
            name = str(block.get("name"))
            self.tools.add(name)
            self.spills.asked(block.get("id"))
            given = block["input"] if isinstance(block.get("input"), dict) else {}
            stray = _stray(name, given, self.view.root, session_id=self.session_id, announced=self.spills.paths)
            path = _inside(given.get("file_path"), self.view.root)
            if stray:
                self.outside[block.get("id")] = "%s %s" % (name, stray)
            elif name == "Read" and path and not _in_settings_projects(given["file_path"], self.view.root):
                self.asked[block.get("id")] = path

    def _count(self, message: dict) -> None:
        """Each block of a message comes as an event of its own, with the tokens of the whole message as far as it was."""
        name, tokens = message.get("id"), _tokens(message.get("usage"))
        before = self.turns.setdefault(name if isinstance(name, str) and name else len(self.turns), {})
        before.update({key: max(count, before.get(key, 0)) for key, count in tokens.items()})

    def usage(self) -> dict | None:
        """What the run has used, by its result. A run that was ended has none, or an empty one: then the messages that came
        until then say the least that it was, so that what it cost does not go unseen."""
        result = self.results[0] if len(self.results) == 1 else {}
        told, turns = _tokens(result.get("usage")), result.get("num_turns")
        heard = [tokens for tokens in self.turns.values() if tokens]
        if any(told.values()) or (told and not heard):
            return dict(told, num_turns=turns if _is_count(turns) and turns >= 0 else len(self.turns), cost_estimated_from_partial=False)
        if not heard:
            return None
        return dict({name: sum(tokens[name] for tokens in heard) for name in TOKENS}, num_turns=len(self.turns), cost_estimated_from_partial=True)

    def _user(self, event: dict, blocks: list) -> None:
        results = [block for block in blocks if block.get("type") == "tool_result"]
        for block in results:
            self.spills.told(self.session_id, event, block, self.view.root)
            path, outside =(asked.pop(block.get("tool_use_id"), None) for asked in (self.asked, self.outside))
            if outside and not block.get("is_error"):
                self.escaped.append(outside)
            if path is None or block.get("is_error"):
                continue
            self.read.add(path)
            # The detail belongs to the event: with several results in one it says nothing about each.
            found = _returned(event if len(results) == 1 else {}, block)
            if found:
                self.ranges.setdefault(path, []).append(found)

    def has_all(self, path: str, lines: int | None) -> bool:
        """Whether every line of a file came back. One without any has to be opened all the same."""
        path = unicodedata.normalize("NFC", path)
        if not lines:
            return lines == 0 and path in self.read
        return any(first <= 1 and last >= lines for first, last in merge(self.ranges.get(path, [])))

    def is_read(self, change: backends.ViewChange) -> bool:
        if change.patch and self.has_all(change.patch, change.patch_lines):
            return True
        if change.mode_changed:
            return False
        head = self.has_all("files/" + change.path, change.head_lines)
        base = self.has_all("base/" + change.path, change.base_lines)
        return {"A": head, "D": base}.get(change.status, head and base)

    def isolation(self) -> list:
        """What the session could do or did that a reviewer must not."""
        if self.init is None:
            return ["the session did not say which tools it has"]
        given = self.init.get("tools")
        tools = {str(tool) for tool in given} if isinstance(given, list) else {"unknown"}
        found = ["it had the tool %s" % tool for tool in sorted((tools | self.tools) - ALLOWED)]
        found += ["it had MCP servers"] if self.init.get("mcp_servers") else []
        return found + (["it looked outside of the snapshot: %s" % ", ".join(self.escaped[:5])] if self.escaped else [])


def _failure(result: dict) -> tuple | None:
    """(code, text) for a result that is no answer. What nobody knows is an error of the API."""
    subtype, text = str(result.get("subtype")), str(result.get("result") or result.get("errors") or "")[:500]
    if result.get("stop_reason") == "refusal":
        return "refused_by_model", "the model refused"
    if subtype == "error_max_budget_usd":
        return "budget_exhausted", "the run reached its budget"
    if subtype == "error_max_structured_output_retries":
        return "schema_invalid", "the model did not give an answer of the right form"
    if subtype == "success" and not result.get("is_error"):
        return None
    limited = result.get("api_error_status") in (429, 529) or LIMITED.search(text)
    return "rate_limited" if limited else "api_error", "claude ended with %s: %s" % (subtype, text)


class ClaudeBackend:
    name, family, roles = "claude", "claude", ("review",)
    read_evidence, read_boundary = "tool_exact", "snapshot"

    def _binary(self) -> str:
        found = proc.find_binary("claude")
        if not found:
            raise SwarmError("backend_missing", "there is no claude in an absolute entry of PATH")
        return found

    def probe(self, tmpdir: str) -> Probe:
        """The version, and what it says about its login. That is for people to read: whether it may work shows when it does. Costs nothing."""
        binary, env = self._binary(), child_env()
        code, out, _ = proc.capture([binary, "--version"], tmpdir, env, timeout=PROBE_SECONDS)
        version = re.search(rb"\d+\.\d+\.\d+", out)
        if code != 0 or not version:
            raise SwarmError("backend_missing", "claude --version does not work")
        _, out, _ = proc.capture([binary, "auth", "status", "--json"], tmpdir, env, timeout=PROBE_SECONDS)
        try:
            status = parse_json(out)
        except ValueError:
            status = None
        facts = {key: status[key] for key in AUTH_FACTS if key in status} if isinstance(status, dict) else {}
        return Probe(version.group(0).decode("ascii"), facts)

    def launch(self, request: RunRequest) -> LaunchSpec:
        """Never --resume: a review that remembers is not blind. The prompt goes to stdin, so ps does not show it."""
        check_settings_root(request.view)
        binary, env = self._binary(), child_env()
        form = {key: value for key, value in request.report_schema.items() if key != "$schema"}
        argv = [
            binary, "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence",
            "--json-schema", json.dumps(form, separators=(",", ":")),
            "--restricted", "--safe-mode", "--strict-mcp-config", "--tools", ",".join(TOOLS),
            "--permission-mode", "dontAsk", "--permission-prompts", "none", *autocompact_argv(binary, env),
        ]
        for flag, value in (("--model", request.model), ("--effort", request.effort)):
            argv += [flag, value] if value else []
        argv += ["--max-budget-usd", "%g" % request.max_usd] if request.max_usd is not None else []
        return LaunchSpec(argv, env, request.view, request.prompt.encode("utf-8"))

    def read(self, lines, view: ViewIndex, request: RunRequest) -> ReadResult:
        seen = _Stream(view)
        for line in lines:
            seen.add(line)
        out = ReadResult(coverage=backends.coverage_of(view.changed, seen.is_read), usage=seen.usage())
        out.reads = [{"path": path, "ranges": merge(seen.ranges.get(path, []))} for path in sorted(seen.read)]
        out.model = (next(iter(seen.models)) or None) if len(seen.models) == 1 else None
        effort = (seen.init or {}).get("effort")
        out.effort = effort if isinstance(effort, str) else None
        self._judge(seen, view, request, out)
        return out

    def _judge(self, seen: _Stream, view: ViewIndex, request: RunRequest, out: ReadResult) -> None:
        """Say everything that keeps the answer from counting. A report of the right form is kept all the same."""
        if len(seen.results) != 1:
            out.problems.append(("no_result", "the stream holds %d results instead of one" % len(seen.results)))
            return
        result = seen.results[0]
        cost = result.get("total_cost_usd")
        out.cost_usd = cost if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
        out.problems.extend(("isolation_violation", text) for text in seen.isolation())
        failure = _failure(result)
        if failure:
            out.problems.append(failure)
            return
        report = result.get("structured_output")
        if not isinstance(report, dict):
            out.problems.append(("no_result", "the result holds no report"))
            return
        wrong = schema.check(report, "report.schema.json")
        if wrong:
            out.problems.append(("schema_invalid", "; ".join(wrong[:5])))
            return
        out.report = report
        self._compare(seen, view, request, out)

    def _compare(self, seen: _Stream, view: ViewIndex, request: RunRequest, out: ReadResult) -> None:
        """Whether the answer is about this snapshot, from the model that was asked, and after it had read everything."""
        if out.report["view_token"] != view.token:
            out.problems.append(("token_mismatch", "the report is not about this snapshot"))
        if out.model is None:
            out.problems.append(("model_unconfirmed", "the stream does not name one model: %s" % sorted(seen.models)))
        elif request.model and not is_same_model(request.model, out.model):
            out.problems.append(("model_mismatch", "asked for %s, but %s answered" % (request.model, out.model)))
        if request.effort_chosen and request.effort and out.effort and request.effort != out.effort:
            out.problems.append(("effort_mismatch", "asked for %s, but it ran with %s" % (request.effort, out.effort)))
        if out.coverage["unread"]:
            out.problems.append(("unread_files", "never read whole: %s" % ", ".join(out.coverage["unread"])))

    def usage(self, tmpdir: str) -> dict:
        """How much of the quota is used, in percent. Sends no message, so it costs nothing; raises when it cannot tell."""
        argv = [
            self._binary(), "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--no-session-persistence", "--restricted", "--safe-mode", "--strict-mcp-config", "--tools", "",
        ]
        turns = [(json.dumps({"type": "control_request", "request_id": name, "request": {"subtype": name}}).encode("ascii"),
                  lambda line, name=name: _answers(line, name)) for name in ("initialize", "get_usage")]
        answer = parse_json(proc.converse(argv, tmpdir, child_env(), turns, USAGE_SECONDS, USAGE_LINE)[-1])
        found = {name: used for name, used in ((name, _used(answer, name)) for name in WINDOWS) if used is not None}
        if not found:
            raise SwarmError("api_error", "the answer has another form than expected")
        return found


def _answers(line: bytes, name: str) -> bool:
    try:
        event = parse_json(line)
    except ValueError:
        return False
    response = event.get("response") if isinstance(event, dict) and event.get("type") == "control_response" else None
    if not isinstance(response, dict) or response.get("request_id") != name:
        return False
    if response.get("subtype") != "success":
        raise SwarmError("api_error", "claude does not answer %s" % name)
    return True


def _used(value, name: str):
    """The share that is used of a window, wherever in the answer it stands."""
    if isinstance(value, dict):
        window = value.get(name)
        for key in ("utilization", "used_percentage", "percent_used") if isinstance(window, dict) else ():
            if isinstance(window.get(key), (int, float)):
                return window[key]
    inner = value.values() if isinstance(value, dict) else value if isinstance(value, list) else ()
    return next((used for used in (_used(one, name) for one in inner) if used is not None), None)


backends.register(ClaudeBackend())
