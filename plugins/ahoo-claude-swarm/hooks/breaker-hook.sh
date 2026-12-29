#!/bin/sh
# breaker-hook.sh pre-tool-use|pre-invocation  (the hook payload as JSON on stdin)
#
# Hands the payload to breaker-hook.py, which first asks whether a swarm works there at all. Every failure allows the
# call: `{}`, and exit 0.
set -f

event=${1-}
out=
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || script_dir=
if [ -n "$script_dir" ] && command -v python3 >/dev/null 2>&1; then
  # Collected first: a Python that dies half way must not leave half an answer in front of the `{}`.
  out=$(python3 -B -I -S "$script_dir/breaker-hook.py" "$event") || out=
fi
case $out in
  '{'*'}') ;;
  *) out='{}' ;;
esac
printf '%s\n' "$out"
exit 0
