"""Record: what a finished run means for the state of its scope."""

from __future__ import annotations

import json
import os

from cb.core import CLI_LOCK_TIMEOUT, EX_REFUSED, MAX_STALLS, REVIEW_ROLES, ROLES, StateUnavailable, _Lock, _breakers_dir
from cb.core import _is_synthetic, _now, _sanitize_text, _warn, atomic_write_json, sanitize_message_token
from cb.gitctx import resolve_git_context
from cb.commits import _add_head, _closing_head, _seen_commit, _work_commit
from cb.state import _event, _fresh_fixes, _fresh_implement, _fresh_tests, _load_entry, _load_repo, _log_event
from cb.state import _new_repo_state, _new_scope_state, _reset_lineage, _save_state, _scope_file_name
from cb.messages import format_breaker_directive
from cb.slices import _changed_production_files, _entry_rank, _has_seen_whole_change, _tests_of
from cb.rounds import _add_to_round, _apply_ledger, _close_breaker, _has_unchecked, _is_adverse, _is_blocking
from cb.rounds import _is_new_subject, _judge_round, _log_review, _mark_rework, _new_cycle, _new_severe, _norm_finding_file
from cb.rounds import _open_note, _read_receipt, _read_review, converged, is_incomplete, ledger_open, route, trip
from cb.view import _entry_info, _strictest
from cb.preflight import _checked_ticket, _circuit_field

INTEGRITY_STATUSES = ("wrong_model", "tree_modified")

MAX_SESSION_ALIASES = 20
# How an implement run ends that was only cut short: the next one goes on with it, and that is no stall yet.
CONTINUATION_STATUSES = ("timeout", "error_max_budget_usd")
MAX_CONTINUATIONS = 3
MAX_IMPLEMENTED = 500  # production files that are noted down behind an implement run
MAX_UNLISTED = 20  # changed files that a reviewer did not list, of which the log keeps the names


def _add_aliases(st: dict, aliases: list[str]) -> None:
    """Remember the names of this scope: all branches and slices, and the newest sessions."""
    merged = [a for a in st["aliases"] if a not in aliases or not a.startswith("session:")]
    merged += [a for a in aliases if a not in merged]
    sessions = [a for a in merged if a.startswith("session:")]
    dropped = set(sessions[:-MAX_SESSION_ALIASES])
    st["aliases"] = [a for a in merged if a not in dropped]


