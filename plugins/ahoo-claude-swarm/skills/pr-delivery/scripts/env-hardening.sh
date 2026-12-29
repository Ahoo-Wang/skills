#!/usr/bin/env bash
# env-hardening.sh: what git and the forge may take from the environment of the caller. Sourced by leak-scan.sh,
# ship-gate.sh and ship.sh before their first call of git; they stop when it is missing or did not run to its end. It
# changes the environment, defines default_state_dir(), and prints nothing.

# git shows every commit as it is stored, which is what gets pushed, and not what refs/replace/* puts in its place.
export GIT_NO_REPLACE_OBJECTS=1
# Nor may the caller point git to another repository, index or history than that of the working directory.
unset GIT_GRAFT_FILE GIT_REPLACE_REF_BASE GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE \
  GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR \
  GIT_DIFF_OPTS GIT_EXTERNAL_DIFF GIT_PREFIX GIT_SHALLOW_FILE
# Nor to another configuration, program or repository on the forge. gh keeps its login where XDG_CONFIG_HOME says.
if [ -z "${GH_CONFIG_DIR-}" ] && [ -n "${XDG_CONFIG_HOME-}" ]; then
  export GH_CONFIG_DIR="$XDG_CONFIG_HOME/gh"
fi
unset GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS GIT_CONFIG GIT_SSH_COMMAND GIT_SSH GIT_PROXY_COMMAND GIT_EXEC_PATH \
  XDG_CONFIG_HOME GH_REPO
for _v in ${!GIT_CONFIG_KEY_@} ${!GIT_CONFIG_VALUE_@}; do unset "$_v"; done
# /dev/null takes the configuration away and brings none.
[ "${GIT_CONFIG_GLOBAL-}" = "/dev/null" ] || unset GIT_CONFIG_GLOBAL
[ "${GIT_CONFIG_SYSTEM-}" = "/dev/null" ] || unset GIT_CONFIG_SYSTEM
# Prints the global ledger directory for the git directory $1, where AHOO_SWARM_STATE_DIR is not set: that below HOME, and
# nothing for a repository among temporary files, whose runs are no work of the user.
default_state_dir() {
  local place tmp=${TMPDIR:-/tmp}
  place=$(cd "$1" 2>/dev/null && pwd -P) || place=$1
  tmp=$(cd "$tmp" 2>/dev/null && pwd -P) || tmp=${TMPDIR:-}
  tmp=${tmp%/}
  case "$place/" in
    /tmp/*|/private/tmp/*|/var/folders/*|/private/var/folders/*|"${tmp:-/tmp}"/*) ;;
    *) printf '%s\n' "${HOME:+$HOME/.gemini/config/state/ahoo-claude-swarm}" ;;
  esac
}
# This stays the last line: whoever sources the file goes on only when it is set, so a file that was cut short stops them.
# shellcheck disable=SC2034
AHOO_SWARM_ENV_HARDENED=1
