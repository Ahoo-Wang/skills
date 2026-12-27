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
./scripts/doctor.sh [-C REPO]
```

It requires `bash`, `jq`, `git`, `shasum`, `uuidgen`, `python3`, `claude`, and `timeout` or `gtimeout`. It checks five invariants on this host: (1) sandboxed writes to the worktree fail under `--safe-mode`, (2) `--json-schema` works with `--tools Read,Bash`, (3) executable probes (`node -e` / shell) run inside the sandbox scratch dir, (4) `SIGINT` produces a clean exit/result, and (5) a live canary probe of the read denial: a dummy secret is committed inside the throwaway repository, where nothing but the rules of [section 5](#5-non-negotiable-runner-guardrails--cli-pitfalls) keeps `claude` from it. `claude` tries to read it once with `Read` and once with `Bash`, has to report a denial for each of the two, and the random canary in that file must not turn up in `raw.json` or `stderr.log`.

Run it as well whenever `claude-run.sh` reports `required_action=doctor`: a `wrong_model` or `tree_modified` run opens the repository-level `cli_integrity` breaker, which refuses every role on every branch. A passing `doctor.sh` clears it for the repository of the current directory (or of `-C REPO`), but only when no newer trip occurred while it ran; otherwise it prints `STILL_OPEN` and why. Outside a git repository this step is skipped.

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

Every run, finished or refused, prints one line, `<status> <receipt.json>`, and exits `0` only when the status is `ok` and no circuit breaker is in the way. Exit `76` is the circuit breaker: stop and do what stderr says ([section 4](#4-circuit-breaker--complexity-routing-guard)).

1. **Architect (`architect`):** assemble a concise English context pack (raw problem, contracts, invariants, and **previously refuted approaches with counterexamples** — never a preferred solution). Read [references/architect.md](./references/architect.md). Always put `-o "$OUT_DIR"` outside `-C "$WT"` (recommended: `"$(git rev-parse --git-common-dir)/collab/runs/<run-id>"`, which `reconcile.sh` also reads). When multiple workers share a repository, point `-C` at an isolated detached worktree (`git worktree add --detach` or `review-tree.sh`) instead of a mutable live checkout so concurrent checkouts never trigger a false `tree_modified` void.
   ```bash
   ./scripts/claude-run.sh architect -C "$WT" -p "$PROMPT_MD" -o "$OUT_DIR"
   ```
2. **Quality-First Core Implementer (`implement`):** confirm a failing reproduction test first, then pass allowed paths, exact signatures, and the red test command to Opus 5.6 `xhigh`. Pass `-l "$SLICE_JSON"` (requires `-C` in a git worktree and a valid `slice.json` with non-empty `allowed_paths`, otherwise exits `64` before calling `claude`) to machine-check tracked/untracked/committed edits (including initial commits and uncommitted edits on unborn repos) plus gitignored files matching `forbidden_paths` even when Claude fails via timeout/error/budget cap (`scope_check`: `"ok"` / `"violation"` / `"error"` and `scope_violated`: `true` / `false` / `null` in `receipt.json`; promotes `status=ok` to `scope_violation` or `scope_check_error` while preserving primary failure statuses; untracked nested git repositories are not descended into by outer `git status`). Read [references/implement.md](./references/implement.md).
   ```bash
   ./scripts/claude-run.sh implement -l "$SLICE_JSON" -C "$WT" -p "$PROMPT_MD" -o "$OUT_DIR"
   ```
   Verify all build, test, coverage, lint, and ABI gates **outside** `claude-run.sh`, and record the deciding one, because a second `implement` is refused until something was verified:
   ```bash
   ./scripts/circuit-breaker.py test --cwd "$WT" -- <gate command>
   ```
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
   Pass `-T <tier>` (`T1-trivial`..`T4-high-risk`), `-S <slice-id>`, and `-B <branch>` to `claude-run.sh` whenever available so auto-mirrored telemetry stratifies and joins cleanly. Without `-S`, the id is the `slice_id` of the `-l` file. When a slice of the branch matches, the receipt gets the tier of that slice, with a warning if `-T` says otherwise.

## 4. Circuit Breaker & Complexity Routing Guard

Inside a git repository, `claude-run.sh` asks [circuit-breaker.py](./scripts/circuit-breaker.py) (standard library only, run as `python3 -B -I -S`) before it launches `claude`, and reports the outcome back afterwards. The state lies in `$GITDIR/collab/breakers/`, is shared by all worktrees, and follows the branch, its slice ids, and its review sessions, so omitting `-S` or resuming an old session does not get around it. Nor does `-B`: a run counts for the branch that is checked out in `-C`, and a different `-B` only adds the open breakers of that branch. On a detached HEAD (except in a tree of `review-tree.sh`, which knows its branch), `-B` names the branch.

| stdout | Exit | Meaning |
| :--- | :---: | :--- |
| `ok <receipt>` | `0` | The run finished and nothing blocks. |
| `ok <receipt>` | `76` | The run finished and its result counts, but it tripped a blocking breaker or found one that another run had opened meanwhile. |
| `<status> <receipt>` | `76` | The run failed and tripped a breaker: `wrong_model`, `tree_modified`, `scope_violation`, or an `implement` run that stalled for the second time. |
| `breaker_refused <receipt>` | `76` | Refused before launch: `claude` never started, zero cost, not logged to `runs.jsonl`. |
| `<status> <receipt>` | `1` | The run failed by itself (`timeout`, `api_error`, ...), or its outcome could not be recorded (`CIRCUIT_BREAKER_RECORD_FAILED` on stderr). |
| empty | `64` | Usage error, or ambiguous scope: a blocking breaker is OPEN in the repository and a detached HEAD without `-B`, `-S`, or a known `-r` does not tell whether it applies. Pass `-B <branch>`. |

`receipt.json` holds the details in `circuit_breaker`: `phase` (`preflight` or `record`), `synthetic`, `state` (`CLOSED`, `OPEN`, `GUARD`, `UNAVAILABLE`), `tripped`, `rule`, `required_action`, `round`, `cycle_id`, `reason`, `scope_key`, `breaker_file`, and `routing`. Outside a git repository nothing is guarded, and the state is `UNAVAILABLE`.

On exit `76`, never retry or reword the same call. stderr names the rule and the command that resolves it: `CIRCUIT_BREAKER_OPEN` for a stored breaker, `CIRCUIT_BREAKER_GUARD` for a rule that is checked anew on every call.

| `required_action` | Refused meanwhile | Opened by |
| :--- | :--- | :--- |
| `implement` | `review`, `rereview` | Round 2 regression, Round 3 non-convergence, first `scope_violation` |
| `architect` | `implement`, `review`, `rereview` | `escalate_architecture`, `implement_stall`, a second `scope_violation`, or any of the above once an `implement` fix already ran |
| `doctor` | every role | `wrong_model`, `tree_modified` |

- **Review loops go to `implement` first:** when Round 2 regresses or Round 3 still has open blockers, hand all of them to **one** bounded `implement` run. If the loop trips again after that fix, the breaker asks for `architect`. Rules: [references/review.md](./references/review.md).
- **No blind `implement` series (`implement_unverified`):** after a successful `implement`, the next one is refused until a review ran or a gate was recorded with `circuit-breaker.py test -- <gate command>`. A `pass` clears the red-gate record, the stalls counted so far (unless a blocking breaker is open), and any directive (non-blocking) breaker. When the gate is still red after two `implement` runs in a row, the third is refused as `implement_stall`, which goes to `architect`. Details: [references/implement.md](./references/implement.md).
- **T3/T4 slices need a real `implement` run (`tier_routing`):** a slice file in `$GITDIR/collab/slices/*.json` whose `branch` matches and whose `tier` is T3 or T4 activates this guard; `-T` alone never does. `review` and `rereview` are refused while production source files changed without a successful `implement` run. Changes of docs, configuration, and tests pass; `test_paths` in the slice file declares test directories with unusual names, and like `tier` it is locked by the first run or refusal. The change is measured from the default branch, or from an explicit, valid base branch in `-M` that is distinct from `HEAD` (e.g. `develop`, `origin/release/1.0`) or remote-backed; without a default branch, from the oldest of `-M`, `base_sha` of the slice, and `collab-base`. Relative revisions, tags, raw commits, the current branch, `-M HEAD`, a `-M` that does not resolve, and a local throwaway branch at `HEAD` that hides committed history never narrow the change: the guard still counts everything since the default branch, or fails closed.

Inspect and resolve from inside the repository, or with `--cwd <worktree>`:

```bash
./scripts/circuit-breaker.py status --open            # what is open, and what resolves it; --json for scripts
./scripts/circuit-breaker.py test -- <gate command>   # runs it, records pass or red, exits with its code
./scripts/circuit-breaker.py arm --scope branch:feat/x --action architect --reason "<why>"
./scripts/circuit-breaker.py override --scope branch:feat/x --reason "<why>" [--slice s-1]
./scripts/circuit-breaker.py main-broken arm --base main --sha <sha> --symptom "<symptom>" --owner <owner>
./scripts/circuit-breaker.py main-broken clear --reason "<why>"
```

- **`override` is a decision of the user, never yours.** Run it only when they explicitly said so, with their reason. It waives one thing per call: the open breaker (the counters stay, so the next blocked review trips again), else a corrupt state file (moved aside, not deleted), else the missing `implement` run of a T3/T4 slice (`--scope slice:s-1` finds the branch by itself).
- **Synthetic runs (`AHOO_SWARM_NO_TELEMETRY=1`)** still stop at a stored OPEN breaker, but bypass the `GUARD` rules, record nothing, and trip nothing. Their receipts say `synthetic: true`: never ship on one.

## 5. Non-Negotiable Runner Guardrails & CLI Pitfalls

- **OS sandbox is the read-only boundary, not `--permission-mode plan`:** `claude-run.sh` uses `--permission-mode dontAsk`, `--safe-mode`, `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, `--strict-mcp-config`, sandbox `denyWrite` on `CWD` + `$GITDIR` + `--add-dir`, a before/after git tree SHA-256 fingerprint (`tree_modified` voids the receipt), and a `timeout`/`gtimeout`/Python3 process-group SIGINT+SIGKILL watchdog (never silently dropping `-t`).
- **Credential stores are not readable, in every role:** `claude-run.sh` writes each path below into the `settings.json` of the run twice, because each rule covers what the other does not: `sandbox.filesystem.denyRead` stops Bash and its child processes at the OS level, however the path is spelled, and `permissions.deny` stops the built-in `Read`, `Grep`, and `Glob` tools (`Read(//abs/path)` and `Read(//abs/path/**)`; the double slash makes a path absolute, a single one is relative to the project).
  - **Always:** the private state directory of the runner (`$RUNNER_STATE`: frozen slice, breaker ticket).
  - **When `HOME` is set (18 stores; a warning on stderr says when it is not):** `~/.gradle/gradle.properties`, `~/.m2/settings.xml`, `~/.m2/settings-security.xml`, `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.netrc`, `~/.npmrc`, `~/.pypirc`, `~/.docker/config.json`, `~/.kube`, `~/.config/gh`, `~/.config/gitea`, `~/.git-credentials`, `~/.config/git/credentials`, `~/.azure`, `~/.config/gcloud`, `~/.vault-token`. Commands that need one of them fail inside `claude`: run these outside, like every other gate.
  - **Where a variable has moved a store, also without `HOME`:** `$GRADLE_USER_HOME/gradle.properties`, every path in `KUBECONFIG`, `AWS_SHARED_CREDENTIALS_FILE`, `AWS_CONFIG_FILE`, `$DOCKER_CONFIG/config.json`, and the directory `GH_CONFIG_DIR`.
  - **Your own:** `AHOO_SWARM_DENY_READ="~/extra/secret.env:/abs/dir"` adds paths, separated by colons. `~` and `~/` work when `HOME` is set and are skipped otherwise, and a relative path starts at `-C DIR` (`~name` is a file of that name there). Any other secret on the machine is **not** covered until you name it here.
  - **Symbolic links:** a path that is a link is denied together with what it leads to. With `python3` in `PATH`, the same holds for links inside a denied directory (`~/.kube/config` to `/etc/rancher/k3s/k3s.yaml`), within bounds: 3 levels deep, 1000 entries per directory named above, no search behind a link to a directory, and none in Python virtual environments, whose links lead to the interpreter. Subdirectories named `cache`, `http-cache`, `logs`, `__pycache__`, or `node_modules` are scanned last, with what is left of the 1000 entries. When the entries run out before everything was read, a warning on stderr names the directory, and links in the unread rest are **not** covered. A link that has one of these names itself is followed to its target at once, like any other. What leads to `/` is skipped with a warning.
  - **What undoes it:** a `sandbox.filesystem.allowRead` in the user's own Claude settings takes precedence over `denyRead`, so Bash can read what it names. `permissions.deny` still stops the built-in tools there.
- **Run artifacts are owner-only (`0600`):** `settings.json`, `raw.json`, `stderr.log`, `receipt.json`, and `session_id` in `-o OUTDIR` (a run refused by the circuit breaker writes only `receipt.json`, and locks what an earlier run left there). Files that `claude` writes in the repository keep the normal umask.
- **Anti-downgrade & refusal handling:** `CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK=1` and `CLAUDE_CODE_DISABLE_MODEL_ACCESS_FALLBACK=1` prevent Opus 5.6 from silently dropping to Opus 4.8. `claude-run.sh` inspects `modelUsage` and voids `wrong_model`. If a security review returns `status=refused`, do **not** reword to bypass the classifier — route the review to `Gemini Neon (High)` and record that disposition.
- **Resume mechanics:** `--resume` restores conversation history, **not** CLI flags; `claude-run.sh` re-passes all sandbox/tool/schema flags every round and logs `resume_gap_sec` so `retro.sh` separates >1h natural cache TTL expiration from prompt-driven cache invalidation. System prompts are snapshotted on turn 1, so put all Round 2+ instructions in stdin (`-p`).
- **Forbidden flags:** never use `--bare` (breaks OAuth sign-in), never pass `--bg` with `-p` (let Antigravity background the command), and never run `claude ultrareview` without explicit user approval (uploads branches; forbidden on private advisories).

## When this skill is wrong

When `claude` CLI flags, sandbox settings, or model aliases change so `doctor.sh` or `claude-run.sh` fails, or when a step here conflicts with the official Claude Code CLI behavior, go by the live CLI help and say so. If the plugin `ahoo-claude-swarm` is up to date, offer to report it for the user: an issue titled `[Skill] claude-collab: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
