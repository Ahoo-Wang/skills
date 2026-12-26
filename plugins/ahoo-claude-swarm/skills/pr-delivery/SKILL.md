---
name: pr-delivery
description: >-
  Take a locally reviewed commit to merged cleanly: machine-checked ship gate (review receipt
  binding to git tree/patch-id, merge-tree conflict check, 500-PR file-overlap queue, leak
  scan), single-push ready PR, SHA-pinned auto-merge, safe PR updates, Clear-the-Runway
  sequencing, and CI failure triage. Use when code is ready to push, a PR needs rebasing or
  updating, or CI is red or conflicting. Do NOT use for architectural design or code review.
---

# PR Delivery & CI Triage Runbook (Shipper Only)

Layer the target repository's `AGENTS.md`, `CONTRIBUTING.md`, and `.github/` PR-safety rules on top of this runbook. Never push unreviewed commits or open draft PRs unless the target repository explicitly requires reviewing a specific class while open.

## 1. Pre-Push Ship Gate (Mandatory)

Before pushing any branch or opening a PR, run:

```bash
./scripts/ship-gate.sh <base-branch> <path/to/receipt.json> [optional-pr-body.md] [optional-pr-title]
```

What `ship-gate.sh` enforces:
1. **Branch & receipt binding:** refuses pushing directly from `<base>` or the remote default branch, and verifies `receipt.json` has `role` equal to `review` or `rereview`, `status == "ok"`, `verdict == "approved"`, `open_blocking == 0`, and `tree` OR verbatim `patch_id` (`git patch-id --verbatim`, whitespace-sensitive) matching the current `HEAD`.
2. **Conflict check:** verifies `git merge-tree --write-tree origin/<base> HEAD` succeeds cleanly.
3. **`MAIN-BROKEN` circuit breaker (exit code `75` = `HOLD`):** if `$GITDIR/collab/main-broken.json` exists (optionally scoped by `.base`; missing `.base` holds all bases), `ship-gate.sh` holds non-emergency pushes until the P0 unblock owner removes the marker (pass `AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1` only for the surgical P0 unblock PR; see [references/ci-triage.md](./references/ci-triage.md)).
4. **Open-PR file-overlap queue (exit code `75` = `HOLD`):** computes local changed paths with `git -c core.quotePath=false diff --no-renames --name-only -z`, queries `gh pr list --state open --base <base> --limit 500 --json number,headRefName,changedFiles,files`, checks exact file intersections, and for any open PR whose GraphQL file list was truncated (`.changedFiles > (.files|length)`), automatically fetches its full REST file list via `gh api --paginate` (which also checks `previous_filename` for remote renames; non-truncated PRs match GraphQL `.files[].path`) so disjoint PRs do not false-positive `HOLD` (failing closed only if the API is unavailable or still truncated).
   - **Exit `0` (zero overlap):** ship immediately in parallel.
   - **Exit `75` (`HOLD`):** keep the branch unpushed locally (retaining its hotspot claim in `swarm-coordination`) until the overlapping PR merges, then rebase locally, re-run affected gates, verify `patch-id` / delta review, and ship once.
5. **Confidentiality & attribution scan:** calls [leak-scan.sh](./scripts/leak-scan.sh) across **every commit patch** in `<base>..HEAD` (including intermediate commits), commit messages, branch name, PR title, and PR body against any local private denylist (`~/.gemini/config/private-denylist.txt`, failing closed on invalid regexes or missing PR body files) and AI-attribution patterns (reports only rule/line numbers, never echoes sensitive terms).

Also verify repository-specific PR safety checks locally before pushing (bare `Review:` header at column 0 if required, verbatim findings + 1-line dispositions, `Limit:` explanations, compatibility labels, `## Breaking` / `## Behaviour changes`, and merged file/doc byte ceilings via `git merge-tree`).

## 2. Single-Push Launch & SHA-Pinned Auto-Merge

Once `ship-gate.sh` exits `0`, ship in one atomic sequence:

```bash
./scripts/ship.sh <base-branch> <pr-title> <pr-body-file> [label1,label2,...]
```

Sequence enforced by `ship.sh`:
1. Refuse pushing when the current branch equals `<base>` or the remote default branch.
2. Push the locally approved feature branch **once** (`git push -u origin HEAD`).
3. Open a **ready** PR (auto-merge OFF, never draft).
4. Verify the remote head commit SHA via `git ls-remote origin "refs/heads/$BRANCH"`.
5. Enable SHA-pinned squash auto-merge (`gh pr merge "$PR" --squash --auto --match-head-commit "$REMOTE_SHA"`) **only when `<base>` enforces required status checks**; if `<base>` has no required checks (so `--auto` would merge immediately before CI finishes), `ship.sh` leaves the PR open and prints a note.

Use `Addresses #N` (never `Fixes #N`) when an issue is only partially resolved.

## 3. Safe PR Updates (Never Push While Auto-Merge Is Active)

When an open PR needs a rebase or fix:
1. Disable auto-merge first: `gh pr merge <pr> --disable-auto`.
2. Rebase/fix locally and re-run affected verification gates (a clean textual merge can still break semantics on `main`).
3. If `git patch-id --verbatim` changed, get a warm `--resume` delta review via `claude-collab` (new `receipt.json`). If verbatim `patch-id` is identical after pure rebase, re-running affected gates + `ship-gate.sh` suffices.
4. Confirm zero conflict markers in every commit, push once (`git push --force-with-lease`), update any pinned review SHA in the PR body, re-verify `git ls-remote`, and re-enable `--squash --auto --match-head-commit <new-sha>`.

## 4. Clear-the-Runway & CI Triage

- **Large multi-module PR touching hotspots:** follow [references/runway.md](./references/runway.md) to pause auto-merge on smaller overlapping PRs until the large PR lands.
- **Red CI:** inspect failure logs first and classify into **transient flake** (`gh run rerun <run-id> --failed`) vs **deterministic `main` regression** (stop blind retries; notify coordinators via `MAIN-BROKEN` and land a surgical P0 unblock). See [references/ci-triage.md](./references/ci-triage.md).

## When this skill is wrong

When `ship-gate.sh`, `ship.sh`, or `leak-scan.sh` rejects a valid change, misses an overlap or leak, or conflicts with the target repository's merge policy, follow the repository's rules and say so. If the plugin `ahoo-claude-swarm` is up to date, offer to report it for the user: an issue titled `[Skill] pr-delivery: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
