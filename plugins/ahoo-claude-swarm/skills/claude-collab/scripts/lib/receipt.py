#!/usr/bin/env python3
"""What a run of claude-run.sh leaves behind: its status and its receipt. claude-run.sh calls this file and nobody else does.

  receipt.py resume-facts --session SID --cap USD [LEDGER...]
      Print `RESUME_FACTS_OK GAP CAP`: how many seconds ago the last run of a session was, or `null`, and what the next
      one may spend in all.
  receipt.py classify --raw FILE --model M --cli-rc N --needs-output 0|1
      Print `CLASSIFY_OK STATUS`: the status of a run, by what claude has printed and how it has ended.
  receipt.py assemble --raw FILE --receipt FILE --status S ...
      Write the receipt, readable for its owner only, and print RECEIPT_ASSEMBLE_OK. A raw file that holds no JSON object
      is replaced by {}.

Printing this is the last thing that a command does before it exits 0. claude-run.sh takes no exit code for an answer
without it: a file that was cut short exits 0 too.

Values are passed as --name=VALUE, because one of them may begin with a dash.

Exit codes:
  0  - printed or written
  1  - the receipt cannot be written
  64 - invalid usage

Standard library only (Python 3.9+), and runs under `python3 -B -I -S`.
"""

import sys

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin

import argparse
import datetime
import decimal
import json
import math
import os
import re

EX_ERROR = 1
EX_USAGE = 64

RECEIPT_VERSION = 2
LIMIT_CODES = (124, 137)  # what a CLI ends with that was stopped at its limit
MIN_RATIONALE = 20  # characters, as in circuit-breaker.py


class UsageError(Exception):
    """The arguments cannot be used: exit code 64."""


def say(message: str) -> None:
    sys.stderr.buffer.write(os.fsencode(message) + b"\n")
    sys.stderr.buffer.flush()


def text_of(argument: str) -> str:
    """An argument as JSON can hold it: a path or a branch may be named by any bytes."""
    return os.fsencode(argument).decode("utf-8", "replace")


def write_private(path: str, text: str) -> None:
    """Write a new file that only its owner may read.

    What was there is removed and not emptied: an old file would keep its mode, and a symbolic link would be written
    through.
    """
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with open(fd, "w", encoding="utf-8", errors="replace") as f:
        os.fchmod(fd, 0o600)
        f.write(text)


# --------------------------------------------------------------------------------------------------
# A session that is resumed
# --------------------------------------------------------------------------------------------------


def cmd_resume_facts(args) -> int:
    """What the ledgers know of a session: how long ago its last run was, and what it has cost.

    The first tells a prompt cache that has expired after an hour from one that was invalidated. session_cost_usd is the
    sum of a session since it began, so its highest value counts, and the budget of this run comes on top of that.
    """
    latest = None
    spent = decimal.Decimal(0)
    for path in args.ledgers:
        if not path or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    try:
                        row = json.loads(line, parse_float=decimal.Decimal)
                    except Exception:
                        continue
                    if not isinstance(row, dict) or row.get("session_id") != args.session:
                        continue
                    cost = row.get("session_cost_usd")
                    if isinstance(cost, (int, decimal.Decimal)) and not isinstance(cost, bool):
                        spent = max(spent, decimal.Decimal(cost))
                    try:
                        ts = datetime.datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=datetime.timezone.utc)
                        if latest is None or ts > latest:
                            latest = ts
                    except Exception:
                        pass
        except Exception:
            pass

    gap, cap = "null", args.cap
    if latest is not None:
        gap = max(0, int((datetime.datetime.now(datetime.timezone.utc) - latest).total_seconds()))
    if spent > 0:
        cap = format((decimal.Decimal(cap) + spent).normalize(), "f")
    print("RESUME_FACTS_OK", gap, cap, flush=True)
    return 0


# --------------------------------------------------------------------------------------------------
# What claude has printed
# --------------------------------------------------------------------------------------------------


def read_raw(path: str):
    """The JSON object that claude has printed, or None when it has printed something else."""
    try:
        with open(path, "rb") as f:
            raw = json.loads(f.read().decode("utf-8-sig", "replace"), parse_constant=lambda _name: None)
    except (OSError, ValueError, RecursionError):
        return None
    return raw if isinstance(raw, dict) else None


def given(value, default):
    """`value`, or `default` when it is null or false, as `//` of jq has it."""
    return default if value is None or value is False else value


def field(value, *names):
    """What an object holds below these names; null when there is no such object."""
    for name in names:
        value = value.get(name) if isinstance(value, dict) else None
    return value


def is_model(name: str, model: str) -> bool:
    """A date may follow the name of the model, but no digit: that is another model."""
    return name.startswith(model) and re.match(r"[0-9]", name[len(model) :]) is None


