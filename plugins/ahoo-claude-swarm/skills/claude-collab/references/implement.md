# Quality-First Bounded Implementation (`implement` — Strategy B)

`Claude Sonnet 5.6 (xhigh)` (`52.1%` FrontierCode 2.0) outperforms `Gemini Neon (High)` (`46.2%`) on multi-file algorithmic and state-machine coding, while `Gemini Neon (High)` excels at fast orchestration, repo cartography, test execution, and build/CI loops.

## Ownership Split

| Change Class | Implementer | Gate Runner |
| :--- | :--- | :--- |
| Simple single-site bugfix, docs, test-only updates, boilerplate, build/CI config | **`Gemini Neon (High)`** directly | `Neon High` |
| Medium-to-high complexity core logic (multi-file state machines, compilers, query planners, codecs, subtle concurrency/storage fixes) | **`Claude Sonnet 5.6 (xhigh)`** (`claude-run.sh implement`) | **`Neon High`** (outside Claude CLI) |
| Small, proof-like formal core where Sonnet stalls twice on the same red test | Escalate to **`Claude Opus 5.6 (xhigh)`** (`architect` first, then `-m claude-opus-5-6` if needed) | `Neon High` |

## Execution Contract

1. **Red-before-fix first (`Neon High`):** write and run the failing reproduction test on the unmodified base before calling `claude-run.sh implement`.
2. **Tightly scoped English prompt:** pass only:
   - The approved architectural spec / exact target signatures.
   - Allowed file/module paths and forbidden paths.
   - The exact failing test file & failure output.
   - Instruction: "Apply minimal, clean production and test edits only; do NOT run full project builds, git commit, or git push; leave a clean uncommitted diff."
3. **Never burn Claude CLI on builds or formatting:** `Neon High` runs unit tests, integration tests, patch coverage, lint/detekt/prettier, and ABI checks outside `claude-run.sh`, then commits cleanly for independent blind review.
4. **Self-correction rule:** if `Neon High` stalls twice on a simple red test → escalate to `Sonnet 5.6 (xhigh)`. If `Sonnet 5.6 (xhigh)` stalls twice on the same red test → escalate to `Opus 5.6 (xhigh)` `architect` instead of looping a third time.
