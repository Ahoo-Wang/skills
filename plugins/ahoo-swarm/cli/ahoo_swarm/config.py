from __future__ import annotations
# What the user has set for this computer, what the target branch has set for a repository, and where code may be sent.

import os
import re
import stat
from typing import NamedTuple
from urllib.parse import urlsplit

from ahoo_swarm import schema
from ahoo_swarm.base import SwarmError, account_home, config_dir, parse_json, sha256

REPO_CONFIG = ".ahoo-swarm.json"
EXAMPLE = '{"schema_version":1,"backends":{"claude":{"mode":"signed-in","attended":true}}}'
CLAUDE = {
    "attended": False, "gateway_base_url": None, "cloud_provider": None, "model": None, "effort": None,
    "max_budget_usd": 30, "timeout_sec": 2700,
}
CODEX = {
    "enabled": True, "mode": "signed-in", "attended": False, "model": None, "effort": None, "timeout_sec": 2700,
    "trusted_repo_roots": [],
}
OPENAI_KEY = "OPENAI_API_KEY"
HOST = {"enabled": True, "family": "gemini"}
REVIEW = {"run_cap": 16, "view_max_files": 20000, "view_max_total_mb": 200}
GATE = {"required_for": "all", "timeout_sec": 1800}
IDLE_SECONDS = 900

KEY, TOKEN, BASE_URL = "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL"
HELPER = "apiKeyHelper"
SWITCH = "CLAUDE_CODE_USE_"
# What a provider needs, each time one of the names, and what else belongs to it.
CLOUDS = {
    "bedrock": ((("AWS_REGION", "AWS_DEFAULT_REGION"),), (
        "AWS_PROFILE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_BEARER_TOKEN_BEDROCK",
        "AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE", "AWS_ROLE_ARN", "AWS_WEB_IDENTITY_TOKEN_FILE",
    )),
    "vertex": ((("ANTHROPIC_VERTEX_PROJECT_ID",), ("CLOUD_ML_REGION",)), (
        "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_PROJECT", "CLOUDSDK_CONFIG",
    )),
    "foundry": ((("ANTHROPIC_FOUNDRY_BASE_URL", "ANTHROPIC_FOUNDRY_RESOURCE"),), (
        "ANTHROPIC_FOUNDRY_API_KEY", "AZURE_TENANT_ID", "AZURE_CLIENT_ID", "AZURE_CLIENT_SECRET", "AZURE_CONFIG_DIR",
    )),
}
# With these a request to the provider would go somewhere else.
CLOUD_DETOURS = ("ANTHROPIC_BEDROCK_BASE_URL", "ANTHROPIC_VERTEX_BASE_URL")
FOUNDRY_URL, FOUNDRY_NAME = "ANTHROPIC_FOUNDRY_BASE_URL", "ANTHROPIC_FOUNDRY_RESOURCE"
CI_MARKERS = (
    "CI", "GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "CIRCLECI", "JENKINS_URL", "TEAMCITY_VERSION", "TF_BUILD", "TRAVIS",
)


class RepoConfig(NamedTuple):
    oid: str | None
    gates: dict
    high_risk_paths: list
    require_architect_for: dict | None = None


class Routing(NamedTuple):
    destination: str
    env: dict  # what of the user's keys the child gets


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


def _host_of(url: str, name: str, code: str) -> str:
    """host[:port] of an https address in small letters. Nothing of an address that is refused is shown: it may hold a password."""
    try:
        parts = urlsplit(url)
        fits = parts.scheme == "https" and parts.hostname and parts.username is None and parts.password is None
        fits = fits and (parts.port is None or parts.port > 0)  # asking for a port that is no number raises
    except ValueError:
        fits = False
    if not fits:
        raise SwarmError(code, "%s has to be an https address with a host, and must hold no user and no password" % name)
    return parts.netloc.lower()


def _prefix_of(entry: str) -> str | None:
    """The directory whose repositories an entry like /work/** names, or None for an entry that names a single place."""
    if not entry.endswith("/**"):
        return None
    prefix, home = os.path.realpath(entry[:-3] or "/"), os.path.realpath(account_home())
    if os.path.commonpath((prefix, home)) == prefix:
        raise SwarmError("config_invalid", "trusted_repo_roots: %s is too wide, it takes in your whole home; name a directory that "
                         "holds repositories" % entry)
    return prefix


