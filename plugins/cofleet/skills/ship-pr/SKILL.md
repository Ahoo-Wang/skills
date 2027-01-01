---
name: ship-pr
description: >-
  Deliver a reviewed branch cleanly to GitHub or Gitea without mutating git hooks: run a full per-commit leak scan,
  build a deterministic delivery plan bound to exact commit, remote state and receipts, push once with fast-forward
  or compare-and-swap protection, open or update a pull request, optionally enable SHA-pinned GitHub auto-merge,
  and sync and evaluate merged PR outcomes. Use when pushing a reviewed branch, opening or updating a PR, triaging red
  CI, syncing PR outcomes, or running a retro. Do NOT use for code review.
---

# Safe PR delivery (`ship-pr`)

`ship` replaces fragile pre-push shell hooks with **one command** in pure Python. It checks clean worktree, non-base
branch, single push URL, `git merge-tree` conflicts, `verify` policy holds, a full per-commit and PR-metadata leak scan,
remote target stability, and open-PR file overlaps — failing closed on leaks, dirt, drift, and high-risk `--auto-merge`
overlaps while reporting other overlaps as warnings. Then it pushes
`<SHA>:refs/heads/<branch>` once, confirms the remote ref matches `<SHA>`, creates or reuses the PR without AI attribution,
configures GitHub auto-merge only when requested and backed by confirmed required checks, and writes an immutable `shipped`
receipt.

**`ship` publishes.** `ship --plan` runs the same checks, prints the plan, and pushes nothing.

Nothing in `.git/hooks/` is ever installed, changed or deleted, and no `git push --dry-run` probe is run.

## The command

The unified CLI entrypoint lies two directories above this file: `../../cli/cofleet.py`. Resolve it to an absolute path
and write the **literal path** with `-B -I`:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py scan
```

The last line on stdout is always `COFLEET_DONE {"command":…,"outcome":…,"retryable":…,"exit":…,"receipt":…}`.
Why a command stopped stands on stderr as `cofleet: error[CODE]: …`.

## 1. Per-commit and PR leak scan (`scan`)

Run `scan` at any time before shipping to check every commit in `base..HEAD` (including merge commits via `--cc`),
commit messages and identities, changed paths, branch name, PR title, and PR body (`--body` or `--body-file`, as for `ship`).
`ship` runs the same scan by itself:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py scan --base main --title 'Add feature' --body-file pr-body.md
```

- Uses the 16 built-in secret detectors, secret-bearing filename checks, AI-attribution checks, and the user's private
  denylist (`~/.gemini/config/private-denylist.txt`) via POSIX ERE (`grep -aEiq` under `LC_ALL=C`).
- Shares `~/.gemini/config/leak-allowlist.txt` SHA-256 fingerprints with `ahoo-claude-swarm`.
- Never prints secret values or denylist patterns; redacts paths when a denylist rule or secret matches.
- Rejects shallow history boundaries intersecting the scanned range (`repo_shallow`).

## 2. Deliver (`ship`)

Fetch `origin` first (`git fetch origin`) and run `verify` on the current `HEAD` tree. Only its exit 0 releases a change. When it
holds one, `next_actions` of `verify --json` names every step that is left; take them from there and not from memory. Keep
concurrent heavy write branches to 2–3 per repository to minimize overlaps and rebase regressions.