def _record_implement(
    st: dict, active: dict | None, receipt: dict, receipt_path: str, resolved_related: bool, log,
    head_sha: str | None = None, where: str = "", implemented: dict | None = None,
) -> bool:
    """Count a finished implement run; True when it tripped the breaker.

    `implemented` is what _implemented() says of the change now that the run is over. A run that was only cut short is no
    stall: the next one goes on with it. But it has built nothing yet that could be verified or reviewed either.
    """
    is_scope = receipt.get("status") == "scope_violation" or receipt.get("scope_violated") is True
    try:
        paid = float(receipt.get("session_cost_usd") or 0) > 0
    except (TypeError, ValueError):
        paid = False
    status = receipt.get("status")
    if not (is_scope or paid or status == "ok" or status in CONTINUATION_STATUSES):
        return False  # it never got to work, so it did not stall either
    settled = bool(st["rounds"]) and converged(st["rounds"][-1]) and not ledger_open(st)
    if settled and st["breaker"] is None and not resolved_related:
        # What follows an approved review builds something new. It is no fix, and inherits no stall.
        st["rounds"], st["implement"], st["fixes"] = [], _fresh_implement(), _fresh_fixes()
        st["continuation"] = None

    if status in CONTINUATION_STATUSES and not is_scope:
        count = (st["continuation"]["count"] if st["continuation"] else 0) + 1
        sid = str(receipt.get("session_id") or "")
        st["implement"]["pending"] = None
        st["continuation"] = {"count": count, "session_id": sid, "status": status, "ts": _now()}
        if count < MAX_CONTINUATIONS:
            text = "IMPLEMENT_CONTINUES %d/%d status=%s: resume with claude-run.sh implement -r %s, or start a fresh implement run"
            _warn(text % (count, MAX_CONTINUATIONS, status, sanitize_message_token(sid)))
            return False
        reason = "%d continuations in a row, and no implement run has finished (last: %s)" % (count, status)
        log("trip", "", trip(st, "implement_runaway", "architect", "block", reason, receipt_path, head_sha, where))
        return True
    st["continuation"] = None

    if status == "ok" and not is_scope:
        was_judged = any(not is_incomplete(r) for r in st["rounds"])
        fixes_something = was_judged or st["breaker"] is not None or st["implement"]["fix_ok"] or resolved_related
        if fixes_something or ledger_open(st):
            _mark_rework(st, "implement")
        if st["breaker"] is not None:
            log("clear", "implement finished", st["breaker"])
            _close_breaker(st)
        st["cycle_id"] += 1
        st["reset_seq"] += 1
        st["rounds"] = []
        st["tests"] = _fresh_tests()
        st["implement"]["pending"] = "fix" if fixes_something else "build"
        st["fixes"]["unreviewed"] = fixes_something
        st["implemented"] = implemented
        if fixes_something:
            st["implement"]["fix_ok"] = True
        if active:
            st["slices"][active["slice_id"]]["routed"] = "implement"
        return False

    st["implement"]["stalls"] += 1
    stalls = st["implement"]["stalls"]
    if is_scope:
        action = "architect" if stalls >= MAX_STALLS else route(st, "scope_violation")
        breaker = trip(st, "scope_violation", action, "block", "implement left its slice", receipt_path, head_sha, where)
    elif stalls >= MAX_STALLS:
        reason = "implement ended without a result %d times (last: %s)" % (stalls, status)
        breaker = trip(st, "implement_stall", "architect", "block", reason, receipt_path, head_sha, where)
    else:
        return False
    log("trip", "", breaker)
    return True


def _change_of_ticket(gitdir: str, ticket: dict, tests: list[str] | None) -> dict[str, dict] | None:
    """The production files that the checkout of a finished run has changed, as _changed_production_files() says it."""
    cwd = ticket.get("cwd") or ""
    ctx = resolve_git_context(cwd) if cwd else None
    if ctx is None or ctx["git_common_dir"] != os.path.realpath(gitdir):
        return None
    return _changed_production_files(cwd, gitdir, ticket.get("base") or "", "", tests)[1]


def _implemented(gitdir: str, ticket: dict, tests: list[str] | None, head_sha: str) -> dict | None:
    """{head, files: {path: changed lines}} of the whole change behind an implement run, or None when git cannot tell.

    What comes later is held against it: see relock_reason() in change-evidence.py. `more` says how many files are not
    listed any more.
    """
    files = _change_of_ticket(gitdir, ticket, tests)
    if files is None:
        return None
    kept = {rel: files[rel]["lines"] for rel in sorted(files)[:MAX_IMPLEMENTED]}
    more = len(files) - len(kept)
    return {"head": head_sha, "files": kept, **({"more": more} if more else {})}


def _unlisted_files(gitdir: str, ticket: dict, raw, tests: list[str] | None) -> list[str]:
    """The changed production files that a review does not name among those it has read; [] when it names none at all."""
    output = raw.get("structured_output") if isinstance(raw, dict) else None
    listed = output.get("reviewed_files") if isinstance(output, dict) else None
    if not isinstance(listed, list):
        return []
    named = {_norm_finding_file(name, ticket.get("cwd") or "") for name in listed if isinstance(name, str)}
    return [rel for rel in _change_of_ticket(gitdir, ticket, tests) or {} if rel not in named]


