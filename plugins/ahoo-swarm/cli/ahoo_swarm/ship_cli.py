from __future__ import annotations
# Delivery, outcome, migration, and retro subcommands registered into the unified `cli/swarm.py` entrypoint.

import json
import os

from ahoo_swarm import config, gitio, migrate, outcome, retro, risk, ship, ship_scan
from ahoo_swarm.base import SwarmError, printable, say
from ahoo_swarm.receipts import Store

COMMANDS = ("scan", "ship", "outcome", "migrate", "retro")


def configure_parsers(parsers: dict) -> None:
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
    ret = parsers["retro"].add_argument
    ret("--global", dest="all_repos", action="store_true", help="aggregate across all repositories in state dir")
    ret("--since", type=float, metavar="DAYS", help="restrict metrics to the last DAYS days")
    ret("--sync", action="store_true", help="sync forge PR outcomes before computing metrics")
    ret("--strict", action="store_true", help="exit 20 if any safety or operational anomaly is detected")
    ret("--compare-versions", nargs=2, metavar=("OLD", "NEW"), help="compare two cli_version cohorts side-by-side")
    ret("--include-local", action="store_true", help="include originless/* and local/* temporary stores")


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
    return "ok", None, None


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
        return "shipped", receipt_path, None
    plan = ship.create_plan(repo, store, settings, req)
    if args.json:
        _print_json(plan)
    else:
        _show("plan:    %s -> %s (%s)\nhead:    %s\ndigest:  %s\naction:  %s%s" % (
            plan["branch"], plan["target_ref"], plan["effective_risk"], plan["head_sha"],
            plan["plan_digest"], plan["pr_action"], " #%d" % plan["pr_number"] if plan["pr_number"] else ""))
    return "planned", None, None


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
        return "ok", result["receipts"][-1] if result["receipts"] else None, None
    if args.pr is None:
        raise SwarmError("usage", "outcome record requires --pr N")
    if args.escaped_defect and args.no_escaped_defect:
        raise SwarmError("usage", "pass only one of --escaped-defect or --no-escaped-defect")
    escaped = True if args.escaped_defect else (False if args.no_escaped_defect else None)
    path = outcome.record_enrichment(repo, store, pr_number=args.pr, escaped_defect=escaped,
                                     root_cause=args.root_cause, note=args.note, host_aliases=settings.get("host_aliases"))
    if args.json:
        _print_json({"pr_number": args.pr, "escaped_defect": escaped, "root_cause": args.root_cause, "note": args.note, "receipt": path})
    else:
        _show("outcome recorded: PR #%d -> %s" % (args.pr, path))
    return "recorded", path, None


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
    return "applied" if args.apply else "ok", None, None


def _cmd_retro(args) -> tuple:
    if args.since is not None and args.since <= 0:
        raise SwarmError("usage", "--since must be a positive number of days")
    settings = config.load_user_config(needed=False)
    opts = retro.RetroOptions(
        all_repos=args.all_repos, since_days=args.since, sync=args.sync, strict=args.strict,
        compare_versions=tuple(args.compare_versions) if args.compare_versions else None,
        include_local=args.include_local,
    )
    report = retro.evaluate(os.getcwd(), settings, opts)
    if args.json:
        _print_json(report)
    else:
        _show(retro.render(report))
    if args.strict and report["anomalies"]:
        codes = ", ".join(a["code"] for a in report["anomalies"])
        raise SwarmError("retro_anomaly", "%d anomalies detected: %s" % (len(report["anomalies"]), codes))
    return "ok", None, None


RUN = {
    "scan": _cmd_scan, "ship": _cmd_ship, "outcome": _cmd_outcome, "migrate": _cmd_migrate, "retro": _cmd_retro,
}
