from __future__ import annotations
# Full per-commit and PR leak scanner: scans every commit in base..HEAD (including merges via --cc), commit metadata,
# branch name, PR title and PR body for secrets, AI attribution, and private denylist rules (POSIX ERE via grep -aEiq).

import os
import re
import sys
from dataclasses import dataclass, field

from ahoo_swarm import base, gitio, leak
from ahoo_swarm.base import SwarmError, account_home, config_dir

MAX_BODY = 1024 * 1024
# Written in fragments so this file never matches itself.
ATTRIBUTION_ERE = (
    "(Co-Authored-" "By:.*(Clau" "de|Anthro" "pic|Gem" "ini|Antigrav" "ity|Open" "AI|Copi" "lot)"
    "|Generated " "(with|by).*(Clau" "de|Gem" "ini|Antigrav" "ity)"
    "|noreply@anthro" "pic\\.com)"
)
PIN = (
    "-c", "core.quotePath=false", "-c", "diff.relative=false", "-c", "diff.suppressBlankEmpty=false",
    "-c", "diff.submodule=short", "-c", "log.showRoot=true", "-c", "log.showSignature=false",
)
COMMIT_LINE = re.compile(rb"===LEAK_COMMIT=== ([0-9a-f]{40,64})\r?\n?\Z")
HUNK_LINE = re.compile(rb"^(@{2,}) ((?:-\d+(?:,\d+)? )+)\+(\d+)(?:,(\d+))? \1")
ESCAPE = re.compile(rb'\\([abtnvfr"\\]|[0-7]{3})')
ESCAPED = {b"a": b"\a", b"b": b"\b", b"t": b"\t", b"n": b"\n", b"v": b"\v", b"f": b"\f", b"r": b"\r"}


@dataclass
class Stream:
    commit: str | None
    path: str
    is_file: bool
    lines: list = field(default_factory=list)


@dataclass
class ScanReport:
    ok: bool
    findings: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    denylist_matched: bool = False
    commits_scanned: int = 0


def _lines_of(raw: bytes) -> list:
    rows = raw.split(b"\n")
    if rows and not rows[-1]:
        rows.pop()
    return [row[:-1] if row.endswith(b"\r") else row for row in rows]


def _unquote(raw: bytes) -> bytes:
    if len(raw) < 2 or raw[:1] != b'"' or raw[-1:] != b'"':
        return raw

    def plain(match):
        code = match.group(1)
        return bytes([int(code, 8) & 255]) if len(code) == 3 else ESCAPED.get(code, code)

    return ESCAPE.sub(plain, raw[1:-1])


def _header_path(raw: bytes) -> bytes:
    raw = raw.rstrip(b"\r\n")
    return _unquote(raw[:-1] if raw.endswith(b"\t") else raw)


def _check_shallow_range(repo: gitio.Repo, span: str) -> None:
    """Fail closed if a shallow history boundary truncates any commit inside the scanned range."""
    shallow_oids = set()
    for folder in {repo.common_dir, repo.git_dir}:
        path = os.path.join(folder, "shallow")
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            with open(path, "rb") as handle:
                shallow_oids.update(line.decode("ascii", "replace").strip() for line in handle if line.strip())
    if not shallow_oids:
        return
    revs = gitio.git(repo.root, "rev-list", span, "--").decode("ascii", "replace").splitlines()
    if shallow_oids.intersection(revs):
        raise SwarmError("repo_shallow", "shallow_history_boundary: scanned range %s reaches a shallow commit" % span)


def _start_hunk(raw_line: bytes) -> tuple:
    match = HUNK_LINE.match(raw_line)
    if not match:
        raise SwarmError("internal", "cannot parse git patch hunk header")
    parents = len(match.group(1)) - 1
    old_rem = [int(part.partition(b",")[2] or b"1") for part in match.group(2).split()]
    if len(old_rem) != parents:
        raise SwarmError("internal", "cannot parse git patch hunk header")
    new_line = int(match.group(3))
    new_rem = 1 if match.group(4) is None else int(match.group(4))
    return parents, old_rem, new_line, new_rem


