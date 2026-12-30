import sys; sys.dont_write_bytecode = True
import unittest

from _support import REASON, History, TempCase, finding, gap, oid, subject, uid_of

from ahoo_swarm import config, policy
from ahoo_swarm.policy import Situation, evaluate, prelaunch, relates
from ahoo_swarm.receipts import with_earlier_states

UNIT = {"argv": ["npm", "test"], "required_for": "all"}
SLOW = {"argv": ["npm", "run", "e2e"], "required_for": "high"}
HIGH = ("high", ["ci: .github/workflows/ci.yml"])


def situation(history, about, **more):
    more.setdefault("gates", {})
    more.setdefault("config_oid", oid(77))
    return Situation(about, history.receipts, history.states, **more)


def holds(history, about, **more):
    return [hold.code for hold in evaluate(situation(history, about, **more)).holds]


def amended(tree, was=1, branch="feat/x", **more):
    """The same work after an amend and a rebase: only the author and the date of its commit are as before."""
    before = subject(was)["commits"][0]
    return subject(tree, base=200, branch=branch, commits=[{"sha": oid(1000 + tree), "patch_id": oid(5000 + tree), "key": before["key"]}], **more)


class Lineage(unittest.TestCase):
    def test_what_belongs_together(self):
        first = subject(1)
        other_commit = [{"sha": oid(9), "patch_id": oid(9), "key": "9" * 16}]
        cases = {
            "the same tree": (subject(1, head=9, branch=None, patch=oid(9), commits=other_commit), True),
            "a commit on top": (subject(2, branch="b", commits=first["commits"] + other_commit), True),
            "the same patch elsewhere": (subject(2, branch="b", patch=first["patch_id"], commits=other_commit, files=("z",)), True),
            "one patch of several": (subject(2, branch="b", commits=other_commit + [dict(first["commits"][0], sha=oid(8), key="8" * 16)], files=("z",)), True),
            "amended on the same branch": (subject(2, commits=other_commit), True),
            "amended under a new name": (amended(2, branch="feat/y"), True),
            "amended without a branch": (amended(2, branch=None), True),
            "amended for another target": (amended(2, target="refs/remotes/origin/dev"), False),
            "the same branch and other files": (subject(2, commits=other_commit, files=("z",)), False),
            "another branch": (subject(2, branch="b", commits=other_commit), False),
            "nobody knows a branch": (subject(2, branch=None, commits=other_commit), False),
        }
        for name, (now, expected) in cases.items():
            self.assertEqual(relates(first, now), expected, name)

    def test_two_unbound_patches_are_not_the_same(self):
        other = subject(2, branch="b", patch="unbound", commits=[])
        self.assertFalse(relates(subject(1, patch="unbound", commits=[]), other))

    def test_what_was_delivered_is_another_change_unless_it_is_the_same_code(self):
        first = subject(1)
        self.assertTrue(relates(first, subject(2, base=200)), "the same branch and the same file")
        self.assertFalse(relates(first, subject(2, base=200), delivered=True))
        self.assertFalse(relates(first, amended(2), delivered=True), "nor does the date of a commit tie them together")
        for same in (subject(1, base=200, head=9), subject(2, base=200, patch=first["patch_id"]), subject(2, base=200, commits=first["commits"])):
            self.assertTrue(relates(first, same, delivered=True))

    def test_the_second_change_on_a_branch_that_lives_on(self):
        """Findings, runs, waivers of a cap and the declared risk belong to the change that they came from."""
        history = History()
        for tree in (1, 2, 3, 4):
            history.review(subject(tree), outcome="changes_requested", findings=[finding()], risk="high")
        history.waive(subject(4), "run_cap")
        second, landed = subject(5, base=200), frozenset(r["id"] for r in history.receipts)
        self.assertIn("open_blocking", holds(history, second))
        now = situation(history, second, delivered_ids=landed, run_cap=1)
        found = evaluate(now)
        self.assertEqual(([hold.code for hold in found.holds], found.risk), (["review_missing"], "routine"))
        self.assertEqual(prelaunch(now, "cli"), "routine", "the runs of the first change do not count")
        history.review(second)
        self.assertEqual(holds(history, second, delivered_ids=landed), [])
        with self.assertRaises(policy.SwarmError) as caught:
            prelaunch(situation(history, second, delivered_ids=landed, run_cap=1), "cli")
        self.assertEqual(caught.exception.code, "run_cap", "a waiver from before does not lift the cap of this one")
        # The same code once more brings back what was found in it.
        self.assertIn("open_blocking", holds(history, subject(1, base=200), delivered_ids=landed))

    def reworked(self, settled=True):
        """A finding, and a commit on top after which all was approved: that state alone is what a squash brings to the target."""
        history, first = History(), subject(1)
        mended = subject(2, commits=first["commits"] + subject(2)["commits"])
        uid = history.review(first, outcome="changes_requested", findings=[finding()])["body"]["finding_index"][0]["uid"]
        if settled:
            history.review(mended, mode="delta", dispositions={uid: "fixed"})
        history.review(mended)
        landed = frozenset(r["id"] for r in history.receipts if r["subject"] is mended)
        return history, landed, lambda about: holds(history, about, delivered_ids=with_earlier_states(history.receipts, landed, about))

    def test_what_was_found_on_the_way_to_a_squash_stays_behind_with_it(self):
        history, landed, after = self.reworked()
        second = subject(5, base=200)
        self.assertEqual(holds(history, second, delivered_ids=landed), ["review_missing"], "that the run that settled it has landed takes nothing back")
        self.assertEqual(after(second), ["review_missing"])
        behind = with_earlier_states(history.receipts, landed, second)
        self.assertEqual(prelaunch(situation(history, second, run_cap=1, delivered_ids=behind), "cli"), "routine", "nor do its runs count")

    def squashed(self, *said, source="cli", by="cli", blob=2):
        """A finding for each of these words, in a state of two commits. They became one on the branch, with the rework, before
        anybody looked again: that one is none of the two, and it is all that a squash brings to the target."""
        history, first = History(), subject(1, commits=subject(1)["commits"] + subject(11)["commits"])
        squash = subject(2, files=("src/a.py", "src/b.py"), blobs={"src/a.py": blob})
        raised = history.review(first, outcome="changes_requested", source=source, findings=[finding("F%d" % n) for n, _ in enumerate(said)])
        uids = [entry["uid"] for entry in raised["body"]["finding_index"]]
        history.review(squash, mode="delta", source=by, dispositions=dict(zip(uids, said)), outcome="changes_requested" if "open" in said else "approved")
        history.review(squash)
        landed = frozenset(r["id"] for r in history.receipts if r["subject"] is squash)
        return history, landed, uids, {raised["id"], raised["body"]["run_id"]}

    def test_a_squash_on_the_branch_before_the_one_onto_the_target(self):
        """No commit tells any more that the first state went into what landed. What a landed run has closed does."""
        second = subject(5, base=200)
        for said in (("fixed",), ("withdrawn",), ("fixed", "withdrawn")):
            history, landed, _, raised = self.squashed(*said)
            behind = with_earlier_states(history.receipts, landed, second)
            self.assertEqual(behind, landed | raised, said)
            self.assertEqual(holds(history, second, delivered_ids=behind), ["review_missing"], said)
            self.assertEqual(holds(history, second, delivered_ids=landed), ["review_missing"], "the word of a run that has landed counts by itself")
            self.assertEqual(prelaunch(situation(history, second, run_cap=1, delivered_ids=behind), "cli"), "routine", "its run does not count either")

    def test_what_a_landed_run_did_not_close_stays_open(self):
        second = subject(5, base=200)

        def still_open(history, landed):
            behind = with_earlier_states(history.receipts, landed, second)
            return [hold.items for hold in evaluate(situation(history, second, delivered_ids=behind)).holds if hold.code == "open_blocking"], behind

        history, landed, uids, _ = self.squashed("fixed", "open")
        self.assertEqual(still_open(history, landed), ([(uids[1],)], landed), "the review stays for the one that is open, and for that one alone")
        history, landed, uids, _ = self.squashed("withdrawn", blob=1)
        self.assertEqual(still_open(history, landed), ([tuple(uids)], landed), "a change of mind about the same code was never enough")
        history, landed, uids, _ = self.squashed("fixed", by="host")
        self.assertEqual(still_open(history, landed), ([tuple(uids)], landed), "the host has no say over the CLI")
        history, landed, uids, _ = self.squashed("fixed", source="host", by="host")
        self.assertEqual(still_open(history, landed)[0], [])
        # A run on what came after the landing has the last word.
        history, landed, uids, _ = self.squashed("fixed")
        history.review(subject(4, base=200), mode="delta", dispositions={uids[0]: "open"}, outcome="changes_requested")
        self.assertEqual(still_open(history, landed), ([tuple(uids)], landed))

    def test_the_code_from_before_the_squash_once_more(self):
        history, landed, _, _ = self.squashed("fixed")
        for about, expected in ((subject(1, base=200, head=9), True), (subject(2, base=200, head=9), False)):
            behind = with_earlier_states(history.receipts, landed, about)
            self.assertEqual("open_blocking" in holds(history, about, delivered_ids=behind), expected)
        self.assertEqual(behind, landed, "the landed code is back, so all that was found on the way to it still counts")

    def test_a_squash_after_a_squash(self):
        """The run that settled the first finding found another one, which the next run settled. Only that last one landed."""
        history = History()
        one, two = (subject(n, commits=subject(n)["commits"] + subject(n + 10)["commits"]) for n in (1, 2))
        first = history.review(one, outcome="changes_requested", findings=[finding("F1")])["body"]["finding_index"][0]["uid"]
        then = history.review(two, mode="delta", outcome="changes_requested", findings=[finding("F2")], dispositions={first: "fixed"})
        history.review(subject(3), mode="delta", dispositions={then["body"]["finding_index"][0]["uid"]: "fixed"})
        second = subject(5, base=200)
        behind = with_earlier_states(history.receipts, frozenset(r["id"] for r in history.receipts[-2:]), second)
        self.assertEqual(behind, frozenset(r["id"] for r in history.receipts))
        self.assertEqual(holds(history, second, delivered_ids=behind), ["review_missing"])

    def test_an_amend_of_what_has_landed_is_the_next_change(self):
        """Its commit has the author and the date of the one that landed, but its receipts came later."""
        history, _, after = self.reworked()
        key = subject(1)["commits"][0]["key"]
        third, fourth = (subject(tree, base=200, commits=[{"sha": oid(1000 + tree), "patch_id": oid(5000 + tree), "key": key}]) for tree in (6, 7))
        self.assertEqual(after(third), ["review_missing"])
        history.review(third, outcome="changes_requested", findings=[finding("F2")])
        self.assertEqual(after(fourth), ["open_blocking", "review_missing"])

    def test_the_landed_code_once_more_and_a_part_that_did_not_land(self):
        history, _, after = self.reworked(settled=False)
        self.assertNotIn("open_blocking", after(subject(5, base=200)))
        self.assertIn("open_blocking", after(subject(2, base=200, head=9)), "it was taken back on the target, and comes again as it was")
        # Two commits were reviewed, and only the first of them went out.
        history, both = History(), subject(1)["commits"] + subject(2)["commits"]
        history.review(subject(3, commits=both), outcome="changes_requested", findings=[finding()])
        history.review(subject(1))
        now, landed = subject(5, base=200), frozenset(r["id"] for r in history.receipts[2:])
        self.assertIn("open_blocking", holds(history, now, delivered_ids=with_earlier_states(history.receipts, landed, now)))


