---
name: multi-lane-swarm
description: >-
  Coordinate multiple parallel PR lanes in Antigravity /swarm with native ahoo-swarm gates, air-gapped blind critics,
  and ground-truth status recovery. Use for multi-PR /swarm campaigns, backlog clearing, stacked PRs, hotspot
  partitioning, run-lease monitoring, and cross-swarm signals. Not for single-PR design or implementation (use
  architect-implement), blind code review (use cross-review), or pushing and opening a single PR (use ship-pr).
---

# Multi-lane `/swarm` coordination

All board posts, worker briefs, contracts, and cross-swarm signals are **English**. Communicate with the user in the
user's language. Resolve `../../cli/swarm.py` to an absolute path once and run it as
`python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py <command>`.

## 1. Topology: one lane per PR

Assign **one worker per PR end-to-end** (branch, worktree, design/implement, gates, review, `ship`, CI triage until
`merged`). Split vertically by PR — never by phase ("code", "test", "review").

| Regime | When | How |
|---|---|---|
| **Single PR** | One change, or overlapping files | One lane. |
| **Disjoint wave** | Multiple PRs with disjoint `allowed_paths` | One lane each, all cut from `origin/<base>` in parallel. |
| **Stacked PRs** | PR B depends on PR A's unmerged contract/SPI | Start B from A's branch once A's contract compiles and upfront design is approved. Run `implement` and targeted local checks early. After A merges, `git rebase --onto origin/<base> <old-tip-of-A> <B>`, then run one full verification (`review`, critic, `gate`) and `ship`. |

- **Never rebase merely because `origin/<base>` moved:** `git fetch origin`, then run `swarm.py gate`. It runs every gate
  that is missing, and once the base has moved it tests the merge in an isolated temporary clone.
- **`workspace: "share"` always** (never `workspace: "branch"` for delivery), so linked worktrees share git common state
  and repo identity.
- **Never `git stash`:** linked worktrees share one stash. Commit WIP on the lane's own branch.
- **Freeze `$WT`** while `implement` or a `gate` on `HEAD` runs in it: no edits, formatters, rebases, or checkouts.

## 2. Pre-dispatch claim check and hotspot buckets

Before dispatching any lane:

1. **Check external claims:** inspect open/draft PRs (`gh pr list --state open --limit 500`), issue comments
   (`gh issue view <n> --comments`), and remote branches (`git fetch origin --prune && git branch -r`). Across
   machines, the issue claim comment is the source of truth.
2. **Check local state:** run `swarm.py status --json` to inspect active worktrees, locks, and changed-path overlaps.
3. **Bucket hotspots:** group high-conflict files (wiring/lifecycle hubs, shared registries/schemas, build entrypoints,
   derived catalog files) into buckets and allow **`<= 1` unmerged branch per bucket** until merged. On any overlap,
   narrow contracts, stack the PRs, or queue the second lane.
4. **Parallel by default (burden of proof on serial):** start disjoint write-sets in parallel — frozen contracts,
   merge-order preferences, or target-branch gate dependencies do **not** block parallel coding; serialize lanes only
   on real hotspot overlap or unfrozen design spikes.
