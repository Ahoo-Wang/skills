---
name: claude-collab
description: >-
  Run the local claude CLI (Opus 5.6 locked to --effort xhigh, strictly in English) as
  blank-slate architect, quality-first bounded implementer, zero-bias blind reviewer,
  --resume delta re-reviewer, or read-only cross-repo auditor with OS sandbox isolation
  and machine-readable receipts. Use whenever a design, core implementation, code review,
  backlog root-cause inventory, or cross-repo audit requires Claude. Do NOT use for
  dispatching swarm workers or pushing to git remotes.
---

# Claude Code CLI Collaboration Protocol

All prompts, inputs, schemas, and outputs passing through `claude` CLI are strictly **English**. Always invoke Claude via [claude-run.sh](./scripts/claude-run.sh) — never call raw `claude -p --permission-mode plan` ad hoc.

## 1. Preflight Gate (Once per CLI Version)

Before trusting the runner after installing or upgrading `claude`, run:

```bash
./scripts/doctor.sh [-C REPO]
```

It requires `bash`, `jq`, `git`, `shasum`, `uuidgen`, `python3`, and `claude` (no external `timeout` binary; `claude-exec.py` provides the Python process-group watchdog). It verifies five invariants: (1) the `claude-exec.py` watchdog delivers `SIGINT` cleanly (`rc=124`), (2) sandboxed worktree writes fail under `--safe-mode`, (3) `--json-schema` v2 (`schemas/findings.json` with `reviewed_files` array) works with `--tools Read,Bash` and stamps `cli_version`, (4) probes run inside the sandbox scratch dir, and (5) a live read-denial canary (a committed dummy secret in the throwaway repo) is denied to both `Read` and `Bash` and never leaks into `raw.json` or `stderr.log`.

Run it as well whenever `claude-run.sh` reports `required_action=doctor` (`wrong_model` or `tree_modified` opens repo-wide `cli_integrity`, blocking all roles on all branches). A passing `doctor.sh` clears it for the current repo (or `-C REPO`) unless a newer trip occurred meanwhile (`STILL_OPEN`). Skipped outside a git repository.

## 2. Quality-First Model & Effort Routing (Locked 2-Model Stack)

| Task | Role (`claude-run.sh`) | Model & Effort | Default Cap / Limit | Notes |
| :--- | :--- | :--- | :---: | :--- |
| Blank-slate architecture, state machines, protocols, `T4-high-risk` design, evidence-triggered `T3` design, full-backlog root-cause clustering | `architect` | `claude-opus-5-6` · **`xhigh`** | `$40` / `60m` | Pair with `Gemini Neon (High)` critic. Mandatory before `implement` or production edits/reviews on `T4-high-risk` slices, `requires_architect: true`, or unrouted effective `T3` slices with architect evidence (`architect_routing`). |
| `T2`–`T4` production implementation & sensitive config changes (Strategy B: localized production fixes, build/CI/infra/control/security configs, multi-file core logic) | `implement` | `claude-opus-5-6` · **`xhigh`** | `$40` / `60m` | `Neon High` prepares context pack + confirms red test first, then runs all build/test/coverage/lint gates (`circuit-breaker.py test --gate <id>`) on Opus's uncommitted/committed diff. Only `T1` single-file tiny edits (`<= 10` lines, outside `hooks`/`scripts`), tests, and docs stay in `Neon High`. |
| Independent blind review (all tiers & surfaces) | `review` | `claude-opus-5-6` · **`xhigh`** | `$30` / `45m` | Run against isolated neutral checkout from `review-tree.sh` + `schemas/findings.json`. Pair with a non-Claude `Gemini Neon (High)` critic recorded via `circuit-breaker.py record-critic` (mandatory for effective tier `>= T2`). |
| Round 2+ delta re-review (`git range-diff`) | `rereview` (`-r <session_id>`) | `claude-opus-5-6` · **`xhigh`** | `$25` / `45m` | Requires `-r` from a `review`-origin session; rebuild `$REVIEW_WT` at the same path to reuse prompt cache. Final ship gate requires a fresh blind `review` (`fresh_review_required`) for effective tier `>= T3` or after any rework. |
| Cross-repo read-only downstream audit | `audit` (`-a <dir>`) | `claude-opus-5-6` · **`xhigh`** | `$30` / `45m` | `--no-session-persistence`, sandbox `denyWrite` on external repo, `schemas/audit.json` confidentiality wall. |

