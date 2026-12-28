#!/usr/bin/env bash
# review-tree.sh AUTHOR_WT BASE REVIEW_WT
# Materializes the author's exact HEAD tree under a neutral commit message ("change under review") in a repository of
# its own, which holds that commit and its base and nothing else: no commit prose, no branches and no other commits of
# the author. The author worktree stays unblocked. Prints the neutral commit.
#
# What claude-run.sh and circuit-breaker.py need to know lies in REVIEW_WT/.git, outside of the working tree:
# collab-gitdir and collab-worktree (where the author works), collab-base and collab-branch.
#
# REVIEW_WT is replaced when an earlier review-tree.sh made it, or when it is an empty directory.
# Exit codes: 64 - wrong usage, or a REVIEW_WT that must not be touched; 1 and others - the author tree is not ready.
set -euo pipefail

[ $# -eq 3 ] && [ -n "$1" ] && [ -n "$3" ] || { echo "Usage: review-tree.sh AUTHOR_WT BASE REVIEW_WT" >&2; exit 64; }
AUTHOR_WT=$1
BASE=$2
REVIEW_WT_ARG=$3

refuse() {
  echo "ERROR: $1" >&2
  exit 64
}

# Prints the absolute path $1 without empty, `.` and `..` segments.
lexical_path() {
  local rest="$1/" seg out=''
  while [ -n "$rest" ]; do
    seg=${rest%%/*}
    rest=${rest#*/}
    case "$seg" in
      ''|.) ;;
      ..) out=${out%/*} ;;
      *) out=$out/$seg ;;
    esac
  done
  printf '%s\n' "${out:-/}"
}

# Prints the absolute path $1 with the symbolic links in what exists of it followed. Creates nothing. Fails on a link
# that leads to no directory, because nobody knows where the rest of the path would end up.
physical_path() {
  local p="$1" rest='' dir
  while ! dir=$(cd -P -- "$p" 2>/dev/null && pwd -P); do
    [ ! -L "$p" ] || return 1
    rest=/${p##*/}$rest
    p=${p%/*}
    p=${p:-/}
  done
  lexical_path "$dir$rest"
}

# Whether the directory $1 is $2 or holds it. Compares files and not names, which may differ in case or by a mount.
holds() {
  local p="$2"
  while ! [ "$p" -ef "$1" ]; do
    [ "$p" != / ] || return 1
    p=${p%/*}
    p=${p:-/}
  done
}

AUTHOR_TOP=$(git -C "$AUTHOR_WT" rev-parse --show-toplevel) || refuse "AUTHOR_WT ($AUTHOR_WT) is no git worktree"
AUTHOR_TOP=$(cd "$AUTHOR_TOP" && pwd -P)
AUTHOR_GITDIR=$(git -C "$AUTHOR_WT" rev-parse --path-format=absolute --git-common-dir)
AUTHOR_GITDIR=$(cd "$AUTHOR_GITDIR" && pwd -P)

# Where the review tree goes. Nothing is created, removed or checked out until this is known to be safe.
raw=$REVIEW_WT_ARG
while [ "$raw" != / ] && [ "${raw%/}" != "$raw" ]; do raw=${raw%/}; done
[ ! -L "$raw" ] || refuse "REVIEW_WT ($REVIEW_WT_ARG) is a symbolic link"
case "$raw" in /*) ;; *) raw=$PWD/$raw ;; esac
# Twice, because a `..` behind a directory that does not exist may lead back to a link: missing/../link/x.
for _ in 1 2; do
  raw=$(physical_path "$raw") || refuse "REVIEW_WT ($REVIEW_WT_ARG) leads through a dangling symbolic link"
  [ ! -L "$raw" ] || refuse "REVIEW_WT ($REVIEW_WT_ARG) is a symbolic link"
done
REVIEW_WT=$raw

for taken in "$AUTHOR_TOP" "$AUTHOR_GITDIR"; do
  if holds "$REVIEW_WT" "$taken" || holds "$taken" "$REVIEW_WT"; then
    refuse "REVIEW_WT ($REVIEW_WT) overlaps with what belongs to the author ($taken)"
  fi
done

# What is there now, and how it is removed once the new tree is ready.
OLD=''
if [ -f "$REVIEW_WT/.git/collab-gitdir" ]; then
  OLD=isolated
elif [ -e "$REVIEW_WT" ]; then
  old_gd=''
  if [ -f "$REVIEW_WT/.git" ]; then
    old_gd=$(git -C "$REVIEW_WT" rev-parse --path-format=absolute --git-dir 2>/dev/null || true)
  fi
  if [ -n "$old_gd" ] && [ -f "$old_gd/collab-base" ]; then
    OLD=linked # a worktree of the author's repository, as earlier versions made it
  elif [ -d "$REVIEW_WT" ] && [ -z "$(ls -A "$REVIEW_WT")" ]; then
    OLD=empty
  else
    refuse "REVIEW_WT ($REVIEW_WT) was not made by review-tree.sh; it is left alone"
  fi
fi

# Ensure author worktree has no uncommitted edits that would diverge from reviewed HEAD.
dirty=$(git -C "$AUTHOR_WT" status --porcelain --ignore-submodules=none)
if [ -n "$dirty" ]; then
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
object_format=$(git -C "$AUTHOR_WT" rev-parse --show-object-format)

# Build the new tree beside the old one, which stays what it is when anything here fails.
mkdir -p "$(dirname "$REVIEW_WT")"
NEW=$(mktemp -d "$REVIEW_WT.new.XXXXXX")
trap 'rm -rf "$NEW"' EXIT
git init -q --template= --object-format="$object_format" -b review "$NEW"
git -C "$AUTHOR_WT" rev-list --objects --no-object-names --no-walk "$base_sha" "$neutral_commit" \
  | git -C "$AUTHOR_WT" pack-objects -q --stdout \
  | git -C "$NEW" index-pack --stdin >/dev/null
printf '%s\n' "$base_sha" >"$NEW/.git/shallow"
case "$BASE" in
  origin/*) git -C "$NEW" update-ref "refs/remotes/$BASE" "$base_sha" ;;
esac
GIT_LFS_SKIP_SMUDGE=1 git -C "$NEW" -c advice.detachedHead=false -c core.logAllRefUpdates=false checkout -q --detach "$neutral_commit"
git -C "$NEW" config core.logAllRefUpdates false
rm -rf "$NEW/.git/logs"

# A plain `git diff` in the review tree shows every submodule that moved, whatever .gitmodules or the user has set: only
# the config of the repository wins over the `ignore` in .gitmodules.
git -C "$NEW" config diff.ignoreSubmodules none
if [ -f "$NEW/.gitmodules" ]; then
  submodule_keys=$(git -C "$NEW" config --file .gitmodules --name-only --get-regexp '^submodule\..*\.path$' 2>/dev/null || true)
  while IFS= read -r key; do
    [ -n "$key" ] || continue
    name=${key#submodule.}
    name=${name%.path}
    git -C "$NEW" config "submodule.$name.ignore" none
  done <<<"$submodule_keys"
fi

# claude-run.sh works on the breaker state of the author, records its branch, and computes the patch_id from the same
# base as ship-gate.sh, even when -B/-M are omitted. It denies all four files to the reviewer.
printf '%s\n' "$AUTHOR_GITDIR" >"$NEW/.git/collab-gitdir"
printf '%s\n' "$AUTHOR_TOP" >"$NEW/.git/collab-worktree"
printf '%s\n' "$base_sha" >"$NEW/.git/collab-base"
[ -z "$author_branch" ] || printf '%s\n' "$author_branch" >"$NEW/.git/collab-branch"
chmod 755 "$NEW"

case "$OLD" in
  isolated) rm -rf "$REVIEW_WT" ;;
  linked) git -C "$AUTHOR_WT" worktree remove --force "$REVIEW_WT" ;;
  empty) rmdir "$REVIEW_WT" ;;
esac
mv "$NEW" "$REVIEW_WT"
trap - EXIT

printf '%s\n' "$neutral_commit"
