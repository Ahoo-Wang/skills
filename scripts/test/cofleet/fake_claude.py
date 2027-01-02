#!/usr/bin/env python3
"""A claude for the tests. It speaks the events of Claude Code 2.1.358, and does what scenario.json beside it says: a
variable of the environment would not get here."""
import json
import os
import re
import shutil
import signal
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "scenario.json"), encoding="utf-8") as handle:
    SAID = json.load(handle)
MODEL = SAID.get("model", "claude-opus-5-6")
AUTH = {
    "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "email": "person@example.com",
    "orgId": "org-1", "orgName": "Secret Org", "subscriptionType": "max",
}
# What each message has used, and the whole run by its result: more, because the last message is only in there.
SPENT = {"input_tokens": 10, "output_tokens": 3, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 20, "service_tier": "standard"}
IN_ALL = {"input_tokens": 50, "output_tokens": 60, "cache_read_input_tokens": 700, "cache_creation_input_tokens": 80, "service_tier": "standard"}


def emit(event):
    event = dict(event, session_id=SAID["session_id"]) if "session_id" in SAID else event
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def answer_controls():
    for line in sys.stdin:
        request = json.loads(line)
        name = request["request"]["subtype"]
        if name == SAID.get("silent"):
            time.sleep(60)
        emit({"type": "system", "subtype": "status"})
        response = {"models": [{"value": "opus"}]} if name == "initialize" else SAID.get("usage", {
            "rate_limits": {"five_hour": {"utilization": 12, "resets_at": "x"}, "seven_day": {"utilization": 38}}, "email": "person@example.com",
        })
        emit({"type": "control_response", "response": {"subtype": "success", "request_id": request["request_id"], "response": response}})


def speak(name, block):
    """One block of a message. Each comes as an event of its own, and every one of them has the tokens of the whole message."""
    emit({"type": "assistant", "parent_tool_use_id": None, "message": {
        "id": name, "role": "assistant", "model": MODEL, "content": [block], "usage": SPENT}})


def read_file(number, path):
    """The events of one Read of a whole file."""
    with open(path, encoding="utf-8", errors="replace") as handle:
        text = handle.read()
    lines = text.split("\n")[:-1] if text.endswith("\n") else text.split("\n")
    use = "toolu_%d" % number
    speak("msg_%d" % number, {"type": "text", "text": "I read."})
    speak("msg_%d" % number, {"type": "tool_use", "id": use, "name": "Read", "input": {"file_path": path}})
    shown = "\n".join("%6d\t%s" % (n, line) for n, line in enumerate(lines, 1))
    emit({"type": "user", "parent_tool_use_id": None, "message": {
        "role": "user", "content": [{"type": "tool_result", "tool_use_id": use, "content": shown}]},
        "tool_use_result": {"type": "text", "file": {
            "filePath": path, "content": text, "numLines": len(lines), "startLine": 1, "totalLines": len(lines)}}})


def spill(folder, announced=True):
    """A result that is too long, as with --no-session-persistence: it is put into a file below an id that no event names, the session
    reads it back from there, and all of it is gone when the process ends."""
    own = os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", re.sub("[^A-Za-z0-9]", "-", os.getcwd()), folder)
    place = os.path.join(own, "tool-results", "toolu_big.txt")
    os.makedirs(os.path.dirname(place))
    with open(place, "w", encoding="utf-8") as handle:
        handle.write("x\n")
    said = "<persisted-output>\nOutput too large (20.6KB). Full output saved to: %s\n\nPreview (first 2KB):\nx\n...\n</persisted-output>" % place
    speak("msg_big", {"type": "tool_use", "id": "toolu_big", "name": "Grep", "input": {"pattern": "x"}})
    emit({"type": "user", "parent_tool_use_id": None, "message": {
        "role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_big", "content": said if announced else "x"}]}})
    read_file(1000, place)
    shutil.rmtree(own)


def report(index):
    verdict = SAID.get("verdict", "approved")
    said = []
    if os.path.exists("prior.json"):
        with open("prior.json", encoding="utf-8") as handle:
            said = [{"uid": one["uid"], "status": SAID.get("settled", "fixed"), "rationale": "The code sees to it in line 1."} for one in json.load(handle)]
    return {
        **({"view_token": SAID["token"]} if "token" in SAID else {}), "verdict": verdict, "summary": SAID.get("summary", "looked at it"),
        "reviewed_files": [change["path"] for change in index["changed"]], "findings": SAID.get("findings", []),
        "prior_dispositions": said, "checked_sound": [], "not_checked": SAID.get("not_checked", []),
    }


def review():
    prompt = sys.stdin.read()
    with open(os.path.join(HERE, "calls.jsonl"), "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ), "prompt": prompt, "cwd": os.getcwd()}) + "\n")
    if SAID.get("stderr_bytes"):
        sys.stderr.write("e" * SAID["stderr_bytes"])
    emit(dict({"type": "system", "subtype": "init", "cwd": os.getcwd(), "tools": ["Glob", "Grep", "Read", "StructuredOutput"], "mcp_servers": [], "model": MODEL},
              **({"effort": SAID["effort"]} if "effort" in SAID else {})))
    speak("msg_first", {"type": "text", "text": "I look."})
    with open("index.json", encoding="utf-8") as handle:
        index = json.load(handle)
    for number, change in enumerate(index["changed"]):
        if change["patch"] and change["path"] not in SAID.get("unread", []):
            read_file(number, os.path.join(os.getcwd(), change["patch"]))
    if SAID.get("spill"):
        spill(**SAID["spill"])
    if SAID.get("sleep"):
        if SAID.get("ignore_sigint"):
            signal.signal(signal.SIGINT, signal.SIG_IGN)
        with open(os.path.join(HERE, "asleep"), "w", encoding="utf-8") as handle:
            handle.write(str(os.getpid()))
        time.sleep(SAID["sleep"])
    result = {"type": "result", "subtype": "success", "is_error": False, "result": "done", "structured_output": report(index), "total_cost_usd": 0.25,
              "num_turns": 3, "usage": IN_ALL}
    result.update(SAID.get("result", {}))
    emit(result)
    sys.exit(SAID.get("exit", 0))


if sys.argv[1:] == ["--version"]:
    print("2.1.358 (Claude Code)")
elif sys.argv[1:] == ["--help"]:
    print(SAID.get("help", "Usage: claude [options]"))
elif sys.argv[1:] == ["auth", "status", "--json"]:
    print(json.dumps(dict(AUTH, **SAID.get("auth", {}))))
elif "--input-format" in sys.argv:
    answer_controls()
else:
    review()
