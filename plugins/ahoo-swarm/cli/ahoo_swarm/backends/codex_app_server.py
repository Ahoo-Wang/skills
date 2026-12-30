from __future__ import annotations
# Optional Codex app-server backend (strictly review-only): per-run stdio JSON-RPC v2 session with read-only sandbox,
# pre-launch isolation overrides, server-request declines, shell-heuristic read tracking, and output secret scanning.

import fnmatch
import json
import os
import queue
import re
import select
import shlex
import subprocess
import time
import unicodedata

from ahoo_swarm import backends, leak, proc, schema
from ahoo_swarm.backends import LaunchSpec, Probe, ReadResult, RunRequest, ViewIndex
from ahoo_swarm.base import SwarmError, cli_version, parse_json, say

PASSED = frozenset((
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TMPDIR", "TZ", "LANG", "LANGUAGE",
    "CODEX_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
))
PROBE_SECONDS, LIVE_SECONDS, UNSUB_SECONDS, EOF_SETTLE = 12.0, 12.0, 2.0, 2.0
FENCED = re.compile(r"\A[^`]*```(?:json)?[ \t]*\n(.*?)\n```[^`]*\Z", re.DOTALL)
LIMITED = re.compile(r"rate.?limit|usage limit|quota|overloaded", re.IGNORECASE)
RATE_LIMIT_ERRORS = frozenset(("usageLimitExceeded", "rateLimitExceeded", "serverOverloaded", "policyCapacityUnavailable", "flexUnavailable"))
BUDGET_ERRORS = frozenset(("sessionBudgetExceeded", "apiKeySpendLimitExceeded", "projectSpendLimitExceeded", "organizationSpendLimitExceeded", "gatewaySpendLimitExceeded"))
REFUSAL_ERRORS = frozenset(("cyberPolicy", "bioPolicy", "misalignmentPolicyViolation"))
WHOLE_READ_CMDS = frozenset(("cat", "nl"))
ISOLATION_ITEMS = {"mcpToolCall": "mcp_tool_call", "mcp_tool_call": "mcp_tool_call", "fileChange": "file_change", "file_change": "file_change", "webSearch": "web_search", "web_search": "web_search"}
DECLINE_RESULTS = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "mcpServer/elicitation/request": {"action": "decline", "content": None},
    "item/permissions/requestApproval": {"permissions": {}},
    "item/tool/requestUserInput": {"answers": {}},
    "item/tool/call": {"success": False, "errorMessage": "Dynamic tool calls are disabled in review mode."},
    "applyPatchApproval": {"decision": "abort"},
    "execCommandApproval": {"decision": "abort"},
}


def child_env(routing) -> dict:
    return dict({k: v for k, v in proc.scrub(os.environ).items() if k in PASSED or k.startswith("LC_")}, **routing.env)


def _inside(path, root: str) -> str | None:
    if not isinstance(path, str) or not path:
        return None
    plain = lambda p: p[len("/private"):] if p.startswith(("/private/var/", "/private/tmp/")) else p
    full, top = plain(os.path.normpath(os.path.join(root, path))), plain(os.path.normpath(root))
    return unicodedata.normalize("NFC", full[len(top) + 1:]) if (full + "/").startswith(top + "/") else None


def _is_readonly_sandbox(sandbox) -> bool:
    if sandbox in ("read-only", "readOnly"):
        return True
    return isinstance(sandbox, dict) and sandbox.get("type") == "readOnly" and sandbox.get("networkAccess") in (None, False)


OFFICIAL_ENDPOINTS = {
    "chatgpt_base_url": frozenset(("https://chatgpt.com/backend-api", "https://chat.openai.com/backend-api")),
    "openai_base_url": frozenset(("https://api.openai.com/v1",)),
}
# What leads the requests of a provider elsewhere, or sends a key or anything else along with them.
DETOURS = ("model_catalog_url", "usage_url", "env_key", "experimental_bearer_token", "auth", "gateway_oauth", "aws", "project_id",
           "location", "credential_file", "query_params", "http_headers", "env_http_headers")


def _is_official_url(key: str, value) -> bool:
    return not isinstance(value, str) or not value.strip() or value.strip().rstrip("/").lower() in OFFICIAL_ENDPOINTS[key]


def _is_official_provider(prov_cfg) -> bool:
    """Whether a provider is OpenAI under another name, as Codex Desktop sets one up: its address, its login, and no detour."""
    return (isinstance(prov_cfg, dict) and _is_official_url("openai_base_url", prov_cfg.get("base_url"))
            and prov_cfg.get("requires_openai_auth") is True and not any(prov_cfg.get(key) for key in DETOURS))


