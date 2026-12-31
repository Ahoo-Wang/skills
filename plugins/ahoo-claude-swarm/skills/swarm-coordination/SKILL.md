---
name: swarm-coordination
description: >-
  Split, dispatch, and recover work across two or more agents or concurrent sessions using
  Antigravity /swarm. Use for /swarm campaigns, backlog clearing, one-lane-per-PR topology and
  stacked PRs, air-gapped critic dispatch, cross-coordinator handoffs, crash/network recovery,
  and collaboration KPIs. Do NOT use for single-agent local coding, invoking Claude CLI
  directly, or pushing/merging PRs.
---

# Swarm Coordination Runbook (Coordinator Only)

All board posts, worker briefs, `slice.json` contracts, and cross-coordinator signals are strictly **English**. Communicate with the user in the user's language. Keep the coordinator and every worker on `Gemini Neon (High)` (`gemini-4-neon-high`).

Shared runtime state lives in `COLLAB="$(git rev-parse --git-common-dir)/collab"` — visible to every linked worktree and impossible to commit.

## 1. Topology: One Lane per PR

**A lane is one `/swarm` worker that takes one PR from Step 0 to `merged`:** its branch, worktree, slices, `claude-run.sh` runs, gates, and ship. Split vertically, by PR, and never by phase: no "test", "review", or "fix" lane takes a PR over from another one. The coordinator splits, briefs, dispatches the critic ([section 3](#3-dual-model-review--circuit-breaker)), and recovers.

| Regime | When | How |
| :--- | :--- | :--- |
| **Single PR** | One change, or changes that touch the same files | One lane. |
| **Disjoint multi-PR wave** | Several PRs whose `allowed_paths` do not meet | One lane each, all from `origin/<base>` and all at the same time. |
| **Stacked PRs** | PR B needs a contract/SPI of PR A that has not merged | Start B's lane from A's branch as soon as that contract compiles and its design is approved. B runs `implement` and targeted `circuit-breaker.py test -- <cmd>` early (while it carries commits of A, a blocking breaker on them stops B as well). Once A has merged: `git rebase --onto origin/<base> <old tip of A> <B>`, then the **full** verification (every gate, blind review, critic) once, and ship. |

### Before Dispatch

1. **Verify unclaimed externally:** check issue comments (`gh issue view <n> --comments`), open/draft PRs (`gh pr list --state open --limit 500`), and remote branches (`git fetch origin --prune && git branch -r`). Across machines, a claim comment on the issue is the source of truth.
2. **Keep hotspots apart:** partition high-conflict files (core wiring/lifecycle hubs, shared error tables, byte-capped design docs, shared storage/compiler/build entrypoints) into buckets, and give each to at most **one** in-flight branch or held PR, until it has merged. No lock enforces a bucket, but two checks show an overlap: `slice-init` warns when `allowed_paths` meet those of an unmerged slice on another local branch (`WARNING: slice X overlaps slice Y of branch Z: ...`; the contract is written all the same), and `ship-gate.sh` step 9 holds while another open PR touches a file of yours. On the warning, narrow the paths, stack the PRs, or queue the lane; do not let both run.
3. **Install the git `pre-push` gate (once per repository, mandatory for shipping without `--local-only`):** `../claude-collab/scripts/circuit-breaker.py install-hooks [--force]`. Where `core.hooksPath` leads to committed or shared hooks (Husky, for example), also add the line that it prints (`HOOK_PATH_SHARED`) at the top of the hook there. `ship-gate.sh` proves with a trial `git push --dry-run` that git runs the gate, holds with `push_hook_missing` or `push_hook_unproven` (exit `75`) until then, and never installs the hook itself.
4. **Freeze the critic's prompt** before the first `implement` run ([section 3](#3-dual-model-review--circuit-breaker)).

### Step 0 of Every Lane

```bash
# workspace: "share"; in a stack, start from the branch below instead of origin/<base>
git fetch origin && git switch -c <branch> origin/<base>
../claude-collab/scripts/circuit-breaker.py slice-init \
  --id <slice-id> --tier T3-cross-file --allowed "src/**" --gate "unit=npm test"
```

- **`workspace: "share"` always, `workspace: "branch"` never for delivery:** a `branch` workspace has a `$GITDIR` of its own, so neither the slices and breakers nor the `pre-push` gate of this repository are there.
- **Never `git stash`:** all linked worktrees share one stash, so one lane pops the work of another. Commit on the lane's own branch.
- **Freeze `$WT`** while `implement` runs in it and while it is being verified: nobody edits, formats, rebases, or switches branches there.
- **`slice.json`** declares `{slice_id, tier, branch, base_sha, allowed_paths, forbidden_paths, test_paths, acceptance_gates}` (optional `requires_architect: true`, by `--requires-architect`). `tier` (`T1-trivial` | `T2-localized` | `T3-cross-file` | `T4-high-risk`) is assigned **before** execution. `allowed_paths` is non-empty (`["**"]` for unrestricted; for `T3`, patterns without a literal prefix print a warning). Each gate is `{id, argv}` with a lowercase id `[a-z0-9][a-z0-9._-]{0,63}` and no shell syntax (`--gate-json` when arguments need quoting); `T3`/`T4` need at least one. `$GITDIR/collab/slices/` is write-protected by hooks, so only `slice-init [--force]` creates or replaces a contract.
- Name its path in the worker's brief and pass it to `claude-run.sh implement -l <slice.json>` and `ship.sh --slice <slice.json>`. `ship-gate.sh` enforces **all** slices in force on the branch even without `--slice`: they share changed files by union, a path forbidden by one is forbidden for all, and `--slice` only adds a restriction.
- **What the contract sets in motion** ([claude-collab, section 4](../claude-collab/SKILL.md#4-circuit-breaker--complexity-routing-guard)): without one, production-grade changes in a swarm-active repository are refused (`slice_missing`), also on a renamed or new branch, because a contract stays with the branch it was written for. T4 and evidence-triggered T3 need `architect` first (`architect_routing`), T2–T4 need `implement` before production-grade edits and reviews (`tier_routing`). Only tests, docs, non-sensitive config, and `test_paths` stay editable before that, for Red-Before-Fix. `-T` alone activates no routing.
- **`test_paths`** (syntax of `allowed_paths`) names test directories that the guard does not recognize by their usual names. Patterns without a literal segment, such as `**`, are ignored, and it never exempts `sensitive_config`.
- **Tier lock:** `tier` is read live until the first real touch (a run, or an edit that the hook denies); from then on `max(declared, snapshot, live diff floor)` applies, and a missing or malformed tier ranks as T4. Raising it takes effect at once; lowering `T3`/`T4` takes a user `circuit-breaker.py override` (one stage per call on T4: first `architect_routing`, then `tier_routing`). `test_paths` are locked at first touch as well.

## 2. Leases, Monitor & Throughput

- **Every wait has a `[run]` lease.** Before a lane parks on a long command, it posts to the board, addressed to nobody:
  ```text
  [run] <what> until <ISO-time>
  ```
  The time is the limit of the run plus 5 minutes: **65 min** from now for `architect` and `implement`, **50 min** for `review` and `rereview`, and the `--timeout` of a gate plus 5 min (`circuit-breaker.py test --gate` has no limit unless you pass one). The lane starts the command in the background with `NotificationTimeoutSeconds` set to the same span, so that either its end or the timeout wakes the lane. It posts a new `[run]` line when it has to wait longer.
- **Put these two sentences word for word into the brief of every `monitor`:**
  > A lane whose latest `[run] <what> until <ISO-time>` has not expired is `working` under every rule, "Going dormant" included: do not ping, flag, or replace it. Once that time has passed without a result or a new `[run]` from the lane, post `[stall] <lane> <what>` at once.
- **Only `ship.sh` is serial.** Lanes design, implement, and verify at the same time; `ship.sh` runs for one PR at a time per base, because a base that moves rejects the ship (`base_moved`). As soon as a lane posts `shipped`, give the free slot to the next one instead of waiting for the merge.
- **`kill` a lane only after its PR is `merged`.** Until then it still owns red CI, rebases, and `ship.sh --update`.
- **Verification in parallel, on one frozen commit:** start `claude-run.sh review`, wait until `$OUT/session_id` exists, and only then start `circuit-breaker.py test --gate <id>`. The file appears once the run has passed its preflight; a gate that starts earlier can dirty the author's tree or trip a red-test breaker, and either refuses the review. The critic runs at the same time. Hand what all of them found to one `implement` run ([order of verification](./references/self-iteration.md#verification-order-for-one-change)).
- **After rework, the reviews go one after the other:** one `rereview` (same `$REVIEW_WT` path as before) beside the critic and the gates, and only when none of them has anything left against the commit, one fresh final `review` in a review tree of its own. Never review an approved tree again: when `ship-gate.sh` refuses it, follow its `Next:` line ([the few exceptions](./references/self-iteration.md#verification-order-for-one-change)).
- **Resource budgets:** cap concurrent heavy builds (Gradle/Docker) at **2–3**, concurrent `claude` CLI calls at **3–4**, and coding lanes at the number of free hotspot buckets. Never run `./gradlew --stop` while sibling lanes share the host.

**Where native `/swarm` defaults and this runbook differ, this table wins:**

| Topic | Rule here |
| :--- | :--- |
| Model of a worker | Locked to `Gemini Neon (High)`; no other model for a "simple" or "hard" worker. |
| Low quota | No automatic switch of the model: finish what runs, dispatch nothing new, and ask the user. |
| Progress for the user | `swarm_pane`, not a `narrator`. |
| Workspace | `share`, never `branch`. |
| Split of work | By PR, never by role or phase. |
| Critic | An air-gapped subagent, never a worker on the board. |
| Quiet worker | `working` until its `[run]` lease expires. |
| Finished worker | Parked at `shipped`; `kill` only after `merged`. |

## 3. Dual-Model Review & Circuit Breaker

- **Air-Gapped Blind Neon Critic Protocol.** **Never** spawn `neon-critic` on the public `/swarm` board, where it would read the author's reasoning and the findings of Opus. The coordinator runs it with `invoke_subagent` ([full protocol and checks](../claude-collab/references/review.md#air-gapped-blind-neon-critic-protocol)):
  1. **Before `implement`**, write `$CRITIC_ROOT/<slice>/PROMPT.md` from the issue and the contract alone, and post its SHA-256 on the board. It is frozen from then on. `$CRITIC_ROOT` is an absolute path outside of every worktree and of `$GITDIR`.
  2. For each reviewed commit, have `review-tree.sh` make the review tree `$RV` and a clone without the bridge to the author, in a new `$CR` (`mktemp -d "$CRITIC_ROOT/<slice>/XXXXXX"`, a name that tells no round). It fails when the clone holds a ref, a `collab` file, or a path of the author:
     ```bash
     ../claude-collab/scripts/review-tree.sh --critic-dir "$CR" "$AUTHOR_WT" origin/main "$RV"
     ```
  3. `invoke_subagent` with a **constant prompt that names paths only** (`PROMPT.md`, `tree`, where the report goes): no summary, no round, no hint.
  4. Verify that the SHA-256 of `PROMPT.md` is the posted one, and only then call `circuit-breaker.py record-critic ... --seen-tree "$(git -C "$CR/tree" rev-parse 'HEAD^{tree}')"`, which refuses the verdict (exit `64`) when that is not the tree of the author's commit.
  5. Keep Opus blind as well: every `claude-run.sh` call gets `AHOO_SWARM_DENY_READ="$CRITIC_ROOT"`.
- **Two reviewers, blind to each other:** effective tier >= `T2` needs the Opus blind review **and** the critic (`critic_missing`). An unwaived objection of a critic holds on **every** tier including T1 (`critic_disagreement`), and one on an earlier carried commit is lifted only by the **same** model.
- **Fresh final review (`fresh_review_required`):** T3+, or any rework, ships only with a fresh blind `review` (no resumed `rereview`) of the exact shipped tree/patch. An R1 fresh approval with zero blockers passes on every tier.
- **Incomplete review (`REVIEW_UNSOUND`):** an approval that left a material surface unchecked settles nothing and closes no finding. Resume the same reviewer for what is left; three in a row trip `round3_non_convergence`.
- **Merge by union, never by vote:** one reviewer's "sound" never cancels another reviewer's concrete counterexample.
- **Automatic circuit breaker (`claude-collab/scripts/circuit-breaker.py`):** exit `76` means tripped or refused; do what the printed `required_action` says instead of starting another round:
  - **`implement` first:** Round 2 without progress (`round2_no_progress`, `round2_same_file`), a new `critical`/`high` blocker in Round 2+ (`new_severe_blocker`), or no convergence in Round 3 (`round3_non_convergence`) → **one** Opus `implement` run with all open findings. A red test through `circuit-breaker.py test` after a non-test edit opens a `directive` (work goes on, `ship-gate.sh` holds), a second one a `block` (`neon_test_stall`).
  - **Then `architect`:** a repeat trip after such a fix, two stalls (`implement_stall`), 3 consecutive continuations after `timeout`/`error_max_budget_usd` (`implement_runaway`), or `escalate_architecture`.
  - **`doctor`:** `wrong_model` or `tree_modified` stops every role in the whole repository until `doctor.sh` passes.
  - **Ledger:** every blocking finding stays open until a reviewer closes it with `executed`/`traced` evidence and a >= 20-char `disposition_rationale`. Asking a fresh session about a blocked tree holds shipping (`review_disagreement`), also under another branch name.
  - **Gates:** run every declared gate as `circuit-breaker.py test --gate <id>` on the clean committed tree (`--merged --base origin/<base>` resolves `needs_merged_tree`). `test -- <cmd>` clears `implement_unverified` only and is no ship evidence; T3+ without declared gates fails (`missing_gates`).
- **Protected state:** hooks refuse writes to `$COLLAB/{breakers,slices,evidence,sessions,critics,push-tokens,telemetry,.prodfp,.tickets,main-broken.json}`, the `.git/collab-*` bridge files, the `pre-push` hook, and the leak lists, and every raw `git push` (`ship.sh` pushes). They are a guard against mistakes and no fence: they do not see production code that a shell command writes, and no lane may get around a guard that way. `circuit-breaker.py override ... [--slice <id> | --review <sid> | --fresh | --critic <id>|missing]` is a decision of the user (`force_ask`), one item per call.
- **Stop the line (yours to watch, no script enforces it):** after 4 reviewed rounds (`lineage.rounds`; `reconcile.sh` prints `STOP_THE_LINE <scope> lineage_rounds=<n>` from 3 on, one round ahead) on one change without an approval, or when fixes after the first review let a refactored file grow by more than 15% again, stop patching. The next run is an Opus `architect` run that first evaluates deleting or replacing the mechanism ([references/self-iteration.md](./references/self-iteration.md#stop-the-line)).

## 4. Cross-Swarm Protocol (Exactly 3 Signals)

Sibling sessions and sister coordinators exchange only these structured English messages:

| Signal | Payload & Meaning |
| :--- | :--- |
| `CONTRACT-CHANGED <sha> <modules>` | A shared contract/SPI base moved; downstream lanes have to rebase. |
| `RUNWAY <pr> on\|off <overlapping-files>` | Clear-the-Runway pause for a large multi-module PR. |
| `MAIN-BROKEN <sha> <symptom> <owner>` | Stop retrying CI blindly while a surgical P0 unblock lands. Also run `circuit-breaker.py main-broken arm --base <base> --sha <sha> --symptom "<symptom>" --owner "<owner>"`, so that `ship-gate.sh` holds pushes to that base, and `circuit-breaker.py main-broken clear [--reason "<reason>"]` once the unblock PR has merged. |

Who works on what needs no signal: the issue comment, the open PR, and the overlap warning of `slice-init` say it. If a sibling coordinator reports overlap with an active unpushed branch, halt that branch immediately (keep WIP committed locally, do not push), align ownership, and pivot the lane to a clean slice.

## 5. Recovery, KPIs & Closed-Loop Self-Iteration

- **Ground-truth recovery:** never trust stale Swarm UI errors (`hit an error`) after network drops or restarts. Run [reconcile.sh](./scripts/reconcile.sh) (worktrees, slices whose branch still exists, an armed `main-broken.json`, open breakers with the command that resolves each, `STOP_THE_LINE`, the last reviews, PRs, processes) and follow [references/recovery.md](./references/recovery.md).
- **Telemetry writes itself:** the scripts log every run, breaker transition, hook denial, and ship event to `$COLLAB/telemetry/` and `~/.gemini/config/state/ahoo-claude-swarm/`. [sync-outcomes.sh](./scripts/sync-outcomes.sh) joins merged PRs from GitHub (`gh`) or Gitea (`gt`) into `synced_prs.jsonl`, under an `fcntl.flock` lock that ends with the process; `ship.sh` starts it after every ship as a best effort.
- **Outcomes are yours to record:** append one verdict per slice with [record-outcome.sh](./scripts/record-outcome.sh) and its pre-execution `-T <tier>`. Omitted `-g`/`-e` stay `null` (no optimistic default), omitted `-u`/`-m`/`-n`/`-f` are filled from the runs of the slice, `-R <text>` resolves an escape, and invalid values exit `64`. Pass `-m` together with `-w`. Formulas: [references/kpis.md](./references/kpis.md).
- **Reports:** [kpi.sh](./scripts/kpi.sh) (`[--global] [--sync]`) shows live KPIs. [retro.sh](./scripts/retro.sh) (`[--global] [--sync] [--strict] [--compare-versions <old> <new>]`) is due every 20 merged PRs / 50 sessions, and at once on an anomaly: an unresolved escape, a gate that let the same failure escape twice, last-10 first-push green below 90%, `wrong_model`, `tree_modified`, a scope violation, or `rework_churn_alert` (a recent slice with `review_rounds >= 4`, which counts distinct reviewed trees and not runs, or an `implement_stall`). `--strict` exits `1` on an unresolved escape, `wrong_model`/`tree_modified`, or an unreadable ledger; churn is a warning. Section 0C lists approved slices without a recorded outcome. Cache hit and cost are informational.
- **Self-iteration:** follow [references/self-iteration.md](./references/self-iteration.md): validate proposals with `claude-collab/scripts/doctor.sh`, get explicit user approval before mutating plugin files, and watch a 10-slice canary window (`--compare-versions` needs >= 10 distinct canary slices and known first-push green of both versions).

## When this skill is wrong

When a script fails on a supported host, a coordination rule conflicts with the target repository's policy, or a step here causes swarm collisions or misses an anomaly, follow the target repository's rules and say so. If the plugin `ahoo-claude-swarm` is up to date, offer to report it for the user: an issue titled `[Skill] swarm-coordination: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
