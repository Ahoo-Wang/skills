import sys; sys.dont_write_bytecode = True
import json
import os
import unittest
from unittest import mock

import _support as sup
from cofleet import base, config, dashboard, gitio, outcome, policy, receipts, retro, runs, status, work_ops
from cofleet.base import SwarmError

SEC = 10**9
MAIN = "refs/remotes/origin/main"


class Board(sup.RepoCase):
    """A repository with what the commands leave in its state directory."""

    def setUp(self):
        super().setUp()
        self.store = receipts.Store(sup.REPO_ID)

    def board(self, **more):
        return dashboard.examine(gitio.open_repo(self.repo), self.store, config.load_user_config(), **more)

    def survey(self):
        return dashboard._survey(gitio.open_repo(self.repo), self.store, config.load_user_config(), None, dashboard._observe(self.store))

    def lanes(self, found):
        return {lane["branch"]: lane for lane in found["lanes"]}

    def kinds(self, found):
        return [one["kind"] for one in found["decisions"]]

    def worktree(self, name, path="src/more.py", text="x = 1\n", onto=MAIN, when="2026-02-01T00:00:00Z"):
        """A worktree with a branch and one commit of its own."""
        place = os.path.join(self.tmp, "wt-" + name.replace("/", "-"))
        self.git("worktree", "add", "-q", "-b", name, place, onto)
        self.put(os.path.join(place, path), text)
        self.git("add", "-A", cwd=place)
        self.git("commit", "-q", "-m", name, cwd=place, GIT_COMMITTER_DATE=when, GIT_AUTHOR_DATE=when)
        return place

    def branch(self, name, *about, **more):
        """The same branch, when its worktree is gone."""
        self.git("worktree", "remove", "--force", self.worktree(name, *about, **more))

    def started(self, subject, backend="claude", deadline_ns=1):
        run_id = base.new_id("s")
        self.store.append("started", subject, {
            "source": "cli", "mode": "blind", "backend": backend, "destination": "openai:api" if backend == "codex" else "anthropic:signed-in",
            "authors": ["human"], "declared_risk": "routine", "effective_risk": "routine", "requested_model": None, "requested_effort": None,
            "timeout_sec": 60, "deadline_ns": deadline_ns, "view_path": "/tmp/v", "view_token_sha256": "0" * 64, "input_sha256": {}, "prior_uids": [],
        }, receipt_id=run_id)
        return run_id

    def review(self, place=None, found=(), cost=1.5, backend="claude", gaps=(), not_checkable=()):
        """A whole blind review of what a worktree has now, and the uids of what it has found."""
        subject = gitio.load_subject(gitio.open_repo(place or self.repo), None).data
        run_id, is_codex = self.started(subject, backend), backend == "codex"
        uids = ["f-" + base.sha256((run_id + "\0" + one["id"]).encode())[:12] for one in found]
        verdict = "changes_requested" if found else "approved"
        self.store.append("review", subject, {
            "run_id": run_id, "source": "cli", "mode": "blind", "reviewed_from": subject["merge_base"], "outcome": verdict, "reasons": [],
            "family": "openai" if is_codex else "claude", "observed_model": "gpt-6.3-astra" if is_codex else "claude-opus-5-6", "observed_effort": "high",
            "read_evidence": "shell_heuristic" if is_codex else "tool_exact", "observed_reads": [],
            "coverage": {"changed": 1, "covered": 1, "unread": [], "not_checkable": list(not_checkable)},
            "report": sup.report(verdict, found, not_checked=[sup.gap(one) for one in gaps]),
            "finding_index": [{"uid": uid, "id": one["id"], "blocking": True} for uid, one in zip(uids, found)],
            "cost_usd": cost, "usage": None, "duration_ms": 1, "cleanup": "confirmed", "log_path": None,
        })
        return uids

    def ship(self, place=None):
        subject = gitio.load_subject(gitio.open_repo(place or self.repo), None).data
        outcome.append_delivery(self.store, "shipped", subject, {
            "forge": "github", "forge_repo": "team/app", "pr_number": 42, "pr_url": "https://example.com/pr/42", "pr_action": "create",
            "branch": subject["branch"], "target_ref": subject["target_ref"], "target_tip": subject["target_tip"], "head_sha": subject["head_sha"],
            "head_tree": subject["head_tree"], "prev_remote_sha": "", "force_rewrite": False, "merge_mode": "open_manual", "required_checks": [],
            "effective_risk": "routine", "review_receipt_ids": [], "gate_receipt_ids": [], "waiver_ids": [], "plan_digest": "a" * 64,
            "first_ship": True, "overlap_count": 0, "overlap_waived": False})

    def crash(self, place):
        """What an `implement` run leaves behind that was killed."""
        work_ops.save_work_run(self.store, "i-" + "c" * 16, {
            "schema_version": 1, "run_id": "i-" + "c" * 16, "worktree_id": runs.worktree_id(place), "worktree_path": place, "contract_sha256": "0" * 64,
            "pre_state": {}, "session_id": "sess-lost", "started_ns": 100})

    def gate(self, gate_id="unit", branch="feat/x", place=None):
        """A gate that goes on for as long as the test does."""
        with self.store.locked():
            run = self.store.begin("g-" + "d" * 16)
            runs.note(run, root=place or self.repo, kind="gate", gate_id=gate_id, scope="head", branch=branch)
        self.addCleanup(run.release)
        return "g-" + "d" * 16

    def spoil(self):
        """A receipt that nobody can read."""
        self.store._make()
        return self.put(os.path.join(self.store.receipts, "%020d-gate-g-%s.json" % (1, "e" * 16)), "{", 0o600)


