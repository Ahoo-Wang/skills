import sys; sys.dont_write_bytecode = True
import json
import os
import unittest
from unittest import mock

from _support import REPO_ID, RepoCase

from ahoo_swarm import config, gitio, repos
from ahoo_swarm.config import RepoConfig

UNIT, OTHER = {"argv": ["npm", "test"]}, {"argv": ["make", "check"]}
NOTHING = RepoConfig(None, {}, [], None)
BLOB = "a" * 40


def whole(gate, **more):
    """A gate as it is after the defaults have been filled in."""
    return dict({"required_for": "all", "timeout_sec": 1800}, **dict(gate, **more))


class Merge(unittest.TestCase):
    def test_without_a_word_of_the_user_it_is_what_the_target_declares(self):
        for declared in (NOTHING, RepoConfig(BLOB, {"unit": whole(UNIT)}, ["db/**"], {"min_modules": 3})):
            for own in ({}, {"gates": {}}, {"high_risk_paths": []}):
                self.assertEqual(repos.merge(declared, own), (
                    declared.oid, declared.gates, frozenset(), (), declared.high_risk_paths, None, declared.require_architect_for))

    def test_a_gate_of_the_user(self):
        found = repos.merge(NOTHING, {"gates": {"unit": dict(UNIT, merged_argv=["sh", "merged.sh"], required_for="high")}})
        self.assertEqual(found.gates, {"unit": whole(UNIT, merged_argv=["sh", "merged.sh"], required_for="high")})
        self.assertEqual((found.local, found.shadowed), (frozenset(("unit",)), ()))
        self.assertRegex(found.oid, r"\Auser:[0-9a-f]{64}\Z")

    def test_the_target_comes_first(self):
        declared = RepoConfig(BLOB, {"unit": whole(UNIT)}, [], None)
        found = repos.merge(declared, {"gates": {"unit": {"argv": ["true"]}}})
        self.assertEqual((found.gates, found.local, found.shadowed), ({"unit": whole(UNIT)}, frozenset(), ("unit",)))
        self.assertEqual(found.oid, BLOB, "nothing that counts is different, so what ran before still does")
        found = repos.merge(declared, {"gates": {"unit": {"argv": ["true"]}, "more": OTHER}})
        self.assertEqual((found.gates, found.local, found.shadowed), ({"unit": whole(UNIT), "more": whole(OTHER)}, frozenset(("more",)), ("unit",)))
        self.assertTrue(found.oid.startswith("user:"))
        self.assertEqual(declared.gates, {"unit": whole(UNIT)}, "what was given is as it was")

    def test_the_oid_changes_with_whatever_counts_and_with_nothing_else(self):
        declared = RepoConfig(BLOB, {"unit": whole(UNIT)}, [], None)
        first = repos.merge(declared, {"gates": {"more": OTHER}}).oid
        for same in ({"gates": {"more": whole(OTHER)}}, {"gates": {"more": OTHER, "unit": {"argv": ["true"]}}},
                     {"gates": {"more": OTHER}, "high_risk_paths": ["db/**"]}):
            self.assertEqual(repos.merge(declared, same).oid, first, same)
        others = [repos.merge(declared, own).oid for own in (
            {"gates": {"more": UNIT}}, {"gates": {"more": dict(OTHER, merged_argv=["true"])}}, {"gates": {"more": dict(OTHER, timeout_sec=5)}},
            {"gates": {"else": OTHER}}, {"gates": {"more": OTHER}, "gates_policy": "ci_only"}, {"gates_policy": "ci_only"})]
        others += [repos.merge(target, {"gates": {"more": OTHER}}).oid for target in (NOTHING, declared._replace(oid="b" * 40))]
        self.assertEqual(len({first, *others}), len(others) + 1)

    def test_ci_only(self):
        found = repos.merge(NOTHING, {"gates_policy": "ci_only"})
        self.assertEqual((found.gates, found.policy), ({}, "ci_only"))
        self.assertTrue(found.oid.startswith("user:"))

    def test_the_paths_of_both_count_once(self):
        declared = RepoConfig(BLOB, {}, ["db/**", "core/**"], None)
        found = repos.merge(declared, {"high_risk_paths": ["core/**", "pay/**", "pay/**"]})
        self.assertEqual((found.high_risk_paths, found.oid), (["db/**", "core/**", "pay/**"], BLOB))


