from __future__ import annotations
# The MCP server behind the dashboard in Antigravity (`cli/mcp_server.py`): JSON-RPC 2.0 over stdio, one message in each line. It reads and shows, and
# does nothing else: it writes no file, no receipt, no lock and no setting, and asks no backend.

import contextlib
import json
import os
import sys
import threading
import time
from typing import Callable

from cofleet import base, config, dashboard, gitio, receipts, runs
from cofleet.base import SwarmError

PROTOCOLS, USUAL_PROTOCOL = ("2025-11-25", "2025-06-18", "2024-11-05"), "2025-06-18"
UI_URI, UI_MIME = "ui://cofleet/dashboard-v1.html", "text/html;profile=mcp-app"
UI_PATH, MAX_UI = os.path.join(base.CLI_DIR, "ui", "dashboard.html"), 10 * 1024 * 1024
UI_META = {"ui": {"prefersBorder": False}}
FRESH_SEC = 2.0  # for so long a finished reading answers whoever asks for the same
NO_JSON, NO_REQUEST, NO_METHOD, BAD_PARAMS, INTERNAL = -32700, -32600, -32601, -32602, -32603  # of JSON-RPC
TYPES = {"string": str, "boolean": bool}
ARGUMENTS = {
    "cwd": {"type": "string", "description": "A directory in the repository. Without it the one counts in which this server was started."},
    "base": {"type": "string", "description": "The target branch. Without it that of origin counts."},
    "redact": {"type": "boolean", "description": "Show hashes in the place of names, and leave texts out."},
    "force": {"type": "boolean", "description": "Read anew, however fresh the last reading is."},
}
APP_ONLY = {"ui": {"visibility": ["app"]}}


