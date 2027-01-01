import sys; sys.dont_write_bytecode = True
import json
import os
import unittest

from _support import RepoCase

from cofleet import config, gitio, repos

UNIT = {"argv": ["npm", "test"]}
GRADLE = ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")


def whole(gate, **more):
    """A gate as it is after the defaults have been filled in."""
    return dict({"required_for": "all", "timeout_sec": 1800}, **dict(gate, **more))


class Discover(unittest.TestCase):
    """How a repository is tested by the usual signs, when nobody has said so."""

    TEST = b'{"scripts":{"test":"vitest run"}}'

    def found(self, files, executable=None):
        return repos.discover(set(files), lambda name: files[name], executable)

    def test_a_makefile_stands_for_the_rest(self):
        others = {"package.json": self.TEST, "go.mod": b"module x\n", "build.gradle.kts": b"", "gradlew": b"", "pom.xml": b"", "mvnw": b""}
        for text in (b"build:\n\tgo build\ntest: build\n\tgo test\n", b"all test: x\n", b"test:: x\n", b"test:\n"):
            self.assertEqual(self.found(dict(others, Makefile=text)), {"make-test": ["make", "test"]}, text)
        for text in (b"", b"build:\n\ttest: x\n", b"test := 1\n", b"test ::= 1\n", b"# test: x\n", b".PHONY: test\n", b"tests:\n", b"a = b test: c\n"):
            self.assertEqual(sorted(self.found(dict(others, Makefile=text))), ["go-test", "gradle-test", "maven-test", "node-test"], text)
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

    def check_wrapper(self, marker, gate_id, wrapper, program):
        """The wrapper when it is there and can be started, and else the program. What can be started beside it says nothing of it."""
        own, usual = {gate_id: ["./" + wrapper, "test"]}, {gate_id: [program, "test"]}
        alone, both = {marker: b""}, {marker: b"", wrapper: b""}
        for files, executable, expected in (
            (both, None, own), (both, {wrapper}, own), (both, set(), usual), (both, {"run.sh"}, usual), (alone, None, usual), (alone, set(), usual),
            (alone, {wrapper}, usual),
        ):
            self.assertEqual(self.found(files, executable), expected, (sorted(files), executable))

    def test_gradle(self):
        for marker in GRADLE:
            self.check_wrapper(marker, "gradle-test", "gradlew", "gradle")
        self.assertEqual(self.found(dict.fromkeys((*GRADLE, "gradlew"), b"")), {"gradle-test": ["./gradlew", "test"]}, "all of them are one gate")

    def test_maven(self):
        self.check_wrapper("pom.xml", "maven-test", "mvnw", "mvn")

    def test_what_is_no_sign_of_either(self):
        """A wrapper alone builds nothing, and that of the one is none for the other."""
        for files in (("gradlew", "mvnw"), ("gradlew.bat", "mvnw.cmd"), ("gradle.properties",), ("libs.versions.toml",), ("Build.gradle",), ("POM.xml",)):
            self.assertEqual(self.found(dict.fromkeys(files, b"")), {}, files)
        self.assertEqual(self.found(dict.fromkeys(("build.gradle", "mvnw"), b"")), {"gradle-test": ["gradle", "test"]})
        self.assertEqual(self.found(dict.fromkeys(("pom.xml", "gradlew"), b"")), {"maven-test": ["mvn", "test"]})

    def test_one_that_is_built_in_more_than_one_way(self):
        files = {"package.json": self.TEST, "settings.gradle.kts": b"", "gradlew": b"", "pom.xml": b"", "mvnw": b""}
        self.assertEqual(self.found(files, {"gradlew"}), {
            "node-test": ["npm", "test"], "gradle-test": ["./gradlew", "test"], "maven-test": ["mvn", "test"]}, "each by itself")


class TargetCase(RepoCase):
    def load(self):
        return repos.load(self.repo, self.git("rev-parse", "refs/remotes/origin/main"))

    def argvs(self):
        return {name: gate["argv"] for name, gate in self.load().gates.items()}


