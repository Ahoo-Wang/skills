import sys; sys.dont_write_bytecode = True
import json
import os
import shlex
import stat
import time
import unicodedata
import unittest

from _support import CLI, PLUGIN, RepoCase, TempCase, finding, gap, report, tree_hash

from cofleet import review, view

FAMILY = ("--host-family", "gemini", "--host-model", "a-model")
IMPORT = ("review", "--import-host-report")


class Settle(TempCase):
    """What a report comes to: its findings decide, and not the word of the reviewer."""

    def settle(self, verdict, *findings, prior=None):
        found = report(verdict, findings, prior)
        outcome, _, index = review.settle(found, "s-" + "0" * 16, tuple(prior or {}), {"src/a.py"})
        return outcome, [entry["blocking"] for entry in index]

    def test_what_blocks(self):
        for severity, evidence, expected in (
            ("critical", "traced", True), ("critical", "suspected", True), ("high", "traced", True), ("high", "suspected", True),
            ("medium", "traced", False), ("medium", "suspected", False), ("minor", "traced", False), ("minor", "suspected", False),
        ):
            one = finding("F1", severity, evidence=evidence)
            self.assertIs(review._blocks(one), expected, (severity, evidence))
            for verdict in ("approved", "changes_requested"):
                self.assertEqual(self.settle(verdict, one), ("changes_requested" if expected else "approved", [expected]), (verdict, severity, evidence))

    def test_without_a_finding_a_wish_for_changes_stays_one(self):
        self.assertEqual(self.settle("changes_requested"), ("changes_requested", []))
        self.assertEqual(self.settle("approved"), ("approved", []))

    def test_what_is_open_from_before_stays_open(self):
        advice, uid = finding("F1", "medium", evidence="suspected"), "f-" + "a" * 12
        for verdict in ("approved", "changes_requested"):
            self.assertEqual(self.settle(verdict, advice, prior={uid: "open"}), ("changes_requested", [False]))
            for said in ("fixed", "withdrawn"):
                self.assertEqual(self.settle(verdict, advice, prior={uid: said}), ("approved", [False]))
        self.assertEqual(self.settle("changes_requested", prior={uid: "fixed"}), ("changes_requested", []))

    def test_the_file_of_a_finding_is_spelled_as_git_has_it(self):
        """What has been mended, and what nobody could read, is told by that name."""
        composed, apart = (unicodedata.normalize(form, "src/caf\u00e9.py") for form in ("NFC", "NFD"))
        ring, angstrom, either = "src/\u00c5.py", "src/\u212b.py", "src/A\u030a.py"
        for name, paths, expected in (
            (composed, {apart}, apart), (apart, {composed}, composed), ("files/" + composed, {apart}, apart), ("./base/" + composed, {apart}, apart),
            (composed, {composed, apart}, composed), (ring, {ring, angstrom}, ring), (either, {ring, angstrom}, either), ("files/src/a.py", {"src/a.py"}, "src/a.py"),
            ("src/z.py", {"src/a.py"}, "src/z.py"), ("", {"src/a.py"}, ""),
        ):
            _, settled, _ = review.settle(report("changes_requested", [finding(file=name)]), "s-" + "0" * 16, (), paths)
            self.assertEqual(settled["findings"][0]["file"], expected, (ascii(name), sorted(map(ascii, paths))))

    def test_a_redesign_is_no_advice(self):
        advice = finding("F1", "medium", evidence="suspected")
        self.assertEqual(self.settle("redesign_required", advice), ("redesign_required", [False, True]), "one that blocks is added")
        self.assertEqual(self.settle("redesign_required", finding()), ("redesign_required", [True]))

    def test_what_was_found_in_another_snapshot_is_kept_and_holds_nothing(self):
        for code, blocking in (("token_mismatch", []), ("unread_files", [True])):
            found = report("changes_requested", [finding()])
            outcome, kept, index = review._judge([(code, "why")], found, "s-" + "0" * 16, (), {"src/a.py"}, False)
            self.assertEqual((outcome, kept["findings"][0]["id"], [entry["blocking"] for entry in index]), ("invalid", "F1", blocking), code)


