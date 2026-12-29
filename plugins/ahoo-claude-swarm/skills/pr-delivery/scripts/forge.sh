#!/usr/bin/env bash
# forge.sh — Sourceable Forge adapter supporting GitHub (`gh`) and Gitea (`gt`, https://about.gitea.com/products/gitea-cli/).
# Executed, it answers what telemetry.py has to ask: detect, repo-slug and list-merged-prs (at the end of this file).
# Override auto-detection with AHOO_SWARM_FORGE=github|gitea.
# Override CLI paths with AHOO_SWARM_GH_BIN / AHOO_SWARM_GT_BIN (auto-falls back to common install locations when PATH is minimal).
# NOTE: Every function explicitly propagates failures via `|| return 1` because bash clears `set -e` inside `$(...)`.

forge_resolve_bin() {
  local env_override=$1 name=$2
  shift 2
  if [ -n "$env_override" ]; then
    if [ -f "$env_override" ] && [ -x "$env_override" ]; then
      printf '%s\n' "$env_override"
      return 0
    fi
    local resolved_ovr=''
    resolved_ovr=$(command -v "$env_override" 2>/dev/null || true)
    if [ -n "$resolved_ovr" ] && [ -f "$resolved_ovr" ] && [ -x "$resolved_ovr" ]; then
      printf '%s\n' "$resolved_ovr"
      return 0
    fi
    return 1
  fi
  local found=''
  found=$(command -v "$name" 2>/dev/null || true)
  if [ -n "$found" ] && [ -f "$found" ] && [ -x "$found" ]; then
    printf '%s\n' "$found"
    return 0
  fi
  local cand
  for cand in "$@"; do
    [ -n "$cand" ] || continue
    if [ -f "$cand" ] && [ -x "$cand" ]; then
      printf '%s\n' "$cand"
      return 0
    fi
  done
  return 1
}

GH_BIN=$(forge_resolve_bin "${AHOO_SWARM_GH_BIN:-}" gh "${HOME:+$HOME/.local/bin/gh}" /opt/homebrew/bin/gh /usr/local/bin/gh || echo "")
GT_BIN=$(forge_resolve_bin "${AHOO_SWARM_GT_BIN:-}" gt "${HOME:+$HOME/.local/bin/gt}" /opt/homebrew/bin/gt /usr/local/bin/gt || echo "")

forge_gh() {
  [ -n "$GH_BIN" ] || { echo "ERROR: gh CLI not found (install gh or set AHOO_SWARM_GH_BIN)" >&2; return 127; }
  "$GH_BIN" "$@"
}

forge_gt() {
  [ -n "$GT_BIN" ] || { echo "ERROR: gt CLI not found (install gt or set AHOO_SWARM_GT_BIN)" >&2; return 127; }
  "$GT_BIN" --no-input "$@"
}