class Votes(unittest.TestCase):
    """What has to approve, by the risk and the authors."""

    def check(self, expected, *reviews, floor=("routine", []), about=None, **more):
        history = History()
        for review in reviews:
            history.review(subject(1), **review)
        more.setdefault("gates", {"unit": UNIT} if floor is HIGH else {})
        if more["gates"]:
            history.gate(subject(1))
        self.assertEqual(holds(history, about or subject(1), floor=floor, **more), expected)

    def test_routine(self):
        self.check(["review_missing"])
        self.check([], {})
        self.check(["review_missing"], {"mode": "delta"})
        self.check([], {"mode": "delta"}, {})
        self.check([], {}, {"mode": "delta"})
        self.check([], {"authors": ("claude",)})
        self.check(["review_missing"], {"mode": "guided", "outcome": "recorded"})
        self.check([], {"source": "host", "authors": ("claude",)})
        self.check(["review_missing"], {"source": "host", "authors": ("gemini",)})
        self.check(["review_missing"], {"unread": ("src/a.py",)})
        self.check(["review_missing"], {"outcome": "changes_requested"})
        self.check(["review_missing"], {}, about=subject(2))

    def test_high(self):
        cli, host = {"risk": "high"}, {"source": "host", "risk": "high"}
        self.check(["review_missing", "second_family_missing"], floor=HIGH)
        self.check(["second_family_missing"], cli, floor=HIGH)
        self.check(["review_missing"], host, floor=HIGH)
        self.check([], cli, host, floor=HIGH)
        self.check([], host, cli, floor=HIGH)
        self.check(["second_family_missing"], cli, dict(host, family="other"), floor=HIGH)
        self.check(["second_family_missing"], cli, dict(host, family="claude"), floor=HIGH)
        self.check(["review_missing"], dict(cli, mode="delta"), host, floor=HIGH)
        self.check(["review_missing"], dict(cli, model=None), host, floor=HIGH)
        self.check(["second_family_missing"], cli, dict(host, mode="delta"), floor=HIGH)

    def test_both_families_wrote_it(self):
        history = History()
        authors = ("claude", "gemini")
        history.review(subject(1), authors=authors)
        history.review(subject(1), source="host", authors=authors)
        history.gate(subject(1))
        found = evaluate(situation(history, subject(1), floor=HIGH, gates={"unit": UNIT}))
        self.assertEqual(found.holds, [])
        self.assertTrue(any(note.startswith("independence: session_only") for note in found.notes))

    def test_an_approval_that_began_elsewhere(self):
        # A deletion of 386 lines was approved from a later commit, and a target that moved changes the merge base too.
        self.check(["partial_review", "review_missing"], {"reviewed_from": oid(900)})
        self.check([], {"reviewed_from": oid(900)}, {})
        self.check(["partial_review", "review_missing"], {}, about=subject(1, base=200))

    def test_what_nobody_could_read(self):
        self.check(["coverage_gap"], {"not_checkable": ("logo.png",)})
        self.check(["coverage_gap"], {"not_checked": ({"surface": "the schema", "reason": "absent", "material": True},)})
        self.check([], {"not_checked": ({"surface": "the build", "reason": "no shell", "material": False},)})
        self.check([], {"not_checkable": ("logo.png",)}, {})
        self.check([], {}, {"not_checkable": ("logo.png",)})

    def test_a_waiver_of_a_gap_ends_with_the_next_approval_that_has_one(self):
        history = History()
        history.review(subject(1), not_checkable=("logo.png",))
        history.waive(subject(1), "coverage_gap")
        self.assertEqual(holds(history, subject(1)), [])
        history.review(subject(1), not_checked=({"surface": "the schema", "reason": "absent", "material": True},))
        self.assertEqual(holds(history, subject(1)), ["coverage_gap"], "nobody has shown this one to the user")
        history.waive(subject(1), "coverage_gap")
        self.assertEqual(holds(history, subject(1)), [])

    def test_a_waiver_of_a_gap_is_for_each_vote_by_itself(self):
        for later in ((), ({"surface": "the schema", "reason": "absent", "material": True},)):
            history = History()
            history.review(subject(1), not_checkable=("logo.png",))
            history.gate(subject(1))
            history.waive(subject(1), "coverage_gap")
            history.review(subject(1), source="host", not_checked=later)
            found = evaluate(situation(history, subject(1), floor=HIGH, gates={"unit": UNIT})).holds
            self.assertEqual([hold.code for hold in found], ["coverage_gap"] if later else [], "a later vote without a gap takes nothing back")
            for hold in found:
                self.assertIn("the schema", hold.text)
                self.assertNotIn("logo.png", hold.text, "that one was let go")

    def test_a_waiver_of_a_gap_is_for_the_gaps_that_it_names(self):
        """Another vote was there already when it was written, with a gap that nobody had shown to the user."""
        history = History()
        history.review(subject(1), not_checkable=("logo.png",))
        history.review(subject(1), source="host", not_checked=(gap("the schema"),))
        history.gate(subject(1))
        now = situation(history, subject(1), floor=HIGH, gates={"unit": UNIT})
        self.assertEqual(policy.waivable(now)["coverage_gap"], ("logo.png (binary)", "the schema"))
        for named, left in ((["logo.png (binary)"], ["the schema"]), (["something else"], ["the schema"]), (["the schema"], [])):
            history.waive(subject(1), "coverage_gap", gaps=named)
            self.assertEqual([(hold.code, hold.items) for hold in evaluate(now).holds], [("coverage_gap", (one,)) for one in left], named)

    def test_the_risk_is_the_highest_that_anybody_said(self):
        history = History()
        history.review(subject(1), risk="high")
        found = evaluate(situation(history, amended(2), declared="routine"))
        self.assertEqual((found.risk, found.reasons), ("high", ["declared: --risk high"]))
        history.waive(amended(2), "risk_floor")
        self.assertEqual(evaluate(situation(history, amended(2), floor=HIGH)).risk, "routine")
        self.assertEqual(evaluate(situation(history, amended(2), floor=HIGH, declared="high")).risk, "high")
        self.assertEqual(evaluate(situation(history, amended(3), floor=HIGH)).risk, "high", "the waiver ends with its tree")


