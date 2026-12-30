from __future__ import annotations
# What only the user decides: to let a hold go, and to let code leave this computer. This keeps an agent from doing it by
# mistake. Whoever works as the same user can get around it, so the last word is with the server that takes the push.

import contextlib
import os
import secrets
import select
import shlex
import stat
import sys
import time

from ahoo_swarm import base
from ahoo_swarm.base import CLI_DIR, SwarmError, parse_json, say
from ahoo_swarm.policy import WAIVABLE, Situation, evaluate
from ahoo_swarm.receipts import Store

TICKET_NS = 10 * 60 * 10**9
TTY_SECONDS, TRIES = 120.0, 3
TTY = "/dev/tty"
LETTERS = "abcdefghjkmnpqrstuvwxyz23456789"
ENDS = frozenset((";", "&&", "||", "|", "2>&1"))
MIN_REASON = 10


def _names_us(line: str, argv: list) -> bool:
    """Whether a command line holds this very call. What the shell has filled in was not what the user saw."""
    try:
        words = shlex.split(line.replace("\\\n", " "))
    except ValueError:
        return False
    for index, word in enumerate(words):
        end = index + 1 + len(argv)
        if word.endswith("swarm.py") and words[index + 1:end] == argv and (end == len(words) or words[end] in ENDS):
            return True
    return False


def _read_ticket(path: str) -> dict | None:
    """A ticket of ours, or None for anything else that lies there."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as handle:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                return None
            ticket = parse_json(handle.read(256 * 1024))
    except (OSError, ValueError):
        return None
    return ticket if isinstance(ticket, dict) and isinstance(ticket.get("created_ns"), int) else None


def use_ticket(argv: list) -> bool:
    """Whether the hook has asked the user about this very call. Each ticket is good for one."""
    folder = os.path.join(base.state_root(), "hook-tickets")
    try:
        names = sorted((name for name in os.listdir(folder) if name.endswith(".json")), reverse=True)
    except OSError:
        return False
    for path in (os.path.join(folder, name) for name in names):
        ticket = _read_ticket(path)
        if ticket is None or not 0 <= base.now_ns() - ticket["created_ns"] <= TICKET_NS:
            continue
        if ticket.get("subcommand") != argv[0] or not _names_us(str(ticket.get("command_line")), argv):
            continue
        taken = path + ".used-" + secrets.token_hex(4)
        try:
            os.rename(path, taken)
        except OSError:
            continue  # somebody else took it
        with contextlib.suppress(OSError):
            os.unlink(taken)
        return True
    return False


def _ask(descriptor: int, text: str, end: float) -> str | None:
    os.write(descriptor, text.encode("utf-8", "replace"))
    ready, _, _ = select.select([descriptor], [], [], max(0.0, end - time.monotonic()))
    return os.read(descriptor, 256).decode("utf-8", "replace").strip() if ready else None


def ask_terminal(summary: str) -> bool | None:
    """Whether somebody at the terminal wants it; None without a terminal. A code is typed, so that no key does it alone."""
    try:
        descriptor = os.open(TTY, os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return None
    try:
        code, end = "".join(secrets.choice(LETTERS) for _ in range(4)), time.monotonic() + TTY_SECONDS
        question = "%s\nType %s to go on: " % (base.printable(summary), code)
        for _ in range(TRIES):
            answer = _ask(descriptor, question, end)
            if answer is None or answer == code:
                return answer == code
            question = "That is not %s. Again: " % code
        return False
    finally:
        os.close(descriptor)


def confirm(argv: list, summary: str, root: str) -> dict:
    """The user's word for this call, from the hook or from the terminal, or SwarmError with the command to type."""
    if use_ticket(argv):
        return {"method": "hook", "at_ns": base.now_ns()}
    answer = ask_terminal(summary)
    if answer:
        return {"method": "tty", "at_ns": base.now_ns()}
    command = [os.path.abspath(sys.executable or "python3"), "-B", "-I", os.path.join(CLI_DIR, "swarm.py"), *argv]
    why = "nobody confirmed it" if answer is False else "nobody can be asked here"
    raise SwarmError("confirmation_required", "%s. The user can run this in a terminal:\ncd %s && %s" % (
        why, shlex.quote(root), shlex.join(command)))


def _check_reason(reason: str | None) -> str:
    if not reason or len(reason.strip()) < MIN_REASON:
        raise SwarmError("usage", "--reason needs at least %d characters that say why" % MIN_REASON)
    return reason.strip()


def _check_hold(situation: Situation, hold: str, uids: list, gates: list) -> None:
    """A waiver has to be about something that holds now."""
    if hold not in WAIVABLE:
        raise SwarmError("usage", "%s cannot be waived; known: %s" % (hold, ", ".join(sorted(WAIVABLE))))
    if (hold == "open_blocking") != bool(uids) or (hold == "gates_missing") != bool(gates):
        raise SwarmError("usage", "open_blocking takes --finding, gates_missing takes --gate, and nothing else takes either")
    if hold in ("run_cap", "risk_floor"):
        return
    present = {held.code: held.items for held in evaluate(situation).holds}
    unknown = set(uids + gates) - set(present.get(hold, ()))
    if hold not in present or unknown:
        raise SwarmError("usage", "%s does not hold this change now%s" % (hold, ": " + ", ".join(sorted(unknown)) if unknown else ""))


def waive(store: Store, situation: Situation, argv: list, root: str, hold: str, reason: str, uids: list, gates: list) -> str:
    """Let one hold go, for exactly this tree. The path of the receipt."""
    reason = _check_reason(reason)
    _check_hold(situation, hold, uids, gates)
    subject = situation.subject
    summary = "ahoo-swarm waive\n  repository: %s\n  tree:       %s\n  target:     %s\n  hold:       %s %s\n  reason:     %s" % (
        store.repo_id, subject["head_tree"], subject["target_ref"], hold, " ".join(uids + gates), reason)
    confirmation = confirm(argv, summary, root)
    return store.append("waiver", subject, {
        "hold": hold, "finding_uids": uids, "gate_ids": gates, "reason": reason, "confirmation": confirmation,
    })


def consent(store: Store, argv: list, root: str, action: str, backend: str, destination: str) -> str:
    """Allow or forbid that this repository is sent to a destination. The path of the receipt."""
    summary = "ahoo-swarm consent\n  repository: %s\n  action:     %s\n  The whole tree of every reviewed commit goes to: %s (%s)" % (
        store.repo_id, action, destination, backend)
    confirmation = confirm(argv, summary, root)
    said = {"grant": "granted", "revoke": "revoked"}[action]
    return store.append("consent", None, {
        "action": said, "backend": backend, "destination": destination, "confirmation": confirmation})


def main_broken(store: Store, action: str, target_ref: str, reason: str | None) -> str:
    """Tell everybody who works here that the target is broken, or no longer. Nobody has to confirm that."""
    reason = _check_reason(reason)
    say("ahoo-swarm: %s is marked as %s here" % (target_ref, "broken" if action == "arm" else "sound"))
    return store.append("main_broken", None, {
        "action": {"arm": "armed", "clear": "cleared"}[action], "target_ref": target_ref, "reason": reason})
