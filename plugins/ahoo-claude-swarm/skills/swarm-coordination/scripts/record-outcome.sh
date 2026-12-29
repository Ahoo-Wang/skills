#!/usr/bin/env bash
# record-outcome.sh — Append a difficulty-stratified slice outcome to repo-local & global telemetry ledgers.
# Omitted -u, -m, -n and -f are filled from the runs of the slice, omitted -g and -e are unknown (null), and a value of the
# wrong kind exits 64 before anything is written. Without flags it prints its usage. What it does is in telemetry.py.
set -euo pipefail
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
T="$SCRIPT_DIR/telemetry.py"
# One that was cut short says nothing and exits 0, as if all were well: it has to end with the call of its main().
case "$(sed -n '$p' "$T" 2>/dev/null || true)" in
  '    sys.exit(main('*'))') ;;
  *) echo "ERROR: $T is missing or was cut short; is the plugin installed completely?" >&2; exit 1 ;;
esac
exec python3 -B -I -S "$T" record "$@"