def _record_architect(st: dict, active: dict | None, resolved_related: list, log) -> None:
    """A slice has its design now. It starts over as well, but only when a breaker had asked for it."""
    if active:
        entry = st["slices"][active["slice_id"]]
        if _entry_rank(entry) >= 4 and not entry.get("arch_routed"):
            entry["routed"] = None  # what was built before the first design of a T4 slice does not implement it
            st["implement"]["pending"] = None
        entry["arch_routed"] = "architect"
    st["continuation"] = None  # whatever was cut short, it goes on by this design
    if st["breaker"] is None and not resolved_related:
        return
    # What reviews have run into is moot in another design. A breaker armed by hand says nothing about findings, and
    # one that only directs has not stopped anybody because of them.
    rules = list(resolved_related) + ([st["breaker"]["rule"]] if _is_blocking(st["breaker"]) else [])
    _mark_rework(st, "architect")
    if st["breaker"] is not None:
        log("clear", "architect finished", st["breaker"])
        _close_breaker(st)
    st["reset_seq"] += 1
    _new_cycle(st, settled=any(rule != "manual" for rule in rules))
    if active:
        st["slices"][active["slice_id"]]["routed"] = None


def _resolve_related(gitdir: str, ticket: dict, role: str, events: list) -> list:
    """Clear the breakers that preflight found under another scope of this work, if `role` is their action.

    Returns their rules.
    """
    resolved = []
    for rel in ticket.get("related") or []:
        entry = _load_entry(os.path.join(_breakers_dir(gitdir), os.path.basename(rel["file"])), _new_scope_state(""))
        st = entry["state"]
        breaker = st["breaker"] if st else None
        if breaker is None or breaker["trip_seq"] != rel["trip_seq"]:
            continue
        if role == "implement" and breaker["required_action"] != "implement":
            continue
        loaded_seq = st["seq"]
        _close_breaker(st)
        st["reset_seq"] += 1
        _new_cycle(st, settled=role == "architect" and breaker["rule"] != "manual")
        _mark_rework(st, role)
        if role == "implement":
            st["implement"]["fix_ok"] = True
        _save_state(entry["path"], st, loaded_seq)
        events.append(_event("clear", st["scope_key"], "runner:" + role, role + " finished", breaker, st["seq"]))
        resolved.append(breaker["rule"])
    return resolved


def _trip_repository(gitdir: str, ticket: dict, status: str, receipt_path: str, events: list) -> tuple[bool, dict | None]:
    """Open the breaker of the whole repository; (whether its state could be read, what is open there now)."""
    repo = _load_repo(gitdir)
    if repo["corrupt"] is None:
        rst = repo["state"] or _new_repo_state()
        loaded_seq = rst["seq"]
        head_sha = _work_commit(gitdir, ticket.get("cwd") or "")
        breaker = trip(rst, "cli_integrity", "doctor", "block", status, receipt_path, head_sha, gitdir)
        _save_state(repo["path"], rst, loaded_seq)
        repo["state"] = rst
        events.append(_event("trip", "repo", "runner:" + ticket["role"], status, breaker, rst["seq"]))
    return repo["corrupt"] is None, _entry_info(repo)


def _is_stale(st: dict, ticket: dict, subject: str) -> bool:
    """Whether a run belongs to a cycle that is over, and so counts for nothing any more."""
    if st["cycle_id"] == ticket.get("cycle_id"):
        return False
    is_reset = st["reset_seq"] != ticket.get("reset_seq", 0)
    if ticket["role"] in REVIEW_ROLES:
        # Without a reset only reviews were counted since: the first one of a new tree began the cycle that this belongs to.
        return is_reset or not st["rounds"] or st["rounds"][-1]["subject"] != subject
    return is_reset and ticket["role"] == "implement"


