"""Preflight: whether a run may start, and the ticket with which `record` counts it."""

from __future__ import annotations

import json
import os
import re
import time

from cb.core import CLI_LOCK_TIMEOUT, EX_REFUSED, EX_USAGE, MAX_STALLS, RECEIPT_VERSION, REVIEW_ROLES, ROLES, ROUTED_MIN_TIER
from cb.core import SCHEMA, STAGE_ACTION, StateUnavailable, TICKET_SCHEMA, TIER_NAMES, UsageError, _Lock, _collab
from cb.core import _is_synthetic, _list_names, _now, _warn, atomic_write_json, sanitize_message_token, tier_rank
from cb.gitctx import _common_dir, resolve_git_context
from cb.commits import _add_head, _work_commit
from cb.paths import _change_evidence
from cb.state import _event, _log_event, _plugin_version, _repo_name, _save_state, swarm_active
from cb.messages import _asked_by, _refusal_message
from cb.slices import _change_lines, _grade, _stage
from cb.rounds import ledger_open, trip
from cb.view import _breaker_info, _checkout, _resolve_run, _strictest, _view

# What a stored blocking breaker refuses, by its required_action. Any other action
# (`doctor`, or none for state_corrupt) refuses every role.
REFUSED_ROLES = {"implement": ("review", "rereview"), "architect": ("implement", "review", "rereview")}
TICKET_MAX_AGE = 7 * 24 * 3600  # seconds after which nobody records a run any more

UNKNOWN_BASE = "cannot determine the base of this change; pass -M <base>"


def _graded_change(gitdir: str, run: dict, active: dict | None, evidence: dict) -> dict[str, dict] | None:
    """The second of _changed_production_files() for a run, by the tests of the slice; git is asked once per `evidence`."""
    if "changed" not in evidence:
        evidence["changed"] = _change_lines(run["cwd"], run["base"], active["base_sha"] if active else "")
    root, lines = evidence["changed"]
    if lines is None:
        return None
    test_paths = active["test_paths"] if active else None
    graded, key = evidence.setdefault("graded", {}), json.dumps(test_paths or [])
    if key not in graded:
        graded[key] = _grade(lines, root, gitdir, test_paths)
    return graded[key]


def _names_of(files: dict) -> str:
    """Changed files in short, or ""."""
    more = " and %d more" % (len(files) - 1) if len(files) > 1 else ""
    return next(iter(files)) + more if files else ""


def _live_routing(
    gitdir: str, run: dict, st: dict, active: dict | None, evidence: dict, shipping: bool = False
) -> tuple[str, str]:
    """(the stage that a slice is held at, why), ("", "") for none, by its snapshot and by what has changed so far.

    A contract can name too low a tier, and a change can outgrow the one that it began with. So the change itself has a
    say: it has a lowest tier of its own, it may ask for a design, and it may have gone far beyond the last implement
    run. Nothing of that is stored, so what is taken back does not count. When the change raises the tier, `active` says
    so in `effective_tier`.

    With `shipping`, a T1 slice whose change nobody can tell is held as well.
    """
    if active is None:
        return "", ""
    stage, own = active["stage"], tier_rank(active["tier"] or "")
    # Without a checkout of this repository nobody knows here what has changed.
    files = _graded_change(gitdir, run, active, evidence) if stage or shipping or _checkout(run) is not None else None
    if files is None:
        if stage or (shipping and own < ROUTED_MIN_TIER and not active["routed"]):
            return stage or "tier_routing", UNKNOWN_BASE
        return "", ""
    if not files:
        return "", ""
    change, root = _change_evidence(), evidence["changed"][0]
    floor, reasons = change.tier_floor(files, root)
    rank = max(own, floor)
    if rank > own:
        active["effective_tier"] = TIER_NAMES[rank]
    asked = [] if active.get("routed") else change.architect_evidence(files, root)
    outgrown = change.relock_reason(files, st.get("implemented"))
    stage = _stage(rank, active, asked)
    if not stage and not outgrown:
        return "", ""
    tier, names = active["tier"] or "tierless", _names_of(files)
    if stage:
        why = "%s slice changes production code (%s) without an %s run" % (tier, names, STAGE_ACTION[stage])
        if stage == "architect_routing" and rank < 4:
            why += _asked_by([*(active.get("arch_required") or []), *asked])
    else:
        why = "%s slice has outgrown its implement run, %s (%s)" % (tier, outgrown, names)
    if rank > own:
        why += ", and counts as %s by %s" % (TIER_NAMES[rank], ", ".join(reasons[:3]))
    return stage or "tier_routing", why


