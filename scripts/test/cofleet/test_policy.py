import sys; sys.dont_write_bytecode = True
import unittest

from _support import REASON, History, TempCase, finding, gap, merged_tree, oid, subject, uid_of

from cofleet import config, policy, ship
from cofleet.policy import Situation, evaluate, prelaunch, relates
from cofleet.receipts import with_earlier_states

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
        self.check(["review_missing"], {"authors": ("claude",)})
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
        self.assertEqual(holds(history, subject(1), floor=HIGH, gates={"unit": UNIT}, codex_enabled=True), ["second_family_missing"],
                         "there is one that did not")

    CODEX = {"family": "openai", "read_evidence": "shell_heuristic", "model": "gpt-6.3-astra"}
    HOST = {"source": "host"}

    def test_a_routine_change_wants_somebody_who_did_not_write_it(self):
        both = ("claude", "gemini")
        for authors, votes, more, expected in (
            (("human",), [{}], {}, []), (("human",), [self.HOST], {}, []),
            (("claude",), [self.HOST], {}, []), (("claude",), [self.CODEX], {"codex_enabled": True}, []), (("gemini",), [{}], {}, []),
            (("claude",), [{}], {"codex_enabled": True, "host_family": None}, ["review_missing"]),
            (both, [{}, self.HOST], {"codex_enabled": True}, ["review_missing"]), (both, [self.CODEX], {"codex_enabled": True}, []),
            # Nobody else can look, so one of the authors does not do, and two of them do.
            (both, [{}], {}, ["review_missing"]), (both, [self.HOST], {}, ["review_missing"]), (both, [{}, self.HOST], {}, []),
            (("claude",), [{}, {}], {"host_family": None}, ["review_missing"]),
        ):
            self.check(expected, *(dict(vote, authors=authors) for vote in votes), **more)

    def test_the_hold_says_who_wrote_it(self):
        history = History()
        history.review(subject(1), authors=("claude",))
        [hold] = evaluate(situation(history, subject(1))).holds
        self.assertIn("of a family that did not write it (claude did)", hold.text)

    def test_a_host_that_wrote_it_is_the_second_vote_only_when_nobody_else_can_be(self):
        history = History()
        history.review(subject(1), authors=("gemini",))
        history.review(subject(1), **self.HOST)
        history.gate(subject(1))

        def found(**more):
            verdict = evaluate(situation(history, subject(1), floor=HIGH, gates={"unit": UNIT}, **more))
            return [hold.code for hold in verdict.holds], sum(note.startswith("independence: session_only (gemini") for note in verdict.notes)

        self.assertEqual(found(), ([], 1), "Codex is not here")
        self.assertEqual(found(codex_enabled=True), (["second_family_missing"], 0), "it is, so it has to look")
        history.consent("revoked", backend="codex", destination="openai:signed-in")
        self.assertEqual(found(codex_enabled=True), ([], 1), "the user has said that nothing may go there")
        history.consent("granted", backend="codex", destination="openai:signed-in")
        history.review(subject(1), **self.CODEX)
        self.assertEqual(found(codex_enabled=True), ([], 0))
        self.assertEqual(policy.Lineage(situation(history, subject(1), codex_enabled=True)).votes("high")[1]["body"]["family"], "openai")

    def test_what_implement_wrote_is_of_claude_whatever_was_said(self):
        """Its receipt is about no commit, so a file of the change ties the two together, and the worktree or a design that names this branch."""
        run, link = "i-" + "1" * 16, {"run_id": "a-" + "1" * 16, "branch": "plan"}
        named = [dict(link, implement_links=[{"branch": "feat/x", "implement_run_id": run}])]
        elsewhere = [dict(link, implement_links=[{"branch": "feat/y", "implement_run_id": run}])]
        for name, wrote, more, is_author in (
            ("here", {}, {}, True), ("here, and it ran out of time", {"outcome": "timeout"}, {}, True), ("another file", {"path": "src/z.py"}, {}, False),
            ("another worktree", {"worktree_id": "w2"}, {}, False), ("another worktree, for this branch", {"worktree_id": "w2"}, {"design_links": named}, True),
            ("another worktree, for another branch", {"worktree_id": "w2"}, {"design_links": elsewhere}, False),
        ):
            history = History()
            history.implement(dict({"path": "src/a.py"}, **wrote).pop("path"), run_id=run, **{key: value for key, value in wrote.items() if key != "path"})
            history.review(subject(1), authors=("gemini",))
            now = situation(history, subject(1), worktree_id="w1", **more)
            self.assertEqual(policy.Lineage(now).authors, {"gemini", "claude"} if is_author else {"gemini"}, name)
            self.assertEqual([hold.code for hold in evaluate(now).holds], ["review_missing"] if is_author else [], name)

    def test_a_run_whose_branch_is_known_is_of_that_branch_alone(self):
        """Its link says so, whatever the worktree is by now, and also when the target has got later work with the same file from others."""
        run = "i-" + "1" * 16

        def link(branch):
            return [{"schema_version": 1, "run_id": run, "branch": branch, "worktree_id": "w1", "created_ns": 1}]

        design = [{"run_id": "a-" + "1" * 16, "branch": "plan", "implement_links": [{"branch": "feat/x", "implement_run_id": run}]}]
        for name, wrote_in, more, is_author in (
            ("here", "w1", {"impl_links": link("feat/x")}, True),
            ("the branch was moved to another worktree", "w2", {"impl_links": link("feat/x")}, True),
            ("another branch of the same worktree", "w1", {"impl_links": link("feat/y")}, False),
            ("that one, and it has landed", "w1", {"impl_links": link("feat/y"), "landed_ns": {"src/a.py": 9}}, False),
            ("a sibling has landed the same file", "w1", {"impl_links": link("feat/x"), "landed_ns": {"src/a.py": 9}}, True),
            ("the same by the word of a design", "w2", {"design_links": design, "landed_ns": {"src/a.py": 9}}, True),
            ("the branch was switched while it ran", "w2", {"impl_links": link("feat/y"), "design_links": design}, True),
            ("designs from before 9 are over, and only a delivered state ends a run", "w1", {"impl_links": link("feat/x"), "design_cutoff": 9}, True),
            ("without a branch nobody knows more than the worktree", "w1", {"impl_links": link(None)}, True),
            ("and that is another one", "w2", {"impl_links": link(None)}, False),
            ("nor then what became of the file", "w1", {"impl_links": link(None), "landed_ns": {"src/a.py": 9}}, False),
        ):
            history = History()
            history.implement("src/a.py", worktree_id=wrote_in, run_id=run)
            self.assertEqual(policy.Lineage(situation(history, subject(1), worktree_id="w1", **more)).authors, {"claude"} if is_author else set(), name)
        self.assertEqual(policy.Lineage(situation(history, subject(1, branch=None), worktree_id="w1", impl_links=link("feat/x"))).authors, set(),
                         "a detached HEAD is of no branch, and --author or the review of the branch says who wrote that")

    def test_only_the_delivery_of_its_own_branch_ends_a_run(self):
        """The branch stands on that of a sibling, so the receipts of both are about this work. What the sibling has delivered was not this run's."""
        history, below = History(), subject(9, branch="feat/a")
        now = subject(1, base=200, commits=below["commits"] + subject(1)["commits"])
        run = history.implement("src/a.py")
        links = [{"run_id": run["id"], "branch": "feat/x"}]
        for branch, is_author in (("feat/a", True), ("feat/x", False)):
            history.review(dict(below, branch=branch), authors=("gemini",))
            landed = frozenset(r["id"] for r in history.receipts if r["subject"])
            found = policy.Lineage(situation(history, now, worktree_id="w1", impl_links=links, delivered_ids=landed))
            self.assertEqual(("claude" in found.authors, len(found.reviews)), (is_author, 1 if is_author else 2), branch)
        again = history.implement("src/a.py")
        found = situation(history, now, worktree_id="w1", impl_links=[*links, {"run_id": again["id"], "branch": "feat/x"}], delivered_ids=landed)
        self.assertIn("claude", policy.Lineage(found).authors, "it has written here again")

    def test_what_comes_late_about_a_delivered_state_makes_it_no_younger(self):
        """A report that is brought in, a gate and a waiver may be about a state from before the run. What came first about it says since when it was there."""
        def authors(history, now, run, **more):
            landed = frozenset(r["id"] for r in history.receipts if r["subject"])
            links = [{"run_id": run["id"], "branch": "feat/x", "worktree_id": "w1", "created_ns": 0}]
            return policy.Lineage(situation(history, now, worktree_id="w1", impl_links=links, delivered_ids=landed, **more)).authors

        for patch in (None, "unbound"):
            before, now = subject(1, patch=patch), subject(2, base=200, patch=patch)
            for name, late in (
                ("a report", lambda history, review: history.review(before, source="host", run_id=review["id"])),
                ("a gate", lambda history, review: history.gate(before)), ("a waiver", lambda history, review: history.waive(before, "run_cap")),
            ):
                for is_first in (True, False):
                    history = History()
                    made = [history.implement("src/a.py") if is_run else history.start(before, source="host") for is_run in (is_first, not is_first)]
                    run, review = made if is_first else reversed(made)
                    late(history, review)
                    design = {"run_id": "a-" + "1" * 16, "branch": "feat/x", "implement_links": [{"branch": "feat/x", "implement_run_id": run["id"]}]}
                    for more in ({}, {"design_links": [design], "design_cutoff": history.receipts[-1]["created_ns"]}):
                        self.assertEqual(authors(history, now, run, **more), set() if is_first else {"claude"}, (patch, name, is_first, bool(more)))

        history = History()
        history.review(subject(1, patch="unbound"))
        run = history.implement("src/a.py")
        history.review(subject(3, patch="unbound"))
        self.assertEqual(authors(history, subject(2, base=200, patch="unbound"), run), set(), "two states without an id are two, and the second one came after the run")

    def test_a_run_without_a_receipt_may_have_written_all_of_it(self):
        """It crashed, or it still goes on. Its link says for which branch that is, and nothing says what it wrote or when it ended."""
        now = subject(1, base=200)

        def link(branch="feat/x", run="i-" + "f" * 16):
            return {"schema_version": 1, "run_id": run, "branch": branch, "worktree_id": "w1", "created_ns": 0}

        def authors(history, one, place="w1"):
            landed = frozenset(r["id"] for r in history.receipts if r["subject"])
            return policy.Lineage(situation(history, now, worktree_id=place, impl_links=[one], delivered_ids=landed)).authors

        for name, branch, place, is_author in (
            ("its branch", "feat/x", "w1", True), ("its branch, which is in another worktree by now", "feat/x", "w2", True), ("another branch", "feat/y", "w1", False),
            ("on no branch, and here", None, "w1", True), ("on no branch, and elsewhere", None, "w2", False),
        ):
            self.assertEqual(authors(History(), link(branch), place), {"claude"} if is_author else set(), name)
        for branch in ("feat/x", None):
            history = History()
            history.review(subject(9))
            self.assertEqual(authors(history, link(branch)), {"claude"}, "a review of what was there before began after the run did, and that has landed")
            history.implement("src/z.py", worktree_id="w2")
            history.review(subject(8))
            self.assertEqual(authors(history, link(branch)), {"claude"}, "a run in another worktree does not tell that this one is over")
            history.implement("src/z.py")
            self.assertEqual(authors(history, link(branch)), {"claude"}, "now it is over, and nothing from after that has landed")
            history.review(subject(7))
            self.assertEqual(authors(history, link(branch)), set(), "and now it has")
        history = History()
        self.assertEqual(authors(history, link(run=history.implement()["id"])), set(), "one that has ended and wrote nothing")
        history = History()
        history.review(now, authors=("gemini",))
        for links, expected in (([], []), ([link()], ["review_missing"])):
            self.assertEqual(holds(history, now, worktree_id="w1", impl_links=links), expected, "an approval by Claude does not do for what Claude may have written")

    def test_what_implement_wrote_for_the_change_before_is_no_part_of_this_one(self):
        history = History()
        history.implement("src/a.py")
        history.review(subject(9))
        landed = frozenset(r["id"] for r in history.receipts if r["subject"])
        history.review(subject(1, base=200), authors=("gemini",))
        for more, expected in (({}, ["review_missing"]), ({"delivered_ids": landed}, []), ({"design_cutoff": 1}, [])):
            self.assertEqual(holds(history, subject(1, base=200), worktree_id="w1", **more), expected, more)
        history.implement("src/a.py")
        self.assertEqual(holds(history, subject(1, base=200), worktree_id="w1", delivered_ids=landed), ["review_missing"], "it has written here again")

    def test_what_implement_wrote_for_another_branch_of_this_checkout_ends_with_the_landing_of_that(self):
        """None of the receipts of the other branch is about this one, so it is told by the file, and for each file by itself."""
        history, now = History(), subject(1, base=200, branch="feat/b", files=("src/a.py", "src/b.py"))
        history.implement("src/a.py", "src/z.py")
        landed = history.review(subject(9, branch="feat/a"))["created_ns"]
        history.review(now, authors=("gemini",))
        self.assertEqual([r["created_ns"] for r in policy.Lineage(situation(history, now)).reviews], [landed + 2], "the other one is no part of this work")
        for landed_ns, expected in (({}, ["review_missing"]), ({"src/a.py": landed}, []), ({"src/b.py": landed}, ["review_missing"])):
            self.assertEqual(holds(history, now, worktree_id="w1", landed_ns=landed_ns), expected, landed_ns)
        history.implement("src/b.py")
        self.assertEqual(holds(history, now, worktree_id="w1", landed_ns={"src/a.py": landed}), ["review_missing"], "it has written here now")

    def test_claude_refuses_to_look(self):
        """A blind look of Codex and one of the host stand for it together, when they did not both write the change. No delta run does."""
        refused = {"outcome": "invalid", "reasons": ("refused_by_model",), "risk": "high"}
        both = ["review_missing", "second_family_missing"]
        for votes, expected in (
            ([refused], both), ([self.CODEX, self.HOST], ["review_missing"]), ([refused, self.CODEX], ["review_missing"]), ([refused, self.HOST], ["review_missing"]),
            ([refused, self.CODEX, self.HOST], []), ([self.HOST, self.CODEX, refused], []),
            ([refused, dict(self.CODEX, mode="delta"), self.HOST], ["review_missing"]), ([refused, self.CODEX, dict(self.HOST, mode="delta")], ["review_missing"]),
            ([refused, self.CODEX, dict(self.HOST, family="openai")], ["review_missing"]), ([refused, self.CODEX, dict(self.HOST, family="other")], ["review_missing"]),
            ([refused, self.CODEX, dict(self.HOST, reviewed_from=oid(900))], ["partial_review", "review_missing"]),
        ):
            self.check(expected, *votes, floor=HIGH, codex_enabled=True)
        for authors, expected in ((("gemini",), []), (("openai",), []), (("claude",), []), (("gemini", "openai"), ["review_missing"])):
            self.check(expected, dict(refused, authors=authors), self.CODEX, self.HOST, floor=HIGH, codex_enabled=True)

    def test_a_refusal_is_told_and_is_for_one_tree(self):
        history = History()
        for tree in (1, 2):
            history.review(subject(tree), **self.CODEX)
            history.review(subject(tree), **self.HOST)
            history.gate(subject(tree))
        history.review(subject(1), outcome="invalid", reasons=("refused_by_model",))
        known = {"floor": HIGH, "gates": {"unit": UNIT}, "codex_enabled": True}
        found = evaluate(situation(history, subject(1), **known))
        self.assertEqual((found.holds, sum(note.startswith("claude_refused_degraded: ") for note in found.notes)), ([], 1))
        self.assertEqual(holds(history, subject(2), **known), ["review_missing"])

    def test_an_approval_that_began_elsewhere(self):
        # A deletion of 386 lines was approved from a later commit, and a target that moved changes the merge base too.
        self.check(["partial_review", "review_missing"], {"reviewed_from": oid(900)})
        self.check([], {"reviewed_from": oid(900)}, {})
        self.check(["partial_review", "review_missing"], {}, about=subject(1, base=200))

    def test_what_nobody_could_read(self):
        self.check(["coverage_gap"], {"not_checkable": ("logo.png",)})
        self.check([], {"not_checked": ({"surface": "the schema", "reason": "absent", "material": True},)})
        found = evaluate(situation(History(), subject(1)))
        history = History()
        review = history.review(subject(1), not_checked=({"surface": "the schema", "reason": "absent", "material": True},))
        found = evaluate(situation(history, subject(1)))
        self.assertEqual(found.holds, [])
        self.assertIn("not_checked_material: the schema (%s)" % review["id"], found.notes)
        self.check([], {"not_checked": ({"surface": "the build", "reason": "no shell", "material": False},)})
        self.check([], {"not_checkable": ("logo.png",)}, {})
        self.check([], {}, {"not_checkable": ("logo.png",)})

    def test_a_waiver_of_a_gap_ends_with_the_next_approval_that_has_one(self):
        history = History()
        history.review(subject(1), not_checkable=("logo.png",))
        history.waive(subject(1), "coverage_gap")
        self.assertEqual(holds(history, subject(1)), [])
        history.review(subject(1), not_checkable=("schema.bin",))
        self.assertEqual(holds(history, subject(1)), ["coverage_gap"], "nobody has shown this one to the user")
        history.waive(subject(1), "coverage_gap")
        self.assertEqual(holds(history, subject(1)), [])

    def test_a_waiver_of_a_gap_is_for_each_vote_by_itself(self):
        for later in ((), ("schema.bin",)):
            history = History()
            history.review(subject(1), not_checkable=("logo.png",))
            history.gate(subject(1))
            history.waive(subject(1), "coverage_gap")
            history.review(subject(1), source="host", not_checkable=later)
            found = evaluate(situation(history, subject(1), floor=HIGH, gates={"unit": UNIT})).holds
            self.assertEqual([hold.code for hold in found], ["coverage_gap"] if later else [], "a later vote without a gap takes nothing back")
            for hold in found:
                self.assertIn("schema.bin (binary)", hold.text)
                self.assertNotIn("logo.png", hold.text, "that one was let go")

    def test_a_waiver_of_a_gap_is_for_the_gaps_that_it_names(self):
        """Another vote was there already when it was written, with a gap that nobody had shown to the user."""
        history = History()
        history.review(subject(1), not_checkable=("logo.png",))
        history.review(subject(1), source="host", not_checkable=("schema.bin",))
        history.gate(subject(1))
        now = situation(history, subject(1), floor=HIGH, gates={"unit": UNIT})
        self.assertEqual(policy.waivable(now)["coverage_gap"], ("logo.png (binary)", "schema.bin (binary)"))
        for named, left in ((["logo.png (binary)"], ["schema.bin (binary)"]), (["something else"], ["schema.bin (binary)"]), (["schema.bin (binary)"], [])):
            history.waive(subject(1), "coverage_gap", gaps=named)
            self.assertEqual([(hold.code, hold.items) for hold in evaluate(now).holds], [("coverage_gap", (one,)) for one in left], named)

    def test_a_waiver_of_a_gap_is_for_the_approval_that_it_names(self):
        """On routine risk the last approval is relied on. With a higher risk that of the CLI is as well, which leaves open the same and was
        never shown to the user. A waiver from before they named the approvals goes by the words alone."""
        cli, host = "r-%016x" % 2, "r-%016x" % 4
        for named, left in ((["%s: schema.bin (binary)" % host], [cli]),
                            (["%s: schema.bin (binary)" % cli, "%s: schema.bin (binary)" % host], []),
                            (["schema.bin (binary)"], []), (None, []),
                            (["%s: build.bin (binary)" % host], [cli, host]), (["r-%016x: schema.bin (binary)" % 9], [cli, host])):
            history = History()
            made = [history.review(subject(1), source=source, not_checkable=("schema.bin",))["id"] for source in ("cli", "host")]
            self.assertEqual(made, [cli, host])
            history.gate(subject(1))
            routine, high = (situation(history, subject(1), gates={"unit": UNIT}, **more) for more in ({}, {"floor": HIGH}))
            self.assertEqual([list(policy.gaps_by_vote(policy.Lineage(now), risk)) for now, risk in ((routine, "routine"), (high, "high"))], [[host], [cli, host]])
            history.waive(subject(1), "coverage_gap", gaps=named)
            self.assertEqual(holds(history, subject(1), gates={"unit": UNIT}), ["coverage_gap"] if host in left else [], named)
            self.assertEqual(list(policy.gaps_by_vote(policy.Lineage(high), "high")), left, named)
            self.assertEqual([hold.code for hold in evaluate(high).holds], ["coverage_gap"] if left else [], named)

    def test_waiving_open_blocking_counts_review_as_approved(self):
        """A changes_requested review whose blocking findings are all waived clears second_family_missing too."""
        history = History()
        ours = history.review(subject(1), family="claude")
        theirs = history.review(subject(1), outcome="changes_requested", findings=[finding("F1", "high")], **SecondDelta.CODEX)
        uid = theirs["body"]["finding_index"][0]["uid"]
        history.gate(subject(1))
        self.assertEqual(holds(history, subject(1), floor=HIGH, gates={"unit": UNIT}), ["open_blocking", "second_family_missing"])
        history.waive(subject(1), "open_blocking", uids=[uid])
        now = situation(history, subject(1), floor=HIGH, gates={"unit": UNIT})
        self.assertEqual(evaluate(now).holds, [])
        self.assertEqual(policy.Lineage(now).votes("high"), (ours, theirs))

    def test_the_risk_is_the_highest_that_anybody_said(self):
        history = History()
        history.review(subject(1), risk="high")
        found = evaluate(situation(history, amended(2), declared="routine"))
        self.assertEqual((found.risk, found.reasons), ("high", ["declared: --risk high"]))
        history.waive(amended(2), "risk_floor")
        self.assertEqual(evaluate(situation(history, amended(2), floor=HIGH)).risk, "routine")
        self.assertEqual(evaluate(situation(history, amended(2), floor=HIGH, declared="high")).risk, "high")
        self.assertEqual(evaluate(situation(history, amended(3), floor=HIGH)).risk, "high", "the waiver ends with its tree")


