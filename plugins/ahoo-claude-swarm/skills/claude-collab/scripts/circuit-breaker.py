#!/usr/bin/env python3
"""Auto-trigger circuit breaker and T2 to T4 complexity routing guard for claude-run.sh.

`preflight` decides before a paid run whether the role may start, `record` feeds the outcome back into
the state machine, and the other subcommands inspect or resolve what is stored. This file only reads the command line:
cb/ beside it does the work, and cb/__init__.py says what is stored where.

Exit codes:
  0  - allowed / recorded / clear / approved
  64 - invalid usage or ambiguous scope
  75 - HOLD (`gate` and `approval`), or the contract of a T3/T4 slice is gone (`active-slice`)
  76 - refused or tripped: do what `required_action` says
  1  - internal error (state not readable, not lockable or not writable); nothing to override; the receipt is
       rejected (`approval`), evidence is missing (`evidence`) or the slice exists already (`slice-init`)

Standard library only (Python 3.9+), and runs under `python3 -B -I -S`.
"""

from __future__ import annotations

import os
import sys

sys.dont_write_bytecode = True  # before any sibling module is loaded: never leave __pycache__ in the plugin
# cb/ lies beside this file as it was called, which the printed commands name, else beside what a link leads to.
sys.path[:0] = dict.fromkeys(os.path.dirname(find(__file__)) for find in (os.path.abspath, os.path.realpath))

from cb import admin, approval, evidence, preflight, record
from cb.core import EX_ERROR, EX_USAGE, PUSH_GATE_COMMANDS, ROLES, SCRIPT_DIR, TIERS
from cb.core import StateUnavailable, UsageError, _is_int, _warn, argument_parser, load_script


def _add(commands, name: str, handler, text: str, scope: bool = False):
    p = commands.add_parser(name, help=text, description=text)
    p.set_defaults(handler=handler)
    p.add_argument("--gitdir", default="", help="common git directory (default: that of --cwd)")
    p.add_argument("--cwd", default="", help="worktree to work on (default: current directory)")
    if scope:
        p.add_argument("--branch", default="", help="branch of the scope (default: the one checked out)")
        p.add_argument("--slice", default="", help="slice id")
    return p


def _add_run_commands(commands) -> None:
    p = _add(commands, "preflight", preflight.cmd_preflight, "Decide before a run whether the role may start.", scope=True)
    p.add_argument("--role", required=True, choices=ROLES)
    for flag, text in (
        ("--slice-file", "slice.json that the run claims"), ("--tier", "tier label for the receipt"),
        ("--base", "base to diff against"), ("--resume", "session that is resumed"),
        ("--session-id", "session that is started"), ("--model", "model label for the receipt"),
        ("--effort", "effort label for the receipt"),
    ):
        p.add_argument(flag, default="", help=text)
    p.add_argument("--ticket", required=True, help="written when the run may start; `record` needs it")
    p.add_argument("--receipt", required=True, help="receipt.json, written when the run is refused")
    p = commands.add_parser("record", help="Feed the outcome of a run back.", description="Feed the outcome of a run back.")
    p.set_defaults(handler=record.cmd_record)
    p.add_argument("--ticket", required=True, help="what preflight wrote")
    p.add_argument("--subject", required=True, help="reviewed tree, with a fingerprint when it was dirty")
    p.add_argument("--receipt", required=True, help="receipt.json, which gets the field circuit_breaker")
    p.add_argument("--raw", default="", help="raw.json with the structured output")


