# CI Failure Triage & `gate_escape` Feedback

Always inspect the failing CI job logs before deciding how to act—never rerun blindly.

## 1. Classify Every Failure

| Class | Signal | Immediate Action |
| :--- | :--- | :--- |
| **Transient infra flake** | Spot runner preemption, registry/Maven 429, transient container pull timeout, single isolated known unrelated flake | Rerun failed jobs only: `gh run rerun <run-id> --failed`. Record `ci_failure_class="flake"`. |
| **Deterministic `main` regression** | Same test/build check fails across `>= 2` independent PRs or reproduces cleanly on `origin/main` | Stop all blind reruns immediately. Broadcast `MAIN-BROKEN <sha> <symptom> <owner>` to sibling coordinators, inspect recent `origin/main` commits, and land a surgical P0 unblock PR. |
| **PR-specific defect (`gate_escape`)** | Compilation error, missed ABI dump, patch coverage `< threshold`, detekt/lint failure, PR Safety formatting error, doc byte-ceiling breach, or real regression introduced by this PR | Disable auto-merge (`gh pr merge <pr> --disable-auto`), fix & verify locally, re-review delta if code changed, single force-push (`--force-with-lease`), update review SHA, re-enable SHA-pinned auto-merge, and log `first_push_green=false` + `ci_failure_class="<exact-gate>"` via `record-outcome.sh`. |

## 2. Closing the Loop

During `retro.sh`, any `gate_escape` class that occurred `>= 2` times triggers a concrete proposal to add that exact check to the local pre-push checklist or `ship-gate.sh`.
