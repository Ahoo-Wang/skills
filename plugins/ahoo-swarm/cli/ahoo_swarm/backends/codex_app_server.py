from __future__ import annotations
# Optional Codex app-server backend (strictly review-only): per-run stdio JSON-RPC v2 session with read-only sandbox,
# pre-launch isolation overrides, server-request declines, shell-heuristic read tracking, and output secret scanning.

import json
import os
import queue
import re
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
PROBE_SECONDS, LIVE_SECONDS, UNSUB_SECONDS = 30.0, 20.0, 2.0
FENCED = re.compile(r"\A[^`]*```(?:json)?[ \t]*\n(.*?)\n```[^`]*\Z", re.DOTALL)
LIMITED = re.compile(r"rate.?limit|usage limit|quota|overloaded", re.IGNORECASE)
RATE_LIMIT_ERRORS = frozenset(("usageLimitExceeded", "rateLimitExceeded", "serverOverloaded", "policyCapacityUnavailable", "flexUnavailable"))
BUDGET_ERRORS = frozenset(("sessionBudgetExceeded", "apiKeySpendLimitExceeded", "projectSpendLimitExceeded", "organizationSpendLimitExceeded", "gatewaySpendLimitExceeded"))
REFUSAL_ERRORS = frozenset(("cyberPolicy", "bioPolicy", "misalignmentPolicyViolation"))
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


def _error_code(info, message: str) -> str:
    if info in RATE_LIMIT_ERRORS or LIMITED.search(message):
        return "rate_limited"
    if info == "unauthorized":
        return "auth_required"
    return "budget_exhausted" if info in BUDGET_ERRORS else ("refused_by_model" if info in REFUSAL_ERRORS else "api_error")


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