class Shown(Board):
    def test_it_reads_and_makes_nothing(self):
        self.fake_claude()
        before = sup.tree_hash(self.tmp)
        found, human = self.ok("dashboard", "--json").result(), self.ok("dashboard").out
        self.ok("dashboard", "--json", "--redact", "--base", "main")
        self.assertEqual(sup.tree_hash(self.tmp), before)
        self.assertEqual(os.listdir(self.state), [], "no directory and no lock either")
        self.assertEqual((found["schema"], found["repo_id"], found["redacted"]), ("cofleet/dashboard-v1", sup.REPO_ID, False))
        self.assertEqual(found["target"], {"ref": MAIN, "tip": self.git("rev-parse", MAIN)})
        [lane] = found["lanes"]
        self.assertEqual({key: lane[key] for key in ("lane_id", "kind", "branch", "path", "stage", "risk", "dirty", "findings", "runs", "changed_paths", "error")}, {
            "lane_id": "wt:" + runs.worktree_id(self.repo), "kind": "worktree", "branch": "feat/x", "path": self.repo, "stage": "review", "risk": "routine",
            "dirty": False, "findings": [], "runs": [], "changed_paths": ["src/app.py"], "error": None})
        self.assertEqual((found["live"], found["decisions"], found["unscanned_branches"]), ({"runs": []}, [], 0))
        self.assertEqual((found["spend"]["total_usd"], found["spend"]["is_lower_bound"], found["health"]["is_lower_bound"]), (0, False, False))
        for part in ("dashboard: %s (target=%s)\n" % (sup.REPO_ID, MAIN), "lane:      feat/x [review] risk=routine holds=review_missing\n", "spend:     $0.00 "):
            self.assertIn(part, human)

        # The same with state that is there. Only whoever writes a receipt makes the lock.
        self.review(found=[sup.finding(file="src/app.py")])
        self.crash(self.repo)
        before = sup.tree_hash(self.tmp)
        for args in ((), ("--json",), ("--redact",)):
            self.ok("dashboard", *args)
        dashboard.live(self.store)
        self.assertEqual(sup.tree_hash(self.tmp), before)
        self.assertEqual(self.calls(), [], "nobody was asked")

    def test_a_lane_says_the_same_as_status(self):
        uids = self.review(found=[sup.finding(file="src/app.py")])
        place = self.worktree("feat/y")
        self.put(os.path.join(place, "left.txt"), "x\n")
        plain, found = self.ok("status", "--json").result(), self.ok("dashboard", "--json").result()
        lanes = self.lanes(found)
        for entry in plain["worktrees"]:
            lane = lanes[entry["branch"]]
            for key in dashboard.LANE_KEYS:
                self.assertEqual(lane[key], entry[key], key)
            self.assertEqual(lane["dirty"], bool(entry["dirty"]))
        for key in dashboard.SECTIONS:
            self.assertEqual(found[key], plain[key], key)
        self.assertEqual({name: lane["stage"] for name, lane in lanes.items()}, {"feat/x": "rework", "feat/y": "editing"})
        self.assertEqual(lanes["feat/x"]["findings"], [
            {"uid": uids[0], "severity": "high", "file": "src/app.py", "line": 1, "title": "It breaks", "family": "claude"}])
        self.assertEqual(lanes["feat/x"]["blocking_trees"], 1)

    def test_a_run_belongs_to_its_lane(self):
        place, now = self.worktree("feat/y"), base.now_ns()
        gate = self.gate(branch="feat/y", place=place)
        found = self.board(now_ns=now + 20 * SEC)
        self.assertEqual({name: (lane["runs"], lane["stage"]) for name, lane in self.lanes(found).items()}, {"feat/x": ([], "review"), "feat/y": ([gate], "running")})
        [row] = found["live"]["runs"]
        self.assertEqual((row["run_id"], row["kind"], row["gate_id"], row["state"], row["worktree_id"]), (gate, "gate", "unit", "running", runs.worktree_id(place)))
        self.assertIn("\nrun:       gate %s [running] unit feat/y for " % gate, dashboard.render(found))

        alone = dashboard.live(self.store, now_ns=now + 20 * SEC)
        self.assertEqual((alone["schema"], alone["repo_id"], alone["generated_ns"], alone["corrupt_receipts"]), (
            "cofleet/dashboard-live-v1", sup.REPO_ID, now + 20 * SEC, 0))
        self.assertEqual(alone["runs"], found["live"]["runs"])
        self.assertTrue(dashboard.render(alone).startswith("live:      %s\nrun:       gate " % sup.REPO_ID))

    def test_a_change_that_is_approved_is_to_be_shipped_once(self):
        self.review()
        found = self.board()
        self.assertEqual((self.lanes(found)["feat/x"]["stage"], self.kinds(found)), ("ready", ["ready_to_ship"]))
        self.assertEqual(found["decisions"][0]["lane_id"], "wt:" + runs.worktree_id(self.repo))
        self.assertIn("\ndecide:    ready_to_ship (feat/x): ", dashboard.render(found))
        self.ship()
        found = self.board()
        self.assertEqual((self.lanes(found)["feat/x"]["stage"], self.kinds(found)), ("shipped", []))
        self.assertEqual(([pr["pr_number"] for pr in found["unmerged_shipped"]], found["delivery"]["shipped_prs"]), ([42], 1))
        self.assertIn("\nshipped:   PR #42 feat/x", dashboard.render(found))

    def test_without_a_target_nothing_is_said_to_be_clean(self):
        self.branch("feat/away")
        self.git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        self.git("update-ref", "-d", MAIN)
        found = self.board()
        [lane] = found["lanes"]
        self.assertEqual((lane["error"], lane["holds"], lane["stage"], lane["risk"], self.kinds(found)), ("usage", None, "unknown", None, ["unknown_lane"]))
        self.assertEqual((found["target"], found["unscanned_branches"]), ({"ref": None, "tip": ""}, 1))
        self.assertIn(" [unknown] risk=unknown holds=unknown", dashboard.render(found))


