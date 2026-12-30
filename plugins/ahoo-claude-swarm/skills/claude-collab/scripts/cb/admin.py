"""The other subcommands: they show, arm, clear and waive what is stored."""

from __future__ import annotations

import json
import os
import re
import time

from cb.core import CLI_LOCK_TIMEOUT, EX_ERROR, EX_HOLD, ROLES, STAGE_ACTION, StateUnavailable, UsageError, _Lock, _clone
from cb.core import _collab, _is_real, _need_text, _now, _read_text, _sanitize_text, _warn, atomic_write_json
from cb.core import sanitize_message_token
from cb.gitctx import _resolve_ref, norm_branch, resolve_git_context
from cb.commits import _branches_of, binding
from cb.state import _entry_at, _event, _load_repo, _load_scopes, _log_event, _new_scope_state, _repo_path, _save_state
from cb.messages import _missing_contract_message, _missing_contracts_text, _refusal_message, _slice_missing_message
from cb.messages import format_breaker_directive
from cb.slices import _holding_slice, _live_slice, _pick_slice, _stored_slice, _touch_slice, load_slices, routing_required
from cb.rounds import _close_breaker, _is_veto, ledger_open, trip
from cb.view import _entry_info, _resolve_run, _strictest, _view, list_open_breakers
from cb.preflight import UNKNOWN_BASE, _cli_gitdir, _live_routing, _missing_slice, _need_gitdir
from cb.approval import _critics_dir, _scope_entry
from cb.evidence import _contract_to_waive, _override_branches, _run_on, _scope_of_slice, ship_slices


def cmd_gate(args) -> int:
    gitdir, cwd = _cli_gitdir(args), args.cwd or os.getcwd()
    if not gitdir:
        return 0
    run = _resolve_run(gitdir, args.branch, args.slice, args.slice_file, cwd, base=args.base)
    view = _view(gitdir, run, alias_fallback=True)
    worst = _strictest(view["infos"])
    is_open = worst is not None and worst["level"] == "block"
    # What was stopped in a commit that HEAD carries holds it by whatever name it is shipped.
    if view["ambiguous"] and not (is_open and worst.get("inherited")):
        raise UsageError("ambiguous scope; pass --branch <branch>")
    for text in view["warnings"]:
        _warn(text)
    if is_open:
        print("HOLD: circuit breaker is OPEN")
        print(format_breaker_directive(worst))
        return EX_HOLD
    if worst is not None:  # it lets the work go on, but nothing is shipped before somebody has answered it
        print("HOLD: circuit breaker directive is unresolved")
        print(format_breaker_directive(worst))
        return EX_HOLD
    # However the review came about: production code of a T2 to T4 slice does not ship without the runs that it needs,
    # nor without the contract that it was built under, and none ships without any contract. An unrouted slice
    # counts as one, so the first and the last of these never apply together. What names a contract that is gone comes
    # before the last, which would ask for a new one. A closed slice stands for its branch until it is merged.
    active, evidence = view["active"] if view["active"] is not None else view["settled"], {}
    about = {"scope_key": view["scope_key"], "breaker_file": view["path"], "round": 0}
    stage, why = _live_routing(gitdir, run, view["state"], active, evidence, shipping=True)
    if stage:
        if why == UNKNOWN_BASE and not active["stage"]:
            print("HOLD: " + UNKNOWN_BASE)  # the slice itself asks for nothing, but nobody knows whether the change does
        elif stage == "architect_routing":
            print("HOLD: T3/T4 slice without an architect run")
        else:
            print("HOLD: T2/T3/T4 slice without an implement run")
        info = dict(about, rule=stage, reason=why, slice_id=active["slice_id"], tier=active["tier"])
        print(_refusal_message("GUARD", dict(info, effective_tier=active.get("effective_tier"))))
        return EX_HOLD
    missing = view["missing_contracts"]
    if missing:
        print("HOLD: " + _missing_contracts_text(missing))
        print(_missing_contract_message(view, missing[0]))
        return EX_HOLD
    why = _missing_slice(gitdir, run, view, evidence, shipping=True)
    if why:
        print("HOLD: slice_missing production code without a slice contract")
        print(_slice_missing_message(dict(about, reason=why)))
        return EX_HOLD
    return 0