def _note_review(st: dict, done: dict, active: dict | None) -> None:
    """Log what a finished review says, and leave it in `done` as `review`, with its `row` and the `previous` one.

    Also when it is stale for the rounds: what it says about this very code stays said.
    """
    gitdir, ticket, receipt = done["gitdir"], done["ticket"], done["receipt"]
    review = _read_review(done["raw"], receipt, ticket.get("cwd") or "", done["receipt_path"])
    previous = st["review_log"][-1] if st["review_log"] else None
    row = _log_review(st, done["sid"], receipt, review, done["receipt_path"], ticket, done["head_sha"])
    if _is_adverse(row):
        _mark_rework(st, "blocked_review")
    unlisted = _unlisted_files(gitdir, ticket, done["raw"], _tests_of(st, active))
    if unlisted:  # worth knowing, but no reason to hold anything
        row["missing_reviewed_files"] = unlisted[:MAX_UNLISTED]
        _warn("REVIEW_COVERAGE: %d changed production file(s) not listed" % len(unlisted))
    done.update(review=review, previous=previous, row=row)


def _apply_findings(st: dict, done: dict, open_only: bool) -> None:
    cwd = done["ticket"].get("cwd") or ""
    _apply_ledger(st, done["sid"], done["raw"], done["review"], done["receipt"], done["subject"], cwd, open_only=open_only)


def _count_review(st: dict, done: dict, active: dict | None, log) -> bool:
    """Count a review that _note_review() has logged; True when it tripped the breaker."""
    gitdir, ticket, receipt, review, row = (done[k] for k in ("gitdir", "ticket", "receipt", "review", "row"))
    if _is_new_subject(st, done["previous"], receipt, done["subject"]):
        st["lineage"]["rounds"] += 1
        if st["lineage"]["rounds"] >= 2:
            _mark_rework(st, "round2")
    _add_to_round(st, done["sid"], review, done["subject"])
    before = {k: dict(e) for k, e in st["findings_ledger"].items() if e["status"] == "open"}
    _apply_findings(st, done, open_only=is_incomplete(st["rounds"][-1]) or _has_unchecked(review))
    closed_head = _closing_head(gitdir, receipt, done["known_as"])
    tripped = _judge_round(
        st, active, review, log, closed_head, ticket.get("contract_sha256") or "", in_force=ticket.get("in_force"),
        severe_new=_new_severe(before, st), head_sha=done["head_sha"], where=gitdir,
    )
    # Only somebody who has never seen this code before, has looked at all of it now, and has nothing to say against
    # it, ends its history.
    is_fresh = row["role"] == "review" and row["independence"] == "fresh" and row["sound"]
    is_settled = converged(st["rounds"][-1]) and not ledger_open(st)
    if is_fresh and is_settled and _has_seen_whole_change(gitdir, ticket, receipt):
        st["lineage"] = _reset_lineage(st["lineage"], receipt["base_sha"])
    return tripped


def _count_run(st: dict, done: dict, active: dict | None, events: list, log) -> tuple[bool, str, str]:
    """Count a finished run: (whether it tripped the breaker, why it did not count, what a review leaves open)."""
    gitdir, ticket, receipt, head_sha = done["gitdir"], done["ticket"], done["receipt"], done["head_sha"]
    role, ok, is_review = ticket["role"], receipt.get("status") == "ok", ticket["role"] in REVIEW_ROLES
    stale, tripped, reason, left = done["stale"], False, "", ""
    if ok and done["sid"]:
        st["session_roles"].setdefault(done["sid"], "review" if role == "rereview" else role)
    if ok and is_review:
        _note_review(st, done, active)
    if is_review and not ok:
        reason = "not counted: status %s" % receipt.get("status")
    elif stale:
        reason = "not counted: it belongs to cycle %s, now is %s" % (ticket.get("cycle_id"), st["cycle_id"])
        log("stale", reason, None)
        if is_review:  # It counts for no round, but what it has found does not get lost.
            _apply_findings(st, done, open_only=True)
    elif is_review:
        tripped = _count_review(st, done, active, log)
    elif role == "implement":
        if ok and _is_blocking(st["breaker"]) and st["breaker"]["required_action"] == "architect":
            reason = "escalated to the architect while implement was running"
        else:
            related = ok and bool(_resolve_related(gitdir, ticket, role, events))
            built = _implemented(gitdir, ticket, _tests_of(st, active), head_sha) if ok else None
            tripped = _record_implement(st, active, receipt, done["receipt_path"], related, log, head_sha, gitdir, built)
    elif role == "architect" and ok:
        _record_architect(st, active, _resolve_related(gitdir, ticket, role, events), log)
    if ok and is_review:
        left = _open_note(st)
        if left and (stale or converged(st["rounds"][-1])):
            _warn("REVIEW_NOT_SETTLED: " + _sanitize_text(left, 600))
    return tripped, reason, left


