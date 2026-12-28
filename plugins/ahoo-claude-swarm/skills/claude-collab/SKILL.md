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

It requires `bash`, `jq`, `git`, `shasum`, `uuidgen`, `python3`, `claude`, and `timeout` or `gtimeout`. It checks five invariants on this host: (1) sandboxed writes to the worktree fail under `--safe-mode`, (2) `--json-schema` works with `--tools Read,Bash`, (3) executable probes (`node -e` / shell) run inside the sandbox scratch dir, (4) `SIGINT` produces a clean exit/result, and (5) a live canary probe of the read denial: a dummy secret is committed inside the throwaway repository, where nothing but the rules of [section 5](#5-non-negotiable-runner-guardrails--cli-pitfalls) keeps `claude` from it. `claude` tries to read it once with `Read` and once with `Bash`, has to report a denial for each of the two, and the random canary in that file must not turn up in `raw.json` or `stderr.log`.

Run it as well whenever `claude-run.sh` reports `required_action=doctor`: a `wrong_model` or `tree_modified` run opens the repository-level `cli_integrity` breaker, which refuses every role on every branch. A passing `doctor.sh` clears it for the repository of the current directory (or of `-C REPO`), but only when no newer trip occurred while it ran; otherwise it prints `STILL_OPEN` and why. Outside a git repository this step is skipped.

## 2. Quality-First Model & Effort Routing (Locked 2-Model Stack)

| Task | Role (`claude-run.sh`) | Model & Effort | Default Cap | Notes |
| :--- | :--- | :--- | :---: | :--- |
| Blank-slate architecture, state machines, protocols, `T4-high-risk` design, full-backlog root-cause clustering | `architect` | `claude-opus-5-6` · **`xhigh`** | `$40` | Pair with `Gemini Neon (High)` critic. Mandatory before `implement` or production edits/reviews on `T4-high-risk` slices (`architect_routing`). |
| Medium-to-high complexity core logic implementation (Strategy B: multi-file state machines, compilers, query engines, codecs) | `implement` | `claude-opus-5-6` · **`xhigh`** | `$25` | `Neon High` prepares context pack + confirms red test first, then runs all build/test/coverage/lint gates (`circuit-breaker.py test --gate <id>`) on Opus's uncommitted/committed diff. Simple/boilerplate/test/CI edits stay in `Neon High`. |
| Independent blind review (all tiers & surfaces) | `review` | `claude-opus-5-6` · **`xhigh`** | `$25` | Run against isolated neutral checkout from `review-tree.sh` + `schemas/findings.json`. Pair with a non-Claude `Gemini Neon (High)` critic recorded via `circuit-breaker.py record-critic` (mandatory for T2+ under `quality`, T3+ under `balanced`). |
| Round 2+ delta re-review (`git range-diff`) | `rereview` (`-r <session_id>`) | `claude-opus-5-6` · **`xhigh`** | `$25` | Requires `-r` from a `review`-origin session; rebuild `$REVIEW_WT` at the same path to reuse prompt cache. Final ship gate may additionally require a fresh blind `review` (`fresh_review_required`) per policy profile. |
| Cross-repo read-only downstream audit | `audit` (`-a <dir>`) | `claude-opus-5-6` · **`xhigh`** | `$25` | `--no-session-persistence`, sandbox `denyWrite` on external repo, `schemas/audit.json` confidentiality wall. |

Use `-b <USD>` to raise any cap when a massive monorepo campaign needs higher headroom. `claude-run.sh` strictly enforces `claude-opus-5-6` at `--effort xhigh` in every role (any other model or effort, including `-e max`, exits `64`). `claude-sonnet-5-6` and other models are retired by owner decision ([FrontierCode 2.0](https://cognition.com/frontiercode)).

## 3. Standard Execution Flow

Every run, finished or refused, prints one line, `<status> <receipt.json>`, and exits `0` only when the status is `ok` and no circuit breaker is in the way. Exit `76` is the circuit breaker: stop and do what stderr says ([section 4](#4-policy-profiles-circuit-breaker--complexity-routing-guard)).

1. **Architect (`architect`):** assemble a concise English context pack (raw problem, contracts, invariants, and **previously refuted approaches with counterexamples** — never a preferred solution). Read [references/architect.md](./references/architect.md). Always put `-o "$OUT_DIR"` outside `-C "$WT"` (recommended: `"$(git rev-parse --git-common-dir)/collab/runs/<run-id>"`, which `reconcile.sh` also reads). When multiple workers share a repository, point `-C` at an isolated detached worktree (`git worktree add --detach` or `review-tree.sh`) instead of a mutable live checkout so concurrent checkouts never trigger a false `tree_modified` void.
   ```bash
   ./scripts/claude-run.sh architect -C "$WT" -p "$PROMPT_MD" -o "$OUT_DIR"
   ```
2. **Quality-First Core Implementer (`implement`):** confirm a failing reproduction test first, then pass allowed paths, exact signatures, and the red test command to Opus 5.6 `xhigh`. Pass `-l "$SLICE_JSON"` (requires `-C` in a git worktree and valid `allowed_paths`, else exits `64`) to machine-check all edits and gitignored `forbidden_paths` even on failed runs (`scope_check` / `scope_violated` in `receipt.json`). Read [references/implement.md](./references/implement.md).
   ```bash
   ./scripts/claude-run.sh implement -l "$SLICE_JSON" -C "$WT" -p "$PROMPT_MD" -o "$OUT_DIR"
   ```
   Verify all build, test, coverage, lint, and ABI gates **outside** `claude-run.sh`, and record each slice acceptance gate on the clean committed tree (`test --gate <id>` writes tree-bound evidence required by `ship-gate.sh`, while `test -- <cmd>` only satisfies `implement_unverified`):
   ```bash
   ./scripts/circuit-breaker.py test --gate <id> --cwd "$WT"
   ./scripts/circuit-breaker.py test --cwd "$WT" -- <gate command>
   ```
3. **Blind Review Round 1 (`review`):** materialize a standalone shallow neutral repo via `review-tree.sh` (only base + one neutral commit; bridged via `.git/collab-*`) and run a brand-new sandboxed session with [schemas/findings.json](./schemas/findings.json). Both trees must be clean and `-C` outside `$GITDIR/collab` (`exit 64`); without `review-tree.sh`, pass `-M origin/<base>` (partial ranges like `-M HEAD^` fail at ship time with `partial_diff`). Read [references/review.md](./references/review.md).
   ```bash
   ./scripts/review-tree.sh "$AUTHOR_WT" origin/main "$REVIEW_WT"
   ./scripts/claude-run.sh review -B "$AUTHOR_BRANCH" -C "$REVIEW_WT" -s ./schemas/findings.json -p "$PROMPT_MD" -o "$OUT_R1"
   ```
   **Never `--resume` or `--fork-session` a reviewer from an architect or author session** (`review -r` and `audit -r` exit `64`; `rereview` requires `-r` whose origin role is `review`; `implement -r` and `architect -r` only resume their own role).
4. **Warm Delta Re-Review Round 2+ (`rereview`), Dual-Model Critic & Tiered Fresh Final Review:** rebuild `$REVIEW_WT` at the **same path** via `review-tree.sh`, compute `git range-diff` between the two neutral commits, and resume the **same** Round 1 reviewer `session_id` (passing updated statuses, `evidence`, and >= 20-char `disposition_rationale` for every prior blocking finding):
   ```bash
   ./scripts/claude-run.sh rereview -r "$(cat "$OUT_R1/session_id")" -B "$AUTHOR_BRANCH" -C "$REVIEW_WT" -s ./schemas/findings.json -p "$DELTA_MD" -o "$OUT_R2"
   ```
   Record the independent non-Claude critic review (required for effective tier >= `dual_critic_min_tier`: `T2+` under `quality`, `T3+` under `balanced`) on the clean committed tree:
   ```bash
   ./scripts/circuit-breaker.py record-critic --model gemini-4-neon-high --verdict approved --open-blocking 0 --report "$CRITIC_MD" --base origin/main
   ```
   When required by the active policy profile (`quality`: effective tier >= T3 or after any rework; `balanced`: T4 or round >= 3), run one final **fresh** blind `review` on the exact shipped tree before shipping (an R1 fresh approval with zero blockers already satisfies this on every tier). Details: [references/review.md](./references/review.md).
5. **Cross-Repo Read-Only Audit (`audit`):** pass `-a <external_repo>` and [schemas/audit.json](./schemas/audit.json). Read [references/cross-repo.md](./references/cross-repo.md).
6. **Golden Bug Replay (`eval-replay.sh`):** register high-value historical bugs with `--file` and `--pattern` (`eval-replay.sh add ...`, metadata only—zero private code copied) and replay them before approving any prompt, schema, or routing iteration:
   ```bash
   ./scripts/eval-replay.sh run --all
   ```
   Pass `-T <tier>` (`T1-trivial`..`T4-high-risk`), `-S <slice-id>`, and `-B <branch>` to `claude-run.sh` whenever available so auto-mirrored telemetry stratifies and joins cleanly. Without `-S`, the id is the `slice_id` of the `-l` file. When a slice of the branch matches, the receipt gets the tier of that slice, with a warning if `-T` says otherwise.

## 4. Policy Profiles, Circuit Breaker & Complexity Routing Guard

Inside a git repository, `claude-run.sh` asks [circuit-breaker.py](./scripts/circuit-breaker.py) (standard library only, run as `python3 -B -I -S`) before it launches `claude`, and reports the outcome back afterwards. The state lies in `$GITDIR/collab/breakers/`, is shared by all worktrees, and follows the branch, its slice ids, its review sessions, and carried ancestor commits across branch renames, so omitting `-S`, renaming the branch, or resuming an old session does not get around it. Nor does `-B`: a run counts for the branch that is checked out in `-C`, and a different `-B` only adds the open breakers of that branch. On a detached HEAD (except in a tree of `review-tree.sh`, which knows its branch), `-B` names the branch.

### Policy Profiles (`quality` default vs `balanced`)

`circuit-breaker.py policy [--json]` resolves the active profile (`quality` default; `policy.json` alone does not activate swarm state) from write-protected `$GITDIR/collab/policy.json` or trunk-verified `<root>/.ahoo-swarm.json` (`balanced` applies only if trunk's committed copy also says `balanced`). `AHOO_SWARM_PROFILE` is tighten-only (`balanced` never loosens `quality`, and hooks deny setting it). Invalid config exits `64` on pre-execution/gate commands and falls back to `quality` on recording/diagnostic/hook commands. Wave 2 wires `dual_critic_min_tier` (`T2+` vs `T3+`), `fresh_final_review` (`after_rework_or_t3` vs `t4_or_r3`), and `slice_missing_action` (`block` vs `directive`, while `ship-gate.sh` always enforces `HOLD` via `gate --enforce`); Wave 3 plans `t3_requires_architect_evidence`, `t2_requires_opus_impl`, and `red_test_*_threshold` (Wave 2 keeps `2` / `4` in both). Model (`claude-opus-5-6`) and effort (`xhigh`) are never policy keys. Every receipt and telemetry row stamps `"profile"`. Full table & rules: [references/policy-and-security.md](./references/policy-and-security.md).

| stdout | Exit | Meaning |
| :--- | :---: | :--- |
| `ok <receipt>` | `0` | The run finished and nothing blocks. |
| `ok <receipt>` | `76` | The run finished and its result counts, but it tripped a blocking breaker or found one that another run had opened meanwhile. |
| `<status> <receipt>` | `76` | The run failed and tripped a breaker: `wrong_model`, `tree_modified`, `scope_violation`, or an `implement` run that stalled for the second time. |
| `breaker_refused <receipt>` | `76` | Refused before launch: `claude` never started, zero cost, not logged to `runs.jsonl`. |
| `<status> <receipt>` | `1` | The run failed by itself (`timeout`, `api_error`, `cli_error` for any non-zero `claude` exit code other than 124/137, ...), or its outcome could not be recorded (`CIRCUIT_BREAKER_RECORD_FAILED` on stderr). |
| empty | `64` | Usage error, invalid policy config, disallowed model/effort, thinking capped/disabled in Claude settings ([references/policy-and-security.md](./references/policy-and-security.md)), role/resume mismatch (`review -r`, `audit -r`, `rereview` without `-r` or non-`review` origin, cross-role `-r`), dirty review tree, `-C` inside `$GITDIR/collab`, or ambiguous scope (detached HEAD without `-B`, `-S`, or known `-r` while a blocking breaker is OPEN). |

`receipt.json` is **Receipt v2** (`receipt_version: 2`, `profile`, `independence`: `"fresh"` | `"resumed"`, `session_origin_role`, `head_sha`, `base_sha`, `tree`, `patch_id`, `schema_sha256`, `cli_exit_code`, `open_minor`, `not_checked_count`, `not_checked_material`, plus `circuit_breaker` with `phase`, `synthetic`, `state`, `tripped`, `rule`, `required_action`, `round`, `cycle_id`, `reason`, `scope_key`, `breaker_file`, `routing`, and `ledger_open`). Outside a git repository nothing is guarded, `profile` is `"quality"`, and the state is `UNAVAILABLE`.

On exit `76`, never retry or reword the same call. stderr names the rule and the command that resolves it: `CIRCUIT_BREAKER_OPEN` for a stored breaker, `CIRCUIT_BREAKER_GUARD` for a rule that is checked anew on every call, `CIRCUIT_BREAKER_DIRECTIVE` for a non-blocking directive (e.g. `slice_missing` under `balanced`).

| `required_action` | Refused meanwhile | Opened by |
| :--- | :--- | :--- |
| `slice_init` | `review`, `rereview` (production changes, `quality`) | `slice_missing`: swarm repository (`$GITDIR/collab` active, excluding `policy.json`) with production code changes and no slice contract for the branch |
| `restore_slice` | `review`, `rereview` (unrouted production changes) | `missing_contract`: unmerged T3/T4 contract inherited from a carried ancestor commit (or deleted on this branch) |
| `implement` | `review`, `rereview` | Round 2 regression, `new_severe_blocker`, Round 3 non-convergence, first `scope_violation`, `shell_write_bypass` (under non-architect guard), or T3/T4 `tier_routing` |
| `architect` | `implement`, `review`, `rereview` | T4 `architect_routing`, `escalate_architecture`, `implement_stall`, a second `scope_violation`, `shell_write_bypass` (under architect guard), or any review-loop trip after an `implement` fix already ran |
| `doctor` | every role | `wrong_model`, `tree_modified` |

- **Findings ledger, critic records & tiered fresh review:** `circuit-breaker.py` tracks blocking findings in `findings_ledger`, append-only `review_log` (`role`, `independence`, `head_sha`, `sound`, `profile`), scope `lineage` (`rounds`, `rework`), and immutable `0600` critic records in `$GITDIR/collab/critics/`. `approval` enforces (in order): receipt checks/`partial_diff`/`unrecorded_receipt` → `review_disagreement` → `circuit_breaker` (incl. inherited) → `open_findings` → `missing_contract` → `critic_disagreement` (all tiers, T1 included) → `critic_missing` (effective tier >= `dual_critic_min_tier`) → `fresh_review_required`, and prints `SIGNOFF {...}` on approval. Details: [references/review.md](./references/review.md).
- **Review loops go to `implement` first:** Round 2 regression (`round2_no_progress`, `round2_same_file`), any new `critical`/`high` blocker in Round 2+ (`new_severe_blocker`, even if total blockers fell), or Round 3 non-convergence (`round3_non_convergence`) routes all open blockers to **one** bounded `implement` run; a repeat trip after that fix escalates to `architect`. Rules: [references/review.md](./references/review.md).
- **Ancestry inheritance (anti-branch-rename):** each scope tracks up to 50 recent `heads` and stamps `breaker.head_sha`. Checking out a new branch (or detached `HEAD`) carrying unmerged ancestor commits inherits any foreign blocking breaker and any unmerged T3/T4 contract (adopting at `max(tier)` on matching `slice_id`, else holding as `missing_contract` / `restore_slice`).
- **No blind `implement` series (`implement_unverified`) & tree-bound gate evidence:** after a successful `implement`, record a review or gate via `circuit-breaker.py test --gate <id>` (writes tree-bound ship evidence; pass `--merged --base origin/<base>` when base moved in the same file) or `circuit-breaker.py test -- <cmd>` (breaker only). Two consecutive stalls trip `implement_stall` → `architect`. During real `implement`, `preflight --lease-pid "$$"` writes a lease under `.prodfp/leases/`. Details: [references/implement.md](./references/implement.md).
- **Slice contracts (`slice_missing`), T4 `architect_routing` & T3/T4 `tier_routing`:** always create or replace contracts via `circuit-breaker.py slice-init` (never hand-edit write-protected `$GITDIR/collab/slices/*.json`). Under `quality`, production changes without a slice block (`slice_missing`; directive before ship under `balanced`, still `HOLD` in `ship-gate.sh`). T4 (or missing/malformed tier) requires `architect` before `implement` or production edits/reviews (`architect_routing`); T3/T4 require `implement` before production edits/reviews (`tier_routing`). Tests, docs, config, and `test_paths` pass before `implement` (`tier` and `test_paths` lock at first touch).
- **Protected state, `PostToolUse` shell-write guard & push-gate hooks:** `breaker-hook.py` denies writes to protected control state (`$GITDIR/collab/{breakers,slices,evidence,sessions,critics,push-tokens,telemetry,.prodfp,main-broken.json,policy.json}`, `<root>/.ahoo-swarm.json`, installed `pre-push` hook, `~/.gemini/config/{private-denylist.txt,leak-allowlist.txt}`; `collab/runs/**` stays writable). Under any active guard, `PostToolUse` fingerprints production files and trips `shell_write_bypass` on shell edits (auto-clearing when reverted). `circuit-breaker.py install-hooks [--force]` installs the git `pre-push` token gate. Details: [references/policy-and-security.md](./references/policy-and-security.md).

Inspect and resolve from inside the repository, or with `--cwd <worktree>`:

```bash
./scripts/circuit-breaker.py policy --json            # active profile, source, switches, wired list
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

- **OS sandbox is the read-only boundary, not `--permission-mode plan`:** `claude-run.sh` uses `--permission-mode dontAsk`, `--safe-mode`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, `--strict-mcp-config`, sandbox `denyWrite` on `CWD` + `$GITDIR` + `--add-dir`, a before/after git tree SHA-256 fingerprint (`tree_modified` voids the receipt), and a `timeout`/`gtimeout`/Python3 process-group SIGINT+SIGKILL watchdog (never silently dropping `-t`).
- **Credential stores & review isolation are not readable, in every role:** `claude-run.sh` writes every denied path twice — `sandbox.filesystem.denyRead` (OS-level for Bash/child processes) and `permissions.deny` (`Read`/`Grep`/`Glob` via `//abs/path` and `//abs/path/**`) — covering `$RUNNER_STATE`, 18 standard user credential stores under `$HOME` plus env-relocated stores (`GRADLE_USER_HOME`, `KUBECONFIG`, `AWS_*`, `DOCKER_CONFIG`, `GH_CONFIG_DIR`) and optional `AHOO_SWARM_DENY_READ`, with bounded depth-3 / `MAX_ENTRIES = 1000` BFS symlink resolution. In `review`, `rereview`, and `audit`, it additionally denies `$GITDIR/collab`, `$STATE_DIR`, `$OUT`, foreign Claude session stores under `$CLAUDE_CONFIG_DIR`, and (in an isolated review tree) the author `$GITDIR`, author worktree, and `collab-*` bridge files. Full list, symlink rules, and caveats: [references/policy-and-security.md](./references/policy-and-security.md).
- **Run artifacts are owner-only (`0600`):** `settings.json`, `raw.json`, `stderr.log`, `receipt.json`, and `session_id` in `-o OUTDIR` (a run refused by the circuit breaker writes only `receipt.json`, and locks what an earlier run left there). Files that `claude` writes in the repository keep the normal umask.
- **Anti-downgrade & refusal handling:** `CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK=1` and `CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK=1` prevent Opus 5.6 from dropping to Opus 4.8; `claude-run.sh` unsets thinking-cap env vars, fails closed (`exit 64`) on Claude settings capping/disabling thinking ([references/policy-and-security.md](./references/policy-and-security.md)), and voids `wrong_model` via `modelUsage`. If a security review returns `status=refused`, do **not** reword to evade the classifier — route to `Gemini Neon (High)` and log disposition.
- **Resume mechanics:** `--resume` restores conversation history, **not** CLI flags; `claude-run.sh` re-passes all sandbox/tool/schema flags every round and logs `resume_gap_sec` so `retro.sh` separates >1h natural cache TTL expiration from prompt-driven cache invalidation. System prompts are snapshotted on turn 1, so put all Round 2+ instructions in stdin (`-p`).
- **Forbidden flags:** never use `--bare` (breaks OAuth sign-in), never pass `--bg` with `-p` (let Antigravity background the command), and never run `claude ultrareview` without explicit user approval (uploads branches; forbidden on private advisories).

## When this skill is wrong

When `claude` CLI flags, sandbox settings, or model aliases change so `doctor.sh` or `claude-run.sh` fails, or when a step here conflicts with the official Claude Code CLI behavior, go by the live CLI help and say so. If the plugin `ahoo-claude-swarm` is up to date, offer to report it for the user: an issue titled `[Skill] claude-collab: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
