#!/usr/bin/env bash
# claim.sh — Atomic mkdir hotspot-bucket locks in $(git rev-parse --git-common-dir)/collab/claims/
# Works on macOS without flock; never committable to git.
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
Usage:
  claim.sh acquire <bucket> <owner> <branch> [ttl-minutes=120] [path ...]
  claim.sh renew   <bucket> <owner> [ttl-minutes=120]
  claim.sh release <bucket> [owner]
  claim.sh list
  claim.sh prune-expired
EOF
  exit 64
}

validate_bucket() {
  b=$1
  case "$b" in
    ''|.|..|*[!A-Za-z0-9._-]*)
      echo "ERROR: invalid bucket name '$b' (must match ^[A-Za-z0-9._-]+$ and not be . or ..)" >&2
      exit 64
      ;;
  esac
}

validate_ttl() {
  t=$1
  case "$t" in
    ''|0*|*[!0-9]*)
      echo "ERROR: invalid ttl-minutes '$t' (must be a positive decimal integer without leading zero)" >&2
      exit 64
      ;;
  esac
}

[ $# -ge 1 ] || usage
CMD=$1; shift

GITDIR=$(git rev-parse --path-format=absolute --git-common-dir)
CLAIMS_DIR="$GITDIR/collab/claims"
mkdir -p "$CLAIMS_DIR"

now_epoch() { date -u +%s; }

case "$CMD" in
  acquire)
    [ $# -ge 3 ] || usage
    BUCKET=$1 OWNER=$2 BRANCH=$3
    validate_bucket "$BUCKET"
    TTL_MIN=${4:-120}
    validate_ttl "$TTL_MIN"
    shift 3
    [ $# -eq 0 ] || shift
    NOW=$(now_epoch)
    EXP=$((NOW + TTL_MIN * 60))
    PATHS_JSON='[]'
    if [ $# -gt 0 ]; then
      PATHS_JSON=$(printf '%s\n' "$@" | jq -R . | jq -s .)
    fi
    LOCK_DIR="$CLAIMS_DIR/$BUCKET"
    if ! mkdir "$LOCK_DIR" 2>/dev/null; then
      echo "CONFLICT: bucket '$BUCKET' already claimed:" >&2
      if [ -f "$LOCK_DIR/claim.json" ]; then
        cat "$LOCK_DIR/claim.json" >&2
      else
        echo "ORPHANED lock directory without claim.json: $LOCK_DIR" >&2
      fi
      exit 75
    fi
    if ! jq -n --arg b "$BUCKET" --arg o "$OWNER" --arg br "$BRANCH" \
         --argjson now "$NOW" --argjson exp "$EXP" --argjson paths "$PATHS_JSON" \
         '{bucket:$b, owner:$o, branch:$br, acquired_at:$now, expires_at:$exp, paths:$paths}' \
         >"$LOCK_DIR/claim.json"; then
      rm -rf "$LOCK_DIR"
      exit 1
    fi
    echo "CLAIMED $BUCKET owner=$OWNER branch=$BRANCH"
    ;;
  renew)
    [ $# -ge 2 ] || usage
    BUCKET=$1 OWNER=$2 TTL_MIN=${3:-120}
    validate_bucket "$BUCKET"
    validate_ttl "$TTL_MIN"
    LOCK_DIR="$CLAIMS_DIR/$BUCKET"
    [ -f "$LOCK_DIR/claim.json" ] || { echo "ERROR: no claim for $BUCKET" >&2; exit 1; }
    CUR_OWNER=$(jq -r '.owner' "$LOCK_DIR/claim.json")
    [ "$CUR_OWNER" = "$OWNER" ] || { echo "ERROR: $BUCKET owned by $CUR_OWNER, not $OWNER" >&2; exit 1; }
    EXP=$(( $(now_epoch) + TTL_MIN * 60 ))
    tmp="$LOCK_DIR/claim.json.tmp"
    jq --argjson exp "$EXP" '.expires_at = $exp' "$LOCK_DIR/claim.json" >"$tmp" && mv "$tmp" "$LOCK_DIR/claim.json"
    echo "RENEWED $BUCKET expires_at=$EXP"
    ;;
  release)
    [ $# -ge 1 ] || usage
    BUCKET=$1 OWNER=${2:-}
    validate_bucket "$BUCKET"
    LOCK_DIR="$CLAIMS_DIR/$BUCKET"
    [ -d "$LOCK_DIR" ] || { echo "NOT_CLAIMED $BUCKET"; exit 0; }
    if [ -n "$OWNER" ] && [ -f "$LOCK_DIR/claim.json" ]; then
      CUR_OWNER=$(jq -r '.owner' "$LOCK_DIR/claim.json")
      [ "$CUR_OWNER" = "$OWNER" ] || { echo "ERROR: $BUCKET owned by $CUR_OWNER, not $OWNER" >&2; exit 1; }
    fi
    rm -rf "$LOCK_DIR"
    echo "RELEASED $BUCKET"
    ;;
  list)
    NOW=$(now_epoch)
    found=0
    for d in "$CLAIMS_DIR"/*; do
      [ -d "$d" ] || continue
      found=1
      if [ -f "$d/claim.json" ]; then
        jq --argjson now "$NOW" '. + {expired: (.expires_at < $now)}' "$d/claim.json"
      else
        jq -n --arg b "$(basename "$d")" '{bucket:$b, status:"ORPHANED_NO_CLAIM_JSON"}'
      fi
    done
    [ "$found" = 1 ] || echo "NO_ACTIVE_CLAIMS"
    ;;
  prune-expired)
    NOW=$(now_epoch)
    for d in "$CLAIMS_DIR"/*; do
      [ -d "$d" ] || continue
      if [ -f "$d/claim.json" ]; then
        exp=$(jq -r '.expires_at' "$d/claim.json")
        if [ "$exp" -lt "$NOW" ]; then
          b=$(jq -r '.bucket' "$d/claim.json")
          rm -rf "$d"
          echo "PRUNED $b"
        fi
      else
        echo "ORPHANED $(basename "$d") (remove manually via claim.sh release)"
      fi
    done
    ;;
  *) usage ;;
esac