def said_status(raw, model: str, needs_output: bool) -> str:
    """The status that is in what claude has printed."""
    models = given(field(raw, "modelUsage"), {})
    if raw is None or not isinstance(models, dict):
        return "no_result"
    if raw.get("stop_reason") == "refusal":
        return "refused"
    subtype = raw.get("subtype")
    if subtype != "success":
        subtype = given(subtype, "no_result")
        return subtype if isinstance(subtype, str) else json.dumps(subtype)
    if raw.get("is_error") is True:
        return "api_error"
    ran = [name for name in models if re.search("opus|sonnet|fable", name)]
    if not ran or not all(is_model(name, model) for name in ran):
        return "wrong_model"
    if needs_output and raw.get("structured_output") is None:
        return "no_structured_output"
    return "ok"


def cmd_classify(args) -> int:
    """A CLI that failed has not finished, whatever it printed before. That it ran another model weighs more than that."""
    status = said_status(read_raw(args.raw), args.model, args.needs_output) or "no_result"
    if args.cli_rc in LIMIT_CODES:
        status = status if status == "wrong_model" else "timeout"
    elif args.cli_rc != 0 and status == "ok":
        status = "cli_error"
    sys.stdout.buffer.write(b"CLASSIFY_OK " + status.encode("utf-8", "replace") + b"\n")
    sys.stdout.buffer.flush()
    return 0


# --------------------------------------------------------------------------------------------------
# The receipt
# --------------------------------------------------------------------------------------------------


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def percent(part, whole):
    """With one digit behind the point, and half of that rounded away from zero, as `round / 10` of jq does it."""
    if not whole > 0:
        return None
    tenths = abs(part * 1000 / whole)
    rounded = math.floor(tenths)
    rounded += 1 if tenths - rounded >= 0.5 else 0
    result = math.copysign(rounded, part) / 10
    return int(result) if result == int(result) else result


def is_undisposed(finding) -> bool:
    """Whether nobody has accepted a minor finding, or put it off, with a reason. Blanks in a row count as one."""
    rationale = finding.get("disposition_rationale")
    if finding.get("minor_disposition") not in ("accept", "follow_up") or not isinstance(rationale, str):
        return True
    return len(" ".join(rationale.split())) < MIN_RATIONALE


def review_counts(output) -> dict:
    """What a review has found and left out. Null is what nobody has said, and that is no zero.

    Only how many: receipts go into the ledgers, and the names of the files stay in raw.json.
    """
    findings, not_checked, files = (field(output, name) for name in ("findings", "not_checked", "reviewed_files"))
    counts = dict.fromkeys((
        "open_blocking", "open_minor", "findings_total", "findings_confirmed", "findings_suspected",
        "not_checked_count", "not_checked_material", "reviewed_files_count", "minor_undisposed", "open_suspected",
    ))
    if isinstance(findings, list):
        known = [f for f in findings if isinstance(f, dict)]
        still_open = [f for f in known if f.get("status") == "open"]
        minor = [f for f in still_open if f.get("severity") == "minor"]
        counts.update(
            # What is no object does not say that it is settled or minor, so it blocks.
            open_blocking=len(findings) - len(known) + len(still_open) - len(minor),
            open_minor=len(minor),
            findings_total=len(findings),
            findings_confirmed=sum(f.get("evidence") in ("executed", "traced") for f in known),
            findings_suspected=sum(f.get("evidence") == "suspected" for f in known),
            minor_undisposed=sum(is_undisposed(f) for f in minor),
            open_suspected=sum(f.get("evidence") == "suspected" for f in still_open),
        )
    if isinstance(not_checked, list):
        # Whatever does not say that it is immaterial counts as material.
        immaterial = sum(isinstance(one, dict) and one.get("material") is False for one in not_checked)
        counts.update(not_checked_count=len(not_checked), not_checked_material=len(not_checked) - immaterial)
    if isinstance(files, list):
        counts["reviewed_files_count"] = len({name.strip() for name in files if isinstance(name, str)} - {""})
    return counts


def no_breaker(is_synthetic: bool) -> dict:
    """What a receipt says of the breaker outside of a repository, where there is none."""
    return {
        "phase": "record",
        "synthetic": is_synthetic,
        "state": "UNAVAILABLE",
        "tripped": False,
        "rule": None,
        "required_action": None,
        "round": 0,
        "cycle_id": 1,
        "reason": "not a git repository",
        "scope_key": None,
        "breaker_file": None,
        "routing": None,
        "ledger_open": 0,
    }


