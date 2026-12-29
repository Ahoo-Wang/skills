# Ground-Truth Recovery Protocol

Never trust Swarm UI status badges (such as stale `hit an error` indicators left behind after a network outage or app restart). Always rebuild state from authoritative local and remote sources.

## 1. Run `reconcile.sh`

```bash
./scripts/reconcile.sh [base-branch]
```

It inspects these ground-truth sources:
1. Every linked `git worktree` (`HEAD`, branch name, dirty state, ahead/behind `origin/<base>`).
2. Active hotspot claims in `$(git rev-parse --git-common-dir)/collab/claims/` (flagging expired TTLs).
   - **2B:** an armed `collab/main-broken.json`, which makes `ship-gate.sh` hold pushes (shown only while it exists).
   - **2C (`OPEN CIRCUIT BREAKERS`):** `circuit-breaker.py status --open` lists every `OPEN` breaker and every `CORRUPT` state file with its `required_action`, its reason, and the commands that resolve it, or prints `NO_OPEN_BREAKERS`. If `python3` or the script fails, it prints `BREAKERS_UNAVAILABLE` and the other sections still run.
3. Latest `receipt.json` files in `$(git rev-parse --git-common-dir)/collab/runs/`.
4. Open PRs on GitHub (`gh pr list --state open --limit 500`) or Gitea (`gt pr list --state open --limit 500`) and remote branch tips (`git ls-remote`).
5. Live local `claude` and build processes (`ps -ef`).

After the report it refreshes `synced_prs.jsonl` with `sync-outcomes.sh --timeout 15 --if-stale <base-branch>`, so that `kpi.sh` and `retro.sh` know the PRs that merged meanwhile. This is best effort: it prints nothing, asks the forge only when the last sync is more than 5 minutes ago, and a failure changes neither the report nor the exit code. It is left out with `AHOO_SWARM_NO_TELEMETRY=1`, and while the repository has no `collab/telemetry/`.

## 2. Recovery Actions by Failure Mode

- **Stale UI error on an idle/queued worker:** ping the worker **once** on the board asking for a 1-line status check against its worktree `HEAD`. If it replies with its clean commit SHA, clear the alarm and keep it queued.
- **Silent worker with no live process:** spawn a fresh `Gemini Neon (High)` worker pointing at the **same** existing worktree (or recover its clean local commit into a fresh `share` worktree) and hand it the original `slice.json`. Never discard uncommitted or committed work without checking `git status` and `git log -n 3`.
- **Interrupted or limit-hit `claude-run.sh` run:** for non-synthetic runs, `claude-run.sh` writes both `$OUT_DIR/session_id` and its origin role in `$GITDIR/collab/sessions/<sid>` before launching `claude`, so if the runner dies mid-run or an `implement` run hits `timeout` / `error_max_budget_usd` (`IMPLEMENT_CONTINUES n/3`, clearing `implement.pending` without incrementing `stalls`), you can resume with the **matching** role (`claude-run.sh implement -r "$(cat "$OUT_DIR/session_id")" ...` adds the prior session cost to `--max-budget-usd`, or start a fresh `implement` run; 3 consecutive continuations trip `implement_runaway` → `architect`): `claude-run.sh rereview -r "$(cat "$OUT_DIR/session_id")" ...` is **only** valid for a session originated by `review` (enforced with exit `64`); resume an interrupted `implement` or `architect` session with its own role (`claude-run.sh implement -r ...` or `claude-run.sh architect -r ...`), never `rereview -r`. Never resume a `review` session with `implement`, or vice versa.
- **Hotspot claim release:** releasing a live claim requires its matching `<owner>`: `./scripts/claim.sh release <bucket> <owner>`. Only an expired or orphaned claim (when the owning worker is dead and no open PR or held clean branch exists for that bucket) may be released without `<owner>` (`./scripts/claim.sh release <bucket>`).
- **`OPEN` breaker or unresolved `directive` (2C):** it survives crashes, restarts, and branch renames (inherited via ancestor commits) on purpose; resolve it by its `required_action`, never by editing or deleting protected files in `collab/`:
  - `directive` (e.g. `neon_test_stall` at 1 counted red) → allows edits, reviews, and `implement`, but holds `ship-gate.sh` (`HOLD`, exit `75`) until cleared by a passing `circuit-breaker.py test`, an approved review, an `ok` `implement` run, or user `override`.
  - `implement` → one `claude-run.sh implement` run with all open findings; reviews are refused until it succeeds (for an inherited breaker on a renamed branch, `implement` resolves it only if the foreign branch ref no longer exists; `architect` always can).
  - `architect` → a `claude-run.sh architect` redesign; `implement` and reviews are refused until it succeeds.
  - `shell_write_bypass` (left over from an earlier version of the plugin; nothing trips it any more) → reverting the files no longer clears it: run its `required_action` (`implement` / `architect`) or obtain a user `override`.
  - `restore_slice` (`missing_contract` from a deleted or inherited unmerged T3/T4 contract) → restore via `circuit-breaker.py slice-init --force --id <id> --tier <tier> --branch <this> ...` (cannot lower tier) or user `override --scope branch:<this> --slice <id>`.
  - `doctor` (scope `repo`, after `wrong_model` / `tree_modified`) → `claude-collab/scripts/doctor.sh`. Every role on every branch is refused until it passes on the matching `trip_seq`; if the breaker tripped again meanwhile, run it again.