While you still mend, run only the fast tests of what you touch. On the final tree run the full `gate`, then `verify`, then `ship`,
with no commit in between: gates and approvals count for one tree only.

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py ship --base main --title 'Fix parser' --body-file pr-body.md --json
```

That is the whole delivery, and nothing asks again before the push: run it when the user wants the branch out. Of several lanes
for one target only one ships at a time.

### A branch that stands on another one

- **`--base` is the branch that the PR goes to,** the same for `review`, `gate`, `verify` and `ship`. A stacked PR names the branch
  below it, for as long as that is not merged. When the calls differ, `verify` notes `base_ref_mismatch` with the ref that the
  last receipt was for, and `next_actions` has `check_base_ref`.
- **After the branch below is merged,** rebase with `git rebase --onto origin/main <old-tip-of-the-branch-below> <branch>`, then
  review, gate and ship against `main`. What was approved against the old base does not count for the new one.
- **A local integration branch** collects lanes that only make sense together. Each lane is verified with
  `--base <integration-branch>` and merged into it with a merge commit; nothing of it is pushed. The whole is then reviewed, gated
  and shipped once onto `main`. What a lane has settled is not counted again there, and what it has left open holds the whole.

### Title and body

- **One commit:** leave both out, and a new PR takes the subject and the body of the commit message, also when that body is
  empty. With several commits a new PR needs `--title` and either `--body` or `--body-file`.
- **`--body 'text'`** takes the text itself. Use **single quotes**: within double quotes the shell runs what stands in
  backticks or `$(…)`. For a text that holds a `'` take a file or stdin.
- **`--body-file -`** reads stdin, up to 1 MB. Nothing on stdin is an error, and never an empty body:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py ship --base main --title 'Fix parser' --body-file - --json <<'EOF'
## Summary

Keep the last token when the input ends without a newline.
EOF
```

- **The branch has an open PR already:** `ship` pushes to it and reuses it. Its title, body and labels stay as they are, with
  a warning when you gave some. `--update <PR>` says which PR you mean, adds a comment there, and refuses `--title`,
  `--body`, `--body-file` and `--label`.

### Preview, and conditions for the push

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py ship --plan --base main --title 'Fix parser' --body-file pr-body.md --json
```