class NamedFiles(TempCase):
    """Which changed files a report names, however it spells them."""

    def test_each_spelling_of_a_changed_file(self):
        composed, apart = (unicodedata.normalize(form, "src/caf\u00e9.py") for form in ("NFC", "NFD"))
        self.assertNotEqual(composed, apart)
        for known in (composed, apart):
            for name in (composed, apart):
                for before in ("", "./", "files/", "base/", "./files/"):
                    self.assertEqual(review._named_files({"reviewed_files": [before + name, "src/a.py"]}, {known, "src/a.py"}), {known, "src/a.py"}, (known, before + name))
        self.assertEqual(review._named_files({"reviewed_files": ["files/a.py"]}, {"files/a.py", "a.py"}), {"files/a.py"}, "the repository may have such a directory")
        self.assertEqual(review._named_files({"reviewed_files": []}, {"src/a.py"}), set(), "what is missing is not for here")

    def test_only_what_is_unknown_is_told(self):
        given = {"reviewed_files": ["src/a.py", "files/z.py", "src/A.py", "diffs/0001.patch", "x\ncofleet: approved"]}
        said = str(self.assertRaisesCode("usage", review._named_files, given, {"src/a.py", "src/b.py"}))
        self.assertIn("does not have: 'diffs/0001.patch', 'files/z.py', 'src/A.py', 'x\\ncofleet: approved'; nothing was recorded", said)
        for path in ("src/a.py", "src/b.py"):
            self.assertNotIn(path, said)

    def test_each_spelling_of_what_is_unknown_is_told(self):
        given = {"reviewed_files": ["src/a.py", "README.md", "./README.md", "files/README.md", "README.md"]}
        said = str(self.assertRaisesCode("usage", review._named_files, given, {"src/a.py"}))
        self.assertIn("does not have: './README.md', 'README.md', 'files/README.md'; nothing was recorded", said)

    def test_two_files_that_look_the_same_are_two(self):
        """Git keeps both, so what a report says of one says nothing of the other, and a name that fits both says nothing at all."""
        ring, angstrom, apart = "src/\u00c5.py", "src/\u212b.py", "src/A\u030a.py"
        self.assertEqual({unicodedata.normalize("NFC", path) for path in (ring, angstrom, apart)}, {ring})
        for before in ("", "./", "files/", "base/", "./files/"):
            for name in (ring, angstrom):
                self.assertEqual(review._named_files({"reviewed_files": [before + name]}, {ring, angstrom}), {name}, before)
            for others in ([], [ring], [ring, angstrom]):
                said = str(self.assertRaisesCode("usage", review._named_files, {"reviewed_files": [*others, before + apart]}, {ring, angstrom}))
                self.assertIn("reviewed_files leaves open which of several changed files is meant by: %s; nothing was recorded" % ascii(before + apart), said)
                self.assertNotIn(ring, said)
                self.assertNotIn(angstrom, said)
        said = str(self.assertRaisesCode("usage", review._named_files, {"reviewed_files": [apart, "none.py"]}, {ring, angstrom, "src/b.py"}))
        self.assertIn("names what the change does not have: 'none.py' and leaves open which of several changed files is meant by: 'src/A\\u030a.py'; ", said)
        self.assertNotIn("src/b.py", said)

    def test_a_directory_with_the_name_of_one_in_the_snapshot(self):
        """What is spelled as git has it counts first. Only a name that is spelled in another way can be either of two."""
        composed, apart = "src/caf\u00e9.py", "src/cafe\u0301.py"
        known = {composed, "files/" + apart}
        for name, meant in (("files/" + composed, composed), ("files/files/" + apart, "files/" + apart), ("files/" + apart, "files/" + apart),
                            ("files/files/" + composed, "files/" + apart), (apart, composed)):
            self.assertEqual(review._named_files({"reviewed_files": [name]}, known), {meant}, ascii(name))
        self.assertRaisesCode("usage", review._named_files, {"reviewed_files": ["files/" + composed]}, {apart, "files/" + apart})


class Family(TempCase):
    def test_the_name_of_a_model_has_to_speak_for_the_usual_one(self):
        """One that speaks for another family, for two of them or for none at all may be of any."""
        others = ("claude-opus-5-6", "us.anthropic.claude-x", "Opus", "sonnet", "gpt-6.3-astra", "GPT", "codex-mini", "o3", "o4-mini", "openai/o1", "gemini-or-claude")
        unknown = ("a-model", "my-custom-critic", "solo3", "proto4", "o", "<model>")
        for model in others + unknown:
            error = self.assertRaisesCode("usage", review.host_family, None, "gemini", model)
            self.assertEqual(str(error), "cannot tell from %s that it is of family gemini; pass --host-family" % model)
        for model in unknown:
            self.assertEqual(review.host_family("gemini", "gemini", model), "gemini", "who says it is believed")
        for model in others:
            self.assertRaisesCode("usage", review.host_family, "gemini", "gemini", model)
        for model in ("Gemini Carbon (High)", "gemini-3-pro"):
            for given in (None, "gemini"):
                self.assertEqual(review.host_family(given, "gemini", model), "gemini", model)

    def test_a_family_that_the_model_contradicts_is_refused(self):
        """Whatever the usual one is: a model of the first family would pass as a second one by a word alone."""
        for given, model, others in (
            ("gemini", "claude-opus-5-6", "claude"), ("gemini", "o3", "openai"), ("claude", "Gemini Carbon (High)", "gemini"), ("openai", "sonnet", "claude"),
            ("gemini", "gemini-or-claude", "claude"), ("openai", "claude-or-gemini", "claude, gemini"),
        ):
            for usual in ("gemini", "claude", "openai"):
                error = self.assertRaisesCode("usage", review.host_family, given, usual, model)
                self.assertEqual(str(error), "--host-family %s contradicts --host-model %s (%s)" % (given, model, others))
        for given, model in (("claude", "claude-opus-5-6"), ("openai", "gpt-6.3-astra"), ("claude", "a-model"), ("openai", None)):
            self.assertEqual(review.host_family(given, "gemini", model), given)

    def test_the_usual_one_is_that_of_the_settings(self):
        for usual, model in (("claude", "claude-opus-5-6"), ("openai", "gpt-6.3-astra")):
            self.assertEqual(review.host_family(None, usual, model), usual)
            for other in ("gemini-3-pro", "a-model"):
                self.assertRaisesCode("usage", review.host_family, None, usual, other)
        self.assertEqual(review.host_family("openai", "claude", None), "openai")

    def test_a_run_counts_for_its_backend_unless_its_model_is_known_to_be_another(self):
        """A gateway may name its models as it likes, so an unknown name says nothing. A known one of others gives no vote for either."""
        for usual, model, family in (
            ("claude", "claude-opus-5-6", "claude"), ("claude", "us.anthropic.claude-x", "claude"), ("claude", "my-custom-critic", "claude"), ("claude", None, "claude"),
            ("claude", "openrouter/anthropic/claude-opus-5-6", "claude"),
            ("claude", "gpt-6.3-astra", "other"), ("claude", "anthropic/gpt-5", "other"), ("claude", "gemini-3-pro", "other"),
            ("openai", "gpt-6.3-astra", "openai"), ("openai", "openai/gpt-6.3-astra", "openai"), ("openai", "claude-opus-5-6", "other"),
            ("openai", "openai/claude-sonnet-4-5", "other"), ("openai", "openai/deepseek-v4", "other"), ("openai", "openai.claude-sonnet-4-5", "other"),
            ("openai", "Qwen/QwQ-32B", "other"), ("claude", "Qwen/QwQ-32B", "other"), ("openai", "mistralai/codestral-2508", "other"),
        ):
            self.assertEqual(review.family_of(usual, model), family, (usual, model))
        self.assertEqual(review.host_family("openai", "gemini", "openai/deepseek-v4"), "other")
        self.assertEqual(review.host_family(None, "gemini", "Qwen/QwQ-32B"), "other")
        self.assertRaisesCode("usage", review.host_family, "openai", "gemini", "openai/claude-sonnet-4-5")

    def test_nobody_is_taken_for_the_usual_one_without_a_word(self):
        for usual in ("gemini", "claude", "openai"):
            error = self.assertRaisesCode("usage", review.host_family, None, usual, None)
            self.assertIn("pass --host-family or --host-model when importing a host report", str(error))


