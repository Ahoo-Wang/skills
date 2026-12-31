import sys; sys.dont_write_bytecode = True
import json
import os
import unittest
from unittest import mock

import _support as sup
from ahoo_swarm import base, gitio, outcome, receipts, retro


def _write_core(store, kind, subject, body, *, created_ns=None, cli_version="1.0.0+v1", receipt_id=None):
    store._make()
    rid = receipt_id or base.new_id(receipts.PREFIXES[kind])
    rec = {
        "schema_version": 1, "kind": kind, "id": rid,
        "created_ns": created_ns if created_ns is not None else base.now_ns(),
        "repo_id": store.repo_id, "cli_version": cli_version, "state_overridden": False,
        "subject": subject, "body": body,
    }
    rec["digest"] = receipts.digest_of(rec)
    base.durable_write(store.receipts, receipts._file_name(rec), base.canonical(rec) + b"\n")
    return rid


def _write_delivery(store, kind, subject, body, *, created_ns=None, cli_version="1.0.0+v1"):
    folder = outcome.ensure_store_dirs(store, "ship-receipts")
    rid = base.new_id(outcome.PREFIXES[kind])
    rec = {
        "schema_version": 1, "kind": kind, "id": rid,
        "created_ns": created_ns if created_ns is not None else base.now_ns(),
        "repo_id": store.repo_id, "cli_version": cli_version, "state_overridden": False,
        "subject": subject, "body": body,
    }
    rec["digest"] = receipts.digest_of(rec)
    base.durable_write(folder, outcome._file_name(rec), base.canonical(rec) + b"\n")
    return rid


def _review_pair(store, subj, *, backend="claude", mode="blind", outcome_val="approved", findings=(), cost=1.0,
                 duration_ms=1000, usage=None, created_ns=None, cli_version="1.0.0+v1", reasons=(), not_checked=()):
    ts = created_ns if created_ns is not None else base.now_ns()
    run_id = _write_core(store, "started", subj, {
        "source": "host" if backend == "host" else "cli", "mode": mode, "backend": backend,
        "destination": "host" if backend == "host" else ("openai:signed-in" if backend == "codex" else "anthropic:signed-in"),
        "authors": ["gemini"], "declared_risk": "routine", "effective_risk": "routine",
        "requested_model": None, "requested_effort": None, "timeout_sec": 2700,
        "deadline_ns": ts + 2700 * 10**9, "view_path": "/tmp/v", "view_token_sha256": "0" * 64,
        "input_sha256": {}, "prior_uids": [],
    }, created_ns=ts, cli_version=cli_version)
    f_index = [{"uid": "f-%012x" % (i + 1), "id": f["id"], "blocking": f["severity"] != "minor"} for i, f in enumerate(findings)]
    family = {"claude": "claude", "codex": "openai", "host": "gemini"}[backend]
    read_ev = {"claude": "tool_exact", "codex": "shell_heuristic", "host": "self_report"}[backend]
    _write_core(store, "review", subj, {
        "run_id": run_id, "source": "host" if backend == "host" else "cli", "mode": mode,
        "reviewed_from": subj["merge_base"], "outcome": outcome_val, "reasons": list(reasons),
        "family": family, "observed_model": "m-" + backend, "observed_effort": "high" if backend != "host" else None,
        "read_evidence": read_ev, "observed_reads": [],
        "coverage": {"changed": 1, "covered": 1, "unread": [], "not_checkable": []},
        "report": sup.report("approved" if not findings else "changes_requested", findings=findings, not_checked=not_checked),
        "finding_index": f_index, "cost_usd": cost, "usage": usage, "duration_ms": duration_ms,
        "cleanup": "confirmed" if backend != "host" else "not_applicable", "log_path": None,
    }, created_ns=ts + 1, cli_version=cli_version)
    return run_id


def _shipped_and_outcome(store, subj, pr, *, merged=True, green=True, real_fail=0, cancelled=0, updates=0,
                         created_ns=None, cli_version="1.0.0+v1", overlap_count=0, write_outcome=True):
    ts = created_ns if created_ns is not None else base.now_ns()
    pid = _write_delivery(store, "shipped", subj, {
        "forge": "github", "forge_repo": "team/app", "pr_number": pr, "pr_url": "https://example.com/pr/%d" % pr,
        "pr_action": "create", "branch": subj["branch"], "target_ref": subj["target_ref"],
        "target_tip": subj["target_tip"], "head_sha": subj["head_sha"], "head_tree": subj["head_tree"],
        "prev_remote_sha": "", "force_rewrite": False, "merge_mode": "auto_merge_pinned",
        "required_checks": ["ci"], "effective_risk": "routine", "review_receipt_ids": [],
        "gate_receipt_ids": [], "waiver_ids": [], "plan_digest": "a" * 64, "first_ship": True,
        "overlap_count": overlap_count, "overlap_waived": False,
    }, created_ns=ts, cli_version=cli_version)
    if write_outcome:
        _write_delivery(store, "outcome", None, {
            "source": "forge", "enrichment": False, "forge": "github", "forge_repo": "team/app",
            "pr_number": pr, "shipped_receipt_ids": [pid], "terminal_state": "merged" if merged else "closed",
            "merged_at": "2026-12-30T05:00:00Z" if merged else None,
            "first_ship_sha": subj["head_sha"], "final_head_sha": subj["head_sha"] if green else sup.oid(9999),
            "first_ship_sha_matched": green, "ship_update_count": updates, "post_open_commits": updates,
            "ci_real_failures": real_fail, "ci_cancelled": cancelled, "first_push_green": green,
            "escaped_defect": None, "root_cause": None, "note": None,
        }, created_ns=ts + 100, cli_version=cli_version)


