#!/usr/bin/env bash
# review-tree.sh AUTHOR_WT BASE REVIEW_WT
# Materializes the author's exact HEAD tree under a neutral commit message ("change under review")
# so author commit prose is omitted from the reviewed commit and the author worktree stays unblocked.
set -euo pipefail

[ $# -eq 3 ] || { echo "Usage: review-tree.sh AUTHOR_WT BASE REVIEW_WT" >&2; exit 64; }
AUTHOR_WT=$1
BASE=$2
REVIEW_WT=$3

# Ensure author worktree has no uncommitted edits that would diverge from reviewed HEAD.
if [ -n "$(git -C "$AUTHOR_WT" status --porcelain)" ]; then
  echo "ERROR: author worktree has uncommitted changes; commit cleanly before review" >&2
  exit 1
fi

base_sha=$(git -C "$AUTHOR_WT" merge-base "$BASE" HEAD)
tree_sha=$(git -C "$AUTHOR_WT" rev-parse 'HEAD^{tree}')
neutral_commit=$(git -C "$AUTHOR_WT" commit-tree "$tree_sha" -p "$base_sha" -m 'change under review')

if [ -e "$REVIEW_WT/.git" ]; then
  git -C "$REVIEW_WT" checkout -q --detach "$neutral_commit"
else
  mkdir -p "$(dirname "$REVIEW_WT")"
  git -C "$AUTHOR_WT" worktree add -q --detach "$REVIEW_WT" "$neutral_commit"
fi

printf '%s\n' "$neutral_commit"
