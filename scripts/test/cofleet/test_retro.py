import sys; sys.dont_write_bytecode = True
import contextlib
import io
import json
import os
import shutil
import signal
import unittest
from unittest import mock

import _support as sup
from cofleet import base, cli, gitio, outcome, receipts, retro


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
                 duration_ms=1000, usage=None, created_ns=None, cli_version="1.0.0+v1", reasons=(), not_checked=(), withdrawn=(), family=None):
    """`withdrawn` are the findings that it takes back, in a dispute on this very tree. `family` is that of the model that answered, when it is
    not the usual one of the backend."""
    ts, mode = created_ns if created_ns is not None else base.now_ns(), "delta" if withdrawn else mode
    run_id = _write_core(store, "started", subj, {
        "source": "host" if backend == "host" else "cli", "mode": mode, "backend": backend,
        "destination": "host" if backend == "host" else ("openai:signed-in" if backend == "codex" else "anthropic:signed-in"),
        "authors": ["gemini"], "declared_risk": "routine", "effective_risk": "routine",
        "requested_model": None, "requested_effort": None, "timeout_sec": 2700,
        "deadline_ns": ts + 2700 * 10**9, "view_path": "/tmp/v", "view_token_sha256": "0" * 64,
        "input_sha256": dict.fromkeys((receipts.DISPUTE_PROMPT, receipts.CLOSING_RULES) if withdrawn else (), "0" * 64), "prior_uids": list(withdrawn),
    }, created_ns=ts, cli_version=cli_version)
    f_index = [{"uid": "f-%012x" % (i + 1), "id": f["id"], "blocking": f["severity"] != "minor"} for i, f in enumerate(findings)]
    family = family or {"claude": "claude", "codex": "openai", "host": "gemini"}[backend]
    read_ev = {"claude": "tool_exact", "codex": "shell_heuristic", "host": "self_report"}[backend]
    _write_core(store, "review", subj, {
        "run_id": run_id, "source": "host" if backend == "host" else "cli", "mode": mode,
        "reviewed_from": subj["merge_base"], "outcome": outcome_val, "reasons": list(reasons),
        "family": family, "observed_model": "m-" + backend, "observed_effort": "high" if backend != "host" else None,
        "read_evidence": read_ev, "observed_reads": [],
        "coverage": {"changed": 1, "covered": 1, "unread": [], "not_checkable": []},
        "report": sup.report("approved" if not findings else "changes_requested", findings=findings, not_checked=not_checked,
                             dispositions=dict.fromkeys(withdrawn, "withdrawn")),
        "finding_index": f_index, "cost_usd": cost, "usage": usage, "duration_ms": duration_ms,
        "cleanup": "confirmed" if backend != "host" else "not_applicable", "log_path": None,
    }, created_ns=ts + 1, cli_version=cli_version)
    return run_id


def _shipped_and_outcome(store, subj, pr, *, merged=True, green=True, real_fail=0, cancelled=0, updates=0,
                         created_ns=None, cli_version="1.0.0+v1", overlap_count=0, write_outcome=True, gates=(),
                         merged_at="2026-12-30T05:00:00Z", final=None, note=None):
    """`final` is the commit that was merged, when that is not the one that was shipped here."""
    ts = created_ns if created_ns is not None else base.now_ns()
    pid = _write_delivery(store, "shipped", subj, {
        "forge": "github", "forge_repo": "team/app", "pr_number": pr, "pr_url": "https://example.com/pr/%d" % pr,
        "pr_action": "create", "branch": subj["branch"], "target_ref": subj["target_ref"],
        "target_tip": subj["target_tip"], "head_sha": subj["head_sha"], "head_tree": subj["head_tree"],
        "prev_remote_sha": "", "force_rewrite": False, "merge_mode": "auto_merge_pinned",
        "required_checks": ["ci"], "effective_risk": "routine", "review_receipt_ids": [],
        "gate_receipt_ids": list(gates), "waiver_ids": [], "plan_digest": "a" * 64, "first_ship": True,
        "overlap_count": overlap_count, "overlap_waived": False,
    }, created_ns=ts, cli_version=cli_version)
    if write_outcome:
        _write_delivery(store, "outcome", None, {
            "source": "forge", "enrichment": False, "forge": "github", "forge_repo": "team/app",
            "pr_number": pr, "shipped_receipt_ids": [pid], "terminal_state": "merged" if merged else "closed",
            "merged_at": merged_at if merged else None,
            "first_ship_sha": subj["head_sha"], "final_head_sha": final or subj["head_sha"],
            "first_ship_sha_matched": final is None and not updates, "ship_update_count": updates, "post_open_commits": updates,
            "ci_real_failures": real_fail, "ci_cancelled": cancelled, "first_push_green": green,
            "escaped_defect": None, "root_cause": None, "note": note,
        }, created_ns=ts + 100, cli_version=cli_version)


def _said(store, pr, *, created_ns, escaped=None, cause=None):
    """What somebody has recorded about a PR."""
    unknown = ("terminal_state", "merged_at", "first_ship_sha", "final_head_sha", "first_ship_sha_matched", "ship_update_count",
               "post_open_commits", "ci_real_failures", "ci_cancelled", "first_push_green")
    _write_delivery(store, "outcome", None, dict(
        dict.fromkeys(unknown), source="human", enrichment=True, forge="github", forge_repo="team/app", pr_number=pr, shipped_receipt_ids=[],
        escaped_defect=escaped, root_cause=cause, note=None), created_ns=created_ns)


def _waiver(store, subj, hold, *, method="hook", created_ns):
    _write_core(store, "waiver", subj, {
        "hold": hold, "finding_uids": [], "gate_ids": ["*"] if hold == "gates_missing" else [], "gaps": None, "config_oid": None,
        "reason": sup.REASON, "confirmation": {"method": method, "at_ns": created_ns}}, created_ns=created_ns)


def _design(store, subj, *, created_ns, mode="rework", outcome_val="ok"):
    """A run of `architect`. That it is for a rework shows in the guide that it was given."""
    _write_core(store, "architect", subj, {
        "backend": "claude", "destination": "anthropic:signed-in", "requested_model": "opus", "requested_effort": "xhigh",
        "observed_model": "claude-opus-5-6", "observed_effort": "xhigh", "timeout_sec": 2700, "outcome": outcome_val, "reasons": [],
        "input_sha256": {"guide/%s.md" % mode: "0" * 64}, "output_path": None, "output_sha256": None, "cost_usd": 1.0, "usage": None,
        "duration_ms": 1000, "cleanup": "confirmed", "log_path": None}, created_ns=created_ns)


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


