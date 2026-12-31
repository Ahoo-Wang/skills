import sys; sys.dont_write_bytecode = True
import json
import os
import shutil
import unittest

from _support import CONFIG, HERE, REASON, REPO_ID, RepoCase, environment, finding

from ahoo_swarm import backends, config, gitio, policy, review
from ahoo_swarm.backends import RunRequest, ViewChange, ViewIndex, claude as _claude  # noqa: F401
from ahoo_swarm.backends.codex_app_server import CodexAppServerBackend, child_env
from ahoo_swarm.receipts import Store

FAKE_CODEX = os.path.join(HERE, "fake_codex.py")
CODEX_REVIEW = ("review", "--author", "gemini", "--backend", "codex")
CLAUDE_REVIEW = ("review", "--author", "gemini", "--backend", "claude")


class CodexCase(RepoCase):
    def fake_codex(self, **scenario):
        folder = os.path.join(self.tmp, "codex-bin")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "codex")
        shutil.copyfile(FAKE_CODEX, path)
        os.chmod(path, 0o755)
        self.put(os.path.join(folder, "scenario.json"), json.dumps(scenario))
        os.environ["PATH"] = folder + os.pathsep + os.environ["PATH"]
        return folder

    def codex_calls(self, folder):
        path = os.path.join(folder, "codex_calls.jsonl")
        if not os.path.exists(path):
            return []
        with open(path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle]

    def grant_codex(self):
        return self.confirmed("consent", "grant", "--backend", "codex")


class CodexBackendUnit(unittest.TestCase):
    def test_roles_and_boundaries(self):
        backend = backends.get("codex")
        self.assertEqual((backend.name, backend.family, backend.roles), ("codex", "openai", ("review",)))
        self.assertEqual((backend.read_evidence, backend.read_boundary), ("shell_heuristic", "machine"))
        claude = backends.get("claude")
        self.assertEqual((claude.roles, claude.read_boundary), (("review",), "snapshot"))

    def test_what_the_rules_say_of_each_backend(self):
        """policy.py is pure and cannot ask them, so this is written down there once more."""
        self.assertEqual(sorted(policy.BACKEND_FAMILY), sorted(backends._backends))
        for name, family in policy.BACKEND_FAMILY.items():
            backend = backends.get(name)
            self.assertEqual((backend.family, backend.read_evidence), (family, policy.DELTA_EVIDENCE[family]), name)

    def test_child_env_scrubs_markers_and_forge_tokens(self):
        with environment(
            CLAUDECODE="1", CLAUDE_CODE_SESSION_ID="s1", CODEX_THREAD_ID="t1", CODEX_SESSION_ID="cs1",
            AI_AGENT="1", ANTIGRAVITY_SECRET="x", GH_TOKEN="ghp_secret", ANTHROPIC_API_KEY="sk-ant-secret",
        ):
            env = child_env(config.Routing("openai:signed-in", {}))
        for forbidden in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "AI_AGENT", "ANTIGRAVITY_SECRET", "GH_TOKEN", "ANTHROPIC_API_KEY"):
            self.assertNotIn(forbidden, env)