class Branches(Board):
    """The branches that no worktree has."""

    def test_one_is_a_lane_of_its_own(self):
        self.branch("feat/away", "src/away.py")
        found = self.board()
        lane = self.lanes(found)["feat/away"]
        self.assertEqual({key: lane[key] for key in ("lane_id", "kind", "path", "worktree_id", "stage", "changed_paths", "dirty", "ahead")}, {
            "lane_id": "branch:" + base.sha256(b"feat/away")[:12], "kind": "branch", "path": "", "worktree_id": "", "stage": "review",
            "changed_paths": ["src/away.py"], "dirty": False, "ahead": 1})
        self.assertEqual(lane["head_sha"], self.git("rev-parse", "feat/away"))
        self.assertIn("lane:      feat/away [review] risk=routine holds=review_missing (no worktree)", dashboard.render(found))
        self.assertEqual([lane["branch"] for lane in found["lanes"]], ["feat/x", "feat/away"], "and not main, which says nothing about work")

    def test_it_takes_nothing_from_the_worktree_that_was_asked_in(self):
        """An `implement` run from before there were links is known by its worktree alone. This branch has none."""
        self.branch("feat/away", "src/app.py", "def one():\n    return 5\n")
        self.store.append("implement", None, {
            "backend": "claude", "destination": "anthropic:signed-in", "requested_model": None, "requested_effort": None, "observed_model": None,
            "observed_effort": None, "timeout_sec": 60, "outcome": "ok", "reasons": [], "session_id": None, "continued_from": None, "continuation_index": 0,
            "contract_sha256": "b" * 64, "worktree_id": runs.worktree_id(self.repo), "scope_violated": False, "violating_paths": [],
            "changed_paths": ["src/app.py"], "applied_operations": [], "cost_usd": 1.0, "usage": None, "duration_ms": 1, "cleanup": "confirmed", "log_path": None})
        facts = self.survey()[1]
        self.assertEqual((facts[self.repo, "feat/x"][2].authors, facts["", "feat/away"][2].authors), ({"claude"}, set()))

    def test_one_that_shares_its_name_with_a_tag_keeps_its_runs(self):
        self.branch("feat/away", "src/away.py")
        self.git("tag", "feat/away")
        work_ops.save_impl_link(self.store, "i-" + "1" * 16, "heads/feat/away", "0" * 16, 1)
        situation, _, line = self.survey()[1]["", "feat/away"]
        self.assertEqual((situation.subject["branch"], line.authors), ("heads/feat/away", {"claude"}))
        self.assertIn("feat/away", dashboard._told(dashboard._observe(self.store)))
        self.assertEqual(self.lanes(self.board())["feat/away"]["branch"], "feat/away", "it is shown by the name that somebody gave it")

    def test_what_is_done_or_no_work_is_no_lane(self):
        self.branch("feat/squashed", "src/done.py", "done = 1\n")
        self.on_target({"src/done.py": "done = 1\n"})
        self.git("branch", "feat/merged", MAIN)
        tree = self.git("rev-parse", "HEAD^{tree}")
        self.git("branch", "pages", self.git("commit-tree", tree, "-m", "a website"))
        self.assertEqual(list(self.lanes(self.board())), ["feat/x"])
        work_ops.save_impl_link(self.store, "i-" + "1" * 16, "pages", "0" * 16, 1)
        lane = self.lanes(self.board())["pages"]
        self.assertEqual((lane["error"], lane["stage"], lane["next_actions"]), ("ambiguous_merge_base", "unknown", []), "somebody has worked on it here")

    def test_there_is_a_limit_and_what_lies_beyond_it_is_told(self):
        self.assertGreater(dashboard.MAX_BRANCH_SCANS, 0)
        for number, name in enumerate(("one", "two", "three"), 1):
            self.branch("feat/" + name, "src/%s.py" % name, when="2026-02-0%dT00:00:00Z" % number)
        with mock.patch.object(dashboard, "MAX_BRANCH_SCANS", 2):
            found = self.board()
            self.assertEqual((list(self.lanes(found)), found["unscanned_branches"]), (["feat/x", "feat/three", "feat/two"], 1), "the latest first")
            self.assertIn("1 more branches without a worktree", dashboard.render(found))
            work_ops.save_impl_link(self.store, "i-" + "1" * 16, "feat/one", "0" * 16, 1)
            self.assertEqual(list(self.lanes(self.board())), ["feat/x", "feat/one", "feat/three"], "one that was worked on here comes before that")
        found = self.board()
        self.assertEqual((len(found["lanes"]), found["unscanned_branches"]), (4, 0))


