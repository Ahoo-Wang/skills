import sys; sys.dont_write_bytecode = True
import contextlib, json, os, pwd, re, secrets, time

# Literal calls only. Whatever hides the word gets no ticket, and the CLI then refuses to go on without a terminal.
CALL = re.compile(r"""(?:^|[\s;&|/"'])swarm\.py["']?\s+(waive(?=END)|consent(?=END)(?!\s+status(?=END))|migrate(?=END)(?=[^\n;&|]*\s--apply(?=END))|ship(?=END)(?=[^\n;&|]*\s--waive-overlap(?:[\s=;&|]|$)))"""
                  .replace("END", r"[\s;&|]|$"))
KEYS = ("CommandLine", "commandLine", "command")

def ticket_folder():
    root = os.environ.get("AHOO_SWARM_STATE_DIR", os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local", "state", "ahoo-swarm"))
    return os.path.join(root, "hook-tickets") if root.strip() else ""

def conv_of(obj):
    cid = obj.get("conversationId") or obj.get("conversation_id") if isinstance(obj, dict) else None
    return cid if isinstance(cid, str) and cid else None

def _keep(path, cid):
    with contextlib.suppress(Exception):
        with open(path, "r", encoding="utf-8") as h:
            return bool(cid and (other := conv_of(json.load(h))) and other != cid)
    return False

def drop_tickets(folder, cid=None):
    with contextlib.suppress(OSError):
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            if name.endswith(".json") and not _keep(path, cid):
                with contextlib.suppress(OSError):
                    os.unlink(path)

def leave_ticket(folder, name, line, cwd, cid):
    for d in (os.path.dirname(folder), folder):
        os.makedirs(d, mode=0o700, exist_ok=True)
    now = time.time_ns()
    fd = os.open(os.path.join(folder, "%d-%s.json" % (now, secrets.token_hex(8))), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    data = {"schema_version": 1, "subcommand": name, "command_line": line, "cwd": cwd, "created_ns": now, **({"conversation_id": cid} if cid else {})}
    with os.fdopen(fd, "w", encoding="utf-8") as h:
        json.dump(data, h)

def answer(event, folder, cid):
    call = event.get("toolCall") if isinstance(event, dict) else None
    args = call.get("args") if isinstance(call, dict) and isinstance(call.get("args"), dict) else {}
    line = next((args[k] for k in KEYS if isinstance(args.get(k), str)), "")
    found = CALL.search(line.replace("\\\n", " ")) if isinstance(call, dict) and call.get("name") == "run_command" else None
    if not found:
        return {}
    with contextlib.suppress(Exception):
        cwd = os.path.join(event.get("cwd") or (event.get("workspacePaths") or [""])[0], args.get("Cwd") or args.get("cwd") or "")
        leave_ticket(folder, found.group(1), line, os.path.normpath(cwd) if os.path.isabs(cwd) else None, cid)
    return {"decision": "force_ask", "reason": "ahoo-swarm %s is a decision of the user. Read the command: "
            "it overrides a safety hold or lets code leave this computer." % found.group(1)}

try:
    folder, raw = ticket_folder(), sys.stdin.buffer.read()
    event = json.loads(raw.decode("utf-8", "replace")) if raw else None
    drop_tickets(folder, cid := conv_of(event))
    result = answer(event, folder, cid) if b"swarm.py" in raw else {}
except Exception:
    drop_tickets(ticket_folder()); result = {}
print(json.dumps(result))
