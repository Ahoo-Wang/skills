from __future__ import annotations
# Whether a change may be delivered, by its receipts alone. Pure: no clock, no disk and no git, so every rule is a table in
# a test. The holds stand in the order in which somebody has to deal with them.

import re
from dataclasses import dataclass, field

from ahoo_swarm import risk as risk_mod
from ahoo_swarm.base import SwarmError
from ahoo_swarm.receipts import FAILED, SERIOUS, blocking, changed, closes, is_unsound, last_word, relates
from ahoo_swarm.risk import highest

REWORK_LIMIT = 4
SMALL_REWORK = 10  # lines since each of the blind reviews, up to which two delta runs do without a blind one of the final tree
TOTAL_RUNS = 3  # times the cap, for runs of every kind: also what costs nothing must not go on for ever
OVERSIZED_LINES, OVERSIZED_FILES = 1500, 25
ARCH_SURFACES = frozenset(("surface", "security", "cross_module", "plugin", "infra"))
TRANSIENT = frozenset(("api_error", "rate_limited"))
WAIVABLE = frozenset((
    "main_broken", "open_blocking", "partial_review", "review_missing", "second_family_missing", "coverage_gap",
    "gates_missing", "rework_cap", "run_cap", "risk_floor", "architect_missing",
))
NAMED = frozenset(("claude", "gemini", "openai"))
DELTA_EVIDENCE = {"claude": "tool_exact", "openai": "shell_heuristic"}  # the families whose delta run can be a vote, and how it shows its reads
BACKEND_FAMILY = {"claude": "claude", "codex": "openai"}
DELTA_PROMPT = "prompt/delta.md"  # in input_sha256 of a delta run that was asked to read the whole change, as none was before v1.1
BOUND_GAP = re.compile(r"r-[0-9a-f]{16}: ")  # how a gap begins in a waiver that says of which approval it is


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
    codex_enabled: bool = False  # False when the settings say that Codex does not review, or it is not here
    worktree_id: str = ""  # of the worktree with this change, as an `implement` run there names it
    delivered_ids: frozenset = frozenset()  # receipts of work that the target has already
    landed_ns: dict = field(default_factory=dict)  # path: when the last receipt was written about landed work with it, for runs without a link
    impl_links: list = field(default_factory=list)  # external impl-links/*.json records: for which branch an `implement` run wrote
    high_risk_paths: tuple = ()  # globs of the target's .ahoo-swarm.json and of repos.json
    require_architect_for: dict | None = None  # optional target-branch policy from .ahoo-swarm.json
    design_links: list = field(default_factory=list)  # external design-links/*.json records
    design_cutoff: int = 0  # when the last receipt was written about work of this branch that the target has by now
    change_stats: list = field(default_factory=list)  # list[risk.Change] with exact line counts when available
    new_modules: frozenset = frozenset()  # newly added production units when require_architect_for.new_module is set
    non_default_target: str | None = None  # origin default ref name when target_ref differs from it
    local_gates: frozenset = frozenset()  # those of the gates that repos.json of this computer declares, and not the target
    shadowed_gates: tuple = ()  # gates of repos.json that do not count, because the target declares them too
    gates_policy: str | None = None  # "ci_only" when the user leaves the gates to CI
    repo_id: str = ""  # the key of this repository in repos.json
    delta_spans: dict = field(default_factory=dict)  # family: (id of the blind review that its delta run builds on, lines since), if anybody can tell
    target_moves: dict = field(default_factory=dict)  # earlier tip of the target: the paths changed there since, None when nobody can tell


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
        self.full_deltas = {run["id"] for run in self.started if DELTA_PROMPT in run["body"].get("input_sha256", ())}
        self.authors = {family for run in self.started for family in run["body"]["authors"]} | ({"claude"} if self._is_implemented() else set())
        self.is_codex_revoked = is_revoked(situation.receipts, "codex")

    def _branches_of_runs(self) -> dict:
        """{id of an `implement` run: the branches that it wrote for}, by its own link and by that of its design, for each that names one."""
        found: dict = {}
        links = [(link.get("run_id"), link.get("branch")) for link in self.situation.impl_links]
        links += [(run.get("implement_run_id"), run.get("branch")) for link in self.situation.design_links for run in link.get("implement_links") or ()]
        for run_id, branch in links:
            if branch:
                found.setdefault(run_id, set()).add(branch)
        return found

    def runs_here(self) -> list:
        """[(an `implement` run, the files of this change that it wrote, whether its branch is known)]. Its receipt has no subject, so these files
        and its links tie it to a change: it is of the branch that it ran on, in whatever worktree that is by now, until that branch itself was
        delivered. Of one from before there were links only its worktree is known, and any delivery of this work ends it."""
        now, branches, found = self.situation, self._branches_of_runs(), []
        own, ended = {change["path"] for change in self.now["changed"]}, [r for r in now.receipts if r["id"] in now.delivered_ids]
        own_end = max([now.design_cutoff, *(r["created_ns"] for r in ended if r["subject"]["branch"] == self.now["branch"])])
        any_end = max([own_end, *(r["created_ns"] for r in ended)])
        for run in (r for r in now.receipts if r["kind"] == "implement"):
            wrote, is_linked = own.intersection(run["body"].get("changed_paths", ())), run["id"] in branches
            is_here = self.now["branch"] in branches[run["id"]] if is_linked else run["body"].get("worktree_id") == now.worktree_id
            if wrote and is_here and run["created_ns"] > (own_end if is_linked else any_end):
                found.append((run, wrote, is_linked))
        return found

    def _is_implemented(self) -> bool:
        """Whether Claude wrote at this change by `implement`, whatever --author says. Later work of others with the same file that the target has
        changes nothing about a run whose branch is known. For one of which only the worktree is known it does: a checkout goes on to the next
        branch, and what the run wrote there may have gone out with the last one."""
        landed = self.situation.landed_ns
        return (any(r["kind"] == "implement" for r in self.all)
                or any(is_linked or r["created_ns"] > landed.get(path, 0) for r, wrote, is_linked in self.runs_here() for path in wrote))

    def same_tree(self, receipt: dict) -> bool:
        return receipt["subject"]["head_tree"] == self.now["head_tree"]

    def waived(self, hold: str, after: int = 0) -> list:
        """The waivers of a hold for exactly this tree and this target."""
        return [
            w for w in self.waivers if w["body"]["hold"] == hold and self.same_tree(w)
            and w["subject"]["target_ref"] == self.now["target_ref"] and w["created_ns"] > after
        ]

    def open_gaps(self, vote: dict) -> list:
        """What a vote leaves open. A waiver is about the gaps that the user was shown, and not about those of an approval that came after it."""
        waivers = self.waived("coverage_gap", vote["created_ns"])
        return [gap for gap in gaps_of(vote["body"]) if not any(_lets_go(waiver["body"].get("gaps"), vote["id"], gap) for waiver in waivers)]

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

    def _let_go(self) -> set:
        """The findings that the user has waived for this very tree."""
        return {uid for waiver in self.waived("open_blocking") for uid in waiver["body"]["finding_uids"]}

    def _closed(self, uid: str, finding: dict, raised: dict) -> bool:
        if uid in self._let_go():
            return True
        # Also a run whose work the target has by now: that one is about another change, and the finding may still be about this one.
        said, by = last_word(uid, raised, self.situation.receipts, self.authors, self.now)
        return by is not None and closes(said, finding["file"], raised["subject"], by["subject"], self.now)

    def open_findings(self) -> list:
        """[(uid, finding, the review that raised it)] of what blocks and is still open."""
        return [(uid, finding, review) for review in self.reviews for uid, finding in blocking(review) if not self._closed(uid, finding, review)]

    def closed_findings(self) -> list:
        """The same of what blocked until a run closed it. What the user has let go is not among them: nobody has to settle that."""
        let_go = self._let_go()
        return [(uid, finding, review) for review in self.reviews for uid, finding in blocking(review)
                if uid not in let_go and self._closed(uid, finding, review)]

    def blocking_trees(self) -> dict:
        """{tree: the findings that block there} for each state of this work that a review has held, in the order of the reviews."""
        found: dict = {}
        for review in (review for review in self.reviews if blocking(review)):
            found.setdefault(review["subject"]["head_tree"], []).extend(finding for _, finding in blocking(review))
        return found

    def _started_ns(self, review: dict) -> int:
        run = self.started_by_id.get(review["body"]["run_id"])
        return run["created_ns"] if run else review["created_ns"]

    def _rework_ns(self) -> int:
        """Latest blocking review start from another tree: reverting back to an earlier tree cannot reuse its pre-rework approval."""
        return max((self._started_ns(r) for r in self.reviews if not self.same_tree(r) and blocking(r)), default=0)

    def _is_whole(self, review: dict) -> bool:
        """Whether a review looked at all of the change, from where that begins now."""
        return review["body"]["reviewed_from"] == self.now["merge_base"] == review["subject"]["merge_base"]

    def _approves(self, review: dict, partial: bool) -> bool:
        body = review["body"]
        return (
            # A delta run knows what was found, so it settles that, and approves nothing.
            body["outcome"] == "approved" and body["mode"] == "blind" and self.same_tree(review)
            and self._started_ns(review) > self._rework_ns()
            and self._is_whole(review) != partial and not body["coverage"]["unread"]
        )

    def approvals(self) -> list:
        whole = [review for review in self.reviews if self._approves(review, partial=False)]
        return whole + (self.partial() if self.waived("partial_review") else [])

    def partial(self) -> list:
        """Approvals of this tree that did not look at all of the change as it is now."""
        return [review for review in self.reviews if self._approves(review, partial=True)]

    def _is_wanted(self, review: dict) -> bool:
        """Whether a review may be a vote as far as the user is concerned: once they had taken Codex back, its reviews approve nothing."""
        return not (self.is_codex_revoked and review["body"]["read_evidence"] == "shell_heuristic")

    def _apart(self, votes: list, besides: str | None = None) -> list:
        """The votes of families that did not write the change. All of them count when no such family, but for the one `besides`, can be asked here."""
        now, apart = self.situation, [vote for vote in votes if vote["body"]["family"] not in self.authors]
        reachable = {"claude", now.host_family, "openai" if now.codex_enabled and not self.is_codex_revoked else None}
        return apart if apart or reachable - self.authors - {None, besides} else votes

    def first_votes(self, risk: str) -> list:
        """The blind approvals that do for a first vote. A model of another family than its backend stands for has none. On high risk the CLI
        has to show what was read, and else the family must not have written the change."""
        votes = [r for r in self.approvals() if r["body"]["family"] != "other" and self._is_wanted(r)]
        if risk != "high":
            return self._apart(votes)
        return [r for r in votes if (r["body"]["source"], r["body"]["read_evidence"]) == ("cli", "tool_exact") and r["body"]["observed_model"] is not None]

    def _whole_first_votes(self) -> list:
        """Those of Claude Code on high risk that saw all of the change, beside which a delta run of Codex can stand."""
        return [vote for vote in self.first_votes("high") if vote["body"]["family"] == "claude" and self._approves(vote, partial=False)]

    def second_votes(self, family: str) -> list:
        """Blind approvals of another named family than the one of the first vote."""
        return self._apart([r for r in self.approvals() if r["body"]["family"] in NAMED - {family} and self._is_wanted(r)], family)

    def _whole_second_votes(self, family: str) -> list:
        """Those of them that saw all of the change. Beside a delta run a part does not do, also when the user has let it go."""
        return [vote for vote in self.second_votes(family) if self._approves(vote, partial=False)]

    def blind_anchor(self, family: str | None) -> dict | None:
        """The latest blind review by the CLI with a family, of whatever state of this work, when a delta run of that family may build on
        it. There is none when that one began from another merge base, wants a redesign or left out what matters: an older one that would fit
        does not know what it has seen."""
        last = max((r for r in self.reviews if _has_read(r, "blind", family)), key=self._started_ns, default=None)
        if not last or not self._is_whole(last) or last["body"]["outcome"] == "redesign_required":
            return None
        return None if is_unsound(last["body"], *(finding["file"] for _, finding in blocking(last))) else last

    def _is_near(self, family: str | None) -> bool:
        """Whether so little has changed since the blind review of a family that its delta run can be a vote."""
        anchor, (counted_from, lines) = self.blind_anchor(family), self.situation.delta_spans.get(family, (None, 0))
        return anchor is not None and anchor["id"] == counted_from and lines <= risk_mod.MAX_LINES and self._is_wanted(anchor)

    def _settles(self, review: dict, family: str) -> bool:
        """Whether a delta run of a family approves this very tree, and all of the change, without a gap. No waiver stands in for that, and
        neither does a run that was only asked about the old findings."""
        body = review["body"]
        is_clean = _has_read(review, "delta", family) and body["outcome"] == "approved" and body["observed_model"] is not None and not gaps_of(body)
        is_full = body["run_id"] in self.full_deltas and self._is_whole(review) and self.same_tree(review)
        return is_clean and is_full and self._started_ns(review) > self._rework_ns() and self._is_wanted(review)

    def settling_votes(self, family: str | None) -> list:
        """The delta runs of a family that can be a vote on high risk, each beside one of another family."""
        return [review for review in self.reviews if self._settles(review, family)] if self._is_near(family) else []

    def awaits_delta(self, family: str | None) -> bool:
        """Whether a delta run of a family could give a vote that this tree does not have yet, also when nothing is open any more. Where a
        blind one of the whole change has the place already, votes() would not ask for it."""
        has_blind = self._whole_first_votes() if family == "claude" else self._whole_second_votes("claude")
        return self.risk()[0] == "high" and self._is_near(family) and not (has_blind or self.settling_votes(family) or self.is_settled("high"))

    def _is_redesigned(self) -> bool:
        """Whether anybody who looked blindly, the host too, has said since the older of the reviews that delta runs build on began that it
        wants another approach. When it began to look itself does not matter: that review did not know of it. Two of these runs would
        then be all that has seen the new one."""
        since = min((self._started_ns(anchor) for anchor in map(self.blind_anchor, DELTA_EVIDENCE) if anchor), default=0)
        return any((r["body"]["mode"], r["body"]["outcome"]) == ("blind", "redesign_required") and r["created_ns"] > since for r in self.reviews)

    def _pair_with_delta(self) -> tuple | None:
        """The votes when a delta run has to stand for one or for both, or None. One of Codex can only be the second: what it read is told
        by its commands, and not known for certain. Each of the two has seen all of the change, also when the user has let a part go. Two of
        them do only after a small rework, and after a redesign or a second round one of the CLI has to look at the final tree blindly."""
        first, second = self._whole_first_votes(), self._apart(self.settling_votes("openai"), "claude")
        if not first:
            first, blind = self.settling_votes("claude"), self._whole_second_votes("claude")
            is_small = all(lines <= SMALL_REWORK for _, lines in self.situation.delta_spans.values())
            if self._is_redesigned() or len(self.blocking_trees()) > 1:
                blind, is_small = [vote for vote in blind if vote["body"]["source"] == "cli"], False
            second = blind or (second if is_small else [])
        return (_best(first), _best(second)) if first and second else None

    def _pair_after_refusal(self) -> tuple | None:
        """The votes when Claude refused to look at this very tree: a blind one of Codex and one of the host, both of the whole change, of two
        families that did not both write it. A delta run stands for neither."""
        if not any(self.same_tree(r) and r["body"]["family"] == "claude" and "refused_by_model" in r["body"]["reasons"] for r in self.reviews):
            return None
        blind = [r for r in self.reviews if self._approves(r, partial=False) and r["body"]["family"] in NAMED - {"claude"} and self._is_wanted(r)]
        codex = _best([vote for vote in blind if (vote["body"]["source"], vote["body"]["family"]) == ("cli", "openai")])
        host = _best([vote for vote in blind if vote["body"]["source"] == "host" and vote["body"]["family"] != "openai"])
        return (codex, host) if codex and host and not {"openai", host["body"]["family"]} <= self.authors else None

    def votes(self, risk: str) -> tuple:
        """(first, second): the votes that are relied on, None for one that is missing or that the risk does not ask for. Whatever is
        said of a vote, its gaps as well as its name, is said of these. A delta run stands only where no blind one of the whole change
        does, so that it never hides what such a one has left open. Where only authors can look, a routine change takes two families."""
        found = self.first_votes(risk)
        first = _best(found)
        if risk != "high":
            is_apart = not first or first["body"]["family"] not in self.authors
            second = None if is_apart else _best([vote for vote in found if vote["body"]["family"] != first["body"]["family"]])
            return (first, second) if is_apart or second else (None, None)
        second = _best(self.second_votes(first["body"]["family"] if first else "claude"))
        return (first, second) if first and second else self._pair_with_delta() or self._pair_after_refusal() or (first, second)

    def is_settled(self, risk: str) -> bool:
        """Whether this very tree has every vote that its risk needs, none of them leaves a gap that nobody let go, and no finding is open."""
        first, second = self.votes(risk)
        is_voted = bool(first and (second or risk != "high")) and not any(map(self.open_gaps, filter(None, (first, second))))
        return is_voted and not self.open_findings()


