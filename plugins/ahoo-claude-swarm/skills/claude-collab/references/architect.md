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
