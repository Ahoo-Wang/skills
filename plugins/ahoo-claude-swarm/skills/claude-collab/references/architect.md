# Blank-Slate Architecture & Root-Cause Clustering (`architect`)

Use `claude-run.sh architect` (`claude-opus-5-6`, `--effort xhigh`, default cap `$40`) for cross-module changes, core state machines, concurrency/leases/locks, auth/security boundaries, serialization/protocol/schema contracts, storage/query semantics, and full-backlog root-cause clustering.

## Prompt Construction Rules (English Only)

1. **Zero solution anchoring:** present the raw problem statement, existing SPI/API/TCK contracts, repository redlines (`AGENTS.md` / `CONTRIBUTING.md`), and non-negotiable invariants. Do **not** propose your preferred design.
2. **Pass refuted approaches as facts:** if an earlier design or draft was already falsified, include the refuted approach **and its exact counterexample** so Opus does not rediscover a dead end.
3. **Require 4 concrete sections in the output:**
   - Minimal conceptual design & exact signatures (prefer clean pre-GA architecture over legacy shims whenever callers can adapt).
   - Full Cartesian state, interleaving, failure-recovery, security, and rolling-upgrade matrix.
   - Trade-offs and explicit owner-decision check (halt at zero code cost if repo rules require owner sign-off).
   - Exact red-before-fix reproduction and contract test matrix.
4. **Skip `--json-schema` for `architect`:** long-form architectural prose and tables degrade inside rigid JSON schemas.

## Cross-Family Adversarial Design Loop

For foundational architectural changes, run a fast `Gemini Neon (High)` heterogeneous critic against Opus's blueprint before writing code. Feed any concrete counterexample back into the **same** Opus session via `--resume` (`claude-run.sh architect -r <session_id> ...`) so Opus revises with full context. Escalate to `-e max` only when a single narrow formal/concurrency invariant remains unresolved.

## When the Circuit Breaker Asks for `architect`

`claude-run.sh` exits `76` with `required_action=architect`, and refuses `implement`, `review`, and `rereview` until it ran, after:

- a review with the verdict `escalate_architecture`, in any round;
- `implement_stall`: two stalls of `implement`, such as a gate still red after two runs, two timeouts, or two fixes that each end in a blocked review;
- a review loop that trips again although an `implement` fix already ran;
- a `scope_violation` that is the second stall, or that follows such a fix.

Give the refuted patches and their counterexamples to the prompt as facts (rule 2 above): the open findings are in the `raw.json` next to the receipt that tripped.

**What a successful `architect` run resolves:**

- With a breaker OPEN on the scope, it clears the breaker, starts a new review cycle, and resets the routing of the active T3/T4 slice (`routed = null`), so `implement` has to build the revised design before the next review.
- With nothing OPEN, it leaves the review cycle and the routing as they are.
- It does not resolve `required_action=doctor`; only a passing `doctor.sh` does.

**Detached worktrees:** pass `-B <branch>` (for example `-B feat/x`) whenever `-C` points at a detached worktree while a blocking breaker is OPEN. It names the breaker that the run is to clear; without any name for the scope `claude-run.sh` exits `64`.

```bash
./scripts/claude-run.sh architect -B feat/x -C "$WT" -p "$PROMPT_MD" -o "$OUT_DIR"
```
