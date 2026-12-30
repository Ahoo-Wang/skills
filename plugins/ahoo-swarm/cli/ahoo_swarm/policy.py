from __future__ import annotations
# Whether a change may be delivered, by its receipts alone. Pure: no clock, no disk and no git, so every rule is a table in
# a test. The holds stand in the order in which somebody has to deal with them.

from dataclasses import dataclass, field

from ahoo_swarm.base import SwarmError
from ahoo_swarm.risk import highest

REWORK_LIMIT = 4
WAIVABLE = frozenset((
    "main_broken", "open_blocking", "partial_review", "review_missing", "second_family_missing", "coverage_gap",
    "gates_missing", "rework_cap", "run_cap", "risk_floor",
))
FAILED = frozenset(("invalid", "backend_failed", "timeout", "interrupted"))
NAMED = frozenset(("claude", "gemini", "openai"))


@dataclass
class Situation:
    """All that is known about a change."""

    subject: dict
    receipts: list
    states: dict = field(default_factory=dict)
    corrupt: list = field(default_factory=list)
    floor: tuple = ("routine", [])
    declared: str | None = None  # --risk
    gates: dict = field(default_factory=dict)
    config_oid: str | None = None
    run_cap: int = 8
    host_family: str | None = "gemini"  # None when the host does not review
    delivered_ids: frozenset = frozenset()  # receipts of work that the target has already


@dataclass(frozen=True)
class Hold:
    code: str
    text: str
    items: tuple = ()  # finding uids or gate ids


@dataclass
class Verdict:
    risk: str
    reasons: list
    holds: list
    notes: list


def _of(rows: list, key: str) -> set:
    return {row[key] for row in rows} - {None}


def relates(then: dict, now: dict, delivered: bool = False) -> bool:
    """Whether a receipt is about an earlier or another state of the same work. What was `delivered` is so only when this change
    holds the very same code once more: a branch that lives on takes neither the findings nor the runs of its last change along."""
    def share(rows: str, key: str) -> bool:
        return bool(_of(then[rows], key) & _of(now[rows], key))

    if then["head_tree"] == now["head_tree"] or then["head_sha"] in _of(now["commits"], "sha"):
        return True
    if then["patch_id"] == now["patch_id"] != "unbound" or share("commits", "patch_id"):
        return True
    if delivered:
        return False
    # An amend with a rebase leaves none of these, and a branch may get a new name. The author and date of a commit stay.
    same_line = (then["branch"] is not None and then["branch"] == now["branch"]) or share("commits", "key")
    return same_line and then["target_ref"] == now["target_ref"] and share("changed", "path")


def changed(a: dict, b: dict) -> bool:
    """Whether the work itself differs, and not only what it stands on."""
    by = "diff_digest" if "unbound" in (a["patch_id"], b["patch_id"]) else "patch_id"
    return a["head_tree"] != b["head_tree"] and a[by] != b[by]


def _differ(a: dict, b: dict) -> set:
    """The paths of which two states of a change make something else."""
    one, other = ({c["path"]: c["new_oid"] or "deleted" for c in subject["changed"]} for subject in (a, b))
    return {path for path in {*one, *other} if one.get(path) != other.get(path)}


