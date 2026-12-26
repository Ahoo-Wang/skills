# Closed-Loop Self-Correction & Empirical Self-Iteration Protocol (v1.2.0)

```text
Observe (auto-telemetry + GitHub truth) -> Diagnose (stratified retro.sh) -> Replay (eval-replay.sh) -> Approve (user gate) -> Canary (10 slices) -> Promote / Rollback
```

## 1. Three In-Flight Self-Correction Loops (Immediate)

1. **Implementation Escalation Ladder:**
   - `Neon High` fails the same red test **twice** on a `T1`/`T2` slice → escalate to `Claude Opus 5.6 (xhigh)` (`claude-run.sh implement`).
   - `Claude Opus 5.6 (xhigh)` `implement` fails the same red test **twice** or triggers a structural regression → halt patching; return to `Claude Opus 5.6 (xhigh)` `architect`.
2. **Review & Design Circuit Breaker:**
   - New blocker on the *same* invariant in Round 2, or still `open_blocking > 0` after Round 3 → stop patching; return to `architect` with refuted patch + counterexample as facts.
   - `status=wrong_model` or `status=tree_modified` → void receipt immediately and re-run `doctor.sh`.
   - `status=refused` on security review → route to `Gemini Neon (High)` security audit and log disposition.
3. **CI Escape Feedback (`gate_escape`):**
   - Every deterministic non-flake CI failure after local approval logs `first_push_green=false` + `ci_failure_class=<exact-gate>`. Any class occurring `>= 2` times triggers a local gate promotion proposal.

## 2. Automated Cross-Repo Telemetry & Difficulty Stratification

To eliminate manual logging drift and A/B selection bias:
- **Zero-effort auto-logging:** `claude-run.sh` automatically appends run telemetry (tagged with `plugin_version`, `repo`, `tier`, `slice_id`, `cache_hit_pct`, `cost_usd`, `open_blocking`) to both `$COLLAB/telemetry/runs.jsonl` and `~/.gemini/config/state/ahoo-claude-swarm/runs.jsonl`. `ship-gate.sh` and `ship.sh` auto-log `REJECT` / `HOLD` / `OK` / `SHIPPED` to `ship_events.jsonl`.
- **Objective GitHub truth join:** `sync-outcomes.sh` joins merged GitHub PRs (`commits`, `statusCheckRollup`, `files`) against local telemetry by branch/PR so first-push green rate is measured from GitHub facts.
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
- **Immediate anomaly trigger:** any `escaped_defect == true`, same `gate_escape >= 2`, last-10 `first_push_green_pct < 90%`, `rereview_cache_hit_pct < 65%`, or any `wrong_model` / `tree_modified`.
- **Golden-Case Regression Replay:** before proposing a prompt, schema, or routing change, run `claude-collab/scripts/eval-replay.sh run --all` across registered real historical bug commits (metadata only in `~/.gemini/config/state/ahoo-claude-swarm/golden-cases/`, zero private code copied) plus `doctor.sh`.
- **Scope separation:** universal routing/prompt/runner improvements propose an update to global `ahoo-claude-swarm`; repo-specific checks (e.g., coverage gates, doc byte ceilings, repo hotspot files) propose an update to the **target repository's** own `AGENTS.md` / scripts.
- **Human gate & 10-slice canary:** propose at most 1–3 orthogonal diffs with `retro.sh` + `eval-replay.sh` evidence to the user (in the user's language). After explicit approval, bump `plugin.json` `version`, tag the next 10 slices automatically, and run:
  ```bash
  ./scripts/retro.sh --global --compare-versions <old_ver> <new_ver>
  ```
  If `escaped_defects > 0` or `first_push_green_pct` drops `> 5 pp` on the new version, `retro.sh` emits `ROLLBACK_RECOMMENDED`.