def _parse_header(raw_line: bytes, commit: str | None, path: str | None) -> tuple:
    if raw_line.startswith(b"===LEAK_COMMIT=== "):
        match = COMMIT_LINE.match(raw_line)
        if not match:
            raise SwarmError("internal", "cannot parse git patch commit line")
        return match.group(1).decode("ascii"), None
    if raw_line.startswith((b"diff --cc ", b"diff --combined ")):
        return commit, gitio.text(_header_path(raw_line.split(b" ", 2)[2]))
    if raw_line.startswith(b"diff --git "):
        return commit, None
    if raw_line.startswith(b"+++ "):
        name = _header_path(raw_line[4:])
        return commit, gitio.text(name[2:]) if name.startswith(b"b/") else None
    return commit, path


def _apply_hunk_line(raw_line: bytes, parents: int, old_rem: list, new_rem: int, new_line: int,
                     commit: str | None, path: str | None, streams: dict, added: bytearray) -> tuple:
    if len(raw_line.rstrip(b"\n")) < parents:
        raw_line = raw_line.rstrip(b"\n").ljust(parents) + b"\n"
    markers, content = raw_line[:parents], raw_line[parents:]
    if markers.strip(b" +-"):
        raise SwarmError("internal", "cannot parse git patch hunk line")
    gone = b"-" in markers
    consumed = b"-" if gone else b" "
    old_rem = [rem - (markers[idx:idx + 1] == consumed) for idx, rem in enumerate(old_rem)]
    if not gone:
        new_rem -= 1
        if b"+" in markers:
            added.extend(content)
            stream = streams.setdefault((commit, path), Stream(commit, "<unknown-path>" if path is None else path, True))
            stream.lines.append((new_line, gitio.text(_lines_of(content)[0] if content else b"")))
        new_line += 1
    return old_rem, new_rem, new_line


def _hunk_ended(raw_line: bytes, parents: int, new_rem: int) -> bool:
    if new_rem > 0 or raw_line.startswith(b"\\ "):
        return False
    markers = raw_line[:parents]
    return b"-" not in markers or bool(markers.strip(b" -"))


def _lf_lines(raw: bytes):
    """Split strictly on LF (0x0A), never bare CR, matching git and leak.scan_text."""
    pos, end = 0, len(raw)
    while pos < end:
        nl = raw.find(b"\n", pos)
        if nl == -1:
            yield raw[pos:]
            return
        yield raw[pos:nl + 1]
        pos = nl + 1


def _parse_patch(patch: bytes) -> tuple:
    """Hunk-counted parser returning ({(commit, path): Stream}, added_bytes)."""
    streams, added, commit, path = {}, bytearray(), None, None
    in_hunk, parents, old_rem, new_rem, new_line = False, 1, [], 0, 0
    for raw_line in _lf_lines(patch):
        if in_hunk and _hunk_ended(raw_line, parents, new_rem):
            in_hunk = False
        if not in_hunk:
            if raw_line.startswith(b"@@"):
                parents, old_rem, new_line, new_rem = _start_hunk(raw_line)
                in_hunk = new_rem > 0 or any(rem > 0 for rem in old_rem)
            else:
                commit, path = _parse_header(raw_line, commit, path)
            continue
        if raw_line.startswith(b"\\ "):
            continue
        old_rem, new_rem, new_line = _apply_hunk_line(raw_line, parents, old_rem, new_rem, new_line, commit, path, streams, added)
        in_hunk = new_rem > 0 or any(rem > 0 for rem in old_rem)
    if in_hunk and new_rem > 0:
        raise SwarmError("internal", "git patch ended inside a hunk")
    return streams, bytes(added)


def _parse_commits(raw: bytes) -> list:
    commits = []
    for row in _lines_of(raw):
        match = re.match(rb"\x1e([0-9a-f]{40,64})\Z", row)
        if match:
            commits.append((match.group(1).decode("ascii"), []))
        elif commits:
            commits[-1][1].append(row)
        else:
            raise SwarmError("internal", "cannot parse commit metadata")
    return commits


def _parse_added_names(raw: bytes) -> list:
    files, commit, first = [], None, False
    for token in raw.split(b"\0"):
        match = re.match(rb"\n?\x1e([0-9a-f]{40,64})(?:\n|\Z)", token)
        if match:
            commit, token, first = match.group(1).decode("ascii"), token[match.end():], True
        if first and token.startswith(b"\n"):
            token = token[1:]
        if not token:
            continue
        first = False
        if commit is None:
            raise SwarmError("internal", "cannot parse added file names")
        files.append((commit, gitio.text(token)))
    return files