def gaps_of(body: dict) -> list:
    """What a review says nothing about, and what could hide a defect that blocks."""
    said = [gap["surface"] for gap in (body["report"] or {}).get("not_checked", []) if gap["material"]]
    return ["%s (%s)" % (gap["path"], gap["reason"]) for gap in body["coverage"]["not_checkable"]] + said


def bound_gap(vote_id: str, gap: str) -> str:
    """A gap as a waiver names it: of the approval that leaves it open, and of no other one that says the same."""
    return "%s: %s" % (vote_id, gap)


def _lets_go(named: list | None, vote_id: str, gap: str) -> bool:
    """Whether a waiver with these gaps is about this one of an approval. One from before they were bound to approvals is about the same words
    of each that was there, and one from before they were named at all is about whatever there was."""
    if any(BOUND_GAP.match(name) for name in named or ()):
        return bound_gap(vote_id, gap) in named
    return not named or gap in named


def _has_read(review: dict, mode: str, family: str | None) -> bool:
    """Whether a run of the CLI with a family has read every changed file, as its backend can show that, and came to a verdict."""
    body = review["body"]
    is_one = family in DELTA_EVIDENCE and (body["source"], body["mode"], body["family"]) == ("cli", mode, family)
    return is_one and body["read_evidence"] == DELTA_EVIDENCE[family] and not body["coverage"]["unread"] and body["outcome"] not in FAILED


