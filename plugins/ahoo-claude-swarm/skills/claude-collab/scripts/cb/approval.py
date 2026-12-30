"""What a receipt is about, and whether it approves; and what a second model says."""

from __future__ import annotations

import json
import os
import re
import time

from cb.core import CLI_LOCK_TIMEOUT, EX_ERROR, EX_HOLD, StateUnavailable, TIER_NAMES, UsageError, _Lock, _breakers_dir
from cb.core import _collab, _is_full_sha, _is_int, _is_real, _need_text, _now, _sanitize_text, _warn, sanitize_message_token
from cb.core import tier_rank
from cb.gitctx import _git, _git_line, _has_replace_or_grafts, _has_shadowed_origin_ref, _head, _is_clean, _replace_text
from cb.gitctx import _shadow_text, norm_branch, resolve_git_context
from cb.commits import _add_head, _branches_of, _described, _is_whole_change, _remote_name, binding
from cb.paths import _change_evidence
from cb.state import _entry_at, _lineage_for, _load_repo, _load_scopes, _new_scope_state, _save_state, scope_path
from cb.messages import _missing_contract_message, _missing_contracts_text, format_breaker_directive
from cb.slices import _changed_production_files, _claimable, _on_branch, _rank_of, _tests_of, load_slices
from cb.rounds import _first_fault, _intrinsic_checks, _is_veto, _read_receipt, ledger_open, receipt_digest
from cb.view import _carried, _carry_base, _checkout, _entry_info, _has_commit, _resolve_run, _strictest, _tree_in_base
from cb.view import _view
from cb.preflight import _need_gitdir, _write_once

MAX_ADVERSE_CRITICS = 100

DUAL_CRITIC_MIN_TIER = 2  # from this tier on, a second model has to approve as well
CRITIC_RECORD_VERSION = 1
CRITIC_VERDICTS = ("approved", "changes_requested", "escalate_architecture")
CRITIC_MODEL_RE = re.compile(r"\A[a-z0-9][a-z0-9._:/@+-]{1,79}\Z")
# A second opinion of the family that wrote and reviewed the code is none, and neither is one of nobody in particular.
CRITIC_MODEL_FAMILY = ("claude", "anthropic", "opus", "sonnet", "haiku", "fable")
CRITIC_MODEL_NAMELESS = ("default", "best", "auto", "unknown", "none", "test", "human")
MAX_CRITIC_REPORT = 4 * 1024 * 1024


def _is_about(row: dict, tree, patch_id) -> bool:
    """Whether a receipt, a logged review, a critic record or a waiver is about this very code."""
    return bool((_is_real(tree) and row.get("tree") == tree) or (_is_real(patch_id) and row.get("patch_id") == patch_id))


def _rejection(r: dict, tree, patch_id) -> tuple[str, str] | None:
    """Why a receipt cannot approve the tree in question whatever is known besides, as (code, text); else None."""
    cb = r.get("circuit_breaker") if isinstance(r.get("circuit_breaker"), dict) else {}
    version, *others = _intrinsic_checks(r)
    recorded = cb.get("phase") == "record" and cb.get("state") in ("CLOSED", "OPEN")
    return _first_fault([
        version, ("synthetic_receipt", cb.get("synthetic") is False, "the circuit breaker did not count this run"),
        ("unrecorded_receipt", recorded, "the circuit breaker has not recorded this run"), *others,
        ("unbound_receipt", _is_about(r, tree, patch_id), "it is about another tree and another patch"),
    ])


