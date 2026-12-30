import sys; sys.dont_write_bytecode = True
import json
import os
import unittest

from _support import CONFIG, TempCase

from ahoo_swarm import config, schema

GATEWAY = "https://Gate.example.com:8443/v1"
# One mode each: what it is set to, and an environment that is enough for it.
MODES = {
    "api": ({}, {"ANTHROPIC_API_KEY": "k-1"}),
    "signed-in": ({}, {}),
    "gateway": ({"gateway_base_url": GATEWAY}, {"ANTHROPIC_AUTH_TOKEN": "t-1"}),
    "cloud": ({"cloud_provider": "bedrock"}, {"AWS_REGION": "r-1", "AWS_PROFILE": "p-1"}),
}
CONFLICTS = {
    "api": ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "apiKeyHelper"),
    "signed-in": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_FOUNDRY", "apiKeyHelper"),
    "gateway": ("ANTHROPIC_BASE_URL", "CLAUDE_CODE_USE_BEDROCK", "apiKeyHelper"),
    "cloud": ("CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_BEDROCK_BASE_URL", "apiKeyHelper"),
}


class Route(TempCase):
    def route(self, mode, env=None, terminal=True, settings=None, **claude):
        more, enough = MODES[mode]
        folder = os.path.join(self.home, ".claude")
        if settings is not None:
            self.put(os.path.join(folder, "settings.json"), settings if isinstance(settings, str) else json.dumps(settings))
        env = dict(enough if env is None else env, CLAUDE_CONFIG_DIR=folder)
        return config.route(dict(config.CLAUDE, mode=mode, **dict(more, **claude)), env, terminal)

    def test_where_each_mode_sends_code_and_with_what(self):
        self.assertEqual(self.route("api"), ("anthropic:api", {"ANTHROPIC_API_KEY": "k-1"}))
        self.assertEqual(self.route("signed-in"), ("anthropic:signed-in", {}))
        self.assertEqual(self.route("gateway"), ("gateway:gate.example.com:8443", {"ANTHROPIC_BASE_URL": GATEWAY, "ANTHROPIC_AUTH_TOKEN": "t-1"}))
        self.assertEqual(self.route("cloud"), ("cloud:bedrock", {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "r-1", "AWS_PROFILE": "p-1"}))
        self.assertEqual(self.route("cloud", {"ANTHROPIC_VERTEX_PROJECT_ID": "p", "CLOUD_ML_REGION": "r"}, cloud_provider="vertex").destination, "cloud:vertex")
        self.assertEqual(self.route("cloud", {"ANTHROPIC_FOUNDRY_RESOURCE": "f"}, cloud_provider="foundry").destination, "cloud:foundry:f")

    def foundry(self, settings=None, **env):
        return self.route("cloud", {"ANTHROPIC_FOUNDRY_" + key: value for key, value in env.items()}, cloud_provider="foundry", settings=settings)

    def test_consent_for_a_foundry_is_for_one_server(self):
        """Whoever changes the address changes where the code goes, so the old consent must not do."""
        places = [
            ({"RESOURCE": "Team-One"}, "cloud:foundry:team-one"), ({"RESOURCE": "team-two"}, "cloud:foundry:team-two"),
            ({"BASE_URL": "https://One.example.com/anthropic"}, "cloud:foundry:one.example.com"),
            ({"BASE_URL": "https://one.example.com:8443/"}, "cloud:foundry:one.example.com:8443"),
            ({"BASE_URL": "https://team-one/"}, "cloud:foundry:team-one:443"),
            ({"BASE_URL": "https://else.example.com", "RESOURCE": "team-one"}, "cloud:foundry:else.example.com"),
        ]
        for env, expected in places:
            self.assertEqual(self.foundry(**env).destination, expected)
        self.assertRegex(self.foundry(RESOURCE="t\u00e9am one").destination, r"\Acloud:foundry:[0-9a-f]{16}\Z")
        found = self.foundry(BASE_URL="https://else.example.com", RESOURCE="team-one", API_KEY="k")
        self.assertEqual(found.env, {"CLAUDE_CODE_USE_FOUNDRY": "1", "ANTHROPIC_FOUNDRY_BASE_URL": "https://else.example.com", "ANTHROPIC_FOUNDRY_API_KEY": "k"})
        found = self.foundry(settings={"env": {"ANTHROPIC_FOUNDRY_BASE_URL": "https://set.example.com"}}, RESOURCE="team-one")
        self.assertEqual(found.destination, "cloud:foundry:set.example.com", "the settings of Claude Code count too")

    def test_an_address_of_a_foundry_that_is_refused(self):
        for url in ("https://me:hunter2@one.example.com", "https://me@one.example.com", "http://one.example.com/hunter2", "https://?hunter2", "https://one:hunter2/", "hunter2"):
            error = self.assertRaisesCode("routing_conflict", self.foundry, BASE_URL=url)
            self.assertIn("ANTHROPIC_FOUNDRY_BASE_URL", str(error))
            self.assertNotIn("hunter2", str(error))
        self.assertRaisesCode("auth_required", self.foundry)

    def test_every_destination_goes_into_a_receipt(self):
        wanted = schema.load("receipt.schema.json")["$defs"]["destination"]["pattern"]
        for found in (self.route("api"), self.route("signed-in"), self.route("gateway"), self.route("cloud"), self.foundry(RESOURCE="f"),
                      self.foundry(RESOURCE="t\u00e9am one"), self.foundry(BASE_URL="https://[::1]:8443/"), self.foundry(BASE_URL="https://a_b.example.com")):
            self.assertRegex(found.destination, wanted)

    def test_what_a_mode_cannot_do_without(self):
        for mode, env in (("api", {}), ("gateway", {}), ("cloud", {"AWS_PROFILE": "p"})):
            self.assertRaisesCode("auth_required", self.route, mode, env)

    def test_each_conflict_from_the_environment_and_from_the_settings(self):
        for mode, names in CONFLICTS.items():
            for name in names:
                value = "https://else.example.com/hidden" if "URL" in name else "1"
                cases = [{"settings": {"env": {name: value}}}, {"settings": {}, "env": dict(MODES[mode][1], **{name: value})}]
                if name == "apiKeyHelper":
                    cases = [{"settings": {name: "/bin/hidden"}}]
                for case in cases:
                    error = self.assertRaisesCode("routing_conflict", self.route, mode, **case)
                    self.assertIn(name, str(error))
                    self.assertNotIn("hidden", str(error))

    def test_what_is_no_conflict(self):
        self.route("gateway", dict(MODES["gateway"][1], ANTHROPIC_BASE_URL=GATEWAY + "/"))
        self.route("signed-in", {"CLAUDE_CODE_USE_BEDROCK": "0", "ANTHROPIC_API_KEY": ""})
        self.route("cloud", dict(MODES["cloud"][1], CLAUDE_CODE_USE_BEDROCK="1"))

    def test_the_keys_may_be_in_the_settings(self):
        found = self.route("cloud", {}, settings={"env": {"AWS_REGION": "r-2", "AWS_BEARER_TOKEN_BEDROCK": "b", "OTHER": "x"}})
        self.assertEqual(found.env, {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "r-2", "AWS_BEARER_TOKEN_BEDROCK": "b"})

    def test_settings_that_nobody_can_read_are_no_empty_ones(self):
        self.assertRaisesCode("routing_conflict", self.route, "signed-in", settings="{")

    def test_a_subscription_is_for_somebody_who_is_there(self):
        self.assertRaisesCode("attended_required", self.route, "signed-in", {"CI": "true"}, attended=True)
        self.assertRaisesCode("attended_required", self.route, "signed-in", terminal=False)
        self.route("signed-in", terminal=False, attended=True)
        self.route("signed-in", {"CI": "false"})
        self.route("api", {"ANTHROPIC_API_KEY": "k", "GITHUB_ACTIONS": "true"}, terminal=False)


