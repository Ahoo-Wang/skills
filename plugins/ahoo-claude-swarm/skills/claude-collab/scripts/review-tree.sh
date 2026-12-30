#!/usr/bin/env bash
# review-tree.sh [--no-fetch] [--critic-dir DIR] AUTHOR_WT BASE REVIEW_WT
# Materializes the author's exact HEAD tree under a neutral commit message ("change under review") in a repository of
# its own, which holds that commit and its base and nothing else: no commit prose, no branches and no other commits of
# the author. The author worktree stays unblocked. Prints the neutral commit, and nothing else.
#
# What claude-run.sh and circuit-breaker.py need to know lies in REVIEW_WT/.git, outside of the working tree:
# collab-gitdir and collab-worktree (where the author works), collab-base and collab-branch.
#
# --no-fetch takes BASE as it is here. --critic-dir also puts a clone into DIR/tree that leads to nobody: it has no ref,
# remote, log or note.
#
# REVIEW_WT is replaced when an earlier review-tree.sh made it, or when it is an empty directory. So is DIR, with all
# that was added to it since, such as the report of a critic.
# Exit codes: 64 - wrong usage, or a target that must not be touched; 1 and others - the author tree is not ready, or
# something in the clone for the critic tells where it came from.
set -euo pipefail

FETCH=1 CRITIC_ARG=''
while :; do
  case "${1:-}" in
    --no-fetch) FETCH=0; shift ;;
    --critic-dir) CRITIC_ARG=${2:-}; [ -n "$CRITIC_ARG" ] || break; shift 2 ;;
    *) break ;;
  esac
