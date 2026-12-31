import sys; sys.dont_write_bytecode = True
import os
import subprocess
import time
import unittest
from unittest import mock

import _support as sup
from test_forge import install_fake_forge
from ahoo_swarm import base, forge, gitio, outcome, receipts, retro

SHIP_CLI = sup.CLI


class OutcomeCase(sup.RepoCase):
    def _store(self):
        repo = gitio.open_repo(self.repo)
        rid, _ = gitio.repo_id(repo, {})
        return repo, receipts.Store(rid)

    def _write_shipped(self, store, repo, *, pr_number, forge_name="github", head_sha=None, first_ship=True):
        subject = gitio.load_subject(repo, "main").data
        sha = head_sha or subject["head_sha"]
        return outcome.append_delivery(store, "shipped", subject, {
            "forge": forge_name, "forge_repo": "org/app", "pr_number": pr_number,
            "pr_url": "https://example.com/org/app/pull/%d" % pr_number,
            "pr_action": "create" if first_ship else "update", "branch": "feat/x",
            "target_ref": subject["target_ref"], "target_tip": subject["target_tip"],
            "head_sha": sha, "head_tree": subject["head_tree"], "prev_remote_sha": "",
            "force_rewrite": False, "merge_mode": "auto_merge_pinned" if forge_name == "github" else "open_manual",
            "required_checks": ["ci/test"], "effective_risk": "routine",
            "review_receipt_ids": [], "gate_receipt_ids": [], "waiver_ids": [],
            "plan_digest": "a" * 64, "first_ship": first_ship,
        })

    def _run_cli(self, *args, forge_dir=None, extra_env=None):
        path_val = (forge_dir + os.pathsep if forge_dir else "") + os.environ["PATH"]
        env = sup.clean_env(
            AHOO_SWARM_STATE_DIR=self.state, AHOO_SWARM_CONFIG_DIR=self.config,
            HOME=self.home, TMPDIR=os.path.join(self.tmp, "tmp"), PATH=path_val,
            **(extra_env or {}),
        )
        done = subprocess.run(
            ["python3", "-B", "-I", SHIP_CLI, *args], cwd=self.repo, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
        )
        return sup.Ran(done)


