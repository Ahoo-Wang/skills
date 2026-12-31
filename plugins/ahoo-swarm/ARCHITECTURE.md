# ahoo-swarm Architecture & Native Antigravity `/swarm` Synergy

`ahoo-swarm` adds multi-model quality control and safe delivery on top of Antigravity's native `/swarm` runtime.
**Quality targets (not guarantees):** `escaped_defect = 0` and `first_push_green >= 95%` (current `retro --strict` operational alert fires at `< 80%` for `n >= 5`; escape tracking relies on recorded outcomes).

> **Capability status tags:**
> Every unmarked plugin claim below is **live on `main`** today (implemented in `cli/ahoo_swarm/` or documented in `skills/`).
> - **`[Host runtime]`**: Capabilities provided by the Antigravity host platform (`/swarm`, `/automation`, `swarm_pane`, `read_board`, channels, `swarm_wait`, etc.) rather than this plugin's code; availability and defaults depend on the host version and are not enforced by this repository.
> - **`[Planned: PR 3]`**: **Not yet on `main`** — planned v2 convergence controls tracked in `https://github.com/Ahoo-Wang/skills`.
> - **`[Manual convention]`**: Operating discipline followed by agents or coordinators today; not enforced by the CLI.

## 1. Three-Layer Single-Responsibility Boundary

| Layer | Owner | Responsibilities |
| :--- | :--- | :--- |
| **Native Antigravity `/swarm` Runtime** | Antigravity platform | Lightweight Coordinator (`[Manual convention]`: never does heavy inline technical work; quiet `#main` discipline); `[Host runtime]` `swarm` lifecycle (`title`/`add`/`status`/`models`/`model`/`kill`), `workspace: "share"` linked worktrees, `@mention` wakeups + `#seq` references, `swarm_wait` zero-token parking, conditional `#channels`, `fork`, worker-spawned helpers, `swarm_monitor`, `swarm_pane` (`plan.json`), and `open_board`. `workspace: "share"`, vertical 1-PR lanes, and `monitor` honoring `[run] until` leases are **plugin brief rules** (`skills/multi-lane-swarm/SKILL.md`), not native defaults. |
| **`ahoo-swarm` Plugin (`cli/swarm.py`)** | This plugin | Pure Python 3.9 stdlib CLI & shared immutable v1 ledger (`~/.local/state/ahoo-swarm/`, zero `.git/hooks` mutation: `ship` only reads the pre-push hook that git would run, also by `core.hooksPath`, and stops with `legacy_hook_active` while that is the gate of `ahoo-claude-swarm`; frozen v1 schemas): blind `.git`-free snapshots, read-only tool isolation, pre-disclosure snapshot secret scan, contract-scoped `implement`, `gate --merged`, union of blocking findings, `coverage_gap` holds, `rework_cap` (4 distinct commit trees with blocking findings, raisable via user `waive`), offline `status --json`, silent pre-push leak/private-data/AI-attribution scan (`scan`), `merge-tree` conflict check, open-PR overlap check, and compare-and-swap push (every `ship` push uses an exact `--force-with-lease` CAS and is fast-forward only by default; `--force-rewrite` permits history rewrites while CLI checks remote state, unseen commits, and `--plan` / `--expect-plan <digest>` expiry — showing dropped fetched commits to the user for approval before passing `--expect-plan` is a `[Manual convention]` per `skills/ship-pr/SKILL.md`). Approvals come from a family that wrote no part of the change (`implement` counts as `claude`; authors stand in only when nobody else can be asked), a serious finding is closed by its own family or two others and never by an unsound run (`REVIEW_UNSOUND`). `ship` ends with a best-effort `outcome sync` of at most 15s, and `retro` alerts on unresolved escaped defects of any age, on a recurring gate escape (`>= 2` of the last 20 merged PRs), and gives a canary verdict from 10 merged PRs per version, with a known `first_push_green` for at least 5 of them. **`[Planned: PR 3]`**: same-tree dispute round, autonomous rework lift, and list-valued `next_action` projection. |
| **Installed Agent CLIs** | `claude` CLI, `codex` CLI, Antigravity | Authentication, subscription/API billing, endpoint/proxy routing, OS sandboxing, and repository access. The plugin asks for no setup and no consent: `~/.config/ahoo-swarm/config.json` is optional and only changes defaults, and a historical `consent revoke` receipt is still honored (`skills/cross-review/references/backends.md`). The host runtime governs the file access of `invoke_subagent` for the `blind-critic` (`--export-view` / `--import-host-report`), while snapshot secret scanning and `self_report` evidence remain plugin-owned. Note on Codex `read_boundary: machine`: Codex's read-only sandbox can read files outside the snapshot; the plugin's pre-disclosure secret scan covers **only the exported snapshot** (not arbitrary external files on the computer), while post-run output scanning runs before writing receipts. Machine and repository access control is delegated to the installed CLI's own sandbox, while snapshot and output scanning remain plugin-owned; `backends.codex.enabled: false` keeps Codex out. |