def load_user_config(needed: bool = True) -> dict:
    """The settings with every default filled in. Where nothing is sent anywhere, there may be none."""
    path = os.path.join(config_dir(), "config.json")
    data = _own_file(path)
    if data is None and needed:
        raise SwarmError("config_missing", "write %s first, for example: %s" % (path, EXAMPLE))
    given = _checked(data, "config.schema.json", "config_invalid", path) if data is not None else {}
    for entry in given.get("trusted_repo_roots", []):
        _prefix_of(entry)  # refuses one that is too wide now, and not first when something is to be sent
    claude = dict(CLAUDE, **given["backends"]["claude"]) if given else None
    raw_codex = given["backends"].get("codex") if given else None
    codex = {**CODEX, **({"attended": claude["attended"]} if claude else {}), **(raw_codex or {}), "configured": raw_codex is not None}
    if claude:
        for key, mode in (("gateway_base_url", "gateway"), ("cloud_provider", "cloud")):
            if (claude[key] is not None) != (claude["mode"] == mode):
                raise SwarmError("config_invalid", "%s: %s belongs to the mode %s, and only there" % (path, key, mode))
        if claude["mode"] == "gateway":
            _host_of(claude["gateway_base_url"], path + ": gateway_base_url", "config_invalid")
    return {
        "claude": claude, "codex": codex, "host": dict(HOST, **given.get("host", {})), "review": dict(REVIEW, **given.get("review", {})),
        "trusted_repo_roots": given.get("trusted_repo_roots", []), "host_aliases": given.get("host_aliases", {}),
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


def is_trusted(config: dict, *roots: str, backend: str = "claude") -> bool:
    """Whether the user has named one of these, which are a worktree and the repository that it belongs to. For Claude an entry like
    /work/** names all that lie below a directory. There the repository counts, and not where a worktree of it was put."""
    listed = (config.get("codex") or {}).get("trusted_repo_roots", []) if backend == "codex" else config["trusted_repo_roots"]
    if {os.path.realpath(path) for path in listed}.intersection(map(os.path.realpath, roots)):
        return True
    if backend != "claude":
        return False
    main = os.path.realpath(roots[-1])
    return any(prefix and os.path.commonpath((prefix, main)) == prefix for prefix in map(_prefix_of, listed))


def is_allowed(config: dict, roots: tuple, word: str | None, backend: str = "claude") -> bool:
    """Whether a repository may be sent somewhere, by the last `word` of the user on that place. Who has taken the consent back
    is not overruled by the settings: that holds until they give it again."""
    return word == "granted" or (word != "revoked" and is_trusted(config, *roots, backend=backend))


def check_consent(config: dict, roots: tuple, word: str | None, destination: str, backend: str = "claude") -> None:
    """Stop unless the user has named the repository in the settings, or has allowed to send it to this destination."""
    if not is_allowed(config, roots, word, backend):
        hint = "consent grant --backend codex" if backend == "codex" else "consent grant"
        said = "has taken back the consent" if word == "revoked" else "has not allowed"
        raise SwarmError("consent_required", "the user %s to send this repository to %s; that is the command %s" % (said, destination, hint))


def claude_dir(env) -> str:
    """Where Claude Code itself keeps what is its own. A path that is not absolute is another place for each directory that it runs in."""
    for name in ("CLAUDE_CONFIG_DIR", "HOME"):
        if env.get(name) and not os.path.isabs(env[name]):
            raise SwarmError("config_invalid", "%s has to be an absolute path, in which a ~ stands for nothing; set it to one, or unset it" % name)
    return env.get("CLAUDE_CONFIG_DIR") or os.path.join(env.get("HOME") or account_home(), ".claude")


def claude_settings(env) -> tuple:
    """(variables, whether there is a key helper) of the user's own Claude Code settings, which a review does not load."""
    try:
        with open(os.path.join(claude_dir(env), "settings.json"), "rb") as handle:
            value = parse_json(handle.read())
    except FileNotFoundError:
        return {}, False
    except (OSError, ValueError):
        raise SwarmError("routing_conflict", "the settings.json of Claude Code cannot be read, so nobody knows where it sends code")
    variables = value.get("env") if isinstance(value, dict) else None
    named = {key: str(entry) for key, entry in variables.items()} if isinstance(variables, dict) else {}
    return named, bool(isinstance(value, dict) and value.get(HELPER))


def _is_set(value) -> bool:
    return bool(value) and str(value).lower() not in ("0", "false", "no", "off")


def _conflicts(claude: dict, env: dict, helper: bool) -> list:
    """The names of what would send code elsewhere than the mode says. Never a value."""
    mode, own = claude["mode"], SWITCH + str(claude["cloud_provider"]).upper()
    refused = {
        "api": (TOKEN, BASE_URL, HELPER), "signed-in": (TOKEN, BASE_URL, HELPER, KEY),
        "gateway": (HELPER,), "cloud": (KEY, TOKEN, BASE_URL, HELPER, *CLOUD_DETOURS),
    }[mode]
    found = [name for name in refused if (helper if name == HELPER else env.get(name))]
    found += sorted(name for name in env if name.startswith(SWITCH) and name != own and _is_set(env[name]))
    if mode == "gateway" and (env.get(BASE_URL) or claude["gateway_base_url"]).rstrip("/") != claude["gateway_base_url"].rstrip("/"):
        found.append(BASE_URL)
    return found


def _label(name: str, known: str) -> str:
    """A name as receipts take it. Without the spelling that their pattern knows, a hash still tells two of them apart."""
    return name if re.match(known + r"\Z", name) else sha256(name.encode("utf-8", "surrogateescape"))[:16]


def _foundry(env: dict) -> str:
    """The server of a Foundry, or the name of its resource."""
    if env.get(FOUNDRY_URL):
        host = _host_of(env[FOUNDRY_URL], FOUNDRY_URL, "routing_conflict")
        # A host of one word is told from a resource of that name by its port.
        return _label(host if "." in host or ":" in host else host + ":443", r"[a-z0-9.:-]+")
    if env.get(FOUNDRY_NAME):
        return _label(env[FOUNDRY_NAME].lower(), r"[a-z0-9-]+")
    raise SwarmError("auth_required", "the mode cloud needs %s or %s" % (FOUNDRY_URL, FOUNDRY_NAME))


def destination(claude: dict, env) -> str:
    """Where a mode sends code. Consent is given for this, so another mode, server or resource asks again."""
    if claude["mode"] == "gateway":
        return "gateway:" + _label(_host_of(claude["gateway_base_url"], "gateway_base_url", "config_invalid"), r"[a-z0-9.:-]+")
    if claude["mode"] != "cloud":
        return "anthropic:" + claude["mode"]
    provider = claude["cloud_provider"]
    return "cloud:" + provider + (":" + _foundry({**env, **claude_settings(env)[0]}) if provider == "foundry" else "")


def _keys(claude: dict, env: dict) -> dict:
    """The variables of the mode, or SwarmError when one that it cannot do without is not there."""
    mode = claude["mode"]
    if mode == "signed-in":
        return {}
    if mode == "cloud":
        needed, more = CLOUDS[claude["cloud_provider"]]
        fixed = {SWITCH + claude["cloud_provider"].upper(): "1"}
    else:
        needed, more = (((KEY,),), ()) if mode == "api" else (((TOKEN, KEY),), ())
        fixed = {BASE_URL: claude["gateway_base_url"]} if mode == "gateway" else {}
    for names in needed:
        if not any(env.get(name) for name in names):
            raise SwarmError("auth_required", "the mode %s needs %s" % (mode, " or ".join(names)))
    wanted = [name for names in needed for name in names] + list(more)
    # Of an address and a resource only the address goes along, because the consent was given for that.
    left_out = FOUNDRY_NAME if env.get(FOUNDRY_URL) else None
    return dict(fixed, **{name: env[name] for name in wanted if env.get(name) and name != left_out})


def is_ci(env) -> bool:
    return any(_is_set(env.get(name)) for name in CI_MARKERS)


def route(claude: dict, env, has_terminal: bool) -> Routing:
    """Where this run sends code and with which keys. Refuses when anything around says otherwise, or claude_dir cannot tell where to look."""
    variables, helper = claude_settings(env)
    around = {**env, **variables}  # Claude Code itself puts its settings over the environment
    found = _conflicts(claude, around, helper)
    if found:
        raise SwarmError("routing_conflict", "the mode is %s, but the environment or the settings of Claude Code have %s"
                         % (claude["mode"], ", ".join(found)))
    if claude["mode"] == "signed-in":
        if is_ci(env):
            raise SwarmError("attended_required", "the mode signed-in is for a person, and never for CI; use the mode api")
        if not has_terminal and not claude["attended"]:
            raise SwarmError("attended_required", "nobody seems to be there; set attended to true when you watch these runs")
    return Routing(destination(claude, env), _keys(claude, around))


def destination_for(settings: dict, backend: str, env) -> str:
    if backend == "codex":
        return "openai:" + (settings.get("codex") or CODEX)["mode"]
    return destination(settings["claude"], env)


def route_for(settings: dict, backend: str, env, has_terminal: bool) -> Routing:
    if backend != "codex":
        return route(settings["claude"], env, has_terminal)
    codex = settings.get("codex") or CODEX
    if codex.get("configured") and not codex["enabled"]:
        raise SwarmError("independent_reviewer_unavailable", "the settings say that codex is disabled")
    if codex["mode"] == "signed-in":
        if is_ci(env):
            raise SwarmError("attended_required", "the mode signed-in is for a person, and never for CI; use the mode api")
        if not has_terminal and not codex["attended"]:
            raise SwarmError("attended_required", "nobody seems to be there; set attended to true when you watch these runs")
        return Routing("openai:signed-in", {})
    if not env.get(OPENAI_KEY):
        raise SwarmError("auth_required", "the codex mode api needs %s" % OPENAI_KEY)
    return Routing("openai:api", {OPENAI_KEY: env[OPENAI_KEY]})
