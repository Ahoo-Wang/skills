# Clear-the-Runway Protocol

When a large multi-module PR (e.g., SPI/contract overhaul, shared design doc update, or common test-fixture refactor) is ready and touches hotspot files overlapped by smaller open PRs:

1. **Broadcast runway start:** post `RUNWAY <large-pr> on <hotspot-files>` to the swarm board and sibling coordinators.
2. **Pause smaller overlapping PRs:** run `gh pr merge <small-pr> --disable-auto` (GitHub) or `gt pr merge <small-pr> --disable-auto` (Gitea) on open smaller PRs that touch those same hotspot files so they do not merge first and force a costly 20-minute rebase/CI cycle on the large PR.
3. **Hold local overlapping branches:** `ship-gate.sh` automatically returns exit code `75` (`HOLD`) for local branches overlapping the large PR; keep their hotspot claims active locally.
4. **Land the large PR:** once the large PR merges cleanly onto `origin/main`, broadcast `RUNWAY <large-pr> off <merged-sha>` and `CONTRACT-CHANGED <merged-sha> <modules>`.
5. **Unblock smaller PRs:** rebase smaller PRs locally onto the new `origin/main`, re-run **all** acceptance gates of every slice in force (`circuit-breaker.py test --gate <id>`) on the new rebased `HEAD^{tree}` (unless `test --gate <id> --merged --base origin/main` already recorded passing evidence for that exact merged tree before rebasing), plus a warm `--resume` delta review if verbatim `patch-id` changed, push once, and re-enable SHA-pinned auto-merge.
