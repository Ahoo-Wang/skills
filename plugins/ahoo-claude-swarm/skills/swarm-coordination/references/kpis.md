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
