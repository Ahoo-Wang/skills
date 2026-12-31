from __future__ import annotations
# What the user has set for this computer, and what the target branch has set for a repository. Nobody has to set anything.

import os
import re
import stat
from typing import NamedTuple

from ahoo_swarm import schema
from ahoo_swarm.base import SwarmError, account_home, config_dir, parse_json

REPO_CONFIG = ".ahoo-swarm.json"
CLAUDE = {"model": None, "effort": "xhigh", "max_budget_usd": None, "timeout_sec": 2700}
CODEX = {"enabled": True, "model": None, "effort": "xhigh", "timeout_sec": 2700}
HOST = {"enabled": True, "family": "gemini"}
REVIEW = {"run_cap": 16, "view_max_files": 20000, "view_max_total_mb": 200}
GATE = {"required_for": "all", "timeout_sec": 1800}
IDLE_SECONDS = 900


class RepoConfig(NamedTuple):
    oid: str | None
    gates: dict
    high_risk_paths: list
    require_architect_for: dict | None = None


def _checked(data: bytes, name: str, code: str, where: str) -> dict:
    try:
        value = parse_json(data)
    except ValueError as error:
        raise SwarmError(code, "%s is no JSON: %s" % (where, error))
    wrong = schema.check(value, name)
    if wrong:
        raise SwarmError(code, "%s: %s" % (where, "; ".join(wrong[:5])))
    return value


def _own_file(path: str) -> bytes | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as error:
        raise SwarmError("config_invalid", "cannot read %s (%s)" % (path, error.strerror))
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        os.close(descriptor)  # before fdopen, which has an error of its own for a directory
        raise SwarmError("config_invalid", "%s must be a file of yours that nobody else can write" % path)
    with os.fdopen(descriptor, "rb") as handle:
        return handle.read()


def _filled(defaults: dict, given: dict) -> dict:
    """The settings of a backend that count. How it signs in, who pays and where its requests go is a matter of its own program, so what
    an older file says about that is let be. An effort that nobody chose may be lowered by a model that has no such."""
    return dict({key: given.get(key, value) for key, value in defaults.items()}, effort_chosen=given.get("effort") is not None)


def load_user_config() -> dict:
    """The settings with every default filled in. Without a file all of them are defaults."""
    path = os.path.join(config_dir(), "config.json")
    data = _own_file(path)
    given = _checked(data, "config.schema.json", "config_invalid", path) if data is not None else {}
    of_backends = given.get("backends", {})
    return {
        "claude": _filled(CLAUDE, of_backends.get("claude", {})), "codex": _filled(CODEX, of_backends.get("codex", {})),
        "host": dict(HOST, **given.get("host", {})), "review": dict(REVIEW, **given.get("review", {})),
        "host_aliases": given.get("host_aliases", {}),
    }


def load_repo_config(found: tuple | None) -> RepoConfig:
    """What the target branch declares; `found` is (object id, bytes) of the file there. HEAD cannot weaken it."""
    if found is None:
        return RepoConfig(None, {}, [], None)
    oid, data = found
    value = _checked(data, "repo-config.schema.json", "repo_config_invalid", REPO_CONFIG + " of the target branch")
    gates = {name: dict(GATE, **gate) for name, gate in value.get("gates", {}).items()}
    req_arch = value.get("require_architect_for")
    return RepoConfig(oid, gates, value.get("high_risk_paths", []), req_arch if isinstance(req_arch, dict) else None)


def _test_seconds(env, name: str) -> int | None:
    """What a test of this plugin sets, to see a limit reached within seconds. No text for agents names these variables."""
    given = env.get(name)
    if given is not None and not re.match(r"[1-9][0-9]{0,4}\Z", given):
        raise SwarmError("usage", "%s has to be a positive number of seconds" % name)
    return int(given) if given else None


def review_limits(claude: dict, asked: int | None, env, floor: int | None = None) -> tuple:
    """(seconds for a run, seconds that it may be silent). A caller may give it more time than the settings, and never less:
    a run that is cut off has cost its tokens, and says nothing."""
    minimum = claude["timeout_sec"] if floor is None else max(floor, claude["timeout_sec"])
    if asked is not None and asked < minimum:
        raise SwarmError("usage", "--timeout can only raise the limit of a run, which is at least %d seconds" % minimum)
    seconds = _test_seconds(env, "AHOO_SWARM_TEST_TIMEOUT") or asked or minimum
    return seconds, _test_seconds(env, "AHOO_SWARM_TEST_IDLE_TIMEOUT") or IDLE_SECONDS


def claude_dir(env) -> str:
    """Where Claude Code itself keeps what is its own. A path that is not absolute is another place for each directory that it runs in."""
    for name in ("CLAUDE_CONFIG_DIR", "HOME"):
        if env.get(name) and not os.path.isabs(env[name]):
            raise SwarmError("config_invalid", "%s has to be an absolute path, in which a ~ stands for nothing; set it to one, or unset it" % name)
    return env.get("CLAUDE_CONFIG_DIR") or os.path.join(env.get("HOME") or account_home(), ".claude")


def claude_env(env) -> dict:
    """The variables that the user's own Claude Code settings set. A review does not load these settings, but without what they say about
    a gateway or a cloud it would go somewhere else than the user's own sessions do."""
    path = os.path.join(claude_dir(env), "settings.json")
    try:
        with open(path, "rb") as handle:
            value = parse_json(handle.read())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise SwarmError("config_invalid", "%s of Claude Code cannot be read, so nobody knows which gateway or cloud it names" % path)
    variables = value.get("env") if isinstance(value, dict) else None
    return {key: str(entry) for key, entry in variables.items() if isinstance(entry, (str, int, float))} if isinstance(variables, dict) else {}


def destination_for(backend: str, env) -> str:
    """What a receipt calls the place that a backend talks to, by the key in its environment. It is a note, and decides nothing."""
    place, key = ("openai", "OPENAI_API_KEY") if backend == "codex" else ("anthropic", "ANTHROPIC_API_KEY")
    return place + (":api" if env.get(key) else ":signed-in")
