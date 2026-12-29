#!/usr/bin/env bash
# leak-scan.sh BASE [PR_BODY_FILE] [PR_TITLE]
# Scans EVERY commit reachable from HEAD but not BASE (including merged sub-branches): added lines,
# changed file paths, commit messages and identities, branch name, optional PR title and PR body:
#   1. AI/tool attribution patterns
#   2. Optional local private denylist (~/.gemini/config/private-denylist.txt, 1 regex/line)
#   3. Built-in secret detectors (no path is exempt)
#   4. Names of files that hold secrets (only a warning below test, fixture, example and docs directories)
# A finding that was reviewed is let through by its fingerprint in ~/.gemini/config/leak-allowlist.txt.
# Prints LEAK_SCAN_OK and exits 0, or exits 1 with the findings on stderr. Fails closed on a missing
# PR_BODY_FILE, python3 or temp directory, a git error, an unreadable patch and an invalid regex. Never
# prints a secret, a denylist pattern or what one matched: only entry numbers, masks and fingerprints.
set -euo pipefail
export LC_ALL=C
# git shows every commit as it is stored, which is what gets pushed, and not what refs/replace/* puts in its place.
export GIT_NO_REPLACE_OBJECTS=1
# Nor may the caller point git to another repository, index or history than that of the working directory.
unset GIT_GRAFT_FILE GIT_REPLACE_REF_BASE GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE \
  GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_COMMON_DIR \
  GIT_DIFF_OPTS GIT_EXTERNAL_DIFF GIT_PREFIX GIT_SHALLOW_FILE
# Nor to another configuration, program or repository on the forge. gh keeps its login where XDG_CONFIG_HOME says.
if [ -z "${GH_CONFIG_DIR-}" ] && [ -n "${XDG_CONFIG_HOME-}" ]; then
  export GH_CONFIG_DIR="$XDG_CONFIG_HOME/gh"
fi
unset GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS GIT_CONFIG GIT_SSH_COMMAND GIT_SSH GIT_PROXY_COMMAND GIT_EXEC_PATH \
  XDG_CONFIG_HOME GH_REPO
for _v in ${!GIT_CONFIG_KEY_@} ${!GIT_CONFIG_VALUE_@}; do unset "$_v"; done
[ "${GIT_CONFIG_GLOBAL-}" = "/dev/null" ] || unset GIT_CONFIG_GLOBAL
[ "${GIT_CONFIG_SYSTEM-}" = "/dev/null" ] || unset GIT_CONFIG_SYSTEM

fail() {
  echo "LEAK_FAIL: $1" >&2
  exit 1
}

BASE=${1:-main}
PR_BODY=${2:-}
PR_TITLE=${3:-}

if ! command -v python3 >/dev/null 2>&1; then
  fail "python3 is required"
fi
if [ -n "$PR_BODY" ] && [ ! -f "$PR_BODY" ]; then
  fail "PR body file not found: $PR_BODY"
fi

# The variable above does not turn off grafts, which cut commits out of the history that is scanned.
GITDIR=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null || echo "")
if [ -n "$GITDIR" ]; then
  REPLACED=$(git for-each-ref --count=1 refs/replace 2>/dev/null) || fail "git for-each-ref failed"
  if [ -n "$REPLACED" ] || [ -s "$GITDIR/info/grafts" ]; then
    fail "git replace refs or info/grafts present; remove them first"
  fi
fi

