import sys; sys.dont_write_bytecode = True
import contextlib, json, os, pwd, re, secrets, time

# Literal calls only. Whatever hides the word gets no ticket, and the CLI then refuses to go on without a terminal.
CALL = re.compile(r"""(?:^|[\s;&|/"'])swarm\.py["']?\s+(waive(?=END)|consent(?=END)(?!\s+status(?=END))|migrate(?=END)(?=[^\n;&|]*\s--apply(?=END))|ship(?=END)(?=[^\n;&|]*\s--waive-overlap(?:[\s=;&|]|$)))"""
                  .replace("END", r"[\s;&|]|$"))
KEYS = ("CommandLine", "commandLine", "command")


def ticket_folder():
    home = pwd.getpwuid(os.getuid()).pw_dir
    root = os.environ.get("AHOO_SWARM_STATE_DIR", os.path.join(home, ".local", "state", "ahoo-swarm"))
    return os.path.join(root, "hook-tickets") if root.strip() else ""  # the CLI takes an empty one for an error; "" is no directory


def drop_tickets(folder):
    """A new command shows that the one before was run or refused. A ticket that is still here must not serve another one."""
    with contextlib.suppress(OSError):  # mostly because there is no folder yet
        for name in os.listdir(folder):
            if name.endswith(".json"):
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(folder, name))


def leave_ticket(folder, name, line, cwd):
    for directory in (os.path.dirname(folder), folder):
        os.makedirs(directory, mode=0o700, exist_ok=True)
    now = time.time_ns()
    path = os.path.join(folder, "%d-%s.json" % (now, secrets.token_hex(8)))
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"schema_version": 1, "subcommand": name, "command_line": line, "cwd": cwd, "created_ns": now}, handle)


def answer(raw, folder):
    if b"swarm.py" not in raw:
        return {}
    event = json.loads(raw.decode("utf-8", "replace"))
    call = event.get("toolCall") or {}
    args = call.get("args") or {}
    line = next((args[key] for key in KEYS if isinstance(args.get(key), str)), "")
    found = CALL.search(line.replace("\\\n", " ")) if call.get("name") == "run_command" else None
    if not found:
        return {}
    try:
        cwd = os.path.join(event.get("cwd") or (event.get("workspacePaths") or [""])[0], args.get("Cwd") or args.get("cwd") or "")
        leave_ticket(folder, found.group(1), line, os.path.normpath(cwd) if os.path.isabs(cwd) else None)
    except Exception:
        pass  # still asked; the CLI then wants a terminal
    return {"decision": "force_ask", "reason": "ahoo-swarm %s is a decision of the user. Read the command: "
            "it overrides a safety hold or lets code leave this computer." % found.group(1)}


try:
    folder = ticket_folder()
    drop_tickets(folder)
    result = answer(sys.stdin.buffer.read(), folder)
except Exception:
    result = {}
print(json.dumps(result))
