# Quality-First Bounded Implementation (`implement` — Strategy B)

`Claude Opus 5.6 (xhigh)` (`57.6%` on [FrontierCode 2.0](https://cognition.com/frontiercode)) substantially outperforms `Gemini Neon (High)` (`46.2%`) and strictly dominates `Sonnet 5.6 (xhigh)` (`52.1%`, retired by owner decision) on multi-file algorithmic and state-machine coding, while `Gemini Neon (High)` excels at fast orchestration, repo cartography, test execution, and build/CI loops.

## Ownership Split

| Change Class | Implementer | Gate Runner |
| :--- | :--- | :--- |
| Simple single-site bugfix, docs, test-only updates, boilerplate, build/CI config | **`Gemini Neon (High)`** directly | `Neon High` |
| Medium-to-high complexity core logic (multi-file state machines, compilers, query planners, codecs, subtle concurrency/storage fixes) | **`Claude Opus 5.6 (xhigh)`** (`claude-run.sh implement`) | **`Neon High`** (outside Claude CLI) |
| Review loop that trips in Round 2 or 3 (exit `76`, `required_action=implement`) | One **`Claude Opus 5.6 (xhigh)`** `implement` run with **all** open blockers; `architect` if the loop trips again after it | `Neon High` |
| Core slice where `implement` stalls twice on the same red test | Halt patching; return to **`Claude Opus 5.6 (xhigh)` `architect`** with refuted patch + counterexample | `Neon High` |

## Execution Contract

1. **Red-before-fix first (`Neon High`):** write and run the failing reproduction test on the unmodified base before calling `claude-run.sh implement`.
2. **Pre-`implement` Cross-Module Consumer Sweep (`Neon High`):** before invoking `claude-run.sh implement` on a `T3`/`T4` or multi-module slice, run a quick (~30s) reverse-dependency / grep sweep across sibling modules for affected SPI callers, downstream consumer tests, end-to-end harnesses, and shared test fixtures/helpers, and include those exact paths in both the `implement` prompt and `slice.json` `allowed_paths`. This prevents missing cross-module consumer tests from forcing avoidable R1/R2 review rounds.
3. **Tightly scoped English prompt:** pass only:
   - The approved architectural spec / exact target signatures.
   - Allowed file/module paths and forbidden paths.
   - The exact failing test file & failure output.
   - Instruction: "Apply minimal, clean production and test edits only; do NOT run full project builds, git commit, or git push; leave a clean uncommitted diff."
4. **Never burn Claude CLI on builds or formatting:** `Neon High` runs unit tests, integration tests, patch coverage, lint/detekt/prettier, and ABI checks outside `claude-run.sh` (recording each slice acceptance gate with `circuit-breaker.py test --gate <id>` on the clean committed tree), then commits cleanly for independent blind review (in a brand-new `review` session, never resumed from `implement`). `claude-run.sh` strictly locks every role to `claude-opus-5-6` · `--effort xhigh` (any other model or effort exits `64`).
5. **Self-correction rule:** if `Neon High` stalls twice on a simple red test → escalate to `Opus 5.6 (xhigh)` `implement`. If `Opus 5.6 (xhigh)` `implement` stalls twice on the same red test → return to `Opus 5.6 (xhigh)` `architect` instead of looping a third time.

## What `claude-run.sh` Enforces (Exit `76`)

- **T4 mandatory architecture (`architect_routing`):** when a `T4-high-risk` slice (or a slice with a missing or malformed tier) in `$GITDIR/collab/slices/*.json` matches the branch, a real, non-synthetic `architect` run is required **before** `implement` (exits `76` even before any file changes), production edits, or production reviews.
- **T3/T4 routing (`tier_routing`):** when a T3/T4 slice in `$GITDIR/collab/slices/*.json` matches the branch, its production source changes are reviewed only after a real, successful `implement` run; one that failed or was synthetic does not count. `Neon High` may edit tests, docs, build configuration, and whatever `test_paths` in the slice file declares before that, which is how the red reproduction test gets written. Declare `test_paths` before the first run or refusal: later changes of it are ignored. After the `implement` run, small follow-up edits do not bring the guard back.
- **Verify before the next `implement` (`implement_unverified`) and tree-bound gate evidence:** after a successful run, record a gate from inside the worktree, or run a review. Until then another `implement` is refused without launching `claude`:
  ```bash
  ./scripts/circuit-breaker.py test --gate <id> --cwd "$WT"          # runs slice acceptance gate and writes tree-bound evidence
  ./scripts/circuit-breaker.py test --cwd "$WT" -- <gate command>    # ad-hoc breaker verification only (writes NO ship evidence)
  ```
  Both exit with the code of the gate. `test --gate <id>` runs the slice's structured `{id, argv}` directly without a shell and writes evidence only when the tree is clean before and unchanged (no tracked edits, same `HEAD`) afterwards; pass `--merged --base origin/<base>` when the base branch moved in a file this branch also changes (`needs_merged_tree`). `pass` clears the red-gate record, the stalls, and any directive (non-blocking) breaker, and records `tests.head` and `tests.tree`; a blocking breaker stays with its stalls until its `required_action` ran.
- **Session-origin lock:** `implement -r <sid>` only resumes an `implement` session (resuming a `review` session exits `64`).
- **Two stalls go to `architect` (`implement_stall`):** a stall is a gate that is still red when the next `implement` starts, a run that timed out or failed after it had cost something, a `scope_violation`, or a fix whose review is blocked again. So `implement` → red → `implement` → red refuses the third `implement` and asks for `architect`. A run that failed at zero cost, such as an `api_error`, is no stall, and one red gate counts once. Fixes whose review is blocked again are counted on their own as well: green gates in between do not forgive them, an approved review does.
- **`scope_violation`:** the first one opens a breaker that asks for another `implement` run, or for `architect` when an `implement` fix already ran. A second stall of any kind makes it `architect`. Revert the edits outside `allowed_paths` before the next run.
- **Review loops come here first:** `round2_no_progress`, `round2_same_file`, and `round3_non_convergence` ask for one `implement` run ([review.md](./review.md)). A successful run clears the breaker; if the loop trips again after it, `architect` is next.