class Delta(unittest.TestCase):
    """A delta run in the place of the first vote on high risk: a blind run has read the change before, and the host has looked blindly."""

    KNOWN = {"floor": HIGH, "gates": {"unit": UNIT}}

    def reworked(self, anchor=None, delta=None, host=None):
        """What a blind run has found in tree 1 is settled in tree 2, by a delta run beside the host. (history, blind review, delta review)"""
        history = History()
        first = history.review(subject(1), **dict({"outcome": "changes_requested", "findings": [finding()], "risk": "high"}, **(anchor or {})))
        settled = {entry["uid"]: "fixed" for entry in first["body"]["finding_index"]}
        run = history.review(subject(2), **dict({"mode": "delta", "dispositions": settled}, **(delta or {})))
        history.review(subject(2), **dict({"source": "host"}, **(host or {})))
        history.gate(subject(2))
        return history, first, run

    def held(self, history, about=None, **more):
        return holds(history, about or subject(2), **dict(self.KNOWN, **more))

    def without_host(self, **more):
        """The same, and nobody of a second family has looked."""
        history, first, run = self.reworked(**more)
        history.receipts[:] = [r for r in history.receipts if r["kind"] not in ("started", "review") or r["body"]["source"] == "cli"]
        return history, first, run

    def test_with_a_blind_approval_of_the_host_it_is_enough(self):
        history, first, run = self.reworked()
        found = evaluate(situation(history, subject(2), **self.KNOWN))
        self.assertEqual((found.risk, found.holds), ("high", []))
        self.assertIn("first_vote: delta run %s, after the blind review %s" % (run["body"]["run_id"], first["id"]), found.notes)
        self.assertFalse([note for note in found.notes if note.startswith("second_vote: ")], "the host has looked blindly")
        line = policy.Lineage(situation(history, subject(2), **self.KNOWN))
        self.assertEqual((line.votes("high"), line.settling_votes("claude")), ((run, history.receipts[-2]), [run]))
        self.assertNotIn(run, line.approvals() + line.first_votes("high"), "it approves nothing by itself")
        self.assertNotIn(run, line.second_votes("gemini"))
        self.assertTrue(line.is_settled("high"))

    def test_what_the_delta_run_has_to_be(self):
        for delta, fits in (
            ({}, True), ({"not_checked": (gap("the tone", material=False),)}, True), ({"not_checked": (gap("the schema"),)}, False),
            ({"not_checkable": ("logo.png",)}, False), ({"unread": ("src/a.py",)}, False), ({"model": None}, False), ({"source": "host"}, False),
            ({"read_evidence": "shell_heuristic"}, False), ({"read_evidence": "none"}, False), ({"reviewed_from": oid(900)}, False),
            ({"outcome": "changes_requested"}, False), ({"outcome": "invalid"}, False), ({"mode": "guided"}, False),
        ):
            self.assertEqual("review_missing" not in self.held(self.reworked(delta=delta)[0]), fits, delta)
        self.assertIn("review_missing", self.held(self.reworked()[0], about=subject(3)), "it is about the tree that it saw")

    def test_what_it_builds_on(self):
        for anchor, fits in (
            ({}, True), ({"outcome": "approved", "findings": []}, True), ({"not_checkable": ("logo.png",)}, True), ({"outcome": "redesign_required"}, False),
            ({"outcome": "invalid"}, False), ({"outcome": "timeout"}, False), ({"unread": ("src/a.py",)}, False), ({"mode": "delta"}, False),
            ({"mode": "guided"}, False), ({"source": "host"}, False), ({"read_evidence": "shell_heuristic"}, False), ({"reviewed_from": oid(900)}, False),
            ({"not_checked": (gap("the tone", material=False),)}, True), ({"not_checked": (gap("the schema"),)}, True), ({"not_checkable": ("src/a.py",)}, True),
        ):
            history, first, _ = self.reworked(anchor=anchor)
            line = policy.Lineage(situation(history, subject(2)))
            self.assertEqual([line.blind_anchor(family) for family in ("claude", "openai", "gemini", None)], [first if fits else None, None, None, None], anchor)
            self.assertEqual(self.held(history), [] if fits else ["review_missing"], anchor)

    def test_a_redesign_leaves_nothing_to_build_on(self):
        """Also when the blind review that wanted it ended while a later one was under way: that one did not know of it."""
        history = History()
        runs = {tree: history.start(subject(tree))["id"] for tree in (3, 1)}
        made = [history.review(subject(tree), run_id=runs[tree], outcome=outcome, findings=[finding()])
                for tree, outcome in ((3, "redesign_required"), (1, "changes_requested"))]
        history.review(subject(2), mode="delta", dispositions={review["body"]["finding_index"][0]["uid"]: "fixed" for review in made})
        history.review(subject(2), source="host")
        history.gate(subject(2))
        for vote, expected in (({"mode": "guided"}, ["review_missing"]), (SecondDelta.CODEX, ["review_missing"]), ({}, [])):
            history.review(subject(2), **vote)
            self.assertEqual(self.held(history), expected, vote)

    def test_an_older_blind_run_does_not_stand_in_for_the_latest(self):
        """That one began from another merge base or wants a redesign. The one before it would fit, and does not know what it has seen."""
        for more in ({"about": subject(3, base=200)}, {"about": subject(3, base=200), "outcome": "redesign_required"},
                     {"about": subject(3), "outcome": "redesign_required"}):
            history, _, _ = self.reworked()
            self.assertEqual(self.held(history), [])
            history.review(**more)
            self.assertIsNone(policy.Lineage(situation(history, subject(2))).blind_anchor("claude"), more)
            self.assertEqual(self.held(history), ["review_missing"], more)

    def test_a_delta_run_that_was_only_asked_about_the_old_findings(self):
        """As all were before v1.1. It settles these, and nobody has asked it for a word on the rest."""
        for given in ({}, {"index.json": "0" * 64}, None):
            history, _, run = self.reworked()
            [started] = [r for r in history.receipts if r["id"] == run["body"]["run_id"]]
            started["body"].pop("input_sha256")
            started["body"].update({} if given is None else {"input_sha256": given})
            self.assertEqual(self.held(history), ["review_missing"], given)
            line = policy.Lineage(situation(history, subject(2), **self.KNOWN))
            self.assertEqual((line.open_findings(), line.settling_votes("claude")), ([], []), given)

    def test_a_merge_base_that_has_moved(self):
        history, _, _ = self.reworked()
        self.assertIn("review_missing", self.held(history, about=subject(2, base=200)))
        self.assertIsNone(policy.Lineage(situation(history, subject(2, base=200))).blind_anchor("claude"))
        self.assertEqual(self.held(history, about=subject(2, tip=150)), ["gates_missing"], "a target that has moved alone is for the gates")

    def test_a_second_family_has_to_be_there(self):
        history, _, _ = self.without_host()
        self.assertEqual(self.held(history), ["review_missing", "second_family_missing"])
        history.waive(subject(2), "second_family_missing")
        self.assertEqual(self.held(history), ["review_missing"], "the user let the second vote go, and not both")
        for host, expected in (
            ({"mode": "delta"}, ["review_missing", "second_family_missing"]), ({"family": "claude"}, ["review_missing", "second_family_missing"]),
            ({"outcome": "invalid"}, ["review_missing", "second_family_missing"]), ({"family": "openai"}, []),
            ({"not_checkable": ("schema.bin",)}, ["coverage_gap"]),
            ({"not_checked": (gap("the schema"),)}, []),
        ):
            self.assertEqual(self.held(self.reworked(host=host)[0]), expected, host)
        history, _, _ = self.reworked(host={"reviewed_from": oid(900)})
        history.waive(subject(2), "partial_review")
        self.assertEqual(self.held(history), ["review_missing"], "a part of the change is not enough here, whatever was waived")

    def test_it_hides_no_gap_of_a_blind_approval(self):
        history, _, _ = self.reworked()
        blind = history.review(subject(2), not_checkable=("logo.png",))
        found = evaluate(situation(history, subject(2), **self.KNOWN))
        self.assertEqual([(hold.code, hold.items) for hold in found.holds], [("coverage_gap", ("logo.png (binary)",))])
        self.assertFalse([note for note in found.notes if note.startswith("first_vote: ")])
        line = policy.Lineage(situation(history, subject(2), **self.KNOWN))
        self.assertEqual((line.first_votes("high"), line.votes("high")[0], line.settling_votes("claude")), ([blind], blind, []))
        history, first, _ = self.reworked(delta={"mode": "guided"})
        blind = history.review(subject(2), not_checkable=("logo.png",))
        after = history.review(subject(2), mode="delta", dispositions={first["body"]["finding_index"][0]["uid"]: "fixed"})
        line = policy.Lineage(situation(history, subject(2), **self.KNOWN))
        self.assertEqual((line.votes("high")[0], line.settling_votes("claude")), (blind, [after]), "nor does one that builds on it")
        self.assertEqual(self.held(history), ["coverage_gap"])

    def test_a_blind_run_that_ended_after_it_began_is_none_to_build_on(self):
        """One of the final tree that does not say what it wants takes back the vote of the delta run before it."""
        history, _, _ = self.reworked()
        self.assertEqual(self.held(history), [])
        history.review(subject(2), outcome="changes_requested")
        self.assertEqual(self.held(history), ["review_missing"])

    def test_a_part_that_the_user_let_go_hides_no_gap_of_the_whole(self):
        """The host has looked twice: at all of the change, but for a binary, and at a part of it without a gap. The delta run counts
        beside the first one alone, so that is the vote whose gaps hold, and the one that a delivery names."""
        history, _, run = self.without_host()
        whole = history.review(subject(2), source="host", not_checkable=("schema.bin",))
        history.review(subject(2), source="host", reviewed_from=oid(900))
        history.waive(subject(2), "partial_review")
        now = situation(history, subject(2), **self.KNOWN)
        self.assertEqual([(hold.code, hold.items) for hold in evaluate(now).holds], [("coverage_gap", ("schema.bin (binary)",))])
        history.waive(subject(2), "coverage_gap", gaps=["schema.bin (binary)"])
        self.assertEqual(evaluate(now).holds, [])
        self.assertEqual(policy.Lineage(now).votes("high"), (run, whole))
        self.assertEqual(ship._evidence_ids(now, "high")[0], sorted([run["id"], whole["id"]]))

    def test_it_ends_with_the_next_finding_elsewhere(self):
        """Work went on to tree 3, where something was found, and back to tree 2. What was said there before is worth nothing now."""
        history, _, _ = self.reworked()
        later = history.review(subject(3), outcome="changes_requested", findings=[finding("F2")])
        uid = later["body"]["finding_index"][0]["uid"]
        self.assertEqual(self.held(history), ["open_blocking", "review_missing", "second_family_missing"])
        history.review(subject(2), source="host")
        self.assertEqual(self.held(history), ["open_blocking", "review_missing"])
        history.review(subject(2), mode="delta", dispositions={uid: "fixed"})
        self.assertEqual(self.held(history), ["review_missing"], "it closes the finding, and the one try for a vote on tree 2 was before")
        history.review(subject(2))
        self.assertEqual(self.held(history), [])

    def test_a_routine_change_needs_nobody_beside_it(self):
        routine = {"floor": ("routine", [])}
        self.assertEqual(self.held(self.without_host()[0], **routine), ["review_missing", "second_family_missing"], "high was said")
        self.assertEqual(self.held(self.without_host(anchor={"risk": "routine"})[0], **routine), [])

    def test_it_ends_the_hold_for_rework_too(self):
        history = History()
        found = [history.review(subject(tree), outcome="changes_requested", findings=[finding()]) for tree in (1, 2, 3, 4)]
        settled = {review["body"]["finding_index"][0]["uid"]: "fixed" for review in found}
        history.review(subject(9), mode="delta", dispositions=settled)
        history.gate(subject(9))
        self.assertIn("rework_cap", self.held(history, about=subject(9)))
        history.review(subject(9), source="host")
        self.assertEqual(self.held(history, about=subject(9)), [], "also after so many rounds")


class SecondDelta(unittest.TestCase):
    """A delta run of Codex in the place of the second vote on high risk: beside a blind run of Claude Code, or beside its delta run."""

    CODEX = {"family": "openai", "read_evidence": "shell_heuristic", "model": "gpt-6.3-astra"}
    BLIND = {"mode": "blind"}
    BOTH = ["review_missing", "second_family_missing"]

    def codex(self, history, about, **more):
        """A review by Codex, whose reads are told by its commands alone."""
        said = dict(self.CODEX, **more)
        run = history.start(about, said.get("source", "cli"), said.get("mode", "blind"), state="finished", backend="codex", destination="openai:signed-in")
        return history.review(about, run_id=run["id"], **said)

    def reworked(self, ours=None, theirs=None, anchor=None, besides=None, at=2):
        """Claude Code has found something in tree 1, and Codex has looked at that too. In tree 2 a delta run of each settles it, unless
        something else is said of one. `besides` is another review of tree 1, after so many of the two. (history, both reviews of tree 1,
        both of tree 2)"""
        history = History()
        looks = [lambda: history.review(subject(1), outcome="changes_requested", findings=[finding()]), lambda: self.codex(history, subject(1), **(anchor or {}))]
        if besides:
            looks.insert(at, lambda: history.review(subject(1), **besides))
        made = [look() for look in looks]
        anchors = [review for number, review in enumerate(made) if not besides or number != at]
        again = {"mode": "delta", "dispositions": {entry["uid"]: "fixed" for review in made for entry in review["body"]["finding_index"]}}
        votes = history.review(subject(2), **dict(again, **(ours or {}))), self.codex(history, subject(2), **dict(again, **(theirs or {})))
        history.gate(subject(2))
        return history, anchors, votes

    def held(self, history, about=None):
        return holds(history, about or subject(2), **Delta.KNOWN)

    def said(self, history):
        """(the votes, what is noted of them, the runs that a delivery names) of a change that nothing holds."""
        now = situation(history, subject(2), **Delta.KNOWN)
        found, line = evaluate(now), policy.Lineage(now)
        self.assertEqual((found.risk, found.holds, line.is_settled("high")), ("high", [], True))
        return line.votes("high"), [note for note in found.notes if "_vote: " in note], ship._evidence_ids(now, "high")[0]

    def test_beside_a_blind_run_of_claude_code(self):
        history, anchors, (blind, delta) = self.reworked(ours=self.BLIND)
        note = "second_vote: delta run %s, after the blind review %s" % (delta["body"]["run_id"], anchors[1]["id"])
        self.assertEqual(self.said(history), ((blind, delta), [note], sorted([blind["id"], delta["id"]])))
        line = policy.Lineage(situation(history, subject(2), **Delta.KNOWN))
        self.assertNotIn(delta, line.approvals() + line.second_votes("claude"), "it approves nothing by itself")

    def test_beside_its_delta_run(self):
        history, anchors, votes = self.reworked()
        self.assertEqual(self.said(history), (votes, [
            "%s: delta run %s, after the blind review %s" % (slot, vote["body"]["run_id"], anchor["id"])
            for slot, vote, anchor in zip(("first_vote", "second_vote"), votes, anchors)], sorted(vote["id"] for vote in votes)))

    def test_a_second_blind_round_takes_nothing_from_them(self):
        history = History()
        found = [history.review(subject(tree), outcome="changes_requested", findings=[finding()]) for tree in (1, 3)]
        self.codex(history, subject(3))
        settled = {review["body"]["finding_index"][0]["uid"]: "fixed" for review in found}
        history.review(subject(2), mode="delta", dispositions=settled)
        self.codex(history, subject(2), mode="delta", dispositions=settled)
        history.gate(subject(2))
        self.assertEqual(self.held(history), [])

    def test_what_the_run_of_codex_has_to_be(self):
        for theirs, fits in (
            ({}, True), ({"not_checked": (gap("the tone", material=False),)}, True), ({"not_checked": (gap("the schema"),)}, False),
            ({"not_checkable": ("logo.png",)}, False), ({"unread": ("src/a.py",)}, False), ({"model": None}, False), ({"source": "host"}, False),
            ({"read_evidence": "none"}, False), ({"read_evidence": "tool_exact"}, False), ({"family": "claude"}, False), ({"family": "gemini"}, False),
            ({"reviewed_from": oid(900)}, False), ({"outcome": "changes_requested"}, False), ({"outcome": "invalid"}, False), ({"mode": "guided"}, False),
        ):
            for ours in ({}, self.BLIND):
                self.assertEqual("second_family_missing" not in self.held(self.reworked(ours, theirs)[0]), fits, (ours, theirs))
        for ours in ({}, self.BLIND):
            history, _, (_, delta) = self.reworked(ours)
            self.assertIn("second_family_missing", self.held(history, subject(3)), "it is about the tree that it saw")
            next(run for run in history.receipts if run["id"] == delta["body"]["run_id"])["body"]["input_sha256"] = {}
            self.assertIn("second_family_missing", self.held(history), "nobody has asked it for more than the old findings")

    def test_what_it_builds_on(self):
        for anchor, fits in (
            ({}, True), ({"outcome": "changes_requested", "findings": [finding("F2")]}, True), ({"not_checkable": ("logo.png",)}, True),
            ({"outcome": "redesign_required"}, False), ({"outcome": "timeout"}, False), ({"unread": ("src/a.py",)}, False), ({"mode": "delta"}, False),
            ({"mode": "guided"}, False), ({"source": "host"}, False), ({"family": "claude"}, False), ({"read_evidence": "tool_exact"}, False),
            ({"reviewed_from": oid(900)}, False),
        ):
            for ours, missing in (({}, self.BOTH), (self.BLIND, ["second_family_missing"])):
                self.assertEqual(self.held(self.reworked(ours, anchor=anchor)[0]), [] if fits else missing, (ours, anchor))

    def test_an_approach_that_nobody_has_seen_blindly(self):
        """The host wanted another one of the very tree of both blind reviews. Two delta runs would be all that has looked at the new one."""
        wanted = {"source": "host", "outcome": "redesign_required", "findings": [finding("R1")]}
        for at in (0, 1, 2):
            history, _, _ = self.reworked(besides=wanted, at=at)
            self.assertEqual(self.held(history), self.BOTH, at)
        history.review(subject(2), source="host")
        self.assertEqual(self.held(history), ["review_missing"], "that the host has seen it does not do")
        history.review(subject(2))
        self.assertEqual(self.held(history), [], "now Claude Code has")
        self.assertEqual(self.held(self.reworked(self.BLIND, besides=wanted)[0]), ["second_family_missing"], "nor does a delta run of Codex beside that")
        for more, expected in (({"mode": "guided"}, self.BOTH), ({"mode": "delta"}, self.BOTH), ({"outcome": "invalid"}, []), ({"outcome": "changes_requested"}, [])):
            self.assertEqual(self.held(self.reworked(besides=dict(wanted, **more))[0]), expected, more)

    def overlapping(self, at):
        """The host begins to look at tree 3 before Claude Code and Codex look at tree 1, and wants another approach after so many steps of
        these two: each of them begins, and then each of them ends. In tree 2 a delta run of each settles it all."""
        history, runs, made = History(), {}, {}
        looks = {"host": {"source": "host", "outcome": "redesign_required", "findings": [finding("R1")]},
                 "claude": {"outcome": "changes_requested", "findings": [finding()]}, "codex": self.CODEX}

        def begin(name):
            place = "openai:signed-in" if name == "codex" else "anthropic:signed-in"
            runs[name] = history.start(subject(3 if name == "host" else 1), looks[name].get("source", "cli"), backend=name, destination=place)

        def end(name):
            made[name] = history.review(runs[name]["subject"], run_id=runs[name]["id"], **looks[name])

        steps = [(begin, "claude"), (begin, "codex"), (end, "claude"), (end, "codex")]
        steps.insert(at, (end, "host"))
        for step, name in [(begin, "host"), *steps]:
            step(name)
        settled = {entry["uid"]: "fixed" for review in made.values() for entry in review["body"]["finding_index"]}
        history.review(subject(2), mode="delta", dispositions=settled)
        self.codex(history, subject(2), mode="delta", dispositions=settled)
        history.gate(subject(2))
        return history

    def test_another_approach_that_was_wanted_while_the_others_looked(self):
        """The host has begun before both of them, so what counts is when it said so: neither of the two knew of that."""
        for at, expected in ((0, []), (1, self.BOTH), (2, self.BOTH), (3, self.BOTH), (4, self.BOTH)):
            history = self.overlapping(at)
            self.assertEqual(self.held(history), expected, at)
        history.review(subject(2), source="host")
        self.assertEqual(self.held(history), ["review_missing"])
        history.review(subject(2))
        self.assertEqual(self.held(history), [], "now Claude Code has seen the new one blindly")

    def test_no_waiver_makes_the_pair_complete(self):
        for alone in ({"theirs": {"mode": "guided"}}, {"ours": {"mode": "guided"}}):
            history, _, _ = self.reworked(**alone)
            self.assertEqual(self.held(history), self.BOTH, alone)
            history.waive(subject(2), "second_family_missing")
            self.assertEqual(self.held(history), ["review_missing"], "the user let the second vote go, and not both")
        history, _, _ = self.reworked(dict(self.BLIND, reviewed_from=oid(900)))
        self.assertEqual(self.held(history), ["partial_review", *self.BOTH])
        history.waive(subject(2), "partial_review")
        self.assertEqual(self.held(history), ["second_family_missing"], "beside a delta run a part of the change is not enough")
        # Nor does one break a pair that needs none.
        history, _, votes = self.reworked()
        history.review(subject(2), source="host", reviewed_from=oid(900))
        self.assertEqual(self.held(history), [])
        history.waive(subject(2), "partial_review")
        self.assertEqual(self.said(history)[0], votes)

    def test_it_hides_no_gap_of_a_blind_approval(self):
        told = {"not_checkable": ("schema.bin",)}
        for ours in ({}, self.BLIND):
            for by_codex in (True, False):
                history, _, votes = self.reworked(ours)
                blind = self.codex(history, subject(2), **told) if by_codex else history.review(subject(2), source="host", **told)
                now = situation(history, subject(2), **Delta.KNOWN)
                self.assertEqual([(hold.code, hold.items) for hold in evaluate(now).holds], [("coverage_gap", ("schema.bin (binary)",))], (ours, by_codex))
                line = policy.Lineage(now)
                self.assertEqual((line.votes("high"), line.settling_votes("openai")), ((votes[0], blind), [] if by_codex else [votes[1]]))
        self.assertEqual(self.held(self.reworked(dict(self.BLIND, **told))[0]), ["coverage_gap"], "nor that of the first vote")

    def test_it_is_never_the_first_vote(self):
        """What Codex has read nobody knows for certain, and what the host has read neither."""
        history, _, _ = self.reworked({"mode": "guided"})
        self.assertEqual(self.held(history), self.BOTH)
        history.review(subject(2), source="host")
        self.assertEqual(self.held(history), ["review_missing"])
        history.review(subject(2))
        self.assertEqual(self.held(history), [])

    def test_who_has_taken_back_the_consent_has_taken_the_vote(self):
        for ours, missing in (({}, self.BOTH), (self.BLIND, ["second_family_missing"])):
            history, _, _ = self.reworked(ours)
            self.assertEqual(self.held(history), [], "nobody has to give one")
            for action, place, expected in (("granted", "openai:signed-in", []), ("revoked", "openai:signed-in", missing), ("granted", "openai:api", []),
                                            ("revoked", "openai:api", missing)):
                history.consent(action, backend="codex", destination=place)
                self.assertEqual(self.held(history), expected, (ours, action, place))

    def test_it_ends_with_the_next_finding_elsewhere(self):
        history, _, _ = self.reworked(self.BLIND)
        later = history.review(subject(3), outcome="changes_requested", findings=[finding("F2")])
        settled = {later["body"]["finding_index"][0]["uid"]: "fixed"}
        history.review(subject(2), mode="delta", dispositions=settled)
        history.review(subject(2))
        self.assertEqual(self.held(history), ["second_family_missing"])
        self.codex(history, subject(2), mode="delta", dispositions=settled)
        self.assertEqual(self.held(history), ["second_family_missing"], "Codex had its one try for a vote on tree 2 before")
        self.codex(history, subject(2))
        self.assertEqual(self.held(history), [])

    def test_it_ends_the_hold_for_rework_too(self):
        history = History()
        self.codex(history, subject(1))
        found = [history.review(subject(tree), outcome="changes_requested", findings=[finding()]) for tree in (1, 2, 3, 4)]
        settled = {review["body"]["finding_index"][0]["uid"]: "fixed" for review in found}
        history.review(subject(9), mode="delta", dispositions=settled)
        history.gate(subject(9))
        self.assertIn("rework_cap", self.held(history, subject(9)))
        self.codex(history, subject(9), mode="delta", dispositions=settled)
        self.assertEqual(self.held(history, subject(9)), [], "also after so many rounds")

    def asked(self, history, backend, source="cli", **more):
        """The findings that a delta run gets, or None when it is refused."""
        try:
            return [row["uid"] for row in policy.to_recheck(situation(history, subject(2), **dict(Delta.KNOWN, **more)), source, backend)]
        except policy.SwarmError as error:
            self.assertEqual(error.code, "nothing_to_recheck")
            return None

    def test_the_second_delta_run_is_asked_what_the_first_one_has_closed(self):
        for alone, first, second in (({"theirs": {"mode": "guided"}}, "claude", "codex"), ({"ours": {"mode": "guided"}}, "codex", "claude")):
            history, anchors, _ = self.reworked(**alone)
            uid = anchors[0]["body"]["finding_index"][0]["uid"]
            self.assertNotIn("open_blocking", self.held(history))
            self.assertEqual((self.asked(history, first), self.asked(history, second)), (None, [uid]), "the first one has given its vote")
            for more in ({"backend": None}, {"source": "host"}, {"floor": ("routine", [])}):
                self.assertIsNone(self.asked(history, **dict({"backend": second}, **more)), more)

    def test_what_the_second_delta_run_says_to_that(self):
        history, anchors, _ = self.reworked(theirs={"mode": "guided"})
        uid = anchors[0]["body"]["finding_index"][0]["uid"]
        self.codex(history, subject(2), mode="delta", dispositions={uid: "fixed"}, not_checked=(gap("the schema"),))
        self.assertEqual((self.held(history), self.asked(history, "codex")), (self.BOTH, None), "with a gap it is no vote, and a blind run is next")
        self.codex(history, subject(2), mode="delta", outcome="changes_requested", dispositions={uid: "open"})
        self.assertIn("open_blocking", self.held(history), "the last word counts")
        self.assertEqual([self.asked(history, backend) for backend in ("claude", "codex")], [[uid], [uid]], "what is open may always be settled")
        self.codex(history, subject(2), mode="delta", dispositions={uid: "fixed"})
        self.assertEqual((self.held(history), self.asked(history, "codex")), (self.BOTH, None), "the finding is closed, and the one try for a vote was the first")
        self.codex(history, subject(2))
        self.assertEqual(self.held(history), [], "the blind run is the vote")

    def test_no_run_is_paid_for_where_the_blind_review_may_not_be_built_on(self):
        """The user has taken Codex back since then."""
        history, anchors, _ = self.reworked(theirs={"mode": "guided"})
        uid = anchors[0]["body"]["finding_index"][0]["uid"]
        self.assertEqual(self.asked(history, "codex"), [uid])
        for action, expected in (("revoked", None), ("granted", [uid])):
            history.consent(action, backend="codex", destination="openai:signed-in")
            self.assertEqual(self.asked(history, "codex"), expected, action)

    def test_no_run_is_paid_for_where_a_blind_one_has_the_place(self):
        with_gap = {"not_checked": (gap("the schema"),)}  # such a delta run settles what was found, and is no vote
        for ours, theirs, host, held, claude, codex in (
            (self.BLIND, {}, False, [], False, False), ({}, {"mode": "guided"}, True, [], False, False), ({}, {}, False, [], False, False),
            (self.BLIND, with_gap, False, ["second_family_missing"], False, False), ({"mode": "guided"}, with_gap, True, ["review_missing"], True, False),
        ):
            history, anchors, _ = self.reworked(ours, theirs)
            if host:
                history.review(subject(2), source="host")
            uid = anchors[0]["body"]["finding_index"][0]["uid"]
            self.assertEqual(self.held(history), held, (ours, theirs, host))
            for backend, is_asked in (("claude", claude), ("codex", codex)):
                self.assertEqual(self.asked(history, backend), [uid] if is_asked else None, (ours, theirs, host, backend))

    def test_a_part_that_the_user_let_go_does_not_have_the_place(self):
        """Claude Code has seen a part of tree 2, and then all of tree 3, from which the work went back. Beside the delta run of Codex that
        part does not do, so a delta run of Claude Code can still complete the pair."""
        history, (first, _), _ = self.reworked({"mode": "guided"})
        history.review(subject(2), reviewed_from=oid(900))
        history.review(subject(3))
        uid = first["body"]["finding_index"][0]["uid"]
        history.waive(subject(2), "partial_review")
        self.assertEqual((self.held(history), self.asked(history, "claude")), (["second_family_missing"], [uid]))
        history.review(subject(2), mode="delta", dispositions={uid: "fixed"})
        self.assertEqual((self.held(history), self.asked(history, "claude")), ([], None))

    def test_where_nothing_was_ever_found_or_the_user_let_it_go(self):
        """Each of them still has its vote to give, and nothing to settle."""
        history = History()
        history.review(subject(1))
        self.codex(history, subject(1))
        self.assertEqual([self.asked(history, backend) for backend in ("claude", "codex")], [[], []])
        uid = history.review(subject(1), outcome="changes_requested", findings=[finding()])["body"]["finding_index"][0]["uid"]
        self.assertEqual(self.asked(history, "codex"), [uid], "it is open")
        history.waive(subject(2), "open_blocking", uids=[uid])
        self.assertEqual(self.asked(history, "codex"), [], "nobody has to settle it any more")

    def test_a_run_beside_it_is_worth_its_price(self):
        """The host is off, and Codex by now too. Its vote is there all the same, so another run can complete the pair."""
        off = dict(Delta.KNOWN, host_family=None, codex_enabled=False)
        history, _, _ = self.reworked({"mode": "guided"})
        self.assertEqual(prelaunch(situation(history, subject(2), **off), "cli", backend="claude"), "high")
        history, _, _ = self.reworked({"mode": "guided"}, {"mode": "guided"})
        with self.assertRaises(policy.SwarmError) as caught:
            prelaunch(situation(history, subject(2), **off), "cli", backend="claude")
        self.assertEqual(caught.exception.code, "independent_reviewer_unavailable")