class _RpcSession:
    """One per-run stdio JSON-RPC v2 session with concurrent stderr drain and process-group teardown."""

    def __init__(self, argv: list, cwd: str, env: dict, log, limits: tuple):
        self.argv, self.cwd, self.env, self.log = argv, cwd, env, log
        self.timeout, self.idle, self.begun = float(limits[0]), float(limits[1]), time.monotonic()
        self.heard, self.tail, self.incoming = [self.begun], proc.Tail(), queue.Queue()
        self.child, self.readers, self.ended = None, [], "exit"

    def start(self) -> None:
        self.child = proc.spawn(self.argv, self.cwd, self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        lines = proc.Lines(self._on_line)
        self.readers = [
            proc._thread(lambda: (proc._pump(self.child.stdout, lines, self.heard), self.incoming.put(None))),
            proc._thread(proc._pump, self.child.stderr, self.tail, self.heard),
        ]

    def _on_line(self, line: bytes) -> None:
        if self.log is not None:
            self.log.feed(line + b"\n")
        self.incoming.put(line)

    def send(self, payload: dict) -> None:
        try:
            self.child.stdin.write((json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"))
            self.child.stdin.flush()
        except OSError:
            pass

    def _expired(self, interrupted, deadline: float | None) -> bool:
        now = time.monotonic()
        if interrupted and interrupted.is_set():
            self.ended = "interrupted"
        elif now >= self.begun + self.timeout:
            self.ended = "timeout"
        elif now - self.heard[0] >= self.idle:
            self.ended = "idle"
        else:
            return deadline is not None and now >= deadline
        return True

    def next_msg(self, interrupted, deadline: float | None = None) -> dict | None:
        limit = min(self.begun + self.timeout, deadline) if deadline is not None else self.begun + self.timeout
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
                self.send(_decline_payload(msg))
            elif isinstance(msg, dict):
                return msg
        return None

    def call(self, req_id: int, method: str, params: dict, interrupted, deadline: float | None = None) -> dict | None:
        self.send({"id": req_id, "method": method, "params": params})
        while True:
            msg = self.next_msg(interrupted, deadline)
            if msg is None or msg.get("id") == req_id:
                return msg

    def close(self) -> proc.Result:
        try:
            self.child.stdin.close()
        except OSError:
            pass
        gone = (self.ended == "exit" and proc._wait_for(
            lambda: self.child.poll() is not None and proc._group_is_gone(self.child.pid), proc.SETTLE
        )) or proc.stop_group(self.child)
        drained = proc._wait_for(lambda: not any(r.is_alive() for r in self.readers), proc.DRAIN)
        if self.log is not None:
            self.log.close()
        return proc.Result(
            exit=self.child.returncode if self.ended == "exit" else None, ended=self.ended,
            cleanup="confirmed" if gone and drained else "unconfirmed",
            duration_ms=int((time.monotonic() - self.begun) * 1000), stderr=bytes(self.tail.kept),
        )


class _CodexStream:
    """What the NDJSON events of one Codex app-server review run add up to."""

    def __init__(self, view: ViewIndex):
        self.view, self.thread_started = view, False
        self.isolation_errors, self.rpc_errors, self.rerouted = [], [], []
        self.model = self.effort = self.final_answer = self.last_message = self.token_usage = self.turn_completed = None
        self.counts = {"mcp_tool_call": 0, "file_change": 0, "web_search": 0}
        self.seen_items, self.read_paths, self.command_count = set(), set(), 0

    def add(self, raw: bytes) -> None:
        try:
            msg = parse_json(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        if isinstance(msg.get("error"), dict):
            self.rpc_errors.append(str(msg["error"].get("message") or msg["error"])[:500])
        elif isinstance(msg.get("result"), dict):
            self._result(msg["result"])
        elif isinstance(msg.get("method"), str):
            self._notify(msg["method"], msg.get("params") if isinstance(msg.get("params"), dict) else {})

    def _result(self, res: dict) -> None:
        if "thread" not in res or "sandbox" not in res:
            return
        self.thread_started = True
        if not _is_readonly_sandbox(res.get("sandbox")):
            self.isolation_errors.append("sandbox is not read-only: %s" % res.get("sandbox"))
        if res.get("approvalPolicy") != "never":
            self.isolation_errors.append("approvalPolicy is %s, not never" % res.get("approvalPolicy"))
        thread = res.get("thread") if isinstance(res.get("thread"), dict) else {}
        self._set_meta(res.get("model") or thread.get("model"), res.get("reasoningEffort") or thread.get("reasoningEffort"))

    def _set_meta(self, model, effort) -> None:
        if isinstance(model, str) and model.strip():
            self.model = model.strip()
        if isinstance(effort, str) and effort.strip():
            self.effort = effort.strip()

    def _notify(self, method: str, params: dict) -> None:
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
        elif method == "turn/completed" and isinstance(params.get("turn"), dict):
            self._turn_completed(params["turn"])

    def _settings_updated(self, settings: dict) -> None:
        self._set_meta(settings.get("model"), settings.get("effort"))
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
            self.command_count += 1
            for act in item.get("commandActions") if isinstance(item.get("commandActions"), list) else ():
                rel = _inside(act.get("path"), self.view.root) if isinstance(act, dict) and act.get("type") == "read" else None
                if rel:
                    self.read_paths.add(rel)
        elif itype in ("agentMessage", "agent_message") and isinstance(item.get("text"), str) and item["text"].strip():
            self.last_message = item["text"]
            if item.get("phase") == "final_answer":
                self.final_answer = item["text"]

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
        if not self.thread_started and not self.rpc_errors:
            found.append("thread/start sandbox and approvalPolicy were never confirmed")
        return found + ["codex executed %d %s item(s)" % (n, k) for k, n in self.counts.items() if n > 0]


def _repo_path(path: str, known: set) -> str:
    path = path[2:] if path.startswith("./") else path
    inner = path.partition("/")[2] if path.startswith(("files/", "base/")) else path
    return inner if path not in known and inner in known else path


def _parse_answer(text: str) -> dict | None:
    fenced = FENCED.match(text.strip())
    try:
        value = parse_json(fenced.group(1) if fenced else text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _verified_thread_id(started: dict | None) -> str | None:
    res = started.get("result") if isinstance(started, dict) and isinstance(started.get("result"), dict) else None
    if not res or not _is_readonly_sandbox(res.get("sandbox")) or res.get("approvalPolicy") != "never":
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
        """Zero-token probe: version, login status, and read-only sandbox check in tmpdir (writes nothing to HOME)."""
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
        facts = {"logged_in": logged_in, "login_status": login_status, "sandbox": sandbox, "read_boundary": self.read_boundary, "roles": list(self.roles)}
        if strict and settings.get("mode", "signed-in") == "signed-in" and not logged_in:
            raise SwarmError("auth_required", "codex is not signed in; run codex login")
        if strict and sandbox != "works":
            raise SwarmError("isolation_violation", "codex sandbox does not work on this computer")
        return Probe(version.group(0).decode("ascii"), facts)

    def live_probe(self, routing, tmpdir: str) -> dict:
        """Zero-token app-server probe: model/list, redacted account/read, and account/rateLimits/read."""
        session = _RpcSession([self._binary(), "app-server", "--stdio"], tmpdir, child_env(routing), None, (LIVE_SECONDS, LIVE_SECONDS))
        session.start()
        try:
            init = session.call(1, "initialize", {"clientInfo": {"name": "ahoo-swarm", "version": cli_version()}, "capabilities": {"experimentalApi": True}}, None)
            if not init or "error" in init:
                raise SwarmError("api_error", "codex app-server did not answer initialize")
            session.send({"method": "initialized", "params": {}})
            models_msg = session.call(2, "model/list", {"includeHidden": False}, None) or {}
            acct_msg = session.call(3, "account/read", {}, None) or {}
            limits_msg = session.call(4, "account/rateLimits/read", {}, None) or {}
        finally:
            session.close()
        raw_models = (models_msg.get("result") or {}).get("data") or ()
        models = [m["id"] for m in raw_models if isinstance(m, dict) and isinstance(m.get("id"), str) and not m.get("hidden")]
        return {"models": models, "account": _sanitized_account(acct_msg.get("result")), "rate_limits": _sanitized_rate_limits(limits_msg.get("result"))}

    def launch(self, request: RunRequest, settings: dict, routing) -> LaunchSpec:
        if request.max_usd is not None:
            raise SwarmError("usage", "--max-usd is not supported by the codex backend")
        return LaunchSpec([self._binary(), "app-server", "--stdio"], child_env(routing), request.view, b"")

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
        session.send({"method": "initialized", "params": {}})
        cfg = session.call(2, "config/read", {"cwd": index.root}, interrupted)
        if not cfg or "error" in cfg:
            return None
        params = {
            "cwd": index.root, "sandbox": "read-only", "approvalPolicy": "never", "approvalsReviewer": "user",
            "ephemeral": True, "config": _isolation_overrides(cfg.get("result") or {}, request.effort), "threadSource": "user",
        }
        if request.model:
            params["model"] = request.model
        return _verified_thread_id(session.call(3, "thread/start", params, interrupted))

    def _run_turn(self, session: _RpcSession, request: RunRequest, thread_id: str, interrupted) -> None:
        form = {key: value for key, value in request.report_schema.items() if key != "$schema"}
        params = {"threadId": thread_id, "input": [{"type": "text", "text": request.prompt}], "outputSchema": form}
        params.update({k: v for k, v in (("model", request.model), ("effort", request.effort)) if v})
        turn_resp = session.call(4, "turn/start", params, interrupted)
        if not turn_resp or "error" in turn_resp:
            return
        while True:
            msg = session.next_msg(interrupted)
            if msg is None or (msg.get("method") == "turn/completed" and (msg.get("params") or {}).get("threadId") in (None, thread_id)):
                return

    def read(self, lines, view: ViewIndex, request: RunRequest) -> ReadResult:
        seen = _CodexStream(view)
        for line in lines:
            seen.add(line)
        out = ReadResult(model=seen.model, effort=seen.effort, usage=seen.usage(), reads=[{"path": p, "ranges": []} for p in sorted(seen.read_paths)])
        self._judge(seen, view, request, out)
        return out

    def _coverage(self, seen: _CodexStream, view: ViewIndex, report: dict | None) -> dict:
        known = {change.path for change in view.changed}
        named = {unicodedata.normalize("NFC", _repo_path(p, known)) for p in (report or {}).get("reviewed_files", ())}

        def is_read(change: backends.ViewChange) -> bool:
            if change.patch and unicodedata.normalize("NFC", change.patch) in seen.read_paths:
                return True
            if not change.mode_changed:
                head = unicodedata.normalize("NFC", "files/" + change.path) in seen.read_paths
                base = unicodedata.normalize("NFC", "base/" + change.path) in seen.read_paths
                if {"A": head, "D": base}.get(change.status, head and base):
                    return True
            return seen.command_count > 0 and unicodedata.normalize("NFC", change.path) in named

        return backends.coverage_of(view.changed, is_read)

    def _judge(self, seen: _CodexStream, view: ViewIndex, request: RunRequest, out: ReadResult) -> None:
        out.problems.extend(("isolation_violation", text) for text in seen.isolation())
        out.coverage = self._coverage(seen, view, None)
        if seen.rpc_errors:
            out.problems.append((_error_code(None, seen.rpc_errors[0]), "codex app-server error: %s" % seen.rpc_errors[0]))
            return
        if not seen.turn_completed:
            out.problems.append(("no_result", "codex did not emit turn/completed"))
            return
        status = seen.turn_completed.get("status")
        if status == "interrupted":
            out.problems.append(("interrupted", "codex turn was interrupted"))
            return
        if status != "completed":
            err = seen.turn_completed.get("error") if isinstance(seen.turn_completed.get("error"), dict) else {}
            msg = str(err.get("message") or status)[:500]
            out.problems.append((_error_code(err.get("codexErrorInfo"), msg), "codex ended with %s: %s" % (status, msg)))
            return
        self._extract_report(seen, view, request, out)

    def _extract_report(self, seen: _CodexStream, view: ViewIndex, request: RunRequest, out: ReadResult) -> None:
        text = seen.final_answer if seen.final_answer is not None else seen.last_message
        if not text:
            out.problems.append(("no_result", "codex returned no final agentMessage"))
            return
        hits = leak.scan([("codex-output.json", text.encode("utf-8", "surrogateescape"))])
        if hits:
            secrets = {hit.value for hit in hits if hit.rule != "sensitive_filename"}
            for hit in hits[:20]:
                say("ahoo-swarm: secret in codex output: " + hit.shown(secrets))
            out.problems.append(("isolation_violation", "codex output contained %d secret(s); report discarded" % len(hits)))
            return
        report = _parse_answer(text)
        wrong = schema.check(report, "report.schema.json") if report is not None else ["codex final message is not a JSON object"]
        if wrong:
            out.problems.append(("schema_invalid", "; ".join(wrong[:5])))
            return
        out.report, out.coverage = report, self._coverage(seen, view, report)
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
