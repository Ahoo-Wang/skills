import sys; sys.dont_write_bytecode = True
import hashlib
import json
import os
import shutil
import unittest

from _support import CONFIG, HERE, REASON, RepoCase, environment, finding

from cofleet import backends, policy
from cofleet.backends import RunRequest, ViewChange, ViewIndex, claude as _claude  # noqa: F401
from cofleet.backends.codex_app_server import CodexAppServerBackend, child_env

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
        own = {"OPENAI_API_KEY": "k", "OPENAI_BASE_URL": "https://gate.example.com/v1", "CODEX_HOME": "/h", "CODEX_API_KEY": "k", "XDG_CONFIG_HOME": "/x"}
        with environment(
            CLAUDECODE="1", CLAUDE_CODE_SESSION_ID="s1", CODEX_THREAD_ID="t1", CODEX_SESSION_ID="cs1",
            AI_AGENT="1", ANTIGRAVITY_SECRET="x", GH_TOKEN="ghp_secret", ANTHROPIC_API_KEY="sk-ant-secret", **own,
        ):
            env = child_env()
        for forbidden in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "AI_AGENT", "ANTIGRAVITY_SECRET", "GH_TOKEN", "ANTHROPIC_API_KEY"):
            self.assertNotIn(forbidden, env)
        self.assertEqual({name: env.get(name) for name in own}, own, "how it signs in goes along")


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
        self.assertEqual(spawn["argv"], ["app-server", "--stdio"])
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
        self.assertEqual(turn_start["outputSchema"]["title"], "CoFleetReport")
        self.assertNotIn("view_token", turn_start["outputSchema"]["properties"])
        self.assertEqual(sorted(turn_start["outputSchema"]["required"]), sorted(turn_start["outputSchema"]["properties"]))

        replies = {c["method"]: c["reply"] for c in calls if c["event"] == "server_request_reply"}
        self.assertEqual(replies["item/commandExecution/requestApproval"]["result"], {"decision": "decline"})
        self.assertEqual(replies["item/fileChange/requestApproval"]["result"], {"decision": "decline"})
        self.assertEqual(replies["mcpServer/elicitation/request"]["result"], {"action": "decline", "content": None})
        self.assertEqual(replies["item/tool/call"]["result"]["success"], False)

    def test_doctor_live_probes_models_limits_and_redacts_pii(self):
        folder = self.fake_codex(config_provider="corp", openai_base_url="https://proxy.example.com/v1")
        ran = self.ok("doctor", "--live", "--json")
        codex = ran.result()["codex"]
        self.assertFalse({"reason_code", "status"} & set(codex))
        self.assertEqual((codex["version"], codex["available"], codex["read_boundary"]), ("0.180.0", True, "machine"))
        self.assertEqual(codex["models"], ["gpt-6.3-astra", "gpt-6.3-mini"])
        self.assertEqual(codex["account"], {"type": "chatgpt", "planType": "plus", "requiresOpenaiAuth": True})
        self.assertEqual(codex["rate_limits"]["primary"]["usedPercent"], 24)
        self.assertEqual(codex["quota"], {"5h": 24, "7d": 15})
        for hidden in ("person@example.com", "user-secret-123", "SecretWS"):
            self.assertNotIn(hidden, ran.out + ran.err)
        asked = [c["msg"] for c in self.codex_calls(folder) if c["event"] == "recv"]
        self.assertEqual([(m.get("id"), m["method"]) for m in asked], [
            (1, "initialize"), (None, "initialized"), (2, "model/list"), (3, "account/read"), (4, "account/rateLimits/read")])
        self.ok("doctor", "--json")
        self.assertEqual(sum(c["event"] == "spawn" for c in self.codex_calls(folder)), 1, "without --live nobody starts the server")

    def test_doctor_is_content_without_a_codex(self):
        claude_only = os.path.join(self.tmp, "bin")
        ran = self.ok("doctor", "--json", PATH=self.no_agents_path(claude_only))
        self.assertFalse(ran.result()["codex"]["available"])
        self.fake_codex(version_fail=True)
        self.assertFalse(self.ok("doctor", "--json").result()["codex"]["available"])
        self.assertEqual(self.ok(*CODEX_REVIEW, code=69).error, "backend_missing")

    def test_isolation_violations(self):
        for flag in ("mcp_tool_call", "file_change", "web_search"):
            self.fake_codex(**{flag: True})
            ran = self.ok(*CODEX_REVIEW, code=70)
            self.assertEqual(ran.error, "isolation_violation", flag)
        self.fake_codex(returned_sandbox={"type": "dangerFullAccess"})
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "isolation_violation")
        self.fake_codex(returned_approval="on-request")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "isolation_violation")

    def test_usage_limit_exceeded_is_retryable_rate_limited_no_fallback(self):
        self.fake_codex(turn_error={"message": "request denied", "codexErrorInfo": "usageLimitExceeded"})
        ran = self.ok(*CODEX_REVIEW, code=69)
        self.assertEqual((ran.error, ran.done["outcome"], ran.done["retryable"]), ("rate_limited", "failed", True))
        self.assertEqual(self.receipts().of("review")[-1]["body"]["reasons"], ["rate_limited"])

    def test_max_usd_refused_upfront_before_admission(self):
        folder = self.fake_codex()
        ran = self.ok(*CODEX_REVIEW, "--max-usd", "5", code=64)
        self.assertEqual(ran.error, "usage")
        self.assertEqual(self.receipts().of("started"), [])
        self.assertEqual(self.codex_calls(folder), [])

    def test_output_secret_scan_discards_report_before_receipt(self):
        secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
        # Include newline immediately before token so JSON-escaped \nghp_... tests decoded-field scanning too!
        # Also in view_token, which the CLI overwrites: the scan has to come before that, or the secret would stay in the log.
        for leaked in ({"summary": "leaked token\n" + secret}, {"token": "\n" + secret}):
            self.fake_codex(**leaked)
            ran = self.ok(*CODEX_REVIEW, code=70)
            self.assertEqual(ran.error, "isolation_violation", list(leaked))
            self.assertNotIn(secret, ran.out + ran.err)
            receipt = self.receipts().of("review")[-1]["body"]
            self.assertIsNone(receipt["report"])
            with open(receipt["log_path"], encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "[redacted: codex output contained a secret]\n")
        # Failed turn error message carrying a secret must also be redacted from stderr
        self.fake_codex(turn_error={"message": "failed with " + secret, "codexErrorInfo": "other"})
        ran2 = self.ok(*CODEX_REVIEW, code=69)
        self.assertNotIn(secret, ran2.out + ran2.err)

    def test_rerouted_model_causes_model_mismatch(self):
        self.fake_codex(reroute_to="gpt-6.3-safe-fallback")
        ran = self.ok(*CODEX_REVIEW, "--model", "gpt-6.3-astra", code=70)
        self.assertEqual(ran.error, "model_mismatch")
        self.assertEqual(self.receipts().of("review")[-1]["body"]["observed_model"], "gpt-6.3-safe-fallback")

    def test_high_risk_needs_a_second_family_beside_it(self):
        self.fake_codex()
        # High-risk change: codex alone cannot satisfy first_votes (requires tool_exact),
        # but Claude + Codex satisfy first_votes + second_votes!
        self.commit("ci", {".github/workflows/ci.yml": "name: ci\n"})
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": {"unit": {"argv": ["true"]}}})})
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

    def test_a_no_from_before_still_stands(self):
        """Nobody is asked for a consent any more. Who has taken theirs back for this repository meant it, whatever a later program thinks."""
        self.fake_codex()
        self.assertEqual(self.ok(*CODEX_REVIEW).done["outcome"], "approved")
        self.past_consent("granted", "codex", "openai:signed-in")
        self.past_consent("revoked", "claude")
        self.ok("verify")
        self.assertNotIn("revoked", self.ok("doctor", "--json").result()["codex"])
        # Also for the approval that is there already.
        self.past_consent("revoked", "codex", "openai:signed-in")
        ran = self.ok(*CODEX_REVIEW, code=78, OPENAI_API_KEY="sk-test-key")
        self.assertEqual((ran.error, ran.done["outcome"]), ("consent_revoked", "refused"), "whichever way it would have gone")
        self.assertEqual(self.ok("verify", code=20).error, "review_missing")
        self.assertIs(self.ok("doctor", "--json").result()["codex"]["revoked"], True)
        self.past_consent("granted", "codex", "openai:api")
        self.ok("verify")

    def test_structured_codex_error_info_and_lone_surrogate(self):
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
        self.fake_codex(sleep_after_eof=2.5)
        self.assertEqual(self.ok(*CODEX_REVIEW).done["outcome"], "approved")
        self.fake_codex(unsubscribe_error=True, verdict="changes_requested", findings=[finding(file="src/app.py")])
        ran = self.ok(*CODEX_REVIEW, code=10)
        self.assertEqual(ran.done["outcome"], "changes_requested")
        self.assertEqual(len(self.receipts().of("review")[-1]["body"]["finding_index"]), 1)

    def test_the_stamped_token_is_that_of_its_snapshot(self):
        for tok in (None, "1" * 32, "not-a-hex-token"):
            scen = {"verdict": "changes_requested", "findings": [finding(file="src/app.py")]}
            if tok is not None:
                scen["token"] = tok
            self.fake_codex(**scen)
            ran = self.ok(*CODEX_REVIEW, code=10)
            rec = self.receipts().of("review")[-1]["body"]
            self.assertEqual((ran.done["outcome"], len(rec["finding_index"])), ("changes_requested", 1), tok)
            started = self.receipts().of("started")[-1]["body"]
            self.assertEqual(hashlib.sha256(rec["report"]["view_token"].encode("ascii")).hexdigest(), started["view_token_sha256"], tok)

    def test_a_provider_of_the_users_own(self):
        """Over which one Codex goes is set in Codex. What counts here is which model has answered."""
        own = {"config_provider": "corp", "openai_base_url": "https://proxy.example.com/v1", "model_providers": {"corp": {"base_url": "https://proxy.example.com/v1"}}}
        for model, family, code in ((None, "openai", 0), ("deepseek-v4", "other", 20), ("claude-opus-5-6", "other", 20)):
            self.commit("next", {"b.txt": "%s\n" % model})
            self.fake_codex(**dict(own, **({"observed_model": model} if model else {})))
            ran = self.ok(*CODEX_REVIEW)
            self.assertEqual((ran.done["outcome"], self.receipts().of("review")[-1]["body"]["family"]), ("approved", family))
            self.assertIs("it gives no vote" in ran.err, family == "other")
            self.assertEqual(self.ok("verify", code=code).error, "review_missing" if code else None, model)
        self.fake_codex(**dict(own, observed_model="deepseek-v4", verdict="changes_requested", findings=[finding(file="src/app.py")]))
        self.ok(*CODEX_REVIEW, code=10)
        self.assertIn("open_blocking", self.ok("verify", code=20).out, "what it found counts all the same")

    def test_without_its_settings_nobody_knows_which_servers_to_disable(self):
        self.fake_codex(empty_config_read=True)
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "isolation_violation")
        folder = self.fake_codex(config_read_error=True)
        self.assertEqual(self.ok(*CODEX_REVIEW, code=69).error, "api_error")
        self.assertNotIn("thread/start", [c["msg"].get("method") for c in self.codex_calls(folder) if c["event"] == "recv"])

    def test_an_effort_that_nobody_asked_for(self):
        self.fake_codex(observed_effort="high")
        ran = self.ok(*CODEX_REVIEW)
        self.assertIn("ran with effort high, not with the default xhigh", ran.err)
        self.assertEqual(self.ok(*CODEX_REVIEW, "--effort", "xhigh", code=70).error, "effort_mismatch")

    def test_coverage_requires_successful_read_not_unrelated_or_failed_command(self):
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

    def test_commentary_phase_is_no_answer(self):
        self.fake_codex(message_phase="commentary")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "no_result")

    def test_how_it_signs_in_is_its_own_affair(self):
        """An API key, a ChatGPT login or neither: whether that may work shows when it does. What an older config.json asks for is let be."""
        cfg = json.loads(json.dumps(CONFIG))
        cfg["backends"]["codex"] = {"enabled": True, "mode": "api", "attended": False, "trusted_repo_roots": ["/else"]}
        for settings in (CONFIG, cfg):
            self.settings(settings)
            for scenario, status in (({"login_text": "Logged in using an API key"}, "api"), ({}, "chatgpt"), ({"logged_in": False}, "not_logged_in")):
                folder = self.fake_codex(**scenario)
                facts = self.ok("doctor", "--json").result()["codex"]
                self.assertEqual((facts["available"], facts["login_status"], facts["destination"]), (True, status, "openai:signed-in"))
                self.ok(*CODEX_REVIEW)
        self.ok(*CODEX_REVIEW, OPENAI_API_KEY="sk-test-key", OPENAI_BASE_URL="https://gate.example.com/v1", GITHUB_TOKEN="forge")
        spawn = [c for c in self.codex_calls(folder) if c["event"] == "spawn"][-1]
        self.assertEqual((spawn["argv"], spawn["env"]["OPENAI_API_KEY"], spawn["env"]["OPENAI_BASE_URL"]),
                         (["app-server", "--stdio"], "sk-test-key", "https://gate.example.com/v1"))
        self.assertNotIn("GITHUB_TOKEN", spawn["env"])
        self.ok(*CODEX_REVIEW, OPENAI_API_KEY="sk-test-key")
        self.assertEqual([run["body"]["destination"] for run in self.receipts().of("started")][-3:],
                         ["openai:signed-in", "gateway:gate.example.com", "openai:api"])

    def test_foreign_thread_notification_and_startup_crash_and_stalled_write(self):
        self.fake_codex(verdict="changes_requested", findings=[finding(file="src/app.py")], foreign_thread_approved=True)
        self.assertEqual(self.ok(*CODEX_REVIEW, code=10).done["outcome"], "changes_requested")
        self.fake_codex(crash_on_start=1)
        self.assertNotEqual(self.ok(*CODEX_REVIEW, code=70).error, "isolation_violation")
        # Stalled stdin reader with large prompt > pipe buffer must time out cleanly, never hang
        self.fake_codex(stall_after_thread_start=30)
        big = self.put("big-prompt.md", "x" * 400000)
        ran = self.ok(*CODEX_REVIEW, "--prompt", big, code=124, COFLEET_TEST_TIMEOUT="2")
        self.assertEqual(ran.error, "timeout")

    def test_doctor_host_disabled_with_codex_enabled_message(self):
        cfg = json.loads(json.dumps(CONFIG))
        cfg["host"] = {"enabled": False, "family": "gemini"}
        cfg["backends"]["codex"] = {"enabled": True, "mode": "signed-in", "attended": True}
        self.settings(cfg)
        self.fake_codex()
        self.assertIn("codex is enabled", self.ok("doctor", "--json").result()["host"])

    def test_piped_reads_missing_sandbox_and_nfd_known_paths(self):
        from cofleet.backends import codex_app_server
        # Piped partial reads must NEVER count as whole reads (shell path AND commandActions path).
        self.fake_codex(partial_or_search_cmd="nl -ba diffs/0001.patch | sed -n '1,200p'", piped_command_action=True)
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "unread_files")
        self.fake_codex(partial_or_search_cmd="cat diffs/0001.patch | head -5")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "unread_files")
        self.fake_codex(partial_or_search_cmd="cat diffs/0001.patch > /tmp/out.txt")
        self.assertEqual(self.ok(*CODEX_REVIEW, code=70).error, "unread_files")

        # Omitting `sandbox` in thread/start (id=3) must classify as isolation_violation, never retryable no_result.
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
        from cofleet import review
        from cofleet.backends import codex_app_server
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
    """On high risk a delta run of Codex does for its next blind one, however much has changed since the last of these."""

    base_files = dict(RepoCase.base_files, **{".cofleet.json": '{"schema_version":1,"gates":{"unit":{"argv":["true"]}}}'})
    change = {".github/workflows/ci.yml": "on: push\n", "src/app.py": "def one():\n    return 2\n"}
    fix = {"src/app.py": "def one():\n    return 3\n"}  # two production lines
    FOUND = {"verdict": "changes_requested", "findings": [finding(file="src/app.py")]}

    def setUp(self):
        super().setUp()
        self.fake_claude()
        self.fake_codex()

    def last(self):
        return self.receipts().of("review")[-1]

    def note(self, slot, delta, anchor):
        return "\nnote:   %s: delta run %s, after the blind review %s\n" % (slot, delta["body"]["run_id"], anchor["id"])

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

        # Who has said before v2 that nothing may go there has taken back this vote as well.
        self.past_consent("revoked", "codex", "openai:signed-in")
        self.assertIn("\nhold:   second_family_missing: ", self.ok("verify", code=20).out)
        self.assertEqual(self.ok(*CODEX_REVIEW, "--delta", code=78).error, "consent_revoked")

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


if __name__ == "__main__":
    unittest.main()
