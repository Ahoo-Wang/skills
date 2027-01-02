import sys; sys.dont_write_bytecode = True
import json
import os
import unittest
from unittest import mock

from _support import CONFIG, RepoCase, TempCase, environment

from cofleet import config, gitio, schema

# What files from before v2 say of how a backend signs in, who is there, and where code may go.
OLD = {
    "schema_version": 1, "trusted_repo_roots": ["/work/**"],
    "backends": {
        "claude": {"mode": "gateway", "attended": True, "gateway_base_url": "https://gate.example.com:8443/v1", "max_budget_usd": 7},
        "codex": {"enabled": True, "mode": "signed-in", "attended": True, "trusted_repo_roots": ["/work/app"], "timeout_sec": 3000},
    },
}


class Claude(TempCase):
    """What Claude Code has set for itself, and where it keeps that."""

    def test_the_variables_of_its_settings(self):
        folder = os.path.join(self.tmp, "cfg")
        env = {"CLAUDE_CONFIG_DIR": folder}
        self.assertEqual(config.claude_env(env), {}, "there are none")
        for text, expected in (
            ('{"env": {"ANTHROPIC_BASE_URL": "https://gate.example.com", "ANTHROPIC_AUTH_TOKEN": "t"}}',
             {"ANTHROPIC_BASE_URL": "https://gate.example.com", "ANTHROPIC_AUTH_TOKEN": "t"}),
            ('{"env": {"API_TIMEOUT_MS": 3000, "NONE": null, "LIST": []}, "model": "opus"}', {"API_TIMEOUT_MS": "3000"}),
            ('{"model": "opus"}', {}), ('{"env": []}', {}), ("[]", {}),
        ):
            self.put(os.path.join(folder, "settings.json"), text)
            self.assertEqual(config.claude_env(env), expected, text)

    def test_settings_that_nobody_can_read_are_no_empty_ones(self):
        """They may name a gateway. Without it the code would go to somebody else."""
        path = self.put(os.path.join(self.tmp, "cfg", "settings.json"), "{")
        env = {"CLAUDE_CONFIG_DIR": os.path.dirname(path)}
        self.assertIn(path, str(self.assertRaisesCode("config_invalid", config.claude_env, env)))
        os.unlink(path)
        os.mkdir(path)
        self.assertRaisesCode("config_invalid", config.claude_env, env)

    def test_the_settings_are_those_that_claude_code_itself_finds(self):
        """It goes by CLAUDE_CONFIG_DIR, then by the HOME that it is given, and by the home of the account only without both."""
        account, folder = os.path.join(self.tmp, "account"), os.path.join(self.tmp, "cfg")
        for name, place in (("cfg", folder), ("home", os.path.join(self.home, ".claude")), ("account", os.path.join(account, ".claude"))):
            self.put(os.path.join(place, "settings.json"), json.dumps({"env": {"WHERE": name}}))
        with mock.patch.object(config, "account_home", return_value=account):
            for env, expected in (
                ({"CLAUDE_CONFIG_DIR": folder, "HOME": self.home}, "cfg"), ({"HOME": self.home}, "home"),
                ({"CLAUDE_CONFIG_DIR": "", "HOME": self.home}, "home"), ({}, "account"), ({"HOME": ""}, "account"),
            ):
                self.assertEqual(config.claude_env(env), {"WHERE": expected}, env)
            self.assertEqual(config.claude_env({"HOME": os.path.join(self.tmp, "else")}), {}, "there are none, and no others count")

    def test_a_path_to_the_settings_has_to_be_absolute(self):
        """Another one leads elsewhere from each directory: what is read here would not be what counts where Claude Code runs."""
        account, folder = os.path.join(self.tmp, "account"), os.path.join(self.tmp, "cfg")
        for env, name in (
            ({"CLAUDE_CONFIG_DIR": "cfg", "HOME": self.home}, "CLAUDE_CONFIG_DIR"), ({"CLAUDE_CONFIG_DIR": "./cfg"}, "CLAUDE_CONFIG_DIR"),
            ({"CLAUDE_CONFIG_DIR": "~/cfg", "HOME": self.home}, "CLAUDE_CONFIG_DIR"), ({"CLAUDE_CONFIG_DIR": " "}, "CLAUDE_CONFIG_DIR"),
            ({"HOME": "home"}, "HOME"), ({"HOME": "~"}, "HOME"), ({"CLAUDE_CONFIG_DIR": "", "HOME": "home"}, "HOME"),
            ({"CLAUDE_CONFIG_DIR": folder, "HOME": "home"}, "HOME"),  # Claude Code keeps more there than its settings
        ):
            for call in (config.claude_dir, config.claude_env):
                error = self.assertRaisesCode("config_invalid", call, env)
                self.assertEqual(error.exit, 78)
                self.assertIn(name + " has to be an absolute path", str(error), env)
        with mock.patch.object(config, "account_home", return_value=account):
            for env, expected in (
                ({}, os.path.join(account, ".claude")), ({"CLAUDE_CONFIG_DIR": "", "HOME": ""}, os.path.join(account, ".claude")),
                ({"HOME": self.home}, os.path.join(self.home, ".claude")), ({"CLAUDE_CONFIG_DIR": folder}, folder),
                ({"CLAUDE_CONFIG_DIR": folder, "HOME": self.home}, folder),
            ):
                self.assertEqual(config.claude_dir(env), expected, env)

    def test_what_a_receipt_calls_the_place(self):
        wanted = schema.load("receipt.schema.json")["$defs"]["destination"]["pattern"]
        for backend, env, expected in (
            ("claude", {"ANTHROPIC_API_KEY": "k"}, "anthropic:api"), ("claude", {}, "anthropic:signed-in"), ("claude", {"ANTHROPIC_API_KEY": ""}, "anthropic:signed-in"),
            ("claude", {"ANTHROPIC_BASE_URL": "https://gate.example.com"}, "gateway:gate.example.com"),
            ("claude", {"ANTHROPIC_BASE_URL": "https://user:secret@gate.example.com:8443/v1"}, "gateway:gate.example.com:8443"),
            ("claude", {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}, "anthropic:signed-in"),
            ("claude", {"ANTHROPIC_BASE_URL": "http://llm_gateway:4000"}, "gateway:llm-gateway:4000"),
            ("claude", {"ANTHROPIC_BASE_URL": "http://[::1]:badport"}, "gateway:unknown"),
            ("claude", {"CLAUDE_CODE_USE_BEDROCK": "1"}, "cloud:bedrock"),
            ("claude", {"CLAUDE_CODE_USE_BEDROCK": "on"}, "cloud:bedrock"),
            ("claude", {"CLAUDE_CODE_USE_VERTEX": "true"}, "cloud:vertex"),
            ("claude", {"CLAUDE_CODE_USE_FOUNDRY": "1", "ANTHROPIC_FOUNDRY_RESOURCE": "my-res"}, "cloud:foundry:my-res"),
            ("claude", {"CLAUDE_CODE_USE_FOUNDRY": "1", "ANTHROPIC_FOUNDRY_RESOURCE": "https://alice:s3cr3t@my.foundry.example/api"}, "cloud:foundry:my.foundry.example"),
            ("claude", {"CLAUDE_CODE_USE_FOUNDRY": "1", "ANTHROPIC_FOUNDRY_RESOURCE": "user:pass@bad resource"}, "cloud:foundry"),
            ("claude", {"CLAUDE_CODE_USE_FOUNDRY": "1", "ANTHROPIC_FOUNDRY_RESOURCE": "user:pass@bad resource",
                        "ANTHROPIC_FOUNDRY_BASE_URL": "https://alice:s3cr3t@my.foundry.example/api"}, "cloud:foundry:my.foundry.example"),
            ("claude", {"CLAUDE_CODE_USE_FOUNDRY": "1", "ANTHROPIC_FOUNDRY_RESOURCE": "https://alice:s3c/r3t@my.foundry.example"}, "cloud:foundry"),
            ("claude", {"CLAUDE_CODE_USE_FOUNDRY": "1"}, "cloud:foundry"),
            ("claude", {"OPENAI_API_KEY": "k"}, "anthropic:signed-in"),
            ("codex", {"OPENAI_API_KEY": "k"}, "openai:api"), ("codex", {}, "openai:signed-in"),
            ("codex", {"OPENAI_BASE_URL": "https://proxy.example.com/v1"}, "gateway:proxy.example.com"),
            ("codex", {"OPENAI_BASE_URL": "https://api.openai.com/v1", "OPENAI_API_KEY": "k"}, "openai:api"),
        ):
            self.assertEqual(config.destination_for(backend, env), expected, (backend, env))
            self.assertRegex(expected, wanted)