class CodexEndToEnd(CodexCase):
    def setUp(self):
        super().setUp()
        self.fake_claude()
        self.settings()

    def test_handshake_isolation_usage_and_env_scrubbing(self):
        folder = self.fake_codex(server_requests=[
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
            "mcpServer/elicitation/request",
            "item/tool/call",
        ])
        self.grant_codex()
        ran = self.ok(
            *CODEX_REVIEW, "--model", "gpt-6.3-astra", "--effort", "xhigh", "--json",
            CLAUDECODE="1", CLAUDE_CODE_SESSION_ID="s1", CODEX_THREAD_ID="t1", CODEX_SESSION_ID="cs1",
            AI_AGENT="1", ANTIGRAVITY_SECRET="x", GH_TOKEN="ghp_secret", ANTHROPIC_API_KEY="sk-ant-secret",
        )
        self.assertEqual(ran.done["outcome"], "approved")
        receipt = self.receipts().of("review")[0]["body"]
        self.assertEqual((receipt["family"], receipt["observed_model"], receipt["observed_effort"]), ("openai", "gpt-6.3-astra", "xhigh"))
        self.assertEqual((receipt["read_evidence"], receipt["read_boundary"], receipt["cleanup"]), ("shell_heuristic", "machine", "confirmed"))
        self.assertEqual(receipt["usage"], {
            "input_tokens": 120, "output_tokens": 45, "cache_read_tokens": 80, "cache_creation_tokens": 10,
            "num_turns": 1, "cost_estimated_from_partial": False,
        })
        self.assertTrue(receipt["observed_reads"])

        calls = self.codex_calls(folder)
        spawn = next(c for c in calls if c["event"] == "spawn")
        self.assertEqual(spawn["argv"], ["app-server", "--stdio", "--forced-login-method", "chatgpt"])
        for forbidden in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "AI_AGENT", "ANTIGRAVITY_SECRET", "GH_TOKEN", "ANTHROPIC_API_KEY"):
            self.assertNotIn(forbidden, spawn["env"])

        recvs = [c["msg"] for c in calls if c["event"] == "recv"]
        for msg in recvs:
            self.assertNotIn("jsonrpc", msg)
        methods = [m.get("method") for m in recvs]
        self.assertEqual(methods, ["initialize", "initialized", "config/read", "thread/start", "turn/start", "thread/unsubscribe"])

        thread_start = next(m for m in recvs if m.get("method") == "thread/start")["params"]
        self.assertEqual((thread_start["sandbox"], thread_start["approvalPolicy"], thread_start["approvalsReviewer"], thread_start["ephemeral"], thread_start["threadSource"]),
                         ("read-only", "never", "user", True, "user"))
        cfg = thread_start["config"]
        self.assertEqual((cfg["features.plugins"], cfg["features.apps"], cfg["web_search"]), (False, False, "disabled"))
        self.assertEqual((cfg["mcp_servers.github.enabled"], cfg["mcp_servers.postgres.enabled"]), (False, False))
        self.assertEqual(cfg["model_reasoning_effort"], "xhigh")

        turn_start = next(m for m in recvs if m.get("method") == "turn/start")["params"]
        self.assertNotIn("$schema", turn_start["outputSchema"])
        self.assertEqual(turn_start["outputSchema"]["title"], "AhooSwarmReport")

        replies = {c["method"]: c["reply"] for c in calls if c["event"] == "server_request_reply"}
        self.assertEqual(replies["item/commandExecution/requestApproval"]["result"], {"decision": "decline"})
        self.assertEqual(replies["item/fileChange/requestApproval"]["result"], {"decision": "decline"})
        self.assertEqual(replies["mcpServer/elicitation/request"]["result"], {"action": "decline", "content": None})
        self.assertEqual(replies["item/tool/call"]["result"]["success"], False)

    def test_doctor_live_sees_the_routing_conflict_that_a_review_would_run_into(self):
        proxy = "https://proxy.example.com/v1"
        for scenario, said in (
            ({"config_provider": "corp-proxy"}, "codex model_provider is corp-proxy, not openai"),
            ({"openai_base_url": proxy}, "codex openai_base_url overrides the OpenAI endpoint"),
            ({"empty_config_read": True}, "config/read did not return a config object"),
            ({"config_read_error": True}, "codex app-server did not answer config/read"),
        ):
            folder = self.fake_codex(**scenario)
            ran = self.ok("doctor", "--live", "--json")
            codex = ran.result()["codex"]
            self.assertEqual((codex["available"], codex["reason_code"], codex["status"], codex["routing_error"]),
                             (False, "routing_conflict", "routing_conflict: " + said, said))
            self.assertEqual((codex["rate_limits"]["primary"]["usedPercent"], codex["models"]), (24, ["gpt-6.3-astra", "gpt-6.3-mini"]))
            self.assertNotIn(proxy, ran.out + ran.err)
        # It asks as a review does, and in a directory of its own.
        asked = [c["msg"] for c in self.codex_calls(folder) if c["event"] == "recv"][-6:]
        self.assertEqual([(m.get("id"), m["method"]) for m in asked], [
            (1, "initialize"), (None, "initialized"), (2, "config/read"), (3, "model/list"), (4, "account/read"), (5, "account/rateLimits/read")])
        self.assertIn("ahoo-swarm-doctor-codex-", asked[2]["params"]["cwd"])
        # Without --live nobody asks the server, so nothing is said about it.
        self.assertNotIn("reason_code", self.ok("doctor", "--json").result()["codex"])

    def test_doctor_live_probes_models_limits_and_redacts_pii(self):
        self.fake_codex()
        ran = self.ok("doctor", "--live", "--json")
        codex = ran.result()["codex"]
        self.assertFalse({"routing_error", "reason_code", "status"} & set(codex))
        self.assertEqual((codex["version"], codex["available"], codex["sandbox"], codex["read_boundary"]), ("0.180.0", True, "works", "machine"))
        self.assertEqual(codex["models"], ["gpt-6.3-astra", "gpt-6.3-mini"])
        self.assertEqual(codex["account"], {"type": "chatgpt", "planType": "plus", "requiresOpenaiAuth": True})
        self.assertEqual(codex["rate_limits"]["primary"]["usedPercent"], 24)
        for hidden in ("person@example.com", "user-secret-123", "SecretWS"):
            self.assertNotIn(hidden, ran.out + ran.err)

    def test_doctor_gracefully_optional_when_codex_missing_or_sandbox_fails(self):
        # Missing codex binary on PATH: doctor still succeeds if claude works
        claude_only = os.path.join(self.tmp, "bin")
        ran = self.ok("doctor", "--json", PATH=claude_only + os.pathsep + "/usr/bin:/bin")
        self.assertFalse(ran.result()["codex"]["available"])
        # Sandbox fails: doctor reports sandbox=fails and available=False without failing doctor,
        # while explicit review --backend codex refuses with isolation_violation!
        self.fake_codex(sandbox_fail=True)
        self.grant_codex()
        facts = self.ok("doctor", "--json").result()["codex"]
        self.assertEqual((facts["sandbox"], facts["available"]), ("fails", False))
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "isolation_violation")

    def test_isolation_violations(self):
        for flag in ("mcp_tool_call", "file_change", "web_search"):
            self.fake_codex(**{flag: True})
            self.grant_codex()
            ran = self.ok(*CODEX_REVIEW, code=70)
            self.assertEqual(ran.error, "isolation_violation", flag)
        self.fake_codex(returned_sandbox={"type": "dangerFullAccess"})
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "isolation_violation")
        self.fake_codex(returned_approval="on-request")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "isolation_violation")

    def test_usage_limit_exceeded_is_retryable_rate_limited_no_fallback(self):
        self.fake_codex(turn_error={"message": "request denied", "codexErrorInfo": "usageLimitExceeded"})
        self.grant_codex()
        ran = self.ok(*CODEX_REVIEW, code=69)
        self.assertEqual((ran.error, ran.done["outcome"], ran.done["retryable"]), ("rate_limited", "failed", True))
        self.assertEqual(self.receipts().of("review")[-1]["body"]["reasons"], ["rate_limited"])

    def test_max_usd_refused_upfront_before_admission(self):
        folder = self.fake_codex()
        self.grant_codex()
        ran = self.ok(*CODEX_REVIEW, "--max-usd", "5", code=64)
        self.assertEqual(ran.error, "usage")
        self.assertEqual(self.receipts().of("started"), [])
        self.assertEqual(self.codex_calls(folder), [])

    def test_output_secret_scan_discards_report_before_receipt(self):
        secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        # Include newline immediately before token so JSON-escaped \nghp_... tests decoded-field scanning too!
        self.fake_codex(summary="leaked token\n" + secret)
        self.grant_codex()
        ran = self.ok(*CODEX_REVIEW, code=70)
        self.assertEqual(ran.error, "isolation_violation")
        self.assertNotIn(secret, ran.out + ran.err)
        receipt = self.receipts().of("review")[-1]["body"]
        self.assertIsNone(receipt["report"])
        with open(receipt["log_path"], encoding="utf-8") as handle:
            self.assertNotIn(secret, handle.read())
        # Failed turn error message carrying a secret must also be redacted from stderr
        self.fake_codex(turn_error={"message": "failed with " + secret, "codexErrorInfo": "other"})
        ran2 = self.ok(*CODEX_REVIEW, code=69)
        self.assertNotIn(secret, ran2.out + ran2.err)

    def test_rerouted_model_causes_model_mismatch(self):
        self.fake_codex(reroute_to="gpt-6.3-safe-fallback")
        self.grant_codex()
        ran = self.ok(*CODEX_REVIEW, "--model", "gpt-6.3-astra", code=70)
        self.assertEqual(ran.error, "model_mismatch")
        self.assertEqual(self.receipts().of("review")[-1]["body"]["observed_model"], "gpt-6.3-safe-fallback")

    def test_explicit_consent_required_and_high_risk_second_family(self):
        self.fake_codex()
        self.trust()  # trusted_repo_roots covers claude, NOT codex (read_boundary: machine)!
        self.assertEqual(self.ok(*CODEX_REVIEW, code=78).error, "consent_required")
        self.grant_codex()
        # High-risk change: codex alone cannot satisfy first_votes (requires tool_exact),
        # but Claude + Codex satisfy first_votes + second_votes!
        self.commit("ci", {".github/workflows/ci.yml": "name: ci\n"})
        self.on_target({".ahoo-swarm.json": json.dumps({"schema_version": 1, "gates": {"unit": {"argv": ["true"]}}})})
        self.ok("gate", "--id", "unit", "--merged")
        self.ok(*CODEX_REVIEW)
        holds = [h["code"] for h in self.ok("verify", "--json", code=20).result()["holds"]]
        self.assertIn("review_missing", holds)
        self.assertNotIn("second_family_missing", holds)
        self.ok("review", "--author", "gemini", "--backend", "claude")
        self.ok("verify", code=0)

    def test_codex_disabled_in_config_refused(self):
        cfg = json.loads(json.dumps(CONFIG))
        cfg["backends"]["codex"] = {"enabled": False, "mode": "signed-in", "attended": True}
        self.settings(cfg)
        self.fake_codex()
        self.assertEqual(self.ok("doctor", "--json").result()["codex"]["status"], "disabled")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=22).error, "independent_reviewer_unavailable")

    def test_codex_explicit_trusted_repo_roots(self):
        cfg = json.loads(json.dumps(CONFIG))
        cfg["backends"]["codex"] = {"enabled": True, "mode": "signed-in", "attended": True, "trusted_repo_roots": [self.repo]}
        self.settings(cfg)
        self.fake_codex()
        facts = self.ok("doctor", "--json").result()
        self.assertEqual((facts["codex"]["consent"], facts["codex"]["consent_status"]), (
            "given", {"allowed": True, "state": "trusted", "source": "config", "destination": "openai:signed-in"}))
        self.assertEqual(facts["consent_status"], {"allowed": False, "state": "missing", "source": "none", "destination": "anthropic:signed-in"})
        self.assertEqual(self.ok(*CODEX_REVIEW).done["outcome"], "approved")
        self.ok("verify", code=0)
        # A revocation overrules the settings, also for the approval that is there already, until the next grant.
        self.confirmed("consent", "revoke", "--backend", "codex")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=78).error, "consent_required")
        self.assertEqual(self.ok("verify", code=20).error, "review_missing")
        codex = self.ok("doctor", "--json").result()["codex"]
        self.assertIn("not given", codex["consent"])
        self.assertEqual(codex["consent_status"], {"allowed": False, "state": "revoked", "source": "none", "destination": "openai:signed-in"})
        self.grant_codex()
        self.ok("verify", code=0)

    def test_codex_is_trusted_for_single_repositories_only(self):
        """It can read outside of the snapshot, so a directory full of repositories is no answer to where it may go."""
        cfg = json.loads(json.dumps(CONFIG))
        cfg["trusted_repo_roots"] = [self.tmp + "/**"]
        cfg["backends"]["codex"] = {"enabled": True, "mode": "signed-in", "attended": True, "trusted_repo_roots": [self.tmp + "/**"]}
        self.settings(cfg)
        self.fake_codex()
        self.assertEqual(self.ok(*CODEX_REVIEW, code=78).error, "consent_required")
        self.assertIn("not granted", self.ok("consent", "status", "--backend", "codex").out)
        self.assertEqual(self.ok("review", "--author", "gemini").done["outcome"], "approved")

    def test_structured_codex_error_info_and_lone_surrogate(self):
        self.grant_codex()
        self.fake_codex(turn_error={"message": "stream disconnected", "codexErrorInfo": {"responseStreamDisconnected": {"httpStatusCode": 502}}})
        ran = self.ok(*CODEX_REVIEW, code=69)
        self.assertEqual((ran.error, ran.done["retryable"]), ("api_error", True))
        self.fake_codex(turn_error={"message": "busy", "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 429}}})
        ran = self.ok(*CODEX_REVIEW, code=69)
        self.assertEqual((ran.error, ran.done["retryable"]), ("rate_limited", True))
        # Lone high surrogate in final agentMessage must not crash _extract_report
        self.fake_codex(raw_output='{"bad":"\ud800"}')
        ran = self.ok(*CODEX_REVIEW, code=70)
        self.assertEqual(ran.error, "schema_invalid")

    def test_slow_eof_exit_and_unsubscribe_error_preserve_review_and_findings(self):
        self.grant_codex()
        self.fake_codex(sleep_after_eof=2.5)
        self.assertEqual(self.ok(*CODEX_REVIEW).done["outcome"], "approved")
        self.fake_codex(unsubscribe_error=True, verdict="changes_requested", findings=[finding(file="src/app.py")])
        ran = self.ok(*CODEX_REVIEW, code=10)
        self.assertEqual(ran.done["outcome"], "changes_requested")
        self.assertEqual(len(self.receipts().of("review")[-1]["body"]["finding_index"]), 1)

    def test_non_openai_provider_refused_with_routing_conflict(self):
        self.grant_codex()
        self.fake_codex(config_provider="corp-proxy")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=78).error, "routing_conflict")
        self.fake_codex(openai_base_url="https://proxy.example.com/v1")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=78).error, "routing_conflict")
        self.fake_codex(empty_config_read=True)
        self.assertEqual(self.ok(*CODEX_REVIEW, code=78).error, "routing_conflict")
        self.fake_codex(model_provider="anthropic", observed_model="claude-opus-5-6")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=78).error, "routing_conflict")
        self.fake_codex(model_provider=None)
        self.assertEqual(self.ok(*CODEX_REVIEW, code=78).error, "routing_conflict")

    # OpenAI under another name, as Codex Desktop writes it into the settings.
    OFFICIAL = {"name": "OpenAI", "base_url": "https://api.openai.com/v1", "wire_api": "responses", "requires_openai_auth": True}

    def test_openai_under_another_name_will_do_for_the_doctor_and_for_a_review(self):
        self.grant_codex()
        own = {"custom": dict(self.OFFICIAL, env_key=None, http_headers={}), "corp": {"base_url": "https://proxy.example.com/v1"}}
        self.fake_codex(config_provider="custom", model_providers=own)
        codex = self.ok("doctor", "--live", "--json").result()["codex"]
        self.assertTrue(codex["available"])
        self.assertNotIn("routing_error", codex)
        self.assertEqual(self.ok(*CODEX_REVIEW).done["outcome"], "approved")

        # What the settings were found to be says nothing about a thread that goes by another provider after all.
        self.fake_codex(config_provider="custom", model_providers=own, model_provider="corp")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=78).error, "routing_conflict")
        # Both refuse the same settings.
        self.fake_codex(config_provider="corp", model_providers=own)
        codex = self.ok("doctor", "--live", "--json").result()["codex"]
        self.assertEqual((codex["available"], codex["routing_error"]), (False, "codex model_provider is corp, not openai"))
        self.assertEqual(self.ok(*CODEX_REVIEW, code=78).error, "routing_conflict")

    def test_which_provider_is_openai_itself(self):
        from ahoo_swarm.backends import codex_app_server
        detours = ("model_catalog_url", "usage_url", "env_key", "experimental_bearer_token", "auth", "gateway_oauth", "aws", "project_id",
                   "location", "credential_file", "query_params", "http_headers", "env_http_headers")
        refused = "codex model_provider is custom, not openai"

        def wrong(providers, **more):
            return codex_app_server._config_routing_error({"config": dict({"model_provider": " custom ", "model_providers": providers}, **more)})

        for change in ({}, {"base_url": None}, {"base_url": "https://api.openai.com/v1/"}, dict.fromkeys(detours), dict.fromkeys(detours, "")):
            self.assertIsNone(wrong({"custom": dict(self.OFFICIAL, **change)}), change)
        for change in (*({key: "x"} for key in detours), {"http_headers": {"x-a": "b"}}, {"base_url": "https://proxy.example.com/v1"},
                       {"requires_openai_auth": False}, {"requires_openai_auth": None}, {"requires_openai_auth": "true"}):
            self.assertEqual(wrong({"custom": dict(self.OFFICIAL, **change)}), refused, change)
        for providers in (None, [], {}, {"custom": None}, {"custom": "openai"}, {"other": self.OFFICIAL}):
            self.assertEqual(wrong(providers), refused, providers)
        self.assertIn("chatgpt_base_url", wrong({"custom": self.OFFICIAL}, chatgpt_base_url="https://proxy.example.com/backend-api"))

    def test_a_provider_that_changes_during_the_run(self):
        from ahoo_swarm.backends import codex_app_server
        stream = codex_app_server._CodexStream(codex_app_server.ViewIndex(root=self.tmp, token="tok", changed=(), prior_uids=()))
        stream.add(json.dumps({"id": 2, "result": {"config": {"model_provider": "custom", "model_providers": {"custom": self.OFFICIAL}}}}).encode())
        for name, expected in (("custom", []), ("openai", []), ("corp", ["codex modelProvider changed to corp"])):
            stream.add(json.dumps({"method": "thread/settings/updated", "params": {"threadSettings": {"modelProvider": name}}}).encode())
            self.assertEqual(stream.routing_errors, expected, name)

    def test_coverage_requires_successful_read_not_unrelated_or_failed_command(self):
        self.grant_codex()
        self.fake_codex(unrelated_command_only=True)
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "unread_files")
        self.fake_codex(partial_or_search_cmd="head -n 1 diffs/0001.patch")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "unread_files")
        self.fake_codex(partial_or_search_cmd="grep -F diffs/0001.patch index.json")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "unread_files")
        self.fake_codex(cmd_exit=1)
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "unread_files")
        self.fake_codex(glob_command=True)
        self.assertEqual(self.ok(*CODEX_REVIEW).done["outcome"], "approved")

    def test_commentary_phase_login_mismatch_api_mode_and_consent_status(self):
        self.grant_codex()
        self.fake_codex(message_phase="commentary")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "no_result")
        # API-key login does not satisfy signed-in ChatGPT mode
        self.fake_codex(login_text="Logged in using an API key")
        self.assertFalse(self.ok("doctor", "--json").result()["codex"]["available"])
        self.assertEqual(self.ok(*CODEX_REVIEW, code=78).error, "auth_required")
        # mode=api uses --forced-login-method api + OPENAI_API_KEY and consent status reflects trusted_repo_roots
        cfg = json.loads(json.dumps(CONFIG))
        cfg["backends"]["codex"] = {"enabled": True, "mode": "api", "trusted_repo_roots": [self.repo]}
        self.settings(cfg)
        folder = self.fake_codex(logged_in=False)
        self.assertIn("via trusted_repo_roots", self.ok("consent", "status", "--backend", "codex").out)
        ran = self.ok(*CODEX_REVIEW, OPENAI_API_KEY="sk-test-key")
        self.assertEqual(ran.done["outcome"], "approved")
        spawn = [c for c in self.codex_calls(folder) if c["event"] == "spawn"][-1]
        self.assertEqual(spawn["argv"], ["app-server", "--stdio", "--forced-login-method", "api"])

    def test_foreign_thread_notification_and_startup_crash_and_stalled_write(self):
        self.grant_codex()
        self.fake_codex(verdict="changes_requested", findings=[finding(file="src/app.py")], foreign_thread_approved=True)
        self.assertEqual(self.ok(*CODEX_REVIEW, code=10).done["outcome"], "changes_requested")
        self.fake_codex(crash_on_start=1)
        self.assertNotEqual(self.ok(*CODEX_REVIEW, code=70).error, "isolation_violation")
        # Stalled stdin reader with large prompt > pipe buffer must time out cleanly, never hang
        self.fake_codex(stall_after_thread_start=30)
        big = self.put("big-prompt.md", "x" * 400000)
        ran = self.ok(*CODEX_REVIEW, "--prompt", big, code=124, AHOO_SWARM_TEST_TIMEOUT="2")
        self.assertEqual(ran.error, "timeout")

    def test_doctor_host_disabled_with_codex_enabled_message(self):
        cfg = json.loads(json.dumps(CONFIG))
        cfg["host"] = {"enabled": False, "family": "gemini"}
        cfg["backends"]["codex"] = {"enabled": True, "mode": "signed-in", "attended": True}
        self.settings(cfg)
        self.fake_codex()
        self.assertIn("codex is enabled", self.ok("doctor", "--json").result()["host"])

    def test_official_default_chatgpt_and_openai_urls_allowed_while_proxy_refused(self):
        from ahoo_swarm.backends import codex_app_server
        self.assertIsNone(codex_app_server._config_routing_error({"config": {"chatgpt_base_url": "https://chatgpt.com/backend-api/"}}))
        self.assertIsNone(codex_app_server._config_routing_error({"config": {"openai_base_url": "https://api.openai.com/v1"}}))
        self.assertIsNotNone(codex_app_server._config_routing_error({"config": {"chatgpt_base_url": "https://proxy.example.com/backend-api/"}}))
        self.assertIsNotNone(codex_app_server._config_routing_error({"config": {"openai_base_url": "https://proxy.example.com/v1"}}))

    def test_piped_reads_missing_sandbox_and_nfd_known_paths(self):
        from ahoo_swarm.backends import codex_app_server
        self.grant_codex()
        # Piped partial reads must NEVER count as whole reads (shell path AND commandActions path).
        self.fake_codex(partial_or_search_cmd="nl -ba diffs/0001.patch | sed -n '1,200p'", piped_command_action=True)
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "unread_files")
        self.fake_codex(partial_or_search_cmd="cat diffs/0001.patch | head -5")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "unread_files")
        self.fake_codex(partial_or_search_cmd="cat diffs/0001.patch > /tmp/out.txt")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "unread_files")

        # Omitting `sandbox` in thread/start (id=3) must classify as isolation_violation/routing_conflict, never retryable no_result.
        self.fake_codex(omit_sandbox=True, model_provider="anthropic")
        bad = self.ok(*CODEX_REVIEW, code=78)
        self.assertEqual(bad.error, "routing_conflict")
        self.assertFalse(bad.done["retryable"])
        self.fake_codex(omit_sandbox=True)
        bad_iso = self.ok(*CODEX_REVIEW, code=70)
        self.assertEqual(bad_iso.error, "isolation_violation")
        self.assertFalse(bad_iso.done["retryable"])

        # NFD filename in view matches NFC normalized shell token.
        nfd = "cafe\u0301.txt"
        idx = codex_app_server.ViewIndex(
            root=self.tmp, token="tok",
            changed=(codex_app_server.backends.ViewChange(path=nfd, status="M", patch="diffs/0001.patch", patch_lines=5, head_lines=1, base_lines=1, reason=None, mode_changed=False),),
            prior_uids=(),
        )
        stream = codex_app_server._CodexStream(idx)
        found = codex_app_server._shell_reads("cat files/caf\u00e9.txt", self.tmp, self.tmp, stream.known_paths)
        self.assertEqual(found, {"files/caf\u00e9.txt"})

        # Newline separation, grouped pipes, and bat line ranges: partial reads must never count as whole!
        known2 = ("diffs/0001.patch", "diffs/0002.patch")
        self.assertEqual(
            codex_app_server._shell_reads("cat diffs/0001.patch\nsed -n '1,200p' diffs/0002.patch", self.tmp, self.tmp, known2),
            {"diffs/0001.patch"},
        )
        self.assertEqual(
            codex_app_server._shell_reads("pwd\ncat diffs/0001.patch", self.tmp, self.tmp, known2),
            {"diffs/0001.patch"},
        )
        self.assertEqual(
            codex_app_server._shell_reads("{ cat diffs/0001.patch; cat diffs/0002.patch; } | head -5", self.tmp, self.tmp, known2),
            set(),
        )
        self.assertEqual(
            codex_app_server._shell_reads("bat -r 1:50 diffs/0001.patch", self.tmp, self.tmp, known2),
            set(),
        )
        # Multi-line punctuation merging (`|\n`, `\n\n`, `;\n`, `&&\n`), `>&`, and `batcat -r`:
        self.assertEqual(
            codex_app_server._shell_reads("nl -ba diffs/0001.patch |\nsed -n '1,200p'", self.tmp, self.tmp, known2),
            set(),
        )
        self.assertEqual(
            codex_app_server._shell_reads("cat diffs/0001.patch\n\nsed -n '1,200p' diffs/0002.patch", self.tmp, self.tmp, known2),
            {"diffs/0001.patch"},
        )
        self.assertEqual(
            codex_app_server._shell_reads("cat diffs/0001.patch;\nsed -n '1,200p' diffs/0002.patch", self.tmp, self.tmp, known2),
            {"diffs/0001.patch"},
        )
        self.assertEqual(
            codex_app_server._shell_reads("cat diffs/0001.patch &&\nsed -n '1,200p' diffs/0002.patch", self.tmp, self.tmp, known2),
            {"diffs/0001.patch"},
        )
        self.assertEqual(
            codex_app_server._shell_reads("cat diffs/0001.patch >&2", self.tmp, self.tmp, known2),
            set(),
        )
        self.assertEqual(
            codex_app_server._shell_reads("batcat -r 1:50 diffs/0001.patch", self.tmp, self.tmp, known2),
            set(),
        )

    def test_v11_bat_removed_command_actions_allowlisted_and_hash_comments_fixed(self):
        from ahoo_swarm import review
        from ahoo_swarm.backends import codex_app_server
        known2 = ("diffs/0001.patch", "diffs/0002.patch")
        # bat/batcat are no longer allowlisted whole-read commands, even without -r.
        self.assertEqual(codex_app_server._shell_reads("bat diffs/0001.patch", self.tmp, self.tmp, known2), set())
        self.assertEqual(codex_app_server._shell_reads("batcat diffs/0001.patch", self.tmp, self.tmp, known2), set())
        self.assertNotIn("bat", review._prompt(review.Order(authors=["gemini"], backend="codex")))

        # Hash comments must not swallow newlines or hide unsafe shell operators.
        self.assertEqual(
            codex_app_server._shell_reads("# read patch\ncat diffs/0001.patch", self.tmp, self.tmp, known2),
            {"diffs/0001.patch"},
        )
        self.assertEqual(
            codex_app_server._shell_reads("cat diffs/0001.patch # whole read\ncat diffs/0002.patch", self.tmp, self.tmp, known2),
            {"diffs/0001.patch", "diffs/0002.patch"},
        )
        self.assertEqual(
            codex_app_server._shell_reads("cat diffs/0001.patch # | head -5\ncat diffs/0002.patch", self.tmp, self.tmp, known2),
            set(),
        )
        self.assertEqual(
            codex_app_server._shell_reads("cat diffs/0001.patch # comment\n| head -n 1", self.tmp, self.tmp, known2),
            set(),
        )

        # commandActions read allowlist: only cat/nl (after unwrapping shell) are accepted.
        idx = codex_app_server.ViewIndex(
            root=self.tmp, token="tok",
            changed=(codex_app_server.backends.ViewChange(path="a.py", status="M", patch="diffs/0001.patch", patch_lines=5, head_lines=1, base_lines=1, reason=None, mode_changed=False),),
            prior_uids=(),
        )
        stream = codex_app_server._CodexStream(idx)
        target = os.path.join(self.tmp, "diffs/0001.patch")
        for bad_cmd in ("bat diffs/0001.patch", "python3 -c 'print(1)'", "cut -c 1-10 diffs/0001.patch", "bash -lc 'head -n 5 diffs/0001.patch'", ""):
            self.assertIsNone(stream._action_read_path({"type": "read", "command": bad_cmd, "path": target}), bad_cmd)
        for good_cmd in ("cat diffs/0001.patch", "nl -ba diffs/0001.patch", "bash -lc 'cat diffs/0001.patch'"):
            self.assertEqual(stream._action_read_path({"type": "read", "command": good_cmd, "path": target}), "diffs/0001.patch", good_cmd)


