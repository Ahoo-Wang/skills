from __future__ import annotations
# Whether a change may be delivered, by its receipts alone. Pure: no clock, no disk and no git, so every rule is a table in
# a test. The holds stand in the order in which somebody has to deal with them.

from dataclasses import dataclass, field

from ahoo_swarm.base import SwarmError
from ahoo_swarm.receipts import blocking, changed, closes, last_word, relates
from ahoo_swarm.risk import highest

REWORK_LIMIT = 4
TOTAL_RUNS = 3  # times the cap, for runs of every kind: also what costs nothing must not go on for ever
TRANSIENT = frozenset(("api_error", "rate_limited"))
WAIVABLE = frozenset((
    "main_broken", "open_blocking", "partial_review", "review_missing", "second_family_missing", "coverage_gap",
    "gates_missing", "rework_cap", "run_cap", "risk_floor",
))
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
    run_cap: int = 16
    host_family: str | None = "gemini"  # None when the host does not review
    codex_enabled: bool = False  # True when the user enabled optional Codex in settings
    codex_trusted: bool = False  # True when the user explicitly trusted this repo for Codex in settings
    delivered_ids: frozenset = frozenset()  # receipts of work that the target has already


@dataclass(frozen=True)
class Hold:
    code: str
    text: str
    items: tuple = ()  # finding uids, gate ids or gaps


@dataclass
class Verdict:
    risk: str
    reasons: list
    holds: list
    notes: list