class Files(TempCase):
    def test_nobody_has_to_set_anything(self):
        found = config.load_user_config()
        self.assertEqual(found["claude"], {"model": None, "effort": "xhigh", "max_budget_usd": None, "timeout_sec": 2700, "effort_chosen": False})
        self.assertEqual(found["codex"], {"enabled": True, "model": None, "effort": "xhigh", "timeout_sec": 2700, "effort_chosen": False})
        self.assertEqual((found["host"], found["review"]["run_cap"], found["gate"]["max_concurrent"], found["host_aliases"]),
                         ({"enabled": True, "family": "gemini"}, 16, 3, {}))
        for nearly_none in ({"schema_version": 1}, {"schema_version": 1, "backends": {}}, {"schema_version": 1, "backends": {"claude": {}}}):
            self.put(os.path.join(self.config, "config.json"), json.dumps(nearly_none), 0o600)
            self.assertEqual(config.load_user_config(), found, nearly_none)
        self.put(os.path.join(self.config, "config.json"), json.dumps({"schema_version": 1, "gate": {"max_concurrent": 4}}), 0o600)
        self.assertEqual(config.load_user_config()["gate"]["max_concurrent"], 4)
        for bad in (0, -1, 33, "2", True):
            self.put(os.path.join(self.config, "config.json"), json.dumps({"schema_version": 1, "gate": {"max_concurrent": bad}}), 0o600)
            self.assertRaisesCode("config_invalid", config.load_user_config)

    def test_what_is_set_counts(self):
        self.settings(dict(CONFIG, host={"enabled": False}, host_aliases={"git-work": "git.example.com"}), model="opus", effort="high", max_budget_usd=5)
        found = config.load_user_config()
        self.assertEqual(found["claude"], {"model": "opus", "effort": "high", "max_budget_usd": 5, "timeout_sec": 60, "effort_chosen": True})
        self.assertEqual((found["host"], found["host_aliases"]), ({"enabled": False, "family": "gemini"}, {"git-work": "git.example.com"}))

    def test_a_file_from_before_v2_is_still_one(self):
        """What it says of signing in, of who is there and of where code may go is let be; the rest of it counts as before."""
        self.put(os.path.join(self.config, "config.json"), json.dumps(OLD), 0o600)
        found = config.load_user_config()
        self.assertEqual((found["claude"]["max_budget_usd"], found["codex"]["timeout_sec"]), (7, 3000))
        self.assertEqual(set(found), {"claude", "codex", "host", "review", "gate", "host_aliases"})
        for backend in ("claude", "codex"):
            self.assertFalse({"mode", "attended", "gateway_base_url", "cloud_provider", "trusted_repo_roots"} & set(found[backend]), backend)
        for claude in ({"mode": "api"}, {"mode": "signed-in", "attended": False}, {"mode": "cloud", "cloud_provider": "bedrock"}):
            self.settings(**claude)
            self.assertEqual(config.load_user_config()["claude"]["timeout_sec"], 60, claude)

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
        env = {"COFLEET_TEST_TIMEOUT": "2", "COFLEET_TEST_IDLE_TIMEOUT": "1"}
        self.assertEqual(config.review_limits(claude, None, env), (2, 1))
        self.assertEqual(config.review_limits(claude, 700, env), (2, 1))
        self.assertRaisesCode("usage", config.review_limits, claude, 599, env)
        for name in env:
            for value in ("", "0", "-1", "1.5", " 2", "2\n", "x", "\u0662"):
                self.assertIn(name, str(self.assertRaisesCode("usage", config.review_limits, claude, None, {name: value})), repr(value))

    def test_wrong_ones(self):
        """Never taken for none: the error names the file."""
        for value in ("", "{", "[]", "{}", json.dumps(dict(CONFIG, more=1)), json.dumps(dict(CONFIG, schema_version=2)),
                      '{"schema_version":1,"schema_version":1}', '{"schema_version":1,"backends":{"claude":{"more":1}}}'):
            path = self.put(os.path.join(self.config, "config.json"), value, 0o600)
            self.assertIn(path, str(self.assertRaisesCode("config_invalid", config.load_user_config)), value)

    def test_a_file_that_somebody_else_could_have_written(self):
        path = self.settings()
        for mode, fits in ((0o666, False), (0o620, False), (0o602, False), (0o644, True), (0o600, True)):
            os.chmod(path, mode)
            if fits:
                self.assertEqual(config.load_user_config()["claude"]["timeout_sec"], 60, oct(mode))
            else:
                self.assertIn(path, str(self.assertRaisesCode("config_invalid", config.load_user_config)), oct(mode))
        with mock.patch.object(os, "getuid", lambda real=os.getuid(): real + 1):
            self.assertRaisesCode("config_invalid", config._own_file, path)
        with open(path, "rb") as handle:
            self.assertEqual(config._own_file(path), handle.read())

    def test_what_is_no_plain_file(self):
        """A directory, and a pipe, which must not keep anybody waiting for who writes into it."""
        path = os.path.join(self.config, "config.json")
        self.assertIsNone(config._own_file(path), "there is none")
        os.mkdir(path, 0o700)
        self.assertRaisesCode("config_invalid", config.load_user_config)
        os.rmdir(path)
        os.mkfifo(path, 0o600)
        self.assertRaisesCode("config_invalid", config.load_user_config)
        self.assertRaisesCode("config_invalid", config._own_file, path)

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

    def test_what_the_target_declares_wrongly_is_never_taken_for_nothing(self):
        def given(**own):
            return json.dumps(dict({"schema_version": 1}, **own))

        unit = {"argv": ["npm", "test"]}
        config.load_repo_config(("oid", given(gates={"unit": unit}, high_risk_paths=["db/**"]).encode()))
        for text in (
            "", "[]", '{"schema_version":2}', '{"schema_version":1,"schema_version":1}', given(more=1), given(gates_policy="ci_only"), given(repos={}),
            given(gates=[]), given(high_risk_paths="db/**"), given(high_risk_paths=[""]), given(gates={"unit": {}}), given(gates={"unit": {"argv": []}}),
            given(gates={"unit": {"merged_argv": ["true"]}}), given(gates={"unit": dict(unit, timeout_sec=0)}),
            given(gates={"unit": dict(unit, required_for="none")}), given(gates={"unit": dict(unit, more=1)}),
        ):
            error = self.assertRaisesCode("repo_config_invalid", config.load_repo_config, ("oid", text.encode()))
            self.assertEqual(error.exit, 78)
            self.assertIn(".cofleet.json of the target branch", str(error), text)

    def test_broken_symlink_config_fails_closed(self):
        os.symlink(os.path.join(self.tmp, "missing-config.json"), os.path.join(self.config, "config.json"))
        self.assertRaisesCode("config_invalid", config.load_user_config)

    def test_broken_symlink_config_dir_fails_closed(self):
        dangling_dir = os.path.join(self.tmp, "dangling-cfg")
        os.symlink(os.path.join(self.tmp, "nonexistent-dotfiles"), dangling_dir)
        with environment(COFLEET_CONFIG_DIR=dangling_dir):
            self.assertRaisesCode("config_invalid", config.load_user_config)

    def test_safe_path_strips_agents_from_shared_system_dir(self):
        from _support import _safe_path
        from cofleet import proc
        mixed = os.path.join(self.tmp, "sysbin")
        os.mkdir(mixed)
        for name in ("git", "sh", "sleep", "cat", "claude", "codex"):
            self.put(os.path.join(mixed, name), "#!/bin/sh\n", 0o755)
        out = _safe_path(mixed, self.tmp)
        for kept in ("git", "sh", "sleep", "cat"):
            self.assertIsNotNone(proc.find_binary(kept, {"PATH": out}), kept)
        self.assertIsNone(proc.find_binary("claude", {"PATH": out}))
        self.assertIsNone(proc.find_binary("codex", {"PATH": out}))