class Files(TempCase):
    def test_the_settings_with_their_defaults(self):
        self.settings()
        found = config.load_user_config()
        self.assertEqual((found["claude"]["mode"], found["claude"]["max_budget_usd"], found["host"], found["review"]["run_cap"]),
                         ("signed-in", 30, {"enabled": True, "family": "gemini"}, 16))

    def test_the_cap_that_the_user_sets(self):
        for cap, fits in ((1, True), (100, True), (0, False), (101, False)):
            self.settings(dict(CONFIG, review={"run_cap": cap}))
            if fits:
                self.assertEqual(config.load_user_config()["review"]["run_cap"], cap)
            else:
                self.assertRaisesCode("config_invalid", config.load_user_config)

    def test_the_limits_of_a_review(self):
        """A caller may give it more time than the settings, and never less. Only a test may."""
        claude = dict(config.CLAUDE, timeout_sec=600)
        self.assertEqual(config.review_limits(config.CLAUDE, None, {}), (2700, 900))
        for asked, expected in ((None, 600), (600, 600), (601, 601), (14400, 14400)):
            self.assertEqual(config.review_limits(claude, asked, {}), (expected, 900), asked)
        for asked in (0, 1, 599):
            error = self.assertRaisesCode("usage", config.review_limits, claude, asked, {})
            self.assertIn("600 seconds", str(error))
        env = {"AHOO_SWARM_TEST_TIMEOUT": "2", "AHOO_SWARM_TEST_IDLE_TIMEOUT": "1"}
        self.assertEqual(config.review_limits(claude, None, env), (2, 1))
        self.assertEqual(config.review_limits(claude, 700, env), (2, 1))
        self.assertRaisesCode("usage", config.review_limits, claude, 599, env)
        for name in env:
            for value in ("", "0", "-1", "1.5", " 2", "2\n", "x", "\u0662"):
                self.assertIn(name, str(self.assertRaisesCode("usage", config.review_limits, claude, None, {name: value})), repr(value))

    def test_without_any(self):
        error = self.assertRaisesCode("config_missing", config.load_user_config)
        example = json.loads(str(error).partition("for example: ")[2])
        self.settings(example)
        self.assertEqual(config.load_user_config()["claude"]["mode"], "signed-in")
        os.unlink(os.path.join(self.config, "config.json"))
        self.assertIsNone(config.load_user_config(needed=False)["claude"])

    def test_wrong_ones(self):
        for value in ("{", "[]", json.dumps(dict(CONFIG, more=1)), json.dumps(dict(CONFIG, schema_version=2)), '{"schema_version":1,"schema_version":1}'):
            self.put(os.path.join(self.config, "config.json"), value, 0o600)
            self.assertRaisesCode("config_invalid", config.load_user_config)
        for claude in ({"mode": "gateway"}, {"gateway_base_url": GATEWAY}, {"mode": "cloud"}, {"cloud_provider": "vertex"},
                       {"mode": "gateway", "gateway_base_url": "http://g.example"}, {"mode": "gateway", "gateway_base_url": "https://u:p@g.example"}):
            self.settings(**claude)
            self.assertRaisesCode("config_invalid", config.load_user_config)
        for url in ("https://?v=1", "https://#x", "https://", "https:///v1", "https://:8443/", "https://g.example:port/", "https://g.example:0", "https://@g.example",
                    "https://[::1", "HTTPS://g.example"):
            self.settings(mode="gateway", gateway_base_url=url)
            self.assertEqual(self.assertRaisesCode("config_invalid", config.load_user_config).exit, 78, url)
        self.settings(mode="gateway", gateway_base_url="https://g.example/v1?x=a@b")
        config.load_user_config()
        os.chmod(self.settings(), 0o666)
        self.assertRaisesCode("config_invalid", config.load_user_config)

    def test_what_the_target_declares(self):
        self.assertEqual(config.load_repo_config(None), (None, {}, []))
        found = config.load_repo_config(("oid", b'{"schema_version":1,"gates":{"unit":{"argv":["make","test"]}},"high_risk_paths":["db/**"]}'))
        self.assertEqual(found, ("oid", {"unit": {"argv": ["make", "test"], "required_for": "all", "timeout_sec": 1800}}, ["db/**"]))
        found = config.load_repo_config(("oid", b'{"schema_version":1,"gates":{"unit":{"argv":["make","test"],"merged_argv":["make","merged"]}}}'))
        self.assertEqual(found.gates["unit"]["merged_argv"], ["make", "merged"])
        for text in (b"{", b'{"schema_version":1,"gates":{"unit":{"argv":"make test"}}}', b'{"schema_version":1,"gates":{"A b":{"argv":["x"]}}}', b"{}"):
            self.assertRaisesCode("repo_config_invalid", config.load_repo_config, ("oid", text))

    def test_a_trusted_root_is_compared_as_it_really_is(self):
        root = os.path.join(self.tmp, "real")
        os.mkdir(root)
        os.symlink(root, os.path.join(self.tmp, "link"))
        self.assertTrue(config.is_trusted({"trusted_repo_roots": [os.path.join(self.tmp, "link")]}, root))
        self.assertFalse(config.is_trusted({"trusted_repo_roots": [self.tmp]}, root))


if __name__ == "__main__":
    unittest.main()
