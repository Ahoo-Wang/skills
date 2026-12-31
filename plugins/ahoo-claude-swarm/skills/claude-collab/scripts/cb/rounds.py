"""The state machine: rounds of reviews, the ledger of their findings, and what trips a breaker."""

from __future__ import annotations

import json
import os
import re
import time

from cb.core import ACTION_RANK, DEFAULT_SCHEMA, LEVEL_RANK, MAX_STALLS, RECEIPT_VERSION, REVIEW_ROLES, _is_full_sha, _is_int
from cb.core import _is_real, _now, _warn, tier_rank
from cb.commits import _described
from cb.state import _fresh_fixes, _fresh_implement, _fresh_tests
from cb.slices import _close_converged_slices, _entry_rank, _forget_closing

REVIEW_MODEL = "claude-opus-5-6"
REVIEW_EFFORT = "xhigh"
MAX_REVIEW_LOG = 500
SEVERE = ("critical", "high")
MIN_RATIONALE = 20  # characters that a reviewer has to spend on why a finding is closed
MAX_ROUNDS = 3


def _is_approving(rnd: dict) -> bool:
    """Every review of the round approved, and none has an open blocker. A review without -s never does."""
    return bool(rnd["reviews"]) and all(
        r.get("verdict") == "approved" and not r["blockers"] for r in rnd["reviews"].values()
    )


def _has_unchecked(review: dict) -> bool:
    """Whether a reviewer says that something material was left unchecked. One that does not say so is none."""
    n = review.get("not_checked_material")
    return _is_int(n) and n > 0


def converged(rnd: dict) -> bool:
    """The round approved, and left nothing material unchecked."""
    return _is_approving(rnd) and not any(map(_has_unchecked, rnd["reviews"].values()))


def is_incomplete(rnd: dict) -> bool:
    """The round approved, but left something material unchecked: it settles nothing, and holds nothing against the code."""
    return _is_approving(rnd) and any(map(_has_unchecked, rnd["reviews"].values()))


def open_blockers(rnd: dict) -> list[tuple[str, dict]]:
    return [(sid, b) for sid, r in rnd["reviews"].items() for b in r["blockers"]]


def regressed(prev: dict, cur: dict) -> str | None:
    """Why the second round is no progress over the first one, or None."""
    p, c = open_blockers(prev), open_blockers(cur)
    if not c:
        return None
    if len(c) >= len(p):
        return "round2_no_progress"
    files = {b["file"] for _, b in p if b["file"]}  # two findings that name no file are not in the same one
    known = {(sid, b["id"]) for sid, b in p}
    if 2 * len(c) > len(p) and any(b["file"] in files and (sid, b["id"]) not in known for sid, b in c):
        return "round2_same_file"
    return None


def route(st: dict, rule: str) -> str:
    """Who has to act: the architect when the design is in question or an `implement` fix did not help."""
    if rule in ("escalate_architecture", "implement_stall") or st["implement"]["fix_ok"]:
        return "architect"
    return "implement"


def trip(
    st: dict, rule: str, action: str, level: str, reason: str = "", receipt: str | None = None,
    head_sha: str | None = None, where: str = "",
) -> dict:
    """Open the breaker, or tighten an open one. Neither its level nor its action is ever lowered.

    `head_sha` is the commit that it is about: whatever carries that one is held as well, on any other branch, also when
    it was amended or rebased meanwhile. For that its tree and its patch are noted down, which git tells in `where`.
    """
    st["seq"] += 1
    rounds = st.get("rounds") or []
    about = _described(st.get("heads") or [], head_sha, where) if _is_full_sha(head_sha) else {}
    new = {
        "rule": rule, "required_action": action, "level": level, "round": len(rounds),
        "open_blocking": len(open_blockers(rounds[-1])) if rounds else 0, "trip_seq": st["seq"], "opened_at": _now(),
        "receipt": receipt, "reason": reason or rule, "head_sha": about.get("sha"), "head_tree": about.get("tree") or None,
        "head_patch_id": about.get("patch_id") or None,
    }
    old = st["breaker"]
    if old is not None:
        new["opened_at"] = old.get("opened_at") or new["opened_at"]
        if not new["head_sha"]:
            new.update({field: old.get(field) for field in ("head_sha", "head_tree", "head_patch_id")})
        new["level"] = max(level, old["level"], key=LEVEL_RANK.__getitem__)
        if ACTION_RANK[old["required_action"]] > ACTION_RANK[action]:  # the rule has to explain what is still required
            new.update({field: old.get(field) for field in ("required_action", "rule", "reason", "receipt")})
    st["breaker"] = new
    return new