def _gate_receipt(store, subj, outcome_val="passed", *, gate_id="unit", duration_ms=1000, created_ns=None):
    return _write_core(store, "gate", subj, {
        "gate_id": gate_id, "scope": "head", "authority": "base_config", "config_oid": None, "argv": ["true"], "tested_tree": subj["head_tree"],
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

        _review_pair(self.store, sup.subject(1), backend="codex", outcome_val="changes_requested",
                     findings=[sup.finding("F1"), sup.finding("F2"), sup.finding("F3", severity="medium")],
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
            "runs": 2, "ok_runs": 1, "non_ok_runs": 1, "timeout_runs": 1, "timeout_rate": 0.5, "duration_ms_p50": 700, "duration_ms_p95": 700,
            "passed_runs": 0, "failed_runs": 1, "fail_rate": 0.5, "failed_duration_ms": 1800700})
        self.assertNotIn("passed_runs", report["stages"]["review"])
        self.assertEqual((report["stages"]["architect"]["runs"], report["stages"]["architect"]["timeout_rate"]), (0, None))
        self.assertEqual(list(alerts), ["timeout_rate"])
        self.assertEqual((alerts["timeout_rate"]["by_kind"], alerts["timeout_rate"]["message"]),
                         ({"gate": 1}, "timeout_rate 10.0% exceeds 5% (1/10; gate=1)"))
        [tip] = report["recommendations"]
        self.assertIn("gate timeout_sec", tip)
        self.assertNotIn("--continue-run", tip)
        human = retro.render(report)
        self.assertIn("\nstages:     timeout_rate=0.1\n", human)
        self.assertIn("\nstage[gate]: runs=2 non_ok=1 timeouts=1 timeout_rate=0.5 p50=700ms p95=700ms passed=0 failed=1 fail_rate=0.5 fail_time=30.0m\n", human)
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
        report, alerts = self.evaluate()
        gate = report["stages"]["gate"]
        self.assertEqual((gate["runs"], gate["ok_runs"], gate["non_ok_runs"]), (6, 2, 4))
        self.assertEqual((gate["passed_runs"], gate["failed_runs"], gate["fail_rate"]), (1, 1, 0.1667), "an answer is not yet the one that is wanted")
        self.assertIn("gate_spawn_failed", alerts)
        self.assertIn("unit=1", alerts["gate_spawn_failed"]["message"])
        self.assertTrue(any("PATH" in tip for tip in report["recommendations"]))

    def test_high_gate_fail_rate_alerts_per_repo_and_respects_redact(self):
        # Below sample threshold (4/4 failed) -> no gate_fail_rate alert yet.
        for n in range(4):
            _gate_receipt(self.store, sup.subject(1), "failed", gate_id="gradle-test", duration_ms=120000, created_ns=self.now - 9000 + n * 10)
        self.assertNotIn("gate_fail_rate", self.evaluate()[1])
        # 5th run makes 4/5 = 80% > 30% -> triggers with wasted time and top failing gate_id.
        _gate_receipt(self.store, sup.subject(1), "passed", gate_id="gradle-test", duration_ms=60000, created_ns=self.now - 8000)
        report, alerts = self.evaluate()
        self.assertIn("gate_fail_rate", alerts)
        alert = alerts["gate_fail_rate"]
        self.assertEqual((alert["value"], alert["count"], alert["runs"], alert["wasted_ms"], alert["by_gate"]),
                         (0.8, 4, 5, 480000, {"gradle-test": 4}))
        self.assertIn("8.0m wasted; gradle-test=4", alert["message"])
        self.assertTrue(any("gate.max_concurrent" in tip for tip in report["recommendations"]))
        # Global mode: a healthy second repo (20/20 passed) must NOT mask the failing repo, and --redact hashes both repo_id and gate_id.
        _gate_receipt(self.store, sup.subject(1), "spawn_failed", gate_id="secret-gate", created_ns=self.now - 7000)
        healthy = receipts.Store("git.example.com/team/healthy")
        for n in range(20):
            _gate_receipt(healthy, sup.subject(1), "passed", gate_id="unit", created_ns=self.now - 5000 + n * 10)
        # Surrogate-escaped non-UTF-8 repo_id must hash cleanly under --redact without raising UnicodeEncodeError.
        weird_rid = "git.example.com/team/repo-\udcff"
        weird = receipts.Store(weird_rid)
        for n in range(5):
            _gate_receipt(weird, sup.subject(1), "failed", gate_id="weird-gate", created_ns=self.now - 4000 + n * 10)
        glob = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(all_repos=True), now_ns=self.now)
        g_alerts = [a for a in glob["anomalies"] if a["code"] == "gate_fail_rate"]
        self.assertEqual([a["repo"] for a in g_alerts], sorted([sup.REPO_ID, weird_rid]))
        redacted = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(all_repos=True, redact=True), now_ns=self.now)
        r_fail = [a for a in redacted["anomalies"] if a["code"] == "gate_fail_rate"]
        self.assertEqual(len(r_fail), 2)
        for alert in r_fail:
            self.assertTrue(alert["repo"].startswith("repo:"), alert)
            self.assertNotIn("gradle-test", alert["message"])
            self.assertNotIn("weird-gate", alert["message"])
            self.assertTrue(all(k.startswith("gate:") for k in alert["by_gate"]), alert)
        [r_spawn] = [a for a in redacted["anomalies"] if a["code"] == "gate_spawn_failed"]
        self.assertNotIn("secret-gate", r_spawn["message"])
        self.assertTrue(all(k.startswith("gate:") for k in r_spawn["by_gate"]), r_spawn)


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
        self.assertEqual((d["escaped_defects"], d["escaped_defect_rate"], d["defect_label_coverage"]), (1, 1.0, 0.5), "nobody has said anything of PR 1")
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

    def test_codex_cache_hit_pct_does_not_double_count_cached_input_tokens(self):
        """OpenAI/Codex input_tokens already includes cachedInputTokens; retro must not sum both in the denominator."""
        now = 1_800_000_000 * 10**9
        store = receipts.Store(sup.REPO_ID)
        s1 = sup.subject(1, branch="feat/cache")
        claude_usage = {"input_tokens": 100, "output_tokens": 50, "cache_read_tokens": 900, "cache_creation_tokens": 0, "num_turns": 3, "cost_estimated_from_partial": False}
        codex_usage = {"input_tokens": 1000, "output_tokens": 50, "cache_read_tokens": 900, "cache_creation_tokens": 0, "num_turns": 1, "cost_estimated_from_partial": False}
        codex_usage_cc = {"input_tokens": 1000, "output_tokens": 50, "cache_read_tokens": 900, "cache_creation_tokens": 50, "num_turns": 1, "cost_estimated_from_partial": False}
        _review_pair(store, s1, backend="claude", outcome_val="approved", cost=1.0, duration_ms=1000, usage=claude_usage, created_ns=now - 3000)
        _review_pair(store, s1, backend="codex", outcome_val="approved", cost=None, duration_ms=1000, usage=codex_usage, created_ns=now - 2000)
        _review_pair(store, s1, backend="codex", outcome_val="approved", cost=None, duration_ms=1000, usage=codex_usage_cc, created_ns=now - 1000)
        report = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=now)
        self.assertEqual(report["backends"]["claude"]["cache_hit_pct"], 90.0)
        self.assertEqual(report["backends"]["codex"]["cache_hit_pct"], 90.0)

    def test_cache_hit_pct_goes_by_the_backend_and_not_by_the_model_that_answered(self):
        """Behind a gateway any model may answer, and the family is "other" then. How tokens are counted is up to the program that reports them."""
        now = 1_800_000_000 * 10**9
        store, subj = receipts.Store(sup.REPO_ID), sup.subject(1, branch="feat/gateway")
        usage = {"input_tokens": 120, "output_tokens": 50, "cache_read_tokens": 80, "cache_creation_tokens": 10, "num_turns": 1, "cost_estimated_from_partial": False}
        for n, backend in enumerate(("codex", "claude")):
            _review_pair(store, subj, backend=backend, family="other", cost=None, usage=usage, created_ns=now - 3000 + n * 1000)
        self.assertEqual([r["body"]["family"] for r in store.load().of("review")], ["other", "other"])
        backends = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=now)["backends"]
        self.assertEqual(backends["codex"]["cache_hit_pct"], 66.67, "80 of 120: the cached ones are among the input tokens")
        self.assertEqual(backends["claude"]["cache_hit_pct"], 38.1, "80 of 120 + 80 + 10: they come on top")

        # Each sign of Codex is enough by itself.
        body = {"family": "other", "read_evidence": "tool_exact", "usage": usage}
        self.assertEqual(retro._cache_hit_pct([body]), 38.1)
        self.assertEqual(retro._cache_hit_pct([body], inclusive=True), 66.67)
        for sign in ({"family": "openai"}, {"read_evidence": "shell_heuristic"}):
            self.assertEqual(retro._cache_hit_pct([dict(body, **sign)]), 66.67, sign)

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

        with mock.patch("cofleet.base.now_ns", return_value=now):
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
        with mock.patch("cofleet.outcome.sync_outcomes", return_value=fake_sync):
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
        with mock.patch("cofleet.base.now_ns", return_value=now - 3 * retro.DAY_NS):
            s_path = store.append("started", subj, s_body)
        run_id = os.path.basename(s_path).split("-started-")[1].rsplit(".", 1)[0]
        r_body["run_id"] = run_id
        with mock.patch("cofleet.base.now_ns", return_value=now - 1000):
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
        with mock.patch("cofleet.outcome.sync_outcomes", return_value=fake_sync):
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
            "escaped_defect": True, "root_cause": None, "note": "escaped",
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