class Discover(unittest.TestCase):
    """How a repository is tested by the usual signs, when nobody has said so."""

    TEST = b'{"scripts":{"test":"vitest run"}}'

    def found(self, files):
        return repos.discover(set(files), lambda name: files[name])

    def test_a_makefile_stands_for_the_rest(self):
        others = {"package.json": self.TEST, "go.mod": b"module x\n"}
        for text in (b"build:\n\tgo build\ntest: build\n\tgo test\n", b"all test: x\n", b"test:: x\n", b"test:\n"):
            self.assertEqual(self.found(dict(others, Makefile=text)), {"make-test": ["make", "test"]}, text)
        for text in (b"", b"build:\n\ttest: x\n", b"test := 1\n", b"test ::= 1\n", b"# test: x\n", b".PHONY: test\n", b"tests:\n", b"a = b test: c\n"):
            self.assertEqual(sorted(self.found(dict(others, Makefile=text))), ["go-test", "node-test"], text)
        self.assertEqual(self.found({"GNUmakefile": b"build:\n", "Makefile": b"test:\n"}), {}, "GNU make reads the first one alone")

    def test_a_package_json(self):
        for files, runner in (
            ({}, ["npm", "test"]), ({"package-lock.json": b""}, ["npm", "test"]), ({"pnpm-lock.yaml": b""}, ["pnpm", "test"]), ({"yarn.lock": b""}, ["yarn", "test"]),
            ({"bun.lock": b""}, ["bun", "run", "test"]), ({"bun.lockb": b""}, ["bun", "run", "test"]),
            ({"yarn.lock": b"", "package.json": b'{"packageManager":"pnpm@9.1.0","scripts":{"test":"x"}}'}, ["pnpm", "test"]),
        ):
            self.assertEqual(self.found(dict({"package.json": self.TEST}, **files)), {"node-test": runner}, files)
        for text in (b"", b"{", b"[]", b"{}", b'{"scripts":[]}', b'{"scripts":{"build":"x"}}', b'{"scripts":{"test":1}}', b'{"scripts":{"test":" "}}',
                     b'{"scripts":{"test":"echo \\"Error: no test specified\\" && exit 1"}}'):
            self.assertEqual(self.found({"package.json": text}), {}, text)

    def test_the_others(self):
        for files, expected in (
            ({"pytest.ini": b""}, {"pytest": repos.PYTEST}), ({"pyproject.toml": b"[project]\n[tool.pytest.ini_options]\n"}, {"pytest": repos.PYTEST}),
            ({"tox.ini": b"[tox]\n[pytest]\n"}, {"pytest": repos.PYTEST}), ({"setup.cfg": b"[tool:pytest]\n"}, {"pytest": repos.PYTEST}),
            ({"pyproject.toml": b"[project]\n", "tox.ini": b"[testenv]\n", "setup.cfg": b"[metadata]\n"}, {}),
            ({"go.mod": b"module x\n"}, {"go-test": ["go", "test", "./..."]}), ({"Cargo.toml": b""}, {"cargo-test": ["cargo", "test"]}),
            ({"Cargo.toml": b"", "Cargo.lock": b""}, {"cargo-test": ["cargo", "test", "--locked"]}), ({"README.md": b"test:\n"}, {}),
        ):
            self.assertEqual(self.found(files), expected, files)


class Found(RepoCase):
    """The same by the files of the target, as they are there and nowhere else."""

    base_files = dict(RepoCase.base_files, Makefile="test:\n\tsh check.sh\n")

    def load(self):
        return repos.load(self.repo, self.git("rev-parse", "refs/remotes/origin/main"), REPO_ID)

    def test_the_target_alone_is_asked(self):
        found = self.load()
        self.assertEqual((found.gates, found.local, found.shadowed, found.policy),
                         ({"make-test": whole({"argv": ["make", "test"]})}, frozenset(("make-test",)), (), None))
        self.assertRegex(found.oid, r"\Aauto:[0-9a-f]{64}\Z")
        self.commit("mine", {"Makefile": None, "package.json": '{"scripts":{"test":"true"}}', "go.mod": "module x\n"})
        self.assertEqual(self.load(), found, "what the change says of it counts for nothing")
        self.on_target({"Makefile": None, "go.mod": "module x\n"})
        self.assertEqual((sorted(self.load().gates), self.load().oid == found.oid), (["go-test"], False), "what ran under another one is over")
        self.on_target({"Makefile": "  # test: npm test\nall:\n\techo ok\n", "package.json": '{"scripts":{"test":"node --test"}}', "go.mod": None})
        self.assertEqual(sorted(self.load().gates), ["node-test"], "indented Makefile comment does not hide real tests")
        self.on_target({"Makefile": None, "package.json": None})
        self.assertEqual(self.load(), (None, {}, frozenset(), (), [], None, None))

    def test_only_when_nobody_declares_any(self):
        self.local_settings(gates={"unit": UNIT})
        self.assertEqual(sorted(self.load().gates), ["unit"])
        self.local_settings(gates_policy="ci_only")
        self.assertEqual((self.load().gates, self.load().policy), ({}, "ci_only"))
        self.local_settings(high_risk_paths=["src/**"])
        self.assertEqual((sorted(self.load().gates), self.load().high_risk_paths), (["make-test"], ["src/**"]))
        self.on_target({".ahoo-swarm.json": json.dumps({"schema_version": 1, "high_risk_paths": ["db/**"]})})
        self.assertEqual((sorted(self.load().gates), self.load().high_risk_paths), (["make-test"], ["db/**", "src/**"]))
        self.on_target({".ahoo-swarm.json": json.dumps({"schema_version": 1, "gates": {"unit": UNIT}})})
        self.assertEqual((sorted(self.load().gates), self.load().local), (["unit"], frozenset()))


