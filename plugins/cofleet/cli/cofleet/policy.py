from __future__ import annotations
# Whether a change may be delivered, by its receipts alone. Pure: no clock, no disk and no git, so every rule is a table in
# a test. The holds stand in the order in which somebody has to deal with them.

import re
import shlex
from dataclasses import dataclass, field

from cofleet import risk as risk_mod
from cofleet.base import SwarmError
from cofleet.receipts import (
    DISPUTE_PROMPT, FAILED, SERIOUS, blocking, changed, is_closed, is_legacy_medium_only, is_same_spot, is_taken_back, is_unsound, relates,
    said_here, session_only_dispute,
)
from cofleet.risk import highest

REWORK_LIMIT = 4
LIFT, MAX_LIFTS = 2, 2  # by how many blocking trees a design for a rework lifts that limit by itself, and how often
REWORK_GUIDE = "guide/rework.md"  # in input_sha256 of an architect run with --mode rework
SMALL_REWORK = 10  # lines since each blind review, up to which two delta runs, or one on routine risk, do without a blind one of the final tree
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
    high_risk_paths: tuple = ()  # globs of the target's .cofleet.json
    require_architect_for: dict | None = None  # optional target-branch policy from .cofleet.json
    design_links: list = field(default_factory=list)  # external design-links/*.json records
    design_cutoff: int = 0  # when the last receipt was written about work of this branch that the target has by now
    change_stats: list = field(default_factory=list)  # list[risk.Change] with exact line counts when available
    new_modules: frozenset = frozenset()  # newly added production units when require_architect_for.new_module is set
    non_default_target: str | None = None  # origin default ref name when target_ref differs from it
    delta_spans: dict = field(default_factory=dict)  # family: (id of the blind review that its delta run builds on, lines since), if anybody can tell
    delta_binaries: frozenset = frozenset()  # families since whose blind review a binary file or a submodule has changed, wherever that lies
    target_moves: dict = field(default_factory=dict)  # tip at which a gate was waived: the paths changed there since, None when nobody can tell
    merge_diffs: dict = field(default_factory=dict)  # commit or tree: the paths in which the merge with the target as it is differs from it
    excluded_runs: frozenset = frozenset()  # gate runs on an earlier merge that git does not come to any more: what they tested tells nothing
    recorded_target: str | None = None  # where the last receipt of this branch says that it goes, when that is another branch than this one
    merged_commits: frozenset = frozenset()  # those of the change that came in by a merge, as those of a lane do
    file_blobs: dict = field(default_factory=dict)  # (head_tree, path): (oid, mode) | None for files outside a change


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
        self.all = [r for r in about if relates(r["subject"], self.now, r["id"] in situation.delivered_ids, situation.merged_commits)]
        self.started, self.reviews, self.waivers = ([r for r in self.all if r["kind"] == kind] for kind in ("started", "review", "waiver"))
        self.started_by_id = {run["id"]: run for run in self.started}
        self.full_deltas = {run["id"] for run in self.started if DELTA_PROMPT in run["body"].get("input_sha256", ())}
        self.authors = {family for run in self.started for family in run["body"]["authors"]} | ({"claude"} if self._is_implemented() else set())
        self.is_codex_revoked = is_revoked(situation.receipts, "codex")
        is_codex_here = situation.codex_enabled and not self.is_codex_revoked
        self.reachable = {"claude", situation.host_family, "openai" if is_codex_here else None} - {None}  # the families that can be asked here
        self.reviewers = _reviewers(situation)
        self._lane_ids, self._own_ids = (_identities(c for c in self.now["commits"] if (c["sha"] in situation.merged_commits) is is_merged)
                                         for is_merged in (True, False))  # of what came in by a merge, and of what was made on the branch itself
        self._none: dict = {}  # uid: whether a dispute has shown that a finding is none, which is asked often

    def _branches_of_runs(self) -> dict:
        """{id of an `implement` run: the branches that it wrote for}, by its own link and by that of its design, for each that names one."""
        found: dict = {}
        links = [(link.get("run_id"), link.get("branch")) for link in self.situation.impl_links]
        links += [(run.get("implement_run_id"), run.get("branch")) for link in self.situation.design_links for run in link.get("implement_links") or ()]
        for run_id, branch in links:
            if branch:
                found.setdefault(run_id, set()).add(branch)
        return found

    def _silent_runs(self) -> list:
        """What stands for each `implement` run with a link and no receipt: it crashed, or still goes on. Nobody knows what it wrote, so that is
        every file here. It was over when the next run of its worktree was, and without one it may be writing now. When it began says nothing:
        a review of what was there before may have begun after that."""
        made = {r["id"]: (r["body"].get("worktree_id"), r["created_ns"]) for r in self.situation.receipts if r["kind"] == "implement"}
        paths, found = [change["path"] for change in self.now["changed"]], []
        for link in (link for link in self.situation.impl_links if link.get("run_id") not in made):
            over = min((at for place, at in made.values() if place == link.get("worktree_id") and at > link.get("created_ns", 0)), default=float("inf"))
            found.append({"id": link.get("run_id"), "created_ns": over, "body": {"worktree_id": link.get("worktree_id"), "changed_paths": paths}})
        return found

    def runs_here(self) -> list:
        """[(an `implement` run, the files of this change that it wrote, whether its branch is known)]. Its receipt has no subject, so these files
        and its links tie it to a change: it is of the branch that it ran on, in whatever worktree that is by now, until that branch itself was
        delivered. Of one from before there were links only its worktree is known, and any delivery of this work ends it."""
        now, branches, found = self.situation, self._branches_of_runs(), []
        own, ended = {change["path"] for change in self.now["changed"]}, [r for r in now.receipts if r["id"] in now.delivered_ids]
        own_end = _ended_ns([r for r in ended if r["subject"]["branch"] == self.now["branch"]])
        any_end = max([now.design_cutoff, *(r["created_ns"] for r in ended)])
        for run in [*(r for r in now.receipts if r["kind"] == "implement"), *self._silent_runs()]:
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
        """By how much a cap was lifted for this branch itself. That holds across commits, not from a merged lane."""
        return sum(1 for w in self.waivers if w["body"]["hold"] == hold and not self._is_merged_sublane(w))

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

    def _closed(self, uid: str, raised: dict) -> bool:
        # Also by a run whose work the target has by now: that one is about another change, and the finding may still be about this one.
        return uid in self._let_go() or is_closed(uid, raised, self.situation.receipts, self.authors, self.now, self.reachable, self.situation.file_blobs)

    def open_findings(self) -> list:
        """[(uid, finding, the review that raised it)] of what blocks and is still open."""
        return [(uid, finding, review) for review in self.reviews for uid, finding in blocking(review) if not self._closed(uid, review)]

    def closed_findings(self) -> list:
        """The same of what blocked until a run closed it. What the user has let go is not among them: nobody has to settle that."""
        let_go = self._let_go()
        return [(uid, finding, review) for review in self.reviews for uid, finding in blocking(review)
                if uid not in let_go and self._closed(uid, review)]

    def _closers(self, finding: dict, review: dict, said: dict) -> list:
        """Who has to look again at a finding whose code has changed: they who raised it, or else as many others as may close it together."""
        own = review["body"]["family"]
        raiser = [name for name, family in self.reviewers.items() if family == own and own not in said]
        if raiser:
            return raiser[:1]
        others = [name for name, family in self.reviewers.items() if family not in {own, *self.authors, *said}]
        wanted = (2 if finding["severity"] in SERIOUS else 1) - len(set(said) - {own, "other", *self.authors})
        return others[:wanted] if 0 < wanted <= len(others) else []

    def routed(self) -> list:
        """[(uid, finding, the review that raised it, what was said of it here, who can close it by a normal delta run)] of what is open. One that
        nobody can close so stands: it is mended, or disputed when it is wrong."""
        found = []
        for uid, finding, review in self.open_findings():
            said = said_here(uid, review, self.situation.receipts, self.now)
            is_answered = changed(review["subject"], self.now) and all(word != "open" for word, _ in said.values())
            found.append((uid, finding, review, said, self._closers(finding, review, said) if is_answered else []))
        return found

    def is_none(self, uid: str, raised: dict) -> bool:
        """Whether a dispute on the very state in which a finding was raised has shown that it is none. Whoever wants another approach is not
        answered by that."""
        if uid not in self._none:
            is_asked = raised["body"]["outcome"] != "redesign_required"
            self._none[uid] = is_asked and is_taken_back(uid, raised, self.situation.receipts, self.authors, self.reachable, self.situation.file_blobs)
        return self._none[uid]

    def is_cleared(self, review: dict) -> bool:
        """Whether a review asked for changes, and each of its findings turned out to be none on that very state. Then it has seen all of the
        change and nothing is left of what it held against it, which is as much as an approval. What the user let go is no such answer."""
        found = blocking(review)
        return review["body"]["outcome"] == "changes_requested" and bool(found) and all(self.is_none(uid, review) for uid, _ in found)

    def is_waived_clear(self, review: dict) -> bool:
        """Whether every blocking finding of a same-tree review was withdrawn or explicitly waived by the user, so it counts as an approval."""
        found = blocking(review)
        if not (self.same_tree(review) and review["body"]["outcome"] == "changes_requested" and found):
            return False
        waived = {uid for w in self.waived("open_blocking") for uid in w["body"]["finding_uids"]}
        return all(uid in waived or self.is_none(uid, review) for uid, _ in found)

    def _is_merged_sublane(self, receipt: dict) -> bool:
        """Whether a receipt is about a lane that came to this branch by a merge. Nothing else brings a commit of a lane here, so a state that has
        one and no merge of its own is of that lane. With such a merge it is of a branch that puts lanes together, as this one was before it got
        another name or was built anew, unless its tip has the very patch of a lane."""
        then, merged, lane = receipt["subject"], self.situation.merged_commits, self._lane_ids - self._own_ids
        if not merged or (then["branch"] is not None and then["branch"] == self.now["branch"]):
            return False
        tip = [commit for commit in then["commits"] if commit["sha"] == then["head_sha"]]
        if then["head_sha"] in merged or lane.intersection(commit["patch_id"] for commit in tip):
            return True
        has_merge = any(not commit["patch_id"] for commit in then["commits"] if commit["sha"] not in merged)
        if has_merge or _identities(tip) & (self._own_ids - self._lane_ids):
            return False
        # A lane and the branch may each have a commit of the same second. That one tells of the lane only when this was for another target.
        return bool(_identities(then["commits"]) & (lane if then["target_ref"] == self.now["target_ref"] else self._lane_ids))

    def _blocks(self) -> list:
        """[(tree, finding, when it was written)] of all that a review has held against a state of this work and that was a finding. The rounds
        of a merged lane are none of this branch. What is open there holds by `open_blocking`, and must not refuse the run that closes it."""
        own = [review for review in self.reviews if not self._is_merged_sublane(review)]
        return [(review["subject"]["head_tree"], finding, review["created_ns"])
                for review in own for uid, finding in blocking(review) if not self.is_none(uid, review)]

    def blocking_trees(self) -> dict:
        """{tree: the findings that block there} for each state of this work that a review has held, in the order of the reviews."""
        found: dict = {}
        for tree, finding, _ in self._blocks():
            found.setdefault(tree, []).append(finding)
        return found

    def _rounds(self) -> int:
        """How many states of this work were held, be it only by a full delta run for which an old finding is still open there."""
        again = {r["subject"]["head_tree"] for r in self.reviews if r["body"]["run_id"] in self.full_deltas
                 and any(item["status"] == "open" for item in (r["body"].get("report") or {}).get("prior_dispositions", ()))
                 and not self._is_merged_sublane(r)}
        return len(again.union(self.blocking_trees()))

    def _own_reworks(self) -> list:
        """Timestamps of successful rework designs made for this branch itself (not merged sub-lanes)."""
        return [r["created_ns"] for r in self.all if r["kind"] == "architect" and r["body"]["outcome"] == "ok"
                and not self._is_merged_sublane(r) and REWORK_GUIDE in (r["body"].get("input_sha256") or ())]

    def _designed(self) -> set:
        """After how many blocking trees there was a design for a rework each time, none of them being no reason for one."""
        began: dict = {}
        for tree, _, at in self._blocks():
            began.setdefault(tree, at)
        return {sum(1 for at in began.values() if at < made) for made in self._own_reworks()} - {0}

    def rework_limit(self) -> int:
        """How many blocking trees end this work. A design for a rework lifts that by itself, once for each time that one came after another
        state was held. What it has lifted stays so for the states after it, or the first of them would run into the limit again."""
        return REWORK_LIMIT + LIFT * min(MAX_LIFTS, len(self._designed())) + self.raises("rework_cap")

    def can_lift(self) -> bool:
        """Whether one more design for a rework would lift the limit. After that, or right after such a one, only the user can."""
        done = self._designed()
        return len(done) < MAX_LIFTS and len(self.blocking_trees()) not in done

    def disputed(self, reviewer: str) -> set:
        """The findings that a reviewer ("host", or a backend) was asked about in a dispute on this very tree. There is one round of that: who
        has come to a verdict is not asked again until the code is another one. A run that failed was none."""
        ended = {r["body"]["run_id"] for r in self.reviews if r["body"]["outcome"] not in FAILED}
        asked = [run for run in self.started if run["id"] in ended and self.same_tree(run) and run["body"]["backend"] == reviewer]
        return {uid for run in asked if DISPUTE_PROMPT in run["body"].get("input_sha256", ()) for uid in run["body"].get("prior_uids", ())}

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
            body["mode"] == "blind" and self.same_tree(review)
            and (body["outcome"] == "approved" or self.is_cleared(review) or self.is_waived_clear(review) or is_legacy_medium_only(review))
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
        apart = [vote for vote in votes if vote["body"]["family"] not in self.authors]
        return apart if apart or self.reachable - self.authors - {besides} else votes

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
        neither does a run that was only asked about the old findings. The blind review that it builds on had ended before it began: a later
        one says how little has changed since that one, and not what this run had to go by."""
        body, anchor = review["body"], self.blind_anchor(family)
        is_clean = (_has_read(review, "delta", family) and body["outcome"] == "approved"
                    and body["observed_model"] is not None and not gaps_of(body) and not _said_gaps(body))
        is_full = body["run_id"] in self.full_deltas and self._is_whole(review) and self.same_tree(review)
        is_built = anchor is not None and self._started_ns(review) >= anchor["created_ns"]
        return is_clean and is_full and is_built and self._started_ns(review) > self._rework_ns() and self._is_wanted(review)

    def settling_votes(self, family: str | None) -> list:
        """The delta runs of a family that can be a vote on high risk, each beside one of another family."""
        return [review for review in self.reviews if self._settles(review, family)] if self._is_near(family) else []

    def awaits_delta(self, family: str | None) -> bool:
        """Whether a delta run of a family could give a vote that this tree does not have yet, also when nothing is open any more. Where a
        blind one of the whole change has the place already, votes() would not ask for it. On routine risk a family is asked once on a tree:
        when its run was no vote, as with a gap, a blind one is next."""
        risk = self.risk()[0]
        if risk != "high":
            has_looked = any(self.same_tree(r) and r["body"]["run_id"] in self.full_deltas and _has_read(r, "delta", family) for r in self.reviews)
            return self._is_small(family) and not has_looked and not self.votes(risk)[0]
        has_blind = self._whole_first_votes() if family == "claude" else self._whole_second_votes("claude")
        return self._is_near(family) and not (has_blind or self.settling_votes(family) or self.is_settled("high"))

    def _is_redesigned(self) -> bool:
        """Whether anybody who looked blindly, the host too, has said since the older of the reviews that delta runs build on began that it
        wants another approach. When it began to look itself does not matter: that review did not know of it. Two of these runs would then
        be all that has seen the new one."""
        since = min((self._started_ns(anchor) for anchor in map(self.blind_anchor, DELTA_EVIDENCE) if anchor), default=0)
        return any(r["body"]["outcome"] == "redesign_required" and r["body"]["mode"] == "blind" and r["created_ns"] > since for r in self.reviews)

    def _is_small(self, family: str | None) -> bool:
        """Whether a delta run of a family can approve a routine change alone: it wrote no part of it, has looked at it blindly, and hardly
        anything was mended since, and nothing that has no lines, be it a picture among the documents. Once a second state was held, or a
        run of any kind has ever wanted a redesign, somebody has to look at the final tree blindly."""
        if family in self.authors or family in self.situation.delta_binaries or not self._is_near(family):
            return False
        if self._rounds() > 1 or any(r["body"]["outcome"] == "redesign_required" for r in self.reviews):
            return False
        return self.situation.delta_spans[family][1] <= SMALL_REWORK

    def _small_delta(self) -> dict | None:
        """The delta run that approves a routine change alone. An author never does, also when nobody else can look: that takes two blind ones."""
        return _best([r for r in self.reviews if self._settles(r, r["body"]["family"]) and self._is_small(r["body"]["family"])])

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

    def is_refused(self) -> bool:
        """Whether Claude refused to look at this very tree."""
        return any(self.same_tree(r) and r["body"]["family"] == "claude" and "refused_by_model" in r["body"]["reasons"] for r in self.reviews)

    def _pair_after_refusal(self) -> tuple | None:
        """The votes when Claude refused to look at this very tree: a blind one of Codex and one of the host, both of the whole change, of two
        families that did not both write it. A delta run stands for neither."""
        if not self.is_refused():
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
            return (first, second) if first and (is_apart or second) else (self._small_delta(), None)
        second = _best(self.second_votes(first["body"]["family"] if first else "claude"))
        return (first, second) if first and second else self._pair_with_delta() or self._pair_after_refusal() or (first, second)

    def is_settled(self, risk: str) -> bool:
        """Whether this very tree has every vote that its risk needs, none of them leaves a gap that nobody let go, and no finding is open."""
        first, second = self.votes(risk)
        is_voted = bool(first and (second or risk != "high")) and not any(map(self.open_gaps, filter(None, (first, second))))
        return is_voted and not self.open_findings()


def _reviewers(situation: Situation) -> dict:
    """{whom one can ask here for a run: the family that it counts for}"""
    usable = {"claude": "claude", "codex": "openai" if situation.codex_enabled else None, "host": situation.host_family}
    return {name: family for name, family in usable.items() if family and not is_revoked(situation.receipts, name)}


def _identities(commits) -> set:
    """All that commits can be told by after an amend or a rebase. A merge has no patch, and its author and date tell nothing of a lane."""
    return {commit[key] for commit in commits if commit["patch_id"] for key in ("sha", "patch_id", "key")}


def _ended_ns(delivered: list) -> int:
    """When the last state that was delivered was there. Each is as old as its first receipt, which is kept here because it comes last: a review
    that is brought in late, a gate or a waiver makes it no younger than what was written meanwhile."""
    first = {r["subject"]["head_tree" if r["subject"]["patch_id"] == "unbound" else "patch_id"]: r["created_ns"] for r in reversed(delivered)}
    return max(first.values(), default=0)


def _said_gaps(body: dict) -> list:
    """Material surfaces a reviewer reported in `not_checked`; noted on verify and still disqualifying for delta votes and closing."""
    return [gap["surface"] for gap in (body["report"] or {}).get("not_checked", []) if gap["material"]]


def gaps_of(body: dict) -> list:
    """What the snapshot could not show as text (unreadable files); reviewer-declared `not_checked` surfaces are noted separately."""
    return ["%s (%s)" % (gap["path"], gap["reason"]) for gap in body["coverage"]["not_checkable"]]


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
    for vote in (v for v in (first, second) if v):
        said = _said_gaps(vote["body"])
        if said:
            yield "not_checked_material: %s (%s)" % ("; ".join(said), vote["id"])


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
        indexed = {entry["id"] for entry in review["body"]["finding_index"]}
        for f in (review["body"]["report"] or {}).get("findings", ()):
            is_here = line.same_tree(review) or (f["file"] and blob(review["subject"], f["file"]) == blob(line.now, f["file"]))
            if is_here and f["id"] in indexed and f["severity"] == "medium":
                found.append("advisory: medium, %s: %s:%d %s" % (f["evidence"], f["file"] or "-", f["line"], f["title"]))
    return list(dict.fromkeys(found))


def _touched(globs, changes: list) -> list:
    """The changed files that one of the globs names, in whatever capitals. A deleted one is among them, and both names of a renamed one."""
    rules = [risk_mod.glob_regex(glob) for glob in globs]
    return [change["path"] for change in changes if any(rule.search(change["path"]) for rule in rules)]


def _architect_triggers(line: Lineage, units: set) -> list:
    """Why the target wants a design for this change. One without production, or of a few lines in a single file, needs none."""
    now, req = line.situation, line.situation.require_architect_for
    is_small = len(now.change_stats) == 1 and not now.change_stats[0].binary and now.change_stats[0].added + now.change_stats[0].deleted <= 10
    if not req or not units or is_small:
        return []
    matched, least = _touched(req.get("paths", ()), line.now["changed"]), req.get("min_modules")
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
        holds = [Hold("architect_missing", "target branch requires an architect design (%s); run `cofleet.py architect --mode upfront` or waive"
                      % "; ".join(triggers))]
    why = ["%d modules" % len(units)] if len(units) >= 3 else [r for r in line.situation.floor[1] if r.split(":")[0] in ARCH_SURFACES]
    return holds, ["design_advised: change touches %s without a linked architect design; consider `cofleet.py architect --mode upfront`" % one
                   for one in why[:1]]


def _stop_the_line_notes(line: Lineage, risk: str) -> list:
    found, limit = list(line.blocking_trees().values()), line.rework_limit()
    if len(found) < 2 or line.is_settled(risk):
        return []
    if len(found) == limit - 1:
        return ["stop_the_line: %d/%d blocking trees; next reaches rework_cap — consider `cofleet.py architect --mode rework`" % (len(found), limit)]
    files = [{finding.get("file") for finding in of_tree} - {None, ""} for of_tree in found]
    signals = [text for text, is_so in (
        ("no progress", len(found[1]) >= len(found[0])), ("same file", files[0] & files[1]),
        ("new critical/high", any(finding.get("severity") in SERIOUS for finding in found[1]))) if is_so]
    if len(found) > 2 or not signals:
        return []
    return ["stop_the_line: 2/%d blocking trees (%s); reconsider approach or run `cofleet.py architect --mode rework`" % (limit, ", ".join(signals))]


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
    """What a run of a gate stands on. Only what the target declares speaks for itself: a run of a gate that was found because the target
    declares none stays an ad hoc one, and counts because it names what was found."""
    return "ad_hoc" if (situation.config_oid or "").startswith("auto:") else "base_config"


def _runs_of(line: Lineage, name: str, gate: dict, same_tree: bool = True) -> list:
    """The runs of a gate as it is declared now, on this very tree, or else those on the other trees of this work."""
    wanted = {"gate_id": name, "authority": gate_authority(line.situation, name), "config_oid": line.situation.config_oid}
    return [r for r in line.all if r["kind"] == "gate" and line.same_tree(r) is same_tree and all(r["body"][key] == value for key, value in wanted.items())
            and r["body"]["argv"] == declared_argv(gate, r["body"]["scope"])]


def _gate_runs(line: Lineage, name: str, gate: dict) -> tuple:
    """(runs on the merge with the target as it is, those on a merge with it as it was at another time, runs on HEAD) of this very tree."""
    runs = _runs_of(line, name, gate)
    # From another merge base the same two trees merge into something else.
    merged = [r for r in runs if r["body"]["scope"] == "merged" and r["subject"]["merge_base"] == line.now["merge_base"]]
    present = [r for r in merged if r["subject"]["target_tip"] == line.now["target_tip"]]
    earlier = [r for r in merged if r["subject"]["target_tip"] != line.now["target_tip"]]
    return present, earlier, [r for r in runs if r["body"]["scope"] == "head"]


def _is_apart(line: Lineage, gate: dict, run: dict) -> bool | None:
    """Whether the present merge differs in the `paths` of a gate from the tree that a run has tested, or None when git cannot tell. Nor can it
    for an excluded run, also when another commit has that very tree."""
    paths = None if run["id"] in line.situation.excluded_runs else line.situation.merge_diffs.get(run["body"]["tested_tree"])
    return None if paths is None else bool(_touched(gate["paths"], [{"path": path} for path in paths]))


def _kept(line: Lineage, gate: dict, runs: list) -> list:
    """Of these runs of a gate with `paths` the latest on a tree that has the same in all of these as the present merge, when it passed there.
    Each tree has a last word of its own, by scope, which settles what was said of it before, also by an excluded run. When one did not pass, the
    gate has to run again, whichever was tested later. Another commit that is known to differ in these has no word. But when the last one that
    was tested is such a one, or one that nobody can compare, no older pass comes back after a revert. None is kept on a broken target."""
    by_tree, tested = {}, [run for run in runs if run["body"]["tested_tree"]]  # a conflict has none, and tested nothing
    for run in tested:
        by_tree.setdefault((run["body"]["scope"], run["body"]["tested_tree"]), []).append(run)
    live = [own for own in by_tree.values() if line.same_tree(own[-1]) or _is_apart(line, gate, own[-1]) is not True]
    if (_armed(line) is not None or any(own[-1]["body"]["outcome"] != "passed" for own in live)
            or not {line.now["target_tip"], line.now["merge_base"]} <= line.situation.merge_diffs.keys()
            or any(not line.same_tree(run) and _is_apart(line, gate, run) is not False for run in tested[-1:])):
        return []
    return max((own for own in live if _is_apart(line, gate, own[-1]) is False), key=lambda own: own[-1]["created_ns"], default=[])


def _deciding(line: Lineage, name: str, gate: dict, risk: str) -> list:
    """The runs of a gate of which the last one decides. Those on the present merge go before all others, and HEAD is that merge as long as the
    target has not moved. After that a gate with `paths` goes by what it has said on earlier merges, by HEAD only when it never ran on one, and
    by other trees of this work only when it never ran on this one and the target declares it. Any other gate keeps a pass on HEAD on routine risk."""
    present, earlier, at_head = _gate_runs(line, name, gate)
    if present or (at_head and line.now["target_tip"] == line.now["merge_base"]):
        return present or at_head
    if "paths" in gate:
        is_new = not _runs_of(line, name, gate)  # a run from another merge base is one on this tree too
        others = _runs_of(line, name, gate, same_tree=False) if is_new and gate_authority(line.situation, name) == "base_config" else []
        return _kept(line, gate, earlier or at_head or others)
    return at_head if risk != "high" and at_head and at_head[-1]["body"]["outcome"] == "passed" else []


def is_judged_on_merge(situation: Situation, name: str) -> bool:
    """Whether a declared gate ran on the merge with the target as it is: from then on only such a run changes what is said of it."""
    return bool(_gate_runs(Lineage(situation), name, situation.gates[name])[0])


def _gate_state(line: Lineage, name: str, gate: dict, risk: str) -> tuple:
    """(what is missing or "", a note or "") for a gate that is needed."""
    own = _deciding(line, name, gate, risk)
    if not own:
        return "the target has moved; run it with --merged" if _gate_runs(line, name, gate)[2] else "it did not run on this tree", ""
    if own[-1]["body"]["outcome"] != "passed":
        return "its last run on the %s tree ended with %s" % (own[-1]["body"]["scope"], own[-1]["body"]["outcome"]), ""
    if not line.same_tree(own[-1]):
        about = name, own[-1]["body"]["tested_tree"][:12], own[-1]["id"]
        return "", "gate_carried: %s passed on tree %s (%s), and nothing in its paths differs here" % about
    failures = sum(1 for run in own if run["body"]["outcome"] != "passed")
    return "", "gate %s passed after %d runs that did not" % (name, failures) if failures else ""


def gate_evidence(situation: Situation, risk: str) -> list:
    """The id of the run that decides for each declared gate that is satisfied. A command that nobody has declared is no evidence, whatever name it
    was run under, nor is a run that a later one or one on the merge has replaced, or a carried one of a gate that nothing asks for here."""
    line = Lineage(situation)
    wanted = set(_gate_scope(line, risk)[0]) - waived_gates(line)
    return [run["id"] for name, gate in situation.gates.items() for run in _deciding(line, name, gate, risk)[-1:]
            if run["body"]["outcome"] == "passed" and (line.same_tree(run) or name in wanted)]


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


def _needed(situation: Situation, risk: str, paths=None) -> dict:
    """The gates that a change of this risk has to pass: when `paths` are given only those that are for one of these, and else every one."""
    files = None if paths is None else [{"path": path} for path in paths]
    return {name: gate for name, gate in situation.gates.items() if (gate["required_for"] == "all" or risk == "high")
            and (files is None or "paths" not in gate or _touched(gate["paths"], files))}


def _nothing_tests_it(situation: Situation) -> str:
    """Why a change of high risk has no matching gate (emitted as a note rather than a hold)."""
    if situation.gates:
        return "no_base_gates: no changed file is in the `paths` of a declared gate (%s)" % ", ".join(situation.gates)
    return "no_base_gates: the target branch declares no gate and its files speak for none, so nothing was tested"


def _gate_scope(line: Lineage, risk: str) -> tuple:
    """(the gates that are wanted, the names of those that nothing asks for, the gates that test the change itself or None when nobody can tell).
    One with `paths` is wanted when the merge differs in these from where the change began, or from the target as it is. It tests the change
    itself only by the latter: what else the target did there is no reason to take the change for tested. Every gate is wanted when git cannot
    tell what the merge is, as for a conflict, or when the target is marked as broken, waived or not."""
    now, every, tip, base = line.situation, _needed(line.situation, risk), line.now["target_tip"], line.now["merge_base"]
    if _armed(line) is not None:
        return every, [], every
    own = [row["path"] for row in line.now["changed"]]
    there, since = (own, own) if tip == base else (now.merge_diffs.get(tip), now.merge_diffs.get(base))
    if there is None or since is None:
        return every, [], _needed(now, risk, ()) or None
    needed = _needed(now, risk, [*there, *since])
    return needed, [name for name in every if name not in needed], _needed(now, risk, there)


def _gates(line: Lineage, risk: str) -> tuple:
    """([Hold], notes) of the gates that the target branch declares, or advisory notes for auto-discovered gates."""
    waived, (needed, idle, covered) = waived_gates(line), _gate_scope(line, risk)
    notes = ["gates_out_of_scope: no changed file is in the `paths` of %s, so nothing asks for it here" % ", ".join(idle)] if idle else []
    states = {name: _gate_state(line, name, gate, risk) for name, gate in needed.items() if name not in waived}
    missing = {name: state[0] for name, state in states.items() if state[0]}
    if risk == "high" and not covered and (covered is not None or not missing):
        notes.append(_nothing_tests_it(line.situation))
    if (line.situation.config_oid or "").startswith("auto:"):
        notes += ["auto_gate_advisory: %s: %s (add .cofleet.json to enforce)" % pair for pair in missing.items()]
        return [], notes + [note for _, note in states.values() if note]
    holds = [Hold("gates_missing", "; ".join("%s: %s" % pair for pair in missing.items()), tuple(missing))] if missing else []
    return holds, notes + [note for _, note in states.values() if note]


def _source_notes(situation: Situation) -> list:
    """Where the gates come from when the target declares none. Always said, so that nobody takes them for ones that somebody chose."""
    if not situation.gates:
        return ["no_gates_declared"]
    if (situation.config_oid or "").startswith("auto:"):
        return ["gates_discovered: %s, from the files of the target, because it declares no gate" % ", ".join(situation.gates)]
    return []


def _armed(line: Lineage) -> dict | None:
    """The receipt that marked the target as broken, as long as that stands. `_alarm` is the same, unless the user has let it go."""
    entries = [r for r in line.situation.receipts if r["kind"] == "main_broken" and r["body"]["target_ref"] == line.now["target_ref"]]
    return entries[-1] if entries and entries[-1]["body"]["action"] == "armed" else None


def _alarm(line: Lineage) -> dict | None:
    armed = _armed(line)
    return armed if armed and not line.waived("main_broken", armed["created_ns"]) else None


def _unproven(line: Lineage, risk: str, since: int) -> list:
    """The needed gates whose last run on the merge with the target as it is did not pass, or began to count before the target broke."""
    last = {name: _gate_runs(line, name, gate)[0][-1:] for name, gate in _needed(line.situation, risk).items()}
    return [name for name, runs in last.items() if not runs or runs[0]["body"]["outcome"] != "passed" or runs[0]["created_ns"] <= since]


def _is_repair(line: Lineage, risk: str, alarm: dict) -> bool:
    """Whether a change mends the broken target: every gate that it needs has passed on the merge of both. Without a gate nothing tells."""
    return bool(_needed(line.situation, risk)) and not _unproven(line, risk, alarm["created_ns"])


def _main_broken(line: Lineage, risk: str):
    alarm = _alarm(line)
    if alarm and not _is_repair(line, risk, alarm):
        yield Hold("main_broken", "%s is marked as broken: %s; only a change whose gates pass on the merge with it may go (`cofleet.py gate "
                                  "--merged`)" % (line.now["target_ref"], alarm["body"]["reason"]))


def _repair_notes(line: Lineage, risk: str) -> list:
    alarm = _alarm(line)
    is_repair = alarm is not None and _is_repair(line, risk, alarm)
    return ["main_broken_repair: %s is marked as broken, and the gates pass on the merge with it" % line.now["target_ref"]] if is_repair else []


def rework_hold(line: Lineage, risk: str):
    trees, limit = line.blocking_trees(), line.rework_limit()
    if len(trees) >= limit and not line.is_settled(risk):
        way = ("a design by `cofleet.py architect --mode rework` lifts the limit by %d" % LIFT if line.can_lift()
               else "no further design for a rework lifts the limit, so the user has to decide")
        yield Hold("rework_cap", "%d states of this work ended with blocking findings; think about the approach, not the next fix: %s" % (len(trees), way))


def _run_cap(line: Lineage):
    """What the host reviews costs nothing here, and what a passing failure of the backend ended, or a model refused, has no result. None of
    these uses up the cap, or the work would run into it before it had its rounds. All runs together have a ceiling of their own. The runs of
    a merged lane count for neither: that lane had a cap itself."""
    own = [run for run in line.started if not line._is_merged_sublane(run)]
    failed = {r["body"]["run_id"] for r in line.situation.receipts if r["kind"] == "review" and ("refused_by_model" in r["body"]["reasons"] or (
              r["body"]["outcome"] == "backend_failed" and TRANSIENT.intersection(r["body"]["reasons"])))}
    billable = sum(1 for run in own if run["body"]["source"] == "cli" and run["id"] not in failed)
    cap, more = line.situation.run_cap, line.raises("run_cap")
    if billable >= cap + more:
        yield Hold("run_cap", "%d runs of the CLI were started for this work, which is the cap" % billable)
    elif len(own) >= TOTAL_RUNS * cap + more:
        yield Hold("run_cap", "%d runs of every kind were started for this work, which is the ceiling for all together" % len(own))


def _corrupt(situation: Situation):
    if situation.corrupt:
        yield Hold("corrupt_receipt", "nobody knows what these receipts held: %s" % "; ".join(situation.corrupt))


def _waits_for(line: Lineage) -> list:
    return [run["id"] for run in line.started if line.situation.states.get(run["id"]) == "running"]


def base_warning(situation: Situation) -> str:
    """What is said when a branch that goes to another one is looked at against the default target, or ""."""
    if not situation.recorded_target:
        return ""
    return ("base_ref_mismatch: the last receipt of this branch is about %s, and this is about %s; pass --base %s, or findings and runs of what it "
            "stands on count as its own" % (situation.recorded_target, situation.subject["target_ref"], situation.recorded_target))


def _base_notes(situation: Situation) -> list:
    return list(filter(None, [base_warning(situation)]))


def evaluate(situation: Situation) -> Verdict:
    """Everything that still holds the change, all at once."""
    line = Lineage(situation)
    risk, reasons = line.risk()
    holds, waits, findings = list(_corrupt(situation)), _waits_for(line), line.open_findings()
    if waits:
        holds.append(Hold("active_review_in_flight", "these runs have not ended yet: %s" % ", ".join(waits), tuple(waits)))
    holds.extend(_main_broken(line, risk))
    if findings:
        texts = ["%s %s %s:%d %s" % (uid, f["severity"], f["file"] or "-", f["line"], f["title"]) for uid, f, _ in findings]
        holds.append(Hold("open_blocking", "; ".join(texts), tuple(uid for uid, _, _ in findings)))
    gate_holds, gate_notes = _gates(line, risk)
    arch_holds, arch_notes = _architect_check(line)
    holds += [*_review_holds(line, risk), *gate_holds, *rework_hold(line, risk), *arch_holds]
    notes = _base_notes(situation) + list(_notes_on_votes(line, risk)) + gate_notes + _repair_notes(line, risk)
    notes += ["disputed: every finding of review %s was withdrawn on this very tree, so it counts as an approval" % r["id"]
              for r in line.reviews if line.same_tree(r) and r["body"]["mode"] == "blind" and line.is_cleared(r)]
    notes += ["dispute_session_only: %s withdrawn by author family (%s) because no non-author reviewer was available" % (uid, who)
              for uid, _, review in line.closed_findings()
              for who in (session_only_dispute(uid, review, situation.receipts, line.authors, line.now, line.reachable, situation.file_blobs),) if who]
    notes += ["run %s ended without a result and still counts" % r["id"] for r in line.started
              if situation.states.get(r["id"]) == "abandoned" and not line._is_merged_sublane(r)]
    notes += ["waived by the user: %s (%s)" % (w["body"]["hold"], w["body"]["reason"]) for w in line.waivers if line.same_tree(w)]
    notes += _model_notes(line, risk) + arch_notes + _stop_the_line_notes(line, risk) + oversized_notes(situation)
    if situation.non_default_target:
        notes.append("target_ref %s is not origin default branch (%s)" % (line.now["target_ref"], situation.non_default_target))
    return Verdict(risk, reasons, holds, notes + _advisory_notes(line) + _source_notes(situation))


def missing_gates(situation: Situation) -> tuple:
    """The declared gates that still hold the change. None that was waived."""
    return next((hold.items for hold in evaluate(situation).holds if hold.code == "gates_missing"), ())


def advisory_gates(situation: Situation) -> tuple:
    """Auto-discovered gates that match this change and have not yet passed or been waived, for explicit `cofleet.py gate` runs."""
    if not (situation.config_oid or "").startswith("auto:"):
        return ()
    line = Lineage(situation)
    risk = line.risk()[0]
    waived, needed = waived_gates(line), _gate_scope(line, risk)[0]
    return tuple(name for name, gate in needed.items() if name not in waived and _gate_state(line, name, gate, risk)[0])


def gates_for_repair(situation: Situation) -> tuple:
    """The needed gates that have not passed on the merge since the target was marked as broken, also when they passed on HEAD."""
    line = Lineage(situation)
    alarm = _alarm(line)
    return tuple(_unproven(line, line.risk()[0], alarm["created_ns"])) if alarm else ()


def waivable(situation: Situation) -> dict:
    """{code: items} of everything that the user could let go now, also of what holds no delivery but the next run."""
    line = Lineage(situation)
    found = {hold.code: hold.items for hold in (*evaluate(situation).holds, *_run_cap(line)) if hold.code in WAIVABLE}
    return dict(found, risk_floor=()) if line.floor() == "high" else found


def _can_dispute(uid: str, finding: dict, review: dict, situation: Situation) -> bool:
    """Whether an open finding is standing on this tree (same code as when raised, or left open here) and not from redesign_required."""
    if review["body"]["outcome"] == "redesign_required":
        return False
    if is_same_spot(finding["file"], review["subject"], situation.subject, situation.file_blobs):
        return True
    return any(word == "open" for word, _ in said_here(uid, review, situation.receipts, situation.subject).values())


def _dispute_targets(line: Lineage, situation: Situation, source: str, backend: str | None) -> list:
    """What a dispute is about, parted as the plan does it: one that a normal delta run can close goes there, unless it is all that is left."""
    asked = line.disputed("host" if source == "host" else backend or "")
    rows = [row for row in line.routed() if _can_dispute(row[0], row[1], row[2], situation)]
    standing = [row for row in rows if not row[4]] or rows
    found = [row[:3] for row in standing if row[0] not in asked]
    if not found:
        raise SwarmError("nothing_to_recheck", "no finding is open that this reviewer can dispute on this tree; "
                         "mend what is left, run a normal --delta, or leave it to the user")
    return found


def to_recheck(situation: Situation, source: str, backend: str | None = None, is_dispute: bool = False) -> list:
    """What a delta run of a source has to settle: all that is open, for one that may not close a finding by itself may do so with another. Raises
    when it could settle nothing. On high risk two families may each need such a run for a vote, and the first of them closes all that was
    open: the other one is then asked about the same findings. A dispute needs no other code, but each reviewer is asked only once on a tree."""
    line = Lineage(situation)
    found = _dispute_targets(line, situation, source, backend) if is_dispute else line.open_findings()
    if not is_dispute and not found and source == "cli" and line.awaits_delta(BACKEND_FAMILY.get(backend)):
        found = line.closed_findings()
    if not is_dispute and not any(changed(review["subject"], situation.subject) for _, _, review in found):
        raise SwarmError("nothing_to_recheck", "no finding is open that a %s run could close: %s"
                         % (source, "the code is the same as when it was found; when a finding is wrong, dispute it with --delta --dispute and "
                            "--attach <rebuttal.md>" if found else "there is none"))
    keys = ("severity", "file", "line", "title", "counterexample", "fix_guidance")
    return [dict({key: f.get(key, "") for key in keys}, uid=uid, found_at=review["subject"]["head_sha"]) for uid, f, review in found]


def _limits(line: Lineage, risk: str, is_dispute: bool):
    """What refuses one more run. A dispute is no further round of rework, and may show that there were fewer."""
    if not is_dispute:
        yield from rework_hold(line, risk)
    yield from _run_cap(line)


def prelaunch(situation: Situation, source: str, backend: str | None = None, mode: str = "blind", is_dispute: bool = False) -> str:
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
    for hold in _limits(line, risk, is_dispute):
        raise SwarmError(hold.code, hold.text)
    settled = [*line.second_votes("claude"), *line.settling_votes("openai"), *line.waived("second_family_missing")]
    has_second = situation.host_family not in (None, "claude") or (situation.codex_enabled and not line.is_codex_revoked) or backend == "codex"
    if risk == "high" and source == "cli" and not settled and not has_second:
        raise SwarmError("independent_reviewer_unavailable", "this change of high risk needs a second family of models, and the host "
                         "is off or of the same family; nothing was spent")
    return risk


# What can be done next


class _Plan:
    """The next steps for a change, by the same receipts and rules as its holds. Whatever can go on side by side stands side by side, and no
    step is named that would be refused. It releases nothing: only the exit code 0 of `verify` does."""

    def __init__(self, situation: Situation, found: Verdict):
        self.now, self.line, self.risk = situation, Lineage(situation), found.risk
        self.codes = {hold.code: hold for hold in found.holds}
        self.is_capped, self.is_moving = bool(list(_run_cap(self.line))), False  # is_moving: the next step makes another state of the code
        self.base = " --base " + shlex.quote(situation.subject["target_ref"]) if situation.non_default_target is not None else ""
        self.risk_flag = " --risk high" if situation.declared == "high" and self.line.floor() != "high" else ""
        self.reviewers, waits = self.line.reviewers, set(_waits_for(self.line))
        self.asked = {(run["body"]["backend"], run["body"].get("mode", "blind"))
                      for run in self.line.started if run["id"] in waits and self.line.same_tree(run)}
        self.actions: list = []

    def add(self, action: str, **more) -> None:
        self.actions.append(dict({"action": action}, **{key: value for key, value in more.items() if value not in (None, "", [], ())}))

    def escalate(self, reason: str, why: str, **more) -> None:
        if not any(one.get("reason") == reason for one in self.actions):
            self.add("escalate_human", reason=reason, why=why, **more)

    def ask(self, action: str, reviewer: str, mode: str, **more) -> None:
        """A run of a reviewer, unless one of its kind goes on or stands here already, or the cap would refuse it."""
        if (reviewer, mode) in self.asked:
            return
        if self.is_capped:
            self.escalate("run_cap", next(_run_cap(self.line)).text)
            return
        self.asked.add((reviewer, mode))
        words = ["--author " + family for family in sorted(self.line.authors)] or ["--author <family>"]
        words += ["--export-view" if reviewer == "host" else "--backend " + reviewer] + (["--delta"] if mode == "delta" else [])
        words += ["--dispute --attach <rebuttal.md>"] if action == "run_dispute_round" else []
        self.add(action, reviewer=reviewer, mode=mode, command="review " + " ".join(words) + self.risk_flag + self.base, **more)

    # The findings

    def _others_wanted(self, finding: dict, own: str, votes: dict, is_heard: bool) -> int:
        """How many others a dispute still takes, beside the family that raised the finding when that one is heard."""
        is_serious = finding["severity"] in SERIOUS
        agreed = sum(1 for family, word in votes.items() if word == "withdrawn" and family not in {own, "other", *self.line.authors})
        beside, alone = (1, 2) if is_serious else (0, 1)
        return max(0, (beside if is_heard else alone) - agreed)

    def _disputers(self, uid: str, finding: dict, review: dict, said: dict) -> list:
        """Who to ask whether a finding is one at all: just as many as that takes, and nobody when it cannot be settled so any more."""
        own, votes = review["body"]["family"], {family: word for family, (word, is_dispute) in said.items() if is_dispute}
        if not _can_dispute(uid, finding, review, self.now) or (finding["severity"] in SERIOUS and "open" in votes.values()):
            return []
        free = {name: family for name, family in self.reviewers.items() if family not in votes and uid not in self.line.disputed(name)}
        raiser = [name for name, family in free.items() if family == own][:1]
        others = [name for name, family in free.items() if family not in {own, *self.line.authors}]
        wanted = self._others_wanted(finding, own, votes, bool(raiser) or votes.get(own) == "withdrawn")
        if wanted <= len(others):
            return raiser + others[:wanted]
        if finding["severity"] not in SERIOUS and not (self.line.reachable - {own, *self.line.authors}):
            fallback = [name for name, family in free.items() if family != own]
            return raiser + fallback[:wanted] if wanted <= len(fallback) else []
        return []

    def _doubts(self, finding: dict, review: dict, said: dict) -> set:
        """Why a finding should be disputed now, and not patched for once more: it is about a file that the change leaves alone, or a patch
        for the same place did not do."""
        file, here = finding["file"], {change["path"] for change in self.line.now["changed"]}
        is_left_open = changed(review["subject"], self.line.now) and any(word == "open" for word, _ in said.values())
        is_again = any(tree != review["subject"]["head_tree"] and other["file"] == file and at < review["created_ns"]
                       for tree, other, at in self.line._blocks())
        return ({"out_of_scope"} if file and file not in here else set()) | ({"repeated"} if is_left_open or (file and is_again) else set())

    def about_findings(self) -> None:
        """What is open goes to who can settle it, when its code has changed since. The rest is mended, or disputed when it is wrong."""
        again, standing = {}, []
        for uid, finding, review, said, names in self.line.routed():
            standing += [] if names else [(uid, finding, review, said)]
            for name in names:
                again.setdefault(name, []).append(uid)
        for name, uids in again.items() if "rework_cap" not in self.codes else ():
            self.ask("run_delta", name, "delta", findings=uids)
        self._about_standing(standing)

    def _redesign_open(self) -> list:
        """Open blocking findings from a `redesign_required` review with no newer rework design of this branch."""
        reworked = max(self.line._own_reworks(), default=0)
        return [uid for uid, _, rev in self.line.open_findings() if rev["body"]["outcome"] == "redesign_required" and rev["created_ns"] > reworked]

    def _about_standing(self, standing: list) -> None:
        redesign = set(self._redesign_open())
        self.is_moving = bool(standing)
        fix = [] if redesign or "rework_cap" in self.codes else [row[0] for row in standing]
        disputes, doubts, split = {}, set(), []
        for uid, finding, review, said in standing:
            names = self._disputers(uid, finding, review, said)
            doubts |= self._doubts(finding, review, said) if names else set()
            split += [uid] if not names and {("open", True), ("withdrawn", True)} <= set(said.values()) else []
            for name in names:
                disputes.setdefault(name, []).append(uid)
        if fix:
            self.add("fix_findings", findings=fix)
        for name, uids in disputes.items():
            self.ask("run_dispute_round", name, "delta", findings=uids, early_stop=sorted(doubts), optional=None if doubts else True)
        if doubts:  # then the dispute comes first
            self.actions.sort(key=lambda one: one["action"] == "fix_findings")
        if split:
            self.escalate("dispute_impasse", "the reviewers do not agree whether these are findings at all", findings=split, optional=True if fix else None)

    def about_rework(self) -> None:
        call, hold, redesign = "architect --mode rework --prompt <brief.md>" + self.base, self.codes.get("rework_cap"), self._redesign_open()
        if hold and not self.line.can_lift():
            self.escalate("rework_cap", hold.text)
        elif redesign:
            self.add("stop_the_line_rework", findings=redesign, command=call, why="redesign_required: stop local patching and redesign")
        elif hold:
            self.add("stop_the_line_rework", command=call, why=hold.text)
        elif _stop_the_line_notes(self.line, self.risk):
            self.add("stop_the_line_rework", command=call, optional=True)

    # The votes

    def _mode(self, reviewer: str) -> str:
        """Whether a delta run of a reviewer would give the vote that is missing, which costs less than one more blind run."""
        line, family = self.line, self.reviewers[reviewer]
        if reviewer == "host" or not line.awaits_delta(family):
            return "blind"
        is_late = line._is_redesigned() or len(line.blocking_trees()) > 1  # then one of the CLI has to look at the final tree blindly
        is_paired = ("codex" in self.reviewers or not is_late) if reviewer == "claude" else bool(line._whole_first_votes())
        is_any = any(changed(review["subject"], line.now) for _, _, review in [*line.open_findings(), *line.closed_findings()])
        return "delta" if (is_paired or self.risk != "high") and is_any else "blind"

    def _for_high(self) -> list:
        """Claude Code for the first vote, and for the second one a family that did not write the change, as long as there is such a one."""
        others = [name for name, family in self.reviewers.items() if family != "claude"]
        if self.line.is_refused():
            voted = {vote["body"]["family"] for vote in self.line.approvals()}
            return [name for name in others if self.reviewers[name] not in voted] if len(others) > 1 else []
        if "second_family_missing" in self.codes and not others:
            return []
        apart = [name for name in others if self.reviewers[name] not in self.line.authors] or others
        first = ["claude"] if "review_missing" in self.codes and "claude" in self.reviewers else []
        return first + (apart[:1] if "second_family_missing" in self.codes else [])

    def _for_routine(self) -> list:
        """One that did not write the change, or two families when nobody else can look. First comes whoever can do it by a delta run, and of these
        who has to settle a finding by one anyway."""
        can = {name: family for name, family in self.reviewers.items() if name != "claude" or not self.line.is_refused()}
        apart = [name for name, family in can.items() if family not in self.line.authors]
        small = sorted((name for name in apart if self._mode(name) == "delta"), key=lambda name: (name, "delta") not in self.asked)
        seen = {vote["body"]["family"] for vote in self.line.first_votes("routine")}
        return (small or apart)[:1] or [name for name, family in can.items() if family not in seen][:2 - len(seen)]

    def about_votes(self) -> None:
        missing = {"review_missing", "partial_review", "second_family_missing"}.intersection(self.codes)
        if not missing or self.is_moving or "rework_cap" in self.codes:
            return
        names = self._for_high() if self.risk == "high" else self._for_routine()
        for name in names:
            self.ask("run_review", name, self._mode(name))
        if not names:
            self.escalate("independent_reviewer_unavailable", "nobody can be asked here for the vote that is missing: %s" % ", ".join(sorted(missing)))

    # The rest

    def _is_merged_gate(self) -> bool:
        """Whether gates run on the merge now. What stops for a failed gate and what runs the next one both go by this, so they never part."""
        return "main_broken" in self.codes or self.line.now["target_tip"] != self.line.now["merge_base"]

    def _gate_outcome(self, name: str) -> str | None:
        present, _, at_head = _gate_runs(self.line, name, self.now.gates[name])
        own = present if self._is_merged_gate() else present or at_head
        return own[-1]["body"]["outcome"] if own else None

    def _needed_gates(self) -> tuple:
        hold, is_broken = self.codes.get("gates_missing"), "main_broken" in self.codes
        names = list(dict.fromkeys([*(hold.items if hold and "*" not in hold.items else ()), *(gates_for_repair(self.now) if is_broken else ())]))
        return hold, names

    def about_gate_stops(self) -> None:
        """Check before votes/gates whether a gate conflicted or deterministically failed on this tree, since fixing it replaces the tree."""
        hold, names = self._needed_gates()
        if self.is_moving or not names:
            return
        by_state = {name: self._gate_outcome(name) for name in names}
        conflicts = [name for name, state in by_state.items() if state == "conflict"]
        failed = [name for name, state in by_state.items() if state in ("failed", "mutated", "spawn_failed")]
        if conflicts:
            self.add("resolve_conflict", gates=conflicts, why="gate merge conflict against target; rebase or merge before rerunning")
        if failed:
            self.add("fix_gate", gates=failed, why=hold.text if hold else "gate failed on this tree")
        if conflicts or failed:
            self.is_moving = True

    def _emit_gates(self, to_run: list, is_merged: bool, hold: Hold | None) -> None:
        why = hold.text if hold else None
        if self.risk_flag:
            for name in to_run:
                merged = is_merged or is_judged_on_merge(self.now, name)
                self.add("run_gate", gates=[name], merged=True if merged else None, why=why,
                         command="gate --id " + shlex.quote(name) + (" --merged" if merged else "") + self.base)
        elif to_run:
            self.add("run_gate", gates=to_run, merged=True if is_merged else None, why=why,
                     command="gate" + (" --merged" if is_merged else "") + self.base)

    def about_gates(self) -> None:
        hold, names = self._needed_gates()
        if names and not self.is_moving:
            self._emit_gates(names, self._is_merged_gate(), hold)

    def about_design(self) -> None:
        design, gaps = self.codes.get("architect_missing"), self.codes.get("coverage_gap")
        if design:
            self.add("run_architect", command="architect --mode upfront --prompt <brief.md>" + self.base, why=design.text)
        if gaps:
            self.add("inspect_coverage_gap", gaps=list(gaps.items), why=gaps.text)

    def made(self) -> list:
        corrupt, waits, broken = (self.codes.get(code) for code in ("corrupt_receipt", "active_review_in_flight", "main_broken"))
        if corrupt:  # nobody knows what else holds
            self.add("inspect_corrupt_receipt", why=corrupt.text)
            return self.actions
        if self.now.recorded_target:
            other = self.now.recorded_target
            self.add("check_base_ref", base=other, command="verify --base " + shlex.quote(other), why=base_warning(self.now))
        if not self.codes:
            self.add("ready_to_ship")
            return self.actions
        if waits:
            self.add("wait_active_run", runs=list(waits.items))
        if broken:
            self.add("resolve_main_broken", why=broken.text)
        for about in (self.about_findings, self.about_rework, self.about_gate_stops, self.about_votes, self.about_gates, self.about_design):
            about()
        if all(one["action"] == "check_base_ref" or one.get("optional") for one in self.actions):
            first = next(iter(self.codes.values()))
            self.escalate(first.code, first.text)
        return self.actions


def next_actions(situation: Situation, found: Verdict | None = None) -> list:
    """Every step that can be taken now for a change, as [{"action": name, ...}]. It follows from `evaluate` alone, so whoever has forgotten
    where they were asks again and goes on from there."""
    return _Plan(situation, found or evaluate(situation)).made()


def action_text(action: dict) -> str:
    """A step for people: what to do, about what, and the call that does it."""
    about = [action[key] for key in ("reviewer", "mode", "reason", "base") if key in action] + list(action.get("early_stop", ()))
    about += ["optional"] if action.get("optional") else []
    things = [thing for key in ("findings", "gates", "runs") for thing in action.get(key, ())]
    text = action["action"] + (" (%s)" % ", ".join(about) if about else "") + (": " + ", ".join(things) if things else "")
    return text + (" -> cofleet.py " + action["command"] if "command" in action else "")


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
