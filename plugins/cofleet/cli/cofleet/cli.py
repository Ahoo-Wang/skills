from __future__ import annotations
# The commands. Whatever happens, the last line on stdout is COFLEET_DONE with what came of it, and only this module
# writes it.

import argparse
import json
import os
import signal
import sys

from cofleet import align, base, config, dashboard, doctor, gate, gitio, policy, review, risk, ship_cli, waive, work
from cofleet.base import FAMILIES, OK, SwarmError, printable, say
from cofleet.receipts import Store

COMMANDS = ("doctor", "review", "architect", "implement", "gate", "verify", "waive", "main-broken", *ship_cli.COMMANDS)
EXITS = {"changes_requested": base.CHANGES, "redesign_required": base.CHANGES}
EFFORTS = ("low", "medium", "high", "xhigh", "max")
AUTO_VIEW = "__AUTO__"  # what --export-view stands for without a directory; an empty name is a mistake of the caller


class Parser(argparse.ArgumentParser):
    """Says what is wrong as every other error, so that the DONE line comes after it."""

    def error(self, message):
        hint = "; start a fresh session without --resume" if "--resume" in message else ""
        raise SwarmError("author_missing" if "--author" in message and "required" in message else "usage", message + hint)


def _parsers() -> dict:
    parsers = {name: Parser(prog="cofleet.py " + name, allow_abbrev=False, add_help=False) for name in COMMANDS}
    for name in ("doctor", "review", "architect", "implement", "verify"):
        parsers[name].add_argument("--json", action="store_true", help="one line with the result before the last line")
    for name in ("review", "architect", "gate", "verify", "waive", "main-broken"):
        parsers[name].add_argument("--base", metavar="REF", help="the branch that the change goes to")
    for name in ("implement", "verify", "waive"):
        parsers[name].add_argument("-C", dest="worktree", metavar="WORKTREE", help="the worktree that it is about, when that is not the current directory")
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
    add("--delta", action="store_true", help="check whether open findings are settled, or look again at a change that this backend has read blind before")
    add("--dispute", action="store_true", help="with --delta, on code that nobody has changed: ask whether the open findings are findings at all. "
        "--attach has to say why they are none")
    add("--max-usd", type=float, metavar="N")
    add("--export-view", nargs="?", const=AUTO_VIEW, metavar="DIR", help="write a snapshot for the critic of the host, and start no run")
    add("--import-host-report", metavar="FILE")
    add("--run", metavar="s-ID", help="the exported run; without it the token of the report says which")
    add("--host-family", choices=("claude", "gemini", "openai"), help="that of the critic; without it that of the settings, if --host-model fits it")
    add("--host-model", metavar="NAME", help="what the critic ran on; an import needs this or --host-family")
    parsers["gate"].add_argument("--id", help="one gate; without it every declared one that is missing")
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
    parsers["architect"].add_argument("--mode", choices=("upfront", "rework", "converge", "align"), help="converge: check what attached reports claim, and cut it into PRs; align: one turn of a talk with Claude before any design")
    parsers["architect"].add_argument("--resume", metavar="SESSION_ID", help="with --mode align: go on with the session of an earlier turn")
    add = parsers["implement"].add_argument
    add("--contract", required=True, metavar="FILE")
    add("--continue-run", metavar="RUN_ID")
    add("--design", metavar="a-ID")
    add("--recover-crashed", action="store_true")
    add = parsers["waive"].add_argument
    add("--hold", required=True, action="append", metavar="CODE")
    add("--reason", required=True)
    add("--finding", action="append", default=[], metavar="UID")
    add("--gate", action="append", default=[], metavar="ID")
    add("--review", action="append", default=[], metavar="r-ID", help="an approval whose gaps the user was shown, for coverage_gap")
    add("--expect-head", metavar="SHA", help="refuse when HEAD is another commit than the one that the user was shown")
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


def _directory(given: str | None) -> str:
    """Where the repository is: as -C names it, or else where the command was called. An empty name is most likely a variable that is
    not set, and must not stand for another worktree."""
    if given is not None and not os.path.isdir(given):
        raise SwarmError("usage", "-C takes a directory that is there, and not %r" % given)
    return os.getcwd() if given is None else os.path.realpath(given)


def _place(worktree: str | None = None) -> review.Place:
    """A repository and its receipts, without looking at the change."""
    folder, settings = _directory(worktree), config.load_user_config()
    repo = gitio.open_repo(folder)
    name, warning = gitio.repo_id(repo, settings["host_aliases"])
    if warning:
        say("cofleet: note: " + warning)
    return review.Place(repo, Store(name), settings)


def _look(place: review.Place, args) -> review.Place:
    """Add the change and all that is known about it."""
    place.subject = gitio.load_subject(place.repo, args.base)
    place.situation = review.load_situation(place.repo, place.store, place.config, place.subject, getattr(args, "risk", None))
    return place


# Each command gives (outcome, path of its receipt or None, what --json shows or None).