def _best(votes: list):
    """The vote that is relied on: the one with the fewest gaps, and of those the latest."""
    return min(reversed(votes), key=lambda review: len(gaps_of(review["body"]))) if votes else None


def gaps_by_vote(line: Lineage, risk: str) -> dict:
    """{id of a review that is relied on: what it leaves open and nobody let go}"""
    found = {vote["id"]: line.open_gaps(vote) for vote in line.votes(risk) if vote}
    return {name: gaps for name, gaps in found.items() if gaps}


def _review_holds(line: Lineage, risk: str):
    """What is missing of the votes, but for what the user has waived."""
    first, second = line.votes(risk)
    if line.partial() and not line.waived("partial_review") and not first:
        yield Hold("partial_review", "this tree was approved, but for a change that began elsewhere; review the whole change")
    if not first and not line.waived("review_missing"):
        wanted = "" if risk == "high" else ", or by the host, of a family that did not write it (%s did), or of two families when no other can look" % (
            ", ".join(sorted(line.authors)) or "nobody known")
        yield Hold("review_missing", "nothing approves this very tree yet; it needs a fresh blind review by the CLI" + wanted)
    if risk == "high" and not second and not line.waived("second_family_missing"):
        yield Hold("second_family_missing", "a change of high risk needs a blind approval of a second family of models, that did not write it "
                                            "as long as such a one can look")
    by_vote = gaps_by_vote(line, risk)
    if by_vote:
        gaps = sorted({gap for own in by_vote.values() for gap in own})
        yield Hold("coverage_gap", "the approval says nothing about: %s (%s)" % ("; ".join(gaps), ", ".join(by_vote)), tuple(gaps))


