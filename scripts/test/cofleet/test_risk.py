import sys; sys.dont_write_bytecode = True
import json
import os
import unittest

from _support import ROOT, History, RepoCase, subject

from cofleet.policy import Lineage, Situation
from cofleet.risk import (
    MAX_ALLOWED, Change, broad_contract, diff_risk_floor, glob_regex, is_picture, is_picture_path, is_prod_rule, is_production, is_prose, is_ruled,
)


def change(path, added=1, deleted=0, status="M", old="100644", new="100644", binary=False):
    return Change(path, status, old, new, added, deleted, binary)


def reasons(*changes, globs=()):
    level, found = diff_risk_floor(changes, globs)
    assert (level == "high") == bool(found)
    return {reason.split(":")[0] for reason in found}


class Rules(unittest.TestCase):
    def test_capitals_make_no_difference_letter_by_letter(self):
        for glob, path in (("src/ΧΡΗΣ*.py", "src/ΧΡΗΣΤΗΣ.py"), ("src/χρης*.py", "src/ΧΡΗΣΤΗΣ.py"), ("src/?.py", "src/İ.py"),
                           ("src/stra?e.py", "src/STRAßE.py"), ("SRC/*.PY", "src/a.py")):
            self.assertEqual(reasons(change(path), globs=[glob]), {"repo_rule"}, (glob, path))
        self.assertEqual(reasons(change("src/strasse.py"), globs=["src/straße.py"]), set(), "each letter stands for one")

    def test_each_rule_has_what_it_catches_and_what_it_leaves(self):
        table = {
            "ci": ([".github/workflows/ci.yml", ".github/actions/x/action.yml", ".gitea/workflows/a.yml", ".forgejo/workflows/a.yml",
                    ".circleci/config.yml", ".buildkite/pipeline.yml", ".gitlab-ci.yml", "azure-pipelines.yml", ".travis.yml", "Jenkinsfile"],
                   [".github/FUNDING.yml", "src/workflows/a.ts", "docs/jenkinsfile.txt"]),
            "build": (["package.json", "web/package.json", "Makefile", "build.gradle.kts", "Dockerfile.prod", "compose.yaml", "setup.py", "setup.cfg",
                       "CMakeLists.txt", "build.rs", "build.sbt", "Gemfile", "composer.json", "src/App.csproj",
                       "gradle/wrapper/gradle-wrapper.properties", ".npmrc", ".yarnrc.yml", "pom.xml", "go.mod",
                       "requirements.txt", "requirements-dev.txt", "backend/requirements.prod.txt",
                       "pyproject.toml", "Cargo.toml", "GNUmakefile", "pytest.ini", ".pytest.ini", "tox.ini"],
                      ["package.ts", "src/makefile.py", "packages.json", "my-setup.py", "docs/notes.txt", "src/pytest.py", "detox.ini"]),
            "deps_lock": (["yarn.lock", "Cargo.lock", "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "go.sum", "gradle.lockfile"],
                          ["src/lockfile.ts", "go.summary"]),
            "infra": (["main.tf", "env/prod.tfvars", "k8s/app.yaml", "deploy/helm/values.yaml"], ["src/tf.py", "k8s.md"]),
            "plugin": ([".claude-plugin/plugin.json", "x/.codex-plugin/plugin.json", "hooks.json", "hooks/pre.py", "hooks/a/pre.ts.sh", ".husky/pre-push",
                        ".githooks/x", ".githooks/x.ts", ".mcp.json", "mcp_config.json", ".claude/settings.local.json", ".cofleet.json", "schemas/a.json"],
                       ["src/plugin.py", "docs/skills.md", ".claude/notes.json", "agents/critic.py", "src/hooks/useCart.ts", "src/hooks/cart/useCart.tsx",
                        "hooks/useCart.jsx", "skills/a/SKILL.md", "agents/critic.md", "rules/a.md", "skills/a/prompts/x.md"]),
            "security": (["CODEOWNERS", ".github/CODEOWNERS", "policy.rego", "a.cedar", "config/security.yml", "app-auth.json", "rbac.prod.toml"],
                         ["author.json", "retry-policy.yaml", "locales/auth.json"]),
            "surface": (["src/auth.ts", "src/UserAuthService.java", "lib/oauth2/client.go", "db/migrations/1.sql", "src/lock.rs", "src/JWTVerifier.kt",
                         "src/password-reset.ts", "src/concurrency/pool.py", "src/consensus/raft.go", "src/replication_log.rs",
                         "src/protocol/frame.ts", "src/codec/varint.kt", "api/events.proto", "events/order.avsc", "db/schema.sql", "db/seed.sql",
                         "prisma/main.prisma", "api/cart.graphql", "rpc/cart.thrift", "src/UserSchema.kt", "src/persistence/cart.py", "src/StateMachine.kt"],
                        ["src/author.ts", "src/blocked.ts", "docs/auth.md", "test/auth.test.ts", "src/blockchain.go",
                         "docs/events.proto.md", "test/events.proto", "src/prototype.py", "test/fixture.sql", "docs/schema.md", "src/schematic.py",
                         "src/state_machine.py"]),
        }
        for reason, (hits, misses) in table.items():
            for path in hits:
                self.assertIn(reason, reasons(change(path)), path)
            for path in misses:
                self.assertNotIn(reason, reasons(change(path)), path)

    def test_the_wrapper_of_a_build_runs_what_it_says(self):
        for path in ("gradlew", "gradlew.bat", "mvnw", "mvnw.cmd", "gradle/wrapper/gradle-wrapper.jar", "gradle/wrapper/gradle-wrapper.properties",
                     ".mvn/wrapper/maven-wrapper.jar", ".mvn/wrapper/maven-wrapper.properties", ".mvn/wrapper/MavenWrapperDownloader.java"):
            for named in (path, "backend/" + path, path.upper()):
                self.assertEqual(diff_risk_floor([change(named)]), ("high", ["build: " + named]))
        jar = change("gradle/wrapper/gradle-wrapper.jar", binary=True)
        self.assertEqual(reasons(jar), {"build", "binary_code"})
        for path in ("mygradlew", "src/gradlew.txt", "gradlew.py", "gradlew/a.py", "mymvnw", "mvnw.bat", "gradlew.cmd", "src/wrapper/a.py",
                     "mygradle/wrapper/a.py", "x.mvn/wrapper/a.py", "gradle/wrapper.py", "gradle/a/wrapper/a.py"):
            self.assertEqual(diff_risk_floor([change(path)]), ("routine", []), path)

    def test_the_options_and_the_logic_of_a_build_can_switch_its_tests_off(self):
        """`-DskipTests` in a file of Maven is enough for that, and the gate that was found by the pom.xml would pass all the same."""
        for path in (".mvn/maven.config", ".mvn/jvm.config", ".mvn/extensions.xml", "gradle.properties", "buildSrc/build.gradle.kts",
                     "buildSrc/src/main/kotlin/Foo.kt", "buildSrc/src/test/kotlin/FooTest.kt"):
            for named in (path, "backend/" + path, path.upper()):
                self.assertEqual(diff_risk_floor([change(named)]), ("high", ["build: " + named]))
        for path in ("x.mvn/maven.config", "mvn/maven.config", ".mvn.py", "my-gradle.properties", "gradle.properties.py", "src/buildsrc.py", "mybuildSrc/a.kt"):
            self.assertEqual(diff_risk_floor([change(path)]), ("routine", []), path)

    def test_what_a_rule_names_whatever_kind_of_file_it_is(self):
        """Also where they are no production."""
        for path, production in (("schemas/notes.md", False), ("tests/hooks/pre.py", False),
                                 (".github/workflows/ci.yml", True), ("Package.json", True), ("yarn.lock", True), ("env/prod.TF", True), ("CODEOWNERS", True)):
            self.assertEqual((is_ruled(path), is_production(path)), (True, production), path)
        # What is risky for another reason is no matter of a rule: its words, the name of its settings, or what the repository says. What agents are
        # told can be taken back, so a repository that wants a second family for that says so.
        for path in ("docs/a.md", "README.md", "src/a.py", "test/a.py", "src/auth.ts", "config/security.yml", "logo.png", "skills/a/notes.md",
                     "skills/a/SKILL.md", "Agents/Critic.md", "skills/a/prompts/x.md", "rules/a.md"):
            self.assertFalse(is_ruled(path), path)

    def test_what_only_people_read(self):
        for path in ("README.md", "docs/a.md", "docs/a.rst", "NOTES.TXT", "docs/a.adoc", "test/notes.md", "skills/a/notes.md"):
            self.assertTrue(is_prose(path), path)
        for path in ("AGENTS.md", "pkg/CLAUDE.md", "GEMINI.md", "skills/a/SKILL.md", "rules/a/b.md", "agents/critic.md", "skills/a/prompts/x.md", "prompts/x.md",
                     "requirements.txt", "requirements-dev.txt", "docs/page.mdx", "docs/a.svg", "docs/a.png", "src/a.py", "docs/a.html", "LICENSE"):
            self.assertFalse(is_prose(path), path)

    def test_a_picture_is_what_its_name_says_and_nothing_depends_on_it(self):
        begins = {"png": b"\x89PNG\r\n\x1a\n", "jpg": b"\xff\xd8\xff", "jpeg": b"\xff\xd8\xff", "gif": b"GIF89a", "webp": b"RIFF\n\0\0\0WEBP",
                  "ico": b"\0\0\1\0", "woff": b"wOFF", "woff2": b"wOF2"}
        for extension, data in begins.items():
            self.assertTrue(is_picture("assets/a." + extension, data + b"\0\0"), extension)
            self.assertTrue(is_picture("assets/A." + extension.upper(), data), extension)
            self.assertFalse(is_picture("assets/a." + extension, b"\x7fELF\2\1\1\0" + data), extension)
            self.assertFalse(is_picture("assets/a." + extension, data[:2]), extension)
        png = begins["png"]
        for path in ("a", "a.svg", "a.jpg", "a.py", "src/__snapshots__/a.png", "src/__image_snapshots__/login-1-snap.png", "__screenshots__/a.png",
                     "e.spec.ts-snapshots/a.png", "e.spec.ts-screenshots/a.png", "snapshots/login.png", "screenshots/login.png", "__fixtures__/login.png",
                     "MyAppTests/ReferenceImages_64/LoginTests/testLogin@2x.png", "app/src/androidTest/assets/golden/login.png", "ui/baselines/home.png",
                     "tests/a.png", "fixtures/a.png", "k8s/a.png", ".claude-plugin/logo.png"):
            self.assertFalse(is_picture(path, png), path)

    def test_a_picture_in_the_tests_of_an_app(self):
        """Xcode names them AppTests and AppUITests, so before the word there may be a small letter or an abbreviation."""
        for path in ("MyAppUITests/Resources/expected.png", "UITests/expected.png", "ios/MyAppUITests/expected.png", "AppTests/expected.png", "AppTest/a.png"):
            self.assertFalse(is_picture_path(path), path)
        for path in ("contests/banner.png", "assets/latests/banner.png", "assets/UITests.png"):
            self.assertTrue(is_picture_path(path), path)

    def test_modes_and_what_is_no_text(self):
        self.assertEqual(reasons(change("a", old="100644", new="120000", status="T")), {"special_mode"})
        self.assertEqual(reasons(change("sub", old="160000", new="160000")), {"special_mode"})
        self.assertEqual(reasons(change("a", old="100644", new="100755")), set())
        self.assertEqual(reasons(change("bin/tool", binary=True)), {"binary_code"})
        self.assertEqual(reasons(change("logo.png", binary=True), change("a.woff2", binary=True)), set())

    def test_neither_its_size_nor_the_modules_that_it_touches_make_a_change_risky(self):
        """What can be taken back by a revert is routine, however much of it there is. `verify` advises to split it, or to design it first."""
        for name, changes in (
            ("one large file", [change("src/a.py", 3000, 2000)]), ("many files", [change("src/%d.py" % n, 100) for n in range(50)]),
            ("5000 lines in four modules", [change("packages/%s/x.py" % unit, 1250) for unit in "abcd"]),
            ("a deletion", [change("src/old.py", 0, 900, status="D", new="000000")]), ("production by its source set", [change("src/main/kotlin/app/spec/Spec.kt", 5000)]),
            ("documents and tests", [change("docs/a.md", 5000), change("test/a.py", 5000), change("src/test/java/A.java", 5000), change("a.spec.ts", 900)]),
            ("what agents are told", [change("skills/a/SKILL.md", 900), change("agents/critic.md", 900)]),
        ):
            self.assertEqual(diff_risk_floor(changes), ("routine", []), name)

    def test_a_file_that_is_deleted_counts(self):
        """To take a guard away is the dangerous case."""
        def gone(path):
            return change(path, 0, 9, status="D", new="000000")

        for path, expected in ((".github/workflows/ci.yml", "ci"), ("src/auth.ts", "surface"), ("go.sum", "deps_lock"), ("db/migrations/1.py", "surface"),
                               ("db/schema.sql", "surface"), ("hooks/pre.py", "plugin")):
            self.assertEqual(reasons(gone(path)), {expected}, path)
        self.assertEqual(reasons(gone("src/billing/a.py"), globs=["src/billing/**"]), {"repo_rule"})

    def test_the_repository_adds_its_own(self):
        self.assertEqual(reasons(change("AGENTS.md"), globs=["AGENTS.md"]), {"repo_rule"})
        self.assertEqual(reasons(change("src/billing/a/b.py"), globs=["src/Billing/**"]), {"repo_rule"})
        self.assertEqual(reasons(change("src/a/b.py"), globs=["src/*.py", "?.py"]), set())
        for glob, good, bad in (("**/x.py", ["x.py", "a/b/x.py"], ["xx.py"]), ("a/**", ["a/b", "a/b/c"], ["ab"]), ("a.?", ["a.b"], ["a.bc", "a./", "axb"])):
            self.assertTrue(all(glob_regex(glob).match(path) for path in good), glob)
            self.assertFalse(any(glob_regex(glob).match(path) for path in bad), glob)


class ThisRepository(unittest.TestCase):
    def test_its_tests_are_routine_and_its_scripts_are_not(self):
        with open(os.path.join(ROOT, ".cofleet.json"), encoding="utf-8") as handle:
            globs = json.load(handle)["high_risk_paths"]
        for path in ("scripts/test/cofleet.test.mjs", "scripts/test/cofleet/test_policy.py", "scripts/test/cofleet/_support.py", "scripts/test/lib/repo.mjs",
                     "plugins/cofleet/cli/ui/dashboard.html", "plugins/cofleet/README.md"):
            self.assertEqual(diff_risk_floor([change(path)], globs), ("routine", []), path)
        for path in ("scripts/skills.mjs", "scripts/lib/check.mjs", "scripts/AGENTS.md", "scripts/CLAUDE.md", "AGENTS.md",
                     "plugins/cofleet/cli/cofleet/policy.py", "plugins/cofleet/cli/cofleet/ship.py"):
            self.assertEqual(diff_risk_floor([change(path)], globs), ("high", ["repo_rule: " + path]), path)


class Contracts(unittest.TestCase):
    """The path rules of a contract, by their names alone."""

    def test_which_rules_are_for_production(self):
        for rule in ("src/", "src/app/", "packages/a/", "src/a.py", "package.json", "src/docs/", "tools/doc.py"):
            self.assertTrue(is_prod_rule(rule), rule)
        for rule in ("docs/", "Doc/", "documentation/a/", "tests/", "src/test/", "e2e/", "README.md", "src/notes.md", "src/a.test.ts", "tests/a.py"):
            self.assertFalse(is_prod_rule(rule), rule)

    def test_one_that_hardly_bounds_a_run(self):
        files = ["src/%d.py" % number for number in range(MAX_ALLOWED + 1)]
        self.assertEqual(MAX_ALLOWED, 20)
        self.assertEqual(broad_contract(files[:-1]), [])
        [text] = broad_contract(files)
        self.assertIn("21 allowed_paths, more than 20", text)
        for whole in ("src/", "lib/", "packages/"):
            [text] = broad_contract(["docs/", whole, "src/app/"])
            self.assertIn("opens all of %s;" % whole, text)
        for narrow in ("src/app/", "docs/", "tests/", "src", "Makefile"):
            self.assertEqual(broad_contract([narrow]), [], narrow)
        self.assertEqual(len(broad_contract((*files, "src/", "lib/"))), 2, "each of them once, and of any iterable")


class Effective(unittest.TestCase):
    def risk(self, now, history, floor="routine", declared=None):
        return Lineage(Situation(now, history.receipts, floor=(floor, ["x"] if floor == "high" else []), declared=declared)).risk()[0]

    def test_nobody_talks_it_down(self):
        past = History()
        self.assertEqual(self.risk(subject(), past), "routine")
        self.assertEqual(self.risk(subject(), past, "high", "routine"), "high")
        self.assertEqual(self.risk(subject(), past, "routine", "high"), "high")
        past.start(subject(1), risk="high")
        self.assertEqual(self.risk(subject(2), past, "routine", "routine"), "high")

    def test_a_waiver_takes_the_floor_away_for_one_tree(self):
        past = History()
        past.start(subject(1), risk="high")
        past.waive(subject(1), "risk_floor")
        self.assertEqual(self.risk(subject(1), past, "high"), "routine")
        self.assertEqual(self.risk(subject(1), past, "high", "high"), "high")
        self.assertEqual(self.risk(subject(2), past, "high"), "high")


class InARepository(RepoCase):
    def test_an_attribute_does_not_hide_code(self):
        self.commit("hide", {".gitattributes": "*.py -diff\n", "src/new.py": "x = 1\n" * 500})
        found = self.swarm("verify", "--json").result()
        self.assertEqual(found["risk"], "high")
        self.assertIn("binary_code: src/new.py", found["reasons"])

    def test_nor_does_one_make_a_text_of_a_program(self):
        """With `diff` git counts lines in it, as if somebody could read them."""
        self.commit("hide", {".gitattributes": "*.bin diff\n", "src/tool.bin": b"a\0b\n"})
        found = self.swarm("verify", "--json").result()
        self.assertEqual((found["risk"], found["reasons"]), ("high", ["binary_code: src/tool.bin"]))

    def test_the_target_says_what_else_is_high_and_the_change_does_not(self):
        self.commit("rules", {".cofleet.json": '{"schema_version":1,"high_risk_paths":["docs/**"]}'})
        self.publish()
        self.commit("change", {"docs/a.md": "b\n", ".cofleet.json": '{"schema_version":1}'})
        self.assertIn("repo_rule: docs/a.md", self.swarm("verify", "--json").result()["reasons"])

    def test_non_markdown_prompt_file_is_not_prose(self):
        from cofleet.risk import is_prose
        self.assertFalse(is_prose("skills/a/prompts/system.txt"))
        self.assertEqual(diff_risk_floor([change("skills/a/prompts/system.txt")])[0], "routine")


if __name__ == "__main__":
    unittest.main()
