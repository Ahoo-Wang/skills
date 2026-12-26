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