class Lineage:
    """The receipts that are about this work, and what follows from them."""

    def __init__(self, situation: Situation):
        self.now, self.situation = situation.subject, situation
        about = [r for r in situation.receipts if r["subject"] is not None]
        self.all = [r for r in about if relates(r["subject"], self.now, r["id"] in situation.delivered_ids)]
        self.started, self.reviews, self.waivers = ([r for r in self.all if r["kind"] == kind] for kind in ("started", "review", "waiver"))
        self.authors = {family for run in self.started for family in run["body"]["authors"]}

    def same_tree(self, receipt: dict) -> bool:
        return receipt["subject"]["head_tree"] == self.now["head_tree"]

    def waived(self, hold: str, after: int = 0) -> list:
        """The waivers of a hold for exactly this tree and this target."""
        return [
            w for w in self.waivers if w["body"]["hold"] == hold and self.same_tree(w)
            and w["subject"]["target_ref"] == self.now["target_ref"] and w["created_ns"] > after
        ]

    def raises(self, hold: str) -> int:
        """By how much a cap was lifted. That holds for all of the work, or the next commit would run into it again."""
        return sum(1 for w in self.waivers if w["body"]["hold"] == hold)

    def floor(self) -> str:
        """The least risk by the diff and by what was said before. Only this can be waived, and not what is asked for now."""
        if self.waived("risk_floor"):
            return "routine"
        return highest([self.situation.floor[0]] + [run["body"]["declared_risk"] for run in self.started])

    def risk(self) -> tuple:
        declared = self.situation.declared or "routine"
        if self.waived("risk_floor"):
            return declared, ["the floor was waived for this tree"]
        said = "high" in [declared] + [run["body"]["declared_risk"] for run in self.started]
        return highest([declared, self.floor()]), (["declared: --risk high"] if said else []) + list(self.situation.floor[1])

    # Findings

    def _last_word(self, uid: str, raised: dict) -> tuple:
        """(status, the delta run that gave it) of a finding, or (None, None). The host has no say over the CLI."""
        for review in reversed(self.reviews):
            body = review["body"]
            if review["created_ns"] <= raised["created_ns"]:
                break
            counts = body["mode"] == "delta" and body["outcome"] not in FAILED and body["report"]
            if not counts or (raised["body"]["source"], body["source"]) == ("cli", "host"):
                continue
            for entry in body["report"]["prior_dispositions"]:
                if entry["uid"] == uid:
                    return entry["status"], review
        return None, None

    def _closed(self, uid: str, finding: dict, raised: dict) -> bool:
        if any(uid in waiver["body"]["finding_uids"] for waiver in self.waived("open_blocking")):
            return True
        (said, review), then = self._last_word(uid, raised), raised["subject"]
        if said in (None, "open") or not changed(then, review["subject"]) or not changed(then, self.now):
            return False
        # Whatever else is different by now: code that went back to what it was brings back what was found in it.
        mended = _differ(then, review["subject"])
        kept = mended & _differ(then, self.now)
        if finding["file"] in mended:
            return finding["file"] in kept
        # It was settled elsewhere, or by a mode alone. A change of mind about the same code is for the user.
        return said == "fixed" and (bool(kept) or not mended)

    def open_findings(self) -> list:
        """[(uid, finding, the review that raised it)] of what blocks and is still open."""
        found = []
        for review in self.reviews:
            report = review["body"]["report"]
            named = {finding["id"]: finding for finding in report["findings"]} if report else {}
            for entry in review["body"]["finding_index"]:
                finding = named.get(entry["id"], {"file": "", "title": entry["id"], "line": 0, "severity": "high"})
                if entry["blocking"] and not self._closed(entry["uid"], finding, review):
                    found.append((entry["uid"], finding, review))
        return found

    # Approvals

    def _approves(self, review: dict, partial: bool) -> bool:
        body = review["body"]
        whole = body["reviewed_from"] == self.now["merge_base"] == review["subject"]["merge_base"]
        return (
            # A delta run knows what was found, so it settles that, and approves nothing.
            body["outcome"] == "approved" and body["mode"] == "blind" and self.same_tree(review)
            and whole != partial and not body["coverage"]["unread"]
        )

    def approvals(self) -> list:
        whole = [review for review in self.reviews if self._approves(review, partial=False)]
        return whole + (self.partial() if self.waived("partial_review") else [])

    def partial(self) -> list:
        """Approvals of this tree that did not look at all of the change as it is now."""
        return [review for review in self.reviews if self._approves(review, partial=True)]

    def first_votes(self, risk: str) -> list:
        def fits(body: dict) -> bool:
            if risk == "high":
                return body["source"] == "cli" and body["read_evidence"] == "tool_exact" and body["observed_model"] is not None
            return body["source"] == "cli" or body["family"] not in self.authors

        return [review for review in self.approvals() if fits(review["body"])]

    def second_votes(self, family: str) -> list:
        """Blind approvals of another named family than the one of the first vote."""
        return [r for r in self.approvals() if r["body"]["family"] in NAMED - {family}]

    def is_settled(self, risk: str) -> bool:
        """Whether this very tree has every vote that its risk needs, and no finding is open."""
        voted = any(risk != "high" or self.second_votes(vote["body"]["family"]) for vote in self.first_votes(risk))
        return voted and not self.open_findings()


def _gaps(review: dict) -> list:
    body = review["body"]
    said = [gap["surface"] for gap in (body["report"] or {}).get("not_checked", []) if gap["material"]]
    return ["%s (%s)" % (gap["path"], gap["reason"]) for gap in body["coverage"]["not_checkable"]] + said


def _best(votes: list):
    """The vote that is relied on: the one with the fewest gaps, and of those the latest."""
    return min(reversed(votes), key=lambda review: len(_gaps(review))) if votes else None


