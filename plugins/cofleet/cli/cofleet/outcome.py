from __future__ import annotations
# Immutable delivery receipts (`shipped` and `outcome`) stored under the repository's state directory alongside
# `receipts/`, sharing its exclusive lock, canonical digest, and durable write guarantees.

import fcntl
import functools
import os
import re
import time
from dataclasses import dataclass, field
from typing import Callable

from cofleet import base, forge, gitio, receipts, schema
from cofleet.base import SwarmError, canonical, parse_json, private_dir

VERSION = 1
PREFIXES = {"shipped": "p", "outcome": "o"}
SCHEMAS = {"shipped": "shipped.schema.json", "outcome": "outcome.schema.json"}
FILE_NAME = re.compile(r"(\d{20})-(shipped|outcome)-([po]-[0-9a-f]{16})\.json\Z")
MERGED_AT = re.compile(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d+)?(?:Z|([+-]\d\d):(\d\d))\Z")
GRACE_NS = 24 * 3600 * 10**9  # how long after a merge its checks may still end
BY_CHECKS = ("first_push_green", "ci_real_failures")  # what an outcome can say only when these are done, None until then
FAILED_CHECKS = "failed checks: "  # how a note begins that names them
NEXT_NAME = re.compile(r", (?![^()]*\))")  # between two names, and not in one as that of a job of a matrix: "unit (ubuntu, 3.9)"


@dataclass
class DeliveryLedger:
    receipts: list = field(default_factory=list)
    corrupt: list = field(default_factory=list)

    def of(self, kind: str) -> list:
        return [entry for entry in self.receipts if entry["kind"] == kind]


def ensure_store_dirs(store: receipts.Store, *subfolders: str) -> str:
    """Create state root -> repos -> repo folder -> subfolders level-by-level with 0700 permissions."""
    private_dir(store.root, readable=True)
    private_dir(os.path.dirname(store.folder))
    cur = private_dir(store.folder)
    for name in subfolders:
        cur = private_dir(os.path.join(cur, name))
    return cur


def delivery_dir(store: receipts.Store) -> str:
    return os.path.join(store.folder, "ship-receipts")


def _file_name(receipt: dict) -> str:
    return "%020d-%s-%s.json" % (receipt["created_ns"], receipt["kind"], receipt["id"])


def _listed(folder: str) -> list:
    try:
        return sorted(os.listdir(folder))
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as error:
        raise SwarmError("state_unwritable", "cannot read %s (%s)" % (folder, error.strerror))


def _read_one(folder: str, repo_id: str, name: str) -> dict:
    with open(os.path.join(folder, name), "rb") as handle:
        receipt = parse_json(handle.read())
    if not isinstance(receipt, dict):
        raise ValueError("not a JSON object")
    if isinstance(receipt.get("schema_version"), int) and receipt["schema_version"] > VERSION:
        raise ValueError("it was written by a newer version; update the plugin")
    kind = receipt.get("kind")
    if kind not in SCHEMAS:
        raise ValueError("unknown delivery receipt kind")
    wrong = schema.check(receipt, SCHEMAS[kind])
    if wrong:
        raise ValueError(wrong[0])
    if receipt["digest"] != receipts.digest_of(receipt):
        raise ValueError("its digest does not fit")
    if _file_name(receipt) != name or not receipt["id"].startswith(PREFIXES[kind] + "-"):
        raise ValueError("it has the name of another receipt")
    if receipt["repo_id"] != repo_id:
        raise ValueError("it is about another repository")
    return receipt


def _load_unlocked(store: receipts.Store) -> DeliveryLedger:
    ledger, folder = DeliveryLedger(), delivery_dir(store)
    if os.path.lexists(folder):
        private_dir(folder)
    for name in (n for n in _listed(folder) if n.endswith(".json") and not n.startswith(".")):
        try:
            ledger.receipts.append(_read_one(folder, store.repo_id, name))
        except (OSError, ValueError) as error:
            ledger.corrupt.append("%s: %s" % (os.path.join(folder, name), error))
    return ledger


def load_delivery(store: receipts.Store, is_locked: bool = False) -> DeliveryLedger:
    if is_locked or not os.path.lexists(store.lock):
        return _load_unlocked(store)
    with store.locked(fcntl.LOCK_SH):
        return _load_unlocked(store)