class RoutineDelta(unittest.TestCase):
    """On routine risk one delta run approves a change alone, when its family wrote no part of it and has looked at it blindly before."""

    def setUp(self):
        self.history = History(is_strict=True)

    def look(self, tree, family="claude", **more):
        """A review by Claude Code, or by Codex."""
        return self.history.review(subject(tree), **dict(SecondDelta.CODEX if family == "openai" else {}, **more))

    def found(self, tree=1, family="claude", **more):
        """A blind one that finds something."""
        return self.look(tree, family, **dict({"outcome": "changes_requested", "findings": [finding()]}, **more))

    def settle(self, *raised, family="claude", **more):
        """A delta run on tree 2, by which all that these have found is fixed."""
        uids = [entry["uid"] for review in raised for entry in review["body"]["finding_index"]]
        return self.look(2, family, **dict({"mode": "delta", "dispositions": dict.fromkeys(uids, "fixed")}, **more))

    def now(self, **more):
        """Tree 2, after whatever was looked at."""
        return situation(self.history, subject(2), **dict({"codex_enabled": True}, **more))

    def held(self, **more):
        return [hold.code for hold in evaluate(self.now(**more)).holds]

    def test_one_clean_run_is_enough(self):
        for family in ("claude", "openai"):
            self.setUp()
            first = self.found(family=family)
            run = self.settle(first, family=family)
            line, found = policy.Lineage(self.now()), evaluate(self.now())
            self.assertEqual((found.risk, found.holds, line.votes("routine"), line.is_settled("routine")), ("routine", [], (run, None), True), family)
            self.assertEqual(line.approvals(), [], "it stands for the vote, and is no blind approval")
            self.assertIn("first_vote: delta run %s, after the blind review %s" % (run["body"]["run_id"], first["id"]), found.notes)

    def test_nobody_approves_what_they_wrote(self):
        first = self.found(authors=("claude",))
        self.look(1, "openai", authors=("claude",))
        self.settle(first, authors=("claude",))
        self.assertEqual(self.held(), ["review_missing"])
        for alone in ({"host_family": None, "codex_enabled": False}, {"host_family": "claude", "codex_enabled": False}):
            self.assertEqual(self.held(**alone), ["review_missing"], "also when nobody else can be asked")
        run = self.settle(first, family="openai", authors=("claude",))
        self.assertEqual(self.held(), [])
        self.assertEqual(policy.Lineage(self.now()).votes("routine"), (run, None))

    def test_what_the_run_has_to_be(self):
        for more, fits in (
            ({}, True), ({"not_checked": (gap("the tone", material=False),)}, True), ({"not_checked": (gap("the schema"),)}, False),
            ({"not_checkable": ("logo.png",)}, False), ({"unread": ("src/a.py",)}, False), ({"model": None}, False), ({"source": "host"}, False),
            ({"read_evidence": "none"}, False), ({"reviewed_from": oid(900)}, False), ({"outcome": "changes_requested"}, False),
            ({"outcome": "invalid"}, False), ({"mode": "guided"}, False), ({"is_dispute": True}, False),
        ):
            self.setUp()
            self.settle(self.found(), **more)
            self.assertEqual("review_missing" not in self.held(), fits, more)

    def test_what_it_builds_on(self):
        for more, fits in (({"not_checked": (gap("the schema"),)}, True), ({"reviewed_from": oid(900)}, False), ({"source": "host"}, False), ({"mode": "delta"}, False)):
            self.setUp()
            self.settle(self.found(**more))
            self.assertEqual("review_missing" not in self.held(), fits, more)

    def test_a_blind_run_that_ends_later_is_none_to_build_on(self):
        """It has seen the final tree. What the delta run had to go by is the one before."""
        self.settle(self.found())
        self.assertEqual(self.held(), [])
        self.look(2, outcome="changes_requested")
        self.assertEqual(self.held(), ["review_missing"], "it wants something, and does not say what")

    def test_a_blind_run_beside_it_is_none_to_build_on(self):
        """Both are under way at once, and the blind one began first and ends first."""
        first = self.found()
        blind, delta = (self.history.start(subject(2), mode=mode) for mode in ("blind", "delta"))
        beside = self.look(2, run_id=blind["id"], outcome="changes_requested")
        self.settle(first, run_id=delta["id"])
        self.assertEqual(policy.Lineage(self.now()).blind_anchor("claude"), beside)
        self.assertEqual(self.held(), ["review_missing"])

    def test_a_redesign_that_any_run_wants_counts(self):
        """One that was told what to look for, or what was found, may see as well that the approach does not do."""
        for mode in ("guided", "delta"):
            for outcome, expected in (("changes_requested", []), ("redesign_required", ["review_missing"])):
                self.setUp()
                first = self.found()
                other = self.look(1, mode=mode, outcome=outcome, findings=[finding("R1")])
                self.settle(first, other)
                self.assertEqual(self.held(), expected, (mode, outcome))
            self.look(2)
            self.assertEqual(self.held(), [], "now somebody has seen the new one blindly")

    def test_after_a_redesign_somebody_has_to_look_blindly(self):
        for outcome, is_held in (("changes_requested", False), ("redesign_required", True)):
            self.setUp()
            first = self.found()
            other = self.history.review(subject(1), source="host", outcome=outcome, findings=[finding("R1")])
            self.settle(first, other)
            self.assertEqual("review_missing" in self.held(), is_held, outcome)
        self.look(2)
        self.assertNotIn("review_missing", self.held())
        self.setUp()
        self.settle(self.found(outcome="redesign_required"))
        self.assertEqual(self.held(), ["review_missing"], "its own one, too")

    def test_a_second_look_at_the_same_tree_takes_no_redesign_back(self):
        """However it was asked: a blind run that began later and wants only a fix says nothing of the approach that somebody has refused."""
        for who in ({}, {"mode": "guided"}, {"mode": "delta"}, {"source": "host"}):
            self.setUp()
            wanted = self.found(outcome="redesign_required", **who)
            self.settle(wanted, self.found())
            self.assertIn("review_missing", self.held(), who)
            self.look(2)
            self.assertNotIn("review_missing", self.held(), who)

    def test_a_second_round_takes_nothing_from_it(self):
        self.settle(self.found(1), self.found(3))
        self.assertEqual(self.held(), [])

    def test_a_fix_that_did_not_do(self):
        """On tree 3 nothing new was found, and the delta run there says that the first finding is open. For the cap only what is found anew counts."""
        first = self.found()
        self.look(3, mode="delta", dispositions={first["body"]["finding_index"][0]["uid"]: "open"}, outcome="changes_requested")
        self.settle(first)
        self.assertEqual((self.held(), len(policy.Lineage(self.now()).blocking_trees())), ([], 1))

    def test_it_hides_no_gap_of_a_blind_approval(self):
        self.settle(self.found())
        theirs = self.look(2, "openai", not_checkable=("schema.bin",))
        self.assertEqual(self.held(), ["coverage_gap"])
        self.assertEqual(policy.Lineage(self.now()).votes("routine"), (theirs, None))

    def test_who_is_asked_for_it(self):
        """Once on a tree, and only while it can still give the vote."""
        def asked(backend):
            try:
                return [row["uid"] for row in policy.to_recheck(self.now(), "cli", backend)]
            except policy.SwarmError as error:
                self.assertEqual(error.code, "nothing_to_recheck")
                return None

        first = self.found(authors=("claude",))
        self.look(1, "openai", authors=("claude",))
        self.settle(first, authors=("claude",))
        self.assertEqual((asked("claude"), asked("codex")), (None, [first["body"]["finding_index"][0]["uid"]]), "it is closed, and the vote is missing")
        self.settle(first, family="openai", authors=("claude",), not_checked=(gap("the schema"),))
        self.assertEqual((self.held(), asked("codex")), (["review_missing"], None), "with a gap it is no vote, and a blind run is next")


class Advice(unittest.TestCase):
    """What a reviewer of medium weight only suspects holds nothing, and is said for as long as it can be true."""

    SAID = "advisory: medium, suspected: src/a.py:1 It breaks"

    def notes(self, history, about, **more):
        return [note for note in evaluate(situation(history, about, **more)).notes if note.startswith("advisory: ")]

    def suspected(self, **more):
        history = History()
        return history, history.review(subject(1), findings=[finding("F1", "medium", evidence="suspected", **more), finding("F2", "minor")])

    def test_it_is_said_once_and_holds_nothing(self):
        history, _ = self.suspected()
        self.assertEqual((holds(history, subject(1)), self.notes(history, subject(1))), ([], [self.SAID]))
        history.review(subject(1), source="host", findings=[finding("G7", "medium", evidence="suspected")])
        self.assertEqual(self.notes(history, subject(1)), [self.SAID], "two reviewers of one mind")
        found = evaluate(situation(history, subject(1))).notes
        self.assertEqual(found[-2:], [self.SAID, "no_gates_declared"])
        self.assertTrue(found[0].startswith("observed_model: "), found)

    def test_what_blocks_is_no_advice(self):
        for severity, evidence, blocks, advised in (
            ("medium", "traced", False, ["advisory: medium, traced: src/a.py:1 It breaks"]),
            ("high", "suspected", True, []),
            ("critical", "suspected", True, []),
            ("minor", "traced", False, []),
        ):
            history = History()
            history.review(subject(1), outcome="changes_requested" if blocks else "approved", findings=[finding("F1", severity, evidence=evidence)])
            self.assertEqual(("open_blocking" in holds(history, subject(1)), self.notes(history, subject(1))), (blocks, advised), (severity, evidence))

    def test_it_ends_with_the_code_that_it_is_about(self):
        two = ("src/a.py", "src/b.py")
        history, _ = self.suspected()
        self.assertEqual(self.notes(history, subject(3, files=two, blobs={"src/a.py": 1})), [self.SAID], "only the other file has changed")
        self.assertEqual(self.notes(history, subject(3, files=two, blobs={"src/a.py": 2})), [])
        history = History()
        history.review(subject(1, files=two), findings=[finding("F1", "medium", evidence="suspected")])
        self.assertEqual(self.notes(history, subject(4, files=("src/b.py",))), [], "the change does not touch it any more")

    def test_about_a_file_that_the_change_does_not_touch_or_about_none(self):
        history, _ = self.suspected(file="src/z.py")
        self.assertEqual(len(self.notes(history, subject(2))), 1, "it is that of the merge base, which is the same")
        self.assertEqual(self.notes(history, subject(2, base=200)), [])
        history, _ = self.suspected(file="")
        self.assertEqual(self.notes(history, subject(1)), ["advisory: medium, suspected: -:1 It breaks"])
        self.assertEqual(self.notes(history, subject(2)), [])

    def test_a_delta_run_is_not_asked_about_it(self):
        history, _ = self.suspected()
        with self.assertRaises(policy.SwarmError) as caught:
            policy.to_recheck(situation(history, amended(2)), "cli")
        self.assertEqual(caught.exception.code, "nothing_to_recheck")
        both = [finding("F1", "medium", evidence="suspected"), finding("F2")]
        uid = history.review(subject(1), outcome="changes_requested", findings=both)["body"]["finding_index"][1]["uid"]
        self.assertEqual([row["uid"] for row in policy.to_recheck(situation(history, amended(2)), "cli")], [uid])

    def test_a_receipt_from_before_keeps_its_word(self):
        """Legacy receipts with blocking=True on medium findings are treated as advisory-only, never blocking."""
        history, review = self.suspected()
        review["body"]["finding_index"][0]["blocking"] = True
        self.assertEqual((holds(history, subject(1)), self.notes(history, subject(1))), ([], [self.SAID]))
        with self.assertRaises(policy.SwarmError) as caught:
            policy.to_recheck(situation(history, amended(2)), "cli")
        self.assertEqual(caught.exception.code, "nothing_to_recheck")

    def test_what_was_found_in_another_snapshot_is_not_said(self):
        history, review = self.suspected()
        review["body"].update(finding_index=[], outcome="invalid")
        self.assertEqual(self.notes(history, subject(1)), [])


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
        self.assertEqual(holds(history, t1), ["open_blocking", "review_missing"], "old pre-rework approval on t1 must not count")
        # Reverted back to t1; delta on t1 closes t2's finding because t1 != t2, and is the vote now
        history.review(t1, mode="delta", dispositions={uid: "fixed"})
        self.assertEqual(holds(history, t1), [])

    def test_delayed_host_import_and_late_older_tree_finding_use_start_time(self):
        # Delayed host import of T1 started BEFORE T2 blocking review cannot count as fresh blind on revert to T1
        history = History()
        t1, t2 = subject(1), subject(2)
        t1_host_start = history.start(t1, source="host")
        history.review(t2, outcome="changes_requested", findings=[finding()])
        # Import the pre-rework host review of T1 AFTER T2's blocking finding
        history.review(t1, source="host", run_id=t1_host_start["id"])
        self.assertEqual(holds(history, t1), ["open_blocking", "review_missing"])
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

    def test_a_consent_for_codex_that_was_taken_back(self):
        """Nobody is asked for one any more, and the last word on it counts wherever Codex would have sent something."""
        history = History()
        run = history.start(subject(1), backend="codex", destination="openai:signed-in")
        history.review(subject(1), run_id=run["id"], family="openai", read_evidence="shell_heuristic")
        self.assertEqual(holds(history, subject(1)), [])
        for action, backend, destination, expected in (
            ("revoked", "claude", "anthropic:signed-in", []), ("revoked", "codex", "openai:api", ["review_missing"]),
            ("granted", "claude", "anthropic:signed-in", ["review_missing"]), ("granted", "codex", "openai:signed-in", []),
        ):
            history.consent(action, backend=backend, destination=destination)
            self.assertEqual(holds(history, subject(1)), expected, (action, backend))

    def test_a_model_of_another_family_than_its_backend_gives_no_vote(self):
        """A gateway may answer with any. What it has found holds the change all the same."""
        for floor in (("routine", []), HIGH):
            history = History()
            history.review(subject(1), family="other", model="glm-5")
            self.assertIn("review_missing", holds(history, subject(1), floor=floor))
            history.review(subject(1))
            history.review(subject(1), source="host", family="other", model="glm-5")
            self.assertEqual("second_family_missing" in holds(history, subject(1), floor=floor), floor is HIGH)
        history.review(subject(1), family="other", model="glm-5", outcome="changes_requested", findings=[finding()])
        self.assertIn("open_blocking", holds(history, subject(1)))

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
        self.assertEqual(policy.to_recheck(situation(history, amended(2)), "host"), found, "together with another family the host can close it too")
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
        self.check([], gates={}, floor=HIGH, text="no_base_gates")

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

    def test_a_waiver_of_a_gate_when_the_target_moves(self):
        """Its .cofleet.json is the same as before, and what the change will be merged with is not. The waiver stays when it is known
        that the target went on from there, and has changed none of the files of this change."""
        history = History()
        history.review(subject(1))
        history.waive(subject(1, tip=150), "gates_missing", gates=["unit"])
        self.assertEqual(holds(history, subject(1, tip=150), gates={"unit": UNIT}), [])
        for moves, stays in (
            ({}, False), ({oid(150): None}, False), ({oid(140): frozenset()}, False), ({oid(150): frozenset(("src/a.py", "src/b.py"))}, False),
            ({oid(150): frozenset()}, True), ({oid(150): frozenset(("src/b.py", "docs/a.md"))}, True),
        ):
            self.assertEqual(holds(history, subject(1, tip=160), gates={"unit": UNIT}, target_moves=moves), [] if stays else ["gates_missing"], moves)

    def test_what_else_has_to_be_the_same_for_a_waiver_of_a_gate(self):
        history, apart = History(), {oid(150): frozenset(("src/b.py",))}
        history.waive(subject(1, tip=150), "gates_missing", gates=["unit"])
        for name, about, more, expected in (
            ("nothing else is new", subject(1, tip=160), {}, {"unit"}), ("the gates are declared anew", subject(1, tip=160), {"config_oid": oid(78)}, set()),
            ("nobody declares any", subject(1, tip=160), {"config_oid": None}, set()), ("another merge base", subject(1, base=90, tip=160), {}, set()),
            ("another tree", subject(2, tip=160), {}, set()), ("another target", subject(1, tip=160, target="refs/remotes/origin/dev"), {}, set()),
            ("the change has that file too", subject(1, tip=160, files=("src/a.py", "src/b.py")), {}, set()),
        ):
            self.assertEqual(policy.waived_gates(policy.Lineage(situation(history, about, target_moves=apart, **more))), expected, name)

    def test_a_waiver_for_a_target_without_gates_when_that_moves(self):
        history = History()
        history.review(subject(1))
        history.review(subject(1), source="host")
        for path in ("src/b.py", "src/a.py"):
            moves = {oid(150): frozenset((path,))}
            found = evaluate(situation(history, subject(1, tip=160), floor=HIGH, config_oid=None, target_moves=moves))
            self.assertEqual(found.holds, [], path)
            self.assertTrue(any(n.startswith("no_base_gates:") for n in found.notes), found.notes)

    def test_the_names_of_those_that_are_missing(self):
        """What `gate` runs when nobody names one."""
        history, both = History(), {"unit": UNIT, "slow": SLOW}

        def missing(about=None, **more):
            return policy.missing_gates(situation(history, about or subject(1), **more))

        self.assertEqual((missing(gates=both), missing(gates=both, floor=HIGH)), (("unit",), ("unit", "slow")))
        history.gate(subject(1), outcome="failed")
        self.assertEqual(missing(gates=both, floor=HIGH), ("unit", "slow"))
        history.gate(subject(1))
        self.assertEqual((missing(gates=both), missing(gates=both, floor=HIGH)), ((), ("slow",)))
        self.assertEqual(missing(subject(1, tip=150), gates=both, floor=HIGH), ("unit", "slow"), "it did not run on the merge")
        history.waive(subject(1), "gates_missing", gates=["slow"])
        self.assertEqual(missing(gates=both, floor=HIGH), ())
        self.assertEqual((missing(), missing(floor=HIGH)), ((), ()))