def _doctor(args) -> tuple:
    report = doctor.examine(os.getcwd(), args.live)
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
    if args.dispute and not (args.delta and args.attach):
        raise SwarmError("usage", "--dispute goes with --delta, and with --attach <rebuttal.md> that says why the findings are none")
    backend_cfg = place.config[args.backend]
    return review.Order(
        authors=sorted(set(args.author)), mode="delta" if args.delta else "guided" if args.prompt else "blind", backend=args.backend,
        model=args.model or backend_cfg["model"], effort=args.effort or backend_cfg["effort"],
        effort_chosen=bool(args.effort or backend_cfg["effort_chosen"]), max_usd=_max_usd(args, backend_cfg),
        limits=config.review_limits(backend_cfg, args.timeout, os.environ),
        inputs=review.read_inputs(args.task, args.contract, args.attach, args.prompt), is_dispute=args.dispute,
    )


def _import(args) -> review.Done:
    others = (args.author, args.base, args.risk, args.model, args.effort, args.task, args.contract, args.attach, args.prompt, args.delta,
              args.dispute, args.export_view is not None, args.timeout, args.max_usd is not None)
    if any(others):
        raise SwarmError("usage", "--import-host-report goes with --run, --host-family and --host-model, and nothing else")
    place, model = _place(), (args.host_model or "").strip() or None
    family = review.host_family(args.host_family, place.config["host"]["family"], model)
    return review.import_report(place, args.import_host_report, args.run, family, model)


def _export(args) -> review.Done:
    if not args.export_view.strip():
        raise SwarmError("usage", "--export-view takes a new directory, or nothing at all for one of its own; it was given an empty name")
    if args.prompt or args.model or args.effort:
        raise SwarmError("usage", "--prompt, --model and --effort are not for a snapshot of the host")
    place = _place()
    order = _order(args, place)
    order.model = order.effort = None
    return review.export(_look(place, args), order, None if args.export_view == AUTO_VIEW else args.export_view)


def _review(args) -> tuple:
    # An option that was given empty, as by a variable that is not set, must not become a run that costs something.
    if args.import_host_report is not None:
        done = _import(args)
    elif any(given is not None for given in (args.run, args.host_family, args.host_model)):
        raise SwarmError("usage", "--run, --host-family and --host-model go with --import-host-report")
    elif args.export_view is not None:
        done = _export(args)
    else:
        place = _place()
        order = _order(args, place)
        done = review.run(_look(place, args), order)
    if not args.json:
        _show(review.describe(done))
    keys = ("run_id", "outcome", "coverage", "finding_index", "report", "cost_usd", "observed_model", "deadline_ns", "view_path")
    gaps = {} if done.coverage_gaps is None else {"coverage_gaps": done.coverage_gaps}
    return done.outcome, done.receipt, dict({key: done.body[key] for key in keys if key in done.body}, **gaps)


def _gate(args) -> tuple:
    if args.id is None and args.rest is not None:
        raise SwarmError("usage", "a command behind -- needs --id, which says what gate it is run as")
    place = _look(_place(), args)
    about, limit = (place.repo, place.store, place.situation), place.config["gate"]["max_concurrent"]
    if args.id is None:
        return (*gate.run_missing(*about, timeout=args.timeout, merged=args.merged, max_concurrent=limit), None)
    return (*gate.run(*about, gate.Order(args.id, args.rest, args.merged, args.timeout), max_concurrent=limit), None)


def _verify(args) -> tuple:
    place = _look(_place(args.worktree), args)
    now, found, subject = place.situation, policy.evaluate(place.situation), place.subject.data
    source, steps = "auto" if (now.config_oid or "").startswith("auto:") else "repo", policy.next_actions(now, found)
    sources = {name: source for name in now.gates}
    result = {
        "head_sha": subject["head_sha"], "head_tree": subject["head_tree"], "target_ref": subject["target_ref"],
        "target_tip": subject["target_tip"], "risk": found.risk, "reasons": found.reasons, "notes": found.notes,
        "gate_sources": sources,
        "holds": [{"code": hold.code, "text": hold.text, "items": list(hold.items), "waivable": hold.code in policy.WAIVABLE} for hold in found.holds],
        "next_actions": steps,  # what follows from the holds; the exit code alone says whether the change may go
    }
    if args.json:
        _print_json(result)
    else:
        rows = ["change: %s onto %s (%s, as it was fetched last)" % (subject["head_sha"][:12], subject["target_ref"], subject["target_tip"][:12]),
                "risk:   %s" % "; ".join([found.risk] + found.reasons[:8])]
        rows += ["gates:  " + ", ".join("%s (%s)" % pair for pair in sources.items())] if sources else []
        rows += ["note:   " + note for note in found.notes]
        rows += ["hold:   %s: %s" % (hold.code, hold.text) for hold in found.holds]
        rows += ["next:   " + policy.action_text(step) for step in steps]
        _show("\n".join(rows))
    if found.holds:
        raise SwarmError(found.holds[0].code, "%d holds: %s" % (len(found.holds), ", ".join(hold.code for hold in found.holds)))
    return "ok", None, None