forge_origin_host() {
  local url host=''
  url=$(git remote get-url origin 2>/dev/null || echo "")
  case "$url" in
    http://*|https://*|ssh://*)
      host=${url#*://}
      host=${host#*@}
      host=${host%%/*}
      host=${host%%:*}
      ;;
    /*|./*|../*|file://*)
      host=''
      ;;
    *@*:*)
      host=${url#*@}
      host=${host%%:*}
      ;;
    *:*)
      # SCP-style without user@ (e.g. gitea.example.com:owner/repo.git), excluding Windows drive or paths with / before :
      local before_colon=${url%%:*}
      case "$before_colon" in
        */*|'') host='' ;;
        *) host=$before_colon ;;
      esac
      ;;
  esac
  printf '%s' "$host" | tr 'A-Z' 'a-z'
}

forge_resolve_ssh_host() {
  local raw=$1 resolved=''
  [ -n "$raw" ] || { printf ''; return 0; }
  if command -v ssh >/dev/null 2>&1; then
    resolved=$(ssh -G "$raw" 2>/dev/null | awk '$1 == "hostname" {print tolower($2); exit}' || echo "")
  fi
  printf '%s' "${resolved:-$raw}"
}

forge_host_in_gt() {
  local target=$1 raw=$2
  [ -n "$GT_BIN" ] || return 1
  local hosts
  hosts=$(forge_gt auth status --json host 2>/dev/null || echo "")
  [ -n "$hosts" ] || return 1
  printf '%s\n' "$hosts" | jq -e --arg h "$target" --arg r "$raw" '
    def norm: ascii_downcase | sub("^https?://"; "") | sub("/.*$"; "") | sub(":[0-9]+$"; "");
    any(.[]?; ((.host // "") | norm) as $x | ($x == $h or ($r != "" and $x == $r)))
  ' >/dev/null 2>&1
}

forge_host_in_gh() {
  local target=$1 raw=$2
  [ -n "$GH_BIN" ] || return 1
  forge_gh auth status --hostname "$target" >/dev/null 2>&1 && return 0
  [ -n "$raw" ] && [ "$raw" != "$target" ] && forge_gh auth status --hostname "$raw" >/dev/null 2>&1 && return 0
  return 1
}

forge_detect() {
  if [ -n "${AHOO_SWARM_FORGE:-}" ]; then
    case "$AHOO_SWARM_FORGE" in
      github|gitea) printf '%s\n' "$AHOO_SWARM_FORGE"; return 0 ;;
      *) echo "ERROR: unsupported AHOO_SWARM_FORGE='$AHOO_SWARM_FORGE' (expected github or gitea)" >&2; return 64 ;;
    esac
  fi

  local raw_host resolved
  raw_host=$(forge_origin_host)
  if [ -z "$raw_host" ]; then
    printf 'github\n'
    return 0
  fi

  resolved=$(forge_resolve_ssh_host "$raw_host")
  case "$resolved" in
    github.com|*.github.com) printf 'github\n'; return 0 ;;
    gitea.com|*.gitea.com) printf 'gitea\n'; return 0 ;;
  esac

  local in_gt=0 in_gh=0
  forge_host_in_gt "$resolved" "$raw_host" && in_gt=1 || true
  forge_host_in_gh "$resolved" "$raw_host" && in_gh=1 || true

  if [ "$in_gt" = 1 ] && [ "$in_gh" = 0 ]; then
    printf 'gitea\n'
    return 0
  elif [ "$in_gh" = 1 ] && [ "$in_gt" = 0 ]; then
    printf 'github\n'
    return 0
  fi

  echo "ERROR: cannot unambiguously detect forge for host '$resolved' (raw '$raw_host'); set AHOO_SWARM_FORGE=github|gitea" >&2
  return 64
}

forge_cli() {
  case "$1" in
    github) printf '%s\n' "${GH_BIN:-gh}" ;;
    gitea) printf '%s\n' "${GT_BIN:-gt}" ;;
    *) return 64 ;;
  esac
}

forge_repo_slug() {
  local forge=$1
  case "$forge" in
    github) forge_gh repo view --json nameWithOwner --jq '.nameWithOwner' 2>/dev/null || echo "" ;;
    gitea) forge_gt repo view --json full_name --jq '.full_name' 2>/dev/null || echo "" ;;
    *) return 64 ;;
  esac
}

