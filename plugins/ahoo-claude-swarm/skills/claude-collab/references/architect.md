# Blank-Slate Architecture & Root-Cause Clustering (`architect`)

Use `claude-run.sh architect` (strictly `claude-opus-5-6`, `--effort xhigh`, default cap `$40`, default limit `60m`; any other model or effort exits `64`) for cross-module changes, core state machines, concurrency/leases/locks, auth/security boundaries, serialization/protocol/schema contracts, storage/query semantics, all `T4-high-risk` slices, evidence-triggered `T3` slices, and full-backlog root-cause clustering.

## Prompt Construction Rules (English Only)

1. **Zero solution anchoring:** present the raw problem statement, existing SPI/API/TCK contracts, repository redlines (`AGENTS.md` / `CONTRIBUTING.md`), and non-negotiable invariants. Do **not** propose your preferred design.
2. **Pass refuted approaches as facts:** if an earlier design or draft was already falsified, include the refuted approach **and its exact counterexample** so Opus does not rediscover a dead end.
3. **Require 4 concrete sections in the output:**
   - Minimal conceptual design & exact signatures (prefer clean pre-GA architecture over legacy shims whenever callers can adapt).
   - Full Cartesian state, interleaving, failure-recovery, security, and rolling-upgrade matrix.
   - Trade-offs and explicit owner-decision check (halt at zero code cost if repo rules require owner sign-off).
   - Exact red-before-fix reproduction and contract test matrix.
4. **Skip `--json-schema` for `architect`:** long-form architectural prose and tables degrade inside rigid JSON schemas.

## Design Rules for Gates, Guards & Wrappers

Put these into the prompt whenever the design holds a check that decides whether something may run, ship, or pass:

1. **Never decide a security question by interpreting shell or program text.** Accept only an exact literal, a constant block that is compared as a whole, or behavior that was observed at run time. Whether git runs a hook is shown by `git push --dry-run`, not by reading the hook.
2. **At the third fix for the same root cause, remove the premise.** A check that needs one more parser layer, option table, or special case for the same reason as twice before rests on something it cannot know. Ask what has to be true for the check to be needed at all, and design that away.
3. **A wrapper fails closed when its child is missing, truncated, or empty.** An interpreter exits `0` on an empty file, so an exit code of `0` alone proves nothing. Require a completion marker that the child prints last, or a result that only a whole run can produce.

## Cross-Family Adversarial Design Loop

For foundational architectural changes, run a fast `Gemini Neon (High)` heterogeneous critic against Opus's blueprint before writing code. Feed any concrete counterexample back into the **same** Opus session via `--resume` (`claude-run.sh architect -r <session_id> ...`) so Opus revises with full context at `--effort xhigh`. Never pass `-e max` (rejected with exit `64`), and never resume a non-`architect` session as `architect`.

## Mandatory Architecture Gate (`architect_routing`) & Circuit Breaker

`T4-high-risk` slices (and slices with missing or malformed tiers), slices declaring `requires_architect: true` (`slice-init --requires-architect`), and unrouted effective `T3` slices with architect evidence (`control`/`security`/`infra` sensitive config, high-risk surface tokens such as auth/crypto/lock/fsm/migration/protocol, or `>= 3` manifest modules / `>= 4` top-level directories) **require** a real, non-synthetic `architect` run before any `implement` run, production-grade edit, or production review (`architect_routing`, exit `76` / hook deny). T3 evidence applies only while the slice is unrouted (evidence appearing after `implement` raises the tier floor without demanding a retroactive design). Any successful, non-synthetic `architect` run on the slice sets `arch_routed` even when no breaker is open, unlocking the next stage (`tier_routing` → `implement`).

`claude-run.sh` also exits `76` with `required_action=architect`, and refuses `implement`, `review`, and `rereview` until it ran, after:

- a review with the verdict `escalate_architecture`, in any round;
- `implement_stall`: two non-continuation stalls of `implement`, such as a gate still red after two runs, two paid failures, or two fixes that each end in a blocked review;
- `implement_runaway`: three consecutive `implement` continuations (`timeout` or `error_max_budget_usd`; continuations 1–2 print `IMPLEMENT_CONTINUES n/3` and do not increment `stalls`);
- a review loop that trips again (including `new_severe_blocker`) although an `implement` fix already ran;
- a `scope_violation` that is the second stall, or that follows such a fix.

Give the refuted patches and their counterexamples to the prompt as facts (rule 2 above): the open findings are in the `raw.json` next to the receipt that tripped.

**What a successful `architect` run resolves:**

- On a `T4-high-risk` slice or an evidence-triggered `T3` / `requires_architect` slice (declared via `circuit-breaker.py slice-init`), it satisfies `architect_routing` (`arch_routed = "architect"`), whether or not a breaker was OPEN, and clears `continuation`. On `T4-high-risk`, if the slice had no prior `arch_routed` mark (for example, a T3 slice elevated to T4), that first T4 design also clears `routed = null` (and `implement.pending = null`), requiring a post-design `implement` run.
- With a breaker OPEN on the scope (or an inherited blocking breaker from a carried ancestor commit), it clears the breaker and `continuation`, starts a new review cycle, marks lineage rework (`architect`, which triggers `fresh_review_required`; a first design of a T4 slice is not rework), and resets `routed = null` on the active routed slice so `implement` has to build the revised design before the next review. Only a **blocking** non-`manual` breaker settles `findings_ledger`; a non-blocking `directive` or `manual` breaker preserves open findings.
- With nothing OPEN (and after the first T4 design), it leaves the review cycle and `routed` as they are.
- It does not resolve `required_action=doctor`; only a passing `doctor.sh` does.

**Detached worktrees:** pass `-B <branch>` (for example `-B feat/x`) whenever `-C` points at a detached worktree while a blocking breaker is OPEN. It names the breaker that the run is to clear; without any name for the scope `claude-run.sh` exits `64`.

```bash
./scripts/claude-run.sh architect -B feat/x -C "$WT" -p "$PROMPT_MD" -o "$OUT_DIR"
```

**Never beside a running `implement` (exit `64`):** `architect` reads the tree for a long time, and an edit by somebody else in the meantime voids its receipt (`tree_modified`) and stops the whole repository until `doctor.sh` passes. So `claude-run.sh architect` refuses to start when both are true:

1. a branch is checked out in `-C` (`HEAD` is attached), and
2. an `implement` run is at work in that same worktree. It holds a lock (`flock`) on the git directory of the worktree, which ends with the process, so nothing stale is left behind.

Everything else starts as before: a detached worktree, a branch on which no `implement` runs, whether its tree is clean or not, and an `implement` in another worktree. The guard looks once, before launch. It does not see a worker that edits by hand, nor an `implement` that starts after `architect` did. While others may write there, give `architect` a worktree of its own:

```bash
git worktree add --detach "$ARCH_WT" feat/x
./scripts/claude-run.sh architect -B feat/x -S <slice-id> -C "$ARCH_WT" -p "$PROMPT_MD" -o "$OUT_DIR"
```