class Findings(unittest.TestCase):
    def raised(self, **more):
        """A history in which tree 1 has one finding, and the uid of that."""
        history = History()
        review = history.review(subject(1), **dict({"outcome": "changes_requested", "findings": [finding()]}, **more))
        return history, review["body"]["finding_index"][0]["uid"]

    def open(self, history, about):
        return "open_blocking" in holds(history, about)

    def test_they_go_with_the_work(self):
        history, _ = self.raised()
        self.assertTrue(self.open(history, amended(2)), "amended and rebased")
        self.assertTrue(self.open(history, amended(2, branch="feat/y")), "on a branch of another name")
        unrelated = subject(9, branch="z", commits=[{"sha": oid(9), "patch_id": oid(9), "key": "9" * 16}])
        self.assertFalse(self.open(history, unrelated))

    def test_a_minor_one_and_one_of_a_run_that_failed(self):
        history = History()
        history.review(subject(1), findings=[finding(severity="minor")])
        self.assertEqual(holds(history, subject(1)), [])
        history, _ = self.raised(outcome="invalid", said="changes_requested")
        self.assertTrue(self.open(history, subject(1)))

    def test_a_new_approval_of_the_same_tree_closes_nothing(self):
        history, _ = self.raised()
        history.review(subject(1))
        self.assertEqual(holds(history, subject(1)), ["open_blocking"])

    def test_fixed_closes_it_when_the_code_has_changed(self):
        history, uid = self.raised()
        history.review(amended(2), mode="delta", dispositions={uid: "fixed"})
        self.assertEqual(holds(history, amended(2)), ["review_missing"], "who knew what to look for approves nothing")
        history.review(amended(2))
        self.assertEqual(holds(history, amended(2)), [])
        self.assertTrue(self.open(history, subject(1)), "a revert brings it back")
        history, uid = self.raised()
        history.review(subject(1), mode="delta", dispositions={uid: "fixed"})
        self.assertTrue(self.open(history, subject(1)), "nothing has changed")

    def test_a_rebase_alone_is_no_change(self):
        history, uid = self.raised()
        rebased = subject(2, base=200, patch=subject(1)["patch_id"])
        history.review(rebased, mode="delta", dispositions={uid: "fixed"})
        self.assertTrue(self.open(history, rebased))

    def test_withdrawn_closes_it_only_with_other_code(self):
        for blob, expected in ((1, True), (2, False)):
            history, uid = self.raised()
            now = subject(2, files=("src/a.py", "src/b.py"), blobs={"src/a.py": blob})
            history.review(now, mode="delta", dispositions={uid: "withdrawn"})
            self.assertEqual(self.open(history, now), expected)

    def test_a_partial_revert_brings_it_back(self):
        """The file with the finding is as it was, and something else is still different."""
        two = ("src/a.py", "src/b.py")
        for said in ("fixed", "withdrawn"):
            history, uid = self.raised()
            mended = subject(2, files=two, blobs={"src/a.py": 2, "src/b.py": 2})
            history.review(mended, mode="delta", dispositions={uid: said})
            self.assertFalse(self.open(history, mended), said)
            self.assertFalse(self.open(history, subject(3, files=two, blobs={"src/a.py": 2, "src/b.py": 3})), "work goes on elsewhere")
            self.assertFalse(self.open(history, subject(4, files=two, blobs={"src/a.py": 4, "src/b.py": 2})), "or in the file itself")
            self.assertTrue(self.open(history, subject(5, files=two, blobs={"src/a.py": 1, "src/b.py": 2})), said)
            self.assertTrue(self.open(history, subject(6, files=two, blobs={"src/a.py": 1, "src/b.py": 6})), said)

    def test_a_fix_in_another_file_ends_with_that_file(self):
        two = ("src/a.py", "src/b.py")
        history, uid = self.raised()
        mended = subject(2, files=two, blobs={"src/a.py": 1, "src/b.py": 2})
        history.review(mended, mode="delta", dispositions={uid: "fixed"})
        self.assertFalse(self.open(history, mended))
        self.assertTrue(self.open(history, subject(3, files=("src/a.py", "src/c.py"), blobs={"src/a.py": 1})), "that change is gone again")

    def test_off_file_partial_revert_and_mode_only_revert_reopen(self):
        three = ("src/a.py", "src/b.py", "src/c.py")
        history, uid = self.raised()
        mended = subject(2, files=three, blobs={"src/a.py": 1, "src/b.py": 2, "src/c.py": 2})
        history.review(mended, mode="delta", dispositions={uid: "fixed"})
        self.assertFalse(self.open(history, mended))
        # src/b.py reverted while src/c.py stays edited -> reopens!
        self.assertTrue(self.open(history, subject(3, files=("src/a.py", "src/c.py"), blobs={"src/a.py": 1, "src/c.py": 2})))
        # Mode-only fix (same blob OIDs, different head_tree/patch_id) reverts while another file is edited -> reopens!
        history2, uid2 = self.raised()
        mode_fixed = subject(2, files=("src/a.py",), blobs={"src/a.py": 1})
        history2.review(mode_fixed, mode="delta", dispositions={uid2: "fixed"})
        self.assertFalse(self.open(history2, mode_fixed))
        self.assertTrue(self.open(history2, subject(3, files=("src/a.py", "src/b.py"), blobs={"src/a.py": 1, "src/b.py": 3})))

    def test_pre_rework_approval_cannot_satisfy_fresh_blind_after_revert_to_t1(self):
        history = History()
        t1, t2 = subject(1), subject(2)
        history.review(t1)  # blind approval at t=1
        uid = history.review(t2, outcome="changes_requested", findings=[finding()])["body"]["finding_index"][0]["uid"]
        # Reverted back to t1; delta on t1 closes t2's finding because t1 != t2
        history.review(t1, mode="delta", dispositions={uid: "fixed"})
        self.assertEqual(holds(history, t1), ["review_missing"], "old pre-rework approval on t1 must not count")
        history.review(t1)  # fresh blind approval after rework
        self.assertEqual(holds(history, t1), [])

    def test_delayed_host_import_and_late_older_tree_finding_use_start_time(self):
        # Delayed host import of T1 started BEFORE T2 blocking review cannot count as fresh blind on revert to T1
        history = History()
        t1, t2 = subject(1), subject(2)
        t1_host_start = history.start(t1, source="host")
        uid = history.review(t2, outcome="changes_requested", findings=[finding()])["body"]["finding_index"][0]["uid"]
        # Import the pre-rework host review of T1 AFTER T2's blocking finding
        history.review(t1, source="host", run_id=t1_host_start["id"])
        history.review(t1, mode="delta", dispositions={uid: "fixed"})
        self.assertEqual(holds(history, t1), ["review_missing"])
        # Conversely, a late import of an old T1 finding does NOT void T2's approval started after T1's review started
        h2 = History()
        old_start = h2.start(t1, source="host")
        h2.review(t2)  # T2 approved AFTER old_start
        uid2 = h2.review(t1, source="host", run_id=old_start["id"], outcome="changes_requested", findings=[finding()])["body"]["finding_index"][0]["uid"]
        h2.review(t2, mode="delta", dispositions={uid2: "fixed"})
        self.assertEqual(holds(h2, t2), [])

    def test_mode_only_fix_with_modes_recorded_distinguishes_preserve_vs_revert(self):
        history = History()
        s1 = subject(1, files=("script.sh",), blobs={"script.sh": 1})
        s1["changed"][0].update(old_mode="100644", new_mode="100644")
        s2 = subject(2, files=("script.sh", "README.md"), blobs={"script.sh": 1, "README.md": 2})
        s2["changed"][0].update(old_mode="100644", new_mode="100755")
        s2["changed"][1].update(old_mode="100644", new_mode="100644")
        uid = history.review(s1, outcome="changes_requested", findings=[finding(file="script.sh")])["body"]["finding_index"][0]["uid"]
        history.review(s2, mode="delta", dispositions={uid: "fixed"})
        # Keeping script.sh at 100755 while editing README.md stays closed
        s3 = subject(3, files=("script.sh", "README.md"), blobs={"script.sh": 1, "README.md": 3})
        s3["changed"][0].update(old_mode="100644", new_mode="100755")
        s3["changed"][1].update(old_mode="100644", new_mode="100644")
        self.assertFalse(self.open(history, s3))
        # Reverting script.sh back to 100644 while README.md stays edited reopens
        s4 = subject(4, files=("script.sh", "README.md"), blobs={"script.sh": 1, "README.md": 2})
        s4["changed"][0].update(old_mode="100644", new_mode="100644")
        s4["changed"][1].update(old_mode="100644", new_mode="100644")
        self.assertTrue(self.open(history, s4))
        # Restoring faulty blob content while changing file mode MUST reopen a content finding!
        h2 = History()
        c1 = subject(1, files=("script.sh",), blobs={"script.sh": 1})
        c1["changed"][0].update(old_mode="100644", new_mode="100644")
        c2 = subject(2, files=("script.sh",), blobs={"script.sh": 2})
        c2["changed"][0].update(old_mode="100644", new_mode="100644")
        c3 = subject(3, files=("script.sh", "README.md"), blobs={"script.sh": 1, "README.md": 3})
        c3["changed"][0].update(old_mode="100644", new_mode="100755")
        c3["changed"][1].update(old_mode="100644", new_mode="100644")
        uid2 = h2.review(c1, outcome="changes_requested", findings=[finding(file="script.sh")])["body"]["finding_index"][0]["uid"]
        h2.review(c2, mode="delta", dispositions={uid2: "fixed"})
        self.assertTrue(self.open(h2, c3))

    def test_routine_codex_consent_is_destination_specific(self):
        history = History()
        history.consent("granted", backend="codex", destination="openai:signed-in")
        history.consent("revoked", backend="codex", destination="openai:api")
        run = history.start(subject(1), backend="codex", destination="openai:signed-in")
        history.review(subject(1), run_id=run["id"], family="openai", read_evidence="shell_heuristic")
        self.assertEqual(holds(history, subject(1)), [])
        history.consent("revoked", backend="codex", destination="openai:signed-in")
        self.assertEqual(holds(history, subject(1)), ["review_missing"])

    def test_the_last_word_counts_and_that_of_a_failed_run_does_not(self):
        history, uid = self.raised()
        history.review(amended(2), mode="delta", dispositions={uid: "fixed"})
        history.review(amended(3), mode="delta", dispositions={uid: "open"}, outcome="changes_requested")
        self.assertTrue(self.open(history, amended(3)))
        history.review(amended(4), mode="delta", dispositions={uid: "fixed"}, outcome="invalid")
        self.assertTrue(self.open(history, amended(4)))
        history.review(amended(4), mode="blind", dispositions={uid: "fixed"})
        self.assertTrue(self.open(history, amended(4)), "a blind run was not asked")

    def test_the_host_has_no_say_over_the_cli(self):
        history, uid = self.raised()
        history.review(amended(2), source="host", mode="delta", dispositions={uid: "fixed"})
        self.assertTrue(self.open(history, amended(2)))
        history, uid = self.raised(source="host")
        history.review(amended(2), source="host", mode="delta", dispositions={uid: "fixed"})
        self.assertFalse(self.open(history, amended(2)))

    def test_a_waiver_names_it(self):
        history = History()
        review = history.review(subject(1), outcome="changes_requested", findings=[finding("F1"), finding("F2")])
        first, second = [entry["uid"] for entry in review["body"]["finding_index"]]
        history.waive(subject(1), "open_blocking", uids=[first])
        found = next(hold for hold in evaluate(situation(history, subject(1))).holds if hold.code == "open_blocking")
        self.assertEqual(found.items, (second,))
        self.assertIn("%s high src/a.py:1 It breaks" % second, found.text)
        found = next(hold for hold in evaluate(situation(history, amended(2))).holds if hold.code == "open_blocking")
        self.assertEqual(found.items, (first, second), "the waiver ends with its tree")

    def test_what_a_delta_run_gets(self):
        history, uid = self.raised()
        for about in (subject(1), subject(2, base=200, patch=subject(1)["patch_id"])):
            self.assertRaises(policy.SwarmError, policy.to_recheck, situation(history, about), "cli")
        found = policy.to_recheck(situation(history, amended(2)), "cli")
        self.assertEqual([(row["uid"], row["found_at"], row["counterexample"]) for row in found], [(uid, oid(1001), "x = 0")])
        self.assertRaises(policy.SwarmError, policy.to_recheck, situation(history, amended(2)), "host")
        self.assertRaises(policy.SwarmError, policy.to_recheck, situation(History(), amended(2)), "cli")
        self.assertEqual(uid, uid_of(history.receipts[0], "F1"))


