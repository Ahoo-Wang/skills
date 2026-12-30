import sys; sys.dont_write_bytecode = True
import json
import os
import subprocess
import unittest
from unittest import mock

import _support as sup
from test_forge import install_fake_forge, read_calls
from ahoo_swarm import base, gitio, outcome, receipts

SHIP_CLI = sup.CLI


class ShipRepoCase(sup.TempCase):
    """Repository backed by a real local bare remote `origin` + pre-seeded passing review/gate receipts."""

    def setUp(self):
        super().setUp()
        self.remote = os.path.join(self.tmp, "origin.git")
        os.mkdir(self.remote)
        self._git(self.remote, "init", "-q", "--bare", "-b", "main")
        self.repo = os.path.join(self.tmp, "repo")
        os.mkdir(self.repo)
        self._git(self.repo, "init", "-q", "-b", "main")
        self._git(self.repo, "remote", "add", "origin", self.remote)
        self.commit("base", {"src/app.py": "def one():\n    return 1\n", "README.md": "# App\n"})
        self._git(self.repo, "push", "-q", "-u", "origin", "main")
        self._git(self.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self._git(self.repo, "checkout", "-q", "-b", "feat/x")
        self.commit("change", {"src/app.py": "def one():\n    return 2\n"})
        self.body_file = self.put("pr-body.md", "## Summary\n\nClean change.\n")

    def _git(self, cwd, *args, check=True):
        env = sup.clean_env(
            GIT_AUTHOR_DATE="2026-01-02T03:04:05Z", GIT_COMMITTER_DATE="2026-01-02T03:04:05Z",
            GIT_AUTHOR_NAME="a", GIT_AUTHOR_EMAIL="a@example.com",
            GIT_COMMITTER_NAME="a", GIT_COMMITTER_EMAIL="a@example.com",
        )
        done = subprocess.run(["git", *args], cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        if check and done.returncode:
            raise AssertionError("git %s: %s" % (" ".join(args), done.stderr.decode()))
        return done.stdout.decode("utf-8", "surrogateescape").strip()

    def commit(self, message, files=None, amend=False):
        for rel, data in (files or {}).items():
            self.put(os.path.join(self.repo, rel), data)
        self._git(self.repo, "add", "-A")
        self._git(self.repo, "commit", "-q", "--allow-empty", *(["--amend"] if amend else []), "-m", message)
        return self._git(self.repo, "rev-parse", "HEAD")

    def store(self):
        repo = gitio.open_repo(self.repo)
        rid, _ = gitio.repo_id(repo, {})
        return repo, receipts.Store(rid)

    def approve_head(self, *, high_risk=False, with_gate=False):
        repo, store = self.store()
        subject = gitio.load_subject(repo, "main").data
        run_id = base.new_id("s")
        store.append("started", subject, {
            "source": "cli", "mode": "blind", "backend": "claude", "destination": "anthropic:signed-in",
            "authors": ["gemini"], "declared_risk": "high" if high_risk else "routine",
            "effective_risk": "high" if high_risk else "routine",
            "requested_model": "claude-opus-5-6", "requested_effort": "xhigh", "timeout_sec": 60,
            "deadline_ns": base.now_ns() + 60 * 10**9, "view_path": "/tmp/v",
            "view_token_sha256": "0" * 64, "input_sha256": {}, "prior_uids": [],
        }, receipt_id=run_id)
        store.append("review", subject, {
            "run_id": run_id, "source": "cli", "mode": "blind", "reviewed_from": subject["merge_base"],
            "outcome": "approved", "reasons": [], "family": "claude", "observed_model": "claude-opus-5-6",
            "observed_effort": "xhigh", "read_evidence": "tool_exact", "observed_reads": [],
            "coverage": {"changed": 1, "covered": 1, "unread": [], "not_checkable": []},
            "report": sup.report("approved", files=[c["path"] for c in subject["changed"]]),
            "finding_index": [], "cost_usd": 0.1, "usage": None, "duration_ms": 100,
            "cleanup": "confirmed", "log_path": None,
        })
        if high_risk:
            hrun = base.new_id("s")
            store.append("started", subject, {
                "source": "host", "mode": "blind", "backend": "host", "destination": "host",
                "authors": ["human"], "declared_risk": "high", "effective_risk": "high",
                "requested_model": None, "requested_effort": None, "timeout_sec": 60,
                "deadline_ns": base.now_ns() + 60 * 10**9, "view_path": "/tmp/v2",
                "view_token_sha256": "1" * 64, "input_sha256": {}, "prior_uids": [],
            }, receipt_id=hrun)
            store.append("review", subject, {
                "run_id": hrun, "source": "host", "mode": "blind", "reviewed_from": subject["merge_base"],
                "outcome": "approved", "reasons": [], "family": "gemini", "observed_model": "gemini-3",
                "observed_effort": None, "read_evidence": "self_report", "observed_reads": [],
                "coverage": {"changed": 1, "covered": 1, "unread": [], "not_checkable": []},
                "report": sup.report("approved", files=[c["path"] for c in subject["changed"]]),
                "finding_index": [], "cost_usd": None, "usage": None, "duration_ms": 50,
                "cleanup": "not_applicable", "log_path": None,
            })
            if with_gate:
                config_blob = gitio.base_file(repo.root, subject["target_tip"], ".ahoo-swarm.json")
                store.append("gate", subject, {
                    "gate_id": "unit", "scope": "head", "authority": "base_config",
                    "config_oid": config_blob[0] if config_blob else None, "argv": ["true"],
                    "tested_tree": subject["head_tree"], "outcome": "passed", "child_exit": 0,
                    "timeout_sec": 60, "duration_ms": 10, "cleanup": "confirmed", "log_path": None, "log_sha256": None,
                })
            else:
                store.append("waiver", subject, {
                    "hold": "gates_missing", "finding_uids": [], "gate_ids": ["*"], "gaps": None,
                    "config_oid": None, "reason": sup.REASON, "confirmation": {"method": "tty", "at_ns": base.now_ns()},
                })

    def run_ship(self, *args, forge_dir=None, extra_env=None):
        path_val = (forge_dir + os.pathsep if forge_dir else "") + os.environ["PATH"]
        env = sup.clean_env(
            AHOO_SWARM_STATE_DIR=self.state, AHOO_SWARM_CONFIG_DIR=self.config,
            HOME=self.home, TMPDIR=os.path.join(self.tmp, "tmp"), PATH=path_val,
            **(extra_env or {}),
        )
        done = subprocess.run(
            ["python3", "-B", "-I", SHIP_CLI, *args], cwd=self.repo, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
            start_new_session=True,
        )
        return sup.Ran(done)


class ShipTests(ShipRepoCase):
    def _gh_rules(self, head_sha, *, pr_num=42, open_prs=None, required=True, existing=None):
        rules = [
            {"tool": "gh", "prefix": ["repo", "view"], "stdout": {"nameWithOwner": "org/app"}},
            {"tool": "gh", "prefix": ["pr", "list", "--state", "open", "--base", "main", "--head", "feat/x"],
             "stdout": [existing] if existing else []},
            {"tool": "gh", "prefix": ["pr", "list", "--state", "open", "--base", "main", "--limit", "500"],
             "stdout": open_prs or []},
            {"tool": "gh", "prefix": ["pr", "create"], "stdout": "https://github.com/org/app/pull/%d" % pr_num},
            {"tool": "gh", "prefix": ["pr", "view", str(pr_num)], "stdout": {
                "number": pr_num, "state": "OPEN", "headRefName": "feat/x", "baseRefName": "main",
                "headRefOid": head_sha, "isCrossRepository": False, "autoMergeRequest": None,
                "url": "https://github.com/org/app/pull/%d" % pr_num, "mergedAt": None,
            }},
            {"tool": "gh", "prefix": ["api", "repos/org/app/branches/main/protection/required_status_checks"],
             "stdout": {"checks": [{"context": "ci/test"}] if required else []}},
            {"tool": "gh", "prefix": ["api", "--paginate", "repos/org/app/rules/branches/main"], "stdout": "[]"},
            {"tool": "gh", "prefix": ["pr", "merge", str(pr_num), "--auto", "--squash", "--match-head-commit", head_sha], "stdout": ""},
            {"tool": "gh", "prefix": ["pr", "merge", str(pr_num), "--disable-auto"], "stdout": ""},
            {"tool": "gh", "prefix": ["pr", "comment", str(pr_num)], "stdout": ""},
        ]
        return rules

    def test_github_plan_and_execute_writes_shipped_receipt_and_touches_no_hooks(self):
        self.approve_head()
        head = self._git(self.repo, "rev-parse", "HEAD")
        hooks_before = sup.tree_hash(os.path.join(self.repo, ".git", "hooks"))
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))
        plan_ran = self.run_ship("ship", "--base", "main", "--title", "Add feature", "--body-file", self.body_file,
                                 "--auto-merge", "--json", forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(plan_ran.code, 0, str(plan_ran))
        plan = plan_ran.result()
        self.assertEqual(plan["head_sha"], head)
        self.assertEqual(plan["pr_action"], "create")
        self.assertEqual(plan["expected_old_remote_sha"], "")
        # Plan must NOT push.
        self.assertEqual(self._git(self.remote, "rev-parse", "--verify", "--quiet", "refs/heads/feat/x", check=False), "")

        exec_ran = self.run_ship(
            "ship", "--base", "main", "--title", "Add feature", "--body-file", self.body_file, "--auto-merge",
            "--expect-head", head, "--expect-plan", plan["plan_digest"], "--json",
            forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"},
        )
        self.assertEqual(exec_ran.code, 0, str(exec_ran))
        body = exec_ran.result()
        self.assertEqual(body["pr_number"], 42)
        self.assertEqual(body["merge_mode"], "auto_merge_pinned")
        self.assertTrue(body["first_ship"])
        self.assertEqual(self._git(self.remote, "rev-parse", "refs/heads/feat/x"), head)
        self.assertEqual(sup.tree_hash(os.path.join(self.repo, ".git", "hooks")), hooks_before)
        # Delivery receipt written and M1 store remains 100% clean.
        _, store = self.store()
        self.assertEqual(store.load().corrupt, [])
        d_ledger = outcome.load_delivery(store)
        self.assertEqual(d_ledger.corrupt, [])
        self.assertEqual(len(d_ledger.of("shipped")), 1)
        self.assertEqual(d_ledger.of("shipped")[0]["body"]["plan_digest"], plan["plan_digest"])

    def test_gitea_auto_merge_leaves_open_manual_and_never_calls_auto(self):
        self.approve_head()
        head = self._git(self.repo, "rev-parse", "HEAD")
        fdir = install_fake_forge(self, [
            {"tool": "gt", "prefix": ["--no-input", "repo", "view"], "stdout": {"full_name": "org/app"}},
            {"tool": "gt", "prefix": ["--no-input", "pr", "list", "--state", "open"], "stdout": "null"},
            {"tool": "gt", "prefix": ["--no-input", "pr", "create"], "stdout": {"number": 9, "url": "https://gitea.example/org/app/pulls/9"}},
            {"tool": "gt", "prefix": ["--no-input", "pr", "view", "9"], "stdout": {
                "number": 9, "state": "open", "merged": False, "head": "feat/x", "base": "main",
                "head_sha": head, "head_repo": "org/app", "url": "https://gitea.example/org/app/pulls/9", "merged_at": None,
            }},
        ], tools=("gt",))
        plan_ran = self.run_ship("ship", "--base", "main", "--title", "Add feature", "--body-file", self.body_file,
                                 "--auto-merge", "--json", forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "gitea"})
        self.assertEqual(plan_ran.code, 0, str(plan_ran))
        plan = plan_ran.result()
        exec_ran = self.run_ship(
            "ship", "--base", "main", "--title", "Add feature", "--body-file", self.body_file, "--auto-merge",
            "--expect-head", head, "--expect-plan", plan["plan_digest"], "--json",
            forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "gitea"},
        )
        self.assertEqual(exec_ran.code, 0, str(exec_ran))
        self.assertEqual(exec_ran.result()["merge_mode"], "open_manual")
        self.assertIn("gitea does not support SHA-pinned auto-merge", exec_ran.err)
        calls = read_calls(fdir)
        self.assertFalse(any("--auto" in call["argv"] for call in calls))

    def test_rejects_multi_push_url_base_moved_drift_and_expired_plan(self):
        self.approve_head()
        head = self._git(self.repo, "rev-parse", "HEAD")
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))
        # Multi-push-URL rejection.
        self._git(self.repo, "remote", "set-url", "--add", "--push", "origin", self.remote)
        self._git(self.repo, "remote", "set-url", "--add", "--push", "origin", self.remote + "-2")
        bad = self.run_ship("ship", "--base", "main", "--title", "T", "--body-file", self.body_file,
                            forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(bad.error, "multi_push_url")
        self._git(self.repo, "config", "--unset-all", "remote.origin.pushurl")

        # Drift rejection: plan with title A, execute with title B.
        plan = self.run_ship("ship", "--base", "main", "--title", "Title A", "--body-file", self.body_file,
                             "--json", forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"}).result()
        drift = self.run_ship("ship", "--base", "main", "--title", "Title B", "--body-file", self.body_file,
                              "--expect-head", head, "--expect-plan", plan["plan_digest"],
                              forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(drift.error, "plan_drift")

        # Base moved rejection.
        self._git(self.repo, "checkout", "-q", "main")
        self.commit("upstream advance", {"README.md": "# Moved\n"})
        self._git(self.repo, "push", "-q", "origin", "main")
        self._git(self.repo, "checkout", "-q", "feat/x")
        # Reset local origin/main back to stale commit so remote is ahead.
        stale = self._git(self.repo, "rev-parse", "main~1")
        self._git(self.repo, "update-ref", "refs/remotes/origin/main", stale)
        moved = self.run_ship("ship", "--base", "main", "--title", "Title A", "--body-file", self.body_file,
                              "--expect-head", head, "--expect-plan", plan["plan_digest"],
                              forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(moved.error, "base_moved")

    def test_plan_expiration_and_overlap_waiver_confirmation(self):
        from ahoo_swarm import config as cfg, forge, ship
        self.approve_head(high_risk=True)
        head = self._git(self.repo, "rev-parse", "HEAD")
        other_pr = [{"number": 55, "headRefName": "feat/other", "headRefOid": "d" * 40,
                     "changedFiles": 1, "files": [{"path": "src/app.py"}]}]
        fdir = install_fake_forge(self, self._gh_rules(head, open_prs=other_pr), tools=("gh",))
        # High-risk overlap waiver requires user confirmation.
        waive_args = ["ship", "--base", "main", "--risk", "high", "--title", "T", "--body-file", self.body_file,
                      "--waive-overlap", "coordinated with PR 55 author", "--json"]
        refused = self.run_ship(*waive_args, forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(refused.error, "confirmation_required")

        # Hook ticket generated by hooks/confirm-hook.py for `swarm.py ship ... --waive-overlap` is accepted end-to-end!
        import shlex
        hook_call = {"cwd": self.repo, "toolCall": {"name": "run_command", "args": {
            "CommandLine": shlex.join(["python3", "-B", "-I", SHIP_CLI, *waive_args]),
        }}}
        hook_done = subprocess.run(
            ["python3", "-B", "-I", "-S", sup.HOOK], input=json.dumps(hook_call).encode(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=sup.clean_env(AHOO_SWARM_STATE_DIR=self.state),
        )
        self.assertEqual(hook_done.returncode, 0)
        self.assertEqual(json.loads(hook_done.stdout)["decision"], "force_ask")
        hook_plan = self.run_ship(*waive_args, forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(hook_plan.code, 0, str(hook_plan))
        self.assertTrue(hook_plan.result()["overlap_waived"])

        # Confirmed waiver succeeds and marks overlap_waived=True; expired plan raises plan_expired!
        repo, store = self.store()
        settings = cfg.load_user_config(needed=False)
        client = forge.GitHubForge(self.repo, binary=os.path.join(fdir, "gh"))
        req = ship.ShipRequest(base="main", risk="high", title="T", body_file=self.body_file,
                               waive_overlap="coordinated with PR 55 author")
        with mock.patch("ahoo_swarm.waive.ask_terminal", return_value=True):
            plan = ship.create_plan(repo, store, settings, req, adapter=client)
        self.assertTrue(plan["overlap_waived"])
        exec_req = ship.ShipRequest(base="main", risk="high", title="T", body_file=self.body_file,
                                    waive_overlap="coordinated with PR 55 author",
                                    expect_head=head, expect_plan=plan["plan_digest"])
        with mock.patch("ahoo_swarm.base.now_ns", return_value=plan["expires_ns"] + 1):
            self.assertRaisesCode("plan_expired", ship.execute_plan, repo, store, settings, exec_req, adapter=client)

        # F1 TOCTOU: if a new overlapping PR appears before execute, plan_drift is raised instead of reusing old waiver!
        two_prs = other_pr + [{"number": 57, "headRefName": "feat/new-overlap", "headRefOid": "e" * 40,
                               "changedFiles": 1, "files": [{"path": "src/app.py"}]}]
        fdir_new = install_fake_forge(self, self._gh_rules(head, open_prs=two_prs), tools=("gh",))
        client_new = forge.GitHubForge(self.repo, binary=os.path.join(fdir_new, "gh"))
        self.assertRaisesCode("plan_drift", ship.execute_plan, repo, store, settings, exec_req, adapter=client_new)

    def test_overlap_routine_warns_high_risk_holds_stacked_allowed(self):
        # Routine risk with overlap -> WARN, succeeds.
        self.approve_head()
        head = self._git(self.repo, "rev-parse", "HEAD")
        other_pr = [{"number": 55, "headRefName": "feat/other", "headRefOid": "d" * 40,
                     "changedFiles": 1, "files": [{"path": "src/app.py"}]}]
        fdir = install_fake_forge(self, self._gh_rules(head, open_prs=other_pr), tools=("gh",))
        routine = self.run_ship("ship", "--base", "main", "--title", "T", "--body-file", self.body_file,
                                "--json", forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(routine.code, 0, str(routine))
        self.assertTrue(routine.result()["warnings"])

        # High risk with non-stacked overlap -> HOLD pr_overlap.
        self.approve_head(high_risk=True)
        held = self.run_ship("ship", "--base", "main", "--risk", "high", "--title", "T", "--body-file", self.body_file,
                             forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(held.error, "pr_overlap")

        # High risk with stacked ancestor PR -> allowed!
        parent_sha = self._git(self.repo, "rev-parse", "HEAD~1")
        stacked_pr = [{"number": 56, "headRefName": "feat/base-stack", "headRefOid": parent_sha,
                       "changedFiles": 1, "files": [{"path": "src/app.py"}]}]
        fdir2 = install_fake_forge(self, self._gh_rules(head, open_prs=stacked_pr), tools=("gh",))
        ok = self.run_ship("ship", "--base", "main", "--risk", "high", "--title", "T", "--body-file", self.body_file,
                           "--json", forge_dir=fdir2, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(ok.code, 0, str(ok))
        self.assertTrue(ok.result()["overlaps"][0]["stacked"])

    def test_force_rewrite_requires_fetched_remote_and_update_disables_auto_merge(self):
        self.approve_head()
        first_head = self._git(self.repo, "rev-parse", "HEAD")
        self._git(self.repo, "push", "-q", "origin", "feat/x")
        # Amend locally -> non-FF against remote.
        new_head = self.commit("amended change", {"src/app.py": "def one():\n    return 3\n"}, amend=True)
        self.approve_head()
        existing_on = {
            "number": 42, "state": "OPEN", "headRefName": "feat/x", "baseRefName": "main",
            "headRefOid": first_head, "isCrossRepository": False, "autoMergeRequest": {"enabledAt": "now"},
            "url": "https://github.com/org/app/pull/42", "mergedAt": None,
        }
        existing_off = dict(existing_on, autoMergeRequest=None, headRefOid=new_head)
        rules = [
            {"tool": "gh", "prefix": ["repo", "view"], "stdout": {"nameWithOwner": "org/app"}},
            {"tool": "gh", "prefix": ["pr", "list", "--state", "open", "--base", "main", "--limit", "500"], "stdout": []},
            {"tool": "gh", "prefix": ["pr", "view", "42"], "once": True, "stdout": existing_on},
            {"tool": "gh", "prefix": ["pr", "view", "42"], "once": True, "stdout": existing_on},
            {"tool": "gh", "prefix": ["pr", "merge", "42", "--disable-auto"], "stdout": ""},
            {"tool": "gh", "prefix": ["pr", "view", "42"], "stdout": existing_off},
            {"tool": "gh", "prefix": ["pr", "comment", "42"], "stdout": ""},
        ]
        fdir = install_fake_forge(self, rules, tools=("gh",))
        # Without --force-rewrite -> non_fast_forward.
        nff = self.run_ship("ship", "--base", "main", "--update", "42", forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(nff.error, "non_fast_forward")

        # Without refs/remotes/origin/feat/x -> remote_head_unseen even with --force-rewrite!
        self._git(self.repo, "update-ref", "-d", "refs/remotes/origin/feat/x", check=False)
        unseen = self.run_ship("ship", "--base", "main", "--update", "42", "--force-rewrite",
                               forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(unseen.error, "remote_head_unseen")

        # Fetch origin so remote head is observed -> plan & execute succeed and disable auto-merge BEFORE push!
        self._git(self.repo, "fetch", "-q", "origin")
        fdir2 = install_fake_forge(self, rules, tools=("gh",))
        plan = self.run_ship("ship", "--base", "main", "--update", "42", "--force-rewrite", "--json",
                             forge_dir=fdir2, extra_env={"AHOO_SWARM_FORGE": "github"}).result()
        exec_ran = self.run_ship(
            "ship", "--base", "main", "--update", "42", "--force-rewrite",
            "--expect-head", new_head, "--expect-plan", plan["plan_digest"], "--json",
            forge_dir=fdir2, extra_env={"AHOO_SWARM_FORGE": "github"},
        )
        self.assertEqual(exec_ran.code, 0, str(exec_ran))
        self.assertEqual(self._git(self.remote, "rev-parse", "refs/heads/feat/x"), new_head)
        calls = [call["argv"] for call in read_calls(fdir2)]
        self.assertTrue(any("--disable-auto" in argv for argv in calls))
        self.assertTrue(any(argv[:2] == ["pr", "comment"] for argv in calls))

    def test_consent_and_main_broken_receipts_do_not_crash_ship_and_tags_not_pushed(self):
        # F1 + F8: consent (subject=None) and cleared main_broken (subject=None) must not crash ship,
        # and push.followTags=true with an annotated local tag must NOT push the tag.
        _, store = self.store()
        store.append("consent", None, {
            "action": "granted", "backend": "claude", "destination": "anthropic:signed-in",
            "confirmation": {"method": "tty", "at_ns": base.now_ns()},
        })
        store.append("main_broken", None, {
            "action": "cleared", "target_ref": "refs/remotes/origin/main", "reason": "main green again now",
        })
        self.approve_head()
        head = self._git(self.repo, "rev-parse", "HEAD")
        self._git(self.repo, "config", "push.followTags", "true")
        self._git(self.repo, "tag", "-a", "v0-private-tag", "-m", "unscanned tag")
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))
        plan = self.run_ship(
            "ship", "--base", "main", "--title", "Clean PR", "--body-file", self.body_file,
            "--label", "bug", "--json", forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"},
        )
        self.assertEqual(plan.code, 0, str(plan))
        plan_obj = plan.result()
        self.assertEqual(plan_obj["labels"], ["bug"])
        # Drift on labels must be rejected (F13).
        bad_label = self.run_ship(
            "ship", "--base", "main", "--title", "Clean PR", "--body-file", self.body_file,
            "--label", "other", "--expect-head", head, "--expect-plan", plan_obj["plan_digest"],
            forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"},
        )
        self.assertEqual(bad_label.error, "plan_drift")
        exec_ran = self.run_ship(
            "ship", "--base", "main", "--title", "Clean PR", "--body-file", self.body_file,
            "--label", "bug", "--expect-head", head, "--expect-plan", plan_obj["plan_digest"], "--json",
            forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"},
        )
        self.assertEqual(exec_ran.code, 0, str(exec_ran))
        self.assertEqual(self._git(self.remote, "tag", "-l"), "")

    def test_auto_merge_failure_still_writes_shipped_receipt(self):
        # F6: if gh pr merge --auto fails after push, shipped receipt is still written with merge_mode=auto_merge_failed.
        self.approve_head()
        head = self._git(self.repo, "rev-parse", "HEAD")
        rules = [
            rule if rule.get("prefix", [None, None])[:2] != ["pr", "merge"] or "--auto" not in rule.get("prefix", [])
            else {"tool": "gh", "prefix": ["pr", "merge", "42", "--auto"], "exit": 1, "stderr": "auto-merge disabled in repo"}
            for rule in self._gh_rules(head)
        ]
        fdir = install_fake_forge(self, rules, tools=("gh",))
        plan = self.run_ship(
            "ship", "--base", "main", "--title", "T", "--body-file", self.body_file, "--auto-merge", "--json",
            forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"},
        ).result()
        exec_ran = self.run_ship(
            "ship", "--base", "main", "--title", "T", "--body-file", self.body_file, "--auto-merge",
            "--expect-head", head, "--expect-plan", plan["plan_digest"],
            forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"},
        )
        self.assertNotEqual(exec_ran.code, 0)
        self.assertFalse(exec_ran.done["retryable"])
        self.assertIsNotNone(exec_ran.done["receipt"])
        _, store = self.store()
        ships = outcome.load_delivery(store).of("shipped")
        self.assertEqual(len(ships), 1)
        self.assertEqual(ships[0]["body"]["merge_mode"], "auto_merge_failed")

    def test_required_checks_api_error_after_push_still_writes_shipped_receipt(self):
        # F3: if required_status_checks raises SwarmError after push, shipped receipt is still written.
        self.approve_head()
        head = self._git(self.repo, "rev-parse", "HEAD")
        rules = [
            rule if rule.get("prefix", [None, None])[:2] != ["api", "repos/org/app/branches/main/protection/required_status_checks"]
            else {"tool": "gh", "prefix": ["api", "repos/org/app/branches/main/protection/required_status_checks"],
                  "stdout": "not-json{", "exit": 0}
            for rule in self._gh_rules(head)
        ]
        fdir = install_fake_forge(self, rules, tools=("gh",))
        plan = self.run_ship(
            "ship", "--base", "main", "--title", "T", "--body-file", self.body_file, "--auto-merge", "--json",
            forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"},
        ).result()
        exec_ran = self.run_ship(
            "ship", "--base", "main", "--title", "T", "--body-file", self.body_file, "--auto-merge",
            "--expect-head", head, "--expect-plan", plan["plan_digest"],
            forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"},
        )
        self.assertNotEqual(exec_ran.code, 0)
        self.assertIsNotNone(exec_ran.done["receipt"])
        _, store = self.store()
        ships = outcome.load_delivery(store).of("shipped")
        self.assertEqual(len(ships), 1)
        self.assertEqual(ships[0]["body"]["merge_mode"], "auto_merge_failed")

    def test_ship_accepts_codex_approval_when_repo_trusted_in_codex_settings(self):
        # F3: ship._load_situation must propagate codex_enabled and codex_trusted just like verify.
        repo, store = self.store()
        subject = gitio.load_subject(repo, "main").data
        run_id = base.new_id("s")
        store.append("started", subject, {
            "source": "cli", "mode": "blind", "backend": "codex", "destination": "openai:signed-in",
            "authors": ["gemini"], "declared_risk": "routine", "effective_risk": "routine",
            "requested_model": "gpt-6.3-astra", "requested_effort": "xhigh", "timeout_sec": 60,
            "deadline_ns": base.now_ns() + 60 * 10**9, "view_path": "/tmp/v",
            "view_token_sha256": "0" * 64, "input_sha256": {}, "prior_uids": [],
        }, receipt_id=run_id)
        store.append("review", subject, {
            "run_id": run_id, "source": "cli", "mode": "blind", "reviewed_from": subject["merge_base"],
            "outcome": "approved", "reasons": [], "family": "openai", "observed_model": "gpt-6.3-astra",
            "observed_effort": "xhigh", "read_evidence": "shell_heuristic", "read_boundary": "machine",
            "observed_reads": [], "coverage": {"changed": 1, "covered": 1, "unread": [], "not_checkable": []},
            "report": sup.report("approved", files=[c["path"] for c in subject["changed"]]),
            "finding_index": [], "cost_usd": None, "usage": None, "duration_ms": 100,
            "cleanup": "confirmed", "log_path": None,
        })
        cfg = json.loads(json.dumps(sup.CONFIG))
        cfg["backends"]["codex"] = {"enabled": True, "mode": "signed-in", "attended": True, "trusted_repo_roots": [self.repo]}
        self.settings(cfg)
        head = self._git(self.repo, "rev-parse", "HEAD")
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))
        plan = self.run_ship("ship", "--base", "main", "--title", "Codex routine", "--body-file", self.body_file,
                             "--json", forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(plan.code, 0, str(plan))
        self.assertEqual(plan.result()["effective_risk"], "routine")

    def test_active_legacy_pre_push_hook_blocked_upfront_and_reported_by_doctor(self):
        from ahoo_swarm import forge
        self.approve_head()
        hook = os.path.join(self.repo, ".git", "hooks", "pre-push")
        os.makedirs(os.path.dirname(hook), exist_ok=True)
        with open(hook, "w", encoding="utf-8") as handle:
            handle.write("#!/bin/sh\n" + forge.LEGACY_HOOK_MARKER + "\nexit 1\n")
        os.chmod(hook, 0o755)
        head = self._git(self.repo, "rev-parse", "HEAD")
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))
        held = self.run_ship("ship", "--base", "main", "--title", "T", "--body-file", self.body_file,
                             forge_dir=fdir, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(held.code, 20)
        self.assertEqual(held.error, "legacy_hook_active")
        self.assertIn("migrate", held.err)
        doc = self.run_ship("doctor", "--json")
        self.assertIn("legacy_hook", doc.result())
        self.assertIn("migrate", doc.result()["legacy_hook"])

        # Inert .husky/pre-push delegate without an active common hook must NOT block ship!
        os.unlink(hook)
        self.commit("add husky delegate", {".husky/pre-push": "#!/bin/sh\n" + forge.LEGACY_HOOK_DELEGATE + "\n"})
        self.approve_head(high_risk=True, with_gate=False)
        head2 = self._git(self.repo, "rev-parse", "HEAD")
        fdir2 = install_fake_forge(self, self._gh_rules(head2), tools=("gh",))
        ok = self.run_ship("ship", "--base", "main", "--title", "T", "--body-file", self.body_file,
                           "--json", forge_dir=fdir2, extra_env={"AHOO_SWARM_FORGE": "github"})
        self.assertEqual(ok.code, 0, str(ok))


if __name__ == "__main__":
    unittest.main()
