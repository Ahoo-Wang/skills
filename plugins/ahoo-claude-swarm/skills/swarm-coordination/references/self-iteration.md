# Closed-Loop Self-Correction & Empirical Self-Iteration Protocol (v1.2.0)

```text
Observe (auto-telemetry + GitHub truth) -> Diagnose (stratified retro.sh) -> Replay (eval-replay.sh) -> Approve (user gate) -> Canary (10 slices) -> Promote / Rollback
```

## 1. Three In-Flight Self-Correction Loops (Immediate)

`claude-collab/scripts/circuit-breaker.py` enforces the first two loops: `claude-run.sh` asks it before every run and reports the outcome after it, and hooks report what Neon edits and tests. Exit `76` = tripped or refused; `required_action` names the way out.

1. **Implementation Escalation Ladder:**
   - **Slice contracts & `T3`/`T4` routing (`slice_missing`, `architect_routing`, `tier_routing`):** once `$GITDIR/collab` has visible swarm state, production-source changes without a matching slice contract for the branch are blocked (`slice_missing`; create one with `circuit-breaker.py slice-init`). A `slice.json` on the matching branch (never `-T` alone) with tier `T4-high-risk` (or a missing/malformed tier, which counts as `T4-high-risk`) requires a real, non-synthetic `Claude Opus 5.6 (xhigh)` `architect` run before `implement` or production reviews (`architect_routing`). For `T3-cross-file` and `T4-high-risk`, `Neon High` may edit tests, docs, and config only until a `Claude Opus 5.6 (xhigh)` `implement` run succeeds; production-source edits, and reviews of a change that contains any, are blocked (`tier_routing`). The optional `test_paths` of `slice.json` names non-standard test directories (syntax of `allowed_paths`; patterns without a literal segment, such as `**`, are ignored). `tier` is read live until the first real touch or the first edit that the hook denies, then `max(snapshot, live)` applies: raising a tier takes effect immediately (upgrading `T3` to `T4` requires a post-design `implement` after `architect`), while lowering `T3`/`T4` requires `circuit-breaker.py override`. `test_paths` stay what they were at that touch.
   - **`Neon High` red-test stall (`neon_test_stall`):** the first red is a free baseline, because work starts from a failing test. Each later red after a change to a non-test file counts: at **2** the breaker directs to `claude-run.sh implement` (to `architect` after a fix cycle), at **4** it blocks reviews and pushes until that run has succeeded.
   - **Consecutive `implement` runs & ship gate evidence:** run declared slice acceptance gates via `circuit-breaker.py test --gate <id>` (which writes tree-bound evidence required by `ship-gate.sh` and clears `implement_unverified`), or run ad-hoc checks via `circuit-breaker.py test -- <gate command>` (clears `implement_unverified` only, writes no ship evidence), or get a review; a next `implement` without verification is refused (`implement_unverified`).
   - **`implement` stalls twice (`implement_stall`)**, by leaving the gates red, not converging in review, or ending without a result → halt patching; return to `Claude Opus 5.6 (xhigh)` `architect`.
2. **Review & Design Circuit Breaker:**
   - Round 2 without progress (`round2_no_progress`), Round 2 that closes fewer than half of the blockers and adds one in a file that already had one (`round2_same_file`), or no convergence in Round 3 (`round3_non_convergence`) → trips automatically to `implement` **first**: one Opus run that gets all open findings.
   - The scope trips again after that fix cycle, or a review returns `escalate_architecture` → `architect`, with refuted patch + counterexample as facts.
   - `status=wrong_model` or `status=tree_modified` → void the receipt immediately; the repo-wide breaker `_repo.json` (`required_action: doctor`) refuses every role on every branch. No run clears it: `doctor.sh` has to pass on the matching `trip_seq`, so a breaker that tripped again meanwhile stays open.
   - `circuit-breaker.py override --scope <scope> --reason "<why>"` is a decision of the user. It logs the reason first, then clears the stored breaker **but keeps the counters** (the next review that does not converge trips again), or waives one routing stage per call for an unrouted `T3`/`T4` slice (for `T4-high-risk`: first `architect_routing`, then a second call for `tier_routing`). Pass `--review <session_id>` to waive a specific blocking reviewer's veto (`review_disagreement`) and open `findings_ledger` entries without forging an approval.
   - `status=refused` on security review → route to `Gemini Neon (High)` security audit and log disposition.
3. **CI Escape Feedback (`gate_escape`):**
   - Every deterministic non-flake CI failure after local approval logs `first_push_green=false` + `ci_failure_class=<exact-gate>`. Any class occurring `>= 2` times triggers a local gate promotion proposal.

## 2. Automated Cross-Repo Telemetry & Difficulty Stratification