def _findings_against(
    states: list[dict], related: list[dict], names, cwd: str, base_ref: str, branch_slices=(), own: dict | None = None
) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """The open findings that concern HEAD: those of the `related` scopes, and of every other one that is about it.

    That is one which shares a name with them or with this run (`names`), which has worked on a slice of them or of
    this branch (`branch_slices`), or which has an open finding in a commit of this change: neither a new name for the
    branch nor another commit on top leaves a finding behind.

    Returns their keys, and of each scope but `own` that holds some its key and the sessions that found them.
    """
    aliases = set(names).union(*(st["aliases"] for st in related))
    slice_ids = set(branch_slices).union(*(st["slices"] for st in related))
    slice_ids.update(a[len("slice:") :] for a in aliases if a.startswith("slice:"))
    fork = _git_line(cwd, "merge-base", _remote_name(base_ref), "HEAD") if not base_ref.startswith("-") else ""
    # A review in an isolated tree names the neutral commit there, and only its tree is that of a commit here.
    trees = set(_git_line(cwd, "log", "--format=%T", fork + "..HEAD").split()) if fork else set()
    known: dict[str, bool] = {}

    def is_ancestor(sha: str, tip: str) -> bool:
        return _git(cwd, "merge-base", "--is-ancestor", sha, tip) is not None

    def is_ours(e: dict) -> bool:
        if _is_real(e.get("tree")) and e["tree"] in trees:
            return True
        sha = e.get("head_sha")
        if not isinstance(sha, str) or not re.match(r"\A[0-9a-f]{40,64}\Z", sha):
            return False
        if sha not in known:
            known[sha] = is_ancestor(sha, "HEAD") and not (fork and is_ancestor(sha, fork))
        return known[sha]

    keys = {key for st in related for key in ledger_open(st)}
    foreign = []
    for st in states:
        found = ledger_open(st)
        if not found:
            continue
        ledger = st["findings_ledger"]
        named = aliases & set(st["aliases"]) or slice_ids & set(st["slices"])
        if not named and not any(is_ours(ledger[key]) for key in found):
            continue
        keys.update(found)
        if own is None or st["scope_key"] != own["scope_key"]:
            foreign.append((st["scope_key"], sorted({ledger[key]["sid"] for key in found if ledger[key]["sid"]})))
    return sorted(keys), foreign


def _critic_model_fault(model: str) -> str:
    """Why this name of a model cannot stand for a second opinion, or ""."""
    if not CRITIC_MODEL_RE.match(model):
        return "it must be 2 to 80 plain characters: a-z, 0-9 and . _ : / @ + -"
    family = next((name for name in CRITIC_MODEL_FAMILY if name in model), "")
    if family:
        return "a model of the family that reviews already (%s) is no second opinion" % family
    return "it names no model" if model in CRITIC_MODEL_NAMELESS else ""


def _critics_dir(gitdir: str) -> str:
    return _collab(gitdir, "critics")


def _is_critic_record(row, name: str) -> bool:
    """Whether `row` is what record-critic has written into the file `name`."""
    texts = ("id", "ts", "model", "verdict", "tree", "patch_id", "base_sha", "report_sha256")
    return (
        isinstance(row, dict) and _is_int(row.get("record_version")) and row["record_version"] == CRITIC_RECORD_VERSION
        and all(isinstance(row.get(field), str) and row[field] for field in texts) and row["id"] + ".json" == name
        and row["verdict"] in CRITIC_VERDICTS and not _critic_model_fault(row["model"]) and _is_int(row.get("ts_ns"))
        and _is_int(row.get("open_blocking")) and row["open_blocking"] >= 0
    )


def _critic_records(gitdir: str) -> tuple[list[dict], list[tuple[str, bytes | None]]]:
    """(the records of all critics, (name, content) of each file that is none; None when nobody can read it)."""
    records, broken = [], []
    directory = _critics_dir(gitdir)
    try:
        names = sorted(n for n in os.listdir(directory) if n.endswith(".json") and not n.startswith("."))
    except FileNotFoundError:
        return [], []
    except OSError:
        return [], [("critics", None)]
    for name in names:
        raw = None
        try:
            with open(os.path.join(directory, name), "rb") as f:
                raw = f.read()
            row = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, RecursionError):
            row = None
        if _is_critic_record(row, name):
            records.append(row)
        else:
            broken.append((name, raw))
    return records, broken