def merge_diffs(files, moved, tip=150, there=None, since=None):
    """What git tells of the merge of tree 1 with a target that has changed the files `moved` since the change began. `there` is where that merge
    has the change, when something was renamed, and `since` has for an earlier tip what differs on the merge with that one."""
    there = frozenset(files if there is None else there)
    found = {oid(tip): there, oid(100): there | moved, subject(1)["head_tree"]: frozenset(moved)}
    return dict(found, **{merged_tree(subject(1, tip=then)): paths for then, paths in (since or {}).items()})


class ScopedGates(unittest.TestCase):
    """Gates with `paths`. These say which changes a gate is for, and which merges a run of it speaks for."""

    CORE = {"core": dict(UNIT, paths=["Src/Core/**", "*.lock"])}
    E2E = {"e2e": dict(SLOW, paths=["web/**"])}
    INSIDE, ELSEWHERE = frozenset(("src/core/z.py",)), frozenset(("docs/a.md", "src/z.py"))

    def setUp(self):
        self.history = History()
        self.history.review(subject(1))
        self.history.review(subject(1), source="host")

    def now(self, *files, tip=None, gates=None, **more):
        """The situation of a change to these files that has both approvals."""
        return situation(self.history, subject(1, tip=tip, files=files or ("src/b.py",)), gates=self.CORE if gates is None else gates, **more)

    def moved(self, paths, *files, tip=150, there=None, since=None, **more):
        """The same after the target has changed these paths, with what git tells of the merge."""
        return self.now(*files, tip=tip, merge_diffs=merge_diffs(files or ("src/b.py",), paths, tip, there, since), **more)

    def check(self, held, idle, now):
        """Which gates hold the change, and which the note names."""
        found = evaluate(now)
        self.assertEqual([(hold.code, hold.items) for hold in found.holds], [("gates_missing", tuple(held))] if held else [])
        self.assertEqual(policy.missing_gates(now), tuple(held), "and `gate` runs just these")
        self.assertEqual([note for note in found.notes if note.startswith("gates_out_of_scope: ")], [
            "gates_out_of_scope: no changed file is in the `paths` of %s, so nothing asks for it here" % ", ".join(idle)] if idle else [])
        return found

    def test_a_gate_is_for_its_paths_in_any_capitals(self):
        self.check(["core"], [], self.now("src/ΧΡΗΣΤΗΣ.py", gates={"core": dict(UNIT, paths=["src/ΧΡΗΣ*.py"])}))

    def test_a_gate_is_for_the_changes_that_touch_its_paths(self):
        for files in (("src/core/a.py",), ("SRC/core/deep/A.py",), ("src/b.py", "src/core/a.py"), ("yarn.lock",)):
            self.check(["core"], [], self.now(*files))
        for files in (("src/b.py",), ("src/core.py",), ("lib/src/core/a.py",), ("web/yarn.lock",)):
            self.check([], ["core"], self.now(*files))

    def test_a_file_that_is_deleted_counts(self):
        now = self.now("src/core/a.py")
        now.subject["changed"][0].update(status="D", new_oid=None)
        self.check(["core"], [], now)

    def test_each_gate_by_itself(self):
        gates = {**self.CORE, **self.E2E, "unit": UNIT}
        self.check(["unit"], ["core"], self.now(gates=gates))  # on routine risk nobody would ask for e2e, whatever the change touches
        self.check(["unit"], ["core", "e2e"], self.now(gates=gates, floor=HIGH))
        self.check(["e2e", "unit"], ["core"], self.now("web/a.ts", gates=gates, floor=HIGH))
        self.history.gate(subject(1))
        self.check([], ["core", "e2e"], self.now(gates=gates, floor=HIGH))

    def test_high_risk_wants_at_least_one_that_is_for_it(self):
        gates = {**self.CORE, **self.E2E}
        known = {"gates": gates, "floor": HIGH}
        found = self.check([], ["core", "e2e"], self.now(**known))
        notes = "\n".join(found.notes)
        self.assertIn("no_base_gates: no changed file is in the `paths` of a declared gate (core, e2e)", notes)
        self.assertNotIn("declares no gate", notes, "there are some")
        self.assertEqual(policy.next_actions(self.now(**known)), [{"action": "ready_to_ship"}])

    def test_a_target_that_moves_elsewhere_wants_no_more_gates(self):
        self.check([], ["core"], self.moved(self.ELSEWHERE))
        self.check(["unit"], ["core", "e2e"], self.moved(self.ELSEWHERE, gates={**self.CORE, **self.E2E, "unit": UNIT}, floor=HIGH))

    def test_a_target_that_moves_into_the_paths_wants_the_gate_on_the_merge(self):
        """Also when it has only renamed a file of this change into them: then the merge changes what the gate is for."""
        gates = {**self.CORE, **self.E2E}
        for paths in (self.INSIDE, self.INSIDE | self.ELSEWHERE, frozenset(("yarn.lock",))):
            now = self.moved(paths, gates=gates)
            self.check(["core"], [], now)
            [step] = policy.next_actions(now)
            self.assertEqual((step["action"], step["gates"], step["command"]), ("run_gate", ["core"], "gate --merged"), paths)
            # An unrelated target commit in a gate's paths still requires that gate on the merge while noting no_base_gates.
            untested = self.moved(paths, gates=gates, floor=HIGH)
            found = self.check(["core"], ["e2e"], untested)
            self.assertTrue(any(n.startswith("no_base_gates:") for n in found.notes), found.notes)
        renamed = self.moved(frozenset(("src/b.py", "src/core/b.py")), there=("src/core/b.py",), gates=gates, floor=HIGH)
        self.check(["core"], ["e2e"], renamed)
        [step] = policy.next_actions(renamed)
        self.assertEqual((step["action"], step["gates"], step["command"]), ("run_gate", ["core"], "gate --merged"))

    def test_what_tests_the_change_itself_goes_by_where_it_is_on_the_merge(self):
        """The target has worked at the file of the change too, and elsewhere in the `paths` of a gate. That gate sees nothing of the change."""
        gates, paths = {**self.CORE, **self.E2E}, frozenset(("src/b.py", "web/a.ts"))
        now = self.moved(paths, gates=gates, floor=HIGH)
        found = self.check(["e2e"], ["core"], now)
        self.assertTrue(any(n.startswith("no_base_gates:") for n in found.notes), found.notes)
        self.check(["e2e"], ["core"], self.moved(paths, there=("web/b.ts",), gates=gates, floor=HIGH))

    def test_a_gate_for_where_only_the_merge_has_the_change(self):
        """The target has renamed a directory, and git takes a new file along to where neither HEAD nor the target itself has one. Only a run on a
        merge that has it there too has seen it."""
        both = frozenset(("lib/sub/b.py", "src/core/sub/b.py"))

        def check(held, since):
            for floor in (("routine", []), HIGH):
                self.check(held, [], self.moved(both, "lib/sub/b.py", tip=160, there=("src/core/sub/b.py",), since={150: since}, floor=floor,
                                                gates={"deep": dict(UNIT, paths=["src/core/sub/**"])}))

        self.history.gate(subject(1), name="deep")
        check(["deep"], self.ELSEWHERE)
        self.history.gate(subject(1, tip=150), name="deep", scope="merged")
        check(["deep"], both)
        check([], self.ELSEWHERE)
        self.history.gate(subject(1, tip=160), name="deep", scope="merged")
        check([], both)

    def test_every_gate_is_wanted_when_nobody_can_tell_what_the_merge_is(self):
        """The two conflict, or the objects of one are not here. Each gate is named, for to run one shows which of these it is. When they have all
        passed on that merge, those with `paths` still do not show that one of them tests the change."""
        gates, own = {**self.CORE, **self.E2E}, frozenset(("src/b.py",))
        self.history.gate(subject(1), name="core")
        for known in ({}, {oid(150): own}, {oid(100): own}):
            self.check(["core"], [], self.now(tip=150, gates=gates, merge_diffs=known))
            now = self.now(tip=150, gates=gates, floor=HIGH, merge_diffs=known)
            self.check(["core", "e2e"], [], now)
            [step] = policy.next_actions(now)
            self.assertEqual((step["action"], step["gates"], step["command"]), ("run_gate", ["core", "e2e"], "gate --merged"))
        for name, argv in (("core", UNIT["argv"]), ("e2e", SLOW["argv"]), ("unit", UNIT["argv"])):
            self.history.gate(subject(1, tip=150), name=name, argv=argv, scope="merged")
        self.check([], [], self.now(tip=150, gates=gates))
        found = self.check([], [], self.now(tip=150, gates=gates, floor=HIGH))
        self.assertTrue(any(n.startswith("no_base_gates:") for n in found.notes), found.notes)
        self.check([], [], self.now(tip=150, gates={**gates, "unit": UNIT}, floor=HIGH))

    def test_a_conflict_is_what_comes_next(self):
        gates = {**self.CORE, **self.E2E}
        self.history.gate(subject(1, tip=150), name="core", scope="merged", outcome="conflict")
        for floor in (("routine", []), HIGH):
            [step] = policy.next_actions(self.now(tip=150, gates=gates, floor=floor))
            self.assertEqual((step["action"], step["gates"]), ("resolve_conflict", ["core"]), floor)

    def test_a_pass_outlives_a_target_that_moves_elsewhere(self):
        """On HEAD, or on a merge with the target of then, whatever that had changed before."""
        for floor in (("routine", []), HIGH):
            for scope, tip, paths, since in (("head", 100, self.ELSEWHERE, {}), ("merged", 100, self.ELSEWHERE, {}),
                                             ("merged", 150, self.INSIDE, {150: self.ELSEWHERE})):
                self.setUp()
                run = self.history.gate(subject(1, tip=tip), name="core", scope=scope)
                now = self.moved(paths, "src/core/a.py", tip=160, since=since, floor=floor)
                self.check([], [], now)
                self.assertEqual(policy.gate_evidence(now, floor[0]), [run["id"]], "what holds no longer and what a delivery names are one")
                self.assertEqual(policy.next_actions(now), [{"action": "ready_to_ship"}])

    def test_which_run_ends_with_a_move_of_the_target(self):
        moved, none = "the target has moved; run it with --merged", "it did not run on this tree"
        for scope, tip, outcome, paths, since, text in (
            ("head", 100, "passed", self.INSIDE, {}, moved), ("head", 100, "failed", self.ELSEWHERE, {}, moved),
            ("merged", 100, "passed", self.INSIDE, {}, none), ("merged", 150, "passed", self.ELSEWHERE, {150: self.INSIDE}, none),
            ("merged", 150, "passed", self.ELSEWHERE, {}, none),  # git does not come to that merge any more
            ("merged", 150, "failed", self.ELSEWHERE, {150: frozenset()}, none), ("merged", 150, "conflict", self.ELSEWHERE, {}, none),
        ):
            self.setUp()
            self.history.gate(subject(1, tip=tip), name="core", outcome=outcome, scope=scope)
            for now in (self.moved(paths, "src/core/a.py", tip=160, since=since), self.now("src/core/a.py", tip=160)):  # in the second nobody can tell
                self.assertEqual(self.check(["core"], [], now).holds[0].text, "core: " + text, (scope, tip, outcome))
                self.assertEqual(policy.gate_evidence(now, "routine"), [])
                [step] = policy.next_actions(now)
                self.assertEqual((step["action"], step["command"]), ("run_gate", "gate --merged"))

    def test_which_of_two_merges_was_tested_later_tells_nothing(self):
        """A failure on one of them wants another run, also when a pass on the other came in after it. It ends with a pass on that same merge, and
        until then next_actions runs the gate on the present one before it asks for a fix."""
        for ran in (((100, "passed"), (150, "failed")), ((150, "failed"), (100, "passed")), ((150, "passed"), (150, "failed"), (140, "passed"))):
            self.setUp()
            for tip, outcome in ran:
                self.history.gate(subject(1, tip=tip), name="core", scope="merged", outcome=outcome)
            now = self.moved(self.ELSEWHERE, "src/core/a.py", tip=160, since={140: self.ELSEWHERE, 150: self.ELSEWHERE})
            self.assertEqual(self.check(["core"], [], now).holds[0].text, "core: it did not run on this tree", ran)
            self.assertEqual([(one["action"], one["command"]) for one in policy.next_actions(now)], [("run_gate", "gate --merged")])
            self.history.gate(subject(1, tip=150), name="core", scope="merged")
            self.check([], [], now)

    def test_a_pass_on_head_says_nothing_any_more_once_the_gate_ran_on_a_merge(self):
        """Whatever came of that, for as long as the target is not back where the change began."""
        for outcome in ("failed", "conflict", "timeout"):
            self.setUp()
            self.history.gate(subject(1), name="core")
            now = self.moved(self.ELSEWHERE, "src/core/a.py", tip=160, since={150: self.ELSEWHERE})
            self.check([], [], now)
            self.history.gate(subject(1, tip=150), name="core", scope="merged", outcome=outcome)
            self.assertEqual(self.check(["core"], [], now).holds[0].text, "core: the target has moved; run it with --merged", outcome)
            self.check([], [], self.now("src/core/a.py"))

    def test_a_gate_without_paths_goes_by_the_rules_from_before(self):
        self.history.gate(subject(1))
        for floor, held in ((("routine", []), []), (HIGH, ["unit"])):
            self.check(held, [], self.now(tip=160, gates={"unit": UNIT}, floor=floor))
        self.history.gate(subject(1, tip=150), scope="merged")
        self.check([], [], self.now(tip=150, gates={"unit": UNIT}, floor=HIGH))
        self.check(["unit"], [], self.now(tip=160, gates={"unit": UNIT}, floor=HIGH))

    def test_a_waiver_of_none_lets_no_named_gate_go(self):
        """The user let it go that no gate was for the change. The waiver stands when the target moves elsewhere, and lets no gate go that is
        for the change by then."""
        self.history.waive(subject(1), "gates_missing", gates=["*"])
        self.check([], ["core"], self.now(floor=HIGH))
        self.check([], ["core"], self.moved(self.ELSEWHERE, floor=HIGH, target_moves={oid(100): self.ELSEWHERE}))
        moved = self.moved(self.INSIDE, floor=HIGH, target_moves={oid(100): self.INSIDE})
        self.assertEqual(policy.waived_gates(policy.Lineage(moved)), {"*"}, "it did not end with the move")
        self.check(["core"], [], moved)
        self.history.waive(moved.subject, "gates_missing", gates=["core"])
        self.check([], [], moved)

    def test_a_broken_target_wants_every_gate_on_the_merge_with_it_as_it_is(self):
        """Waived or not. No run from before it moved counts, wherever it moved."""
        self.history.gate(subject(1), name="core")
        self.history.gate(subject(1), name="core", scope="merged")
        self.check([], [], self.moved(self.ELSEWHERE, "src/core/a.py"))
        self.history.add("main_broken", None, Repair.ARMED)
        self.history.gate(subject(1), name="core", scope="merged")
        for files in (("src/core/a.py",), ("src/b.py",)):
            self.assertEqual(policy.gates_for_repair(self.moved(self.ELSEWHERE, *files)), ("core",), files)
        self.history.waive(subject(1, tip=150), "main_broken")
        for files in (("src/core/a.py",), ("src/b.py",)):
            self.check(["core"], [], self.moved(self.ELSEWHERE, *files))
        self.history.gate(subject(1, tip=150), name="core", scope="merged")
        self.check([], [], self.moved(self.ELSEWHERE))

    def test_no_paths_count_while_the_target_is_broken(self):
        self.history.add("main_broken", None, Repair.ARMED)
        self.assertEqual((policy.missing_gates(self.now()), policy.gates_for_repair(self.now())), (("core",), ("core",)))
        self.history.add("main_broken", None, dict(Repair.ARMED, action="cleared"))
        self.check([], ["core"], self.now())

    def test_carried_pass_across_trees_for_edit_outside_paths(self):
        s1, s2 = subject(1, files=("src/core/a.py",)), subject(2, files=("src/core/a.py", "docs/a.md"))
        self.history.review(s2)
        self.history.review(s2, source="host")
        run = self.history.gate(s1, name="core")
        diffs = {oid(100): frozenset(("src/core/a.py", "docs/a.md")), s2["head_tree"]: frozenset(), s1["head_tree"]: self.ELSEWHERE}
        now = situation(self.history, s2, gates=self.CORE, merge_diffs=diffs)
        found = self.check([], [], now)
        self.assertEqual(policy.gate_evidence(now, "routine"), [run["id"]])
        self.assertIn("gate_carried: core passed on tree %s (%s), and nothing in its paths differs here"
                      % (s1["head_tree"][:12], run["id"]), found.notes)
        self.assertEqual(policy.next_actions(now), [{"action": "ready_to_ship"}])

    def test_carried_pass_after_prior_failure_fixed_and_on_revert(self):
        s0 = subject(0, files=("src/core/a.py",))
        s1 = subject(1, files=("src/core/a.py",))
        s2 = subject(2, files=("src/core/a.py", "docs/a.md"))
        self.history.review(s2)
        self.history.review(s2, source="host")
        self.history.gate(s0, name="core", outcome="failed")
        run = self.history.gate(s1, name="core", outcome="passed")
        diffs = {oid(100): frozenset(("src/core/a.py", "docs/a.md")), s2["head_tree"]: frozenset(),
                 s0["head_tree"]: self.INSIDE, s1["head_tree"]: self.ELSEWHERE}
        now = situation(self.history, s2, gates=self.CORE, merge_diffs=diffs)
        self.check([], [], now)
        self.assertEqual(policy.gate_evidence(now, "routine"), [run["id"]])
        # T3 reverts paths back to T1's content (diffs[s1] is outside paths): still kept.
        s3 = subject(3, files=("src/core/a.py", "docs/b.md"))
        self.history.review(s3)
        self.history.review(s3, source="host")
        diffs3 = {oid(100): frozenset(("src/core/a.py", "docs/b.md")), s3["head_tree"]: frozenset(),
                  s0["head_tree"]: self.INSIDE, s1["head_tree"]: self.ELSEWHERE}
        self.check([], [], situation(self.history, s3, gates=self.CORE, merge_diffs=diffs3))

    def test_carried_pass_fails_closed_guards(self):
        s1 = subject(1, files=("src/core/a.py",))
        s2 = subject(2, files=("src/core/a.py", "docs/a.md"))
        base_diffs = {oid(100): frozenset(("src/core/a.py", "docs/a.md")), s2["head_tree"]: frozenset(), s1["head_tree"]: self.ELSEWHERE}

        # 1. T2 touched paths (diffs[s1] includes INSIDE): rerun.
        self.setUp()
        self.history.review(s2); self.history.review(s2, source="host")
        self.history.gate(s1, name="core")
        self.check(["core"], [], situation(self.history, s2, gates=self.CORE, merge_diffs={**base_diffs, s1["head_tree"]: self.INSIDE}))

        # 2. Failure/timeout/interrupted on T2 beats T1's pass.
        for outcome in ("failed", "timeout", "interrupted"):
            self.setUp()
            self.history.review(s2); self.history.review(s2, source="host")
            self.history.gate(s1, name="core")
            self.history.gate(s2, name="core", outcome=outcome)
            self.check(["core"], [], situation(self.history, s2, gates=self.CORE, merge_diffs=base_diffs))

        # 3. Equal tree failed, or failed tree cannot be compared: rerun.
        for s0_diff in (self.ELSEWHERE, None):
            self.setUp()
            self.history.review(s2); self.history.review(s2, source="host")
            s0 = subject(0, files=("src/core/a.py",))
            self.history.gate(s0, name="core", outcome="failed")
            self.history.gate(s1, name="core")
            d = dict(base_diffs) if s0_diff is None else {**base_diffs, s0["head_tree"]: s0_diff}
            self.check(["core"], [], situation(self.history, s2, gates=self.CORE, merge_diffs=d))

        # 4. Merge failed then HEAD passed on T1: rerun on T2.
        self.setUp()
        self.history.review(s2); self.history.review(s2, source="host")
        self.history.gate(s1, name="core", scope="merged", outcome="failed")
        self.history.gate(s1, name="core", scope="head", outcome="passed")
        self.check(["core"], [], situation(self.history, s2, gates=self.CORE, merge_diffs={**base_diffs, merged_tree(s1): self.ELSEWHERE}))

        # 5. No paths, auto gate, other config_oid/argv, or main_broken (even waived): rerun.
        self.setUp()
        self.history.review(s2); self.history.review(s2, source="host")
        self.history.gate(s1, name="unit")
        self.check(["unit"], [], situation(self.history, s2, gates={"unit": UNIT}, merge_diffs=base_diffs))

        self.setUp()
        self.history.review(s2); self.history.review(s2, source="host")
        auto_oid = "auto:" + "a" * 64
        self.history.gate(s1, name="core", authority="ad_hoc", config=auto_oid)
        auto_now = situation(self.history, s2, gates=self.CORE, config_oid=auto_oid, merge_diffs=base_diffs)
        self.assertEqual(policy.advisory_gates(auto_now), ("core",))

        self.setUp()
        self.history.review(s2); self.history.review(s2, source="host")
        self.history.gate(s1, name="core", config=oid(99))
        self.check(["core"], [], situation(self.history, s2, gates=self.CORE, merge_diffs=base_diffs))

        self.setUp()
        self.history.review(s2); self.history.review(s2, source="host")
        self.history.gate(s1, name="core")
        self.history.add("main_broken", None, Repair.ARMED)
        self.history.waive(s2, "main_broken")
        self.check(["core"], [], situation(self.history, s2, gates=self.CORE, merge_diffs=base_diffs))

        # 6. F1: failed merged run on current tree from an older merge_base blocks carrying an older commit's pass.
        self.setUp()
        s2_old_base = subject(2, base=90, tip=150, files=("src/core/a.py", "docs/a.md"))
        s2_new_base = subject(2, base=100, tip=160, files=("src/core/a.py", "docs/a.md"))
        self.history.review(s2_new_base); self.history.review(s2_new_base, source="host")
        self.history.gate(s1, name="core")
        self.history.gate(s2_old_base, name="core", scope="merged", outcome="failed")
        d_new = {oid(100): frozenset(("src/core/a.py", "docs/a.md")), oid(160): frozenset(("src/core/a.py", "docs/a.md")),
                 s2_new_base["head_tree"]: frozenset(), s1["head_tree"]: self.ELSEWHERE}
        self.check(["core"], [], situation(self.history, s2_new_base, gates=self.CORE, merge_diffs=d_new))

        # 7. F2: a conflict (tested_tree=None) does not erase the preceding differing run's block on reverting back to s1.
        self.setUp()
        s_diff = subject(4, files=("src/core/a.py",))
        s_conf = subject(5, tip=150, files=("src/core/a.py",))
        self.history.review(s2); self.history.review(s2, source="host")
        self.history.gate(s1, name="core", outcome="passed")
        self.history.gate(s_diff, name="core", outcome="failed")
        self.history.gate(s_conf, name="core", scope="merged", outcome="conflict")
        d_conf = {**base_diffs, s_diff["head_tree"]: self.INSIDE}
        self.check(["core"], [], situation(self.history, s2, gates=self.CORE, merge_diffs=d_conf))

    def test_carried_pass_ignores_superseded_excluded_merge_failure_and_out_of_scope_evidence(self):
        # F1: failed merged run on tree M against rewound target X, retried and passed on same tree M against target Y,
        # then fixed on tree N and followed by docs-only H3 -> M was settled by retry so N carries forward.
        s_h1_x = subject(1, tip=140, files=("src/core/a.py",))
        s_h1_y = subject(1, tip=150, files=("src/core/a.py",))
        s_h2 = subject(2, tip=160, files=("src/core/a.py",))
        s_h3 = subject(3, tip=160, files=("src/core/a.py", "docs/a.md"))
        self.history.review(s_h3); self.history.review(s_h3, source="host")
        same_m = merged_tree(s_h1_y)
        r_fail = self.history.gate(s_h1_x, name="core", scope="merged", outcome="failed")
        r_fail["body"]["tested_tree"] = same_m
        r_retry = self.history.gate(s_h1_y, name="core", scope="merged", outcome="passed")
        r_retry["body"]["tested_tree"] = same_m
        r_ok = self.history.gate(s_h2, name="core", scope="merged", outcome="passed")
        diffs = {oid(100): frozenset(("src/core/a.py", "docs/a.md")), oid(160): frozenset(("src/core/a.py", "docs/a.md")),
                 s_h3["head_tree"]: frozenset(), same_m: self.INSIDE, merged_tree(s_h2): self.ELSEWHERE}
        now = situation(self.history, s_h3, gates=self.CORE, merge_diffs=diffs, excluded_runs=frozenset((r_fail["id"],)))
        self.check([], [], now)
        self.assertEqual(policy.gate_evidence(now, "routine"), [r_ok["id"]])

        # F3: explicitly run out-of-scope gate on earlier commit is not returned in gate_evidence on a follow-up commit.
        self.setUp()
        s_doc1 = subject(10, files=("docs/a.md",))
        s_doc2 = subject(11, files=("docs/a.md", "docs/b.md"))
        self.history.review(s_doc2); self.history.review(s_doc2, source="host")
        self.history.gate(s_doc1, name="core")
        diffs_doc = {oid(100): frozenset(("docs/a.md", "docs/b.md")), s_doc2["head_tree"]: frozenset(), s_doc1["head_tree"]: self.ELSEWHERE}
        now_doc = situation(self.history, s_doc2, gates=self.CORE, merge_diffs=diffs_doc)
        found = self.check([], ["core"], now_doc)
        self.assertFalse(any(n.startswith("gate_carried:") for n in found.notes), found.notes)
        self.assertEqual(policy.gate_evidence(now_doc, "routine"), [])