## 2. Three-Model Joint Team Roles

CLI defaults leave `model` unset (`None`). Because Claude runs are launched in isolated mode (`--safe-mode` / `--restricted` for `review` and `architect`, `--safe-mode --setting-sources ""` for `implement`, with `ANTHROPIC_MODEL` dropped by `child_env`), an unset `model` makes Claude Code pick its own built-in default rather than `~/.claude/settings.json` or `ANTHROPIC_MODEL`, whereas Codex uses its configured/backend default. To enforce a specific stack, pin `model` and `effort` in `~/.config/ahoo-swarm/config.json` or via `--model` / `--effort`. To verify what executed: receipts record `observed_model` and `observed_effort` for every run (`architect`, `implement`, `review`), whereas `verify` notes show only `observed_model` for review votes, and a `null` `observed_effort` means the backend omitted effort telemetry (unknown). `doctor --live` checks CLI version, auth, Claude quota percentages, Codex's available model list, and Codex's quota per window, labelled by the length of each window (`5h`, `7d`; one alone on `prolite`) — not the effective model. An alias such as `opus` also matches a gateway name such as `anthropic/claude-opus-5-6`. Recommended powerhouse stack (`[Manual convention]`):

- **Core Powerhouse — Claude Opus 5.6 (`xhigh`) + Codex (`gpt-6.3-astra xhigh`):**
  - **Claude Opus 5.6 `xhigh`**: Blank-slate upfront architecture (`architect --mode upfront`, producing invariants/constraints, module boundaries & contracts, 2-3 alternatives with flip conditions, Write-Set DAG slices, and Red-Before-Fix verification matrix), contract-scoped core implementation (`implement`, no Bash / never running heavy test suites), deep semantic blind review (`tool_exact`), and Stop-the-Line root-cause redesign (`architect --mode rework`).
  - **Codex `gpt-6.3-astra xhigh`**: Strictly **review-only** (`review --backend codex`, `shell_heuristic`, never authors code), serving as the primary non-author second-family reviewer for concurrency, state-machine, boundary, and contract defects. **`[Planned: PR 3]`**: independent cross-check in same-tree dispute rounds.
- **Orchestration, Complexity Routing, Empirical Execution & Blind Fallback — Gemini Neon High (Host):**
  - **Coordinator (`[Host runtime]` active `/swarm`)**: Stateless scheduler (`[Manual convention]`: never edits code or runs builds/tests inline); dispatches vertical lanes (`workspace: "share"`), manages serial `ship` slots per target base, and stays responsive to the user.
  - **Lane Worker (Gemini)**: Owns empirical execution inside its worktree — Red-Before-Fix failing tests, quick cross-module consumer grep sweep, all local/merged `gate` runs, `ship`, CI triage, and `outcome`/`retro`. First check skill/rule design triggers (`rules/delivery-principles.md` and `skills/architect-implement/SKILL.md`): any change touching concurrency, locking, state machines, security/auth, cross-module boundaries, public contracts, or real design trade-offs requires upfront design regardless of line count. For target-branch `require_architect_for` (`paths`, `min_modules`, `new_module`), `verify` exempts non-production changes (docs or pure tests) and any **single non-binary file** with `<= 10` total changed lines (`added + deleted <= 10`). For `implement`, pure non-production contracts are exempt, mixed contracts match all `allowed_paths` against `require_architect_for.paths` regardless of size, and pre-check without `--design` inspects the default target branch (so non-default targets should link their design explicitly; see `skills/architect-implement/SKILL.md`). Only when neither the judgment triggers nor `require_architect_for` requires design may a design-exempt simple change skip `architect`/`implement` in single-agent mode or inside a dedicated worker, **never** skipping non-author blind review (and risk-ruled paths like `SKILL.md`, hooks, or workflows remain `high` risk).
  - **Air-Gapped `blind-critic` (`agents/blind-critic.md`, `model: inherit`, `self_report`)**: Invoked strictly **off-board** via `invoke_subagent` with `review --export-view` snapshot path only and imported via `review --import-host-report`. Blind fallback for the second vote when Codex is unavailable (or optional 3rd blind perspective; findings are compared only after import). When Gemini authored code (`--author gemini`), Codex has to be the second family: a critic on Gemini counts there only when no other family can be asked, and `verify` then notes `independence: session_only`.