def _impl_receipt(store, *, session_id="s1", cost=1.0, outcome_val="ok", scope_violated=False,
                  violating=(), created_ns=None, cont_idx=0, cont_from=None, usage=None, cli_version="1.0.0+v1", reasons=None, cleanup="confirmed"):
    ts = created_ns if created_ns is not None else base.now_ns()
    return _write_core(store, "implement", None, {
        "backend": "claude", "destination": "anthropic:signed-in", "requested_model": "opus", "requested_effort": "high",
        "observed_model": "claude-opus-5-6", "observed_effort": "high", "timeout_sec": 3600,
        "outcome": outcome_val, "reasons": list(reasons) if reasons is not None else ["timeout"] if outcome_val == "timeout" else [],
        "session_id": session_id, "continued_from": cont_from, "continuation_index": cont_idx,
        "contract_sha256": "b" * 64, "scope_violated": scope_violated, "violating_paths": list(violating),
        "changed_paths": ["src/a.py"] + list(violating), "applied_operations": [],
        "cost_usd": cost, "usage": usage, "duration_ms": 5000, "cleanup": cleanup, "log_path": None,
    }, created_ns=ts, cli_version=cli_version)


def _gate_receipt(store, subj, outcome_val="passed", *, duration_ms=1000, created_ns=None):
    return _write_core(store, "gate", subj, {
        "gate_id": "unit", "scope": "head", "authority": "base_config", "config_oid": None, "argv": ["true"], "tested_tree": subj["head_tree"],
        "outcome": outcome_val, "child_exit": None, "timeout_sec": 1800, "duration_ms": duration_ms, "cleanup": "confirmed",
        "log_path": None, "log_sha256": None,
    }, created_ns=created_ns)