class OutcomeTests(OutcomeCase):
    def test_outcome_sync_first_push_green_excludes_cancelled_and_is_idempotent(self):
        repo, store = self._store()
        sha = gitio.load_subject(repo, "main").head
        self._write_shipped(store, repo, pr_number=101, forge_name="github", head_sha=sha)
        # Second PR: still OPEN -> must not write terminal outcome yet.
        self._write_shipped(store, repo, pr_number=102, forge_name="github", head_sha=sha)
        # Third PR: updated + real CI failure -> first_push_green = False.
        self._write_shipped(store, repo, pr_number=103, forge_name="github", head_sha=sha, first_ship=True)
        self._write_shipped(store, repo, pr_number=103, forge_name="github", head_sha="f" * 40, first_ship=False)

        fdir = install_fake_forge(self, [
            {"tool": "gh", "prefix": ["pr", "view", "101"], "stdout": {
                "number": 101, "state": "MERGED", "headRefOid": sha, "mergedAt": "2026-12-30T02:00:00Z",
                "commits": [{"oid": sha}],
                "statusCheckRollup": [
                    {"conclusion": "SUCCESS", "status": "COMPLETED"},
                    {"conclusion": "CANCELLED", "status": "COMPLETED"},
                ],
            }},
            {"tool": "gh", "prefix": ["pr", "view", "102"], "stdout": {
                "number": 102, "state": "OPEN", "headRefOid": sha, "mergedAt": None,
                "commits": [{"oid": sha}], "statusCheckRollup": [],
            }},
            {"tool": "gh", "prefix": ["pr", "view", "103"], "stdout": {
                "number": 103, "state": "MERGED", "headRefOid": "f" * 40, "mergedAt": "2026-12-30T03:00:00Z",
                "commits": [{"oid": sha}, {"oid": "f" * 40}],
                "statusCheckRollup": [
                    {"conclusion": "FAILURE", "status": "COMPLETED"},
                    {"conclusion": "CANCELLED", "status": "COMPLETED"},
                ],
            }},
        ], tools=("gh",))

        ran = self._run_cli("outcome", "sync", "--json", forge_dir=fdir)
        self.assertEqual(ran.code, 0, str(ran))
        self.assertDone(ran)
        res = ran.result()
        self.assertEqual(res["synced"], 2)
        self.assertEqual(res["still_open"], 1)

        outcomes = {r["body"]["pr_number"]: r["body"] for r in outcome.load_delivery(store).of("outcome")}
        self.assertTrue(outcomes[101]["first_push_green"])
        self.assertTrue(outcomes[101]["first_ship_sha_matched"])
        self.assertEqual(outcomes[101]["ci_real_failures"], 0)
        self.assertEqual(outcomes[101]["ci_cancelled"], 1)
        self.assertEqual(outcomes[101]["ship_update_count"], 0)
        self.assertEqual(outcomes[101]["post_open_commits"], 0)

        self.assertFalse(outcomes[103]["first_push_green"])
        self.assertFalse(outcomes[103]["first_ship_sha_matched"])
        self.assertEqual(outcomes[103]["ship_update_count"], 1)
        self.assertEqual(outcomes[103]["post_open_commits"], 1)
        self.assertEqual(outcomes[103]["ci_real_failures"], 1)

        # Idempotent second sync: 101 and 103 skipped, only 102 still open.
        ran2 = self._run_cli("outcome", "sync", "--json", forge_dir=fdir)
        self.assertEqual(ran2.result()["synced"], 0)
        self.assertEqual(ran2.result()["already_terminal"], 2)
        self.assertEqual(ran2.result()["still_open"], 1)
        self.assertEqual(store.load().corrupt, [])

    def test_outcome_sync_gitea_and_human_record_enrichment(self):
        repo, store = self._store()
        sha = gitio.load_subject(repo, "main").head
        self._write_shipped(store, repo, pr_number=7, forge_name="gitea", head_sha=sha)
        fdir = install_fake_forge(self, [
            {"tool": "gt", "prefix": ["--no-input", "repo", "view"], "stdout": {"full_name": "org/app"}},
            {"tool": "gt", "prefix": ["--no-input", "pr", "view", "7"], "stdout": {
                "number": 7, "state": "closed", "merged": True, "head": "feat/x", "base": "main",
                "head_sha": sha, "head_repo": "org/app", "url": "https://gitea.example/org/app/pulls/7",
                "merged_at": "2026-12-30T04:00:00Z",
            }},
            {"tool": "gt", "prefix": ["--no-input", "api", "--paginate", "repos/org/app/pulls/7/commits"], "stdout": [{"sha": sha}]},
            {"tool": "gt", "prefix": ["--no-input", "api", "repos/org/app/commits/%s/status" % sha],
             "stdout": {"statuses": [{"status": "success"}]}},
        ], tools=("gt",))
        ran = self._run_cli("outcome", "sync", "--json", forge_dir=fdir)
        self.assertEqual(ran.code, 0, str(ran))
        self.assertEqual(ran.result()["synced"], 1)

        rec = self._run_cli(
            "outcome", "record", "--pr", "7", "--escaped-defect",
            "--root-cause", "missing edge guard", "--note", "patched in PR #8", "--json",
            forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "gitea"},
        )
        self.assertEqual(rec.code, 0, str(rec))
        self.assertDone(rec)
        all_outcomes = outcome.load_delivery(store).of("outcome")
        self.assertEqual(len(all_outcomes), 2)
        human = [r["body"] for r in all_outcomes if r["body"]["source"] == "human"][0]
        self.assertTrue(human["enrichment"])
        self.assertTrue(human["escaped_defect"])
        self.assertEqual(human["root_cause"], "missing edge guard")
        self.assertIsNone(human["terminal_state"])
        self.assertIsNone(human["first_push_green"])

    def test_outcome_sync_isolates_errors_and_empty_checks_is_unknown(self):
        # F14: one unreadable PR does not stop syncing later PRs; empty statusCheckRollup yields first_push_green=None.
        repo, store = self._store()
        sha = gitio.load_subject(repo, "main").head
        self._write_shipped(store, repo, pr_number=201, forge_name="github", head_sha=sha)
        self._write_shipped(store, repo, pr_number=202, forge_name="github", head_sha=sha)
        self._write_shipped(store, repo, pr_number=203, forge_name="github", head_sha=sha)
        fdir = install_fake_forge(self, [
            {"tool": "gh", "prefix": ["pr", "view", "201"], "exit": 1, "stderr": "not found"},
            {"tool": "gh", "prefix": ["pr", "view", "202"], "stdout": {
                "number": 202, "state": "MERGED", "headRefOid": sha, "mergedAt": "2026-12-30T05:00:00Z",
                "commits": [{"oid": sha}], "statusCheckRollup": [],
            }},
            # F4: malformed non-dict / unknown state payload raises api_error and is isolated per PR.
            {"tool": "gh", "prefix": ["pr", "view", "203"], "stdout": "[]"},
        ], tools=("gh",))
        ran = self._run_cli("outcome", "sync", "--json", forge_dir=fdir)
        self.assertEqual(ran.code, 0, str(ran))
        res = ran.result()
        self.assertEqual(res["synced"], 1)
        self.assertEqual(len(res["errors"]), 2)
        outs = outcome.load_delivery(store).of("outcome")
        self.assertEqual(len(outs), 1)
        self.assertIsNone(outs[0]["body"]["first_push_green"])

    def test_outcome_sync_only_cancelled_or_unpassed_checks_is_unknown_not_green(self):
        repo, store = self._store()
        sha = gitio.load_subject(repo, "main").head
        self._write_shipped(store, repo, pr_number=301, forge_name="github", head_sha=sha)
        self._write_shipped(store, repo, pr_number=302, forge_name="github", head_sha=sha)
        self._write_shipped(store, repo, pr_number=303, forge_name="github", head_sha=sha)
        self._write_shipped(store, repo, pr_number=304, forge_name="gitea", head_sha=sha)
        fdir = install_fake_forge(self, [
            {"tool": "gh", "prefix": ["pr", "view", "301"], "stdout": {
                "number": 301, "state": "MERGED", "headRefOid": sha, "mergedAt": "2026-12-30T06:00:00Z",
                "commits": [{"oid": sha}],
                "statusCheckRollup": [{"conclusion": "CANCELLED", "status": "COMPLETED"}],
            }},
            {"tool": "gh", "prefix": ["pr", "view", "302"], "stdout": {
                "number": 302, "state": "MERGED", "headRefOid": sha, "mergedAt": "2026-12-30T06:01:00Z",
                "commits": [{"oid": sha}],
                "statusCheckRollup": [
                    {"conclusion": "CANCELLED", "status": "COMPLETED"},
                    {"conclusion": "SKIPPED", "status": "COMPLETED"},
                ],
            }},
            {"tool": "gh", "prefix": ["pr", "view", "303"], "stdout": {
                "number": 303, "state": "MERGED", "headRefOid": sha, "mergedAt": "2026-12-30T06:02:00Z",
                "commits": [{"oid": sha}],
                "statusCheckRollup": [
                    {"state": "SUCCESS"},
                    {"conclusion": "CANCELLED", "status": "COMPLETED"},
                ],
            }},
            {"tool": "gt", "prefix": ["--no-input", "repo", "view"], "stdout": {"full_name": "org/app"}},
            {"tool": "gt", "prefix": ["--no-input", "pr", "view", "304"], "stdout": {
                "number": 304, "state": "closed", "merged": True, "head": "feat/x", "base": "main",
                "head_sha": sha, "head_repo": "org/app", "url": "https://gitea.example/org/app/pulls/304",
                "merged_at": "2026-12-30T06:03:00Z",
            }},
            {"tool": "gt", "prefix": ["--no-input", "api", "--paginate", "repos/org/app/pulls/304/commits"], "stdout": [{"sha": sha}]},
            {"tool": "gt", "prefix": ["--no-input", "api", "repos/org/app/commits/%s/status" % sha],
             "stdout": {"statuses": [{"status": "warning"}]}},
        ], tools=("gh", "gt"))
        ran = self._run_cli("outcome", "sync", "--json", forge_dir=fdir)
        self.assertEqual(ran.code, 0, str(ran))
        self.assertEqual(ran.result()["synced"], 4)
        outcomes = {r["body"]["pr_number"]: r["body"] for r in outcome.load_delivery(store).of("outcome")}
        self.assertIsNone(outcomes[301]["first_push_green"])
        self.assertEqual((outcomes[301]["ci_real_failures"], outcomes[301]["ci_cancelled"]), (0, 1))
        self.assertNotIn("ci_passed", outcomes[301])
        self.assertIsNone(outcomes[302]["first_push_green"])
        self.assertTrue(outcomes[303]["first_push_green"])
        self.assertIsNone(outcomes[304]["first_push_green"])
        self.assertEqual(outcome.load_delivery(store).corrupt, [])