## 3. End-to-End Native `/swarm` × `ahoo-swarm` Topology

```mermaid
flowchart TD
    USER["User (talks only to Coordinator · design choices, waivers, or [Planned: PR 3] 3-party impasse)"]

    subgraph NATIVE["Antigravity Native /swarm Runtime [Host runtime]"]
        COORD["Coordinator (Gemini · stateless scheduler · [Manual convention] no heavy inline work)"]
        UI["swarm_pane (plan.json display only) + open_board [Host runtime]"]
        MON["swarm_monitor (injected [run] until lease brief · pings peer or @coordinator [stall])"]
        MAIN["#main or single shared board (3 cross-swarm signals · [run]/[stall] · shipped / serial ship slot)"]

        COORD --> UI
        COORD <--> MAIN
        MON <--> MAIN
    end
    USER <--> COORD

    subgraph OFFBOARD["Off-Board Air-Gapped Zone (NEVER joins /swarm board or channels)"]
        BC["invoke_subagent (agents/blind-critic.md · self_report fallback/3rd blind view)"]
    end
    COORD -.->|"review --export-view (path only)"| BC

    subgraph LANES["Parallel Vertical PR Lanes (workspace: share · 1 worker owns its PR end-to-end to merged)"]
        LANE_STD["Standard PR Lanes (Lane-A, Lane-B, ... · disjoint hotspots or stacked · optional helpers/fork · sibling-safe confirmations: the hook asks and touches no file)"]
        LANE_SIMPLE["Design-Exempt Simple Lane (no design triggers: non-prod docs/tests or single non-binary file <= 10 lines · skips architect/implement only)"]
    end

    COORD -->|"1 lane per PR (Opus upfront split table for >=2 lanes)"| LANE_STD
    COORD -->|"design-exempt simple task (no design triggers)"| LANE_SIMPLE

    subgraph PLUGIN["ahoo-swarm Core (cli/swarm.py · zero .git/hooks mutation · shared v1 ledger)"]
        OPUS["Claude (architect · contract implement · blind/delta review tool_exact · rework)"]
        CODEX["Codex (review-only non-author blind/delta review · shell_heuristic)"]
        GATE["Empirical Gates (Red-Before-Fix · quick consumer sweep · swarm.py gate / --merged)"]
        CONV["Verify & Convergence (union of blockers · prior_dispositions via --delta · coverage_gap · non-author votes · unsound runs close nothing serious · rework_cap 4 blocking trees · [Planned: PR 3] same-tree dispute)"]
        SHIP["Serial per target base: swarm.py ship (silent leak/attribution scan · merge-tree · overlap check · exact CAS push · best-effort outcome sync <= 15s)"]
    end

    LANE_STD <-->|"architect / implement / review (--delta when recheckable findings or eligible high-risk delta vote exist) (<=3 CLI runs/host)"| OPUS
    LANE_STD <-->|"review --backend codex (--delta when recheckable findings or eligible high-risk delta vote exist) (<=3 CLI runs/host)"| CODEX
    LANE_STD <-->|"gate"| GATE
    LANE_SIMPLE -->|"blind review (--delta when recheckable findings or eligible high-risk delta vote exist) + gate"| CONV

    OPUS --> CONV
    CODEX --> CONV
    GATE --> CONV
    BC -.->|"review --import-host-report (merged by union)"| CONV

    CONV -->|"review blockers -> originating lane fixes once -> review --delta + required blind/qualifying delta votes (2 families on high risk) + gate; gate-only failure -> fix -> required blind review(s) (or eligible high-risk delta) + gate"| LANE_STD
    CONV -->|"review blockers -> originating simple lane fixes -> review --delta + required blind/qualifying delta votes (2 families on high risk) + gate; gate-only failure -> fix -> required blind review(s) (or eligible high-risk delta) + gate"| LANE_SIMPLE
    CONV -->|"redesign_required (immediately) or stop_the_line / rework_cap -> human or agent runs architect --mode rework"| OPUS
    CONV -->|"design choice (incl. rework options) / waiver / unfixable redline / [Planned: PR 3] 3-party impasse"| COORD
    CONV -->|"verify exit 0 -> request #main serial ship slot"| SHIP
    SHIP -->|"shipped: release target-base slot; originating lane owns CI, rebase & ship --update until merged"| LANE_STD
    SHIP -->|"shipped: release target-base slot; originating simple lane owns CI, rebase & ship --update until merged"| LANE_SIMPLE

    AUTO["Optional user-enabled /automation offline patrol [Host runtime] (fresh session · status --redact --json · retro --strict --json; note --sync writes receipts)"]
    PLUGIN -.->|"read-only telemetry & outcomes"| AUTO
```

