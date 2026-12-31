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
from dataclasses import replace
from typing import Callable

from ahoo_swarm import base, receipts
from ahoo_swarm.base import CLI_DIR, SwarmError, parse_json, say
from ahoo_swarm.policy import WAIVABLE, Lineage, Situation, waivable, waived_gates
from ahoo_swarm.receipts import Store

TICKET_NS = 3600 * 10**9
TTY_SECONDS, TRIES = 120.0, 3
TTY = "/dev/tty"
LETTERS = "abcdefghjkmnpqrstuvwxyz23456789"
ENDS = frozenset((";", "&&", "||", "|"))
MIN_REASON = 10


def _words(line: str) -> list:
    """The words of a command line. What separates two commands is a word of its own, also right behind another one."""
    lexer = shlex.shlex(line.replace("\\\n", " "), posix=True, punctuation_chars=";&|")
    lexer.whitespace_split, lexer.commenters = True, ""
    try:
        return list(lexer)
    except ValueError:
        return []


def _ends(rest: list) -> bool:
    """Whether a command is over before these words. The lexer cuts 2>&1 into three."""
    rest = rest[3:] if rest[:3] == ["2>", "&", "1"] else rest
    return not rest or rest[0] in ENDS


def _is_here(cwd: str, root: str) -> bool:
    """Whether a line ran in this repository. When nobody has said where it ran, nothing speaks against it; but a cd to a
    place that depends on that does not name one."""
    if not root or not cwd:
        return True
    root = os.path.realpath(root)
    return os.path.isabs(cwd) and os.path.commonpath((os.path.realpath(cwd), root)) == root


def _without_options(rest: list) -> list:
    """The words behind a cd from its directory on."""
    while rest[:1] in (["-L"], ["-P"]):
        rest = rest[1:]
    return rest[1:] if rest[:1] == ["--"] else rest


def _names_us(line: str, argv: list, cwd: str = "", root: str = "") -> bool:
    """Whether a command line that ran in `cwd` holds this very call. What the shell has filled in was not what the user saw."""
    words = _words(line)
    for index, word in enumerate(words):
        if word == "cd" and (index == 0 or words[index - 1] in ENDS):
            goal = _without_options(words[index + 1:])
            cwd = os.path.join(cwd, *goal[:1]) if _ends(goal[1:]) else cwd
        end = index + 1 + len(argv)
        if os.path.basename(word) == "swarm.py" and words[index + 1:end] == argv and _ends(words[end:]) and _is_here(cwd, root):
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


def _take(path: str) -> bool:
    """Whether a ticket was still there. A rename lets only one of two through that want it."""
    taken = path + ".used-" + secrets.token_hex(4)
    try:
        os.rename(path, taken)
    except OSError:
        return False
    with contextlib.suppress(OSError):
        os.unlink(taken)
    return True


def use_ticket(argv: list, root: str = "") -> int:
    """When the hook has asked the user about this very call in this repository, or 0 when it has not. Each ticket is good for one
    call; the older ones for the same go with it, because what they asked for was refused, or is done now."""
    folder, asked = os.path.join(base.state_root(), "hook-tickets"), 0
    try:
        names = sorted((name for name in os.listdir(folder) if name.endswith(".json")), reverse=True)
    except OSError:
        return 0
    for path in (os.path.join(folder, name) for name in names):
        ticket = _read_ticket(path)
        if ticket is None:
            continue
        if not 0 <= base.now_ns() - ticket["created_ns"] <= TICKET_NS:
            _take(path)
        elif ticket.get("subcommand") == argv[0] and _names_us(str(ticket.get("command_line")), argv, str(ticket.get("cwd") or ""), root):
            asked = max(asked, ticket["created_ns"]) if _take(path) else asked
    return asked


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
    """The user's word for this call, from the hook or from the terminal, or SwarmError with the command to type. The hook has
    asked before this call began: the time is that of the question, and what the word was about is shown now."""
    asked = use_ticket(argv, root)
    if asked:
        say(summary)
        return {"method": "hook", "at_ns": asked}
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


def _named(holds: list, uids: list, gates: list) -> dict:
    """{hold: the findings or gates that the call names for it}, when every one can be waived and has the names that it needs."""
    if uids and "open_blocking" not in holds:
        raise SwarmError("usage", "--finding applies only when waiving open_blocking")
    if gates and "gates_missing" not in holds:
        raise SwarmError("usage", "--gate applies only when waiving gates_missing")
    found = {hold: set({"open_blocking": uids, "gates_missing": gates}.get(hold, ())) for hold in holds}
    for hold, names in found.items():
        if hold not in WAIVABLE:
            raise SwarmError("usage", "%s cannot be waived; known: %s" % (hold, ", ".join(sorted(WAIVABLE))))
        if hold in ("open_blocking", "gates_missing") and not names:
            raise SwarmError("usage", "open_blocking takes --finding, gates_missing takes --gate (--gate '*' when the target declares none), "
                             "and nothing else takes either")
    return found


def _waived_before(situation: Situation, hold: str, names: set) -> dict | None:
    """The last waiver for this very tree that lets all of this go, as a call has left it that ended halfway."""
    line = Lineage(situation)
    if hold == "gates_missing" and not names <= waived_gates(line):
        return None  # they are declared otherwise by now, or the target has moved
    return next((w for w in reversed(line.waived(hold)) if names <= {*w["body"]["finding_uids"], *w["body"]["gate_ids"]}), None)


