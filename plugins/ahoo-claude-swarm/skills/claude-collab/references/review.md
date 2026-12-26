# Zero-Bias Blind Review & Warm Delta Re-Review (`review` / `rereview`)

## Round 1 — Brand-New Blank Blind Review

1. **Materialize a neutral detached checkout** (omits author commit prose from the reviewed commit and frees the author's worktree):
   ```bash
   ./scripts/review-tree.sh "$AUTHOR_WT" origin/main "$REVIEW_WT"
   ```
2. **Start a brand-new, zero-history sandboxed session** (`--safe-mode`, auto-memory off, write-denied sandbox, `schemas/findings.json`):
   - Standard & high-risk behavioral changes: `claude-opus-5-6` · `xhigh` (default).
   - Pure docs, tests, or mechanical zero-behavior edits: `-m claude-sonnet-5-6` · `xhigh` (escalate immediately to Opus if any runtime/contract behavior changed).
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
4. **Circuit breaker:** if Round 2 introduces a new blocker on the *same* invariant, or Round 3 still fails to converge, halt patching and escalate back to `architect`.
