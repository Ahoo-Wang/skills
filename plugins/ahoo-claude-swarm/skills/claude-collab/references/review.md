# Zero-Bias Blind Review & Warm Delta Re-Review (`review` / `rereview`)

## Round 1 — Brand-New Blank Blind Review

1. **Materialize a neutral detached checkout** (omits author commit prose from the reviewed commit and frees the author's worktree):
   ```bash
   ./scripts/review-tree.sh "$AUTHOR_WT" origin/main "$REVIEW_WT"
   ```
2. **Start a brand-new, zero-history sandboxed session** (`--safe-mode`, auto-memory off, write-denied sandbox, `schemas/findings.json`):
   - All review tiers & surfaces: `claude-opus-5-6` · `xhigh` (default; `claude-sonnet-5-6` is deprecated).
   - **Never `--resume` or `--fork-session` a reviewer from an architect or author session.**
3. **Prompt contents (English only):**
   - Issue/task contract, "read repository `AGENTS.md` / redlines first", and explicit attack surfaces (auth/tenant bypass, payload/secret log leaks, concurrency/cancellation/fatal-error propagation, cross-version parity, modified-assertion audit, sibling call-site sweep).
   - **Omit the author's self-justification and design prose** to eliminate confirmation bias.
   - Require executable probes (`node -e`, `jshell`, truth-table/mutation checks inside the sandbox scratch dir) whenever feasible, and require `checked_sound` + `not_checked` transparency.
4. **Approval is decided by `receipt.json`, not prose:** `status == "ok"`, `verdict == "approved"`, AND `open_blocking == 0` (every finding with `severity != "minor"` must be `fixed` or `withdrawn`).

## Dual-Model Heterogeneous Review (High-Risk Surfaces)

For concurrency, auth/security, storage consistency, and serialization/protocol changes, run **`Claude Opus 5.6 (xhigh)`** and **`Gemini Neon (High)`** in parallel, blind to each other. Merge findings by **union, never by vote**: a concrete counterexample from either model blocks approval.

If Opus returns `status=refused` on a security review, do **not** reword the prompt to evade the classifier; route the review cleanly to `Gemini Neon (High)` and document the disposition.

## Round 2+ — Warm `--resume` Delta Re-Review

1. Update `$REVIEW_WT` via `review-tree.sh` and generate `git range-diff` between the previous neutral commit and the new neutral commit.
2. Invoke `claude-run.sh rereview -r "$(cat "$OUT_R1/session_id")" -C "$REVIEW_WT" -s ./schemas/findings.json -p "$DELTA_MD" -o "$OUT_R2"` within the 1-hour cache window.
3. Put the `range-diff` and every prior finding ID's disposition in stdin (`$DELTA_MD`); require Opus to check for secondary "fix A breaks B" regressions and emit updated statuses for every prior ID.
4. **Circuit breaker:** `claude-run.sh` counts the rounds itself through `circuit-breaker.py` and exits `76` when the loop does not converge. Stop patching then, and do what `required_action` in `receipt.json` (and on stderr) says.

**1-Hour Prompt-Cache TTL Budget (`< 50 min` target):** keeping a warm `--resume` `rereview` within the 1-hour prompt-cache window preserves prompt-cache hits (target `>= 80%` in `swarm-coordination/references/kpis.md`) and avoids cold cache re-warming. After fixing blockers, run fast targeted module tests first and dispatch `rereview` within `< 50 min`; run slow full-repository, Docker, or cross-module suites in parallel or once R1/R2 blockers converge (and always before `ship-gate.sh`).

## When the Loop Trips (Exit `76`)

A round is one reviewed state of the tree: several reviews of the same tree count as one, and a changed tree or an uncommitted change makes a new one (only edits inside a file that is still untracked go unnoticed). A round converges only when every review in it is `approved` with no open blocker, so a review without `-s ./schemas/findings.json` never does.

| Rule | Trips when | Goes to |
| :--- | :--- | :--- |
| `round2_no_progress` | Round 2 has at least as many open blockers as Round 1 | `implement` first |
| `round2_same_file` | Round 2 has more than half as many as Round 1, and a new one lies in a file that was blocked before | `implement` first |
| `round3_non_convergence` | Round 3 has not converged | `implement` first |
| `escalate_architecture` | any review returns that verdict, in any round | `architect` at once |

- **`implement` first:** hand **all** open blockers to one bounded `implement` run instead of patching them one by one. A successful run clears the breaker and starts a new cycle of rounds.
- **`architect` second:** if an `implement` fix already ran and the loop trips again, the same rules ask for `architect`. The run that built the slice before its first review is no such fix. Two fixes in a row that each end in a blocked review trip `implement_stall`, which goes there as well.

Tell the two kinds of `76` apart by stdout:

- `ok <receipt>`: the review ran and its findings count, but it tripped the breaker (`circuit_breaker.phase == "record"`). Use its findings for the `implement` run.
- `breaker_refused <receipt>`: refused before launch, so there are no findings (`circuit_breaker.phase == "preflight"`, zero cost). Resolve the breaker instead of calling again.

**T3/T4 slices (`tier_routing`):** when a T3/T4 slice in `$GITDIR/collab/slices/*.json` matches the branch, `review` and `rereview` are refused with `76` as long as production source files changed without a successful `implement` run. Diffs that only touch docs, configuration, or tests pass. If the guard cannot tell what changed, it refuses as well: pass `-M origin/<base>`. An explicit, valid base branch replaces the default branch as the comparison base when it is distinct from `HEAD` (e.g. `develop`, `origin/release/1.0`) or remote-backed. Relative revisions, tags, raw commits, the current branch, `-M HEAD`, a `-M` that does not resolve, and a local throwaway branch at `HEAD` that hides committed history never narrow the change: the guard still counts everything since the default branch, or fails closed.
