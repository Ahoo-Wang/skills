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

## 2. Recovery Actions by Failure Mode

- **Stale UI error on an idle/queued worker:** ping the worker **once** on the board asking for a 1-line status check against its worktree `HEAD`. If it replies with its clean commit SHA, clear the alarm and keep it queued.
- **Silent worker with no live process:** spawn a fresh `Gemini Neon (High)` worker pointing at the **same** existing worktree (or recover its clean local commit into a fresh `share` worktree) and hand it the original `slice.json`. Never discard uncommitted or committed work without checking `git status` and `git log -n 3`.
- **Interrupted `claude-run.sh` run:** check `$OUT_DIR/session_id` (always written before launch). Resume the interrupted turn cleanly via `claude-run.sh rereview -r "$(cat "$OUT_DIR/session_id")" ...` (or `--resume` for architect) so paid prompt cache and reasoning progress are preserved.
- **Orphaned hotspot claim:** if the owning worker is dead and no open PR or held clean branch exists for that bucket, run `./scripts/claim.sh release <bucket>` before dispatching a new slice.
- **`OPEN` breaker (2C):** it survives crashes and restarts on purpose; resolve it by its `required_action`, never by deleting its file in `collab/breakers/`:
  - `implement` → one `claude-run.sh implement` run with all open findings; reviews are refused until it succeeds.
  - `architect` → a `claude-run.sh architect` redesign; `implement` and reviews are refused until it succeeds.
  - `doctor` (scope `repo`, after `wrong_model` / `tree_modified`) → `claude-collab/scripts/doctor.sh`. Every role on every branch is refused until it passes on the matching `trip_seq`; if the breaker tripped again meanwhile, run it again.
- **`CORRUPT` breaker file (2C):** nothing can be read from it, so its scope (for `_repo.json`: the whole repository) refuses every run and `ship-gate.sh` holds; `doctor.sh` cannot clear it. Report it to the user. When they decide to go on, `circuit-breaker.py override --scope <scope> --reason "<why>"` with the scope that 2C prints moves the file aside.
- **Waiving an `OPEN` breaker:** the same `override` command, and likewise only when the user decides it. It logs the reason to `breaker_events.jsonl` first and keeps the counters, so the next review that does not converge trips again.
- **`BREAKERS_UNAVAILABLE` (2C):** the breaker state is unknown, not clear. Repair `python3` and run `reconcile.sh` again before dispatching.
- **Leftover `main-broken.json` (2B):** if its unblock PR has merged and the base is green again, run `circuit-breaker.py main-broken clear --reason "<reason>"`; otherwise contact its `owner`.
