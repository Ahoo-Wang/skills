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