def _close_breaker(st: dict) -> None:
    st["breaker"] = None


def _mark_rework(st: dict, why: str) -> None:
    """Note what the code is reworked for. The first reason stays until a fresh review has approved it."""
    st["lineage"]["rework"] = st["lineage"].get("rework") or why


def _new_cycle(st: dict, settled: bool) -> None:
    """Begin anew. Only when the findings so far are `settled` are they forgotten as well."""
    st["cycle_id"] += 1
    st["rounds"] = []
    if settled:
        st["findings_ledger"] = {}
    st["implement"] = _fresh_implement()
    st["fixes"] = _fresh_fixes()
    st["tests"] = _fresh_tests()


def _is_blocking(breaker: dict | None) -> bool:
    return breaker is not None and breaker["level"] == "block"


def _norm_finding_file(name, cwd: str) -> str:
    """The file of a finding as a path below the worktree: without its line, `./` and the -C directory."""
    f = re.sub(r"(?::\d+)+\Z", "", name.strip()) if isinstance(name, str) else ""
    for root in (cwd, os.path.realpath(cwd)) if cwd else ():
        if f.startswith(root.rstrip("/") + "/"):
            f = f[len(root.rstrip("/")) + 1 :]
            break
    while f.startswith("./"):
        f = f[2:]
    return f


def _read_review(raw, receipt: dict, cwd: str, receipt_path: str) -> dict:
    """What the state keeps of a review: verdict, open blockers and where the rest is."""
    output = raw.get("structured_output") if isinstance(raw, dict) else None
    output = output if isinstance(output, dict) else {}
    findings = output.get("findings")
    if isinstance(findings, list):
        blockers = [
            {"id": str(f.get("id")), "file": _norm_finding_file(f.get("file"), cwd)} for f in findings if isinstance(f, dict)
            and f.get("status") == "open" and f.get("severity") != "minor"
        ]
        total = len(findings)
    else:
        # Without the findings only their number is known. It must not get lost.
        count = receipt.get("open_blocking")
        blockers = [{"id": "unlisted-%d" % (n + 1), "file": ""} for n in range(count if _is_int(count) else 0)]
        total = receipt.get("findings_total") if _is_int(receipt.get("findings_total")) else 0
    verdict, unchecked = output.get("verdict", receipt.get("verdict")), receipt.get("not_checked_material")
    return {
        "verdict": verdict if isinstance(verdict, str) else None, "blockers": blockers, "findings_total": total,
        "not_checked_material": unchecked if _is_int(unchecked) else None, "receipt": receipt_path, "ts": _now(),
    }


def ledger_open(st: dict) -> list[str]:
    """The keys of all blocking findings that no reviewer has accounted for yet."""
    return sorted(k for k, e in st["findings_ledger"].items() if e["status"] == "open")


def _open_note(st: dict) -> str:
    """What to say of the findings that are still open, or ""."""
    keys = ledger_open(st)
    if not keys:
        return ""
    return "%d finding(s) stay open until a reviewer accounts for them: %s" % (len(keys), ", ".join(keys[:20]))


def _numbered_id(seen: dict, fid: str) -> str:
    """`fid`, or `fid#2` and so on when one review uses it again for another finding. `seen` counts them."""
    seen[fid] = seen.get(fid, 0) + 1
    return fid if seen[fid] == 1 else "%s#%d" % (fid, seen[fid])