class Decisions(Board):
    def test_the_most_urgent_comes_first(self):
        def lane(name, *steps, **more):
            return dict({"lane_id": name, "error": None, "stage": "review", "next_actions": list(steps)}, **more)

        ready = {"action": "ready_to_ship"}
        payload = {
            "corrupt_receipts": ["a"], "main_broken": [{"target_ref": MAIN, "reason": sup.REASON}],
            "live": {"runs": [{"run_id": "s-1", "kind": "review", "state": "stalled", "quiet_sec": 1200}, {"run_id": "s-2", "kind": "review", "state": "quiet", "quiet_sec": 300}]},
            "lanes": [
                lane("one", ready), lane("two", {"action": "inspect_coverage_gap", "why": "of x"}, {"action": "run_review", "reviewer": "host"}), lane("three", error="internal"),
                lane("four", {"action": "escalate_human", "reason": "rework_cap", "why": "think"}),
                lane("five", {"action": "escalate_human", "reason": "dispute_impasse", "why": "perhaps", "optional": True}),
                lane("six", ready, stage="shipped"), lane("seven", ready),
            ],
        }
        found = dashboard._decisions(payload, [{"run_id": "i-1", "worktree_id": "ab"}])
        self.assertEqual([(one["kind"], one["lane_id"]) for one in found], [
            ("corrupt_receipt", None), ("main_broken", None), ("crashed_run", "wt:ab"), ("escalate_human", "four"), ("stalled_run", None), ("unknown_lane", "three"),
            ("coverage_gap", "two"), ("ready_to_ship", "one"), ("ready_to_ship", "seven")])
        self.assertEqual([one["priority"] for one in found], [1, 2, 3, 4, 5, 6, 7, 8, 8])
        self.assertEqual((found[3]["reason"], found[3]["text"], found[6]["text"]), ("rework_cap", "think", "of x"))
        self.assertIn("20 minutes", found[4]["text"])
        self.assertEqual([one["waive"] for one in found], [None] * 9, "without a verdict nobody knows what could be let go")

    def test_they_come_from_what_is_there(self):
        place = self.worktree("feat/y")
        self.review(place)
        self.crash(self.repo)
        self.ok("main-broken", "arm", "--reason", sup.REASON)
        found = self.board()
        self.assertEqual(self.kinds(found), ["main_broken", "crashed_run"], "nothing goes out while the target is broken")
        self.assertEqual(found["decisions"][1]["lane_id"], self.lanes(found)["feat/x"]["lane_id"])
        self.assertNotIn("--recover-crashed", found["decisions"][1]["text"])
        self.assertEqual(self.lanes(found)["feat/x"]["stage"], "crashed")
        self.assertEqual([one["waive"] for one in found["decisions"]], [None, None])
        self.ok("main-broken", "clear", "--reason", sup.REASON)
        found = self.board()
        self.assertEqual(self.kinds(found), ["crashed_run", "ready_to_ship"])
        self.assertEqual([one["waive"] for one in found["decisions"]], [None, None])
        self.spoil()
        found = self.board()
        self.assertEqual(self.kinds(found)[0], "corrupt_receipt")
        self.assertEqual({one["waive"] for one in found["decisions"]}, {None})

    def test_every_step_has_a_stage_and_every_question_a_place(self):
        self.assertLessEqual(set(dashboard.ASKED), set(dashboard.STAGES))
        self.assertLessEqual(set(dashboard.ASKED.values()), set(dashboard.DECISIONS))