def _check_holds(situation: Situation, holds: list, uids: list, gates: list) -> tuple:
    """({hold to waive: its gaps, which nobody has to name}, {hold that was waived before: its waiver}, what is said of the others).
    A waiver has to be about something that holds now, also a cap: one in reserve would lift it before anybody has met it. Only a call
    for several holds may name some that were waived already, so that it can be made again when not all of them were written."""
    present, fresh, given, gone = waivable(situation), {}, {}, []
    for hold, names in _named(holds, uids, gates).items():
        unknown = names - set(present.get(hold, ()))
        if hold in present and not unknown:
            fresh[hold] = list(present[hold]) if hold == "coverage_gap" else []
            continue
        before = _waived_before(situation, hold, names) if len(holds) > 1 else None
        text = "%s does not hold this change now%s" % (hold, ": " + ", ".join(sorted(unknown)) if unknown else "")
        if before:
            given[hold] = before
        elif hold in present:
            raise SwarmError("usage", text)  # others of its kind do, so this is a wrong name
        else:
            gone.append(text)
    if gone and not given:
        raise SwarmError("usage", gone[0])
    return fresh, given, gone  # without the hold that was let go first, as risk_floor, another one may be gone too


def _on_a_line(gap: str) -> str:
    """A gap as it is shown. A model wrote it, and what it says must not look like another line of ours."""
    return " ".join(gap.split())


def _gaps_when(situation: Situation, confirmation: dict, gaps: list) -> list:
    """Those of the gaps that the user can have known: what the hook asked about was asked before the gaps were looked up."""
    if confirmation["method"] != "hook":
        return gaps
    then = replace(situation, receipts=[r for r in situation.receipts if r["created_ns"] <= confirmation["at_ns"]])
    return [gap for gap in waivable(then).get("coverage_gap", ()) if gap in gaps]


def _waive_body(hold: str, uids: list, gates: list, gaps: list, reason: str, confirmation: dict, situation: Situation) -> dict:
    body = {
        "hold": hold, "finding_uids": uids if hold == "open_blocking" else [],
        "gate_ids": gates if hold == "gates_missing" else [], "reason": reason, "confirmation": confirmation,
        "config_oid": situation.config_oid if hold == "gates_missing" and gates else None,
        "gaps": (gaps or None) if hold == "coverage_gap" else None,
    }
    if situation.declared == "high":
        body["declared_risk"] = "high"
    return body


def _write_all(store: Store, subject: dict, bodies: dict) -> dict:
    """{hold: path of its waiver}. When one cannot be written those before it count all the same, so the error says which these are."""
    written = {}
    for hold, body in bodies.items():
        try:
            written[hold] = store._write("waiver", subject, body, None)
        except SwarmError as error:
            if not written:
                raise
            done = "; ".join("%s in %s" % pair for pair in written.items())
            raise SwarmError(error.code, "%s, so %s is not waived. Already written: %s. The same call again does the rest" % (error, hold, done),
                             receipt="\n".join(written.values()))
    return written


def waive(store: Store, situation: Situation, learn: Callable, argv: list, root: str, hold, reason: str, uids: list, gates: list) -> str:
    """Let one or more holds go under a single user confirmation, writing one standard waiver receipt per hold. The paths of these in
    the order of the holds, one on a line, with those from before when the same call has ended halfway."""
    reason = _check_reason(reason)
    holds = [hold] if isinstance(hold, str) else list(dict.fromkeys(hold))
    (fresh, given, _), subject = _check_holds(situation, holds, uids, gates), situation.subject
    hold_label = ", ".join(holds)
    summary = "ahoo-swarm waive\n  repository: %s\n  tree:       %s\n  target:     %s\n  hold:       %s %s\n  reason:     %s" % (
        store.repo_id, subject["head_tree"], subject["target_ref"], hold_label, " ".join(uids + gates), reason)
    summary += "".join("\n  before:     %s was waived already, and is not once more" % name for name in given)
    gaps = fresh.get("coverage_gap", [])
    summary += "".join("\n  gap:        " + _on_a_line(gap) for gap in gaps)
    confirmation = confirm(argv, summary, root)
    if gaps:
        gaps = _gaps_when(situation, confirmation, gaps)

    with store.locked():
        fresh, given, gone = _check_holds(learn(store._load_unlocked()), holds, uids, gates)
        unseen = sorted(set(fresh.get("coverage_gap", [])) - set(gaps))
        if unseen:
            raise SwarmError("usage", "nothing was waived, because an approval with another gap came while the user was asked: %s. "
                             "Show them this one too, and ask again" % "; ".join(map(_on_a_line, unseen)))
        for text in gone:
            say("ahoo-swarm: note: %s, so there is nothing to waive" % text)
        paths = {h: os.path.join(store.receipts, receipts._file_name(waiver)) for h, waiver in given.items()}
        paths.update(_write_all(store, subject, {h: _waive_body(h, uids, gates, gaps, reason, confirmation, situation) for h in fresh}))
        return "\n".join(paths[h] for h in holds if h in paths)


def consent(store: Store, argv: list, root: str, action: str, backend: str, destination: str, read_boundary: str = "snapshot") -> str:
    """Allow or forbid that this repository is sent to a destination. The path of the receipt."""
    summary = "ahoo-swarm consent\n  repository: %s\n  action:     %s\n  The whole tree of every reviewed commit goes to: %s (%s)" % (
        store.repo_id, action, destination, backend)
    if read_boundary == "machine":
        summary += "\n  read_boundary: machine (read-only sandbox blocks writes and network, not host reads outside the snapshot)"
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
