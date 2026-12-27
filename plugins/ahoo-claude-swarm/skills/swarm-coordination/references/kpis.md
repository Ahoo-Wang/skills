# Collaboration KPIs

Track outcomes that map directly to engineering quality and delivery throughput—never vanity counts like total board messages.

| KPI | Target | Source | What Breach Signals |
| :--- | :---: | :--- | :--- |
| **First-push green rate** | `>= 95%` | `outcomes.jsonl` | Local verification or `ship-gate.sh` missed a check (`gate_escape`). |
| **High-severity defects escaping review** | `0` | `outcomes.jsonl` | Review prompt missed an attack surface or skipped dual review on a high-risk slice. |
| **Confirmed finding rate (`executed` + `traced`)** | `>= 70%` | `receipt.json` | Reviewer is speculating without running probes or tracing call graphs. |
| **Open PRs turning `DIRTY` / conflicted** | `< 5%` | `outcomes.jsonl` | Hotspot buckets are missing a newly contested file or `ship-gate.sh` was bypassed. |
| **Slice wall-clock spent waiting for review** | `< 15%` | `outcomes.jsonl` | Reviewer lane saturation—add or rebalance a second reviewer lane. |
| **Round 2+ input cache hit ratio** | `>= 80%` | `receipt.json` | Fixes returned after the 1-hour cache TTL, or `--resume` flags drifted. |
| **Claude cost per confirmed blocker & P95 run cost** | Trend / `P95 * 2` | `receipt.json` | Calibrates budget caps and detects over-scoped prompts. |
| **Circuit breaker trips by rule** | Trend | `breaker_events.jsonl` | `round2_*` / `round3_non_convergence`: slices too large or contracts too vague; `neon_test_stall`: tier assigned too low; `implement_stall`: the design is wrong, not the patch. |
| **Refused runs by rule** | Trend | `breaker_events.jsonl` | Lanes ignore `required_action`, skip the gates between `implement` runs (`implement_unverified`), or start `T3`/`T4` slices without `implement` (`tier_routing`). |
| **Override rate** (`overrides` against `trips` + `refusals`) | Trend | `breaker_events.jsonl` | Breakers are waived instead of resolved, or a rule trips on sound work and needs a fix. |
| **Repo breaker trips** (`cli_integrity`: `wrong_model` / `tree_modified`) | `0` | `breaker_events.jsonl` | The Claude CLI ran another model or changed a read-only tree; no receipt of that run can be trusted. |

`retro.sh` prints the breaker counts by rule in section 0B (`--global` across repositories). `retro.sh --strict` enforces the two zero-tolerance targets on a recent window: it exits `1` if any of the last 20 outcomes in `outcomes.jsonl` has `escaped_defect == true`, or any of the last 50 runs in `runs.jsonl` is `wrong_model` / `tree_modified`. Older breaches stay in the report but no longer fail it.

While `synced_prs.jsonl` is missing or has no rows, section 4C of `retro.sh` prints `NO_SYNCED_PRS_RECORDED` and one hint line: run `retro.sh --sync` (or `sync-outcomes.sh`) to populate forge PR truth. Once it has rows, the section prints only the summary.

## How `record-outcome.sh` fills omitted metrics

When `-u`, `-m`, `-n`, or `-f` is omitted, `record-outcome.sh` computes that metric from the matching runs in repo-local `$COLLAB/telemetry/runs.jsonl`:

| Field (flag) | Formula over the matching runs | No matching run |
| :--- | :--- | :---: |
| `total_claude_usd` (`-u`) | Maximum `session_cost_usd` (fallback `cost_usd`) per unique `session_id`, summed across sessions, plus the cost of every run without a `session_id`; rounded to 2 decimals. | `0` |
| `wall_clock_min` (`-m`) | Sum of `duration_ms / 60000`; rounded to 1 decimal. This is the run time of Claude: time between runs is not in it, and parallel runs add up. | `0` |
| `review_rounds` (`-n`) | Number of `review` and `rereview` runs. | `1` |
| `blockers_found` (`-f`) | `max(open_blocking)` across the rounds of each unique review session, summed across review sessions, plus `open_blocking` of every review run without a `session_id`. | `0` |

- **Matching runs:** `slice_id` equals `-s <slice>`. With `-B <branch>`, also the runs on that branch whose `slice_id` is empty or omitted; a run tagged with another slice is never counted. Without `-B`, the branch plays no role.
- **Excluded:** synthetic runs (`synthetic` or `circuit_breaker.synthetic` is `true`) and lines that are not a JSON object.
- **Override:** a passed flag always wins, including an explicit `0`; the other omitted flags are still filled.
- **`blockers_found` is a conservative, non-inflated lower bound per review session:** a blocker that stays open over several rounds counts once, and one that first appears after another was closed may not add to the maximum. Sessions are not compared with each other, so a blocker that two of them report counts in each. `blockers_confirmed` stays `0` unless `-k` is passed.
- **With `-w`, pass `-m` as well:** the share of time spent waiting for review divides `review_wait_min` by `wall_clock_min`, and the computed value does not contain the wait.
- If `runs.jsonl` is missing, empty, or unreadable, the values of the last column are recorded.