class Lineage:
    """The receipts that are about this work, and what follows from them."""

    def __init__(self, situation: Situation):
        self.now, self.situation = situation.subject, situation
        about = [r for r in situation.receipts if r["subject"] is not None]
        self.all = [r for r in about if relates(r["subject"], self.now, r["id"] in situation.delivered_ids)]
        self.started, self.reviews, self.waivers = ([r for r in self.all if r["kind"] == kind] for kind in ("started", "review", "waiver"))
        self.started_by_id = {run["id"]: run for run in self.started}
        self.authors = {family for run in self.started for family in run["body"]["authors"]}

    def same_tree(self, receipt: dict) -> bool:
        return receipt["subject"]["head_tree"] == self.now["head_tree"]

    def waived(self, hold: str, after: int = 0) -> list:
        """The waivers of a hold for exactly this tree and this target."""
        return [
            w for w in self.waivers if w["body"]["hold"] == hold and self.same_tree(w)
            and w["subject"]["target_ref"] == self.now["target_ref"] and w["created_ns"] > after
        ]

    def is_gap_waived(self, gap: str, vote: dict) -> bool:
        """A waiver is about the gaps that the user was shown, and not about those of an approval that came after it. One from
        before waivers named them is about all that there were."""
        waivers = self.waived("coverage_gap", vote["created_ns"])
        return any(gap in (waiver["body"].get("gaps") or [gap]) for waiver in waivers)

    def raises(self, hold: str) -> int:
        """By how much a cap was lifted. That holds for all of the work, or the next commit would run into it again."""
        return sum(1 for w in self.waivers if w["body"]["hold"] == hold)

    def floor(self) -> str:
        """The least risk by the diff and by what was said before. Only this can be waived, and not what is asked for now."""
        if self.waived("risk_floor"):
            return "routine"
        declared = [run["body"]["declared_risk"] for run in self.started] + [w["body"].get("declared_risk") for w in self.waivers]
        return highest([self.situation.floor[0]] + declared)

    def risk(self) -> tuple:
        declared = self.situation.declared or "routine"
        if self.waived("risk_floor"):
            return declared, ["the floor was waived for this tree"]
        said = "high" in [declared] + [run["body"]["declared_risk"] for run in self.started] + [w["body"].get("declared_risk") for w in self.waivers]
        return highest([declared, self.floor()]), (["declared: --risk high"] if said else []) + list(self.situation.floor[1])

    # Findings

    def _closed(self, uid: str, finding: dict, raised: dict) -> bool:
        if any(uid in waiver["body"]["finding_uids"] for waiver in self.waived("open_blocking")):
            return True
        # Also a run whose work the target has by now: that one is about another change, and the finding may still be about this one.
        said, by = last_word(uid, raised, self.situation.receipts)
        return by is not None and closes(said, finding["file"], raised["subject"], by["subject"], self.now)

    def open_findings(self) -> list:
        """[(uid, finding, the review that raised it)] of what blocks and is still open."""
        return [(uid, finding, review) for review in self.reviews for uid, finding in blocking(review) if not self._closed(uid, finding, review)]

    # Approvals

    def _started_ns(self, review: dict) -> int:
        run = self.started_by_id.get(review["body"]["run_id"])
        return run["created_ns"] if run else review["created_ns"]

    def _rework_ns(self) -> int:
        """Latest blocking review start from another tree: reverting back to an earlier tree cannot reuse its pre-rework approval."""
        return max((self._started_ns(r) for r in self.reviews if not self.same_tree(r) and blocking(r)), default=0)

    def _approves(self, review: dict, partial: bool) -> bool:
        body = review["body"]
        whole = body["reviewed_from"] == self.now["merge_base"] == review["subject"]["merge_base"]
        return (
            # A delta run knows what was found, so it settles that, and approves nothing.
            body["outcome"] == "approved" and body["mode"] == "blind" and self.same_tree(review)
            and self._started_ns(review) > self._rework_ns()
            and whole != partial and not body["coverage"]["unread"]
        )

    def approvals(self) -> list:
        whole = [review for review in self.reviews if self._approves(review, partial=False)]
        return whole + (self.partial() if self.waived("partial_review") else [])

    def partial(self) -> list:
        """Approvals of this tree that did not look at all of the change as it is now."""
        return [review for review in self.reviews if self._approves(review, partial=True)]

    def _has_codex_consent(self, review: dict) -> bool:
        run = self.started_by_id.get(review["body"]["run_id"])
        if run:
            return has_consent(self.situation.receipts, "codex", run["body"]["destination"])
        said = [r["body"]["action"] for r in self.situation.receipts if r["kind"] == "consent" and r["body"]["backend"] == "codex"]
        return said[-1:] == ["granted"]

    def _codex_allowed(self, review: dict) -> bool:
        if review["body"]["read_evidence"] != "shell_heuristic":
            return True
        return self.situation.codex_trusted or self._has_codex_consent(review)

    def first_votes(self, risk: str) -> list:
        def fits(review: dict) -> bool:
            body = review["body"]
            if risk == "high":
                return body["source"] == "cli" and body["read_evidence"] == "tool_exact" and body["observed_model"] is not None
            if body["read_evidence"] == "shell_heuristic":
                return self._codex_allowed(review)
            return body["source"] == "cli" or body["family"] not in self.authors

        return [review for review in self.approvals() if fits(review)]

    def second_votes(self, family: str) -> list:
        """Blind approvals of another named family than the one of the first vote."""
        return [r for r in self.approvals() if r["body"]["family"] in NAMED - {family} and self._codex_allowed(r)]

    def is_settled(self, risk: str) -> bool:
        """Whether this very tree has every vote that its risk needs, and no finding is open."""
        voted = any(risk != "high" or self.second_votes(vote["body"]["family"]) for vote in self.first_votes(risk))
        return voted and not self.open_findings()


def gaps_of(body: dict) -> list:
    """What a review says nothing about, and what could hide a defect that blocks."""
    said = [gap["surface"] for gap in (body["report"] or {}).get("not_checked", []) if gap["material"]]
    return ["%s (%s)" % (gap["path"], gap["reason"]) for gap in body["coverage"]["not_checkable"]] + said


def _best(votes: list):
    """The vote that is relied on: the one with the fewest gaps, and of those the latest."""
    return min(reversed(votes), key=lambda review: len(gaps_of(review["body"]))) if votes else None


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
    gaps = sorted({gap for vote in (first, second) if vote for gap in gaps_of(vote["body"]) if not line.is_gap_waived(gap, vote)})
    if gaps:
        yield Hold("coverage_gap", "the approval says nothing about: %s" % "; ".join(gaps), tuple(gaps))


