from __future__ import annotations
# What a backend has to offer, and what goes in and out of it. A backend enters itself here.

import os
from dataclasses import dataclass, field
from typing import Protocol

from cofleet import proc
from cofleet.base import SwarmError

# What every program needs of the environment. A backend adds what begins like the names of its own service.
PASSED = frozenset((
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "TERM", "TMPDIR", "TZ", "LANG", "LANGUAGE", "CLAUDE_CONFIG_DIR",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "no_proxy", "all_proxy",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
))
FORGES = ("GH_", "GITHUB_", "GITEA_", "GITLAB_", "FORGEJO_")  # whose tokens no model process gets, wherever they come from


@dataclass(frozen=True)
class ViewChange:
    """A changed file as index.json shows it. Lines are counted, so that what was read can be compared."""

    path: str
    status: str
    patch: str | None
    patch_lines: int
    head_lines: int | None  # None when the file is not in files/
    base_lines: int | None
    reason: str | None  # why nobody can check it in the snapshot
    mode_changed: bool = False  # also of an executable that came or went; the patch alone shows it: nothing in the snapshot is one
    material: bool = True  # whether an approval that could not check it says nothing about it


@dataclass(frozen=True)
class ViewIndex:
    root: str  # a real path
    token: str
    changed: tuple
    inputs: tuple = ()  # names below inputs/
    prior_uids: tuple = ()


@dataclass(frozen=True)
class Probe:
    version: str
    facts: dict = field(default_factory=dict)


@dataclass(frozen=True)
class RunRequest:
    prompt: str
    view: str
    report_schema: dict
    model: str | None
    effort: str | None
    max_usd: float | None
    effort_chosen: bool = True  # somebody has asked for this effort, so another one is not what they asked for


@dataclass(frozen=True)
class LaunchSpec:
    argv: list
    env: dict
    cwd: str
    stdin: bytes


@dataclass
class ReadResult:
    """What a stream shows. `problems` are (code, text), the one that decides first; without any the report counts."""

    report: dict | None = None
    problems: list = field(default_factory=list)
    model: str | None = None
    effort: str | None = None
    reads: list = field(default_factory=list)
    coverage: dict = field(default_factory=dict)
    cost_usd: float | None = None
    usage: dict | None = None  # tokens and turns as the receipt has them; None when the stream names none


class Backend(Protocol):
    name: str
    family: str
    roles: tuple
    read_evidence: str
    read_boundary: str

    def probe(self, tmpdir: str) -> Probe: ...

    def launch(self, request: RunRequest) -> LaunchSpec: ...

    def read(self, lines, view: ViewIndex, request: RunRequest) -> ReadResult: ...


_backends: dict = {}


def register(backend) -> None:
    _backends[backend.name] = backend


def get(name: str) -> Backend:
    if name not in _backends:
        raise SwarmError("usage", "there is no backend %s; known: %s" % (name, ", ".join(sorted(_backends))))
    return _backends[name]


def child_env(prefixes: tuple, own: dict | None = None) -> dict:
    """What a model process gets to see: what every program needs, what begins like one of these, and on top `own`, which the settings of
    its program name. Never a mark of the session that started us, and never a token of a forge."""
    env = {key: value for key, value in os.environ.items() if key in PASSED or key.startswith(("LC_", *prefixes))}
    return {key: value for key, value in proc.scrub({**env, **(own or {})}).items() if not key.startswith(FORGES)}


def report_form(full: dict) -> dict:  # a copy: the loaded schema is shared, and judges the report once the CLI has put the token in
    own = {"properties": {k: v for k, v in full["properties"].items() if k != "view_token"}, "required": [k for k in full["required"] if k != "view_token"]}
    return {key: own.get(key, value) for key, value in full.items() if key != "$schema"}


def is_readable(change: ViewChange) -> bool:
    """Whether the snapshot shows a change. One with long lines that hold nobody up still has its patch, and has to be read."""
    return change.reason is None or (not change.material and change.patch is not None)


def coverage_of(changed: tuple, is_read) -> dict:
    """Which changed files were read whole. `is_read` answers for one ViewChange that can be read at all. What cannot be, and is not
    material either, as a picture that is one, is neither unread nor a gap."""
    readable = [change for change in changed if is_readable(change)]
    unread = [change.path for change in readable if not is_read(change)]
    return {
        "changed": len(changed), "covered": len(readable) - len(unread), "unread": unread,
        "not_checkable": [{"path": change.path, "reason": change.reason} for change in changed if change.reason and change.material],
    }