class Host(RepoCase):
    """A second family of models looks at a snapshot, and brings back a report."""

    change = {"src/app.py": "def one():\n    return 2\n", "src/b.py": "b\n"}

    def export(self, *args, author="claude", code=0, **options):
        self.view = os.path.join(self.tmp, "view-%d" % len(os.listdir(self.tmp)))
        ran = self.ok("review", "--author", author, "--export-view", self.view, "--json", *args, code=code, **options)
        self.run_id = ran.result()["run_id"] if not code else None
        return ran

    def answer(self, text=None, **more):
        """The report as the critic of the host gives it, for the snapshot that was exported last."""
        with open(os.path.join(self.view, "index.json"), encoding="utf-8") as handle:
            index = json.load(handle)
        value = report(**dict({"token": index["view_token"], "files": [change["path"] for change in index["changed"]]}, **more))
        return self.put("report.json", (text or "%s").replace("%s", json.dumps(value)))

    def bring(self, code=0, run=None, family=FAMILY, **more):
        return self.ok("review", "--import-host-report", self.answer(**more), "--run", run or self.run_id, *family, code=code)

    def test_out_and_back(self):
        ran = self.export()
        self.assertEqual((ran.done["outcome"], ran.result()["view_path"]), ("exported", self.view))
        self.assertTrue(os.path.isfile(os.path.join(self.view, "files", "src", "b.py")))
        self.assertEqual(self.receipts().states, {self.run_id: "running"})
        self.assertIn("active_review_in_flight", self.ok("verify", code=20).out)
        self.assertEqual(self.bring().done["outcome"], "approved")
        self.assertFalse(os.path.exists(self.view))
        body = self.receipts().of("review")[0]["body"]
        self.assertEqual({key: body[key] for key in ("source", "family", "observed_model", "read_evidence", "cost_usd", "cleanup", "log_path")}, {
            "source": "host", "family": "gemini", "observed_model": "a-model", "read_evidence": "self_report", "cost_usd": None, "cleanup": "not_applicable", "log_path": None})
        self.assertIsNone(body["usage"], "nobody here can see what the host has used")
        self.assertEqual(self.receipts().of("started")[0]["body"]["timeout_sec"], 1800)
        self.assertNotIn("coverage_gaps", ran.result(), "there is no report yet")
        self.ok("verify")

    def test_what_the_critic_did_not_check_is_said_at_once(self):
        self.export()
        ran = self.ok("review", "--json", "--import-host-report", self.answer(not_checked=[gap("the build"), gap("the tone", material=False)]), "--run", self.run_id, *FAMILY)
        self.assertEqual((ran.done["outcome"], ran.result()["coverage_gaps"]), ("approved", 0))
        self.assertIn("not_checked_material: the build", self.ok("verify").out)

    def test_a_picture_and_a_long_line_of_prose_hold_nobody_up(self):
        """Nobody has to name the picture, which nobody can read. The prose is there, so that is another matter."""
        self.commit("more", {"assets/logo.png": b"\x89PNG\r\n\x1a\n" + b"\0" * 32, "docs/guide.md": "word " * 600 + "\n", "src/cjk.py": "# %s\n" % ("\u5b57" * 700)})
        read = ["docs/guide.md", "src/app.py", "src/b.py", "src/cjk.py"]
        self.export()
        self.assertEqual(self.bring(code=70, files=read[1:]).error, "unread_files")
        self.export()
        self.assertEqual(self.bring(files=read).done["outcome"], "approved")
        self.assertEqual(self.receipts().of("review")[-1]["body"]["coverage"], {"changed": 5, "covered": 4, "unread": [], "not_checkable": []})
        self.ok("verify")
        self.commit("tool", {"assets/tool.png": b"\x7fELF" + b"\0" * 32})
        self.export()
        self.bring()
        self.assertIn("coverage_gap: the approval says nothing about: assets/tool.png (binary)", self.ok("verify", code=20).out)

    def test_the_critic_finds_what_goes_along(self):
        """It can read files and list no directory, so index.json names them, and it is told to begin with them."""
        self.put("task.txt", "Return two.\n")
        self.put("notes.txt", "n\n")
        for args, expected in (((), []), (("--task", "../task.txt", "--attach", "../notes.txt"), ["inputs/attach-1/notes.txt", "inputs/task.md"])):
            self.export(*args)
            with open(os.path.join(self.view, "index.json"), encoding="utf-8") as handle:
                index = json.load(handle)
            self.assertEqual(index["inputs"], expected)
            for name in expected:
                self.assertTrue(os.path.isfile(os.path.join(self.view, name)), name)
            self.bring()
        with open(os.path.join(PLUGIN, "agents", "blind-critic.md"), encoding="utf-8") as handle:
            steps = handle.read()
        self.assertLess(steps.index("every file that its `inputs` lists"), steps.index("For every entry in `changed`"))

    def test_a_family_that_wrote_it_does_not_approve_it(self):
        self.export(author="gemini")
        self.bring()
        self.assertIn("review_missing", self.ok("verify", code=20).out)

    def test_both_votes_on_a_change_of_high_risk(self):
        self.on_target({".cofleet.json": '{"schema_version":1,"gates":{"unit":{"argv":["true"]}}}'})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        self.trust()
        self.fake_claude()
        self.export()
        self.bring()
        self.assertIn("review_missing", self.ok("verify", code=20).out)
        self.ok("review", "--author", "claude")
        self.ok("gate", "--id", "unit")
        self.assertIn("risk:   high", self.ok("verify").out)

    def test_the_forms_of_an_answer(self):
        for text in ("```json\n%s\n```\n", "Here it is:\n\n```\n%s\n```\nThat is all.", "\n %s \n"):
            self.export()
            self.bring(text=text)
        self.export()
        for text in ("no json", "```json\n%s\n```\n```json\n{}\n```", '{"more": 1, "report": %s}'):
            self.assertEqual(self.bring(code=70, text=text).error, "schema_invalid")
        self.assertEqual(self.receipts().states[self.run_id], "running", "it can be asked for again")
        self.bring()

    def test_an_answer_about_another_snapshot(self):
        self.export()
        ran = self.bring(code=70, token="1" * 32)
        self.assertEqual((ran.error, ran.done["receipt"]), ("token_mismatch", None))
        self.assertTrue(os.path.isdir(self.view))

    def test_an_answer_that_names_no_snapshot(self):
        """The CLI puts the token into the reports of its own runs alone. The critic of the host has to bring it."""
        self.export()
        path = self.answer()
        with open(path, encoding="utf-8") as handle:
            said = json.load(handle)
        del said["view_token"]
        self.put(path, json.dumps(said))
        for run in (("--run", self.run_id), ()):
            ran = self.ok(*IMPORT, path, *run, *FAMILY, code=70)
            self.assertEqual((ran.error, ran.done["receipt"]), ("schema_invalid", None), run)
            self.assertIn("lacks view_token", ran.err)
        self.assertEqual(self.receipts().states, {self.run_id: "running"})
        self.assertTrue(os.path.isdir(self.view))

    def test_each_run_takes_one_report(self):
        self.export()
        path = self.answer()
        call = ("review", "--import-host-report", path, "--run", self.run_id, *FAMILY)
        self.ok(*call)
        count = len(self.receipts().receipts)
        self.assertEqual(self.ok(*call, code=64).error, "usage")
        self.assertEqual(self.ok(*call[:4], "s-" + "0" * 16, *FAMILY, code=64).error, "usage")
        self.assertEqual(len(self.receipts().receipts), count)

    def test_it_is_about_what_was_exported_wherever_head_is(self):
        self.export()
        tree = self.git("rev-parse", "HEAD^{tree}")
        self.commit("later", {"c.txt": "c\n"})
        self.bring()
        self.assertEqual(self.receipts().of("review")[0]["subject"]["head_tree"], tree)
        self.assertIn("review_missing", self.ok("verify", code=20).out)

    def test_a_file_that_the_report_does_not_name(self):
        self.export()
        ran = self.bring(code=70, files=["src/app.py"])
        self.assertEqual((ran.error, self.receipts().of("review")[0]["body"]["outcome"]), ("unread_files", "invalid"))
        self.assertIn("src/b.py", ran.err)
        self.assertFalse(os.path.exists(self.view))
        self.assertEqual(self.receipts().states, {self.run_id: "finished"}, "it has used up its run")
        self.export()
        self.bring(files=["files/src/app.py", "./src/b.py"])

    def test_a_file_that_the_change_does_not_have(self):
        """A slip in a path costs no run: the same report is taken once it is mended."""
        self.export()
        before = tree_hash(self.state, self.view)
        for files, unknown in (
            (["src/app.py", "src/bb.py"], "'src/bb.py'"), (["src/app.py", "src/b.py", "README.md"], "'README.md'"),
            (["src/app.py", "src/b.py", "files/docs/a.md", "none.py"], "'files/docs/a.md', 'none.py'"),
            (["src/app.py", "src/b.py", "README.md", "./README.md"], "'./README.md', 'README.md'"),
        ):
            ran = self.bring(code=64, files=files)
            self.assertEqual((ran.error, ran.done["outcome"], ran.done["receipt"]), ("usage", "refused", None), files)
            self.assertIn("reviewed_files names what the change does not have: %s; " % unknown, ran.err)
            for path in self.change:
                self.assertNotIn(path, ran.err, "nobody is told what to add")
            self.assertEqual(tree_hash(self.state, self.view), before, files)
            self.assertEqual(self.receipts().states, {self.run_id: "running"})
        self.assertEqual(self.bring().done["outcome"], "approved")
        self.assertFalse(os.path.exists(self.view))
        self.assertEqual(len(self.receipts().of("review")), 1)
        self.ok("verify")

    def commit_names(self, add, remove=()):
        """A commit that adds and removes files, with their names just as they are spelled here. It goes past the worktree, because git on
        a Mac may spell there in its own way."""
        blob = self.git("hash-object", "-w", "--stdin", data=b"x\n")
        rows = ["100644 %s\t%s\0" % (blob, path) for path in add] + ["0 %s\t%s\0" % ("0" * 40, path) for path in remove]
        self.git("update-index", "-z", "--index-info", data="".join(rows).encode("utf-8"))
        self.git("commit", "-q", "-m", "names")

    def test_two_changed_files_that_look_the_same(self):
        """One goes and the other comes, so that the snapshot can hold both. One name that fits either is no word about the two."""
        ring, angstrom = "src/\u00c5.py", "src/\u212b.py"
        self.commit_names(add=[ring])
        self.publish()
        self.commit_names(add=[angstrom], remove=[ring])
        self.export()
        before = tree_hash(self.state, self.view)
        ran = self.bring(code=64, files=["files/src/A\u030a.py"])
        self.assertEqual((ran.error, ran.done["outcome"], ran.done["receipt"]), ("usage", "refused", None))
        self.assertIn("leaves open which of several changed files is meant by: 'files/src/A\\u030a.py'; nothing was recorded", ran.err)
        self.assertEqual(tree_hash(self.state, self.view), before)
        self.assertEqual(self.receipts().states, {self.run_id: "running"})
        self.assertEqual(self.bring(files=["base/" + ring, "files/" + angstrom]).done["outcome"], "approved")
        self.assertEqual(self.receipts().of("review")[-1]["body"]["coverage"], {"changed": 2, "covered": 2, "unread": [], "not_checkable": []})
        self.export()
        self.assertEqual(self.bring(code=70, files=[ring]).error, "unread_files")
        self.assertEqual(self.receipts().of("review")[-1]["body"]["coverage"]["unread"], [angstrom], "to name one is not to name the other")

    def test_a_changed_file_below_a_directory_named_files(self):
        """With files/ in front the first one looks like the second, and is not taken for it."""
        composed, apart = "src/caf\u00e9.py", "files/src/cafe\u0301.py"
        self.publish()
        self.commit_names(add=[composed, apart])
        self.export()
        self.assertEqual(self.bring(files=["files/" + composed, "files/" + apart]).done["outcome"], "approved")
        self.assertEqual(self.receipts().of("review")[0]["body"]["coverage"], {"changed": 2, "covered": 2, "unread": [], "not_checkable": []})

    def test_a_finding_in_a_file_that_git_spells_in_another_way(self):
        composed, apart = "src/caf\u00e9.py", "src/cafe\u0301.py"
        self.publish()
        self.commit_names(add=[apart])
        self.export()
        self.bring(code=10, verdict="changes_requested", files=[composed], findings=[finding(file="files/" + composed)])
        self.assertEqual([one["file"] for one in self.receipts().of("review")[0]["body"]["report"]["findings"]], [apart])

    def test_a_report_about_another_snapshot_is_told_so_first(self):
        """What such a one names says nothing about this change."""
        self.export()
        path = self.answer(token="1" * 32, files=["none.py"])
        for run in (("--run", self.run_id), ()):
            ran = self.ok(*IMPORT, path, *run, *FAMILY, code=70)
            self.assertEqual((ran.error, ran.done["receipt"]), ("token_mismatch", None), run)
            self.assertNotIn("none.py", ran.err)
        self.assertEqual(self.receipts().states, {self.run_id: "running"})

    def test_how_long_the_host_took(self):
        """From the export to the import: nobody here sees more of it."""
        self.export()
        time.sleep(0.05)
        self.bring()
        [started], [done] = self.receipts().of("started"), self.receipts().of("review")
        between = (done["created_ns"] - started["created_ns"]) // 1_000_000
        self.assertTrue(50 <= done["body"]["duration_ms"] <= between, (done["body"]["duration_ms"], between))

    def test_a_change_that_is_too_large_is_told_before_a_run_begins(self):
        """On stderr, so that --json still gives one line before the last one. It holds nothing."""
        said = "cofleet: warning: oversized_pr_warning: "
        self.trust()
        self.fake_claude()
        for more, is_large in ((23, False), (1, True)):  # with the two of the change these are 25 files, and then 26
            self.commit("more", {"src/more-%d-%d.py" % (more, number): "x\n" for number in range(more)})
            for ran, outcome in ((self.export(), "exported"), (self.ok("review", "--author", "claude", "--json"), "approved")):
                self.assertEqual(said in ran.err, is_large, str(ran))
                self.assertEqual((ran.done["outcome"], len(ran.out.splitlines())), (outcome, 2), str(ran))
                self.assertIn("run_id", ran.result())
        self.assertIn("across 26 changed files (threshold >1500 lines or >25 files); split into smaller single-topic PRs", ran.err)
        ran = self.export(code=20)
        self.assertEqual((ran.error, said in ran.err), ("active_review_in_flight", True), "it comes before anything that refuses the run")

    def expire(self, run_id):
        """The time of an exported run is over."""
        from cofleet.receipts import Store, digest_of
        folder = os.path.join(Store("git.example.com/team/app").folder, "receipts")
        path = os.path.join(folder, next(name for name in os.listdir(folder) if run_id in name))
        with open(path, encoding="utf-8") as handle:
            receipt = json.load(handle)
        receipt["body"]["deadline_ns"] = 1
        receipt["digest"] = digest_of(receipt)
        self.put(path, json.dumps(receipt), 0o600)

    def test_the_time_is_over(self):
        self.export()
        self.expire(self.run_id)
        ran = self.bring(code=64)
        self.assertIn("export again", ran.err)
        self.assertFalse(os.path.exists(self.view), "nobody needs it any more")
        self.assertIn("ended without a result", self.ok("verify", code=20).out)

    def test_what_is_left_of_a_run_whose_time_is_over_goes_and_nothing_else(self):
        views = {}
        for name in ("over", "taken", "linked", "alive"):
            self.commit(name, {name: "x\n"})
            self.export()
            views[name] = self.view
            if name != "alive":
                self.expire(self.run_id)
        self.put(os.path.join(views["taken"], ".cofleet-view"), "my own notes\n")
        aside = os.path.join(self.tmp, "aside")
        os.rename(views["linked"], aside)
        os.symlink(aside, views["linked"])
        unrelated = self.put("unrelated/notes.txt", "x\n")
        before = tree_hash(self.tmp)
        self.ok("verify", code=20)
        self.assertEqual(tree_hash(self.tmp), before, "to look deletes nothing")
        self.commit("next", {"next": "x\n"})
        self.export()
        self.assertEqual({name: os.path.exists(path) for name, path in views.items()}, {"over": False, "taken": True, "linked": True, "alive": True})
        self.assertTrue(os.path.isfile(os.path.join(aside, "index.json")) and os.path.isfile(unrelated))

    def test_its_findings_block_and_a_later_look_settles_them(self):
        self.export()
        ran = self.bring(code=10, verdict="changes_requested", findings=[finding(file="src/b.py")])
        self.assertEqual(ran.done["outcome"], "changes_requested")
        uid = self.receipts().of("review")[0]["body"]["finding_index"][0]["uid"]
        self.commit("fix", {"src/b.py": "better\n"})
        self.export("--delta")
        with open(os.path.join(self.view, "prior.json"), encoding="utf-8") as handle:
            self.assertEqual([row["uid"] for row in json.load(handle)], [uid])
        self.assertEqual(self.bring(code=70).error, "schema_invalid")
        self.bring(dispositions={uid: "fixed"})
        self.assertIn("1 holds: review_missing", self.ok("verify", code=20).err, "it knew what was found, so it approves nothing")
        self.export()
        self.bring()
        self.ok("verify")

    def test_a_redesign_finds_its_place_among_as_many_findings_as_fit(self):
        """None of them blocks, so one that does is added: with an id that no other has, and still no more than 200."""
        self.export()
        name = "redesign-%s-" % self.run_id[2:10]
        minor = [finding(id_, "minor", "src/b.py") for id_ in (name + "1", *("F%d" % number for number in range(199)))]
        ran = self.bring(code=10, verdict="redesign_required", findings=minor)
        self.assertEqual(ran.done["outcome"], "redesign_required")
        body = self.receipts().of("review")[0]["body"]
        ids = [one["id"] for one in body["report"]["findings"]]
        self.assertEqual(ids, [one["id"] for one in minor[:199]] + [name + "2"])
        self.assertEqual([entry["id"] for entry in body["finding_index"] if entry["blocking"]], [name + "2"])
        self.assertIn("The approach has to change", self.ok("verify", code=20).out)

    def test_a_blank_name_of_a_model_is_none(self):
        self.export()
        self.bring(family=("--host-family", "gemini", "--host-model", " "))
        self.assertIsNone(self.receipts().of("review")[0]["body"]["observed_model"])

    def test_where_it_may_be_written(self):
        for place in (self.tmp, os.path.join(self.repo, "view"), os.path.join(self.repo, ".git", "view"), os.path.join(self.tmp, "none", "view")):
            before = tree_hash(self.tmp)
            self.assertEqual(self.ok("review", "--author", "claude", "--export-view", place, code=64).error, "usage", place)
            self.assertEqual(tree_hash(self.tmp), before)

    def test_what_does_not_go_out(self):
        self.trust(host={"enabled": False})
        self.assertEqual(self.export(code=22).error, "independent_reviewer_unavailable")
        self.trust(review={"run_cap": 1})
        self.put("secret.txt", "gl" + "pat-" + "aZ3kP9qL2mX7vB5nR8tY")
        self.assertEqual(self.export("--task", "../secret.txt", code=20).error, "pre_disclosure_secret")
        self.assertFalse(os.path.exists(self.view))
        self.assertEqual(self.receipts().receipts, [])
        for number in range(3):
            self.export()
            self.commit("more", {"c.txt": "%d\n" % number})
        ran = self.export(code=21)
        self.assertEqual(ran.error, "run_cap", "an export costs nothing, but three times the cap is the end for them as well")
        self.assertIn("3 runs of every kind", ran.err)
        self.assertFalse(os.path.exists(self.view))

    def test_a_snapshot_that_somebody_has_replaced(self):
        self.export()
        self.put(os.path.join(self.view, ".cofleet-view"), "s-" + "0" * 16)
        self.bring()
        self.assertTrue(os.path.isdir(self.view), "only the one of this run is deleted")

    def test_calls_that_are_wrong(self):
        self.export()
        path = self.answer()
        for args in (("--run", self.run_id, *FAMILY, "--author", "human"), ("--run", self.run_id, *FAMILY, "--delta"),
                     ("--run", self.run_id, "--host-family", "human"), ("--run", self.run_id, *FAMILY, "--timeout", "60"),
                     ("--run", self.run_id, *FAMILY, "--max-usd", "5"), ("--run", self.run_id, *FAMILY, "--max-usd", "0"),
                     ("--export-view", *FAMILY), ("--export-view", "", *FAMILY), ("--run", "", *FAMILY), ("--author", "human", *FAMILY)):
            self.assertEqual(self.ok(*IMPORT, path, *args, code=64).error, "usage", args)
        for args in ((), ("--run", self.run_id), ("--host-model", " ")):
            ran = self.ok(*IMPORT, path, *args, code=64)
            self.assertEqual(ran.error, "usage", args)
            self.assertIn("pass --host-family or --host-model", ran.err)
        self.assertEqual(self.receipts().states, {self.run_id: "running"})
        self.assertEqual(self.export("--model", "opus", code=64).error, "usage")
        self.assertEqual(self.ok("review", "--author", "human", "--export-view", "--model", "opus", code=64).error, "usage")

    def test_the_run_can_be_left_out_and_either_the_family_or_the_model(self):
        carbon = ("--host-model", "Gemini Carbon (High)")
        for args, model in ((carbon, carbon[1]), (("--host-family", "gemini"), None), (FAMILY, "a-model"), ((*carbon, "--run"), carbon[1])):
            self.export()
            self.ok(*IMPORT, self.answer(), *args, *((self.run_id,) if args[-1] == "--run" else ()))
            body = self.receipts().of("review")[-1]["body"]
            self.assertEqual((body["run_id"], body["family"], body["observed_model"], body["outcome"]), (self.run_id, "gemini", model, "approved"), args)
        self.ok("verify")

    def test_a_snapshot_with_a_place_of_its_own(self):
        """Nobody has to name a directory, and the command for the way back wants nothing but who the critic is."""
        for named in ((), (os.path.join(self.tmp, "the critic's view"),)):
            ran = self.ok("review", "--author", "claude", "--export-view", *named)
            self.assertEqual(ran.done["outcome"], "exported")
            self.run_id = self.receipts().of("started")[-1]["id"]
            self.view = named[0] if named else os.path.join(view.views_dir(), "host-" + self.run_id)
            self.assertIn("\nview:     %s\n" % self.view, ran.out)
            self.assertEqual(stat.S_IMODE(os.stat(self.view).st_mode), 0o700)
            line = next(row for row in ran.out.splitlines() if row.startswith("import: "))
            words = shlex.split(line.partition(":")[2])
            self.assertTrue(os.path.samefile(words[3], CLI), line)
            self.assertEqual(words[4:], [*IMPORT, os.path.join(self.view, "report.json"), "--run", self.run_id,
                                         "--host-family", "<claude|gemini|openai>", "--host-model", "<model>"])
            os.rename(self.answer(), words[6])
            for left in (words[4:], [*words[4:9], "--host-model", "<model>"], [*words[4:9], "--host-model", "claude-opus-5-6"]):
                self.assertEqual(self.ok(*left, code=64).error, "usage", "the hint takes no family for granted")
            self.assertEqual(self.ok(*words[4:10], "gemini", *words[11:]).done["outcome"], "approved")
            self.assertFalse(os.path.exists(self.view), "the report has gone with it, and stands in the receipt")
        self.assertEqual(os.listdir(view.views_dir()), [])
        self.assertEqual([run["body"]["source"] for run in self.receipts().of("started")], ["host", "host"])

    def test_an_empty_name_starts_no_run(self):
        """As when a variable of a script is not set. What was meant to be free must not become a run that is paid for."""
        self.trust()
        self.fake_claude()
        for args in (("--export-view", ""), ("--export-view=",), ("--export-view", "  "), ("--import-host-report", ""), ("--run", ""), ("--host-model", "")):
            self.assertEqual(self.ok("review", "--author", "claude", *args, code=64).error, "usage", args)
        self.assertEqual(self.ok(*IMPORT, "", *FAMILY, code=64).error, "usage")
        self.ok("review", "--author", "claude", "--export-view")
        self.assertEqual(self.calls(), [])
        self.assertEqual([run["body"]["source"] for run in self.receipts().of("started")], ["host"])

    def test_a_report_finds_its_run_by_its_token(self):
        exported = []
        for name in ("one", "two"):
            self.commit(name, {name: "x\n"})
            self.export()
            exported.append((self.view, self.run_id))
        self.assertEqual(set(self.receipts().states.values()), {"running"})
        for self.view, run_id in exported:
            path = self.answer()
            self.ok(*IMPORT, path, "--host-model", "gemini-3-pro")
            body = self.receipts().of("review")[-1]["body"]
            self.assertEqual((body["run_id"], body["family"], body["observed_model"]), (run_id, "gemini", "gemini-3-pro"))
        count = len(self.receipts().receipts)
        self.assertIn("run %s has a report already" % run_id, self.ok(*IMPORT, path, *FAMILY, code=64).err)
        self.assertEqual(len(self.receipts().receipts), count)

    def test_a_report_that_belongs_to_no_run(self):
        self.export()
        before = tree_hash(self.state)
        ran = self.ok(*IMPORT, self.answer(token="1" * 32), *FAMILY, code=70)
        self.assertEqual((ran.error, ran.done["receipt"]), ("token_mismatch", None))
        self.assertEqual(tree_hash(self.state), before)
        self.assertTrue(os.path.isdir(self.view))
        self.assertEqual(self.ok(*IMPORT, self.answer(text="no json"), *FAMILY, code=70).error, "schema_invalid")
        self.ok(*IMPORT, self.answer(), *FAMILY)

    def test_a_report_that_came_too_late_also_when_it_lies_in_the_view(self):
        self.ok("review", "--author", "claude", "--export-view")
        self.run_id = self.receipts().of("started")[0]["id"]
        self.view = os.path.join(view.views_dir(), "host-" + self.run_id)
        path = os.path.join(self.view, "report.json")
        os.rename(self.answer(), path)
        self.expire(self.run_id)
        ran = self.ok(*IMPORT, path, *FAMILY, code=64)
        self.assertIn("the time of run %s is over; export again" % self.run_id, ran.err)
        self.assertFalse(os.path.exists(self.view))
        self.assertEqual(self.receipts().of("review"), [])

    def test_a_critic_of_the_first_family_does_not_pass_as_a_second_one(self):
        self.export()
        path = self.answer()
        ran = self.ok(*IMPORT, path, "--host-model", "claude-opus-5-6", code=64)
        self.assertEqual(ran.error, "usage")
        self.assertIn("--host-family", ran.err)
        self.assertEqual(self.receipts().states, {self.run_id: "running"}, "it can be brought once more")
        self.ok(*IMPORT, path, "--host-model", "claude-opus-5-6", "--host-family", "claude")
        self.assertEqual(self.receipts().of("review")[0]["body"]["family"], "claude")
        self.trust(host={"family": "openai"})
        self.export()
        path = self.answer()
        self.assertIn("cannot tell from a-model", self.ok(*IMPORT, path, "--host-model", "a-model", code=64).err)
        self.assertEqual(self.receipts().states[self.run_id], "running")
        self.ok(*IMPORT, path, "--host-model", "gpt-6.3-astra")
        self.assertEqual(self.receipts().of("review")[1]["body"]["family"], "openai", "the settings say who the host is")

    def test_a_critic_is_not_of_a_family_that_its_model_contradicts(self):
        self.export()
        path = self.answer()
        ran = self.ok(*IMPORT, path, "--host-family", "gemini", "--host-model", "claude-opus-5-6", code=64)
        self.assertEqual(ran.error, "usage")
        self.assertIn("--host-family gemini contradicts --host-model claude-opus-5-6 (claude)", ran.err)
        self.assertEqual(self.receipts().states, {self.run_id: "running"}, "it can be brought once more")
        self.ok(*IMPORT, path, "--host-family", "gemini", "--host-model", "my-custom-critic")
        body = self.receipts().of("review")[0]["body"]
        self.assertEqual((body["family"], body["observed_model"], body["outcome"]), ("gemini", "my-custom-critic", "approved"))

    def test_a_mere_suspicion_is_advice(self):
        self.export()
        found = [finding("F1", "medium", "src/b.py", "suspected"), finding("F2", "minor", "src/b.py")]
        self.assertEqual(self.bring(verdict="changes_requested", findings=found).done["outcome"], "approved")
        body = self.receipts().of("review")[0]["body"]
        self.assertEqual((body["outcome"], body["report"]["verdict"], [entry["blocking"] for entry in body["finding_index"]]), ("approved", "changes_requested", [False, False]))
        self.assertIn("\nnote:   advisory: medium, suspected: src/b.py:1 It breaks\n", self.ok("verify").out)
        self.export()
        found[0]["evidence"] = "traced"
        self.assertEqual(self.bring(verdict="changes_requested", findings=found).done["outcome"], "approved")
        self.assertIn("\nnote:   advisory: medium, traced: src/b.py:1 It breaks\n", self.ok("verify").out)
        self.export()
        found[0]["severity"] = "high"
        self.assertEqual(self.bring(code=10, verdict="changes_requested", findings=found).done["outcome"], "changes_requested")
        self.assertIn("open_blocking", self.ok("verify", code=20).out)

    def test_a_look_at_what_was_mended_beside_a_blind_one(self):
        self.export()
        self.bring(code=10, verdict="changes_requested", findings=[finding("F1", "medium", "src/b.py", "suspected"), finding("F2", "high", "src/b.py")])
        uid = self.receipts().of("review")[0]["body"]["finding_index"][1]["uid"]
        self.commit("fix", {"src/b.py": "better\n"})
        self.export("--delta")
        delta = self.view, self.run_id
        with open(os.path.join(self.view, "prior.json"), encoding="utf-8") as handle:
            self.assertEqual([row["uid"] for row in json.load(handle)], [uid], "nobody is asked to settle what was only advice")
        self.export()
        blind = self.view, self.run_id
        for args in ((), ("--delta",)):
            self.assertEqual(self.export(*args, code=20).error, "active_review_in_flight", args)
        self.view, self.run_id = blind
        self.bring()
        self.view, self.run_id = delta
        self.bring(dispositions={uid: "fixed"})
        self.ok("verify")


if __name__ == "__main__":
    unittest.main()
