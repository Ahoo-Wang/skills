# Ground-Truth Recovery Protocol

Never trust Swarm UI status badges (such as stale `hit an error` indicators left behind after a network outage or app restart). Always rebuild state from authoritative local and remote sources.

## 1. Run `reconcile.sh`

```bash
./scripts/reconcile.sh [base-branch]
```

It inspects five ground-truth sources:
1. Every linked `git worktree` (`HEAD`, branch name, dirty state, ahead/behind `origin/<base>`).
2. Active hotspot claims in `$(git rev-parse --git-common-dir)/collab/claims/` (flagging expired TTLs).
3. Latest `receipt.json` files in `$(git rev-parse --git-common-dir)/collab/runs/`.
4. Open PRs on GitHub (`gh pr list --state open --limit 500`) or Gitea (`gt pr list --state open --limit 500`) and remote branch tips (`git ls-remote`).
5. Live local `claude` and build processes (`ps -ef`).

## 2. Recovery Actions by Failure Mode

- **Stale UI error on an idle/queued worker:** ping the worker **once** on the board asking for a 1-line status check against its worktree `HEAD`. If it replies with its clean commit SHA, clear the alarm and keep it queued.
- **Silent worker with no live process:** spawn a fresh `Gemini Neon (High)` worker pointing at the **same** existing worktree (or recover its clean local commit into a fresh `share` worktree) and hand it the original `slice.json`. Never discard uncommitted or committed work without checking `git status` and `git log -n 3`.
- **Interrupted `claude-run.sh` run:** check `$OUT_DIR/session_id` (always written before launch). Resume the interrupted turn cleanly via `claude-run.sh rereview -r "$(cat "$OUT_DIR/session_id")" ...` (or `--resume` for architect) so paid prompt cache and reasoning progress are preserved.
- **Orphaned hotspot claim:** if the owning worker is dead and no open PR or held clean branch exists for that bucket, run `./scripts/claim.sh release <bucket>` before dispatching a new slice.