def _waive(args) -> tuple:
    place = _look(_place(args.worktree), args)

    def learn(ledger) -> policy.Situation:
        """`Place.learn` reads the receipts anew, and not HEAD, which may have moved while the user was asked at a terminal."""
        known = place.learn(ledger)
        if args.expect_head is not None:
            known.subject = dict(known.subject, head_sha=gitio.line(place.repo.root, "rev-parse", "--verify", "--quiet", "HEAD^{commit}"))
        return known

    return "recorded", waive.waive(place.store, place.situation, learn, args.argv, os.getcwd(), args.hold, args.reason, args.finding, args.gate, args.review,
                                   expect_head=args.expect_head), None


def _main_broken(args) -> tuple:
    place = _place()
    target_ref, _ = gitio.resolve_target(place.repo, args.base)
    if args.action != "status":
        return "recorded", waive.main_broken(place.store, args.action, target_ref, args.reason), None
    said = [r["body"] for r in place.store.load().of("main_broken") if r["body"]["target_ref"] == target_ref][-1:]
    _show("%s: %s" % (target_ref, "%s (%s)" % (said[0]["action"], said[0]["reason"]) if said else "nothing is known against it"))
    return "ok", None, None


def _architect(args) -> tuple:
    if (args.base if args.mode == "align" else args.resume) is not None:
        raise SwarmError("usage", "--resume goes with --mode align alone, and --base only with the other modes")
    place = _place()
    given = dict(prompt_path=args.prompt, attach=list(args.attach), model=args.model, effort=args.effort,
                 max_usd=_max_usd(args, place.config["claude"]), timeout=args.timeout)
    if args.mode == "align":
        turn = align.run_align(place.repo, place.store, place.config, align.AlignOrder(resume_session=args.resume, **given))
        if not args.json:
            _show(align.describe(turn))
        return turn.outcome, turn.record_path, vars(turn)
    order = work.ArchitectOrder(base_ref=args.base, backend=args.backend, mode=args.mode, **given)
    receipt_path, body, text = work.run_architect(place.repo, place.store, place.config, order)
    if not args.json and text:
        _show(text)
    return body["outcome"], receipt_path, dict(body, output=text, **({"unread_attachments": order.unread_attachments} if order.attach else {}))


def _implement(args) -> tuple:
    place = _place(args.worktree)
    max_usd = _max_usd(args, place.config["claude"])
    order = work.ImplementOrder(
        contract_path=args.contract, prompt_path=args.prompt, worktree=args.worktree, backend=args.backend,
        model=args.model, effort=args.effort, max_usd=max_usd, timeout=args.timeout, continue_run=args.continue_run,
        design=args.design, recover_crashed=args.recover_crashed,
    )
    receipt_path, body, text = work.run_implement(place.repo, place.store, place.config, order)
    if not args.json:
        red = ", red_test %s" % order.red_test["after"] if order.red_test else ""
        _show("implement: %s (changed=%d, ops=%d%s)" % (body["outcome"], len(body["changed_paths"]), len(body["applied_operations"]), red))
    return body["outcome"], receipt_path, dict(body, output=text, **({"red_test": order.red_test} if order.red_test else {}))


RUN = {
    "doctor": _doctor, "review": _review, "architect": _architect, "implement": _implement, "gate": _gate,
    "verify": _verify, "waive": _waive, "main-broken": _main_broken, **ship_cli.RUN,
}


def _show(text: str) -> None:
    """Print for people. A model wrote parts of it, and none of these may look like our last line."""
    print(printable(text).replace("\nCOFLEET_DONE", "\n  COFLEET_DONE"))


def _print_json(value) -> None:
    print(json.dumps(value, separators=(",", ":"), ensure_ascii=True))


def _interrupt(*_):
    raise KeyboardInterrupt


def _help(argv: list) -> None:
    name = next((word for word in argv if word in COMMANDS), None)
    print(_parsers()[name].format_help() if name else "cofleet.py COMMAND ...\ncommands: %s" % ", ".join(COMMANDS))


def _dispatch(argv: list) -> tuple:
    """(outcome, retryable, exit, receipt) of a command. Every way out of it comes back here."""
    try:
        if {"-h", "--help"}.intersection(argv[:2]):
            _help(argv[:2])
            return "ok", False, OK, None
        if not argv or argv[0] not in COMMANDS:
            raise SwarmError("usage", "the first argument is one of: %s" % ", ".join(COMMANDS))
        with dashboard.hidden(argv[0] == "dashboard" and "--redact" in argv):  # around all of it: what is wrong with a call may name a branch too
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
    say("cofleet: error[%s]: %s" % (error.code, error))
    return error.outcome, error.retryable, error.exit, error.receipt


def main(argv: list) -> int:
    base.cli_version()  # looked up now, before an update of the plugin can change what the receipts of this run say
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, _interrupt)
    outcome, retryable, code, receipt = _dispatch(argv)
    done = {"command": argv[0] if argv and argv[0] in COMMANDS else None, "outcome": outcome, "retryable": retryable, "exit": code, "receipt": receipt}
    sys.stderr.flush()
    print("COFLEET_DONE " + json.dumps(done, separators=(",", ":")), flush=True)
    return code