def cmd_binding(args) -> int:
    print(json.dumps(binding(args.cwd or os.getcwd(), args.base, args.branch)))
    return 0


def session_origin(gitdir: str, sid: str, ledgers: list[str], role: str = "") -> str:
    """The role that a session began with, or "unknown".

    What this repository has recorded comes first, then what claude-run.sh noted down before it started the session,
    which is all that an interrupted run leaves, then the run ledger of this repository. The `ledgers` of others count
    outside of a repository, and against a `role` that builds or designs: to go on as a reviewer, a session has to be
    known here.
    """
    known = {e["state"]["session_roles"].get(sid) for e in (_load_scopes(gitdir) if gitdir else []) if e["state"]}
    known.discard(None)
    if known:
        return known.pop() if len(known) == 1 else "unknown"
    if gitdir and re.match(r"\A[A-Za-z0-9._-]{1,128}\Z", sid):
        noted = _read_text(_collab(gitdir, "sessions", sid)).strip()
        if noted in ROLES:
            return "review" if noted == "rereview" else noted
    paths = [_collab(gitdir, "telemetry", "runs.jsonl")] if gitdir else []
    if not gitdir or (role and role != "rereview"):
        paths += ledgers
    for path in paths:
        for line in _read_text(path).splitlines():
            if sid not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("session_id") != sid or row.get("role") not in ROLES:
                continue
            if row.get("status") == "breaker_refused":
                continue  # it never started
            # Only a runner that knew the origin wrote it down. A rereview without it has continued something.
            return str(row.get("session_origin_role") or ("unknown" if row["role"] == "rereview" else row["role"]))
    return "unknown"


def cmd_session_origin(args) -> int:
    sid, ledgers = _need_text(args.session, "--session"), [p for p in args.ledger if p]
    print(session_origin(_cli_gitdir(args), sid, ledgers, args.role))
    return 0


def cmd_active_slice(args) -> int:
    gitdir = _need_gitdir(args)
    run = _resolve_run(gitdir, args.branch, args.slice, "", args.cwd or os.getcwd(), base=args.base)
    primary, entries, invalid_files, missing_contracts = ship_slices(gitdir, run)
    payload: dict = {}
    if primary is not None:
        payload = {k: primary[k] for k in ("slice_id", "tier", "file")}
    if primary is not None or invalid_files or missing_contracts:
        payload.update(slices=entries, invalid_files=invalid_files)
    if missing_contracts:
        payload["missing_contracts"] = missing_contracts
    print(json.dumps(payload))
    if invalid_files:
        _warn("ERROR: invalid slice file(s): " + ", ".join(map(sanitize_message_token, invalid_files)))
        return EX_ERROR
    if missing_contracts:
        _warn("ERROR: " + _missing_contracts_text(missing_contracts))
        return EX_HOLD
    return 0


def cmd_repo_ticket(args) -> int:
    gitdir = _cli_gitdir(args)
    entry = _load_repo(gitdir) if gitdir else None
    breaker = entry["state"]["breaker"] if entry and entry["state"] else None
    trip_seq = breaker["trip_seq"] if breaker else 0
    corrupt = bool(entry and entry["corrupt"] is not None)
    if corrupt:
        _warn("WARNING: %s is corrupt; doctor.sh cannot clear it" % entry["path"])
    if args.json:
        print(json.dumps({"open": breaker is not None or corrupt, "trip_seq": trip_seq, "corrupt": corrupt}))
    else:
        print(trip_seq)
    return 0


