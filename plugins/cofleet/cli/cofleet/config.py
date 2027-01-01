from __future__ import annotations
# What the user has set for this computer, and what the target branch has set for a repository. Nobody has to set anything.

import os
import re
import stat
from typing import NamedTuple
from urllib.parse import urlsplit

from cofleet import schema
from cofleet.base import SwarmError, account_home, config_dir, parse_json

REPO_CONFIG = ".cofleet.json"
CLAUDE = {"model": None, "effort": "xhigh", "max_budget_usd": None, "timeout_sec": 2700}
CODEX = {"enabled": True, "model": None, "effort": "xhigh", "timeout_sec": 2700}
HOST = {"enabled": True, "family": "gemini"}
REVIEW = {"run_cap": 16, "view_max_files": 20000, "view_max_total_mb": 200}
GATE_USER = {"max_concurrent": 3}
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


def _dangling_link(path: str) -> str | None:
    """First component of `path` that exists as a symlink whose target is missing, or None."""
    cur = os.path.abspath(path)
    while True:
        if os.path.lexists(cur) and not os.path.exists(cur):
            return cur
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def _own_file(path: str) -> bytes | None:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        broken = _dangling_link(path)
        if broken:
            raise SwarmError("config_invalid", "cannot read %s (broken symlink at %s)" % (path, broken))
        return None
    except OSError as error:
        raise SwarmError("config_invalid", "cannot read %s (%s)" % (path, error.strerror))
    info = os.fstat(descriptor)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        os.close(descriptor)  # before fdopen, which has an error of its own for a directory
        raise SwarmError("config_invalid", "%s must be a file of yours that nobody else can write" % path)
    try:
        with os.fdopen(descriptor, "rb") as handle:
            return handle.read()
    except OSError as error:
        raise SwarmError("config_invalid", "cannot read %s (%s)" % (path, error.strerror))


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
        "gate": dict(GATE_USER, **given.get("gate", {})), "host_aliases": given.get("host_aliases", {}),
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
    seconds = _test_seconds(env, "COFLEET_TEST_TIMEOUT") or asked or minimum
    return seconds, _test_seconds(env, "COFLEET_TEST_IDLE_TIMEOUT") or IDLE_SECONDS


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


def _host_label(raw: str | None) -> str | None:
    """Safe host[:port] from a URL (without credentials), sanitized for the frozen receipt destination pattern."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = urlsplit(raw.strip())
        host, port = (parsed.hostname or "").lower(), parsed.port
    except ValueError:
        return "unknown"
    if not host:
        return "unknown"
    label = "%s:%d" % (host, port) if port else host
    return re.sub(r"[^a-z0-9.:-]+", "-", label).strip("-") or "unknown"


def _is_on(env, key: str) -> bool: return str(env.get(key, "")).strip().lower() in ("1", "true", "yes", "on")


def destination_for(backend: str, env) -> str:
    """Observational v1 receipt destination label from the child environment; never blocks or leaks credentials."""
    if backend == "codex":
        host = _host_label(env.get("OPENAI_BASE_URL"))
        if host and host.split(":")[0] not in ("api.openai.com", "chatgpt.com"):
            return "gateway:" + host
        return "openai:api" if env.get("OPENAI_API_KEY") else "openai:signed-in"
    for key, label in (("CLAUDE_CODE_USE_BEDROCK", "cloud:bedrock"), ("CLAUDE_CODE_USE_VERTEX", "cloud:vertex")):
        if _is_on(env, key):
            return label
    if _is_on(env, "CLAUDE_CODE_USE_FOUNDRY"):
        res = str(env.get("ANTHROPIC_FOUNDRY_RESOURCE", "")).strip().lower()
        tag = res if re.match(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z", res) else _host_label(res if "://" in res else env.get("ANTHROPIC_FOUNDRY_BASE_URL"))
        return ("cloud:foundry:" + tag) if tag and tag != "unknown" else "cloud:foundry"
    host = _host_label(env.get("ANTHROPIC_BASE_URL"))
    if host and host.split(":")[0] != "api.anthropic.com":
        return "gateway:" + host
    return "anthropic:api" if env.get("ANTHROPIC_API_KEY") else "anthropic:signed-in"