def _review_holds(line: Lineage, risk: str):
    """What is missing of the votes, but for what the user has waived."""
    first = _best(line.first_votes(risk))
    if line.partial() and not line.waived("partial_review") and not first:
        yield Hold("partial_review", "this tree was approved, but for a change that began elsewhere; review the whole change")
    if not first and not line.waived("review_missing"):
        wanted = "a fresh blind review by the CLI" + ("" if risk == "high" else ", or by a host of another family than the authors")
        yield Hold("review_missing", "nothing approves this very tree yet; it needs %s" % wanted)
    second = None
    if risk == "high":
        second = _best(line.second_votes(first["body"]["family"] if first else "claude"))
        if not second and not line.waived("second_family_missing"):
            yield Hold("second_family_missing", "a change of high risk needs a blind approval of a second family of models")
    # A waiver is about the gaps that the user was shown, and not about those of an approval that came after it.
    gaps = sorted({gap for vote in (first, second) if vote and not line.waived("coverage_gap", vote["created_ns"]) for gap in _gaps(vote)})
    if gaps:
        yield Hold("coverage_gap", "the approval says nothing about: %s" % "; ".join(gaps))


def _notes_on_votes(line: Lineage, risk: str):
    first = _best(line.first_votes(risk))
    second = _best(line.second_votes(first["body"]["family"])) if first and risk == "high" else None
    if second and {first["body"]["family"], second["body"]["family"]} <= line.authors:
        yield "independence: session_only (both families wrote parts of the change, in other sessions)"


def _gate_runs(line: Lineage, name: str, gate: dict) -> tuple:
    """(runs on the merge with the target as it is, runs on HEAD) of a gate as the target declares it now."""
    wanted = {"gate_id": name, "authority": "base_config", "argv": gate["argv"], "config_oid": line.situation.config_oid}
    runs = [r for r in line.all if r["kind"] == "gate" and line.same_tree(r) and all(r["body"][key] == value for key, value in wanted.items())]
    # From another merge base the same two trees merge into something else.
    onto = [r for r in runs if all(r["subject"][key] == line.now[key] for key in ("target_tip", "merge_base"))]
    return [r for r in onto if r["body"]["scope"] == "merged"], [r for r in runs if r["body"]["scope"] == "head"]


def _gate_state(line: Lineage, name: str, gate: dict, risk: str) -> tuple:
    """(what is missing or "", a note or "") for a gate that is needed."""
    merged, at_head = _gate_runs(line, name, gate)
    own = merged or at_head
    if not own:
        return "it did not run on this tree", ""
    if own[-1]["body"]["outcome"] != "passed":
        return "its last run on the %s tree ended with %s" % (own[-1]["body"]["scope"], own[-1]["body"]["outcome"]), ""
    if not merged and risk == "high" and line.now["target_tip"] != line.now["merge_base"]:
        return "the target has moved; run it with --merged", ""
    failures = sum(1 for run in own if run["body"]["outcome"] != "passed")
    return "", "gate %s passed after %d runs that did not" % (name, failures) if failures else ""


def _gates(line: Lineage, risk: str) -> tuple:
    """([Hold], notes) of the gates that the target branch declares."""
    needed = {name: gate for name, gate in line.situation.gates.items() if gate["required_for"] == "all" or risk == "high"}
    # The user let a gate go as the target declared it then, and for a merge with the target as it was then.
    then = (line.situation.config_oid, line.now["target_tip"])
    waivers = [w for w in line.waived("gates_missing") if (w["body"].get("config_oid"), w["subject"]["target_tip"]) == then]
    waived = {name for w in waivers for name in w["body"]["gate_ids"]}
    if risk == "high" and not line.situation.gates and "*" not in waived:
        return [Hold("gates_missing", "no_base_gates: the target branch declares no gate, so nothing was tested", ("*",))], []
    states = {name: _gate_state(line, name, gate, risk) for name, gate in needed.items() if name not in waived}
    missing = {name: state[0] for name, state in states.items() if state[0]}
    holds = [Hold("gates_missing", "; ".join("%s: %s" % pair for pair in missing.items()), tuple(missing))] if missing else []
    return holds, [note for _, note in states.values() if note]


def _main_broken(situation: Situation, line: Lineage):
    entries = [r for r in situation.receipts if r["kind"] == "main_broken" and r["body"]["target_ref"] == line.now["target_ref"]]
    if entries and entries[-1]["body"]["action"] == "armed" and not line.waived("main_broken", entries[-1]["created_ns"]):
        yield Hold("main_broken", "%s is marked as broken: %s" % (line.now["target_ref"], entries[-1]["body"]["reason"]))


