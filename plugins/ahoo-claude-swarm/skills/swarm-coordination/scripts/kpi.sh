#!/usr/bin/env bash
# kpi.sh [--global] [--sync] — Summarize live collaboration KPIs from the telemetry ledgers.
# With --global, AHOO_SWARM_KPI_EXCLUDE_REPOS=<repo,repo> leaves out the rows of these repositories, by their `repo` field.
# What it does is in telemetry.py, and what the numbers mean in ../references/kpis.md.
set -euo pipefail
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
T="$SCRIPT_DIR/telemetry.py"
# One that was cut short says nothing and exits 0, as if all were well: it has to end with the call of its main().
case "$(sed -n '$p' "$T" 2>/dev/null || true)" in
  '    sys.exit(main('*'))') ;;
  *) echo "ERROR: $T is missing or was cut short; is the plugin installed completely?" >&2; exit 1 ;;
esac
exec python3 -B -I -S "$T" kpi "$@"