## 4. Stateless Coordinator Anti-Drift Controls

To prevent coordination drift across long multi-lane `/swarm` campaigns and context compactions:

1. **Opus upfront multi-lane slicing (`[Manual convention]` trigger, live CLI command):** Whenever work spans `>= 2` parallel lanes or cross-module refactors, run read-only `swarm.py architect --mode upfront --prompt design-question.md` first so Claude produces a Write-Set DAG table (per-lane paths, disjoint hotspots, stacking order). Freeze the table and dispatch from it; re-split only on hotspot overlap or a new `architect` run.
2. **Receipt-backed state & `[Planned: PR 3]` `next_action` projection:** Today, `verify --json` lists holds in resolution order and `status --json` reports them per worktree (`holds: null` means unknown, never clean). **`[Planned: PR 3]`** adds a **list-valued** `next_action` projection (preserving parallel `review` + `gate` + second-family actions) derived strictly from `policy.evaluate`; `verify` exit `0` remains the sole release authority and `ship` re-checks live state before pushing.
3. **Ground-truth recovery (no chat-memory reliance):** Rebuild coordinator state from `swarm.py status --json`, `[Host runtime]` `read_board` (`channel:"*"` when channels exist, or `since:0` on a single board), `git fetch`, open PRs, issue claim comments, and latest `[run]` posts. `[Host runtime]` `plan.json` (`swarm_pane`) is UI display only — never status or evidence.
4. **Zero inline heavy work & channel discipline:** Keep builds, tests, reviews, and edits inside `workspace: "share"` workers. `[Host runtime]` only create an area `#channel` when the runtime offers `channel` **and** multiple workers/helpers share an area (never 1 channel per single worker); otherwise use the shared board with lane prefixes.
5. **Escalation boundary:** On live `main`, the user chooses the design (`architect-implement`) and confirms every `waive`. **`[Planned: PR 3]`** moves routine design/dispute convergence inside the 3-model team and escalates via one concise `DECISION` screen only on unresolved 3-party impasse, product/goal/contract choices, or unfixable hard redlines (never overriding user authority or `verify` exit `0`).

## 5. Operational Invariants

- **Parallel verify, consolidate once, and branch re-verification by failure type:** Run targeted tests/syntax checks before committing; on the frozen commit run blind CLI `review`, second-family review (`codex` or off-board `blind-critic`), and `gate` in parallel; gather all results before acting.
  - If any reviewer returns `redesign_required`, stop local patching immediately and run `swarm.py architect --mode rework` (presenting the resulting options to the user on live `main`).
  - If review blockers exist (without `redesign_required`), consolidate all blockers and any red gates into **one** fix pass (`implement` or direct edit for design-exempt tasks), commit, close prior blocking findings with `swarm.py review --delta` (only `delta` reviews record `prior_dispositions` that close `open_blocking`), and obtain the required current-tree approval(s) plus `gate`: on high risk, **two** qualifying families are required (Claude CLI first vote + a second named family), where each family that meets the delta criteria (clean CLI delta within 400 changed production or risk-ruled lines since its last whole blind review; see `skills/cross-review/references/high-risk.md`) may settle via `--delta`, and **every family that does not qualify must run a fresh blind review**. Both votes may be deltas only when at most 10 such lines changed since each of the two blind reviews; after `redesign_required` or a second round with blocking findings, one vote has to be a fresh CLI blind review of the final tree. On routine risk, run a fresh blind review of a non-author family alongside `--delta`.
  - A `critical`/`high` finding is closed by the family that raised it, or by two other families that both say `fixed` and are both still right about the current tree, and by nobody while any family's last word on that tree is `open`: the strictest word wins, in whatever order parallel runs end. `medium` takes any non-author family. A run with a material gap closes nothing serious, and neither does one that could not read the finding's own file. These rules hold for delta runs that carry the `policy/closing-v2` marker in `input_sha256`; older receipts keep the meaning that they had, so a lane can be upgraded mid-flight.
  - If **only `gate` failed** (no open review blockers), fix and commit, then re-run `gate` and obtain the required review approval(s) on the new tree: when no recheckable findings exist (e.g., no blocking finding was ever raised, or on routine risk with nothing open), run fresh blind review(s) rather than `review --delta` (`policy.to_recheck` exits `64` `nothing_to_recheck`); on high risk, if an earlier blocking finding was already closed, an eligible family that still needs its vote may still run `review --delta` against closed findings (see `skills/cross-review/references/high-risk.md`).
