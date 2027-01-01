import sys; sys.dont_write_bytecode = True
import unittest

from _support import History, finding, report, subject

from ahoo_swarm import base, schema
from ahoo_swarm.base import SwarmError


def wrong(value, form):
    return list(schema.errors(value, form))


class Keywords(unittest.TestCase):
    def test_each_keyword_takes_what_fits_and_refuses_what_does_not(self):
        table = [
            ({"type": "string"}, "a", 1), ({"type": ["string", "null"]}, None, 1), ({"type": "object"}, {}, []), ({"type": "array"}, [], {}),
            ({"type": "boolean"}, True, 1), ({"type": "null"}, None, False), ({"type": "number"}, 1.5, "1"), ({"type": "integer"}, 3, 3.5),
            ({"enum": ["a", None]}, None, "b"), ({"const": 1}, 1, 2), ({"required": ["a"]}, {"a": 1}, {}),
            ({"properties": {"a": {"type": "string"}}}, {"a": "x"}, {"a": 1}),
            ({"properties": {"a": {}}, "additionalProperties": False}, {"a": 1}, {"b": 1}),
            ({"additionalProperties": {"type": "string"}}, {"b": "x"}, {"b": 1}),
            ({"propertyNames": {"pattern": "^a$"}}, {"a": 1}, {"b": 1}),
            ({"items": {"type": "string"}}, ["a"], ["a", 1]), ({"minItems": 1}, [1], []), ({"maxItems": 1}, [1], [1, 2]),
            ({"minLength": 2}, "ab", "a"), ({"maxLength": 2}, "ab", "abc"), ({"minimum": 1}, 1, 0), ({"maximum": 1}, 1, 2),
            ({"exclusiveMinimum": 0}, 0.1, 0), ({"pattern": "b"}, "abc", "ac"),
            ({"oneOf": [{"type": "string"}, {"type": "null"}]}, None, 1), ({"$defs": {"x": {"const": 1}}, "$ref": "#/$defs/x"}, 1, 2),
        ]
        for form, good, bad in table:
            self.assertEqual(wrong(good, form), [], form)
            self.assertNotEqual(wrong(bad, form), [], form)
        used = {key for form, _, _ in table for key in form}
        self.assertEqual(used | {"$schema", "title", "description"}, set(schema.CHECKS) | schema.NOTES)

    def test_a_keyword_that_nothing_checks_is_an_error(self):
        with self.assertRaises(SwarmError):
            wrong({}, {"type": "object", "patternProperties": {}})
        with self.assertRaises(SwarmError):
            wrong({"a": 1}, {"properties": {"a": {"format": "date"}}})

    def test_true_is_no_number_and_one_is_not_true(self):
        self.assertNotEqual(wrong(True, {"type": "integer"}), [])
        self.assertNotEqual(wrong(True, {"type": "number"}), [])
        self.assertNotEqual(wrong(True, {"const": 1}), [])
        self.assertNotEqual(wrong(1, {"enum": [True]}), [])

    def test_what_is_no_number_of_json_is_refused(self):
        for value in (float("nan"), float("inf")):
            self.assertNotEqual(wrong(value, {}), [])
        for text in ("NaN", '{"a":Infinity}', "-Infinity", '{"a":1,"a":2}', "[" * 100000):
            with self.assertRaises(ValueError):
                base.parse_json(text)

    def test_a_pattern_ends_where_the_text_ends(self):
        self.assertNotEqual(wrong("unit\n", {"pattern": "^[a-z]+$"}), [])

    def test_more_than_one_form_that_fits_is_refused(self):
        self.assertNotEqual(wrong("a", {"oneOf": [{"type": "string"}, {"minLength": 1}]}), [])

    def test_huge_json_integers_do_not_overflow(self):
        huge = 10**400
        self.assertEqual(wrong(huge, {"type": "number", "minimum": 0, "exclusiveMinimum": 0}), [])
        self.assertNotEqual(wrong(huge, {"type": "number", "maximum": 14400}), [])
        self.assertNotEqual(wrong(-huge, {"type": "number", "minimum": 0}), [])
        self.assertNotEqual(wrong(-huge, {"type": "number", "exclusiveMinimum": 0}), [])


