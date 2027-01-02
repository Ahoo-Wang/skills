import sys; sys.dont_write_bytecode = True
# What `review` knows about a change before anybody looks at it: by the receipts, by the links beside them, and by git.

import json
import os
import types
import unittest
from unittest import mock

from _support import REPO_ID, History, RepoCase, TempCase, finding, gap, subject

from cofleet import config, gitio, policy, receipts, review, work_ops


class Links(RepoCase):
    """The link of an `implement` run says for which branch that wrote. One that nobody can go by may be about this very change."""

    def setUp(self):
        super().setUp()
        self.trust()
        repo = gitio.open_repo(self.repo)
        self.place = review.Place(repo, receipts.Store(REPO_ID), config.load_user_config(), gitio.load_subject(repo, None))

    def look(self, ledger=None):
        """The first look at the change, as each command begins."""
        place = self.place
        place.situation = review.load_situation(place.repo, place.store, place.config, place.subject, ledger=ledger)
        return place.situation

    def link(self):
        return work_ops.save_impl_link(self.place.store, "i-" + "1" * 16, "feat/x", "w1", 1)

    def assertHeld(self, where, why):
        """That the change is held for this file or folder, which is told once however often somebody looks, and not by the ledger."""
        ledger = self.place.store.load()
        for look in (self.look, self.look, self.place.learn, self.place.learn):
            now = look(ledger)
            self.assertEqual([line.startswith(where + ": ") for line in now.corrupt], [True], (why, now.corrupt))
        self.assertEqual(ledger.corrupt, [], why)
        hold = policy.evaluate(now).holds[0]
        self.assertEqual((hold.code, where in hold.text), ("corrupt_receipt", True), why)
        self.assertRaisesCode("corrupt_receipt", policy.prelaunch, now, "cli")
        self.assertEqual([one["action"] for one in policy.next_actions(now)], ["inspect_corrupt_receipt"], why)

    def test_one_that_is_broken_holds_the_change(self):
        path = self.link()
        with open(path, encoding="utf-8") as handle:
            sound = json.load(handle)
        parts = [json.dumps({key: value for key, value in sound.items() if key != gone}) for gone in ("run_id", "branch", "worktree_id", "created_ns")]
        for text in ("", "{", "[]", *parts):
            self.put(path, text)
            self.assertHeld(path, text)
        self.put(path, json.dumps(sound))
        for now in (self.look(), self.place.learn(self.place.store.load())):
            self.assertEqual((now.corrupt, now.impl_links), ([], [sound]), "somebody has mended it")

    def test_one_that_may_not_be_read_holds_it_and_so_does_the_folder(self):
        if not os.geteuid():
            self.skipTest("root may read everything")
        path = self.link()
        for where, mode, sound in ((path, 0, 0o600), (os.path.dirname(path), 0o300, 0o700)):
            os.chmod(where, mode)
            self.addCleanup(os.chmod, where, sound)
            self.assertHeld(where, oct(mode))
            os.chmod(where, sound)

    def test_a_folder_that_is_not_there_holds_nothing(self):
        self.assertFalse(os.path.lexists(os.path.join(self.place.store.folder, "impl-links")))
        for now in (self.look(), self.place.learn(self.place.store.load())):
            self.assertEqual((now.corrupt, now.impl_links), ([], []))
            self.assertNotIn("corrupt_receipt", [hold.code for hold in policy.evaluate(now).holds])

    def test_it_is_told_beside_what_is_wrong_with_the_receipts(self):
        path, ledger = self.link(), self.place.store.load()
        self.put(path, "{")
        ledger.corrupt.append("a.json: it is broken")
        for look in (self.look, self.place.learn, self.place.learn):
            corrupt = look(ledger).corrupt
            self.assertEqual((corrupt[0], [line.startswith(path + ": ") for line in corrupt[1:]]), ("a.json: it is broken", [True]))
        self.assertEqual(ledger.corrupt, ["a.json: it is broken"], "the ledger may be that of other worktrees too")