class Honest(sup.RepoCase):
    """What nobody knows is told as unknown, and what is wrong does not get right by growing old."""

    now = 1_800_000_000 * 10**9

    def setUp(self):
        super().setUp()
        self.store = receipts.Store(sup.REPO_ID)

    def evaluate(self, **options):
        return retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(**options), now_ns=self.now)

    def alerts(self, **options):
        return {alert["code"]: alert for alert in self.evaluate(strict=True, **options)["anomalies"]}

    def ship(self, pr, ago=retro.HOUR_NS, **facts):
        about = sup.subject(1000 + pr, branch="feat/p%d" % pr)
        _shipped_and_outcome(self.store, about, pr, created_ns=self.now - ago + pr, **facts)
        return about

    def test_a_defect_that_got_out_long_ago(self):
        """Sixty runs and forty days later it is as open as it was, until somebody records why it got out, or that it was none."""
        self.ship(1, ago=40 * retro.DAY_NS)
        self.ship(2, ago=40 * retro.DAY_NS)
        _said(self.store, 1, escaped=True, created_ns=self.now - 39 * retro.DAY_NS)
        for n in range(60):
            _review_pair(self.store, sup.subject(10 + n, branch="feat/c%d" % n), cost=0.1, created_ns=self.now - (60 - n) * 10**9)
        for options in ({}, {"since_days": 1}):
            alert = self.alerts(**options)["escaped_defect"]
            self.assertEqual((alert["severity"], alert["count"]), ("critical", 1), options)
        ran = self.swarm("retro", "--strict")
        self.assertEqual((ran.code, ran.error), (20, "retro_anomaly"))
        self.assertIn("escaped_defect", ran.err)

        _said(self.store, 1, created_ns=self.now - 500)
        self.assertIn("escaped_defect", self.alerts(), "a mere note settles nothing")
        _said(self.store, 1, cause="the lock was taken twice", created_ns=self.now - 400)
        self.assertNotIn("escaped_defect", self.alerts())
        self.assertEqual(self.evaluate()["delivery"]["escaped_defects"], 1, "it got out all the same")
        _said(self.store, 2, escaped=True, created_ns=self.now - 300)
        self.assertEqual(self.alerts()["escaped_defect"]["count"], 1, "the next one is another")
        _said(self.store, 2, escaped=False, created_ns=self.now - 200)
        self.assertNotIn("escaped_defect", self.alerts())

    def test_a_rate_of_which_nobody_knows_anything(self):
        """No label is not a good one: without any there is no rate, and never one of 0."""
        for pr in range(1, 5):
            self.ship(pr)
        found = self.evaluate()["delivery"]
        self.assertEqual((found["merged_prs"], found["escaped_defect_rate"], found["defect_label_coverage"]), (4, None, 0.0))
        _said(self.store, 1, escaped=False, created_ns=self.now - 300)
        found = self.evaluate()["delivery"]
        self.assertEqual((found["escaped_defect_rate"], found["defect_label_coverage"]), (0.0, 0.25))
        _said(self.store, 2, escaped=True, created_ns=self.now - 200)
        report = self.evaluate()
        self.assertEqual((report["delivery"]["escaped_defect_rate"], report["delivery"]["defect_label_coverage"]), (0.5, 0.5))
        self.assertIn("\ndefects:    escaped=1 rate=0.5 label_coverage=0.5\n", retro.render(report))

    def test_nothing_at_all(self):
        report = self.evaluate()
        found, friction = report["delivery"], report["convergence"]
        self.assertEqual((found["escaped_defect_rate"], found["defect_label_coverage"], found["first_push_green_rate"]), (None, None, None))
        self.assertEqual((friction["waivers_per_merged_pr"], friction["waiver_counts_by_hold"], friction["confirmation_methods"]), (None, {}, {"hook": 0, "tty": 0}))
        self.assertEqual((report["sync_scope"], report["cross_repo_unsynced_prs"], report["anomalies"]), ("cwd_only", None, []))
        self.assertIn("\nwaivers:    per_merged_pr=None by_hold=none confirmed_by=hook=0,tty=0\n", retro.render(report))

    def test_what_the_user_had_to_let_go(self):
        shipped = [self.ship(pr) for pr in range(1, 5)]
        for about, hold, method in ((shipped[0], "gates_missing", "hook"), (shipped[0], "coverage_gap", "tty"), (shipped[1], "run_cap", "hook")):
            _waiver(self.store, about, hold, method=method, created_ns=self.now - 1000)
        friction = self.evaluate()["convergence"]
        self.assertEqual({key: friction[key] for key in ("waivers_per_merged_pr", "waiver_counts_by_hold", "waiver_rate_by_hold", "confirmation_methods")}, {
            "waivers_per_merged_pr": 0.75, "waiver_counts_by_hold": {"coverage_gap": 1, "gates_missing": 1, "run_cap": 1},
            "waiver_rate_by_hold": {"coverage_gap": 0.25, "gates_missing": 0.25, "run_cap": 0.25}, "confirmation_methods": {"hook": 2, "tty": 1}})
        self.assertEqual([code for code in self.alerts() if code.startswith("waiver_rate")], [], "one of four pieces of work says nothing yet")
        self.ship(5)
        found = self.alerts()
        self.assertEqual(sorted(code for code in found if code.startswith("waiver_rate")), ["waiver_rate_coverage_gap", "waiver_rate_gates_missing"])
        self.assertEqual(found["waiver_rate_gates_missing"]["message"], "gates_missing waiver rate 20.0% exceeds 15% (n=5)")

    def test_what_was_waived_and_never_reviewed_is_one_more_piece_of_work(self):
        for n in range(4):
            _review_pair(self.store, sup.subject(10 + n, branch="feat/c%d" % n), cost=0.1, created_ns=self.now - 2000 + n * 10)
        _waiver(self.store, sup.subject(20, branch="feat/w"), "gates_missing", created_ns=self.now - 1000)
        friction = self.evaluate()["convergence"]
        self.assertEqual((friction["waiver_sample"], friction["waiver_rate_by_hold"]), (5, {"gates_missing": 0.2}))
        self.assertEqual(self.alerts()["waiver_rate_gates_missing"]["message"], "gates_missing waiver rate 20.0% exceeds 15% (n=5)")
        _waiver(self.store, sup.subject(10, branch="feat/c0"), "gates_missing", created_ns=self.now - 900)
        self.assertEqual(self.evaluate()["convergence"]["waiver_sample"], 5, "that one was reviewed too, and is counted once")

    def hold(self, *trees, ago=9000, outcome_val="changes_requested"):
        """Have a blind review find something that blocks in each of these states of one piece of work."""
        for tree in trees:
            _review_pair(self.store, sup.subject(tree, branch="feat/held"), outcome_val=outcome_val, findings=[sup.finding()],
                         created_ns=self.now - ago + tree * 100)

    def design(self, after, ago=9000, branch="feat/held", **facts):
        """A design that is made after the review of one of these states."""
        _design(self.store, sup.subject(after or 99, branch=branch), created_ns=self.now - ago + after * 100 + 50, **facts)

    def rounds(self, **options):
        """(how many states were held, how many pieces of work ran into their limit, whether there is an alert for churn)"""
        report = self.evaluate(strict=True, **options)
        found = report["convergence"]
        return found["blocking_trees_per_pr"]["max"], found["rework_cap_hits"], "churn_rounds" in [alert["code"] for alert in report["anomalies"]]

    def test_a_state_that_a_dispute_has_cleared_is_no_round(self):
        """As for the `rework_cap` itself: it takes who raised the finding, and one more that did not write the change, as Gemini did here."""
        self.hold(1, 2, 3, 4)
        self.assertEqual(self.rounds(), (4, 1, True))
        for n, (backend, expected) in enumerate((("host", (4, 1, True)), ("claude", (4, 1, True)), ("codex", (3, 0, False)))):
            _review_pair(self.store, sup.subject(4, branch="feat/held"), backend=backend, withdrawn=["f-%012x" % 1], created_ns=self.now - 5000 + n * 10)
            self.assertEqual(self.rounds(), expected, backend)
        self.hold(5, outcome_val="redesign_required")
        for n, backend in enumerate(("claude", "codex")):
            _review_pair(self.store, sup.subject(5, branch="feat/held"), backend=backend, withdrawn=["f-%012x" % 1], created_ns=self.now - 4000 + n * 10)
        self.assertEqual(self.rounds(), (4, 1, True), "whoever wants another approach is not answered by that")

    def test_a_design_for_a_rework_lifts_the_limit(self):
        """By two states each time that one came after another state was held, and that twice. The alert for churn goes by a fixed number."""
        self.design(0)
        self.hold(1, 2, 3, 4)
        self.design(2, mode="upfront")
        self.design(3, outcome_val="timeout")
        self.design(3, branch="feat/other")
        self.assertEqual(self.rounds(), (4, 1, True), "none of these is a design for a rework of what was held here")
        self.design(4)
        self.design(4)
        self.assertEqual(self.rounds(), (4, 0, True))
        self.hold(5, 6)
        self.assertEqual(self.rounds(), (6, 1, True), "two after the same state have lifted it once")
        self.design(6)
        self.assertEqual(self.rounds(), (6, 0, True))
        self.hold(7, 8)
        self.assertEqual(self.rounds(), (8, 1, True))
        self.design(8)
        self.assertEqual(self.rounds(), (8, 1, True), "a third one lifts nothing")

    def test_a_short_window_knows_what_came_before_it(self):
        self.hold(1, 2, 3, 4, ago=3 * retro.DAY_NS)
        self.design(4, ago=3 * retro.DAY_NS)
        self.hold(5)
        self.assertEqual(self.rounds(since_days=1)[:2], (1, 0))
        self.hold(6)
        self.assertEqual(self.rounds(since_days=1)[:2], (2, 1), "it is the sixth one that ends this work, and not the fourth")

    def test_ci_finds_again_what_the_gates_here_let_pass(self):
        gates = ["g-" + "1" * 16]
        self.ship(1, green=False, real_fail=1, gates=gates)
        self.ship(2, green=False, real_fail=2)
        self.assertNotIn("recurring_gate_escape", self.alerts(), "one of the two had no gate that could have passed")
        self.ship(3, green=False, real_fail=1, gates=gates)
        report = self.evaluate(strict=True)
        [alert] = [alert for alert in report["anomalies"] if alert["code"] == "recurring_gate_escape"]
        self.assertEqual((alert["severity"], alert["count"]), ("warning", 2))
        [tip] = [tip for tip in report["recommendations"] if "local gates" in tip]
        self.assertIn(".cofleet.json", tip)
        for pr in range(4, 23):
            self.ship(pr, gates=gates)
        self.assertNotIn("recurring_gate_escape", self.alerts(), "the first of them is not among the last 20 any more")

    def test_a_check_that_has_failed_counts_while_others_go_on(self):
        """Nobody knows yet how many failures there will be, but one that has a name is one already."""
        gates = ["g-" + "1" * 16]
        self.ship(1, green=None, real_fail=None, gates=gates, note="failed checks: browsers")
        for pr, note in ((2, None), (3, "checks are pending")):
            self.ship(pr, green=None, real_fail=None, gates=gates, note=note)
        self.ship(4, gates=gates, note="failed checks: flaky")
        self.assertNotIn("recurring_gate_escape", self.alerts(), "of the others nothing says that anything has failed, or the count says that nothing has")
        self.ship(5, green=None, real_fail=None, gates=gates, note="failed checks: lint, unit")
        self.assertEqual(self.alerts()["recurring_gate_escape"]["count"], 2)

    def test_the_last_merged_are_told_by_when_they_were_merged(self):
        """A sync asks about the PRs in the order in which they were shipped, and about some of them late."""
        gates = ["g-" + "1" * 16]
        for pr in (1, 2):
            self.ship(pr, green=False, real_fail=1, gates=gates, merged_at="2026-12-30T0%d:00:00+08:00" % pr)
        for pr in range(3, 23):
            self.ship(pr, gates=gates, merged_at="2026-12-29T01:%02d:00Z" % pr)
        self.assertEqual(self.alerts()["recurring_gate_escape"]["count"], 2, "both were merged after all of the others, and asked about first")
        for pr in range(23, 43):
            self.ship(pr, ago=2 * retro.HOUR_NS, gates=gates, merged_at="2026-12-30T05:%02d:00.5Z" % pr)
        self.assertNotIn("recurring_gate_escape", self.alerts(), "20 came later, of which we have learnt before")

    def test_a_gate_speaks_for_its_own_commit_alone(self):
        gates = ["g-" + "1" * 16]
        for pr in (1, 2, 3):
            self.ship(pr, green=False, real_fail=1, gates=gates, final=sup.oid(9000 + pr))
        self.assertNotIn("recurring_gate_escape", self.alerts(), "what was merged is another commit, for which no gate has run here")
        for pr in (1, 2):
            about = sup.subject(8000 + pr, head=9000 + pr, branch="feat/p%d" % pr)
            _shipped_and_outcome(self.store, about, pr, write_outcome=False, created_ns=self.now - 1000 + pr, gates=gates if pr == 1 else ())
        self.assertNotIn("recurring_gate_escape", self.alerts(), "one of the two was shipped once more without a gate")
        self.ship(4, green=False, real_fail=1, gates=gates)
        self.assertEqual(self.alerts()["recurring_gate_escape"]["count"], 2)

    def test_carried_gate_receipt_does_not_count_as_final_commit_escape(self):
        # F2: two PRs ship with only carried gate receipts from an earlier commit (head_sha != final_head_sha) -> 0 escapes.
        for pr in (10, 11):
            prev_subj = sup.subject(100 + pr, head=200 + pr, branch="feat/c%d" % pr)
            final_subj = sup.subject(120 + pr, head=300 + pr, branch="feat/c%d" % pr)
            g_id = _gate_receipt(self.store, prev_subj, gate_id="core", created_ns=self.now - 5000 + pr)
            _shipped_and_outcome(self.store, final_subj, pr, merged=True, green=False, real_fail=1,
                                 gates=[g_id], created_ns=self.now - 3000 + pr)
        self.assertNotIn("recurring_gate_escape", self.alerts())
        core, deliv = self.store.load().receipts, outcome.load_delivery(self.store).receipts
        sum_codes = {a["code"] for a in retro.summarize(core, deliv, self.now)["anomalies"]}
        self.assertNotIn("recurring_gate_escape", sum_codes)
        # Mixed: two PRs that each have at least one gate executed on final_head_sha DO trigger recurring_gate_escape.
        for pr in (12, 13):
            prev_subj = sup.subject(140 + pr, head=400 + pr, branch="feat/m%d" % pr)
            final_subj = sup.subject(160 + pr, head=500 + pr, branch="feat/m%d" % pr)
            g_prev = _gate_receipt(self.store, prev_subj, gate_id="core", created_ns=self.now - 4000 + pr)
            g_final = _gate_receipt(self.store, final_subj, gate_id="docs", created_ns=self.now - 3500 + pr)
            _shipped_and_outcome(self.store, final_subj, pr, merged=True, green=False, real_fail=1,
                                 gates=[g_prev, g_final], created_ns=self.now - 2000 + pr)
        self.assertEqual(self.alerts()["recurring_gate_escape"]["count"], 2)
        core2, deliv2 = self.store.load().receipts, outcome.load_delivery(self.store).receipts
        sum_alerts = {a["code"]: a for a in retro.summarize(core2, deliv2, self.now)["anomalies"]}
        self.assertEqual(sum_alerts["recurring_gate_escape"]["count"], 2)

    def test_what_a_sync_from_here_does_not_reach(self):
        self.ship(1, ago=2 * retro.HOUR_NS, write_outcome=False)
        for repo_id in ("github.com/team/one", "github.com/team/two"):
            _shipped_and_outcome(receipts.Store(repo_id), sup.subject(7), 7, write_outcome=False, created_ns=self.now - 3 * retro.HOUR_NS)
        report = self.evaluate(all_repos=True)
        self.assertEqual((report["sync_scope"], report["cross_repo_unsynced_prs"], report["delivery"]["unsynced_shipped_prs"]), ("cwd_only", 2, 3))
        self.assertIn("\nsync:       only this repository can be synced from here; 2 shipped PR(s) of others are not\n", retro.render(report))
        self.assertIsNone(self.evaluate()["cross_repo_unsynced_prs"], "nobody has looked at others")

    def test_a_report_for_others_names_no_repository(self):
        """The CLI is called here in this process, so that no forge is asked."""
        found = {"synced": 0, "already_terminal": 0, "still_open": 1, "open_prs": [(sup.REPO_ID, "github", "team/app", 77)],
                 "receipts": [os.path.join(self.state, "o-1.json")], "errors": ["PR #3 (github): team/app is not there"], "notes": ["PR #2 (github): failed checks: browsers"]}
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo)
        for number in (signal.SIGTERM, signal.SIGHUP):
            self.addCleanup(signal.signal, number, signal.getsignal(number))
        for args, is_plain in (((), True), (("--redact",), False)):
            out = io.StringIO()
            with mock.patch("cofleet.outcome.sync_outcomes", return_value=found), contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["retro", "--sync", "--json", *args]), 0)
            for name in ("team/app", self.state, "browsers"):
                self.assertIs(name in out.getvalue(), is_plain, (args, name))
            sync = json.loads(out.getvalue().splitlines()[-2])["sync"]
            self.assertEqual((sync["still_open"], sync["open_prs"][0][1], sync["open_prs"][0][3]), (1, "github", 77), "how many there are stays")