def _build_metadata_streams(commits: list, paths_raw: bytes, branch: str, title: str,
                            body: bytes | None, labels: tuple = ()) -> tuple:
    streams = []

    def add(commit: str | None, label: str, rows: list) -> None:
        streams.append(Stream(commit, label, False, [(idx, gitio.text(row)) for idx, row in enumerate(rows, 1)]))

    if branch:
        add(None, "<branch-name>", _lines_of(os.fsencode(branch)))
    if title:
        add(None, "<pr-title>", _lines_of(os.fsencode(title)))
    if labels:
        add(None, "<pr-labels>", [os.fsencode(label) for label in labels])
    for commit, rows in commits:
        add(commit, "<commit-identity>", rows[:4])
        add(commit, "<commit-message>", rows[4:])
    paths = list(dict.fromkeys(_unquote(row) for row in _lines_of(paths_raw) if row))
    if paths:
        add(None, "<changed-paths>", paths)
    if body is not None:
        add(None, "<pr-body>", _lines_of(body))
    meta = b"".join((line + "\n").encode("utf-8", "surrogateescape") for stream in streams for _, line in stream.lines)
    return streams, meta


def denylist_paths() -> list:
    """Paths for private-denylist.txt; AHOO_SWARM_CONFIG_DIR stands alone in tests."""
    paths = [os.path.join(config_dir(), "private-denylist.txt")]
    if not os.environ.get("AHOO_SWARM_CONFIG_DIR"):
        paths.append(os.path.join(account_home(), ".gemini", "config", "private-denylist.txt"))
    return [path for path in dict.fromkeys(paths) if os.path.isfile(path)]


def _check_denylist(data: bytes) -> tuple:
    """(findings, warnings, matched) using POSIX ERE via leak.ere_match (never echoing patterns)."""
    paths = denylist_paths()
    if not paths:
        return [], ["no private denylist (~/.gemini/config/private-denylist.txt); only built-in detectors apply"], False
    findings, matched = [], False
    for path in paths:
        with open(path, "rb") as handle:
            rows = _lines_of(handle.read())
        for line_no, raw in enumerate(rows, 1):
            if not raw or raw.startswith(b"#"):
                continue
            pattern = raw.decode("utf-8", "surrogateescape")
            found = leak.ere_match([pattern], data)
            if found is None:
                findings.append("invalid regex in private-denylist entry #%d" % line_no)
            elif found:
                findings.append("matched private-denylist entry #%d (rewrite history; do not add a cleanup commit)" % line_no)
                matched = True
    return findings, [], matched


def _is_private_pem(stream: Stream | None) -> bool:
    if not stream:
        return True
    labels = [m.group(1).strip() for _, text in stream.lines for m in leak.PEM_BLOCK.finditer(text)]
    return not labels or any(label not in leak.PEM_PUBLIC for label in labels)


def _is_sensitive_filename(path: str, stream: Stream | None) -> bool:
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    if not parts:
        return False
    name = parts[-1].lower()
    if name in leak.KEY_NAMES or name in leak.CREDENTIAL_NAMES or name.endswith(leak.STORE_SUFFIXES):
        return True
    if name == "credentials" and len(parts) >= 2 and parts[-2].lower() == ".aws":
        return True
    if name == ".env" or (name.startswith(".env.") and name.rsplit(".", 1)[1] not in leak.ENV_SAMPLES):
        return True
    return name.endswith(".pem") and _is_private_pem(stream)


def _scan_stream_secrets(stream: Stream) -> list:
    if not stream.lines:
        return []
    blob = "\n".join(text for _, text in stream.lines).encode("utf-8", "surrogateescape")
    hits = leak.scan_text(stream.path, blob)
    found = []
    for hit in hits:
        real_line = stream.lines[hit.line - 1][0] if 1 <= hit.line <= len(stream.lines) else hit.line
        found.append((hit.rule, stream.commit, stream.path, real_line, hit.value))
    return found


def _format_place(commit: str | None, path: str, line_no: int, redact: bool) -> str:
    shown = "<redacted>" if redact else base.printable(path)
    return "%s %s:%d" % (commit[:7] if commit else "meta", shown, line_no)