class Gates(unittest.TestCase):
    def check(self, expected, *runs, about=None, floor=("routine", []), gates=None, text=None):
        history = History()
        history.review(subject(1))
        history.review(subject(1), source="host")
        for run in runs:
            history.gate(run.pop("about", subject(1)), **run)
        gates = {"unit": UNIT, "slow": SLOW} if gates is None else gates
        found = evaluate(situation(history, about or subject(1), floor=floor, gates=gates))
        self.assertEqual([(hold.code, hold.items) for hold in found.holds], [("gates_missing", tuple(expected))] if expected else [])
        if text:
            self.assertIn(text, (found.holds[0].text if found.holds else "\n".join(found.notes)))

    def test_only_the_declared_gate_on_this_tree_counts(self):
        self.check(["unit"], text="did not run")
        self.check([], {})
        self.check(["unit"], {"argv": ("true",)})
        self.check(["unit"], {"authority": "ad_hoc"})
        self.check(["unit"], {"config": oid(78)})
        self.check(["unit"], {"about": amended(5)})

    def test_the_last_run_decides(self):
        self.check([], {"outcome": "failed"}, {}, text="gate unit passed after 1 runs that did not")
        self.check(["unit"], {}, {"outcome": "failed"}, text="ended with failed")
        self.check(["unit"], {"outcome": "mutated"})

    def test_a_run_on_the_merge_beats_one_on_head(self):
        self.check(["unit"], {"outcome": "failed", "scope": "merged"}, {}, text="merged tree ended with failed")
        self.check([], {"outcome": "failed"}, {"scope": "merged"})
        self.check([], {"outcome": "failed", "scope": "merged", "about": subject(1, tip=150)}, {}, about=subject(1, tip=160))

    def test_a_merge_from_another_base_is_another_merge(self):
        """The same tree onto the same target, but what the two have in common decides what comes out."""
        now, other = subject(1, tip=150), subject(1, base=90, tip=150)
        self.check([], {"scope": "merged", "about": now}, about=now)
        self.check(["unit"], {"scope": "merged", "about": other}, about=now, text="did not run")
        self.check([], {"scope": "merged", "outcome": "failed", "about": other}, {}, about=now)
        self.check(["unit"], {"scope": "merged", "about": other}, {}, about=now, floor=HIGH, gates={"unit": UNIT}, text="run it with --merged")

    def test_high_risk_needs_all_of_them_on_what_will_be_merged(self):
        slow = {"name": "slow", "argv": ("npm", "run", "e2e")}
        self.check(["slow"], {}, floor=HIGH)
        self.check([], {}, dict(slow), floor=HIGH)
        moved = subject(1, tip=150)
        self.check(["unit", "slow"], {}, dict(slow), about=moved, floor=HIGH, text="run it with --merged")
        self.check([], {"scope": "merged", "about": moved}, dict(slow, scope="merged", about=moved), about=moved, floor=HIGH)
        self.check([], {}, about=moved)

    def test_the_merge_may_have_a_command_of_its_own(self):
        """Each command counts on the tree that it is declared for, and on no other."""
        gates, moved = {"unit": dict(UNIT, merged_argv=["sh", "merged.sh"])}, subject(1, tip=150)
        own, plain = {"argv": ("sh", "merged.sh"), "about": moved}, {"about": moved}
        check = lambda expected, *runs, **more: self.check(expected, *map(dict, runs), about=moved, gates=gates, **more)  # noqa: E731
        check([], dict(own, scope="merged"), floor=HIGH)
        check(["unit"], dict(plain, scope="merged"), floor=HIGH, text="did not run")
        check(["unit"], dict(plain, scope="merged"), dict(plain), floor=HIGH, text="run it with --merged")
        check(["unit"], dict(own), text="did not run")
        check([], dict(plain))
        check([], dict(own, scope="merged"), dict(plain, outcome="failed"))
        check(["unit"], dict(own, scope="merged", outcome="failed"), dict(plain), text="merged tree ended with failed")
        check(["unit"], dict(own, scope="merged", authority="ad_hoc"), floor=HIGH)
        check(["unit"], dict(own, scope="merged", argv=("sh", "merged.sh", "--quick")), floor=HIGH)
        check(["unit"], dict(own, scope="merged", config=oid(78)), floor=HIGH)
        self.check(["unit"], dict(own, scope="merged"), about=moved, floor=HIGH, gates={"unit": UNIT}, text="did not run")

    def test_none_is_declared(self):
        self.check([], gates={})
        self.check(["*"], gates={}, floor=HIGH, text="no_base_gates")
        self.check(["*"], gates={}, floor=HIGH, text="--gate '*'")

    def test_a_waiver_names_them(self):
        history = History()
        history.review(subject(1))
        history.review(subject(1), source="host")
        history.waive(subject(1), "gates_missing", gates=["unit"])
        found = evaluate(situation(history, subject(1), floor=HIGH, gates={"unit": UNIT, "slow": SLOW}))
        self.assertEqual([hold.items for hold in found.holds], [("slow",)])
        history.waive(subject(1), "gates_missing", gates=["*"], config=None)
        self.assertEqual(holds(history, subject(1), floor=HIGH, config_oid=None), [])

    def test_a_waiver_is_for_the_gates_as_the_target_declared_them_then(self):
        history = History()
        history.review(subject(1))
        history.waive(subject(1), "gates_missing", gates=["unit"])
        self.assertEqual(holds(history, subject(1), gates={"unit": UNIT}), [])
        self.assertEqual(holds(history, subject(1), gates={"unit": dict(UNIT, argv=["true"])}, config_oid=oid(78)), ["gates_missing"])
        history = History()
        history.review(subject(1))
        history.review(subject(1), source="host")
        history.waive(subject(1), "gates_missing", gates=["*"], config=None)
        self.assertEqual(holds(history, subject(1), floor=HIGH, config_oid=None), [])
        self.assertEqual(holds(history, subject(1), floor=HIGH, gates={"unit": UNIT}), ["gates_missing"], "there are gates now")
        history.receipts[-1]["body"].pop("config_oid")  # one of the first version did not say it
        self.assertEqual(holds(history, subject(1), floor=HIGH, gates={"unit": UNIT}), ["gates_missing"])

    def test_a_waiver_of_a_gate_ends_when_the_target_moves(self):
        """Its .ahoo-swarm.json is the same as before, and what the change will be merged with is not."""
        history = History()
        history.review(subject(1))
        history.waive(subject(1, tip=150), "gates_missing", gates=["unit"])
        self.assertEqual(holds(history, subject(1, tip=150), gates={"unit": UNIT}), [])
        self.assertEqual(holds(history, subject(1, tip=160), gates={"unit": UNIT}), ["gates_missing"])