class Canary(sup.RepoCase):
    """Whether a version is worse than the one before."""

    now = 1_800_000_000 * 10**9

    def setUp(self):
        super().setUp()
        self.store, self.count = receipts.Store(sup.REPO_ID), 0

    def deliver(self, version, prs, red=0, unknown=0):
        """So many merged PRs of a version. The first `red` of them failed in CI, and of the last `unknown` nobody knows."""
        for number in range(prs):
            self.count += 1
            _shipped_and_outcome(self.store, sup.subject(self.count, branch="feat/p%d" % self.count), self.count,
                                 green=None if number >= prs - unknown else number >= red,
                                 real_fail=int(number < red), created_ns=self.now - 5000 + self.count, cli_version=version)
        return self.count

    def compare(self, old="1.0.0", new="1.1.0", **options):
        return retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(compare_versions=(old, new), **options), now_ns=self.now)

    def verdict(self):
        report = self.compare()
        found = report["version_comparison"]
        self.assertIn(" verdict=%s " % found["verdict"], retro.render(report))
        return found["verdict"]

    def test_a_few_known_answers_say_nothing_about_ten(self):
        """Ten were merged of each, and of one version it is hardly known whether they were green at once."""
        for known, expected in ((4, "INSUFFICIENT_DATA"), (5, "ROLLBACK_RECOMMENDED")):
            for few, many in (("1.0.0", "1.1.0"), ("1.1.0", "1.0.0")):
                shutil.rmtree(self.store.folder, ignore_errors=True)
                self.deliver(few, 10, unknown=10 - known, red=known if few == "1.1.0" else 0)
                self.deliver(many, 10, red=10 if many == "1.1.0" else 0)
                found = self.compare()["version_comparison"]
                samples = {found[side]["version"]: found[side]["first_push_green_sample"] for side in ("old", "new")}
                self.assertEqual((found["verdict"], samples), (expected, {few: known, many: 10}))
        shutil.rmtree(self.store.folder)
        _said(self.store, self.deliver("1.1.0", 1, unknown=1), escaped=True, created_ns=self.now - 200)
        self.assertEqual(self.verdict(), "ROLLBACK_RECOMMENDED", "a defect that got out is enough all the same")

    def test_a_pr_that_was_closed_is_no_sample_of_a_release(self):
        """Its first push may have been known to fail, but nothing of it went out. So it neither fills up the sample nor counts in the rate."""
        self.deliver("1.0.0", 10)
        self.deliver("1.1.0", 10, unknown=6)
        for green in (False, True):
            self.count += 1
            _shipped_and_outcome(self.store, sup.subject(self.count, branch="feat/p%d" % self.count), self.count, merged=False, green=green,
                                 created_ns=self.now - 1000 + self.count, cli_version="1.1.0")
            found = self.compare()["version_comparison"]
            self.assertEqual((found["verdict"], found["new"]["merged_prs"], found["new"]["first_push_green_sample"], found["new"]["first_push_green_rate"]),
                             ("INSUFFICIENT_DATA", 10, 4, 1.0), green)
        self.deliver("1.1.0", 1)
        found = self.compare()["version_comparison"]
        self.assertEqual((found["verdict"], found["new"]["first_push_green_sample"]), ("PROMOTE_ELIGIBLE", 5), "a merged one does")

    def test_versions_that_share_their_prs(self):
        """What begins with the one begins with the other too, so the same PRs would stand on both sides. Nobody is asked before that is said."""
        self.deliver("1.0.0+hash", 10)
        with mock.patch.object(outcome, "sync_outcomes", side_effect=AssertionError("a forge was asked")):
            for old, new in (("1.0.0", "1.0.0+hash"), ("1.0.0+hash", "1.0.0"), ("1.0.0", "1.0.0"), ("", "1.0.0"), ("1.0.0", ""), ("", "")):
                error = self.assertRaisesCode("usage", self.compare, old, new, sync=True)
                self.assertIn("--compare-versions", str(error))
        self.assertEqual(self.swarm("retro", "--compare-versions", "1.0.0", "1.0.0+hash").error, "usage")

    def test_too_few_to_tell(self):
        self.assertEqual(self.verdict(), "INSUFFICIENT_DATA")
        self.deliver("1.0.0", 10)
        self.deliver("1.1.0", 9, red=9)
        self.assertEqual(self.verdict(), "INSUFFICIENT_DATA", "however bad the nine are")
        self.deliver("1.1.0", 1)
        self.assertEqual(self.verdict(), "ROLLBACK_RECOMMENDED")

    def test_too_few_of_the_old_one(self):
        self.deliver("1.0.0", 9)
        self.deliver("1.1.0", 12)
        self.assertEqual(self.verdict(), "INSUFFICIENT_DATA")
        self.deliver("1.0.0", 1)
        self.assertEqual(self.verdict(), "PROMOTE_ELIGIBLE")

    def test_one_defect_that_got_out_is_enough(self):
        self.deliver("1.0.0", 10)
        last = self.deliver("1.1.0", 1)
        _said(self.store, 1, escaped=True, created_ns=self.now - 300)
        self.assertEqual(self.verdict(), "INSUFFICIENT_DATA", "that one is of the old version")
        _said(self.store, last, escaped=True, created_ns=self.now - 200)
        self.assertEqual(self.verdict(), "ROLLBACK_RECOMMENDED")
        _said(self.store, last, escaped=False, created_ns=self.now - 100)
        self.assertEqual(self.verdict(), "INSUFFICIENT_DATA")

    def test_how_much_less_green_it_may_be(self):
        """Five percentage points are not too much, and anything more is."""
        self.deliver("1.0.0", 20)
        self.deliver("1.1.0", 20, red=1)
        self.assertEqual(self.verdict(), "PROMOTE_ELIGIBLE")
        self.deliver("1.1.0", 1, red=1)
        self.assertEqual(self.verdict(), "ROLLBACK_RECOMMENDED")

    def test_exact_green_drop_is_not_masked_by_four_decimal_rounding(self):
        """27/29 (0.931034...) -> 37/42 (0.880952...) drops by 0.050082 > 0.05."""
        self.deliver("1.0.0", 29, red=2)
        self.deliver("1.1.0", 42, red=5)
        self.assertEqual(self.verdict(), "ROLLBACK_RECOMMENDED")

    def test_nobody_knows_whether_they_were_green(self):
        self.deliver("1.0.0", 10)
        for number in range(10):
            _shipped_and_outcome(self.store, sup.subject(500 + number, branch="feat/q%d" % number), 500 + number, green=None,
                                 created_ns=self.now - 1000 + number, cli_version="1.1.0")
        self.assertEqual(self.verdict(), "INSUFFICIENT_DATA")

    def test_global_active_runs_reported_without_strict_alert(self):
        with mock.patch("cofleet.receipts.active_runs", return_value=5):
            report = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(strict=True), now_ns=self.now)
        self.assertEqual(report["global_active_runs"], 5)
        self.assertNotIn("global_active_runs", [a["code"] for a in report["anomalies"]])