def _effective_tier(view: dict, run: dict) -> tuple[int, str, str]:
    """(rank, tier, slice id) of the strictest contract that this change ships under; (0, "", "") without any.

    What a receipt calls itself does not count, nor does a contract that was waived or is merged already. What the change
    itself amounts to raises the tier that its contract names, but is no contract where there is none.
    """
    st, infos = view["state"], list(view["in_force"])
    claimed = run["slice_file"]
    if claimed is not None and claimed["slice_id"] not in view["retired"] and _claimable(claimed, view["branches"]):
        infos.append(claimed)
    found = [(tier_rank(m["tier"] or ""), m["tier"] or "", m["slice_id"]) for m in view["missing_contracts"]]
    for info in infos:
        rank, tier = _rank_of(st, info) if st else tier_rank(info["tier"]), info["tier"]
        if tier_rank(tier) != rank:
            tier = st["slices"][info["slice_id"]].get("tier") or ""  # that of its snapshot, which is higher
        found.append((rank, tier, info["slice_id"]))
    rank, tier, slice_id = max(found, key=lambda f: f[0], default=(0, "", ""))
    if 0 < rank < 3 and _checkout(run) is not None:
        tests = _tests_of(st, {"slice_id": slice_id}) if st else None
        if tests is None:
            tests = next((info["test_paths"] for info in infos if info["slice_id"] == slice_id), None)
        root, files = _changed_production_files(run["cwd"], run["gitdir"], run["base"], "", tests)
        floor = _change_evidence().tier_floor(files, root)[0] if files else 1
        if floor > rank:
            return floor, TIER_NAMES[floor], slice_id
    return rank, tier, slice_id


def _answer(code: int, word: str, text: str = "", signoff: dict | None = None) -> dict:
    return {"code": code, "word": word, "text": text, "signoff": signoff}


def _reject(word: str, text: str) -> dict:
    return _answer(EX_ERROR, word, _sanitize_text(text, 600))


def _hold(word: str, text: str) -> dict:
    return _answer(EX_HOLD, word, _sanitize_text(text, 600))


def _is_yes(c: dict) -> bool:
    """Whether a critic record approves the code that it is about."""
    return c["verdict"] == "approved" and c["open_blocking"] == 0


class _Case:
    """What decide_approval() decides on: HEAD, its receipt `r`, and what this repository knows of both."""

    def __init__(self, gitdir: str, cwd: str, base: str, tree, patch_id, run: dict, view: dict, r: dict) -> None:
        self.gitdir, self.cwd, self.base, self.tree, self.patch_id = gitdir, cwd, base, tree, patch_id
        self.run, self.view, self.own, self.r = run, view, view["state"], r
        self.ranges: dict[str, bool] = {}

    def is_about(self, row: dict) -> bool:
        return _is_about(row, self.tree, self.patch_id)

    def is_whole(self, base_sha) -> bool:
        key = base_sha if isinstance(base_sha, str) else ""
        if key not in self.ranges:
            self.ranges[key] = _is_whole_change(self.cwd, self.base, key)
        return self.ranges[key]

    def load_scopes(self) -> None:
        """Every scope of this repository, and those among them that have recorded the receipt."""
        self.scopes = _load_scopes(self.gitdir)
        self.states = [e["state"] for e in self.scopes if e["state"]]
        digest = receipt_digest(self.r)
        self.holding = [
            e for e in self.scopes
            if e["state"] and any(row.get("receipt_sha256") == digest for row in e["state"]["review_log"])
        ]
        self.corrupt = _strictest([i for i in self.view["infos"] if i["corrupt"]])
        self.subjects = [s.encode("utf-8", "surrogateescape") for s in (self.tree, self.patch_id) if _is_real(s)]
        self.related = [e["state"] for e in self.holding] + ([self.own] if self.own else [])
        run = self.run
        self.slice_ids = {s["slice_id"] for s in self.view["in_force"]} | ({run["slice_id"]} - {""})
        if run["slice_file"] is not None:
            self.slice_ids.add(run["slice_file"]["slice_id"])

    def load_critics(self) -> None:
        """What the user has waived for this very code, and every critic record."""
        aliases = set(self.view["aliases"])
        waiver_states = self.related + [st for st in self.states if aliases & set(st["aliases"])]
        waivers = [
            w for st in waiver_states for w in st["waivers"] if (_is_real(self.tree) and w.get("tree") == self.tree)
            or (self.is_about(w) and (not w.get("base_sha") or self.is_whole(w["base_sha"])))
        ]
        self.waived = {w.get("kind") for w in waivers}
        self.waived_records = {w.get("record_id") for w in waivers if w.get("kind") == "critic_record"}
        self.records, self.broken = _critic_records(self.gitdir)
        self.lineage_states = self.related + self.view["inherited_states"]
        branches = {norm_branch(name) for name in self.view["branches"]} | {norm_branch(self.run["branch"])}
        self.branches = (branches | (_branches_of(self.own) if self.own else set())) - {""}
        self.noted = {row["id"] for st in self.lineage_states for row in st.get("adverse_critics") or []}
        self.signed = [c for c in self.records if _is_yes(c) and self.is_about(c) and self.is_whole(c["base_sha"])]

    def in_base(self, c: dict) -> bool:
        """Whether the base has already what a critic has judged. A commit that was amended away is in no base."""
        where, tip = _carry_base(self.run)
        sha = c.get("head_sha")
        if not _is_full_sha(tip) or not _is_full_sha(sha):
            return False
        return _has_commit(self.run, where, tip, sha) or _tree_in_base(self.run, where, tip, sha)

    def is_settled(self, c: dict) -> bool:
        """Whether an objection is history: the base has that code, or a later state that the same critic has approved.

        The second one is what a squash merge leaves of a branch whose name is used again: what was objected to was
        mended before the merge, so no base has ever had it.
        """
        if self.in_base(c):
            return True
        name, sid = norm_branch(c.get("branch")), c.get("slice_id")
        return any(
            s["model"] == c["model"] and (s["ts_ns"], s["id"]) > (c["ts_ns"], c["id"]) and _is_yes(s)
            and (bool(name and norm_branch(s.get("branch")) == name) or bool(sid and s.get("slice_id") == sid))
            and self.in_base(s) for s in self.records
        )

    def is_ours(self, c: dict) -> bool:
        commits, trees = _carried(self.run)
        by_slice = bool(c.get("slice_id") and c["slice_id"] in self.slice_ids)
        if c.get("head_sha") in commits or c["tree"] in trees or by_slice:
            return True
        # To amend the commit does not take back what was said of it, and neither does a new name for the branch.
        return (norm_branch(c.get("branch")) in self.branches or c["id"] in self.noted) and not self.is_settled(c)