def _missing_slice(gitdir: str, run: dict, view: dict, evidence: dict, shipping: bool = False) -> str:
    """Why this change needs a slice contract first, or "".

    Only where a swarm works, and only for what is checked out from this repository. A base that nobody knows
    does not refuse a run, whose receipt then approves nothing either; but it does hold what is to be shipped.
    """
    ctx = resolve_git_context(run["cwd"] or ".")
    here = ctx is not None and ctx["git_common_dir"] == os.path.realpath(gitdir)
    if view["has_slice"] or not here or not swarm_active(gitdir, run["own_run"]):
        return ""
    files = _graded_change(gitdir, run, None, evidence)
    if not files:
        return UNKNOWN_BASE if files is None and shipping else ""
    return "production code changed (%s), and no slice contract names this branch" % _names_of(files)


def _evaluate(gitdir: str, run: dict, evidence: dict) -> dict:
    """Decide on a run without writing anything.

    Returns {view, allow, state, tripped, info, reason}. `info` describes what refused; the state in
    `view` holds what preflight has to save. `evidence` caches the changed files between two calls,
    so that git does not run while the lock is held.
    """
    view = _view(gitdir, run)
    st, active, role = view["state"], view["active"], run["role"]
    decision = {"view": view, "allow": True, "state": "CLOSED", "tripped": False, "info": None, "reason": ""}

    def refuse(state: str, info: dict, tripped: bool = False) -> dict:
        decision.update(allow=False, state=state, info=info, reason=info["reason"], tripped=tripped)
        return decision

    if view["ambiguous"]:
        raise UsageError("ambiguous scope; pass -B <branch>")

    worst = _strictest(view["infos"])
    if worst is not None:
        decision.update(state="OPEN", info=worst, reason=worst["reason"])
        if worst["level"] == "block" and role in REFUSED_ROLES.get(worst["required_action"], ROLES):
            # Refused before it touched anything: what stays to be saved is what was there.
            view["state"] = json.loads(view["loaded"])
            return refuse("OPEN", worst)
    if run["synthetic"] or st is None:
        return decision

    def guard(rule: str, action: str, reason: str, about: dict | None = active) -> dict:
        info = _breaker_info(view["path"], view["scope_key"], {"rule": rule, "required_action": action, "reason": reason})
        info.update(round=len(st["rounds"]), slice_id=about["slice_id"] if about else "", tier=about["tier"] if about else "")
        if about and about.get("effective_tier"):
            info["effective_tier"] = about["effective_tier"]
        return refuse("GUARD", info)

    # A run that claims a slice which nobody knows here does not get past the one that holds this branch.
    waiting = active if active is not None else view["holder"]
    if role == "implement" and waiting is not None and waiting["stage"] == "architect_routing":
        # Whatever has changed so far: an implementation without a design is what this tier rules out.
        reason = "%s slice has no architect run yet" % (waiting["tier"] or "tierless")
        if tier_rank(waiting["tier"] or "") < 4:
            reason += _asked_by(waiting.get("arch_required"))
        return guard("architect_routing", "architect", reason, waiting)
    held = active if active is not None else view["settled"]
    # Whoever goes on with the run that was only cut short finds in the worktree what that one has built, and was let go for.
    cut = st.get("continuation")
    goes_on = bool(run.get("resume")) and isinstance(cut, dict) and run["resume"] == cut.get("session_id")
    is_unbuilt = held is not None and not held["routed"] and tier_rank(held["tier"]) < 4
    if role == "implement" and is_unbuilt and not goes_on and _checkout(run) is not None:
        # What was changed before the first implement run may ask for a design as well, whatever tier the contract names. On
        # a copy: a run that is let go keeps the tier of its slice. Whatever git cannot tell asks for nothing.
        about = dict(held)
        stage, why = _live_routing(gitdir, run, st, about, evidence)
        if stage == "architect_routing":
            view["active"] = about  # for the receipt, which says what the refusal is about
            return guard(stage, STAGE_ACTION[stage], why, about)
    if role == "implement" and st["implement"]["pending"] is not None:
        last = st["tests"]["last"]
        if last == "red":
            # One red counts once: not again for a retry that never got to work, nor after an override.
            st["implement"]["pending"] = None
            st["implement"]["stalls"] += 1
            if st["implement"]["stalls"] >= MAX_STALLS:
                reason = "implement left the tests red %d times" % st["implement"]["stalls"]
                head = _work_commit(gitdir, run["cwd"])
                trip(st, "implement_stall", "architect", "block", reason, head_sha=head, where=gitdir)
                return refuse("OPEN", _breaker_info(view["path"], view["scope_key"], st["breaker"]), tripped=True)
        elif last != "pass":
            return guard("implement_unverified", "verify", "the last implement run was neither tested nor reviewed")

    if role not in REVIEW_ROLES:
        return decision
    stage, why = _live_routing(gitdir, run, st, held, evidence)
    if stage:
        view["active"] = held  # for the receipt, which says what the refusal is about
        return guard(stage, STAGE_ACTION[stage], why, held)
    why = _missing_slice(gitdir, run, view, evidence)
    return guard("slice_missing", "slice_init", why) if why else decision


