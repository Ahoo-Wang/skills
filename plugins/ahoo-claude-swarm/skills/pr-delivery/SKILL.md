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

What `ship-gate.sh` enforces (in exact order):
1. **Preconditions & active-slice discovery:** refuses detached `HEAD`, pushing directly from `<base>` or the remote default branch, missing receipt/slice file, dirty worktree (including dirty submodules via `--ignore-submodules=none`), or a `--slice` naming another branch (`slice_branch_mismatch`). Automatically discovers **all** slices in force for the branch via `circuit-breaker.py active-slice` (including slices closed by approval, failing closed with `HOLD` if `active-slice` fails, reports corrupt JSON in `collab/slices/`, reports a missing unmerged T3/T4 slice contract as `missing_contract`, or names a missing file); `--slice` adds constraints and never replaces the branch's own contracts. A closed slice whose reviewed commit (`closed_head`) is already in `<base>` (fast-forward or merge commit) retires automatically, and new production commits then need a new contract (`slice_missing`). A squash merge does not auto-retire a still-present file: before reusing the branch, remove or move the old file out of `collab/slices/` once `<base>` tip contains the squashed change (verified via `git merge-tree --write-tree <base> <closed_head>` matching `<base>^{tree}`; rebasing or amending without merging does **not** retire a deleted contract — waive via `override` if needed), or replace it with `circuit-breaker.py slice-init --force`, which reopens the slice. Use a new `slice_id` for T3/T4 follow-up work, because a reopened slice keeps its earlier `architect`/`implement` credit.
2. **Receipt v2 authenticity, base ancestry & findings ledger (`circuit-breaker.py approval`):** rejects (`REJECT`, exit `1`) any receipt that is not a recorded, non-synthetic Receipt v2 (`receipt_version == 2`, `circuit_breaker.synthetic == false`, `phase == "record"`, digest present in a scope's `review_log`), from a `review` or `rereview` with `session_origin_role == "review"`, `status == "ok"`, `cli_exit_code == 0`, `verdict == "approved"`, `open_blocking == 0`, `not_checked_material == 0`, `claude-opus-5-6` with matching `actual_models` and `effort == "xhigh"`, matching `schemas/findings.json` SHA-256, `tree` OR verbatim `patch_id` matching `HEAD`, and `r.base_sha` an ancestor of `merge-base(origin/<base>, HEAD)` (rejecting partial-diff reviews such as `-M HEAD^` with `partial_diff`). Holds (`HOLD`, exit `75`) on `review_disagreement` (verdict shopping: any unwaived session whose latest review of the same tree or patch-id across any scope is non-approving, has blockers, or has material unchecked items), `open_findings` (open entries in `findings_ledger`), or corrupt/unreadable breaker state (including any corrupt foreign scope file that cannot be read or mentions the shipped tree/patch-id; unrelated corrupt foreign scopes still emit a warning).
3. **Conflict & confidentiality scan:** verifies `git merge-tree --write-tree origin/<base> HEAD` succeeds cleanly, then calls [leak-scan.sh](./scripts/leak-scan.sh) across **every commit patch** in `<base>..HEAD` (including intermediate commits), commit messages, branch name, PR title, and PR body against any local private denylist (`~/.gemini/config/private-denylist.txt`, failing closed on invalid regexes or missing PR body files) and AI-attribution patterns (reports only rule/line numbers, never echoes sensitive terms).
4. **Slice contract validation & path scope:** validates every slice in force (`--slice` and all discovered slices) with `slice-check.py validate` (`invalid_slice`). Every changed file must match the `allowed_paths` of **at least one** slice in force (non-empty array of non-empty strings; `["**"]` for unrestricted) and the `forbidden_paths` of **none**; an explicit `--slice` must also cover every changed file by itself. Fails closed (`REJECT`, `slice_scope_violation`) on any out-of-scope or forbidden edit.
5. **`MAIN-BROKEN` marker (exit code `75` = `HOLD`):** while `$GITDIR/collab/main-broken.json` exists (optionally scoped by `.base`; missing `.base` holds all bases), `ship-gate.sh` holds non-emergency pushes. Manage the marker only with `claude-collab/scripts/circuit-breaker.py`: `circuit-breaker.py main-broken arm --base <base> --sha <sha> --symptom "<symptom>" --owner "<owner>"`, and `circuit-breaker.py main-broken clear [--reason "<reason>"]` once the P0 unblock PR merges. Pass `AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1` only for that surgical P0 unblock PR; see [references/ci-triage.md](./references/ci-triage.md).
6. **Automatic circuit breaker & routing gate (exit code `75` = `HOLD`):** when `$GITDIR/collab` exists or `--slice` is given, `ship-gate.sh` runs `circuit-breaker.py gate` and holds on `slice_missing` (production code changed in a swarm repo without a slice contract), `missing_contract` (a tracked T3/T4 slice contract was deleted or moved off-branch while unmerged), an open blocking scope or repo-wide `_repo.json` breaker, a `T4-high-risk` (or missing/malformed tier) slice lacking an `architect` run (`architect_routing`), a T3/T4 slice lacking an `implement` run (`tier_routing`), or corrupt/unreadable breaker state. Runs under `--local-only` too; `AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1` does **not** bypass it. Do what `required_action` says; never delete breaker files (`circuit-breaker.py override` is user-only).
7. **Tree-bound acceptance gate evidence (`circuit-breaker.py evidence`, exit code `1` = `REJECT`):** verifies every declared acceptance gate of every slice in force passed on `HEAD^{tree}` (recorded via `circuit-breaker.py test --gate <id>` on a clean tree; pass `--slice-file` for an external contract; `test -- <cmd>` writes no evidence). Rejects with `missing_gate_evidence` (`missing`, `missing_gates` when a T3/T4 or tierless slice declares zero gates, `failed` including any recorded failure on the merged tree even for disjoint base movement, `stale_command`, `invalid_slice`, `merge_conflict`, or `needs_merged_tree` when `<base>` moved in a file this branch also changes — resolve via `circuit-breaker.py test --gate <id> --merged --base origin/<base>` without moving `HEAD`, or rebase and rerun the gates; disjoint base movement without a recorded merged-tree failure passes with existing `HEAD` tree evidence).
8. **Open-PR file-overlap queue (exit code `75` = `HOLD`, skipped under `--local-only`):** auto-detects GitHub (`gh`) vs Gitea ([`gt`](https://about.gitea.com/products/gitea-cli/)) via [forge.sh](./scripts/forge.sh) (auto-resolving `gt` / `gh` even when `~/.local/bin` or Homebrew is absent from `PATH`; override with `AHOO_SWARM_FORGE=github|gitea` and `AHOO_SWARM_GT_BIN` / `AHOO_SWARM_GH_BIN`, always invoking `gt --no-input`). Computes local changed paths with `git -c core.quotePath=false diff --no-relative --no-renames --ignore-submodules=none --name-only -z`, checks exact intersections across up to 500 open PRs (on GitHub, automatically paginates REST `/pulls/<n>/files` including `previous_filename` for >100-file truncated PRs; on Gitea, fetches exact REST files via `gt --no-input api --paginate`), failing closed if the API is unavailable or still truncated.
   - **Exit `0` (zero overlap):** ship immediately in parallel.
   - **Exit `75` (`HOLD`):** keep the branch unpushed locally (retaining its hotspot claim in `swarm-coordination`) until the overlapping PR merges, then rebase locally, re-run affected gates (`circuit-breaker.py test --gate <id>`), verify `patch-id` / delta review, and ship once.

Every gate verdict logs `detail` (the exact code), `slice_id`, and `tier` to `ship_events.jsonl`. Also verify repository-specific PR safety checks locally before pushing (bare `Review:` header at column 0 if required, verbatim findings + 1-line dispositions, `Limit:` explanations, compatibility labels, `## Breaking` / `## Behaviour changes`, and merged file/doc byte ceilings via `git merge-tree`).

## 2. Single-Push Launch & Verified Auto-Merge

Ship in one atomic sequence — `ship.sh` requires `<receipt.json>` and runs `ship-gate.sh` internally before `git push` (preserving exit `75` on `HOLD` and exit `1` on `REJECT` so the gate cannot be bypassed):

```bash
./scripts/ship.sh [--slice SLICE_JSON] <base-branch> <path/to/receipt.json> <pr-title> <pr-body-file> [label1,label2,...]
```

Sequence enforced by `ship.sh`:
1. Run `ship-gate.sh` (with `--slice` if supplied, passing `<base>`, `<receipt>`, `<pr-body-file>`, `<pr-title>`); abort without pushing on any `REJECT` or `HOLD`.
2. Push the exact locally approved commit pinned before `ship-gate.sh` **once** (`git push -u origin "$PIN_SHA:refs/heads/$BRANCH"`), aborting if `HEAD` moved while the gate ran.
3. Open a **ready** PR on GitHub (`gh`) or Gitea (`gt`) (auto-merge OFF, never draft).
4. Verify the remote head commit SHA via `git ls-remote origin "refs/heads/$BRANCH"`.
5. Enable squash auto-merge **only when `<base>` enforces required status checks** (GitHub: `gh pr merge "$PR" --squash --auto --match-head-commit "$REMOTE_SHA"`; Gitea: re-verify `gt pr view "$PR" --json head_sha` equals `$REMOTE_SHA` then `gt pr merge "$PR" --squash --auto --yes`, since Gitea forbids combining `--match-head-commit` with `--auto`). If `<base>` has no required checks (or protection cannot be verified), `ship.sh` leaves the PR open (`open_manual`) and prints a note.
6. Log the `SHIPPED` event with `slice_id` and `tier` (from `--slice`, else `circuit-breaker.py active-slice`, else the receipt) to `ship_events.jsonl`, then run `swarm-coordination/scripts/sync-outcomes.sh <base> 30` as a best effort, for at most 15 s, to record recently merged PRs. A failed or timed-out sync changes neither the output nor the exit code of `ship.sh`. `AHOO_SWARM_SKIP_POST_SHIP_SYNC=1` skips the sync; `AHOO_SWARM_NO_TELEMETRY=1` skips the event and the sync.

Use `Addresses #N` (never `Fixes #N`) when an issue is only partially resolved.

## 3. Safe PR Updates (Never Push While Auto-Merge Is Active)

When an open PR needs a rebase or fix:
1. Disable auto-merge first: `gh pr merge <pr> --disable-auto` (GitHub) or `gt pr merge <pr> --disable-auto` (Gitea).
2. Rebase/fix locally and re-run affected verification gates (a clean textual merge can still break semantics on `main`).
3. If `git patch-id --verbatim` changed, get a warm `--resume` delta review via `claude-collab` (new `receipt.json`). If verbatim `patch-id` is identical after a pure rebase, no new review is required, **but** because rebasing changes `HEAD^{tree}`, every acceptance gate of every slice in force must still have passing evidence on the new rebased `HEAD^{tree}` (`circuit-breaker.py test --gate <id>`, unless `test --gate <id> --merged --base origin/<base>` already passed on that exact merged tree before rebasing) before re-running `ship-gate.sh`.
4. Confirm zero conflict markers in every commit, push once (`git push --force-with-lease`), update any pinned review SHA in the PR body, re-verify `git ls-remote`, and re-enable auto-merge (GitHub: `gh pr merge <pr> --squash --auto --match-head-commit <new-sha>`; Gitea: verify `gt pr view <pr> --json head_sha` then `gt pr merge <pr> --squash --auto --yes`).

## 4. Clear-the-Runway & CI Triage

- **Large multi-module PR touching hotspots:** follow [references/runway.md](./references/runway.md) to pause auto-merge on smaller overlapping PRs until the large PR lands.
- **Red CI:** inspect failure logs first and classify into **transient flake** (`gh run rerun <run-id> --failed`) vs **deterministic `main` regression** (stop blind retries; hold pushes with `circuit-breaker.py main-broken arm`, notify coordinators via `MAIN-BROKEN`, land a surgical P0 unblock, then `circuit-breaker.py main-broken clear`). See [references/ci-triage.md](./references/ci-triage.md).

## When this skill is wrong

When `ship-gate.sh`, `ship.sh`, or `leak-scan.sh` rejects a valid change, misses an overlap or leak, or conflicts with the target repository's merge policy, follow the repository's rules and say so. If the plugin `ahoo-claude-swarm` is up to date, offer to report it for the user: an issue titled `[Skill] pr-delivery: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