def cmd_doctor_passed(args) -> int:
    """Compare and clear: a doctor that started before the latest trip proves nothing about it."""
    gitdir = _cli_gitdir(args)
    if not gitdir or not os.path.lexists(_repo_path(gitdir)):
        print("NOTHING_TO_CLEAR")
        return 0
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        entry = _load_repo(gitdir)
        info = _entry_info(entry)
        if info is None:
            print("NOTHING_TO_CLEAR")
            return 0
        if info["corrupt"] or info["trip_seq"] != args.trip_seq:
            why = "state is corrupt"
            if not info["corrupt"]:
                why = "it tripped again (trip_seq %d, not %d)" % (info["trip_seq"], args.trip_seq)
            print("STILL_OPEN repo: " + why)
            _warn(format_breaker_directive(info))
            return 0
        st = entry["state"]
        loaded_seq = st["seq"]
        _close_breaker(st)
        _save_state(entry["path"], st, loaded_seq)
        _log_event(gitdir, _event("clear", "repo", "doctor", "doctor passed", info, st["seq"]))
    print("CLEARED repo")
    return 0


def cmd_status(args) -> int:
    gitdir = _cli_gitdir(args)
    rows = list_open_breakers(gitdir) if gitdir else []
    entries = [_load_repo(gitdir)] + _load_scopes(gitdir) if gitdir else []
    for row in rows:
        entry = _entry_at(entries, row["breaker_file"])
        if entry and entry["state"] and "findings_ledger" in entry["state"]:
            row.update(ledger_open=ledger_open(entry["state"]), lineage_rounds=entry["state"]["lineage"].get("rounds", 0))
    for entry in entries if not args.open else []:
        st = entry["state"]
        if st is None or st["breaker"] is not None:
            continue
        row = {"scope_key": st["scope_key"], "breaker_file": entry["path"], "state": "CLOSED", "corrupt": False}
        if "rounds" in st:
            row.update(
                round=len(st["rounds"]), cycle_id=st["cycle_id"], implement=st["implement"], tests=st["tests"], slices=st["slices"],
                current_slice=st["current_slice"], ledger_open=ledger_open(st), lineage_rounds=st["lineage"].get("rounds", 0),
            )
        rows.append(row)
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0

    def print_ledger(row: dict) -> None:
        keys = row.get("ledger_open")
        if keys:
            shown = [sanitize_message_token(key) for key in keys[:20]] + (["..."] if len(keys) > 20 else [])
            print("        LEDGER open=%d: %s" % (len(keys), ", ".join(shown)))

    for row in rows:
        scope = sanitize_message_token(row["scope_key"])
        if row["state"] == "CLOSED":
            detail = ""
            if "implement" in row:
                detail = " round=%d cycle=%d stalls=%d" % (row["round"], row["cycle_id"], row["implement"]["stalls"])
            print("CLOSED  %s%s" % (scope, detail))
            print_ledger(row)
            continue
        print(
            "%-7s %s rule=%s required_action=%s level=%s round=%d open_blocking=%d since=%s"
            % (
                "CORRUPT" if row["corrupt"] else "OPEN", scope, row["rule"], row["required_action"] or "none",
                row["level"], row["round"], row["open_blocking"], row["opened_at"] or "?",
            )
        )
        print("        file: %s" % row["breaker_file"])
        print("        reason: %s" % _sanitize_text(row["reason"]))
        print_ledger(row)
        for command in row["resolve"]:
            print("        resolve: %s" % command)
    if not rows:
        print("NO_OPEN_BREAKERS" if args.open else "NO_BREAKERS")
    return 0


def cmd_arm(args) -> int:
    gitdir = _need_gitdir(args)
    reason = _need_text(args.reason, "--reason")
    if args.scope == "repo":
        raise UsageError("the repository breaker is armed by claude-run.sh and cleared by doctor.sh")
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        entry = _scope_entry(gitdir, args.scope)
        if entry["corrupt"] is not None:
            raise StateUnavailable("breaker state is corrupt and blocks already: %s" % entry["path"])
        st = entry["state"] or _new_scope_state(entry["scope_key"])
        loaded_seq = st["seq"]
        branch = st["scope_key"][len("branch:") :] if st["scope_key"].startswith("branch:") else ""
        tip = _resolve_ref(gitdir, "refs/heads/" + branch) if branch else ""
        breaker = trip(st, "manual", args.action, args.level, reason, head_sha=tip, where=gitdir)
        _save_state(entry["path"], st, loaded_seq)
        _log_event(gitdir, _event("arm", st["scope_key"], "cli:arm", reason, breaker, st["seq"]))
    print("ARMED %s required_action=%s level=%s" % (st["scope_key"], breaker["required_action"], breaker["level"]))
    return 0


