import sys; sys.dont_write_bytecode = True
import os
import subprocess
import unittest

import _support as sup
from test_forge import install_fake_forge
from ahoo_swarm import gitio, outcome, receipts

SHIP_CLI = sup.CLI


class OutcomeTests(sup.RepoCase):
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


if __name__ == "__main__":
    unittest.main()