class TargetRepoConfig(RepoCase):
    """Only the target branch's .cofleet.json counts; malformed files or symlinks fail closed."""

    base_files = dict(RepoCase.base_files, **{".cofleet.json": json.dumps({
        "schema_version": 1, "gates": {"unit": {"argv": ["true"]}},
        "high_risk_paths": ["db/**"], "require_architect_for": {"min_modules": 3},
    })})

    def on_target(self, files):
        self.git("checkout", "-q", "--detach", "refs/remotes/origin/main")
        self.commit("target", files)
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "-q", "feat/x")

    def load(self):
        return config.load_repo_config(gitio.base_file(self.repo, "refs/remotes/origin/main", config.REPO_CONFIG))

    def test_only_the_target_file_counts(self):
        before = self.load()
        self.assertEqual(before.high_risk_paths, ["db/**"])
        self.assertEqual(before.require_architect_for, {"min_modules": 3})
        self.commit("weaken", {".cofleet.json": '{"schema_version":1,"high_risk_paths":[]}'})
        self.assertEqual(self.load(), before)
        self.commit("drop", {".cofleet.json": None})
        self.assertEqual(self.load(), before)

    def test_wrong_target_file_is_never_taken_for_none(self):
        for text in ("", "{", "{}", json.dumps({"schema_version": 1, "gates": {"unit": {}}}), json.dumps({"schema_version": 1, "gates_policy": "none"})):
            self.on_target({".cofleet.json": text})
            self.assertIn(".cofleet.json", str(self.assertRaisesCode("repo_config_invalid", self.load)), text)

    def test_symlink_in_target_is_refused(self):
        self.git("checkout", "-q", "--detach", "refs/remotes/origin/main")
        os.unlink(os.path.join(self.repo, ".cofleet.json"))
        os.symlink("README.md", os.path.join(self.repo, ".cofleet.json"))
        self.commit("link")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "-q", "feat/x")
        self.assertRaisesCode("repo_config_invalid", self.load)


if __name__ == "__main__":
    unittest.main()
