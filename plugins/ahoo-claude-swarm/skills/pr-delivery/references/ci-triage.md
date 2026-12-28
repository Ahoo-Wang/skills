# CI Failure Triage & `gate_escape` Feedback

Always inspect the failing CI job logs before deciding how to act—never rerun blindly.

## 1. Classify Every Failure

| Class | Signal | Immediate Action |
| :--- | :--- | :--- |
| **Transient infra flake** | Spot runner preemption, registry/Maven 429, transient container pull timeout, single isolated known unrelated flake | Rerun failed jobs only: `gh run rerun <run-id> --failed`. Record `ci_failure_class="flake"`. |
| **Deterministic `main` regression** | Same test/build check fails across `>= 2` independent PRs or reproduces cleanly on `origin/main` | Stop all blind reruns immediately. Hold the pushes of every lane with `circuit-breaker.py main-broken arm --base <base> --sha <sha> --symptom "<symptom>" --owner "<owner>"`, broadcast `MAIN-BROKEN <sha> <symptom> <owner>` to sibling coordinators, ship the surgical P0 unblock PR with `AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1`, and run `circuit-breaker.py main-broken clear --reason "<reason>"` immediately once the unblock PR merges. |
| **PR-specific defect (`gate_escape`)** | Compilation error, missed ABI dump, patch coverage `< threshold`, detekt/lint failure, PR Safety formatting error, doc byte-ceiling breach, or real regression introduced by this PR | Fix & verify locally (`circuit-breaker.py test --gate <id>`), complete required review (`rereview` + fresh `review` if `fresh_review_required` applies) and `record-critic` if needed, then update the PR atomically via `ship.sh --update <pr> [--force-with-lease] <base> <receipt.json>` (disables auto-merge, runs `ship-gate.sh`, pushes with a one-time token & lease, posts a clean update comment, and re-enables auto-merge if it was on), and log `first_push_green=false` + `ci_failure_class="<exact-gate>"` via `record-outcome.sh`. |

`circuit-breaker.py` is `claude-collab/scripts/circuit-breaker.py`; run it from any worktree of the repository. It replaces `main-broken.json` atomically and logs each `arm` and `clear` to `breaker_events.jsonl`, so never write or delete that file by hand.

- `record-outcome.sh -x main_regression` arms nothing. While `main-broken.json` does not exist, it prints the exact `main-broken arm` command, with base and SHA filled in as a guess: check both before you run it.
- `AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1` bypasses `main-broken.json` only. An open circuit breaker of the branch, the slice, or the repository still holds the unblock PR.

## 2. Closing the Loop

During `retro.sh`, any `gate_escape` class that occurred `>= 2` times triggers a concrete proposal to add that exact check to the local pre-push checklist or `ship-gate.sh`.