def append_delivery(store: receipts.Store, kind: str, subject: dict | None, body: dict, is_wanted: Callable | None = None) -> str | None:
    """Append an immutable `shipped` or `outcome` receipt under the repository lock. None, and nothing is written, when `is_wanted` says no
    to the receipts that are there by then."""
    if kind not in SCHEMAS:
        raise SwarmError("internal", "unknown delivery receipt kind: %s" % kind)
    with store.locked(fcntl.LOCK_EX):
        if is_wanted and not is_wanted(_load_unlocked(store)):
            return None
        folder = private_dir(delivery_dir(store))
        names = [n for n in _listed(folder) if n.endswith(".json") and not n.startswith(".")]
        times = [int(m.group(1)) for m in map(FILE_NAME.match, names) if m]
        receipt = {
            "schema_version": VERSION, "kind": kind, "id": base.new_id(PREFIXES[kind]),
            "created_ns": max([base.now_ns()] + [last + 1 for last in times[-1:]]),
            "repo_id": store.repo_id, "cli_version": base.cli_version(),
            "state_overridden": "COFLEET_STATE_DIR" in os.environ, "subject": subject, "body": body,
        }
        receipt["digest"] = receipts.digest_of(receipt)
        wrong = schema.check(receipt, SCHEMAS[kind])
        if wrong:
            raise SwarmError("internal", "delivery receipt invalid: %s" % "; ".join(wrong[:3]))
        try:
            return base.durable_write(folder, _file_name(receipt), canonical(receipt) + b"\n")
        except OSError as error:
            raise SwarmError("state_unwritable", "cannot write delivery receipt (%s)" % error.strerror)


def _pr_key(receipt: dict) -> tuple:
    return tuple(receipt["body"][name] for name in ("forge", "forge_repo", "pr_number"))


def _first_push_green(terminal: str, matched: bool, updates: int, post_open: int | None, info: forge.PrOutcomeInfo) -> bool | None:
    if not matched or updates > 0 or (post_open is not None and post_open > 0):
        return False
    if info.ci_real_failures is not None and info.ci_real_failures > 0:
        return False
    # Checks that were all cancelled, skipped or a warning prove nothing: without one that passed it stays unknown.
    if terminal == "merged" and info.checks_known and info.ci_real_failures == 0 and (info.ci_pending or 0) == 0 and (info.ci_passed or 0) > 0:
        return True
    return None


def _build_forge_outcome(key: tuple, group: list, info: forge.PrOutcomeInfo) -> dict:
    forge_name, forge_repo, pr_number = key
    terminal = info.state.lower()
    first = group[0]
    first_sha = first["body"]["head_sha"]
    matched = bool(info.head_sha and info.head_sha == first_sha)
    updates = sum(1 for prev, curr in zip(group, group[1:]) if prev["body"]["head_sha"] != curr["body"]["head_sha"])
    first_commits = len((first.get("subject") or {}).get("commits") or ())
    post_open = max(0, info.commit_count - first_commits) if info.commit_count is not None else None
    is_running = terminal == "merged" and (not info.checks_known or (info.ci_pending or 0) > 0)  # then nobody knows how many will fail
    return {
        "source": "forge", "enrichment": False, "forge": forge_name, "forge_repo": forge_repo,
        "pr_number": pr_number, "shipped_receipt_ids": [r["id"] for r in group],
        "terminal_state": terminal, "merged_at": info.merged_at, "first_ship_sha": first_sha,
        "final_head_sha": info.head_sha or None, "first_ship_sha_matched": matched,
        "ship_update_count": updates, "post_open_commits": post_open,
        "ci_real_failures": None if is_running else info.ci_real_failures, "ci_cancelled": info.ci_cancelled,
        "first_push_green": _first_push_green(terminal, matched, updates, post_open, info),
        "escaped_defect": None, "root_cause": None,
        "note": FAILED_CHECKS + ", ".join(info.failed_checks[:20]) if info.failed_checks else None,
    }


def _merged_ns(receipt: dict) -> int:
    """When the PR was merged, by the forge, or when we have learnt of it if it does not say so in a way that we can read."""
    found = MERGED_AT.match(receipt["body"]["merged_at"] or "")
    try:
        told = time.strptime(found.group(1), "%Y-%m-%dT%H:%M:%S")
        local = time.mktime((*told[:8], 0)) - time.timezone  # the same clock time in UTC
        hours, minutes = int(found.group(2) or 0), int(found.group(3) or 0)
        return int(local - hours * 3600 - (-minutes if (found.group(2) or "").startswith("-") else minutes) * 60) * 10**9
    except (AttributeError, ValueError, OverflowError):
        return receipt["created_ns"]


def _is_final(receipt: dict) -> bool:
    """Whether nothing more is to be learnt of a PR that has ended. One that was merged before its checks were done gets their answer later."""
    body = receipt["body"]
    is_told = all(body[name] is not None for name in BY_CHECKS)
    return body["terminal_state"] != "merged" or is_told or base.now_ns() - _merged_ns(receipt) > GRACE_NS


def _ended(ledger: DeliveryLedger) -> dict:
    """{PR: the last receipt of the forge about its end}"""
    return {_pr_key(r): r for r in ledger.of("outcome") if r["body"]["source"] == "forge" and r["body"]["terminal_state"] in ("merged", "closed")}


def _failures(body: dict) -> tuple:
    """(names of the checks that have failed by an outcome, how many these are at least). A name with a comma of its own may count for two, which
    does no harm, because only what was read in the same way is compared with it."""
    note = body["note"] or ""
    names = NEXT_NAME.split(note[len(FAILED_CHECKS):]) if note.startswith(FAILED_CHECKS) else []
    return set(names), max(len(names), body["ci_real_failures"] or 0)