class Found(TargetCase):
    """The same by the files of the target, as they are there and nowhere else."""

    base_files = dict(RepoCase.base_files, Makefile="test:\n\tsh check.sh\n")

    def test_the_target_alone_is_asked(self):
        found = self.load()
        self.assertEqual((found.gates, found.high_risk_paths, found.require_architect_for), ({"make-test": whole({"argv": ["make", "test"]})}, [], None))
        self.assertRegex(found.oid, r"\Aauto:[0-9a-f]{64}\Z")
        self.commit("mine", {"Makefile": None, "package.json": '{"scripts":{"test":"true"}}', "go.mod": "module x\n", "pom.xml": "<project/>\n"})
        self.assertEqual(self.load(), found, "what the change says of it counts for nothing")
        self.on_target({"Makefile": None, "go.mod": "module x\n"})
        self.assertEqual((sorted(self.load().gates), self.load().oid == found.oid), (["go-test"], False), "what ran under another one is over")
        self.on_target({"Makefile": "  # test: npm test\nall:\n\techo ok\n", "package.json": '{"scripts":{"test":"node --test"}}', "go.mod": None})
        self.assertEqual(sorted(self.load().gates), ["node-test"], "indented Makefile comment does not hide real tests")
        self.on_target({"Makefile": None, "package.json": None})
        self.assertEqual(self.load(), (None, {}, [], None))

    def test_only_the_root_counts(self):
        self.on_target({"Makefile": None, "app/build.gradle.kts": "", "app/gradlew": "#!/bin/sh\n", "lib/pom.xml": "<project/>\n"})
        self.assertEqual(self.load().gates, {})

    def test_only_when_the_target_declares_none(self):
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "high_risk_paths": ["db/**"], "require_architect_for": {"min_modules": 3}})})
        found = self.load()
        self.assertEqual((sorted(found.gates), found.high_risk_paths, found.require_architect_for), (["make-test"], ["db/**"], {"min_modules": 3}))
        self.assertTrue(found.oid.startswith("auto:"), "the gates are not those of the file")
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": {}})})
        self.assertEqual(sorted(self.load().gates), ["make-test"])
        self.on_target({"Makefile": None})
        self.assertEqual(self.load(), (self.git("rev-parse", "refs/remotes/origin/main:.cofleet.json"), {}, [], None))

    def test_the_target_overrides_whatever_its_files_speak_for(self):
        self.on_target({"build.gradle.kts": "", "pom.xml": "<project/>\n", ".cofleet.json": json.dumps({"schema_version": 1, "gates": {"unit": UNIT}})})
        self.assertEqual(self.load(), (self.git("rev-parse", "refs/remotes/origin/main:.cofleet.json"), {"unit": whole(UNIT)}, [], None))

    def test_node_merged_argv_follows_the_runners_own_lockfile(self):
        self.on_target({"Makefile": None, "package.json": '{"scripts":{"test":"vitest run"}}'})
        bare = self.load()
        paths = repos.AUTO_PATHS["node-test"]
        self.assertEqual(bare.gates, {"node-test": whole({"argv": ["npm", "test"], "paths": paths})}, "without a lock file no install command is added")
        for lock, argv, merged in (
            ("package-lock.json", ["npm", "test"], ["sh", "-c", "npm ci && npm test"]),
            ("pnpm-lock.yaml", ["pnpm", "test"], ["sh", "-c", "pnpm install --frozen-lockfile && pnpm test"]),
            ("yarn.lock", ["yarn", "test"], ["sh", "-c", "yarn install && yarn test"]),
            ("bun.lock", ["bun", "run", "test"], ["sh", "-c", "bun install --frozen-lockfile && bun run test"]),
            ("bun.lockb", ["bun", "run", "test"], ["sh", "-c", "bun install --frozen-lockfile && bun run test"]),
        ):
            self.on_target({lock: ""})
            found = self.load()
            self.assertEqual(found.gates, {"node-test": whole({"argv": argv, "merged_argv": merged, "paths": paths})}, lock)
            self.assertNotEqual(found.oid, bare.oid, "adding a lock file changes merged_argv and the auto oid")
            self.on_target({lock: None})
        self.on_target({"yarn.lock": "", "package.json": '{"packageManager":"pnpm@9.1.0","scripts":{"test":"vitest run"}}'})
        self.assertEqual(self.load().gates, {"node-test": whole({"argv": ["pnpm", "test"], "paths": paths})}, "another runner's lock file adds no merged_argv")

    def test_auto_paths_match_wrappers_lockfiles_and_sources(self):
        from _support import History, subject
        from cofleet import policy
        gates = {name: whole({"argv": ["true"], "paths": list(patterns)}) for name, patterns in repos.AUTO_PATHS.items()}
        for changed, expected in (
            ("gradlew", ("gradle-test",)),
            ("mvnw", ("maven-test",)),
            (".mvn/wrapper/maven-wrapper.properties", ("maven-test",)),
            ("uv.lock", ("pytest",)),
            ("pnpm-workspace.yaml", ("node-test",)),
            ("src/App.vue", ("node-test",)),
            ("go.work", ("go-test",)),
            (".cargo/config.toml", ("cargo-test",)),
            ("README.md", ()),
        ):
            now = policy.Situation(subject(1, files=(changed,)), History().receipts, {}, gates=gates)
            self.assertEqual(policy.missing_gates(now), expected, changed)