def _provider_name(res) -> str:
    """The provider that the settings name, by which a thread names it too. Only _config_routing_error says whether it may be used."""
    cfg = res.get("config") if isinstance(res, dict) else None
    name = cfg.get("model_provider") if isinstance(cfg, dict) else None
    return (name.strip() if isinstance(name, str) else "") or "openai"


def _config_routing_error(res) -> str | None:
    if not isinstance(res, dict) or not isinstance(res.get("config"), dict):
        return "config/read did not return a config object"
    cfg, provider = res["config"], _provider_name(res)
    providers = cfg.get("model_providers") if isinstance(cfg.get("model_providers"), dict) else {}
    if provider != "openai" and not _is_official_provider(providers.get(provider)):
        return "codex model_provider is %s, not openai" % provider
    for key in ("openai_base_url", "chatgpt_base_url"):
        if not _is_official_url(key, cfg.get(key)):
            return "codex %s overrides the OpenAI endpoint" % key
    openai_cfg = providers.get("openai") if isinstance(providers.get("openai"), dict) else {}
    if not _is_official_url("openai_base_url", openai_cfg.get("base_url")):
        return "codex model_providers.openai.base_url overrides the OpenAI endpoint"
    return None


def _isolation_overrides(config_result: dict, effort: str | None) -> dict:
    cfg = config_result.get("config") if isinstance(config_result, dict) else None
    servers = cfg.get("mcp_servers") if isinstance(cfg, dict) and isinstance(cfg.get("mcp_servers"), dict) else {}
    overrides = {"features.plugins": False, "features.apps": False, "web_search": "disabled"}
    overrides.update({"mcp_servers.%s.enabled" % name: False for name in servers})
    return dict(overrides, model_reasoning_effort=effort) if effort else overrides


def _decline_payload(msg: dict) -> dict:
    result = DECLINE_RESULTS.get(msg.get("method"))
    return {"id": msg["id"], "result": result} if result is not None else {"id": msg["id"], "error": {"code": -32601, "message": "Declined in read-only review mode"}}


def _is_count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _http_status(value) -> int | None:
    if isinstance(value, dict):
        if isinstance(value.get("httpStatusCode"), int):
            return value["httpStatusCode"]
        return next((code for code in (_http_status(v) for v in value.values()) if code is not None), None)
    return None


def _error_code(info, message: str) -> str:
    tag = info if isinstance(info, str) else next(iter(info), None) if isinstance(info, dict) and info else None
    if tag in RATE_LIMIT_ERRORS or _http_status(info) in (429, 529) or LIMITED.search(message):
        return "rate_limited"
    if tag == "unauthorized" or _http_status(info) == 401:
        return "auth_required"
    return "budget_exhausted" if tag in BUDGET_ERRORS else ("refused_by_model" if tag in REFUSAL_ERRORS else "api_error")


def _safe_error_text(text: str) -> str:
    return "<redacted: error message contained a secret>" if leak.scan([("codex-error.txt", text.encode("utf-8", "replace"))]) else text


def _login_status(code: int | None, out: bytes, err: bytes) -> tuple:
    logged_in, lower = code == 0, (out + b"\n" + err).lower()
    if not logged_in:
        return False, "not_logged_in"
    return True, "chatgpt" if b"chatgpt" in lower else ("api" if b"api" in lower else "logged_in")


def _sanitized_account(res) -> dict:
    if not isinstance(res, dict):
        return {}
    acct = res.get("account") if isinstance(res.get("account"), dict) else {}
    out = {k: acct[k] for k in ("type", "planType") if k in acct and acct[k] is not None}
    return dict(out, requiresOpenaiAuth=res["requiresOpenaiAuth"]) if isinstance(res.get("requiresOpenaiAuth"), bool) else out


def _sanitized_rate_limits(res) -> dict:
    rl = res.get("rateLimits") if isinstance(res, dict) and isinstance(res.get("rateLimits"), dict) else None
    if not rl:
        return {}
    out = {k: res[k] for k in ("ordinaryUsageAllowed",) if isinstance(res.get(k), bool)}
    if isinstance(rl.get("planType"), str):
        out["planType"] = rl["planType"]
    for name in ("primary", "secondary"):
        win = rl.get(name)
        if isinstance(win, dict) and isinstance(win.get("usedPercent"), (int, float)):
            out[name] = {"usedPercent": win["usedPercent"], **({"windowDurationMins": win["windowDurationMins"]} if isinstance(win.get("windowDurationMins"), int) else {})}
    return out