class Schemas(unittest.TestCase):
    def receipt(self, **more):
        body = {"action": "armed", "target_ref": "refs/heads/main", "reason": "it does not compile"}
        value = {"schema_version": 1, "kind": "main_broken", "id": "m-" + "0" * 16, "created_ns": 1, "repo_id": "a/b", "cli_version": "1",
                 "state_overridden": False, "subject": None, "body": body, "digest": "0" * 64}
        return dict(value, **more)

    def test_every_schema_uses_only_what_is_checked(self):
        def visit(form):
            self.assertEqual(set(form) - set(schema.CHECKS) - schema.NOTES, set())
            for key in ("properties", "$defs"):
                for one in form.get(key, {}).values():
                    visit(one)
            for key in ("items", "additionalProperties", "propertyNames"):
                if isinstance(form.get(key), dict):
                    visit(form[key])
            for one in form.get("oneOf", []):
                visit(one)

        for name in ("report", "receipt", "config", "repo-config", "repos", "contract", "outcome", "plan", "shipped"):
            visit(schema.load(name + ".schema.json"))

    def test_a_gate_looks_the_same_wherever_it_is_declared(self):
        target, own = schema.load("repo-config.schema.json")["properties"]["gates"], schema.load("repos.schema.json")
        entry = own["properties"]["repos"]["additionalProperties"]["properties"]
        self.assertEqual(own["$defs"]["gate"], target["additionalProperties"])
        self.assertEqual(entry["gates"]["propertyNames"], target["propertyNames"])

    def test_gate_paths_validation(self):
        good = {"schema_version": 1, "gates": {"core": {"argv": ["npm", "test"], "paths": ["src/**", "docs/*.md"]}}}
        self.assertEqual(schema.check(good, "repo-config.schema.json"), [])
        self.assertEqual(schema.check({"schema_version": 1, "repos": {"a/b": {"gates": good["gates"]}}}, "repos.schema.json"), [])
        for bad_paths in ([], [""], [1], "src/**"):
            bad = {"schema_version": 1, "gates": {"core": {"argv": ["npm", "test"], "paths": bad_paths}}}
            self.assertNotEqual(schema.check(bad, "repo-config.schema.json"), [], bad_paths)

    def test_an_error_is_about_the_kind_that_was_meant(self):
        self.assertEqual(schema.check(self.receipt(), "receipt.schema.json"), [])
        body = {"action": "armed", "target_ref": "refs/heads/main", "reason": "short"}
        found = schema.check(self.receipt(body=body), "receipt.schema.json")
        self.assertEqual(len(found), 1, found)
        self.assertIn("$.body.reason", found[0])
        self.assertIn("no known kind", " ".join(schema.check(self.receipt(kind="other"), "receipt.schema.json")))

    def test_a_receipt_takes_no_unknown_key_anywhere(self):
        self.assertNotEqual(schema.check(self.receipt(more=1), "receipt.schema.json"), [])
        body = dict(self.receipt()["body"], more=1)
        self.assertNotEqual(schema.check(self.receipt(body=body), "receipt.schema.json"), [])

    def test_the_model_that_answered_has_a_name_or_is_unknown(self):
        form = schema.load("receipt.schema.json")["$defs"]["review"]["properties"]["observed_model"]
        for value, fits in (("claude-opus-5-6", True), (None, True), ("", False), (1, False)):
            self.assertEqual(wrong(value, form) == [], fits, value)

    def test_what_a_run_has_used(self):
        whole = schema.load("receipt.schema.json")
        review, started = (whole["$defs"][name] for name in ("review", "started"))
        self.assertIn("usage", review["required"])
        self.assertIn("timeout_sec", started["required"])

        def fits(value, form):
            return not list(schema.errors(value, form, "$", whole))

        usage = {"input_tokens": 0, "output_tokens": 1, "cache_read_tokens": 2, "cache_creation_tokens": 3, "num_turns": 4, "cost_estimated_from_partial": True}
        form = review["properties"]["usage"]
        self.assertTrue(fits(usage, form) and fits(None, form))
        for key in usage:
            self.assertFalse(fits({name: value for name, value in usage.items() if name != key}, form), key)
            for value in (-1, 1.5, "1", None):
                self.assertFalse(fits(dict(usage, **{key: value}), form), (key, value))
        self.assertFalse(fits(dict(usage, thinking_tokens=1), form))
        for value, expected in ((1, True), (14400, True), (0, False), (None, False), (2.5, False)):
            self.assertEqual(fits(value, started["properties"]["timeout_sec"]), expected, value)

    def test_a_gate_may_have_another_command_for_the_merge(self):
        def fits(**more):
            return not schema.check({"schema_version": 1, "gates": {"unit": dict({"argv": ["npm", "test"]}, **more)}}, "repo-config.schema.json")

        self.assertTrue(fits() and fits(merged_argv=["sh", "merged.sh"]))
        for value in ([], "sh merged.sh", [""], [1], None):
            self.assertFalse(fits(merged_argv=value), value)
        self.assertNotEqual(schema.check({"schema_version": 1, "gates": {"unit": {"merged_argv": ["true"]}}}, "repo-config.schema.json"), [], "one for HEAD is needed")

    def test_a_report_that_is_whole_fits_and_one_that_is_not_does_not(self):
        good = report("changes_requested", [finding()], {"f-" + "a" * 12: "fixed"}, [{"surface": "x", "material": True, "reason": ""}])
        self.assertEqual(schema.check(good, "report.schema.json"), [])
        for key, value in {"view_token": "A" * 32, "verdict": "fine", "summary": "", "findings": [dict(finding(), severity="low")],
                           "prior_dispositions": [{"uid": "f-1", "status": "fixed", "rationale": "x" * 20}], "not_checked": [{}]}.items():
            self.assertNotEqual(schema.check(dict(good, **{key: value}), "report.schema.json"), [], key)
        for key in good:
            self.assertNotEqual(schema.check({k: v for k, v in good.items() if k != key}, "report.schema.json"), [], key)

    def test_the_subjects_of_the_other_tests_are_like_real_ones(self):
        waiver = {"hold": "run_cap", "finding_uids": [], "gate_ids": [], "reason": "long enough", "confirmation": {"method": "tty", "at_ns": 1}}
        value = self.receipt(kind="waiver", id="w-" + "0" * 16, subject=subject(), body=waiver)
        self.assertEqual(schema.check(value, "receipt.schema.json"), [])
        for gaps, fits in ((None, True), (["logo.png (binary)"], True), ([1], False), ("logo.png", False)):
            self.assertEqual(schema.check(dict(value, body=dict(waiver, gaps=gaps)), "receipt.schema.json") == [], fits, gaps)
        self.assertEqual(History().review(subject())["kind"], "review")


if __name__ == "__main__":
    unittest.main()