def _is_news(key: tuple, body: dict, ledger: DeliveryLedger) -> bool:
    """Whether an outcome says more of a PR than its last receipt. Another sync may have written that while this one asked the forge, so whichever
    comes last, no failure is forgotten: one that nobody knew of is always news, also after a green one, and an answer that lacks one that is
    known is the older word of the two. Of the rest, what is known by now is never taken back."""
    known = _ended(ledger).get(key)
    if known is None:
        return True
    was = known["body"]
    (names, count), (names_now, count_now) = _failures(was), _failures(body)
    is_forgetful = not names <= names_now or count_now < count or (was["first_push_green"] is False and body["first_push_green"] is True)
    if body["terminal_state"] != "merged" or is_forgetful:
        return False
    is_new = {name: was[name] is None for name in BY_CHECKS if (was[name] is None) != (body[name] is None)}
    return names < names_now or count_now > count or (bool(is_new) and all(is_new.values()))


def sync_outcomes(repo: gitio.Repo, store: receipts.Store, adapter: forge.Forge | None = None,
                  host_aliases: dict | None = None) -> dict:
    """Query forge for every shipped PR lacking a terminal outcome receipt and write immutable outcome receipts. One whose checks were not
    done when it was merged is asked about once more, for a day; the receipt with their answer then counts instead of the first."""
    ledger = load_delivery(store)
    if ledger.corrupt:
        raise SwarmError("corrupt_receipt", "corrupt delivery receipts: %s" % "; ".join(ledger.corrupt))
    grouped: dict = {}
    for receipt in ledger.of("shipped"):
        grouped.setdefault(_pr_key(receipt), []).append(receipt)
    ended = _ended(ledger)
    adapters, written, errors, open_prs, notes = {}, [], [], [], []
    for key, group in ((key, group) for key, group in grouped.items() if key not in ended or not _is_final(ended[key])):
        forge_name, forge_repo, pr_number = key
        try:
            client = adapter or adapters.setdefault(forge_name, forge.open_forge(repo.root, name=forge_name, host_aliases=host_aliases))
            info = client.query_pr_outcome(pr_number, forge_repo)
        except SwarmError as error:
            errors.append("PR #%d (%s): %s" % (pr_number, forge_name, error))
            continue
        body = _build_forge_outcome(key, group, info)
        if info.state == "OPEN" and key not in ended:
            open_prs.append((store.repo_id, *key))
            continue
        path = append_delivery(store, "outcome", None, body, functools.partial(_is_news, key, body))
        if path is None:
            continue
        written.append(path)
        notes += ["PR #%d (%s): %s" % (pr_number, forge_name, body["note"])] if body["note"] else []
    return {"synced": len(written), "already_terminal": len(ended), "still_open": len(open_prs),
            "open_prs": open_prs, "receipts": written, "errors": errors, "notes": notes}


def _clean_opt(value: str | None) -> str | None:
    stripped = value.strip() if value else ""
    return stripped or None


def record_enrichment(repo: gitio.Repo, store: receipts.Store, *, pr_number: int, escaped_defect: bool | None = None,
                      root_cause: str | None = None, note: str | None = None, forge_name: str | None = None,
                      host_aliases: dict | None = None) -> str:
    """Append an optional human enrichment outcome receipt without duplicating PR counts or spend."""
    cause_text, note_text = _clean_opt(root_cause), _clean_opt(note)
    if pr_number < 1:
        raise SwarmError("usage", "--pr must be a positive integer")
    if escaped_defect is None and not cause_text and not note_text:
        raise SwarmError("usage", "outcome record needs at least one of --escaped-defect, --root-cause, or --note")
    ledger = load_delivery(store)
    if ledger.corrupt:
        raise SwarmError("corrupt_receipt", "corrupt delivery receipts: %s" % "; ".join(ledger.corrupt))
    matching = [r for r in ledger.of("shipped") if r["body"]["pr_number"] == pr_number]
    used_forge = matching[-1]["body"]["forge"] if matching else (forge_name or forge.detect_forge_name(repo.root, host_aliases=host_aliases))
    used_repo = matching[-1]["body"]["forge_repo"] if matching else ""
    body = {
        "source": "human", "enrichment": True, "forge": used_forge, "forge_repo": used_repo,
        "pr_number": pr_number, "shipped_receipt_ids": [r["id"] for r in matching],
        "terminal_state": None, "merged_at": None, "first_ship_sha": None, "final_head_sha": None,
        "first_ship_sha_matched": None, "ship_update_count": None, "post_open_commits": None,
        "ci_real_failures": None, "ci_cancelled": None, "first_push_green": None,
        "escaped_defect": escaped_defect, "root_cause": cause_text, "note": note_text,
    }
    return append_delivery(store, "outcome", None, body)