def _shell_words(text: str) -> list:
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _match_token(token: str, cwd: str, root: str, known: tuple) -> set:
    rel = _inside(os.path.join(cwd, token), root) if not os.path.isabs(token) else _inside(token, root)
    if not rel:
        return set()
    if any(ch in rel for ch in "*?["):
        return {k for k in known if fnmatch.fnmatchcase(k, rel)}
    return {rel} if rel in known else set()


UNSAFE_SHELL_CHARS = frozenset("|<>()")
SEP_SHELL_CHARS = frozenset(";&\n")
PUNCT_SHELL_CHARS = UNSAFE_SHELL_CHARS | SEP_SHELL_CHARS


def _shell_tokens(text: str) -> list | None:
    try:
        lexer = shlex.shlex(text, posix=True, punctuation_chars="|&;<>\n()")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = ""
        return list(lexer)
    except ValueError:
        return None


def _split_statements(tokens: list) -> list:
    stmts, cur, in_comment = [], [], False
    for tok in tokens:
        if tok and set(tok) <= SEP_SHELL_CHARS:
            if "\n" in tok:
                in_comment = False
            if cur:
                stmts.append(cur)
                cur = []
        elif in_comment:
            continue
        elif tok.startswith("#"):
            in_comment = True
        else:
            cur.append(tok)
    if cur:
        stmts.append(cur)
    return stmts


def _has_unsafe_shell(tokens: list | None) -> bool:
    if tokens is None:
        return True
    return any(
        tok in ("{", "}")
        or (bool(tok) and set(tok) <= PUNCT_SHELL_CHARS and any(c in UNSAFE_SHELL_CHARS for c in tok))
        or tok.endswith(">")
        for tok in tokens
    )


def _unwrap_shell(command: str) -> str:
    toks = _shell_words(command)
    return toks[2] if len(toks) >= 3 and os.path.basename(toks[0]) in ("sh", "bash", "zsh") and toks[1] in ("-c", "-lc") else command


def _cmd_has_unsafe_shell(command: str) -> bool:
    if not isinstance(command, str) or not command:
        return False
    return _has_unsafe_shell(_shell_tokens(_unwrap_shell(command)))


def _shell_reads(command: str, start_cwd: str, root: str, known: tuple) -> set:
    """Whole-file print commands (cat/nl without pipes, redirection, or groups)."""
    if not isinstance(command, str) or not command or not known:
        return set()
    all_tokens = _shell_tokens(_unwrap_shell(command))
    if _has_unsafe_shell(all_tokens):
        return set()
    cwd, found = start_cwd, set()
    for words in _split_statements(all_tokens):
        cmd = os.path.basename(words[0])
        if cmd == "cd" and len(words) >= 2 and not words[1].startswith("-"):
            cwd = os.path.normpath(os.path.join(cwd, words[1]))
        elif cmd in WHOLE_READ_CMDS:
            for word in words[1:]:
                if not word.startswith("-"):
                    found |= _match_token(word, cwd, root, known)
    return found


def _collect_strings(value, out: list) -> None:
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for v in value.values():
            _collect_strings(v, out)
    elif isinstance(value, list):
        for item in value:
            _collect_strings(item, out)


