#!/usr/bin/env bash
# retro.sh [--global] [--sync] [--strict] [--compare-versions OLD NEW] — Retrospective by tier, alerts, breaker events and
# the canary comparison. Anomalies are only reported; with --strict it exits 1 for what must not be, after the full report.
# What it does is in telemetry.py, and what the alerts mean in ../references/kpis.md.
set -euo pipefail
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
T="$SCRIPT_DIR/telemetry.py"
# One that was cut short says nothing and exits 0, as if all were well: it has to end with the call of its main().
case "$(sed -n '$p' "$T" 2>/dev/null || true)" in
  '    sys.exit(main('*'))') ;;
  *) echo "ERROR: $T is missing or was cut short; is the plugin installed completely?" >&2; exit 1 ;;
esac
exec python3 -B -I -S "$T" retro "$@"