def _routing_field(active: dict | None) -> dict | None:
    """What a ticket and a receipt say of the slice.

    `arch_routed` is there only once the slice has it, `arch_required` only when something asks for a design, and
    `effective_tier` only when the change raises the tier.
    """
    if not active:
        return None
    field = {k: active[k] for k in ("slice_id", "tier", "routed")}
    field.update({k: active[k] for k in ("arch_routed", "arch_required", "effective_tier") if active.get(k)})
    return field


def _circuit_field(
    phase: str, synthetic: bool, state: str, view: dict, info: dict | None, reason: str, tripped: bool = False
) -> dict:
    """The `circuit_breaker` object of receipt.json."""
    st = view.get("state")
    return {
        "phase": phase, "synthetic": synthetic, "state": state, "tripped": tripped, "rule": info["rule"] if info else None,
        "required_action": info["required_action"] if info else None,
        "round": len(st["rounds"]) if st else (info["round"] if info else 0), "cycle_id": st["cycle_id"] if st else 1,
        "reason": reason, "scope_key": view.get("scope_key") or None,
        "breaker_file": (info or {}).get("breaker_file") or view.get("path") or None,
        "routing": _routing_field(view.get("active")),
        "ledger_open": len(ledger_open(st)) if st and "findings_ledger" in st else 0,
    }


def _refused_receipt(args, gitdir: str, run: dict, circuit: dict) -> dict:
    """receipt.json of a run that never started, with the fields that claude-run.sh writes."""
    row = {
        "receipt_version": RECEIPT_VERSION, "ts": _now(), "plugin_version": _plugin_version(), "repo": _repo_name(gitdir),
        "branch": run["branch"], "slice_id": run["slice_id"], "tier": run["tier"] or "unspecified", "role": run["role"],
        "status": "breaker_refused", "scope_violated": None, "scope_check": None, "verdict": None,
        "session_id": run["resume"] or run["session_id"], "model": args.model, "effort": args.effort,
        "independence": "resumed" if run["resume"] else "fresh", "session_origin_role": None, "head_sha": None,
        "base_sha": None, "tree": None, "patch_id": None, "schema_sha256": None, "cli_exit_code": None,
        "resume_gap_sec": None, "duration_ms": 0, "session_cost_usd": 0, "input_tokens": 0, "cache_read_tokens": 0,
        "cache_creation_tokens": 0, "cache_hit_pct": None, "output_tokens": 0, "thinking_tokens": 0, "actual_models": [],
        "open_blocking": None, "open_minor": None, "findings_total": None, "findings_confirmed": None,
        "findings_suspected": None, "not_checked_count": None, "not_checked_material": None, "reviewed_files_count": None,
        "minor_undisposed": None, "open_suspected": None, "cli_version": None,
    }
    row["circuit_breaker"] = circuit
    return row


def _ticket_digest(ticket: dict) -> bytes:
    """The SHA-256 of what a ticket says, without its nonce."""
    import hashlib
    body = json.dumps({k: v for k, v in ticket.items() if k != "nonce"}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("ascii")).hexdigest().encode("ascii")


def _mint_ticket(gitdir: str, body: dict) -> str:
    """The nonce of a ticket that says `body`: with it `record` counts this one run, once.

    It names a file that holds the digest of the ticket. So nobody can make up a run, count one twice or move the nonce
    onto a ticket that says something else. Raises StateUnavailable.
    """
    import secrets
    import stat
    directory, nonce = _collab(gitdir, ".tickets"), secrets.token_hex(16)
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError("%s is no directory" % directory)
        if stat.S_IMODE(info.st_mode) != 0o700:
            os.chmod(directory, 0o700)
        for name in _list_names(directory):  # those of runs that never came back
            path = os.path.join(directory, name)
            try:
                if time.time() - os.lstat(path).st_mtime > TICKET_MAX_AGE:
                    os.unlink(path)
            except OSError:
                pass
        _write_once(os.path.join(directory, nonce), _ticket_digest(body) + b"\n")
    except OSError as exc:
        raise StateUnavailable("cannot write the nonce of a ticket: %s" % exc)
    return nonce