def _format_secret_hits(raw_hits: list, added_names: list, file_streams: dict, denylist_matched: bool) -> tuple:
    findings, warnings, notes = [], [], []
    secrets = {item[4] for item in raw_hits}

    def place(commit, path, line_no):
        return _format_place(commit, path, line_no, denylist_matched or any(sec in path for sec in secrets))

    for commit, path in added_names:
        if not _is_sensitive_filename(path, file_streams.get((commit, path))):
            continue
        parts = [part.lower() for part in path.replace("\\", "/").split("/") if part]
        if leak.HARMLESS_DIRS.intersection(parts[:-1]):
            warnings.append("sensitive_filename %s (test, example or docs path; not a failure)" % place(commit, path, 0))
        else:
            raw_hits.append(("sensitive_filename", commit, path, 0, path))

    allowed = leak.allowlist()
    for rule, commit, path, line_no, value in dict.fromkeys(raw_hits):
        hit = leak.Hit(rule, path, line_no, value)
        where = place(commit, path, line_no)
        if hit.fingerprint in allowed:
            notes.append("allowlisted %s %s fingerprint=%s" % (rule, where, hit.fingerprint))
        else:
            start = "" if rule in leak.PASSWORD_RULES else value[:4]
            findings.append("%s %s value=%s...(%d) fingerprint=%s" % (rule, where, start, len(value), hit.fingerprint))
    return findings, warnings, notes


def read_body(body: str | None, body_file: str | None) -> bytes | None:
    """The PR body from its text, from a file or from stdin ("-"), or None when nobody gives one. What is scanned is what is sent."""
    if body is not None and body_file is not None:
        raise SwarmError("usage", "pass only one of --body and --body-file")
    if body is not None or body_file is None:
        data = None if body is None else os.fsencode(body)
    elif body_file == "-":
        if sys.stdin is None or sys.stdin.isatty():
            raise SwarmError("usage", "--body-file - reads the PR body from stdin, so something has to be piped into it")
        data = sys.stdin.buffer.read(MAX_BODY + 1)
        if not data.strip():
            raise SwarmError("usage", "--body-file - found nothing on stdin")
    elif os.path.isfile(body_file):
        with open(body_file, "rb") as handle:
            data = handle.read(MAX_BODY + 1)
    else:
        raise SwarmError("usage", "PR body file not found: %s" % body_file)
    if data is not None and len(data) > MAX_BODY:
        raise SwarmError("usage", "a PR body has at most 1 MB")
    return data


def scan_range(repo: gitio.Repo, base_rev: str, head_rev: str, *, branch: str = "", title: str = "",
               body_file: str | None = None, body_bytes: bytes | None = None, labels: tuple = ()) -> ScanReport:
    """Scan every commit in base_rev..head_rev plus branch, PR title, labels and PR body."""
    body_bytes = read_body(None, body_file) if body_bytes is None else body_bytes
    span = "%s..%s" % (base_rev, head_rev)
    _check_shallow_range(repo, span)
    patch = gitio.git(repo.root, *PIN, "log", "--no-color", "--no-ext-diff", "--no-textconv", "--text", "-p", "--cc",
                      "--find-renames", "--src-prefix=a/", "--dst-prefix=b/", "--format====LEAK_COMMIT=== %H", span, "--")
    commits_raw = gitio.git(repo.root, *PIN, "log", "--no-color", "--format=%x1e%H%n%an%n%ae%n%cn%n%ce%n%B", span, "--")
    paths_raw = gitio.git(repo.root, *PIN, "log", "--no-color", "--name-only", "--no-renames", "--cc", "--format=", span, "--")
    names_raw = gitio.git(repo.root, *PIN, "log", "--no-color", "--diff-filter=ACR", "--name-only", "-z",
                          "--find-renames", "--cc", "--format=%x1e%H", span, "--")
    file_streams, added_bytes = _parse_patch(patch)
    commits = _parse_commits(commits_raw)
    meta_streams, meta_bytes = _build_metadata_streams(commits, paths_raw, branch, title, body_bytes, labels)
    combined = meta_bytes + added_bytes
    findings, warnings, denylist_matched = _check_denylist(combined)
    attr = leak.ere_match([ATTRIBUTION_ERE], combined)
    if attr is None:
        raise SwarmError("internal", "attribution regex evaluation failed")
    if attr:
        findings.append("AI/tool attribution pattern detected in commits, added lines, paths, or PR metadata")
    raw_hits = [item for stream in (*meta_streams, *file_streams.values()) for item in _scan_stream_secrets(stream)]
    sec_findings, sec_warnings, notes = _format_secret_hits(raw_hits, _parse_added_names(names_raw), file_streams, denylist_matched)
    findings.extend(sec_findings)
    warnings.extend(sec_warnings)
    return ScanReport(ok=not findings, findings=findings, warnings=warnings, notes=notes,
                      denylist_matched=denylist_matched, commits_scanned=len(commits))