def _opening_key(ledger: dict, sid: str, fid: str) -> str:
    """Where a review puts a finding that blocks. The ids of two reviewers have nothing to do with each other."""
    own = next((key for key, e in ledger.items() if e["sid"] == sid and e["id"] == fid), None)
    if own is not None or fid in ledger:
        return fid if own is None else own  # else that of another reviewer, by its key
    short = "%s@%s" % (fid, sid[:8])
    return short if short not in ledger else "%s@%s" % (fid, sid)


def _closing_key(ledger: dict, sid: str, fid: str) -> str | None:
    """The finding that a reviewer accounts for: its own (by bare id), or any finding by its full ledger key."""
    own = next((key for key, e in ledger.items() if e["sid"] == sid and e["id"] == fid), None)
    if own is not None or fid in ledger:
        return fid if own is None else own
    return next((key for key, e in ledger.items() if fid == "%s@%s" % (e["id"], e["sid"])), None)


def _why_held(e: dict, f: dict, sid: str, tree: str, patch_id) -> str:
    """Why the word of a reviewer does not close a finding, or ""."""
    rationale = f.get("disposition_rationale")
    if len(" ".join(rationale.split()) if isinstance(rationale, str) else "") < MIN_RATIONALE:
        return "no_rationale"
    if f.get("evidence") not in ("executed", "traced"):
        return "weak_evidence"
    if f["status"] == "fixed":
        same = tree == e.get("tree") or (_is_real(patch_id) and patch_id == e.get("patch_id"))
        return "same_code" if same else ""
    return "" if sid == e["sid"] else "not_its_reviewer"


def _apply_ledger(
    st: dict, sid: str, raw, review: dict, receipt: dict, subject: str, cwd: str, open_only: bool = False
) -> None:
    """Open what a review blocks on, and close what it accounts for.

    With `open_only` it closes nothing: a review that comes late knows nothing of what was found since, and one that left
    something material unchecked cannot say that all is well.

    An approval as such closes nothing, or a fresh reviewer that never heard of a finding would settle it. A
    finding is closed by `fixed` (other code than it was found in), or by `withdrawn` or a lower severity (the
    reviewer that found it), each with a rationale and evidence. `held` says why an open one is still open.
    """
    ledger = st["findings_ledger"]
    tree = receipt["tree"] if _is_real(receipt.get("tree")) else subject
    patch_id = receipt.get("patch_id")
    output = raw.get("structured_output") if isinstance(raw, dict) else None
    findings = output.get("findings") if isinstance(output, dict) else None
    if isinstance(findings, list):
        # Now that this session says what it found, the numbers that stood for it are of no use any more.
        numbers = [k for k, e in ledger.items() if e["sid"] == sid and e["id"].startswith("unlisted-")]
        for key in numbers if not open_only else []:
            del ledger[key]
        findings = [f for f in findings if isinstance(f, dict)]
    else:
        findings = [dict(b, status="open", severity=None) for b in review["blockers"]]

    named, seen_open = set(), {}
    for f in findings:
        if f.get("status") != "open" or f.get("severity") == "minor":
            continue
        fid = _numbered_id(seen_open, str(f.get("id")))
        key = _opening_key(ledger, sid, fid)
        named.add(key)
        old = ledger.get(key) or {"id": fid, "sid": sid}
        ledger[key] = dict(
            old, status="open", severity=f.get("severity"), file=_norm_finding_file(f.get("file"), cwd), reason=None,
            closed_by=None, held=old.get("held") if open_only else None, round=len(st["rounds"]), tree=tree,
            patch_id=patch_id, head_sha=receipt.get("head_sha"), receipt=review["receipt"],
        )
    if open_only:
        return
    for f in findings:
        word = f.get("status")
        if word == "open" and f.get("severity") == "minor":
            word = "downgraded"
        if word not in ("fixed", "withdrawn", "downgraded"):
            continue  # open and blocking, which is done, or no word that closes anything
        key = _closing_key(ledger, sid, str(f.get("id")))
        if key is None or key in named or ledger[key]["status"] != "open":
            continue
        named.add(key)
        why = _why_held(ledger[key], f, sid, tree, patch_id)
        if why:
            ledger[key]["held"] = why
        else:
            ledger[key].update(status=word, reason=f["disposition_rationale"][:500], closed_by=sid, held=None)
    for key, e in ledger.items():
        if e["status"] == "open" and key not in named:
            e["held"] = "omitted"


