# Collaboration KPIs

Track outcomes that map directly to engineering quality and delivery throughput—never vanity counts like total board messages. Order of judgment: **zero unresolved escapes > first-push green > efficiency** (cache hit, review rounds, and cost per blocker are strictly informational).

| KPI | Target | Source | What Breach Signals |
| :--- | :---: | :--- | :--- |
| **First-push green rate** | `>= 95%` | `synced_prs.jsonl` (fallback `outcomes.jsonl`, excluding `null`) | Local verification or `ship-gate.sh` missed a check (`gate_escape`). `retro.sh` prints `first_push_green_source`. |
| **High-severity defects escaping review** | `0` (all unresolved) | `outcomes.jsonl` | Review prompt missed an attack surface or skipped dual review on a high-risk slice. Stays unresolved until a later `record-outcome.sh -R <text>` row for the same `(repo, slice_id)`. |
| **Confirmed finding rate (`executed` + `traced`)** | `>= 70%` | `receipt.json` | Reviewer is speculating without running probes or tracing call graphs. |
| **Open PRs turning `DIRTY` / conflicted** | `< 5%` | `outcomes.jsonl` | Hotspot buckets are missing a newly contested file or `ship-gate.sh` was bypassed. |
| **Slice wall-clock spent waiting for review** | `< 15%` | `outcomes.jsonl` | Reviewer lane saturation—add or rebalance a second reviewer lane. |
| **Round 2+ input cache hit ratio** | Informational (`kpi.sh` `informational`) | `receipt.json` | Informational efficiency trend (`retro.sh` prints `low_cache_hit_info`, never counted in `anomalies_detected`). |
| **Claude cost per confirmed blocker & P95 run cost** | Informational (`kpi.sh` `informational`) | `receipt.json` | Informational cost trend (never a hard cap-calibration formula or anomaly trigger). |
| **Circuit breaker trips by rule** | Trend | `breaker_events.jsonl` | `round2_*` / `new_severe_blocker` / `round3_non_convergence`: slices too large or contracts too vague; `neon_test_stall` (1 red → `directive`, 2 → `block`): tier assigned too low; `implement_stall` / `implement_runaway` (3 continuations): the design or slice size is wrong; `shell_write_bypass`: shell command mutated production code under a guard. |
| **Refused runs & hook denials by rule** | Trend | `breaker_events.jsonl` | Lanes ignore `required_action`, skip gates between `implement` runs (`implement_unverified`), trigger hook denials (`event == "deny"`, `actor == "hook"`, tool name only), or start `T2`–`T4` slices without `implement` (`tier_routing`) / `architect` (`architect_routing`). |
| **Override rate** (`overrides` against `trips` + `refusals`) | Trend | `breaker_events.jsonl` | Breakers, push-gate (`push_gate`), fresh-review (`fresh_review_required`), or critic rules (`critic_missing`/`critic_disagreement`) are waived instead of resolved, or a rule trips on sound work and needs a fix. |
| **Repo breaker trips** (`cli_integrity`: `wrong_model` / `tree_modified`) | `0` | `breaker_events.jsonl` | The Claude CLI ran another model or changed a read-only tree; no receipt of that run can be trusted. |

`ship_events.jsonl` `SHIPPED` rows stamp `"action"` (`"create"` or `"update"`, plus `"prev_sha"` on update) and `"required_checks"` when auto-merge was enabled; `sync-outcomes.sh` only counts non-`"update"` `SHIPPED` events toward `first_ship_sha_matched`. `kpi.sh` sanitizes JSONL ledgers, drops synthetic rows, moves `rereview_cache_hit_pct`, `avg_review_rounds`, and `cost_per_confirmed_blocker_usd` into an `informational` object, and with `--global` honors comma-separated `AHOO_SWARM_KPI_EXCLUDE_REPOS` (with a NOTE).

Section 0 of `retro.sh` evaluates these alerts (unwindowed for unresolved escapes, recent windows for the rest):

| Alert | Window | Triggered by |
| :--- | :--- | :--- |
| `escaped_defects_alert` | All outcomes (unwindowed) | `unresolved_escapes > 0` (any `(repo, slice_id)` with `escaped_defect == true` and no later non-empty `escape_resolution` via `record-outcome.sh -R`). `escaped_defects_recent_count` and `escaped_defects_count` are reported beside it. |
| `recurring_gate_escapes` | Last 20 outcomes | The same `ci_failure_class` at least twice with `first_push_green == false`; `none`, `flake`, and `main_regression` do not count. |
| `low_first_push_green_alert` | Last 10 known rows | Rate below 90%, once at least 5 known rows are recorded (from `synced_prs.jsonl` when available, else `outcomes.jsonl`, leaving `null` rows out). |
| `wrong_model_alert`, `tree_modified_alert` | Last 50 runs | Any run with that `status`. |
| `scope_violation_alert` | Last 50 runs | Any run with `status == "scope_violation"` or `scope_violated == true`. |

