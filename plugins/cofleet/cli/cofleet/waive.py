from __future__ import annotations
# What only the user decides: to let a hold go. This keeps an agent from doing it by mistake. Whoever works as the same user can
# get around it, so the last word is with the server that takes the push.

import os
import re
import select
import shlex
import sys
from typing import Callable

from cofleet import base, receipts
from cofleet.base import CLI_DIR, SwarmError, say
from cofleet.forge import DeliveryError
from cofleet.policy import WAIVABLE, Lineage, Situation, bound_gap, gaps_by_vote, waivable, waived_gates
from cofleet.receipts import Store, is_legacy_medium_only

TTY_SECONDS = 120.0
TTY = "/dev/tty"
SESSION = "ANTIGRAVITY_CONVERSATION_ID"  # set where hooks/confirm-hook.py has asked before the call began. No child of ours gets it
MIN_REASON = 10
SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def ask_terminal(summary: str) -> bool | None:
    """Whether somebody at the terminal wants it; None without a terminal. Anything but a yes is a no."""
    try:
        descriptor = os.open(TTY, os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return None
    try:
        if not os.isatty(descriptor):
            return None
        os.write(descriptor, ("%s\nGo on? [y/N] " % base.printable(summary)).encode("utf-8", "replace"))
        ready, _, _ = select.select([descriptor], [], [], TTY_SECONDS)
        return bool(ready) and os.read(descriptor, 256).decode("utf-8", "replace").strip().lower() in ("y", "yes")
    finally:
        os.close(descriptor)


def confirm(argv: list, summary: str, cwd: str) -> dict:
    """The user's word for this call, or SwarmError with the command to type in `cwd`. In a conversation of Antigravity its hook has asked them
    before the call began, and what their word was about is shown now. Nobody sits at a terminal that it may give us, so none is looked for.
    Elsewhere they are asked at the terminal."""
    if os.environ.get(SESSION):
        say(summary)
        return {"method": "hook", "at_ns": base.now_ns()}
    answer = ask_terminal(summary)
    if answer:
        return {"method": "tty", "at_ns": base.now_ns()}
    command = [os.path.abspath(sys.executable or "python3"), "-B", "-I", os.path.join(CLI_DIR, "cofleet.py"), *argv]
    why = "nobody confirmed it" if answer is False else "nobody can be asked here"
    raise SwarmError("confirmation_required", "%s. The user can run this in a terminal:\ncd %s && %s" % (
        why, shlex.quote(cwd), shlex.join(command)))


def _check_reason(reason: str | None) -> str:
    if not reason or len(reason.strip()) < MIN_REASON:
        raise SwarmError("usage", "--reason needs at least %d characters that say why" % MIN_REASON)
    return reason.strip()


def _check_head(situation: Situation, expect_head: str | None) -> None:
    """Whether the change is still the commit that the user was shown, when the call names one. What came after it nobody has let go."""
    current = situation.subject["head_sha"]
    if expect_head is None or expect_head == current:
        return
    if not SHA.fullmatch(expect_head):
        raise SwarmError("usage", "--expect-head takes the whole SHA of a commit, which is 40 or 64 lowercase hex digits")
    raise DeliveryError("plan_drift", "HEAD moved (%s != %s); inspect the new commit before waiving" % (current[:12] or "nothing", expect_head[:12]))


def _on_a_line(gap: str) -> str:
    """A gap as it is shown. A model wrote it, and what it says must not look like another line of ours."""
    return " ".join(gap.split())


def _refuse_news(news: list) -> None:
    if news:
        raise SwarmError("usage", "nothing was waived, because an approval with another gap came while the user was asked: %s. "
                         "Show them this one too, and ask again" % "; ".join(map(_on_a_line, news)))


def _check_votes(situation: Situation, votes: list) -> None:
    """Whether the call names every approval whose gaps it would let go. The hook asks before the call begins, so only these names tell which
    gaps the user has seen: one that came while they were asked is not among them. At a terminal the gaps are shown here, and no name is needed."""
    line = Lineage(situation)
    now = gaps_by_vote(line, line.risk()[0])
    if not votes:
        if os.environ.get(SESSION):
            raise SwarmError("usage", "coverage_gap takes --review with the id of each approval whose gaps the user was shown; now: %s" % ", ".join(now))
        return
    unknown = set(votes) - {r["id"] for r in line.reviews if line.same_tree(r)
                            and (r["body"]["outcome"] == "approved" or line.is_cleared(r) or line.is_waived_clear(r) or is_legacy_medium_only(r))
                            and line.open_gaps(r)}
    if unknown:
        raise SwarmError("usage", "no approval of this very tree with an open gap: %s; now: %s" % (", ".join(sorted(unknown)), ", ".join(now)))
    _refuse_news(["%s (%s)" % ("; ".join(gaps), name) for name, gaps in now.items() if name not in votes])


def _named(holds: list, uids: list, gates: list, votes: list) -> dict:
    """{hold: the findings or gates that the call names for it}, when every one can be waived and has the names that it needs."""
    if votes and "coverage_gap" not in holds:
        raise SwarmError("usage", "--review applies only when waiving coverage_gap")
    if uids and "open_blocking" not in holds:
        raise SwarmError("usage", "--finding applies only when waiving open_blocking")
    if gates and "gates_missing" not in holds:
        raise SwarmError("usage", "--gate applies only when waiving gates_missing")
    found = {hold: set({"open_blocking": uids, "gates_missing": gates}.get(hold, ())) for hold in holds}
    for hold, names in found.items():
        if hold not in WAIVABLE:
            raise SwarmError("usage", "%s cannot be waived; known: %s" % (hold, ", ".join(sorted(WAIVABLE))))
        if hold in ("open_blocking", "gates_missing") and not names:
            raise SwarmError("usage", "open_blocking takes --finding, gates_missing takes --gate, and nothing else takes either")
    return found


def _waived_before(situation: Situation, hold: str, names: set) -> dict | None:
    """The last waiver for this very tree that lets all of this go, as a call has left it that ended halfway."""
    line = Lineage(situation)
    if hold == "gates_missing" and not names <= waived_gates(line):
        return None  # they are declared otherwise by now, or the target has moved
    return next((w for w in reversed(line.waived(hold)) if names <= {*w["body"]["finding_uids"], *w["body"]["gate_ids"]}), None)


def _check_holds(situation: Situation, holds: list, uids: list, gates: list, votes: list) -> tuple:
    """({hold to waive: its gaps, of the approvals in `votes`}, {hold that was waived before: its waiver}, what is said of the others).
    A waiver has to be about something that holds now, also a cap: one in reserve would lift it before anybody has met it. Only a call
    for several holds may name some that were waived already, so that it can be made again when not all of them were written."""
    present, fresh, given, gone = waivable(situation), {}, {}, []
    for hold, names in _named(holds, uids, gates, votes).items():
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
    if "coverage_gap" in fresh:
        _check_votes(situation, votes)
    return fresh, given, gone  # without the hold that was let go first, as risk_floor, another one may be gone too


def _open_gaps(situation: Situation) -> list:
    """[(id of the approval that leaves it open, gap)] of what holds the change now. When another one is relied on later, as with a higher
    risk, what that leaves open is for the user again, also when it says the same."""
    line = Lineage(situation)
    return [(vote_id, gap) for vote_id, gaps in gaps_by_vote(line, line.risk()[0]).items() for gap in gaps]


def _waive_body(hold: str, uids: list, gates: list, reason: str, confirmation: dict, situation: Situation) -> dict:
    body = {
        "hold": hold, "finding_uids": uids if hold == "open_blocking" else [],
        "gate_ids": gates if hold == "gates_missing" else [], "reason": reason, "confirmation": confirmation,
        "config_oid": situation.config_oid if hold == "gates_missing" and gates else None,
        "gaps": [bound_gap(*pair) for pair in _open_gaps(situation)] if hold == "coverage_gap" else None,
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


def waive(store: Store, situation: Situation, learn: Callable, argv: list, cwd: str, hold, reason: str, uids: list, gates: list, votes: list,
          expect_head: str | None = None) -> str:
    """Let one or more holds go under a single user confirmation, writing one standard waiver receipt per hold. The paths of these in
    the order of the holds, one on a line, with those from before when the same call has ended halfway. With `expect_head` only for that
    commit: what `learn` gives then has to name HEAD as it is by that time."""
    reason = _check_reason(reason)
    _check_head(situation, expect_head)
    holds = [hold] if isinstance(hold, str) else list(dict.fromkeys(hold))
    (fresh, given, _), subject = _check_holds(situation, holds, uids, gates, votes), situation.subject
    hold_label = ", ".join(holds)
    summary = "cofleet waive\n  repository: %s\n  tree:       %s\n  target:     %s\n  hold:       %s %s\n  reason:     %s" % (
        store.repo_id, subject["head_tree"], subject["target_ref"], hold_label, " ".join([*uids, *gates, *votes]), reason)
    summary += "".join("\n  before:     %s was waived already, and is not once more" % name for name in given)
    summary += "".join("\n  gap:        " + _on_a_line(gap) for gap in fresh.get("coverage_gap", []))
    shown = _open_gaps(situation)
    confirmation = confirm(argv, summary, cwd)

    with store.locked():
        known = learn(store._load_unlocked())
        _check_head(known, expect_head)
        fresh, given, gone = _check_holds(known, holds, uids, gates, votes)
        if "coverage_gap" in fresh:  # by the approval and not by its words: another one that says the same was not shown either
            _refuse_news(sorted({pair[1] for pair in _open_gaps(known) if pair not in shown}))
        for text in gone:
            say("cofleet: note: %s, so there is nothing to waive" % text)
        paths = {h: os.path.join(store.receipts, receipts._file_name(waiver)) for h, waiver in given.items()}
        paths.update(_write_all(store, subject, {h: _waive_body(h, uids, gates, reason, confirmation, known) for h in fresh}))
        return "\n".join(paths[h] for h in holds if h in paths)


def main_broken(store: Store, action: str, target_ref: str, reason: str | None) -> str:
    """Tell everybody who works here that the target is broken, or no longer. Nobody has to confirm that."""
    reason = _check_reason(reason)
    say("cofleet: %s is marked as %s here" % (target_ref, "broken" if action == "arm" else "sound"))
    return store.append("main_broken", None, {
        "action": {"arm": "armed", "clear": "cleared"}[action], "target_ref": target_ref, "reason": reason})
