import sys; sys.dont_write_bytecode = True
import contextlib
import io
import json
import os
import signal
import subprocess
import time
import unittest
from unittest import mock

import _support as sup
from test_forge import install_fake_forge, read_calls
from test_ship_scan import FAKE_GH_TOKEN
from cofleet import base, config, forge, gitio, outcome, receipts, ship, ship_scan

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

    def declare(self, **gates):
        """The target declares these gates from now on. The change stays where it began, so what was said of it before still holds."""
        self._git(self.repo, "checkout", "-q", "main")
        self.commit("gates", {".cofleet.json": json.dumps({"schema_version": 1, "gates": gates})})
        self._git(self.repo, "push", "-q", "origin", "main")
        self._git(self.repo, "checkout", "-q", "feat/x")

    def store(self):
        repo = gitio.open_repo(self.repo)
        rid, _ = gitio.repo_id(repo, {})
        return repo, receipts.Store(rid)

    CODEX = {"family": "openai", "observed_model": "gpt-6.3-astra", "read_evidence": "shell_heuristic", "read_boundary": "machine", "cost_usd": None}

    def vote(self, source="cli", *, mode="blind", risk="routine", author="human", codex=False, **said):
        """A run that looked at HEAD, and the id of its review. `said` is where that differs from an approval without a finding."""
        repo, store = self.store()
        subject, by_cli, run_id = gitio.load_subject(repo, "main").data, source == "cli", base.new_id("s")
        said = dict(self.CODEX if codex else {}, **said)
        backend, destination = ("codex", "openai:signed-in") if codex else ("claude", "anthropic:signed-in") if by_cli else ("host", "host")
        store.append("started", subject, {
            "source": source, "mode": mode, "backend": backend, "destination": destination,
            "authors": [author], "declared_risk": risk, "effective_risk": risk,
            "requested_model": "claude-opus-5-6" if by_cli else None, "requested_effort": "xhigh" if by_cli else None, "timeout_sec": 60,
            "deadline_ns": base.now_ns() + 60 * 10**9, "view_path": "/tmp/" + run_id,
            "view_token_sha256": "0" * 64, "input_sha256": {"prompt/delta.md": "0" * 64} if mode == "delta" else {}, "prior_uids": [],
        }, receipt_id=run_id)
        store.append("review", subject, dict({
            "run_id": run_id, "source": source, "mode": mode, "reviewed_from": subject["merge_base"],
            "outcome": "approved", "reasons": [], "family": "claude" if by_cli else "gemini",
            "observed_model": "claude-opus-5-6" if by_cli else "gemini-3", "observed_effort": "xhigh" if by_cli else None,
            "read_evidence": "tool_exact" if by_cli else "self_report", "observed_reads": [],
            "coverage": {"changed": 1, "covered": 1, "unread": [], "not_checkable": []},
            "report": sup.report("approved", files=[c["path"] for c in subject["changed"]]),
            "finding_index": [], "cost_usd": 0.1 if by_cli else None, "usage": None, "duration_ms": 100,
            "cleanup": "confirmed" if by_cli else "not_applicable", "log_path": None,
        }, **said))
        return store.load().of("review")[-1]["id"]

    def approve_head(self, *, high_risk=False, with_gate=False):
        self.vote(author="gemini", risk="high" if high_risk else "routine")
        if high_risk:
            self.vote("host", risk="high")
            repo, store = self.store()
            subject = gitio.load_subject(repo, "main").data
            if with_gate:
                config_blob = gitio.base_file(repo.root, subject["target_tip"], ".cofleet.json")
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

    def run_ship(self, *args, forge_dir=None, extra_env=None, data=None):
        given = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
        path_val = (forge_dir + os.pathsep if forge_dir else "") + os.environ["PATH"]
        env = sup.clean_env(
            COFLEET_STATE_DIR=self.state, COFLEET_CONFIG_DIR=self.config,
            HOME=self.home, TMPDIR=os.path.join(self.tmp, "tmp"), PATH=path_val,
            **(extra_env or {}),
        )
        done = subprocess.run(
            ["python3", "-B", "-I", SHIP_CLI, *args], cwd=self.repo, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, start_new_session=True, **given,
        )
        return sup.Ran(done)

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