def _held_by_reviews(case: _Case) -> dict | None:
    """The last word of every reviewer who has seen this code counts, wherever it was recorded."""
    latest: dict = {}

    def said_at(row: dict) -> tuple[str, int]:
        return row["ts"], row["ts_ns"] if _is_int(row.get("ts_ns")) else 0

    for row in (row for st in case.states for row in st["review_log"] if case.is_about(row)):
        sid = row["session_id"]
        if sid not in latest or said_at(row) >= said_at(latest[sid]):
            latest[sid] = row
    against = sorted(sid for sid, row in latest.items() if _is_veto(row))
    if not against:
        return None
    text = "of this code by session %s; only that session or the user can lift it" % ", ".join(against[:5])
    return _hold("review_disagreement", text)


def _held_by_breakers(case: _Case) -> dict | None:
    """A breaker of this scope, of one that has recorded the receipt, or of one whose commits this change carries."""
    if case.corrupt is not None:
        return _answer(EX_HOLD, "circuit_breaker", format_breaker_directive(case.corrupt))
    # A state that cannot be evaluated may hold a veto as well. It counts when it names this code, or when nobody can
    # even see whether it does.
    for e in case.scopes:
        if e["corrupt"] is None:
            continue
        try:
            with open(e["path"], "rb") as f:
                raw = f.read()
        except OSError:
            raw = None
        if raw is None or any(subject in raw for subject in case.subjects):
            text = "rule=state_corrupt corrupt breaker state in %s; inspect with `circuit-breaker.py status`"
            return _hold("circuit_breaker", text % sanitize_message_token(os.path.basename(e["path"])))
    infos = case.view["infos"] + [_entry_info(e) for e in case.holding]
    is_open = _strictest([i for i in infos if i and i["level"] == "block"])
    if is_open is None:
        return None
    return _answer(EX_HOLD, "circuit_breaker", "HOLD: circuit breaker is OPEN\n" + format_breaker_directive(is_open))