class Others(unittest.TestCase):
    def approved(self):
        history = History()
        history.review(subject(1))
        return history

    def test_order_and_everything_at_once(self):
        history = History()
        history.review(subject(1), outcome="changes_requested", findings=[finding()], reviewed_from=oid(900))
        history.review(subject(1), reviewed_from=oid(900), not_checkable=("a.png",))
        history.start(subject(1))
        history.add("main_broken", None, {"action": "armed", "target_ref": "refs/remotes/origin/main", "reason": REASON})
        self.assertEqual(holds(history, subject(1), floor=HIGH, corrupt=["x.json"]), [
            "corrupt_receipt", "active_review_in_flight", "main_broken", "open_blocking", "partial_review", "review_missing",
            "second_family_missing", "gates_missing"])

    def test_a_run_that_has_not_ended(self):
        history = self.approved()
        history.start(amended(2))
        self.assertEqual(holds(history, subject(1)), ["active_review_in_flight"])
        history.states[history.receipts[-1]["id"]] = "abandoned"
        found = evaluate(situation(history, subject(1)))
        self.assertEqual(found.holds, [])
        self.assertIn("ended without a result and still counts", found.notes[0])

    def test_a_target_that_is_broken(self):
        history = self.approved()
        body = {"action": "armed", "target_ref": "refs/remotes/origin/main", "reason": REASON}
        history.add("main_broken", None, dict(body, target_ref="refs/remotes/origin/dev"))
        self.assertEqual(holds(history, subject(1)), [])
        history.add("main_broken", None, body)
        self.assertEqual(holds(history, subject(1)), ["main_broken"])
        history.waive(subject(1), "main_broken")
        self.assertEqual(holds(history, subject(1)), [])
        history.add("main_broken", None, body)
        self.assertEqual(holds(history, subject(1)), ["main_broken"], "it broke once more, after the waiver")
        history.add("main_broken", None, dict(body, action="cleared"))
        self.assertEqual(holds(history, subject(1)), [])

    def test_a_waiver_is_for_one_tree_and_one_target(self):
        for hold in ("review_missing", "second_family_missing"):
            history = History()
            history.waive(subject(1), hold)
            self.assertNotIn(hold, holds(history, subject(1), floor=HIGH))
            self.assertIn(hold, holds(history, amended(2), floor=HIGH))
            self.assertIn(hold, holds(history, subject(1, target="refs/remotes/origin/dev"), floor=HIGH))
        history = History()
        history.review(subject(1), reviewed_from=oid(900), not_checkable=("a.png",))
        history.waive(subject(1), "partial_review")
        self.assertEqual(holds(history, subject(1)), ["coverage_gap"])
        history.waive(subject(1), "coverage_gap")
        found = evaluate(situation(history, subject(1)))
        self.assertEqual(found.holds, [])
        self.assertIn("waived by the user: coverage_gap (%s)" % REASON, found.notes)

    def test_rework(self):
        history = History()
        for tree in (1, 2, 3):
            history.review(amended(tree), outcome="changes_requested", findings=[finding()])
        history.review(amended(3), outcome="changes_requested", findings=[finding()])
        self.assertNotIn("rework_cap", holds(history, amended(9)), "three states, one of them twice")
        history.review(amended(4), outcome="changes_requested", findings=[finding()])
        self.assertIn("rework_cap", holds(history, amended(9)))
        history.review(amended(9))
        self.assertIn("rework_cap", holds(history, amended(9)), "it is approved, and findings are open")
        self.assertIn("rework_cap", holds(history, amended(10)))
        history.waive(amended(9), "rework_cap")
        self.assertNotIn("rework_cap", holds(history, amended(10)), "a waiver is for one more")
        history.review(amended(5), outcome="changes_requested", findings=[finding()])
        self.assertIn("rework_cap", holds(history, amended(10)))

    def test_what_ends_the_hold_for_rework(self):
        """All the votes that the risk needs, and nothing open: one approval of two does not."""
        history = History()
        uids = [history.review(amended(tree), outcome="changes_requested", findings=[finding()])["body"]["finding_index"][0]["uid"] for tree in (1, 2, 3, 4)]
        settled = dict.fromkeys(uids, "fixed")
        history.review(amended(9), mode="delta", dispositions=settled)
        self.assertEqual(holds(history, amended(9)), ["review_missing", "rework_cap"])
        history.review(amended(9))
        self.assertEqual(holds(history, amended(9)), [])
        self.assertIn("rework_cap", holds(history, amended(9), floor=HIGH))
        self.assertIn("rework_cap", holds(history, amended(10)), "the next state is another one")
        history.review(amended(9), source="host")
        self.assertNotIn("rework_cap", holds(history, amended(9), floor=HIGH))
        history.review(amended(9), source="host", outcome="changes_requested", findings=[finding("F9")])
        self.assertIn("rework_cap", holds(history, amended(9), floor=HIGH))

    def test_what_can_be_waived_now(self):
        history = History()
        self.assertEqual(policy.waivable(situation(history, subject(1))), {"review_missing": ()})
        now = situation(history, subject(1), floor=HIGH, run_cap=1, corrupt=["x"], gates={"unit": UNIT})
        self.assertEqual(policy.waivable(now), {"review_missing": (), "second_family_missing": (), "gates_missing": ("unit",), "risk_floor": ()})
        history.start(subject(1))
        self.assertIn("run_cap", policy.waivable(now))
        history.waive(subject(1), "run_cap")
        self.assertNotIn("run_cap", policy.waivable(now), "once is enough")
        history.waive(subject(1), "risk_floor")
        self.assertNotIn("risk_floor", policy.waivable(now))
        self.assertNotIn("risk_floor", policy.waivable(situation(History(), subject(1), declared="high")), "what is asked for now is no floor")
        history = History()
        for tree in (1, 2, 3, 4):
            history.review(amended(tree), outcome="changes_requested", findings=[finding()])
        self.assertIn("rework_cap", policy.waivable(situation(history, amended(4))))
        history.waive(amended(4), "rework_cap")
        self.assertNotIn("rework_cap", policy.waivable(situation(history, amended(4))))

    def test_consent_is_the_last_word(self):
        history = History()
        self.assertFalse(policy.has_consent(history.receipts, "claude", "anthropic:api"))
        for action, expected in (("granted", True), ("revoked", False), ("granted", True)):
            history.add("consent", None, {"action": action, "backend": "claude", "destination": "anthropic:api"})
            self.assertEqual(policy.has_consent(history.receipts, "claude", "anthropic:api"), expected)
        self.assertFalse(policy.has_consent(history.receipts, "claude", "gateway:https://g.example"))


