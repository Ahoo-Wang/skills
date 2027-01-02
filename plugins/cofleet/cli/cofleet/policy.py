from __future__ import annotations
# Whether a change may be delivered, by its receipts alone. Pure: no clock, no disk and no git, so every rule is a table in
# a test. The holds stand in the order in which somebody has to deal with them.

import re
import shlex
from dataclasses import dataclass, field

from cofleet import risk as risk_mod
from cofleet.base import SwarmError
from cofleet.receipts import (
    DISPUTE_PROMPT, FAILED, FINAL_RULES, SERIOUS, Word, _word_on, blocking, changed, is_closed, is_legacy_medium_only, is_same_spot, is_taken_back, is_unsound, last_word, relates, said_here,
)
from cofleet.risk import highest

REWORK_LIMIT = 4
LIFT, MAX_LIFTS = 2, 2  # by how many blocking trees a design for a rework lifts that limit by itself, and how often
REWORK_GUIDE = "guide/rework.md"  # in input_sha256 of an architect run with --mode rework
TOTAL_RUNS = 3  # times the cap, for runs of every kind: also what costs nothing must not go on for ever
OVERSIZED_LINES, OVERSIZED_FILES = 1500, 25
ARCH_SURFACES = frozenset(("surface", "security", "plugin", "infra"))
TRANSIENT = frozenset(("api_error", "rate_limited"))
WAIVABLE = frozenset((
    "open_blocking", "partial_review", "review_missing", "second_family_missing", "coverage_gap", "rework_cap", "run_cap", "risk_floor",
    "architect_missing",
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
    run_cap: int = 16
    host_family: str | None = "gemini"  # None when the host does not review
    codex_enabled: bool = False  # False when the settings say that Codex does not review, or it is not here
    worktree_id: str = ""  # of the worktree with this change, as an `implement` run there names it
    delivered_ids: frozenset = frozenset()  # receipts of work that the target has already
    landed_ns: dict = field(default_factory=dict)  # path: when the last receipt was written about landed work with it, for runs without a link
    impl_links: list = field(default_factory=list)  # external impl-links/*.json records: for which branch an `implement` run wrote
    require_architect_for: dict | None = None  # optional target-branch policy from .cofleet.json
    design_links: list = field(default_factory=list)  # external design-links/*.json records
    design_cutoff: int = 0  # when the last receipt was written about work of this branch that the target has by now
    change_stats: list = field(default_factory=list)  # list[risk.Change] with exact line counts when available
    new_modules: frozenset = frozenset()  # newly added production units when require_architect_for.new_module is set
    non_default_target: str | None = None  # origin default ref name when target_ref differs from it
    recorded_target: str | None = None  # where the last receipt of this branch says that it goes, when that is another branch than this one
    merged_commits: frozenset = frozenset()  # those of the change that came in by a merge, as those of a lane do
    file_blobs: dict = field(default_factory=dict)  # (head_tree, path): (oid, mode) | None for files outside a change


@dataclass(frozen=True)
class Hold:
    code: str
    text: str
    items: tuple = ()  # finding uids, run ids or gaps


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
        """What a vote on this very tree leaves open: a look at another one is no word on what could be read here. A waiver is about the gaps
        that the user was shown, and not about those of an approval that came after it."""
        waivers, gaps = self.waived("coverage_gap", vote["created_ns"]), gaps_of(vote["body"]) if self.same_tree(vote) else []
        return [gap for gap in gaps if not any(_lets_go(waiver["body"].get("gaps"), vote["id"], gap) for waiver in waivers)]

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
        """Who has to look again at a finding whose code has changed: Claude alone at a `high` one, unless it refused this tree. Else they who
        raised it, or as many others as may close it together."""
        free = {name: family for name, family in self.reviewers.items() if family not in said and (name != "claude" or not self.is_refused())}
        if "claude" in free and finding["severity"] == "high":
            return ["claude"]
        own = review["body"]["family"]
        raiser = [name for name, family in free.items() if family == own]
        others = [name for name, family in free.items() if family not in {own, *self.authors}]
        wanted = 2 - len(set(said) - {own, "other", *self.authors})
        return raiser[:1] or (others[:wanted] if 0 < wanted <= len(others) else [])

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
        """Whether all that a review of this very tree holds against it was let go by the user or withdrawn here in a dispute, so it counts as an
        approval: what it found, and what it left open of older findings. That another run calls one of these `fixed` is no such answer."""
        raised, now, let_go = {uid: one for one in self.reviews for uid, _ in blocking(one)}, self.situation, self._let_go()
        said = (review["body"]["report"] or {}).get("prior_dispositions", ())
        found = [uid for uid, _ in blocking(review)] + [entry["uid"] for entry in said if entry["status"] == "open"]
        if not (self.same_tree(review) and review["body"]["outcome"] == "changes_requested" and found):
            return False
        return all(uid in let_go or (uid in raised and raised[uid]["body"]["outcome"] != "redesign_required" and is_taken_back(
            uid, raised[uid], now.receipts, self.authors, self.reachable, now.file_blobs, self.now)) for uid in found)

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

    def _own_reworks(self) -> list:
        """Timestamps of successful rework designs made for this branch itself (not merged sub-lanes)."""
        return [r["created_ns"] for r in self.all if r["kind"] == "architect" and r["body"]["outcome"] == "ok"
                and not self._is_merged_sublane(r) and REWORK_GUIDE in (r["body"].get("input_sha256") or ())]

    def _designed(self) -> set:
        """After how many blocking trees there was a design for a rework each time, none of them being no reason for one."""
        began = {tree: at for tree, _, at in reversed(self._blocks())}  # the first time that each was held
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

    def second_votes(self, family: str) -> list:
        """Blind approvals of another named family than the one of the first vote."""
        return self._apart([r for r in self.approvals() if r["body"]["family"] in NAMED - {family} and self._is_wanted(r)], family)

    def looks(self) -> list:
        """One blind look of each non-Claude family at another tree: must cover >= 1 file and every currently risky live path."""
        risky = {reason.partition(": ")[2] for reason in self.situation.floor[1]}.intersection(change["path"] for change in self.now["changed"])
        gone = {c["path"] for c in self.now["changed"] if c["status"] == "D"}
        found = [look for look in map(self.blind_anchor, sorted(NAMED - {"claude"})) if look and not self.same_tree(look) and look["body"]["coverage"]["covered"] > 0
                 and risky <= {c["path"] for c in look["subject"]["changed"] if c["status"] != "D" or c["path"] in gone} - {g["path"] for g in look["body"]["coverage"]["not_checkable"]}
                 and (look["body"]["outcome"] == "approved" or any(entry["blocking"] for entry in look["body"]["finding_index"]))]
        return self._apart(found, "claude")

    def blind_anchor(self, family: str | None) -> dict | None:
        """The latest blind review with a family, of whatever state of this work but not of a merged lane, when what comes later may build on
        it. There is none when that one began from another merge base, or when any run wanted a redesign of its very tree or since it began: an
        older one that would fit does not know what it has seen."""
        blind = [r for r in self.reviews if _has_read(r, "blind", family) and not self._is_merged_sublane(r)]
        last = max(blind, key=self._started_ns, default=None)
        if not last or not self._is_whole(last) or not self._is_wanted(last):
            return None
        is_void = any(r["body"]["outcome"] == "redesign_required" and (
                      r["created_ns"] > self._started_ns(last) or r["subject"]["head_tree"] == last["subject"]["head_tree"]) for r in self.reviews)
        return None if is_void else last

    def builds_on(self, family: str | None) -> dict | None:
        """The blind review that a delta run of a family goes by: its own. On routine risk that is none for who wrote the change, but there a run
        of Claude may stand on the look of a family that did not."""
        is_high = self.risk()[0] == "high"
        own = self.blind_anchor(family) if is_high or family not in self.authors else None
        if own or is_high or family != "claude":
            return own
        return _best([look for look in self.looks() if look["body"]["family"] not in self.authors])

    def _full_deltas_here(self, family: str | None) -> list:
        """The delta runs of a family that came to a verdict on all of this very tree. The first of them is its one try for a vote here."""
        return [r for r in self.reviews if self.same_tree(r) and r["body"]["run_id"] in self.full_deltas and _has_read(r, "delta", family)]

    def _settles(self, review: dict, family: str) -> bool:
        """Whether a delta run of a family approves this very tree, and all of the change, without a gap. No waiver of a gap stands in for that, and
        neither does a run that was only asked about the old findings, or a second try. The blind review that it builds on had ended before it
        began: a later one is not what this run had to go by. How much has changed since plays no part."""
        body, anchor = review["body"], self.builds_on(family)
        is_first = not any((self._started_ns(r), r["id"]) < (self._started_ns(review), review["id"]) for r in self._full_deltas_here(family))
        is_clean = (_has_read(review, "delta", family) and (body["outcome"] == "approved" or self.is_waived_clear(review))
                    and body["observed_model"] is not None and not gaps_of(body) and not _said_gaps(body))
        is_full = body["run_id"] in self.full_deltas and self._is_whole(review) and self.same_tree(review)
        is_built = anchor is not None and self._started_ns(review) >= anchor["created_ns"]
        return is_first and is_clean and is_full and is_built and self._started_ns(review) > self._rework_ns() and self._is_wanted(review)

    def settling_votes(self, family: str | None) -> list:
        """The delta runs of a family that can be a vote. On high risk that is the first one alone, for the look of another family stands."""
        return [review for review in self.reviews if self._settles(review, family)]

    def awaits_delta(self, family: str | None) -> bool:
        """Whether a delta run of a family could give a vote that this tree does not have yet, also when nothing is open any more, or never was.
        On high risk only one of Claude can: who has looked once is not asked for that again, and a look that does not stand has to be a blind one.
        A family is asked once on a tree: when its run was no vote, as with a gap, or it refused, a blind one is next."""
        anchor, risk = self.builds_on(family), self.risk()[0]
        if not anchor or self.same_tree(anchor) or self._full_deltas_here(family) or self.is_refused(family):
            return False
        return (family == "claude" or risk != "high") and not self.votes(risk)[0]

    def _lone_delta(self) -> tuple:
        """(delta run, look): what approves a routine change when no blind review of this tree does. A run that goes by the look of another family
        is relied on together with that one."""
        run = _best([r for r in self.reviews if self._settles(r, r["body"]["family"])])
        look = self.builds_on(run["body"]["family"]) if run else None
        return run, look if look and look["body"]["family"] != run["body"]["family"] else None

    def is_refused(self, family: str | None = "claude") -> bool:
        """Whether a family refused to look at this very tree."""
        return any(self.same_tree(r) and r["body"]["family"] == family and "refused_by_model" in r["body"]["reasons"] for r in self.reviews)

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
        said of a vote, its gaps as well as its name, is said of these. A delta run, and a look at another tree, stand only where no blind
        approval of this one does, so that they never hide what such a one has left open. Where only authors can look, a routine change takes two."""
        found = self.first_votes(risk)
        first = _best(found)
        if risk != "high":
            is_apart = not first or first["body"]["family"] not in self.authors
            second = None if is_apart else _best([vote for vote in found if vote["body"]["family"] != first["body"]["family"]])
            return (first, second) if first and (is_apart or second) else self._lone_delta()
        first = first or _best(self.settling_votes("claude"))
        second = _best(self.second_votes(first["body"]["family"] if first else "claude")) or _best(self.looks())
        return (first, second) if first and second else self._pair_after_refusal() or (first, second)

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
    """Whether a run with a family has read every changed file, as its backend can show that, and came to a verdict. The critic of the host can
    show nothing, so only a blind review of it counts, and never for Claude: the host may claim any family."""
    body, is_critic = review["body"], mode == "blind" and family in NAMED - {"claude"}
    shown = {("cli", DELTA_EVIDENCE.get(family, "")), ("host", "self_report" if is_critic else "")}
    is_one = (body["mode"], body["family"]) == (mode, family) and (body["source"], body["read_evidence"]) in shown
    return is_one and not body["coverage"]["unread"] and body["outcome"] not in FAILED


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
        yield Hold("second_family_missing", "a change of high risk needs a blind look of a second family of models, that did not write it while such a one can")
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
            yield "%s: delta run %s, after the blind review %s" % (slot, vote["body"]["run_id"], line.builds_on(vote["body"]["family"])["id"])
        elif vote and not line.same_tree(vote):
            yield "%s: the one blind look %s, at another tree of this work" % (slot, vote["id"])
    for vote in filter(None, (first, second)):
        said = _said_gaps(vote["body"])
        if said and line.same_tree(vote):
            yield "not_checked_material: %s (%s)" % ("; ".join(said), vote["id"])


def _arbitrated_notes(line: Lineage) -> list:
    """What Claude took back by its final word alone while the raiser's latest sound word on that code is not withdrawn."""
    now, found = line.situation, []
    for uid, finding, raised in line.closed_findings():
        own, (said, by) = raised["body"]["family"], last_word(uid, raised, now.receipts, line.authors, line.now, line.reachable, now.file_blobs)
        is_final = said == "withdrawn" and FINAL_RULES in line.started_by_id.get(by["body"]["run_id"], by)["body"].get("input_sha256", ())
        words = [w for r in sorted(line.reviews, key=line._started_ns, reverse=True) if Word(0, "", r, True, False, False, False, False).speaker == Word(0, "", raised, True, False, False, False, False).speaker and not is_unsound(r["body"], finding["file"]) and is_same_spot(finding["file"], r["subject"], by["subject"], now.file_blobs)
                 for w in (_word_on(uid, finding, raised, r, True, DISPUTE_PROMPT in line.started_by_id.get(r["body"]["run_id"], r)["body"].get("input_sha256", ())),) if w]
        if is_final and finding["severity"] == "high" and own != "claude" and (not words or words[0] != "withdrawn"):
            found.append("arbitrated: %s (high, raised by %s) withdrawn by claude in %s" % (uid, own, by["id"]))
    return found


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


def evaluate(situation: Situation) -> Verdict:
    """Everything that still holds the change, all at once."""
    line = Lineage(situation)
    risk, reasons = line.risk()
    holds, waits, findings = list(_corrupt(situation)), _waits_for(line), line.open_findings()
    if waits:
        holds.append(Hold("active_review_in_flight", "these runs have not ended yet: %s" % ", ".join(waits), tuple(waits)))
    if findings:
        texts = ["%s %s %s:%d %s" % (uid, f["severity"], f["file"] or "-", f["line"], f["title"]) for uid, f, _ in findings]
        holds.append(Hold("open_blocking", "; ".join(texts), tuple(uid for uid, _, _ in findings)))
    arch_holds, arch_notes = _architect_check(line)
    holds += [*_review_holds(line, risk), *rework_hold(line, risk), *arch_holds]
    notes = [*filter(None, [base_warning(situation)]), *_notes_on_votes(line, risk), *_arbitrated_notes(line)]
    notes += ["disputed: every finding of review %s was withdrawn on this very tree, so it counts as an approval" % r["id"]
              for r in line.reviews if line.same_tree(r) and r["body"]["mode"] == "blind" and line.is_cleared(r)]
    notes += ["run %s ended without a result and still counts" % r["id"] for r in line.started
              if situation.states.get(r["id"]) == "abandoned" and not line._is_merged_sublane(r)]
    notes += ["waived by the user: %s (%s)" % (w["body"]["hold"], w["body"]["reason"]) for w in line.waivers if line.same_tree(w)]
    notes += _model_notes(line, risk) + arch_notes + _stop_the_line_notes(line, risk) + oversized_notes(situation)
    if situation.non_default_target:
        notes.append("target_ref %s is not origin default branch (%s)" % (line.now["target_ref"], situation.non_default_target))
    return Verdict(risk, reasons, holds, notes + _advisory_notes(line))


def waivable(situation: Situation) -> dict:
    """{code: items} of everything that the user could let go now, also of what holds no delivery but the next run."""
    line = Lineage(situation)
    found = {hold.code: hold.items for hold in (*evaluate(situation).holds, *_run_cap(line)) if hold.code in WAIVABLE}
    return dict(found, risk_floor=()) if line.floor() == "high" else found


def _can_dispute(uid: str, finding: dict, review: dict, situation: Situation) -> bool:
    """Whether an open finding is standing on this tree (same code as when raised, or left open here) and not from redesign_required."""
    return review["body"]["outcome"] != "redesign_required" and (
        is_same_spot(finding["file"], review["subject"], situation.subject, situation.file_blobs)
        or any(word == "open" for word, _ in said_here(uid, review, situation.receipts, situation.subject).values()))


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
    """What a delta run of a source has to settle: all that is open, for one that may not close a finding by itself may do so with another. With
    nothing open it may still give a vote that is missing, and is then asked about all that was closed, which may be nothing. Raises when it
    could do neither. A dispute needs no other code, but each reviewer is asked only once on a tree."""
    line = Lineage(situation)
    found = _dispute_targets(line, situation, source, backend) if is_dispute else line.open_findings()
    is_vote = source == "cli" and not is_dispute and not found and line.awaits_delta(BACKEND_FAMILY.get(backend))
    if is_vote:
        found = line.closed_findings()
    elif not is_dispute and not any(changed(review["subject"], situation.subject) for _, _, review in found):
        raise SwarmError("nothing_to_recheck", "no finding is open that a %s run could close: %s"
                         % (source, "the code is the same as when it was found; when a finding is wrong, dispute it with --delta --dispute and "
                            "--attach <rebuttal.md>" if found else "there is none, and the run would give no vote here"))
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
    settled = [*line.second_votes("claude"), *line.looks(), *line.waived("second_family_missing")]
    has_second = situation.host_family not in (None, "claude") or (situation.codex_enabled and not line.is_codex_revoked) or backend == "codex"
    if risk == "high" and source == "cli" and not settled and not has_second:
        raise SwarmError("independent_reviewer_unavailable", "this change of high risk needs a second family of models, and the host "
                         "is off or of the same family; nothing was spent")
    return risk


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

    def _disputers(self, uid: str, finding: dict, review: dict, said: dict) -> list:
        """Who to ask whether a finding is one at all: just as many as that takes, and nobody when it cannot be settled so any more. Claude settles
        a `high` one alone. Else it takes one other beside the family that raised it when that one is heard, and else two."""
        own, votes = review["body"]["family"], {family: word for family, (word, is_dispute) in said.items() if is_dispute}
        if not _can_dispute(uid, finding, review, self.now):
            return []
        free = {name: family for name, family in self.reviewers.items() if family not in votes and uid not in self.line.disputed(name)}
        if "claude" in free and finding["severity"] == "high" and not self.line.is_refused():
            return ["claude"]
        raiser = [name for name, family in free.items() if family == own][:1]
        others = [name for name, family in free.items() if family not in {own, *self.line.authors}]
        agreed = len(set(votes) - {own, "other", *self.line.authors})  # where no vote is "open", each of them has taken it back
        wanted = max(0, (1 if raiser or own in votes else 2) - agreed)
        return raiser + others[:wanted] if wanted <= len(others) and "open" not in votes.values() else []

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
        return "delta" if reviewer != "host" and self.line.awaits_delta(self.reviewers[reviewer]) else "blind"

    def _for_high(self) -> list:
        """Claude Code for the first vote, and for the second one a family that did not write the change, as long as there is such a one."""
        others = [name for name, family in self.reviewers.items() if family != "claude"]
        if self.line.is_refused():
            voted = {vote["body"]["family"] for vote in self.line.approvals()}
            return [name for name in others if self.reviewers[name] not in voted] if len(others) > 1 else []
        is_open = "second_family_missing" in self.codes
        if is_open and not others:
            return []
        apart = [name for name in others if self.reviewers[name] not in self.line.authors] or others
        first = ["claude"] if "review_missing" in self.codes and "claude" in self.reviewers else []
        return first + (apart[:1] if is_open else [])

    def _for_routine(self) -> list:
        """One that did not write the change, or two families when nobody else can look. First comes whoever can do it by a delta run, which Claude can
        also as an author, and of these who has to settle a finding by one anyway."""
        can = {name: family for name, family in self.reviewers.items() if name != "claude" or not self.line.is_refused()}
        apart = [name for name, family in can.items() if family not in self.line.authors]
        cheap = sorted((name for name in can if self._mode(name) == "delta"), key=lambda name: (name, "delta") not in self.asked)
        seen = {vote["body"]["family"] for vote in self.line.first_votes("routine")}
        return (cheap or apart)[:1] or [name for name, family in can.items() if family not in seen][:2 - len(seen)]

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

    def about_design(self) -> None:
        design, gaps = self.codes.get("architect_missing"), self.codes.get("coverage_gap")
        if design:
            self.add("run_architect", command="architect --mode upfront --prompt <brief.md>" + self.base, why=design.text)
        if gaps:
            self.add("inspect_coverage_gap", gaps=list(gaps.items), why=gaps.text)

    def made(self) -> list:
        corrupt, waits = (self.codes.get(code) for code in ("corrupt_receipt", "active_review_in_flight"))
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
        for about in (self.about_findings, self.about_rework, self.about_votes, self.about_design):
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
    things = [thing for key in ("findings", "runs") for thing in action.get(key, ())]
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
