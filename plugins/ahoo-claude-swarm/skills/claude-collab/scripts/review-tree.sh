#!/usr/bin/env bash
# review-tree.sh AUTHOR_WT BASE REVIEW_WT
# Materializes the author's exact HEAD tree under a neutral commit message ("change under review")
# so author commit prose is omitted from the reviewed commit and the author worktree stays unblocked.
set -euo pipefail

[ $# -eq 3 ] || { echo "Usage: review-tree.sh AUTHOR_WT BASE REVIEW_WT" >&2; exit 64; }
AUTHOR_WT=$1
BASE=$2
REVIEW_WT_ARG=$3

# Canonicalize REVIEW_WT to an absolute path so `git -C "$AUTHOR_WT" worktree add` and
# subsequent `git -C "$REVIEW_WT"` calls resolve the exact same directory even for relative paths.
mkdir -p "$(dirname "$REVIEW_WT_ARG")"
REVIEW_WT="$(cd "$(dirname "$REVIEW_WT_ARG")" && pwd -P)/$(basename "$REVIEW_WT_ARG")"

# Ensure author worktree has no uncommitted edits that would diverge from reviewed HEAD.
if [ -n "$(git -C "$AUTHOR_WT" status --porcelain)" ]; then
  echo "ERROR: author worktree has uncommitted changes; commit cleanly before review" >&2
  exit 1
fi

# Refresh origin/<branch> when BASE references origin so merge-base matches ship-gate.sh (offline-safe).
case "$BASE" in
  origin/*)
    git -C "$AUTHOR_WT" fetch -q origin "${BASE#origin/}" 2>/dev/null \
      || echo "NOTE: git fetch $BASE skipped (offline or unavailable)" >&2
    ;;
esac

author_branch=$(git -C "$AUTHOR_WT" branch --show-current 2>/dev/null || echo "")
base_sha=$(git -C "$AUTHOR_WT" merge-base "$BASE" HEAD)
tree_sha=$(git -C "$AUTHOR_WT" rev-parse 'HEAD^{tree}')
neutral_commit=$(git -C "$AUTHOR_WT" -c user.name=review -c user.email=review@local commit-tree "$tree_sha" -p "$base_sha" -m 'change under review')

if [ -e "$REVIEW_WT/.git" ]; then
  git -C "$REVIEW_WT" checkout -q --detach "$neutral_commit"
else
  mkdir -p "$(dirname "$REVIEW_WT")"
  git -C "$AUTHOR_WT" worktree add -q --detach "$REVIEW_WT" "$neutral_commit"
fi

# Persist the author's branch and merge-base SHA in the review worktree's git admin dir (outside the working tree)
# so claude-run.sh records branch and computes patch_id identically to ship-gate.sh even when -B/-M are omitted.
review_gitdir=$(git -C "$REVIEW_WT" rev-parse --path-format=absolute --git-dir)
printf '%s\n' "$base_sha" >"$review_gitdir/collab-base"
if [ -n "$author_branch" ]; then
  printf '%s\n' "$author_branch" >"$review_gitdir/collab-branch"
else
  rm -f "$review_gitdir/collab-branch"
fi

printf '%s\n' "$neutral_commit"