def _waive_review(gitdir: str, args, reason: str) -> int:
    """Lift what one reviewer holds against this work, in every scope. That approves nothing: a receipt has to."""
    sid = _need_text(args.review, "--review")
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        key = _scope_entry(gitdir, args.scope)["scope_key"]
        hits = []
        for entry in _load_scopes(gitdir):
            st = entry["state"]
            if st is None:
                continue
            rows = [row for row in st["review_log"] if row["session_id"] == sid and _is_veto(row)]
            findings = [e for e in st["findings_ledger"].values() if e["sid"] == sid and e["status"] == "open"]
            if rows or findings:
                hits.append((entry["path"], st, rows, findings))
        if not hits:
            _warn("ERROR: nothing to override: session %s has neither a veto nor an open finding" % sanitize_message_token(sid))
            return EX_ERROR
        info = {"rule": "review_veto", "required_action": None, "round": 0}
        seq = next((st["seq"] for _, st, _, _ in hits if st["scope_key"] == key), hits[0][1]["seq"]) + 1
        _log_event(gitdir, _event("override", key, "cli:override", reason, info, seq), must=True)
        for path, st, rows, findings in hits:
            for row in rows:
                row["waived"] = True
            for e in findings:
                e.update(status="waived", reason=reason[:500], closed_by="cli:override", held=None)
            _save_state(path, st, st["seq"])
    counts = (sum(len(rows) for _, _, rows, _ in hits), sum(len(findings) for _, _, _, findings in hits))
    names = (sanitize_message_token(key), sanitize_message_token(sid))
    print("OVERRIDDEN %s: review veto of %s waived (%d review(s), %d finding(s))" % (names + counts))
    return 0