class _RpcSession:
    """One per-run stdio JSON-RPC v2 session with deadline-aware writes, concurrent stderr drain, and teardown."""

    def __init__(self, argv: list, cwd: str, env: dict, log, limits: tuple):
        self.argv, self.cwd, self.env, self.log = argv, cwd, env, log
        self.timeout, self.idle, self.begun = float(limits[0]), float(limits[1]), time.monotonic()
        self.heard, self.tail, self.incoming = [self.begun], proc.Tail(), queue.Queue()
        self.child, self.readers, self.ended, self.protocol_done = None, [], "exit", False

    def start(self) -> None:
        self.child = proc.spawn(self.argv, self.cwd, self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        os.set_blocking(self.child.stdin.fileno(), False)
        lines = proc.Lines(self._on_line)
        self.readers = [
            proc._thread(lambda: (proc._pump(self.child.stdout, lines, self.heard), self.incoming.put(None))),
            proc._thread(proc._pump, self.child.stderr, self.tail, self.heard),
        ]

    def _on_line(self, line: bytes) -> None:
        if self.log is not None:
            self.log.feed(line + b"\n")
        self.incoming.put(line)

    def _expired(self, interrupted, deadline: float | None) -> bool:
        now = time.monotonic()
        if self.protocol_done:
            return (interrupted is not None and interrupted.is_set()) or (deadline is not None and now >= deadline)
        if interrupted and interrupted.is_set():
            self.ended = "interrupted"
        elif now >= self.begun + self.timeout:
            self.ended = "timeout"
        elif now - self.heard[0] >= self.idle:
            self.ended = "idle"
        else:
            return deadline is not None and now >= deadline
        return True

    def send(self, payload: dict, interrupted=None, deadline: float | None = None) -> bool:
        data = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        fd, view = self.child.stdin.fileno(), memoryview(data)
        while view and not self._expired(interrupted, deadline):
            try:
                _, ready, _ = select.select([], [fd], [], 0.1)
                if ready:
                    view = view[os.write(fd, view):]
            except BlockingIOError:
                continue
            except OSError:
                return False
        return not view

    def next_msg(self, interrupted, deadline: float | None = None) -> dict | None:
        limit = deadline if self.protocol_done and deadline is not None else (
            min(self.begun + self.timeout, deadline) if deadline is not None else self.begun + self.timeout
        )
        while not self._expired(interrupted, deadline):
            try:
                raw = self.incoming.get(timeout=min(0.1, max(0.01, limit - time.monotonic())))
            except queue.Empty:
                continue
            if raw is None:
                return None
            try:
                msg = parse_json(raw)
            except ValueError:
                continue
            if isinstance(msg, dict) and "id" in msg and "method" in msg:
                self.send(_decline_payload(msg), interrupted, deadline)
            elif isinstance(msg, dict):
                return msg
        return None

    def call(self, req_id: int, method: str, params: dict, interrupted, deadline: float | None = None) -> dict | None:
        if not self.send({"id": req_id, "method": method, "params": params}, interrupted, deadline):
            return None
        while True:
            msg = self.next_msg(interrupted, deadline)
            if msg is None or msg.get("id") == req_id:
                return msg

    def close(self) -> proc.Result:
        try:
            self.child.stdin.close()
        except OSError:
            pass
        settle = EOF_SETTLE if self.protocol_done else proc.SETTLE
        exited = self.ended == "exit" and proc._wait_for(
            lambda: self.child.poll() is not None and proc._group_is_gone(self.child.pid), settle
        )
        gone = exited or proc.stop_group(self.child)
        drained = proc._wait_for(lambda: not any(r.is_alive() for r in self.readers), proc.DRAIN)
        if self.log is not None:
            self.log.close()
        code = self.child.returncode if self.ended == "exit" and (exited or not self.protocol_done) else None
        return proc.Result(
            exit=code, ended=self.ended, cleanup="confirmed" if gone and drained else "unconfirmed",
            duration_ms=int((time.monotonic() - self.begun) * 1000), stderr=bytes(self.tail.kept),
        )


class _CodexStream:
    """What the NDJSON events of one Codex app-server review run add up to."""

    def __init__(self, view: ViewIndex):
        self.view, self.provider, self.thread_started, self.config_checked = view, "openai", False, False
        self.thread_id = self.turn_id = self.model = self.effort = None
        self.final_answer = self.unphased_message = self.token_usage = self.turn_completed = None
        self.isolation_errors, self.routing_errors, self.rpc_errors, self.rerouted = [], [], [], []
        self.counts = {"mcp_tool_call": 0, "file_change": 0, "web_search": 0}
        self.seen_items, self.read_paths, self.command_count = set(), set(), 0
        self.known_paths = tuple(sorted({
            unicodedata.normalize("NFC", p) for c in view.changed
            for p in (c.patch, "files/" + c.path if c.head_lines is not None else None,
                      "base/" + c.path if c.base_lines is not None else None) if p
        }))

    def add(self, raw: bytes) -> None:
        try:
            msg = parse_json(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if isinstance(msg.get("error"), dict):
            if msg.get("id") in (None, 1, 2, 3, 4):
                self.rpc_errors.append(_safe_error_text(str(msg["error"].get("message") or msg["error"])[:500]))
        elif isinstance(msg.get("result"), dict):
            self._result(msg["result"], msg.get("id"))
        elif isinstance(msg.get("method"), str):
            self._notify(msg["method"], msg.get("params") if isinstance(msg.get("params"), dict) else {})

    def _result(self, res: dict, req_id) -> None:
        if req_id == 2:
            self.config_checked = True
            err, self.provider = _config_routing_error(res), _provider_name(res)
            if err:
                self.routing_errors.append(err)
        elif req_id == 3 or (req_id is None and "thread" in res and "sandbox" in res):
            self._thread_start(res)
        elif "turn" in res and isinstance(res["turn"], dict) and isinstance(res["turn"].get("id"), str):
            self.turn_id = res["turn"]["id"]

    def _thread_start(self, res: dict) -> None:
        self.thread_started = True
        if not _is_readonly_sandbox(res.get("sandbox")):
            self.isolation_errors.append("sandbox is not read-only: %s" % res.get("sandbox"))
        if res.get("approvalPolicy") != "never":
            self.isolation_errors.append("approvalPolicy is %s, not never" % res.get("approvalPolicy"))
        if res.get("modelProvider") not in ("openai", self.provider):
            self.routing_errors.append("codex modelProvider is %s, not openai" % res.get("modelProvider"))
        thread = res.get("thread") if isinstance(res.get("thread"), dict) else {}
        if isinstance(thread.get("id"), str) and thread["id"]:
            self.thread_id = thread["id"]
        self._set_meta(res.get("model") or thread.get("model"), res.get("reasoningEffort") or thread.get("reasoningEffort"))

    def _set_meta(self, model, effort) -> None:
        if isinstance(model, str) and model.strip():
            self.model = model.strip()
        if isinstance(effort, str) and effort.strip():
            self.effort = effort.strip()

    def _matches_scope(self, params: dict, turn_id=None) -> bool:
        tid = params.get("threadId") or (params.get("thread") or {}).get("id")
        if self.thread_id and tid is not None and tid != self.thread_id:
            return False
        cur_turn = turn_id if turn_id is not None else params.get("turnId")
        return not (self.turn_id and cur_turn is not None and cur_turn != self.turn_id)

    def _notify(self, method: str, params: dict) -> None:
        if method == "turn/completed" and isinstance(params.get("turn"), dict):
            if self._matches_scope(params, params["turn"].get("id")):
                self._turn_completed(params["turn"])
            return
        if not self._matches_scope(params):
            return
        if method == "thread/started" and isinstance(params.get("thread"), dict):
            self._set_meta(params["thread"].get("model"), params["thread"].get("reasoningEffort"))
        elif method == "thread/settings/updated":
            self._settings_updated(params.get("threadSettings") if isinstance(params.get("threadSettings"), dict) else {})
        elif method == "model/rerouted":
            self.rerouted.append((params.get("fromModel"), params.get("toModel"), params.get("reason")))
            self._set_meta(params.get("toModel"), None)
        elif method == "thread/tokenUsage/updated":
            self._token_usage(params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else {})
        elif method == "item/completed" and isinstance(params.get("item"), dict):
            self._item(params["item"])

    def _settings_updated(self, settings: dict) -> None:
        self._set_meta(settings.get("model"), settings.get("effort"))
        if settings.get("modelProvider") not in (None, "openai", self.provider):
            self.routing_errors.append("codex modelProvider changed to %s" % settings["modelProvider"])
        if settings.get("sandboxPolicy") is not None and not _is_readonly_sandbox(settings["sandboxPolicy"]):
            self.isolation_errors.append("sandbox changed to non-read-only")
        if settings.get("approvalPolicy") not in (None, "never"):
            self.isolation_errors.append("approvalPolicy changed to %s" % settings["approvalPolicy"])

    def _token_usage(self, usage: dict) -> None:
        bucket = usage.get("total") if isinstance(usage.get("total"), dict) else usage.get("last")
        if not isinstance(bucket, dict):
            return
        inp, outp = bucket.get("inputTokens"), bucket.get("outputTokens")
        if _is_count(inp) and _is_count(outp):
            cr, cc = bucket.get("cachedInputTokens", 0), bucket.get("cacheWriteInputTokens", 0)
            self.token_usage = {
                "input_tokens": inp, "output_tokens": outp,
                "cache_read_tokens": cr if _is_count(cr) else 0, "cache_creation_tokens": cc if _is_count(cc) else 0,
            }

    def _item(self, item: dict) -> None:
        item_id = item.get("id")
        if isinstance(item_id, str):
            if item_id in self.seen_items:
                return
            self.seen_items.add(item_id)
        itype = item.get("type")
        if itype in ISOLATION_ITEMS:
            self.counts[ISOLATION_ITEMS[itype]] += 1
        elif itype in ("commandExecution", "command_execution"):
            self._command_item(item)
        elif itype in ("agentMessage", "agent_message") and isinstance(item.get("text"), str) and item["text"].strip():
            phase = item.get("phase")
            if phase == "final_answer":
                self.final_answer = item["text"]
            elif phase is None:
                self.unphased_message = item["text"]

    def _action_read_path(self, act) -> str | None:
        if not isinstance(act, dict) or act.get("type") != "read":
            return None
        tokens = _shell_tokens(_unwrap_shell(act.get("command") or ""))
        if _has_unsafe_shell(tokens):
            return None
        cmds = [os.path.basename(words[0]) for words in _split_statements(tokens) if words]
        if not cmds or not any(c in WHOLE_READ_CMDS for c in cmds) or any(c not in WHOLE_READ_CMDS and c != "cd" for c in cmds):
            return None
        return _inside(act.get("path"), self.view.root)

    def _command_item(self, item: dict) -> None:
        if item.get("status") != "completed" or item.get("exitCode") not in (0, None):
            return
        self.command_count += 1
        item_cmd = item.get("command") or ""
        item_cwd = item.get("cwd") if isinstance(item.get("cwd"), str) and _inside(item.get("cwd"), self.view.root) is not None else self.view.root
        if not _cmd_has_unsafe_shell(item_cmd):
            for act in item.get("commandActions") if isinstance(item.get("commandActions"), list) else ():
                rel = self._action_read_path(act)
                if rel:
                    self.read_paths.add(rel)
        self.read_paths |= _shell_reads(item_cmd, item_cwd, self.view.root, self.known_paths)

    def _turn_completed(self, turn: dict) -> None:
        self.turn_completed = turn
        for item in turn.get("items") if isinstance(turn.get("items"), list) else ():
            if isinstance(item, dict):
                self._item(item)

    def usage(self) -> dict | None:
        if not self.token_usage:
            return None
        ok = isinstance(self.turn_completed, dict) and self.turn_completed.get("status") == "completed"
        return dict(self.token_usage, num_turns=1, cost_estimated_from_partial=not ok)

    def isolation(self) -> list:
        found = list(self.isolation_errors)
        ran_turn = bool(self.turn_completed or self.command_count or self.unphased_message or self.final_answer)
        if ran_turn and not self.thread_started:
            found.append("thread/start sandbox and approvalPolicy were never confirmed")
        return found + ["codex executed %d %s item(s)" % (n, k) for k, n in self.counts.items() if n > 0]


def _parse_answer(text: str) -> dict | None:
    fenced = FENCED.match(text.strip())
    try:
        value = parse_json(fenced.group(1) if fenced else text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _verified_thread_id(started: dict | None, provider: str) -> str | None:
    res = started.get("result") if isinstance(started, dict) and isinstance(started.get("result"), dict) else None
    if not res or not _is_readonly_sandbox(res.get("sandbox")) or res.get("approvalPolicy") != "never":
        return None
    if res.get("modelProvider") not in ("openai", provider):
        return None
    tid = res["thread"].get("id") if isinstance(res.get("thread"), dict) else None
    return tid if isinstance(tid, str) and tid else None


class CodexAppServerBackend:
    name, family, roles = "codex", "openai", ("review",)
    read_evidence, read_boundary = "shell_heuristic", "machine"

    def _binary(self) -> str:
        found = proc.find_binary("codex")
        if not found:
            raise SwarmError("backend_missing", "there is no codex in an absolute entry of PATH")
        return found

    def probe(self, settings: dict, routing, tmpdir: str, strict: bool = True) -> Probe:
        """Zero-token probe: version, mode-compatible login status, and read-only sandbox check in tmpdir."""
        binary, env = self._binary(), child_env(routing)
        isolated_home = os.path.join(tmpdir, "codex-home")
        os.makedirs(isolated_home, mode=0o700, exist_ok=True)
        isolated_env = dict(env, CODEX_HOME=isolated_home)
        code, out, _ = proc.capture([binary, "--version"], tmpdir, isolated_env, timeout=PROBE_SECONDS)
        version = re.search(rb"\d+\.\d+\.\d+", out)
        if code != 0 or not version:
            raise SwarmError("backend_missing", "codex --version does not work")
        real_home = env.get("CODEX_HOME") or os.path.join(env.get("HOME", ""), ".codex")
        login_env = env if real_home and os.path.isdir(real_home) else isolated_env
        logged_in, login_status = _login_status(*proc.capture([binary, "login", "status"], tmpdir, login_env, timeout=PROBE_SECONDS))
        scode, _, _ = proc.capture([binary, "sandbox", "--", "/usr/bin/true"], tmpdir, isolated_env, timeout=PROBE_SECONDS)
        sandbox = "works" if scode == 0 else "fails"
        mode = settings.get("mode", "signed-in")
        login_ok = (logged_in and login_status != "api") if mode == "signed-in" else bool(routing.env.get("OPENAI_API_KEY"))
        facts = {"logged_in": logged_in, "login_status": login_status, "login_compatible": login_ok, "sandbox": sandbox, "read_boundary": self.read_boundary, "roles": list(self.roles)}
        if strict and not login_ok:
            raise SwarmError("auth_required", "codex is not signed in with ChatGPT; run codex login" if mode == "signed-in" else "OPENAI_API_KEY is required")
        if strict and sandbox != "works":
            raise SwarmError("isolation_violation", "codex sandbox does not work on this computer")
        return Probe(version.group(0).decode("ascii"), facts)

    def live_probe(self, routing, tmpdir: str) -> dict:
        """Zero-token app-server probe: model/list, redacted account/read, and account/rateLimits/read, and as `routing_error`
        why `_handshake` would refuse a review with these settings, when it would."""
        method = "api" if routing.destination == "openai:api" else "chatgpt"
        argv = [self._binary(), "app-server", "--stdio", "--forced-login-method", method]
        session = _RpcSession(argv, tmpdir, child_env(routing), None, (LIVE_SECONDS, LIVE_SECONDS))
        session.start()
        try:
            init = session.call(1, "initialize", {"clientInfo": {"name": "ahoo-swarm", "version": cli_version()}, "capabilities": {"experimentalApi": True}}, None)
            if not init or "error" in init:
                raise SwarmError("api_error", "codex app-server did not answer initialize")
            session.send({"method": "initialized", "params": {}})
            cfg_msg = session.call(2, "config/read", {"cwd": tmpdir}, None)
            models_msg = session.call(3, "model/list", {"includeHidden": False}, None) or {}
            acct_msg = session.call(4, "account/read", {}, None) or {}
            limits_msg = session.call(5, "account/rateLimits/read", {}, None) or {}
            session.protocol_done = True
        finally:
            session.close()
        unanswered = not cfg_msg or "error" in cfg_msg
        routing_error = "codex app-server did not answer config/read" if unanswered else _config_routing_error(cfg_msg.get("result"))
        raw_models = (models_msg.get("result") or {}).get("data") or ()
        models = [m["id"] for m in raw_models if isinstance(m, dict) and isinstance(m.get("id"), str) and not m.get("hidden")]
        found = {"models": models, "account": _sanitized_account(acct_msg.get("result")), "rate_limits": _sanitized_rate_limits(limits_msg.get("result"))}
        return dict(found, routing_error=routing_error) if routing_error else found

    def launch(self, request: RunRequest, settings: dict, routing) -> LaunchSpec:
        if request.max_usd is not None:
            raise SwarmError("usage", "--max-usd is not supported by the codex backend")
        method = "api" if settings.get("mode") == "api" else "chatgpt"
        return LaunchSpec([self._binary(), "app-server", "--stdio", "--forced-login-method", method], child_env(routing), request.view, b"")

    def stream_run(self, spec: LaunchSpec, request: RunRequest, index: ViewIndex, log, limits: tuple) -> proc.Result:
        """Run one isolated review turn over per-run stdio JSON-RPC v2 and tear down the process group cleanly."""
        session = _RpcSession(spec.argv, spec.cwd, spec.env, log, limits)
        with proc._Signals() as interrupted:
            session.start()
            thread_id = None
            try:
                thread_id = self._handshake(session, request, index, interrupted)
                if thread_id:
                    self._run_turn(session, request, thread_id, interrupted)
            finally:
                if thread_id and session.ended == "exit":
                    session.call(5, "thread/unsubscribe", {"threadId": thread_id}, interrupted, deadline=time.monotonic() + UNSUB_SECONDS)
                result = session.close()
        return result

    def _handshake(self, session: _RpcSession, request: RunRequest, index: ViewIndex, interrupted) -> str | None:
        init = session.call(1, "initialize", {"clientInfo": {"name": "ahoo-swarm", "version": cli_version()}, "capabilities": {"experimentalApi": True}}, interrupted)
        if not init or "error" in init:
            return None
        session.send({"method": "initialized", "params": {}}, interrupted)
        cfg = session.call(2, "config/read", {"cwd": index.root}, interrupted)
        if not cfg or "error" in cfg or _config_routing_error(cfg.get("result")):
            return None
        params = {
            "cwd": index.root, "sandbox": "read-only", "approvalPolicy": "never", "approvalsReviewer": "user",
            "ephemeral": True, "config": _isolation_overrides(cfg.get("result") or {}, request.effort), "threadSource": "user",
        }
        if request.model:
            params["model"] = request.model
        return _verified_thread_id(session.call(3, "thread/start", params, interrupted), _provider_name(cfg.get("result")))

    def _run_turn(self, session: _RpcSession, request: RunRequest, thread_id: str, interrupted) -> None:
        form = {key: value for key, value in request.report_schema.items() if key != "$schema"}
        params = {"threadId": thread_id, "input": [{"type": "text", "text": request.prompt}], "outputSchema": form}
        params.update({k: v for k, v in (("model", request.model), ("effort", request.effort)) if v})
        turn_resp = session.call(4, "turn/start", params, interrupted)
        if not turn_resp or "error" in turn_resp:
            return
        turn_id = ((turn_resp.get("result") or {}).get("turn") or {}).get("id")
        while True:
            msg = session.next_msg(interrupted)
            if msg is None:
                return
            p = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            if msg.get("method") == "turn/completed" and p.get("threadId") in (None, thread_id) and (not turn_id or (p.get("turn") or {}).get("id") in (None, turn_id)):
                session.protocol_done = True
                return

    def read(self, lines, view: ViewIndex, request: RunRequest) -> ReadResult:
        seen = _CodexStream(view)
        for line in lines:
            seen.add(line)
        out = ReadResult(model=seen.model, effort=seen.effort, usage=seen.usage(), reads=[{"path": p, "ranges": []} for p in sorted(seen.read_paths)])
        self._judge(seen, view, request, out)
        return out

    def _coverage(self, seen: _CodexStream, view: ViewIndex) -> dict:
        def is_read(change: backends.ViewChange) -> bool:
            if change.patch and unicodedata.normalize("NFC", change.patch) in seen.read_paths:
                return True
            if change.mode_changed:
                return False
            head = unicodedata.normalize("NFC", "files/" + change.path) in seen.read_paths
            base = unicodedata.normalize("NFC", "base/" + change.path) in seen.read_paths
            return {"A": head, "D": base}.get(change.status, head and base)

        return backends.coverage_of(view.changed, is_read)

    def _judge(self, seen: _CodexStream, view: ViewIndex, request: RunRequest, out: ReadResult) -> None:
        out.problems.extend(("routing_conflict", text) for text in seen.routing_errors)
        out.problems.extend(("isolation_violation", text) for text in seen.isolation())
        out.coverage = self._coverage(seen, view)
        if seen.rpc_errors and not seen.turn_completed:
            out.problems.append((_error_code(None, seen.rpc_errors[0]), "codex app-server error: %s" % seen.rpc_errors[0]))
            return
        if not seen.turn_completed:
            if not out.problems:
                out.problems.append(("no_result", "codex did not emit turn/completed"))
            return
        status = seen.turn_completed.get("status")
        if status == "interrupted":
            out.problems.append(("interrupted", "codex turn was interrupted"))
        elif status != "completed":
            err = seen.turn_completed.get("error") if isinstance(seen.turn_completed.get("error"), dict) else {}
            raw_msg = str(err.get("message") or status)[:500]
            out.problems.append((_error_code(err.get("codexErrorInfo"), raw_msg), "codex ended with %s: %s" % (status, _safe_error_text(raw_msg))))
        else:
            self._extract_report(seen, view, request, out)

    def _extract_report(self, seen: _CodexStream, view: ViewIndex, request: RunRequest, out: ReadResult) -> None:
        text = seen.final_answer if seen.final_answer is not None else seen.unphased_message
        if not text:
            out.problems.append(("no_result", "codex returned no final agentMessage"))
            return
        report = _parse_answer(text)
        decoded: list = []
        if report is not None:
            _collect_strings(report, decoded)
        scan_inputs = [("codex-output.json", text.encode("utf-8", "replace"))]
        if decoded:
            scan_inputs.append(("codex-decoded.txt", "\n".join(decoded).encode("utf-8", "replace")))
        hits = leak.scan(scan_inputs)
        if hits:
            secrets = {hit.value for hit in hits if hit.rule != "sensitive_filename"}
            for hit in hits[:20]:
                say("ahoo-swarm: secret in codex output: " + hit.shown(secrets))
            out.problems.append(("isolation_violation", "codex output contained %d secret(s); report discarded" % len(hits)))
            return
        wrong = schema.check(report, "report.schema.json") if report is not None else ["codex final message is not a JSON object"]
        if wrong:
            out.problems.append(("schema_invalid", "; ".join(wrong[:5])))
            return
        out.report = report
        self._compare(view, request, out)

    def _compare(self, view: ViewIndex, request: RunRequest, out: ReadResult) -> None:
        if out.report["view_token"] != view.token:
            out.problems.append(("token_mismatch", "the report is not about this snapshot"))
        if out.model is None:
            out.problems.append(("model_unconfirmed", "codex did not report an observed model"))
        elif request.model and request.model.strip() != out.model.strip():
            out.problems.append(("model_mismatch", "asked for %s, but %s answered" % (request.model, out.model)))
        if request.effort and out.effort and request.effort != out.effort:
            out.problems.append(("effort_mismatch", "asked for %s, but it ran with %s" % (request.effort, out.effort)))
        if out.coverage["unread"]:
            out.problems.append(("unread_files", "never read whole: %s" % ", ".join(out.coverage["unread"])))


backends.register(CodexAppServerBackend())