def _checked_ticket(gitdir: str, ticket: dict) -> str:
    """The file of the nonce, when preflight has issued this very ticket and nobody has used it; else StateUnavailable.

    The ticket of another version of the plugin is refused like a forged one, but the message names both versions.
    """
    import stat
    nonce, tschema = ticket.get("nonce"), ticket.get("ticket_schema")
    skew = "plugin version skew: preflight=%s, current=%s, ticket_schema=%s, expected=%d" % (
        sanitize_message_token(ticket.get("plugin_version") or "unknown"), _plugin_version(),
        sanitize_message_token(str(tschema)) if tschema is not None else "legacy", TICKET_SCHEMA,
    )
    if not isinstance(nonce, str) or not re.match(r"\A[0-9a-f]{32}\Z", nonce):
        raise StateUnavailable("this ticket has no nonce of preflight (%s)" % skew)
    if tschema != TICKET_SCHEMA:
        raise StateUnavailable("ticket schema mismatch (%s)" % skew)
    path = _collab(gitdir, ".tickets", nonce)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            noted = os.read(fd, 256) if stat.S_ISREG(os.fstat(fd).st_mode) else b""
        finally:
            os.close(fd)
    except FileNotFoundError:
        raise StateUnavailable("this ticket was used already, or preflight has never issued it")
    except OSError as exc:
        raise StateUnavailable("cannot read the nonce of this ticket: %s" % exc)
    if noted.strip() != _ticket_digest(ticket):
        raise StateUnavailable("this ticket does not say what preflight has issued")
    return path


def cmd_preflight(args) -> int:
    gitdir = _cli_gitdir(args)
    if not gitdir:
        # Nothing to guard and nowhere to store it: the run goes on, and its receipt says so.
        row = {"schema": SCHEMA, "unavailable": "not a git repository", "role": args.role}
        atomic_write_json(args.ticket, row)
        return 0
    synthetic = _is_synthetic()
    run = _resolve_run(
        gitdir, args.branch, args.slice, args.slice_file, args.cwd or os.getcwd(),
        role=args.role, tier=args.tier, base=args.base, resume=args.resume, session_id=args.session_id,
        synthetic=synthetic, own_run=os.path.dirname(os.path.abspath(args.receipt)),
    )
    evidence: dict = {}
    decision = _evaluate(gitdir, run, evidence)

    def changed(d: dict) -> bool:
        return not synthetic and json.dumps(d["view"]["state"]) != d["view"]["loaded"]

    def give_up(exc: StateUnavailable) -> None:
        """Refuse before paying: the outcome of this run could not be counted either."""
        circuit = _circuit_field("preflight", synthetic, "UNAVAILABLE", decision["view"], None, str(exc))
        atomic_write_json(args.receipt, _refused_receipt(args, gitdir, run, circuit), mode=0o600)

    try:
        if changed(decision):
            head = _work_commit(gitdir, run["cwd"])
            with _Lock(gitdir, CLI_LOCK_TIMEOUT):
                decision = _evaluate(gitdir, run, evidence)  # again, on what is there now
                if changed(decision):
                    view = decision["view"]
                    # That alone is no reason to write anything.
                    _add_head(view["state"], head, cwd=gitdir, own_branches=view["branches"])
                    _save_state(view["path"], view["state"], json.loads(view["loaded"])["seq"])
    except StateUnavailable as exc:
        give_up(exc)
        raise

    view, info = decision["view"], decision["info"]
    for text in view["warnings"]:
        _warn(text)
    if not decision["allow"]:
        circuit = _circuit_field("preflight", synthetic, decision["state"], view, info, decision["reason"], decision["tripped"])
        atomic_write_json(args.receipt, _refused_receipt(args, gitdir, run, circuit), mode=0o600)
        if not synthetic:
            seq = view["state"]["seq"] if view["state"] else 0
            for event in (["trip"] if decision["tripped"] else []) + ["refuse"]:
                _log_event(gitdir, _event(event, info["scope_key"], "runner:" + run["role"], info["reason"], info, seq))
        _warn(_refusal_message(decision["state"], info))
        return EX_REFUSED

    active = view["active"]
    ticket = {
        "schema": SCHEMA,
        "ticket_schema": TICKET_SCHEMA,
        "plugin_version": _plugin_version(),
        "gitdir": gitdir,
        "role": run["role"],
        "resume": args.resume or None,
        "synthetic": synthetic,
        "scope_key": view["scope_key"],
        "breaker_file": view["path"],
        "cycle_id": view["state"]["cycle_id"] if view["state"] else 1,
        "reset_seq": view["state"]["reset_seq"] if view["state"] else 0,
        "aliases": view["aliases"],
        "session_id": run["resume"] or run["session_id"],
        "cwd": os.path.realpath(run["cwd"]),
        "base": run["base"],
        "routing": _routing_field(active),
        "contract_sha256": (active.get("contract_sha256") or "") if active else "",
        # Every contract of this branch: a review looks at the whole change, and so settles all of them.
        "in_force": [
            {"slice_id": s["slice_id"], "tier": s.get("tier") or "", "contract_sha256": s.get("contract_sha256") or ""}
            for s in view["in_force"]
        ],
        # Blocking breakers of the same branch, slice or session that are stored under another scope.
        # They refused other roles, so the run that they asked for has to be able to resolve them.
        "related": [
            {"file": os.path.basename(i["breaker_file"]), "trip_seq": i["trip_seq"]}
            for i in view["infos"]
            if not i["corrupt"] and i["level"] == "block" and i["scope_key"] != "repo" and i["breaker_file"] != view["path"]
            # A design can be made from any checkout, but a fix only where its branch is checked out. That branch may
            # be gone, and then whoever carries its commits is the only one left to mend them.
            and (
                run["role"] == "architect"
                or (i["branch_gone"] if i.get("inherited") else i["breaker_file"] not in view["claimed"])
            )
        ],
        "issued_at": _now(),
    }
    if not synthetic:  # nobody counts a synthetic run, so nothing would use its nonce up
        try:
            ticket["nonce"] = _mint_ticket(gitdir, ticket)
        except StateUnavailable as exc:
            give_up(exc)
            raise
    atomic_write_json(args.ticket, ticket)
    return 0


