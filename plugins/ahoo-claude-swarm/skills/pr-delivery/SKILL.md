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

Before pushing any branch or opening a PR, run `ship-gate.sh` directly (or let `ship.sh` enforce it automatically before `git push`):

```bash
./scripts/ship-gate.sh [--slice SLICE_JSON] [--local-only] <base-branch> <path/to/receipt.json> [optional-pr-body.md] [optional-pr-title]
```

What `ship-gate.sh` enforces:
1. **Branch & receipt binding:** refuses pushing directly from `<base>` or the remote default branch, and verifies `receipt.json` has `role` equal to `review` or `rereview`, `status == "ok"`, `verdict == "approved"`, `open_blocking == 0`, and `tree` OR verbatim `patch_id` (`git patch-id --verbatim`, whitespace-sensitive) matching the current `HEAD`. A synthetic receipt (`circuit_breaker.synthetic == true`, from a run under `AHOO_SWARM_NO_TELEMETRY=1` that the circuit breaker did not count) is a `REJECT` whatever its verdict.
2. **Conflict check:** verifies `git merge-tree --write-tree origin/<base> HEAD` succeeds cleanly.
3. **Slice path scope (`--slice SLICE_JSON`, optional):** verifies every changed file against `allowed_paths` (must be a non-empty array of non-empty strings; use `["**"]` for unrestricted) and `forbidden_paths` in `slice.json` (literal prefix and glob patterns; forbidden globs always cover everything below a match, while allowed globs match the exact path unless they end in `/` or `/**`), failing closed (`REJECT`) on any out-of-scope or forbidden edit.
4. **`MAIN-BROKEN` marker (exit code `75` = `HOLD`):** while `$GITDIR/collab/main-broken.json` exists (optionally scoped by `.base`; missing `.base` holds all bases), `ship-gate.sh` holds non-emergency pushes. Manage the marker only with `claude-collab/scripts/circuit-breaker.py`: `circuit-breaker.py main-broken arm --base <base> --sha <sha> --symptom "<symptom>" --owner "<owner>"`, and `circuit-breaker.py main-broken clear [--reason "<reason>"]` once the P0 unblock PR merges. Pass `AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1` only for that surgical P0 unblock PR; see [references/ci-triage.md](./references/ci-triage.md).
5. **Automatic circuit breaker (exit code `75` = `HOLD`):** when `$GITDIR/collab/breakers/` or `$GITDIR/collab/slices/` exists, `ship-gate.sh` runs `circuit-breaker.py gate` and holds while a blocking breaker is open for this branch or the `--slice` slice, while the repo-wide `_repo.json` breaker is open, while a T3/T4 slice changes production code without an `implement` run, and when one of these states is corrupt or the check itself fails. It runs under `--local-only` too, and `AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1` does **not** bypass it; a breaker of level `directive` passes. Do what the printed `required_action` says (`implement`, then `architect` if that does not help, or `doctor` = `doctor.sh`). Never delete breaker files; `circuit-breaker.py override --scope <scope> --reason "<why>"` is a decision of the user.
6. **Open-PR file-overlap queue (exit code `75` = `HOLD`, skipped under `--local-only`):** auto-detects GitHub (`gh`) vs Gitea ([`gt`](https://about.gitea.com/products/gitea-cli/)) via [forge.sh](./scripts/forge.sh) (auto-resolving `gt` / `gh` even when `~/.local/bin` or Homebrew is absent from `PATH`; override with `AHOO_SWARM_FORGE=github|gitea` and `AHOO_SWARM_GT_BIN` / `AHOO_SWARM_GH_BIN`, always invoking `gt --no-input`). Computes local changed paths with `git -c core.quotePath=false diff --no-renames --name-only -z`, checks exact intersections across up to 500 open PRs (on GitHub, automatically paginates REST `/pulls/<n>/files` including `previous_filename` for >100-file truncated PRs; on Gitea, fetches exact REST files via `gt --no-input api --paginate`), failing closed if the API is unavailable or still truncated.
   - **Exit `0` (zero overlap):** ship immediately in parallel.
   - **Exit `75` (`HOLD`):** keep the branch unpushed locally (retaining its hotspot claim in `swarm-coordination`) until the overlapping PR merges, then rebase locally, re-run affected gates, verify `patch-id` / delta review, and ship once.
7. **Confidentiality & attribution scan:** calls [leak-scan.sh](./scripts/leak-scan.sh) across **every commit patch** in `<base>..HEAD` (including intermediate commits), commit messages, branch name, PR title, and PR body against any local private denylist (`~/.gemini/config/private-denylist.txt`, failing closed on invalid regexes or missing PR body files) and AI-attribution patterns (reports only rule/line numbers, never echoes sensitive terms).

Also verify repository-specific PR safety checks locally before pushing (bare `Review:` header at column 0 if required, verbatim findings + 1-line dispositions, `Limit:` explanations, compatibility labels, `## Breaking` / `## Behaviour changes`, and merged file/doc byte ceilings via `git merge-tree`).

## 2. Single-Push Launch & Verified Auto-Merge

Ship in one atomic sequence — `ship.sh` requires `<receipt.json>` and runs `ship-gate.sh` internally before `git push` (preserving exit `75` on `HOLD` and exit `1` on `REJECT` so the gate cannot be bypassed):

```bash
./scripts/ship.sh [--slice SLICE_JSON] <base-branch> <path/to/receipt.json> <pr-title> <pr-body-file> [label1,label2,...]
```

Sequence enforced by `ship.sh`:
1. Run `ship-gate.sh` (with `--slice` if supplied, passing `<base>`, `<receipt>`, `<pr-body-file>`, `<pr-title>`); abort without pushing on any `REJECT` or `HOLD`.
2. Push the locally approved feature branch **once** (`git push -u origin HEAD`).
3. Open a **ready** PR on GitHub (`gh`) or Gitea (`gt`) (auto-merge OFF, never draft).
4. Verify the remote head commit SHA via `git ls-remote origin "refs/heads/$BRANCH"`.
5. Enable squash auto-merge **only when `<base>` enforces required status checks** (GitHub: `gh pr merge "$PR" --squash --auto --match-head-commit "$REMOTE_SHA"`; Gitea: re-verify `gt pr view "$PR" --json head_sha` equals `$REMOTE_SHA` then `gt pr merge "$PR" --squash --auto --yes`, since Gitea forbids combining `--match-head-commit` with `--auto`). If `<base>` has no required checks (or protection cannot be verified), `ship.sh` leaves the PR open (`open_manual`) and prints a note.
6. Log the `SHIPPED` event with `slice_id` and `tier` (from `--slice`, else from the receipt) to `ship_events.jsonl`, then run `swarm-coordination/scripts/sync-outcomes.sh <base> 30` as a best effort, for at most 15 s, to record recently merged PRs. A failed or timed-out sync changes neither the output nor the exit code of `ship.sh`. `AHOO_SWARM_SKIP_POST_SHIP_SYNC=1` skips the sync; `AHOO_SWARM_NO_TELEMETRY=1` skips the event and the sync.

Use `Addresses #N` (never `Fixes #N`) when an issue is only partially resolved.

## 3. Safe PR Updates (Never Push While Auto-Merge Is Active)

When an open PR needs a rebase or fix:
1. Disable auto-merge first: `gh pr merge <pr> --disable-auto` (GitHub) or `gt pr merge <pr> --disable-auto` (Gitea).
2. Rebase/fix locally and re-run affected verification gates (a clean textual merge can still break semantics on `main`).
3. If `git patch-id --verbatim` changed, get a warm `--resume` delta review via `claude-collab` (new `receipt.json`). If verbatim `patch-id` is identical after pure rebase, re-running affected gates + `ship-gate.sh` suffices.
4. Confirm zero conflict markers in every commit, push once (`git push --force-with-lease`), update any pinned review SHA in the PR body, re-verify `git ls-remote`, and re-enable auto-merge (GitHub: `gh pr merge <pr> --squash --auto --match-head-commit <new-sha>`; Gitea: verify `gt pr view <pr> --json head_sha` then `gt pr merge <pr> --squash --auto --yes`).

## 4. Clear-the-Runway & CI Triage

- **Large multi-module PR touching hotspots:** follow [references/runway.md](./references/runway.md) to pause auto-merge on smaller overlapping PRs until the large PR lands.
- **Red CI:** inspect failure logs first and classify into **transient flake** (`gh run rerun <run-id> --failed`) vs **deterministic `main` regression** (stop blind retries; hold pushes with `circuit-breaker.py main-broken arm`, notify coordinators via `MAIN-BROKEN`, land a surgical P0 unblock, then `circuit-breaker.py main-broken clear`). See [references/ci-triage.md](./references/ci-triage.md).

## When this skill is wrong

When `ship-gate.sh`, `ship.sh`, or `leak-scan.sh` rejects a valid change, misses an overlap or leak, or conflicts with the target repository's merge policy, follow the repository's rules and say so. If the plugin `ahoo-claude-swarm` is up to date, offer to report it for the user: an issue titled `[Skill] pr-delivery: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
