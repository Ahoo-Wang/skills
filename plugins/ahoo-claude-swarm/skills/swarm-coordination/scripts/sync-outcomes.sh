#!/usr/bin/env bash
# sync-outcomes.sh [--refresh] [--if-stale] [--timeout SEC] [base-branch] [limit=25] — Join merged PRs with local telemetry.
# --refresh recomputes the PRs that the forge lists. --if-stale asks nobody when the last sync was less than
# AHOO_SWARM_SYNC_STALE_SEC (300) ago. AHOO_SWARM_SYNC_LOCK_TRIES (5, 0.2 s apart) is the number of attempts to get a lock.
# Above a limit of 40, GitHub is not asked for the commits of the PRs. What it does is in telemetry.py.
set -euo pipefail
SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)
T="$SCRIPT_DIR/telemetry.py"
# One that was cut short says nothing and exits 0, as if all were well: it has to end with the call of its main().
case "$(sed -n '$p' "$T" 2>/dev/null || true)" in
  '    sys.exit(main('*'))') ;;
  *) echo "ERROR: $T is missing or was cut short; is the plugin installed completely?" >&2; exit 1 ;;
esac
exec python3 -B -I -S "$T" sync "$@"