def _waive_for_subject(gitdir: str, args, reason: str) -> int:
    """Do without a fresh review, without a critic, or against what one critic says: for the code that HEAD is now, and
    for no other. The next commit takes another decision."""
    cwd, record_id = args.cwd or os.getcwd(), None
    if args.fresh:
        kind, rule = "fresh", "fresh_review_required"
    else:
        named = _need_text(args.critic, "--critic")
        kind, rule = ("critic_missing", "critic_missing") if named == "missing" else ("critic_record", "critic_disagreement")
        record_id = None if named == "missing" else named
    if record_id is not None:
        is_name = re.match(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z", record_id)
        is_known = bool(is_name) and os.path.lexists(os.path.join(_critics_dir(gitdir), record_id + ".json"))
        if is_name and not is_known:  # one that was deleted holds as well, by what the state of its branch says of it
            states = [e["state"] for e in _load_scopes(gitdir) if e["state"]]
            is_known = any(note["id"] == record_id for st in states for note in st.get("adverse_critics") or [])
        if not is_known:
            _warn("ERROR: nothing to override: there is no critic record %s" % sanitize_message_token(record_id, 120))
            return EX_ERROR
    scope, _, value = args.scope.strip().partition(":")
    bound = binding(cwd, args.base, value if scope == "branch" else "")
    if not _is_real(bound["tree"]) and not _is_real(bound["patch_id"]):
        _warn("ERROR: nothing to override: HEAD has neither a tree nor a patch that a waiver could be bound to")
        return EX_ERROR
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        entry = _scope_entry(gitdir, args.scope)
        key = entry["scope_key"]
        if key == "repo":
            raise UsageError("--fresh and --critic are about the work of one branch: pass --scope branch:<name>")
        if entry["corrupt"] is not None:
            raise StateUnavailable("breaker state of %s is corrupt: %s" % (sanitize_message_token(key), entry["path"]))
        st = entry["state"] or _new_scope_state(key)
        loaded_seq = st["seq"]
        info = {"rule": rule, "required_action": None, "round": len(st["rounds"])}
        _log_event(gitdir, _event("override", key, "cli:override", reason, info, loaded_seq + 1), must=True)
        st["waivers"].append({
            "kind": kind, "record_id": record_id, "tree": bound["tree"], "patch_id": bound["patch_id"],
            "base_sha": bound["base_sha"], "reason": reason[:500], "ts": _now(), "by": "cli:override",
        })
        _save_state(entry["path"], st, loaded_seq)
    about = " of %s" % record_id if record_id else ""
    print("OVERRIDDEN %s: %s%s waived for tree=%s" % (sanitize_message_token(key), rule, about, bound["tree"]))
    return 0


def cmd_override(args) -> int:
    """Waive one thing: the open breaker, else the corrupt file, else what an active T3/T4 slice waits for, else the
    contract of one that is gone.

    With --review it is the veto of that reviewer instead, and with --fresh or --critic what `approval` asks for or has
    been told about HEAD. A T4 slice waits for two runs, and so takes two calls.
    The event comes first: what cannot be put on record is not waived.
    """
    reason = _need_text(args.reason, "--reason")
    gitdir = _need_gitdir(args)
    if sum([args.review is not None, bool(args.slice), args.fresh, args.critic is not None]) > 1:
        raise UsageError("--review, --slice, --fresh and --critic are different decisions; pass one of them")
    if args.fresh or args.critic is not None:
        return _waive_for_subject(gitdir, args, reason)
    if args.base:
        raise UsageError("--base goes with --fresh and --critic")
    if args.review is not None:
        return _waive_review(gitdir, args, reason)
    kind, _, value = args.scope.strip().partition(":")
    slice_id = args.slice or (value.strip() if kind == "slice" else "")
    scope_branch, cwd = norm_branch(value) if kind == "branch" else "", args.cwd or os.getcwd()

    def record(scope_key: str, info: dict, seq: int) -> None:
        _log_event(gitdir, _event("override", scope_key, "cli:override", reason, info, seq), must=True)

    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        entry = _scope_entry(gitdir, args.scope)
        info, st, key = _entry_info(entry), entry["state"], entry["scope_key"]
        if info is not None and info["corrupt"]:
            record(key, info, 0)
            aside = "%s.corrupt.%s" % (entry["path"], time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()))
            if os.path.lexists(aside):
                aside += "-%d" % time.time_ns()
            try:
                os.replace(entry["path"], aside)
            except OSError as exc:
                raise StateUnavailable("cannot move the corrupt state aside: %s" % exc)
            print("OVERRIDDEN %s: corrupt state moved to %s" % (sanitize_message_token(key), aside))
            return 0
        if info is not None:
            record(key, info, st["seq"] + 1)
            loaded_seq = st["seq"]
            _close_breaker(st)  # the counters stay: the next blocked review trips again
            _save_state(entry["path"], st, loaded_seq)
            print("OVERRIDDEN %s: %s cleared" % (sanitize_message_token(key), info["rule"]))
            return 0
        if key != "repo":
            if kind == "slice":
                entry = _scope_of_slice(gitdir, slice_id, entry, cwd)
                st, key = entry["state"], entry["scope_key"]
                if entry["corrupt"] is not None:
                    raise StateUnavailable("breaker state of %s is corrupt: %s" % (sanitize_message_token(key), entry["path"]))
            st = st or _new_scope_state(key)
            loaded_seq, untouched = st["seq"], _clone(st)
            branches = _branches_of(st)
            live = load_slices(gitdir)[0]
            contract_branches = _override_branches(gitdir, untouched, scope_branch, cwd)
            if slice_id:  # this one and no other, even while another slice holds the scope and goes on holding it
                found = _live_slice(live, branches, slice_id) or _stored_slice(st, slice_id)
            else:
                # As `gate` sees this branch: what waits for a run on an older name of the scope is not meant.
                found = _pick_slice(st, live, gitdir, contract_branches if key.startswith("branch:") else branches)[0]
            holder = _holding_slice(st, live, contract_branches)
            held = bool(found and holder and holder["slice_id"] != found["slice_id"])
            active = _touch_slice(st, found, gitdir, branches, set_current=not held) if found else None
            if slice_id and active is not None and not routing_required(active):
                # Its contract asks for nothing more, but the change in this checkout may.
                ctx = resolve_git_context(cwd)
                if ctx is not None and ctx["branch"] and ctx["branch"] in branches | contract_branches:
                    active["stage"] = _live_routing(gitdir, _run_on(gitdir, ctx["branch"], cwd), st, active, {})[0]
            if routing_required(active):
                rule = active["stage"]
                action = STAGE_ACTION[rule]
                record(key, {"rule": rule, "required_action": action, "round": len(st["rounds"])}, st["seq"] + 1)
                field = "arch_routed" if rule == "architect_routing" else "routed"
                st["slices"][active["slice_id"]][field] = "waived"
                if rule == "tier_routing":
                    st["implemented"] = None  # or the change would have outgrown that run again at once
                _save_state(entry["path"], st, loaded_seq)
                names = (sanitize_message_token(key), sanitize_message_token(active["slice_id"]), action)
                print("OVERRIDDEN %s: slice %s may go without %s" % names)
                return 0
            target_sid = _contract_to_waive(gitdir, untouched, live, slice_id, cwd, contract_branches)
            if target_sid and held:
                # In the order of `gate`: what is unrouted holds the branch before a contract that is gone does.
                names = (sanitize_message_token(holder["slice_id"]), sanitize_message_token(target_sid))
                _warn("ERROR: nothing to override yet: slice %s is unrouted and comes before the missing contract of %s" % names)
                return EX_ERROR
            if target_sid:
                st = untouched  # to retire one slice is no work on another
                info = {"rule": "missing_contract", "required_action": "restore_slice", "round": len(st["rounds"])}
                record(key, info, st["seq"] + 1)
                st["slices"][target_sid]["contract_waived"] = True
                if st["current_slice"] == target_sid:
                    st["current_slice"] = None  # it stands for no further work on this branch
                _save_state(entry["path"], st, loaded_seq)
                names = (sanitize_message_token(key), sanitize_message_token(target_sid))
                print("OVERRIDDEN %s: missing contract for slice %s waived" % names)
                return 0
    _warn("ERROR: nothing to override in scope %s: no open breaker and no unrouted slice" % sanitize_message_token(key))
    return EX_ERROR


