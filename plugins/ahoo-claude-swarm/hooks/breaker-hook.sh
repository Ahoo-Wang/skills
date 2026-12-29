#!/bin/sh
# breaker-hook.sh pre-tool-use|post-tool-use|pre-invocation  (the hook payload as JSON on stdin)
#
# Runs before every tool call, in every project. So it first asks, with no other process than `cat`, whether a
# path in the payload lies in a repository that takes part in the collaboration, and starts breaker-hook.py
# only then. What it cannot judge goes to Python. Every failure allows the call: `{}`.
set -f

event=${1-}
tab='	'
nl='
'

# Not by `read`, which takes a pipe byte by byte: that alone is 0.3 s for 1 MB.
input=$(cat)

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

# Delegates when the absolute path $1 lies in a linked worktree, in a repository with swarm state, or in an isolated
# review tree, whose `collab-gitdir` names the repository that has the state. Looks no higher than $2.
probe() {
  p=${1%%\\[nrt]*} # up to an escaped line break
  case $p in
    *\\*) delegate ;; # another escape of JSON, or one of the shell
  esac
  while :; do
    if [ -f "$p/.git" ]; then
      delegate
    fi
    if [ -d "$p/.git" ]; then
      collab=$p/.git/collab
      if [ -d "$collab/slices" ] || [ -d "$collab/breakers" ] || [ -d "$collab/claims" ] ||
        [ -d "$collab/runs" ] || [ -d "$collab/telemetry" ] || [ -d "$collab/evidence" ] ||
        [ -d "$collab/sessions" ] || [ -d "$collab/critics" ] || [ -d "$collab/push-tokens" ] ||
        [ -f "$collab/main-broken.json" ] || [ -f "$p/.git/collab-gitdir" ]; then
        delegate
      fi
      # What nobody can look into is not known to be empty.
      if [ -e "$collab" ] && { [ ! -r "$collab" ] || [ ! -x "$collab" ]; }; then
        delegate
      fi
      # A push gate alone is no activity, but a tool may be about to touch it.
      if [ "$event" = pre-tool-use ] && [ -f "$p/.git/hooks/pre-push" ]; then
        delegate
      fi
      return 0
    fi
    if [ -z "$p" ] || [ "$p" = "${2-}" ]; then
      return 0
    fi
    p=${p%/*}
  done
}

# Looks at $1 as at a path. Where a relative one starts is known only at the end. A symbolic link may lead to a file
# that is protected everywhere, and only Python follows it. So may a name that is put together behind `cd ~/.gemini`.
try() {
  case $1 in
    '~'/.[Gg][Ee][Mm][Ii][Nn][Ii] | '~'/.[Gg][Ee][Mm][Ii][Nn][Ii]/*) delegate ;;
    */.[Gg][Ee][Mm][Ii][Nn][Ii] | */.[Gg][Ee][Mm][Ii][Nn][Ii]/*) delegate ;;
    .[Gg][Ee][Mm][Ii][Nn][Ii] | .[Gg][Ee][Mm][Ii][Nn][Ii]/*) delegate ;;
    /*)
      [ ! -L "$1" ] || delegate
      probe "$1"
      ;;
    '~' | '~/'*)
      [ ! -L "${HOME-}${1#?}" ] || delegate
      probe "${HOME-}${1#?}"
      ;;
    *)
      below=$below$1$nl
      count=$((count + 1))
      [ "$count" -le 400 ] || delegate
      ;;
  esac
}

# Python reads a large file, or a long command, faster than this script can take it apart.
[ "${#input}" -le 65536 ] || delegate

case $input in
  # An override asks the user even before there is any state, and so do the hook of git and its tokens. A Mac finds the
  # script by any spelling of its name.
  *[Cc][Ii][Rr][Cc][Uu][Ii][Tt]-[Bb][Rr][Ee][Aa][Kk][Ee][Rr]*override*) delegate ;;
  *override*[Cc][Ii][Rr][Cc][Uu][Ii][Tt]-[Bb][Rr][Ee][Aa][Kk][Ee][Rr]*) delegate ;;
  *[Cc][Ii][Rr][Cc][Uu][Ii][Tt]-[Bb][Rr][Ee][Aa][Kk][Ee][Rr]*install-hooks*) delegate ;;
  *install-hooks*[Cc][Ii][Rr][Cc][Uu][Ii][Tt]-[Bb][Rr][Ee][Aa][Kk][Ee][Rr]*) delegate ;;
  *[Cc][Ii][Rr][Cc][Uu][Ii][Tt]-[Bb][Rr][Ee][Aa][Kk][Ee][Rr]*push-token*) delegate ;;
  *push-token*[Cc][Ii][Rr][Cc][Uu][Ii][Tt]-[Bb][Rr][Ee][Aa][Kk][Ee][Rr]*) delegate ;;
  # What only the scripts or the user may write, in any repository and in any spelling that a Mac takes for the same.
  # Also by a part of the name alone, which a pattern of the shell may end: `rm ~/.gemini/config/private-deny*`.
  *[Pp][Rr][Ii][Vv][Aa][Tt][Ee]-[Dd][Ee][Nn][Yy]*) delegate ;;
  *[Ll][Ee][Aa][Kk]-[Aa][Ll][Ll][Oo][Ww]*) delegate ;;
  *.[Gg][Ee][Mm][Ii][Nn][Ii]/[Cc][Oo][Nn][Ff][Ii][Gg]*) delegate ;;
  *[Pp][Rr][Ee]-[Pp][Uu][Ss][Hh]*) delegate ;;
  *[Cc][Oo][Ll][Ll][Aa][Bb]*) delegate ;;
  *.[Gg][Ii][Tt]/[Hh][Oo][Oo][Kk][Ss]*) delegate ;;
  # That of a repository, .git/config, and those of the user, ~/.gitconfig and ~/.config/git/config.
  *[Gg][Ii][Tt]/[Cc][Oo][Nn][Ff][Ii][Gg]* | *.[Gg][Ii][Tt][Cc][Oo][Nn][Ff][Ii][Gg]*) delegate ;;
  *[Hh][Oo][Oo][Kk][Ss][Pp][Aa][Tt][Hh]*) delegate ;;
  *AHOO_SWARM_SKIP_PUSH_GATE* | *AHOO_SWARM_TEST_HOME* | *AHOO_SWARM_PASS_ENV* | *AHOO_SWARM_REQUIRED_CHECKS*) delegate ;;
  # The refs that say what the trunk is, and those that make git show another commit than it stores.
  *[Ss][Yy][Mm][Bb][Oo][Ll][Ii][Cc]-[Rr][Ee][Ff]* | *[Uu][Pp][Dd][Aa][Tt][Ee]-[Rr][Ee][Ff]*) delegate ;;
  *[Ss][Ee][Tt]-[Hh][Ee][Aa][Dd]* | *refs/replace*) delegate ;;
  # Some encoders write a slash as `\/`.
  *'\/'*) delegate ;;
esac
# In a file, `git` and `replace` may be any two words. Only a command can be `git -C DIR replace`, or point git, a remote
# or the home directory elsewhere.
case $input in
  *'"run_command"'*)
    case $input in
      *[Gg][Ii][Tt]*[Rr][Ee][Pp][Ll][Aa][Cc][Ee]*) delegate ;;
      *[Ff][Ss][Mm][Oo][Nn][Ii][Tt][Oo][Rr]*) delegate ;;
      *[Rr][Ee][Mm][Oo][Tt][Ee].[Oo][Rr][Ii][Gg][Ii][Nn].*) delegate ;;
      *[Ss][Ee][Tt]-[Uu][Rr][Ll]*) delegate ;;
      *[Ii][Nn][Cc][Ll][Uu][Dd][Ee].[Pp][Aa][Tt][Hh]* | *[Ii][Nn][Cc][Ll][Uu][Dd][Ee][Ii][Ff]*) delegate ;;
      *[Gg][Ii][Tt]_[Gg][Rr][Aa][Ff][Tt]_[Ff][Ii][Ll][Ee]*) delegate ;;
      *[Gg][Ii][Tt]_[Rr][Ee][Pp][Ll][Aa][Cc][Ee]_[Rr][Ee][Ff]_[Bb][Aa][Ss][Ee]*) delegate ;;
      *.[Gg][Ee][Mm][Ii][Nn][Ii]*) delegate ;;
      *[Hh][Oo][Mm][Ee]=*) delegate ;;
      # The environment can give git another configuration or program, and gh another repository. GIT_SSH is a part of
      # GIT_SSH_COMMAND, as GIT_CONFIG is of all others that begin like it.
      *GIT_CONFIG* | *GIT_SSH* | *GIT_PROXY_COMMAND* | *GIT_EXEC_PATH* | *GIT_SHALLOW_FILE*) delegate ;;
      *GIT_EXTERNAL_DIFF* | *GIT_PAGER* | *GIT_ASKPASS* | *SSH_ASKPASS*) delegate ;;
      *GIT_EDITOR* | *GIT_SEQUENCE_EDITOR*) delegate ;;
      *EDITOR* | *VISUAL* | *PAGER*) delegate ;;
      *XDG_CONFIG_HOME* | *GH_REPO*) delegate ;;
      # Commits that are made of nothing in the worktree, words that become a command only later, and whatever else is
      # asked of the circuit breaker, or of the launcher that only claude-run.sh starts.
      *commit-tree* | *mktree* | *eval*) delegate ;;
      *[Cc][Ii][Rr][Cc][Uu][Ii][Tt]-[Bb][Rr][Ee][Aa][Kk][Ee][Rr]* | *[Pp][Uu][Ss][Hh]-[Gg][Aa][Tt][Ee]*) delegate ;;
      *[Cc][Ll][Aa][Uu][Dd][Ee]-[Ee][Xx][Ee][Cc]*) delegate ;;
      *[Cc][Oo][Nn][Ff][Ii][Gg]-[Ee][Nn][Vv]*) delegate ;;
      # The scripts that read what the user has set in the environment: `env -i ship.sh` names no variable that it drops.
      *[Ss][Hh][Ii][Pp].[Ss][Hh]* | *[Ss][Hh][Ii][Pp]-[Gg][Aa][Tt][Ee].[Ss][Hh]*) delegate ;;
      *[Ll][Ee][Aa][Kk]-[Ss][Cc][Aa][Nn].[Ss][Hh]*) delegate ;;
      # The configuration of the user holds for every repository, and git takes `--glob` for `--global`.
      *[Gg][Ii][Tt]*[Cc][Oo][Nn][Ff][Ii][Gg]*--glo* | *[Gg][Ii][Tt]*[Cc][Oo][Nn][Ff][Ii][Gg]*--sy*) delegate ;;
    esac
    ;;
esac

# The strings of the payload alternate with what stands between them, and `key` names what a string belongs to.
# Not by way of `set --`: every call of a function would copy all of them, which takes minutes for a large file.
bases= below= count=0 key= last= string=
IFS='"'
for token in $input; do
  if [ -z "$string" ]; then
    case $token in
      *:*) key=$last ;;
    esac
    string=1
    continue
  fi
  last=$token
  # The string goes on behind a quote that is escaped, which takes an odd number of backslashes.
  end=$token
  while :; do
    case $end in
      *\\\\) end=${end%??} ;;
      *) break ;;
    esac
  done
  case $end in
    *\\) ;;
    *) string= ;;
  esac

  case $key in
    cwd | Cwd | workspacePaths)
      try "$token"
      case $token in
        /*) bases=$bases$token$nl ;;
      esac
      ;;
    Path | path | TargetFile | target_file | file_path) try "$token" ;;
    CommandLine | commandLine | command)
      [ "${#token}" -le 4096 ] || delegate
      case $token in
        *'\\ '*) delegate ;; # a name with an escaped space
        *'\\'*)
          case $input in
            *claude* | *push* | *ship*) delegate ;;
          esac
          ;;
      esac
      token=${token%\\}
      # What stands in quotes may be a path with spaces, and every word may be one without.
      IFS="'"
      for part in $token; do
        try "$part"
      done
      IFS="$nl$tab '=;|&()\\"
      for part in $token; do
        case $part in
          -?*) part=${part#-?} ;; # -C/path
          [nrt]?*) try "${part#?}" ;; # behind the backslash of a line break or a tab
          u[0-9a-f][0-9a-f][0-9a-f][0-9a-f]?*) try "${part#?????}" ;; # or of \u0027
        esac
        try "$part"
      done
      IFS='"'
      ;;
  esac
done

# A workspace that is no repository may hold some: `git -C repo2 push`.
IFS=$nl
for base in $bases; do
  for path in $below; do
    [ ! -L "$base/$path" ] || delegate
    if [ -e "$base/${path%%/*}" ]; then
      probe "$base/$path" "$base"
    fi
  done
done

printf '%s\n' '{}'
exit 0