def receipt_digest(receipt: dict) -> str:
    """The identity of a receipt, whatever `record` has added to it."""
    import hashlib
    body = {k: v for k, v in receipt.items() if k != "circuit_breaker"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def _log_review(
    st: dict, sid: str, receipt: dict, review: dict, receipt_path: str, ticket: dict | None = None,
    head_sha: str | None = None,
) -> dict:
    """Append a review to the log, and return its row.

    `sound` says that nothing is wrong with the receipt itself, whatever code it is about, and `independence` is that of
    the reviewer: whoever goes on with a session knows what was said there.
    """
    ticket = ticket or {}
    role = ticket.get("role") or receipt.get("role")
    resumed = bool(ticket.get("resume")) or role == "rereview" or receipt.get("independence") != "fresh"
    row = {
        "session_id": sid, "tree": receipt.get("tree"), "patch_id": receipt.get("patch_id"), "base_sha": receipt.get("base_sha"),
        "verdict": review["verdict"], "open_blocking": len(review["blockers"]),
        "not_checked_material": receipt.get("not_checked_material"),
        "receipt": receipt_path, "receipt_sha256": receipt_digest(receipt), "waived": False, "ts": _now(),
        "ts_ns": time.time_ns(),  # tells apart what one reviewer said twice within a second
        "role": role, "independence": "resumed" if resumed else "fresh", "head_sha": head_sha or None,
        "sound": _intrinsic_rejection(receipt) is None,
    }
    st["review_log"] = (st["review_log"] + [row])[-MAX_REVIEW_LOG:]
    return row


def _is_adverse(row: dict) -> bool:
    """Whether a logged review has found something to say against the code, waived or not."""
    return bool(row.get("verdict") != "approved" or row.get("open_blocking") or row.get("not_checked_material"))


def _is_veto(row: dict) -> bool:
    """Whether a logged review stands against the code that it is about."""
    return not row.get("waived") and _is_adverse(row)


def _is_new_subject(st: dict, previous: dict | None, receipt: dict, subject: str) -> bool:
    """Whether a review is about other code than the one before it, which is `previous` in the log."""
    if st["rounds"]:
        return st["rounds"][-1]["subject"] != subject
    # An implement run has begun a new cycle since. When it has changed nothing, this is no other code.
    return previous is None or not _is_real(receipt.get("tree")) or previous.get("tree") != receipt["tree"]


def _new_severe(before: dict, st: dict) -> list[str]:
    """The open critical and high findings that nobody knew `before` a review, which are the ones that were open then.

    One that was known as a lesser finding is new as a severe one. The id of another reviewer means the same finding only
    when it names the same file.
    """
    known = [b for b in before.values() if b.get("severity") in SEVERE]
    return sorted(
        k for k, e in st["findings_ledger"].items()
        if e["status"] == "open" and e.get("severity") in SEVERE
        and not (k in before and before[k].get("severity") in SEVERE)
        and not any(
            b["id"] == e["id"] and (b["sid"] == e["sid"] or (b.get("file") and b.get("file") == e.get("file"))) for b in known
        )
    )


def _add_to_round(st: dict, sid: str, review: dict, subject: str) -> None:
    """Reviews of the same subject are one round. After an approved one that left nothing open, a new cycle begins."""
    rounds = st["rounds"]
    if rounds and rounds[-1]["subject"] == subject:
        rounds[-1]["reviews"][sid] = review
        return
    if rounds and converged(rounds[-1]) and not ledger_open(st):
        _new_cycle(st, settled=True)
    st["rounds"].append({"subject": subject, "reviews": {sid: review}})


def _adverse_round_rule(st: dict, judged: list[dict], severe_new) -> str | None:
    """The rule that a round which did not converge trips, or None. `judged` are the rounds that can be compared."""
    if any(r.get("verdict") == "escalate_architecture" for r in st["rounds"][-1]["reviews"].values()):
        return "escalate_architecture"
    if max(st["implement"]["stalls"], st["fixes"]["blocked"]) >= MAX_STALLS:
        return "implement_stall"
    if len(judged) >= MAX_ROUNDS:
        return "round3_non_convergence"
    rule = regressed(judged[0], judged[1]) if len(judged) == 2 else None
    if rule is None and len(judged) >= 2 and severe_new:
        return "new_severe_blocker"  # fewer blockers, but the last fix has brought or uncovered one that weighs
    return rule


def _has_tripped(st: dict, rule: str) -> bool:
    """Whether a review of this very round has tripped the breaker already, for `rule` or for no less than it asks for."""
    old, receipts = st["breaker"], [r.get("receipt") for r in st["rounds"][-1]["reviews"].values()]
    is_ours = _is_blocking(old) and (old.get("receipt") in receipts or old["trip_seq"] == st["rounds"][-1].get("trip_seq"))
    is_less = is_ours and rule != "escalate_architecture" and ACTION_RANK[route(st, rule)] <= ACTION_RANK[old["required_action"]]
    return is_less or (is_ours and old.get("rule") == rule)


def _judge_round(
    st: dict, active: dict | None, review: dict, log, closed_head: str | None = "", contract_sha256: str = "",
    in_force: list[dict] | None = None, severe_new=(), head_sha: str | None = None, where: str = "",
) -> bool:
    """What the last round means now that `review` is in it; True when it tripped the breaker.

    `closed_head` is that of _closing_head(): a slice that this closes is done once that commit is merged.
    `contract_sha256` is the contract that the review was started under, and `in_force` are all of its branch then, as
    {slice_id, tier, contract_sha256}: the review settles, or opens again, each of them and not only the active one.
    `severe_new` is what _new_severe() says of it, and `head_sha` the commit that it is about, which git knows in `where`.
    """
    rounds = st["rounds"]
    targets = [(s["slice_id"], s.get("tier") or "", s.get("contract_sha256") or "") for s in in_force or []]
    own = active["slice_id"] if active else None
    if active:
        targets = [(sid, tier, digest or (contract_sha256 if sid == own else "")) for sid, tier, digest in targets]
        if own not in {sid for sid, _, _ in targets}:
            targets.append((own, active.get("tier") or "", contract_sha256))

    if converged(rounds[-1]):
        st["implement"]["pending"] = None
        if ledger_open(st):
            return False  # approved, but nobody has accounted for what was found before: nothing is settled
        if st["breaker"] is not None and not _is_blocking(st["breaker"]):
            log("clear", "review approved", st["breaker"])
            _close_breaker(st)
        if closed_head is not None:
            _close_converged_slices(st, own, targets, closed_head, where)
        return False

    if is_incomplete(rounds[-1]):
        # Neither an approval nor a word against the code: whatever was open or closed before stays so.
        _warn("REVIEW_UNSOUND: approved review left material surfaces unchecked; nothing settled")
        rule, last = "round3_non_convergence", rounds[-MAX_ROUNDS:]
        if _has_unchecked(review) and len(last) == MAX_ROUNDS and all(map(is_incomplete, last)) and not _has_tripped(st, rule):
            reason = "%d consecutive incomplete reviews with unchecked material surfaces" % MAX_ROUNDS
            log("trip", "", trip(st, rule, route(st, rule), "block", reason, review["receipt"], head_sha, where))
            rounds[-1]["trip_seq"] = st["breaker"]["trip_seq"]
            return True
        return False

    for sid, tier, _ in targets:
        entry = st["slices"].get(sid)
        # As above: a review says nothing about a slice below T3 that is not the active one.
        if entry is None or (sid != own and max(_entry_rank(entry), tier_rank(tier)) < 3):
            continue
        entry["closed"] = False
        _forget_closing(entry)
    if st["implement"]["pending"] == "fix":
        st["implement"]["stalls"] += 1
    st["implement"]["pending"] = None
    if st["fixes"]["unreviewed"]:
        st["fixes"] = {"unreviewed": False, "blocked": st["fixes"]["blocked"] + 1}

    judged = [r for r in rounds if not is_incomplete(r)]  # an incomplete one has no blockers to compare with
    rule = _adverse_round_rule(st, judged, severe_new)
    if rule is None or _is_approving({"reviews": {"": review}}) or _has_tripped(st, rule):
        return False  # a round trips once, and never for a review that has nothing to say against the code
    severe = ", new critical or high: " + ", ".join(list(severe_new)[:5]) if rule == "new_severe_blocker" else ""
    reason = "open blockers per round: " + " -> ".join(str(len(open_blockers(r))) for r in judged) + severe
    log("trip", "", trip(st, rule, route(st, rule), "block", reason, review["receipt"], head_sha, where))
    rounds[-1]["trip_seq"] = st["breaker"]["trip_seq"]  # a stronger breaker from elsewhere has kept its own receipt
    return True


def _read_receipt(path: str) -> dict:
    """Raises OSError or ValueError."""
    with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
        receipt = json.load(f)
    if not isinstance(receipt, dict):
        raise ValueError("root is not an object")
    return receipt


def _intrinsic_checks(r: dict) -> tuple:
    """What has to hold for a receipt itself, as (code, whether it does, what is wrong otherwise)."""
    import hashlib
    models = r.get("actual_models") if isinstance(r.get("actual_models"), list) else []
    models = [m for m in models if isinstance(m, str) and re.search("opus|sonnet|fable", m)]
    is_model = re.compile(re.escape(REVIEW_MODEL) + r"(?!\d)").match
    try:
        with open(DEFAULT_SCHEMA, "rb") as f:
            schema = hashlib.sha256(f.read()).hexdigest()
    except OSError:
        schema = ""

    def number(field: str, wanted: int) -> bool:
        return _is_int(r.get(field)) and r[field] == wanted

    return (
        ("receipt_version", number("receipt_version", RECEIPT_VERSION), "it is no receipt of version %d" % RECEIPT_VERSION),
        (
            "role", r.get("role") in REVIEW_ROLES and r.get("session_origin_role") == "review",
            "it is no review, or its session did not begin as one",
        ),
        ("status", r.get("status") == "ok", "the run did not finish"),
        ("cli_exit_code", number("cli_exit_code", 0), "the CLI failed"),
        ("verdict", r.get("verdict") == "approved", "the reviewer did not approve"),
        ("open_blocking", number("open_blocking", 0), "it has open findings"),
        (
            "model", r.get("model") == REVIEW_MODEL and bool(models) and all(map(is_model, models)),
            "it was not reviewed by %s" % REVIEW_MODEL,
        ),
        ("effort", r.get("effort") == REVIEW_EFFORT, "it was not reviewed with effort %s" % REVIEW_EFFORT),
        ("schema_mismatch", bool(schema) and r.get("schema_sha256") == schema, "it was not asked by this findings schema"),
        ("material_unchecked", number("not_checked_material", 0), "the reviewer left something material unchecked"),
        (
            "reviewed_files_missing",
            r.get("patch_id") == "empty" or (_is_int(r.get("reviewed_files_count")) and r["reviewed_files_count"] >= 1),
            "the reviewer did not list any reviewed files",
        ),
    )


def _first_fault(checks) -> tuple[str, str] | None:
    return next(((code, text) for code, ok, text in checks if not ok), None)


def _intrinsic_rejection(r: dict) -> tuple[str, str] | None:
    """Why a receipt approves nothing at all, whatever code it is about and whoever has recorded it; else None."""
    return _first_fault(_intrinsic_checks(r))
