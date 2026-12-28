---
name: swarm-coordination
description: >-
  Split, claim, dispatch, and recover work across two or more agents or concurrent sessions
  using Antigravity /swarm. Use for /swarm campaigns, backlog clearing, hotspot-bucket
  scheduling, cross-coordinator handoffs, crash/network recovery, and collaboration KPIs.
  Do NOT use for single-agent local coding, invoking Claude CLI directly, or pushing/merging PRs.
---

# Swarm Coordination Runbook (Coordinator Only)

All board posts, worker briefs, `slice.json` contracts, and cross-coordinator signals are strictly **English**. Communicate with the user in the user's language. Keep the coordinator and every worker on `Gemini Neon (High)` (`gemini-4-neon-high`).

Shared runtime state lives in `COLLAB="$(git rev-parse --git-common-dir)/collab"` — visible to every linked worktree and impossible to commit.

## 1. Pre-Dispatch Claim & Hotspot-Bucket Isolation

Before dispatching any issue or slice:

1. **Verify unclaimed externally:** check issue comments (`gh issue view <n> --comments`), open/draft PRs (`gh pr list --state open --limit 500`), and remote branches (`git fetch origin --prune && git branch -r`).
2. **Acquire an atomic local hotspot lock:** partition high-conflict files (core wiring/lifecycle hubs, shared error tables, byte-capped design docs, shared storage/compiler/build entrypoints) into mutually exclusive buckets. At most **one** active in-flight branch or held PR per bucket:
   ```bash
   ./scripts/claim.sh acquire <bucket> <owner> <branch> <ttl-min> [path ...]
   ```
   Held branches waiting behind an overlapping open PR **keep their claim** until merged so sibling swarms do not collide. Across machines, post a claim comment on the GitHub issue as the source of truth.