# The base by its full name: git takes a local branch or tag called origin/BASE for the short one first.
SHORT_BASE=$BASE
case "$BASE" in
  refs/heads/*) SHORT_BASE=${BASE#refs/heads/} ;;
  refs/remotes/origin/*) SHORT_BASE=${BASE#refs/remotes/origin/} ;;
  origin/*) SHORT_BASE=${BASE#origin/} ;;
esac
if git show-ref --verify --quiet "refs/heads/origin/$SHORT_BASE" \
  || git show-ref --verify --quiet "refs/tags/origin/$SHORT_BASE"; then
  fail "local ref origin/$SHORT_BASE shadows refs/remotes/origin/$SHORT_BASE"
fi
if git -c core.quotePath=false rev-parse --verify "refs/remotes/origin/$SHORT_BASE^{commit}" >/dev/null 2>&1; then
  RANGE="refs/remotes/origin/$SHORT_BASE..HEAD"
elif git -c core.quotePath=false rev-parse --verify "$BASE^{commit}" >/dev/null 2>&1; then
  RANGE="$BASE..HEAD"
else
  RANGE="$SHORT_BASE..HEAD"
fi
BRANCH=$(git -c core.quotePath=false branch --no-color --show-current) || fail "git branch failed"

TMP_DIR=$(mktemp -d "${TMPDIR:-/tmp}/leak-scan.XXXXXX") || fail "mktemp failed"
trap 'rm -rf "$TMP_DIR"' EXIT
TMP_PATCH="$TMP_DIR/patch"
TMP_COMMITS="$TMP_DIR/commits"
TMP_PATHS="$TMP_DIR/paths"
TMP_NAMES="$TMP_DIR/names"
TMP_META="$TMP_DIR/meta"
TMP_ADDED="$TMP_DIR/added"
TMP_SHALLOW_CHECK="$TMP_DIR/revisions"

# In a shallow clone the history ends early. When it ends within what is scanned, commits are missing that get pushed.
if [ -n "$GITDIR" ] && [ -s "$GITDIR/shallow" ]; then
  git rev-list "$RANGE" >"$TMP_SHALLOW_CHECK" || fail "git rev-list failed"
  shallow_rc=0
  grep -Fxq -f "$GITDIR/shallow" "$TMP_SHALLOW_CHECK" || shallow_rc=$?
  case "$shallow_rc" in
    0) fail "shallow_history_boundary" ;;
    1) ;;
    *) fail "grep failed (shallow history)" ;;
  esac
fi

# User configuration that would hide a part of the history or change the format that is parsed below.
PIN=(-c diff.relative=false -c diff.suppressBlankEmpty=false -c diff.submodule=short
  -c log.showRoot=true -c log.showSignature=false)

# --cc looks at merges too, without flagging again what they bring from the base.
git -c core.quotePath=false "${PIN[@]}" log --no-color --no-ext-diff --no-textconv --text -p --cc \
  --find-renames --src-prefix=a/ --dst-prefix=b/ --format='===LEAK_COMMIT=== %H' "$RANGE" -- \
  >"$TMP_PATCH" || fail "git log failed (patch)"
git -c core.quotePath=false "${PIN[@]}" log --no-color \
  --format='%x1e%H%n%an%n%ae%n%cn%n%ce%n%B' "$RANGE" -- \
  >"$TMP_COMMITS" || fail "git log failed (commit metadata)"
git -c core.quotePath=false "${PIN[@]}" log --no-color --name-only --no-renames --cc --format='' "$RANGE" -- \
  >"$TMP_PATHS" || fail "git log failed (changed paths)"
git -c core.quotePath=false "${PIN[@]}" log --no-color --diff-filter=ACR --name-only -z --find-renames --cc \
  --format='%x1e%H' "$RANGE" -- \
  >"$TMP_NAMES" || fail "git log failed (added files)"

# Literals that a detector looks for are written in fragments, so that this script does not match itself.
rc=0
python3 -B -I -S - "$TMP_PATCH" "$TMP_COMMITS" "$TMP_PATHS" "$TMP_NAMES" "$TMP_META" "$TMP_ADDED" \
  "$BRANCH" "$PR_TITLE" "$PR_BODY" <<'PY' || rc=$?
import base64
import hashlib
import json
import os
import pwd
import re
import subprocess
import sys

(PATCH, COMMITS, PATHS, NAMES, META, ADDED, BRANCH, PR_TITLE, PR_BODY) = sys.argv[1:10]


def home_directory():
    """The home directory of the account, whatever HOME says: with that, a caller could leave the denylist behind.

    AHOO_SWARM_TEST_HOME is for the tests. The hooks refuse whoever sets it in a command line.
    """
    test_home = os.environ.get("AHOO_SWARM_TEST_HOME", "")
    if test_home:
        return test_home
    try:
        return pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        return ""


HOME_DIR = home_directory()
DENYLIST = os.path.join(HOME_DIR, ".gemini", "config", "private-denylist.txt") if HOME_DIR else ""
ALLOWLIST = os.path.join(HOME_DIR, ".gemini", "config", "leak-allowlist.txt") if HOME_DIR else ""


class ScanError(Exception):
    """The scan cannot be trusted. The message is printed, so it must hold no scanned text."""


def say(message):
    sys.stderr.buffer.write((message + "\n").encode("utf-8", "backslashreplace"))
    sys.stderr.buffer.flush()


def text_of(raw):
    return raw.decode("utf-8", "surrogateescape")


def read_bytes(path):
    with open(path, "rb") as handle:
        return handle.read()


def lines_of(raw):
    """Lines without their ends; only LF separates lines, as in git and grep."""
    lines = raw.split(b"\n")
    if lines and not lines[-1]:
        lines.pop()
    return [line[:-1] if line.endswith(b"\r") else line for line in lines]


ESCAPE = re.compile(rb'\\([abtnvfr"\\]|[0-7]{3})')
ESCAPED = {b"a": b"\a", b"b": b"\b", b"t": b"\t", b"n": b"\n", b"v": b"\v", b"f": b"\f", b"r": b"\r"}


def unquote(raw):
    """Undo the C-style quotes git puts around a path with control characters, quotes or backslashes."""
    if len(raw) < 2 or raw[:1] != b'"' or raw[-1:] != b'"':
        return raw

    def plain(match):
        code = match.group(1)
        return bytes([int(code, 8) & 255]) if len(code) == 3 else ESCAPED.get(code, code)

    return ESCAPE.sub(plain, raw[1:-1])


# --- What is scanned -------------------------------------------------------------------------------


class Stream(object):
    """Consecutive (line number, text) records of one file in one commit, or of one piece of metadata."""

    def __init__(self, commit, path, is_file):
        self.commit = commit
        self.path = path
        self.is_file = is_file
        self.lines = []


COMMIT_LINE = re.compile(rb"===LEAK_COMMIT=== ([0-9a-f]{40,64})\r?\n?\Z")
HUNK_LINE = re.compile(rb"^(@{2,}) ((?:-\d+(?:,\d+)? )+)\+(\d+)(?:,(\d+))? \1")


def header_path(raw):
    raw = raw.rstrip(b"\r\n")
    # git ends an unquoted name that holds a space with a tab.
    return unquote(raw[:-1] if raw.endswith(b"\t") else raw)


def parse_patch(patch_file, added_file):
    """Write every added line to added_file as it is, and return {(commit, path): Stream}.

    The counts of the hunk header say where a hunk ends, so no line of a file is taken for a header.
    """
    streams = {}
    commit = None
    path = None
    in_hunk = False
    num_parents = 1
    old_rem = []
    new_rem = 0
    new_line_no = 0
    with open(patch_file, "rb") as patch, open(added_file, "wb") as added:
        for raw_line in patch:
            if in_hunk and new_rem <= 0:
                # Only lines that are gone can follow. A combined diff counts such lines in its hunk header
                # even where it leaves them out, so the first line of another kind ends the hunk as well.
                markers = raw_line[:num_parents]
                if not raw_line.startswith(b"\\ ") and (b"-" not in markers or markers.strip(b" -")):
                    in_hunk = False
            if not in_hunk:
                if raw_line.startswith(b"===LEAK_COMMIT=== "):
                    match = COMMIT_LINE.match(raw_line)
                    if not match:
                        raise ScanError("cannot parse the patch (commit)")
                    commit = match.group(1).decode("ascii")
                    path = None
                elif raw_line.startswith((b"diff --cc ", b"diff --combined ")):
                    path = text_of(header_path(raw_line.split(b" ", 2)[2]))
                elif raw_line.startswith(b"diff --git "):
                    path = None
                elif raw_line.startswith(b"+++ "):
                    name = header_path(raw_line[4:])
                    path = text_of(name[2:]) if name.startswith(b"b/") else None
                elif raw_line.startswith(b"@@"):
                    match = HUNK_LINE.match(raw_line)
                    if not match:
                        raise ScanError("cannot parse the patch (hunk header)")
                    num_parents = len(match.group(1)) - 1
                    old_rem = []
                    for old in match.group(2).split():
                        count = old.partition(b",")[2]
                        old_rem.append(int(count) if count else 1)
                    if len(old_rem) != num_parents:
                        raise ScanError("cannot parse the patch (hunk header)")
                    new_line_no = int(match.group(3))
                    new_rem = 1 if match.group(4) is None else int(match.group(4))
                    in_hunk = new_rem > 0 or any(rem > 0 for rem in old_rem)
                continue

            if raw_line.startswith(b"\\ "):
                continue
            if len(raw_line.rstrip(b"\n")) < num_parents:
                # An empty context line whose marker columns were left out.
                raw_line = raw_line.rstrip(b"\n").ljust(num_parents) + b"\n"
            markers = raw_line[:num_parents]
            content = raw_line[num_parents:]
            if markers.strip(b" +-"):
                raise ScanError("cannot parse the patch (hunk line)")
            gone = b"-" in markers
            consumed = b"-" if gone else b" "
            for index in range(num_parents):
                if markers[index:index + 1] == consumed:
                    old_rem[index] -= 1
            if not gone:
                new_rem -= 1
                if b"+" in markers:
                    added.write(content)
                    key = (commit, path)
                    if key not in streams:
                        streams[key] = Stream(commit, "<unknown-path>" if path is None else path, True)
                    streams[key].lines.append((new_line_no, text_of(lines_of(content)[0] if content else b"")))
                new_line_no += 1
            in_hunk = new_rem > 0 or any(rem > 0 for rem in old_rem)
    if in_hunk and new_rem > 0:
        raise ScanError("cannot parse the patch (it ends within a hunk)")
    return streams


def metadata_streams():
    streams = []

    def add(commit, label, raw_lines):
        stream = Stream(commit, label, False)
        stream.lines = [(number, text_of(raw)) for number, raw in enumerate(raw_lines, 1)]
        streams.append(stream)

    add(None, "<branch-name>", lines_of(os.fsencode(BRANCH)))
    if PR_TITLE:
        add(None, "<pr-title>", lines_of(os.fsencode(PR_TITLE)))

    commits = []
    for raw in lines_of(read_bytes(COMMITS)):
        match = re.match(rb"\x1e([0-9a-f]{40,64})\Z", raw)
        if match:
            commits.append((match.group(1).decode("ascii"), []))
        elif commits:
            commits[-1][1].append(raw)
        else:
            raise ScanError("cannot parse the commit metadata")
    for commit, raw_lines in commits:
        add(commit, "<commit-identity>", raw_lines[:4])
        add(commit, "<commit-message>", raw_lines[4:])

    paths = dict.fromkeys(unquote(raw) for raw in lines_of(read_bytes(PATHS)) if raw)
    add(None, "<changed-paths>", list(paths))
    if PR_BODY:
        add(None, "<pr-body>", lines_of(read_bytes(PR_BODY)))

    with open(META, "wb") as meta:
        for stream in streams:
            for _, text in stream.lines:
                meta.write(text.encode("utf-8", "surrogateescape") + b"\n")
    return streams


def added_files():
    """(commit, path) of every file that a commit adds, copies or renames."""
    files = []
    commit = None
    first = False
    for token in read_bytes(NAMES).split(b"\0"):
        match = re.match(rb"\n?\x1e([0-9a-f]{40,64})(?:\n|\Z)", token)
        if match:
            commit = match.group(1).decode("ascii")
            token = token[match.end():]
            first = True
        if first and token.startswith(b"\n"):
            token = token[1:]
        if not token:
            continue
        first = False
        if commit is None:
            raise ScanError("cannot parse the list of added files")
        files.append((commit, text_of(token)))
    return files


# --- Secret detectors ------------------------------------------------------------------------------

PASSWORD_RULES = frozenset((
    "pem_private_key", "aws_secret_key", "gcp_service_account", "url_credentials", "maven_password",
    "gradle_credential", "npm_auth", "sensitive_filename", "gitea_token",
))

# Rule, lowercase literals of which a matching line holds at least one (they keep large diffs fast),
# pattern, group of the value.
RULES = tuple((rule, hints, re.compile(pattern, flags), group) for rule, hints, pattern, flags, group in (
    ("aws_access_key_id", ("ak" "ia", "as" "ia"),
     r"(?<![A-Z0-9])(?:AK[I]A|AS[I]A)[A-Z2-7]{16}(?![A-Z0-9])", 0, 0),
    ("aws_secret_key", ("secret",),
     # Between the name and the value there may be a type, as in `NAME: Optional[str] = ...`.
     r"(?i)(?:aws[-_.]?)?secret[-_.]?(?:access[-_.]?)?key(?:[\"']?\s{0,4}:\s{0,4}[\w.\[\]|?, ]{1,40}(?==))?"
     r"\W{1,8}([A-Za-z0-9/+=]{40})(?![A-Za-z0-9/+=])", 0, 1),
    ("github_token", ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github" "_pat_"),
     r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,255}|github[_]pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59})", 0, 0),
    ("gitlab_token", ("glpat-", "gloas-", "gldt-"),
     r"(?:glpat|gloas|gldt)-[A-Za-z0-9_-]{20,}", 0, 0),
    ("gitea_token", ("gitea", "authorization"),
     r"(?i)(?:gitea[\w.-]{0,20}(?:token|pat|secret)\W{1,6}|authorization\W{1,6}token\s+)"
     r"([0-9a-f]{40})(?![0-9a-f])", 0, 1),
    ("anthropic_key", ("sk-ant-",),
     r"sk-ant-[a-z0-9]{3,12}-[A-Za-z0-9_-]{40,}", 0, 0),
    ("openai_key", ("sk-",),
     r"(?<![A-Za-z0-9_-])sk-(?:(?:proj|svcacct|admin)-[A-Za-z0-9_-]{40,}|[A-Za-z0-9]{48}(?![A-Za-z0-9]))", 0, 0),
    ("stripe_key", ("k_live_",),
     r"(?<![A-Za-z0-9])(?:sk|rk)_live_[A-Za-z0-9]{16,}", 0, 0),
    ("slack_token", ("xox",),
     r"xox[baprs]-[A-Za-z0-9-]{10,}", 0, 0),
    ("jwt", ("eyj",),
     r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{16,}", 0, 0),
    # ASCII: a URL right behind a letter of another script starts at a word boundary too. A driver may follow the name of
    # the database, as in mysql+pymysql.
    ("url_credentials", ("://",),
     r"""(?i)\b(?:https?|postgres(?:ql)?|mysql|mssql|sqlserver|mongodb|rediss?|amqps?|ftp)(?:\+[a-z0-9_-]+)?://"""
     r"""[^\s/:@'"<>{}$]{0,128}:([^\s/@'"<>]{3,256})@([A-Za-z0-9.-]+)""", re.ASCII, 1),
    ("maven_password", ("<pass",),
     r"<(?:password|passphrase)>([^<]{4,})</", 0, 1),
    ("gradle_credential", ("passw", "token", "secret", "api"),
     r"(?i)^\s*[\w.-]*(?:password|passwd|token|secret|api[._-]?key)\s*[=:]\s*(\S{6,})", 0, 1),
    ("npm_auth", ("_auth", "_password"),
     r"(?i)(?:^|[\s:/])_(?:authToken|auth|password)\s*=\s*(\S{8,})", 0, 1),
))

PEM_KEY = re.compile(r"-----BEG[I]N (?:[A-Z0-9]+ ){0,3}PRIV[A]TE KEY(?: BLOCK)?-----")
PEM_BLOCK = re.compile(r"-----BEG[I]N([^-]*)-----")
PEM_PUBLIC = frozenset((
    "CERTIFICATE", "X509 CERTIFICATE", "TRUSTED CERTIFICATE",
    "PUBLIC KEY", "RSA PUBLIC KEY", "EC PUBLIC KEY", "DSA PUBLIC KEY",
))
GCP_TYPE = re.compile(r'"type"\s*:\s*"service_account"')
GCP_KEY = re.compile(r'"private_key"\s*:\s*"(-----BEG[I]N[^"]*)')

# What a token begins with whoever it belongs to. The brackets keep this script from matching itself.
TOKEN_PREFIX = re.compile(
    r"gh[pousr]_|github[_]pat_|sk-ant-|sk-(?:proj-|svcacct-|admin-)?|[sr]k_live_|xox[baprs]-|(?:glpat|gloas|gldt)-"
    r"|AK[I]A|AS[I]A"
)
# A real secret may hold any of these by chance or by the name of its owner. So they count only where a word begins.
PLACEHOLDER_START = re.compile(
    r"(?:\A|[^a-z0-9])(?:your[_-]|test_|redacted|dummy|changeme|placeholder|example|xxxx|00000000)"
)
PLACEHOLDER_END = re.compile(r"EXAMPLE(?:KEY)?\Z")
PLACEHOLDER_WORDS = frozenset(("password", "pass", "secret", "user", "token"))


def is_filler(body):
    """Whether half of a value or more is made of the x or the 0 that somebody has put in its place."""
    return any(run in body and 2 * body.count(run[0]) >= len(body) for run in ("xxxx", "00000000"))


def is_placeholder(rule, value):
    """Looks at the matched value only: a comment next to a real secret excuses nothing."""
    for candidate in (value, value.strip("'\"")):
        low = candidate.lower()
        prefix = TOKEN_PREFIX.match(candidate)
        body = low[prefix.end():] if prefix else low
        if PLACEHOLDER_START.search(body) or PLACEHOLDER_END.search(candidate) or is_filler(body):
            return True
        # What is cut off, or cut short in the middle, with too little around it to be of any use.
        if low.startswith("...") or low.endswith("...") or ("..." in low and len(low.replace(".", "")) <= 12):
            return True
        if candidate.startswith(("$", "{", "<", "%")) or len(set(candidate)) <= 4:
            return True
        if rule in PASSWORD_RULES and low in PLACEHOLDER_WORDS:
            return True
    return False


def is_placeholder_key(body):
    low = body.lower()
    return len(set(body)) <= 4 or "example" in low or "redacted" in low


def json_object(part):
    try:
        value = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)).decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def is_real_jwt(value):
    header, payload = value.split(".")[:2]
    fields = json_object(header)
    if not fields or not fields.get("alg"):
        return False
    claims = json_object(payload)
    # The subject of the sample token in the documentation of JWT.
    return claims is None or str(claims.get("sub", "")) != "1234567890"


def is_local_host(host):
    """This computer, or a name that RFC 2606 keeps for documentation. Anybody can register example.<another domain>."""
    host = host.lower().rstrip(".")
    if host in ("localhost", "127.0.0.1", "::1", "example.com", "example.net", "example.org"):
        return True
    return host.endswith((
        ".example", ".example.com", ".example.net", ".example.org", ".localhost", ".test", ".invalid",
    ))


def without_line_ends(text):
    return re.sub(r"\\[nr]|\s", "", text)


def key_body(lines, index, start):
    """Base64 characters behind a header: the rest of its line and the next 3, up to the next dashes."""
    body = []
    for offset in range(4):
        if index + offset >= len(lines):
            break
        text = lines[index + offset][1]
        part, dashes, _ = (text if offset else text[start:]).partition("-----")
        body.append(re.sub(r"[^A-Za-z0-9+/=]", "", without_line_ends(part)))
        if dashes:
            break
    return "".join(body)


def scan_stream(stream):
    """Yield (rule, line number, value) of every secret in the stream."""
    properties = stream.is_file and stream.path.lower().endswith(".properties")
    service_account = False
    service_keys = []
    for index, (line_no, text) in enumerate(stream.lines):
        low = text.lower()
        if "-----beg" in low:
            for match in PEM_KEY.finditer(text):
                body = key_body(stream.lines, index, match.end())
                if len(body) >= 40 and not is_placeholder_key(body):
                    yield "pem_private_key", line_no, body
            for match in GCP_KEY.finditer(text):
                service_keys.append((line_no, match.group(1)))
        if not service_account and "service_account" in low:
            service_account = GCP_TYPE.search(text) is not None
        for rule, hints, pattern, group in RULES:
            if not any(hint in low for hint in hints):
                continue
            if rule == "gradle_credential" and not properties:
                continue
            for match in pattern.finditer(text):
                value = match.group(group).strip()
                if is_placeholder(rule, value):
                    continue
                if rule == "jwt" and not is_real_jwt(value):
                    continue
                if rule == "url_credentials" and is_local_host(match.group(2)):
                    continue
                yield rule, line_no, value
    if service_account:
        for line_no, value in service_keys:
            body = without_line_ends(re.sub(r"-----[^-]*(?:-----)?", "", value))
            if not is_placeholder_key(body) and not is_placeholder_key(value):
                yield "gcp_service_account", line_no, value


# --- File names ------------------------------------------------------------------------------------

KEY_NAMES = frozenset(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_ecdsa_sk", "id_ed25519_sk"))
STORE_SUFFIXES = (".p12", ".pfx", ".jks", ".keystore", ".ppk", ".kdbx")
CREDENTIAL_NAMES = frozenset(("credentials.json", ".netrc", ".git-credentials", ".pypirc"))
ENV_SAMPLES = frozenset(("example", "sample", "template", "dist", "schema", "defaults"))
HARMLESS_DIRS = frozenset((
    "test", "tests", "testdata", "fixtures", "__fixtures__", "example", "examples", "docs",
))


def path_parts(path):
    return [part for part in path.replace("\\", "/").split("/") if part]


def holds_only_public_pem(stream):
    labels = []
    if stream is not None:
        for _, text in stream.lines:
            labels.extend(match.group(1).strip() for match in PEM_BLOCK.finditer(text))
    return bool(labels) and all(label in PEM_PUBLIC for label in labels)


def is_sensitive_name(path, stream):
    parts = path_parts(path)
    if not parts:
        return False
    base = parts[-1].lower()
    if base in KEY_NAMES or base in CREDENTIAL_NAMES or base.endswith(STORE_SUFFIXES):
        return True
    if base == "credentials" and len(parts) >= 2 and parts[-2].lower() == ".aws":
        return True
    if base == ".env" or (base.startswith(".env.") and base.rsplit(".", 1)[1] not in ENV_SAMPLES):
        return True
    return base.endswith(".pem") and not holds_only_public_pem(stream)


# --- Attribution and denylist ----------------------------------------------------------------------

ATTRIBUTION = (
    "(Co-Authored-" "By:.*(Clau" "de|Anthro" "pic|Gem" "ini|Antigrav" "ity|Open" "AI|Copi" "lot)"
    "|Generated " "(with|by).*(Clau" "de|Gem" "ini|Antigrav" "ity)"
    "|noreply@anthro" "pic\\.com)"
).encode("ascii")

GREP_ENV = dict(os.environ, LC_ALL="C")
GREP_ENV.pop("GREP_OPTIONS", None)


def grep(pattern):
    """Whether a POSIX ERE matches metadata or added lines; None when the pattern is invalid."""
    if b"\0" in pattern:
        return None
    status = subprocess.call(
        ["grep", "-aEiq", "--", pattern, META, ADDED],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=GREP_ENV,
    )
    return {0: True, 1: False}.get(status)


def check_denylist():
    """Return (hits, whether an entry matched)."""
    hits = 0
    matched = False
    if not os.path.isfile(DENYLIST):
        return hits, matched
    for line_no, pattern in enumerate(lines_of(read_bytes(DENYLIST)), 1):
        if not pattern or pattern.startswith(b"#"):
            continue
        found = grep(pattern)
        if found is None:
            say("LEAK_FAIL: invalid regex in private-denylist entry #%d" % line_no)
            hits += 1
        elif found:
            say("LEAK_FAIL: matched private-denylist entry #%d "
                "(rewrite history; do not add a cleanup commit)" % line_no)
            matched = True
            hits += 1
    return hits, matched


def check_attribution():
    found = grep(ATTRIBUTION)
    if found is None:
        raise ScanError("internal attribution regex error")
    if found:
        say("LEAK_FAIL: AI/tool attribution pattern detected in commits, added lines, paths, or PR metadata")
    return 1 if found else 0


# --- Report ----------------------------------------------------------------------------------------


def read_allowlist():
    allowed = set()
    if os.path.isfile(ALLOWLIST):
        for raw in lines_of(read_bytes(ALLOWLIST)):
            entry = text_of(raw).split("#", 1)[0].strip().lower()
            if re.match(r"[0-9a-f]{16}\Z", entry):
                allowed.add(entry)
    return allowed


def fingerprint_of(rule, value):
    return hashlib.sha256((rule + "\0" + value).encode("utf-8", "surrogateescape")).hexdigest()[:16]


def masked(rule, value):
    return "%s\u2026(%d)" % ("" if rule in PASSWORD_RULES else value[:4], len(value))


def main():
    if not DENYLIST or not os.path.isfile(DENYLIST):
        say("WARN: no private denylist (~/.gemini/config/private-denylist.txt); only built-in detectors apply")
    files = parse_patch(PATCH, ADDED)
    streams = metadata_streams() + list(files.values())

    # The denylist comes first: once an entry matched, no path is shown, for it may be what matched.
    hits, denylist_matched = check_denylist()
    hits += check_attribution()

    findings = []
    for stream in streams:
        for rule, line_no, value in scan_stream(stream):
            findings.append((rule, stream.commit, stream.path, line_no, value))
    secrets = set(finding[4] for finding in findings)

    def place(commit, path, line_no):
        if denylist_matched or any(secret in path for secret in secrets):
            shown = "<redacted>"
        else:
            shown = "".join(char if char.isprintable() else "?" for char in path)
        return "%s %s:%d" % (commit[:7] if commit else "meta", shown, line_no)

    for commit, path in added_files():
        if not is_sensitive_name(path, files.get((commit, path))):
            continue
        if any(part.lower() in HARMLESS_DIRS for part in path_parts(path)[:-1]):
            say("WARN: sensitive_filename %s (test, example or docs path; not a failure)" % place(commit, path, 0))
        else:
            findings.append(("sensitive_filename", commit, path, 0, path))

    allowed = read_allowlist()
    for rule, commit, path, line_no, value in dict.fromkeys(findings):
        where = place(commit, path, line_no)
        fingerprint = fingerprint_of(rule, value)
        if fingerprint in allowed:
            say("NOTE: allowlisted %s %s fingerprint=%s" % (rule, where, fingerprint))
        else:
            say("LEAK_FAIL: %s %s value=%s fingerprint=%s" % (rule, where, masked(rule, value), fingerprint))
            hits += 1
    return 1 if hits else 0


try:
    status = main()
except ScanError as error:
    say("LEAK_FAIL: %s" % error)
    status = 1
except Exception as error:
    # Neither the message nor a traceback: they may quote what was scanned.
    say("LEAK_FAIL: internal error (%s)" % type(error).__name__)
    status = 1
sys.exit(status)
PY

if [ "$rc" -ne 0 ]; then
  exit 1
fi
echo "LEAK_SCAN_OK"