class DiscoveredGates(unittest.TestCase):
    """Gates that the files of the target speak for, because it declares none itself, and what there is to say where there are none at all."""

    OWN = "auto:" + "a" * 64

    def found(self, *runs, about=None, **more):
        """The verdict on a change of high risk that has both approvals, after these runs of a gate that was found."""
        history = History()
        history.review(subject(1))
        history.review(subject(1), source="host")
        for run in runs:
            history.gate(**dict({"about": subject(1), "authority": "ad_hoc", "config": self.OWN}, **run))
        known = {"floor": HIGH, "gates": {"unit": UNIT}, "config_oid": self.OWN}
        return evaluate(situation(history, about or subject(1), **dict(known, **more)))

    def check(self, expected, *runs, **more):
        found = self.found(*runs, **more)
        is_auto = (more.get("config_oid", self.OWN) or "").startswith("auto:")
        if is_auto:
            self.assertEqual(found.holds, [], runs)
            advised = [n.split(": ", 2)[1] for n in found.notes if n.startswith("auto_gate_advisory: ")]
            self.assertEqual(advised, list(expected), runs)
        else:
            self.assertEqual([(hold.code, hold.items) for hold in found.holds], [("gates_missing", tuple(expected))] if expected else [], runs)

    def test_a_run_of_it_counts_as_it_is_found_now(self):
        self.check(["unit"])
        self.check([], {})
        self.check(["unit"], {"outcome": "failed"})
        self.check(["unit"], {"argv": ("true",)})
        self.check(["unit"], {"name": "x"})
        self.check(["unit"], {"about": amended(5)})
        for other in ("auto:" + "b" * 64, "user:" + "a" * 64, oid(77), None):
            self.check(["unit"], {"config": other})
        self.check(["unit"], {"authority": "base_config"})

    def test_each_of_several_by_itself(self):
        gates, slow = {"unit": UNIT, "slow": SLOW}, {"name": "slow", "argv": ("npm", "run", "e2e")}
        self.check(["slow"], {}, gates=gates)
        self.check(["slow"], {}, dict(slow, authority="base_config"), gates=gates)
        self.check([], {}, slow, gates=gates)
        # Advisory gate selection skips already-waived auto gates while keeping unwaived ones.
        history = History()
        history.waive(subject(1), "gates_missing", gates=["unit"], config=self.OWN)
        sit = situation(history, subject(1), floor=HIGH, gates=gates, config_oid=self.OWN)
        self.assertEqual(policy.advisory_gates(sit), ("slow",))

    def test_an_ad_hoc_run_counts_for_no_gate_that_the_target_declares(self):
        """Also with the very same settings and the very same command."""
        for declared in (oid(77), None):
            self.check(["unit"], {"config": declared}, config_oid=declared)
            self.check([], {"config": declared, "authority": "base_config"}, config_oid=declared)

    def test_what_a_run_stands_on(self):
        for config_oid, expected in ((self.OWN, "ad_hoc"), (oid(77), "base_config"), (None, "base_config"), ("", "base_config")):
            now = situation(History(), subject(1), gates={"unit": UNIT}, config_oid=config_oid)
            self.assertEqual(policy.gate_authority(now, "unit"), expected, config_oid)

    def test_a_target_that_has_moved_wants_the_merge_here_too(self):
        gates, moved = {"unit": dict(UNIT, merged_argv=["sh", "merged.sh"])}, subject(1, tip=150)
        merged = {"about": moved, "scope": "merged", "argv": ("sh", "merged.sh")}
        self.check(["unit"], {}, about=moved, gates=gates)
        self.check([], merged, about=moved, gates=gates)
        self.check(["unit"], dict(merged, argv=("npm", "test")), about=moved, gates=gates)

    def test_where_to_declare_one_when_there_is_none(self):
        nothing = {"gates": {}, "config_oid": None}
        self.check([], **nothing)
        notes = "\n".join(self.found(**nothing).notes)
        self.assertIn("no_base_gates: the target branch declares no gate", notes)
        self.assertNotIn(".config", notes, "nothing on this computer has a say in it")
        self.assertNotIn("gates_missing", policy.waivable(situation(History(), subject(1), floor=HIGH, **nothing)))

    def test_where_the_gates_come_from_is_said_last(self):
        def notes(**more):
            history = History()
            history.review(subject(1))
            history.start(amended(2), state="abandoned")
            return evaluate(situation(history, subject(1), non_default_target="refs/remotes/origin/dev", **more)).notes

        nothing = notes()
        self.assertEqual(nothing[-1], "no_gates_declared")
        self.assertIn("ended without a result", nothing[0])
        self.assertEqual(notes(config_oid=None), nothing, "nor is there a file that could declare any")
        self.assertEqual(notes(gates={"unit": UNIT}), nothing[:-1], "the target declares it, and that goes without saying")
        self.assertEqual(notes(gates={"unit": UNIT, "slow": SLOW}, config_oid=self.OWN), [
            "auto_gate_advisory: unit: it did not run on this tree (add .cofleet.json to enforce)",
            *nothing[:-1],
            "gates_discovered: unit, slow, from the files of the target, because it declares no gate"])


class Evidence(unittest.TestCase):
    """The runs that a delivery names: each decides for a gate that is declared."""

    def check(self, expected, *runs, about=None, risk="routine", **more):
        """`expected` are the places of the runs in the row."""
        history = History()
        made = [history.gate(**dict({"about": subject(1)}, **run))["id"] for run in runs]
        found = policy.gate_evidence(situation(history, about or subject(1), **dict({"gates": {"unit": UNIT}}, **more)), risk)
        self.assertEqual(found, [made[place] for place in expected])

    def test_a_declared_gate_and_nothing_else(self):
        self.check([])
        self.check([0], {})
        self.check([1], {"name": "x", "argv": ("true",), "authority": "ad_hoc"}, {}, {"argv": ("true",), "authority": "ad_hoc"})
        self.check([], {}, gates={})
        self.check([], {"about": amended(5)})
        self.check([], {"config": oid(78)})

    def test_the_last_run_decides(self):
        self.check([2], {}, {"outcome": "failed"}, {})
        self.check([], {}, {"outcome": "failed"})

    def test_the_merge_with_the_target_as_it_is_goes_before_head(self):
        moved = subject(1, tip=150)
        merged = {"about": moved, "scope": "merged"}
        for risk in ("routine", "high"):
            self.check([1], {}, merged, about=moved, risk=risk)
            self.check([0], merged, {}, about=moved, risk=risk)
            self.check([], {}, dict(merged, outcome="failed"), about=moved, risk=risk)
        self.check([0], {}, about=moved)
        self.check([], {}, about=moved, risk="high")
        self.check([1], merged, {}, about=subject(1, tip=160))

    def test_each_gate_by_itself(self):
        slow = {"name": "slow", "argv": ("npm", "run", "e2e")}
        self.check([1, 0], slow, {}, gates={"unit": UNIT, "slow": SLOW}, risk="high")
        self.check([0], {}, dict(slow, outcome="failed"), gates={"unit": UNIT, "slow": SLOW}, risk="high")
        own, both = {"authority": "ad_hoc", "config": DiscoveredGates.OWN}, {"unit": UNIT, "slow": SLOW}
        self.check([0, 1], own, dict(slow, **own), dict(slow, config=own["config"]), risk="high", gates=both, config_oid=own["config"])
        self.check([2], own, dict(slow, **own), dict(slow), risk="high", gates=both)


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
            "second_family_missing"])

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

    def test_the_last_word_on_a_backend(self):
        history = History()
        for backend in ("claude", "codex"):
            policy.check_not_revoked(history.receipts, backend)
        for action, destination, expected in (("granted", "anthropic:api", False), ("revoked", "gateway:g.example", True), ("granted", "anthropic:signed-in", False),
                                              ("revoked", "anthropic:api", True)):
            history.consent(action, destination=destination)
            self.assertIs(policy.is_revoked(history.receipts, "claude"), expected, (action, destination))
            self.assertFalse(policy.is_revoked(history.receipts, "codex"))
        with self.assertRaises(policy.SwarmError) as caught:
            policy.check_not_revoked(history.receipts, "claude")
        self.assertEqual(caught.exception.code, "consent_revoked")
        self.assertIn(history.receipts[-1]["id"], str(caught.exception), "they have to find it")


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

    def test_a_delta_run_and_a_blind_one_go_side_by_side(self):
        """They look for different things. Two of the same kind by the same reviewer would find the same."""
        for source in ("cli", "host"):
            for active, other in (("blind", "delta"), ("delta", "blind")):
                history = History()
                run = history.start(subject(1), source=source, mode=active)
                now = situation(history, subject(1))
                self.assertEqual(prelaunch(now, source, mode=other), "routine", (source, active))
                error = self.assertRaisesCode("active_review_in_flight", prelaunch, now, source, mode=active)
                self.assertIn(run["id"], str(error))
        history = History()
        run = history.start(subject(1), mode="delta", backend="codex")
        now = situation(history, subject(1))
        self.assertEqual(prelaunch(now, "cli", backend="claude", mode="delta"), "routine", "another backend is another reviewer")
        self.assertEqual(prelaunch(now, "cli", backend="codex", mode="blind"), "routine")
        self.assertRaisesCode("active_review_in_flight", prelaunch, now, "cli", backend="codex", mode="delta")
        del run["body"]["mode"]
        self.assertRaisesCode("active_review_in_flight", prelaunch, now, "cli", backend="codex")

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
        for _ in range(2):
            history.review(subject(1), outcome="invalid", reasons=("refused_by_model", "no_result"))
        self.assertIsNone(self.capped(history, 2), "none of them has cost a run with a result")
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
        for more in ({"source": "host"}, {"outcome": "backend_failed", "reasons": ("rate_limited",)}, {"outcome": "invalid", "reasons": ("refused_by_model",)}):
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
        history = History()
        history.consent("revoked", "codex", "openai:signed-in")
        revoked = situation(history, subject(1), floor=HIGH, host_family=None, codex_enabled=True)
        self.assertRaisesCode("independent_reviewer_unavailable", prelaunch, revoked, "cli", backend="claude")
        history.waive(subject(1), "second_family_missing")
        self.assertEqual(prelaunch(revoked, "cli", backend="claude"), "high")

    def test_the_user_can_let_the_second_vote_go(self):
        for family in (None, "claude"):
            history = History()
            now = situation(history, subject(1), floor=HIGH, host_family=family)
            self.assertRaisesCode("independent_reviewer_unavailable", prelaunch, now, "cli")
            history.waive(subject(1), "second_family_missing")
            self.assertEqual(prelaunch(now, "cli"), "high")
            for other in (amended(2), subject(1, target="refs/remotes/origin/dev")):
                self.assertRaisesCode("independent_reviewer_unavailable", prelaunch, situation(history, other, floor=HIGH, host_family=family), "cli")


class Disputed(TempCase):
    """A blind review whose findings turned out to be none, on the very tree that it has looked at."""

    def setUp(self):
        super().setUp()
        self.history = History(is_strict=True)

    def found(self, tree=1, names=("F1",), **more):
        """What a blind run finds in a tree: the uids."""
        review = self.history.review(subject(tree), **dict({"outcome": "changes_requested", "findings": [finding(name) for name in names]}, **more))
        return [entry["uid"] for entry in review["body"]["finding_index"]]

    def ask(self, uids, *families, tree=1, **more):
        for family in families:
            self.history.dispute(subject(tree), uids, family, **more)

    def trees(self, tree=1):
        return list(policy.Lineage(situation(self.history, subject(tree))).blocking_trees())

    def test_the_tree_is_approved_without_another_commit(self):
        uids = self.found(names=("F1", "F2"))
        self.assertEqual((holds(self.history, subject(1)), self.trees()), (["open_blocking", "review_missing"], [oid(1)]))
        self.ask(uids, "claude")
        self.assertEqual(holds(self.history, subject(1)), ["open_blocking", "review_missing"], "whoever raised them does not do alone")
        self.ask(uids, "gemini")
        found = evaluate(situation(self.history, subject(1)))
        self.assertEqual((found.holds, self.trees()), ([], []))
        self.assertIn("disputed: every finding of review %s was withdrawn on this very tree, so it counts as an approval" % self.history.receipts[1]["id"], found.notes)
        self.assertEqual(holds(self.history, amended(2)), ["open_blocking", "review_missing"], "another tree with another src/a.py has to be looked at")

    def test_on_high_risk_it_is_one_vote_of_two(self):
        self.ask(self.found(), "claude", "gemini")
        self.history.gate(subject(1))
        self.assertEqual(holds(self.history, subject(1), floor=HIGH, gates={"unit": UNIT}), ["second_family_missing"], "a dispute is no blind look")
        self.history.review(subject(1), source="host")
        self.assertEqual(holds(self.history, subject(1), floor=HIGH, gates={"unit": UNIT}), [])

    def test_all_that_it_has_found_has_to_be_none(self):
        first, second = self.found(names=("F1", "F2"))
        self.ask([first], "claude", "gemini")
        found = evaluate(situation(self.history, subject(1)))
        self.assertEqual([(hold.code, hold.items) for hold in found.holds], [("open_blocking", (second,)), ("review_missing", ())])
        self.assertEqual(self.trees(), [oid(1)])

    def test_whoever_wants_another_approach_has_approved_nothing(self):
        self.ask(self.found(outcome="redesign_required"), "claude", "gemini")
        self.assertEqual((holds(self.history, subject(1)), self.trees()), (["review_missing"], [oid(1)]))

    def test_one_that_somebody_still_sees_holds(self):
        uids = self.found()
        self.ask(uids, "claude")
        self.ask(uids, "gemini", said="open")
        self.history.review(subject(1))
        self.assertEqual(holds(self.history, subject(1)), ["open_blocking"], "neither the family that raised it nor a new approval outvotes the other one")

    def test_nothing_is_fixed_on_the_same_tree(self):
        self.ask(self.found(), "claude", "gemini", said="fixed")
        self.assertEqual(holds(self.history, subject(1)), ["open_blocking", "review_missing"])

    def test_it_is_no_round_of_rework(self):
        for is_disputed in (False, True):
            self.history = History(is_strict=True)
            uids = [self.found(tree) for tree in (1, 2, 3, 4)][-1]
            if is_disputed:
                self.ask(uids, "claude", "gemini", tree=4)
            self.assertEqual((len(self.trees(4)), "rework_cap" in holds(self.history, subject(4))), (3, False) if is_disputed else (4, True))

    def test_each_is_asked_once_on_a_tree(self):
        uids = self.found()

        def asked(source, backend, tree=1):
            return [row["uid"] for row in policy.to_recheck(situation(self.history, subject(tree)), source, backend, is_dispute=True)]

        error = self.assertRaisesCode("nothing_to_recheck", policy.to_recheck, situation(self.history, subject(1)), "cli", "claude")
        self.assertIn("--dispute", str(error), "a delta run has nothing to look at, and is told what does")
        self.ask(uids, "claude", outcome="timeout")
        self.assertEqual(asked("cli", "claude"), uids, "a run that failed was none")
        self.ask(uids, "claude", said="open")
        self.assertRaisesCode("nothing_to_recheck", asked, "cli", "claude")
        self.history.review(subject(2), mode="delta", outcome="changes_requested", dispositions={uids[0]: "open"})
        self.assertEqual((asked("cli", "codex"), asked("host", None), asked("cli", "claude", 2)), (uids, uids, uids), "others, and on another tree")
        more = self.found(names=("F2",))
        self.assertEqual(asked("cli", "claude"), more, "what came to it since")
        self.history = History(is_strict=True)
        self.assertRaisesCode("nothing_to_recheck", asked, "cli", "claude")

    def test_it_goes_on_where_rework_ends_and_not_beyond_the_cap_of_runs(self):
        for tree in (1, 2, 3, 4):
            self.found(tree)
        self.assertRaisesCode("rework_cap", prelaunch, situation(self.history, subject(4)), "cli", "claude", "delta")
        self.assertEqual(prelaunch(situation(self.history, subject(4)), "cli", "claude", "delta", is_dispute=True), "routine")
        self.assertRaisesCode("run_cap", prelaunch, situation(self.history, subject(4), run_cap=4), "cli", "claude", "delta", is_dispute=True)

    def test_medium_dispute_routes_to_one_non_author_or_session_only_author_and_notes_it(self):
        # Both new and legacy blocking=True medium-only reviews approve cleanly (holds == []) untouched, waived, or disputed.
        for legacy in (False, True):
            for mode in ("untouched", "waived", "disputed"):
                self.history = History(is_strict=True)
                rec = self.history.review(subject(1), family="openai", authors=("gemini",),
                                          outcome="changes_requested" if legacy else "approved", findings=[finding("M0", "medium")])
                if legacy:
                    rec["body"]["finding_index"][0]["blocking"] = True
                uid = rec["body"]["finding_index"][0]["uid"]
                if mode == "waived":
                    self.history.waive(subject(1), "open_blocking", uids=[uid])
                elif mode == "disputed":
                    self.history.dispute(subject(1), [uid], "openai", "withdrawn")
                sit = situation(self.history, subject(1), codex_enabled=True, host_family="gemini")
                verdict = evaluate(sit)
                self.assertEqual(verdict.holds, [], (legacy, mode))
                self.assertEqual([a for a in policy.next_actions(sit, verdict) if a["action"] == "run_dispute_round"], [], (legacy, mode))
                self.assertTrue(any("advisory: medium," in n for n in verdict.notes), verdict.notes)
        # Empty changes_requested, redesign_required, and mixed high+legacy-medium still hold.
        h_empty = History(is_strict=True)
        h_empty.review(subject(1), family="openai", authors=("gemini",), outcome="changes_requested")
        self.assertEqual(holds(h_empty, subject(1)), ["review_missing"])
        h_redesign = History(is_strict=True)
        r_red = h_redesign.review(subject(1), family="openai", authors=("gemini",), outcome="redesign_required", findings=[finding("M0", "medium")])
        r_red["body"]["finding_index"][0]["blocking"] = True
        self.assertEqual(holds(h_redesign, subject(1)), ["review_missing"])
        h_mixed = History(is_strict=True)
        r_mix = h_mixed.review(subject(1), family="openai", authors=("gemini",), outcome="changes_requested",
                               findings=[finding("M0", "medium"), finding("H1", "high")])
        r_mix["body"]["finding_index"][0]["blocking"] = True
        self.assertEqual(holds(h_mixed, subject(1)), ["open_blocking", "review_missing"])


class Lifts(TempCase):
    """What a design for a rework does to the limit of blocking trees."""

    def setUp(self):
        super().setUp()
        self.history = History()

    def block(self, *trees):
        for tree in trees:
            self.history.review(amended(tree), outcome="changes_requested", findings=[finding()])

    def design(self, tree, **more):
        self.history.architect(amended(tree), **dict({"mode": "rework"}, **more))

    def snapshot(self, tree):
        """(states that were held, the limit, whether that holds the change, whether one more design would help)"""
        line = policy.Lineage(situation(self.history, amended(tree)))
        return len(line.blocking_trees()), line.rework_limit(), "rework_cap" in holds(self.history, amended(tree)), line.can_lift()

    def test_two_of_them_lift_it_and_then_the_user_has_to(self):
        self.block(1, 2, 3, 4)
        self.assertEqual(self.snapshot(4), (4, 4, True, True))
        self.assertRaisesCode("rework_cap", prelaunch, situation(self.history, amended(5)), "cli")
        self.design(4)
        self.assertEqual(self.snapshot(4), (4, 6, False, False))
        self.assertEqual(prelaunch(situation(self.history, amended(5)), "cli"), "routine")
        self.design(4)
        self.assertEqual(self.snapshot(4), (4, 6, False, False), "a second one without a round between them lifts nothing")
        self.block(5, 6)
        self.assertEqual(self.snapshot(6), (6, 6, True, True))
        self.design(6)
        self.assertEqual(self.snapshot(6), (6, 8, False, False))
        self.block(7, 8)
        self.assertEqual(self.snapshot(8), (8, 8, True, False))
        self.design(8)
        self.assertEqual(self.snapshot(8), (8, 8, True, False), "a third one lifts nothing")
        hold = next(hold for hold in evaluate(situation(self.history, amended(8))).holds if hold.code == "rework_cap")
        self.assertIn("the user has to decide", hold.text)
        self.history.waive(amended(8), "rework_cap")
        self.assertEqual(self.snapshot(8), (8, 9, False, False))

    def test_it_settles_nothing_and_allows_no_more_runs(self):
        self.block(1, 2, 3, 4)
        self.design(4)
        found = next(hold for hold in evaluate(situation(self.history, amended(4))).holds if hold.code == "open_blocking")
        self.assertEqual(len(found.items), 4, "all that was found is still open")
        self.assertRaisesCode("run_cap", prelaunch, situation(self.history, amended(4), run_cap=4), "cli")

    def test_which_design_lifts_it(self):
        elsewhere = subject(9, branch="z", commits=[{"sha": oid(9), "patch_id": oid(9), "key": "9" * 16}])
        for name, more in (("one that failed", {"outcome": "timeout"}), ("one for the beginning", {"mode": "upfront"})):
            self.history = History()
            self.block(1, 2, 3, 4)
            self.design(4, **more)
            self.assertEqual(self.snapshot(4), (4, 4, True, True), name)
        self.history.architect(elsewhere, mode="rework")
        self.assertEqual(self.snapshot(4), (4, 4, True, True), "one of other work")
        self.history = History()
        self.design(1)
        self.block(1, 2, 3, 4)
        self.assertEqual(self.snapshot(4), (4, 4, True, True), "one from before anything was found")
        self.history = History()
        self.block(1, 2)
        self.design(2)
        self.block(3, 4, 5)
        self.assertEqual(self.snapshot(5), (5, 6, False, True), "who thinks about it early has as much left as others")


