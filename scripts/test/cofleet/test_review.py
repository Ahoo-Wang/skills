import sys; sys.dont_write_bytecode = True
# What `review` knows about a change before anybody looks at it: by the receipts, by the links beside them, and by git.

import json
import os
import types
import unittest
from unittest import mock

from _support import REPO_ID, History, RepoCase, TempCase, finding, gap, subject, tree_hash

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


class Moves(RepoCase):
    """What git tells of the merge with a target that has moved. By that a gate with `paths` is wanted again, or not."""

    def declared(**more):
        return {".cofleet.json": json.dumps({"schema_version": 1, "gates": {"core": dict({"argv": ["true"]}, **more)}})}

    SCOPED, PLAIN = declared(paths=["src/**"]), declared()
    base_files = dict(RepoCase.base_files, **SCOPED)

    def setUp(self):
        super().setUp()
        self.start = self.git("rev-parse", "origin/main")

    def look(self):
        repo = gitio.open_repo(self.repo)
        return review.load_situation(repo, receipts.Store(REPO_ID), config.load_user_config(), gitio.load_subject(repo, None))

    def tip(self, files):
        """The tip of the target after one more commit there."""
        self.on_target(files)
        return self.git("rev-parse", "origin/main")

    def _tested(self):
        """The tree that the last run of a gate has tested."""
        return self.receipts().of("gate")[-1]["body"]["tested_tree"]

    def test_what_the_merge_differs_in(self):
        """From the target, from where the change began, from HEAD, and from each earlier merge on which a gate has passed."""
        self.ok("gate")
        head, own = self._tested(), {"src/app.py"}
        self.assertEqual(self.look().merge_diffs, {}, "the target is where it was")
        first = self.tip({"other.txt": "o\n"})
        since = {first: own, self.start: own | {"other.txt"}, head: {"other.txt"}}
        self.assertEqual(self.look().merge_diffs, since)
        self.ok("gate", "--id", "core", "--merged")
        then, moved = self._tested(), {"README.md", "docs/b.md"}
        self.assertEqual(self.look().merge_diffs, since, "that was the present merge itself")
        second = self.tip({"README.md": None, "docs/b.md": self.base_files["README.md"]})
        self.assertEqual(self.look().merge_diffs, {
            second: own, self.start: own | moved | {"other.txt"}, head: moved | {"other.txt"}, then: moved}, "what is renamed has both names")
        self.assertEqual(policy.missing_gates(self.look()), ())
        self.ok("gate", "--id", "core", "--merged")
        self.publish(first)
        self.assertEqual(self.look().merge_diffs, since, "a non-ancestor target tip is not reused after history rewrite")
        self.assertEqual(self.look().target_moves, {}, "only a waiver goes by these")

    def test_a_run_on_another_tree_tells_nothing(self):
        self.tip({"other.txt": "o\n"})
        self.ok("gate", "--id", "core", "--merged")
        self.commit("more", {"src/b.py": "b = 1\n"})
        self.tip({"docs/b.md": "b\n"})
        self.assertIn(self._tested(), self.look().merge_diffs)
        self.assertEqual(policy.missing_gates(self.look()), ("core",))

    def test_an_earlier_pass_outside_paths_carries_across_commits_and_target_moves(self):
        self.ok("gate", "--id", "core")
        self.commit("docs only", {"docs/c.md": "c\n"})
        self.assertEqual(policy.missing_gates(self.look()), ())
        self.tip({"other.txt": "o\n"})
        self.assertEqual(policy.missing_gates(self.look()), ())
        # Also when the prior pass was on a merge before both an unrelated commit and an unrelated target move.
        self.ok("gate", "--id", "core", "--merged")
        merged_id = self.receipts().of("gate")[-1]["id"]
        self.commit("more docs", {"docs/d.md": "d\n"})
        self.tip({"other2.txt": "o2\n"})
        looked = self.look()
        self.assertEqual(policy.missing_gates(looked), ())
        self.assertEqual(policy.gate_evidence(looked, "routine"), [merged_id])

    def test_rewound_target_merged_pass_not_carried_when_tree_matches_head(self):
        # F3: merged gate passes on tree M against target T; local branch merges T (HEAD tree == M),
        # then target rewinds to start B (T is no longer an ancestor of target): M must NOT be carried.
        self.tip({"other.txt": "o\n"})
        self.ok("gate", "--id", "core", "--merged")
        self.git("merge", "-q", "-m", "merge target", "origin/main")
        self.publish(self.start)
        self.assertEqual(policy.missing_gates(self.look()), ("core",))

    def test_objects_that_are_not_here(self):
        self.ok("gate")
        self.tip({"other.txt": "o\n"})
        self.assertEqual(policy.missing_gates(self.look()), ())
        with mock.patch.object(gitio, "differing", lambda *_: None):
            now = self.look()
        self.assertEqual((now.merge_diffs, policy.missing_gates(now)), ({}, ("core",)))
        real = gitio.differing
        with mock.patch.object(gitio, "differing", lambda root, one, other, extra=None: None if one == self.start else real(root, one, other, extra)):
            partial = self.look()
        self.assertEqual(policy.missing_gates(partial), ("core",), "partial merge_diffs fails closed")

    def test_what_the_change_touches_on_the_merge(self):
        """git makes the merge for that, and `status` asks it too. So nothing of it may stay in the repository, or anywhere else."""
        for files, expected in (
            ({"other.txt": "o\n"}, {"src/app.py"}), ({"src/app.py": None, "lib/app.py": self.base_files["src/app.py"]}, {"lib/app.py"}),
            ({"lib/app.py": "def one():\n    return 3\n"}, None),  # a conflict
        ):
            tip, before = self.tip(files), tree_hash(self.tmp)
            found = self.look().merge_diffs
            self.assertEqual((found.get(tip), bool(found)), (expected, expected is not None), files)
            self.assertEqual(tree_hash(self.tmp), before, files)

    def test_the_settings_of_the_repository_have_no_say_in_it(self):
        """The gate runs in a clone, which has none of them, so what is known of the merge must not go by them either."""
        tip = self.tip({"src/app.py": None, "lib/app.py": self.base_files["src/app.py"]})
        known = self.look().merge_diffs
        self.assertEqual(known[tip], {"lib/app.py"})
        for key, value in {"merge.renames": "false", "diff.renames": "false", "merge.directoryRenames": "false"}.items():
            self.git("config", key, value)
        self.assertEqual(self.look().merge_diffs, known)

    def test_without_paths_nobody_has_to_know(self):
        self.tip(self.PLAIN)
        self.ok("gate", "--id", "core", "--merged")
        self.tip({"other.txt": "o\n"})
        self.assertEqual((self.look().target_moves, self.look().merge_diffs), ({}, {}))
        self.assertEqual(policy.missing_gates(self.look()), ("core",), "a run on an earlier merge is none on this one")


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