def _notes_on_votes(line: Lineage, risk: str):
    first = _best(line.first_votes(risk))
    second = _best(line.second_votes(first["body"]["family"])) if first and risk == "high" else None
    if second and {first["body"]["family"], second["body"]["family"]} <= line.authors:
        yield "independence: session_only (both families wrote parts of the change, in other sessions)"


def declared_argv(gate: dict, scope: str) -> list:
    """The command that the target declares for a gate on the tree of HEAD ("head"), or on the merge with the target ("merged")."""
    return (gate.get("merged_argv") if scope == "merged" else None) or gate["argv"]


def _gate_runs(line: Lineage, name: str, gate: dict) -> tuple:
    """(runs on the merge with the target as it is, runs on HEAD) of a gate as the target declares it now."""
    wanted = {"gate_id": name, "authority": "base_config", "config_oid": line.situation.config_oid}
    runs = [r for r in line.all if r["kind"] == "gate" and line.same_tree(r) and all(r["body"][key] == value for key, value in wanted.items())
            and r["body"]["argv"] == declared_argv(gate, r["body"]["scope"])]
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
        return [Hold("gates_missing", "no_base_gates: the target branch declares no gate, so nothing was tested; only the user can let "
                     "that go, with waive --hold gates_missing --gate '*'", ("*",))], []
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
    """What the host reviews costs nothing here, and what a passing failure of the backend ended has no result. Neither uses up
    the cap, or the work would run into it before it had its rounds. All runs together have a ceiling of their own."""
    failed = {r["body"]["run_id"] for r in line.situation.receipts if r["kind"] == "review" and r["body"]["outcome"] == "backend_failed"
              and TRANSIENT.intersection(r["body"]["reasons"])}
    billable = sum(1 for run in line.started if run["body"]["source"] == "cli" and run["id"] not in failed)
    cap, more = line.situation.run_cap, line.raises("run_cap")
    if billable >= cap + more:
        yield Hold("run_cap", "%d runs of the CLI were started for this work, which is the cap" % billable)
    elif len(line.started) >= TOTAL_RUNS * cap + more:
        yield Hold("run_cap", "%d runs of every kind were started for this work, which is the ceiling for all together" % len(line.started))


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


def prelaunch(situation: Situation, source: str, backend: str | None = None) -> str:
    """The risk of the change, or SwarmError when a run would be wasted. Costs nothing, and is asked once more on admission."""
    line = Lineage(situation)
    risk = line.risk()[0]
    for hold in _corrupt(situation):
        raise SwarmError(hold.code, hold.text)
    same_actor = (lambda run: run["body"]["backend"] == backend) if source == "cli" and backend else (lambda run: run["body"]["source"] == source)
    active = {run["id"] for run in line.started if line.same_tree(run) and same_actor(run)} & set(_waits_for(line))
    if active:
        raise SwarmError("active_review_in_flight", "%s reviews this very tree already" % ", ".join(sorted(active)))
    for hold in (*rework_hold(line, risk), *_run_cap(line)):
        raise SwarmError(hold.code, hold.text)
    settled = line.second_votes("claude") or line.waived("second_family_missing")
    has_second = situation.host_family not in (None, "claude") or situation.codex_enabled or backend == "codex"
    if risk == "high" and source == "cli" and not settled and not has_second:
        raise SwarmError("independent_reviewer_unavailable", "this change of high risk needs a second family of models, and the host "
                         "is off or of the same family; nothing was spent")
    return risk


def has_consent(receipts: list, backend: str, destination: str) -> bool:
    """The last word of the user on sending this repository there."""
    said = [r["body"]["action"] for r in receipts if r["kind"] == "consent"
            and (r["body"]["backend"], r["body"]["destination"]) == (backend, destination)]
    return said[-1:] == ["granted"]
