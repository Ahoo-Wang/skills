from __future__ import annotations
# The commands. Whatever happens, the last line on stdout is AHOO_SWARM_DONE with what came of it, and only this module
# writes it.

import argparse
import json
import os
import signal
import sys

from ahoo_swarm import backends, base, config, doctor, gate, gitio, policy, review, risk, ship_cli, waive, work
from ahoo_swarm.base import FAMILIES, OK, SwarmError, printable, say
from ahoo_swarm.receipts import Store

COMMANDS = ("doctor", "review", "architect", "implement", "gate", "verify", "waive", "consent", "main-broken", *ship_cli.COMMANDS)
EXITS = {"changes_requested": base.CHANGES, "redesign_required": base.CHANGES}
EFFORTS = ("low", "medium", "high", "xhigh", "max")


class Parser(argparse.ArgumentParser):
    """Says what is wrong as every other error, so that the DONE line comes after it."""

    def error(self, message):
        raise SwarmError("author_missing" if "--author" in message and "required" in message else "usage", message)


def _parsers() -> dict:
    parsers = {name: Parser(prog="swarm.py " + name, allow_abbrev=False, add_help=False) for name in COMMANDS}
    for name in ("doctor", "review", "architect", "implement", "verify"):
        parsers[name].add_argument("--json", action="store_true", help="one line with the result before the last line")
    for name in ("review", "architect", "gate", "verify", "waive", "main-broken"):
        parsers[name].add_argument("--base", metavar="REF", help="the branch that the change goes to")
    parsers["doctor"].add_argument("--live", action="store_true", help="ask Claude Code and Codex for live quota/models, at no cost")
    for name in ("review", "verify", "waive"):
        parsers[name].add_argument("--risk", choices=risk.LEVELS, help="raises the risk, and never lowers it")
    add = parsers["review"].add_argument
    add("--author", action="append", choices=FAMILIES, metavar="FAMILY", help="who wrote the change: %s" % ", ".join(FAMILIES))
    add("--backend", choices=("claude", "codex"), default="claude")
    add("--model")
    add("--effort", choices=EFFORTS)
    for name in ("--task", "--contract"):
        add(name, metavar="FILE")
    add("--attach", metavar="FILE", action="append", default=[])
    add("--prompt", metavar="FILE", help="ask for something besides; such a run cannot approve")
    add("--delta", action="store_true", help="check whether open findings are settled")
    add("--max-usd", type=float, metavar="N")
    add("--export-view", metavar="DIR")
    add("--import-host-report", metavar="FILE")
    add("--run", metavar="s-ID")
    add("--host-family", choices=("claude", "gemini", "openai"))
    add("--host-model", metavar="NAME")
    parsers["gate"].add_argument("--id", required=True)
    parsers["gate"].add_argument("--merged", action="store_true", help="test the merge with the target")
    for name in ("review", "architect", "implement", "gate"):
        parsers[name].add_argument("--timeout", type=int, metavar="SEC")
    for name in ("architect", "implement"):
        add = parsers[name].add_argument
        add("--prompt", required=True, metavar="FILE")
        add("--backend", choices=("claude",), default="claude")
        add("--model")
        add("--effort", choices=EFFORTS)
        add("--max-usd", type=float, metavar="N")
    parsers["architect"].add_argument("--attach", metavar="FILE", action="append", default=[])
    add = parsers["implement"].add_argument
    add("--contract", required=True, metavar="FILE")
    add("-C", dest="worktree", metavar="WORKTREE")
    add("--continue-run", metavar="RUN_ID")
    add = parsers["waive"].add_argument
    add("--hold", required=True, metavar="CODE")
    add("--reason", required=True)
    add("--finding", action="append", default=[], metavar="UID")
    add("--gate", action="append", default=[], metavar="ID")
    parsers["consent"].add_argument("action", choices=("grant", "revoke", "status"))
    parsers["consent"].add_argument("--backend", choices=("claude", "codex"), default="claude")
    parsers["main-broken"].add_argument("action", choices=("arm", "clear", "status"))
    parsers["main-broken"].add_argument("--reason")
    ship_cli.configure_parsers(parsers)
    return parsers


