import sys; sys.dont_write_bytecode = True
import contextlib, hashlib, json, os, pwd, re, secrets, shlex, time

# Literal calls only. Whatever hides the word gets no ticket, and the CLI then refuses to go on without a terminal.
CALL = re.compile(r"""(?:^|[\s;&|/"'])swarm\.py["']?\s+(waive|migrate)(?=[\s;&|]|$)""")
APPLY = re.compile(r"""(?:\A|[\s;&|])["']?--apply["']?(?:\Z|[\s;&|])""")
PYTHON = re.compile(r"python(?:3(?:\.\d+)?)?\Z")
PYFLAG = re.compile(r"-[BISuEOsP]+\Z")
QUIET = frozenset(("echo", "printf", "grep", "egrep", "fgrep", "rg", "cat", "head", "tail", "git"))
# Words that a shell hands on as they stand. Outside of quotes it would fill something in, chain or redirect at any of the others.
LITERAL = re.compile(r"""(?:[ \t]|[^\s'"\\$`;&|<>()*?\[\]{}~#!]|'[^']*'|"[^"\\$`]*")+\Z""")
KEYS = ("CommandLine", "commandLine", "command")

def _call_argv(line):
    """Subcommand words for one direct literal swarm.py waive/migrate --apply call, or None."""
    if not LITERAL.match(line):
        return None
    tokens = shlex.split(line)
    if not tokens:
        return None
    i = 0
    if PYTHON.match(os.path.basename(tokens[0])):
        i = 1
        while i < len(tokens) and PYFLAG.match(tokens[i]):
            i += 1
    if i >= len(tokens) or os.path.basename(tokens[i]) != "swarm.py":
        return None
    rest = tokens[i + 1:]
    return rest if rest and (rest[0] == "waive" or (rest[0] == "migrate" and "--apply" in rest[1:])) else None

def _state_root():
    return os.environ.get("AHOO_SWARM_STATE_DIR", os.path.join(pwd.getpwuid(os.getuid()).pw_dir, ".local", "state", "ahoo-swarm"))

def _conv_tag(event):
    conv = event.get("conversationId") or event.get("conversation_id") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    return hashlib.sha256(conv.encode("utf-8", "surrogateescape")).hexdigest()[:12] if isinstance(conv, str) and conv else ""

def drop_own(tag):
    """Clear lingering refused tickets of this conversation alone, never touching sibling conversations."""
    root = _state_root()
    if not tag or not root.strip():
        return
    folder = os.path.join(root, "hook-asks")
    with contextlib.suppress(OSError):
        for name in os.listdir(folder):
            if name.endswith(".json") and ("-" + tag + "-") in name:
                with contextlib.suppress(OSError):
                    os.unlink(os.path.join(folder, name))

def leave_ticket(line, cwd, tag=""):
    """One file for one question, bound to directory and exact argv."""
    root = _state_root()
    argv = _call_argv(line) if root.strip() and os.path.isabs(cwd) else None
    if not argv:
        return False
    call = "\0".join((os.path.realpath(cwd), *argv)).encode("utf-8", "surrogateescape")
    folder = os.path.join(root, "hook-asks")
    for d in (root, folder):
        os.makedirs(d, mode=0o700, exist_ok=True)
    name = "%s-%s-%s.json" % (hashlib.sha256(call).hexdigest(), tag or "none", secrets.token_hex(8))
    with os.fdopen(os.open(os.path.join(folder, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "w", encoding="utf-8") as h:
        json.dump({"schema_version": 1, "created_ns": time.time_ns()}, h)
    return True

def _matches_call(line):
    for m in CALL.finditer(line):
        before = re.split(r"[;&|\n]", line[:m.start()])[-1].strip()
        head = os.path.basename(before.split()[0].strip("'\"")) if before else ""
        if head in QUIET:
            continue
        after = re.split(r"[;&|\n]", line[m.end():], maxsplit=1)[0]
        if m.group(1) == "waive" or APPLY.search(after):
            return m
    return None

def answer(event):
    call = event.get("toolCall") if isinstance(event, dict) else None
    if not isinstance(call, dict) or call.get("name") != "run_command":
        return {}
    tag = _conv_tag(event)
    drop_own(tag)
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    line = next((args[k] for k in KEYS if isinstance(args.get(k), str)), "").replace("\\\n", "").strip()
    found = _matches_call(line)
    if not found:
        return {}
    has_ticket = False
    with contextlib.suppress(Exception):
        cwd = os.path.join(event.get("cwd") or (event.get("workspacePaths") or [""])[0], args.get("Cwd") or args.get("cwd") or "")
        has_ticket = leave_ticket(line, cwd, tag)
    return {"decision": "force_ask", "reason": "ahoo-swarm %s is a decision of the user. Read the command: it lets a hold go, or changes the "
            "setup of this repository.%s" % (found.group(1), "" if has_ticket else " As it stands it will be refused: run it alone, in "
                                             "the directory of Cwd, with every word written out and nothing behind it.")}

try:
    raw = sys.stdin.buffer.read()
    result = answer(json.loads(raw.decode("utf-8", "replace"))) if (b"swarm.py" in raw or b"conversation" in raw) else {}
except Exception:
    result = {}
print(json.dumps(result))