def check_preflight_decision(
    gitdir: str, role: str, branch: str = "", slice_id: str = "", cwd: str | None = None, base_ref: str = "",
    resume: str = "", slice_path: str = "", own_run: str = "",
) -> dict:
    """What `preflight` would say now, without storing anything. `slice_path` is the slice file that the run claims.

    `own_run` is the directory that the run is to write to, which alone does not make a swarm of a repository.

    Returns {allow, exit_code, state, tripped, rule, required_action, scope_key, breaker_file, reason, message}.
    With `tripped` it is `preflight` itself that would open the breaker: nothing is stored yet that an
    architect run or an override could resolve, so whoever asks here has to let `preflight` say no.
    """
    result = {"allow": True, "exit_code": 0, "state": "CLOSED", "tripped": False, "rule": None, "required_action": None}
    result.update(scope_key=None, breaker_file=None, reason="", message="")
    try:
        if role not in ROLES:
            raise UsageError("unknown role: " + sanitize_message_token(role))
        synthetic = _is_synthetic()
        run = _resolve_run(
            gitdir, branch, slice_id, slice_path, cwd or "", role=role, base=base_ref, resume=resume, synthetic=synthetic,
            own_run=os.path.abspath(own_run) if own_run else "",
        )
        decision = _evaluate(gitdir, run, {})
    except UsageError as exc:
        result.update(allow=False, exit_code=EX_USAGE, state="UNAVAILABLE", reason=str(exc), message="ERROR: %s" % exc)
        return result
    info = decision["info"]
    result.update(state=decision["state"], tripped=decision["tripped"])
    result.update(scope_key=decision["view"]["scope_key"], breaker_file=decision["view"]["path"])
    if info is not None:
        result.update({k: info[k] for k in ("rule", "required_action", "scope_key", "breaker_file", "reason")})
    if not decision["allow"]:
        result.update(allow=False, exit_code=EX_REFUSED, message=_refusal_message(decision["state"], info))
    return result


def _cli_gitdir(args) -> str:
    """The common git directory from --gitdir, --cwd or the current directory; "" outside of a repository."""
    if args.gitdir:
        if not os.path.isdir(args.gitdir):
            raise UsageError("no such directory: --gitdir %s" % args.gitdir)
        return _common_dir(args.gitdir)
    ctx = resolve_git_context(args.cwd or os.getcwd())
    return ctx["git_common_dir"] if ctx else ""


def _need_gitdir(args) -> str:
    gitdir = _cli_gitdir(args)
    if not gitdir:
        raise UsageError("not inside a git repository; pass --gitdir or --cwd")
    return gitdir


def _write_once(path: str, data: bytes) -> None:
    """Create a file for its owner alone. One that is there already is never replaced."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        try:
            os.unlink(path)  # half a record says nothing
        except OSError:
            pass
        raise
