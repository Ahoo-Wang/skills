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

Each worktree has `next_actions`, a **list**: start independent non-optional items together when `doctor --live` shows
quota headroom (for **reviews only**, bounded by remaining `run_cap`; `gate` uses no `run_cap` and serializes via OS `flock`
slots), never beside `fix_findings`, `fix_gate` or `resolve_conflict` (each makes another tree). A lane reads the same list
from `cofleet.py verify --json` (`command` follows `cofleet.py`). When `run_cap` cannot fit all reviews, finish any `host`
export first (no CLI slot), start what fits, and ask again.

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

## 2. Topology and lane briefs

Assign **one worker per PR end-to-end** (branch, worktree, design/implement, gates, review, `ship`, CI triage until
`merged`). Split vertically by PR — never by phase ("code", "test", "review").

- **Stage A before Stage B:** settle open boundaries with Opus via `cofleet.py architect --mode align` (`--resume <session_id>`,
  decisions only, English verbatim; [rules](../architect-implement/SKILL.md#stage-a-settle-the-boundaries-with-opus), max 3
  rounds, never `v4`). Then freeze contracts and dispatch `next_actions` reviews (`routine`: 1 non-author; `high`: 2 families).
- **Split first (`>= 2` lanes or cross-module work):** run `cofleet.py architect --mode upfront` once to emit a frozen table of
  lanes (write-sets, hotspots, contracts, stacking). Re-split only when hotspots collide.
- **Converge before you build on an audit:** a lane whose scope rests on an audit claim that no `cofleet.py architect --mode converge`
  run has settled gets no edits, no `implement` and no `gate` slot, while claim checks and independent lanes go on
  ([rules](../architect-implement/SKILL.md#converge-several-reports---mode-converge)).

**Standard lane brief (required — fresh `/swarm` workers load no plugins or MCP servers):**

```text
Lane: <PR/task> | Base: <base-ref> | Own: <allowed_paths> | Forbidden: <hotspots>
CLI:  python3 -B -I /abs/path/to/cofleet/cli/cofleet.py
Loop: Pass `--base <base-ref>` to `verify --json` (`next_actions`), `review`, `gate`, `ship`. Run targeted tests while mending; run required repo gates (if any) on the final commit.
Escalate: @coordinator for `blind-critic`, `waive`, `ship` slot, Round 2 check-in, or blockers (switch `--base` only when coordinator confirms parent merged).
Rules: Never `git stash`, never run `waive` yourself, commit WIP on your branch, freeze worktree during `implement`/`gate`.
Done: PR `merged` (park at `shipped` until merged; handle red CI/rebases).
```

| Regime | When | How |
|---|---|---|
| **Disjoint wave** | Multiple PRs with disjoint `allowed_paths` | One lane each, all cut from `origin/<base>` in parallel. |
| **Stacked PRs** | PR B depends on PR A's unmerged contract/SPI | Start B from A's branch once A's contract compiles. Work with `--base <branch-of-A>` until A merges, then `git rebase --onto origin/<base> <old-tip-of-A> <B>`, one full verification without that `--base`, and `ship`. |
| **Local integration branch** | Lanes that only make sense together | Lanes are cut from it and reviewed with `--base <integration-branch>`. Merge finished lanes into it with a merge commit, then review, gate and `ship` the whole onto `origin/<base>`. |

- **`--base` on every call of such a lane,** or it answers for the findings and runs of what it stands on. `status` infers the
  base from each branch's last receipt (`inferred_base`); `status --base <ref>` measures all against one.
- **What a merged lane has settled is over:** its rounds do not count for the `rework_cap` of the integration branch. An open
  finding still holds it.
- **Never rebase merely because `origin/<base>` moved:** `git fetch origin`, then run `cofleet.py gate` (tests the merge in a
  temporary clone when the base moved).
- **`workspace: "share"` always** (never `workspace: "branch"` for delivery), so linked worktrees share git common state
  and repo identity. Never `git stash`, and freeze `$WT` while `implement` or a `gate` on `HEAD` runs.

## 3. Pre-dispatch claim check and hotspot buckets

1. **Check external claims:** inspect open/draft PRs (`gh pr list --state open --limit 500`), issue comments
   (`gh issue view <n> --comments`), and remote branches (`git fetch origin --prune && git branch -r`). Across
   machines, the issue claim comment is the source of truth.
2. **Check local state:** `cofleet.py status --json` lists active worktrees, locks, and changed-path overlaps.
3. **Bucket hotspots:** group high-conflict files (wiring/lifecycle hubs, shared registries/schemas, build entrypoints,
   derived catalog files) into buckets and allow **`<= 1` unmerged branch per bucket** until merged. On any overlap,
   narrow contracts, stack the PRs, or queue the second lane.
4. **Parallel by default when safe (burden of proof on serial):** start disjoint write-sets in parallel whenever quality is
   uncompromised and `doctor --live` shows headroom (no window `>= 80%` used, quota for all planned lanes). Serialize on
   hotspot overlap, unfrozen design spikes, or low quota (if quota fits only one lane, finish it to `shipped` instead of
   leaving half-finished branches).
5. **Auto-discovered gates are advisory:** where the base declares no `.cofleet.json`, discovered `auto` gates never hold
   `verify`/`ship` (no waiver needed); run targeted module tests (or explicit `gate --id <name>`) and let CI enforce the full
   suite. Propose a minimal [`.cofleet.json`](../cross-review/references/workflow.md#declare-the-gates) once only when `retro`
   flags `first_push_green_rate` / `recurring_gate_escape` or the user asks for hard local gates. Nothing else has to be set up.

## 4. Leases, channels, and resource caps

- **Post a `[run]` lease** (unaddressed, no `@`) and set `NotificationTimeoutSeconds` to the same span before every `gate`
  (renewing while `waiting for a gate slot` is printed, since queued gates are not yet in `live.runs`) and any long non-CLI
  wait (CI, manual builds): `[run] <what> until <ISO-time>` (50m `review`/`architect`, 65m `implement`, gate timeout + 5m `gate`).
- **Put these two sentences word for word into the brief of every `monitor`:**
  > Before posting `[stall]`, run `cofleet.py dashboard --json` and check `live.runs`: any lane with a `live.runs` entry in state `running`, `quiet`, `finishing`, or `waiting` — or an unexpired `[run] <what> until <ISO-time>` lease (required for gates waiting for a slot and non-CLI waits) — is `working` under every rule, "Going dormant" included, so do not ping, flag, or replace it. When a lane shows `crashed` or `stalled` in `live.runs`, or has no active run and an unclosed `[run]` lease expired without a result or renewal, post `[stall] <lane> <what>` at once.
- **Channels:** where the runtime has `#channels`, an area that several workers share gets one of its own, and its chatter stays
  there. `#main` is quiet: the 3 signals of [section 6](#6-cross-swarm-protocol-exactly-3-signals), the `ship` slot, `[stall]`.
- **Host concurrency & finish bar:** `cofleet.py gate` serializes heavy builds automatically via host-wide OS `flock` slots
  (`gate.max_concurrent`, default `3`). Model runs scale by quota headroom (`doctor --live`, `< 80%` window rule; pause on
  `rate_limited`). Never run `./gradlew --stop` while sibling lanes share the host. A lane is finished only when `verify`
  exits `0` — never trade required review or gate checks for speed.
- **Serial `ship` per base:** serialize only `cofleet.py ship` per target branch to avoid `base_moved`. `cofleet.py ship --plan`
  only previews, and needs no slot. Release the slot as soon as `shipped` is posted (do not wait for merge).
- **Overlap with an open PR:** `ship` warns and names the PRs and files. Narrow, stack, or queue first. On high risk it also
  refuses `--auto-merge` (`pr_overlap`): ship without it, and let the overlapping PRs land one after the other.
- **`kill` only after `merged`:** parked lanes cost nothing and still own red CI, rebases, and `ship --update`. **Warning:**
  `swarm kill` permanently deletes a `share`/`branch` workspace — commit and land or extract work first; never use `kill` to
  replace a worker.

## 5. Critic, disputes, and waivers

- **Keep `blind-critic` off the public board:** never spawn it as a swarm worker where it could read author reasoning or
  Claude findings. The coordinator runs:
  1. `cofleet.py review --author <family> --export-view`, which prints the directory of the snapshot.
  2. `invoke_subagent` on `blind-critic` with **only the exported absolute path** (no summary, round, or hints).
  3. Save the critic's raw JSON unchanged and run
     `cofleet.py review --import-host-report /abs/view/report.json --host-model "NAME"` (add `--host-family` if not Gemini).
- **Who approves:** a non-author family (`implement` counts as `claude`, Gemini worker needs `--author gemini`). Routine takes
  one vote (`next_actions`); `high` risk takes two (Gemini code needs Codex, not a Gemini critic).
- **After a fix:** run `cofleet.py review --author <family> --delta` by the raising family alongside what `next_actions` names
  ([closing rules](../cross-review/references/high-risk.md#findings-that-stay-open)).
- **Disputes & stop-the-line:** `minor` notes never block (keep in receipts; mention to user only if actionable; never ask for
  a waiver, dispute, or commit for one alone). Dispute wrong or out-of-scope `open_blocking` findings on the same tree
  (`review --author <family> --delta --dispute --attach rebuttal.md`; [rules](../cross-review/SKILL.md#when-a-finding-is-wrong)).
  Growing fixes from Round 2 on (`> 100` net prod lines or new parser/option table) get `redesign_required` — switch to
  `architect --mode rework` ([rules](../cross-review/SKILL.md#when-mending-does-not-end)).
- **Round 2 goes to `@coordinator` before Round 3:** on a second blocking tree, post findings and patch summaries to
  `@coordinator` and wait for the first answer that fits: a dispute (if wrong/out of scope), `architect --mode rework` (if
  real and `stop_the_line` or another [stop condition](../architect-implement/SKILL.md#rework-redesign---mode-rework) fired),
  or one more patch only when none applies (even if `next_actions` still names `fix_findings`).
- **Waivers route through `@coordinator`:** because fresh `/swarm` workers load no plugins (and thus no confirmation hook),
  lanes escalate holds to `@coordinator` with `<head_sha>` (and `--base <ref>` if set); the coordinator verifies that
  worktree and runs one combined `cofleet.py waive -C /abs/worktree --expect-head <sha> --hold ...` (plus `--base <ref>` if
  set) standalone with literal path so the plugin hook asks the user once (never ask in chat too; after a no, stop).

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
worker dies, replace the **worker** while keeping its **worktree** and branch (never `kill` an unlanded workspace); never
start two writers in one worktree.

## 8. Overrides over native `/swarm` defaults

| Topic | Rule here |
|---|---|
| Workspace | `share`, never `branch`. |
| Work split | Vertical by PR, never by role or phase. |
| Critic | Air-gapped `invoke_subagent` off-board, never a board worker. |
| Quiet worker | `working` while `dashboard --json` `live.runs` is active or `[run]` lease holds. |
| Finished worker | Parked at `shipped`; `kill` only after `merged`. |
| Shipping | Serial per target base via `cofleet.py ship`. |
| Low quota | At `>= 80%` used in any window, or when remaining quota fits only one lane: let active runs finish, drive one lane to `shipped` (nearest first), park the rest committed, and ask before switching models. |

## When this skill is wrong

When a coordination rule here conflicts with the target repository's policy or causes collisions, follow the repository's
rules and say so. If the plugin `cofleet` is up to date, offer to report it for the user: an issue titled
`[Skill] multi-lane-swarm: <the sentence, shortened>` at
https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of
their repository unless it is public. File it only when they agree.
