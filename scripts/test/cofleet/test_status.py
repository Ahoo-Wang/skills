import sys; sys.dont_write_bytecode = True
import copy
import fcntl
import json
import os
import shutil
import unittest
from unittest import mock

import _support as sup
from cofleet import base, config, gitio, outcome, policy, receipts, status, work, work_ops


class StatusTests(sup.RepoCase):
    def test_status_is_readonly_and_summarizes_worktrees_locks_holds_shipped_and_overlaps(self):
        # 1) Completely empty state dir: status is strictly read-only and leaves nothing behind.
        before = sup.tree_hash(self.tmp)
        ran_empty = self.ok("status", "--json")
        self.assertEqual(sup.tree_hash(self.tmp), before, "status must never write to repo or state dir")
        data0 = ran_empty.result()
        self.assertEqual(data0["repo_id"], sup.REPO_ID)
        self.assertEqual(len(data0["worktrees"]), 1)
        self.assertEqual(data0["worktrees"][0]["branch"], "feat/x")
        self.assertEqual(data0["worktrees"][0]["ahead"], 1)
        self.assertIn("review_missing", [h["code"] for h in data0["worktrees"][0]["holds"]])

        # 2) Linked worktrees: overlapping branch feat/overlap, stacked branch feat/stacked, and missing worktree!
        wt_overlap = os.path.join(self.tmp, "wt-overlap")
        wt_stacked = os.path.join(self.tmp, "wt-stacked")
        wt_missing = os.path.join(self.tmp, "wt-missing")
        self.git("worktree", "add", "-q", "-b", "feat/overlap", wt_overlap, "refs/remotes/origin/main")
        self.put(os.path.join(wt_overlap, "src/app.py"), "def one():\n    return 99\n")
        self.git("add", "-A", cwd=wt_overlap)
        self.git("commit", "-q", "-m", "overlap change", cwd=wt_overlap)
        self.put(os.path.join(wt_overlap, "untracked.txt"), "dirty\n")

        self.git("worktree", "add", "-q", "-b", "feat/stacked", wt_stacked, "feat/x")
        self.put(os.path.join(wt_stacked, "src/extra.py"), "extra = 1\n")
        self.git("add", "-A", cwd=wt_stacked)
        self.git("commit", "-q", "-m", "stacked change", cwd=wt_stacked)

        self.git("worktree", "add", "-q", "-b", "feat/gone", wt_missing, "refs/remotes/origin/main")
        shutil.rmtree(wt_missing)

        # 3) Blocking review on feat/x (1/4), active & stale locks, crashed work-run, unmerged shipped PR, and a mark of an older CLI that says nothing now!
        store = receipts.Store(sup.REPO_ID)
        store._make()
        real_subj = gitio.load_subject(gitio.open_repo(self.repo), None).data
        run_id = base.new_id("s")
        store.append("started", real_subj, {
            "source": "cli", "mode": "blind", "backend": "claude", "destination": "anthropic:signed-in",
            "authors": ["gemini"], "declared_risk": "routine", "effective_risk": "routine",
            "requested_model": None, "requested_effort": None, "timeout_sec": 60,
            "deadline_ns": base.now_ns() + 60 * 10**9, "view_path": "/tmp/v",
            "view_token_sha256": "0" * 64, "input_sha256": {}, "prior_uids": [],
        }, receipt_id=run_id)
        store.append("review", real_subj, {
            "run_id": run_id, "source": "cli", "mode": "blind", "reviewed_from": real_subj["merge_base"],
            "outcome": "changes_requested", "reasons": [], "family": "claude", "observed_model": "claude-opus-5-6",
            "observed_effort": "high", "read_evidence": "tool_exact", "observed_reads": [],
            "coverage": {"changed": 1, "covered": 1, "unread": [], "not_checkable": []},
            "report": sup.report("changes_requested", findings=[sup.finding("F1", "high", "src/app.py")]),
            "finding_index": [{"uid": "f-000000000001", "id": "F1", "blocking": True}],
            "cost_usd": 0.5, "usage": None, "duration_ms": 100, "cleanup": "confirmed", "log_path": None,
        })
        store.append("main_broken", None, {"action": "armed", "target_ref": real_subj["target_ref"], "reason": sup.REASON})

        active_lock = os.path.join(store.runs, "s-1111111111111111.lock")
        stale_lock = os.path.join(store.runs, "s-2222222222222222.lock")
        self.put(active_lock, "")
        self.put(stale_lock, "")
        lk = open(active_lock, "rb")
        self.addCleanup(lk.close)
        fcntl.flock(lk, fcntl.LOCK_EX)

        wt_ov_id = work._worktree_id(wt_overlap)
        work_ops.save_work_run(store, "i-crashed000000001", {
            "schema_version": 1, "run_id": "i-crashed000000001", "worktree_id": wt_ov_id,
            "worktree_path": os.path.realpath(wt_overlap), "contract_sha256": "0" * 64,
            "pre_state": {}, "session_id": "sess-lost", "started_ns": 100,
        })

        outcome.append_delivery(store, "shipped", real_subj, {
            "forge": "github", "forge_repo": "team/app", "pr_number": 42, "pr_url": "https://example.com/pr/42",
            "pr_action": "create", "branch": "feat/x", "target_ref": real_subj["target_ref"],
            "target_tip": real_subj["target_tip"], "head_sha": real_subj["head_sha"], "head_tree": real_subj["head_tree"],
            "prev_remote_sha": "", "force_rewrite": False, "merge_mode": "open_manual",
            "required_checks": [], "effective_risk": "routine", "review_receipt_ids": [],
            "gate_receipt_ids": [], "waiver_ids": [], "plan_digest": "a" * 64, "first_ship": True,
            "overlap_count": 0, "overlap_waived": False,
        })

        snap_before = sup.tree_hash(self.tmp)
        res = self.ok("status", "--json").result()
        human = self.ok("status").out
        self.assertEqual(sup.tree_hash(self.tmp), snap_before, "status must remain read-only")

        by_branch = {w["branch"]: w for w in res["worktrees"]}
        self.assertEqual(by_branch["feat/x"]["blocking_trees"], 1)
        self.assertEqual(by_branch["feat/x"]["rework_limit"], 4)
        self.assertIn("open_blocking", [h["code"] for h in by_branch["feat/x"]["holds"]])
        self.assertTrue(by_branch["feat/overlap"]["dirty"])
        self.assertEqual(by_branch["feat/overlap"]["crashed_work_run"]["run_id"], "i-crashed000000001")
        self.assertTrue(by_branch["feat/gone"]["missing"])
        self.assertEqual([name for name, w in by_branch.items() if w["holds"] is None], ["feat/gone"])

        self.assertEqual(res["locks"]["active"], ["s-1111111111111111.lock"])
        self.assertEqual(res["locks"]["stale"], ["s-2222222222222222.lock"])
        self.assertEqual([r["run_id"] for r in res["work_runs"]["crashed"]], ["i-crashed000000001"])
        self.assertNotIn("main_broken", res)
        self.assertNotIn(sup.REASON, json.dumps(res) + human)
        self.assertEqual([p["pr_number"] for p in res["unmerged_shipped"]], [42])

        overlaps = {(tuple(sorted(o["worktrees"])), tuple(o["paths"])): o["stacked"] for o in res["overlaps"]}
        self.assertIs(overlaps[(("feat/overlap", "feat/x"), ("src/app.py",))], False)
        self.assertIs(overlaps[(("feat/stacked", "feat/x"), ("src/app.py",))], True)

        # Human output mentions key summaries cleanly.
        for expected in ("blocking=1/4", "CRASHED(i-crashed000000001)", "MISSING", "PR #42", "overlap:"):
            self.assertIn(expected, human)

        self.check_redacted(res)
        self.assertEqual(sup.tree_hash(self.tmp), snap_before, "status must remain read-only")
        self.assertEqual(self.ok("status", "--json").result(), res, "nothing else has changed")
        self.assertFalse({"changed_paths_count", "path_count"} & {key for one in res["worktrees"] + res["overlaps"] for key in one})

    def test_a_start_record_that_nobody_can_read_is_listed_and_stops_nothing(self):
        """`implement` refuses to begin beside one. Whoever wants to know why gets an answer here, with the file to look at."""
        store, folder = receipts.Store(sup.REPO_ID), os.path.join(self.tmp, "elsewhere")
        run = {"schema_version": 1, "run_id": "i-1111111111111111", "worktree_id": work._worktree_id(folder), "worktree_path": folder,
               "contract_sha256": "0" * 64, "pre_state": {}, "session_id": "sess-lost", "started_ns": 100}
        records = os.path.dirname(work_ops.save_work_run(store, run["run_id"], run))
        cut = self.put(os.path.join(records, "i-2222222222222222.json"), "{", 0o600)
        other = self.put(os.path.join(records, "i-3333333333333333.json"), json.dumps(run), 0o600)

        before = sup.tree_hash(self.tmp)
        found, human = self.ok("status", "--json").result(), self.ok("status").out
        self.assertEqual([one["run_id"] for one in found["work_runs"]["crashed"]], ["i-1111111111111111"], "once, and not by another name")
        self.assertEqual([line.split(": ")[0] for line in found["corrupt_receipts"]], [cut, other])
        for path in (cut, other):
            self.assertIn("\ncorrupt:  %s: " % path, human)
        found, human = self.ok("status", "--json", "--redact").result(), self.ok("status", "--redact").out
        self.assertEqual(found["corrupt_receipts"], ["<redacted:1>", "<redacted:2>"])
        self.assertNotIn(self.tmp, json.dumps(found) + human)
        self.assertEqual(sup.tree_hash(self.tmp), before, "status must remain read-only")

    def test_start_records_that_nobody_can_list_are_told_and_stop_nothing(self):
        if not os.geteuid():
            self.skipTest("root may read everything")
        store = receipts.Store(sup.REPO_ID)
        folder = os.path.dirname(work_ops.save_work_run(store, "i-1111111111111111", {
            "schema_version": 1, "run_id": "i-1111111111111111", "worktree_id": work._worktree_id(self.repo), "worktree_path": self.repo,
            "contract_sha256": "0" * 64, "pre_state": {}, "session_id": "sess-lost", "started_ns": 100}))
        os.chmod(folder, 0)
        self.addCleanup(os.chmod, folder, 0o700)
        found, human = self.ok("status", "--json").result(), self.ok("status").out
        self.assertEqual(found["work_runs"], {"active": [], "crashed": []})
        [line] = found["corrupt_receipts"]
        self.assertTrue(line.startswith(folder + ": "), line)
        self.assertIn("\ncorrupt:  %s: " % folder, human, "nobody may take it for a folder without any")
        self.assertEqual(self.ok("status", "--json", "--redact").result()["corrupt_receipts"], ["<redacted:1>"])

    def test_the_lock_of_a_worktree_that_nobody_holds_is_idle_and_tells_of_no_crash(self):
        store = receipts.Store(sup.REPO_ID)
        store._make()
        idle, held, stale = "wt-1111111111111111.lock", "wt-2222222222222222.lock", "g-3333333333333333.lock"
        self.put(os.path.join(store.runs, idle), "")
        self.assertEqual(self.ok("status", "--json").result()["locks"], {"active": [], "idle": [idle], "stale": []})
        self.assertNotIn("\nlocks:", self.ok("status").out, "every worktree that was ever used has one")

        self.put(os.path.join(store.runs, stale), "")
        handle = open(self.put(os.path.join(store.runs, held), ""), "rb")
        self.addCleanup(handle.close)
        fcntl.flock(handle, fcntl.LOCK_EX)
        self.assertEqual(self.ok("status", "--json").result()["locks"], {"active": [held], "idle": [idle], "stale": [stale]})
        self.assertIn("\nlocks:    active=1 stale=1 (%s, %s)\n" % (held, stale), self.ok("status").out)
        self.assertEqual(sorted(os.listdir(store.runs)), sorted((idle, held, stale)), "status must remain read-only")

    def test_a_worktree_that_is_gone_or_has_no_files_is_not_said_to_be_clean(self):
        """Nobody looked, so nobody knows. That is no error either, and nothing that could have been compared."""
        place = os.path.join(self.tmp, "wt-missing")
        self.git("worktree", "add", "-q", "-b", "feat/gone", place, "refs/remotes/origin/main")
        shutil.rmtree(place)
        for args in ((), ("--redact",)):
            self.assertIn(" [MISSING] holds=unknown ", self.ok("status", *args).out)

        repo, listed = gitio.open_repo(self.repo), gitio.list_worktrees
        bare = gitio.Worktree(os.path.join(self.tmp, "bare.git"), "", None, True, False, False)
        for redact in (False, True):
            with mock.patch.object(gitio, "list_worktrees", lambda root: [*listed(root), bare]):
                report = status.examine(repo, receipts.Store(sup.REPO_ID), config.load_user_config(), redact=redact)
            here, gone, without = report["worktrees"]
            self.assertEqual((gone["missing"], without["bare"], report["uncompared"]), (True, True, []))
            self.assertIn("review_missing", [h["code"] for h in here["holds"]])
            for one in (gone, without):
                self.assertEqual((one["holds"], one["error"], one["changed_paths"]), (None, None, []))
            human = status.render(report)
            self.assertIn("\nworktree: bare (-) [?] holds=unknown ", human)
            self.assertIn(" [MISSING] holds=unknown ", human)
            self.assertNotIn("holds=clean", human)

    def check_redacted(self, plain):
        """--redact says as much about the state of the work, and nothing about what the work is."""
        res, human = self.ok("status", "--json", "--redact").result(), self.ok("status", "--redact").out
        for hidden in (self.tmp, sup.REPO_ID, "feat/", "wt-overlap", "src/app.py", "extra.py", "changed or untracked", "team/app", "example.com",
                       "sess-lost"):
            self.assertIn(hidden, json.dumps(plain))
            self.assertNotIn(hidden, json.dumps(res) + human)
        self.assertEqual(res["repo_id"], "repo:" + base.sha256(sup.REPO_ID.encode())[:12])
        for key in ("target_ref", "target_tip", "locks"):
            self.assertEqual(res[key], plain[key], key)

        branch = {name: "branch:" + base.sha256(name.encode())[:8] for name in ("feat/x", "feat/overlap", "feat/stacked", "feat/gone")}
        self.assertEqual([w["branch"] for w in res["worktrees"]], [branch[w["branch"]] for w in plain["worktrees"]])
        for was, now in zip(plain["worktrees"], res["worktrees"]):
            self.assertEqual((now["path"], now["worktree_id"]), ("wt:" + was["worktree_id"], was["worktree_id"]))
            self.assertEqual((now["changed_paths"], now["changed_paths_count"]), ([], len(was["changed_paths"])))
            self.assertEqual(now["dirty"], "dirty" if was["dirty"] else "")
            self.assertEqual(now["holds"], None if was["holds"] is None else [{"code": h["code"], "text": "<redacted>"} for h in was["holds"]])
            for key in ("ahead", "missing", "blocking_trees", "rework_limit", "active_implement_lock", "error", "head_sha"):
                self.assertEqual(now[key], was[key], key)

        [lost] = plain["work_runs"]["crashed"]
        lost = dict(lost, worktree_path="wt:" + lost["worktree_id"], session_id="<redacted>")
        self.assertEqual(res["work_runs"], {"active": [], "crashed": [lost]})
        self.assertIn(lost, [w["crashed_work_run"] for w in res["worktrees"]])
        self.assertEqual(res["unmerged_shipped"], [dict(
            plain["unmerged_shipped"][0], branch=branch["feat/x"], pr_url=None, forge_repo="forge_repo:" + base.sha256(b"team/app")[:12])])
        self.assertTrue(plain["overlaps"])
        self.assertEqual(res["overlaps"], [
            {"worktrees": [branch[name] for name in o["worktrees"]], "paths": [], "path_count": len(o["paths"]), "stacked": o["stacked"]}
            for o in plain["overlaps"]])
        for expected in ("blocking=1/4", "CRASHED(i-crashed000000001)", "MISSING", "PR #42", "[stacked]: 1 paths", "session=<redacted>"):
            self.assertIn(expected, human)

    def test_redacted_names_of_every_kind(self):
        def worktree(branch, holds):
            return {"path": "/srv/secret", "branch": branch, "worktree_id": "ab12", "dirty": "", "changed_paths": [], "holds": holds, "crashed_work_run": None}

        plain = {
            "repo_id": "", "target_ref": "refs/remotes/origin/release/secret", "locks": {},
            "worktrees": [worktree(None, None), worktree("main", []), worktree("master", []), worktree("feat/secret\udcff", [])],
            "work_runs": {"active": [{"run_id": "i-1", "worktree_id": "ab12", "worktree_path": "/srv/secret", "session_id": None}], "crashed": []},
            "unmerged_shipped": [], "overlaps": [{"worktrees": ["/srv/secret", "HEAD"], "paths": ["secret.py", "b.py"], "stacked": False}],
            "uncompared": [{"worktree": "/srv/secret", "error": "usage"}, {"worktree": "secret", "error": "internal"}, {"worktree": "/srv/secret-2", "error": "usage"}],
            "corrupt_receipts": ["/srv/secret/1.json: its digest does not fit", "/srv/secret/2.json: its digest does not fit"],
        }
        before = copy.deepcopy(plain)
        found = status.redact_report(plain)
        self.assertEqual(plain, before, "it leaves alone what it was given")
        self.assertNotIn("secret", json.dumps(found))
        self.assertEqual((found["repo_id"], found["target_ref"][:7]), ("", "branch:"))
        self.assertEqual([w["branch"] for w in found["worktrees"]][:3], [None, "main", "master"])
        self.assertEqual([w["holds"] for w in found["worktrees"]], [None, [], [], []], "that nobody knows is still told from nothing")
        self.assertEqual(found["work_runs"]["active"], [{"run_id": "i-1", "worktree_id": "ab12", "worktree_path": "wt:ab12", "session_id": None}])
        self.assertEqual([str(status._redact_ref(ref)).split(":")[0] for ref in ("refs/heads/main", "refs/heads/secret/main", "refs/remotes/secret/main", None)],
                         ["refs/heads/main", "branch", "branch", "None"])
        self.assertEqual(found["overlaps"], [{"worktrees": ["wt:ab12", "HEAD"], "paths": [], "path_count": 2, "stacked": False}])
        self.assertEqual(found["uncompared"], [
            {"worktree": "wt:ab12", "error": "usage"}, {"worktree": "branch:" + base.sha256(b"secret")[:8], "error": "internal"},
            {"worktree": "wt:" + work._worktree_id("/srv/secret-2"), "error": "usage"}])
        self.assertEqual(found["corrupt_receipts"], ["<redacted:1>", "<redacted:2>"])

    def test_a_worktree_without_a_branch_has_one_redacted_name(self):
        """Its id, wherever it is named: also when the path is given as a link leads to it."""
        place = os.path.join(self.tmp, "wt-detached")
        self.git("worktree", "add", "-q", "--detach", place, "feat/x")
        plain, found = (self.ok("status", "--json", *args).result() for args in ((), ("--redact",)))
        self.assertEqual([o["worktrees"] for o in plain["overlaps"]], [["feat/x", place]])
        name = "wt:" + work._worktree_id(place)
        self.assertRegex(name, r"\Awt:[0-9a-f]{16}\Z")
        self.assertEqual([w["path"] for w in found["worktrees"] if w["detached"]], [name])
        self.assertEqual([o["worktrees"][1] for o in found["overlaps"]], [name])

        link = os.path.join(self.tmp, "wt-link")
        os.symlink(place, link)
        linked = dict(plain, worktrees=[dict(w, path=link if w["detached"] else w["path"]) for w in plain["worktrees"]])
        for label in (link, place):
            self.assertEqual(status.redact_report(dict(linked, uncompared=[{"worktree": label, "error": "usage"}]))["uncompared"], [{"worktree": name, "error": "usage"}])

        self.put("wt-detached/.git", "this leads nowhere\n")
        found = self.ok("status", "--json", "--redact").result()
        self.assertEqual(found["uncompared"], [{"worktree": name, "error": "internal"}])
        self.assertIn("overlap:  unknown for %s, " % name, self.ok("status", "--redact").out)

    def test_a_worktree_that_nobody_could_look_at_is_not_clean_and_stops_no_other(self):
        base_sha, files = self.git("rev-parse", "refs/remotes/origin/main"), self.git("rev-parse", "refs/remotes/origin/main^{tree}")
        # The target and feat/criss have merged the same two commits, so there are two merge bases.
        one, two = (self.git("commit-tree", files, "-p", base_sha, "-m", name) for name in ("one", "two"))
        self.publish(self.git("commit-tree", files, "-p", one, "-p", two, "-m", "target"))
        criss = self.git("commit-tree", files, "-p", two, "-p", one, "-m", "criss")
        self.git("worktree", "add", "-q", "-b", "feat/criss", os.path.join(self.tmp, "wt-criss"), criss)
        self.git("worktree", "add", "-q", "-b", "feat/broken", os.path.join(self.tmp, "wt-broken"), "feat/x")
        self.put("wt-broken/.git", "this leads nowhere\n")

        res = self.ok("status", "--json").result()
        by_branch = {w["branch"]: w for w in res["worktrees"]}
        self.assertEqual({name: w["error"] for name, w in by_branch.items()},
                         {"feat/x": None, "feat/criss": "ambiguous_merge_base", "feat/broken": "internal"})
        self.assertIn("review_missing", [h["code"] for h in by_branch["feat/x"]["holds"]])
        self.assertEqual(by_branch["feat/x"]["changed_paths"], ["src/app.py"])
        human = self.ok("status").out
        self.assertEqual(len(res["uncompared"]), 2)
        for name in ("feat/criss", "feat/broken"):
            error = by_branch[name]["error"]
            self.assertIsNone(by_branch[name]["holds"], "nobody knows, which is not the same as none")
            self.assertIn({"worktree": name, "error": error}, res["uncompared"])
            [row] = [line for line in human.splitlines() if line.startswith("worktree: %s " % name)]
            self.assertIn(" error=%s " % error, row)
            self.assertNotIn("holds=", row)
            self.assertIn("overlap:  unknown for %s, which was not compared (error=%s)" % (name, error), human)

    def test_without_a_target_nothing_is_said_to_be_clean(self):
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        res = self.ok("status", "--json").result()
        [found] = res["worktrees"]
        self.assertEqual((res["target_ref"], found["error"], found["holds"]), (None, "usage", None))
        self.assertEqual(res["uncompared"], [{"worktree": "feat/x", "error": "usage"}])
        human = self.ok("status").out
        self.assertIn(" error=usage ", human)
        self.assertNotIn("holds=clean", human)

        # With a target it is looked at again, and a branch that changes nothing is clean indeed.
        res = self.ok("status", "--json", "--base", "main").result()
        self.assertEqual((res["worktrees"][0]["error"], res["uncompared"]), (None, []))
        self.assertIn("review_missing", [h["code"] for h in res["worktrees"][0]["holds"]])
        self.git("checkout", "-q", "main")
        res = self.ok("status", "--json", "--base", "main").result()
        self.assertEqual((res["worktrees"][0]["error"], res["worktrees"][0]["holds"], res["uncompared"]), (None, [], []))
        self.assertIn(" holds=clean ", self.ok("status", "--base", "main").out)

    def test_work_that_is_not_committed_overlaps_too(self):
        """Two lanes begin on branches of their own, and both edit the same file before the first commit."""
        for name in ("one", "two"):
            place = os.path.join(self.tmp, "wt-" + name)
            self.git("worktree", "add", "-q", "-b", "feat/" + name, place, "refs/remotes/origin/main")
            self.put(os.path.join(place, "docs/a.md"), name + "\n")

        def look():
            res = self.ok("status", "--json").result()
            self.assertNotIn("uncommitted", json.dumps(res))
            return ({w["branch"]: w for w in res["worktrees"]},
                    {tuple(sorted(o["worktrees"])): (o["paths"], o["stacked"]) for o in res["overlaps"]})

        worktrees, overlaps = look()
        for name in ("feat/one", "feat/two"):
            found = worktrees[name]
            self.assertEqual((found["changed_paths"], found["ahead"], found["error"], found["holds"]), (["docs/a.md"], 0, None, []))
        self.assertEqual(worktrees["feat/x"]["changed_paths"], ["src/app.py"])
        # Both stand on the same commit, and all the same neither has what the other one has done.
        self.assertEqual(overlaps, {("feat/one", "feat/two"): (["docs/a.md"], False)})
        self.assertIn("overlap:  feat/", self.ok("status").out)

        # What is committed counts together with what is not.
        self.put(os.path.join(self.repo, "docs/a.md"), "x\n")
        worktrees, overlaps = look()
        self.assertEqual(worktrees["feat/x"]["changed_paths"], ["docs/a.md", "src/app.py"])
        self.assertEqual(overlaps, dict.fromkeys((("feat/one", "feat/two"), ("feat/one", "feat/x"), ("feat/two", "feat/x")), (["docs/a.md"], False)))

    def test_a_shipped_pr_is_looked_for_in_its_own_target(self):
        """That the default branch has the work says nothing about a PR for another one, and neither does the reverse."""
        store, subject = receipts.Store(sup.REPO_ID), gitio.load_subject(gitio.open_repo(self.repo), None).data
        store._make()
        start, head = subject["merge_base"], subject["head_sha"]
        for number, target in enumerate(("main", "dev", "gone"), 1):
            outcome.append_delivery(store, "shipped", subject, {
                "forge": "github", "forge_repo": "team/app", "pr_number": number, "pr_url": "https://example.com/pr/%d" % number,
                "pr_action": "create", "branch": "feat/x", "target_ref": "refs/remotes/origin/" + target,
                "target_tip": subject["target_tip"], "head_sha": head, "head_tree": subject["head_tree"],
                "prev_remote_sha": "", "force_rewrite": False, "merge_mode": "open_manual",
                "required_checks": [], "effective_risk": "routine", "review_receipt_ids": [],
                "gate_receipt_ids": [], "waiver_ids": [], "plan_digest": "a" * 64, "first_ship": True,
                "overlap_count": 0, "overlap_waived": False,
            })
        for main, dev, expected in ((start, start, [1, 2, 3]), (start, head, [1, 3]), (head, start, [2, 3]), (head, head, [3])):
            self.publish(main)
            self.git("update-ref", "refs/remotes/origin/dev", dev)
            found = self.ok("status", "--json").result()["unmerged_shipped"]
            self.assertEqual([pr["pr_number"] for pr in found], expected, "nobody can tell of the third, whose target is not here")