class PlaceOfRunRetro(sup.RepoCase):
    """Spend and run attribution by branch/worktree in `retro`, joining sidecar place records without modifying v1 receipts."""

    now = 1_800_000_000 * 10**9

    def setUp(self):
        super().setUp()
        self.store = receipts.Store(sup.REPO_ID)

    def _arch(self, store, *, cost=2.0, duration_ms=1000, created_ns, subj=None):
        return _write_core(store, "architect", subj, {
            "backend": "claude", "destination": "anthropic:signed-in", "requested_model": "opus", "requested_effort": "xhigh",
            "observed_model": "claude-opus-5-6", "observed_effort": "xhigh", "timeout_sec": 2700, "outcome": "ok", "reasons": [],
            "input_sha256": {}, "output_path": None, "output_sha256": None, "cost_usd": cost, "usage": None,
            "duration_ms": duration_ms, "cleanup": "confirmed", "log_path": None,
        }, created_ns=created_ns)

    def test_place_of_run_spend_goes_to_its_branch(self):
        from cofleet import work_ops
        a_id = self._arch(self.store, cost=2.5, duration_ms=2000, created_ns=self.now - 3000)
        work_ops.save_arch_link(self.store, a_id, "feat/alpha", "a" * 16, self.now - 3001, target_ref="refs/remotes/origin/main", head_sha="1" * 40)
        i_id = _impl_receipt(self.store, session_id="s-a", cost=3.5, created_ns=self.now - 2000)
        work_ops.save_impl_link(self.store, i_id, "feat/alpha", "a" * 16, self.now - 2001)
        _review_pair(self.store, sup.subject(1, branch="feat/alpha"), cost=1.0, duration_ms=1500, created_ns=self.now - 1000)
        rep = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=self.now)
        attr = rep["attribution"]
        self.assertEqual((attr["attributed_usd"], attr["unattributed_usd"], attr["unattributed_pct"], attr["unattributed_runs"]),
                         (7.0, 0.0, 0.0, 0))
        self.assertAlmostEqual(attr["attributed_usd"] + attr["unattributed_usd"], rep["spend"]["total_usd"], places=6)
        [row] = attr["by_branch"]
        self.assertEqual((row["branch"], row["runs"], row["usd"], row["by_kind"]),
                         ("feat/alpha", 3, 7.0, {"architect": 2.5, "implement": 3.5, "review": 1.0}))

    def test_place_of_run_older_links_count(self):
        from cofleet import work_ops
        a_id = self._arch(self.store, cost=4.0, created_ns=self.now - 4000)
        work_ops.save_design_link(self.store, a_id, {
            "schema_version": 1, "run_id": a_id, "branch": "feat/old", "target_ref": "refs/remotes/origin/main",
            "head_sha": "1" * 40, "mode": "upfront", "had_diff": False, "output_path": None, "created_ns": self.now - 3999, "implement_links": [],
        })
        i_id = _impl_receipt(self.store, session_id="s-old", cost=6.0, created_ns=self.now - 2000)
        work_ops.save_impl_link(self.store, i_id, "feat/old", "b" * 16, self.now - 2001)
        attr = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=self.now)["attribution"]
        self.assertEqual((attr["attributed_usd"], attr["unattributed_usd"]), (10.0, 0.0))
        self.assertEqual(attr["by_branch"][0]["branch"], "feat/old")

    def test_place_of_run_nested_design_implement_links(self):
        from cofleet import work_ops
        a_id = self._arch(self.store, cost=1.0, created_ns=self.now - 5000)
        i_nested = _impl_receipt(self.store, session_id="s-n1", cost=5.0, created_ns=self.now - 4000)
        i_det = _impl_receipt(self.store, session_id="s-n2", cost=3.0, created_ns=self.now - 3000)
        work_ops.save_design_link(self.store, a_id, {
            "schema_version": 1, "run_id": a_id, "branch": "feat/nested", "target_ref": "refs/remotes/origin/main",
            "head_sha": "1" * 40, "mode": "upfront", "had_diff": False, "output_path": None, "created_ns": self.now - 4999,
            "implement_links": [
                {"branch": "feat/nested-impl", "target_ref": "refs/remotes/origin/main", "worktree_id": "1" * 16,
                 "head_sha": "1" * 40, "implement_run_id": i_nested, "linked_ns": self.now - 3999},
                {"branch": "feat/should-be-overridden", "target_ref": "refs/remotes/origin/main", "worktree_id": "2" * 16,
                 "head_sha": "1" * 40, "implement_run_id": i_det, "linked_ns": self.now - 2999},
            ],
        })
        # Dedicated pre-launch impl-link with explicit detached branch=None must override nested implement_links.
        work_ops.save_impl_link(self.store, i_det, None, "2" * 16, self.now - 3001)
        attr = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=self.now)["attribution"]
        self.assertEqual({row["branch"]: row["usd"] for row in attr["by_branch"]}, {
            "feat/nested": 1.0, "feat/nested-impl": 5.0, "wt:" + "2" * 16: 3.0,
        })

    def test_place_of_run_explicit_detached_subject_not_overridden(self):
        from cofleet import work_ops
        a_id = self._arch(self.store, cost=4.0, created_ns=self.now - 3000, subj=sup.subject(2, branch=None))
        work_ops.save_design_link(self.store, a_id, {
            "schema_version": 1, "run_id": a_id, "branch": "feat/worker", "target_ref": "refs/remotes/origin/main",
            "head_sha": "2" * 40, "mode": None, "had_diff": True, "output_path": "/tmp/a.md",
            "created_ns": self.now - 2999, "implement_links": [],
        })
        attr = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=self.now)["attribution"]
        self.assertEqual(attr["by_branch"], [])
        self.assertEqual(attr["unattributed_usd"], 4.0)

    def test_place_of_run_legacy_reconstructed_design_link_not_attributed_to_worker(self):
        from cofleet import work_ops
        # Legacy no-diff upfront architect ($2) crashed before writing design-links (no arch-links);
        # an older implement on feat/worker ($3) reconstructed design-links with feat/worker, mode=None, created_ns==arch created_ns.
        arch_ns = self.now - 5000
        a_id = _write_core(self.store, "architect", None, {
            "backend": "claude", "destination": "anthropic:signed-in", "requested_model": "opus", "requested_effort": "xhigh",
            "observed_model": "claude-opus-5-6", "observed_effort": "xhigh", "timeout_sec": 2700, "outcome": "ok", "reasons": [],
            "input_sha256": {"prompt.md": "1" * 64, "guide/upfront.md": "2" * 64}, "output_path": None, "output_sha256": None,
            "cost_usd": 2.0, "usage": None, "duration_ms": 1000, "cleanup": "confirmed", "log_path": None,
        }, created_ns=arch_ns)
        i_id = _impl_receipt(self.store, session_id="s-leg-rec", cost=3.0, created_ns=self.now - 3000)
        work_ops.save_design_link(self.store, a_id, {
            "schema_version": 1, "run_id": a_id, "branch": "feat/worker", "target_ref": "refs/remotes/origin/main",
            "head_sha": "1" * 40, "mode": None, "had_diff": False, "output_path": None, "created_ns": arch_ns,
            "implement_links": [{"branch": "feat/worker", "target_ref": "refs/remotes/origin/main", "worktree_id": "a" * 16,
                                 "head_sha": "1" * 40, "implement_run_id": i_id, "linked_ns": self.now - 2999}],
        })
        attr = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=self.now)["attribution"]
        self.assertEqual({row["branch"]: row["usd"] for row in attr["by_branch"]}, {"feat/worker": 3.0})
        self.assertEqual(attr["unattributed_usd"], 2.0)

    def test_place_of_run_host_wait_is_no_run_time(self):
        subj = sup.subject(1, branch="feat/host-dur")
        _review_pair(self.store, subj, backend="claude", cost=1.0, duration_ms=1500, created_ns=self.now - 3000)
        _review_pair(self.store, subj, backend="host", cost=None, duration_ms=3_600_000, created_ns=self.now - 2000)
        attr = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=self.now)["attribution"]
        self.assertEqual(len(attr["by_branch"]), 1)
        self.assertEqual((attr["by_branch"][0]["runs"], attr["by_branch"][0]["duration_ms"]), (2, 1500))

    def test_place_of_run_label_that_is_no_text(self):
        from cofleet import status, work_ops
        bad, a_id = "feat/\ud800", self._arch(self.store, cost=1.0, created_ns=self.now - 5000)
        one, two, three = (_impl_receipt(self.store, session_id="s-%d" % n, cost=2.0 ** n, created_ns=self.now - 4000 + n) for n in (1, 2, 3))
        work_ops.save_design_link(self.store, a_id, {
            "schema_version": 1, "run_id": a_id, "branch": bad, "target_ref": None, "head_sha": "", "mode": "upfront", "created_ns": 1,
            "implement_links": [{"implement_run_id": one, "branch": "feat/nested", "worktree_id": "1" * 16},
                                {"implement_run_id": two, "branch": bad, "worktree_id": "2" * 16}]})
        work_ops.save_impl_link(self.store, one, bad, "1" * 16, 1)  # falls back to the sound entry of the design
        work_ops.save_impl_link(self.store, three, "feat/\udcff", "3" * 16, 1)  # bytes that are no UTF-8, as git gives them
        attr = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(strict=True, redact=True), now_ns=self.now)["attribution"]
        self.assertEqual({row["branch"]: row["usd"] for row in attr["by_branch"]},
                         {status._redact_branch("feat/nested"): 2.0, status._redact_branch("feat/\udcff"): 8.0})
        self.assertEqual((attr["unattributed_usd"], attr["unreadable_records"]), (5.0, 2))

    def test_place_of_run_malformed_nested_entry_is_counted(self):
        from cofleet import work_ops
        a_id = self._arch(self.store, cost=1.0, created_ns=self.now - 5000)
        i_id = _impl_receipt(self.store, session_id="s-mal", cost=3.0, created_ns=self.now - 3000)
        work_ops.save_design_link(self.store, a_id, {
            "schema_version": 1, "run_id": a_id, "branch": "feat/ok", "target_ref": None, "head_sha": "", "mode": "upfront", "created_ns": 1,
            "implement_links": [None, {"implement_run_id": i_id, "branch": "feat/ok-impl", "worktree_id": "1" * 16}],
        })
        attr = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(strict=True), now_ns=self.now)["attribution"]
        self.assertEqual({row["branch"]: row["usd"] for row in attr["by_branch"]}, {"feat/ok": 1.0, "feat/ok-impl": 3.0})
        self.assertEqual(attr["unreadable_records"], 1)

    def test_place_of_run_detached_and_unknown(self):
        from cofleet import work_ops
        empty = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=self.now)["attribution"]
        self.assertIsNone(empty["unattributed_pct"])
        i_det = _impl_receipt(self.store, session_id="s-d", cost=2.0, created_ns=self.now - 3000)
        work_ops.save_impl_link(self.store, i_det, None, "deadbeef12345678", self.now - 3001)
        self._arch(self.store, cost=3.0, created_ns=self.now - 2000)
        attr = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=self.now)["attribution"]
        self.assertEqual((attr["attributed_usd"], attr["unattributed_usd"], attr["unattributed_pct"], attr["unattributed_runs"]),
                         (2.0, 3.0, 60.0, 1))
        self.assertEqual([r["branch"] for r in attr["by_branch"]], ["wt:deadbeef12345678"])

    def test_place_of_run_session_over_two_branches(self):
        from cofleet import work_ops
        i1 = _impl_receipt(self.store, session_id="s-shared", cost=4.0, created_ns=self.now - 5 * retro.DAY_NS)
        work_ops.save_impl_link(self.store, i1, "feat/one", "1" * 16, self.now - 5 * retro.DAY_NS - 1)
        i2 = _impl_receipt(self.store, session_id="s-shared", cost=10.0, created_ns=self.now - 1000)
        work_ops.save_impl_link(self.store, i2, "feat/two", "2" * 16, self.now - 1001)
        all_attr = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=self.now)["attribution"]
        self.assertEqual({r["branch"]: r["usd"] for r in all_attr["by_branch"]}, {"feat/one": 4.0, "feat/two": 6.0})
        recent = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(since_days=1), now_ns=self.now)["attribution"]
        self.assertEqual({r["branch"]: r["usd"] for r in recent["by_branch"]}, {"feat/two": 6.0})

    def test_place_of_run_redacted(self):
        from cofleet import status, work_ops
        other = receipts.Store("git.example.com/team/other")
        for st, br in ((self.store, "feat/secret-branch"), (self.store, "main"), (other, "main")):
            i_id = _impl_receipt(st, session_id="s-" + st.repo_id + br, cost=2.0, created_ns=self.now - 1000)
            work_ops.save_impl_link(st, i_id, br, "a" * 16, self.now - 1001)
        rep = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(all_repos=True, redact=True), now_ns=self.now)
        text = retro.render(rep)
        self.assertNotIn("secret-branch", json.dumps(rep) + text)
        self.assertNotIn(sup.REPO_ID, json.dumps(rep) + text)
        by_branch = rep["attribution"]["by_branch"]
        self.assertEqual(len(by_branch), 3, "two repos' main branches must stay separate")
        marks = {r["branch"] for r in by_branch}
        self.assertIn(status._redact_branch("feat/secret-branch"), marks)
        self.assertIn("main", marks)

    def test_place_of_run_unreadable_record(self):
        self._arch(self.store, cost=1.0, created_ns=self.now - 1000)
        folder = os.path.join(self.store.folder, "arch-links")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "a-bad0000000000000.json"), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        rep = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(strict=True), now_ns=self.now)
        self.assertEqual(rep["attribution"]["unreadable_records"], 1)
        self.assertEqual(rep["anomalies"], [])

    def test_place_of_run_receipts_are_read_before_places(self):
        from cofleet import work_ops
        order = []
        orig_load, orig_places = receipts.Store.load, work_ops.load_places

        def seen_load(self_store):
            order.append("receipts")
            return orig_load(self_store)

        def seen_places(store, corrupt):
            order.append("places")
            return orig_places(store, corrupt)

        with mock.patch.object(receipts.Store, "load", seen_load), mock.patch.object(work_ops, "load_places", seen_places):
            retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=self.now)
        self.assertEqual(order, ["receipts", "places"])

    def test_place_of_run_many_branches(self):
        from cofleet import work_ops
        for idx in range(25):
            i_id = _impl_receipt(self.store, session_id="s-%d" % idx, cost=float(idx + 1), created_ns=self.now - 5000 + idx)
            work_ops.save_impl_link(self.store, i_id, "feat/b-%02d" % idx, "c" * 16, self.now - 5001 + idx)
        attr = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions(), now_ns=self.now)["attribution"]
        self.assertEqual(len(attr["by_branch"]), 20)
        self.assertEqual(attr["other_branches"], {"count": 5, "usd": 15.0})


if __name__ == "__main__":
    unittest.main()
