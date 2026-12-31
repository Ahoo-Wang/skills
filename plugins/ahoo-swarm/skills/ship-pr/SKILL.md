---
name: ship-pr
description: >-
  Deliver a reviewed branch cleanly to GitHub or Gitea without mutating git hooks: run a full per-commit leak scan,
  build a deterministic delivery plan bound to exact commit, remote state and receipts, push once with fast-forward
  or compare-and-swap protection, open or update a pull request, optionally enable SHA-pinned GitHub auto-merge,
  sync merged PR outcomes, and migrate safely from legacy ahoo-claude-swarm hooks. Use when pushing a reviewed branch,
  opening or updating a PR, triaging red CI, syncing PR outcomes, or migrating legacy hooks. Do NOT use for code review.
---

# Safe PR delivery (`ship-pr`)

`ship` replaces fragile pre-push shell hooks with **one command** in pure Python. It checks clean worktree, non-base
branch, single push URL, `git merge-tree` conflicts, `verify` policy holds, a full per-commit and PR-metadata leak scan,
remote target stability, and open-PR file overlaps, and fails closed on any of them. Then it pushes
`<SHA>:refs/heads/<branch>` once, confirms the remote ref matches `<SHA>`, creates or reuses the PR without AI attribution,
configures GitHub auto-merge only when requested and backed by confirmed required checks, and writes an immutable `shipped`
receipt.

**`ship` publishes.** `ship --plan` runs the same checks, prints the plan, and pushes nothing.

Nothing in `.git/hooks/` is installed or modified, and no `git push --dry-run` probe is run.

## The command

The unified CLI entrypoint lies two directories above this file: `../../cli/swarm.py`. Resolve it to an absolute path
and write the **literal path** with `-B -I` (required so the confirmation hook recognizes `migrate --apply` and
`ship ... --waive-overlap`):

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py scan
```

The last line on stdout is always `AHOO_SWARM_DONE {"command":…,"outcome":…,"retryable":…,"exit":…,"receipt":…}`.
Why a command stopped stands on stderr as `ahoo-swarm: error[CODE]: …`.

## 1. Per-commit and PR leak scan (`scan`)

Run `scan` at any time before shipping to check every commit in `base..HEAD` (including merge commits via `--cc`),
commit messages and identities, changed paths, branch name, PR title, and PR body (`--body` or `--body-file`, as for `ship`).
`ship` runs the same scan by itself:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py scan --base main --title 'Add feature' --body-file pr-body.md
```

- Uses the 16 built-in secret detectors, secret-bearing filename checks, AI-attribution checks, and the user's private
  denylist (`~/.gemini/config/private-denylist.txt`) via POSIX ERE (`grep -aEiq` under `LC_ALL=C`).
- Shares `~/.gemini/config/leak-allowlist.txt` SHA-256 fingerprints with `ahoo-claude-swarm`.
- Never prints secret values or denylist patterns; redacts paths when a denylist rule or secret matches.
- Rejects shallow history boundaries intersecting the scanned range (`repo_shallow`).

## 2. Deliver (`ship`)

Fetch `origin` first (`git fetch origin`) and ensure `verify` passes on the current `HEAD` tree. Keep concurrent heavy
write branches to 2–3 per repository to minimize `pr_overlap` holds and rebase regressions.

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py ship --base main --title 'Fix parser' --body-file pr-body.md --json
```

That is the whole delivery, and nothing asks again before the push: run it when the user wants the branch out.

### Title and body

- **One commit:** leave both out, and a new PR takes the subject and the body of the commit message, also when that body is
  empty. With several commits a new PR needs `--title` and either `--body` or `--body-file`.
- **`--body 'text'`** takes the text itself. Use **single quotes**: within double quotes the shell runs what stands in
  backticks or `$(…)`. For a text that holds a `'` take a file or stdin.
- **`--body-file -`** reads stdin, up to 1 MB. Nothing on stdin is an error, and never an empty body:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py ship --base main --title 'Fix parser' --body-file - --json <<'EOF'
## Summary

Keep the last token when the input ends without a newline.
EOF
```

- **The branch has an open PR already:** `ship` pushes to it and reuses it. Its title, body and labels stay as they are, with
  a warning when you gave some. `--update <PR>` says which PR you mean, adds a comment there, and refuses `--title`,
  `--body`, `--body-file` and `--label`.

### Preview, and conditions for the push

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py ship --plan --base main --title 'Fix parser' --body-file pr-body.md --json
```

