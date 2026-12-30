"""Messages. They reach a model as instructions, so names that others chose are reduced to plain tokens."""

from __future__ import annotations

import os

from cb.core import SCRIPT_DIR, STAGE_ACTION, _sanitize_text, sanitize_message_token, tier_rank


def _asked_by(reasons) -> str:
    """Behind the statement that there is no architect run: what asks for one below T4."""
    first = next(iter(reasons or []), "")
    return ", which %s asks for" % ("its contract" if first == "explicit" else first) if first else ""


def _scope_argument(info: dict) -> str:
    """How to name the scope in a command: by its key, or by its file when the key is no plain word."""
    key = info.get("scope_key") or ""
    if key and sanitize_message_token(key, 1000) == key:
        return key
    return "file:" + os.path.basename(info.get("breaker_file") or "")


def _script(name: str) -> str:
    """A script of this plugin, as it is called in a command that is printed for later.

    claude-run.sh runs a copy of this file, which is gone by then, and says where the installed scripts are.
    """
    import shlex
    installed = os.environ.get("AHOO_SWARM_SCRIPTS_DIR") or ""
    directory = installed if os.path.isabs(installed) and os.path.isdir(installed) else SCRIPT_DIR
    return shlex.quote(os.path.join(directory, name))


def _resolve_commands(info: dict) -> list[str]:
    """What resolves a breaker, best first. The last one is a decision of the user."""
    scope = _scope_argument(info)
    flag = {"branch": "-B ", "slice": "-S ", "session": "-r "}.get(scope.partition(":")[0])
    target = " " + flag + scope.partition(":")[2] if flag else ""
    action = info.get("required_action")
    commands = []
    if action in ("implement", "architect"):
        commands.append("%s %s%s -C <worktree> -p <prompt.md> -o <outdir>" % (_script("claude-run.sh"), action, target))
    elif action == "doctor":
        commands.append(_script("doctor.sh"))
    commands.append("%s override --scope %s --reason <why>" % (_script("circuit-breaker.py"), scope))
    return commands


_NEXT_STEP = {
    "implement": "Stop patching and reviewing this scope. Hand all open findings to one implement run",
    "architect": "Stop patching, implementing and reviewing this scope. Have the architect redesign it, "
    "with the refuted patches and their counterexamples",
    "doctor": "The Claude CLI ran another model or changed a read-only tree. Start no role until doctor.sh passes",
}


def format_breaker_directive(info: dict) -> str:
    """The instruction for a stored breaker: an info of this module, or a dict that holds one as `breaker`."""
    if isinstance(info.get("breaker"), dict):
        info = dict(info, **info["breaker"])  # it may be stored under another scope than the one asked for
    action = info.get("required_action")
    head = "CIRCUIT_BREAKER_%s scope=%s rule=%s required_action=%s round=%s open_blocking=%s" % (
        "DIRECTIVE" if info.get("level") == "directive" else "OPEN", sanitize_message_token(info.get("scope_key")),
        sanitize_message_token(info.get("rule")), action or "none", info.get("round") or 0, info.get("open_blocking") or 0,
    )
    commands = _resolve_commands(info)
    lines = [head, "Reason: " + _sanitize_text(info.get("reason"))]
    if len(commands) > 1:
        lines.append("Next: %s: %s" % (_NEXT_STEP[action], commands[0]))
    else:
        lines.append("Next: the stored state cannot be evaluated, so no run may start. Report it to the user.")
    lines.append("Only when the user explicitly decides to waive it: " + commands[-1])
    return "\n".join(lines)