class Prelaunch(TempCase):
    def test_what_would_be_wasted(self):
        history = History()
        self.assertEqual(prelaunch(situation(history, subject(1)), "cli"), "routine")
        self.assertRaisesCode("corrupt_receipt", prelaunch, situation(history, subject(1), corrupt=["x"]), "cli")
        run = history.start(subject(1))
        self.assertRaisesCode("active_review_in_flight", prelaunch, situation(history, subject(1)), "cli")
        self.assertEqual(prelaunch(situation(history, subject(1)), "host"), "routine")
        self.assertEqual(prelaunch(situation(history, amended(2)), "cli"), "routine")
        history.states[run["id"]] = "abandoned"
        self.assertRaisesCode("run_cap", prelaunch, situation(history, subject(1), run_cap=1), "cli")
        history.waive(subject(1), "run_cap")
        self.assertEqual(prelaunch(situation(history, amended(2), run_cap=1), "cli"), "routine")
        for tree in (1, 2, 3, 4):
            history.review(amended(tree), outcome="changes_requested", findings=[finding()])
        self.assertRaisesCode("rework_cap", prelaunch, situation(history, amended(9)), "cli")

    def test_a_healthy_change_of_high_risk_gets_all_its_rounds(self):
        """In each round a delta run, one of the host, and a blind one after a failure of the API. What stops it are four states
        with findings, and no count of runs, even with half of the cap that the settings have."""
        for cap in (config.REVIEW["run_cap"], 8):
            history, uids = History(), []

            def launch(source, tree, **more):
                self.assertEqual(prelaunch(situation(history, subject(tree), floor=HIGH, run_cap=cap), source), "high", (cap, source, tree))
                return history.review(subject(tree), source=source, risk="high", **more)

            for tree in (1, 2, 3, 4):
                if uids:
                    launch("cli", tree, mode="delta", dispositions=dict.fromkeys(uids, "fixed"))
                launch("host", tree)
                launch("cli", tree, outcome="backend_failed", reasons=("rate_limited",))
                found = launch("cli", tree, outcome="changes_requested", findings=[finding()])
                uids = [found["body"]["finding_index"][0]["uid"]]
            self.assertEqual(sum(1 for r in history.receipts if r["kind"] == "started"), 15)
            self.assertRaisesCode("rework_cap", prelaunch, situation(history, subject(5), floor=HIGH, run_cap=cap), "cli")

    def capped(self, history, cap, source="cli"):
        """What the cap says to one more run, or None."""
        now = situation(history, subject(1), run_cap=cap)
        self.assertEqual("run_cap" in policy.waivable(now), bool(list(policy._run_cap(policy.Lineage(now)))))
        try:
            prelaunch(now, source)
        except policy.SwarmError as error:
            self.assertEqual((error.code, error.exit), ("run_cap", 21))
            return str(error)
        return None

    def test_which_runs_use_up_the_cap(self):
        history = History()
        history.review(subject(1), outcome="backend_failed", reasons=("api_error",))
        history.review(subject(1), source="host")
        self.assertIsNone(self.capped(history, 1), "neither has cost a run with a result")
        for more in ({}, {"mode": "delta"}, {"outcome": "timeout", "reasons": ("timeout", "no_result")}, {"outcome": "timeout", "reasons": ("idle_timeout",)},
                     {"outcome": "invalid", "reasons": ("isolation_violation", "api_error")}, {"outcome": "backend_failed", "reasons": ("backend_missing",)},
                     {"outcome": "interrupted", "reasons": ("interrupted",)}):
            history = History()
            history.review(subject(1), **more)
            for source in ("cli", "host"):
                self.assertIn("1 runs of the CLI", self.capped(history, 1, source), more)
        history = History()
        history.start(subject(1), state="abandoned")
        self.assertIn("1 runs of the CLI", self.capped(history, 1), "nobody knows what it has cost")

    def test_no_kind_of_run_goes_on_for_ever(self):
        for more in ({"source": "host"}, {"outcome": "backend_failed", "reasons": ("rate_limited",)}):
            history = History()
            for _ in range(5):
                history.review(subject(1), **more)
            self.assertIsNone(self.capped(history, 2), more)
            history.review(subject(1), **more)
            for source in ("cli", "host"):
                self.assertIn("6 runs of every kind", self.capped(history, 2, source), more)
            history.waive(subject(1), "run_cap")
            self.assertIsNone(self.capped(history, 2), "the user allows one more")
            history.review(subject(1), **more)
            self.assertIn("7 runs of every kind", self.capped(history, 2), more)

    def test_high_risk_needs_somebody_who_can_give_the_second_vote(self):
        for family, code in ((None, 1), ("claude", 1), ("gemini", 0)):
            history = History()
            now = situation(history, subject(1), floor=HIGH, host_family=family)
            if code:
                self.assertRaisesCode("independent_reviewer_unavailable", prelaunch, now, "cli")
                history.review(subject(1), source="host")
            self.assertEqual(prelaunch(now, "cli"), "high")

    def test_the_user_can_let_the_second_vote_go(self):
        for family in (None, "claude"):
            history = History()
            now = situation(history, subject(1), floor=HIGH, host_family=family)
            self.assertRaisesCode("independent_reviewer_unavailable", prelaunch, now, "cli")
            history.waive(subject(1), "second_family_missing")
            self.assertEqual(prelaunch(now, "cli"), "high")
            for other in (amended(2), subject(1, target="refs/remotes/origin/dev")):
                self.assertRaisesCode("independent_reviewer_unavailable", prelaunch, situation(history, other, floor=HIGH, host_family=family), "cli")


if __name__ == "__main__":
    unittest.main()
