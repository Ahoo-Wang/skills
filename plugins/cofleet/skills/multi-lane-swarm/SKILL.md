---
name: multi-lane-swarm
description: >-
  Coordinate multiple parallel PR lanes in Antigravity /swarm with native cofleet gates, air-gapped blind critics,
  and ground-truth status recovery. Use for multi-PR /swarm campaigns, backlog clearing, stacked PRs, hotspot
  partitioning, run-lease monitoring, and cross-swarm signals. Not for single-PR design or implementation (use
  architect-implement), blind code review (use cross-review), or pushing and opening a single PR (use ship-pr).
---

# Multi-lane `/swarm` coordination

All board posts, worker briefs, contracts, and cross-swarm signals are **English**. Communicate with the user in the
user's language. Resolve `../../cli/cofleet.py` to an absolute path once and run it as
`python3 -B -I /abs/path/to/cofleet/cli/cofleet.py <command>`.

## 1. The coordinator keeps no state

The coordinator schedules and does no heavy work inline: no edits, builds, tests or reviews. It asks for the next step
instead of remembering it, before every dispatch and after every `/compact`, restart or disconnect:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py status --json
```

Each worktree has `next_actions`, a **list**: start independent non-optional items together up to the host budget
(`3 - active_runs_all_repos`, via `doctor --live`) and, for **reviews only**, remaining `run_cap` (`gate` uses no `run_cap`),
never beside `fix_findings`, `fix_gate` or `resolve_conflict` (each makes another tree). A lane reads the same list from
`cofleet.py verify --json` (`command` follows `cofleet.py`). When `run_cap` cannot fit all reviews, finish any `host` export
first (no CLI slot); if `active_runs_all_repos >= 3`, wait and re-check, else start only what fits and ask again.

| `action` | Who does what |
|---|---|
| `run_review`, `run_delta`, `run_gate` | The lane runs them side by side on one frozen commit. `reviewer: host` goes [off-board](#5-critic-disputes-and-waivers). |
| `wait_active_run` | Nobody starts another one. Wait for the DONE line, or import the report of the critic. |
| `fix_findings` | The lane mends all of them in one commit, once every run on this commit has ended. While it mends it runs only the fast tests of what it touches; the full `gate` is for the final tree. |
| `fix_gate` | A gate failed on this very tree. Once every run on it has ended, the lane mends the cause in a new commit, and only then runs the gate again. |
| `resolve_conflict` | A gate could not merge the change with its target. Once every run on this commit has ended, the lane rebases onto the target or merges it. |
| `run_dispute_round` | The lane [disputes](#5-critic-disputes-and-waivers) on the same tree. With `early_stop` this comes before any patch. |
| `stop_the_line_rework` | The lane stops patching and runs `architect --mode rework`. |
| `run_architect` | A design is missing that the target wants. |
| `check_base_ref` | The lane goes to another branch than it was asked about: repeat the call with the `--base` that is named. |
| `resolve_main_broken` | Only a repair whose `gate --merged` passes may go. All others wait. |
| `inspect_worktree` | Nobody knows its state, it is dirty, or a run crashed there. Look before anything else. |
| `inspect_coverage_gap`, `inspect_corrupt_receipt` | Look at what is named, and tell the user. |
| `escalate_human` | One [`DECISION`](../architect-implement/SKILL.md#when-to-ask-the-user) to the user, once. |
| `ready_to_ship` | Ask for the `ship` slot. `verify` with exit 0 releases a change, and nothing else does. |

**Who works.** Claude Opus 5.6 at `xhigh` designs, implements what is complex, and reviews. Codex `gpt-6.3-astra` at `xhigh` reviews
where `next_actions` names it: as the second family on `high` risk, or as the lone vote for Claude's code. Gemini workers run the
failing test first, quick consumer sweeps, builds, gates, `ship`, CI and `retro`, and take docs, pure tests and single-file edits of up to 10 lines.

## 2. Topology: one lane per PR

Assign **one worker per PR end-to-end** (branch, worktree, design/implement, gates, review, `ship`, CI triage until
`merged`). Split vertically by PR — never by phase ("code", "test", "review").

**Stage A before Stage B.** No lane starts on something whose boundaries are still open:

- **Stage A, judgment:** the coordinator settles them with Opus by `cofleet.py architect --mode align`, and goes on with
  `--resume <session_id>` ([how](../architect-implement/SKILL.md#stage-a-settle-the-boundaries-with-opus)). It only translates:
  English to Opus and never Chinese or another language, the answer back into that of the user, and nothing added, softened or
  summed up on either way. Opus reads the repository without Bash; output of `git log` goes along with `--attach`.
- **Only decisions go into that session,** never `[run]` leases, polling of CI or routine `ship` slots.
- **Stage B, execution:** with frozen boundaries, `architect --mode upfront` or `contract.json`, then the lanes, and the blind
  reviews that `next_actions` names: one non-author family on `routine` risk, two families on `high`.
- **A design has at most three rounds, and never a `v4`**
  ([rules](../architect-implement/SKILL.md#at-most-three-rounds-for-one-design)). What is disputed then goes to the user with the raw
  arguments of all three models. When it blocks, only the lanes that depend on it pause; else they start at once.

**Split first, for two or more lanes or work across modules:** run `cofleet.py architect --mode upfront` once and have it emit a
table of lanes: files that each lane writes, hotspots, frozen contracts, and what stacks on what. Freeze that table and
dispatch from it. Split anew only when hotspots collide.

| Regime | When | How |
|---|---|---|
| **Single PR** | One change, or overlapping files | One lane. |
| **Disjoint wave** | Multiple PRs with disjoint `allowed_paths` | One lane each, all cut from `origin/<base>` in parallel. |
| **Stacked PRs** | PR B depends on PR A's unmerged contract/SPI | Start B from A's branch once A's contract compiles. Work with `--base <branch-of-A>` until A merges, then `git rebase --onto origin/<base> <old-tip-of-A> <B>`, one full verification without that `--base`, and `ship`. |
| **Local integration branch** | Lanes that only make sense together | Lanes are cut from it and reviewed with `--base <integration-branch>`. Merge finished lanes into it with a merge commit, then review, gate and `ship` the whole onto `origin/<base>`. |

- **`--base` on every call of such a lane,** or it answers for the findings and runs of what it stands on. `status` finds the
  base by itself from the last receipt of each branch (`inferred_base`); `status --base <ref>` measures all against one.
- **What a merged lane has settled is over:** its rounds do not count for the `rework_cap` of the integration branch. A finding
  that is still open comes along and holds it.
- **Never rebase merely because `origin/<base>` moved:** `git fetch origin`, then run `cofleet.py gate`. It runs every gate
  that is missing, and once the base has moved it tests the merge in an isolated temporary clone.
- **`workspace: "share"` always** (never `workspace: "branch"` for delivery), so linked worktrees share git common state
  and repo identity.
- **Never `git stash`:** linked worktrees share one stash. Commit WIP on the lane's own branch.
- **Freeze `$WT`** while `implement` or a `gate` on `HEAD` runs in it: no edits, formatters, rebases, or checkouts.

## 3. Pre-dispatch claim check and hotspot buckets

1. **Check external claims:** inspect open/draft PRs (`gh pr list --state open --limit 500`), issue comments
   (`gh issue view <n> --comments`), and remote branches (`git fetch origin --prune && git branch -r`). Across
   machines, the issue claim comment is the source of truth.
2. **Check local state:** `cofleet.py status --json` lists active worktrees, locks, and changed-path overlaps.
3. **Bucket hotspots:** group high-conflict files (wiring/lifecycle hubs, shared registries/schemas, build entrypoints,
   derived catalog files) into buckets and allow **`<= 1` unmerged branch per bucket** until merged. On any overlap,
   narrow contracts, stack the PRs, or queue the second lane.
4. **Parallel by default when safe (burden of proof on serial):** start disjoint write-sets in parallel up to the remaining
   host slots (`3 - active_runs_all_repos`) whenever quality is uncompromised and `doctor --live` shows headroom (no window
   `>= 80%` used, quota for all planned lanes). Serialize on hotspot overlap, unfrozen design spikes, full host slots, or
   low quota (if quota fits only one lane, finish it to `shipped` instead of leaving half-finished branches).
5. **Use discovered gates silently:** where the base declares no `.cofleet.json`, the CLI takes the usual test command of the
   base (`auto`). Run with that silently—do not ask or propose [`.cofleet.json`](../cross-review/references/workflow.md#declare-the-gates)
   upfront. Propose `.cofleet.json` only when `verify` hits `no_base_gates` or the user asks to customize or split gates. Nothing
   else has to be set up.

## 4. Leases, channels, and resource caps

- **Post a `[run]` lease** (unaddressed, no `@`) before every long background command:

```text
[run] <what> until <ISO-time>
```

  Set both the lease and `NotificationTimeoutSeconds` to: **50m** for `review` / `architect`, **65m** for `implement`,
  and **gate timeout + 5m** for `gate`. Post a fresh `[run]` line before extending a wait.
- **Put these two sentences word for word into the brief of every `monitor`:**
  > A lane whose latest `[run] <what> until <ISO-time>` has not expired is `working` under every rule, "Going dormant" included: do not ping, flag, or replace it. Once that time has passed without a result or a new `[run]` from the lane, post `[stall] <lane> <what>` at once.
- **Channels:** where the runtime has `#channels`, an area that several workers share gets one of its own, and its chatter stays
  there. `#main` is quiet: the 3 signals of [section 6](#6-cross-swarm-protocol-exactly-3-signals), the `ship` slot, `[stall]`.
- **Resource caps & finish bar:** cap concurrent heavy builds (Gradle/Docker/full test suites) at **2–3**, and concurrent
  CLI runs (`review`/`architect`/`implement`/`gate`) at **3** (`active_runs_all_repos`, matching `retro --strict`'s
  `global_active_runs >= 4` alert). Check `doctor --live` before fanning out. Never run `./gradlew --stop` while sibling
  lanes share the host. A lane is finished only when `verify` exits `0` — never trade required review or gate checks for speed.
- **Serial `ship` per base:** serialize only `cofleet.py ship` per target branch to avoid `base_moved`. `cofleet.py ship --plan`
  only previews, and needs no slot. Release the slot as soon as `shipped` is posted (do not wait for merge).
- **Overlap with an open PR:** `ship` warns and names the PRs and files. Narrow, stack, or queue first. On high risk it also
  refuses `--auto-merge` (`pr_overlap`): ship without it, and let the overlapping PRs land one after the other.
- **`kill` only after `merged`:** parked lanes cost nothing and still own red CI, rebases, and `ship --update`.

## 5. Critic, disputes, and waivers

- **Keep `blind-critic` off the public board:** never spawn it as a swarm worker where it could read author reasoning or
  Claude findings. The coordinator runs:
  1. `cofleet.py review --author <family> --export-view`, which prints the directory of the snapshot.
  2. `invoke_subagent` on `blind-critic` with **only the exported absolute path** (no summary, round, or hints).
  3. Save the critic's raw JSON unchanged and run
     `cofleet.py review --import-host-report /abs/view/report.json --host-model "NAME"`. Name the model that the critic really
     ran on, and add its `--host-family` when that is not Gemini; without either flag the import is refused.
- **Who approves:** a family that wrote no part of the change. What `implement` wrote counts as `claude`, and what a Gemini
  worker wrote needs `--author gemini`. A routine change takes one such vote, by whom `next_actions` names. Only when a second
  vote is needed (`high` risk) does code by Gemini require Codex as the second family, not a critic on Gemini.
- **After a fix:** `cofleet.py review --author <family> --delta` by the family that raised the finding, and beside it what else
  `next_actions` names ([who closes what](../cross-review/references/high-risk.md#findings-that-stay-open)).
- **Stop early at the edge of the scope:** an `out_of_contract` `minor` finding is already exempt (report honestly, never
  dispute). Only when a reviewer **blocks** (`open_blocking`) with something wrong or `out_of_contract`, do not patch for it:
  run one round of `cofleet.py review --author <family> --delta --dispute --attach rebuttal.md` on the same tree (passing the
  same `--task`/`--contract` if the review had one), by the family that raised it and one other
  ([rules](../cross-review/SKILL.md#when-a-finding-is-wrong)). It spares three rounds of patches.
- **Growing fixes:** from the second round on, a fix of more than 100 net production lines, or with a new parser or table of
  options, is `redesign_required`. Stop that lane and take `architect --mode rework`, not a third patch.
- **Round 2 goes to `@coordinator`, always before Round 3:** when a second state of the lane has findings that block, the lane
  posts them to `@coordinator` with what each patch has changed, and patches no further until it has an answer, the first that
  fits: a dispute, when the finding is wrong or out of scope; `architect --mode rework`, when the defect is real and
  `stop_the_line` or another [reason to stop](../architect-implement/SKILL.md#rework-redesign---mode-rework) has fired; one more
  patch, only when none has. The CLI does not enforce this, and `next_actions` may still name `fix_findings`.
- **Waivers across lanes:** each lane runs its own `cofleet.py waive`, alone in one command with every word written out, from
  its worktree or with `-C /abs/worktree`. Antigravity asks the user before it begins, and that one answer counts: do not ask
  in the chat as well. After a no, no lane runs that command in any other way.

## 6. Cross-swarm protocol (exactly 3 signals)

| Signal | Meaning and action |
|---|---|
| `CONTRACT-CHANGED <sha> <modules>` | A shared contract/SPI moved; downstream stacked lanes must rebase. |
| `RUNWAY <pr> on\|off <overlapping-files>` | Clear-the-Runway pause for a large multi-module PR. |
| `MAIN-BROKEN <sha> <symptom> <owner>` | Stop retrying CI blindly; arm with `cofleet.py main-broken arm --reason "<symptom>"`, land the repair once its `cofleet.py gate --merged` passes (no waiver needed), then `cofleet.py main-broken clear --reason "<fix>"`. |

If a sibling coordinator reports overlap with an active unpushed branch, halt that branch immediately (keep WIP
committed locally, do not push), align ownership, and pivot the lane to a disjoint slice.

## 7. Ground-truth recovery

Never trust stale Swarm UI errors (`hit an error`) after disconnects or restarts: `status` is offline and read-only, and goes
by receipts, locks and git. Missing or bare worktrees report `holds: null` (`holds=unknown`), and one with an `error` (also
under `uncompared`) was not evaluated: treat none of these as clean or free of overlaps. Idle `wt-*` locks are no crash. When a
worker dies, replace the **worker** while keeping its **worktree** and branch; never start two writers in one worktree.

## 8. Overrides over native `/swarm` defaults

| Topic | Rule here |
|---|---|
| Workspace | `share`, never `branch`. |
| Work split | Vertical by PR, never by role or phase. |
| Critic | Air-gapped `invoke_subagent` off-board, never a board worker. |
| Quiet worker | `working` until its `[run]` lease expires. |
| Finished worker | Parked at `shipped`; `kill` only after `merged`. |
| Shipping | Serial per target base via `cofleet.py ship`. |
| Low quota | At `>= 80%` used in any window, or when remaining quota fits only one lane: let active runs finish, drive one lane to `shipped` (nearest first), park the rest committed, and ask before switching models. |

## When this skill is wrong

When a coordination rule here conflicts with the target repository's policy or causes collisions, follow the repository's
rules and say so. If the plugin `cofleet` is up to date, offer to report it for the user: an issue titled
`[Skill] multi-lane-swarm: <the sentence, shortened>` at
https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of
their repository unless it is public. File it only when they agree.