class Names(TempCase):
    """Of which family a model is. A review that is written goes by the same names as one that is read again."""

    def test_they_are_those_of_the_receipts(self):
        for name in ("MODEL_NAMES", "OTHER_NAMES", "family_of", "named_families"):
            self.assertIs(getattr(review, name), getattr(receipts, name), name)

    def test_a_known_name_counts_wherever_it_stands(self):
        for model in ("chatglm3-6b", "mixtral-8x7b", "codestral-2508", "openrouter/mistralai/Mixtral-8x22B"):
            for usual in ("claude", "openai"):
                self.assertEqual(review.family_of(usual, model), "other", (usual, model))
            for given in (None, "gemini"):
                self.assertEqual(review.host_family(given, "gemini", model), "other", (given, model))


class Lanes(RepoCase):
    """What git tells of a branch that puts lanes together."""

    def load_state(self):
        """(the change of HEAD, those of its commits that came in by a merge)"""
        repo = gitio.open_repo(self.repo)
        now = gitio.load_subject(repo, None).data
        return now, gitio.merged_in(repo.root, now["merge_base"], now["head_sha"])

    def test_a_merge_that_is_made_anew_keeps_the_runs_of_the_branch(self):
        """The commit of the lane and both merges are of the same second and author, and all of these states have the same tree."""
        history, (lane, _) = History(is_strict=True), self.load_state()
        history.review(lane, outcome="changes_requested", findings=[finding(file="src/app.py")])
        for branch, message in (("swarm", "merge"), ("release", "merge once more")):
            self.git("checkout", "-q", "-b", branch, "origin/main")
            self.git("merge", "-q", "--no-ff", "-m", message, "feat/x")
            now, merged = self.load_state()
            self.assertEqual({commit["sha"]: commit["patch_id"] is None for commit in now["commits"]}, {now["head_sha"]: True, lane["head_sha"]: False})
            self.assertEqual((merged, {commit["key"] for commit in now["commits"]}), (frozenset([lane["head_sha"]]), {lane["commits"][0]["key"]}))
            about = policy.Situation(now, history.receipts, history.states, run_cap=1, merged_commits=merged)
            if branch == "swarm":
                self.assertEqual(policy.prelaunch(about, "cli"), "routine", "the run of the lane is none of its own")
                history.review(now, outcome="changes_requested", findings=[finding(file="src/app.py")])
        error = self.assertRaisesCode("run_cap", policy.prelaunch, about, "cli")
        self.assertIn("1 runs of the CLI", str(error))


class DeltaAdmissionRace(RepoCase):
    """F2: what an ordinary delta run has to recheck is asked once more under the admission lock."""

    def admit(self, history, prior_uids=()):
        """The check of a delta run on tree 2 that was prepared with these findings, by the receipts that are there now."""
        ledger, place = types.SimpleNamespace(receipts=history.receipts, states=history.states, corrupt=[]), mock.Mock()
        place.learn.side_effect = lambda l: setattr(place, "situation", policy.Situation(subject(2), l.receipts, l.states)) or place.situation
        review._admission(place, {
            "source": "cli", "mode": "delta", "backend": "claude", "authors": ["human"],
            "input_sha256": {policy.DELTA_PROMPT: "0" * 64}, "prior_uids": list(prior_uids),
        })(ledger)

    def test_admission_rejects_stale_vote_delta_after_intervening_full_delta(self):
        h = History()
        h.review(subject(1))
        self.admit(h)
        # A prepared vote-only delta (prior_uids=[]) is admitted AFTER an intervening full delta finished with a material gap.
        h.review(subject(2), mode="delta", not_checked=(gap("schema"),))
        self.assertRaisesCode("nothing_to_recheck", self.admit, h)

    def test_admission_rejects_a_delta_whose_findings_changed_meanwhile(self):
        h = History()
        h.review(subject(1))
        uid = h.review(subject(1), source="host", outcome="changes_requested", findings=[finding()])["body"]["finding_index"][0]["uid"]
        error = self.assertRaisesCode("nothing_to_recheck", self.admit, h)
        self.assertIn("changed while the snapshot was prepared", str(error))
        self.admit(h, [uid])


if __name__ == "__main__":
    unittest.main()