done
[ $# -eq 3 ] && [ -n "$1" ] && [ -n "$3" ] || { echo "Usage: review-tree.sh [--no-fetch] [--critic-dir DIR] AUTHOR_WT BASE REVIEW_WT" >&2; exit 64; }
AUTHOR_WT=$1
BASE=$2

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

# Whether the directory $1 is $2 or holds it. Compares files and not only names, which may differ in case or by a mount.
holds() {
  local p="$2"
  while [ "$p" != "$1" ] && ! [ "$p" -ef "$1" ]; do
    [ "$p" != / ] || return 1
    p=${p%/*}
    p=${p:-/}
  done
}

# Prints where the argument $2, called $1, leads. Refuses a link, and what overlaps with the author or a directory from $3 on.
target() {
  local name="$1" arg="$2" raw="$2" taken
  shift 2
  while [ "$raw" != / ] && [ "${raw%/}" != "$raw" ]; do raw=${raw%/}; done
  [ ! -L "$raw" ] || refuse "$name ($arg) is a symbolic link"
  case "$raw" in /*) ;; *) raw=$PWD/$raw ;; esac
  # Twice, because a `..` behind a directory that does not exist may lead back to a link: missing/../link/x.
  for _ in 1 2; do
    raw=$(physical_path "$raw") || refuse "$name ($arg) leads through a dangling symbolic link"
    [ ! -L "$raw" ] || refuse "$name ($arg) is a symbolic link"
  done
  for taken in "$AUTHOR_TOP" "$AUTHOR_GITDIR" "$@"; do
    ! holds "$raw" "$taken" && ! holds "$taken" "$raw" || refuse "$name ($raw) overlaps with $taken, which has to stay as it is"
  done
  printf '%s\n' "$raw"
}

AUTHOR_TOP=$(git -C "$AUTHOR_WT" rev-parse --show-toplevel) || refuse "AUTHOR_WT ($AUTHOR_WT) is no git worktree"
AUTHOR_TOP=$(cd "$AUTHOR_TOP" && pwd -P)
AUTHOR_GITDIR=$(git -C "$AUTHOR_WT" rev-parse --path-format=absolute --git-common-dir)
AUTHOR_GITDIR=$(cd "$AUTHOR_GITDIR" && pwd -P)

# Nothing is created, removed or checked out until it is known to be safe where the trees go.
REVIEW_WT=$(target REVIEW_WT "$3")

# Asked again once REVIEW_WT is there, because only then `holds` can compare the files.
critic_target() {
  CRITIC=$(target --critic-dir "$CRITIC_ARG" "$REVIEW_WT")
  [ ! -e "$CRITIC" ] || [ -f "$CRITIC/.ahoo-critic-root" ] || { [ -d "$CRITIC" ] && [ -z "$(ls -A "$CRITIC")" ]; } \
    || refuse "--critic-dir ($CRITIC) was not made by review-tree.sh; it is left alone"
}
[ -z "$CRITIC_ARG" ] || critic_target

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

# One at a time for a repository: of two that fetch the same branch, git lets one fail. After a minute it goes on without
# the lock, which lies among the temporary files. git does not get that, since it may leave a daemon behind.
fetch_base() (
  exec 9>>"${TMPDIR:-/tmp}/ahoo-fetch-$(printf '%s' "$AUTHOR_GITDIR" | shasum -a 256 | cut -c1-64).lock" \
    && python3 -B -I -S -c 'import fcntl, signal; signal.alarm(60); fcntl.flock(9, fcntl.LOCK_EX)' || true
  git -C "$AUTHOR_WT" fetch -q origin "${BASE#origin/}" 9>&-
)

# Refresh origin/<branch> when BASE references origin so merge-base matches ship-gate.sh (offline-safe).
case "$FETCH:$BASE" in
  1:origin/*) fetch_base 2>/dev/null || echo "NOTE: git fetch $BASE skipped (offline or unavailable)" >&2 ;;
esac

author_branch=$(git -C "$AUTHOR_WT" branch --show-current 2>/dev/null || echo "")
base_sha=$(git -C "$AUTHOR_WT" merge-base "$BASE" HEAD)
tree_sha=$(git -C "$AUTHOR_WT" rev-parse 'HEAD^{tree}')
neutral_commit=$(git -C "$AUTHOR_WT" -c user.name=review -c user.email=review@local commit-tree "$tree_sha" -p "$base_sha" -m 'change under review')
object_format=$(git -C "$AUTHOR_WT" rev-parse --show-object-format)

# A plain `git diff` in the tree $1 shows every submodule that moved, whatever .gitmodules or the user has set: only the
# config of the repository wins over the `ignore` in .gitmodules.
show_submodules() {
  local key name
  git -C "$1" config diff.ignoreSubmodules none
  [ -f "$1/.gitmodules" ] || return 0
  while IFS= read -r key; do
    name=${key#submodule.}
    [ -z "$key" ] || git -C "$1" config "submodule.${name%.path}.ignore" none
  done <<<"$(git -C "$1" config --file .gitmodules --name-only --get-regexp '^submodule\..*\.path$' 2>/dev/null || true)"
}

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
show_submodules "$NEW"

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

if [ -n "$CRITIC_ARG" ]; then
  critic_target
  mkdir -p "$(dirname "$CRITIC")"
  NEW=$(mktemp -d "$CRITIC.new.XXXXXX")
  GIT_LFS_SKIP_SMUDGE=1 git -c core.logAllRefUpdates=false clone -q --template= --no-local "$REVIEW_WT" "$NEW/tree"
  git -C "$NEW/tree" remote remove origin
  rm -rf "$NEW/tree/.git/logs"
  show_submodules "$NEW/tree"
  # What cannot be looked through counts as a trace too.
  traces=$(find "$NEW/tree/.git" -name 'collab*' && git -C "$NEW/tree" for-each-ref) || traces=unknown
  for name in "$REVIEW_WT" "$AUTHOR_TOP" "$AUTHOR_GITDIR"; do
    rc=0
    grep -rqF -e "$name" "$NEW/tree/.git" || rc=$?
    [ "$rc" = 1 ] || traces="$traces $name"
  done
  [ -z "$traces" ] || { echo "ERROR: the clone for the critic would lead back to the author; --critic-dir ($CRITIC) is left alone" >&2; exit 1; }
  echo 'Made by review-tree.sh, which replaces this directory.' >"$NEW/.ahoo-critic-root"
  chmod 755 "$NEW"
  rm -rf "$CRITIC"
  mv "$NEW" "$CRITIC"
fi

printf '%s\n' "$neutral_commit"