def format_routing_directive(info: dict) -> str:
    """The instruction for a slice that still needs a run: an inspect_scope() result or a guard info."""
    nested = info.get("slice") if isinstance(info.get("slice"), dict) else {}
    slice_id = info.get("slice_id") or nested.get("slice_id")
    # The rule of an inspect_scope() result is that of a stored breaker, and says nothing about the slice.
    rule = info["rule"] if info.get("rule") in STAGE_ACTION else nested.get("stage") or "tier_routing"
    tier, effective = info.get("tier") or nested.get("tier"), info.get("effective_tier") or nested.get("effective_tier")
    head = "CIRCUIT_BREAKER_GUARD scope=%s rule=%s required_action=%s slice=%s tier=%s" % (
        sanitize_message_token(info.get("scope_key")), rule, STAGE_ACTION[rule], sanitize_message_token(slice_id),
        sanitize_message_token(tier),
    )
    lines = [head + (" effective_tier=" + sanitize_message_token(effective) if effective else "")]
    if info.get("reason"):
        lines.append("Reason: " + _sanitize_text(info["reason"]))
    commands = _resolve_commands(dict(info, required_action=STAGE_ACTION[rule]))
    if rule == "architect_routing":
        who = "a T4 slice" if tier_rank(tier or "") >= 4 else "a slice with such a surface"
        what = who + " begins with an architect run, before anybody implements, edits or reviews production code: "
    else:
        what = "leave the production code of a T2/T3/T4 slice to an implement run (tests and docs need none): "
    lines.append("Next: " + what + commands[0])
    waive = "%s --slice %s" % (commands[-1], sanitize_message_token(slice_id))
    lines.append("Only when the user explicitly decides to waive it: " + waive)
    return "\n".join(lines)


def _slice_missing_message(info: dict) -> str:
    """The instruction for production code without a contract."""
    create = "%s slice-init --id <id> --tier <tier> --allowed <glob> --gate <id>=<command>" % _script("circuit-breaker.py")
    return "\n".join(
        [
            "CIRCUIT_BREAKER_GUARD scope=%s rule=slice_missing required_action=slice_init"
            % sanitize_message_token(info["scope_key"]),
            "Reason: " + _sanitize_text(info["reason"]),
            "Next: write the contract of this branch before it is reviewed or shipped: " + create,
        ]
    )


def _refusal_message(state: str, info: dict) -> str:
    if state != "GUARD":
        return format_breaker_directive(info)
    if info["rule"] in STAGE_ACTION:
        return format_routing_directive(info)
    if info["rule"] == "slice_missing":
        return _slice_missing_message(info)
    if info["rule"] == "missing_contract":
        slice_id = sanitize_message_token(info["slice_id"])
        waive = "%s override --scope %s --slice %s --reason <why>" % (_script("circuit-breaker.py"), _scope_argument(info), slice_id)
        return "\n".join(
            [
                "CIRCUIT_BREAKER_GUARD scope=%s rule=missing_contract required_action=restore_slice slice=%s tier=%s"
                % (sanitize_message_token(info["scope_key"]), slice_id, sanitize_message_token(info["tier"])),
                "Reason: " + _sanitize_text(info["reason"]),
                "Next: restore the missing slice contract file in $GITDIR/collab/slices/%s.json before shipping." % slice_id,
                "Only when the user explicitly decides to retire it: " + waive,
            ]
        )
    return "\n".join(
        [
            "CIRCUIT_BREAKER_GUARD scope=%s rule=%s required_action=verify round=%s"
            % (sanitize_message_token(info["scope_key"]), info["rule"], info["round"]),
            "Reason: " + _sanitize_text(info["reason"]),
            "Next: run the gates on it: %s test -- <gate command>, or start a review." % _script("circuit-breaker.py"),
        ]
    )


def _missing_contract_message(view: dict, missing: dict) -> str:
    """The instruction for one of view["missing_contracts"]."""
    names = (missing["tier"] or "tierless", sanitize_message_token(missing["slice_id"]))
    reason = "%s slice %s was worked on here, but no slice file has its contract for this branch any more" % names
    info = {"scope_key": view["scope_key"], "breaker_file": view["path"], "round": 0, "rule": "missing_contract"}
    info.update(slice_id=missing["slice_id"], tier=missing["tier"], reason=reason)
    return _refusal_message("GUARD", info)


def _missing_contracts_text(missing: list[dict]) -> str:
    return "missing T3/T4 slice contract(s): " + ", ".join(sanitize_message_token(m["slice_id"]) for m in missing)