- **Frozen blind inputs:** Write `--task` before `implement` and pass the exact same neutral file to every reviewer across rounds — never include author rationale, round numbers, or another reviewer's verdict.
- **Host concurrency caps:** Cap concurrent heavy builds (Gradle/Docker/full suites) at `<= 2-3` and total concurrent CLI runs (`review`/`architect`/`implement`/`gate`) at `<= 3` per host (matching `retro --strict`'s `global_active_runs >= 4` alert); never run `./gradlew --stop` across sibling lanes.
- **Anti-churn & Stop-the-Line rules:**
  - *CLI-enforced (`policy.py`):* `rework_cap` holds once **4 distinct commit trees** (`head_tree`) have a review receipt retaining at least one blocking entry in `finding_index` (multiple rejections on one tree count as 1 tree; runs without blocking entries do not count, whereas `invalid` runs such as `unread_files` that retain valid blocking findings **do** count). While `rework_cap` holds, `review` and `--export-view` are refused until a user-confirmed `waive --hold rework_cap` lifts the cap (and the hold clears once the current tree is settled with required approvals and zero open blocking findings; see `skills/cross-review/references/high-risk.md`). Advisory `stop_the_line` notes fire at `limit - 1` blocking trees (`>= 2`) or at `2` blocking trees (`limit > 3`) when `no progress`, `same file`, or `new critical/high` appears; a human or agent then invokes `swarm.py architect --mode rework` (and on `redesign_required`, immediately without waiting for those counts).
  - *Asked of every reviewer (`prompts/review.md`, `prompts/delta.md`, `agents/blind-critic.md`; their judgement, not a check of the CLI):* a blocker cites the invariant that it breaks; a deliberate bypass of a documented advisory guard is `out_of_contract` (`minor`, no parser against it); a growing fix from Round 2 on (`> 100` net production lines or a new parser/option table) gets `redesign_required`; and not having run tests is `material: false`.
  - *`[Manual convention]` (not CLI-enforced):* on a 3rd fix for the same root cause, or `> 15%` refactored-file rebound, stop and run `swarm.py architect --mode rework` (first evaluating deleting or replacing the mechanism).
- **Stacked PRs, `RUNWAY`, crash recovery & quota discipline:** Verify external issue claims before dispatch; give each hotspot to at most 1 unmerged branch; stacked child PRs run `implement` + targeted tests early and full review/gate once after rebasing onto merged parent. `[Manual convention]` cross-swarm signal (`skills/multi-lane-swarm/SKILL.md`): `RUNWAY <pr> on|off <overlapping-files>` requests that owners of overlapping smaller PRs manually pause and confirm auto-merge is off until the large PR lands (`cli/swarm.py` does not modify auto-merge on other PRs). Never trust stale UI `hit an error` badges — check `status --json`, `git status`, `git log`, and active processes, keep the worktree and branch when replacing a dead worker (and pass `implement --recover-crashed` if a crashed `implement` run left an unfinished run), and `kill` a lane only after its PR is `merged`. On low quota, finish in-flight work, dispatch nothing new, and ask the user; `[Manual convention]` on `refused_by_model`, never reword prompts to bypass a classifier: a refusal uses up no `run_cap`, and when Claude refused a high-risk tree, a whole blind review by Codex and one by the host (at least one of them no author, never a delta) stand for both votes, noted as `claude_refused_degraded`.