5. **Settle gates and consent once per repository:** when the base declares no gate, show the user an entry for
   [`repos.json`](../cross-review/references/workflow.md#gates-of-this-computer) (local gates, or `ci_only`), and never
   write it without their yes. Trust in the main repository
   ([`trusted_repo_roots`](../cross-review/references/backends.md#repositories-that-are-trusted), also as `/work/**`)
   covers the linked worktrees of all lanes for Claude. Codex needs a consent or an exact path of its own.

## 3. Leases, monitor, and resource caps

- **Post a `[run]` lease** (unaddressed, no `@`) before every long background command:

```text
[run] <what> until <ISO-time>
```

  Set both the lease and `NotificationTimeoutSeconds` to: **50m** for `review` / `architect`, **65m** for `implement`,
  and **gate timeout + 5m** for `gate`. Post a fresh `[run]` line before extending a wait.
- **Put these two sentences word for word into the brief of every `monitor`:**
  > A lane whose latest `[run] <what> until <ISO-time>` has not expired is `working` under every rule, "Going dormant" included: do not ping, flag, or replace it. Once that time has passed without a result or a new `[run]` from the lane, post `[stall] <lane> <what>` at once.
- **Resource caps:** cap concurrent heavy builds (Gradle/Docker/full test suites) at **2–3**, and concurrent CLI runs
  (`review`/`architect`/`implement`/`gate`) at **3** (matching `retro --strict`'s `global_active_runs >= 4` alert). Never run
  `./gradlew --stop` while sibling lanes share the host.
- **Serial `ship` per base:** lanes design, implement, and verify in parallel; serialize only `swarm.py ship` per target
  branch to avoid `base_moved`. It is one command that checks, pushes, and opens or reuses the PR; `swarm.py ship --plan`
  only previews, and needs no slot. Release the slot as soon as `shipped` is posted (do not wait for merge).
- **Overlap with an open PR on high risk (`pr_overlap`):** narrow, stack, or queue first. Only the user waives it, for PRs
  that they have seen: `swarm.py ship --waive-overlap '<reason>' --overlap-pr <PR>`, with `--waive-overlap` before
  `--title` and `--body`.
- **`kill` only after `merged`:** parked lanes cost nothing and still own red CI, rebases, and `ship --update`.

## 4. Air-gapped critic, parallel verify, and confirmation tickets

- **Keep `blind-critic` off the public board:** never spawn it as a swarm worker where it could read author reasoning or
  Claude findings. The coordinator runs:
  1. `swarm.py review --author <family> --export-view`, which prints the directory of the snapshot.
  2. `invoke_subagent` on `blind-critic` with **only the exported absolute path** (no summary, round, or hints).
  3. Save the critic's raw JSON unchanged and run
     `swarm.py review --import-host-report /abs/view/report.json --host-model "NAME"`. Name the model that the critic really
     ran on, and add its `--host-family` when that is not Gemini; without either flag the import is refused. The token in
     the report finds the export, so reports of several lanes cannot be mixed up.
- **Parallel verification on one frozen commit:** run CLI `review`, `gate`, and the air-gapped `blind-critic`
  simultaneously. Merge findings by union before committing any fix.
- **After a fix:** run `swarm.py review --author <family> --delta` alongside a fresh `blind-critic` or
  `--backend codex --delta`. On high risk clean CLI delta runs can settle Claude's first vote, Codex's second vote, or
  both together up to 400 changed production or risk-ruled lines per family
  ([conditions](../cross-review/references/high-risk.md#when-a-delta-run-is-enough)); on routine risk run the blind
  `review` too. `medium` findings that are only `suspected` are advice, and do not hold a lane.
- **Confirmation tickets across lanes:** the user's yes to `waive`, `consent`, `migrate --apply` or
  `ship --waive-overlap` lasts one hour, and **any other `run_command` on this computer, from any lane or agent, drops
  every pending confirmation**. A refused or abandoned prompt leaves its ticket until then too: after a no, no lane may
  run that command in any other way. Run a confirmed command alone: hold the commands of all lanes until it has ended,
  and never have two confirmations open at once. On `confirmation_required`, ask the user again.

## 5. Cross-swarm protocol (exactly 3 signals)

Exchange only these structured English signals with sibling coordinators or sessions:

| Signal | Meaning and action |
|---|---|
| `CONTRACT-CHANGED <sha> <modules>` | A shared contract/SPI moved; downstream stacked lanes must rebase. |
| `RUNWAY <pr> on\|off <overlapping-files>` | Clear-the-Runway pause for a large multi-module PR. |
| `MAIN-BROKEN <sha> <symptom> <owner>` | Stop retrying CI blindly; arm with `swarm.py main-broken arm --reason "<symptom>"`, land the unblock PR (user waives `main_broken`), then `swarm.py main-broken clear --reason "<fix>"`. |

If a sibling coordinator reports overlap with an active unpushed branch, halt that branch immediately (keep WIP
committed locally, do not push), align ownership, and pivot the lane to a disjoint slice.

## 6. Ground-truth recovery

Never trust stale Swarm UI errors (`hit an error`) after disconnects or restarts. Reconcile from local state first:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py status --json
```

`status` is offline and read-only: it reports every linked worktree (branch, dirty state, ahead count), active/idle/stale
locks (idle `wt-*` worktree locks are kept reusable and not stale), armed `main-broken` targets, per-worktree `verify`
holds and blocking rounds (`n/4`), unmerged local `shipped` PRs, and pairwise changed-path overlaps. Missing or bare
worktrees report `holds: null` (`holds=unknown`), and a worktree with an `error` (`error=<code>`, also listed under
`uncompared`) was not evaluated: treat none of these as clean or free of overlaps until mended. When a worker dies, replace
the **worker** while keeping its **worktree** and branch; never start two writers in one worktree.

## 7. Overrides over native `/swarm` defaults

| Topic | Rule here |
|---|---|
| Workspace | `share`, never `branch`. |
| Work split | Vertical by PR, never by role or phase. |
| Critic | Air-gapped `invoke_subagent` off-board, never a board worker. |
| Quiet worker | `working` until its `[run]` lease expires. |
| Finished worker | Parked at `shipped`; `kill` only after `merged`. |
| Shipping | Serial per target base via `swarm.py ship`. |
| Low quota | Finish active runs, dispatch nothing new, and ask the user before switching models. |

## When this skill is wrong

When a coordination rule here conflicts with the target repository's policy or causes collisions, follow the repository's
rules and say so. If the plugin `ahoo-swarm` is up to date, offer to report it for the user: an issue titled
`[Skill] multi-lane-swarm: <the sentence, shortened>` at
https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of
their repository unless it is public. File it only when they agree.