class Later(OutcomeCase):
    """A PR that was merged before its checks were done: their answer is asked for once more, for a day. The forge is one by hand."""

    merged_at, merged = "2026-12-30T08:00:00Z", 1_798_617_600 * 10**9

    def setUp(self):
        super().setUp()
        self.place, self.shelf = self._store()
        self.sha = gitio.load_subject(self.place, "main").head
        self._write_shipped(self.shelf, self.place, pr_number=1, head_sha=self.sha)
        self.asked = 0

    def sync(self, hours=1.0, state="MERGED", merged_at=merged_at, meanwhile=None, **checks):
        """What a sync does so many hours after the merge, when the forge says this of the checks, and takes its time until something is done."""
        def answer(number, _):
            self.asked += 1
            if meanwhile:
                meanwhile()
            facts = dict({"ci_real_failures": 0, "ci_cancelled": 0, "ci_pending": 0, "checks_known": True, "ci_passed": 1}, **checks)
            return forge.PrOutcomeInfo(number, state, self.sha, merged_at, 1, **facts)

        with mock.patch.object(base, "now_ns", return_value=self.merged + int(hours * 3600) * 10**9):
            return outcome.sync_outcomes(self.place, self.shelf, adapter=mock.Mock(query_pr_outcome=answer))

    def greens(self):
        return [r["body"]["first_push_green"] for r in outcome.load_delivery(self.shelf).of("outcome")]

    def told(self):
        return [(r["body"]["first_push_green"], r["body"]["ci_real_failures"]) for r in outcome.load_delivery(self.shelf).of("outcome")]

    def last(self):
        """What the outcome says that was written last."""
        body = outcome.load_delivery(self.shelf).of("outcome")[-1]["body"]
        return body["first_push_green"], body["ci_real_failures"], body["note"]

    def test_the_checks_were_not_done_yet(self):
        for unknown in ({"ci_pending": 2, "ci_passed": 0}, {"checks_known": False, "ci_real_failures": None, "ci_pending": None, "ci_passed": None}):
            found = self.sync(**unknown)
            self.assertEqual(self.greens(), [None], "said once, however often somebody asks")
        self.assertEqual((found["synced"], found["already_terminal"], found["errors"]), (0, 1, []))
        found = self.sync(hours=3)
        self.assertEqual((found["synced"], found["already_terminal"], self.greens()), (1, 1, [None, True]))
        self.asked = 0
        self.assertEqual((self.sync(hours=4)["synced"], self.asked), (0, 0), "now it is known")
        self.assertEqual(outcome.load_delivery(self.shelf).corrupt, [])
        report = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=self.merged + 5 * retro.HOUR_NS)["delivery"]
        self.assertEqual((report["merged_prs"], report["first_push_green_rate"], report["first_push_green_sample"]), (1, 1.0, 1), "it is one PR, and the last word counts")

    def test_they_failed_in_the_end(self):
        self.sync(ci_pending=1)
        found = self.sync(hours=2, ci_real_failures=2, failed_checks=("browsers", "ci/other"))
        self.assertEqual((self.greens(), found["notes"]), ([None, False], ["PR #1 (github): failed checks: browsers, ci/other"]))
        last = outcome.load_delivery(self.shelf).of("outcome")[-1]["body"]
        self.assertEqual((last["ci_real_failures"], last["note"]), (2, "failed checks: browsers, ci/other"))

    def test_a_pr_that_was_shipped_twice(self):
        """That its first push did not do is known at once, but not yet how many checks fail in the end."""
        self._write_shipped(self.shelf, self.place, pr_number=1, head_sha="f" * 40, first_ship=False)
        for unknown in ({"ci_pending": 2}, {"ci_pending": 1, "ci_real_failures": 1}, {"checks_known": False, "ci_real_failures": None, "ci_pending": None, "ci_passed": None}):
            self.sync(**unknown)
            self.assertEqual(self.told(), [(False, None)], "said once, and not that none has failed")
        found = self.sync(hours=2, ci_real_failures=2, failed_checks=("browsers", "ci/other"))
        self.assertEqual((self.told(), found["notes"]), ([(False, None), (False, 2)], ["PR #1 (github): failed checks: browsers, ci/other"]))
        self.assertEqual(outcome.load_delivery(self.shelf).of("outcome")[-1]["body"]["note"], "failed checks: browsers, ci/other")
        self.asked = 0
        self.assertEqual((self.sync(hours=3)["synced"], self.asked), (0, 0))

    def test_a_slow_sync_takes_nothing_back(self):
        """It has the word of the forge from when the checks still ran, and comes to write only when another one has written how they ended."""
        failed = {"ci_real_failures": 1, "failed_checks": ("browsers",)}
        found = self.sync(ci_pending=1, meanwhile=lambda: self.sync(**failed))
        self.assertEqual((found["synced"], found["notes"], self.told()), (0, [], [(False, 1)]), "it knew of no outcome when it began")
        self._write_shipped(self.shelf, self.place, pr_number=2, head_sha=self.sha)
        self.sync(ci_pending=1)
        self.assertEqual(self.sync(hours=2, ci_pending=1, meanwhile=lambda: self.sync(hours=2, **failed))["synced"], 0)
        self.assertEqual(self.told()[1:], [(None, None), (False, 1)], "it knew of one that could still get better")
        self._write_shipped(self.shelf, self.place, pr_number=3, head_sha=self.sha)
        self.assertEqual(self.sync(meanwhile=self.sync)["synced"], 0)
        self.assertEqual(self.told()[3:], [(True, 0)], "nor does it say the same twice")
        self.assertEqual(outcome.load_delivery(self.shelf).corrupt, [])

    def test_a_slow_sync_does_not_make_a_failure_good(self):
        """One check has failed while another still runs. A sync that asked before that saw all of them green, and comes to write last."""
        lint = {"ci_real_failures": 1, "failed_checks": ("lint",)}
        found = self.sync(meanwhile=lambda: self.sync(ci_pending=1, **lint))
        self.assertEqual((found["synced"], found["notes"], self.told()), (0, [], [(False, None)]))
        self.assertEqual(self.last(), (False, None, "failed checks: lint"))
        self.assertEqual((self.sync(hours=2)["synced"], self.told()), (0, [(False, None)]), "nor does one that began later and says the same")
        self.assertEqual(self.sync(hours=3, **lint)["synced"], 1, "how many have failed in the end is news")
        self.assertEqual((self.told(), self.last()), ([(False, None), (False, 1)], (False, 1, "failed checks: lint")))
        report = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=self.merged + 5 * retro.HOUR_NS)["delivery"]
        self.assertEqual((report["first_push_green_rate"], report["first_push_green_sample"]), (0.0, 1))

    def test_a_failure_of_a_pr_that_was_shipped_twice_is_not_forgotten(self):
        """Its first push did not do in either case. That a check has failed is known all the same."""
        self._write_shipped(self.shelf, self.place, pr_number=1, head_sha="f" * 40, first_ship=False)
        self.sync(meanwhile=lambda: self.sync(ci_pending=1, ci_real_failures=1, failed_checks=("lint",)))
        self.assertEqual(self.told(), [(False, None)])
        self._write_shipped(self.shelf, self.place, pr_number=2, head_sha=self.sha)
        self._write_shipped(self.shelf, self.place, pr_number=2, head_sha="f" * 40, first_ship=False)
        self.sync(ci_pending=1)
        self.sync(hours=2)
        self.assertEqual(self.told()[1:], [(False, None), (False, 0)], "of this one no check has failed")

    def test_a_slow_sync_drops_no_check_that_has_failed(self):
        """It saw one failure and all else done. By the time that it writes, somebody knows of a second one, whose word would be lost for good."""
        one, both = {"ci_real_failures": 1, "failed_checks": ("lint",)}, {"ci_real_failures": 2, "failed_checks": ("lint", "e2e")}
        found = self.sync(meanwhile=lambda: self.sync(ci_pending=1, **both), **one)
        self.assertEqual((found["synced"], self.told(), self.last()), (0, [(False, None)], (False, None, "failed checks: lint, e2e")))
        self.assertEqual(self.sync(hours=2, ci_real_failures=2, failed_checks=("e2e", "lint"))["synced"], 1, "in whatever order they are named")
        self.assertEqual(self.last(), (False, 2, "failed checks: e2e, lint"))

    def test_the_names_of_checks_may_have_commas(self):
        """A job of a matrix has them between parentheses, and is one check all the same."""
        self.sync(ci_pending=1, ci_real_failures=1, failed_checks=("unit (ubuntu, 3.9)",))
        others = ("unit (ubuntu, 3.10)", "unit (macos, 3.9)")
        self.assertEqual(self.sync(hours=2, ci_real_failures=2, failed_checks=others)["synced"], 0, "the first one is not among them")
        self.assertEqual(self.sync(hours=2, ci_real_failures=3, failed_checks=(*others, "unit (ubuntu, 3.9)"))["synced"], 1)
        self.assertEqual(self.told(), [(False, None), (False, 3)])
        self._write_shipped(self.shelf, self.place, pr_number=2, head_sha=self.sha)
        for hours, pending in ((1, 1), (2, 0)):
            self.assertEqual(self.sync(hours=hours, ci_pending=pending, ci_real_failures=1, failed_checks=("build, lint and test",))["synced"], 1, hours)
        self.assertEqual(self.last(), (False, 1, "failed checks: build, lint and test"))

    def test_the_first_failure_of_a_pr_that_was_shipped_twice_is_news(self):
        """That its first push did not do is known, and how many checks fail is not. A name that comes in between changes neither."""
        self._write_shipped(self.shelf, self.place, pr_number=1, head_sha="f" * 40, first_ship=False)
        self.sync(ci_pending=2)
        self.assertEqual(self.last(), (False, None, None))
        for names in (("lint",), ("lint", "e2e")):
            for synced in (1, 0):
                self.assertEqual(self.sync(ci_pending=1, ci_real_failures=len(names), failed_checks=names)["synced"], synced, "said once")
            self.assertEqual(self.last(), (False, None, "failed checks: " + ", ".join(names)))
        self.assertEqual(self.sync(ci_pending=1, ci_real_failures=1, failed_checks=("lint",))["synced"], 0)
        self.assertEqual(self.sync(hours=2, ci_real_failures=2, failed_checks=("lint", "e2e"))["synced"], 1)
        self.assertEqual(self.told(), [(False, None)] * 3 + [(False, 2)])

    def test_a_failure_wins_over_green_whichever_comes_last(self):
        """Two syncs at once, one of which saw all green before a check failed, or before that check was there at all."""
        lint, end = {"ci_real_failures": 1, "failed_checks": ("lint",)}, (False, 1, "failed checks: lint")
        for number, (first, second, synced) in enumerate((({}, lint, 1), (lint, {}, 0)), 1):
            if number > 1:
                self._write_shipped(self.shelf, self.place, pr_number=number, head_sha=self.sha)
            found = self.sync(meanwhile=lambda: self.sync(**first), **second)
            self.assertEqual((found["synced"], self.last()), (synced, end), number)
        self.assertEqual(self.told(), [(True, 0), (False, 1), (False, 1)])

        self._write_shipped(self.shelf, self.place, pr_number=3, head_sha=self.sha)
        self.sync(meanwhile=self.sync, ci_pending=1, **lint)
        self.assertEqual(self.last(), (False, None, "failed checks: lint"), "also while others go on")
        self.assertEqual((self.sync(hours=2)["synced"], self.sync(hours=2, **lint)["synced"], self.last()), (0, 1, end), "and then it is asked about again")
        self.assertEqual(outcome.load_delivery(self.shelf).corrupt, [])

    def test_a_day_later_nobody_asks_any_more(self):
        self.sync(ci_pending=1)
        self.asked = 0
        self.assertEqual((self.sync(hours=24.5)["synced"], self.asked, self.greens()), (0, 0, [None]))
        self.assertEqual((self.sync(hours=23.5)["synced"], self.asked, self.greens()), (1, 1, [None, True]))

    def test_one_that_was_closed_is_not_asked_about_again(self):
        self.sync(state="CLOSED", merged_at=None, ci_pending=1)
        self.asked = 0
        self.assertEqual((self.sync(hours=2)["synced"], self.asked), (0, 0))

    def test_a_forge_that_does_not_answer_the_second_time(self):
        self.sync(ci_pending=1)
        silent = mock.Mock(query_pr_outcome=mock.Mock(side_effect=base.SwarmError("api_error", "no answer")))
        with mock.patch.object(base, "now_ns", return_value=self.merged + 3600 * 10**9):
            found = outcome.sync_outcomes(self.place, self.shelf, adapter=silent)
        self.assertEqual((found["synced"], len(found["errors"]), self.greens()), (0, 1, [None]))

    def test_when_it_was_merged(self):
        """In whatever way the forge writes the time. When nobody can read that, it is when we have learnt of it."""
        def merged(text):
            return outcome._merged_ns({"created_ns": 7, "body": {"merged_at": text}})

        for zone in (None, "Asia/Shanghai", "America/New_York"):
            with sup.environment(TZ=zone):
                time.tzset()
                for text in ("2026-12-30T08:00:00Z", "2026-12-30T08:00:00.123Z", "2026-12-30T16:00:00+08:00", "2026-12-30T04:30:00-03:30"):
                    self.assertEqual(merged(text), self.merged, (zone, text))
                self.assertEqual(merged("2026-07-01T00:00:00Z"), 1_782_864_000 * 10**9, "also in summer")
            time.tzset()
        for text in (None, "", "yesterday", "2026-99-99T00:00:00Z"):
            self.assertEqual(merged(text), 7, text)


if __name__ == "__main__":
    unittest.main()