def cmd_main_broken(args) -> int:
    gitdir = _need_gitdir(args)
    path = _collab(gitdir, "main-broken.json")
    try:
        old = json.loads(_read_text(path) or "null")
    except ValueError:
        old = None
    old = old if isinstance(old, dict) else {}
    info = {"rule": "main_broken"}
    if args.main_broken_command == "arm":
        row = {
            "base": norm_branch(_need_text(args.base, "--base")), "sha": _need_text(args.sha, "--sha"),
            "symptom": _need_text(args.symptom, "--symptom"), "owner": _need_text(args.owner, "--owner"), "armed_at": _now(),
        }
        with _Lock(gitdir, CLI_LOCK_TIMEOUT):
            try:
                atomic_write_json(path, row)
            except OSError as exc:
                raise StateUnavailable("cannot write %s: %s" % (path, exc))
            _log_event(gitdir, _event("arm", "base:" + row["base"], "cli:main-broken", row["symptom"], info))
        print("ARMED main-broken base=%s sha=%s owner=%s" % (row["base"], row["sha"], row["owner"]))
        if old:
            print("REPLACED sha=%s owner=%s" % (sanitize_message_token(old.get("sha")), sanitize_message_token(old.get("owner"))))
        return 0
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        try:
            os.unlink(path)
        except FileNotFoundError:
            print("NOT_ARMED main-broken")
            return 0
        except OSError as exc:
            raise StateUnavailable("cannot remove %s: %s" % (path, exc))
        base = "base:" + norm_branch(old.get("base"))
        _log_event(gitdir, _event("clear", base, "cli:main-broken", args.reason, info))
    print("CLEARED main-broken")
    return 0
