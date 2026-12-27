#!/bin/sh
# breaker-hook.sh pre-tool-use|post-tool-use|pre-invocation  (the hook payload as JSON on stdin)
#
# Runs before every tool call, in every project. So it first asks, without starting a process, whether
# any path in the payload lies in a repository that takes part in the collaboration, and starts
# breaker-hook.py only then. What it cannot judge goes to Python. Every failure allows the call: `{}`.
set -f

event=${1-}
tab='	'
nl='
'

input=
while IFS= read -r line || [ -n "$line" ]; do
  input=$input$line$nl
done

delegate() {
  unset IFS
  out=
  script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || script_dir=
  if [ -n "$script_dir" ] && command -v python3 >/dev/null 2>&1; then
    # Collected first: a Python that dies half way must not leave half an answer in front of the `{}`.
    out=$(printf '%s' "$input" | python3 -B -I -S "$script_dir/breaker-hook.py" "$event") || out=
  fi
  [ -n "$out" ] || out='{}'
  printf '%s\n' "$out"
  exit 0
}

# Delegates when the absolute path $1 lies in a linked worktree, or in a repository with swarm state.
probe() {
  p=$1
  case $p in
    *\\*) delegate ;; # an escape of JSON or of the shell
  esac
  while :; do
    if [ -f "$p/.git" ]; then
      delegate
    fi
    if [ -d "$p/.git" ]; then
      collab=$p/.git/collab
      if [ -d "$collab/slices" ] || [ -d "$collab/breakers" ] || [ -d "$collab/claims" ] ||
        [ -f "$collab/main-broken.json" ]; then
        delegate
      fi
      return 0
    fi
    [ -n "$p" ] || return 0
    p=${p%/*}
  done
}

case $input in
  # An override asks the user even before there is any state.
  *circuit-breaker*override* | *override*circuit-breaker*) delegate ;;
  # Some encoders write a slash as `\/`.
  *'\/'*) delegate ;;
esac

# Every string of the payload is a path (which may hold spaces), or a text that may name some.
# Not by way of `set --`: every call of a function would copy all of them, which takes minutes for a large file.
IFS='"'
for token in $input; do
  case $token in
    */*) ;;
    *) continue ;;
  esac
  case $token in
    /*) probe "$token" ;;
  esac
  case $token in
    *[" $tab$nl'=;|&()"]* | '~/'*) ;;
    *) continue ;;
  esac
  IFS="$nl$tab '=;|&()"
  # shellcheck disable=SC2086
  for part in $token; do
    case $part in
      /*) probe "$part" ;;
      '~/'*) probe "${HOME-}/${part#??}" ;;
    esac
  done
done

printf '%s\n' '{}'
exit 0