class Waivable(Board):
    """What a decision says of the call that lets it go."""

    def offer(self, hold, **more):
        return dict({"hold": hold, "head_sha": self.git("rev-parse", "HEAD"), "finding_uids": [], "gate_ids": [], "review_ids": [], "review_gaps": []}, **more)

    def asked(self, found):
        """{kind of a decision: what it offers}"""
        return {one["kind"]: one["waive"] for one in found["decisions"]}

    def two_votes(self):
        """A change of high risk with snapshot coverage gaps, approved by two families. Gives {id of an approval: its gaps}."""
        self.commit("ci", {".github/workflows/ci.yml": "on: push\n"})
        nc = [[{"path": "the build", "reason": "binary"}, {"path": "the schema", "reason": "binary"}], [{"path": "the build", "reason": "binary"}]]
        self.review(not_checkable=nc[0])
        self.review(not_checkable=nc[1], backend="codex")
        return dict(zip((one["id"] for one in self.receipts().of("review")),
                        (["%s (%s)" % (g["path"], g["reason"]) for g in row] for row in nc)))

    def test_each_approval_stands_with_its_own_gaps(self):
        """Two that leave out the same are two all the same, for the call has to name both."""
        by_vote = self.two_votes()
        names = sorted(by_vote)
        found = self.board()
        self.assertEqual(self.asked(found), {
            "coverage_gap": self.offer("coverage_gap", review_ids=names, review_gaps=[{"review_id": name, "gaps": by_vote[name]} for name in names])})

        # And `waive` takes just that.
        offer = self.asked(self.board())["coverage_gap"]
        self.confirmed("waive", "--expect-head", offer["head_sha"], "--hold", offer["hold"],
                       *(word for name in offer["review_ids"] for word in ("--review", name)), "--reason", sup.REASON)
        self.assertNotIn("coverage_gap", self.asked(self.board()))
        self.ok("verify")
        self.assertEqual(self.asked(self.board()), {"ready_to_ship": None})

    def test_one_that_was_let_go_is_not_asked_about_again(self):
        by_vote = self.two_votes()
        self.confirmed("waive", "--hold", "coverage_gap", *(word for name in by_vote for word in ("--review", name)), "--reason", sup.REASON)
        self.review(not_checkable=[{"path": "the licence", "reason": "binary"}])
        last = self.receipts().of("review")[-1]["id"]
        self.assertEqual(self.asked(self.board())["coverage_gap"], self.offer("coverage_gap", review_ids=[last], review_gaps=[{"review_id": last, "gaps": ["the licence (binary)"]}]))

    def test_the_limit_of_rework(self):
        self.review(found=[sup.finding(file="src/app.py")])
        self.assertEqual(self.asked(self.board()), {}, "that is for whoever works on it")
        with mock.patch.object(policy, "REWORK_LIMIT", 1), mock.patch.object(policy, "MAX_LIFTS", 0):
            found = self.board()
        self.assertEqual([(one["reason"], one["waive"]) for one in found["decisions"]], [("rework_cap", self.offer("rework_cap"))])

    def test_what_a_step_is_about(self):
        """A dispute without an end is about some findings, and not about every one that is open."""
        uids = self.review(found=[sup.finding(name, file="src/app.py") for name in ("F1", "F2")])
        fact = self.survey()[1][self.repo, "feat/x"]
        for step, expected in (
            ({"reason": "dispute_impasse", "findings": uids[1:]}, self.offer("open_blocking", finding_uids=uids[1:])),
            ({"reason": "open_blocking"}, self.offer("open_blocking", finding_uids=sorted(uids))),
            ({"reason": "independent_reviewer_unavailable"}, self.offer("review_missing")),
            ({"reason": "no_base_gates"}, None), ({"reason": "rework_cap"}, None), ({"reason": "active_review_in_flight"}, None), ({}, None),
        ):
            for redact in (False, True):
                self.assertEqual(dashboard._offer(dict(step, action="escalate_human"), fact, redact), expected, step)

    def test_what_is_hidden(self):
        by_vote = self.two_votes()
        names, found = sorted(by_vote), self.board(redact=True)
        self.assertEqual(self.asked(found), {
            "coverage_gap": self.offer("coverage_gap", review_ids=names, review_gaps=[
                {"review_id": name, "gaps": [status.REDACTED] * len(by_vote[name])} for name in names])})
        for gap in ("the build", "the schema"):
            self.assertIn(gap, json.dumps(self.board()), "or the test says nothing")
            self.assertNotIn(gap, json.dumps(found))

    def test_the_name_of_a_gate_is_hidden(self):
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "gates": {"secret-gate": {"argv": ["true"]}}})})
        fact, step = self.survey()[1][self.repo, "feat/x"], {"action": "escalate_human", "reason": "gates_missing"}
        self.assertEqual(dashboard._offer(step, fact, False), self.offer("gates_missing", gate_ids=["secret-gate"]))
        self.assertEqual(dashboard._offer(step, fact, True), self.offer("gates_missing", gate_ids=["gate:" + base.sha256(b"secret-gate")[:12]]))


