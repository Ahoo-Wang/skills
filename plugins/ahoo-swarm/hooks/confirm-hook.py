import sys; sys.dont_write_bytecode = True
import json, re

# Every mention of the call, also behind an echo or within a $( ): nothing but this question stands between it and the CLI. It leaves no file.
CALL = re.compile(r"""(?<![\w.-])swarm\.py["']?\s+["']?waive(?![\w-])""")
KEYS = ("CommandLine", "commandLine", "command")
ASK = {"decision": "force_ask", "reason": "ahoo-swarm waive is a decision of the user. Read the command: it lets a hold go."}


def answer(event):
    call = event["toolCall"]
    line = next((call["args"][key] for key in KEYS if isinstance(call["args"].get(key), str)), "")
    return ASK if call["name"] == "run_command" and CALL.search(line.replace("\\\n", " ")) else {}


try:
    result = answer(json.loads(sys.stdin.buffer.read().decode("utf-8", "replace")))
except Exception:
    result = {}
print(json.dumps(result))