class Load(RepoCase):
    base_files = dict(RepoCase.base_files, **{".ahoo-swarm.json": json.dumps({
        "schema_version": 1, "gates": {"unit": UNIT}, "high_risk_paths": ["db/**"], "require_architect_for": {"min_modules": 3}})})

    def load(self, repo_id=REPO_ID):
        return repos.load(self.repo, self.git("rev-parse", "refs/remotes/origin/main"), repo_id)

    def declared(self):
        return config.load_repo_config(gitio.base_file(self.repo, "refs/remotes/origin/main", config.REPO_CONFIG))

    def test_without_the_file_and_without_an_entry(self):
        declared = self.declared()
        as_before = (declared.oid, {"unit": whole(UNIT)}, frozenset(), (), ["db/**"], None, {"min_modules": 3})
        self.assertEqual(self.load(), as_before)
        self.local_settings("git.example.com/team/other", gates={"more": OTHER}, gates_policy="ci_only")
        self.assertEqual(self.load(), as_before, "that is about another repository")
        self.local_settings()
        self.assertEqual(self.load(), as_before)

    def test_what_the_user_has_set(self):
        self.assertEqual(self.local_settings(gates={"more": OTHER, "unit": OTHER}, high_risk_paths=["pay/**"], gates_policy="ci_only"), repos.place())
        found = self.load()
        self.assertEqual(found.gates, {"unit": whole(UNIT), "more": whole(OTHER)})
        self.assertEqual((found.local, found.shadowed, found.high_risk_paths, found.policy, found.require_architect_for),
                         (frozenset(("more",)), ("unit",), ["db/**", "pay/**"], "ci_only", {"min_modules": 3}))

    def test_the_change_itself_has_no_say(self):
        self.commit("weaken", {".ahoo-swarm.json": '{"schema_version":1}'})
        self.local_settings(gates={"unit": {"argv": ["true"]}})
        self.assertEqual((self.load().gates, self.load().shadowed), ({"unit": whole(UNIT)}, ("unit",)))

    def test_a_file_that_is_wrong_is_never_taken_for_none(self):
        def entry(**own):
            return json.dumps({"schema_version": 1, "repos": {REPO_ID: own}})

        for text in (
            "", "{", "[]", "{}", '{"schema_version":1}', '{"schema_version":2,"repos":{}}', '{"schema_version":1,"repos":[]}',
            '{"schema_version":1,"repos":{},"more":1}', '{"schema_version":1,"repos":{},"repos":{}}',
            '{"schema_version":1,"repos":{"Git.example.com/team/app":{}}}', '{"schema_version":1,"repos":{"app":{}}}',
            entry(more=1), entry(gates_policy="none"), entry(gates_policy=None), entry(require_architect_for={"min_modules": 3}),
            entry(high_risk_paths="db/**"), entry(high_risk_paths=[""]), entry(gates={"A b": UNIT}), entry(gates={"unit": {}}),
            entry(gates={"unit": {"argv": []}}), entry(gates={"unit": {"argv": "npm test"}}), entry(gates={"unit": {"merged_argv": ["true"]}}),
            entry(gates={"unit": dict(UNIT, timeout_sec=0)}), entry(gates={"unit": dict(UNIT, required_for="none")}),
            entry(gates={"unit": dict(UNIT, more=1)}),
        ):
            path = self.put(repos.place(), text, 0o600)
            error = self.assertRaisesCode("config_invalid", self.load)
            self.assertIn(path, str(error), text)
            self.assertRaisesCode("config_invalid", self.load, "git.example.com/team/other")

    def test_a_file_that_somebody_else_could_have_written(self):
        path = self.local_settings(gates={"more": OTHER})
        for mode, fits in ((0o666, False), (0o620, False), (0o602, False), (0o644, True), (0o600, True)):
            os.chmod(path, mode)
            if fits:
                self.assertIn("more", self.load().gates)
            else:
                self.assertRaisesCode("config_invalid", self.load)
        with mock.patch.object(os, "getuid", lambda real=os.getuid(): real + 1):
            self.assertRaisesCode("config_invalid", config._own_file, path)

    def test_what_is_no_plain_file(self):
        os.mkdir(repos.place())
        self.assertRaisesCode("config_invalid", self.load)
        os.rmdir(repos.place())
        os.mkfifo(repos.place(), 0o600)
        self.assertRaisesCode("config_invalid", self.load)


if __name__ == "__main__":
    unittest.main()