class Sums(Board):
    """Spend and health. What nobody knows makes a sum the least that it can be, and never a good sign."""

    def spend(self):
        found = self.board()["spend"]
        return found["total_usd"], found["uncosted_runs"], found["lost_runs"], found["is_lower_bound"]

    def test_a_run_that_names_no_cost(self):
        self.review(cost=1.5)
        self.assertEqual(self.spend(), (1.5, 0, 0, False))
        self.assertIn("\nspend:     $1.50 in all", dashboard.render(self.board()))
        self.review(cost=None, backend="codex")
        self.assertEqual(self.spend(), (1.5, 1, 0, True))
        self.assertIn("\nspend:     at least $1.50 in all", dashboard.render(self.board()))

    def test_a_run_that_was_killed(self):
        self.review(cost=1.5)
        self.started(gitio.load_subject(gitio.open_repo(self.repo), None).data)
        self.assertEqual(self.spend(), (1.5, 0, 1, True))
        self.crash(self.repo)
        self.assertEqual(self.spend(), (1.5, 0, 2, True))

    def test_a_gate_that_was_killed_has_spent_nothing(self):
        """It leaves its lock behind as any run does, but it has asked no model, so the sum is still all that there is."""
        self.review(cost=1.5)
        name = "g-" + "d" * 16
        with self.store.locked():
            run = self.store.begin(name)
            runs.note(run, root=self.repo, kind="gate", gate_id="unit", scope="head", branch="feat/x")
        os.close(run.descriptor)  # as the kernel does it for a process that dies: the lock is let go, and its file stays
        [row] = self.board()["live"]["runs"]
        self.assertEqual((row["run_id"], row["kind"], row["state"]), (name, "gate", "crashed"))
        self.assertEqual(self.spend(), (1.5, 0, 0, False))

    def test_a_receipt_that_nobody_can_read(self):
        self.review(cost=1.5)
        path = self.spoil()
        self.assertEqual(self.spend(), (1.5, 0, 0, True))
        found = self.board()
        self.assertEqual((found["health"]["corrupt_receipts"], found["health"]["is_lower_bound"], self.kinds(found)), (1, True, ["corrupt_receipt"]))
        self.assertTrue(found["corrupt_receipts"][0].startswith(path + ": "))
        self.assertEqual(dashboard.live(self.store)["corrupt_receipts"], 1)

    def test_the_numbers_are_those_of_retro(self):
        self.review(cost=2.0, found=[sup.finding(file="src/app.py")])
        self.review(cost=None, backend="codex")
        self.ship()
        now = base.now_ns() + 2 * 3600 * SEC
        told = retro.evaluate(self.repo, config.load_user_config(), retro.RetroOptions(), now_ns=now)
        found = self.board(now_ns=now)
        self.assertEqual(found["delivery"], told["delivery"])
        self.assertEqual({key: found["spend"][key] for key in told["spend"]}, told["spend"])
        self.assertEqual(found["health"]["anomalies"], told["anomalies"])
        self.assertEqual([one["code"] for one in told["anomalies"]], ["unsynced_shipped_prs"])
        self.assertIn("\nanomaly:   [warning] 1 shipped PR(s) ", dashboard.render(found))