`low_cache_hit_info` is computed over recorded `rereview` runs within the cache TTL as informational telemetry only and is **never** counted in `anomalies_detected`.

`retro.sh` prints the breaker counts by rule in section 0B (`--global` across repositories), including hook `denials` (`event == "deny"`). Events with `event == "test"`, which record gate runs, are left out; if there are no others, the section prints `[]`.

Section 0C checks the latest non-synthetic `review` or `rereview` run with `status == "ok"` of each slice. It lists the slice only when that review has `verdict == "approved"` and no open blockers (`open_blocking` is null or `0`), and the slice has no row in `outcomes.jsonl`; so an approval that a later review took back does not count. It shows the 10 most recent slices, newest first, with the `tier` and `branch` to pass to `record-outcome.sh`. The slice of a run is its `slice_id`, else `circuit_breaker.routing.slice_id`. Slices are matched by `slice_id`, and with `--global` by `repo` and `slice_id`; then `record-outcome.sh` must be run inside the `repo` directory of the slice. The section is printed only when there is such a slice.

`retro.sh --strict` enforces the two zero-tolerance targets: it exits `1` if `unresolved_escapes > 0` across all of `outcomes.jsonl` (unwindowed, until resolved with `-R`), or any of the last 50 runs in `runs.jsonl` is `wrong_model` / `tree_modified`. It also exits `1` when either ledger exists but is unreadable or holds malformed lines (a missing ledger passes), because nobody can tell what those rows would say.

While `synced_prs.jsonl` is missing or has no rows, section 4C of `retro.sh` prints `NO_SYNCED_PRS_RECORDED` and one hint line: run `retro.sh --sync` (or `sync-outcomes.sh`) to populate forge PR truth. With `--sync` the hint is left out, because a sync was just tried. Once it has rows, the section prints only the summary.

## How `record-outcome.sh` fills omitted metrics

When `-u`, `-m`, `-n`, or `-f` is omitted, `record-outcome.sh` computes that metric from the matching runs in repo-local `$COLLAB/telemetry/runs.jsonl`:

| Field (flag) | Formula over the matching runs | No matching run |
| :--- | :--- | :---: |
| `total_claude_usd` (`-u`) | Sum of what each run added to its session: by how much its `session_cost_usd` (fallback `cost_usd`), which is cumulative, exceeds the maximum of the earlier runs of that `session_id`, never less than `0`. A run without a `session_id` adds its whole cost. Rounded to 2 decimals. | `0` |
| `wall_clock_min` (`-m`) | Sum of `duration_ms / 60000`; rounded to 1 decimal. This is the run time of Claude: time between runs is not in it, and parallel runs add up. | `0` |
| `review_rounds` (`-n`) | Number of `review` and `rereview` runs. | `1` |
| `blockers_found` (`-f`) | `max(open_blocking)` across the rounds of each unique review session, summed across review sessions, plus `open_blocking` of every review run without a `session_id`. | `0` |

- **Matching runs:** the slice of a run is its `slice_id`, or, when that is empty or omitted, `circuit_breaker.routing.slice_id` (the slice that the circuit breaker found active on the branch). It has to equal `-s <slice>`. With `-B <branch>`, the runs on that branch for which both are empty count as well; a run of another slice is never counted. Without `-B`, the branch plays no role.
- **Sessions across slices:** what each run added is computed over all runs in the ledger that are not synthetic, before those of the slice are picked. A session that cost `5` in `s-1` and was resumed in `s-2` up to `7` counts `5` for `s-1` and `2` for `s-2`, never `12` in sum. For a session within one slice, this equals its maximum, as in `kpi.sh`.
- **Excluded:** synthetic runs (`synthetic` or `circuit_breaker.synthetic` is `true`) and lines that are not a JSON object.
- **Override:** a passed flag always wins, including an explicit `0`; the other omitted flags are still filled.
- **`blockers_found` is a conservative, non-inflated lower bound per review session:** a blocker that stays open over several rounds counts once, and one that first appears after another was closed may not add to the maximum. Sessions are not compared with each other, so a blocker that two of them report counts in each. `blockers_confirmed` stays `0` unless `-k` is passed.
- **With `-w`, pass `-m` as well:** the share of time spent waiting for review divides `review_wait_min` by `wall_clock_min`, and the computed value does not contain the wait. Without `-m`, the script records the computed value all the same, and prints a `WARN:` line on stderr when `review_wait_min` exceeds it.
- If `runs.jsonl` is missing, empty, or unreadable, the values of the last column are recorded.