def _parse(argv: list) -> argparse.Namespace:
    command = argv[0]
    own, rest = argv[1:], None
    if command == "gate" and "--" in own:
        cut = own.index("--")
        own, rest = own[:cut], own[cut + 1:]
        if not rest:
            raise SwarmError("usage", "there is no command behind --")
    args = _parsers()[command].parse_args(own)
    args.command, args.argv, args.rest = command, argv, rest
    if getattr(args, "timeout", None) is not None and not 1 <= args.timeout <= 14400:
        raise SwarmError("usage", "--timeout is 1 to 14400 seconds")
    return args


def _place(settings_needed: bool = False) -> review.Place:
    """This repository and its receipts, without looking at the change."""
    settings = config.load_user_config(settings_needed)
    repo = gitio.open_repo(os.getcwd())
    name, warning = gitio.repo_id(repo, settings["host_aliases"])
    if warning:
        say("ahoo-swarm: note: " + warning)
    return review.Place(repo, Store(name), settings)


def _look(place: review.Place, args) -> review.Place:
    """Add the change and all that is known about it."""
    place.subject = gitio.load_subject(place.repo, args.base)
    subject, host = place.subject.data, place.config["host"]
    declared = config.load_repo_config(gitio.base_file(place.repo.root, subject["target_tip"], config.REPO_CONFIG))
    codex = place.config.get("codex") or {}
    place.situation = policy.Situation(
        subject=subject, receipts=[],
        floor=risk.diff_risk_floor(gitio.risk_changes(place.repo, place.subject), declared.high_risk_paths),
        declared=getattr(args, "risk", None), gates=declared.gates, config_oid=declared.oid,
        run_cap=place.config["review"]["run_cap"], host_family=host["family"] if host["enabled"] else None,
        codex_enabled=bool(codex.get("configured") and codex.get("enabled")),
        codex_trusted=config.is_trusted(place.config, *place.repo.trust_roots(), backend="codex"),
    )
    place.learn(place.store.load())
    return place


def _has_terminal() -> bool:
    return sys.stdin is not None and sys.stdin.isatty()


# Each command gives (outcome, path of its receipt or None, what --json shows or None).


def _doctor(args) -> tuple:
    report = doctor.examine(os.getcwd(), _has_terminal(), args.live)
    if args.json:
        _print_json(report.facts)
    else:
        _show(doctor.render(report))
    if report.problem:
        raise report.problem
    return "ok", None, None


def _max_usd(args, backend_cfg: dict) -> float | None:
    if args.max_usd is not None and args.backend == "codex":
        raise SwarmError("usage", "--max-usd is not supported by the codex backend")
    if args.max_usd is not None and not 0 < args.max_usd < 10000:
        raise SwarmError("usage", "--max-usd has to be more than 0")
    if args.backend == "codex":
        return None
    return args.max_usd if args.max_usd is not None else backend_cfg["max_budget_usd"]


def _order(args, place: review.Place) -> review.Order:
    if not args.author:
        raise SwarmError("author_missing", "say with --author who wrote the change: %s" % ", ".join(FAMILIES))
    if args.prompt and args.delta:
        raise SwarmError("usage", "--prompt and --delta do not go together")
    backend_cfg = place.config[args.backend] or (config.CODEX if args.backend == "codex" else config.CLAUDE)
    return review.Order(
        authors=sorted(set(args.author)), mode="delta" if args.delta else "guided" if args.prompt else "blind", backend=args.backend,
        model=args.model or backend_cfg["model"], effort=args.effort or backend_cfg["effort"], max_usd=_max_usd(args, backend_cfg),
        limits=config.review_limits(backend_cfg, args.timeout, os.environ),
        inputs=review.read_inputs(args.task, args.contract, args.attach, args.prompt),
    )


def _import(args) -> review.Done:
    if not args.run or not args.host_family:
        raise SwarmError("usage", "--import-host-report needs --run and --host-family")
    others = (args.author, args.base, args.risk, args.model, args.effort, args.task, args.contract, args.attach, args.prompt, args.delta,
              args.export_view, args.timeout, args.max_usd is not None)
    if any(others):
        raise SwarmError("usage", "--import-host-report goes with --run, --host-family and --host-model, and nothing else")
    return review.import_report(_place(), args.import_host_report, args.run, args.host_family, (args.host_model or "").strip() or None)