def _held_by_findings(case: _Case) -> dict | None:
    """Findings that nobody has accounted for, then contracts that are gone, whoever has worked on them."""
    aliases = case.view["aliases"]
    keys, foreign = _findings_against(case.states, case.related, aliases, case.cwd, case.base, case.slice_ids, case.own)
    if keys:
        text = "%d: %s" % (len(keys), ", ".join(keys[:20]))
        if foreign:
            # Nobody finds these in the state of this branch, so say where they are and who can settle them.
            owners = ", ".join("%s session %s" % (key, "/".join(sids[:3]) or "unknown") for key, sids in foreign[:3])
            first = next((sid for _, sids in foreign for sid in sids), "SID")
            text += " (from %s: resolve with rereview -r %s or override --review %s)" % (owners, first, first)
        return _hold("open_findings", text)
    # What does not block has to be decided on all the same, and what is only suspected has to be looked into.
    for word, field, what in (
        ("minor_undisposed", "minor_undisposed", "open minor findings without a decision and its reason"),
        ("suspected_open", "open_suspected", "open findings that are only suspected"),
    ):
        count = case.r.get(field)
        if not (_is_int(count) and count == 0):
            text = "%s %s; go on with the reviewer: claude-run.sh rereview -r %s"
            many = str(count) if _is_int(count) else "the receipt does not say how many"
            return _hold(word, text % (many, what, sanitize_message_token(case.r.get("session_id"))))
    missing = case.view["missing_contracts"]
    if not missing:
        return None
    first = _missing_contract_message(case.view, missing[0])
    return _answer(EX_HOLD, "missing_contract", "HOLD: %s\n%s" % (_missing_contracts_text(missing), first))


def _deleted_objections(case: _Case) -> list[str]:
    """What the states say of critic records that are gone.

    To delete a record takes nothing back: the state of its branch says that there was one. No later approval lifts it,
    because nobody can read any more what has to be mended.
    """
    commits, trees = _carried(case.run)
    present = {c["id"] for c in case.records} | {name[: -len(".json")] for name, _ in case.broken}
    deleted: dict = {}
    for is_ours_anyway, st in [(True, st) for st in case.lineage_states] + [(False, st) for st in case.states]:
        for note in st.get("adverse_critics") or []:
            if note["id"] in present or note["id"] in case.waived_records or note["id"] in deleted:
                continue
            is_carried = note["head_sha"] in commits or note.get("tree") in trees
            if (is_ours_anyway or is_carried or case.is_about(note)) and not case.in_base(note):
                deleted[note["id"]] = "deleted record %s" % sanitize_message_token(note["id"], 120)
    return list(deleted.values())


def _held_by_critics(case: _Case) -> dict | None:
    """What a second model has against this code, or had against an older state of it.

    That one is lifted when the same model approves the present one; what it says of the present one, only the user can
    waive.
    """
    objections = []
    for c in case.records:
        if _is_yes(c) or c["id"] in case.waived_records:
            continue
        lifted = any(s["model"] == c["model"] and (s["ts_ns"], s["id"]) > (c["ts_ns"], c["id"]) for s in case.signed)
        if case.is_about(c) or (not lifted and case.is_ours(c)):
            objections.append("%s %s, %d blocking, record %s" % (c["model"], c["verdict"], c["open_blocking"], c["id"]))
    marks = case.subjects + ([case.tree[:12].encode("utf-8", "surrogateescape")] if _is_real(case.tree) else [])
    for name, raw in case.broken:
        if name[: -len(".json")] in case.waived_records:
            continue
        if raw is None or any(mark in raw or mark in os.fsencode(name) for mark in marks):
            objections.append("unreadable record %s" % sanitize_message_token(name, 120))
    objections += _deleted_objections(case)
    if not objections:
        return None
    text = "%d: %s; the same model has to approve a later commit, or the user waives it: override --critic RECORD"
    return _hold("critic_disagreement", text % (len(objections), "; ".join(objections[:5])))