def _notes_on_votes(line: Lineage, risk: str):
    first, second = line.votes(risk)
    if first and second and second["body"]["family"] in line.authors:
        yield "independence: session_only (%s wrote parts of the change too, in other sessions)" % second["body"]["family"]
    if first and risk == "high" and first["body"]["read_evidence"] != "tool_exact":
        yield "claude_refused_degraded: Claude refused to review this tree, so a blind review by Codex and one by the host stand for it"
    for slot, vote in (("first_vote", first), ("second_vote", second)):
        if vote and vote["body"]["mode"] == "delta":
            anchor, lines = line.situation.delta_spans[vote["body"]["family"]]
            yield "%s: delta run %s, %d production lines after the blind review %s" % (slot, vote["body"]["run_id"], lines, anchor)


def _model_notes(line: Lineage, risk: str) -> list:
    first, second = line.votes(risk)
    votes = [v for v in (first, second) if v] if first else [r for r in line.reviews if line.same_tree(r)][-2:]
    seen = dict.fromkeys((vote["body"].get("observed_model"), vote["body"]["family"], vote["body"]["source"]) for vote in votes)
    return ["observed_model: %s (%s, %s)" % key for key in seen if key[0]]


def _advisory_notes(line: Lineage) -> list:
    """What a review only suspected and what blocks nothing, for as long as the tree or the file with it is as it was."""
    def blob(subject: dict, path: str):  # what a change does not touch is as in its merge base
        return next((c["new_oid"] for c in subject["changed"] if c["path"] == path), subject["merge_base"])

    found = []
    for review in line.reviews:
        light = {entry["id"] for entry in review["body"]["finding_index"] if not entry["blocking"]}
        for f in (review["body"]["report"] or {}).get("findings", ()):
            is_here = line.same_tree(review) or (f["file"] and blob(review["subject"], f["file"]) == blob(line.now, f["file"]))
            if is_here and f["id"] in light and (f["severity"], f["evidence"]) == ("medium", "suspected"):
                found.append("advisory: medium, suspected: %s:%d %s" % (f["file"] or "-", f["line"], f["title"]))
    return list(dict.fromkeys(found))