def _review(args) -> tuple:
    if args.import_host_report:
        done = _import(args)
    elif args.run or args.host_family or args.host_model:
        raise SwarmError("usage", "--run, --host-family and --host-model go with --import-host-report")
    elif args.export_view:
        if args.prompt or args.model or args.effort:
            raise SwarmError("usage", "--prompt, --model and --effort are not for a snapshot of the host")
        place = _place()
        order = _order(args, place)
        order.model = order.effort = None
        done = review.export(_look(place, args), order, args.export_view)
    else:
        place = _place(settings_needed=True)
        order = _order(args, place)
        routing = config.route_for(place.config, args.backend, os.environ, _has_terminal())
        done = review.run(_look(place, args), order, routing)
    if not args.json:
        _show(review.describe(done))
    keys = ("run_id", "outcome", "coverage", "finding_index", "report", "cost_usd", "observed_model", "deadline_ns", "view_path")
    gaps = {} if done.coverage_gaps is None else {"coverage_gaps": done.coverage_gaps}
    return done.outcome, done.receipt, dict({key: done.body[key] for key in keys if key in done.body}, **gaps)


def _gate(args) -> tuple:
    place = _look(_place(), args)
    outcome, path = gate.run(place.repo, place.store, place.situation, gate.Order(args.id, args.rest, args.merged, args.timeout))
    return outcome, path, None


def _verify(args) -> tuple:
    place = _look(_place(), args)
    found, subject = policy.evaluate(place.situation), place.subject.data
    result = {
        "head_sha": subject["head_sha"], "head_tree": subject["head_tree"], "target_ref": subject["target_ref"],
        "target_tip": subject["target_tip"], "risk": found.risk, "reasons": found.reasons, "notes": found.notes,
        "holds": [{"code": hold.code, "text": hold.text, "items": list(hold.items), "waivable": hold.code in policy.WAIVABLE} for hold in found.holds],
    }
    if args.json:
        _print_json(result)
    else:
        rows = ["change: %s onto %s (%s, as it was fetched last)" % (subject["head_sha"][:12], subject["target_ref"], subject["target_tip"][:12]),
                "risk:   %s" % "; ".join([found.risk] + found.reasons[:8])]
        rows += ["note:   " + note for note in found.notes]
        rows += ["hold:   %s: %s" % (hold.code, hold.text) for hold in found.holds]
        _show("\n".join(rows))
    if found.holds:
        raise SwarmError(found.holds[0].code, "%d holds: %s" % (len(found.holds), ", ".join(hold.code for hold in found.holds)))
    return "ok", None, None


def _waive(args) -> tuple:
    place = _look(_place(), args)
    return "recorded", waive.waive(
        place.store, place.situation, place.learn, args.argv, place.repo.root, args.hold, args.reason, args.finding, args.gate), None


def _consent(args) -> tuple:
    place = _place(settings_needed=True)
    destination = config.destination_for(place.config, args.backend, os.environ)
    trusted = config.is_trusted(place.config, *place.repo.trust_roots(), backend=args.backend)
    if args.action == "status":
        given = policy.has_consent(place.store.load().receipts, args.backend, destination)
        state = "granted (receipt and trusted_repo_roots in config)" if given and trusted else (
            "granted (via trusted_repo_roots in config)" if trusted else ("granted" if given else "not granted"))
        print("%s: %s" % (destination, state))
        return "ok", None, None
    boundary = backends.get(args.backend).read_boundary
    if args.action == "revoke" and trusted:
        say("ahoo-swarm: note: this repository is also listed in trusted_repo_roots in config.json")
    return "recorded", waive.consent(place.store, args.argv, place.repo.root, args.action, args.backend, destination, read_boundary=boundary), None


def _main_broken(args) -> tuple:
    place = _place()
    target_ref, _ = gitio.resolve_target(place.repo, args.base)
    if args.action != "status":
        return "recorded", waive.main_broken(place.store, args.action, target_ref, args.reason), None
    said = [r["body"] for r in place.store.load().of("main_broken") if r["body"]["target_ref"] == target_ref][-1:]
    _show("%s: %s" % (target_ref, "%s (%s)" % (said[0]["action"], said[0]["reason"]) if said else "nothing is known against it"))
    return "ok", None, None