class Redacted(Board):
    def busy(self):
        """Something of everything that has a name."""
        place = self.worktree("feat/secret", "src/app.py", "def one():\n    return 9\n")
        self.branch("feat/secret-away", "src/secret.py")
        self.review(found=[sup.finding(file="src/app.py")])
        self.ship()
        self.crash(place)
        self.gate("secret-gate", "feat/x")
        self.ok("main-broken", "arm", "--reason", sup.REASON)
        return place

    def test_no_name_gets_out(self):
        self.busy()
        plain, found = (self.ok("dashboard", "--json", *args).result() for args in ((), ("--redact",)))
        told = json.dumps(found) + self.ok("dashboard", "--redact").out + json.dumps(dashboard.live(self.store, redact=True))
        told += dashboard.render(dashboard.live(self.store, redact=True))
        for name in (self.tmp, sup.REPO_ID, "feat/", "secret", "src/app.py", "team/app", "example.com", sup.REASON, "It breaks"):
            self.assertIn(name, json.dumps(plain), "or the test says nothing")
            self.assertNotIn(name, told)
        self.assertNotIn("sess-lost", told)
        self.assertEqual((found["redacted"], found["repo_id"]), (True, "repo:" + base.sha256(sup.REPO_ID.encode())[:12]))
        self.assertEqual(set(found), set(plain))

        # It says as much about the state of the work.
        self.assertEqual(len(plain["lanes"]), 3)
        for was, now in zip(plain["lanes"], found["lanes"]):
            self.assertEqual(set(now), set(was))
            for key in ("lane_id", "kind", "stage", "risk", "runs", "worktree_id", "head_sha", "blocking_trees", "changed_path_count", "error"):
                self.assertEqual(now[key], was[key], key)
            self.assertEqual([hold["code"] for hold in now["holds"]], [hold["code"] for hold in was["holds"]])
            self.assertEqual([one["uid"] for one in now["findings"]], [one["uid"] for one in was["findings"]])
        self.assertEqual([(one["kind"], one["lane_id"]) for one in found["decisions"]], [(one["kind"], one["lane_id"]) for one in plain["decisions"]])
        self.assertEqual(found["spend"], plain["spend"])
        self.assertEqual([(run["run_id"], run["gate_id"]) for run in found["live"]["runs"] if run["kind"] == "gate"],
                         [("g-" + "d" * 16, "gate:" + base.sha256(b"secret-gate")[:12])])

        self.spoil()
        self.assertNotIn(self.tmp, json.dumps(self.ok("dashboard", "--json", "--redact").result()))

    def test_what_somebody_adds_elsewhere_is_not_shown_by_itself(self):
        """Only what is named in the lists of `dashboard` is taken over, so a new key has to be thought of first."""
        self.busy()
        looked, live, summarize = status._inspect_worktree, runs.live, retro.summarize
        alert = {"code": "x", "severity": "warning", "message": "about feat/new-one", "where": "feat/new-one"}
        with mock.patch.object(status, "_inspect_worktree", lambda *given: dict(looked(*given), note="feat/new-one")), \
                mock.patch.object(runs, "live", lambda *given: [dict(row, note="feat/new-one") for row in live(*given)]), \
                mock.patch.object(retro, "summarize", lambda *given: dict(summarize(*given), anomalies=[alert])):
            found = self.board(redact=True)
            told = json.dumps(found) + dashboard.render(found) + json.dumps(dashboard.live(self.store, redact=True))
        self.assertNotIn("new-one", told)
        self.assertEqual(found["health"]["anomalies"], [{"code": "x", "severity": "warning"}])

    def test_an_error_has_no_text(self):
        for args, where, code in (
            ((), self.home, "usage"), (("--bsae", "feat/secret"), self.repo, "usage"), (("feat/secret",), self.repo, "usage"),
        ):
            ran = self.swarm("dashboard", *args, "--redact", cwd=where)
            self.assertEqual((ran.code, ran.error, ran.done["command"], ran.done["receipt"]), (64, code, "dashboard", None), str(ran))
            for name in (self.tmp, "secret"):
                self.assertNotIn(name, ran.out + ran.err)
        self.assertIn(self.home, self.swarm("dashboard", cwd=self.home).err, "without it everything is told")
        self.put(os.path.join(self.config, "config.json"), "{", 0o600)
        ran = self.swarm("dashboard", "--redact")
        self.assertEqual((ran.error, self.tmp in ran.out + ran.err), ("config_invalid", False))

        for error, code in ((SwarmError("state_locked", "feat/secret"), "state_locked"), (ValueError("feat/secret"), "internal")):
            with self.assertRaises(SwarmError) as caught, dashboard.hidden(True):
                raise error
            self.assertEqual((caught.exception.code, "secret" in str(caught.exception)), (code, False))
            with self.assertRaises(type(error)) as caught, dashboard.hidden(False):
                raise error
            self.assertIs(caught.exception, error)
        with self.assertRaises(KeyboardInterrupt), dashboard.hidden(True):
            raise KeyboardInterrupt