class Integration(unittest.TestCase):
    """A branch that puts lanes together. What it took to get each of them right is none of its own rounds."""

    def setUp(self):
        self.history, self.commits, self.blobs = History(is_strict=True), [], {}

    def lane(self, number, branch=None, is_settled=True):
        """A lane in whose first state something was found, and which mended that in the second one. The uid of the finding."""
        file, own = "src/l%d.py" % number, {"branch": branch or "feat/l%d" % number, "target": "refs/heads/cofleet"}
        first = subject(2 * number, files=(file,), **own)
        second = subject(2 * number + 1, files=(file,), commits=first["commits"] + subject(2 * number + 1)["commits"], **own)
        uid = self.history.review(first, outcome="changes_requested", findings=[finding(file=file)])["body"]["finding_index"][0]["uid"]
        if is_settled:
            self.history.review(second, mode="delta", dispositions={uid: "fixed"})
        self.commits += second["commits"]
        self.blobs[file] = 2 * number + 1
        return uid

    def merged(self, is_known=True):
        """(the branch with the lanes that are there, what git tells of its commits)"""
        now = subject(50, branch="cofleet", files=tuple(self.blobs), blobs=self.blobs, commits=self.commits + subject(50)["commits"])
        return now, {"merged_commits": frozenset(commit["sha"] for commit in self.commits)} if is_known else {}

    def state(self, **options):
        now, more = self.merged(**options)
        line = policy.Lineage(situation(self.history, now, **more))
        return len(line.blocking_trees()), [(hold.code, hold.items) for hold in evaluate(situation(self.history, now, **more)).holds]

    def test_the_rounds_of_lanes_are_not_its_own(self):
        for number in (1, 2, 3, 4):
            self.lane(number)
        self.assertEqual(self.state(), (0, [("review_missing", ())]))
        self.assertEqual(self.state(is_known=False), (4, [("review_missing", ()), ("rework_cap", ())]), "commits that came in without a merge are its own")

    def test_what_a_lane_left_open_holds_it(self):
        for number in (1, 2, 3):
            self.lane(number)
        uid = self.lane(4, is_settled=False)
        self.assertEqual(self.state(), (0, [("open_blocking", (uid,)), ("review_missing", ())]))

    def test_what_lanes_left_open_can_be_closed_here_however_much_it_is(self):
        """As rounds of this branch they would reach `rework_cap`, and that refuses the very run that closes them."""
        uids = [self.lane(number, is_settled=False) for number in (1, 2, 3, 4)]
        self.assertEqual(self.state(), (0, [("open_blocking", tuple(uids)), ("review_missing", ())]))
        now, more = self.merged()
        about = situation(self.history, now, **more)
        self.assertEqual(prelaunch(about, "cli", "claude", "delta"), "routine")
        self.assertEqual([row["uid"] for row in policy.to_recheck(about, "cli", "claude")], uids)
        step = policy.next_actions(about)[0]
        self.assertEqual((step["action"], step["reviewer"], step["findings"]), ("run_delta", "claude", uids))
        self.history.review(now, mode="delta", dispositions=dict.fromkeys(uids, "fixed"))
        self.assertEqual(self.state(), (0, [("review_missing", ())]))

    def test_the_blind_review_of_a_lane_is_none_to_build_on(self):
        """It began from the same merge base, and still nobody has read blindly what the lanes are together."""
        self.lane(1)
        now, more = self.merged()
        about = situation(self.history, now, **more)
        with self.assertRaises(policy.SwarmError) as caught:
            policy.to_recheck(about, "cli", "claude")
        self.assertEqual(caught.exception.code, "nothing_to_recheck")
        self.assertEqual([(one["reviewer"], one["mode"]) for one in policy.next_actions(about)], [("claude", "blind")])

    def test_the_runs_of_lanes_are_not_its_own(self):
        """Neither those of the CLI nor those of every kind together. What is started on the branch itself counts."""
        lane = subject(1, branch="feat/l1", target="refs/heads/cofleet")
        self.commits, self.blobs = lane["commits"], {"src/a.py": 1}
        now, more = self.merged()

        def refused(**known):
            with self.assertRaises(policy.SwarmError) as caught:
                prelaunch(situation(self.history, now, run_cap=1, **known), "cli")
            return caught.exception.code, str(caught.exception)

        for source, runs, said in (("cli", 1, "1 runs of the CLI"), ("host", 3, "3 runs of every kind")):  # as many as a cap of one allows
            self.history = History(is_strict=True)
            for _ in range(runs):
                self.history.start(lane, source=source, state="finished")
            self.assertEqual(prelaunch(situation(self.history, now, run_cap=1, **more), "cli"), "routine", source)
            code, text = refused()
            self.assertEqual((code, text.startswith(said)), ("run_cap", True), "commits that came in without a merge are its own")
            for _ in range(runs):
                self.history.start(now, source=source, state="finished")
            code, text = refused(**more)
            self.assertEqual((code, text.startswith(said)), ("run_cap", True), "and only those of the branch are told: " + text)

    def test_what_was_found_on_the_branch_itself_counts(self):
        for number in (1, 2, 3, 4):
            self.lane(number, branch="cofleet")
        self.assertEqual(self.state()[0], 4)

    def test_a_lane_that_was_amended_before_its_merge(self):
        first = subject(1, branch="feat/a", target="refs/heads/cofleet")
        commit = {"sha": oid(999), "patch_id": oid(999), "key": first["commits"][0]["key"]}
        uid = self.history.review(first, outcome="changes_requested", findings=[finding()])["body"]["finding_index"][0]["uid"]
        self.commits, self.blobs = [commit], {"src/a.py": 2}
        self.assertEqual(self.state(), (0, [("open_blocking", (uid,)), ("review_missing", ())]), "unclosed finding survives amend across targets")
        self.history.review(subject(2, head=999, branch="feat/a", target="refs/heads/cofleet", commits=[commit]), mode="delta", dispositions={uid: "fixed"})
        self.assertEqual(self.state(), (0, [("review_missing", ())]))

    def test_merged_sublane_rework_does_not_lift_integration_cap(self):
        for tree in (1, 2, 3, 4):
            self.history.review(subject(tree, branch="cofleet"), outcome="changes_requested", findings=[finding()])
        sub = subject(20, branch="feat/sub", files=("src/sub.py",), target="refs/heads/cofleet")
        self.history.architect(sub, mode="rework")
        self.commits, self.blobs = sub["commits"], {"src/a.py": 4, "src/sub.py": 20}
        now, more = self.merged()
        self.assertEqual(policy.Lineage(situation(self.history, now, **more)).rework_limit(), 4)

    def test_renaming_or_detaching_integration_branch_keeps_its_own_caps(self):
        """A branch that has merged a lane does not reset its own rounds or runs when renamed or viewed detached."""
        lane = subject(1, branch="feat/l1", target="refs/heads/cofleet")
        self.commits, self.blobs = lane["commits"], {"src/a.py": 1}
        merged_now, more = self.merged()
        self.history.review(lane, outcome="changes_requested", findings=[finding()])
        for step in (50, 51, 52, 53):
            own = subject(step, branch="cofleet", files=tuple(self.blobs), blobs=self.blobs, commits=self.commits + subject(step)["commits"])
            self.history.review(own, outcome="changes_requested", findings=[finding()])
        own_commits = [commit for step in (50, 51, 52, 53, 54) for commit in subject(step)["commits"]]
        views = [subject(54, branch=b, files=tuple(self.blobs), blobs=self.blobs, commits=self.commits + own_commits) for b in ("release", None)]
        for later in views:
            about = situation(self.history, later, run_cap=4, **more)
            self.assertEqual(len(policy.Lineage(about).blocking_trees()), 4, repr(later["branch"]))
            with self.assertRaises(policy.SwarmError) as caught:
                prelaunch(about, "cli")
            self.assertEqual(caught.exception.code, "rework_cap", repr(later["branch"]))
        self.history.waive(views[0], "rework_cap")
        for later in views:
            with self.assertRaises(policy.SwarmError) as caught:
                prelaunch(situation(self.history, later, run_cap=4, **more), "cli")
            self.assertEqual((caught.exception.code, caught.exception.args[0].startswith("4 runs of the CLI")), ("run_cap", True), repr(later["branch"]))

    def test_merged_sublane_cap_waivers_do_not_lift_integration_caps(self):
        """Cap waivers spent in a merged lane do not carry over; waivers on the integration branch itself do, even across commits and renames."""
        lane = subject(1, branch="feat/l1", target="refs/heads/cofleet")
        self.commits, self.blobs = lane["commits"], {"src/a.py": 1}
        self.history.waive(lane, "run_cap")
        self.history.waive(lane, "rework_cap")
        now, more = self.merged()
        self.history.start(now, source="cli", state="finished")
        about = situation(self.history, now, run_cap=1, **more)
        self.assertEqual(policy.Lineage(about).rework_limit(), 4)
        with self.assertRaises(policy.SwarmError) as caught:
            prelaunch(about, "cli")
        self.assertEqual(caught.exception.code, "run_cap")
        # A waiver on the integration branch itself survives later commits and branch renames.
        self.history.waive(now, "run_cap")
        self.history.waive(now, "rework_cap")
        later = subject(51, branch="release", files=tuple(self.blobs), blobs=self.blobs, commits=now["commits"] + subject(51)["commits"])
        later_about = situation(self.history, later, run_cap=1, **more)
        self.assertEqual(policy.Lineage(later_about).rework_limit(), 5)
        self.assertEqual(prelaunch(later_about, "cli"), "routine")

    def test_amended_lane_stacked_on_integration_branch_still_excluded(self):
        """A lane cut from the integration branch and reviewed against the default target lists the integration commit too."""
        prior = subject(40, branch="cofleet")["commits"][0]
        lane_old = subject(1, branch="feat/b", commits=[prior, {"sha": oid(101), "patch_id": oid(5101), "key": "b" * 16}], head=101)
        lane_new = {"sha": oid(102), "patch_id": oid(5102), "key": "b" * 16}
        uid = self.history.review(lane_old, outcome="changes_requested", findings=[finding()])["body"]["finding_index"][0]["uid"]
        self.commits, self.blobs = [lane_new], {"src/a.py": 2}
        now = subject(50, branch="cofleet", files=("src/a.py",), blobs=self.blobs, commits=[prior, lane_new, subject(50)["commits"][0]])
        about = situation(self.history, now, run_cap=1, merged_commits=frozenset([oid(102)]))
        self.assertEqual(len(policy.Lineage(about).blocking_trees()), 0)
        self.assertEqual(prelaunch(about, "cli", "claude", "delta"), "routine")
        self.assertEqual([(h.code, h.items) for h in evaluate(about).holds], [("open_blocking", (uid,)), ("review_missing", ())])

    def test_detached_sublane_excluded_while_detached_integration_counts(self):
        """A detached review of a merged commit is a lane's; a detached review on the first-parent line is the integration branch's own."""
        lane = subject(1, branch=None, target="refs/heads/cofleet")
        self.commits, self.blobs = lane["commits"], {"src/a.py": 1}
        self.history.review(lane, outcome="changes_requested", findings=[finding()])
        now, more = self.merged()
        about = situation(self.history, now, run_cap=1, **more)
        self.assertEqual(len(policy.Lineage(about).blocking_trees()), 0)
        self.assertEqual(prelaunch(about, "cli", "claude", "delta"), "routine")
        # Now a detached review on the integration branch's own merge commit must count toward both caps.
        detached_own = dict(now, branch=None)
        self.history.review(detached_own, outcome="changes_requested", findings=[finding()])
        self.assertEqual(len(policy.Lineage(situation(self.history, now, run_cap=1, **more)).blocking_trees()), 1)
        with self.assertRaises(policy.SwarmError) as caught:
            prelaunch(situation(self.history, now, run_cap=1, **more), "cli")
        self.assertEqual(caught.exception.code, "run_cap")

    def test_same_second_key_collision_and_rebuilt_integration_keep_own_caps(self):
        """Renaming + amending a merge commit whose key collides with a lane commit, or rebuilding the branch, never drops its own caps. Git has no
        patch for a merge. It has one for a plain commit on top of that, which keeps them just as well."""
        shared_key = "c" * 16
        lane_commit = {"sha": oid(201), "patch_id": oid(5201), "key": shared_key}
        self.blobs = {"src/a.py": 1}
        cases = (
            ("same-second amend", shared_key, shared_key),
            ("rebuilt branch", "e" * 16, "d" * 16),
            ("same-second rebuilt branch", shared_key, "d" * 16),
        )
        for label, old_key, new_key in cases:
            for has_more in (False, True):
                self.history = History(is_strict=True)
                old = [lane_commit, {"sha": oid(301), "patch_id": None, "key": old_key}]
                new = [lane_commit, {"sha": oid(302), "patch_id": None, "key": new_key}]
                if has_more:
                    old.append({"sha": oid(303), "patch_id": oid(5303), "key": old_key})
                    new.append({"sha": oid(304), "patch_id": oid(5304), "key": new_key})
                old_int = subject(50, head=303 if has_more else 301, branch="cofleet", files=("src/a.py",), blobs=self.blobs, commits=old)
                self.history.review(old_int, outcome="changes_requested", findings=[finding()])
                renamed = subject(51, head=304 if has_more else 302, branch="release", files=("src/a.py",), blobs=self.blobs, commits=new)
                about = situation(self.history, renamed, run_cap=1, merged_commits=frozenset([oid(201)]))
                self.assertEqual(len(policy.Lineage(about).blocking_trees()), 1, (label, has_more))
                with self.assertRaises(policy.SwarmError) as caught:
                    prelaunch(about, "cli")
                self.assertEqual(caught.exception.code, "run_cap", (label, has_more))

    def test_a_branch_that_goes_to_another_target_by_now_keeps_its_own_caps(self):
        """It stood on a parent whose commits are a part of it now, and has another name and a merge that was made anew. The lane in it is the same."""
        parent, lane = subject(40)["commits"][0], {"sha": oid(201), "patch_id": oid(5201), "key": "c" * 16}
        merge_old, merge_new = ({"sha": oid(number), "patch_id": None, "key": key * 16} for number, key in ((301, "d"), (302, "e")))
        before = subject(50, head=301, branch="cofleet", target="refs/heads/parent", commits=[lane, merge_old])
        now = subject(51, head=302, branch="release", commits=[parent, lane, merge_new])
        self.history.review(before, outcome="changes_requested", findings=[finding()])
        self.history.waive(before, "rework_cap")
        about = situation(self.history, now, run_cap=1, merged_commits=frozenset([lane["sha"]]))
        line = policy.Lineage(about)
        self.assertEqual((len(line.blocking_trees()), line.rework_limit()), (1, 5))
        with self.assertRaises(policy.SwarmError) as caught:
            prelaunch(about, "cli")
        self.assertEqual(caught.exception.code, "run_cap")

    def test_a_commit_on_top_of_a_lane_is_of_the_branch_for_as_long_as_that_has_it(self):
        """The branch went on from the lane without a merge, and was built anew with one. Without that commit it looks like a lane that has lost one."""
        lane, own = ({"sha": oid(number), "patch_id": oid(5000 + number), "key": key * 16} for number, key in ((201, "c"), (303, "d")))
        merge = {"sha": oid(302), "patch_id": None, "key": "e" * 16}
        self.history.review(subject(50, head=303, branch="cofleet", commits=[lane, own]), outcome="changes_requested", findings=[finding()])
        for head, rest, expected in ((304, [dict(own, sha=oid(304))], 1), (302, [], 0)):
            now = subject(51, head=head, branch="release", commits=[lane, merge, *rest])
            line = policy.Lineage(situation(self.history, now, merged_commits=frozenset([lane["sha"]])))
            self.assertEqual((len(line.reviews), len(line.blocking_trees())), (1, expected), rest)

    def test_a_lane_for_the_target_of_the_branch_itself_is_told_by_its_commits(self):
        """Neither its name nor its target says so. Whatever became of it before the merge, something of its commits is left in what came in."""
        one, two = ({"sha": oid(10 + number), "patch_id": oid(5010 + number), "key": str(number) * 16} for number in (1, 2))
        merge = {"sha": oid(20), "patch_id": None, "key": "9" * 16}
        for name, branch, was, came in (
            ("another author and date", "feat/a", [one], dict(one, sha=oid(19), key="7" * 16)),
            ("amended, and looked at on no branch", None, [one], dict(one, sha=oid(19), patch_id=oid(5019))),
            ("squashed into its first commit", "feat/a", [one, two], dict(one, sha=oid(19), patch_id=oid(5019))),
            ("without its last commit", "feat/a", [one, two], one),
        ):
            for target in ("refs/remotes/origin/main", "refs/heads/cofleet"):
                self.history = History(is_strict=True)
                lane = subject(1, head=10 + len(was), branch=branch, target=target, commits=was)
                self.history.review(lane, outcome="changes_requested", findings=[finding()])
                self.history.waive(lane, "rework_cap")
                now = subject(50, head=20, branch="cofleet", commits=[came, merge])
                about = situation(self.history, now, run_cap=1, merged_commits=frozenset([came["sha"]]))
                line = policy.Lineage(about)
                self.assertEqual((len(line.reviews), len(line.blocking_trees()), line.rework_limit()), (1, 0, 4), (name, target))
                self.assertEqual(prelaunch(about, "cli", "claude", "delta"), "routine", (name, target))

    def test_squashed_or_dropped_lane_commits_stay_excluded(self):
        """Rounds on lane commits later squashed into an earlier commit or dropped before merge do not count on the integration branch."""
        c1 = {"sha": oid(11), "patch_id": oid(5011), "key": "1" * 16}
        c2 = {"sha": oid(12), "patch_id": oid(5012), "key": "2" * 16}
        c3 = {"sha": oid(13), "patch_id": oid(5013), "key": "3" * 16}
        for label, merged_commit in (
            ("autosquashed into c1", {"sha": oid(19), "patch_id": oid(5019), "key": "1" * 16}),
            ("c2 dropped, c1 kept", c1),
        ):
            self.history = History(is_strict=True)
            r1 = subject(1, head=11, branch="feat/a", target="refs/heads/cofleet", commits=[c1])
            r2 = subject(2, head=12, branch="feat/a", target="refs/heads/cofleet", commits=[c1, c2])
            r3 = subject(3, head=13, branch="feat/a", target="refs/heads/cofleet", commits=[c1, c2, c3])
            for rev in (r1, r2, r3):
                self.history.review(rev, outcome="changes_requested", findings=[finding()])
            self.commits, self.blobs = [merged_commit], {"src/a.py": 4}
            now, more = self.merged()
            about = situation(self.history, now, run_cap=1, **more)
            self.assertEqual(len(policy.Lineage(about).blocking_trees()), 0, label)
            self.assertEqual(prelaunch(about, "cli", "claude", "delta"), "routine", label)

    def test_detached_amended_and_same_second_parent_sublanes_stay_excluded(self):
        """A sub-lane reviewed against the integration branch stays excluded even when detached+amended or sharing a key with the parent."""
        shared_key = "f" * 16
        parent = {"sha": oid(401), "patch_id": oid(5401), "key": shared_key}
        old_lane = {"sha": oid(402), "patch_id": oid(5402), "key": shared_key}
        new_lane = {"sha": oid(403), "patch_id": oid(5403), "key": shared_key}
        for label, branch in (("detached amended lane", None), ("same-second parent + amended lane", "feat/l1")):
            self.history = History(is_strict=True)
            rev = subject(1, head=402, branch=branch, target="refs/heads/cofleet", commits=[old_lane])
            self.history.review(rev, outcome="changes_requested", findings=[finding()])
            self.blobs = {"src/a.py": 2}
            now = subject(50, branch="cofleet", files=("src/a.py",), blobs=self.blobs, commits=[parent, new_lane, subject(50)["commits"][0]])
            about = situation(self.history, now, run_cap=1, merged_commits=frozenset([oid(403)]))
            self.assertEqual(len(policy.Lineage(about).blocking_trees()), 0, label)
            self.assertEqual(prelaunch(about, "cli", "claude", "delta"), "routine", label)
        self.history = History(is_strict=True)
        self.history.review(subject(1, head=402, branch="feat/l1", commits=[old_lane]), outcome="changes_requested", findings=[finding()])
        about = situation(self.history, now, merged_commits=frozenset([oid(403)]))
        self.assertEqual(len(policy.Lineage(about).blocking_trees()), 1, "for the same target it may as well have been the parent, so it counts")


class Repair(unittest.TestCase):
    """A change that mends the broken target. Its gates tell that, when they pass on the merge of both."""

    ARMED = {"action": "armed", "target_ref": "refs/remotes/origin/main", "reason": REASON}
    MERGED = {"scope": "merged"}

    def now(self, *runs, before=(), about=None, **more):
        history = History()
        history.review(subject(1))
        history.review(subject(1), source="host")
        for run in before:
            history.gate(subject(1), **run)
        history.add("main_broken", None, self.ARMED)
        for run in runs:
            history.gate(subject(1), **run)
        return situation(history, about or subject(1), **dict({"gates": {"unit": UNIT}}, **more))

    def check(self, expected, *runs, **more):
        found = evaluate(self.now(*runs, **more))
        self.assertEqual([hold.code for hold in found.holds], expected, (runs, more))
        self.assertEqual(any(note.startswith("main_broken_repair: ") for note in found.notes), "main_broken" not in expected)

    def test_it_goes_when_its_gates_pass_on_the_merge(self):
        self.check(["main_broken", "gates_missing"])
        self.check(["main_broken"], {})
        self.check([], self.MERGED)
        self.check([], {"outcome": "failed", "scope": "merged"}, self.MERGED)
        self.check(["main_broken", "gates_missing"], self.MERGED, {"outcome": "failed", "scope": "merged"})
        self.check(["main_broken"], before=[self.MERGED])
        self.check(["main_broken", "gates_missing"], self.MERGED, about=subject(1, tip=150))

    def test_all_that_it_needs_have_to_pass(self):
        both, slow = {"unit": UNIT, "slow": SLOW}, {"name": "slow", "argv": ("npm", "run", "e2e"), "scope": "merged"}
        self.check([], self.MERGED, gates=both)
        self.check(["main_broken", "gates_missing"], self.MERGED, gates=both, floor=HIGH)
        self.check([], self.MERGED, slow, gates=both, floor=HIGH)

    def test_without_a_gate_nothing_tells_that_it_mends_anything(self):
        self.check(["main_broken"], self.MERGED, gates={})

    def test_a_gate_whose_paths_it_does_not_touch_has_to_pass_as_well(self):
        """What broke the target may lie anywhere, so one that is for other files is no gate less."""
        scoped = {"unit": dict(UNIT, paths=["web/**"])}
        self.check(["main_broken", "gates_missing"], gates=scoped)
        self.check(["main_broken"], {}, gates=scoped)
        self.check([], self.MERGED, gates=scoped)
        self.check([], self.MERGED, gates=scoped, floor=HIGH)

    def test_which_gates_are_still_to_run(self):
        self.assertEqual(policy.gates_for_repair(self.now({})), ("unit",), "it passed on HEAD, and that does not do")
        self.assertEqual(policy.gates_for_repair(self.now(self.MERGED)), ())
        history = History()
        self.assertEqual(policy.gates_for_repair(situation(history, subject(1), gates={"unit": UNIT})), (), "nothing is broken")


