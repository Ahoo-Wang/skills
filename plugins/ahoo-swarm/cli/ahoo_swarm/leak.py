from __future__ import annotations
# Secrets in what is about to leave this computer. What is looked for is written in fragments, so that this file does not
# match itself. The fingerprints are those of the scanner of ahoo-claude-swarm, and one allowlist serves both.

import base64
import os
import re
import subprocess
import tempfile
from typing import Iterable, NamedTuple

from ahoo_swarm import proc
from ahoo_swarm.base import SwarmError, account_home, config_dir, parse_json, sha256


class Hit(NamedTuple):
    rule: str
    path: str
    line: int  # 0 for the name of a file
    value: str

    @property
    def fingerprint(self) -> str:
        return sha256((self.rule + "\0" + self.value).encode("utf-8", "surrogateescape"))[:16]

    def shown(self, secrets: Iterable = ()) -> str:
        """All that may be said about it. A path may hold a secret too."""
        path = "<redacted>" if any(secret in self.path for secret in secrets) else self.path
        start = "" if self.rule in PASSWORD_RULES else self.value[:4]
        return "%s %s:%d value=%s...(%d) fingerprint=%s" % (self.rule, path, self.line, start, len(self.value), self.fingerprint)


PASSWORD_RULES = frozenset((
    "pem_private_key", "aws_secret_key", "gcp_service_account", "url_credentials", "maven_password",
    "gradle_credential", "npm_auth", "sensitive_filename", "gitea_token",
))

# Rule, texts in small letters of which a matching line holds at least one, pattern, flags, group of the value.
RULES = tuple((rule, hints, re.compile(pattern, flags), group) for rule, hints, pattern, flags, group in (
    ("aws_access_key_id", ("ak" "ia", "as" "ia"),
     r"(?<![A-Z0-9])(?:AK[I]A|AS[I]A)[A-Z2-7]{16}(?![A-Z0-9])", 0, 0),
    ("aws_secret_key", ("secret",),
     # Between the name and the value there may be a type, as in `NAME: Optional[str] = ...`.
     r"(?i)(?:aws[-_.]?)?secret[-_.]?(?:access[-_.]?)?key(?:[\"']?\s{0,4}:\s{0,4}[\w.\[\]|?, ]{1,40}(?==))?"
     r"\W{1,8}([A-Za-z0-9/+=]{40})(?![A-Za-z0-9/+=])", 0, 1),
    ("github_token", ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github" "_pat_"),
     r"(?<![A-Za-z0-9_])(?:gh[pousr]_[A-Za-z0-9]{36,255}|github[_]pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59})", 0, 0),
    ("gitlab_token", ("glpat-", "gloas-", "gldt-"), r"(?:glpat|gloas|gldt)-[A-Za-z0-9_-]{20,}", 0, 0),
    ("gitea_token", ("gitea", "authorization"),
     r"(?i)(?:gitea[\w.-]{0,20}(?:token|pat|secret)\W{1,6}|authorization\W{1,6}token\s+)"
     r"([0-9a-f]{40})(?![0-9a-f])", 0, 1),
    ("anthropic_key", ("sk-ant-",), r"sk-ant-[a-z0-9]{3,12}-[A-Za-z0-9_-]{40,}", 0, 0),
    ("openai_key", ("sk-",),
     r"(?<![A-Za-z0-9_-])sk-(?:(?:proj|svcacct|admin)-[A-Za-z0-9_-]{40,}|[A-Za-z0-9]{48}(?![A-Za-z0-9]))", 0, 0),
    ("stripe_key", ("k_live_",), r"(?<![A-Za-z0-9])(?:sk|rk)_live_[A-Za-z0-9]{16,}", 0, 0),
    ("slack_token", ("xox",), r"xox[baprs]-[A-Za-z0-9-]{10,}", 0, 0),
    ("jwt", ("eyj",), r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{16,}", 0, 0),
    # ASCII: a URL right behind a letter of another script starts at a word boundary too.
    ("url_credentials", ("://",),
     r"""(?i)\b(?:https?|postgres(?:ql)?|mysql|mssql|sqlserver|mongodb|rediss?|amqps?|ftp)(?:\+[a-z0-9_-]+)?://"""
     r"""[^\s/:@'"<>{}$]{0,128}:([^\s/@'"<>]{3,256})@([A-Za-z0-9.-]+)""", re.ASCII, 1),
    ("maven_password", ("<pass",), r"<(?:password|passphrase)>([^<]{4,})</", 0, 1),
    ("gradle_credential", ("passw", "token", "secret", "api"),
     r"(?i)^\s*[\w.-]*(?:password|passwd|token|secret|api[._-]?key)\s*[=:]\s*(\S{6,})", 0, 1),
    ("npm_auth", ("_auth", "_password"), r"(?i)(?:^|[\s:/])_(?:authToken|auth|password)\s*=\s*(\S{8,})", 0, 1),
))
HINTS = tuple({hint for _, hints, _, _ in RULES for hint in hints} | {"-----beg", "service_account"})

PEM_KEY = re.compile(r"-----BEG[I]N (?:[A-Z0-9]+ ){0,3}PRIV[A]TE KEY(?: BLOCK)?-----")
PEM_BLOCK = re.compile(r"-----BEG[I]N([^-]*)-----")
PEM_PUBLIC = frozenset((
    "CERTIFICATE", "X509 CERTIFICATE", "TRUSTED CERTIFICATE", "PUBLIC KEY", "RSA PUBLIC KEY", "EC PUBLIC KEY", "DSA PUBLIC KEY",
))
GCP_TYPE = re.compile(r'"type"\s*:\s*"service_account"')
GCP_KEY = re.compile(r'"private_key"\s*:\s*"(-----BEG[I]N[^"]*)')

# What a token begins with, whoever it belongs to.
TOKEN_PREFIX = re.compile(
    r"gh[pousr]_|github[_]pat_|sk-ant-|sk-(?:proj-|svcacct-|admin-)?|[sr]k_live_|xox[baprs]-|(?:glpat|gloas|gldt)-"
    r"|AK[I]A|AS[I]A"
)
# A real secret may hold any of these by chance, so they count only where a word begins.
PLACEHOLDER_START = re.compile(r"(?:\A|[^a-z0-9])(?:your[_-]|test_|redacted|dummy|changeme|placeholder|example|xxxx|00000000)")
PLACEHOLDER_END = re.compile(r"EXAMPLE(?:KEY)?\Z")
PLACEHOLDER_WORDS = frozenset(("password", "pass", "secret", "user", "token"))
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "example.com", "example.net", "example.org")