- **`CORRUPT` breaker file (2C):** nothing can be read from it, so its scope (for `_repo.json`: the whole repository) refuses every run and `ship-gate.sh` holds; `doctor.sh` cannot clear it. Report it to the user. When they decide to go on, `circuit-breaker.py override --scope <scope> --reason "<why>"` with the scope that 2C prints moves the file aside.
- **Waiving an `OPEN` breaker, reviewer veto, fresh review, or critic rule:** the same `override` command, and likewise only when the user decides it (`force_ask`). Flags `--slice`, `--review`, `--fresh`, and `--critic` are mutually exclusive: it logs the reason to `breaker_events.jsonl` first, waives one item per call (for T4: first `architect_routing`, then `tier_routing`), and keeps counters so the next review that does not converge trips again. Pass `--review <session_id>` to waive a reviewer's existing vetoes and open ledger items; pass `--fresh` or `--critic <record-id>|missing` (with optional `--base REF`) to waive `fresh_review_required`, `critic_disagreement`, or `critic_missing` for `HEAD`'s exact tree/patch only (the next commit requires a fresh waiver). `circuit-breaker.py status` also prints any open ledger keys (`LEDGER open=N`).
- **Expired/missing push token or `pre-push` refusal:** never bypass with `--no-verify` or edit `$GITDIR/collab/push-tokens/` (hooks deny both). Re-run `ship.sh` (or `ship.sh --update <pr>`), which runs `ship-gate.sh` to issue a fresh 120s single-use token and consumes it atomically during the push. Clean up expired tokens with `circuit-breaker.py push-token prune`.
- **`push_hook_missing` (`HOLD`, exit `75`):** git runs no push gate in this repository. Run the `install-hooks` command that `ship-gate.sh` prints, or, when `core.hooksPath` leads to committed or shared hooks, have the user add the line that `install-hooks` prints to the `pre-push` hook there; then ship again.
- **`collab_unreadable` (push gate fails closed):** when `$GITDIR/collab` exists but cannot be read or traversed (e.g., `chmod 000`), the git `pre-push` gate refuses with `collab_unreadable` instead of treating swarm state as absent, and agent hooks still deny a raw `git push`. Restore read/traverse permissions (`chmod u+rx "$GITDIR/collab"`) and re-run `reconcile.sh`.
- **`BREAKERS_UNAVAILABLE` (2C):** the breaker state is unknown, not clear. Repair `python3` and run `reconcile.sh` again before dispatching.
- **Leftover `main-broken.json` (2B):** if its unblock PR has merged and the base is green again, run `circuit-breaker.py main-broken clear --reason "<reason>"`; otherwise contact its `owner`.