class Failures(sup.RepoCase):
    """Runs that gave no answer: they spoil no number, and are not passed over."""

    now = 1_800_000_000 * 10**9

    def setUp(self):
        super().setUp()
        self.store = receipts.Store(sup.REPO_ID)

    def evaluate(self):
        report = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(strict=True), now_ns=self.now)
        return report, {alert["code"]: alert for alert in report["anomalies"]}

    def strict(self, *codes):
        """What whoever calls it with --strict gets to see."""
        ran = self.swarm("retro", "--strict", "--json")
        self.assertEqual((ran.code, ran.error), (20, "retro_anomaly"))
        for code in codes:
            self.assertIn(code, ran.err)

    def test_a_run_that_was_refused_at_once(self):
        _review_pair(self.store, sup.subject(1), backend="codex", outcome_val="invalid", reasons=("routing_conflict", "no_result"), cost=None,
                     duration_ms=596, created_ns=self.now - 3000)
        codex = self.evaluate()[0]["backends"]["codex"]
        self.assertEqual((codex["runs"], codex["ok_runs"], codex["blockers_per_r1"], codex["duration_ms_p50"]), (1, 0, None, None))

        _review_pair(self.store, sup.subject(1), backend="codex", outcome_val="changes_requested", findings=[sup.finding("F1"), sup.finding("F2")],
                     cost=None, duration_ms=240000, created_ns=self.now - 2000)
        report, alerts = self.evaluate()
        codex = report["backends"]["codex"]
        self.assertEqual({key: codex[key] for key in ("runs", "ok_runs", "non_ok_runs", "invalid_runs", "timeout_runs", "timeout_rate")},
                         {"runs": 2, "ok_runs": 1, "non_ok_runs": 1, "invalid_runs": 1, "timeout_runs": 0, "timeout_rate": 0.0})
        self.assertEqual((codex["blockers_per_r1"], codex["blocking_findings"]), (2.0, 2))
        self.assertEqual((codex["duration_ms_p50"], codex["duration_ms_p95"]), (240000, 240000))
        self.assertEqual((report["stages"]["review"]["non_ok_runs"], report["stages"]["review"]["duration_ms_p50"]), (1, 240000))

        self.assertEqual(sorted(alerts), ["invalid_run"], "a receipt from before v2 may give a reason that no run has any more")
        self.assertEqual((alerts["invalid_run"]["severity"], alerts["invalid_run"]["count"]), ("warning", 1))
        self.assertIn("(no_result=1, routing_conflict=1)", alerts["invalid_run"]["message"])
        self.assertEqual(len(report["recommendations"]), 1)
        self.strict("invalid_run")

    def test_a_backend_that_failed(self):
        for n, reason in enumerate(("rate_limited", "api_error", "rate_limited")):
            _review_pair(self.store, sup.subject(1), outcome_val="backend_failed", reasons=(reason,), cost=None, created_ns=self.now - 3000 + n * 10)
        report, alerts = self.evaluate()
        self.assertEqual(list(alerts), ["backend_failed"])
        self.assertEqual((alerts["backend_failed"]["severity"], alerts["backend_failed"]["count"]), ("warning", 3))
        self.assertIn("(rate_limited=2, api_error=1)", alerts["backend_failed"]["message"])
        self.assertEqual(len(report["recommendations"]), 1)
        self.strict("backend_failed")

    def test_a_run_that_may_have_left_something_running(self):
        """Whoever reads the alert has to know what comes first: the next run would work beside it."""
        _impl_receipt(self.store, outcome_val="invalid", reasons=("cleanup_unconfirmed",), cleanup="unconfirmed", created_ns=self.now - 1000)
        report, alerts = self.evaluate()
        self.assertEqual((alerts["cleanup_unconfirmed"]["severity"], alerts["cleanup_unconfirmed"]["count"]), ("critical", 1))
        self.assertIn("(cleanup_unconfirmed=1)", alerts["invalid_run"]["message"])
        [tip] = [tip for tip in report["recommendations"] if "--recover-crashed" in tip]
        self.assertLess(tip.index("end what"), tip.index("--recover-crashed"))
        self.strict("cleanup_unconfirmed")

    def test_nobody_measures_how_long_a_host_takes(self):
        _review_pair(self.store, sup.subject(1), backend="host", cost=None, duration_ms=0, created_ns=self.now - 3000)
        report, alerts = self.evaluate()
        self.assertEqual((report["backends"]["host"]["duration_ms_p50"], report["backends"]["host"]["duration_ms_p95"]), (None, None))
        self.assertEqual((report["stages"]["review"]["ok_runs"], report["stages"]["review"]["duration_ms_p50"]), (1, None))
        self.assertEqual(alerts, {})
        _review_pair(self.store, sup.subject(1), duration_ms=1200, created_ns=self.now - 2000)
        stage = self.evaluate()[0]["stages"]["review"]
        self.assertEqual((stage["runs"], stage["duration_ms_p50"]), (2, 1200))

    def test_which_stage_ran_out_of_time(self):
        for n in range(8):
            _review_pair(self.store, sup.subject(1), cost=0.1, created_ns=self.now - 9000 + n * 10)
        _gate_receipt(self.store, sup.subject(1), "failed", duration_ms=700, created_ns=self.now - 3000)
        _gate_receipt(self.store, sup.subject(1), "timeout", duration_ms=1800000, created_ns=self.now - 2000)
        report, alerts = self.evaluate()
        self.assertEqual((report["timeout_rate"], report["stages"]["review"]["timeout_rate"]), (0.1, 0.0))
        self.assertEqual(report["stages"]["gate"], {
            "runs": 2, "ok_runs": 1, "non_ok_runs": 1, "timeout_runs": 1, "timeout_rate": 0.5, "duration_ms_p50": 700, "duration_ms_p95": 700})
        self.assertEqual((report["stages"]["architect"]["runs"], report["stages"]["architect"]["timeout_rate"]), (0, None))
        self.assertEqual(list(alerts), ["timeout_rate"])
        self.assertEqual((alerts["timeout_rate"]["by_kind"], alerts["timeout_rate"]["message"]),
                         ({"gate": 1}, "timeout_rate 10.0% exceeds 5% (1/10; gate=1)"))
        [tip] = report["recommendations"]
        self.assertIn("gate timeout_sec", tip)
        self.assertNotIn("--continue-run", tip)
        human = retro.render(report)
        self.assertIn("\nstages:     timeout_rate=0.1\n", human)
        self.assertIn("\nstage[gate]: runs=2 non_ok=1 timeouts=1 timeout_rate=0.5 p50=700ms p95=700ms\n", human)
        self.assertNotIn("stage[architect]", human)

        _impl_receipt(self.store, cost=None, outcome_val="timeout", created_ns=self.now - 1000)
        _review_pair(self.store, sup.subject(1), outcome_val="timeout", cost=None, created_ns=self.now - 500)
        report, alerts = self.evaluate()
        self.assertEqual(alerts["timeout_rate"]["by_kind"], {"gate": 1, "implement": 1, "review": 1})
        for tip, word in zip(report["recommendations"], ("gate --timeout", "--continue-run", "review/architect --timeout")):
            self.assertIn(word, tip)
        self.assertEqual(len(retro._recommendations([{"code": "timeout_rate"}])), 1, "also when nobody says which")

    def test_a_gate_that_never_got_to_an_answer(self):
        for n, ending in enumerate(("passed", "failed", "spawn_failed", "conflict", "mutated", "interrupted")):
            _gate_receipt(self.store, sup.subject(1), ending, created_ns=self.now - 3000 + n * 10)
        gate = self.evaluate()[0]["stages"]["gate"]
        self.assertEqual((gate["runs"], gate["ok_runs"], gate["non_ok_runs"]), (6, 2, 4))


