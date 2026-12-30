from __future__ import annotations
# Standalone M3 CLI dispatcher (`scan`, `ship`, `outcome`, `migrate`) with the exact same `AHOO_SWARM_DONE {...}`
# contract as `cli.py`, designed for clean 5-line integration into `cli.py` once M2 and M3 merge.

import argparse
import json
import os
import signal
import sys

from ahoo_swarm import base, config, gitio, migrate, outcome, risk, ship, ship_scan
from ahoo_swarm.base import OK, SwarmError, printable, say
from ahoo_swarm.receipts import Store

COMMANDS = ("scan", "ship", "outcome", "migrate")


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise SwarmError("usage", message)


def _parsers() -> dict:
    parsers = {name: Parser(prog="swarm_ship.py " + name, allow_abbrev=False, add_help=False) for name in COMMANDS}
    for name in COMMANDS:
        parsers[name].add_argument("--json", action="store_true", help="one line with the result before the DONE line")
    for name in ("scan", "ship"):
        parsers[name].add_argument("--base", metavar="REF", help="the target branch")
        parsers[name].add_argument("--title", default="", help="PR title to check/use")
        parsers[name].add_argument("--body-file", metavar="FILE", help="PR body file to check/use")
    add = parsers["ship"].add_argument
    add("--risk", choices=risk.LEVELS, help="raises the risk, and never lowers it")
    add("--label", action="append", default=[], metavar="NAME", help="PR label (repeatable)")
    add("--update", type=int, metavar="PR", help="update an existing open PR number")
    add("--force-rewrite", action="store_true", help="allow CAS --force-with-lease push when history was rewritten")
    add("--auto-merge", action="store_true", help="enable SHA-pinned squash auto-merge (GitHub only)")
    add("--waive-overlap", metavar="REASON", help="confirm waiving a high-risk open-PR overlap")
    add("--expect-head", metavar="SHA", help="execute mode: expected HEAD SHA")
    add("--expect-plan", metavar="DIGEST", help="execute mode: expected canonical plan_digest")
    out = parsers["outcome"].add_argument
    out("action", choices=("sync", "record"))
    out("--pr", type=int, metavar="N", help="PR number for outcome record")
    out("--escaped-defect", action="store_true", help="mark an escaped defect on this PR")
    out("--no-escaped-defect", action="store_true", help="explicitly mark no escaped defect on this PR")
    out("--root-cause", metavar="TEXT", help="root cause note for outcome record")
    out("--note", metavar="TEXT", help="freeform note for outcome record")
    mig = parsers["migrate"].add_argument
    mig("--apply", action="store_true", help="apply safe migration (requires confirmation)")
    mig("--remove-collab", action="store_true", help="also back up and remove legacy .git/collab")
    mig("--force-remove-collab", action="store_true", help="allow removing .git/collab even with open findings")
    return parsers


def _place() -> tuple:
    settings = config.load_user_config(needed=False)
    repo = gitio.open_repo(os.getcwd())
    name, warning = gitio.repo_id(repo, settings["host_aliases"])
    if warning:
        say("ahoo-swarm: note: " + warning)
    return repo, Store(name), settings


def _show(text: str) -> None:
    print(printable(text).replace("\nAHOO_SWARM_DONE", "\n  AHOO_SWARM_DONE"))


def _print_json(value) -> None:
    print(json.dumps(value, separators=(",", ":"), ensure_ascii=True))


def _cmd_scan(args) -> tuple:
    repo, _, _ = _place()
    subject = gitio.load_subject(repo, args.base)
    data = subject.data
    report = ship_scan.scan_range(
        repo, data["merge_base"], data["head_sha"],
        branch=data["branch"] or "", title=args.title, body_file=args.body_file,
    )
    payload = {
        "ok": report.ok, "commits_scanned": report.commits_scanned, "denylist_matched": report.denylist_matched,
        "findings": report.findings, "warnings": report.warnings, "notes": report.notes,
    }
    if args.json:
        _print_json(payload)
    else:
        rows = ["scan: %s (%d commits)" % ("ok" if report.ok else "blocked", report.commits_scanned)]
        rows += ["warning: " + w for w in report.warnings]
        rows += ["note:    " + n for n in report.notes]
        rows += ["finding: " + f for f in report.findings]
        _show("\n".join(rows))
    if not report.ok:
        raise SwarmError("pre_disclosure_secret", "%d leak finding(s) in %s..%s" % (len(report.findings), data["merge_base"][:12], data["head_sha"][:12]))
    return "ok", None