def _add_approval_commands(commands) -> None:
    text = "Exit 75 while a breaker or the routing guard applies to the branch."
    p = _add(commands, "gate", admin.cmd_gate, text, scope=True)
    p.add_argument("--base", default="", help="base to diff against")
    p.add_argument("--slice-file", default="", help="slice.json that the branch ships under")
    p = _add(commands, "binding", admin.cmd_binding, "Print what HEAD is as JSON: head_sha, tree, base_sha and patch_id.")
    p.add_argument("--base", default="", help="base to diff against (default: collab-base, else a trunk)")
    p.add_argument("--branch", default="", help="branch that is reviewed or shipped (default: the one checked out)")
    p = _add(commands, "session-origin", admin.cmd_session_origin, "Print the role that a session began with, or unknown.")
    p.add_argument("--session", required=True, help="session id")
    p.add_argument("--role", default="", choices=("",) + ROLES, help="role that the session is to go on in")
    text = "runs.jsonl to ask outside of a repository, or for any --role but rereview; repeatable"
    p.add_argument("--ledger", action="append", default=[], help=text)
    text = "Decide whether a receipt approves a tree: 0 approved, 1 rejected, 75 HOLD."
    p = _add(commands, "approval", approval.cmd_approval, text, scope=True)
    p.add_argument("--tree", required=True, help="tree that is to be shipped")
    p.add_argument("--patch-id", required=True, help="its patch id, as `binding` prints it")
    p.add_argument("--base", required=True, help="base branch that it is to be merged into")
    p.add_argument("--receipt", required=True, help="receipt.json of the review")
    p.add_argument("--slice-file", default="", help="slice.json that the branch ships under, wherever it is")
    text = "Store what a second model says of HEAD, which has to be clean."
    p = _add(commands, "record-critic", approval.cmd_record_critic, text, scope=True)
    p.add_argument("--model", required=True, help="model that has judged; none of the family that reviews already")
    p.add_argument("--verdict", required=True, help=", ".join(approval.CRITIC_VERDICTS))
    p.add_argument("--open-blocking", required=True, metavar="N", help="number of its open blocking findings")
    p.add_argument("--report", required=True, metavar="FILE", help="what it has written; a copy is kept")
    p.add_argument("--seen-tree", metavar="SHA", help="HEAD^{tree} of what it has read; that of HEAD here, or refused")
    p.add_argument("--base", default="", help="base branch of the change (default: collab-base, else a trunk)")


def _add_slice_commands(commands) -> None:
    text = "Print slice_id, tier and file of the slice that a branch ships under, and all its slices, or {}. Exit 1 when a "
    text += "slice file cannot be read, 75 when the contract of a T3/T4 slice is gone."
    p = _add(commands, "active-slice", admin.cmd_active_slice, text, scope=True)
    p.add_argument("--base", default="", help="base branch; a closed slice that is merged into it is left out (default: a trunk)")
    text = "Exit 1 unless every acceptance gate has passed on this tree or on what its merge gives."
    p = _add(commands, "evidence", evidence.cmd_evidence, text)
    p.add_argument("--base", required=True, help="base branch that HEAD is to be merged into")
    p.add_argument("--slice-file", nargs="+", action="append", required=True, help="slice.json with the gates; repeatable")
    text = "print GATES_STATUS as well: none_declared, passed_head, or passed_merged when one was proven on the merge"
    p.add_argument("--report-status", action="store_true", help=text)
    p = _add(commands, "slice-init", evidence.cmd_slice_init, "Write the contract of a slice.")
    p.add_argument("--id", required=True, help="slice id")
    p.add_argument("--tier", required=True, help=", ".join(TIERS))
    p.add_argument("--allowed", nargs="+", action="append", required=True, help="patterns that it may change; repeatable")
    p.add_argument("--forbidden", nargs="+", action="append", default=[], help="patterns that it must not change; repeatable")
    p.add_argument("--test-path", nargs="+", action="append", default=[], help="patterns that hold tests; repeatable")
    p.add_argument("--branch", default="", help="branch of the slice (default: the one checked out)")
    p.add_argument("--base-sha", default="", help="commit that the slice starts from")
    p.add_argument("--requires-architect", action="store_true", help="begin with an architect run, whatever the tier is")
    p.add_argument("--gate", action="append", default=[], metavar="ID=CMD", help="acceptance gate without a shell; repeatable")
    p.add_argument("--gate-json", action="append", default=[], metavar="JSON", help='acceptance gate as {"id", "argv"}; repeatable')
    p.add_argument("--force", action="store_true", help="replace a slice that exists")