def _architect(args) -> tuple:
    place = _place(settings_needed=True)
    routing = config.route_for(place.config, args.backend, os.environ, _has_terminal())
    max_usd = _max_usd(args, place.config["claude"])
    order = work.ArchitectOrder(
        prompt_path=args.prompt, base_ref=args.base, attach=list(args.attach), backend=args.backend,
        model=args.model, effort=args.effort, max_usd=max_usd, timeout=args.timeout,
    )
    receipt_path, body, text = work.run_architect(place.repo, place.store, place.config, order, routing)
    if not args.json and text:
        _show(text)
    return body["outcome"], receipt_path, dict(body, output=text)


def _implement(args) -> tuple:
    settings = config.load_user_config(needed=True)
    repo = gitio.open_repo(args.worktree or os.getcwd())
    name, warning = gitio.repo_id(repo, settings["host_aliases"])
    if warning:
        say("ahoo-swarm: note: " + warning)
    routing = config.route_for(settings, args.backend, os.environ, _has_terminal())
    max_usd = _max_usd(args, settings["claude"])
    order = work.ImplementOrder(
        contract_path=args.contract, prompt_path=args.prompt, worktree=args.worktree, backend=args.backend,
        model=args.model, effort=args.effort, max_usd=max_usd, timeout=args.timeout, continue_run=args.continue_run,
    )
    receipt_path, body, text = work.run_implement(repo, Store(name), settings, order, routing)
    if not args.json:
        _show("implement: %s (changed=%d, ops=%d)" % (body["outcome"], len(body["changed_paths"]), len(body["applied_operations"])))
    return body["outcome"], receipt_path, dict(body, output=text)


RUN = {
    "doctor": _doctor, "review": _review, "architect": _architect, "implement": _implement, "gate": _gate,
    "verify": _verify, "waive": _waive, "consent": _consent, "main-broken": _main_broken, **ship_cli.RUN,
}


def _show(text: str) -> None:
    """Print for people. A model wrote parts of it, and none of these may look like our last line."""
    print(printable(text).replace("\nAHOO_SWARM_DONE", "\n  AHOO_SWARM_DONE"))


def _print_json(value) -> None:
    print(json.dumps(value, separators=(",", ":"), ensure_ascii=True))


def _interrupt(*_):
    raise KeyboardInterrupt


def _help(argv: list) -> None:
    name = next((word for word in argv if word in COMMANDS), None)
    print(_parsers()[name].format_help() if name else "swarm.py COMMAND ...\ncommands: %s" % ", ".join(COMMANDS))


def _dispatch(argv: list) -> tuple:
    """(outcome, retryable, exit, receipt) of a command. Every way out of it comes back here."""
    try:
        if {"-h", "--help"}.intersection(argv[:2]):
            _help(argv[:2])
            return "ok", False, OK, None
        if not argv or argv[0] not in COMMANDS:
            raise SwarmError("usage", "the first argument is one of: %s" % ", ".join(COMMANDS))
        args = _parse(argv)
        outcome, receipt, result = RUN[args.command](args)
        if result is not None and args.json:
            _print_json(result)
        return outcome, False, EXITS.get(outcome, OK), receipt
    except KeyboardInterrupt:
        error = SwarmError("interrupted", "stopped by a signal")
    except SwarmError as caught:
        error = caught
    except Exception as caught:
        # Only where it happened: the text of an exception may quote what was read.
        last = caught.__traceback__
        while last.tb_next:
            last = last.tb_next
        where = "%s:%d" % (os.path.basename(last.tb_frame.f_code.co_filename), last.tb_lineno)
        error = SwarmError("internal", "%s in %s" % (type(caught).__name__, where))
    say("ahoo-swarm: error[%s]: %s" % (error.code, error))
    return error.outcome, error.retryable, error.exit, error.receipt


def main(argv: list) -> int:
    base.cli_version()  # looked up now, before an update of the plugin can change what the receipts of this run say
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, _interrupt)
    outcome, retryable, code, receipt = _dispatch(argv)
    done = {"command": argv[0] if argv and argv[0] in COMMANDS else None, "outcome": outcome, "retryable": retryable, "exit": code, "receipt": receipt}
    sys.stderr.flush()
    print("AHOO_SWARM_DONE " + json.dumps(done, separators=(",", ":")), flush=True)
    return code
