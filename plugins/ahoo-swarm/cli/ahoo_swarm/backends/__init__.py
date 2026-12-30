from __future__ import annotations
# What a backend has to offer, and what goes in and out of it. A backend enters itself here.

from dataclasses import dataclass, field
from typing import Protocol

from ahoo_swarm.base import SwarmError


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
    exact_model: bool = False  # the name of the model is the user's own, and no alias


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

    def probe(self, settings: dict, routing, tmpdir: str) -> Probe: ...

    def launch(self, request: RunRequest, settings: dict, routing) -> LaunchSpec: ...

    def read(self, lines, view: ViewIndex, request: RunRequest) -> ReadResult: ...


_backends: dict = {}


def register(backend) -> None:
    _backends[backend.name] = backend


def get(name: str) -> Backend:
    if name not in _backends:
        raise SwarmError("usage", "there is no backend %s; known: %s" % (name, ", ".join(sorted(_backends))))
    return _backends[name]


def coverage_of(changed: tuple, is_read) -> dict:
    """Which changed files were read whole. `is_read` answers for one ViewChange that can be read at all."""
    readable = [change for change in changed if change.reason is None]
    unread = [change.path for change in readable if not is_read(change)]
    return {
        "changed": len(changed), "covered": len(readable) - len(unread), "unread": unread,
        "not_checkable": [{"path": change.path, "reason": change.reason} for change in changed if change.reason],
    }