def _architect_triggers(line: Lineage, units: set) -> list:
    """Why the target wants a design for this change. One without production, or of a few lines in a single file, needs none."""
    now, req = line.situation, line.situation.require_architect_for
    is_small = len(now.change_stats) == 1 and not now.change_stats[0].binary and now.change_stats[0].added + now.change_stats[0].deleted <= 10
    if not req or not units or is_small:
        return []
    globs, least = [risk_mod.glob_regex(glob.lower()) for glob in req.get("paths", ())], req.get("min_modules")
    matched = [change["path"] for change in line.now["changed"] if any(glob.search(change["path"].lower()) for glob in globs)]
    triggers = ["paths: %s" % ", ".join(matched[:3])] if matched else []
    if isinstance(least, int) and len(units) >= least:
        triggers.append("%d modules >= %d" % (len(units), least))
    if req.get("new_module") and now.new_modules:
        triggers.append("new_module: %s" % ", ".join(sorted(now.new_modules)[:3]))
    return triggers


def covers(link: dict, now: dict, cutoff: int) -> bool:
    """Whether a design was made on this branch or on a commit of it, or linked to a run here, for this target and after the last
    delivery from the branch. `implement` asks the same before there is a change, so of `now` only its place and commits count."""
    branch, target = now["branch"], link.get("target_ref")
    is_here = (branch and link.get("branch") == branch) or link.get("head_sha") in {commit["sha"] for commit in now["commits"]}
    runs = [run for run in link.get("implement_links") or () if branch and run.get("branch") == branch]
    times = ([(target, link.get("created_ns", 0))] if is_here else []) + [(run.get("target_ref") or target, run.get("linked_ns", 0)) for run in runs]
    return any(ref in (None, now["target_ref"]) and at > cutoff for ref, at in times)