class Unread(Board):
    """What could not be read while the lock was held is not read later without it."""

    def test_designs_are_asked_for_once(self):
        self.worktree("feat/y")
        self.branch("feat/away", "src/away.py")
        self.ok("main-broken", "arm", "--reason", sup.REASON)
        answers = [SwarmError("state_unwritable", "cannot read the designs"), AssertionError("they were read again, without the lock")]
        with mock.patch.object(work_ops, "load_design_links", side_effect=answers) as asked, \
                mock.patch.object(work_ops, "load_designs", side_effect=AssertionError("this reads them again")):
            found = self.board()
        self.assertEqual(asked.call_count, 1)
        self.assertEqual({name: (lane["error"], lane["holds"], lane["stage"]) for name, lane in self.lanes(found).items()},
                         dict.fromkeys(("feat/x", "feat/y", "feat/away"), ("state_unwritable", None, "unknown")), "nobody knows, which is not clean")
        self.assertEqual(found["corrupt_receipts"], ["cannot read the designs"])
        self.assertEqual(self.kinds(found), ["corrupt_receipt", "main_broken"] + ["unknown_lane"] * 3)
        self.assertEqual({lane["error"] for lane in self.board()["lanes"]}, {None}, "the next look finds them")

    def test_a_folder_that_nobody_can_list(self):
        if not os.geteuid():
            self.skipTest("root may read everything")
        folder = os.path.dirname(work_ops.save_design_link(self.store, "a-" + "1" * 16, {"schema_version": 1, "run_id": "a-" + "1" * 16}))
        os.chmod(folder, 0)
        self.addCleanup(os.chmod, folder, 0o700)
        found = self.ok("dashboard", "--json").result()
        self.assertEqual([lane["error"] for lane in found["lanes"]], ["state_unwritable"])
        self.assertTrue(found["corrupt_receipts"][0].startswith("cannot read %s (" % folder), found["corrupt_receipts"])
        self.assertNotIn(self.tmp, self.ok("dashboard", "--redact").out)


if __name__ == "__main__":
    unittest.main()