`--plan` changes nothing on the remote or the forge. It prints `head_sha`, `pr_action`, `overlaps`, `warnings` and
`plan_digest`. Take it when the user wants to look first, or when a rewrite [drops commits](#updates-rewrites-and-auto-merge).
Two options hold the real command to what was seen. Each works alone, and neither goes with `--plan`:

- `--expect-head <SHA>` refuses with `plan_drift` when `HEAD` is another commit.
- `--expect-plan <DIGEST>` refuses with `plan_drift` when anything differs from that plan, and with `plan_expired` after 5
  minutes. Repeat every other option of the plan:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py ship --base main --title 'Fix parser' --body-file pr-body.md --expect-plan <DIGEST> --json
```

### What it checks before the push

- Clean worktree (`worktree_dirty`), no active legacy `ahoo-claude-swarm` pre-push gate (`legacy_hook_active` — run
  `migrate` / `migrate --apply` first; a repository cannot be delivered by both plugins simultaneously), and non-detached,
  non-base branch (`detached_head`, `push_to_base_branch`).
- Exactly one resolved push URL on `origin` (`multi_push_url` refuses multi-URL remotes).
- Clean merge with `target_tip` via `git merge-tree --write-tree` (`merge_conflict`).
- All `verify` review, gate, and `main_broken` policy rules (`policy.evaluate`).
- Full `scan` across `merge_base..HEAD`, branch, title, and body (`pre_disclosure_secret`).
- Remote target tip via `git ls-remote` (`base_moved` if remote moved since fetch).
- Fast-forward check against remote branch SHA (`non_fast_forward`, or `remote_head_unseen` if `--force-rewrite` is
  passed while local `refs/remotes/origin/<branch>` does not match the remote branch SHA).
- Open-PR file overlaps across up to 500 open PRs targeting the base branch:
  - Stacked ancestor PRs (`other.head_sha` is an ancestor of `HEAD`) are allowed with a note.
  - On **routine** risk, overlaps emit a warning and stay in `plan["warnings"]`.
  - On **high** risk, overlaps hold with `pr_overlap` and name each PR, until the user waives them as below.

### Waive an overlap on high risk

Only the user lets an overlap go. Show them the PRs and the files that the hold names, and then:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py ship --waive-overlap 'agreed with the author of PR 55' --overlap-pr 55 --base main --title 'Fix parser' --body-file pr-body.md --json
```

- `--waive-overlap` and `--overlap-pr` need each other, and the reason at least 10 characters. Repeat `--overlap-pr` for each
  PR; one that nobody named, such as a PR opened in the meantime, holds again.
- **Put `--waive-overlap` before `--title` and `--body`.** The hook asks the user only when no `;`, `&`, `|` or line break
  stands between `ship` and `--waive-overlap`. Otherwise the command ends with `confirmation_required`.
- Put no redirection behind such a command, such as `<<'EOF'` or `> file`: the confirmation then does not fit it. Give the
  body with `--body-file pr-body.md`.
- When a plan was made with a waiver, pass both options again together with `--expect-plan`.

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

## 3. Sync and enrich PR outcomes (`outcome`)

Sync terminal PR states (`merged` or `closed`) and CI check results for all `shipped` receipts lacking a terminal
outcome receipt:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py outcome sync --json
```

- Distinguishes real CI failures (`FAILURE`, `TIMED_OUT`, `ACTION_REQUIRED`, `STARTUP_FAILURE`) from `CANCELLED` runs.
- Records `first_ship_sha_matched`, `ship_update_count`, `post_open_commits`, `ci_real_failures`, and `first_push_green`.
- Re-running `outcome sync` skips PRs that already have a terminal forge outcome.

Attach optional human post-merge context without duplicating PR counts or spend:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py outcome record --pr 42 --escaped-defect --root-cause "missing null check" --note "fixed in follow-up"
```

## 4. Observability and self-iteration (`retro`)

Evaluate delivery quality, spend and timeout waste, multi-backend ROI, rework convergence, and calibrated safety/operational
anomalies purely from immutable receipts:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py retro --global --sync --strict --json
```

- Excludes `originless/*` and `local/*` temporary stores by default; pass `--include-local` to inspect them.
- Pass `--since DAYS` to narrow metrics, and `--compare-versions OLD NEW` to compare two plugin versions side-by-side.
- `--strict` evaluates zero-tolerance safety alerts (`isolation_violation`, `model_mismatch`, `model_unconfirmed`,
  `corrupt_receipt`, `gate_mutated_tree`, `scope_violated` regardless of outcome, `cleanup_unconfirmed`) and calibrated
  operational thresholds (`timeout_rate > 5%`, `timeout_waste_pct > 10%`, `first_push_green_rate < 80%` for `n >= 5`,
  `blocking_trees >= 4`, `unsynced_shipped_prs > 0`, `gates_missing`/`coverage_gap` waiver rate `> 15%`,
  `global_active_runs >= 4`) over the union window `(last 50 runs) U (last 24h)` and exits 20 if any anomaly triggers.

## 5. CI triage and legacy migration

- When CI turns red or a PR conflicts with the target branch, see [ci-triage.md](./references/ci-triage.md).
- When moving a repository off `ahoo-claude-swarm`, see [migration.md](./references/migration.md). Preview first:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py migrate
```

## Never do

- Never bypass `ship` with a raw `git push` on a branch governed by `ahoo-swarm` review receipts.
- Never add AI or tool attribution to commit messages, PR titles, PR bodies, or update comments.
- Never pass `--force-rewrite` without first fetching `origin` and verifying no unseen remote commits exist.
- Never use `--expect-plan` to get past dropped commits, or name a PR with `--overlap-pr`, before the user has seen them.
- Never schedule `--auto` auto-merge on Gitea.
- Never pass `--apply` or `--force-remove-collab` on `migrate` without showing the preview to the user first.

## When this skill is wrong

When `scan`, `ship`, `outcome`, or `migrate` rejects a valid change, misses an overlap or leak, or disagrees with your
forge's behavior, follow the repository's rules and say so. If the plugin `ahoo-swarm` is up to date, offer to report it
for the user: an issue titled `[Skill] ship-pr: <the sentence, shortened>` at
https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of
their repository unless it is public. File it only when they agree.
