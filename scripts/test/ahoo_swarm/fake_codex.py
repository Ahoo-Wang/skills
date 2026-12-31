#!/usr/bin/env python3
"""A codex for the tests. Speaks Codex app-server v2 NDJSON (no jsonrpc field) according to scenario.json beside it."""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "scenario.json"), encoding="utf-8") as handle:
    SAID = json.load(handle)

MODEL = SAID.get("model", "gpt-6.3-astra")
EFFORT = SAID.get("effort", "high")
THREAD_ID = "01a2c614-6c09-7a03-b26e-36af545253ce"


def emit(msg):
    sys.stdout.write(json.dumps(msg, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def record(entry):
    with open(os.path.join(HERE, "codex_calls.jsonl"), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")


def build_report():
    with open("index.json", encoding="utf-8") as handle:
        index = json.load(handle)
    prior = []
    if os.path.exists("prior.json"):
        with open("prior.json", encoding="utf-8") as handle:
            prior = [{"uid": one["uid"], "status": SAID.get("settled", "fixed"), "rationale": "The fix resolves this cleanly in line 1."} for one in json.load(handle)]
    unread = set(SAID.get("unread", []))
    return {
        "view_token": SAID.get("token", index["view_token"]),
        "verdict": SAID.get("verdict", "approved"),
        "summary": SAID.get("summary", "codex reviewed all changes"),
        "reviewed_files": [c["path"] for c in index["changed"] if c["path"] not in unread],
        "findings": SAID.get("findings", []),
        "prior_dispositions": prior,
        "checked_sound": [],
        "not_checked": SAID.get("not_checked", []),
    }


def app_server():
    record({"event": "spawn", "argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)})
    if SAID.get("crash_on_start"):
        sys.exit(SAID["crash_on_start"])
    if SAID.get("stderr_bytes"):
        sys.stderr.write("e" * SAID["stderr_bytes"])
        sys.stderr.flush()
    thread_model, thread_effort = MODEL, EFFORT
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        record({"event": "recv", "msg": msg})
        method, req_id, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method == "initialize":
            emit({"id": req_id, "result": {"userAgent": "ahoo-swarm/0.180.0", "codexHome": os.environ.get("CODEX_HOME", ""), "platformFamily": "unix", "platformOs": "macos"}})
        elif method == "initialized":
            continue
        elif method == "config/read":
            if SAID.get("config_read_error"):
                emit({"id": req_id, "error": {"code": -32601, "message": "unknown method"}})
                continue
            if SAID.get("empty_config_read"):
                emit({"id": req_id, "result": {}})
                continue
            servers = SAID.get("mcp_servers", {"github": {"command": "npx"}, "postgres": {"command": "pg"}})
            cfg = {"model": MODEL, "model_provider": SAID.get("config_provider", "openai"), "mcp_servers": servers}
            if SAID.get("openai_base_url"):
                cfg["openai_base_url"] = SAID["openai_base_url"]
            if SAID.get("model_providers"):
                cfg["model_providers"] = SAID["model_providers"]
            emit({"id": req_id, "result": {"config": cfg}})
        elif method == "model/list":
            data = SAID.get("models", [{"id": "gpt-6.3-astra", "hidden": False}, {"id": "gpt-6.3-mini", "hidden": False}, {"id": "gpt-secret-hidden", "hidden": True}])
            emit({"id": req_id, "result": {"data": data}})
        elif method == "account/read":
            emit({"id": req_id, "result": {"account": {"type": "chatgpt", "email": "person@example.com", "planType": "plus", "workspaceName": "SecretWS"}, "userId": "user-secret-123", "requiresOpenaiAuth": True}})
        elif method == "account/rateLimits/read":
            emit({"id": req_id, "result": {"ordinaryUsageAllowed": True, "rateLimits": {"planType": "plus", "primary": {"usedPercent": 24, "windowDurationMins": 300}, "secondary": {"usedPercent": 15, "windowDurationMins": 10080}}}})
        elif method == "thread/start":
            if params.get("model"):
                thread_model = params["model"]
            if (params.get("config") or {}).get("model_reasoning_effort"):
                thread_effort = params["config"]["model_reasoning_effort"]
            res_body = {
                "thread": {"id": THREAD_ID, "model": thread_model, "reasoningEffort": thread_effort, "ephemeral": True},
                "model": SAID.get("observed_model", thread_model), "modelProvider": SAID.get("model_provider", SAID.get("config_provider", "openai")),
                "reasoningEffort": SAID.get("observed_effort", thread_effort),
                "approvalPolicy": SAID.get("returned_approval", "never"), "approvalsReviewer": "user", "cwd": params.get("cwd", os.getcwd()),
            }
            if not SAID.get("omit_sandbox"):
                res_body["sandbox"] = SAID.get("returned_sandbox", {"type": "readOnly", "networkAccess": False})
            emit({"id": req_id, "result": res_body})
            emit({"method": "thread/started", "params": {"thread": {"id": THREAD_ID, "model": SAID.get("observed_model", thread_model), "reasoningEffort": SAID.get("observed_effort", thread_effort)}}})
            if SAID.get("stall_after_thread_start"):
                time.sleep(SAID["stall_after_thread_start"])
                return
        elif method == "turn/start":
            emit({"id": req_id, "result": {"turn": {"id": "turn-1", "status": "inProgress"}}})
            for idx, req in enumerate(SAID.get("server_requests", ()), 100):
                emit({"id": idx, "method": req, "params": {"threadId": THREAD_ID, "turnId": "turn-1"}})
                reply = json.loads(sys.stdin.readline())
                record({"event": "server_request_reply", "method": req, "reply": reply})
            if SAID.get("reroute_to"):
                emit({"method": "model/rerouted", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "fromModel": thread_model, "toModel": SAID["reroute_to"], "reason": "highRiskCyberActivity"}})
            for flag, itype in (("mcp_tool_call", "mcpToolCall"), ("file_change", "fileChange"), ("web_search", "webSearch")):
                if SAID.get(flag):
                    emit({"method": "item/completed", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "item": {"id": "i-" + flag, "type": itype}}})
            if os.path.exists("index.json") and not SAID.get("skip_commands"):
                with open("index.json", encoding="utf-8") as handle:
                    idx_data = json.load(handle)
                unread = set(SAID.get("unread", []))
                if SAID.get("unrelated_command_only"):
                    emit({"method": "item/completed", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "item": {"id": "i-cmd", "type": "commandExecution", "command": "ls -la", "commandActions": [], "status": "completed", "exitCode": 0}}})
                elif SAID.get("partial_or_search_cmd"):
                    acts = []
                    if SAID.get("piped_command_action"):
                        acts = [{"type": "read", "name": "nl", "command": "nl -ba " + c["patch"], "path": os.path.join(os.getcwd(), c["patch"])}
                                for c in idx_data["changed"] if c.get("patch")]
                    emit({"method": "item/completed", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "item": {"id": "i-cmd", "type": "commandExecution", "command": SAID["partial_or_search_cmd"], "commandActions": acts, "status": "completed", "exitCode": 0}}})
                elif SAID.get("glob_command"):
                    emit({"method": "item/completed", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "item": {"id": "i-cmd", "type": "commandExecution", "command": "/bin/zsh -c 'cat diffs/000[1-9].patch'", "commandActions": [{"type": "unknown", "command": "cat diffs/000[1-9].patch"}], "status": "completed", "exitCode": 0}}})
                else:
                    actions = [{"type": "read", "name": "cat", "command": "cat " + c["patch"], "path": os.path.join(os.getcwd(), c["patch"])}
                               for c in idx_data["changed"] if c.get("patch") and c["path"] not in unread]
                    emit({"method": "item/completed", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "item": {
                        "id": "i-cmd", "type": "commandExecution", "command": "cat diffs/*", "commandActions": actions,
                        "status": SAID.get("cmd_status", "completed"), "exitCode": SAID.get("cmd_exit", 0),
                    }}})
            emit({"method": "thread/tokenUsage/updated", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "tokenUsage": {
                "total": {"inputTokens": 120, "outputTokens": 45, "cachedInputTokens": 80, "cacheWriteInputTokens": 10, "reasoningOutputTokens": 20, "totalTokens": 165},
                "last": {"inputTokens": 120, "outputTokens": 45, "cachedInputTokens": 80, "cacheWriteInputTokens": 10, "reasoningOutputTokens": 20, "totalTokens": 165},
            }}})
            if SAID.get("sleep"):
                time.sleep(SAID["sleep"])
            if SAID.get("turn_error"):
                emit({"method": "turn/completed", "params": {"threadId": THREAD_ID, "turn": {"id": "turn-1", "status": "failed", "error": SAID["turn_error"]}}})
            else:
                text = SAID.get("raw_output") if "raw_output" in SAID else json.dumps(build_report())
                phase = SAID.get("message_phase", "final_answer")
                emit({"method": "item/completed", "params": {"threadId": THREAD_ID, "turnId": "turn-1", "item": {"id": "i-msg", "type": "agentMessage", "phase": phase, "text": text}}})
                if SAID.get("foreign_thread_approved"):
                    foreign = dict(build_report(), verdict="approved", findings=[])
                    emit({"method": "item/completed", "params": {"threadId": "other-thread", "turnId": "turn-9", "item": {"id": "i-foreign", "type": "agentMessage", "phase": "final_answer", "text": json.dumps(foreign)}}})
                emit({"method": "turn/completed", "params": {"threadId": THREAD_ID, "turn": {"id": "turn-1", "status": "completed"}}})
        elif method == "thread/unsubscribe":
            if SAID.get("unsubscribe_error"):
                emit({"id": req_id, "error": {"code": -32600, "message": "thread not loaded"}})
            else:
                emit({"id": req_id, "result": {}})
    if SAID.get("sleep_after_eof"):
        time.sleep(SAID["sleep_after_eof"])


if sys.argv[1:] == ["--version"]:
    sys.exit(1) if SAID.get("version_fail") else print("codex-cli 0.180.0")
elif sys.argv[1:] == ["login", "status"]:
    print(SAID.get("login_text", "Logged in using ChatGPT")) if SAID.get("logged_in", True) else print("Not logged in")
    sys.exit(0 if SAID.get("logged_in", True) else 1)
elif sys.argv[1:3] == ["sandbox", "--"]:
    sys.exit(1 if SAID.get("sandbox_fail") else 0)
elif sys.argv[1:3] == ["app-server", "--stdio"]:
    app_server()
else:
    sys.exit(2)
