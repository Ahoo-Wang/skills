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
./scripts/doctor.sh
```

It proves four invariants on this host: (1) sandboxed writes to the worktree fail under `--safe-mode`, (2) `--json-schema` works with `--tools Read,Bash`, (3) executable probes (`node -e` / shell) run inside the sandbox scratch dir, and (4) `SIGINT` produces a clean exit/result.

## 2. Quality-First Model & Effort Routing (Locked 2-Model Stack)

| Task | Role (`claude-run.sh`) | Model & Effort | Default Cap | Notes |
| :--- | :--- | :--- | :---: | :--- |
| Blank-slate architecture, state machines, protocols, full-backlog root-cause clustering | `architect` | `claude-opus-5-6` · **`xhigh`** | `$40` | Pair with `Gemini Neon (High)` critic. Escalate `-e max` only via `--resume` on one narrow unresolved invariant. |
| Medium-to-high complexity core logic implementation (Strategy B: multi-file state machines, compilers, query engines, codecs) | `implement` | `claude-opus-5-6` · **`xhigh`** | `$25` | `Neon High` prepares context pack + confirms red test first, then runs all build/test/coverage/lint gates on Opus's uncommitted diff. Simple/boilerplate/test/CI edits stay in `Neon High`. |
| Independent blind review (all tiers & surfaces) | `review` | `claude-opus-5-6` · **`xhigh`** | `$25` | Run against neutral checkout from `review-tree.sh` + `schemas/findings.json`. On high-risk surfaces, run `Neon High` critic in parallel (union merge). |
| Round 2+ delta re-review (`git range-diff`) | `rereview` (`-r <session_id>`) | `claude-opus-5-6` · **`xhigh`** | `$25` | Preserves 1h prompt cache and Round 1 call-graph model. |
| Cross-repo read-only downstream audit | `audit` (`-a <dir>`) | `claude-opus-5-6` · **`xhigh`** | `$25` | `--no-session-persistence`, sandbox `denyWrite` on external repo, `schemas/audit.json` confidentiality wall. |

Use `-b <USD>` to raise any cap when a massive monorepo campaign needs higher headroom. `claude-run.sh` enforces a strict allowlist (`claude-opus-5-6` at `xhigh` or explicit `max`); `claude-sonnet-5-6` and other models are retired by owner decision ([FrontierCode 2.0](https://cognition.com/frontiercode)) and rejected with exit `64`.

## 3. Standard Execution Flow

1. **Architect (`architect`):** assemble a concise English context pack (raw problem, contracts, invariants, and **previously refuted approaches with counterexamples** — never a preferred solution). Read [references/architect.md](./references/architect.md). Always put `-o "$OUT_DIR"` outside `-C "$WT"` (recommended: `"$(git rev-parse --git-common-dir)/collab/runs/<run-id>"`, which `reconcile.sh` also reads). When multiple workers share a repository, point `-C` at an isolated detached worktree (`git worktree add --detach` or `review-tree.sh`) instead of a mutable live checkout so concurrent checkouts never trigger a false `tree_modified` void.
   ```bash
   ./scripts/claude-run.sh architect -C "$WT" -p "$PROMPT_MD" -o "$OUT_DIR"
   ```
2. **Quality-First Core Implementer (`implement`):** confirm a failing reproduction test first, then pass allowed paths, exact signatures, and the red test command to Opus 5.6 `xhigh`. Pass `-l "$SLICE_JSON"` (requires `-C` in a git worktree and a valid `slice.json` with non-empty `allowed_paths`, otherwise exits `64` before calling `claude`) to machine-check tracked/untracked/committed edits (including initial commits and uncommitted edits on unborn repos) plus gitignored files matching `forbidden_paths` even when Claude fails via timeout/error/budget cap (`scope_check`: `"ok"` / `"violation"` / `"error"` and `scope_violated`: `true` / `false` / `null` in `receipt.json`; promotes `status=ok` to `scope_violation` or `scope_check_error` while preserving primary failure statuses; untracked nested git repositories are not descended into by outer `git status`). Read [references/implement.md](./references/implement.md).
   ```bash
   ./scripts/claude-run.sh implement -l "$SLICE_JSON" -C "$WT" -p "$PROMPT_MD" -o "$OUT_DIR"
   ```
   Verify all build, test, coverage, lint, and ABI gates **outside** `claude-run.sh`.
3. **Blind Review Round 1 (`review`):** materialize a neutral detached checkout (fetches `origin/<base>` when online, omits author commit prose, keeps the author's worktree unblocked, and persists `collab-branch` + `collab-base` in the review worktree's git admin dir so `claude-run.sh` records `branch` and computes `patch_id` against the exact same merge-base as `ship-gate.sh`), then run a brand-new sandboxed session with [schemas/findings.json](./schemas/findings.json). If reviewing a multi-commit branch directly without `review-tree.sh`, pass `-M origin/<base>` so `patch_id` matches `ship-gate.sh`. Read [references/review.md](./references/review.md).
   ```bash
   ./scripts/review-tree.sh "$AUTHOR_WT" origin/main "$REVIEW_WT"
   ./scripts/claude-run.sh review -B "$AUTHOR_BRANCH" -C "$REVIEW_WT" -s ./schemas/findings.json -p "$PROMPT_MD" -o "$OUT_R1"
   ```
   **Never `--resume` or `--fork-session` a reviewer from an architect or author session.**
4. **Warm Delta Re-Review Round 2+ (`rereview`):** refresh `$REVIEW_WT`, compute `git range-diff` between the two neutral commits, and resume the **same** Round 1 reviewer `session_id` within the 1-hour cache window:
   ```bash
   ./scripts/claude-run.sh rereview -r "$(cat "$OUT_R1/session_id")" -B "$AUTHOR_BRANCH" -C "$REVIEW_WT" -s ./schemas/findings.json -p "$DELTA_MD" -o "$OUT_R2"
   ```
5. **Cross-Repo Read-Only Audit (`audit`):** pass `-a <external_repo>` and [schemas/audit.json](./schemas/audit.json). Read [references/cross-repo.md](./references/cross-repo.md).
6. **Golden Bug Replay (`eval-replay.sh`):** register high-value historical bugs with `--file` and `--pattern` (`eval-replay.sh add ...`, metadata only—zero private code copied) and replay them before approving any prompt, schema, or routing iteration:
   ```bash
   ./scripts/eval-replay.sh run --all
   ```
   Pass `-T <tier>` (`T1-trivial`..`T4-high-risk`), `-S <slice-id>`, and `-B <branch>` to `claude-run.sh` whenever available so auto-mirrored telemetry stratifies and joins cleanly.

## 4. Non-Negotiable Runner Guardrails & CLI Pitfalls

- **OS sandbox is the read-only boundary, not `--permission-mode plan`:** `claude-run.sh` uses `--permission-mode dontAsk`, `--safe-mode`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, `--strict-mcp-config`, sandbox `denyWrite` on `CWD` + `$GITDIR` + `--add-dir`, a before/after git tree SHA-256 fingerprint (`tree_modified` voids the receipt), and a `timeout`/`gtimeout`/Python3 process-group SIGINT+SIGKILL watchdog (never silently dropping `-t`).
- **Anti-downgrade & refusal handling:** `CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK=1` and `CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK=1` prevent Opus 5.6 from silently dropping to Opus 4.8. `claude-run.sh` inspects `modelUsage` and voids `wrong_model`. If a security review returns `status=refused`, do **not** reword to bypass the classifier — route the review to `Gemini Neon (High)` and record that disposition.
- **Resume mechanics:** `--resume` restores conversation history, **not** CLI flags; `claude-run.sh` re-passes all sandbox/tool/schema flags every round and logs `resume_gap_sec` so `retro.sh` separates >1h natural cache TTL expiration from prompt-driven cache invalidation. System prompts are snapshotted on turn 1, so put all Round 2+ instructions in stdin (`-p`).
- **Forbidden flags:** never use `--bare` (breaks OAuth sign-in), never pass `--bg` with `-p` (let Antigravity background the command), and never run `claude ultrareview` without explicit user approval (uploads branches; forbidden on private advisories).

## When this skill is wrong

When `claude` CLI flags, sandbox settings, or model aliases change so `doctor.sh` or `claude-run.sh` fails, or when a step here conflicts with the official Claude Code CLI behavior, go by the live CLI help and say so. If the plugin `ahoo-claude-swarm` is up to date, offer to report it for the user: an issue titled `[Skill] claude-collab: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