def _record_locked(
    gitdir: str, ticket: dict, receipt: dict, raw, subject: str, receipt_path: str
) -> tuple[int, dict, dict | None]:
    """Apply a finished run to the state. Returns the exit code, the `circuit_breaker` field and its breaker."""
    role, status = ticket["role"], receipt.get("status")
    sid = str(receipt.get("session_id") or ticket.get("session_id") or "")
    actor = "runner:" + role
    scope_key = ticket.get("scope_key") or ("session:" + sid if sid else "")
    if not scope_key:
        raise StateUnavailable("neither the ticket nor the receipt names a scope")
    name = os.path.basename(ticket.get("breaker_file") or "") or _scope_file_name(scope_key)
    path = os.path.join(_breakers_dir(gitdir), name)
    entry = _load_entry(path, _new_scope_state(scope_key))
    view = {"scope_key": scope_key, "path": path, "state": entry["state"], "active": None}
    events: list = []

    def finish(code: int, tripped: bool, info: dict | None, reason: str = "") -> tuple[int, dict, dict | None]:
        for ev in events:
            _log_event(gitdir, ev)
        reason = reason or (info["reason"] if info else "")
        return code, _circuit_field("record", False, "OPEN" if info else "CLOSED", view, info, reason, tripped), info

    # The CLI ran another model or wrote where it must not: nothing it says can be trusted, in any scope.
    if status in INTEGRITY_STATUSES:
        return finish(EX_REFUSED, *_trip_repository(gitdir, ticket, status, receipt_path, events))

    if entry["corrupt"] is not None:
        return finish(EX_REFUSED, False, _entry_info(entry))
    st = entry["state"] or _new_scope_state(scope_key)
    loaded_seq = st["seq"]
    view["state"] = st

    def log(event: str, reason: str, breaker: dict | None) -> None:
        events.append(_event(event, scope_key, actor, reason or (breaker or {}).get("reason") or "", breaker, st["seq"]))

    # The slice that preflight chose. Its snapshot is there, unless the state file was moved aside meanwhile.
    active = ticket.get("routing")
    if active:
        # What the change has raised the tier to is asked of the change each time, and never stored.
        known = {k: v for k, v in active.items() if k not in ("slice_id", "effective_tier")}
        st["slices"].setdefault(active["slice_id"], dict(known, closed=False))
        view["active"] = active

    names = [a for a in ticket.get("aliases") or [] if not a.startswith("session:")]
    _add_aliases(st, names + (["session:" + sid] if sid else []))
    # The branch of this run before any other name of the scope.
    known_as = list(dict.fromkeys(names + st["aliases"]))
    head_sha = _seen_commit(gitdir, ticket, receipt, known_as)
    _add_head(st, head_sha, cwd=gitdir)
    done = {
        "gitdir": gitdir, "ticket": ticket, "receipt": receipt, "raw": raw, "subject": subject, "receipt_path": receipt_path,
        "sid": sid, "known_as": known_as, "head_sha": head_sha, "stale": _is_stale(st, ticket, subject),
    }
    tripped, reason, left = _count_run(st, done, active, events, log)

    _save_state(path, st, loaded_seq)
    for ev in events:
        if ev["scope_key"] == scope_key:
            ev["seq"] = st["seq"]
    if active:
        view["active"] = dict(st["slices"][active["slice_id"]], slice_id=active["slice_id"])
        view["active"]["effective_tier"] = active.get("effective_tier")  # as preflight has found it
    info = _entry_info({"path": path, "state": st, "corrupt": None, "scope_key": scope_key})
    if tripped:
        return finish(EX_REFUSED, True, info, reason)
    # Tripped by another run meanwhile: a run that finished says so as well. One that failed by itself does
    # not: its status is the news, and claude-run.sh exits with 1 for that.
    blocked = [i for i in (info, _entry_info(_load_repo(gitdir))) if i and i["level"] == "block"]
    if blocked and ((status == "ok" and role in REVIEW_ROLES + ("implement",)) or (done["stale"] and role == "implement")):
        return finish(EX_REFUSED, False, _strictest(blocked), reason)
    return finish(0, False, info, reason or ("" if info else left))