class RetroTests(sup.RepoCase):
    def test_metrics_cancelled_exclusion_dedup_cost_and_multi_backend_roi(self):
        now = 1_800_000_000 * 10**9
        store = receipts.Store(sup.REPO_ID)
        s1, s2, s3 = sup.subject(1, branch="feat/a"), sup.subject(2, branch="feat/b"), sup.subject(3, branch="feat/c")
        usage_hi = {"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 900, "cache_creation_tokens": 0, "num_turns": 3, "cost_estimated_from_partial": False}

        # PR 1: green with CANCELLED check (must NOT count as real CI failure!).
        _shipped_and_outcome(store, s1, 1, merged=True, green=True, real_fail=0, cancelled=2, created_ns=now - 5000)
        # PR 2: red CI failure + update + overlap + human escaped_defect (duplicate human notes must not double-count).
        _shipped_and_outcome(store, s2, 2, merged=True, green=False, real_fail=1, cancelled=1, updates=1, overlap_count=1, created_ns=now - 4000)
        _write_delivery(store, "outcome", None, {
            "source": "human", "enrichment": True, "forge": "github", "forge_repo": "team/app", "pr_number": 2,
            "shipped_receipt_ids": [], "terminal_state": None, "merged_at": None, "first_ship_sha": None,
            "final_head_sha": None, "first_ship_sha_matched": None, "ship_update_count": None, "post_open_commits": None,
            "ci_real_failures": None, "ci_cancelled": None, "first_push_green": None,
            "escaped_defect": True, "root_cause": "race", "note": "first",
        }, created_ns=now - 3500)
        # PR 3: unsynced > 1h old.
        _shipped_and_outcome(store, s3, 3, write_outcome=False, created_ns=now - 2 * retro.HOUR_NS)

        # Multi-backend reviews (claude with cache hit + blocker, codex with blocker, host with material gap).
        _review_pair(store, s1, backend="claude", outcome_val="changes_requested", findings=[sup.finding("F1")],
                     cost=2.0, duration_ms=1200, usage=usage_hi, created_ns=now - 3000)
        _review_pair(store, s2, backend="codex", outcome_val="changes_requested", findings=[sup.finding("F2"), sup.finding("F3")],
                     cost=None, duration_ms=2500, usage=usage_hi, created_ns=now - 2500)
        _review_pair(store, s1, backend="host", outcome_val="approved", not_checked=[sup.gap()], cost=None, duration_ms=500, created_ns=now - 2000)

        # Continuation implement runs sharing session_id="sess-A" (cost 3.0 -> 4.5 cumulative => total 4.5, NOT 7.5!).
        i1 = _impl_receipt(store, session_id="sess-A", cost=3.0, created_ns=now - 1500)
        _impl_receipt(store, session_id="sess-A", cost=4.5, cont_idx=1, cont_from=i1, created_ns=now - 1400)
        # Timed-out implement with cost=None + partial usage -> timeout waste > 0!
        _impl_receipt(store, session_id="sess-T", cost=None, outcome_val="timeout", created_ns=now - 1200,
                      usage={"input_tokens": 100000, "output_tokens": 10000, "cache_read_tokens": 0, "cache_creation_tokens": 0,
                             "num_turns": 4, "cost_estimated_from_partial": True})

        report = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=now)
        d, s, b = report["delivery"], report["spend"], report["backends"]
        self.assertEqual(d["merged_prs"], 2)
        self.assertEqual(d["first_push_green_rate"], 0.5)
        self.assertEqual(d["real_ci_failure_rate"], 0.5)
        self.assertEqual(d["escaped_defect_rate"], 0.5)
        self.assertEqual(d["unsynced_shipped_prs"], 1)
        self.assertAlmostEqual(d["open_pr_overlap_rate"], round(1 / 3, 4))

        # Total spend = claude review (2.0) + dedup implement sess-A (4.5) + timeout partial estimate (2.25) = 8.75.
        self.assertAlmostEqual(s["total_usd"], 8.75, places=2)
        self.assertAlmostEqual(s["timeout_waste_usd"], 2.25, places=2)
        self.assertGreater(s["timeout_waste_pct"], 20.0)
        self.assertEqual(b["claude"]["cache_hit_pct"], 90.0)
        self.assertEqual(b["claude"]["blockers_per_r1"], 1.0)
        self.assertEqual(b["codex"]["blockers_per_r1"], 2.0)
        self.assertEqual(b["host"]["material_coverage_gap_rate"], 1.0)

    def test_global_hygiene_excludes_originless_and_local_by_default(self):
        now = 1_800_000_000 * 10**9
        for rid in (sup.REPO_ID, "originless/abc123", "local/tmp-repo"):
            _review_pair(receipts.Store(rid), sup.subject(1), cost=1.0, created_ns=now - 1000)

        clean = self.ok("retro", "--global", "--json").result()
        self.assertEqual(clean["repos_scanned"], 1)
        self.assertEqual(clean["repos_excluded"], 2)
        self.assertAlmostEqual(clean["spend"]["total_usd"], 1.0)

        with_local = self.ok("retro", "--global", "--include-local", "--json").result()
        self.assertEqual(with_local["repos_scanned"], 3)
        self.assertEqual(with_local["repos_excluded"], 0)
        self.assertAlmostEqual(with_local["spend"]["total_usd"], 3.0)

    def test_union_window_catches_timeout_masked_scope_violation_after_60_runs(self):
        now = 1_800_000_000 * 10**9
        store = receipts.Store(sup.REPO_ID)
        # Scope violation masked under timeout 2 hours ago!
        _impl_receipt(store, session_id="s-bad", outcome_val="timeout", scope_violated=True,
                      violating=["secret.txt"], created_ns=now - 2 * retro.HOUR_NS)
        # 60 clean reviews in the last hour -> `last 50` alone would miss it, but `(last 50) U (last 24h)` catches it!
        for i in range(60):
            _review_pair(store, sup.subject(10 + i, branch="feat/clean-%d" % i), cost=0.1, created_ns=now - (60 - i) * 10**9)

        with mock.patch("ahoo_swarm.base.now_ns", return_value=now):
            report = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(strict=True), now_ns=now)
        self.assertEqual(report["safety_window_runs"], 61)
        codes = [a["code"] for a in report["anomalies"]]
        self.assertIn("scope_violated", codes)
        self.assertTrue(report["recommendations"])

        # CLI --strict exits 20 when anomaly exists!
        ran = self.swarm("retro", "--strict", "--json")
        self.assertEqual(ran.code, 20)
        self.assertEqual(ran.error, "retro_anomaly")

    def test_calibrated_churn_and_first_push_green_thresholds_and_version_compare(self):
        now = 1_800_000_000 * 10**9
        store = receipts.Store(sup.REPO_ID)
        # 3 blocking trees on feat/healthy must NOT trip churn_rounds (threshold is >= 4).
        for tree in (1, 2, 3):
            _review_pair(store, sup.subject(tree, branch="feat/healthy"), outcome_val="changes_requested",
                         findings=[sup.finding("F%d" % tree)], cost=1.0, created_ns=now - 5000 + tree * 10, cli_version="1.0.0+old")
        # 4 PRs with 50% green (n=4 < MIN_GREEN_SAMPLE=5) must NOT trip first_push_green_rate!
        for pr in range(1, 5):
            _shipped_and_outcome(store, sup.subject(20 + pr, branch="feat/p%d" % pr), pr, green=(pr <= 2),
                                 real_fail=(0 if pr <= 2 else 1), created_ns=now - 4000 + pr * 10, cli_version="1.0.0+old")

        ok_rep = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(strict=True), now_ns=now)
        codes = [a["code"] for a in ok_rep["anomalies"]]
        self.assertNotIn("churn_rounds", codes)
        self.assertNotIn("first_push_green_rate", codes)

        # Add 4th blocking tree on feat/healthy AND 5th PR (red) -> BOTH churn_rounds and first_push_green_rate trip!
        _review_pair(store, sup.subject(4, branch="feat/healthy"), outcome_val="changes_requested",
                     findings=[sup.finding("F4")], cost=0.5, created_ns=now - 3000, cli_version="1.0.0+new")
        _shipped_and_outcome(store, sup.subject(25, branch="feat/p5"), 5, green=False, real_fail=1,
                             created_ns=now - 2000, cli_version="1.0.0+new")
        _shipped_and_outcome(store, sup.subject(26, branch="feat/p6"), 6, green=True, real_fail=0,
                             created_ns=now - 1000, cli_version="1.0.0+new")

        tripped = retro.evaluate(
            self.repo, {"host_aliases": {}},
            retro.RetroOptions(strict=True, compare_versions=("1.0.0+old", "1.0.0+new")), now_ns=now,
        )
        codes2 = [a["code"] for a in tripped["anomalies"]]
        self.assertIn("churn_rounds", codes2)
        self.assertIn("first_push_green_rate", codes2)
        vc = tripped["version_comparison"]
        self.assertEqual(vc["old"]["merged_prs"], 4)
        self.assertEqual(vc["new"]["merged_prs"], 2)
        self.assertIsNotNone(vc["delta"]["first_push_green_rate"])
        self.assertIsNotNone(vc["delta"]["usd_per_merged_pr"])

    def test_continued_timeout_estimates_sum_in_full_and_confirmed_open_pr_not_unsynced(self):
        now = 1_800_000_000 * 10**9
        store = receipts.Store(sup.REPO_ID)
        usage_p = {"input_tokens": 100000, "output_tokens": 10000, "cache_read_tokens": 0, "cache_creation_tokens": 0,
                   "num_turns": 3, "cost_estimated_from_partial": True}
        # F4: Two timed-out runs in the same session both have partial estimates ($2.25 each -> $4.50 total, NOT $2.25!).
        i1 = _impl_receipt(store, session_id="sess-tt", cost=None, outcome_val="timeout", created_ns=now - 2000, usage=usage_p)
        _impl_receipt(store, session_id="sess-tt", cost=None, outcome_val="timeout", cont_idx=1, cont_from=i1, created_ns=now - 1000, usage=usage_p)
        # F5: PR open > 1h confirmed OPEN by sync must NOT trigger unsynced_shipped_prs!
        _shipped_and_outcome(store, sup.subject(77, branch="feat/open"), 77, write_outcome=False, created_ns=now - 3 * retro.HOUR_NS)
        fake_sync = {"synced": 0, "already_terminal": 0, "still_open": 1,
                     "open_prs": [(sup.REPO_ID, "github", "team/app", 77)], "receipts": [], "errors": []}
        with mock.patch("ahoo_swarm.outcome.sync_outcomes", return_value=fake_sync):
            rep = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(sync=True, strict=True), now_ns=now)
        self.assertAlmostEqual(rep["spend"]["timeout_waste_usd"], 4.5, places=2)
        self.assertEqual(rep["delivery"]["unsynced_shipped_prs"], 0)
        self.assertNotIn("unsynced_shipped_prs", [a["code"] for a in rep["anomalies"]])

    def test_a_run_that_names_no_cost_does_not_begin_its_session_anew(self):
        """The cost of a session is told as the sum so far. A run that failed without one says nothing about that sum."""
        now = 1_800_000_000 * 10**9
        store = receipts.Store(sup.REPO_ID)
        i1 = _impl_receipt(store, session_id="sess-gap", cost=5.0, created_ns=now - 3000)
        i2 = _impl_receipt(store, session_id="sess-gap", cost=None, outcome_val="backend_failed", cont_idx=1, cont_from=i1, created_ns=now - 2000)
        _impl_receipt(store, session_id="sess-gap", cost=6.0, cont_idx=2, cont_from=i2, created_ns=now - 1000)
        report = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=now)
        self.assertAlmostEqual(report["spend"]["total_usd"], 6.0, places=2)  # and not 11.0

    def test_strict_invariant_to_since_and_remote_repo_with_local_slug_not_excluded(self):
        now = 1_800_000_000 * 10**9
        store = receipts.Store(sup.REPO_ID)
        # 5 red PRs shipped & merged 3 days ago, plus 1 recent review (so union window last-50 covers 3 days ago).
        for pr in range(1, 6):
            _shipped_and_outcome(store, sup.subject(80 + pr, branch="feat/r%d" % pr), pr, green=False,
                                 real_fail=1, created_ns=now - 3 * retro.DAY_NS + pr * 10)
        _review_pair(store, sup.subject(90, branch="feat/recent"), cost=0.1, created_ns=now - 3 * retro.DAY_NS)
        # Even with --since 1 (displaying last 1 day), --strict still evaluates union window and alerts on first_push_green_rate!
        rep = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(since_days=1, strict=True), now_ns=now)
        self.assertIn("first_push_green_rate", [a["code"] for a in rep["anomalies"]])

        # M4-06: Remote repo whose slug starts with "local-" (e.g., github.com/org/local-tools) is NOT excluded!
        remote_local_name = "github.com/org/" + "local-tools"
        _review_pair(receipts.Store(remote_local_name), sup.subject(91), cost=1.0, created_ns=now - 1000)
        # Also test a repo whose sanitized slug itself starts with "local-" (host name "local-git.example.com/a/b").
        _review_pair(receipts.Store("local-git.example.com/a/b"), sup.subject(92), cost=2.0, created_ns=now - 500)
        glob = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(all_repos=True), now_ns=now)
        self.assertEqual(glob["repos_excluded"], 0)
        self.assertGreaterEqual(glob["repos_scanned"], 3)

    def test_cross_window_other_family_codex_review_attributed_to_codex(self):
        now = 1_800_000_000 * 10**9
        store = receipts.Store(sup.REPO_ID)
        subj = sup.subject(95, branch="feat/codex-other")
        # started predates --since 1, review finishes inside --since 1 with family="other"
        s_body = {
            "source": "cli", "mode": "blind", "backend": "codex", "destination": "gateway:gate.example.com",
            "authors": ["claude"], "declared_risk": "high", "effective_risk": "high",
            "requested_model": None, "requested_effort": "xhigh", "timeout_sec": 2700, "deadline_ns": now,
            "view_path": "/tmp/v", "view_token_sha256": "0" * 64, "input_sha256": {}, "prior_uids": [],
        }
        r_body = {
            "run_id": "", "source": "cli", "mode": "blind", "reviewed_from": subj["merge_base"], "outcome": "approved",
            "reasons": [], "family": "other", "observed_model": "openai/deepseek-v4", "observed_effort": "xhigh",
            "read_evidence": "shell_heuristic", "observed_reads": [],
            "coverage": {"changed": 1, "covered": 1, "unread": [], "not_checkable": []},
            "report": sup.report(), "finding_index": [], "cost_usd": None, "usage": None,
            "duration_ms": 1000, "cleanup": "confirmed", "log_path": None,
        }
        with mock.patch("ahoo_swarm.base.now_ns", return_value=now - 3 * retro.DAY_NS):
            s_path = store.append("started", subj, s_body)
        run_id = os.path.basename(s_path).split("-started-")[1].rsplit(".", 1)[0]
        r_body["run_id"] = run_id
        with mock.patch("ahoo_swarm.base.now_ns", return_value=now - 1000):
            store.append("review", subj, r_body)
        rep = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(since_days=1), now_ns=now)
        self.assertIn("codex", rep["backends"])
        self.assertNotIn("claude", rep["backends"])
        self.assertEqual(rep["backends"]["codex"]["runs"], 1)

    def test_union_window_24h_cutoff_tampered_repo_id_and_global_sync_other_repo(self):
        now = 1_800_000_000 * 10**9
        store = receipts.Store(sup.REPO_ID)
        # F1: PR shipped 2h ago (unsynced) + 50 core runs in last 30m -> win_cutoff MUST stay <= now - 24h!
        _shipped_and_outcome(store, sup.subject(101, branch="feat/old-ship"), 101, write_outcome=False,
                             created_ns=now - 2 * retro.HOUR_NS)
        for i in range(50):
            _review_pair(store, sup.subject(110 + i, branch="feat/recent-%d" % i), cost=0.1,
                         created_ns=now - (30 - i * 0.5) * 60 * 10**9)
        rep = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(strict=True), now_ns=now)
        self.assertIn("unsynced_shipped_prs", [a["code"] for a in rep["anomalies"]])

        # Minor: global --sync --strict in repo A must not stay red for open PRs in unsynced repo B.
        other_store = receipts.Store("github.com/team/other")
        _shipped_and_outcome(other_store, sup.subject(201, branch="feat/other"), 201, write_outcome=False,
                             created_ns=now - 3 * retro.HOUR_NS)
        fake_sync = {"synced": 0, "already_terminal": 0, "still_open": 1,
                     "open_prs": [(sup.REPO_ID, "github", "team/app", 101)], "receipts": [], "errors": []}
        with mock.patch("ahoo_swarm.outcome.sync_outcomes", return_value=fake_sync):
            rep_sync = retro.evaluate(self.repo, {"host_aliases": {}},
                                      retro.RetroOptions(all_repos=True, sync=True, strict=True), now_ns=now)
        self.assertNotIn("unsynced_shipped_prs", [a["code"] for a in rep_sync["anomalies"]])

        # F2 + N5: Tampered receipt whose repo_id points to another folder (even local/x!) must be flagged as corrupt_receipt!
        for slug, fake_rid in (("team-tampered-111111111111", "github.com/other/nonexistent"),
                               ("team-tampered-local-222222222222", "local/0123456789abcdef")):
            tampered_dir = os.path.join(base.state_root(), "repos", slug, "receipts")
            os.makedirs(tampered_dir, mode=0o700, exist_ok=True)
            with open(os.path.join(tampered_dir, "0001-review-r-bad.json"), "w", encoding="utf-8") as handle:
                json.dump({"repo_id": fake_rid}, handle)
        glob_bad = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(all_repos=True, strict=True), now_ns=now)
        self.assertGreaterEqual(glob_bad["corrupt_receipts"], 2)
        self.assertIn("corrupt_receipt", [a["code"] for a in glob_bad["anomalies"]])

    def test_waiver_rate_by_hold_never_exceeds_one_across_shipped_and_unshipped_lines(self):
        now = 1_800_000_000 * 10**9
        s1 = receipts.Store(sup.REPO_ID)
        s2 = receipts.Store("github.com/team/repo-two")
        sub1, sub2 = sup.subject(301, branch="feat/unshipped"), sup.subject(302, branch="feat/shipped")
        wbody = {"hold": "gates_missing", "finding_uids": [], "gate_ids": ["*"], "gaps": None,
                 "config_oid": None, "reason": "no base gates yet", "confirmation": {"method": "hook", "at_ns": now - 100}}
        _write_core(s1, "waiver", sub1, wbody, created_ns=now - 500)
        _write_core(s1, "waiver", sub1, wbody, created_ns=now - 400)  # second waiver on same work line
        _write_core(s2, "waiver", sub2, wbody, created_ns=now - 300)
        _shipped_and_outcome(s2, sub2, 6, write_outcome=True, created_ns=now - 200)
        rep = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(all_repos=True), now_ns=now)
        rate = rep["convergence"]["waiver_rate_by_hold"]["gates_missing"]
        self.assertLessEqual(rate, 1.0)
        self.assertEqual(rate, 1.0)

    def test_v11_prededup_session_reset_since_delivery_first_ship_version_and_escaped_defect_alert(self):
        now = 1_800_000_000 * 10**9
        store = receipts.Store(sup.REPO_ID)

        # 1) Continuation across --since cutoff AND session reset (usd < prev):
        # 3 days ago: $5.0 -> 2 days ago reset: $2.0 (delta $2.0, by_session=2.0) -> 1 hour ago: $3.5 (delta $1.5!).
        i1 = _impl_receipt(store, session_id="sess-rst", cost=5.0, created_ns=now - 3 * retro.DAY_NS, cli_version="1.0.0")
        i2 = _impl_receipt(store, session_id="sess-rst", cost=2.0, cont_idx=1, cont_from=i1, created_ns=now - 2 * retro.DAY_NS, cli_version="1.0.0")
        _impl_receipt(store, session_id="sess-rst", cost=3.5, cont_idx=2, cont_from=i2, created_ns=now - retro.HOUR_NS, cli_version="1.1.0")

        # 2) PR 10 shipped 4 days ago on v1.0.0, merged 1 hour ago with outcome recorded on v1.1.0:
        #    --since 1 must preserve its linked shipped receipt (shipped_prs=1, merged_prs=1),
        #    and --compare-versions 1.0.0 1.1.0 must credit PR 10 to 1.0.0 (its FIRST shipped receipt!).
        subj10 = sup.subject(410, branch="feat/old-ship-new-merge")
        pid10 = _write_delivery(store, "shipped", subj10, {
            "forge": "github", "forge_repo": "team/app", "pr_number": 10, "pr_url": "https://example.com/pr/10",
            "pr_action": "create", "branch": subj10["branch"], "target_ref": subj10["target_ref"],
            "target_tip": subj10["target_tip"], "head_sha": subj10["head_sha"], "head_tree": subj10["head_tree"],
            "prev_remote_sha": "", "force_rewrite": False, "merge_mode": "auto_merge_pinned",
            "required_checks": ["ci"], "effective_risk": "routine", "review_receipt_ids": [],
            "gate_receipt_ids": [], "waiver_ids": [], "plan_digest": "a" * 64, "first_ship": True,
            "overlap_count": 0, "overlap_waived": False,
        }, created_ns=now - 4 * retro.DAY_NS, cli_version="1.0.0")
        _write_delivery(store, "outcome", None, {
            "source": "forge", "enrichment": False, "forge": "github", "forge_repo": "team/app",
            "pr_number": 10, "shipped_receipt_ids": [pid10], "terminal_state": "merged",
            "merged_at": "2026-12-30T05:00:00Z", "first_ship_sha": subj10["head_sha"],
            "final_head_sha": subj10["head_sha"], "first_ship_sha_matched": True,
            "ship_update_count": 0, "post_open_commits": 0, "ci_real_failures": 0, "ci_cancelled": 0,
            "first_push_green": True, "escaped_defect": None, "root_cause": None, "note": None,
        }, created_ns=now - retro.HOUR_NS, cli_version="1.1.0")

        rep = retro.evaluate(
            self.repo, {"host_aliases": {}},
            retro.RetroOptions(since_days=1, compare_versions=("1.0.0", "1.1.0")), now_ns=now,
        )
        # Pre-deduped spend in last 1 day is ONLY the $1.50 delta (not $3.50)!
        self.assertAlmostEqual(rep["spend"]["total_usd"], 1.5, places=4)
        # --since 1 keeps linked shipped receipt for PR 10!
        self.assertEqual((rep["delivery"]["shipped_prs"], rep["delivery"]["merged_prs"]), (1, 1))
        # --compare-versions credits PR 10 to its first shipped version (1.0.0), not outcome version (1.1.0)!
        vc = rep["version_comparison"]
        self.assertEqual((vc["old"]["shipped_prs"], vc["old"]["merged_prs"]), (1, 1))
        self.assertEqual((vc["new"]["shipped_prs"], vc["new"]["merged_prs"]), (0, 0))
        # Full all-time spend: 5.0 + 2.0 (reset) + 1.5 (3.5 - 2.0) = 8.50.
        rep_all = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=now)
        self.assertAlmostEqual(rep_all["spend"]["total_usd"], 8.5, places=4)

        # 3) Critical escaped_defect alert in --strict, cleared when resolved with escaped_defect=False.
        _write_delivery(store, "outcome", None, {
            "source": "human", "enrichment": True, "forge": "github", "forge_repo": "team/app", "pr_number": 10,
            "shipped_receipt_ids": [pid10], "terminal_state": None, "merged_at": None, "first_ship_sha": None,
            "final_head_sha": None, "first_ship_sha_matched": None, "ship_update_count": None, "post_open_commits": None,
            "ci_real_failures": None, "ci_cancelled": None, "first_push_green": None,
            "escaped_defect": True, "root_cause": "missed edge", "note": "escaped",
        }, created_ns=now - 100, cli_version="1.1.0")
        rep_esc = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(strict=True), now_ns=now)
        esc_alerts = [a for a in rep_esc["anomalies"] if a["code"] == "escaped_defect"]
        self.assertEqual(len(esc_alerts), 1)
        self.assertEqual(esc_alerts[0]["severity"], "critical")
        self.assertEqual(self.swarm("retro", "--strict").code, 20)

        _write_delivery(store, "outcome", None, {
            "source": "human", "enrichment": True, "forge": "github", "forge_repo": "team/app", "pr_number": 10,
            "shipped_receipt_ids": [pid10], "terminal_state": None, "merged_at": None, "first_ship_sha": None,
            "final_head_sha": None, "first_ship_sha_matched": None, "ship_update_count": None, "post_open_commits": None,
            "ci_real_failures": None, "ci_cancelled": None, "first_push_green": None,
            "escaped_defect": False, "root_cause": None, "note": "retracted",
        }, created_ns=now - 50, cli_version="1.1.0")
        rep_clr = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(strict=True), now_ns=now)
        self.assertFalse([a for a in rep_clr["anomalies"] if a["code"] == "escaped_defect"])

        # 4) ship_cli rejects non-finite / out-of-range --since values with exit 64.
        for bad in ("nan", "inf", "-inf", "0", "-5", "36501"):
            ran = self.swarm("retro", "--since", bad)
            self.assertEqual((ran.code, ran.error), (64, "usage"), bad)


if __name__ == "__main__":
    unittest.main()