class Wrappers(TargetCase):
    """Whether the wrapper of a build tool can be started, as git has written that down for the target."""

    def wrapper(self, name, mode):
        """The target has this file now, with these rights."""
        self.git("checkout", "-q", "--detach", "refs/remotes/origin/main")
        self.put(os.path.join(self.repo, name), "#!/bin/sh\n", mode)
        self.commit(name)
        self.publish()
        self.git("checkout", "-q", "feat/x")

    def test_each_by_its_rights(self):
        for marker, gate_id, wrapper, program in (("build.gradle.kts", "gradle-test", "gradlew", "gradle"), ("pom.xml", "maven-test", "mvnw", "mvn")):
            self.on_target({marker: "\n"})
            self.assertEqual(self.argvs(), {gate_id: [program, "test"]}, "there is no wrapper")
            usual = self.load().oid
            self.wrapper(wrapper, 0o644)
            self.assertEqual((self.argvs(), self.load().oid), ({gate_id: [program, "test"]}, usual), "nobody can start it")
            self.wrapper(wrapper, 0o755)
            self.assertEqual(self.argvs(), {gate_id: ["./" + wrapper, "test"]})
            self.assertNotEqual(self.load().oid, usual, "another command, so what ran before is over")
            self.assertEqual(self.load().gates, {gate_id: whole({"argv": ["./" + wrapper, "test"], "paths": repos.AUTO_PATHS[gate_id]})})
            self.on_target({marker: None})

    def test_a_link_is_no_wrapper(self):
        """Where it leads is another matter, and it may be out of the repository."""
        self.git("checkout", "-q", "--detach", "refs/remotes/origin/main")
        os.symlink("/bin/sh", os.path.join(self.repo, "gradlew"))
        self.commit("link", {"settings.gradle": ""})
        self.publish()
        self.git("checkout", "-q", "feat/x")
        self.assertEqual(self.argvs(), {"gradle-test": ["gradle", "test"]})

    def test_the_rights_that_the_change_gives_it_count_for_nothing(self):
        self.on_target({"build.gradle": ""})
        self.wrapper("gradlew", 0o644)
        self.git("rebase", "-q", "refs/remotes/origin/main")
        os.chmod(os.path.join(self.repo, "gradlew"), 0o755)
        self.commit("mine")
        self.assertEqual(self.argvs(), {"gradle-test": ["gradle", "test"]})


class Load(TargetCase):
    """What the target declares, and nothing beside it."""

    base_files = dict(RepoCase.base_files, **{"Makefile": "test:\n\ttrue\n", ".cofleet.json": json.dumps({
        "schema_version": 1, "gates": {"unit": UNIT}, "high_risk_paths": ["db/**"], "require_architect_for": {"min_modules": 3}})})

    def test_it_is_what_the_file_of_the_target_says(self):
        found = self.load()
        self.assertEqual(found, config.load_repo_config(gitio.base_file(self.repo, "refs/remotes/origin/main", config.REPO_CONFIG)))
        self.assertEqual(found, (self.git("rev-parse", "refs/remotes/origin/main:.cofleet.json"), {"unit": whole(UNIT)}, ["db/**"], {"min_modules": 3}))

    def test_the_change_itself_has_no_say(self):
        before = self.load()
        self.commit("weaken", {".cofleet.json": '{"schema_version":1,"gates":{"unit":{"argv":["true"]}}}'})
        self.assertEqual(self.load(), before)
        self.commit("drop", {".cofleet.json": None})
        self.assertEqual(self.load(), before)

    def test_a_file_that_is_wrong_is_never_taken_for_none(self):
        """Its gates and its paths of high risk would be gone, and a test that the Makefile speaks for would stand in for them."""
        for text in ("", "{", "{}", json.dumps({"schema_version": 1, "gates": {"unit": {}}}), json.dumps({"schema_version": 1, "gates_policy": "none"})):
            self.on_target({".cofleet.json": text})
            self.assertIn(".cofleet.json", str(self.assertRaisesCode("repo_config_invalid", self.load)), text)

    def test_a_link_in_its_place(self):
        self.git("checkout", "-q", "--detach", "refs/remotes/origin/main")
        os.unlink(os.path.join(self.repo, ".cofleet.json"))
        os.symlink("README.md", os.path.join(self.repo, ".cofleet.json"))
        self.commit("link")
        self.publish()
        self.assertRaisesCode("repo_config_invalid", self.load)


if __name__ == "__main__":
    unittest.main()
