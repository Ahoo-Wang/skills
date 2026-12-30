import sys; sys.dont_write_bytecode = True
import contextlib, json, os, pwd, re, secrets, time

# Literal calls only. Whatever hides the word gets no ticket, and the CLI then refuses to go on without a terminal.
CALL = re.compile(r"""(?:^|[\s;&|/"'])swarm\.py["']?\s+(waive(?=END)|consent(?=END)(?!\s+status(?=END))|migrate(?=END)(?=[^\n;&|]*\s--apply(?=END))|ship(?=END)(?=[^\n;&|]*\s--waive-overlap(?:[\s=;&|]|$)))"""
                  .replace("END", r"[\s;&|]|$"))
KEYS = ("CommandLine", "commandLine", "command")

def ticket_folder():
    root = os.environ.get("AHOO_SWARM_STATE_DIR", os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local", "state", "ahoo-swarm"))
    return os.path.join(root, "hook-tickets") if root.strip() else ""

def drop_tickets(folder):
    """All of them, whoever they were for: nobody says when the user refuses, and the CLI cannot tell which conversation calls it.
    One that stayed for another conversation would be a yes for a call here that hides its words."""
    with contextlib.suppress(OSError):
        for name in os.listdir(folder):
            if name.endswith(".json"):
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(folder, name))

def leave_ticket(folder, name, line, cwd):
    for d in (os.path.dirname(folder), folder):
        os.makedirs(d, mode=0o700, exist_ok=True)
    now = time.time_ns()
    fd = os.open(os.path.join(folder, "%d-%s.json" % (now, secrets.token_hex(8))), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as h:
        json.dump({"schema_version": 1, "subcommand": name, "command_line": line, "cwd": cwd, "created_ns": now}, h)

def answer(event, folder):
    call = event.get("toolCall") if isinstance(event, dict) else None
    args = call.get("args") if isinstance(call, dict) and isinstance(call.get("args"), dict) else {}
    line = next((args[k] for k in KEYS if isinstance(args.get(k), str)), "")
    found = CALL.search(line.replace("\\\n", " ")) if isinstance(call, dict) and call.get("name") == "run_command" else None
    if not found:
        return {}
    with contextlib.suppress(Exception):
        cwd = os.path.join(event.get("cwd") or (event.get("workspacePaths") or [""])[0], args.get("Cwd") or args.get("cwd") or "")
        leave_ticket(folder, found.group(1), line, os.path.normpath(cwd) if os.path.isabs(cwd) else None)
    return {"decision": "force_ask", "reason": "ahoo-swarm %s is a decision of the user. Read the command: "
            "it overrides a safety hold or lets code leave this computer." % found.group(1)}

try:
    folder = ticket_folder()
    drop_tickets(folder)
    raw = sys.stdin.buffer.read()
    result = answer(json.loads(raw.decode("utf-8", "replace")), folder) if b"swarm.py" in raw else {}
except Exception:
    result = {}
print(json.dumps(result))
