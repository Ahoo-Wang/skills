import sys; sys.dont_write_bytecode = True
import json
import os
import unittest
from unittest import mock

from _support import CONFIG, TempCase

from ahoo_swarm import base, config, schema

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

    def test_the_settings_are_those_that_claude_code_itself_finds(self):
        """It goes by CLAUDE_CONFIG_DIR, then by the HOME that it is given, and by the home of the account only without both."""
        account, folder, signed_in = os.path.join(self.tmp, "account"), os.path.join(self.tmp, "cfg"), dict(config.CLAUDE, mode="signed-in")
        for name, place in (("cfg", folder), ("home", os.path.join(self.home, ".claude")), ("account", os.path.join(account, ".claude"))):
            self.put(os.path.join(place, "settings.json"), json.dumps({"env": {"WHERE": name}}))
        with mock.patch.object(config, "account_home", return_value=account):
            for env, expected in (
                ({"CLAUDE_CONFIG_DIR": folder, "HOME": self.home}, "cfg"), ({"HOME": self.home}, "home"),
                ({"CLAUDE_CONFIG_DIR": "", "HOME": self.home}, "home"), ({}, "account"), ({"HOME": ""}, "account"),
            ):
                self.assertEqual(config.claude_settings(env), ({"WHERE": expected}, False), env)
            self.assertEqual(config.claude_settings({"HOME": os.path.join(self.tmp, "else")}), ({}, False), "there are none, and no others count")
            self.put(os.path.join(self.home, ".claude", "settings.json"), json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://else.example.com"}}))
            self.assertRaisesCode("routing_conflict", config.route, signed_in, {"HOME": self.home}, True)
            self.assertEqual(config.route(signed_in, {}, True).destination, "anthropic:signed-in")

    def test_a_path_to_the_settings_has_to_be_absolute(self):
        """Another one leads elsewhere from each directory: what is read here would not be what counts where Claude Code runs."""
        account, folder = os.path.join(self.tmp, "account"), os.path.join(self.tmp, "cfg")
        foundry = {"ANTHROPIC_FOUNDRY_RESOURCE": "f"}
        cloud = dict(config.CLAUDE, mode="cloud", cloud_provider="foundry")
        calls = (
            (config.claude_dir, ()), (config.claude_settings, ()), (lambda env: config.route(dict(config.CLAUDE, mode="signed-in"), env, True), ()),
            (lambda env: config.route(cloud, dict(env, **foundry), True), ()), (lambda env: config.destination(cloud, dict(env, **foundry)), ()),
        )
        for env, name in (
            ({"CLAUDE_CONFIG_DIR": "cfg", "HOME": self.home}, "CLAUDE_CONFIG_DIR"), ({"CLAUDE_CONFIG_DIR": "./cfg"}, "CLAUDE_CONFIG_DIR"),
            ({"CLAUDE_CONFIG_DIR": "~/cfg", "HOME": self.home}, "CLAUDE_CONFIG_DIR"), ({"CLAUDE_CONFIG_DIR": " "}, "CLAUDE_CONFIG_DIR"),
            ({"HOME": "home"}, "HOME"), ({"HOME": "~"}, "HOME"), ({"CLAUDE_CONFIG_DIR": "", "HOME": "home"}, "HOME"),
            ({"CLAUDE_CONFIG_DIR": folder, "HOME": "home"}, "HOME"),  # Claude Code keeps more there than its settings
        ):
            for call, given in calls:
                error = self.assertRaisesCode("config_invalid", call, env, *given)
                self.assertEqual(error.exit, 78)
                self.assertIn(name + " has to be an absolute path", str(error), env)
        with mock.patch.object(config, "account_home", return_value=account):
            for env, expected in (
                ({}, os.path.join(account, ".claude")), ({"CLAUDE_CONFIG_DIR": "", "HOME": ""}, os.path.join(account, ".claude")),
                ({"HOME": self.home}, os.path.join(self.home, ".claude")), ({"CLAUDE_CONFIG_DIR": folder}, folder),
                ({"CLAUDE_CONFIG_DIR": folder, "HOME": self.home}, folder),
            ):
                self.assertEqual(config.claude_dir(env), expected, env)

    def test_it_is_refused_before_anything_else_is_asked(self):
        """Not that nobody is there, nor that a key is missing: whoever settles that would only come upon this then."""
        for env in ({"CLAUDE_CONFIG_DIR": "cfg", "CI": "true"}, {"HOME": "home", "ANTHROPIC_AUTH_TOKEN": "t"}):
            for mode in ("signed-in", "api"):
                self.assertRaisesCode("config_invalid", config.route, dict(config.CLAUDE, mode=mode), env, False)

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
        self.assertEqual(config.load_repo_config(None), (None, {}, [], None))
        found = config.load_repo_config(("oid", b'{"schema_version":1,"gates":{"unit":{"argv":["make","test"]}},"high_risk_paths":["db/**"]}'))
        self.assertEqual(found, ("oid", {"unit": {"argv": ["make", "test"], "required_for": "all", "timeout_sec": 1800}}, ["db/**"], None))
        found = config.load_repo_config(("oid", b'{"schema_version":1,"gates":{"unit":{"argv":["make","test"],"merged_argv":["make","merged"]}}}'))
        self.assertEqual(found.gates["unit"]["merged_argv"], ["make", "merged"])
        req = config.load_repo_config((
            "oid", b'{"schema_version":1,"require_architect_for":{"paths":["core/**"],"min_modules":3,"new_module":true}}',
        ))
        self.assertEqual(req.require_architect_for, {"paths": ["core/**"], "min_modules": 3, "new_module": True})
        for text in (
            b"{", b'{"schema_version":1,"gates":{"unit":{"argv":"make test"}}}', b'{"schema_version":1,"gates":{"A b":{"argv":["x"]}}}', b"{}",
            b'{"schema_version":1,"require_architect_for":{"min_modules":1}}',
            b'{"schema_version":1,"require_architect_for":{"extra":true}}',
            b'{"schema_version":1,"require_architect_for":{"paths":"core/**"}}',
        ):
            self.assertRaisesCode("repo_config_invalid", config.load_repo_config, ("oid", text))

    def test_a_trusted_root_is_compared_as_it_really_is(self):
        root = os.path.join(self.tmp, "real")
        os.mkdir(root)
        os.symlink(root, os.path.join(self.tmp, "link"))
        self.assertTrue(config.is_trusted({"trusted_repo_roots": [os.path.join(self.tmp, "link")]}, root))
        self.assertFalse(config.is_trusted({"trusted_repo_roots": [self.tmp]}, root))

    def test_a_directory_in_the_place_of_the_settings(self):
        os.mkdir(os.path.join(self.config, "config.json"))
        self.assertRaisesCode("config_invalid", config.load_user_config)


class Prefixes(TempCase):
    """An entry of trusted_repo_roots like /work/**, which names every repository below a directory."""

    def at(self, *names):
        return os.path.join(self.tmp, *names)

    def trusts(self, entry, *roots, backend="claude"):
        """Whether an entry names a worktree and its repository, given by their places below the directory of the test."""
        settings = {"trusted_repo_roots": [entry], "codex": {"trusted_repo_roots": [entry]}}
        return config.is_trusted(settings, *map(self.at, roots), backend=backend)

    def test_what_lies_below(self):
        for root, expected in (("work/app", True), ("work/team/deep/app", True), ("work", True), ("work2", False), ("work2/app", False), ("else/app", False)):
            self.assertIs(self.trusts(self.at("work", "**"), root, root), expected, root)

    def test_only_two_stars_at_the_end_make_one(self):
        for entry in ("work/", "work", "work/*", "work/**/", "work/**/app", "work**"):
            self.assertFalse(self.trusts(self.at(entry), "work/app", "work/app"), entry)
        self.assertTrue(self.trusts(self.at("work/"), "work", "work"), "that names the one place, as before")

    def test_the_repository_counts_and_not_the_worktree(self):
        below = self.at("work", "**")
        self.assertTrue(self.trusts(below, "else/tree", "work/app"), "a worktree of a repository there")
        self.assertFalse(self.trusts(below, "work/tree", "else/app"), "somebody else's repository with a worktree there")
        self.assertTrue(self.trusts(self.at("work/tree"), "work/tree", "else/app"), "but a worktree can be named by itself")

    def test_links_are_followed(self):
        os.makedirs(self.at("work", "app"))
        os.symlink(self.at("work"), self.at("link"))
        os.makedirs(self.at("else", "app"))
        os.symlink(self.at("else", "app"), self.at("work", "way-out"))
        self.assertTrue(self.trusts(self.at("link", "**"), "work/app", "work/app"))
        self.assertTrue(self.trusts(self.at("work", "**"), "link/app", "link/app"))
        self.assertFalse(self.trusts(self.at("work", "**"), "work/way-out", "work/way-out"))

    def test_codex_takes_none(self):
        self.assertFalse(self.trusts(self.at("work", "**"), "work/app", "work/app", backend="codex"))
        self.assertTrue(self.trusts(self.at("work/app"), "work/app", "work/app", backend="codex"))

    def test_one_that_is_too_wide(self):
        home = base.account_home()
        os.symlink(home, self.at("home-link"))
        os.symlink("/", self.at("root-link"))
        for wide in ("/**", "//**", home + "/**", home + "//**", os.path.join(home, "x", "..") + "/**", os.path.dirname(home) + "/**",
                     self.at("home-link", "**"), self.at("root-link", "**")):
            for entries in ([wide], [self.at("work", "**"), wide]):
                self.settings(dict(CONFIG, trusted_repo_roots=entries))
                for needed in (True, False):
                    self.assertIn(wide, str(self.assertRaisesCode("config_invalid", config.load_user_config, needed)))
            self.assertRaisesCode("config_invalid", config.is_trusted, {"trusted_repo_roots": [wide]}, self.at("work/app"))
        fine = [os.path.join(home, "no-such-place", "**"), self.at("work", "**"), home]
        self.settings(dict(CONFIG, trusted_repo_roots=fine))
        self.assertEqual(config.load_user_config()["trusted_repo_roots"], fine)

    def test_the_last_word_of_the_user_counts_for_more(self):
        app = self.at("work/app")
        named, unnamed = {"trusted_repo_roots": [self.at("work", "**")]}, {"trusted_repo_roots": []}
        for word, settings, expected in (("granted", unnamed, True), (None, unnamed, False), ("revoked", unnamed, False),
                                         ("granted", named, True), (None, named, True), ("revoked", named, False)):
            self.assertIs(config.is_allowed(settings, (app, app), word), expected, (word, settings))
            if expected:
                config.check_consent(settings, (app, app), word, "anthropic:api")
            else:
                error = self.assertRaisesCode("consent_required", config.check_consent, settings, (app, app), word, "anthropic:api")
                self.assertEqual("taken back" in str(error), word == "revoked")
        for word, expected in ((None, True), ("revoked", False)):
            self.assertIs(config.is_allowed({"codex": {"trusted_repo_roots": [app]}}, (app, app), word, "codex"), expected)


if __name__ == "__main__":
    unittest.main()
