import sys; sys.dont_write_bytecode = True
import json
import os
import unittest

from _support import PLUGIN, RepoCase, finding, gap, report, tree_hash

FAMILY = ("--host-family", "gemini", "--host-model", "a-model")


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
        self.assertEqual((ran.done["outcome"], ran.result()["coverage_gaps"]), ("approved", 1))
        self.assertIn("warning: approved with 1 material coverage gap(s); verify will hold until resolved or waived", ran.err)
        self.assertIn("coverage_gap: the approval says nothing about: the build", self.ok("verify", code=20).out)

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
        self.on_target({".ahoo-swarm.json": '{"schema_version":1,"gates":{"unit":{"argv":["true"]}}}'})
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
        self.export()
        self.bring(files=["files/src/app.py", "./src/b.py"])

    def expire(self, run_id):
        """The time of an exported run is over."""
        from ahoo_swarm.receipts import Store, digest_of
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
        self.put(os.path.join(views["taken"], ".ahoo-swarm-view"), "my own notes\n")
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
        self.put(os.path.join(self.view, ".ahoo-swarm-view"), "s-" + "0" * 16)
        self.bring()
        self.assertTrue(os.path.isdir(self.view), "only the one of this run is deleted")

    def test_calls_that_are_wrong(self):
        self.export()
        path = self.answer()
        for args in (("--run", self.run_id), FAMILY, ("--run", self.run_id, *FAMILY, "--author", "human"), ("--run", self.run_id, *FAMILY, "--delta"),
                     ("--run", self.run_id, "--host-family", "human"), ("--run", self.run_id, *FAMILY, "--timeout", "60"),
                     ("--run", self.run_id, *FAMILY, "--max-usd", "5"), ("--run", self.run_id, *FAMILY, "--max-usd", "0")):
            self.assertEqual(self.ok("review", "--import-host-report", path, *args, code=64).error, "usage", args)
        self.assertEqual(self.export("--model", "opus", code=64).error, "usage")


if __name__ == "__main__":
    unittest.main()