KEY_NAMES = frozenset(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_ecdsa_sk", "id_ed25519_sk"))
STORE_SUFFIXES = (".p12", ".pfx", ".jks", ".keystore", ".ppk", ".kdbx")
CREDENTIAL_NAMES = frozenset(("credentials.json", ".netrc", ".git-credentials", ".pypirc"))
ENV_SAMPLES = frozenset(("example", "sample", "template", "dist", "schema", "defaults"))
HARMLESS_DIRS = frozenset(("test", "tests", "testdata", "fixtures", "__fixtures__", "example", "examples", "docs"))


def _is_filler(body: str) -> bool:
    """Whether half of a value or more is made of the x or the 0 that somebody has put in its place."""
    return any(run in body and 2 * body.count(run[0]) >= len(body) for run in ("xxxx", "00000000"))


def _is_cut(low: str) -> bool:
    return low.startswith("...") or low.endswith("...") or ("..." in low and len(low.replace(".", "")) <= 12)


def is_placeholder(rule: str, value: str) -> bool:
    """Looks at the value only: a comment next to a real secret excuses nothing."""
    for candidate in (value, value.strip("'\"")):
        low, prefix = candidate.lower(), TOKEN_PREFIX.match(candidate)
        body = low[prefix.end():] if prefix else low
        if PLACEHOLDER_START.search(body) or PLACEHOLDER_END.search(candidate) or _is_filler(body) or _is_cut(low):
            return True
        if candidate.startswith(("$", "{", "<", "%")) or len(set(candidate)) <= 4:
            return True
        if rule in PASSWORD_RULES and low in PLACEHOLDER_WORDS:
            return True
    return False


def _is_placeholder_key(body: str) -> bool:
    low = body.lower()
    return len(set(body)) <= 4 or "example" in low or "redacted" in low


def _json_part(part: str):
    try:
        value = parse_json(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _is_real_jwt(value: str) -> bool:
    header, claims = (_json_part(part) for part in value.split(".")[:2])
    # The subject is that of the sample token in the documentation of JWT.
    return bool(header and header.get("alg")) and (claims is None or str(claims.get("sub", "")) != "1234567890")


def _is_local(host: str) -> bool:
    """This computer, or a name that RFC 2606 keeps for documentation."""
    host = host.lower().rstrip(".")
    ends = (".example", ".example.com", ".example.net", ".example.org", ".localhost", ".test", ".invalid")
    return host in LOCAL_HOSTS or host.endswith(ends)


def _one_line(text: str) -> str:
    return re.sub(r"\\[nr]|\s", "", text)


def _key_body(lines: list, index: int, start: int) -> str:
    """Base64 characters behind a header: the rest of its line and the next 3, up to the next dashes."""
    body = []
    for offset, text in enumerate(lines[index:index + 4]):
        part, dashes, _ = (text if offset else text[start:]).partition("-----")
        body.append(re.sub(r"[^A-Za-z0-9+/=]", "", _one_line(part)))
        if dashes:
            break
    return "".join(body)


def _by_rules(low: str, text: str, properties: bool):
    for rule, hints, pattern, group in RULES:
        if not any(hint in low for hint in hints) or (rule == "gradle_credential" and not properties):
            continue
        for match in pattern.finditer(text):
            value = match.group(group).strip()
            excused = is_placeholder(rule, value) or (rule == "jwt" and not _is_real_jwt(value))
            if not excused and not (rule == "url_credentials" and _is_local(match.group(2))):
                yield rule, value


def _google_keys(lines: list):
    if not any(GCP_TYPE.search(text) for text in lines):
        return
    for number, text in enumerate(lines, 1):
        for match in GCP_KEY.finditer(text):
            body = _one_line(re.sub(r"-----[^-]*(?:-----)?", "", match.group(1)))
            if not _is_placeholder_key(body) and not _is_placeholder_key(match.group(1)):
                yield number, match.group(1)


def scan_text(path: str, data: bytes) -> list:
    """The secrets in a file. Only a line feed separates lines, as in git."""
    text = data.decode("utf-8", "surrogateescape")
    low = text.lower()
    if not any(hint in low for hint in HINTS):
        return []
    lines, found = [line[:-1] if line.endswith("\r") else line for line in text.split("\n")], []
    properties = path.lower().endswith(".properties")
    for number, line in enumerate(lines, 1):
        small = line.lower()
        for match in PEM_KEY.finditer(line) if "-----beg" in small else ():
            body = _key_body(lines, number - 1, match.end())
            if len(body) >= 40 and not _is_placeholder_key(body):
                found.append(Hit("pem_private_key", path, number, body))
        if any(hint in small for hint in HINTS):
            found.extend(Hit(rule, path, number, value) for rule, value in _by_rules(small, line, properties))
    if "service_account" in low:
        found.extend(Hit("gcp_service_account", path, number, value) for number, value in _google_keys(lines))
    return found


def _is_sensitive(parts: list, data: bytes | None) -> bool:
    base = parts[-1].lower()
    if base in KEY_NAMES or base in CREDENTIAL_NAMES or base.endswith(STORE_SUFFIXES):
        return True
    if base == ".env" or (base.startswith(".env.") and base.rsplit(".", 1)[1] not in ENV_SAMPLES):
        return True
    if base.endswith(".pem"):
        labels = [label.strip() for label in PEM_BLOCK.findall((data or b"").decode("utf-8", "replace"))]
        return not labels or any(label not in PEM_PUBLIC for label in labels)
    return base == "credentials" and len(parts) >= 2 and parts[-2].lower() == ".aws"


def scan_name(path: str, data: bytes | None = None) -> list:
    """A file whose name says that it holds a secret, unless it lies among tests, examples or documents."""
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    if not parts or not _is_sensitive(parts, data) or HARMLESS_DIRS.intersection(part.lower() for part in parts[:-1]):
        return []
    return [Hit("sensitive_filename", path, 0, path)]


def allowlist() -> set:
    """The fingerprints that the user has let pass. A config directory of another place stands alone."""
    paths = [os.path.join(config_dir(), "leak-allowlist.txt")]
    if not os.environ.get("AHOO_SWARM_CONFIG_DIR"):
        paths.append(os.path.join(account_home(), ".gemini", "config", "leak-allowlist.txt"))
    allowed = set()
    for path in filter(os.path.isfile, paths):
        with open(path, encoding="utf-8", errors="replace") as handle:
            entries = (line.split("#", 1)[0].strip().lower() for line in handle)
            allowed.update(entry for entry in entries if re.match(r"[0-9a-f]{16}\Z", entry))
    return allowed


def scan(files: Iterable, names: Iterable = ()) -> list:
    """All hits that nobody has allowed in `files`, which are (path, bytes), and in the names of these and of others."""
    allowed, found, seen = allowlist(), [], set()
    for path, data in files:
        seen.add(path)
        found.extend(scan_text(path, data) + scan_name(path, data))
    for name in seen.union(names):
        # A token in the name of a directory leaves this computer as well.
        found.extend(hit._replace(line=0) for hit in scan_text(name, name.encode("utf-8", "surrogateescape")))
        found.extend(scan_name(name) if name not in seen else ())
    return sorted(hit for hit in set(found) if hit.fingerprint not in allowed)


def ere_match(patterns: Iterable, data: bytes) -> bool | None:
    """Whether a POSIX extended regular expression matches; None when one is not valid. Python reads [[:digit:]] otherwise."""
    env = {key: value for key, value in os.environ.items() if key != "GREP_OPTIONS"}
    grep = proc.find_binary("grep")
    if not grep:
        raise SwarmError("backend_missing", "there is no grep in an absolute entry of PATH")
    with tempfile.NamedTemporaryFile() as handle:
        handle.write(data)
        handle.flush()
        found = False
        for pattern in patterns:
            if "\0" in pattern:
                return None
            status = subprocess.call(
                [grep, "-aEiq", "--", pattern, handle.name], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, env=dict(env, LC_ALL="C"),
            )
            if status not in (0, 1):
                return None
            found = found or status == 0
        return found