def _unlinked_designs(line: Lineage, made: set) -> list:
    """The receipts of designs from before there were links, when they are for this target and after the last delivery. One that has a
    link was asked by that: when it does not cover this change, for being made for another target, the receipt does not either."""
    linked = {link.get("run_id") for link in line.situation.design_links}
    return [r for r in line.all if r["id"] in made - linked and r["subject"]["target_ref"] == line.now["target_ref"]
            and r["created_ns"] > line.situation.design_cutoff]


def _matched_design(line: Lineage) -> tuple | None:
    """Return (run_id, label, retroactive) for the latest linked architect design, or None. A link alone is none: without a receipt of
    a run that succeeded nobody knows of a design."""
    now = line.now
    made = {r["id"] for r in line.situation.receipts if r["kind"] == "architect" and r["body"]["outcome"] == "ok"}
    links = [l for l in line.situation.design_links if l.get("run_id") in made and covers(l, now, line.situation.design_cutoff)]
    if links:
        best = max(links, key=lambda l: l.get("created_ns", 0))
        retro = (best.get("mode") == "rework" or bool(best.get("had_diff"))) and best.get("head_sha") != now["merge_base"]
        return best["run_id"], best.get("output_path") or best.get("mode") or "architect", retro
    last = _unlinked_designs(line, made)[-1:]
    return (last[0]["id"], last[0]["body"].get("output_path") or "architect", True) if last else None


def _architect_check(line: Lineage) -> tuple:
    """Return ([Hold], [note]) for require_architect_for and design_advised."""
    design, holds = _matched_design(line), []
    if design:
        return [], ["design: %s (%s%s)" % (design[0], design[1], ", retroactive" if design[2] else "")]
    units = {risk_mod.unit_of(change["path"]) for change in line.now["changed"] if risk_mod.is_production(change["path"])}
    triggers = _architect_triggers(line, units)
    if triggers and not line.waived("architect_missing"):
        holds = [Hold("architect_missing", "target branch requires an architect design (%s); run `swarm.py architect --mode upfront` or waive"
                      % "; ".join(triggers))]
    why = ["%d modules" % len(units)] if len(units) >= 3 else [r for r in line.situation.floor[1] if r.split(":")[0] in ARCH_SURFACES]
    return holds, ["design_advised: change touches %s without a linked architect design; consider `swarm.py architect --mode upfront`" % one
                   for one in why[:1]]


def _stop_the_line_notes(line: Lineage, risk: str) -> list:
    found, limit = list(line.blocking_trees().values()), REWORK_LIMIT + line.raises("rework_cap")
    if len(found) < 2 or line.is_settled(risk):
        return []
    if len(found) == limit - 1:
        return ["stop_the_line: %d/%d blocking trees; next reaches rework_cap — consider `swarm.py architect --mode rework`" % (len(found), limit)]
    files = [{finding.get("file") for finding in of_tree} - {None, ""} for of_tree in found]
    signals = [text for text, is_so in (
        ("no progress", len(found[1]) >= len(found[0])), ("same file", files[0] & files[1]),
        ("new critical/high", any(finding.get("severity") in SERIOUS for finding in found[1]))) if is_so]
    if len(found) > 2 or not signals:
        return []
    return ["stop_the_line: 2/%d blocking trees (%s); reconsider approach or run `swarm.py architect --mode rework`" % (limit, ", ".join(signals))]


def oversized_notes(situation: Situation) -> list:
    """The advice to split a change, or nothing. It holds nothing; `verify` gives it, and `review` before a run begins."""
    total_files = len(situation.subject["changed"])
    prod_lines = sum(c.added + c.deleted for c in situation.change_stats if risk_mod.is_production(c.path))
    if prod_lines > OVERSIZED_LINES or total_files > OVERSIZED_FILES:
        return ["oversized_pr_warning: %d production lines across %d changed files (threshold >%d lines or >%d files); "
                "split into smaller single-topic PRs before paying O(N^2) blind-review cost and risking rework_cap"
                % (prod_lines, total_files, OVERSIZED_LINES, OVERSIZED_FILES)]
    return []


def declared_argv(gate: dict, scope: str) -> list:
    """The command that is declared for a gate on the tree of HEAD ("head"), or on the merge with the target ("merged")."""
    return (gate.get("merged_argv") if scope == "merged" else None) or gate["argv"]


def gate_authority(situation: Situation, name: str) -> str:
    """What a run of a declared gate stands on. Only the target speaks for itself: a run of a gate from repos.json stays an ad hoc
    one, and counts because it names the settings that it was run under."""
    is_local = name in situation.local_gates and (situation.config_oid or "").startswith("user:")
    return "ad_hoc" if is_local else "base_config"