class NextActions(TempCase):
    """What `verify` and `status` say can be done now. All of it follows from the receipts, and nothing that is named would be refused."""

    def setUp(self):
        super().setUp()
        self.history = History(is_strict=True)

    def found(self, tree=1, **more):
        """What Claude finds in a tree: the uid."""
        given = {"outcome": "changes_requested", "findings": [finding()]}
        return self.history.review(subject(tree), **dict(given, **more))["body"]["finding_index"][0]["uid"]

    def plan(self, about=None, **more):
        now = situation(self.history, about or subject(1), **dict({"gates": {"unit": UNIT}}, **more))
        found = policy.next_actions(now)
        self.assertEqual(policy.next_actions(now, evaluate(now)), found, "the same receipts give the same steps")
        for one in found:
            self.assertAllowed(now, one)
        self.assertEqual([one["action"] for one in found if one["action"] == "ready_to_ship"], [] if evaluate(now).holds else ["ready_to_ship"])
        return found

    def assertAllowed(self, now, action):
        """That a run which is named would be let in, and be asked about these findings."""
        if "reviewer" in action:
            source, backend = ("host", None) if action["reviewer"] == "host" else ("cli", action["reviewer"])
            is_dispute = action["action"] == "run_dispute_round"
            prelaunch(now, source, backend, action["mode"], is_dispute)
            if action["mode"] == "delta":
                rows = policy.to_recheck(now, source, backend, is_dispute)
                self.assertLessEqual(set(action.get("findings", ())), {row["uid"] for row in rows})

    def names(self, *args, **more):
        """Each step as "action", "action reviewer mode", and with a "?" when it is optional."""
        return [" ".join(filter(None, (one["action"], one.get("reviewer"), one.get("mode")))) + ("?" if one.get("optional") else "") for one in self.plan(*args, **more)]

    def test_a_change_that_nobody_has_looked_at(self):
        self.assertEqual(self.plan(), [
            {"action": "run_review", "reviewer": "claude", "mode": "blind", "command": "review --author <family> --backend claude"},
            {"action": "run_gate", "gates": ["unit"], "why": "unit: it did not run on this tree", "command": "gate"}])
        self.assertEqual(self.names(floor=HIGH, codex_enabled=True), ["run_review claude blind", "run_review codex blind", "run_gate"], "all side by side")
        self.assertEqual(self.names(floor=HIGH), ["run_review claude blind", "run_review host blind", "run_gate"])
        self.assertEqual(self.plan(floor=HIGH)[1]["command"], "review --author <family> --export-view")
        moved = self.plan(subject(1, tip=150), floor=HIGH)[-1]
        self.assertEqual((moved["action"], moved["merged"], moved["command"]), ("run_gate", True, "gate --merged"))

    def test_who_has_written_it_is_not_asked_first(self):
        self.history.start(subject(1), authors=("claude",), state="abandoned")
        self.assertEqual(self.names(), ["run_review host blind", "run_gate"])
        self.assertEqual(self.names(host_family=None, codex_enabled=True), ["run_review codex blind", "run_gate"])
        self.assertIn("--author claude --backend codex", self.plan(host_family=None, codex_enabled=True)[0]["command"])

    def test_a_run_that_goes_on_is_not_started_again(self):
        run = self.history.start(subject(1))
        found = self.plan(floor=HIGH)
        self.assertEqual(found[0], {"action": "wait_active_run", "runs": [run["id"]]})
        self.assertEqual(self.names(floor=HIGH), ["wait_active_run", "run_review host blind", "run_gate"], "and the rest does not wait for it")

    def test_when_nothing_holds_it(self):
        self.history.review(subject(1))
        self.assertEqual(self.names(), ["run_gate"])
        self.history.gate(subject(1))
        self.assertEqual(self.plan(), [{"action": "ready_to_ship"}])

    def test_a_finding_is_mended_or_disputed(self):
        uid = self.found()
        found = self.plan()
        self.assertEqual(found[0], {"action": "fix_findings", "findings": [uid]})
        self.assertEqual(self.names(), ["fix_findings", "run_dispute_round claude delta?", "run_dispute_round host delta?"], "a gate would run on code that goes")
        self.assertEqual(found[1]["command"], "review --author human --backend claude --delta --dispute --attach <rebuttal.md>")
        self.assertEqual(found[2]["command"], "review --author human --export-view --delta --dispute --attach <rebuttal.md>")
        self.history.dispute(subject(1), [uid], "claude")
        self.assertEqual(self.names(), ["fix_findings", "run_dispute_round host delta?"], "only who has not said anything yet")
        self.history.dispute(subject(1), [uid], "gemini")
        self.assertEqual(self.names(), ["run_gate"], "its tree is approved by that")

    def test_one_outside_the_change_is_disputed_first(self):
        uid = self.found(findings=[finding(file="src/other.py")])
        found = self.plan()
        self.assertEqual(self.names(), ["run_dispute_round claude delta", "run_dispute_round host delta", "fix_findings"])
        self.assertEqual((found[0]["early_stop"], found[0]["findings"]), (["out_of_scope"], [uid]))

    def test_one_that_a_patch_did_not_settle_is_disputed_first(self):
        uid = self.found()
        self.history.review(subject(2), mode="delta", outcome="changes_requested", dispositions={uid: "open"})
        self.assertEqual(self.names(subject(2)), ["run_dispute_round claude delta", "run_dispute_round host delta", "fix_findings"])
        self.assertEqual(self.plan(subject(2))[0]["early_stop"], ["repeated"])

    def test_one_more_in_the_same_place(self):
        first = self.found()
        second = self.found(2)
        found = self.plan(subject(2))
        self.assertEqual(self.names(subject(2)), ["run_delta claude delta", "run_dispute_round host delta", "fix_findings", "stop_the_line_rework?"])
        self.assertEqual([one.get("findings") for one in found[:3]], [[first], [second], [second]])
        rows = policy.to_recheck(situation(self.history, subject(2)), "host", None, is_dispute=True)
        self.assertEqual([row["uid"] for row in rows], [second], "dispute excludes changed finding awaiting normal delta")

    def test_a_dispute_gets_what_the_plan_sends_there(self):
        """The file of the first finding is as it was, but a patch in another one may have settled it. So who raised it looks again, and only what
        else stands is disputed."""
        first, now = self.found(), subject(2, files=("src/a.py", "src/b.py"), blobs={"src/a.py": 1})
        everybody = (("host", None), ("cli", "claude"), ("cli", "codex"))

        def disputed(source, backend):
            return [row["uid"] for row in policy.to_recheck(situation(self.history, now), source, backend, is_dispute=True)]

        for who in everybody:
            self.assertEqual(disputed(*who), [first], "nothing else is open, so whoever takes it for wrong can say so")
        second = self.history.review(now, outcome="changes_requested", findings=[finding(file="src/b.py")])["body"]["finding_index"][0]["uid"]
        asked = [(one["action"], one["reviewer"], one["findings"]) for one in self.plan(now) if "reviewer" in one]
        self.assertEqual(asked, [("run_delta", "claude", [first]), ("run_dispute_round", "host", [second])])
        for who in everybody:
            self.assertEqual(disputed(*who), [second], who)
        self.history.dispute(now, [second], "gemini")
        self.assertRaisesCode("nothing_to_recheck", disputed, "host", None)
        self.history.waive(now, "open_blocking", uids=[second])
        self.assertEqual(disputed("host", None), [first], "the other one does not stand any more")

    def test_redesign_required_emits_stop_the_line_rework_until_redesigned(self):
        uid = self.found(outcome="redesign_required")
        found = self.plan()
        self.assertEqual([one["action"] for one in found], ["stop_the_line_rework"])
        self.assertEqual(found[0]["findings"], [uid])
        self.history.architect(subject(1), mode="rework")
        self.assertEqual([one["action"] for one in self.plan()], ["fix_findings"])

    def test_gate_conflict_failure_and_explicit_high_risk(self):
        self.history.review(subject(1))
        self.history.gate(subject(1), scope="merged", outcome="conflict")
        self.assertEqual([one["action"] for one in self.plan()], ["resolve_conflict"])
        self.history.gate(subject(1), scope="merged", outcome="failed")
        self.assertEqual([one["action"] for one in self.plan()], ["fix_gate"])
        self.history = History(is_strict=True)
        self.history.review(subject(1))
        self.history.review(subject(1), source="host")
        found = self.plan(declared="high", gates={"slow": SLOW})
        self.assertEqual(found[-1]["command"], "gate --id slow")

    def test_who_does_not_agree_is_for_the_user(self):
        uid = self.found()
        self.history.dispute(subject(1), [uid], "claude")
        self.history.dispute(subject(1), [uid], "gemini", said="open")
        self.assertEqual(self.names(codex_enabled=True), ["fix_findings", "escalate_human?"], "nobody else is asked: no majority overrules it")
        self.assertEqual((self.plan()[1]["reason"], self.plan()[1]["findings"]), ("dispute_impasse", [uid]))

    def test_code_that_has_changed_since_is_looked_at_again(self):
        uid = self.found()
        found = self.plan(subject(2))
        self.assertEqual(self.names(subject(2)), ["run_delta claude delta", "run_gate"], "that run gives the vote as well")
        self.assertEqual((found[0]["findings"], found[0]["command"]), ([uid], "review --author human --backend claude --delta"))
        self.history.review(subject(2), mode="delta", dispositions={uid: "fixed"})
        self.assertEqual(self.names(subject(2)), ["run_gate"])

    def test_two_others_look_again_when_who_raised_it_is_away(self):
        uid = self.history.review(subject(1), family="openai", outcome="changes_requested", findings=[finding()])["body"]["finding_index"][0]["uid"]
        found = [one for one in self.plan(subject(2)) if one["action"] == "run_delta"]
        self.assertEqual([(one["reviewer"], one["findings"]) for one in found], [("claude", [uid]), ("host", [uid])])
        found = [one for one in self.plan(subject(2), codex_enabled=True) if one["action"] == "run_delta"]
        self.assertEqual([one["reviewer"] for one in found], ["codex"])

    def test_a_delta_run_that_is_the_vote_too(self):
        """On high risk a blind run of Claude Code was there before, so its delta run settles the finding and gives the first vote."""
        self.found()
        self.assertEqual(self.names(subject(2), floor=HIGH), ["run_delta claude delta", "run_review host blind", "run_gate"])

    def test_a_delta_run_by_a_family_that_did_not_write_the_change(self):
        """Claude wrote it and has found something too, and so has to settle that. The vote is for Codex, which has looked at it blindly."""
        codex = dict(SecondDelta.CODEX, authors=("claude",))
        uid = self.found(authors=("claude",))
        self.history.review(subject(1), **codex)
        self.assertEqual(self.names(subject(2), codex_enabled=True), ["run_delta claude delta", "run_review codex delta", "run_gate"])
        self.history.review(subject(2), mode="delta", authors=("claude",), dispositions={uid: "fixed"})
        self.assertEqual(self.names(subject(2), codex_enabled=True), ["run_review codex delta", "run_gate"], "nothing is open, and its vote is missing")
        self.history.review(subject(2), mode="delta", dispositions={uid: "fixed"}, not_checked=(gap(),), **codex)
        self.assertEqual(self.names(subject(2), codex_enabled=True), ["run_review codex blind", "run_gate"], "with a gap it was none")

    def test_who_has_to_settle_a_finding_gives_the_vote_as_well(self):
        self.history.review(subject(1))
        self.history.review(subject(1), outcome="changes_requested", findings=[finding()], **SecondDelta.CODEX)
        self.assertEqual(self.names(subject(2), codex_enabled=True), ["run_delta codex delta", "run_gate"])

    def both_looked(self):
        """Claude Code and Codex have approved tree 1 blindly, and tree 2 is of high risk."""
        self.history = History(is_strict=True)
        self.history.review(subject(1))
        self.history.review(subject(1), **SecondDelta.CODEX)

    def test_on_high_risk_each_is_asked_for_the_delta_run_that_is_missing(self):
        high, second = {"floor": HIGH, "codex_enabled": True}, "run_review codex delta"
        self.both_looked()
        self.assertEqual(self.names(subject(2), **high), ["run_review claude delta", second, "run_gate"])
        self.history.review(subject(2), mode="delta", outcome="timeout")
        self.assertEqual(self.names(subject(2), **high), ["run_review claude delta", second, "run_gate"], "that was no answer")
        self.history.review(subject(2), mode="delta")
        self.assertEqual(self.names(subject(2), **high), [second, "run_gate"], "Claude Code has given its vote")
        self.history.review(subject(2), outcome="invalid", mode="delta", reasons=("refused_by_model",), **SecondDelta.CODEX)
        self.assertEqual(self.names(subject(2), **high), ["run_review codex blind", "run_gate"], "who refused is asked for the other kind")
        self.both_looked()
        self.history.waive(subject(2), "second_family_missing")
        self.assertEqual(self.names(subject(2), **high), ["run_review claude blind", "run_gate"], "no delta run does alone here")

    def test_after_a_delta_run_that_was_no_vote_a_blind_one_is_next(self):
        for more in ({"not_checked": (gap(),)}, {"not_checkable": ("logo.png",)}, {"model": None}, {"outcome": "changes_requested"}):
            for known, others in (({}, []), ({"floor": HIGH, "codex_enabled": True}, ["run_review codex delta"])):
                self.both_looked()
                self.history.review(subject(2), mode="delta", **more)
                self.assertEqual(self.names(subject(2), **known), ["run_review claude blind", *others, "run_gate"], (more, known))

    def test_the_line_is_stopped(self):
        for tree in (1, 2, 3):
            self.found(tree)
        self.assertIn("stop_the_line_rework?", self.names(subject(3)))
        self.found(4)
        found = self.plan(subject(4))
        self.assertEqual(self.names(subject(4)), ["run_dispute_round claude delta", "run_dispute_round host delta", "stop_the_line_rework"], "no patch is next")
        self.assertEqual(found[-1]["command"], "architect --mode rework --prompt <brief.md>")
        for last in (4, 6):
            self.history.architect(subject(last), mode="rework")
            self.assertIn("fix_findings", self.names(subject(last)), "with a design the work goes on")
            self.found(last + 1)
            self.found(last + 2)
        found = self.plan(subject(8))
        self.assertEqual(([one["action"] for one in found][-1], found[-1]["reason"]), ("escalate_human", "rework_cap"))
        self.assertNotIn("stop_the_line_rework", [one["action"] for one in found])

    def test_what_only_the_user_can_decide(self):
        self.history.start(subject(1), state="abandoned")
        found = self.plan(gates={}, run_cap=1)
        self.assertEqual([(one["action"], one["reason"]) for one in found], [("escalate_human", "run_cap")])
        self.history = History()
        found = self.plan(floor=HIGH, host_family=None)
        self.assertEqual([(one["action"], one.get("reason")) for one in found], [("escalate_human", "independent_reviewer_unavailable"), ("run_gate", None)])
        self.history.review(subject(1))
        self.history.review(subject(1), source="host")
        found = self.plan(floor=HIGH, gates={})
        self.assertEqual(found, [{"action": "ready_to_ship"}])

    def test_what_somebody_has_to_look_at(self):
        self.history.review(subject(1), not_checkable=("build.bin",))
        self.history.gate(subject(1))
        [found] = self.plan()
        self.assertEqual((found["action"], found["gaps"]), ("inspect_coverage_gap", ["build.bin (binary)"]))
        now = situation(self.history, subject(1), corrupt=["x.json"])
        self.assertEqual([one["action"] for one in policy.next_actions(now)], ["inspect_corrupt_receipt"], "nobody knows what else holds")
        about = subject(1, files=("src/a.py", "src/b.py"))
        self.history = History()
        self.history.review(about)
        [found] = self.plan(about, gates={}, require_architect_for={"paths": ["src/**"]})
        self.assertEqual((found["action"], found["command"]), ("run_architect", "architect --mode upfront --prompt <brief.md>"))

    def test_a_broken_target(self):
        self.history.review(subject(1))
        self.history.gate(subject(1))
        self.history.add("main_broken", None, Repair.ARMED)
        found = self.plan()
        self.assertEqual([one["action"] for one in found], ["resolve_main_broken", "run_gate"])
        self.assertEqual((found[1]["gates"], found[1]["command"]), (["unit"], "gate --merged"))
        self.history.gate(subject(1), scope="merged")
        self.assertEqual(self.plan(), [{"action": "ready_to_ship"}])

    def test_a_branch_that_goes_to_another_one(self):
        """Its last receipt says so, and the caller has not. Everything is told as asked, and before that how to ask."""
        onto = "refs/heads/cofleet"
        now = situation(self.history, subject(1), recorded_target=onto)
        found = evaluate(now)
        self.assertEqual([hold.code for hold in found.holds], holds(self.history, subject(1)), "it holds nothing by itself")
        self.assertTrue(found.notes[0].startswith("base_ref_mismatch: "), found.notes)
        self.assertIn("--base " + onto, found.notes[0])
        first = self.plan(recorded_target=onto)[0]
        self.assertEqual((first["action"], first["base"], first["command"]), ("check_base_ref", onto, "verify --base " + onto))
        self.assertFalse([note for note in evaluate(situation(self.history, subject(1))).notes if note.startswith("base_ref_mismatch")])
        there = self.plan(subject(1, target=onto), non_default_target="refs/remotes/origin/main")
        self.assertEqual([one["command"].endswith(" --base " + onto) for one in there], [True, True], "each call names it from then on")

    def test_a_step_for_people(self):
        for action, expected in (
            ({"action": "ready_to_ship"}, "ready_to_ship"),
            ({"action": "run_gate", "gates": ["unit", "e2e"], "merged": True, "command": "gate --merged"}, "run_gate: unit, e2e -> cofleet.py gate --merged"),
            ({"action": "escalate_human", "reason": "run_cap", "why": "w"}, "escalate_human (run_cap)"),
            ({"action": "run_dispute_round", "reviewer": "host", "mode": "delta", "early_stop": ["out_of_scope"], "findings": ["f-1"], "command": "review"},
             "run_dispute_round (host, delta, out_of_scope): f-1 -> cofleet.py review"),
            ({"action": "fix_findings", "findings": ["f-1"], "optional": True}, "fix_findings (optional): f-1"),
        ):
            self.assertEqual(policy.action_text(action), expected)