def rework_hold(line: Lineage, risk: str):
    trees = {r["subject"]["head_tree"] for r in line.reviews if any(f["blocking"] for f in r["body"]["finding_index"])}
    if len(trees) >= REWORK_LIMIT + line.raises("rework_cap") and not line.is_settled(risk):
        yield Hold("rework_cap", "%d states of this work ended with blocking findings; think about the approach, not the next fix" % len(trees))


def _run_cap(line: Lineage):
    if len(line.started) >= line.situation.run_cap + line.raises("run_cap"):
        yield Hold("run_cap", "%d runs were started for this work, which is the cap" % len(line.started))


def _corrupt(situation: Situation):
    if situation.corrupt:
        yield Hold("corrupt_receipt", "nobody knows what these receipts held: %s" % "; ".join(situation.corrupt))


def _waits_for(line: Lineage) -> list:
    return [run["id"] for run in line.started if line.situation.states.get(run["id"]) == "running"]


def evaluate(situation: Situation) -> Verdict:
    """Everything that still holds the change, all at once."""
    line = Lineage(situation)
    risk, reasons = line.risk()
    holds, waits, findings = list(_corrupt(situation)), _waits_for(line), line.open_findings()
    if waits:
        holds.append(Hold("active_review_in_flight", "these runs have not ended yet: %s" % ", ".join(waits), tuple(waits)))
    holds.extend(_main_broken(situation, line))
    if findings:
        texts = ["%s %s %s:%d %s" % (uid, f["severity"], f["file"] or "-", f["line"], f["title"]) for uid, f, _ in findings]
        holds.append(Hold("open_blocking", "; ".join(texts), tuple(uid for uid, _, _ in findings)))
    gate_holds, gate_notes = _gates(line, risk)
    holds += [*_review_holds(line, risk), *gate_holds, *rework_hold(line, risk)]
    notes = list(_notes_on_votes(line, risk)) + gate_notes
    notes += ["run %s ended without a result and still counts" % r["id"] for r in line.started
              if situation.states.get(r["id"]) == "abandoned"]
    notes += ["waived by the user: %s (%s)" % (w["body"]["hold"], w["body"]["reason"]) for w in line.waivers if line.same_tree(w)]
    return Verdict(risk, reasons, holds, notes)


def waivable(situation: Situation) -> dict:
    """{code: items} of everything that the user could let go now, also of what holds no delivery but the next run."""
    line = Lineage(situation)
    found = {hold.code: hold.items for hold in (*evaluate(situation).holds, *_run_cap(line)) if hold.code in WAIVABLE}
    return dict(found, risk_floor=()) if line.floor() == "high" else found


def to_recheck(situation: Situation, source: str) -> list:
    """What a delta run of a source has to settle. Raises when it could settle nothing."""
    found = [(uid, f, r) for uid, f, r in Lineage(situation).open_findings() if source == "cli" or r["body"]["source"] == "host"]
    if not any(changed(review["subject"], situation.subject) for _, _, review in found):
        raise SwarmError("nothing_to_recheck", "no finding is open that a %s run could close: %s"
                         % (source, "the code is the same as when it was found" if found else "there is none"))
    keys = ("severity", "file", "line", "title", "counterexample", "fix_guidance")
    return [dict({key: f.get(key, "") for key in keys}, uid=uid, found_at=review["subject"]["head_sha"]) for uid, f, review in found]


def prelaunch(situation: Situation, source: str) -> str:
    """The risk of the change, or SwarmError when a run would be wasted. Costs nothing, and is asked once more on admission."""
    line = Lineage(situation)
    risk = line.risk()[0]
    for hold in _corrupt(situation):
        raise SwarmError(hold.code, hold.text)
    active = {run["id"] for run in line.started if line.same_tree(run) and run["body"]["source"] == source} & set(_waits_for(line))
    if active:
        raise SwarmError("active_review_in_flight", "%s reviews this very tree already" % ", ".join(sorted(active)))
    for hold in (*rework_hold(line, risk), *_run_cap(line)):
        raise SwarmError(hold.code, hold.text)
    settled = line.second_votes("claude") or line.waived("second_family_missing")
    if risk == "high" and source == "cli" and not settled and situation.host_family in (None, "claude"):
        raise SwarmError("independent_reviewer_unavailable", "this change of high risk needs a second family of models, and the host "
                         "is off or of the same family; nothing was spent")
    return risk


def has_consent(receipts: list, backend: str, destination: str) -> bool:
    """The last word of the user on sending this repository there."""
    said = [r["body"]["action"] for r in receipts if r["kind"] == "consent"
            and (r["body"]["backend"], r["body"]["destination"]) == (backend, destination)]
    return said[-1:] == ["granted"]