class Refused(Exception):
    """Why a request gets an error of JSON-RPC in the place of a result."""

    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _tool(name: str, title: str, description: str, names: tuple, meta: dict) -> dict:
    return {
        "name": name, "title": title, "description": description, "_meta": meta,
        "inputSchema": {"type": "object", "properties": {key: ARGUMENTS[key] for key in names}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
    }


TOOLS = (
    _tool("open_dashboard", "Open the CoFleet dashboard", "Open the CoFleet dashboard of a repository in the side pane: what waits for a decision, the lanes "
          "with their runs and next steps, open findings, gates and spend. It only reads.", ("cwd", "base", "redact"),
          {"ui": {"resourceUri": UI_URI},
           "com.google.antigravity/ui": {"entrypoints": [{"type": "aux_pane", "title": "CoFleet", "hideFloatingComposer": True}]}}),
    _tool("show_summary", "Show a CoFleet summary", "Show a small card in the chat with how the CoFleet lanes of a repository stand: decisions, active runs, "
          "lanes, open blockers and the gate pass rate. It only reads.", ("cwd", "base", "redact"), {"ui": {"resourceUri": UI_URI}}),
    _tool("read_live", "Read the live runs", "The runs that go on, for the dashboard, which asks every few seconds.", ("cwd", "redact"), APP_ONLY),
    _tool("read_dashboard", "Read the dashboard", "All that the dashboard shows, read anew for it.", ("cwd", "base", "redact", "force"), APP_ONLY),
)


# What the tools are given, and what they say


def _arguments(given, known: dict) -> dict:
    """The arguments of a call, None for each that is not there. One that nobody knows is refused: a misspelled `redact` must not show what it was
    to hide."""
    if not isinstance(given, dict):
        raise SwarmError("usage", "the arguments of a tool are an object")
    wrong = [name for name, value in given.items() if name not in known or not (value is None or isinstance(value, TYPES[known[name]["type"]]))]
    if wrong:
        raise SwarmError("usage", "this tool takes no such argument, or not of this type: %s" % ", ".join(wrong)[:200])
    return {name: given.get(name) for name in known}


def _newest_ns_in(folder: str) -> int | None:
    """When the last receipt was written in a repo state folder, by file names alone."""
    folders = (os.path.join(folder, "receipts"), os.path.join(folder, "ship-receipts"))
    names = [name for sub in folders for name in receipts._listed(sub) if name.endswith(".json")]
    return max((int(name[:20]) for name in names if name[:20].isdecimal()), default=None)


def _tracked_repos() -> list:
    """Tracked git repositories known to CoFleet on this computer, newest activity first. Strictly read-only; one unreadable repo never fails the rest."""
    repos_dir, candidates = os.path.join(base.state_root(), "repos"), []
    with contextlib.suppress(OSError, SwarmError):
        for name in receipts._listed(repos_dir):
            with contextlib.suppress(OSError, SwarmError, ValueError):
                folder = os.path.join(repos_dir, name)
                hint = runs.root_hint(folder)
                if not hint:
                    continue
                code, out, _ = gitio.attempt(hint, "rev-parse", "--show-toplevel")
                top = os.path.realpath(gitio.text(out).rstrip("\r\n")) if code == 0 and out.rstrip(b"\r\n") else ""
                if not top or not os.path.isdir(top):
                    continue
                at = _newest_ns_in(folder) or 0
                for sub in (folder, os.path.join(folder, "align"), os.path.join(folder, "runs")):
                    with contextlib.suppress(OSError):
                        at = max(at, os.stat(sub).st_mtime_ns)
                candidates.append((at, {"id": name, "name": os.path.basename(top), "cwd": top}))
    found, seen = [], set()
    for _, row in sorted(candidates, key=lambda pair: (-pair[0], pair[1]["name"], pair[1]["id"])):
        if row["cwd"] not in seen:
            seen.add(row["cwd"])
            found.append(row)
    return found


def _folder(given: str | None, remembered: str | None = None) -> tuple:
    """(resolved directory, whether it is a confirmed git repo fallback). Empty cwd is refused."""
    if given is not None:
        if not os.path.isdir(given):
            raise SwarmError("usage", "cwd takes a directory that is there, and not %r" % given)
        return os.path.realpath(given), False
    if remembered is not None and os.path.isdir(remembered):
        return remembered, True
    here = os.path.realpath(os.getcwd())
    code, _, err = gitio.attempt(here, "rev-parse", "--git-dir")
    if code == 0:
        return here, True
    if code is not None and b"not a git repository" in err.lower():
        tracked = _tracked_repos()
        if tracked:
            return tracked[0]["cwd"], True
    return here, False


def _said(text: str, data: dict) -> dict:
    return {"content": [{"type": "text", "text": base.printable(text)}], "structuredContent": data}


def _failed(error: Exception) -> dict:
    """What a tool says when it could not read. Of an error that is not ours only the place is told, for its text may quote what was read."""
    code, message = "internal", str(error)
    if isinstance(error, SwarmError):
        code = error.code
    else:
        last = error.__traceback__
        while last.tb_next:
            last = last.tb_next
        why = " (%s)" % error.strerror if isinstance(error, OSError) else ""
        message = "%s%s in %s:%d" % (type(error).__name__, why, os.path.basename(last.tb_frame.f_code.co_filename), last.tb_lineno)
    return dict(_said("error[%s]: %s" % (code, message), {"error": code, "message": base.printable(message)}), isError=True)


# What the payloads of `dashboard` do not say


def _newest_ns(store: receipts.Store) -> int | None:
    """When the last receipt was written, by the names of the files alone. A waiver or a PR that was shipped is news too, and no run tells of these."""
    return _newest_ns_in(store.folder)


def _percentile(ordered: list, percent: int) -> int | None:
    """By the nearest rank, as `retro` has it."""
    return ordered[max(0, -(-percent * len(ordered) // 100) - 1)] if ordered else None


def _evidence(store: receipts.Store) -> dict:
    """How the gates went and how often the user has let something go. Only a gate that gave an answer says how long one takes."""
    ledger = store.load()
    gates = [receipt["body"] for receipt in ledger.of("gate")]
    timed = sorted(body["duration_ms"] for body in gates if body["outcome"] in ("passed", "failed"))
    return {
        "gate_runs": len(gates), "gate_passed": sum(1 for body in gates if body["outcome"] == "passed"),
        "gate_ms_p50": _percentile(timed, 50), "gate_ms_p95": _percentile(timed, 95), "waivers": len(ledger.of("waiver")),
    }


# Reading once for all who ask


class _Flight:
    """A reading that goes on, for everybody who wants the same."""

    def __init__(self):
        self.done, self.found, self.error = threading.Event(), None, SwarmError("internal", "the reading has ended early")


class Snapshots:
    """The last finished reading for each key, and never more than one that goes on. Whoever asks meanwhile waits for that one, also with `force`, so that
    calls of git do not pile up. One that has failed is not kept."""

    def __init__(self, read: Callable):
        self.read, self.lock, self.last, self.flights = read, threading.Lock(), {}, {}

    def get(self, key: tuple, force: bool = False) -> dict:
        with self.lock:
            at, found = self.last.get(key, (None, None))
            if not force and at is not None and time.monotonic() - at < FRESH_SEC:
                return found
            flight = self.flights.get(key)
            is_first = flight is None
            if is_first:
                flight = self.flights[key] = _Flight()
        if is_first:
            self._fly(key, flight)
        flight.done.wait()
        if flight.error is not None:
            raise flight.error
        return flight.found

    def _fly(self, key: tuple, flight: _Flight) -> None:
        try:
            flight.found, flight.error = self.read(*key), None
        except Exception as error:
            flight.error = error
        finally:
            with self.lock:
                now = time.monotonic()
                self.last = {name: one for name, one in self.last.items() if name != key and now - one[0] < FRESH_SEC}  # what is older answers nobody
                if flight.error is None:
                    self.last[key] = (now, flight.found)
                del self.flights[key]
            flight.done.set()


# The server


def _initialize(params: dict) -> dict:
    asked = params.get("protocolVersion")
    return {
        "protocolVersion": asked if asked in PROTOCOLS else USUAL_PROTOCOL,
        "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False}},
        "serverInfo": {"name": "cofleet-dashboard", "version": base.cli_version()},
    }


def _list_resources(_: dict) -> dict:
    return {"resources": [{"uri": UI_URI, "name": "CoFleet Dashboard", "mimeType": UI_MIME, "_meta": UI_META}]}


def _read_resource(params: dict) -> dict:
    if params.get("uri") != UI_URI:
        raise Refused(BAD_PARAMS, "there is no such resource; the only one is %s" % UI_URI)
    with open(UI_PATH, "rb") as handle:
        page = handle.read(MAX_UI + 1)
    if len(page) > MAX_UI:
        raise Refused(INTERNAL, "the page is larger than %d bytes" % MAX_UI)
    return {"contents": [{"uri": UI_URI, "mimeType": UI_MIME, "text": page.decode("utf-8"), "_meta": UI_META}]}


class Server:
    def __init__(self, out):
        self.out, self.lock, self.threads = out, threading.Lock(), []
        self.stores: dict = {}  # {directory: its receipts}
        self.default_cwd: str | None = None
        self.snapshots = Snapshots(self._examine)
        self.methods = {
            "initialize": _initialize, "ping": lambda _: {}, "resources/list": _list_resources, "resources/read": _read_resource,
            "tools/list": lambda _: {"tools": list(TOOLS)}, "tools/call": self.call,
        }
        self.tools = {
            "open_dashboard": lambda args: self._board(args, view="pane"), "show_summary": lambda args: self._board(args, view="card"),
            "read_live": self._live, "read_dashboard": self._board,
        }

    # The tools

    def call(self, params: dict) -> dict:
        name, given = params.get("name"), params.get("arguments")
        tool = next((one for one in TOOLS if one["name"] == name), None)
        if tool is None:
            raise Refused(NO_METHOD, "there is no such tool")
        given = {} if given is None else given
        try:
            with dashboard.hidden(isinstance(given, dict) and given.get("redact") not in (None, False)):  # what is wrong with a call may name something too
                return self.tools[name](_arguments(given, tool["inputSchema"]["properties"]))
        except Exception as error:
            return _failed(error)

    def _place(self, folder: str) -> tuple:
        """(the repository of a directory, its receipts, the settings). Only git knows which repository that is, so the receipts are remembered."""
        settings = config.load_user_config()
        repo = gitio.open_repo(folder)
        store = self.stores[folder] = receipts.Store(gitio.repo_id(repo, settings["host_aliases"])[0])
        return repo, store, settings

    def _examine(self, folder: str, base_ref: str | None, redact: bool) -> dict:
        repo, store, settings = self._place(folder)
        newest = _newest_ns(store)  # before the rest, so that what is written meanwhile is still news at the next look
        payload = dashboard.examine(repo, store, settings, base_ref, redact)
        return {"dashboard": payload, "evidence": dict(_evidence(store), newest_receipt_ns=newest)}

    def _resolve_folder(self, given: str | None) -> str:
        """Resolve `cwd`, remembering the first confirmed git default when omitted so repeated polls never spawn git or switch repos mid-session."""
        if given is not None:
            return _folder(given)[0]
        with self.lock:
            remembered = self.default_cwd
        resolved, is_git = _folder(None, remembered)
        if remembered is None and is_git:
            with self.lock:
                self.default_cwd = self.default_cwd or resolved
        return resolved

    def _board(self, args: dict, view: str | None = None) -> dict:
        folder, base_ref, redact = self._resolve_folder(args["cwd"]), args["base"] or None, bool(args["redact"])
        found = self.snapshots.get((folder, base_ref, redact), bool(args.get("force")))
        repos = [] if redact else _tracked_repos()
        where = {"cwd": None, "base": None, "repos": []} if redact else {"cwd": folder, "base": base_ref, "repos": repos}  # both may name what was to be hidden
        return _said(dashboard.render(found["dashboard"]), dict({"view": view} if view else {}, **where, **found))

    def _live(self, args: dict) -> dict:
        """It is asked every few seconds, so it calls no git: only the first look at a directory has to find out which repository that is."""
        folder = self._resolve_folder(args["cwd"])
        store = self.stores.get(folder) or self._place(folder)[1]
        newest = _newest_ns(store)
        payload = dashboard.live(store, redact=bool(args["redact"]))
        return _said(dashboard.render(payload), dict(payload, newest_receipt_ns=newest))

    # The messages

    def send(self, message: dict) -> None:
        # A name that is no UTF-8 comes out with a "?" in it, because a strict reader would refuse the whole line.
        left = memoryview(json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "replace") + b"\n")
        with self.lock:
            try:
                while left:
                    left = left[self.out.write(left):]  # without a buffer, as by -u, a write may take a part of it only
                self.out.flush()
            except (OSError, ValueError):
                pass  # nobody listens any more

    def _refuse(self, code: int, message: str) -> None:
        self.send({"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}})

    def answer(self, message: dict) -> None:
        method, params = self.methods.get(message["method"]), message.get("params")
        params = {} if params is None else params
        try:
            if method is None:
                raise Refused(NO_METHOD, "there is no such method")
            if not isinstance(params, dict):
                raise Refused(BAD_PARAMS, "params is an object")
            said = {"result": method(params)}
        except Refused as error:
            said = {"error": {"code": error.code, "message": str(error)}}
        except Exception as error:
            said = {"error": {"code": INTERNAL, "message": type(error).__name__}}
        self.send(dict({"jsonrpc": "2.0", "id": message["id"]}, **said))

    def take(self, line: bytes) -> None:
        """One message. A tool runs beside the rest, so that a ping or a look at the runs need not wait for git."""
        try:
            message = base.parse_json(line)
        except ValueError:
            return self._refuse(NO_JSON, "this line is no JSON")
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self._refuse(NO_REQUEST, "each line is one message of JSON-RPC 2.0")
        if "method" not in message or "id" not in message:
            return None  # an answer, though nothing was asked, or a notification, which gets none
        if type(message["id"]) not in (str, int) or not isinstance(message["method"], str):
            return self._refuse(NO_REQUEST, "a request has a method, and an id that is a text or a number")
        if message["method"] != "tools/call":
            return self.answer(message)
        self.threads = [one for one in self.threads if one.is_alive()] + [threading.Thread(target=self.answer, args=(message,))]
        return self.threads[-1].start()

    def serve(self, lines) -> None:
        """Until nobody sends any more. What was asked by then is still answered."""
        for line in lines:
            if line.strip():
                self.take(line)
        for thread in self.threads:
            thread.join()


def main() -> int:
    base.cli_version()  # looked up now, before an update of the plugin can change it
    out, sys.stdout = sys.stdout.buffer, sys.stderr  # so that nothing else can get between the messages
    try:
        Server(out).serve(sys.stdin.buffer)
    except KeyboardInterrupt:
        return 130
    return 0