def cmd_assemble(args) -> int:
    raw = read_raw(args.raw)
    if raw is None:
        write_private(args.raw, "{}\n")
        raw = {}
    usage, bind = raw.get("usage"), args.bind
    fresh, cached, created = (
        given(field(usage, name), 0) for name in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    )
    counts = review_counts(raw.get("structured_output"))
    models = raw.get("modelUsage")
    receipt = {
        "receipt_version": RECEIPT_VERSION,
        "ts": args.ts,
        "plugin_version": text_of(args.plugin_version),
        "repo": text_of(args.repo),
        "branch": text_of(args.branch),
        "slice_id": text_of(args.slice_id),
        "tier": text_of(args.tier),
        "role": args.role,
        "status": text_of(args.status),
        "scope_violated": args.scope_violated,
        "scope_check": args.scope_check or None,
        "verdict": given(field(raw, "structured_output", "verdict"), None),
        "session_id": text_of(args.session_id),
        "model": args.model,
        "effort": args.effort,
        "independence": args.independence,
        "session_origin_role": text_of(args.session_origin),
        "head_sha": given(field(bind, "head_sha"), None),
        "base_sha": given(field(bind, "base_sha"), None),
        "tree": given(field(bind, "tree"), "non-git"),
        "patch_id": given(field(bind, "patch_id"), "non-git"),
        "schema_sha256": args.schema_sha256 or None,
        "cli_exit_code": args.cli_rc,
        "cli_version": text_of(args.cli_version),
        "resume_gap_sec": args.resume_gap,
        "duration_ms": given(raw.get("duration_ms"), 0),
        "session_cost_usd": given(raw.get("total_cost_usd"), 0),
        "input_tokens": fresh,
        "cache_read_tokens": cached,
        "cache_creation_tokens": created,
        "cache_hit_pct": percent(number(cached), number(fresh) + number(cached) + number(created)),
        "output_tokens": given(field(usage, "output_tokens"), 0),
        "thinking_tokens": given(field(usage, "output_tokens_details", "thinking_tokens"), 0),
        "actual_models": sorted(models) if isinstance(models, dict) else [],
        **counts,
    }
    if args.tree_modified_paths:  # the only names of files in a receipt, and claude-run.sh leaves them out of the ledgers
        receipt["tree_modified_paths"] = args.tree_modified_paths
    if not args.in_git:  # inside of a repository, `record` adds this field
        receipt["circuit_breaker"] = no_breaker(args.synthetic)
    write_private(args.receipt, json.dumps(receipt, indent=2, ensure_ascii=False) + "\n")
    print("RECEIPT_ASSEMBLE_OK", flush=True)
    return 0


# --------------------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        raise UsageError(message)


def _flag(text: str) -> bool:
    if text not in ("0", "1"):
        raise ValueError(text)
    return text == "1"


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="receipt.py", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", metavar="resume-facts|classify|assemble", required=True)

    facts = commands.add_parser("resume-facts", allow_abbrev=False)
    facts.set_defaults(handler=cmd_resume_facts)
    facts.add_argument("--session", required=True)
    facts.add_argument("--cap", required=True, metavar="USD", help="what this very run may spend")
    facts.add_argument("ledgers", nargs="*", metavar="LEDGER")

    classify = commands.add_parser("classify", allow_abbrev=False)
    classify.set_defaults(handler=cmd_classify)
    classify.add_argument("--needs-output", type=_flag, default=False, metavar="0|1", help="whether claude had a schema")

    assemble = commands.add_parser("assemble", allow_abbrev=False)
    assemble.set_defaults(handler=cmd_assemble)
    for command in (classify, assemble):
        command.add_argument("--raw", required=True, metavar="FILE", help="what claude has printed")
        command.add_argument("--model", required=True)
        command.add_argument("--cli-rc", type=int, required=True, metavar="N", help="exit code of claude")
    for name in ("receipt", "status", "ts", "role", "session-id", "effort", "independence", "session-origin"):
        assemble.add_argument("--" + name, required=True)
    for name in ("plugin-version", "repo", "branch", "slice-id", "tier", "cli-version", "schema-sha256"):
        assemble.add_argument("--" + name, default="")
    assemble.add_argument("--bind", type=json.loads, default=None, metavar="JSON", help="what `binding` says of HEAD")
    assemble.add_argument("--resume-gap", type=json.loads, default=None, metavar="SECONDS|null")
    assemble.add_argument("--scope-violated", type=json.loads, default=None, metavar="true|false|null")
    assemble.add_argument("--scope-check", default="", choices=("", "ok", "violation", "error"))
    assemble.add_argument("--tree-modified-paths", type=lambda text: json.loads(text_of(text)), default=None, metavar="JSON|null")
    assemble.add_argument("--in-git", type=_flag, required=True, metavar="0|1")
    assemble.add_argument("--synthetic", type=_flag, default=False, metavar="0|1", help="whether nothing is logged")
    return parser


def main(argv: list) -> int:
    try:
        args = _parser().parse_args(argv)
        return args.handler(args)
    except UsageError as exc:
        say("ERROR: receipt.py: %s" % exc)
        return EX_USAGE
    except (OSError, ValueError) as exc:
        say("ERROR: cannot write the receipt of this run: %s" % exc)
        return EX_ERROR


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