def _signed_off(case: _Case) -> dict:
    """Whether the reviewers and critics that a change of this tier needs have approved this very code."""
    # 9: from some tier on, a second model has to approve this code as well.
    rank = _effective_tier(case.view, case.run)[0]
    is_due = rank >= DUAL_CRITIC_MIN_TIER
    if is_due and not case.signed and "critic_missing" not in case.waived:
        text = "a T%d change needs the approval of a second model for this very code: circuit-breaker.py "
        text += "record-critic --model M --verdict V --open-blocking N --report FILE"
        return _hold("critic_missing", text % rank)

    # 10: after rework, or for a high tier, the last word is that of a reviewer who has never seen the code before.
    is_fresh = any(
        case.is_about(row) and row.get("role") == "review" and row.get("independence") == "fresh"
        and row.get("sound") is True and not _is_veto(row) and case.is_whole(row.get("base_sha")) for st in case.states
        for row in st["review_log"]
    )
    lineages = [_lineage_for(st["lineage"], case.is_whole) for st in case.lineage_states]
    if any(not _is_yes(c) and not case.is_about(c) and case.is_ours(c) for c in case.records):
        lineages.append({"rounds": 0, "rework": "critic_objection"})  # also when that critic is content by now
    is_needed = rank >= 3 or any(lineage.get("rework") for lineage in lineages)
    if is_needed and not is_fresh and "fresh" not in case.waived:
        reworked = next((lineage["rework"] for lineage in lineages if lineage.get("rework")), None)
        subject = "a T%d change" % rank if rank > 0 else "this change"
        text = "%s (rework: %s) needs an approving fresh review of this very code: claude-run.sh review"
        return _hold("fresh_review_required", text % (subject, reworked or "none"))

    critic_status = "approved" if case.signed else "waived" if is_due else "not_required"
    signoff = {
        "tier_rank": rank, "fresh": is_fresh, "critic_status": critic_status, "critics": sorted(c["id"] for c in case.signed),
        "verdict": "approved",
    }
    return _answer(0, "approved", "", signoff)


def decide_approval(
    gitdir: str, cwd: str, branch: str = "", slice_id: str = "", slice_file: str = "", base: str = "", receipt: str = "",
    tree: str | None = None, patch_id: str | None = None,
) -> dict:
    """Whether the review in the file `receipt` lets HEAD of `cwd` be shipped to `base`: {code, word, text, signoff}.

    `code` is 0, 1 (rejected: this receipt approves nothing here) or 75 (something else stands against this code), `word`
    says why in one word, and `text` in plain words, which may be several lines. `signoff` is None unless it is approved.
    Without `tree` and `patch_id` it is about what binding() says that HEAD is. Raises UsageError on a wrong call.
    """
    cwd = cwd or os.getcwd()
    # Before anything that is asked of a commit or of the base: these make git answer about another one.
    disguise = _has_replace_or_grafts(gitdir)
    if disguise:
        return _reject("replace_or_grafts", _replace_text(disguise))
    shadow = _has_shadowed_origin_ref(gitdir, base)
    if shadow:
        return _reject("shadowed_base_ref", _shadow_text(shadow))

    if tree is None and patch_id is None:
        bound = binding(cwd, base, branch)
        tree, patch_id = bound["tree"], bound["patch_id"]
    run = _resolve_run(gitdir, branch, slice_id, slice_file or "", cwd, base=base)
    view = _view(gitdir, run, alias_fallback=True)
    for warning in view["warnings"]:
        _warn(warning)

    # 1 to 3: the receipt.
    try:
        r = _read_receipt(receipt)
    except (OSError, ValueError, RecursionError):
        return _reject("unreadable_receipt", "it cannot be read")
    refused = _rejection(r, tree, patch_id)
    if refused:
        return _reject(*refused)
    case = _Case(gitdir, cwd, base, tree, patch_id, run, view, r)
    if not case.is_whole(r.get("base_sha")):
        return _reject("partial_diff", "the reviewed range does not reach back to the merge base with the base branch")
    case.load_scopes()
    if not case.holding:
        if case.corrupt is not None:  # it may be what has recorded this receipt
            return _answer(EX_HOLD, "circuit_breaker", format_breaker_directive(case.corrupt))
        return _reject("unrecorded_receipt", "no breaker state of this repository knows it")
    # 4 to 7
    for held_by in (_held_by_reviews, _held_by_breakers, _held_by_findings):
        held = held_by(case)
        if held:
            return held
    # 8 to 10 can be waived, but only for this very code: the next commit needs another decision.
    case.load_critics()
    return _held_by_critics(case) or _signed_off(case)


def cmd_approval(args) -> int:
    gitdir = _need_gitdir(args)
    found = decide_approval(
        gitdir, args.cwd or os.getcwd(), args.branch, args.slice, args.slice_file, args.base, args.receipt,
        tree=args.tree, patch_id=args.patch_id,
    )
    head = {0: "APPROVED", EX_ERROR: "REJECT", EX_HOLD: "HOLD"}[found["code"]]
    separator = "\n" if "\n" in found["text"] else " "
    print(("%s: %s%s%s" % (head, found["word"], separator, found["text"])).rstrip())
    if found["signoff"] is not None:
        print("SIGNOFF " + json.dumps(found["signoff"], separators=(",", ":")))
    return found["code"]