`--plan` changes nothing on the remote or the forge. It prints `head_sha`, `pr_action`, `overlaps`, `warnings` and
`plan_digest`. Take it when the user wants to look first, or when a rewrite [drops commits](#updates-rewrites-and-auto-merge).
Two options hold the real command to what was seen. Each works alone, and neither goes with `--plan`:

- `--expect-head <SHA>` refuses with `plan_drift` when `HEAD` is another commit.
- `--expect-plan <DIGEST>` refuses with `plan_drift` when anything differs from that plan, and with `plan_expired` after 5
  minutes. Repeat every other option of the plan:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py ship --base main --title 'Fix parser' --body-file pr-body.md --expect-plan <DIGEST> --json
```

### What it checks before the push

- Clean worktree (`worktree_dirty`), no pre-push gate of the older `ahoo-claude-swarm` that git would run
  ([`legacy_hook_active`](#5-ci-triage-and-the-hook-of-the-older-plugin)), and non-detached, non-base branch
  (`detached_head`, `push_to_base_branch`).
- Exactly one resolved push URL on `origin` (`multi_push_url` refuses multi-URL remotes).
- Clean merge with `target_tip` via `git merge-tree --write-tree` (`merge_conflict`).
- All `verify` review, gate, and `main_broken` policy rules (`policy.evaluate`).
- Full `scan` across `merge_base..HEAD`, branch, title, and body (`pre_disclosure_secret`).
- Remote target tip via `git ls-remote` (`base_moved` if remote moved since fetch).
- Fast-forward check against remote branch SHA (`non_fast_forward`, or `remote_head_unseen` if `--force-rewrite` is
  passed while local `refs/remotes/origin/<branch>` does not match the remote branch SHA).
- Open-PR file overlaps across up to 500 open PRs targeting the base branch:
  - Stacked ancestor PRs (`other.head_sha` is an ancestor of `HEAD`) are allowed with a note.
  - Any other overlap is a warning on stderr and in `plan["warnings"]`, which names each PR and its files. Hand it on to the
    user: whichever PR merges second may need a rebase.
  - On **high** risk such an overlap also refuses `--auto-merge` with `pr_overlap`. Ship without it, so that somebody looks
    before the PR lands, or wait until the others are closed. Nothing waives it.

### Updates, rewrites and auto-merge

- Pass `--auto-merge` only when you want SHA-pinned squash auto-merge on **GitHub** (`gh pr merge --auto --squash --match-head-commit <SHA>`).
  GitHub auto-merge is enabled only when required status checks are confirmed on the base branch.
- On **Gitea** (`gt --no-input`), SHA-pinned `--auto` merge is not supported: passing `--auto-merge` prints a clear note
  and leaves the PR open for manual or post-CI immediate merge.
- On GitHub, active auto-merge of an existing PR is disabled before pushing.
- Every push is a compare-and-swap, `--force-with-lease=refs/heads/<branch>:<expected_old_remote_sha>`: when somebody pushes
  to the branch in the meantime, it fails with `push_failed`.
- Pass `--force-rewrite` only after rebasing or amending commits; `ship` refuses to overwrite unseen remote commits. When the
  rewrite would drop commits of the remote branch that neither `HEAD` nor the target has, it ends with `non_fast_forward`
  and lists them. Show the user that list. When they want them gone, run `ship --plan --force-rewrite`, which has the list
  under `warnings`, and pass its digest with `--expect-plan`.
- Every successful execution writes an immutable `kind: "shipped"` receipt for outcome tracking.
- After that receipt `ship` runs one `outcome sync` for the PRs shipped before, for at most 15 seconds. When the forge does
  not answer in time it prints a note. The delivery, its receipt and the exit code stay as they are, so do not ship again.
  `COFLEET_SKIP_POST_SHIP_SYNC=1` leaves it out.

## 3. Sync and enrich PR outcomes (`outcome`)

Sync terminal PR states (`merged` or `closed`) and CI check results for all `shipped` receipts lacking a terminal
outcome receipt:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py outcome sync --json
```

- Distinguishes real CI failures (`FAILURE`, `TIMED_OUT`, `ACTION_REQUIRED`, `STARTUP_FAILURE`) from `CANCELLED` runs, and
  names the checks that failed in the `note` of the receipt and in its output.
- Records `first_ship_sha_matched`, `ship_update_count`, `post_open_commits`, `ci_real_failures`, and `first_push_green`.
- **`first_push_green` is `true` only when a check has passed:** at least one did, none failed or is still pending, and
  nothing was pushed after the first `ship`. When every check was `CANCELLED`, or nobody can tell yet, it is `null`, which
  no rate counts. So is `ci_real_failures` of a merged PR for as long as its checks are pending or unknown.
- Re-running `outcome sync` skips PRs that already have a terminal forge outcome. One that was merged while its checks were
  still pending or unknown is asked about again for 24 hours after the merge, also when it was shipped more than once. What
  is known by then is never taken back by a sync that has asked earlier and ends later.

Attach optional human post-merge context without duplicating PR counts or spend:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py outcome record --pr 42 --escaped-defect --root-cause "missing null check" --note "fixed in follow-up"
```

## 4. Observability and self-iteration (`retro`)

Evaluate delivery quality, spend and timeout waste, multi-backend ROI, rework convergence, and calibrated safety/operational
anomalies purely from immutable receipts:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py retro --global --sync --strict --json
```

- Excludes `originless/*` and `local/*` temporary stores by default; pass `--include-local` to inspect them.
- `--sync` asks only the forge of the repository that you stand in, also with `--global` (`sync_scope: "cwd_only"`).
  `cross_repo_unsynced_prs` counts what is left in the others: sync each of these from its own directory.
- Pass `--redact` when the output is to leave this computer: repository and gate identifiers in `sync.open_prs`, global
  `gate_fail_rate`, and `gate_spawn_failed` anomalies become hashes, and the texts and paths of `sync` are left out.
- `--strict` exits 20 if any anomaly triggers. Over the union window `(last 50 runs) U (last 24h)` these are zero-tolerance
  safety alerts (`isolation_violation`, `model_mismatch`, `model_unconfirmed`, `effort_mismatch`, `corrupt_receipt`,
  `gate_mutated_tree`, `scope_violated` regardless of outcome, `cleanup_unconfirmed`), every run that ended as `invalid`,
  `backend_failed`, or `gate_spawn_failed`, and calibrated operational thresholds (`timeout_rate > 5%`,
  `timeout_waste_pct > 10%`, per-repo `gate_fail_rate > 30%` for `n >= 5`, `first_push_green_rate < 80%` for `n >= 5`,
  `blocking_trees >= 4`, `unsynced_shipped_prs > 0`, `gates_missing`/`coverage_gap` waiver rate `> 15%` for `n >= 5`).
- **`escaped_defect` has no window:** a defect that got out triggers, however old it is, until its cause is recorded with
  `outcome record --pr N --root-cause TEXT`, or it is taken back with `--no-escaped-defect`.
- **`recurring_gate_escape`:** at least 2 of the 20 PRs that were merged last had real CI failures although local gates had
  passed on their final commit; a gate that ran on an earlier one says nothing of it. A check that has failed counts also while
  another one is still pending. Propose to the user a local gate for the checks that the outcome receipts name.

### Read the numbers for what they are

- `null` is "nobody knows", and never zero. `escaped_defect_rate` counts only the merged PRs of which somebody said whether a
  defect got out, and `defect_label_coverage` is their share: a rate of 0 at a low coverage proves little.
- `convergence` shows what the user had to do by hand: `waivers_per_merged_pr`, `waiver_counts_by_hold`, and
  `confirmation_methods` (`hook` or `tty`). `stages.gate` tells `passed_runs`, `failed_runs`, `fail_rate`, and `failed_duration_ms`.
- `--since DAYS` narrows the metrics, and none of the alerts.

### Compare two versions of the plugin

`--compare-versions OLD NEW` puts them side by side. Each of the two is a version, or how it begins. When one begins with the
other, as `1.0.0` and `1.0.0+abc` do, the same PRs would count for both, so that is refused, and an empty one too. The first
line that fits gives the `verdict`:

| `verdict` | When |
|---|---|
| `ROLLBACK_RECOMMENDED` | any escaped defect of the new version, however few PRs it has |
| `INSUFFICIENT_DATA` | one of the two has fewer than 10 merged PRs, or `first_push_green` is known of fewer than 5 of them (`first_push_green_sample`) |
| `ROLLBACK_RECOMMENDED` | `first_push_green_rate` fell by more than 5 percentage points |
| `PROMOTE_ELIGIBLE` | none of these. The user decides; nothing is promoted or rolled back by itself |

## 5. CI triage and the hook of the older plugin

- When CI turns red or a PR conflicts with the target branch, see [ci-triage.md](./references/ci-triage.md).
- **`legacy_hook_active`:** the pre-push gate of `ahoo-claude-swarm` still stands where git takes that hook from, in
  `.git/hooks`, in `core.hooksPath`, or with Husky in `.husky/pre-push`, and refuses every push but its own. `ship` only reads
  it, and names the file. Look into it first, and show it to the user: when it has checks of their own, keep a copy. Only with
  their yes remove it, or put back their hook from before when one was kept beside it as `pre-push.ahoo-chained`, and then
  `ship` again. While that plugin still delivers this repository, leave the hook where it is.

## Never do

- Never bypass `ship` with a raw `git push` on a branch governed by `cofleet` review receipts.
- Never add AI or tool attribution to commit messages, PR titles, PR bodies, or update comments.
- Never pass `--force-rewrite` without first fetching `origin` and verifying no unseen remote commits exist.
- Never use `--expect-plan` to get past dropped commits before the user has seen them.
- Never schedule `--auto` auto-merge on Gitea.
- Never delete or move a git hook without showing the user the command first.

## When this skill is wrong

When `scan`, `ship`, `outcome`, or `retro` rejects a valid change, misses an overlap or leak, or disagrees with your
forge's behavior, follow the repository's rules and say so. If the plugin `cofleet` is up to date, offer to report it
for the user: an issue titled `[Skill] ship-pr: <the sentence, shortened>` at
https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of
their repository unless it is public. File it only when they agree.