class ShipTests(ShipRepoCase):
    def test_github_plan_and_execute_writes_shipped_receipt_and_touches_no_hooks(self):
        self.approve_head()
        head = self._git(self.repo, "rev-parse", "HEAD")
        hooks_before = sup.tree_hash(os.path.join(self.repo, ".git", "hooks"))
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))
        plan_ran = self.run_ship("ship", "--plan", "--base", "main", "--title", "Add feature", "--body-file", self.body_file,
                                 "--auto-merge", "--json", forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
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
            forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"},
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

    def test_a_delivery_names_only_the_runs_that_a_declared_gate_stands_on(self):
        self.approve_head()
        head = self._git(self.repo, "rev-parse", "HEAD")
        _, store = self.store()
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))

        def gate(*args):
            ran = self.run_ship("gate", "--base", "main", *args)
            self.assertEqual(ran.code, 0, str(ran))
            return store.load().of("gate")[-1]["id"]

        def named():
            ran = self.run_ship("ship", "--plan", "--base", "main", "--title", "T", "--body-file", self.body_file, "--json",
                                forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
            self.assertEqual(ran.code, 0, str(ran))
            return ran.result()["gate_receipt_ids"]

        gate("--id", "x", "--", "true")
        self.assertEqual(named(), [], "nobody has declared that one")
        self.declare(unit={"argv": ["true"]})
        first = gate("--id", "unit")
        gate("--id", "unit", "--", "sh", "-c", "true")
        self.assertEqual(named(), [first], "nor this command for it")
        last = gate("--id", "unit")
        self.assertEqual(named(), [last])

        # The target moves on. A run on the merge with it says more than the one on HEAD before.
        self._git(self.repo, "checkout", "-q", "main")
        self.commit("upstream", {"other.txt": "o\n"})
        self._git(self.repo, "push", "-q", "origin", "main")
        self._git(self.repo, "checkout", "-q", "feat/x")
        self.assertEqual(named(), [last])
        merged = gate("--id", "unit", "--merged")
        self.assertEqual(named(), [merged])
        gate("--id", "unit")
        self.assertEqual(named(), [merged])

    def test_high_risk_goes_out_with_a_gate_of_the_target(self):
        self.approve_head(high_risk=True, with_gate=True)  # that run is of a gate that nobody has declared
        head = self._git(self.repo, "rev-parse", "HEAD")
        _, store = self.store()
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))
        args = ("ship", "--plan", "--base", "main", "--risk", "high", "--title", "T", "--body-file", self.body_file, "--json")
        more = {"forge_dir": fdir, "extra_env": {"COFLEET_FORGE": "github"}}
        self.assertEqual(self.run_ship(*args, **more).code, 0, "no declared gates is a note, not a hold")
        self.declare(unit={"argv": ["true"], "required_for": "high"})
        self.assertEqual(self.run_ship(*args, **more).error, "gates_missing")
        self.assertEqual(self.run_ship("gate", "--id", "unit").code, 0)
        self.assertEqual(self.run_ship(*args, **more).error, "gates_missing", "the target has moved, so a run on HEAD does not do")
        self.assertEqual(self.run_ship("gate", "--id", "unit", "--merged").code, 0)
        ran = self.run_ship(*args, **more)
        self.assertEqual(ran.code, 0, str(ran))
        self.assertEqual(ran.result()["gate_receipt_ids"], [store.load().of("gate")[-1]["id"]])

    def test_high_risk_goes_out_with_a_gate_that_was_found(self):
        """The target declares none, and its files say how it is tested. So nobody has to set or to waive anything."""
        self._git(self.repo, "checkout", "-q", "main")
        self.put(os.path.join(self.repo, "mvnw"), "#!/bin/sh\ntest \"$*\" = test\n", 0o755)
        self.commit("maven", {"pom.xml": "<project/>\n"})
        self._git(self.repo, "push", "-q", "origin", "main")
        self._git(self.repo, "checkout", "-q", "feat/x")
        self._git(self.repo, "rebase", "-q", "main")
        self.commit("java change", {"src/App.java": "class App {}\n"})
        self.approve_head(high_risk=True, with_gate=True)  # a run of a gate by another name
        head = self._git(self.repo, "rev-parse", "HEAD")
        _, store = self.store()
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))
        args = ("ship", "--plan", "--base", "main", "--risk", "high", "--title", "T", "--body-file", self.body_file, "--json")
        more = {"forge_dir": fdir, "extra_env": {"COFLEET_FORGE": "github"}}
        before = self.run_ship(*args, **more)
        self.assertEqual(before.code, 0, "auto-discovered gates are advisory and do not block ship")
        self.assertTrue(any("auto_gate_advisory: maven-test:" in w for w in before.result()["warnings"]), before.result()["warnings"])
        self.assertEqual(self.run_ship("gate", "--id", "maven-test").code, 0)
        ran = self.run_ship(*args, **more)
        self.assertEqual(ran.code, 0, str(ran))
        self.assertFalse(any("auto_gate_advisory:" in w for w in ran.result()["warnings"]), ran.result()["warnings"])
        made = store.load().of("gate")[-1]
        self.assertEqual((made["body"]["argv"], made["body"]["authority"]), (["./mvnw", "test"], "ad_hoc"))
        self.assertEqual((ran.result()["effective_risk"], ran.result()["gate_receipt_ids"], ran.result()["waiver_ids"]), ("high", [made["id"]], []))

    def test_a_delivery_names_the_delta_run_that_it_stands_on(self):
        """On high risk that is no approval of its own, and all the same it is why the change may go out."""
        uid, broken = "f-" + "a" * 12, sup.finding(file="src/app.py")
        self.vote(risk="high", outcome="changes_requested", report=sup.report("changes_requested", [broken]),
                  finding_index=[{"uid": uid, "id": broken["id"], "blocking": True}])
        head = self.commit("fix", {"src/app.py": "def one():\n    return 3\n"})
        delta = self.vote(risk="high", mode="delta", report=sup.report(dispositions={uid: "fixed"}))
        self.declare(unit={"argv": ["true"]})
        self.assertEqual(self.run_ship("gate", "--base", "main").code, 0)
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))

        def ship():
            return self.run_ship("ship", "--plan", "--base", "main", "--title", "T", "--body-file", self.body_file, "--json",
                                 forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})

        self.assertEqual(ship().error, "review_missing", "without a second family it does for nothing")
        host = self.vote("host", risk="high")
        ran = ship()
        self.assertEqual(ran.code, 0, str(ran))
        self.assertEqual((ran.result()["effective_risk"], ran.result()["review_receipt_ids"]), ("high", sorted([delta, host])))
        blind = self.vote(risk="high")
        self.assertEqual(ship().result()["review_receipt_ids"], sorted([blind, host]), "an ordinary vote needs no help")

    def test_a_delivery_names_the_delta_run_of_codex(self):
        """Beside the delta run of Claude Code, and beside a blind one. No approval is there in the first case, and one in the second."""
        uid, broken = "f-" + "a" * 12, sup.finding(file="src/app.py")
        self.vote(risk="high", outcome="changes_requested", report=sup.report("changes_requested", [broken]),
                  finding_index=[{"uid": uid, "id": broken["id"], "blocking": True}])
        self.vote(risk="high", codex=True)
        head, settled = self.commit("fix", {"src/app.py": "def one():\n    return 3\n"}), sup.report(dispositions={uid: "fixed"})
        ours, theirs = (self.vote(risk="high", mode="delta", codex=codex, report=settled) for codex in (False, True))
        self.declare(unit={"argv": ["true"]})
        self.assertEqual(self.run_ship("gate", "--base", "main").code, 0)
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))

        def ship():
            return self.run_ship("ship", "--plan", "--base", "main", "--title", "T", "--body-file", self.body_file, "--json",
                                 forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})

        ran = ship()
        self.assertEqual(ran.code, 0, str(ran))
        self.assertEqual((ran.result()["effective_risk"], ran.result()["review_receipt_ids"]), ("high", sorted([ours, theirs])))
        blind = self.vote(risk="high")
        self.assertEqual(ship().result()["review_receipt_ids"], sorted([blind, theirs]))

    def test_a_routine_delivery_names_the_sole_delta_run(self):
        """A small routine fix approved by a single non-author delta produces (vote, None) without crashing evidence collection."""
        uid, broken = "f-" + "b" * 12, sup.finding(file="src/app.py")
        self.vote(risk="routine", outcome="changes_requested", report=sup.report("changes_requested", [broken]),
                  finding_index=[{"uid": uid, "id": broken["id"], "blocking": True}])
        head = self.commit("fix", {"src/app.py": "def one():\n    return 3\n"})
        delta = self.vote(risk="routine", mode="delta", report=sup.report(dispositions={uid: "fixed"}))
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))
        ran = self.run_ship("ship", "--plan", "--base", "main", "--title", "T", "--body-file", self.body_file, "--json",
                            forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
        self.assertEqual(ran.code, 0, str(ran))
        self.assertEqual((ran.result()["effective_risk"], ran.result()["review_receipt_ids"]), ("routine", [delta]))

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
        plan_ran = self.run_ship("ship", "--plan", "--base", "main", "--title", "Add feature", "--body-file", self.body_file,
                                 "--auto-merge", "--json", forge_dir=fdir, extra_env={"COFLEET_FORGE": "gitea"})
        self.assertEqual(plan_ran.code, 0, str(plan_ran))
        plan = plan_ran.result()
        exec_ran = self.run_ship(
            "ship", "--base", "main", "--title", "Add feature", "--body-file", self.body_file, "--auto-merge",
            "--expect-head", head, "--expect-plan", plan["plan_digest"], "--json",
            forge_dir=fdir, extra_env={"COFLEET_FORGE": "gitea"},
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
                            forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
        self.assertEqual(bad.error, "multi_push_url")
        self._git(self.repo, "config", "--unset-all", "remote.origin.pushurl")

        # Drift rejection: plan with title A, execute with title B.
        plan = self.run_ship("ship", "--plan", "--base", "main", "--title", "Title A", "--body-file", self.body_file,
                             "--json", forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"}).result()
        drift = self.run_ship("ship", "--base", "main", "--title", "Title B", "--body-file", self.body_file,
                              "--expect-head", head, "--expect-plan", plan["plan_digest"],
                              forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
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
                              forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
        self.assertEqual(moved.error, "base_moved")

    def test_plan_expiration_and_an_overlap_that_comes_later(self):
        from cofleet import config as cfg, forge, ship
        self.approve_head(high_risk=True)
        head = self._git(self.repo, "rev-parse", "HEAD")
        other_pr = [{"number": 55, "headRefName": "feat/other", "headRefOid": "d" * 40,
                     "changedFiles": 1, "files": [{"path": "src/app.py"}]}]
        fdir = install_fake_forge(self, self._gh_rules(head, open_prs=other_pr), tools=("gh",))
        repo, store = self.store()
        settings = cfg.load_user_config()
        client = forge.GitHubForge(self.repo, binary=os.path.join(fdir, "gh"))
        req = ship.ShipRequest(base="main", risk="high", title="T", body_file=self.body_file)
        plan = ship.create_plan(repo, store, settings, req, adapter=client)
        self.assertEqual((plan["overlap_waived"], [other["pr"] for other in plan["overlaps"]]), (False, [55]))
        exec_req = ship.ShipRequest(base="main", risk="high", title="T", body_file=self.body_file,
                                    expect_head=head, expect_plan=plan["plan_digest"])
        with mock.patch("cofleet.base.now_ns", return_value=plan["expires_ns"] + 1):
            self.assertRaisesCode("plan_expired", ship.execute_plan, repo, store, settings, exec_req, adapter=client)

        # F1 TOCTOU: if a new overlapping PR appears before execute, plan_drift is raised instead of delivering beside it unseen!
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
        routine = self.run_ship("ship", "--plan", "--base", "main", "--title", "T", "--body-file", self.body_file,
                                "--json", forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
        self.assertEqual(routine.code, 0, str(routine))
        self.assertTrue(routine.result()["warnings"])

        # High risk with non-stacked overlap -> HOLD pr_overlap when it would merge itself.
        self.approve_head(high_risk=True)
        held = self.run_ship("ship", "--base", "main", "--risk", "high", "--title", "T", "--body-file", self.body_file, "--auto-merge",
                             forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
        self.assertEqual(held.error, "pr_overlap")

        # High risk with stacked ancestor PR -> allowed!
        parent_sha = self._git(self.repo, "rev-parse", "HEAD~1")
        stacked_pr = [{"number": 56, "headRefName": "feat/base-stack", "headRefOid": parent_sha,
                       "changedFiles": 1, "files": [{"path": "src/app.py"}]}]
        fdir2 = install_fake_forge(self, self._gh_rules(head, open_prs=stacked_pr), tools=("gh",))
        ok = self.run_ship("ship", "--plan", "--base", "main", "--risk", "high", "--title", "T", "--body-file", self.body_file,
                           "--json", forge_dir=fdir2, extra_env={"COFLEET_FORGE": "github"})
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
        nff = self.run_ship("ship", "--base", "main", "--update", "42", forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
        self.assertEqual(nff.error, "non_fast_forward")

        # Without refs/remotes/origin/feat/x -> remote_head_unseen even with --force-rewrite!
        self._git(self.repo, "update-ref", "-d", "refs/remotes/origin/feat/x", check=False)
        unseen = self.run_ship("ship", "--base", "main", "--update", "42", "--force-rewrite",
                               forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
        self.assertEqual(unseen.error, "remote_head_unseen")

        # Fetch origin so remote head is observed -> plan & execute succeed and disable auto-merge BEFORE push!
        self._git(self.repo, "fetch", "-q", "origin")
        fdir2 = install_fake_forge(self, rules, tools=("gh",))
        plan = self.run_ship("ship", "--plan", "--base", "main", "--update", "42", "--force-rewrite", "--json",
                             forge_dir=fdir2, extra_env={"COFLEET_FORGE": "github"}).result()
        exec_ran = self.run_ship(
            "ship", "--base", "main", "--update", "42", "--force-rewrite",
            "--expect-head", new_head, "--expect-plan", plan["plan_digest"], "--json",
            forge_dir=fdir2, extra_env={"COFLEET_FORGE": "github"},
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
            "ship", "--plan", "--base", "main", "--title", "Clean PR", "--body-file", self.body_file,
            "--label", "bug", "--json", forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"},
        )
        self.assertEqual(plan.code, 0, str(plan))
        plan_obj = plan.result()
        self.assertEqual(plan_obj["labels"], ["bug"])
        # Drift on labels must be rejected (F13).
        bad_label = self.run_ship(
            "ship", "--base", "main", "--title", "Clean PR", "--body-file", self.body_file,
            "--label", "other", "--expect-head", head, "--expect-plan", plan_obj["plan_digest"],
            forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"},
        )
        self.assertEqual(bad_label.error, "plan_drift")
        exec_ran = self.run_ship(
            "ship", "--base", "main", "--title", "Clean PR", "--body-file", self.body_file,
            "--label", "bug", "--expect-head", head, "--expect-plan", plan_obj["plan_digest"], "--json",
            forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"},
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
            "ship", "--plan", "--base", "main", "--title", "T", "--body-file", self.body_file, "--auto-merge", "--json",
            forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"},
        ).result()
        exec_ran = self.run_ship(
            "ship", "--base", "main", "--title", "T", "--body-file", self.body_file, "--auto-merge",
            "--expect-head", head, "--expect-plan", plan["plan_digest"],
            forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"},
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
            "ship", "--plan", "--base", "main", "--title", "T", "--body-file", self.body_file, "--auto-merge", "--json",
            forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"},
        ).result()
        exec_ran = self.run_ship(
            "ship", "--base", "main", "--title", "T", "--body-file", self.body_file, "--auto-merge",
            "--expect-head", head, "--expect-plan", plan["plan_digest"],
            forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"},
        )
        self.assertNotEqual(exec_ran.code, 0)
        self.assertIsNotNone(exec_ran.done["receipt"])
        _, store = self.store()
        ships = outcome.load_delivery(store).of("shipped")
        self.assertEqual(len(ships), 1)
        self.assertEqual(ships[0]["body"]["merge_mode"], "auto_merge_failed")

    def test_ship_accepts_codex_approval_just_like_verify(self):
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
        head = self._git(self.repo, "rev-parse", "HEAD")
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))
        plan = self.run_ship("ship", "--plan", "--base", "main", "--title", "Codex routine", "--body-file", self.body_file,
                             "--json", forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
        self.assertEqual(plan.code, 0, str(plan))
        self.assertEqual(plan.result()["effective_risk"], "routine")

    GATE = "#!/bin/sh\n# ahoo-claude-swarm pre-push gate v1\nexit 1\n"

    def test_the_gate_of_the_plugin_before_this_one_holds_it_and_stays_where_it_is(self):
        """The user is told where it is and what to do about it, and gets no line that deletes it: it may have checks of their own."""
        self.approve_head()
        hooks = os.path.join(self.repo, ".git", "hooks")
        hook, chained = os.path.join(hooks, "pre-push"), os.path.join(hooks, "pre-push.ahoo-chained")
        head = self._git(self.repo, "rev-parse", "HEAD")
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))
        args = ("ship", "--plan", "--base", "main", "--title", "T", "--body-file", self.body_file)
        more = {"forge_dir": fdir, "extra_env": {"COFLEET_FORGE": "github"}}
        self.put(hook, self.GATE, 0o755)
        for has_chained, then in ((False, "remove that file"), (True, "put your own hook from before back in its place: " + chained)):
            if has_chained:
                self.put(chained, "#!/bin/sh\nexit 0\n", 0o755)
            before = sup.tree_hash(hooks)
            for given in (args, tuple(word for word in args if word != "--plan")):
                held = self.run_ship(*given, **more)
                self.assertEqual((held.code, held.error, held.done["outcome"]), (20, "legacy_hook_active", "held"), str(held))
                self.assertIn("\ncat %s\nKeep a copy elsewhere if it has checks of your own. Then %s, and ship again" % (hook, then), held.err)
                self.assertNotRegex(held.err, r"\b(?:rm|mv) ")
            self.assertEqual(sup.tree_hash(hooks), before)
            self.assertEqual(self._git(self.remote, "for-each-ref", "refs/heads/feat/x"), "")
        os.replace(chained, hook)  # what the user does then
        self.assertEqual(self.run_ship(*args, **more).code, 0, "whatever else is in a hook is no business of ours")
        self.assertEqual(self.run_ship("migrate").error, "usage", "nothing here changes a hook of git")

    def test_only_the_hook_that_git_would_run_holds_it(self):
        self.approve_head()
        hook, elsewhere = os.path.join(self.repo, ".git", "hooks", "pre-push"), os.path.join(self.tmp, "my hooks")
        fdir = install_fake_forge(self, self._gh_rules(self._git(self.repo, "rev-parse", "HEAD")), tools=("gh",))
        settings = self.put("gitconfig", "[core]\n\thooksPath = %s\n" % elsewhere)

        def plan(**env):
            ran = self.run_ship("ship", "--plan", "--base", "main", "--title", "T", "--body-file", self.body_file,
                                forge_dir=fdir, extra_env=dict(env, COFLEET_FORGE="github"))
            self.assertIn((ran.code, ran.error), ((0, None), (20, "legacy_hook_active")), str(ran))
            return ran

        self.put(hook, self.GATE, 0o644)
        self.assertEqual(plan().code, 0, "one that is not executable")
        os.chmod(hook, 0o755)
        self.assertEqual(plan().code, 20)
        self.assertEqual(plan(GIT_CONFIG_GLOBAL=settings).code, 0, "the user has them in another folder")
        self._git(self.repo, "config", "core.hooksPath", elsewhere)
        self.assertEqual(plan().code, 0, "and so has the repository")
        other = self.put(os.path.join(elsewhere, "pre-push"), self.GATE, 0o755)
        self.assertIn("\ncat '%s'\n" % other, plan().err)
        os.unlink(other)
        os.mkdir(other)
        self.assertEqual(plan().code, 0, "a folder is no hook")

    # The line that the plugin before this one gave for a hook that git takes from elsewhere: it runs the one of the repository.
    DELEGATE = '#!/bin/sh\nh=$(git rev-parse --git-common-dir)/hooks/pre-push; [ ! -x "$h" ] || [ "$h" -ef "$0" ] || "$h" "$@" || exit $?\nexit 0\n'

    def test_a_shared_hook_that_runs_the_gate_of_the_repository_holds_it_too(self):
        """Git runs the shared one, and that runs the gate, so the push would be refused all the same. Both are named, and both stay."""
        self.approve_head()
        hooks, elsewhere = os.path.join(self.repo, ".git", "hooks"), os.path.join(self.tmp, "my hooks")
        gate, active = os.path.join(hooks, "pre-push"), os.path.join(elsewhere, "pre-push")
        fdir = install_fake_forge(self, self._gh_rules(self._git(self.repo, "rev-parse", "HEAD")), tools=("gh",))
        self._git(self.repo, "config", "core.hooksPath", elsewhere)

        def plan():
            before = sup.tree_hash(hooks, elsewhere)
            ran = self.run_ship("ship", "--plan", "--base", "main", "--title", "T", "--body-file", self.body_file,
                                forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
            self.assertIn((ran.code, ran.error), ((0, None), (20, "legacy_hook_active")), str(ran))
            self.assertEqual(sup.tree_hash(hooks, elsewhere), before, "nothing here changes a hook")
            return ran

        self.put(active, self.DELEGATE, 0o755)
        self.put(gate, self.GATE, 0o755)
        held = plan()
        self.assertEqual(held.code, 20)
        self.assertIn("is still active, because '%s' calls it. Look at it first:\ncat %s\n" % (active, gate), held.err)
        self.assertIn("Then remove that file, and ship again", held.err)
        self.assertNotRegex(held.err, r"\b(?:rm|mv) ")
        chained = self.put(gate + ".ahoo-chained", "#!/bin/sh\nexit 0\n", 0o755)
        self.assertIn("put your own hook from before back in its place: %s, and ship again" % chained, plan().err)

        os.chmod(gate, 0o644)
        self.assertEqual(plan().code, 0, "the line does not run one that is not executable")
        self.put(gate, "#!/bin/sh\nexit 0\n", 0o755)
        self.assertEqual(plan().code, 0, "one of the user")
        os.unlink(gate)
        os.mkdir(gate)
        self.assertEqual(plan().code, 0, "a folder is no hook")
        os.rmdir(gate)
        self.assertEqual(plan().code, 0, "the line does nothing where the gate is not")

        self.put(gate, self.GATE, 0o755)
        self.put(active, "#!/bin/sh\necho checked\n", 0o755)
        self.assertEqual(plan().code, 0, "a shared hook that has nothing to do with it, so nobody runs the gate")
        self.put(active, self.DELEGATE, 0o644)
        self.assertEqual(plan().code, 0, "git does not run this one")

    def test_a_gate_behind_husky_holds_it_too(self):
        """Husky leads git to .husky/_, where a wrapper runs the file of the same name one directory up by `sh`, whether that may be executed or not."""
        self.approve_head()
        self.put(os.path.join(self.repo, ".git", "info", "exclude"), ".husky/\n")
        husky = os.path.join(self.repo, ".husky")
        wrapper, own, gate = os.path.join(husky, "_", "pre-push"), os.path.join(husky, "pre-push"), os.path.join(self.repo, ".git", "hooks", "pre-push")
        fdir = install_fake_forge(self, self._gh_rules(self._git(self.repo, "rev-parse", "HEAD")), tools=("gh",))
        self._git(self.repo, "config", "core.hooksPath", ".husky/_")

        def plan():
            ran = self.run_ship("ship", "--plan", "--base", "main", "--title", "T", "--body-file", self.body_file,
                                forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
            self.assertIn((ran.code, ran.error), ((0, None), (20, "legacy_hook_active")), str(ran))
            return ran

        self.put(wrapper, '#!/usr/bin/env sh\n. "$(dirname -- "$0")/h"\n', 0o755)
        self.assertEqual(plan().code, 0, "there is nothing behind it")
        self.put(own, self.GATE, 0o644)
        held = plan()
        self.assertEqual(held.code, 20)
        self.assertIn("is still active, because %s calls it. Look at it first:\ncat %s\n" % (wrapper, own), held.err)
        os.chmod(wrapper, 0o644)
        self.assertEqual(plan().code, 0, "git does not run this one")
        os.chmod(wrapper, 0o755)

        self.put(gate, self.GATE, 0o755)
        self.put(own, "npm test\n", 0o644)
        self.assertEqual(plan().code, 0, "one of the user, so nobody runs the gate")
        self.put(own, self.DELEGATE, 0o644)
        self.assertIn("is still active, because %s calls it. Look at it first:\ncat %s\n" % (own, gate), plan().err)

    def ship_beside(self, view, **extra_env):
        """Ship PR 42 when PR 7 was shipped before, of which the forge says this now. (what came of it, what is known of PR 7 then)"""
        self.approve_head()
        repo, store = self.store()
        head = self._git(self.repo, "rev-parse", "HEAD")
        subject = gitio.load_subject(repo, "main").data
        outcome.append_delivery(store, "shipped", subject, {
            "forge": "github", "forge_repo": "org/app", "pr_number": 7, "pr_url": "https://github.com/org/app/pull/7", "pr_action": "create",
            "branch": "feat/w", "target_ref": subject["target_ref"], "target_tip": subject["target_tip"], "head_sha": head,
            "head_tree": subject["head_tree"], "prev_remote_sha": "", "force_rewrite": False, "merge_mode": "open_manual", "required_checks": [],
            "effective_risk": "routine", "review_receipt_ids": [], "gate_receipt_ids": [], "waiver_ids": [], "plan_digest": "a" * 64, "first_ship": True})
        fdir = install_fake_forge(self, [{"tool": "gh", "prefix": ["pr", "view", "7"], **view}, *self._gh_rules(head)], tools=("gh",))
        ran = self.run_ship("ship", "--base", "main", "--title", "T", "--body-file", self.body_file, "--json", forge_dir=fdir,
                            extra_env=dict({"COFLEET_FORGE": "github"}, **extra_env))
        self.assertEqual((ran.code, ran.done["outcome"], ran.result()["pr_number"]), (0, "shipped", 42), str(ran))
        ledger = outcome.load_delivery(store)
        self.assertEqual((ledger.corrupt, [r["body"]["pr_number"] for r in ledger.of("shipped")]), ([], [7, 42]))
        self.assertTrue(ran.done["receipt"].endswith(ledger.of("shipped")[-1]["id"] + ".json"), "the receipt is that of the delivery")
        asked = [call["argv"][2] for call in read_calls(fdir) if call["argv"][:2] == ["pr", "view"] and "statusCheckRollup" in call["argv"][-1]]
        return ran, [(r["body"]["pr_number"], r["body"]["terminal_state"]) for r in ledger.of("outcome")], asked

    def test_a_delivery_learns_what_became_of_those_before(self):
        ran, known, asked = self.ship_beside({"stdout": {
            "number": 7, "state": "MERGED", "headRefOid": "a" * 40, "mergedAt": "2026-12-30T05:00:00Z", "commits": [], "statusCheckRollup": []}})
        self.assertEqual((known, asked), ([(7, "merged")], ["7", "42"]))
        self.assertNotIn("outcome sync", ran.err)

    def test_a_forge_that_does_not_say_so_is_no_failure_of_the_delivery(self):
        ran, known, _ = self.ship_beside({"exit": 1, "stderr": "HTTP 502"})
        self.assertEqual(known, [])
        self.assertIn("note: the PR is shipped, but its outcome sync is not complete (PR #7 (github): gh pr view failed", ran.err)

    def test_the_user_can_do_without(self):
        ran, known, asked = self.ship_beside({"exit": 1}, COFLEET_SKIP_POST_SHIP_SYNC="1")
        self.assertEqual((known, asked), ([], []))
        self.assertNotIn("outcome sync", ran.err)

    def test_durable_write_replace_and_idempotent_create_plan(self):
        folder = os.path.join(self.tmp, "dw")
        os.mkdir(folder, 0o700)
        p1 = base.durable_write(folder, "x.json", b'{"v":1}\n')
        with self.assertRaises(FileExistsError):
            base.durable_write(folder, "x.json", b'{"v":2}\n')
        p2 = base.durable_write(folder, "x.json", b'{"v":2}\n', replace=True)
        self.assertEqual(p1, p2)
        with open(p2, "rb") as handle:
            self.assertEqual(handle.read(), b'{"v":2}\n')

        self.approve_head()
        head = self._git(self.repo, "rev-parse", "HEAD")
        fdir = install_fake_forge(self, self._gh_rules(head), tools=("gh",))
        plan1 = self.run_ship("ship", "--plan", "--base", "main", "--title", "T", "--body-file", self.body_file,
                              "--json", forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
        plan2 = self.run_ship("ship", "--plan", "--base", "main", "--title", "T", "--body-file", self.body_file,
                              "--json", forge_dir=fdir, extra_env={"COFLEET_FORGE": "github"})
        self.assertEqual((plan1.code, plan2.code), (0, 0))
        self.assertEqual(plan1.result()["plan_digest"], plan2.result()["plan_digest"])


class OneStepTests(ShipRepoCase):
    """`ship` goes all the way by itself, and what it was asked for and does not do, it says."""

    OTHERS = [{"number": number, "headRefName": "feat/%d" % number, "headRefOid": "d" * 40, "changedFiles": 1,
               "files": [{"path": "src/app.py"}]} for number in (55, 57)]

    def setUp(self):
        super().setUp()
        self.approve_head()
        self.head = self._git(self.repo, "rev-parse", "HEAD")
        self.words = ("--title", "Add feature", "--body-file", self.body_file)
        self.forge()

    def forge(self, **options):
        """A forge that nobody has called yet."""
        self.fdir = install_fake_forge(self, self._gh_rules(self.head, **options), tools=("gh",))

    def revise(self, message, files=None, amend=False):
        """Another HEAD, that is approved too."""
        self.head = self.commit(message, files, amend=amend)
        self.approve_head()
        self.forge()

    def move_target(self):
        """The target gets a commit, and origin/main is fetched."""
        self._git(self.repo, "checkout", "-q", "main")
        self.commit("upstream", {"other.txt": "o\n"})
        self._git(self.repo, "push", "-q", "origin", "main")
        self._git(self.repo, "checkout", "-q", "feat/x")

    def on_remote(self):
        return self._git(self.remote, "rev-parse", "--verify", "--quiet", "refs/heads/feat/x", check=False)

    def changes(self):
        """The calls that change something on the forge."""
        return [call for call in read_calls(self.fdir) if call["argv"][:2] in (["pr", "create"], ["pr", "merge"], ["pr", "comment"])]

    def deliveries(self):
        return outcome.load_delivery(self.store()[1]).of("shipped")

    def ship(self, *args, **options):
        return self.run_ship("ship", "--base", "main", *args, forge_dir=self.fdir, extra_env={"COFLEET_FORGE": "github"}, **options)

    def shipped(self, *args, **options):
        ran = self.ship(*args, **options)
        self.assertEqual((ran.code, ran.done["outcome"], self.on_remote()), (0, "shipped", self.head), str(ran))
        return ran

    def planned(self, *args):
        ran = self.ship("--plan", *args, "--json")
        self.assertEqual((ran.code, ran.done["outcome"]), (0, "planned"), str(ran))
        return ran.result()

    def refused(self, error, *args, **options):
        before = self.on_remote(), self.changes(), len(self.deliveries())
        ran = self.ship(*args, **options)
        self.assertEqual(ran.error, error, str(ran))
        self.assertEqual((self.on_remote(), self.changes(), len(self.deliveries())), before, "it has done something")
        return ran

    def call(self, **said):
        """The arguments of ship.execute_plan, for what cannot be seen from outside of the process."""
        repo, store = self.store()
        client = forge.GitHubForge(self.repo, binary=os.path.join(self.fdir, "gh"))
        return repo, store, config.load_user_config(), ship.ShipRequest(base="main", **said), client

    # One step, or two

    def test_ship_goes_all_the_way_and_a_plan_changes_nothing(self):
        log = os.path.join(self.tmp, "pushes")
        self.put(os.path.join(self.remote, "hooks", "post-receive"), '#!/bin/sh\ncat >> "%s"\n' % log, 0o755)
        plan = self.planned(*self.words)
        self.assertEqual((self.on_remote(), self.changes(), self.deliveries()), ("", [], []))
        ran = self.shipped(*self.words)
        with open(log, encoding="utf-8") as handle:
            self.assertEqual(handle.read().splitlines(), ["%s %s refs/heads/feat/x" % ("0" * 40, self.head)], "it pushes once")
        self.assertEqual([call["argv"][:2] for call in self.changes()], [["pr", "create"]])
        (done,) = self.deliveries()
        self.assertTrue(ran.done["receipt"].endswith(done["id"] + ".json"))
        self.assertEqual((done["body"]["plan_digest"], done["body"]["prev_remote_sha"]), (plan["plan_digest"], ""), "both look at the same")

    def test_what_is_expected_counts_by_itself(self):
        digest = self.planned(*self.words)["plan_digest"]
        for error, code, given in (
            ("plan_drift", 20, ("--expect-head", "0" * 40)), ("plan_drift", 20, ("--expect-plan", "0" * 64)),
            # As by a variable that is not set. That must not become a delivery that nobody has checked.
            ("plan_drift", 20, ("--expect-head", "")), ("usage", 64, ("--expect-plan", "")),
            ("usage", 64, ("--plan", "--expect-head", self.head)), ("usage", 64, ("--plan", "--expect-plan", digest)),
            ("usage", 64, ("--plan", "--expect-plan", "")),
        ):
            with self.subTest(given):
                self.assertEqual(self.refused(error, *self.words, *given).code, code)
        self.refused("plan_drift", "--title", "Other", "--body-file", self.body_file, "--expect-plan", digest)
        self.shipped(*self.words, "--expect-plan", digest)
        self.shipped(*self.words, "--expect-head", self.head)
        self.assertEqual([done["body"]["plan_digest"] == digest for done in self.deliveries()], [True, False], "the remote was another one")

    def test_a_hold_says_why(self):
        self.commit("nobody has seen this", {"README.md": "# Other\n"})
        holds = self.run_ship("verify", "--base", "main", "--risk", "high", "--json").result()["holds"]
        self.assertGreater(len(holds), 1)
        ran = self.refused(holds[0]["code"], *self.words, "--risk", "high")
        for hold in holds:
            self.assertIn("%s: %s" % (hold["code"], hold["text"]), ran.err)

    # The push

    def test_a_branch_that_moves_after_the_check_is_left_alone(self):
        """Also when a plain push would go through as a fast-forward, because somebody has taken a commit back."""
        start = self._git(self.repo, "rev-parse", "HEAD~1")
        self._git(self.repo, "push", "-q", "origin", "feat/x")
        self.revise("more", {"src/app.py": "def one():\n    return 3\n"})
        push = ship._push_ref

        def late(*given):
            self._git(self.remote, "update-ref", "refs/heads/feat/x", start)
            return push(*given)

        with mock.patch.object(ship, "_push_ref", late):
            self.assertRaisesCode("push_failed", ship.execute_plan, *self.call(title="T", body="b"))
        self.assertEqual((self.on_remote(), self.changes(), self.deliveries()), (start, [], []))
        self.shipped(*self.words)
        self.assertEqual(self.deliveries()[0]["body"]["prev_remote_sha"], start)

    def test_a_rewrite_that_drops_nothing_takes_one_step(self):
        self._git(self.repo, "push", "-q", "origin", "feat/x")
        self.move_target()
        self._git(self.repo, "rebase", "-q", "main")
        self.revise("change, said better", amend=True)
        self.refused("non_fast_forward", *self.words)
        ran = self.shipped("--force-rewrite", *self.words, "--json")
        self.assertTrue(ran.result()["force_rewrite"])
        self.assertNotIn("drops", ran.err)

    def test_a_rewrite_that_drops_a_commit_has_to_be_looked_at_first(self):
        self._git(self.repo, "commit", "-q", "--allow-empty", "--author", "b <b@example.com>", "-m", "their work")
        theirs = self._git(self.repo, "rev-parse", "HEAD")
        self._git(self.repo, "push", "-q", "origin", "feat/x")
        self._git(self.repo, "reset", "-q", "--hard", "HEAD~1")
        self.revise("change, said better", amend=True)
        named = "drops 1 commit(s) of remote feat/x: %s their work" % theirs[:12]
        ran = self.refused("non_fast_forward", "--force-rewrite", *self.words)
        self.assertIn(named, ran.err)
        self.assertIn("--expect-plan", ran.err)
        self.refused("non_fast_forward", "--force-rewrite", *self.words, "--expect-head", self.head)
        plan = self.planned("--force-rewrite", *self.words)
        self.assertEqual((len(plan["warnings"]), self.on_remote()), (1, theirs))
        self.assertIn(named, plan["warnings"][0])
        self.shipped("--force-rewrite", *self.words, "--expect-plan", plan["plan_digest"])

    def test_two_commits_of_one_second_are_two_commits(self):
        """Every commit here has the same author and date, and so the same key. The one that is gone is named, and not its twin."""
        first, second = self.head, self.commit("second", {"README.md": "# Other\n"})
        self._git(self.repo, "push", "-q", "origin", "feat/x")
        self._git(self.repo, "reset", "-q", "--hard", first)
        self.revise("change, said better", amend=True)
        ran = self.refused("non_fast_forward", "--force-rewrite", *self.words)
        self.assertIn("drops 1 commit(s) of remote feat/x: %s second" % second[:12], ran.err)
        self.assertNotIn(first[:12], ran.err)

    def test_who_made_a_commit_and_when_does_not_tell_what_is_in_it(self):
        """Another lane works under the same name. Its commit is of the same second as ours, and changes another file."""
        self._git(self.repo, "checkout", "-q", "-b", "theirs", "HEAD~1")
        theirs = self.commit("their file", {"theirs.txt": "t\n"})
        self._git(self.repo, "push", "-q", "origin", "theirs:feat/x")
        self._git(self.repo, "checkout", "-q", "feat/x")
        self.assertEqual(len({gitio._commits(self.repo, "main", sha)[0]["key"] for sha in (theirs, self.head)}), 1)
        named = "drops 1 commit(s) of remote feat/x: %s their file" % theirs[:12]
        self.assertIn(named, self.refused("non_fast_forward", "--force-rewrite", *self.words).err)
        plan = self.planned("--force-rewrite", *self.words)
        self.assertIn(named, plan["warnings"][0])
        self.shipped("--force-rewrite", *self.words, "--expect-plan", plan["plan_digest"])

    def test_an_amend_with_another_patch_has_to_be_looked_at_first(self):
        """It may well be the same work, mended. Only the caller can know."""
        was = self.head
        self._git(self.repo, "push", "-q", "origin", "feat/x")
        self.revise("change, mended", {"src/app.py": "def one():\n    return 3\n"}, amend=True)
        ran = self.refused("non_fast_forward", "--force-rewrite", *self.words)
        self.assertIn("drops 1 commit(s) of remote feat/x: %s change" % was[:12], ran.err)
        plan = self.planned("--force-rewrite", *self.words)
        self.shipped("--force-rewrite", *self.words, "--expect-plan", plan["plan_digest"])

    def test_what_the_target_has_is_not_dropped_and_what_nobody_can_count_is(self):
        self.move_target()
        self._git(self.repo, "checkout", "-q", "-b", "theirs", "main")
        self._git(self.repo, "cherry-pick", self.head)
        theirs = self._git(self.repo, "rev-parse", "HEAD")
        self._git(self.repo, "checkout", "-q", "feat/x")
        repo = self.store()[0]
        data = gitio.load_subject(repo, "main").data
        self.assertEqual(ship._dropped_commits(repo, data, theirs), [])
        with mock.patch.object(gitio, "MAX_COMMITS", 1):
            self.assertEqual([commit["sha"] for commit in ship._dropped_commits(repo, data, theirs)], [theirs])

    def test_what_landed_meanwhile_does_not_hide_what_a_rewrite_drops(self):
        """Somebody has merged the target into the remote branch, and that brought more commits than are looked at one by one."""
        self._git(self.repo, "checkout", "-q", "main")
        landed = {self.commit("upstream %d" % number, {"other.txt": "%d\n" % number}) for number in range(5)}
        self._git(self.repo, "push", "-q", "origin", "main")
        self._git(self.repo, "checkout", "-q", "-b", "theirs", "feat/x")
        theirs = self.commit("their file", {"theirs.txt": "t\n"})
        self._git(self.repo, "merge", "-q", "--no-edit", "main")
        merge = self._git(self.repo, "rev-parse", "HEAD")
        self._git(self.repo, "push", "-q", "origin", "theirs:feat/x")
        self._git(self.repo, "checkout", "-q", "feat/x")
        self.revise("change, said better", amend=True)

        repo = self.store()[0]
        data = gitio.load_subject(repo, "main").data
        with mock.patch.object(gitio, "MAX_COMMITS", 4):
            dropped = {commit["sha"] for commit in ship._dropped_commits(repo, data, merge)}
            self.assertEqual((dropped, dropped & landed), ({theirs, merge}, set()), "our own is there with other words, and the merge has no patch")
            plan = ship.create_plan(*self.call(title="T", body="b", force_rewrite=True))
            self.assertIn("drops 2 commit(s) of remote feat/x", "\n".join(plan["warnings"]))
        with mock.patch.object(gitio, "MAX_COMMITS", 3):  # as many as are left, so nobody knows whether these are all
            plan = ship.create_plan(*self.call(title="T", body="b", force_rewrite=True))
            self.assertIn("drops 3+ commit(s) of remote feat/x", "\n".join(plan["warnings"]))

    def test_a_commit_that_landed_by_a_rebase_is_found_by_its_patch(self):
        """Of two that the remote branch has, the first is in the target under another id, and ours is what is left on top of it."""
        first, second = self.head, self.commit("second", {"second.txt": "2\n"})
        self._git(self.repo, "push", "-q", "origin", "feat/x")
        self.move_target()
        self._git(self.repo, "checkout", "-q", "main")
        self._git(self.repo, "cherry-pick", first)
        self._git(self.repo, "push", "-q", "origin", "main")
        self._git(self.repo, "checkout", "-q", "feat/x")
        self._git(self.repo, "rebase", "-q", "main")
        repo = self.store()[0]
        data = gitio.load_subject(repo, "main").data
        self.assertEqual([commit["sha"] for commit in data["commits"]], [data["head_sha"]], "only the second is left")
        self.assertEqual(ship._dropped_commits(repo, data, second), [])

    def test_ours_that_nobody_has_looked_at_stands_for_nothing(self):
        self._git(self.repo, "push", "-q", "origin", "feat/x")
        self.commit("change, said better", amend=True)
        for number in range(3):
            self.commit("more %d" % number, {"more.txt": "%d\n" % number})
        repo = self.store()[0]
        data = gitio.load_subject(repo, "main").data
        self.assertEqual(ship._dropped_commits(repo, data, self.head), [])
        with mock.patch.object(gitio, "MAX_COMMITS", 3):
            self.assertEqual([commit["sha"] for commit in ship._dropped_commits(repo, data, self.head)], [self.head], "rather told once too often")

    # What changes while it works

    def meanwhile(self, module, name, cases):
        """Ship a plan once for each (error, what happens right before this function goes on, how that is undone), and at last in peace."""
        digest, going_on = ship.create_plan(*self.call(title="T", body="b"))["plan_digest"], getattr(module, name)
        for error, happens, undo in cases:
            def slow(*given):
                happens()
                return going_on(*given)

            with self.subTest(error), mock.patch.object(module, name, slow):
                self.assertRaisesCode(error, ship.execute_plan, *self.call(title="T", body="b", expect_plan=digest))
                self.assertEqual((self.on_remote(), self.changes(), self.deliveries()), ("", [], []))
            undo()
        self.shipped("--title", "T", "--body", "b", "--expect-plan", digest)

    def clock(self):
        """(set it forward by more than a plan lives, set it right again)"""
        late, now = [0], base.now_ns
        patched = mock.patch.object(base, "now_ns", lambda: now() + late[0])
        patched.start()
        self.addCleanup(patched.stop)
        return lambda: late.__setitem__(0, 2 * ship.DEFAULT_PLAN_TTL_SEC * 10**9), lambda: late.__setitem__(0, 0)

    def back(self):
        self._git(self.repo, "reset", "-q", "--hard", self.head)

    def test_what_happens_while_the_body_is_read_is_seen(self):
        """stdin can take for ever. What was looked up before it would be old by then: the plan, HEAD, and what holds the change."""
        def target(action):
            return lambda: self.store()[1].append("main_broken", None, {
                "action": action, "target_ref": "refs/remotes/origin/main", "reason": sup.REASON})

        self.meanwhile(ship_scan, "read_body", (
            ("plan_expired", *self.clock()),
            ("review_missing", lambda: self.commit("nobody has seen this", {"README.md": "# Other\n"}), self.back),
            ("main_broken", target("armed"), target("cleared")),
        ))

    def test_what_happens_right_before_the_push_stops_it(self):
        """The forge is asked in between, and it takes its time too."""
        new = os.path.join(self.repo, "new.txt")
        self.meanwhile(ship, "_disable_auto_if_active", (
            ("plan_expired", *self.clock()),
            ("plan_drift", lambda: self.commit("nobody has seen this", {"README.md": "# Other\n"}), self.back),
            ("worktree_dirty", lambda: self.put(new, "n\n"), lambda: os.unlink(new)),
        ))

    # Overlaps

    def test_a_change_of_high_risk_does_not_merge_itself_beside_another_one(self):
        """Nobody is asked about that. The PR is opened with a warning, and does not land before somebody has looked."""
        self.approve_head(high_risk=True)
        self.forge(open_prs=self.OTHERS)
        words = (*self.words, "--risk", "high")
        err = self.refused("pr_overlap", *words, "--auto-merge").err
        self.assertIn("#55 (src/app.py); #57 (src/app.py)", err)
        self.assertIn("ship it without --auto-merge", err)
        self.refused("pr_overlap", *words, "--auto-merge", "--plan")
        for gone in (("--waive-overlap", sup.REASON), ("--overlap-pr", "55")):
            with self.subTest(gone):
                self.assertEqual(self.refused("usage", *words, *gone).code, 64)
        plan = self.planned(*words)
        self.assertEqual((plan["overlap_waived"], [other["pr"] for other in plan["overlaps"]]), (False, [55, 57]))
        ran = self.shipped(*words, "--expect-plan", plan["plan_digest"], "--json")
        self.assertIn("warning: high change overlaps open PR(s): #55 (src/app.py); #57 (src/app.py)", ran.err)
        self.assertEqual((ran.result()["overlap_waived"], ran.result()["overlap_count"]), (False, 2))

    def test_high_risk_auto_merge_rechecks_overlaps_after_push(self):
        self.approve_head(high_risk=True)
        self.forge(open_prs=[])
        repo, store, settings, req, inner = self.call(risk="high", title="T", body="b", auto_merge=True)
        plan_calls = [0]

        class RacingForge:
            def __init__(self, wrapped):
                self._inner = wrapped
                self.capabilities = wrapped.capabilities
                self.auto_enabled = False

            def __getattr__(self, name):
                return getattr(self._inner, name)

            def list_open_prs_with_files(self, *args, **kwargs):
                plan_calls[0] += 1
                if plan_calls[0] == 1:
                    return []
                return [forge.OpenPrFiles(number=88, head="feat/other", head_sha="a" * 40, files=("src/app.py",), truncated=False)]

            def enable_auto_merge(self, *args, **kwargs):
                self.auto_enabled = True
                return self._inner.enable_auto_merge(*args, **kwargs)

        adapter = RacingForge(inner)
        with self.assertRaises(ship.DeliveryError) as caught:
            ship.execute_plan(repo, store, settings, req, adapter=adapter)
        self.assertEqual(caught.exception.code, "pr_state_invalid")
        self.assertIsNotNone(caught.exception.receipt)
        self.assertFalse(adapter.auto_enabled)
        self.assertEqual(plan_calls[0], 2)
        shipped = outcome.load_delivery(store).of("shipped")[-1]["body"]
        self.assertEqual((shipped["merge_mode"], shipped["overlap_count"]), ("auto_merge_failed", 1))

    # What it learns afterwards

    def test_whatever_happens_in_the_sync_the_pr_is_shipped(self):
        """Also when it takes for ever. Nothing of it is left over then: neither the timer nor what it does."""
        def slow(*_):
            try:
                time.sleep(30)
            except Exception:  # as somebody on the way might do, who takes it for a failure of one PR
                time.sleep(30)

        def broken(error):
            def sync(*_):
                raise error
            return sync

        for sync, said in ((slow, "no answer within 0 seconds"), (broken(ValueError("a surprise")), "a surprise"), (broken(KeyboardInterrupt()), "KeyboardInterrupt"),
                           (broken(base.SwarmError("backend_missing", "gh CLI not found")), "gh CLI not found")):
            err, began, before = io.StringIO(), time.monotonic(), signal.getsignal(signal.SIGALRM)
            with self.subTest(said), mock.patch.object(outcome, "sync_outcomes", sync), mock.patch.object(ship, "SYNC_SECONDS", 0.2), \
                    contextlib.redirect_stderr(err):
                body, path = ship.execute_plan(*self.call(title="T", body="b"))
            self.assertLess(time.monotonic() - began, 20)
            self.assertEqual((body["pr_number"], os.path.basename(path)), (42, outcome._file_name(self.deliveries()[-1])))
            self.assertIn("note: the PR is shipped, but its outcome sync is not complete (%s)" % said, err.getvalue())
            self.assertEqual((signal.getsignal(signal.SIGALRM), signal.getitimer(signal.ITIMER_REAL)), (before, (0.0, 0.0)))
        self.assertEqual(ship.SYNC_SECONDS, 15.0)

    # What a PR says

    def test_the_body_comes_inline_or_from_stdin(self):
        text = "Inline,\n\nwith `signs` & more\n"
        for given, data in ((("--body", text), None), (("--body-file", "-"), text)):
            with self.subTest(given[0]):
                self.forge()
                self.shipped("--title", "T", *given, data=data)
                self.assertEqual([call["body"] for call in self.changes()], [text])
        for given in (("--body-file", "-"), ("--body", text, "--body-file", self.body_file)):
            with self.subTest(given):
                self.assertEqual(self.refused("usage", "--title", "T", *given).code, 64)

    def test_a_secret_in_the_body_stays_here(self):
        for given, data in ((("--body", "it is " + FAKE_GH_TOKEN), None), (("--body-file", "-"), "it is " + FAKE_GH_TOKEN)):
            with self.subTest(given[0]):
                ran = self.refused("pre_disclosure_secret", "--title", "T", *given, data=data)
                self.assertIn("<pr-body>", ran.err)
                self.assertNotIn(FAKE_GH_TOKEN, ran.out + ran.err)

    def test_a_single_commit_says_what_its_pr_is_about(self):
        self.revise("Return two\n\nOne was wrong.\n\n    indented\n", amend=True)
        own = "One was wrong.\n\n    indented"
        for given, title, body in (((), "Return two", own), (("--title", "Mine"), "Mine", own), (("--body", "Mine"), "Return two", "Mine")):
            with self.subTest(given):
                self.forge()
                self.shipped(*given)
                (made,) = self.changes()
                self.assertEqual((made["argv"][made["argv"].index("--title") + 1], made["body"]), (title, body))
        self.revise("another", {"README.md": "# Other\n"})
        self.assertIn("requires --title", self.refused("usage").err)
        self.assertIn("requires --body", self.refused("usage", "--title", "T").err)

    def test_what_comes_from_the_commit_is_scanned_as_the_pr_too(self):
        self.revise("Add a token\n\n%s\n" % FAKE_GH_TOKEN, amend=True)
        self.assertIn("<pr-body>", self.refused("pre_disclosure_secret").err)

    def test_an_open_pr_keeps_its_words(self):
        self.forge(existing={
            "number": 42, "state": "OPEN", "headRefName": "feat/x", "baseRefName": "main", "headRefOid": self.head,
            "isCrossRepository": False, "autoMergeRequest": None, "url": "https://github.com/org/app/pull/42", "mergedAt": None,
        })
        words = ("--title", "New words", "--body", "New words", "--label", "bug")
        plan = self.planned(*words)
        self.assertEqual((plan["pr_action"], plan["title_digest"], plan["body_digest"], plan["labels"]), ("reuse", None, None, []))
        self.assertRegex(plan["warnings"][0], "PR #42 .* stay as they are")
        for given in (words, self.words, ("--label", "bug")):
            with self.subTest(given):
                ran = self.shipped(*given, "--json")
                self.assertEqual((ran.result()["pr_action"], ran.result()["pr_number"], self.changes()), ("reuse", 42, []))
                self.assertIn(plan["warnings"][0], ran.err)
        self.assertNotIn("stay as they are", self.shipped().err, "nobody has asked for others")
        self.refused("usage", "--update", "42", *words)


if __name__ == "__main__":
    unittest.main()