def _critic_reuse(gitdir: str, report_sha256: str, tree: str, patch_id: str) -> str:
    """The id of a record that has this very report for other code, or "": a report is about what its author has read."""
    others = (c for c in _critic_records(gitdir)[0] if c["tree"] != tree and c["patch_id"] != patch_id)
    return next((c["id"] for c in others if c["report_sha256"] == report_sha256), "")


def _read_critic_report(path: str) -> bytes:
    """The report of a critic; raises UsageError when there is none, or nothing in it."""
    import stat
    try:
        # Without waiting for somebody at the other end, should it be a pipe.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                raise UsageError("--report is no regular file: %s" % path)
            raw = f.read(MAX_CRITIC_REPORT + 1)
    except OSError as exc:
        raise UsageError("--report cannot be read: %s" % exc)
    if len(raw) > MAX_CRITIC_REPORT:
        raise UsageError("--report is larger than %d bytes: %s" % (MAX_CRITIC_REPORT, path))
    if not raw.strip():
        raise UsageError("--report is empty: %s" % path)
    return raw


def _critic_contract(gitdir: str, args, cwd: str) -> tuple[str, str]:
    """(slice id, tier) that a critic record names. Also when the breaker state cannot be read: then the files tell."""
    run = _resolve_run(gitdir, args.branch, args.slice, "", cwd, base=args.base)
    view = _view(gitdir, run, alias_fallback=True)
    _, tier, slice_id = _effective_tier(view, run)
    if view["state"] is None:
        branches = {run["branch"]} if run["branch"] else set()
        infos = [s for s in load_slices(gitdir)[0] if _on_branch(s, branches) or s["slice_id"] == run["slice_id"]]
        best = max(infos, key=lambda s: tier_rank(s["tier"]), default=None)
        tier, slice_id = (best["tier"], best["slice_id"]) if best else ("", "")
    return run["slice_id"] or slice_id, tier or "unspecified"


def cmd_record_critic(args) -> int:
    """Store what a second model says of HEAD, with its report. Nobody has to believe which code it was about: that is
    what is checked out here, clean, and bound as a review is."""
    import hashlib
    gitdir, cwd = _need_gitdir(args), args.cwd or os.getcwd()
    given = args.model.strip()
    model = given.lower()
    fault = _critic_model_fault(model) if given.isascii() else "it must be plain ASCII"
    if fault:
        raise UsageError("--model %s: %s" % (sanitize_message_token(given), fault))
    if args.verdict not in CRITIC_VERDICTS:
        raise UsageError("--verdict must be one of %s" % ", ".join(CRITIC_VERDICTS))
    if not re.match(r"\A[0-9]{1,9}\Z", args.open_blocking):
        raise UsageError("--open-blocking takes the number of open blocking findings")
    open_blocking = int(args.open_blocking)
    if args.verdict == "approved" and open_blocking:
        raise UsageError("--verdict approved contradicts --open-blocking %d" % open_blocking)
    report = _read_critic_report(args.report)
    digest = hashlib.sha256(report).hexdigest()

    ctx = resolve_git_context(cwd)
    if ctx is None or ctx["git_common_dir"] != gitdir:
        raise UsageError("%s is no worktree of this repository" % cwd)
    if not _is_clean(ctx["worktree_root"]):
        raise UsageError("a critic judges a commit; commit or remove what is uncommitted in %s" % ctx["worktree_root"])
    bound = binding(cwd, args.base, args.branch)
    tree, patch_id = bound["tree"], bound["patch_id"]
    if not bound["base_sha"] or not _is_real(tree) or not _is_real(patch_id):
        raise UsageError("HEAD is no change of a known base (patch_id=%s); pass --base <branch>" % patch_id)
    if args.seen_tree is not None and (not _is_full_sha(args.seen_tree) or args.seen_tree != tree):
        raise UsageError("--seen-tree is %r, but HEAD^{tree} here is %s; nothing was recorded" % (args.seen_tree[:64], tree))

    def refuse_reuse() -> None:
        other = _critic_reuse(gitdir, digest, tree, patch_id)
        if other:
            raise UsageError("this very report was recorded for other code already (%s)" % other)

    refuse_reuse()
    if _head(ctx["worktree_root"]) != bound["head_sha"]:
        _warn("ERROR: HEAD moved meanwhile, nothing was recorded")
        return EX_ERROR
    slice_id, tier = _critic_contract(gitdir, args, cwd)
    slug = re.sub(r"[^a-z0-9._-]+", "-", model).strip("-.")[:32] or "model"
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        refuse_reuse()  # again, now that nobody else writes
        ts_ns = time.time_ns()
        record_id = "%s-%s-%d-%s" % (tree[:12], slug, ts_ns, os.urandom(4).hex())
        path = os.path.join(_critics_dir(gitdir), record_id)
        row = {
            "record_version": CRITIC_RECORD_VERSION, "id": record_id, "ts": _now(), "ts_ns": ts_ns, "model": model,
            "verdict": args.verdict, "open_blocking": open_blocking, "head_sha": bound["head_sha"], "tree": tree,
            "patch_id": patch_id, "base_sha": bound["base_sha"], "branch": norm_branch(args.branch) or ctx["branch"],
            "slice_id": slice_id, "tier": tier, "report_path": path + ".report",
            "report_sha256": digest, "report_bytes": len(report),
        }
        os.makedirs(_critics_dir(gitdir), exist_ok=True)
        _write_once(path + ".report", report)
        _write_once(path + ".json", (json.dumps(row, indent=2) + "\n").encode("utf-8"))
        if args.verdict != "approved" or open_blocking > 0:
            _note_adverse_critic(gitdir, row)
    print("CRITIC_RECORDED %s tree=%s" % (record_id, tree))
    return 0


