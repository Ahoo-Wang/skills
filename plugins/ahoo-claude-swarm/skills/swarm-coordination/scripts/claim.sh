#!/usr/bin/env bash
# claim.sh — Atomic mkdir hotspot-bucket locks in $(git rev-parse --git-common-dir)/collab/claims/
# Works on macOS without flock; never committable to git.
# A claim that names paths backs off (exit 75) when they overlap with those of a live claim of another branch, whatever its
# bucket. claim-check.py decides that, and ship-gate.sh asks it again for what a branch has changed. The same holds for one
# that is renewed: when somebody else has claimed its paths since it expired, it stays expired.
# While a claim is live, only its owner releases it. One that has expired, cannot be read or has no claim.json may go.
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "$0")" && pwd -P)

usage() {
  cat >&2 <<'EOF'
Usage:
  claim.sh acquire <bucket> <owner> <branch> [ttl-minutes=120] [path ...]
  claim.sh renew   <bucket> <owner> [ttl-minutes=120]
  claim.sh release <bucket> [owner]      (a live claim needs its owner)
  claim.sh list
  claim.sh prune-expired
A path or pattern is relative to the root of the repository, as in src/api/**: neither absolute nor with a `..` in it.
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

# validate_ident WHAT VALUE: owners and branches end up in the messages and claims that other agents read.
validate_ident() {
  local what=$1 value=$2 LC_ALL=C
  local ident_re='^[A-Za-z0-9][A-Za-z0-9._@:/+-]{0,127}$'
  if ! [[ $value =~ $ident_re ]]; then
    echo "ERROR: invalid $what '$value' (must match $ident_re)" >&2
    exit 64
  fi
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

# validate_path PATH: git names what a branch changes from the root of the repository, so any other claim protects nothing.
validate_path() {
  case "$1" in
    /*|[A-Za-z]:[\\/]*)
      echo "ERROR: claim path must be repository-relative (got absolute path '$1')" >&2
      exit 64
      ;;
    ..|../*|*/..|*/../*)
      echo "ERROR: claim path must be repository-relative, without '..' (got '$1')" >&2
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
    validate_ident owner "$OWNER"
    validate_ident branch "$BRANCH"
    TTL_MIN=${4:-120}
    validate_ttl "$TTL_MIN"
    shift 3
    [ $# -eq 0 ] || shift
    NOW=$(now_epoch)
    EXP=$((NOW + TTL_MIN * 60))
    PATHS_JSON='[]'
    if [ $# -gt 0 ]; then
      for p in "$@"; do validate_path "$p"; done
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
    # Moved into its place, so that nobody who compares claims meanwhile reads half of it.
    if ! jq -n --arg b "$BUCKET" --arg o "$OWNER" --arg br "$BRANCH" \
         --argjson now "$NOW" --argjson exp "$EXP" --argjson paths "$PATHS_JSON" \
         '{bucket:$b, owner:$o, branch:$br, acquired_at:$now, expires_at:$exp, paths:$paths}' \
         >"$LOCK_DIR/claim.json.tmp" || ! mv "$LOCK_DIR/claim.json.tmp" "$LOCK_DIR/claim.json"; then
      rm -rf "$LOCK_DIR"
      exit 1
    fi
    # Only now that others can see this claim: of two that begin at the same time, at least one sees the other.
    if [ $# -gt 0 ]; then
      overlap_rc=0
      overlap_out=$(python3 -B -I -S "$SCRIPT_DIR/claim-check.py" overlap --claims-dir "$CLAIMS_DIR" \
        --bucket "$BUCKET" --branch "$BRANCH" -- "$@") || overlap_rc=$?
      if [ "$overlap_rc" -ne 0 ]; then
        rm -rf "$LOCK_DIR"
        if [ "$overlap_rc" -eq 75 ]; then
          echo "CONFLICT: paths of bucket '$BUCKET' overlap with a live claim:" >&2
        else
          echo "ERROR: cannot compare the paths of bucket '$BUCKET' with the other claims; claimed nothing" >&2
        fi
        [ -z "$overlap_out" ] || printf '%s\n' "$overlap_out" >&2
        exit "$overlap_rc"
      fi
    fi
    echo "CLAIMED $BUCKET owner=$OWNER branch=$BRANCH"
    ;;
  renew)
    [ $# -ge 2 ] || usage
    BUCKET=$1 OWNER=$2 TTL_MIN=${3:-120}
    validate_bucket "$BUCKET"
    validate_ident owner "$OWNER"
    validate_ttl "$TTL_MIN"
    LOCK_DIR="$CLAIMS_DIR/$BUCKET"
    [ -f "$LOCK_DIR/claim.json" ] || { echo "ERROR: no claim for $BUCKET" >&2; exit 1; }
    CUR_OWNER=$(jq -r '.owner' "$LOCK_DIR/claim.json")
    [ "$CUR_OWNER" = "$OWNER" ] || { echo "ERROR: $BUCKET owned by $CUR_OWNER, not $OWNER" >&2; exit 1; }
    # When it had expired already, somebody else may have claimed its paths since. Then it stays expired.
    CUR_BRANCH=$(jq -r '.branch // ""' "$LOCK_DIR/claim.json")
    PATHS_TEXT=$(jq -r '.paths // [] | .[]' "$LOCK_DIR/claim.json") \
      || { echo "ERROR: cannot read the paths of bucket '$BUCKET'; renewed nothing" >&2; exit 1; }
    PATHS=()
    while IFS= read -r p; do
      [ -z "$p" ] || PATHS+=("$p")
    done <<<"$PATHS_TEXT"
    # As in `acquire`, this claim is live again before it is compared with the others: of two that begin at the same time,
    # at least one sees the other. The old one waits beside it, byte for byte, and comes back unless all went well.
    tmp="$LOCK_DIR/.claim.json.tmp.$$"
    bak="$LOCK_DIR/.claim.json.bak.$$"
    if ! cp "$LOCK_DIR/claim.json" "$bak"; then
      rm -f "$bak"
      echo "ERROR: cannot keep the claim of bucket '$BUCKET' while it changes; renewed nothing" >&2
      exit 1
    fi
    undo_renewal() {
      rm -f "$tmp"
      [ ! -f "$bak" ] || mv -f "$bak" "$LOCK_DIR/claim.json" \
        || echo "ERROR: cannot restore the claim of bucket '$BUCKET' from $bak" >&2
    }
    trap undo_renewal EXIT  # also when somebody stops this script; once `bak` is gone it does nothing
    EXP=$(( $(now_epoch) + TTL_MIN * 60 ))
    if ! jq --argjson exp "$EXP" '.expires_at = $exp' "$bak" >"$tmp" || ! mv "$tmp" "$LOCK_DIR/claim.json"; then
      undo_renewal
      echo "ERROR: cannot write the claim of bucket '$BUCKET'; renewed nothing" >&2
      exit 1
    fi
    if [ "${#PATHS[@]}" -gt 0 ]; then
      overlap_rc=0
      overlap_out=$(python3 -B -I -S "$SCRIPT_DIR/claim-check.py" overlap --claims-dir "$CLAIMS_DIR" \
        --bucket "$BUCKET" --branch "$CUR_BRANCH" -- "${PATHS[@]}") || overlap_rc=$?
      if [ "$overlap_rc" -ne 0 ]; then
        undo_renewal
        if [ "$overlap_rc" -eq 75 ]; then
          echo "CONFLICT: paths of bucket '$BUCKET' overlap with a live claim; renewed nothing:" >&2
        else
          echo "ERROR: cannot compare the paths of bucket '$BUCKET' with the other claims; renewed nothing" >&2
        fi
        [ -z "$overlap_out" ] || printf '%s\n' "$overlap_out" >&2
        exit "$overlap_rc"
      fi
    fi
    rm -f "$bak"
    echo "RENEWED $BUCKET expires_at=$EXP"
    ;;
  release)
    [ $# -ge 1 ] || usage
    BUCKET=$1 OWNER=${2:-}
    validate_bucket "$BUCKET"
    [ -z "$OWNER" ] || validate_ident owner "$OWNER"
    LOCK_DIR="$CLAIMS_DIR/$BUCKET"
    [ -d "$LOCK_DIR" ] || { echo "NOT_CLAIMED $BUCKET"; exit 0; }
    if [ -f "$LOCK_DIR/claim.json" ]; then
      # A claim whose end cannot be read protects nobody, so it goes like one that has expired.
      EXP=$(jq -r '.expires_at // 0 | floor' "$LOCK_DIR/claim.json" 2>/dev/null || echo 0)
      case "$EXP" in ''|*[!0-9]*) EXP=0 ;; esac
      if [ "$EXP" -ge "$(now_epoch)" ]; then
        [ -n "$OWNER" ] || { echo "ERROR: releasing live claim '$BUCKET' requires its owner" >&2; exit 1; }
        CUR_OWNER=$(jq -r '.owner // ""' "$LOCK_DIR/claim.json")
        [ "$CUR_OWNER" = "$OWNER" ] || { echo "ERROR: $BUCKET owned by $CUR_OWNER, not $OWNER" >&2; exit 1; }
      fi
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
