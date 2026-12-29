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

Before pushing any branch or opening/updating a PR, run `ship-gate.sh` directly (or let `ship.sh` enforce it automatically before `git push`):

```bash
./scripts/ship-gate.sh [--slice SLICE_JSON] [--local-only] [--update PR] <base-branch> <path/to/receipt.json> [optional-pr-body.md] [optional-pr-title]
```

(`--update` cannot be combined with `--local-only` — exit `64`.)

What `ship-gate.sh` enforces (in exact order):
1. **Preconditions & git-environment hardening:** unsets git/forge override env vars (`GIT_GRAFT_FILE`, `GIT_REPLACE_REF_BASE`, `GIT_SHALLOW_FILE`, `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_OBJECT_DIRECTORY`, `GIT_ALTERNATE_OBJECT_DIRECTORIES`, `GIT_COMMON_DIR`, `GIT_DIFF_OPTS`, `GIT_EXTERNAL_DIFF`, `GIT_PREFIX`, `GIT_CONFIG`, `GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_*`, `GIT_CONFIG_VALUE_*`, `GIT_CONFIG_PARAMETERS`, `GIT_SSH_COMMAND`, `GIT_SSH`, `GIT_PROXY_COMMAND`, `GIT_EXEC_PATH`, `XDG_CONFIG_HOME` after preserving `GH_CONFIG_DIR` if unset, `GH_REPO`, plus custom `GIT_CONFIG_GLOBAL`/`GIT_CONFIG_SYSTEM` when not `/dev/null`; users whose git credential helper relies on a custom `XDG_CONFIG_HOME` or non-default global git config path will need standard `~/.gitconfig`/`~/.config/git/config`) and sets `GIT_NO_REPLACE_OBJECTS=1`. Refuses in order: detached `HEAD` (`detached_head`), a local branch or tag named `origin/<base>` shadowing `refs/remotes/origin/<base>` (`shadowed_base_ref` — delete the local ref first), any `refs/replace/*` ref or non-empty `$GITDIR/info/grafts` (`replace_or_grafts` — remove replace refs or grafts first), a `core.hooksPath` diverting an installed `$GITDIR/hooks/pre-push` gate (`hooks_path_bypass`), pushing directly from `<base>` or the remote default branch (`push_to_base_branch`), missing receipt (`missing_receipt`), dirty worktree including submodules via `--ignore-submodules=none` (`dirty_worktree`), missing `--slice` file (`missing_slice_file`), and missing/unfetchable base ref (`missing_base_ref`, fetched with explicit refspec `"+refs/heads/$BASE:refs/remotes/origin/$BASE"` and verified against `FETCH_HEAD` to reject `fetch_head_mismatch`). In step 2, a `--slice` naming another branch is rejected (`slice_branch_mismatch`).
2. **Active-slice discovery & ancestry inheritance:** discovers **all** slices in force for the branch via `circuit-breaker.py active-slice` (including slices closed by approval and unmerged T3/T4 contracts inherited from carried ancestor commits across branch renames; fails closed with `HOLD` on unreadable slice JSON, missing contract file, or unmerged `missing_contract`). `--slice` adds constraints and never replaces the branch's own contracts. A closed slice whose reviewed commit (`closed_head`) is already in `<base>` retires automatically, and new production commits then need a new contract (`slice_missing`). After a squash merge, create a new branch or overwrite the old contract via `circuit-breaker.py slice-init --force` (never hand-edit or delete `$GITDIR/collab/slices/*.json`, which hooks write-protect); use a new `slice_id` for T3/T4 follow-up work because a reopened slice keeps its earlier `architect`/`implement` credit.
3. **Receipt v2 authenticity, critic sign-off & tiered fresh review (`circuit-breaker.py approval --slice-file`):** rejects (`REJECT`, exit `1`) any receipt that is not a recorded, non-synthetic Receipt v2 (`receipt_version == 2`, `circuit_breaker.synthetic == false`, `phase == "record"`, digest present in a scope's `review_log`), from a `review` or `rereview` with `session_origin_role == "review"`, `status == "ok"`, `cli_exit_code == 0`, `verdict == "approved"`, `open_blocking == 0`, `not_checked_material == 0`, `reviewed_files_count >= 1` unless `patch_id == "empty"` (`reviewed_files_missing`), `claude-opus-5-6` with matching `actual_models` and `effort == "xhigh"`, matching `schemas/findings.json` SHA-256, `tree` OR verbatim `patch_id` matching `HEAD`, and `r.base_sha` an ancestor of `merge-base(origin/<base>, HEAD)` (`partial_diff`). Holds (`HOLD`, exit `75`) in order on:
   - `review_disagreement` (verdict shopping across scopes/renames),
   - `circuit_breaker` (corrupt breaker state or an **inherited** blocking breaker),
   - `open_findings` (unsettled entries in `findings_ledger`),
   - `minor_undisposed` (open `minor` finding without `accept`/`follow_up` and >= 20-char `disposition_rationale`),
   - `suspected_open` (open finding with `evidence == "suspected"`),
   - `missing_contract` (deleted or inherited unmerged T3/T4 contract),
   - `critic_disagreement` (any unwaived adverse non-Claude critic record on the shipped tree/patch on **every** tier including T1, or an earlier objection on a carried commit not yet lifted by the **same** model),
   - `critic_missing` (effective tier >= `T2`, where effective tier includes the live diff floor; record via `circuit-breaker.py record-critic`),
   - `fresh_review_required` (missing fresh blind `review` on the shipped tree/patch: required for effective tier >= `T3` or after any rework; an R1 fresh approval passes on every tier).
   On approval, `approval` emits `SIGNOFF {...}` (`tier_rank`, `fresh`, `critic_status`, `critics`, `verdict`).
4. **Conflict & hardened leak scan:** verifies `git merge-tree --write-tree origin/<base> HEAD` succeeds cleanly, then calls [leak-scan.sh](./scripts/leak-scan.sh). `leak-scan.sh` uses a hunk-counted Python parser (`python3 -B -I -S`) across **every commit** in `<base>..HEAD` (including merged sub-branches via `--cc` and renames, immune to `+` prefix tricks or `++ b/...` header spoofing, and failing closed with `shallow_history_boundary` if `$GITDIR/shallow` truncates any commit inside the scanned range), commit metadata (author/committer names, emails, messages), changed paths, branch name, PR title, and PR body against:
   - AI-attribution patterns,
   - optional local private denylist (`~/.gemini/config/private-denylist.txt`, resolved from the real account home via `pwd.getpwuid` rather than `$HOME`, one regex per line; prints a `WARN` on stderr when absent while still running built-in detectors; fails closed on invalid regexes or missing PR body files; hides paths and never echoes patterns),
   - **16 built-in secret detectors** (zero path exemptions; prefix/boundary value-only placeholder checks so `real-token # EXAMPLE` and embedded substrings like `mytest_...` still fail): `pem_private_key`, `aws_access_key_id`, `aws_secret_key` (including `SecretAccessKey`, `-`/`.` separators, and type annotations), `gcp_service_account`, `github_token`, `gitlab_token`, `gitea_token`, `anthropic_key`, `openai_key`, `stripe_key`, `slack_token`, `jwt` (decoded `alg` header), `url_credentials` (including driver suffixes like `postgresql+asyncpg` and `mssql`/`sqlserver`, excluding local/example/test/invalid hosts), `maven_password`, `gradle_credential` (`*.properties`), `npm_auth`,
   - secret-bearing filenames (`--diff-filter=ACR`, deletions ignored: SSH keys `id_rsa`/`id_dsa`/`id_ecdsa`/`id_ed25519*`, keystores `*.p12`/`*.pfx`/`*.jks`/`*.keystore`/`*.ppk`/`*.kdbx`, `credentials.json`, `.netrc`, `.git-credentials`, `.pypirc`, `.aws/credentials`, `.env`/`.env.*` except `example`/`sample`/`template`/`dist`/`schema`/`defaults`, and `*.pem` unless holding only certificates/public keys; warnings only under `test`/`tests`/`testdata`/`fixtures`/`__fixtures__`/`example`/`examples`/`docs`).
   - Output is always redacted (`LEAK_FAIL: <rule> <commit7> <path>:<line> value=<first 4>…(<len>) fingerprint=<16 hex>`, zero chars for passwords). Verified false positives are waived by a human adding the 16-hex `fingerprint` to `~/.gemini/config/leak-allowlist.txt` (write-protected from agents; prints a note when used).
5. **Slice contract validation & path scope:** validates every slice in force (`--slice` and all discovered slices) with `slice-check.py validate` (`invalid_slice`). Every changed file must match `allowed_paths` of **at least one** slice in force (non-empty array of non-empty strings; `["**"]` for unrestricted) and `forbidden_paths` of **none**; an explicit `--slice` must also cover every changed file by itself (`REJECT`, `slice_scope_violation`).
6. **`MAIN-BROKEN` marker (exit code `75` = `HOLD`):** while `$GITDIR/collab/main-broken.json` exists (optionally scoped by `.base`; missing `.base` holds all bases), `ship-gate.sh` holds non-emergency pushes. Manage only via `circuit-breaker.py main-broken arm|clear`. Pass `AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1` only for the surgical P0 unblock PR; see [references/ci-triage.md](./references/ci-triage.md).
7. **Automatic circuit breaker & routing gate (`circuit-breaker.py gate`, exit code `75` = `HOLD`):** holds on `slice_missing`, `missing_contract`, any open blocking scope, inherited, or repo-wide `_repo.json` breaker (including `shell_write_bypass` and `implement_runaway`), any unresolved `directive` breaker (e.g. `neon_test_stall` at 1 counted red, logged with `detail=<rule>`), T4 or evidence-triggered T3 `architect_routing`, `T2`–`T4` `tier_routing` (including live diff tier floor and post-`implement` re-lock), `UNKNOWN_BASE` (on T1 when base is unknown), or corrupt breaker state. Runs under `--local-only` too; `AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1` does **not** bypass it. Never delete protected breaker files (`circuit-breaker.py override` is user-only).
8. **Tree-bound acceptance gate evidence (`circuit-breaker.py evidence --report-status`, exit code `1` = `REJECT`):** verifies every declared acceptance gate of every slice in force passed on `HEAD^{tree}` (`circuit-breaker.py test --gate <id>` on a clean tree; `--merged --base origin/<base>` resolves `needs_merged_tree` without moving `HEAD`; `test -- <cmd>` writes no ship evidence). Rejects with `missing_gate_evidence` (`missing`, `missing_gates` — including when `max(tier, locked, floor) >= 3` and no gates are declared — `failed`, `stale_command`, `invalid_slice`, `merge_conflict`, or `needs_merged_tree`), and emits `GATES_STATUS` (`none_declared`, `passed_head`, or `passed_merged`) into the push token signoff (`gates_status`).
9. **Local hotspot claim & open-PR file-overlap queue (exit code `75` = `HOLD`):** first checks local cross-branch live hotspot claims via `swarm-coordination/scripts/claim-check.py conflicts` (runs even under `--local-only`, holding with `claim_conflict` or `claim_unreadable`; skipped when no claims directory exists). Then (skipped under `--local-only`) auto-detects GitHub (`gh`) vs Gitea ([`gt`](https://about.gitea.com/products/gitea-cli/)) via [forge.sh](./scripts/forge.sh) (override with `AHOO_SWARM_FORGE=github|gitea` and `AHOO_SWARM_GT_BIN` / `AHOO_SWARM_GH_BIN`, always invoking `gt --no-input`). Checks exact path intersections across up to 500 open PRs (paginating REST `/pulls/<n>/files` including `previous_filename`), failing closed on API errors or remaining truncation.
10. **`HEAD`, branch & base stability check:** rejects if `HEAD`, the current branch, or `origin/<base>` (`base_moved`) moved while steps 2–9 ran.
11. **One-time 120s push token issuance (`circuit-breaker.py push-token issue`, skipped under `--local-only`):** re-runs `decide_approval()` and writes an `0600` single-use token to `$GITDIR/collab/push-tokens/<sha>.json` bound to `sha`, `tree`, `branch`, `base`, `base_sha`, normalized `remote_url` (userinfo stripped), `receipt_sha256`, `action` (`create`|`update`), `pr`, and `signoff` (including `gates_status`; fixed 120s TTL; agent hooks deny calling `push-token issue` directly and deny raw `git push` without a valid token; `ship.sh` installs an `EXIT` trap to prune any unused token on failure). Install the matching git `pre-push` hook once per repo via:
    ```bash
    ../claude-collab/scripts/circuit-breaker.py install-hooks [--force]
    ```
    (`--force` chains any pre-existing foreign `pre-push` hook as `pre-push.ahoo-chained` and requires `force_ask`). The hook atomically consumes branch push tokens (all-or-nothing across multi-ref pushes), rejects `remote_mismatch` if pushed to a different remote URL, allows feature-branch deletion (denies deleting `main`/`master`/`develop`/remote default), allows tags only on ancestors of the remote default branch, denies tag deletion and non-branch refs, and allows pushes when no swarm state exists. Humans may set `AHOO_SWARM_SKIP_PUSH_GATE=1` in an emergency outside the agent (logs an audited `push_gate` override event; denied inside agent commands).

Every gate verdict logs `detail`, `slice_id`, and `tier` to `ship_events.jsonl`. Also verify repository-specific PR safety checks locally before pushing (bare `Review:` header at column 0 if required, verbatim findings + 1-line dispositions, `Limit:` explanations, compatibility labels, `## Breaking` / `## Behaviour changes`, and merged file/doc byte ceilings via `git merge-tree`).

## 2. Single-Push Launch & Verified Auto-Merge

Ship in one atomic sequence — `ship.sh` requires `<receipt.json>` and runs `ship-gate.sh` internally before `git push` (preserving exit `75` on `HOLD`, exit `1` on `REJECT`, and exit `64` on usage error so the gate cannot be bypassed):

```bash
./scripts/ship.sh [--slice SLICE_JSON] [--no-auto-merge] <base-branch> <path/to/receipt.json> <pr-title> <pr-body-file> [label1,label2,...]
```

Sequence enforced by `ship.sh`:
1. Pin `HEAD`, tree, and branch, then run `ship-gate.sh` (with `--slice` if supplied, passing `<base>`, `<receipt>`, `<pr-body-file>`, `<pr-title>`); abort without pushing on any `REJECT`, `HOLD`, or usage error.
2. Verify the one-time push token (`push-token verify`), confirm `HEAD`, tree, and branch still match the pinned values, and compare `git ls-remote origin "refs/heads/$BASE"` against the token's `base_sha` (exiting `1` with `base_moved` without pushing if `<base>` moved or `ls-remote` fails).
3. Push the exact locally approved commit **once** (`git push -u origin "$PIN_SHA:refs/heads/$BRANCH"`), then prune the token (`push-token prune --sha "$PIN_SHA"`).
4. Verify the remote head commit SHA via `git ls-remote origin "refs/heads/$BRANCH"`.
5. Open a **ready** PR on GitHub (`gh`) or Gitea (`gt`) (auto-merge OFF, never draft).
6. Unless `--no-auto-merge` is passed, query named required checks via `forge_required_check_names` (GitHub branch protection + paginated rulesets; Gitea `status_checks`; optional `AHOO_SWARM_REQUIRED_CHECKS="ci,lint"` requires every listed name to be present, else leaves the PR open with a NOTE naming the missing ones; names that contain a comma need a JSON array, `'["test (18, linux)", "lint"]'`, or one name per line). When required checks are verified, re-verify PR identity via `forge_pr_view` (`OPEN`, same repo, `head == branch`, `base == <base>`, `head_sha == PIN_SHA`, else `auto_merge_failed`), then enable squash auto-merge (GitHub: `gh pr merge "$PR" --squash --auto --match-head-commit "$REMOTE_SHA"`; Gitea: `gt pr merge "$PR" --squash --auto --yes`, since Gitea forbids combining `--match-head-commit` with `--auto`). If `<base>` has no required checks (or protection cannot be verified), `ship.sh` leaves the PR open (`open_manual`) and prints a note.
7. Log the `SHIPPED` event with `action: "create"`, `slice_id`, `tier`, and `required_checks` (when auto-merge was enabled) to `ship_events.jsonl`, then run `swarm-coordination/scripts/sync-outcomes.sh <base> 30` as a best effort, for at most 15 s, to record recently merged PRs. A failed or timed-out sync changes neither the output nor the exit code of `ship.sh`. `AHOO_SWARM_SKIP_POST_SHIP_SYNC=1` skips the sync; `AHOO_SWARM_NO_TELEMETRY=1` skips the event and the sync.

Use `Addresses #N` (never `Fixes #N`) when an issue is only partially resolved.

## 3. Safe PR Updates (`ship.sh --update PR` — Never Push While Auto-Merge Is Active)

When an open PR needs a rebase or fix, prepare the updated commit locally first:
1. Fetch `origin` (`git fetch origin`), rebase or apply the fix locally, and re-run **all** acceptance gates of every slice in force on the new clean `HEAD^{tree}` (`circuit-breaker.py test --gate <id>`, unless `test --gate <id> --merged --base origin/<base>` already passed on that exact merged tree before rebasing).
2. If `git patch-id --verbatim` changed, complete the required review (`rereview`, plus a fresh blind `review` for T3+ or after any rework) and record the non-Claude critic via `circuit-breaker.py record-critic` (required for T2+, or if an earlier critic objected). If verbatim `patch-id` is identical after a pure rebase, both the review receipt and the critic record survive by `patch_id`.
3. Update the open PR atomically via `ship.sh --update`:
   ```bash
   ./scripts/ship.sh --update <pr-number> [--slice SLICE_JSON] [--force-with-lease] [--no-auto-merge] <base-branch> <path/to/receipt.json>
   ```
   Pass `--force-with-lease` only when the update rewrites commits (rebase/amend); it is refused without `--update` (exit `64`) and requires `refs/remotes/origin/<branch>` to match the PR's current remote head (`remote_head_unseen` refuses overwriting unseen remote commits).

Exact sequence enforced by `ship.sh --update <pr>`:
1. Pin `HEAD`, tree, and branch; inspect the PR via `forge_pr_view` (`gh`/`gt`) and require `OPEN`, same repository (no cross-repo forks), `head == branch`, and normalized `base == <base-branch>` (`pr_not_found`, `pr_not_open`, `pr_cross_repository`, `pr_head_mismatch`, `pr_base_mismatch`).
2. If the PR's remote `head_sha` already equals `HEAD`: print `NOTHING_TO_UPDATE`, exit `0`, and touch nothing.
3. If the old remote head is not an ancestor of `HEAD`: require `--force-with-lease` and `refs/remotes/origin/<branch> == old_head` (`non_fast_forward` / `remote_head_unseen`).
4. Disable auto-merge first (GitHub when enabled; Gitea always attempts and aborts only if the PR timeline shows a scheduled merge), then re-verify the PR is still `OPEN` with `auto_merge == false` (recording `was_auto_merge_enabled`). **If any later step fails, auto-merge stays OFF** and a note says so.
5. Run `ship-gate.sh --update <pr> ...` (full 11-step gate + issues one-time push token).
6. Verify the push token, pinned `HEAD`/tree/branch, and remote `base_sha` (`base_moved` aborts before push), push once with compare-and-swap lease (`git push --force-with-lease="refs/heads/$BRANCH:$OLD_SHA" origin "$PIN_SHA:refs/heads/$BRANCH"`), prune the token, verify `git ls-remote`, and re-view the PR (`merged_before_update` if it merged meanwhile).
7. Post a clean public update comment (new SHA, tree, review status, second-model sign-off status, acceptance gates — zero model/slice/path leakage; warning-only on comment failure).
8. Re-enable auto-merge only if `was_auto_merge_enabled` was true, `--no-auto-merge` was not passed, and named required status checks are verified via `forge_required_check_names` (honoring `AHOO_SWARM_REQUIRED_CHECKS`).
9. Log `SHIPPED` (`action: "update"`, `prev_sha`, and `required_checks` when auto-merge was enabled) to `ship_events.jsonl`, print `UPDATED pr=#N sha=... prev=... mode=... forge=... url=...`, and run best-effort `sync-outcomes.sh` (which excludes `action == "update"` events from `first_ship_sha_matched` so updated PRs are never miscounted as first-push green).

## 4. Clear-the-Runway & CI Triage

- **Large multi-module PR touching hotspots:** follow [references/runway.md](./references/runway.md) to pause auto-merge on smaller overlapping PRs until the large PR lands.
- **Red CI:** inspect failure logs first and classify into **transient flake** (`gh run rerun <run-id> --failed`) vs **deterministic `main` regression** (stop blind retries; hold pushes with `circuit-breaker.py main-broken arm`, notify coordinators via `MAIN-BROKEN`, land a surgical P0 unblock, then `circuit-breaker.py main-broken clear`). For PR-specific `gate_escape` fixes, update the PR via `ship.sh --update <pr>`. See [references/ci-triage.md](./references/ci-triage.md).

## When this skill is wrong

When `ship-gate.sh`, `ship.sh`, or `leak-scan.sh` rejects a valid change, misses an overlap or leak, or conflicts with the target repository's merge policy, follow the repository's rules and say so. If the plugin `ahoo-claude-swarm` is up to date, offer to report it for the user: an issue titled `[Skill] pr-delivery: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