def cmd_record(args) -> int:
    receipt_path = os.path.abspath(args.receipt)
    try:
        receipt = _read_receipt(receipt_path)
    except (OSError, ValueError) as exc:
        raise StateUnavailable("cannot read receipt %s: %s" % (receipt_path, exc))

    def store(circuit: dict) -> None:
        receipt["circuit_breaker"] = circuit
        try:
            atomic_write_json(receipt_path, receipt, mode=0o600)
        except OSError as exc:
            raise StateUnavailable("cannot write receipt %s: %s" % (receipt_path, exc))

    synthetic = _is_synthetic()
    try:
        with open(args.ticket, "r", encoding="utf-8") as f:
            ticket = json.load(f)
        if not isinstance(ticket, dict) or ticket.get("role") not in ROLES:
            raise ValueError("not a ticket of preflight")
    except (OSError, ValueError) as exc:
        reason = "cannot read ticket: %s" % exc
        store(_circuit_field("record", synthetic, "UNAVAILABLE", {}, None, reason))
        raise StateUnavailable(reason)
    synthetic = synthetic or ticket.get("synthetic") is True
    if ticket.get("unavailable"):
        store(_circuit_field("record", synthetic, "UNAVAILABLE", {}, None, ticket["unavailable"]))
        return 0

    view = {"scope_key": ticket.get("scope_key"), "path": ticket.get("breaker_file"), "active": ticket.get("routing")}
    if synthetic:
        entry = _load_entry(view["path"], _new_scope_state(view["scope_key"])) if view["path"] else None
        info = _entry_info(entry)
        view["state"] = entry["state"] if entry else None
        reason = info["reason"] if info else "synthetic run, not counted"
        store(_circuit_field("record", True, "OPEN" if info else "CLOSED", view, info, reason))
        return 0

    raw = None
    if args.raw:
        try:
            with open(args.raw, "r", encoding="utf-8", errors="surrogateescape") as f:
                raw = json.load(f)
        except (OSError, ValueError) as exc:
            _warn("WARNING: findings not readable, counting them by the receipt: %s" % exc)
    try:
        gitdir = ticket.get("gitdir")
        if not isinstance(gitdir, str) or not os.path.isdir(gitdir):
            raise StateUnavailable("this ticket names no git directory")
        with _Lock(gitdir, CLI_LOCK_TIMEOUT):
            nonce_file = _checked_ticket(gitdir, ticket)
            code, circuit, info = _record_locked(gitdir, ticket, receipt, raw, args.subject, receipt_path)
            try:
                os.unlink(nonce_file)  # not before: when the state could not be written, this ticket may try again
            except OSError as exc:
                raise StateUnavailable("cannot use up the nonce of this ticket: %s" % exc)
    except StateUnavailable as exc:
        store(_circuit_field("record", False, "UNAVAILABLE", view, None, str(exc)))
        raise
    store(circuit)
    if code == EX_REFUSED:
        _warn(format_breaker_directive(info))
    return code