def _cmd_ship(args) -> tuple:
    repo, store, settings = _place()
    if bool(args.expect_head) != bool(args.expect_plan):
        raise SwarmError("usage", "--expect-head and --expect-plan must be passed together")
    req = ship.ShipRequest(
        base=args.base, risk=args.risk, title=args.title, body_file=args.body_file, labels=tuple(args.label),
        update_pr=args.update, force_rewrite=args.force_rewrite, auto_merge=args.auto_merge,
        waive_overlap=args.waive_overlap, expect_head=args.expect_head, expect_plan=args.expect_plan, argv=tuple(args.argv),
    )
    if req.expect_plan:
        body, receipt_path = ship.execute_plan(repo, store, settings, req)
        if args.json:
            _print_json(body)
        else:
            _show("shipped: PR #%d (%s) sha=%s mode=%s url=%s" % (
                body["pr_number"], body["pr_action"], body["head_sha"][:12], body["merge_mode"], body["pr_url"]))
        return "shipped", receipt_path
    plan = ship.create_plan(repo, store, settings, req)
    if args.json:
        _print_json(plan)
    else:
        _show("plan:    %s -> %s (%s)\nhead:    %s\ndigest:  %s\naction:  %s%s" % (
            plan["branch"], plan["target_ref"], plan["effective_risk"], plan["head_sha"],
            plan["plan_digest"], plan["pr_action"], " #%d" % plan["pr_number"] if plan["pr_number"] else ""))
    return "planned", None


def _cmd_outcome(args) -> tuple:
    repo, store, settings = _place()
    if args.action == "sync":
        result = outcome.sync_outcomes(repo, store, host_aliases=settings.get("host_aliases"))
        if args.json:
            _print_json(result)
        else:
            rows = ["outcome sync: synced=%d already_terminal=%d still_open=%d errors=%d" % (
                result["synced"], result["already_terminal"], result["still_open"], len(result["errors"]))]
            rows += ["error: " + err for err in result["errors"]]
            _show("\n".join(rows))
        return "ok", result["receipts"][-1] if result["receipts"] else None
    if args.pr is None:
        raise SwarmError("usage", "outcome record requires --pr N")
    if args.escaped_defect and args.no_escaped_defect:
        raise SwarmError("usage", "pass only one of --escaped-defect or --no-escaped-defect")
    escaped = True if args.escaped_defect else (False if args.no_escaped_defect else None)
    path = outcome.record_enrichment(repo, store, pr_number=args.pr, escaped_defect=escaped,
                                     root_cause=args.root_cause, note=args.note)
    if args.json:
        _print_json({"pr_number": args.pr, "escaped_defect": escaped, "root_cause": args.root_cause, "note": args.note, "receipt": path})
    else:
        _show("outcome recorded: PR #%d -> %s" % (args.pr, path))
    return "recorded", path


def _cmd_migrate(args) -> tuple:
    repo, store, _ = _place()
    if args.apply:
        result = migrate.apply_migration(repo, store, args.argv, remove_collab=args.remove_collab,
                                         force_remove_collab=args.force_remove_collab)
    else:
        result = migrate.inspect_repo(repo)
    if args.json:
        _print_json(result)
    else:
        _show(migrate.render(result, applied=args.apply))
    return "applied" if args.apply else "ok", None


RUN = {"scan": _cmd_scan, "ship": _cmd_ship, "outcome": _cmd_outcome, "migrate": _cmd_migrate}


def _interrupt(*_):
    raise KeyboardInterrupt


def _help(argv: list) -> None:
    name = next((word for word in argv if word in COMMANDS), None)
    print(_parsers()[name].format_help() if name else "swarm_ship.py COMMAND ...\ncommands: %s" % ", ".join(COMMANDS))


def _dispatch(argv: list) -> tuple:
    try:
        if {"-h", "--help"}.intersection(argv[:2]):
            _help(argv[:2])
            return "ok", False, OK, None
        if not argv or argv[0] not in COMMANDS:
            raise SwarmError("usage", "the first argument is one of: %s" % ", ".join(COMMANDS))
        args = _parsers()[argv[0]].parse_args(argv[1:])
        args.command, args.argv = argv[0], argv
        res_outcome, receipt = RUN[args.command](args)
        return res_outcome, False, OK, receipt
    except KeyboardInterrupt:
        error = SwarmError("interrupted", "stopped by a signal")
    except SwarmError as caught:
        error = caught
    except Exception as caught:
        last = caught.__traceback__
        while last.tb_next:
            last = last.tb_next
        where = "%s:%d" % (os.path.basename(last.tb_frame.f_code.co_filename), last.tb_lineno)
        error = SwarmError("internal", "%s in %s" % (type(caught).__name__, where))
    say("ahoo-swarm: error[%s]: %s" % (error.code, error))
    return error.outcome, error.retryable, error.exit, error.receipt


def main(argv: list) -> int:
    base.cli_version()
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, _interrupt)
    res_outcome, retryable, code, receipt = _dispatch(argv)
    done = {"command": argv[0] if argv and argv[0] in COMMANDS else None, "outcome": res_outcome,
            "retryable": retryable, "exit": code, "receipt": receipt}
    sys.stderr.flush()
    print("AHOO_SWARM_DONE " + json.dumps(done, separators=(",", ":")), flush=True)
    return code