def _gate_runs(line: Lineage, name: str, gate: dict) -> tuple:
    """(runs on the merge with the target as it is, runs on HEAD) of a gate as it is declared now."""
    wanted = {"gate_id": name, "authority": gate_authority(line.situation, name), "config_oid": line.situation.config_oid}
    runs = [r for r in line.all if r["kind"] == "gate" and line.same_tree(r) and all(r["body"][key] == value for key, value in wanted.items())
            and r["body"]["argv"] == declared_argv(gate, r["body"]["scope"])]
    # From another merge base the same two trees merge into something else.
    onto = [r for r in runs if all(r["subject"][key] == line.now[key] for key in ("target_tip", "merge_base"))]
    return [r for r in onto if r["body"]["scope"] == "merged"], [r for r in runs if r["body"]["scope"] == "head"]


def is_judged_on_merge(situation: Situation, name: str) -> bool:
    """Whether a declared gate ran on the merge with the target as it is: from then on only such a run changes what is said of it."""
    return bool(_gate_runs(Lineage(situation), name, situation.gates[name])[0])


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


def gate_evidence(situation: Situation, risk: str) -> list:
    """The id of the run that decides for each declared gate that is satisfied. A command that nobody has declared is no evidence,
    whatever name it was run under, and neither is a run that a later one or one on the merge has replaced."""
    line, found = Lineage(situation), []
    for name, gate in situation.gates.items():
        if not _gate_state(line, name, gate, risk)[0]:
            merged, at_head = _gate_runs(line, name, gate)
            found.append((merged or at_head)[-1]["id"])
    return found


def waived_gates(line: Lineage) -> set:
    """The user let a gate go as it was declared then, and for a merge with the target as it was then. That may have gone on since, as
    long as it has changed no file of this change."""
    now, own = line.now, {change["path"] for change in line.now["changed"]}

    def is_same_merge(then: dict) -> bool:
        moved = line.situation.target_moves.get(then["target_tip"])
        is_apart = moved is not None and then["merge_base"] == now["merge_base"] and own.isdisjoint(moved)
        return then["target_tip"] == now["target_tip"] or is_apart

    waivers = [w for w in line.waived("gates_missing") if w["body"].get("config_oid") == line.situation.config_oid and is_same_merge(w["subject"])]
    return {name for w in waivers for name in w["body"]["gate_ids"]}


def _gates(line: Lineage, risk: str) -> tuple:
    """([Hold], notes) of the gates that the target branch declares, or the user for this computer."""
    now, waived = line.situation, waived_gates(line)
    needed = {name: gate for name, gate in now.gates.items() if gate["required_for"] == "all" or risk == "high"}
    if risk == "high" and not now.gates and now.gates_policy != "ci_only" and "*" not in waived:
        return [Hold("gates_missing", "no_base_gates: the target branch declares no gate, so nothing was tested; only the user can declare "
                     "some for this computer, in ~/.config/ahoo-swarm/repos.json under \"%s\", or let that go, with waive --hold "
                     "gates_missing --gate '*'" % now.repo_id, ("*",))], []
    states = {name: _gate_state(line, name, gate, risk) for name, gate in needed.items() if name not in waived}
    missing = {name: state[0] for name, state in states.items() if state[0]}
    holds = [Hold("gates_missing", "; ".join("%s: %s" % pair for pair in missing.items()), tuple(missing))] if missing else []
    return holds, [note for _, note in states.values() if note]


def _source_notes(situation: Situation) -> list:
    """Whose word on the gates counts here. Always said, because whoever works as the user can write repos.json too."""
    if situation.gates_policy == "ci_only":
        notes = ["gates_policy: ci_only"]
    else:
        notes = [] if situation.gates else ["no_gates_declared"]
    return notes + ["local gate shadowed: %s" % name for name in situation.shadowed_gates]


def _main_broken(situation: Situation, line: Lineage):
    entries = [r for r in situation.receipts if r["kind"] == "main_broken" and r["body"]["target_ref"] == line.now["target_ref"]]
    if entries and entries[-1]["body"]["action"] == "armed" and not line.waived("main_broken", entries[-1]["created_ns"]):
        yield Hold("main_broken", "%s is marked as broken: %s" % (line.now["target_ref"], entries[-1]["body"]["reason"]))


def rework_hold(line: Lineage, risk: str):
    trees = line.blocking_trees()
    if len(trees) >= REWORK_LIMIT + line.raises("rework_cap") and not line.is_settled(risk):
        yield Hold("rework_cap", "%d states of this work ended with blocking findings; think about the approach, not the next fix" % len(trees))