def _note_adverse_critic(gitdir: str, row: dict) -> None:
    """Note in the state of its branch what a critic has against a commit, so that it follows the work to another branch.

    The record itself holds without that, so a state that cannot be read or written fails nothing. The caller holds the
    lock.
    """
    entry = _scope_entry(gitdir, "branch:" + row["branch"]) if row["branch"] else None
    if entry is None or entry["corrupt"] is not None:
        return
    st = entry["state"] or _new_scope_state(entry["scope_key"])
    loaded_seq = st["seq"]
    _add_head(st, row["head_sha"], cwd=gitdir, own_branches={row["branch"]})
    # `patch_id` is that of the whole change, and `commit_patch_id` that of the commit, by which a rebased one is found.
    # What the critic has said is here as well, in case somebody deletes the record.
    fields = ("id", "head_sha", "tree", "patch_id", "branch", "model", "verdict", "open_blocking", "ts_ns", "slice_id", "base_sha")
    note = {field: row[field] for field in fields}
    note["commit_patch_id"] = _described(st["heads"], row["head_sha"], gitdir)["patch_id"]
    st["adverse_critics"] = ((st.get("adverse_critics") or []) + [note])[-MAX_ADVERSE_CRITICS:]
    try:
        _save_state(entry["path"], st, loaded_seq)
    except StateUnavailable as exc:
        _warn("WARNING: the record is stored, but the state of its branch does not name it: %s" % exc)


def _scope_entry(gitdir: str, key: str) -> dict:
    """The state file that --scope names, which need not exist for a branch, slice or session."""
    key = _need_text(key, "--scope")
    if key == "repo":
        return _load_repo(gitdir)
    kind, _, value = key.partition(":")
    if kind == "file" and re.match(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\.json\Z", value):
        entry = _entry_at(_load_scopes(gitdir), os.path.join(_breakers_dir(gitdir), value))
        if entry is None:
            raise UsageError("no such breaker file: " + value)
        return entry
    if kind not in ("branch", "slice", "session") or not value.strip():
        raise UsageError("--scope must be repo, branch:<name>, slice:<id>, session:<id> or file:<name>.json")
    key = "branch:" + norm_branch(value) if kind == "branch" else key
    path = scope_path(gitdir, key)
    scopes = _load_scopes(gitdir)
    entry = _entry_at(scopes, path)
    if entry is None:
        hits = [e for e in scopes if e["state"] and key in e["state"]["aliases"]]
        entry = max(hits, key=lambda e: e["state"]["updated_at"] or "") if hits else None
    return entry or {"path": path, "state": None, "corrupt": None, "scope_key": key}