3. **Emit a structured `slice.json` via `circuit-breaker.py slice-init`** (mandatory — `$GITDIR/collab/slices/` is write-protected from agents by hooks; `slice-init` validates strictly and requires at least one acceptance gate for `T3`/`T4`):
   ```bash
   ../claude-collab/scripts/circuit-breaker.py slice-init \
     --id <slice-id> --tier T3-cross-file --allowed "src/**" --gate "unit=npm test"
   ```
   A slice declares `{slice_id, tier, branch, base_sha, allowed_paths, forbidden_paths, test_paths, acceptance_gates}` (`tier`: `T1-trivial` | `T2-localized` | `T3-cross-file` | `T4-high-risk`, assigned **before** execution; `allowed_paths` non-empty, `["**"]` for unrestricted; each acceptance gate is `{id, argv}` with lowercase `[a-z0-9][a-z0-9._-]{0,63}` id and no shell syntax — use `--gate-json` when arguments need quoting; any `profile` key in a slice file is ignored with a warning). Reference its path in the worker's English brief and pass it to `claude-run.sh implement -l <slice.json>` and `ship.sh --slice <slice.json>`. `ship-gate.sh` also discovers and enforces all active slices of the branch automatically even when `--slice` is omitted (excluding closed slices whose reviewed commit is already merged into the base; branch slices share changed files by union while forbidding any path forbidden by any slice, and `--slice` adds an additional strict restriction).
   - **Policy profiles (`quality` default vs `balanced`):** inspect with `circuit-breaker.py policy --json`. Controlled via write-protected `$GITDIR/collab/policy.json` or trunk-verified `<root>/.ahoo-swarm.json` (`balanced` applies only if trunk's committed copy also says `balanced`); `AHOO_SWARM_PROFILE` is tighten-only and hooks deny setting it in agent commands. Wave 2 wires `dual_critic_min_tier` (`T2+` vs `T3+`), `fresh_final_review` (`after_rework_or_t3` vs `t4_or_r3`), and `slice_missing_action` (`block` vs `directive`, always `HOLD` in `ship-gate.sh`); Wave 3 plans `t3_requires_architect_evidence`, `t2_requires_opus_impl`, and `red_test_*_threshold`.
   - **Fail-closed `slice_missing` & ancestry inheritance:** hook edit-deny for `slice_missing` fires once `$COLLAB/slices` or `$COLLAB/claims` has entries (`has_slices_or_claims`), while `claude-run.sh` preflight and `ship-gate.sh` (`gate --enforce`) fire once `$COLLAB` has any visible swarm state (excluding `policy.json`, `swarm_active`). Under those checks, production-source changes on a branch with no slice contract are blocked in `quality` (`76` in `claude-run.sh`, hook deny, `HOLD 75` in `ship-gate.sh`, `required_action=slice_init`; directive-only before ship in `balanced`, still `HOLD 75` at `ship-gate.sh`). Renaming a branch or detaching `HEAD` inherits any carried ancestor commit's open blocking breaker and unmerged T3/T4 slice contract (`missing_contract` / `restore_slice`; adopt via `slice-init --force` at >= inherited tier, or user `override`).
   - **T4 `architect_routing` and T3/T4 `tier_routing`:** a `T4-high-risk` slice (or a slice with a missing or malformed tier) requires a real, non-synthetic Opus 5.6 `xhigh` `architect` run **before** `implement`, production edits, or production reviews (`architect_routing`). Once `architect` succeeds on T4 — and immediately on `T3-cross-file` — production edits and production reviews require a real Opus 5.6 `xhigh` `implement` run (`tier_routing`). Tests, docs, config, and `test_paths` stay editable before `implement` for Red-Before-Fix. `-T` alone never activates routing.
   - **Tree-bound gate evidence:** workers must run every declared acceptance gate via `circuit-breaker.py test --gate <id>` on the clean committed tree before shipping (`test -- <cmd>` satisfies `implement_unverified` only and writes no ship evidence).
   - **`test_paths`** (same pattern syntax as `allowed_paths`) names test directories that the guard does not recognize by their usual names. Patterns without a literal segment, such as `**`, are ignored.
   - **Snapshot tier locking:** `tier` is read live until the first real touch of the slice (a run, or an edit that the hook denies); from then on the higher of snapshot and live tier applies (with missing/malformed tier ranked as T4). Raising `T2` to `T3` or `T3` to `T4` takes effect immediately; lowering `T3`/`T4` after enforcement began requires `circuit-breaker.py override` (one stage per call on T4: first `architect_routing`, then `tier_routing`), a decision of the user. `test_paths` are locked at first touch, and renaming the branch or deleting its file does not release the branch it was worked on.
4. **Install the git `pre-push` gate hook (recommended once per repo):** run `../claude-collab/scripts/circuit-breaker.py install-hooks [--force]` so even raw pushes outside the agent require a valid 120s push token issued by `ship-gate.sh`.

## 2. Slice State Machine & High-Throughput Pipelining

```text
queued -> designing -> contract-ready -> implementing -> gated -> reviewing -> approved -> (held) -> pushed -> merged
```

- **Pipeline at `contract-ready`:** once a shared contract/SPI slice compiles and its design is approved, launch independent downstream slices in separate `workspace: "share"` worktrees immediately instead of serializing behind the foundation slice's final review.
- **Resource budgets:** cap concurrent heavy builds (Gradle/Docker) to **2–3**, concurrent `claude` CLI calls to **3–4**, and active coding workers to free hotspot buckets. Never run `./gradlew --stop` while sibling workers share the host.
- **Worktree hygiene:** use `workspace: "share"` for authors that edit/build concurrently and `workspace: "inherit"` for read-only reviewers, cartographers, and monitors.

## 3. Dual-Model Review Orchestration & Circuit Breaker

- **Mandatory heterogeneous dual-model sign-off (`record-critic`):** dispatch **both** an independent Claude Opus 5.6 blind reviewer (`claude-collab`) **and** a `Gemini Neon (High)` heterogeneous critic in parallel, **blind to each other**, and record the critic's verdict via `circuit-breaker.py record-critic --model gemini-4-neon-high --verdict <approved|changes_requested|escalate_architecture> --open-blocking <N> --report <file> --base origin/<base>`. Required for effective tier >= `dual_critic_min_tier` (`T2+` under `quality`, `T3+` under `balanced`); any unwaived critic objection holds on **every** tier including T1 (`critic_disagreement`), and an objection on an earlier carried commit can only be lifted by the **same** model.
- **Tiered fresh final blind review (`fresh_review_required`):** under `quality` (`after_rework_or_t3`), shipping requires a fresh blind `review` (not resumed `rereview`) on the exact shipped tree/patch for T3+ or after any rework; under `balanced` (`t4_or_r3`), for T4 or round >= 3. An R1 fresh approval with zero blockers passes on every tier.
- **Merge by union, never by vote:** one reviewer's "sound" never cancels another reviewer's concrete counterexample.
- **Dynamic load balancing:** if one reviewer queue builds up while lanes finish simultaneously, route incoming reviews to an idle reviewer.
- **Automatic circuit breaker (`claude-collab/scripts/circuit-breaker.py`):** `claude-run.sh` asks it before every run and reports back after it. Exit `76` means tripped or refused; do what the printed `required_action` says instead of starting another round:
  - **`implement` first:** Round 2 brings no progress (`round2_no_progress`), closes fewer than half of the blockers and adds one in a file that already had one (`round2_same_file`), opens any new `critical`/`high` blocker in Round 2+ (`new_severe_blocker`, even when total blockers fell), or Round 3 does not converge (`round3_non_convergence`) → hand all open findings to **one** Opus `implement` run, not straight to the architect.
  - **then `architect`:** `implement` stalls twice (`implement_stall`), the scope trips again after a fix cycle, or a review returns `escalate_architecture` → clean redesign by Opus `architect`.
  - **Protected state & `shell_write_bypass`:** agent hooks protect `$COLLAB/{breakers,slices,evidence,sessions,critics,push-tokens,telemetry,.prodfp,main-broken.json,policy.json}`, `<root>/.ahoo-swarm.json`, installed `pre-push` hook, and `~/.gemini/config/{private-denylist.txt,leak-allowlist.txt}` against writes (`collab/runs/**` stays writable). Under any active guard, `PostToolUse` detects shell writes to production code (and hidden index flags) and trips blocking breaker `shell_write_bypass`, which auto-clears once every bypassed file is reverted.
  - **Findings ledger & anti-verdict-shopping:** `circuit-breaker.py` tracks every blocking finding in `findings_ledger` and every review in `review_log`. Every prior blocker must be resolved with `executed`/`traced` evidence, >= 20-char `disposition_rationale`, and (for `fixed`) changed code (`withdrawn` or downgrade to `minor` requires the originating session). Fresh-session verdict shopping on a blocked tree holds shipping (`review_disagreement`), even across branch renames.
  - **Evidence between `implement` runs & at ship time:** run declared acceptance gates as `circuit-breaker.py test --gate <id>` on the clean committed tree (required by `ship-gate.sh`; `--merged --base origin/<base>` resolves `needs_merged_tree` without moving `HEAD`), or `circuit-breaker.py test -- <cmd>` / a review to clear `implement_unverified`.
  - **`doctor`:** `wrong_model` or `tree_modified` stops every role in the whole repository until `doctor.sh` passes.
  - Never edit or delete protected `$COLLAB/` files. `circuit-breaker.py override --scope <scope> --reason "<why>" [--slice <id> | --review <sid> | --fresh | --critic <id>|missing]` is a decision of the user (`force_ask`); it waives one item per call (`--fresh` and `--critic` bind to `HEAD`'s tree/patch) and keeps round/stall counters.

## 4. Cross-Swarm Protocol (Exactly 5 Signals)

When coordinating with sibling sessions or sister coordinators, exchange only structured English messages using these 5 verbs:

| Signal | Payload & Meaning |
| :--- | :--- |
| `CLAIM <bucket> <branch> <paths>` | Announces active ownership of a hotspot bucket or subsystem. |
| `RELEASE <bucket> <branch> <merged-sha\|dropped>` | Releases a bucket lock after merge or clean pivot. |
| `CONTRACT-CHANGED <sha> <modules>` | Notifies downstream lanes that a shared contract/SPI base moved and requires rebase. |
| `RUNWAY <pr> on\|off <overlapping-files>` | Coordinates Clear-the-Runway pauses for large multi-module PRs. |
| `MAIN-BROKEN <sha> <symptom> <owner>` | Alerts all coordinators to stop retrying CI blindly while a surgical P0 unblock lands; also run `circuit-breaker.py main-broken arm --base <base> --sha <sha> --symptom "<symptom>" --owner "<owner>"` so that `ship-gate.sh` holds pushes to that base, and `circuit-breaker.py main-broken clear [--reason "<reason>"]` once the unblock PR merges. |

If a sibling coordinator reports overlap with an active unpushed branch, halt that branch immediately (keep WIP local, do not push), align ownership, and pivot the worker to a clean slice.

## 5. Recovery, KPIs & Closed-Loop Self-Iteration

- **Ground-truth recovery:** never trust stale Swarm UI errors (`hit an error`) after network drops or restarts. Run [reconcile.sh](./scripts/reconcile.sh) (section 2B shows an armed `main-broken.json`, section 2C every open or corrupt circuit breaker with the command that resolves it) and follow [references/recovery.md](./references/recovery.md).
- **Automated telemetry & forge truth sync:** `claude-run.sh`, `ship-gate.sh`, `ship.sh`, `circuit-breaker.py`, and `record-outcome.sh` auto-log every run, breaker transition (`breaker_events.jsonl`), ship event, and outcome — all stamped with `"profile"` — into repo-local `$COLLAB/telemetry/` and cross-repo `~/.gemini/config/state/ahoo-claude-swarm/`. The `SHIPPED` event of `ship.sh` holds `action` (`"create"` or `"update"`, plus `prev_sha` on update), `slice_id`, `tier`, and `profile`, and after a successful ship/update the script runs `sync-outcomes.sh <base> 30` as a best effort: a failed sync does not fail the ship. Periodically run [sync-outcomes.sh](./scripts/sync-outcomes.sh) (supports GitHub `gh` and Gitea `gt` with atomic `mkdir` locking on `synced_prs.jsonl`; excludes `action == "update"` from `first_ship_sha_matched`) to join merged PR truth, and append slice-level verdicts (especially escalations, `escaped_defect`, or `gate_escape`) via [record-outcome.sh](./scripts/record-outcome.sh) with its pre-execution `-T <tier>`.
- **Automatic attribution in `record-outcome.sh`:** when `-u`, `-m`, `-n`, or `-f` is omitted, the script fills session-deduplicated `total_claude_usd`, `wall_clock_min`, `review_rounds`, or `blockers_found` from the runs in repo-local `$COLLAB/telemetry/runs.jsonl` whose slice equals `-s`: `slice_id`, else `circuit_breaker.routing.slice_id`. Optional `-B <branch>` also counts runs on that branch for which both are empty. A session resumed across slices costs each slice only what its own runs added. A passed flag always overrides, including an explicit `0`. `blockers_confirmed` stays `0` unless `-k` is passed. Pass `-m` together with `-w`: the filled `wall_clock_min` holds no wait, and the script warns on stderr when `review_wait_min` exceeds it. Formulas: [references/kpis.md](./references/kpis.md).
- **Stratified A/B Retrospective & Canary Rollback:** run [kpi.sh](./scripts/kpi.sh) (`[--global] [--sync]`) for live session-deduplicated KPIs ([references/kpis.md](./references/kpis.md)), and run [retro.sh](./scripts/retro.sh) (`[--global] [--sync] [--strict] [--compare-versions <old> <new>]`) every 20 merged PRs / 50 sessions or immediately on any anomaly (reports the number of triggered alerts, breaker events by rule, per-role delta/session cost, per-model × role breakdown, within-TTL vs expired >1h `rereview_expired_ttl_runs`, and forge synced PR truth; pass `--refresh <base> <limit>` to `sync-outcomes.sh` once per base after upgrading to recompute historical costs). While `synced_prs.jsonl` has no rows, section 4C prints `NO_SYNCED_PRS_RECORDED` and, unless `--sync` was passed, a hint to run `retro.sh --sync`. `retro.sh --strict` prints the same report and then exits `1` if the last 20 outcomes hold an `escaped_defect` or the last 50 runs a `wrong_model` / `tree_modified`; without `--strict` it always reports only. Section 0 evaluates its escaped-defect and gate-escape alerts on the same last 20 outcomes, and its `wrong_model`, `tree_modified`, and scope alerts on the same last 50 runs; section 0B leaves out `test` events (gate runs); section 0C, printed only when there are any, lists up to 10 slices with an approved review and no recorded outcome. Follow [references/self-iteration.md](./references/self-iteration.md): replay-test proposals with `claude-collab/scripts/eval-replay.sh` + `doctor.sh`, get explicit user approval before mutating plugin files, and monitor a 10-slice canary window.

## When this skill is wrong

When a script fails on a supported host, a coordination rule conflicts with the target repository's policy, or a step here causes swarm collisions or misses an anomaly, follow the target repository's rules and say so. If the plugin `ahoo-claude-swarm` is up to date, offer to report it for the user: an issue titled `[Skill] swarm-coordination: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