To eliminate manual logging drift and A/B selection bias:
- **Zero-effort auto-logging:** `claude-run.sh` automatically appends run telemetry (tagged with `plugin_version`, `repo`, `tier`, `slice_id`, `cache_hit_pct`, `cost_usd`, `open_blocking`) to both `$COLLAB/telemetry/runs.jsonl` and `~/.gemini/config/state/ahoo-claude-swarm/runs.jsonl`. `ship-gate.sh` and `ship.sh` auto-log `REJECT` / `HOLD` / `GATE_OK` / `SHIPPED` to `ship_events.jsonl`; the `SHIPPED` event holds `slice_id` and `tier`, from `--slice`, else `circuit-breaker.py active-slice`, else the receipt.
- **Breaker transitions:** `circuit-breaker.py` appends every `trip`, `refuse`, `arm`, `clear`, `override`, `stale`, and `test` event with its `rule`, `required_action`, `round`, `actor`, and `reason` to `breaker_events.jsonl` in the same two places (the cross-repo copy without file paths in the reason). `retro.sh` summarizes them by rule in section 0B, without the `test` events, which record gate runs.
- **Unrecorded slices:** section 0C of `retro.sh` lists up to 10 slices whose latest review approved them without an open blocker, and that have no row in `outcomes.jsonl`. Record them with `record-outcome.sh`; the section is left out when there are none.
- **Objective GitHub truth join:** `sync-outcomes.sh` joins merged GitHub PRs (`commits`, `statusCheckRollup`, `files`) against local telemetry by branch/PR, tree, and the `slice_id` of the ship event, so first-push green rate is measured from GitHub facts. `slice_id` and `tier` of a synced PR come from its ship events, else from its runs, and a sync gives a run to at most one PR: never to one that shipped another slice or merged before the run. Runs on the branch of a PR count up to its merge, so rework after `SHIPPED` is included (while the PR has not merged, only runs up to `SHIPPED`); runs matched by `slice_id` alone count up to `SHIPPED` only. `--refresh` recomputes only the merged PRs within its limit, and the other rows keep their runs. A PR whose checks have not concluded waits for a later sync until 24 h after its merge; from then on it is synced with `ci_failed_checks` and `first_push_green_inferred` unknown (`null`). `ship.sh` runs this sync for the last 30 merged PRs after each successful ship, for at most 15 s; a failed or timed-out sync does not fail the ship, and `AHOO_SWARM_SKIP_POST_SHIP_SYNC=1` skips it.
- **Pre-execution Difficulty Tiers (`tier`, assigned in `slice.json` BEFORE work starts):**
  - `T1-trivial` — docs, comments, single-site test tweak
  - `T2-localized` — single-module localized bugfix (ideal boundary for 10%–20% challenger comparisons between `neon-only` and `neon+opus-xhigh`)
  - `T3-cross-file` — multi-file core logic, state machines, compilers, query planners, codecs
  - `T4-high-risk` — concurrency, auth/security, storage consistency, serialization/protocols

## 3. Lexicographic Quality-First Objective Function

Never trade escaped bugs for lower dollar cost. Evaluate every candidate change strictly in lexicographic order:
1. **Tier 0 — Hard Safety Floor (zero tolerance):** `escaped_high_defects == 0`, `wrong_model == 0`, `tree_modified == 0`, `leak_hits == 0`. Any breach immediately rejects or triggers `ROLLBACK_RECOMMENDED`.
2. **Tier 1 — Primary Quality:** `first_push_green_pct >= 95%`, high confirmed-blocker recall (`eval-replay.sh` 100% pass on golden bugs), `avg_review_rounds <= 1.5`.
3. **Tier 2 — Efficiency & Cost (only once Tier 0 & 1 hold):** lower `wall_clock_min`, `rereview_cache_hit_pct >= 80%`, lower `cost_per_confirmed_blocker` and P95 session cost (`P95 * 2` cap calibration after `>= 50` sessions per role).

## 4. Dual Triggers, Golden Replay & Canary Rollback

- **Periodic trigger:** every 20 merged PRs, 50 Claude sessions, or campaign milestone.
- **Immediate anomaly trigger:** any `escaped_defect == true` or the same `gate_escape >= 2` in the last 20 outcomes, last-10 `first_push_green_pct < 90%`, `rereview_cache_hit_pct < 65%`, or any `wrong_model` / `tree_modified` / scope violation in the last 50 runs. Section 0 of `retro.sh` evaluates these windows and prints how many of its alerts are triggered (`anomalies_detected=<N>`); `escaped_defects_count` still counts all recorded outcomes.
- **Machine-checked floor (`retro.sh --strict`):** prints the full report, then exits `1` if any of the **last 20 outcomes** has `escaped_defect == true` or any of the **last 50 runs** is `wrong_model` / `tree_modified`, the same windows as section 0. Older breaches no longer fail it, so a repaired floor can pass again. Without `--strict` anomalies never change the exit code.
- **Golden-Case Regression Replay:** before proposing a prompt, schema, or routing change, run `claude-collab/scripts/eval-replay.sh run --all` across registered real historical bug commits (metadata only in `~/.gemini/config/state/ahoo-claude-swarm/golden-cases/`, zero private code copied) plus `doctor.sh`.
- **Scope separation:** universal routing/prompt/runner improvements propose an update to global `ahoo-claude-swarm`; repo-specific checks (e.g., coverage gates, doc byte ceilings, repo hotspot files) propose an update to the **target repository's** own `AGENTS.md` / scripts.
- **Human gate & 10-slice canary:** propose at most 1–3 orthogonal diffs with `retro.sh` + `eval-replay.sh` evidence to the user (in the user's language). After explicit approval, bump `plugin.json` `version`, tag the next 10 slices automatically, and run:
  ```bash
  ./scripts/retro.sh --global --compare-versions <old_ver> <new_ver>
  ```
  If `escaped_defects > 0` or `first_push_green_pct` drops `> 5 pp` on the new version, `retro.sh` emits `ROLLBACK_RECOMMENDED`.