def _add_breaker_commands(commands) -> None:
    p = _add(commands, "repo-ticket", admin.cmd_repo_ticket, "Print the trip_seq of the open repository breaker, or 0.")
    p.add_argument("--json", action="store_true")
    text = "Clear the repository breaker if it has not tripped again since."
    p = _add(commands, "doctor-passed", admin.cmd_doctor_passed, text)
    p.add_argument("--trip-seq", type=int, required=True, help="what repo-ticket printed before the doctor ran")
    p = _add(commands, "status", admin.cmd_status, "List breakers, corrupt files and what resolves them.")
    p.add_argument("--open", action="store_true", help="only what is open or corrupt")
    p.add_argument("--json", action="store_true")
    text = "Run a gate command, record pass or red, and exit with its code."
    p = _add(commands, "test", evidence.cmd_test, text, scope=True)
    p.add_argument("--gate", default="", help="acceptance gate of the slice to run, which leaves evidence")
    p.add_argument("--merged", action="store_true", help="run it on what a merge into --base gives")
    p.add_argument("--base", default="", help="base branch that HEAD is to be merged into")
    p.add_argument("--slice-file", default="", help="slice.json with the gate, wherever it is")
    p.add_argument("--timeout", type=float, default=0.0, help="seconds before killing the gate (0 = unlimited)")
    options = "[--gitdir GITDIR] [--cwd CWD] [--branch BRANCH] [--slice SLICE] [--slice-file SLICE_JSON]"
    gate_options = "--gate ID [--merged --base BASE] [--timeout SECONDS]"
    p.usage = "circuit-breaker.py test %s -- CMD...\n       circuit-breaker.py test %s %s" % (options, options, gate_options)
    p = _add(commands, "arm", admin.cmd_arm, "Open a breaker by hand.")
    p.add_argument("--scope", required=True, help="branch:<name>, slice:<id>, session:<id> or file:<name>.json")
    p.add_argument("--action", required=True, choices=("implement", "architect"))
    p.add_argument("--level", default="block", choices=("block", "directive"))
    p.add_argument("--reason", required=True)
    text = "Waive a breaker, a corrupt file or the routing of a slice; a decision of the user."
    p = _add(commands, "override", admin.cmd_override, text)
    p.add_argument("--scope", required=True, help="repo, branch:<name>, slice:<id>, session:<id> or file:<name>.json")
    p.add_argument("--reason", required=True)
    p.add_argument("--slice", default="", help="slice to waive, when no breaker is open")
    # None, and not "": an empty variable must not turn this into a waiver of the breaker.
    p.add_argument("--review", default=None, metavar="SESSION", help="waive the veto and the open findings of this reviewer")
    p.add_argument("--fresh", action="store_true", help="ship what HEAD is now without another fresh review")
    text = "ship what HEAD is now against this critic record, or without any critic"
    p.add_argument("--critic", default=None, metavar="RECORD|missing", help=text)
    p.add_argument("--base", default="", help="base branch of HEAD, with --fresh and --critic (default: a trunk)")
    p = commands.add_parser("main-broken", help="Mark a base branch as broken, or as mended.")
    nested = p.add_subparsers(dest="main_broken_command", metavar="arm|clear", required=True)
    for name in ("arm", "clear"):
        p = nested.add_parser(name)
        p.set_defaults(handler=admin.cmd_main_broken)
        for flag in ("--gitdir", "--cwd") if name == "arm" else ("--gitdir", "--cwd", "--reason"):
            p.add_argument(flag, default="")
        for flag in ("--base", "--sha", "--symptom", "--owner") if name == "arm" else ():
            p.add_argument(flag, required=True)


def _parser():
    parser = argument_parser(
        prog="circuit-breaker.py", description="Circuit breaker and T2 to T4 routing guard of claude-run.sh.",
        epilog="Exit codes: 0 allowed, 64 usage or ambiguous scope, 75 HOLD (gate, approval, active-slice), "
        "76 refused or tripped, 1 internal error, rejected receipt, missing evidence or nothing to do.",
    )
    commands = parser.add_subparsers(dest="command_name", metavar="COMMAND", required=True)
    for add in (_add_run_commands, _add_approval_commands, _add_slice_commands, _add_breaker_commands):
        add(commands)
    # Only named here, for --help: main() passes them on before anything is parsed.
    for name, text in PUSH_GATE_COMMANDS.items():
        commands.add_parser(name, help=text, description=text, add_help=False).add_argument("arguments", nargs="...")
    return parser


def _push_gate(argv: list[str]) -> int:
    """Let push-gate.py answer."""
    path = os.path.join(SCRIPT_DIR, "push-gate.py")
    if not os.path.isfile(path):
        _warn("ERROR: %s is not available: %s does not exist" % (argv[0], path))
        return EX_ERROR
    try:
        module = load_script("push_gate", path)
    except Exception as exc:  # whatever it is, a gate that cannot be loaded lets nothing through
        _warn("ERROR: %s is not available: %s cannot be loaded: %s" % (argv[0], path, exc))
        return EX_ERROR
    code = module.main(argv)
    return code if _is_int(code) else EX_ERROR


def main(argv: list[str]) -> int:
    command: list[str] = []
    is_push_gate = argv[:1] != [] and argv[0] in PUSH_GATE_COMMANDS
    if argv[:1] == ["test"] and "--" in argv:
        split = argv.index("--")
        argv, command = argv[:split], argv[split + 1 :]
    args = None if is_push_gate else _parser().parse_args(argv)
    try:
        if args is None:
            return _push_gate(argv)
        args.command = command
        return args.handler(args)
    except UsageError as exc:
        _warn("ERROR: %s" % exc)
        return EX_USAGE
    except (StateUnavailable, OSError) as exc:
        _warn("ERROR: circuit breaker unavailable: %s" % exc)
        return EX_ERROR


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