class CodexDelta(CodexCase):
    """On high risk a delta run of Codex does for its next blind one, as long as little has changed since the last of these."""

    base_files = dict(RepoCase.base_files, **{".ahoo-swarm.json": '{"schema_version":1,"gates":{"unit":{"argv":["true"]}}}'})
    change = {".github/workflows/ci.yml": "on: push\n", "src/app.py": "def one():\n    return 2\n"}
    fix = {"src/app.py": "def one():\n    return 3\n"}  # two production lines
    FOUND = {"verdict": "changes_requested", "findings": [finding(file="src/app.py")]}

    def setUp(self):
        super().setUp()
        self.trust()
        self.fake_claude()
        self.fake_codex()
        self.grant_codex()

    def last(self):
        return self.receipts().of("review")[-1]

    def note(self, slot, delta, anchor):
        return "\nnote:   %s: delta run %s, 2 production lines after the blind review %s\n" % (slot, delta["body"]["run_id"], anchor["id"])

    def settled_by_claude(self):
        """Claude Code finds something and Codex nothing. After the fix a delta run of Claude Code says that it is gone."""
        self.fake_claude(**self.FOUND)
        self.ok(*CLAUDE_REVIEW, code=10)
        self.fake_claude()
        self.ok(*CODEX_REVIEW)
        self.commit("fix", self.fix)
        self.assertEqual(self.ok(*CLAUDE_REVIEW, "--delta").done["outcome"], "approved")
        self.ok("gate")
        return self.receipts().of("review")

    def test_a_delta_run_of_each(self):
        ours, theirs, first = self.settled_by_claude()
        uid = ours["body"]["finding_index"][0]["uid"]
        out = self.ok("verify", code=20).out
        for hold in ("review_missing", "second_family_missing"):
            self.assertIn("\nhold:   %s: " % hold, out)
        self.assertNotIn("open_blocking", out)
        self.assertEqual(self.ok(*CLAUDE_REVIEW, "--delta", code=64).error, "nothing_to_recheck", "that one has given its vote")

        # Nothing is open any more, and Codex is asked about the same finding all the same.
        self.assertEqual(self.ok(*CODEX_REVIEW, "--delta").done["outcome"], "approved")
        second = self.last()
        self.assertEqual((second["body"]["family"], second["body"]["mode"], second["body"]["read_evidence"]), ("openai", "delta", "shell_heuristic"))
        self.assertEqual(self.receipts().of("started")[-1]["body"]["prior_uids"], [uid])
        out = self.ok("verify").out
        self.assertIn("risk:   high", out)
        self.assertIn(self.note("first_vote", first, ours), out)
        self.assertIn(self.note("second_vote", second, theirs), out)
        self.assertEqual(self.ok(*CODEX_REVIEW, "--delta", code=64).error, "nothing_to_recheck")

        # Who takes back the consent takes back this vote as well.
        self.confirmed("consent", "revoke", "--backend", "codex")
        self.assertIn("\nhold:   second_family_missing: ", self.ok("verify", code=20).out)
        self.assertEqual(self.ok(*CODEX_REVIEW, "--delta", code=78).error, "consent_required")

    def test_beside_a_blind_run_of_claude_code(self):
        self.fake_codex(**self.FOUND)
        self.ok(*CODEX_REVIEW, code=10)
        anchor = self.last()
        self.commit("fix", self.fix)
        self.fake_codex()
        self.ok(*CLAUDE_REVIEW)
        self.ok(*CODEX_REVIEW, "--delta")
        delta = self.last()
        self.ok("gate")
        out = self.ok("verify").out
        self.assertIn(self.note("second_vote", delta, anchor), out)
        self.assertNotIn("first_vote: ", out)

    def test_the_second_one_finds_it_open(self):
        """The last word counts, so the work goes on, and both have to say so of the next state."""
        uid = self.settled_by_claude()[0]["body"]["finding_index"][0]["uid"]
        self.fake_codex(settled="open")
        self.assertEqual(self.ok(*CODEX_REVIEW, "--delta", code=10).done["outcome"], "changes_requested")
        self.assertIn("open_blocking: %s" % uid, self.ok("verify", code=20).out)
        self.commit("again", {"src/app.py": "def one():\n    return 4\n"})
        self.fake_codex()
        for review_by in (CLAUDE_REVIEW, CODEX_REVIEW):
            self.assertEqual(self.ok(*review_by, "--delta").done["outcome"], "approved")
        self.ok("gate")
        out = self.ok("verify").out
        for slot in ("first_vote", "second_vote"):
            self.assertIn("\nnote:   %s: delta run " % slot, out)

    def test_one_that_has_not_looked_blindly_has_nothing_to_build_on(self):
        self.fake_claude(**self.FOUND)
        self.ok(*CLAUDE_REVIEW, code=10)
        self.fake_claude()
        self.commit("fix", self.fix)
        self.ok(*CLAUDE_REVIEW, "--delta")
        self.assertEqual(self.ok(*CODEX_REVIEW, "--delta", code=64).error, "nothing_to_recheck")
        self.ok("gate")
        self.ok(*CODEX_REVIEW)
        out = self.ok("verify").out
        self.assertIn("\nnote:   first_vote: delta run ", out, "its blind run is the second vote")
        self.assertNotIn("second_vote: ", out)

    def test_the_lines_are_counted_for_each_of_them(self):
        """And once more when a run is let in: another one may have become the one that counts since the first look."""
        ids = []
        for review_by in (CLAUDE_REVIEW, CODEX_REVIEW):
            self.ok(*review_by)
            ids.append(self.last()["id"])
        self.commit("code", {"src/b.py": "b = 1\n" * 10})
        repo = gitio.open_repo(self.repo)
        place = review.Place(repo, Store(REPO_ID), config.load_user_config(), gitio.load_subject(repo, None))
        place.situation = review.load_situation(place.repo, place.store, place.config, place.subject)
        self.assertEqual(place.situation.delta_spans, {"claude": (ids[0], 10), "openai": (ids[1], 10)})
        self.ok(*CODEX_REVIEW)
        self.assertEqual(place.learn(place.store.load()).delta_spans, {"claude": (ids[0], 10), "openai": (self.last()["id"], 0)})


if __name__ == "__main__":
    unittest.main()
