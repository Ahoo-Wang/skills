import sys; sys.dont_write_bytecode = True
import json, os, pwd, re, secrets, time

# Literal calls only. Whatever hides the word gets no ticket, and the CLI then refuses to go on without a terminal.
CALL = re.compile(r"""swarm\.py["']?\s+(waive\b|consent\b(?!\s+status\b)|migrate\b(?=[^\n;&|]*\s--apply\b))""")
KEYS = ("CommandLine", "commandLine", "command")


def leave_ticket(name, line):
    home = pwd.getpwuid(os.getuid()).pw_dir
    root = os.environ.get("AHOO_SWARM_STATE_DIR") or os.path.join(home, ".local", "state", "ahoo-swarm")
    folder = os.path.join(root, "hook-tickets")
    for directory in (root, folder):
        os.makedirs(directory, mode=0o700, exist_ok=True)
    now = time.time_ns()
    path = os.path.join(folder, "%d-%s.json" % (now, secrets.token_hex(8)))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"schema_version": 1, "subcommand": name, "command_line": line, "created_ns": now}, handle)


def answer(raw):
    if b"swarm.py" not in raw:
        return {}
    call = json.loads(raw.decode("utf-8", "replace")).get("toolCall") or {}
    args = call.get("args") or {}
    line = next((args[key] for key in KEYS if isinstance(args.get(key), str)), "")
    found = CALL.search(line.replace("\\\n", " ")) if call.get("name") == "run_command" else None
    if not found:
        return {}
    try:
        leave_ticket(found.group(1), line)
    except OSError:
        pass  # still asked; the CLI then wants a terminal
    return {"decision": "force_ask", "reason": "ahoo-swarm %s is a decision of the user. Read the command: "
            "it overrides a safety hold or lets code leave this computer." % found.group(1)}


try:
    result = answer(sys.stdin.buffer.read())
except Exception:
    result = {}
print(json.dumps(result))