# Prints overlap / truncation HOLD lines for open PRs targeting $base (excluding $branch).
# Fails non-zero (explicit `|| return 1`) if listing open PRs or parsing JSON fails.
forge_open_pr_overlaps() {
  local forge=$1 base=$2 branch=$3 mine=$4
  local open_prs_json hits='' trunc_prs='' repo_slug='' pr_num changed_cnt pages_json extra_hit

  if [ "$forge" = "github" ]; then
    open_prs_json=$(forge_gh pr list --state open --base "$base" --limit 500 --json number,headRefName,changedFiles,files) || return 1
    [ -n "$open_prs_json" ] || return 1
    hits=$(
      printf '%s\n' "$open_prs_json" \
      | jq -r --argjson mine "$mine" --arg me "$branch" '
          if type != "array" then error("expected array") else . end
          | .[]
          | select(.headRefName != $me)
          | [.files[].path] as $f
          | ($f - ($f - $mine)) as $hit
          | if ($hit | length) > 0 then
              "#\(.number) OVERLAP: \($hit | join(" "))"
            else empty end
        '
    ) || return 1
    trunc_prs=$(
      printf '%s\n' "$open_prs_json" \
      | jq -r --argjson mine "$mine" --arg me "$branch" '
          .[]
          | select(.headRefName != $me)
          | [.files[].path] as $f
          | ($f - ($f - $mine)) as $hit
          | select(($hit | length) == 0 and .changedFiles > ($f | length))
          | "\(.number) \(.changedFiles)"
        '
    ) || return 1
    if [ -n "$trunc_prs" ]; then
      repo_slug=$(forge_repo_slug github)
      while IFS=' ' read -r pr_num changed_cnt; do
        [ -n "$pr_num" ] || continue
        extra_hit=''
        if [ -n "$repo_slug" ] && pages_json=$(forge_gh api --paginate "repos/$repo_slug/pulls/$pr_num/files" 2>/dev/null) && [ -n "$pages_json" ]; then
          if extra_hit=$(
            printf '%s\n' "$pages_json" \
            | jq -s -r --argjson mine "$mine" --arg num "$pr_num" --argjson expected "$changed_cnt" '
                if any(.[]; type != "array") then error("expected array") else . end
                | [.[][] | select(type == "object")] as $objs
                | ([$objs[] | (.filename // empty), (.previous_filename // empty)] | unique) as $all
                | ($all - ($all - $mine)) as $hit
                | if ($hit | length) > 0 then
                    "#\($num) OVERLAP: \($hit | join(" "))"
                  elif ($objs | length) < $expected then
                    "#\($num) TRUNCATED_FILE_LIST (changedFiles=\($expected), fetched=\($objs | length); inspect manually)"
                  else empty end
              ' 2>/dev/null
          ); then
            :
          else
            extra_hit="#$pr_num TRUNCATED_FILE_LIST (changedFiles=$changed_cnt, invalid_api_response; inspect manually)"
          fi
        else
          extra_hit="#$pr_num TRUNCATED_FILE_LIST (changedFiles=$changed_cnt, api_unavailable; inspect manually)"
        fi
        if [ -n "$extra_hit" ]; then
          hits="${hits:+$hits$'\n'}$extra_hit"
        fi
      done <<EOF
$trunc_prs
EOF
    fi
  else
    # Gitea (`gt`): `gt pr list` does not expose files inline; fetch exact REST files per open PR on $base.
    # Gitea Go REST endpoints may return JSON `null` for empty lists; accept array or null and fail closed on other types.
    open_prs_json=$(forge_gt pr list --state open --base "$base" --limit 500 --json number,head) || return 1
    [ -n "$open_prs_json" ] || return 1
    trunc_prs=$(
      printf '%s\n' "$open_prs_json" \
      | jq -r --arg me "$branch" '
          if type == "null" then empty
          elif type != "array" then error("expected array or null")
          else
            .[]
            | select((.head // "") != $me)
            | "\(.number)"
          end
        '
    ) || return 1
    if [ -n "$trunc_prs" ]; then
      repo_slug=$(forge_repo_slug gitea)
      while IFS= read -r pr_num; do
        [ -n "$pr_num" ] || continue
        extra_hit=''
        if [ -n "$repo_slug" ] && pages_json=$(forge_gt api --paginate "repos/$repo_slug/pulls/$pr_num/files" 2>/dev/null) && [ -n "$pages_json" ]; then
          if extra_hit=$(
            printf '%s\n' "$pages_json" \
            | jq -s -r --argjson mine "$mine" --arg num "$pr_num" '
                if any(.[]; type != "array" and type != "null") then error("expected array or null") else . end
                | [.[] | select(type == "array") | .[] | select(type == "object")] as $objs
                | ([$objs[] | (.filename // empty), (.previous_filename // empty)] | unique) as $all
                | ($all - ($all - $mine)) as $hit
                | if ($hit | length) > 0 then
                    "#\($num) OVERLAP: \($hit | join(" "))"
                  else empty end
              ' 2>/dev/null
          ); then
            :
          else
            extra_hit="#$pr_num FILE_LIST_UNAVAILABLE (invalid_api_response; inspect manually)"
          fi
        else
          extra_hit="#$pr_num FILE_LIST_UNAVAILABLE (api_unavailable; inspect manually)"
        fi
        if [ -n "$extra_hit" ]; then
          hits="${hits:+$hits$'\n'}$extra_hit"
        fi
      done <<EOF
$trunc_prs
EOF
    fi
  fi

  [ -z "$hits" ] || printf '%s\n' "$hits"
  return 0
}

# Creates a ready PR and prints "<pr_num>\t<pr_url>" to stdout.
forge_create_pr() {
  local forge=$1 base=$2 branch=$3 title=$4 body_file=$5 labels_csv=${6:-}
  local pr_args pr_url pr_num pr_json lbls l

  if [ "$forge" = "github" ]; then
    pr_args=(pr create --base "$base" --head "$branch" --title "$title" --body-file "$body_file")
    if [ -n "$labels_csv" ]; then
      IFS=',' read -r -a lbls <<<"$labels_csv"
      for l in "${lbls[@]}"; do
        [ -n "$l" ] && pr_args+=(--label "$l")
      done
    fi
    pr_url=$(forge_gh "${pr_args[@]}") || return 1
    pr_num=$(printf '%s\n' "$pr_url" | sed -E 's|.*/pull/([0-9]+).*|\1|')
  else
    pr_args=(pr create --base "$base" --head "$branch" --title "$title" --body-file "$body_file" --json number,url)
    if [ -n "$labels_csv" ]; then
      IFS=',' read -r -a lbls <<<"$labels_csv"
      for l in "${lbls[@]}"; do
        [ -n "$l" ] && pr_args+=(--label "$l")
      done
    fi
    pr_json=$(forge_gt "${pr_args[@]}") || return 1
    pr_num=$(printf '%s\n' "$pr_json" | jq -r '.number // ""') || return 1
    pr_url=$(printf '%s\n' "$pr_json" | jq -r '.url // ""') || return 1
  fi

  case "$pr_num" in ''|*[!0-9]*) echo "ERROR: failed to parse PR number from $forge pr create" >&2; return 1 ;; esac
  [ -n "$pr_url" ] || { echo "ERROR: failed to parse PR url from $forge pr create" >&2; return 1; }
  printf '%s\t%s\n' "$pr_num" "$pr_url"
}

# Prints the required status checks of a branch as one line of JSON: {"determined": bool, "names": [...]}. It is determined
# only when every place that can require a check has answered in the expected form. The names are what is known in any case,
# so an undetermined answer may hold some, and an empty list says that none is required only when it is determined.
forge_required_check_names() {
  local forge=$1 base=$2 repo_slug=$3
  local found=''

  if [ "$forge" = "github" ]; then
    # Classic branch protection, and rulesets: both apply.
    local enc_base='' prot_ok=0 ruleset_ok=0 prot_names='[]' ruleset_names='[]' determined=false prot_err prot_raw ruleset_raw
    if [ -n "$repo_slug" ]; then
      enc_base=$(jq -rn --arg s "$base" '$s | @uri') || enc_base=''
    fi
    if [ -n "$enc_base" ]; then
      prot_err=$(mktemp "${TMPDIR:-/tmp}/ship-prot.XXXXXX") || prot_err=''
      if prot_raw=$(forge_gh api "repos/$repo_slug/branches/$enc_base/protection/required_status_checks" \
          --jq '[(.checks // [])[]?.context, (.contexts // [])[]?] | map(strings | select(. != "")) | unique' \
          2>"${prot_err:-/dev/null}"); then
        prot_names=$(printf '%s\n' "$prot_raw" | jq -sc '
          if length == 1 and (.[0] | type) == "array" and all(.[0][]; type == "string") then .[0] else error("expected names") end
        ' 2>/dev/null) || prot_names=''
        [ -z "$prot_names" ] || prot_ok=1
      elif [ -n "$prot_err" ] && grep -qi 'Branch not protected' "$prot_err" 2>/dev/null; then
        prot_ok=1
      fi
      [ -z "$prot_err" ] || rm -f "$prot_err"
      if ruleset_raw=$(forge_gh api --paginate "repos/$repo_slug/rules/branches/$enc_base" \
          --jq 'if type != "array" then error("expected array") else [.[]? | select(.type == "required_status_checks") | .parameters.required_status_checks[]?.context | strings | select(. != "")] end' \
          2>/dev/null); then
        # One array for each page.
        ruleset_names=$(printf '%s\n' "$ruleset_raw" | jq -sc '
          if length >= 1 and all(.[]; type == "array") then (add | map(strings | select(. != "")) | unique) else error("not array") end
        ' 2>/dev/null) || ruleset_names=''
        [ -z "$ruleset_names" ] || ruleset_ok=1
      fi
    fi
    if [ "$prot_ok" -eq 1 ] && [ "$ruleset_ok" -eq 1 ]; then
      determined=true
    fi
    found=$(jq -nc --argjson determined "$determined" --argjson a "${prot_names:-[]}" --argjson b "${ruleset_names:-[]}" \
      '{determined: $determined, names: ($a + $b | map(select(. != "")) | unique)}') || found=''
  else
    # Gitea (`gt`): rules apply in listed order; match `*` without crossing `/` (gobwas/glob semantics).
    # Any rule with unsupported pattern syntax (e.g. `{...}` or `[...]`), or of another shape, makes it undetermined.
    local rules_json
    if rules_json=$(forge_gt branch protection list --json rule,status_check_required,status_checks 2>/dev/null) && [ -n "$rules_json" ]; then
      found=$(printf '%s\n' "$rules_json" | python3 -B -I -S -c '
import json, re, sys

base = sys.argv[1]

def answer(determined, names=()):
    print(json.dumps({"determined": determined, "names": list(names)}, separators=(",", ":")))
    sys.exit(0)

try:
    rules = json.load(sys.stdin)
except Exception:
    answer(False)
if rules is None:
    answer(True)
if not isinstance(rules, list):
    answer(False)

def compile_glob(pat):
    if any(ch in pat for ch in ("{", "}", "[", "]")):
        return None
    i, n, out = 0, len(pat), ["\\A"]
    while i < n:
        c = pat[i]
        if c == "*":
            if i + 1 < n and pat[i + 1] == "*":
                out.append(".*")
                i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    out.append("\\Z")
    return re.compile("".join(out))

for r in rules:
    if not isinstance(r, dict):
        answer(False)
    pat = r.get("rule")
    if not isinstance(pat, str):
        answer(False)
    if not pat:
        continue
    rx = compile_glob(pat)
    if rx is None:
        answer(False)
    if rx.match(base):
        checks = r.get("status_checks") if r.get("status_check_required") else None
        if checks is None:
            answer(True)
        if not isinstance(checks, list) or not all(isinstance(x, str) for x in checks):
            answer(False)
        answer(True, sorted({x for x in checks if x}))

answer(True)
' "$base" 2>/dev/null) || found=''
    fi
  fi

  if [ -z "$found" ]; then
    found='{"determined":false,"names":[]}'
  fi
  printf '%s\n' "$found"
}

# Prints "<has_required_checks> <checks_determined>" (each 0 or 1), from forge_required_check_names.
forge_check_required_checks() {
  local found flags
  found=$(forge_required_check_names "$1" "$2" "$3") || found=''
  flags=$(printf '%s\n' "$found" | jq -r '
    [(if (.names | length) > 0 then "1" else "0" end), (if .determined == true then "1" else "0" end)] | join(" ")
  ' 2>/dev/null) || flags=''
  printf '%s\n' "${flags:-0 0}"
}

# Enables squash auto-merge when required checks are confirmed; prints merge_mode or returns non-zero on refusal.
forge_enable_auto_merge() {
  local forge=$1 pr_num=$2 remote_sha=$3
  if [ "$forge" = "github" ]; then
    forge_gh pr merge "$pr_num" --squash --auto --match-head-commit "$remote_sha" >/dev/null || return 1
    printf 'auto_merge_pinned\n'
  else
    # Gitea `gt pr merge` forbids combining --match-head-commit with --auto; verify head_sha right before scheduling.
    local live_sha
    live_sha=$(forge_gt pr view "$pr_num" --json head_sha --jq '.head_sha' 2>/dev/null) || return 1
    if [ "$live_sha" != "$remote_sha" ]; then
      echo "ERROR: Gitea PR #$pr_num head_sha ($live_sha) != expected SHA ($remote_sha); refusing to enable --auto" >&2
      return 1
    fi
    forge_gt pr merge "$pr_num" --squash --auto --yes >/dev/null || return 1
    printf 'auto_merge_scheduled\n'
  fi
}

# Prints one PR as a single line of JSON, the same for both forges:
#   {"number","state":"OPEN"|"CLOSED"|"MERGED","head","base","head_sha","cross_repo","auto_merge","url"}
# Returns 64 on a wrong call, and 1 when the forge does not answer or answers something else than a PR.
forge_pr_view() {
  local forge=${1:-} pr_num=${2:-}
  local pr_json timeline_json auto_merge repo_slug view

  case "$forge" in
    github|gitea) ;;
    *) echo "ERROR: unsupported forge '$forge' (expected github or gitea)" >&2; return 64 ;;
  esac
  [ -n "$pr_num" ] || { echo "ERROR: forge_pr_view needs a PR number" >&2; return 64; }

  if [ "$forge" = "github" ]; then
    pr_json=$(forge_gh pr view "$pr_num" --json number,state,headRefName,baseRefName,headRefOid,isCrossRepository,autoMergeRequest,url) || return 1
    [ -n "$pr_json" ] || { echo "ERROR: github returned nothing for PR #$pr_num" >&2; return 1; }
    view=$(
      printf '%s\n' "$pr_json" \
      | jq -sc '
          def text($name): if type == "string" and . != "" then . else error("missing " + $name) end;
          if length != 1 or (.[0] | type) != "object" then error("expected one object") else .[0] end
          | (.state | if type == "string" then ascii_upcase else "" end) as $state
          | {
              number: (.number | if type == "number" and . == floor then . else error("missing number") end),
              state: (if $state == "OPEN" or $state == "CLOSED" or $state == "MERGED" then $state else error("unknown state") end),
              head: (.headRefName | text("headRefName")),
              base: (.baseRefName | text("baseRefName")),
              head_sha: (.headRefOid | text("headRefOid")),
              cross_repo: (.isCrossRepository | if . == null or type == "boolean" then . == true else error("unexpected isCrossRepository") end),
              auto_merge: (.autoMergeRequest != null),
              url: ((.url // "") | if type == "string" then . else "" end)
            }
        '
    ) || return 1
  else
    pr_json=$(forge_gt pr view "$pr_num" --json number,state,merged,head,base,head_sha,head_repo,url) || return 1
    [ -n "$pr_json" ] || { echo "ERROR: gitea returned nothing for PR #$pr_num" >&2; return 1; }
    # Gitea shows a scheduled merge only in the timeline: the last of these two events tells whether one is pending.
    timeline_json=$(forge_gt pr timeline "$pr_num" --limit 1000 --json type) || return 1
    [ -n "$timeline_json" ] || { echo "ERROR: gitea returned no timeline for PR #$pr_num" >&2; return 1; }
    auto_merge=$(
      printf '%s\n' "$timeline_json" \
      | jq -sr '
          if length != 1 then error("expected one array or null") else .[0] end
          | if type == "null" then false
            elif type != "array" then error("expected array or null")
            else
              ([.[] | objects | .type | select(. == "pull_scheduled_merge" or . == "pull_cancel_scheduled_merge")] | last)
                == "pull_scheduled_merge"
            end
        '
    ) || return 1
    case "$auto_merge" in true|false) ;; *) return 1 ;; esac
    repo_slug=$(forge_repo_slug gitea) || return 1
    # A head repository that cannot be compared with this one, because the name of this one is unknown, is another one.
    view=$(
      printf '%s\n' "$pr_json" \
      | jq -sc --argjson auto "$auto_merge" --arg slug "$repo_slug" '
          def text($name): if type == "string" and . != "" then . else error("missing " + $name) end;
          if length != 1 or (.[0] | type) != "object" then error("expected one object") else .[0] end
          | (if .merged == true then "MERGED" else (.state | if type == "string" then ascii_upcase else "" end) end) as $state
          | (.head_repo
              | if type == "string" then . elif type == "object" then (.full_name // "") else "" end
              | if type == "string" then . else error("unexpected head_repo") end) as $head_repo
          | {
              number: (.number | if type == "number" and . == floor then . else error("missing number") end),
              state: (if $state == "OPEN" or $state == "CLOSED" or $state == "MERGED" then $state else error("unknown state") end),
              head: (.head | text("head")),
              base: (.base | text("base")),
              head_sha: (.head_sha | text("head_sha")),
              cross_repo: ($head_repo != "" and ($slug == "" or ($head_repo | ascii_downcase) != ($slug | ascii_downcase))),
              auto_merge: $auto,
              url: ((.url // "") | if type == "string" then . else "" end)
            }
        '
    ) || return 1
  fi

  [ -n "$view" ] || return 1
  printf '%s\n' "$view"
}

# Takes back a pending auto-merge. Gitea refuses when none is scheduled, which only the caller can tell from a failure.
forge_disable_auto_merge() {
  local forge=${1:-} pr_num=${2:-}
  [ -n "$pr_num" ] || { echo "ERROR: forge_disable_auto_merge needs a PR number" >&2; return 64; }
  case "$forge" in
    github) forge_gh pr merge "$pr_num" --disable-auto >/dev/null || return 1 ;;
    gitea) forge_gt pr merge "$pr_num" --disable-auto --yes >/dev/null || return 1 ;;
    *) echo "ERROR: unsupported forge '$forge' (expected github or gitea)" >&2; return 64 ;;
  esac
}

# Posts the content of a file as a comment on a PR.
forge_pr_comment() {
  local forge=${1:-} pr_num=${2:-} body_file=${3:-}
  [ -n "$pr_num" ] || { echo "ERROR: forge_pr_comment needs a PR number" >&2; return 64; }
  [ -f "$body_file" ] || return 1
  case "$forge" in
    github) forge_gh pr comment "$pr_num" --body-file "$body_file" >/dev/null || return 1 ;;
    gitea) forge_gt pr comment "$pr_num" --body-file "$body_file" >/dev/null || return 1 ;;
    *) echo "ERROR: unsupported forge '$forge' (expected github or gitea)" >&2; return 64 ;;
  esac
}

forge_list_open_prs_summary() {
  local forge=$1 base=$2
  if [ "$forge" = "github" ]; then
    forge_gh pr list --state open --base "$base" --limit 500 --json number,headRefName,mergeStateStatus,autoMergeRequest 2>/dev/null \
      | jq -r 'if type != "array" then error("expected array") else .[] | "#\(.number)\t\(.headRefName)\t\(.mergeStateStatus)\tauto=\(.autoMergeRequest != null)" end'
  else
    forge_gt pr list --state open --base "$base" --limit 500 --json number,head,mergeable,draft 2>/dev/null \
      | jq -r 'if type == "null" then empty elif type != "array" then error("expected array or null") else .[] | "#\(.number)\t\(.head)\tmergeable=\(.mergeable)\tdraft=\(.draft)" end'
  fi
}

# Outputs normalized JSON array matching sync-outcomes.sh expectations.
# For Gitea, commits/files/statusCheckRollup are null (unknown) rather than fabricated empty arrays.
# GitHub counts up to 100 commits, with their authors, for each PR that could be listed, and refuses a query that could
# hold too many nodes. So a long list comes without `commits`, which then are unknown as well.
forge_list_merged_prs_json() {
  local forge=$1 base=$2 limit=$3
  if [ "$forge" = "github" ]; then
    local fields=number,headRefName,headRefOid,mergedAt,commits,statusCheckRollup,files
    if [ "$limit" -gt 40 ]; then
      fields=number,headRefName,headRefOid,mergedAt,statusCheckRollup,files
      echo "NOTE: left out the commits of the merged PRs (limit $limit > 40) to stay below the GraphQL node limit of GitHub; commits_count is unknown for them" >&2
    fi
    forge_gh pr list --state merged --base "$base" --limit "$limit" --json "$fields"
  else
    forge_gt pr list --state merged --base "$base" --limit "$limit" \
      --json number,head,head_sha,merged_at \
      | jq 'if type == "null" then [] elif type != "array" then error("expected array or null") else [.[] | {number, headRefName: .head, headRefOid: .head_sha, mergedAt: .merged_at, commits: null, statusCheckRollup: null, files: null}] end'
  fi
}

# Only when executed: who sources this file keeps the shell options that it has.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  set -euo pipefail
  case "$#:${1:-}" in
    1:detect) forge_detect ;;
    2:repo-slug) forge_repo_slug "$2" ;;
    4:list-merged-prs) forge_list_merged_prs_json "$2" "$3" "$4" ;;
    *)
      echo "Usage: forge.sh detect | repo-slug <forge> | list-merged-prs <forge> <base> <limit>" >&2
      exit 64 ;;
  esac
fi