Use `-b <USD>` (positive decimal) to tune headroom; an invalid value exits `64` before launch. On `--resume` (`-r`), `claude-run.sh` adds the session's largest prior `session_cost_usd` to `CAP` so the resumed run gets its full per-run budget. Model, effort, and time limit are fixed: every role runs `claude-opus-5-6` at `--effort xhigh` up to the limit in the table, and no option changes them (`-m`, `-e`, and `-t` are gone and exit `64`). `AHOO_SWARM_TEST_LIMIT=<duration>` is only for the tests of this plugin and `doctor.sh`: without `AHOO_SWARM_NO_TELEMETRY=1` it exits `64`. `claude-sonnet-5-6` and other models are retired by owner decision ([FrontierCode 2.0](https://cognition.com/frontiercode)).

## 3. Standard Execution Flow

Every run, finished or refused, prints one line, `<status> <receipt.json>`, and exits `0` only when the status is `ok` and no circuit breaker is in the way. Exit `76` is the circuit breaker: stop and do what stderr says ([section 4](#4-circuit-breaker--complexity-routing-guard)).

1. **Architect (`architect`):** assemble a concise English context pack (raw problem, contracts, invariants, and **refuted approaches with counterexamples** — never a preferred solution; see [references/architect.md](./references/architect.md)). Put `-o "$OUT_DIR"` outside `-C "$WT"` (e.g. `"$(git rev-parse --git-common-dir)/collab/runs/<run-id>"`), and point `-C` at an isolated detached worktree when workers share a repo so concurrent edits never cause `tree_modified`.
   ```bash
   ./scripts/claude-run.sh architect -C "$WT" -p "$PROMPT_MD" -o "$OUT_DIR"
   ```
2. **Quality-First Core Implementer (`implement`):** confirm a failing reproduction test first, then pass allowed paths, exact signatures, and the red test command with `-l "$SLICE_JSON"` (requires a git worktree and valid `allowed_paths`, else exit `64`; checks edits and gitignored `forbidden_paths` even on failed runs). See [references/implement.md](./references/implement.md).
   ```bash
   ./scripts/claude-run.sh implement -l "$SLICE_JSON" -C "$WT" -p "$PROMPT_MD" -o "$OUT_DIR"
   ```
   Run all build/test/coverage/lint/ABI gates **outside** `claude-run.sh` and record each acceptance gate on the clean committed tree (`test --gate <id>` writes ship evidence; `test -- <cmd>` only clears `implement_unverified`):
   ```bash
   ./scripts/circuit-breaker.py test --gate <id> --cwd "$WT"
   ./scripts/circuit-breaker.py test --cwd "$WT" -- <gate command>
   ```
3. **Blind Review Round 1 (`review`):** materialize a standalone shallow neutral repo via `review-tree.sh` (base + one neutral commit; bridged via `.git/collab-*`) and run a brand-new sandboxed session with [schemas/findings.json](./schemas/findings.json). Both trees must be clean and `-C` outside `$GITDIR/collab` (`exit 64`); without `review-tree.sh`, pass `-M origin/<base>` (partial ranges like `-M HEAD^` fail with `partial_diff`). See [references/review.md](./references/review.md).
   ```bash
   ./scripts/review-tree.sh "$AUTHOR_WT" origin/main "$REVIEW_WT"
   ./scripts/claude-run.sh review -B "$AUTHOR_BRANCH" -C "$REVIEW_WT" -s ./schemas/findings.json -p "$PROMPT_MD" -o "$OUT_R1"
   ```
   **Never `--resume` or `--fork-session` across roles** (`review -r` and `audit -r` exit `64`; `rereview -r` requires a `review`-origin session; `implement -r`/`architect -r` only resume their own role).
4. **Warm Delta Re-Review (`rereview`), Dual-Model Critic & Tiered Fresh Final Review:** rebuild `$REVIEW_WT` at the **same path**, compute `git range-diff`, and resume the Round 1 `session_id` (passing `evidence` and >= 20-char `disposition_rationale` for every prior blocker):
   ```bash
   ./scripts/claude-run.sh rereview -r "$(cat "$OUT_R1/session_id")" -B "$AUTHOR_BRANCH" -C "$REVIEW_WT" -s ./schemas/findings.json -p "$DELTA_MD" -o "$OUT_R2"
   ```
   Record the independent non-Claude critic (mandatory for effective tier `>= T2`) on the clean committed tree:
   ```bash
   ./scripts/circuit-breaker.py record-critic --model gemini-4-neon-high --verdict approved --open-blocking 0 --report "$CRITIC_MD" --base origin/main
   ```
   For effective tier `>= T3` or after any rework, run one final **fresh** blind `review` on the exact shipped tree (an R1 fresh approval with zero blockers satisfies this on every tier). Details: [references/review.md](./references/review.md).
5. **Cross-Repo Read-Only Audit (`audit`):** pass `-a <external_repo>` and [schemas/audit.json](./schemas/audit.json). See [references/cross-repo.md](./references/cross-repo.md).
6. **Label every run:** pass `-T <tier>`, `-S <slice-id>`, and `-B <branch>` to `claude-run.sh` whenever available (without `-S`, uses `slice_id` from `-l`; matching branch slice overrides tier with a warning on mismatch). `-T` takes only `T1-trivial`, `T2-localized`, `T3-cross-file`, or `T4-high-risk`; anything else, also `T1` or an empty value, exits `64` before launch. Without `-T` the receipt says `unspecified`, unless a slice sets the tier.

## 4. Circuit Breaker & Complexity Routing Guard

Inside a git repository, `claude-run.sh` asks [circuit-breaker.py](./scripts/circuit-breaker.py) (standard library only, run as `python3 -B -I -S`) before it launches `claude`, and reports the outcome back afterwards. The state lies in `$GITDIR/collab/breakers/`, is shared by all worktrees, and follows the branch, its slice ids, its review sessions, and carried ancestor commits across branch renames, so omitting `-S`, renaming the branch, or resuming an old session does not get around it. Nor does `-B`: a run counts for the branch that is checked out in `-C`, and a different `-B` only adds the open breakers of that branch. On a detached HEAD (except in a tree of `review-tree.sh`, which knows its branch), `-B` names the branch.

| stdout | Exit | Meaning |
| :--- | :---: | :--- |
| `ok <receipt>` | `0` | The run finished and nothing blocks. |
| `ok <receipt>` | `76` | The run finished and its result counts, but it tripped a blocking breaker or found one that another run had opened meanwhile. |
| `<status> <receipt>` | `76` | The run failed and tripped a breaker: `wrong_model`, `tree_modified`, `scope_violation`, an `implement` run that stalled for the second time (`implement_stall`), or a 3rd consecutive `implement` continuation (`implement_runaway`). |
| `breaker_refused <receipt>` | `76` | Refused before launch: `claude` never started, zero cost, not logged to `runs.jsonl`. |
| `<status> <receipt>` | `1` | The run failed by itself (`timeout`, `error_max_budget_usd`, `api_error`, `cli_error` for any non-zero `claude` exit code other than 124/137, ...), or its outcome could not be recorded (`CIRCUIT_BREAKER_RECORD_FAILED` on stderr). For `implement`, `timeout` and `error_max_budget_usd` are continuations (counts 1–2 print `IMPLEMENT_CONTINUES n/3`, leave `stalls` unchanged, and clear `implement.pending` so `implement -r <sid>` or a fresh `implement` can resume without `implement_unverified`). |
| empty | `1` | Internal error, named on stderr: there is no receipt, and nothing was recorded. When it says that a script cannot be copied, or that `lib/sandbox.py` or `lib/receipt.py` did not complete, update or reinstall the plugin ([references/policy-and-security.md](./references/policy-and-security.md)). |
| empty | `64` | Usage error (also the removed `-m`, `-e`, and `-t`), invalid `-b` or `-T`, forbidden `AHOO_SWARM_PASS_ENV` name, `AHOO_SWARM_TEST_LIMIT` without `AHOO_SWARM_NO_TELEMETRY=1`, thinking capped/disabled in Claude settings ([references/policy-and-security.md](./references/policy-and-security.md)), role/resume mismatch (`review -r`, `audit -r`, `rereview` without `-r` or non-`review` origin, cross-role `-r`), dirty review tree, `-C` inside `$GITDIR/collab`, or ambiguous scope (detached HEAD without `-B`, `-S`, or known `-r` while a blocking breaker is OPEN). |

`receipt.json` is **Receipt v2** (`receipt_version: 2`, `independence`: `"fresh"` | `"resumed"`, `session_origin_role`, `head_sha`, `base_sha`, `tree`, `patch_id`, `schema_sha256`, `cli_exit_code`, `cli_version`, `reviewed_files_count`, `minor_undisposed`, `open_suspected`, `open_minor`, `not_checked_count`, `not_checked_material`, plus `circuit_breaker` with `phase`, `synthetic`, `state`, `tripped`, `rule`, `required_action`, `round`, `cycle_id`, `reason`, `scope_key`, `breaker_file`, `routing`, and `ledger_open`). Outside a git repository nothing is guarded and the state is `UNAVAILABLE`.

On exit `76`, never retry or reword the same call. stderr names the rule and the command that resolves it: `CIRCUIT_BREAKER_OPEN` for a stored breaker, `CIRCUIT_BREAKER_GUARD` for a rule that is checked anew on every call, `CIRCUIT_BREAKER_DIRECTIVE` for a non-blocking directive (e.g. `neon_test_stall` at 1 counted red, which allows edits/reviews/`implement` to continue but holds shipping at `ship-gate.sh` until cleared).

| `required_action` | Refused meanwhile | Opened by |
| :--- | :--- | :--- |
| `slice_init` | `review`, `rereview` (production changes) | `slice_missing`: swarm repository (`$GITDIR/collab` active) with production-grade changes and no slice contract for the branch |
| `restore_slice` | `review`, `rereview` (unrouted production changes) | `missing_contract`: unmerged T3/T4 contract inherited from a carried ancestor commit (or deleted on this branch) |
| `implement` | `review`, `rereview` | Round 2 regression, `new_severe_blocker`, Round 3 non-convergence, first `scope_violation`, `neon_test_stall` (2 counted reds), `shell_write_bypass` (under non-architect guard), or `T2`–`T4` `tier_routing` (including live diff tier floor and post-`implement` re-lock) |
| `architect` | `implement`, `review`, `rereview` | T4 or evidence-triggered T3 `architect_routing` (including `requires_architect: true`), `escalate_architecture`, `implement_stall`, `implement_runaway` (3 consecutive `timeout`/`error_max_budget_usd` continuations), a second `scope_violation`, `shell_write_bypass` (under architect guard), or any review-loop trip after an `implement` fix already ran |
| `doctor` | every role | `wrong_model`, `tree_modified` |

- **Findings ledger, critic records & tiered fresh review:** `circuit-breaker.py` tracks blocking findings in `findings_ledger`, append-only `review_log` (`role`, `independence`, `head_sha`, `sound`), scope `lineage` (`rounds`, `rework`), and immutable `0600` critic records in `$GITDIR/collab/critics/`. `approval` enforces (in order): receipt checks (incl. `reviewed_files_missing`)/`partial_diff`/`unrecorded_receipt` → `review_disagreement` → `circuit_breaker` (incl. inherited) → `open_findings` → `minor_undisposed` → `suspected_open` → `missing_contract` → `critic_disagreement` (all tiers, T1 included) → `critic_missing` (effective tier >= `T2`, including live diff floor) → `fresh_review_required` (effective tier >= `T3` or after any rework), and prints `SIGNOFF {...}` on approval. Details: [references/review.md](./references/review.md).
- **Review loops go to `implement` first:** Round 2 regression (`round2_no_progress`, `round2_same_file`), any new `critical`/`high` blocker in Round 2+ (`new_severe_blocker`, even if total blockers fell), or Round 3 non-convergence (`round3_non_convergence`) routes all open blockers to **one** bounded `implement` run; a repeat trip after that fix escalates to `architect`. Rules: [references/review.md](./references/review.md).
- **Ancestry inheritance (anti-branch-rename):** each scope tracks up to 50 recent `heads` and stamps `breaker.head_sha`. Checking out a new branch (or detached `HEAD`) carrying unmerged ancestor commits inherits any foreign blocking breaker and any unmerged T3/T4 contract (adopting at `max(tier)` on matching `slice_id`, else holding as `missing_contract` / `restore_slice`). A commit that a stacked branch was only cut from goes to `fork_heads`; reflogs tell which branch made it, never a cherry-pick, a rename, or a rebase that only lands on it again: [references/policy-and-security.md](./references/policy-and-security.md).
- **No blind `implement` series (`implement_unverified`), continuations & tree-bound gate evidence:** after a successful `implement`, record a review or gate via `circuit-breaker.py test --gate <id>` (writes tree-bound ship evidence; pass `--merged --base origin/<base>` when base moved in the same file) or `circuit-breaker.py test -- <cmd>` (breaker only; also counts red tests toward `neon_test_stall` when `implement.pending` is null). An `implement` run ending in `timeout` or `error_max_budget_usd` is a **continuation** (clears `pending`, leaves `stalls` unchanged, prints `IMPLEMENT_CONTINUES n/3`; 3 consecutive continuations trip `implement_runaway` → `architect`). Two non-continuation stalls trip `implement_stall` → `architect`. During real `implement`, `preflight --lease-pid "$$"` writes a lease under `.prodfp/leases/`. Details: [references/implement.md](./references/implement.md).
- **Slice contracts (`slice_missing`), live tier floor, `architect_routing` & T2–T4 `tier_routing`:** always create or replace contracts via `circuit-breaker.py slice-init [--requires-architect]` (never hand-edit write-protected `$GITDIR/collab/slices/*.json`). Production-grade changes (including `sensitive_config`: `ci`, `build`, `infra`, `control`, `security`; never exempted by `test_paths`) without a slice always block (`slice_missing`). Effective tier is `max(declared, locked snapshot, live diff floor)` (only a single tiny `<= 10`-line `prod` file outside `hooks`/`scripts` stays at floor T1; otherwise the floor raises to T2 or T3). T4 (or missing/malformed tier), `requires_architect: true`, or an unrouted effective T3 slice with architect evidence (`control`/`security`/`infra` sensitive config, high-risk surface tokens, or >= 3 manifest modules / >= 4 top-level dirs) requires `architect` before `implement` or production edits/reviews (`architect_routing`); T2–T4 require `implement` before production-grade edits/reviews (`tier_routing`), and large post-`implement` hand edits (>= 3 new production-grade files, any new `sensitive_config`, or > 200 added lines) re-lock `tier_routing`. Only tests, docs, non-sensitive config, and `test_paths` pass before `implement` (`tier` and `test_paths` lock at first touch).
- **Protected state, `PostToolUse` shell-write guard & push-gate hooks:** `breaker-hook.py` denies writes to protected control state (`$GITDIR/collab/{breakers,slices,evidence,sessions,critics,push-tokens,telemetry,.prodfp,main-broken.json}`, installed `pre-push` hook, `~/.gemini/config/{private-denylist.txt,leak-allowlist.txt}`; `collab/runs/**` stays writable). Under any active guard, `PostToolUse` fingerprints production files and trips `shell_write_bypass` on shell edits (auto-clearing when reverted). `circuit-breaker.py install-hooks [--force]` installs the git `pre-push` token gate. Details: [references/policy-and-security.md](./references/policy-and-security.md).

Inspect and resolve from inside the repository, or with `--cwd <worktree>`:

```bash
./scripts/circuit-breaker.py slice-init --id s-1 --tier T3-cross-file --allowed "src/**" --gate "unit=npm test"
./scripts/circuit-breaker.py record-critic --model gemini-4-neon-high --verdict approved --open-blocking 0 --report critic.md --base origin/main
./scripts/circuit-breaker.py install-hooks [--force]  # install git pre-push token gate (chains foreign hook with --force)
./scripts/circuit-breaker.py status --open            # open breakers + ledger_open keys; --json for scripts
./scripts/circuit-breaker.py test --gate unit [--slice-file <slice.json>] [--timeout <sec>]  # runs slice gate (no shell), writes tree-bound evidence
./scripts/circuit-breaker.py test --gate unit --merged --base origin/main [--slice-file <slice.json>] [--timeout <sec>]  # runs on merged tree without moving HEAD
./scripts/circuit-breaker.py test -- <gate command>   # ad-hoc verification for implement_unverified (no ship evidence)
./scripts/circuit-breaker.py arm --scope branch:feat/x --action architect --reason "<why>"
./scripts/circuit-breaker.py override --scope branch:feat/x --reason "<why>" [--slice s-1 | --review <sid> | --fresh | --critic <id>|missing]
./scripts/circuit-breaker.py main-broken arm --base main --sha <sha> --symptom "<symptom>" --owner <owner>
./scripts/circuit-breaker.py main-broken clear --reason "<why>"
```

- **`override` is a decision of the user, never yours (`force_ask`).** Mutually exclusive flags `--slice`, `--review`, `--fresh`, and `--critic` waive one item per call (`--fresh` and `--critic` bind to `HEAD`'s exact tree/patch); counters are preserved. Full semantics: [references/policy-and-security.md](./references/policy-and-security.md).
- **Synthetic runs (`AHOO_SWARM_NO_TELEMETRY=1`)** still stop at a stored OPEN breaker, but bypass `GUARD` rules, record nothing, write no gate evidence, and trip nothing. Their receipts say `synthetic: true` and are always rejected by `ship-gate.sh`.

## 5. Non-Negotiable Runner Guardrails & CLI Pitfalls

- **OS sandbox & watchdog:** `claude-run.sh` uses `--permission-mode dontAsk`, `--safe-mode`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, `--strict-mcp-config`, sandbox `denyWrite` on `CWD` + `$GITDIR` + `--add-dir`, a before/after git tree SHA-256 fingerprint (`slice-check.py fingerprint`; `tree_modified` voids the receipt), and the `claude-exec.py` Python3 process-group `SIGINT`+`SIGKILL` watchdog (60 s `SIGINT` grace, always exiting `124` on limit; direct invocation of `claude-exec.py` is denied by hooks).
- **Child environment allowlist (`claude-exec.py`):** passes only allowlisted system/locale/proxy/`CLAUDE_*`/`ANTHROPIC_*` variables (always stripping `MAX_THINKING_TOKENS`, `CLAUDE_CODE_DISABLE_THINKING`, and `CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING`). Optional `AHOO_SWARM_PASS_ENV` (user-only: hooks deny it in agent shell commands) passes extra exact names, exiting `64` on malformed names, thinking-cap vars, forge tokens (`(GH|GITHUB|GITEA|GITLAB|FORGEJO)(_ENTERPRISE)?_TOKEN`), `AWS_*`, `AZURE_*`, `OPENAI_*`, or `GOOGLE_APPLICATION_CREDENTIALS` (Bedrock unsupported). Full list: [references/policy-and-security.md](./references/policy-and-security.md).
- **Dual-channel read denial (`denyRead` + `permissions.deny`):** blocks `$RUNNER_STATE`, 18 `$HOME` credential stores, env-relocated stores (`GRADLE_USER_HOME`, `KUBECONFIG`, `AWS_*`, `DOCKER_CONFIG`, `GH_CONFIG_DIR`), and `AHOO_SWARM_DENY_READ` (with depth-3 / `MAX_ENTRIES = 1000` BFS symlink resolution). `permissions.deny` holds only `Read` rules. In `review`/`rereview`/`audit`, also denies `$GITDIR/collab`, the global ledgers (`$AHOO_SWARM_STATE_DIR` and always the default one below `$HOME`), `$OUT`, foreign `$CLAUDE_CONFIG_DIR` sessions, and (in isolated review trees) author `$GITDIR`, author worktree, and `collab-*` bridge files. Details: [references/policy-and-security.md](./references/policy-and-security.md).
- **Owner-only artifacts (`0600`):** `settings.json`, `raw.json`, `stderr.log`, `receipt.json`, and `session_id` in `-o OUTDIR` (refused runs write only `receipt.json`). Repo edits keep normal umask.
- **Anti-downgrade & refusal handling:** `CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK=1` and `CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK=1` prevent Opus downgrade; thinking-cap env vars are stripped and Claude settings capping/disabling thinking exit `64`; `cli_version` is stamped after the run and `wrong_model` is voided via `modelUsage`. On security `status=refused`, route to `Gemini Neon (High)` instead of rewording.
- **Resume & forbidden flags:** `--resume` restores conversation history, not CLI flags (`claude-run.sh` re-passes all flags and logs `resume_gap_sec`); put Round 2+ instructions in stdin (`-p`). Never pass `--bare`, `--bg` with `-p`, or `claude ultrareview` without explicit user approval.

## When this skill is wrong

When `claude` CLI flags, sandbox settings, or model aliases change so `doctor.sh` or `claude-run.sh` fails, or when a step here conflicts with the official Claude Code CLI behavior, go by the live CLI help and say so. If the plugin `ahoo-claude-swarm` is up to date, offer to report it for the user: an issue titled `[Skill] claude-collab: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