class V11Policy(unittest.TestCase):
    def test_design_advised_linked_design_and_require_architect_for(self):
        from cofleet.risk import Change
        history = History()
        multi = subject(1, files=("packages/a/x.py", "packages/b/y.py", "packages/c/z.py"))
        history.review(multi)
        # 3 production modules without design link -> non-blocking design_advised note, no hold when unconfigured.
        verdict = evaluate(situation(history, multi))
        self.assertEqual(verdict.holds, [])
        self.assertTrue(any("design_advised:" in n for n in verdict.notes), verdict.notes)

        # With require_architect_for configured -> waivable architect_missing hold.
        req = {"paths": ["core/**"], "min_modules": 3, "new_module": True}
        held = evaluate(situation(history, multi, require_architect_for=req))
        self.assertEqual([h.code for h in held.holds], ["architect_missing"])
        self.assertIn("architect_missing", policy.waivable(situation(history, multi, require_architect_for=req)))

        # Upfront linked design clears hold and emits non-retroactive design note.
        history.architect(run_id="a-1111111111111111")
        upfront = [{"run_id": "a-1111111111111111", "branch": "feat/x", "target_ref": "refs/remotes/origin/main",
                    "head_sha": multi["merge_base"], "mode": "upfront", "had_diff": False, "output_path": "/tmp/d.md",
                    "created_ns": 10, "implement_links": []}]
        ok_up = evaluate(situation(history, multi, require_architect_for=req, design_links=upfront))
        self.assertEqual(ok_up.holds, [])
        self.assertTrue(any("design: a-1111111111111111 (/tmp/d.md)" in n and "retroactive" not in n for n in ok_up.notes))

        # Retroactive design (had_diff=True) marks retroactive in note.
        retro_link = [dict(upfront[0], head_sha=multi["head_sha"], had_diff=True)]
        ok_ret = evaluate(situation(history, multi, require_architect_for=req, design_links=retro_link))
        self.assertTrue(any("retroactive" in n for n in ok_ret.notes))

        # Exemptions: pure docs, pure tests, and single-file <= 10 lines are exempt from require_architect_for!
        for exempt_subj, stats in (
            (subject(2, files=("core/README.md",)), []),
            (subject(3, files=("core/test_a.py",)), []),
            (subject(4, files=("core/tiny.py",)), [Change("core/tiny.py", "M", "100644", "100644", 6, 4, False)]),
        ):
            h = History()
            h.review(exempt_subj)
            self.assertEqual(holds(h, exempt_subj, require_architect_for=req, change_stats=stats), [], exempt_subj["changed"])
        # Single-file 11 lines matching paths IS held!
        sub_big = subject(5, files=("core/big.py",))
        h2 = History()
        h2.review(sub_big)
        self.assertEqual(
            holds(h2, sub_big, require_architect_for=req, change_stats=[Change("core/big.py", "M", "100644", "100644", 11, 0, False)]),
            ["architect_missing"],
        )
        # new_module trigger
        sub_new = subject(6, files=("packages/newmod/a.py",))
        h3 = History()
        h3.review(sub_new)
        self.assertEqual(
            holds(h3, sub_new, require_architect_for={"new_module": True}, new_modules=frozenset(("packages/newmod",))),
            ["architect_missing"],
        )

    def test_a_design_counts_until_its_work_is_delivered(self):
        """One that was made on the branch counts from then on, and one that a run was linked to from the time of that: a design for
        many lanes is older than what most of them have delivered."""
        now, main, dev = subject(1, files=("src/a.py", "src/b.py")), "refs/remotes/origin/main", "refs/remotes/origin/dev"
        history, run = History(), {"branch": "feat/x", "target_ref": main, "linked_ns": 300}
        history.review(now)
        history.architect(run_id="a-1111111111111111")
        away = {"branch": "feat/campaign", "created_ns": 100}  # made elsewhere, and before the delivery at 200
        for name, more, expected in (
            ("made before the delivery", {"created_ns": 100}, False),
            ("made at the time of it", {"created_ns": 200}, False),
            ("made after it", {"created_ns": 300}, True),
            ("made after it for another target", {"created_ns": 300, "target_ref": dev}, False),
            ("made after it, and nobody knows for which target", {"created_ns": 300, "target_ref": None}, True),
            ("made on a commit of this change", dict(away, created_ns=300, head_sha=now["head_sha"]), True),
            ("made on such a commit before the delivery", dict(away, head_sha=now["head_sha"]), False),
            ("made after it on another branch", dict(away, created_ns=300), False),
            ("linked after it", dict(away, implement_links=[run]), True),
            ("linked before it", dict(away, implement_links=[dict(run, linked_ns=150)]), False),
            ("linked before it, and made after it elsewhere", dict(away, created_ns=300, implement_links=[dict(run, linked_ns=150)]), False),
            ("linked before it and once more after it", dict(away, implement_links=[dict(run, linked_ns=150), run]), True),
            ("linked on another branch", dict(away, implement_links=[dict(run, branch="feat/y")]), False),
            ("linked for another target", dict(away, implement_links=[dict(run, target_ref=dev)]), False),
            ("linked for this target, and made for another", dict(away, target_ref=dev, implement_links=[run]), True),
            ("linked when no run named a target", dict(away, implement_links=[dict(run, target_ref=None)]), True),
            ("linked when no run named a target, and made for another", dict(away, target_ref=dev, implement_links=[dict(run, target_ref=None)]), False),
        ):
            link = dict({"run_id": "a-1111111111111111", "branch": "feat/x", "target_ref": main, "head_sha": now["merge_base"], "mode": "upfront",
                         "had_diff": False, "output_path": None, "created_ns": 100, "implement_links": []}, **more)
            about = situation(history, now, require_architect_for={"paths": ["src/**"]}, design_links=[link], design_cutoff=200)
            self.assertEqual([hold.code for hold in evaluate(about).holds], [] if expected else ["architect_missing"], name)
            before = {key: now[key] for key in ("branch", "target_ref", "commits")}  # all that `implement` knows
            self.assertIs(policy.covers(link, before, 200), expected, name)

    def designed(self, about=None, outcome="ok", links=(), cutoff=0):
        """What is said of a change that needs a design, after a run of the architect about some state, or about none. Its receipt is
        written at 3."""
        now, history = subject(1, files=("src/a.py", "src/b.py")), History()
        history.review(now)
        if outcome:
            history.architect(about, outcome, run_id="a-1111111111111111")
        found = evaluate(situation(history, now, require_architect_for={"paths": ["src/**"]}, design_links=list(links), design_cutoff=cutoff))
        return [hold.code for hold in found.holds], [note for note in found.notes if note.startswith("design: ")]

    LINK = {"run_id": "a-1111111111111111", "branch": "feat/x", "target_ref": "refs/remotes/origin/main", "head_sha": oid(100), "mode": "upfront",
            "had_diff": False, "output_path": None, "created_ns": 100, "implement_links": []}

    def test_a_link_alone_is_no_design(self):
        """It is a file beside the receipts. Only the receipt tells that there was a run, and that it came to something."""
        held = ["architect_missing"], []
        self.assertEqual(self.designed(outcome=None, links=[self.LINK]), held)
        for outcome in ("backend_failed", "timeout", "interrupted", "invalid"):
            self.assertEqual(self.designed(outcome=outcome, links=[self.LINK]), held, outcome)
        self.assertEqual(self.designed(links=[dict(self.LINK, run_id="a-2222222222222222")]), held, "that is the design of another link")
        self.assertEqual(self.designed(links=[self.LINK]), ([], ["design: a-1111111111111111 (upfront)"]))

    def test_a_design_from_before_there_were_links(self):
        """Its receipt has to do by itself, and is held to the same: this target, and after the last delivery."""
        held, files = (["architect_missing"], []), ("src/a.py", "src/b.py")
        now, dev = subject(1, files=files), "refs/remotes/origin/dev"
        for cutoff in (0, 2):
            self.assertEqual(self.designed(now, cutoff=cutoff), ([], ["design: a-1111111111111111 (architect, retroactive)"]))
        self.assertEqual(self.designed(now, cutoff=3), held)
        self.assertEqual(self.designed(now, outcome="timeout"), held)
        self.assertEqual(self.designed(subject(1, files=files, target=dev)), held)
        self.assertEqual(self.designed(now, links=[dict(self.LINK, target_ref=dev)]), held, "it has a link, and that says for what it was made")

    def test_early_stop_the_line_observed_model_non_default_target_and_oversized_pr(self):
        from cofleet.risk import Change
        # 2nd blocking tree with stall signals (no progress, same file, new critical/high) -> stop_the_line 2/4.
        history = History()
        history.review(amended(1), outcome="changes_requested", findings=[finding("F1", "high", "src/a.py")])
        history.review(amended(2), outcome="changes_requested", findings=[finding("F2", "high", "src/a.py")])
        v2 = evaluate(situation(history, amended(2), non_default_target="refs/remotes/origin/main"))
        self.assertTrue(any("stop_the_line: 2/4" in n and "same file" in n for n in v2.notes), v2.notes)
        self.assertTrue(any("observed_model: claude-opus-5-6" in n for n in v2.notes), v2.notes)
        self.assertTrue(any("not origin default branch" in n for n in v2.notes), v2.notes)

        # 3rd blocking tree -> stop_the_line 3/4 advising architect --mode rework.
        history.review(amended(3), outcome="changes_requested", findings=[finding("F3", "high", "src/b.py")])
        v3 = evaluate(situation(history, amended(3)))
        self.assertTrue(any("stop_the_line: 3/4" in n and "architect --mode rework" in n for n in v3.notes), v3.notes)

        # oversized_pr_warning: > 1500 non-test production lines OR > 25 changed files (non-blocking).
        big_lines = [Change("src/a.py", "M", "100644", "100644", 1000, 501, False)]
        h_big = History()
        h_big.review(subject(1))
        vb = evaluate(situation(h_big, subject(1), change_stats=big_lines))
        self.assertEqual(vb.holds, [])
        self.assertTrue(any("oversized_pr_warning:" in n for n in vb.notes), vb.notes)

        # > 1500 lines in docs/tests alone does NOT trigger oversized_pr_warning.
        doc_lines = [Change("docs/guide.md", "M", "100644", "100644", 3000, 0, False)]
        vd = evaluate(situation(h_big, subject(1, files=("docs/guide.md",)), change_stats=doc_lines))
        self.assertFalse(any("oversized_pr_warning:" in n for n in vd.notes), vd.notes)

        # > 25 changed files triggers oversized_pr_warning even with small line counts.
        many = subject(2, files=tuple("src/f%d.py" % i for i in range(26)))
        h_many = History()
        h_many.review(many)
        vm = evaluate(situation(h_many, many, change_stats=[Change("src/f%d.py" % i, "M", "100644", "100644", 2, 0, False) for i in range(26)]))
        self.assertTrue(any("oversized_pr_warning:" in n for n in vm.notes), vm.notes)

    def test_where_a_change_begins_to_be_too_large(self):
        """`review` asks `oversized_notes` before a run, and `verify` says the same. Neither holds anything by it."""
        from cofleet.risk import Change
        for files, counted, expected in (
            (1, [("src/a.py", 1500, 0)], None), (1, [("src/a.py", 1000, 500)], None), (1, [("src/a.py", 1501, 0)], "1501 production lines across 1 changed files"),
            (2, [("src/a.py", 1000, 500), ("src/b.py", 0, 1)], "1501 production lines across 2 changed files"),
            (25, [], None), (26, [], "0 production lines across 26 changed files"),
            (1, [("docs/guide.md", 3000, 0)], None), (1, [("tests/test_a.py", 3000, 0)], None), (2, [("src/a.py", 1500, 0), ("docs/guide.md", 3000, 0)], None),
        ):
            about, history = subject(1, files=tuple("src/f%d.py" % number for number in range(files))), History()
            history.review(about)
            now = situation(history, about, change_stats=[Change(path, "M", "100644", "100644", added, deleted, False) for path, added, deleted in counted])
            found = policy.oversized_notes(now)
            self.assertEqual(found, [] if expected is None else [
                "oversized_pr_warning: %s (threshold >1500 lines or >25 files); split into smaller single-topic PRs before paying O(N^2) "
                "blind-review cost and risking rework_cap" % expected], (files, counted))
            verdict = evaluate(now)
            self.assertEqual((verdict.holds, [note for note in verdict.notes if note.startswith("oversized_pr_warning: ")]), ([], found))
            self.assertEqual(prelaunch(now, "cli"), "routine")

    def test_late_delivered_review_import_preserves_implement_authorship(self):
        """A review of delivered commit P imported after a newer implement run on branch B must not erase claude authorship."""
        p, now, history = subject(1, branch="feat/b"), subject(2, branch="feat/b"), History()
        s_p = history.start(p, source="host")
        impl = history.add("implement", None, {"changed_paths": ["src/a.py"], "worktree_id": "wt1"})
        r_p = history.review(p, source="host", run_id=s_p["id"])
        impl_links = [{"run_id": impl["id"], "branch": "feat/b", "worktree_id": "wt1", "created_ns": impl["created_ns"]}]
        sit = situation(history, now, delivered_ids=frozenset((s_p["id"], r_p["id"])), impl_links=impl_links)
        self.assertIn("claude", policy.Lineage(sit).authors)

    def test_moved_target_requires_merged_path_gate_on_routine_and_waived_main_broken_keeps_gates(self):
        # F1: Routine risk with a path-scoped gate passed on HEAD must re-run on --merged once the target moved into its paths, or nobody knows where.
        gates = {"core": {"argv": ["npm", "test"], "required_for": "all", "paths": ["src/core/**"]}}
        before, after = subject(1, files=("src/core/a.py", "src/app.py")), subject(1, tip=101, files=("src/core/a.py", "src/app.py"))
        h1 = History()
        h1.review(before)
        h1.gate(before, "core", "passed", "head")
        self.assertEqual(holds(h1, before, gates=gates), [])
        self.assertEqual(holds(h1, after, gates=gates), ["gates_missing"])
        self.assertEqual(policy.gate_evidence(situation(h1, after, gates=gates), "routine"), [])
        for path, held in (("src/core/b.py", ["gates_missing"]), ("docs/b.md", [])):
            known = merge_diffs(("src/core/a.py", "src/app.py"), frozenset((path,)), tip=101)
            self.assertEqual(holds(h1, after, gates=gates, merge_diffs=known), held, path)
        # F2: Waiving only main_broken while target is still armed must NOT drop a failing path-scoped gate into out-of-scope.
        web_gates = {"web": {"argv": ["npm", "test"], "required_for": "all", "paths": ["web/**"]}}
        now = subject(2, files=("src/app.py",))
        h2 = History()
        h2.review(now)
        h2.add("main_broken", None, {"action": "armed", "target_ref": now["target_ref"], "reason": "broken"})
        h2.gate(now, "web", "failed", "merged")
        h2.waive(now, "main_broken")
        self.assertEqual(holds(h2, now, gates=web_gates), ["gates_missing"])

    def test_stale_head_failure_schedules_merged_gate_when_target_moved(self):
        # F1: When target moves and a gate requires a merged run (paths or high risk), a stale HEAD failure must schedule run_gate --merged, not fix_gate.
        path_gates = {"core": {"argv": ["npm", "test"], "required_for": "all", "paths": ["src/core/**"]}}
        before, after = subject(1, files=("src/core/app.py",)), subject(1, tip=101, files=("src/core/app.py",))
        h1 = History()
        h1.review(after)
        h1.gate(before, "core", "failed", "head")
        v1 = evaluate(situation(h1, after, gates=path_gates))
        self.assertIn("the target has moved; run it with --merged", v1.holds[0].text)
        p1 = policy.next_actions(situation(h1, after, gates=path_gates))
        self.assertEqual([a["action"] for a in p1], ["run_gate"])
        self.assertTrue(p1[0]["merged"])
        # High risk without paths also ignores stale HEAD failure once target moves.
        h2 = History()
        h2.review(after)
        h2.review(after, source="host")
        h2.gate(before, "unit", "failed", "head")
        p2 = policy.next_actions(situation(h2, after, floor=HIGH, gates={"unit": UNIT}))
        self.assertEqual([a["action"] for a in p2], ["run_gate"])
        self.assertTrue(p2[0]["merged"])
        # Routine risk without paths: a stale HEAD failure after target movement also schedules run_gate --merged (matching bare gate),
        # while a HEAD pass on routine non-path gates still stays valid, and coexisting path gates are scheduled together.
        h3 = History()
        h3.review(after)
        h3.gate(before, "unit", "failed", "head")
        both_gates = {"unit": UNIT, "core": {"argv": ["npm", "test"], "required_for": "all", "paths": ["src/core/**"]}}
        v3 = evaluate(situation(h3, after, gates=both_gates))
        self.assertIn("unit: the target has moved; run it with --merged", v3.holds[0].text)
        p3 = policy.next_actions(situation(h3, after, gates=both_gates))
        self.assertEqual([a["action"] for a in p3], ["run_gate"])
        self.assertTrue(p3[0]["merged"])
        self.assertEqual(p3[0]["gates"], ["unit", "core"])
        # Armed main_broken on an unmoved target with a distinct merged_argv must schedule run_gate --merged, not fix_gate on HEAD failure.
        h4 = History()
        h4.review(before)
        web = {"web": {"argv": ["npm", "test"], "merged_argv": ["sh", "merged.sh"], "required_for": "all", "paths": ["web/**"]}}
        h4.gate(before, "web", "failed", "head")
        h4.add("main_broken", None, {"action": "armed", "target_ref": before["target_ref"], "reason": "broken"})
        p4 = policy.next_actions(situation(h4, before, gates=web))
        self.assertEqual([a["action"] for a in p4], ["resolve_main_broken", "run_gate"])
        self.assertTrue(p4[1]["merged"])
        self.assertEqual(p4[1]["gates"], ["web"])


class BlindOnceVoteRule(unittest.TestCase):
    """Red-Before-Fix contract tests for blind-once + clean-delta vote rule."""

    def test_high_risk_two_blocking_rounds_then_clean_delta_of_each_family_clears(self):
        history = History()
        r1 = history.review(subject(1), outcome="changes_requested", findings=[finding("F1")], risk="high")
        c1 = history.review(subject(1), outcome="changes_requested", findings=[finding("F2")], risk="high", **SecondDelta.CODEX)
        u1, u2 = r1["body"]["finding_index"][0]["uid"], c1["body"]["finding_index"][0]["uid"]
        r2 = history.review(subject(2), mode="delta", outcome="changes_requested", dispositions={u1: "fixed"}, findings=[finding("F3")])
        c2 = history.review(subject(2), mode="delta", outcome="changes_requested", dispositions={u2: "fixed"}, findings=[finding("F4")], **SecondDelta.CODEX)
        u3, u4 = r2["body"]["finding_index"][0]["uid"], c2["body"]["finding_index"][0]["uid"]
        history.review(subject(3), mode="delta", dispositions={u3: "fixed"})
        history.review(subject(3), mode="delta", dispositions={u4: "fixed"}, **SecondDelta.CODEX)
        history.gate(subject(3))
        self.assertEqual(holds(history, subject(3), floor=HIGH, gates={"unit": UNIT}), [])

    def test_routine_two_rounds_then_clean_non_author_delta_clears(self):
        history = History()
        r1 = history.review(subject(1), outcome="changes_requested", findings=[finding("F1")])
        u1 = r1["body"]["finding_index"][0]["uid"]
        r2 = history.review(subject(2), mode="delta", outcome="changes_requested", dispositions={u1: "fixed"}, findings=[finding("F2")])
        u2 = r2["body"]["finding_index"][0]["uid"]
        history.review(subject(3), mode="delta", dispositions={u2: "fixed"})
        history.gate(subject(3))
        self.assertEqual(holds(history, subject(3), gates={"unit": UNIT}), [])

    def test_anchor_with_material_gap_still_anchors_clean_delta(self):
        history = History()
        r1 = history.review(subject(1), outcome="changes_requested", findings=[finding("F1")], not_checked=(gap("schema"),))
        u1 = r1["body"]["finding_index"][0]["uid"]
        history.review(subject(2), mode="delta", dispositions={u1: "fixed"})
        history.gate(subject(2))
        self.assertEqual(holds(history, subject(2), gates={"unit": UNIT}), [])

    def test_clean_blind_then_gate_only_fix_allows_delta_without_prior_findings(self):
        history = History()
        history.review(subject(1))
        now = situation(history, subject(2), gates={"unit": UNIT})
        self.assertEqual(policy.to_recheck(now, "cli", "claude"), [])
        plan = policy.next_actions(now)
        self.assertEqual((plan[0]["action"], plan[0]["reviewer"], plan[0]["mode"]), ("run_review", "claude", "delta"))

    def test_when_a_delta_run_is_refused_with_nothing_open(self):
        for name, *looks in (
            ("nobody has looked",), ("the blind review is of this very tree", (2, {"outcome": "changes_requested"})), ("of a part", (1, {"reviewed_from": oid(900)})),
            ("another approach was wanted", (1, {}), (1, {"source": "host", "outcome": "redesign_required"})), ("an author", (1, {"authors": ("claude",)})),
            ("its second one", (1, {}), (2, {"mode": "delta", "not_checked": (gap(),)})), ("a blind vote is there", (1, {}), (2, {"source": "host"})),
            ("it refused this tree", (1, {}), (2, {"mode": "delta", "outcome": "invalid", "reasons": ("refused_by_model",)})),
        ):
            history = History()
            for tree, look in looks:
                history.review(subject(tree), **look)
            for source in ("cli", "host"):
                with self.assertRaises(policy.SwarmError, msg=(name, source)) as caught:
                    policy.to_recheck(situation(history, subject(2)), source, "claude")
                self.assertEqual(caught.exception.code, "nothing_to_recheck", name)
                self.assertIn("would give no vote here", str(caught.exception))

    def test_which_redesign_voids_an_anchor(self):
        """R is the run that wants one, and A the blind review of tree 1: each letter stands first for its beginning, and then for its end."""
        for order, tree, outcome, is_void in (
            ("RRAA", 3, "redesign_required", False), ("RRAA", 1, "redesign_required", True), ("RARA", 3, "redesign_required", True),
            ("AARR", 3, "redesign_required", True), ("AARR", 1, "redesign_required", True), ("RARA", 1, "invalid", False), ("AARR", 3, "timeout", False),
        ):
            for who in ({}, {"mode": "guided"}, {"mode": "delta"}, {"source": "host"}, SecondDelta.CODEX):
                history, runs = History(), {}
                looks = {"R": (subject(tree), dict(who, outcome=outcome, findings=[finding("R1")])), "A": (subject(1), {})}
                for one in order:
                    about, look = looks[one]
                    if one in runs:
                        history.review(about, run_id=runs[one]["id"], **look)
                    else:
                        runs[one] = history.start(about, look.get("source", "cli"), look.get("mode", "blind"))
                found = policy.Lineage(situation(history, subject(2))).blind_anchor("claude")
                self.assertEqual(found is None, is_void, (order, tree, outcome, who))

    def test_a_redesign_that_was_let_go_voids_the_anchor_and_no_blind_vote(self):
        history = History()
        history.review(subject(1))
        for tree, more in ((1, {"mode": "delta"}), (2, {})):
            raised = history.review(subject(tree), source="host", outcome="redesign_required", findings=[finding()])
            history.architect(subject(tree), mode="rework")
            history.waive(subject(2), "open_blocking", uids=[raised["body"]["finding_index"][0]["uid"]])
            self.assertEqual(holds(history, subject(2)), ["review_missing"], tree)
            history.review(subject(2), **more)
            self.assertEqual(holds(history, subject(2)), ["review_missing"] if more else [], tree)

    def test_host_redesign_on_tree_1_voids_codex_anchor_for_tree_2(self):
        history = History()
        c1 = history.review(subject(1), outcome="changes_requested", findings=[finding("F1")], risk="high", **SecondDelta.CODEX)
        u1 = c1["body"]["finding_index"][0]["uid"]
        h1 = history.review(subject(1), source="host", outcome="redesign_required", findings=[finding("F2")])
        u2 = h1["body"]["finding_index"][0]["uid"]
        history.review(subject(2), risk="high")
        history.review(subject(2), mode="delta", dispositions={u1: "fixed", u2: "fixed"}, **SecondDelta.CODEX)
        history.gate(subject(2))
        self.assertEqual(holds(history, subject(2), floor=HIGH, gates={"unit": UNIT}), ["second_family_missing"])

    def test_second_full_delta_after_open_or_gap_never_replaces_blind_vote(self):
        # Routine: open first full delta consumes the single delta vote attempt on tree 2; second delta closes finding but needs blind vote.
        h1 = History()
        r1 = h1.review(subject(1), outcome="changes_requested", findings=[finding("F1")])
        u1 = r1["body"]["finding_index"][0]["uid"]
        h1.review(subject(2), mode="delta", outcome="changes_requested", dispositions={u1: "open"})
        h1.review(subject(2), mode="delta", dispositions={u1: "fixed"})
        h1.gate(subject(2))
        self.assertEqual(holds(h1, subject(2), gates={"unit": UNIT}), ["review_missing"])
        # Material gap on first full delta also consumes the vote attempt even if a later delta runs clean.
        h2 = History()
        r2 = h2.review(subject(1), outcome="changes_requested", findings=[finding("F1")])
        u2 = r2["body"]["finding_index"][0]["uid"]
        h2.review(subject(2), mode="delta", dispositions={u2: "fixed"}, not_checked=(gap("schema"),))
        h2.review(subject(2), mode="delta", dispositions={u2: "fixed"})
        h2.gate(subject(2))
        self.assertEqual(holds(h2, subject(2), gates={"unit": UNIT}), ["review_missing"])
        # Timed-out delta does NOT consume the vote attempt; retry settles cleanly.
        h3 = History()
        r3 = h3.review(subject(1), outcome="changes_requested", findings=[finding("F1")])
        u3 = r3["body"]["finding_index"][0]["uid"]
        h3.review(subject(2), mode="delta", outcome="timeout")
        h3.review(subject(2), mode="delta", dispositions={u3: "fixed"})
        h3.gate(subject(2))
        self.assertEqual(holds(h3, subject(2), gates={"unit": UNIT}), [])

    def test_high_risk_waived_first_or_partial_vote_asks_codex_blind_not_delta(self):
        # Waived review_missing: Codex delta cannot form a pair, so plan asks codex blind (before and even if a Codex delta exists).
        h1 = History()
        h1.review(subject(1), risk="high", **SecondDelta.CODEX)
        h1.waive(subject(2), "review_missing")
        h1.gate(subject(2))
        s1 = situation(h1, subject(2), floor=HIGH, gates={"unit": UNIT}, codex_enabled=True)
        self.assertFalse(policy.Lineage(s1).awaits_delta("openai"))
        p1 = policy.next_actions(s1)
        self.assertEqual([(a["action"], a.get("reviewer"), a.get("mode")) for a in p1], [("run_review", "codex", "blind")])
        h1.review(subject(2), mode="delta", **SecondDelta.CODEX)
        p1_after = policy.next_actions(situation(h1, subject(2), floor=HIGH, gates={"unit": UNIT}, codex_enabled=True))
        self.assertEqual([(a["action"], a.get("reviewer"), a.get("mode")) for a in p1_after], [("run_review", "codex", "blind")])
        # Waived partial_review: Claude has only a partial vote, so Codex delta cannot pair either -> asks codex blind.
        h2 = History()
        h2.review(subject(1), risk="high", **SecondDelta.CODEX)
        h2.review(subject(2), reviewed_from=oid(900), risk="high")
        h2.waive(subject(2), "partial_review")
        h2.gate(subject(2))
        s2 = situation(h2, subject(2), floor=HIGH, gates={"unit": UNIT}, codex_enabled=True)
        self.assertFalse(policy.Lineage(s2).awaits_delta("openai"))
        p2 = policy.next_actions(s2)
        self.assertEqual([(a["action"], a.get("reviewer"), a.get("mode")) for a in p2], [("run_review", "codex", "blind")])

    def test_high_risk_delta_of_codex_as_an_author_only_where_no_other_family_can_look(self):
        history = History()
        history.review(subject(1), authors=("openai",), risk="high", **SecondDelta.CODEX)
        for host, expected in (("gemini", False), (None, True)):
            now = situation(history, subject(2), floor=HIGH, codex_enabled=True, host_family=host)
            self.assertEqual(policy.Lineage(now).awaits_delta("openai"), expected, host)


if __name__ == "__main__":
    unittest.main()