def _run_cap(line: Lineage):
    """What the host reviews costs nothing here, and what a passing failure of the backend ended, or a model refused, has no result. None of
    these uses up the cap, or the work would run into it before it had its rounds. All runs together have a ceiling of their own."""
    failed = {r["body"]["run_id"] for r in line.situation.receipts if r["kind"] == "review" and ("refused_by_model" in r["body"]["reasons"] or (
              r["body"]["outcome"] == "backend_failed" and TRANSIENT.intersection(r["body"]["reasons"])))}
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
    arch_holds, arch_notes = _architect_check(line)
    holds += [*_review_holds(line, risk), *gate_holds, *rework_hold(line, risk), *arch_holds]
    notes = list(_notes_on_votes(line, risk)) + gate_notes
    notes += ["run %s ended without a result and still counts" % r["id"] for r in line.started
              if situation.states.get(r["id"]) == "abandoned"]
    notes += ["waived by the user: %s (%s)" % (w["body"]["hold"], w["body"]["reason"]) for w in line.waivers if line.same_tree(w)]
    notes += _model_notes(line, risk) + arch_notes + _stop_the_line_notes(line, risk) + oversized_notes(situation)
    if situation.non_default_target:
        notes.append("target_ref %s is not origin default branch (%s)" % (line.now["target_ref"], situation.non_default_target))
    return Verdict(risk, reasons, holds, notes + _advisory_notes(line) + _source_notes(situation))


def missing_gates(situation: Situation) -> tuple:
    """The declared gates that still hold the change, or ("*",) when none is declared and its risk wants one. None that was waived."""
    return next((hold.items for hold in evaluate(situation).holds if hold.code == "gates_missing"), ())


def waivable(situation: Situation) -> dict:
    """{code: items} of everything that the user could let go now, also of what holds no delivery but the next run."""
    line = Lineage(situation)
    found = {hold.code: hold.items for hold in (*evaluate(situation).holds, *_run_cap(line)) if hold.code in WAIVABLE}
    return dict(found, risk_floor=()) if line.floor() == "high" else found


def to_recheck(situation: Situation, source: str, backend: str | None = None) -> list:
    """What a delta run of a source has to settle: all that is open, for one that may not close a finding by itself may do so with another. Raises
    when it could settle nothing. On high risk two families may each need such a run for a vote, and the first of them closes all that was
    open: the other one is then asked about the same findings."""
    line = Lineage(situation)
    found = line.open_findings()
    if not found and source == "cli" and line.awaits_delta(BACKEND_FAMILY.get(backend)):
        found = line.closed_findings()
    if not any(changed(review["subject"], situation.subject) for _, _, review in found):
        raise SwarmError("nothing_to_recheck", "no finding is open that a %s run could close: %s"
                         % (source, "the code is the same as when it was found" if found else "there is none"))
    keys = ("severity", "file", "line", "title", "counterexample", "fix_guidance")
    return [dict({key: f.get(key, "") for key in keys}, uid=uid, found_at=review["subject"]["head_sha"]) for uid, f, review in found]


def prelaunch(situation: Situation, source: str, backend: str | None = None, mode: str = "blind") -> str:
    """The risk of the change, or SwarmError when a run would be wasted: also beside one of the same kind by the same reviewer, but
    a delta run and a blind one may go on side by side. Costs nothing, and is asked once more on admission."""
    line = Lineage(situation)
    risk = line.risk()[0]
    for hold in _corrupt(situation):
        raise SwarmError(hold.code, hold.text)
    key, actor = ("backend", backend) if source == "cli" and backend else ("source", source)
    active = {run["id"] for run in line.started if line.same_tree(run)
              and (run["body"][key], run["body"].get("mode", "blind")) == (actor, mode)} & set(_waits_for(line))
    if active:
        raise SwarmError("active_review_in_flight", "%s reviews this very tree already" % ", ".join(sorted(active)))
    for hold in (*rework_hold(line, risk), *_run_cap(line)):
        raise SwarmError(hold.code, hold.text)
    settled = [*line.second_votes("claude"), *line.settling_votes("openai"), *line.waived("second_family_missing")]
    has_second = situation.host_family not in (None, "claude") or (situation.codex_enabled and not line.is_codex_revoked) or backend == "codex"
    if risk == "high" and source == "cli" and not settled and not has_second:
        raise SwarmError("independent_reviewer_unavailable", "this change of high risk needs a second family of models, and the host "
                         "is off or of the same family; nothing was spent")
    return risk


def is_revoked(receipts: list, backend: str) -> bool:
    """Whether the last that the user has said on sending this repository to a backend, wherever that sends it, was no. Nothing asks them
    any more, but a no from before v2 still stands."""
    said = [r["body"]["action"] for r in receipts if r["kind"] == "consent" and r["body"]["backend"] == backend]
    return said[-1:] == ["revoked"]


def check_not_revoked(receipts: list, backend: str) -> None:
    """Asked before anything is sent, and once more when the run is entered."""
    if is_revoked(receipts, backend):
        last = [r["id"] for r in receipts if r["kind"] == "consent" and r["body"]["backend"] == backend][-1]
        raise SwarmError("consent_revoked", "the user has said that this repository must not be sent to %s (receipt %s), so nothing was sent. "
                         "Only they can change that, by deleting this receipt" % (backend, last))