class Lanes(sup.RepoCase):
    """Lanes that stand on a branch of this repository, and that branch itself. Where a lane goes is told by its own receipts."""

    ONTO = "refs/heads/cofleet"

    def setUp(self):
        super().setUp()
        self.git("branch", "cofleet", "feat/x")  # it has the change of src/app.py already
        self.lane = self.begin("lane")

    def begin(self, name, onto="cofleet"):
        """A worktree with a branch from another one, and a commit of its own there."""
        place = os.path.join(self.tmp, "wt-" + name)
        self.git("worktree", "add", "-q", "-b", "feat/" + name, place, onto)
        self.add(place, "src/%s.py" % name, "x = 1\n")
        return place

    def add(self, place, path, text):
        self.put(os.path.join(place, path), text)
        self.git("add", "-A", cwd=place)
        self.git("commit", "-q", "-m", path, cwd=place)

    def look(self, *args, branch="feat/lane"):
        """What `status` says of the worktree with a branch."""
        return next(w for w in self.ok("status", "--json", *args).result()["worktrees"] if w["branch"] == branch)

    def record(self, onto=None):
        """A receipt about what the lane has now that holds nothing and lets nothing go here: a waiver of a cap that nobody has met."""
        receipts.Store(sup.REPO_ID).append("waiver", gitio.load_subject(gitio.open_repo(self.lane), onto).data, {
            "hold": "run_cap", "finding_uids": [], "gate_ids": [], "reason": sup.REASON, "confirmation": {"method": "tty", "at_ns": 1}})

    def verify(self, *args, place=None):
        return self.ok("verify", "--json", *args, code=20, cwd=place or self.lane).result()

    def review(self, place, dispositions=None, found=(), onto=None):
        """A review of what a worktree has now, onto the usual target, as the CLI writes it down. The uids of what it has found."""
        store, subject = receipts.Store(sup.REPO_ID), gitio.load_subject(gitio.open_repo(place), onto).data
        mode, run_id = "delta" if dispositions else "blind", base.new_id("s")
        uids = ["f-" + base.sha256((run_id + "\0" + one["id"]).encode())[:12] for one in found]
        store.append("started", subject, {
            "source": "cli", "mode": mode, "backend": "claude", "destination": "anthropic:signed-in", "authors": ["human"],
            "declared_risk": "routine", "effective_risk": "routine", "requested_model": None, "requested_effort": None, "timeout_sec": 60,
            "deadline_ns": 1, "view_path": "/tmp/v", "view_token_sha256": "0" * 64, "prior_uids": list(dispositions or ()),
            "input_sha256": {receipts.CLOSING_RULES: "0" * 64, policy.DELTA_PROMPT: "0" * 64} if dispositions else {},
        }, receipt_id=run_id)
        store.append("review", subject, {
            "run_id": run_id, "source": "cli", "mode": mode, "reviewed_from": subject["merge_base"],
            "outcome": "changes_requested" if found else "approved", "reasons": [], "family": "claude", "observed_model": "claude-opus-5-6",
            "observed_effort": "high", "read_evidence": "tool_exact", "observed_reads": [],
            "coverage": {"changed": 1, "covered": 1, "unread": [], "not_checkable": []},
            "report": sup.report("changes_requested" if found else "approved", found, dispositions),
            "finding_index": [{"uid": uid, "id": one["id"], "blocking": True} for uid, one in zip(uids, found)],
            "cost_usd": None, "usage": None, "duration_ms": 1, "cleanup": "confirmed", "log_path": None,
        })
        return uids

    def test_the_base_that_the_caller_names(self):
        found = self.look("--base", "cofleet")
        self.assertEqual((found["target_ref"], found["inferred_base"], found["changed_paths"], found["ahead"]), (self.ONTO, None, ["src/lane.py"], 1))
        found = self.look()
        self.assertEqual((found["target_ref"], found["inferred_base"], found["changed_paths"], found["ahead"]),
                         ("refs/remotes/origin/main", None, ["src/app.py", "src/lane.py"], 2), "nobody has said that it goes elsewhere")

    def test_the_base_that_its_last_receipt_names(self):
        self.record("cofleet")
        before = sup.tree_hash(self.tmp)
        found = self.look()
        self.assertEqual((found["target_ref"], found["inferred_base"], found["changed_paths"], found["ahead"]), (self.ONTO, self.ONTO, ["src/lane.py"], 1))
        self.assertIn("\nnext:     feat/lane (onto %s, by its last receipt): run_review (claude, blind) -> cofleet.py review " % self.ONTO, self.ok("status").out)
        self.assertIn(" --base " + self.ONTO, found["next_actions"][0]["command"])
        self.assertIsNone(self.look(branch="feat/x")["inferred_base"], "that is told of this lane alone")
        self.assertEqual(sup.tree_hash(self.tmp), before, "it is remembered by the receipts, and nothing is written for it")
        named = self.look("--base", "main")
        self.assertEqual((named["target_ref"], named["inferred_base"]), ("refs/remotes/origin/main", None), "whoever names one means it")
        found = self.look("--redact", branch="branch:" + base.sha256(b"feat/lane")[:8])
        self.assertNotIn("cofleet", json.dumps(found))
        self.assertEqual([one["action"] for one in found["next_actions"]], ["run_review"])

        self.add(self.lane, "src/lane.py", "x = 2\n")
        self.assertEqual(self.look()["inferred_base"], self.ONTO, "it stays so for the commits after that")
        self.record()
        self.assertIsNone(self.look()["inferred_base"], "the last receipt counts")

    def test_a_base_that_is_gone_or_has_the_lane_already(self):
        self.record("cofleet")
        self.git("update-ref", self.ONTO, self.git("rev-parse", "HEAD", cwd=self.lane))
        found = self.look()
        self.assertEqual((found["inferred_base"], found["holds"], found["next_actions"]), (self.ONTO, [], []), "it is done there, and no change for the usual target")
        self.git("update-ref", "-d", self.ONTO)
        found = self.look()
        self.assertEqual((found["target_ref"], found["inferred_base"], found["changed_paths"]), ("refs/remotes/origin/main", None, ["src/app.py", "src/lane.py"]))

    def test_verify_against_another_base_than_the_last_receipt(self):
        self.record("cofleet")
        found = self.verify()
        self.assertEqual(found["target_ref"], "refs/remotes/origin/main", "it does as it was told")
        self.assertTrue(found["notes"][0].startswith("base_ref_mismatch: "), found["notes"])
        self.assertIn("--base " + self.ONTO, found["notes"][0])
        step = found["next_actions"][0]
        self.assertEqual((step["action"], step["base"], step["command"]), ("check_base_ref", self.ONTO, "verify --base " + self.ONTO))
        self.assertIn("\nnext:   check_base_ref (%s) -> cofleet.py verify --base %s\n" % (self.ONTO, self.ONTO), self.ok("verify", code=20, cwd=self.lane).out)
        found = self.verify("--base", "cofleet")
        self.assertFalse([note for note in found["notes"] if note.startswith("base_ref_mismatch")])
        self.assertNotIn("check_base_ref", [one["action"] for one in found["next_actions"]])
        ran = self.ok("review", "--author", "human", "--export-view", cwd=self.lane)
        self.assertIn("warning: base_ref_mismatch: ", ran.err, "a review says it too, before its receipt names the other one")

    def test_a_branch_with_the_lanes_has_none_of_their_rounds(self):
        """Four lanes, and in each of them something was found and mended. One more has left something open."""
        self.git("worktree", "remove", "--force", self.lane)
        place = os.path.join(self.tmp, "wt-all")
        self.git("worktree", "add", "-q", place, "cofleet")
        for name in ("one", "two", "three", "four", "five"):
            lane = self.begin(name, "refs/remotes/origin/main")
            uids = self.review(lane, found=[sup.finding(file="src/%s.py" % name)])
            self.add(lane, "src/%s.py" % name, "x = 2\n")
            if name != "five":
                self.review(lane, dict.fromkeys(uids, "fixed"))
                self.review(lane)
                self.assertEqual(self.look(branch="feat/" + name)["holds"], [])
            self.git("merge", "-q", "--no-ff", "-m", "merge " + name, "feat/" + name, cwd=place)
        found = self.look(branch="cofleet")
        self.assertEqual((found["blocking_trees"], [hold["code"] for hold in found["holds"]]), (0, ["open_blocking", "review_missing"]))
        self.assertIn(uids[0], found["holds"][0]["text"], "what is open in a lane is open here")
        self.assertEqual([hold["code"] for hold in self.verify(place=place)["holds"]], ["open_blocking", "review_missing"])
        # A blocking review on the integration branch itself still counts after renaming that branch and committing a follow-up.
        self.review(place, found=[sup.finding(file="src/five.py")])
        self.assertEqual(self.look(branch="cofleet")["blocking_trees"], 1)
        self.git("branch", "-m", "cofleet", "release", cwd=place)
        self.add(place, "src/five.py", "x = 3\n")
        self.assertEqual(self.look(branch="release")["blocking_trees"], 1)
        # A sub-lane reviewed on a detached HEAD still stays out of the integration branch's blocking_trees after --no-ff merge.
        detached = self.begin("six", "refs/remotes/origin/main")
        self.git("checkout", "-q", "--detach", "HEAD", cwd=detached)
        self.review(detached, found=[sup.finding(file="src/six.py")])
        self.git("merge", "-q", "--no-ff", "-m", "merge six", "feat/six", cwd=place)
        self.assertEqual(self.look(branch="release")["blocking_trees"], 1)
        # A sub-lane whose blocked rework commit is squashed into an earlier commit before --no-ff merge also stays out of blocking_trees.
        squashed = self.begin("seven", "refs/heads/release")
        self.add(squashed, "src/seven.py", "x = 2\n")
        self.review(squashed, found=[sup.finding(file="src/seven.py")], onto="release")
        self.git("reset", "--soft", "HEAD~1", cwd=squashed)
        self.git("commit", "-q", "--amend", "-m", "squashed seven", cwd=squashed)
        self.git("merge", "-q", "--no-ff", "-m", "merge seven", "feat/seven", cwd=place)
        self.assertEqual(self.look(branch="release")["blocking_trees"], 1)

    def test_the_next_steps_of_a_worktree(self):
        def steps(**options):
            return [(one["action"], one.get("reason")) for one in self.look(**options)["next_actions"]]

        self.assertEqual(steps(), [("run_review", None)])
        self.put(os.path.join(self.lane, "left.txt"), "x\n")
        self.assertEqual(steps(), [("inspect_worktree", "dirty"), ("run_review", None)])
        os.unlink(os.path.join(self.lane, "left.txt"))
        self.review(self.lane)
        self.assertEqual((steps(), self.look()["holds"]), ([("ready_to_ship", None)], []))
        self.put(os.path.join(self.lane, "left.txt"), "x\n")
        self.assertEqual(steps(), [("inspect_worktree", "dirty")], "it is not ready with something that nobody has committed")
        self.assertIn("\nnext:     feat/lane: inspect_worktree (dirty)\n", self.ok("status").out)
        os.unlink(os.path.join(self.lane, "left.txt"))

        store, name = receipts.Store(sup.REPO_ID), work._worktree_id(self.lane)
        handle = open(self.put(os.path.join(store.runs, "wt-%s.lock" % name), ""), "rb")
        self.addCleanup(handle.close)
        fcntl.flock(handle, fcntl.LOCK_EX)
        self.assertEqual(steps(), [("wait_active_run", "implement")], "what is written there now is another change")
        fcntl.flock(handle, fcntl.LOCK_UN)
        work_ops.save_work_run(store, "i-1111111111111111", {
            "schema_version": 1, "run_id": "i-1111111111111111", "worktree_id": name, "worktree_path": self.lane, "contract_sha256": "0" * 64,
            "pre_state": {}, "session_id": "sess-lost", "started_ns": 100})
        self.assertEqual(steps(), [("inspect_worktree", "crashed_work_run")])

        shutil.rmtree(self.lane)
        self.assertEqual((self.look()["holds"], self.look()["next_actions"]), (None, [{"action": "inspect_worktree"}]), "nobody knows, so it is not ready")

    def test_a_branch_is_named_as_git_names_it(self):
        for name, other in (("plain", None), ("v1", "refs/tags/v1"), ("stash", "refs/stash"), ("origin", None), ("a/b", "refs/tags/a/b")):
            if other:
                self.git("update-ref", other, "HEAD")
            self.git("symbolic-ref", "HEAD", "refs/heads/" + name, cwd=self.lane)
            self.assertEqual(status.ref_name(self.lane, name), self.git("symbolic-ref", "--short", "HEAD", cwd=self.lane), name)
        self.assertEqual([status.ref_name(self.lane, name) for name in ("v1", "plain", None)], ["heads/v1", "plain", None])

    def test_a_branch_that_shares_its_name_with_a_tag(self):
        """git puts heads/ before such a name, and so do the receipts and links that are written then. `verify` finds them, so `status` has to as well."""
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "require_architect_for": {"paths": ["src/**"]}})})
        self.git("tag", "feat/lane")
        name = self.git("symbolic-ref", "--short", "HEAD", cwd=self.lane)
        self.assertEqual(name, "heads/feat/lane")

        def holds(found):
            return [hold["code"] for hold in found["holds"]]

        self.record("cofleet")
        found, told = self.look(), self.verify("--base", "cofleet")
        self.assertEqual((found["branch"], found["inferred_base"]), ("feat/lane", self.ONTO), "its last receipt has the longer name")
        self.assertEqual((holds(found), found["next_actions"]), (holds(told), told["next_actions"]))

        self.review(self.lane)  # onto the usual target, so that is where it goes from now on
        self.assertEqual((holds(self.look()), holds(self.verify())), (["architect_missing"],) * 2)
        store, design, run = receipts.Store(sup.REPO_ID), base.new_id("a"), base.new_id("i")
        common = {
            "backend": "claude", "destination": "anthropic:signed-in", "requested_model": None, "requested_effort": None, "observed_model": "claude-opus-5-6",
            "observed_effort": "high", "timeout_sec": 3600, "outcome": "ok", "reasons": [], "cost_usd": None, "usage": None, "duration_ms": 1,
            "cleanup": "confirmed", "log_path": None}
        store.append("architect", None, dict(common, input_sha256={}, output_path=None, output_sha256=None), receipt_id=design)
        work_ops.save_design_link(store, design, {
            "schema_version": 1, "run_id": design, "branch": name, "target_ref": "refs/remotes/origin/main", "head_sha": "", "mode": "upfront",
            "had_diff": False, "output_path": None, "created_ns": base.now_ns(), "implement_links": []})
        self.assertEqual(holds(self.look()), [], "the design is for this branch")
        self.assertEqual(self.ok("verify", "--json", cwd=self.lane).result()["holds"], [])

        store.append("implement", None, dict(
            common, session_id="s1", continued_from=None, continuation_index=0, contract_sha256="b" * 64, worktree_id="0" * 16, scope_violated=False,
            violating_paths=[], changed_paths=["src/lane.py"], applied_operations=[]), receipt_id=run)
        work_ops.save_impl_link(store, run, name, "0" * 16, base.now_ns())
        found, told = self.look(), self.verify()
        self.assertEqual((holds(found), holds(told)), (["review_missing"],) * 2, "Claude wrote a part of it, so its approval does not do")
        self.assertEqual(found["next_actions"], told["next_actions"])

    def test_who_has_read_it_all_has_nothing_read_again(self):
        """`dashboard` reads the receipts, the locks and the links at one moment. What came of that holds for every worktree, also an error."""
        repo, store, settings = gitio.open_repo(self.repo), receipts.Store(sup.REPO_ID), config.load_user_config()
        self.review(self.lane, found=[sup.finding(file="src/lane.py")])
        plain, loaded = status.examine(repo, store, settings), status._load(store)
        self.assertNotIn("branches", plain, "nobody has asked for more")
        loaded.impl_links, loaded.design_links, seen, asked = ([], []), [], {}, []

        def resolve(name):
            asked.append(name)
            return gitio.resolve_target(repo, name)

        away = gitio.Worktree("", self.git("rev-parse", "cofleet"), "cofleet", False, False, False)
        never = mock.Mock(side_effect=AssertionError("it was read already"))
        with mock.patch.multiple(work_ops, load_work_runs=never, load_impl_links=never, load_design_links=never, load_designs=never), \
                mock.patch.multiple(receipts.Store, load=never, _load_unlocked=never), mock.patch.object(outcome, "load_delivery", never):
            found = status.examine(repo, store, settings, loaded=loaded, seen=seen, resolve=resolve, beside=[away])
            [other] = found.pop("branches")
            self.assertEqual(found, plain)
            loaded.design_links = base.SwarmError("state_unwritable", "cannot read the designs")
            broken = status.examine(repo, store, settings, loaded=loaded)
        self.assertEqual({(wt["error"], wt["holds"] is None) for wt in broken["worktrees"]}, {("state_unwritable", True)}, "one that is told for each of them")
        self.assertEqual((other["path"], other["worktree_id"], other["branch"], other["changed_paths"]), ("", "", "cofleet", ["src/app.py"]))
        self.assertEqual(set(asked), {None})
        self.assertEqual(set(seen), {(self.repo, "feat/x"), (self.lane, "feat/lane"), ("", "cofleet")})
        situation, verdict, line = seen[self.lane, "feat/lane"]
        self.assertEqual([one["uid"] for one in status.open_findings(line)], list(verdict.holds[0].items))
        self.assertEqual((seen["", "cofleet"][0].worktree_id, situation.worktree_id), ("", work._worktree_id(self.lane)))

    def test_it_says_the_same_as_verify(self):
        uids = self.review(self.lane, found=[sup.finding(file="src/lane.py")])
        found = self.look()
        self.assertEqual(found["next_actions"], self.verify()["next_actions"])
        self.assertEqual([(one["action"], one.get("reviewer")) for one in found["next_actions"]], [("fix_findings", None), ("run_dispute_round", "claude")])
        self.assertEqual(found["next_actions"][0]["findings"], uids)


if __name__ == "__main__":
    unittest.main()
