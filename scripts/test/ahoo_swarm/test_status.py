import sys; sys.dont_write_bytecode = True
import fcntl
import os
import shutil
import unittest

import _support as sup
from ahoo_swarm import base, outcome, receipts, work, work_ops


class StatusTests(sup.RepoCase):
    def test_status_is_readonly_and_summarizes_worktrees_locks_holds_broken_shipped_and_overlaps(self):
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

        # 3) Blocking review on feat/x (1/4), armed main-broken, active & stale locks, crashed work-run, unmerged shipped PR!
        store = receipts.Store(sup.REPO_ID)
        store._make()
        subj_x = sup.subject(1)
        from ahoo_swarm import gitio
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
        self.ok("main-broken", "arm", "--reason", sup.REASON)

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

        self.assertEqual(res["locks"]["active"], ["s-1111111111111111.lock"])
        self.assertEqual(res["locks"]["stale"], ["s-2222222222222222.lock"])
        self.assertEqual([r["run_id"] for r in res["work_runs"]["crashed"]], ["i-crashed000000001"])
        self.assertEqual([m["target_ref"] for m in res["main_broken"]], ["refs/remotes/origin/main"])
        self.assertEqual([p["pr_number"] for p in res["unmerged_shipped"]], [42])

        overlaps = {(tuple(sorted(o["worktrees"])), tuple(o["paths"])): o["stacked"] for o in res["overlaps"]}
        self.assertIs(overlaps[(("feat/overlap", "feat/x"), ("src/app.py",))], False)
        self.assertIs(overlaps[(("feat/stacked", "feat/x"), ("src/app.py",))], True)

        # Human output mentions key summaries cleanly.
        for expected in ("blocking=1/4", "CRASHED(i-crashed000000001)", "MISSING", "PR #42", "overlap:", "broken:"):
            self.assertIn(expected, human)


if __name__ == "__main__":
    unittest.main()
