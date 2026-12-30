from __future__ import annotations
# Says whether a review could run here, and what is missing. Writes nothing, sends no code and shows no account.

import os
import platform
import stat
import sys
import tempfile

from ahoo_swarm import backends, base, config, forge, gitio, policy, repos
from ahoo_swarm.backends import claude as _claude, codex_app_server as _codex  # noqa: F401  (enter themselves as backends)
from ahoo_swarm.base import PLUGIN_DIR, SwarmError
from ahoo_swarm.receipts import Store, active_runs


class Report:
    """Facts by name, and the first thing that is in the way."""

    def __init__(self):
        self.facts: dict = {}
        self.problem: SwarmError | None = None

    def look(self, name: str, find) -> object:
        """Write down what `find` says, or why it cannot; None then."""
        try:
            value = find()
        except SwarmError as error:
            self.facts[name] = "%s: %s" % (error.code, error)
            self.problem = self.problem or error
            return None
        self.facts[name] = value
        return value


def _settings(report: Report) -> dict | None:
    found: list = []

    def look():
        found.append(config.load_user_config())
        claude = found[0]["claude"]
        return {key: value for key, value in claude.items() if value is not None}

    report.look("config", look)
    return found[0] if found else None


def _state() -> str:
    """Where the receipts go. A directory that is not there yet is made with the first receipt; one that is there has to be what
    base.private_dir wants, which would make it."""
    root = base.state_root()
    if not os.path.lexists(root):
        return "%s (not there yet)" % root
    info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise SwarmError("state_unwritable", "%s must be a directory of yours that nobody else can write, and no link" % root)
    if not os.access(root, os.W_OK | os.X_OK):
        raise SwarmError("state_unwritable", "%s cannot be written" % root)
    return root + (" (from AHOO_SWARM_STATE_DIR)" if "AHOO_SWARM_STATE_DIR" in os.environ else "")


def _repository(report: Report, cwd: str, settings: dict | None) -> tuple:
    """(repository, store), or Nones outside of one, or when nobody knows where the receipts are."""
    stores: list = []

    def receipts() -> str:
        stores.append(Store(name))
        ledger = stores[0].load()
        if ledger.corrupt:
            raise SwarmError("corrupt_receipt", "; ".join(ledger.corrupt))
        running = sum(1 for state in ledger.states.values() if state == "running")
        return "%d receipts, %d runs going on" % (len(ledger.receipts), running)

    repo = report.look("repository", lambda: gitio.open_repo(cwd))
    if not repo:
        return None, None
    found = report.look("repository", lambda: gitio.repo_id(repo, settings["host_aliases"] if settings else {}))
    if not found:
        return repo, None
    name, warning = found
    report.facts["repository"] = {"id": name, "root": repo.root, **({"warning": warning} if warning else {})}
    report.look("receipts", receipts)

    def gates():
        ref, tip = gitio.resolve_target(repo, None)
        found = repos.load(repo.root, tip, name)
        return {
            "target": ref, "gates": {gate_id: gate["required_for"] for gate_id, gate in found.gates.items()},
            "sources": {gate_id: "local" if gate_id in found.local else "repo" for gate_id in found.gates},
            "shadowed": list(found.shadowed), "gates_policy": found.policy,
        }

    report.look("target", gates)
    legacy = forge.legacy_push_gate_paths(repo)
    if legacy:
        report.facts["legacy_hook"] = "active ahoo-claude-swarm pre-push gate (%s); run migrate before ship" % ", ".join(legacy)
    return repo, stores[0] if stores else None


def _consent(settings: dict, repo, store, backend: str, destination: str, command: str) -> str:
    """Whether this repository may be sent there: "given", or what the user can do about it."""
    word = policy.consent_word(store.load().receipts, backend, destination)
    if config.is_allowed(settings, repo.trust_roots(), word, backend):
        return "given"
    return "not given for %s %s; %s" % (destination, "any more, the user has taken it back" if word == "revoked" else "yet", command)


def _claude_code(report: Report, settings: dict, repo, store, has_terminal: bool, live: bool) -> None:
    claude = settings["claude"]
    routing = report.look("routing", lambda: config.route(claude, os.environ, has_terminal))
    if not routing:
        return
    report.facts["routing"] = {"destination": routing.destination, "variables": sorted(routing.env)}

    if store:
        report.look("consent", lambda: _consent(settings, repo, store, "claude", routing.destination, "the user can give it with consent grant"))
    backend = backends.get("claude")
    with tempfile.TemporaryDirectory(prefix="ahoo-swarm-doctor-") as folder:
        probe = report.look("claude", lambda: backend.probe(claude, routing, folder))
        if not probe:
            return
        report.facts["claude"] = dict(probe.facts, version=probe.version)
        if live:
            report.facts["quota"] = _quota(backend, routing, folder)


def _codex(report: Report, settings: dict, repo, store, has_terminal: bool, live: bool) -> None:
    """Optional Codex review backend: reported for visibility, never fails doctor when absent, broken, or disabled."""
    codex = settings["codex"]
    if codex.get("configured") and not codex["enabled"]:
        report.facts["codex"] = {"available": False, "status": "disabled", "read_boundary": "machine"}
        return
    try:
        routing = config.route_for(settings, "codex", os.environ, has_terminal)
        backend = backends.get("codex")
        with tempfile.TemporaryDirectory(prefix="ahoo-swarm-doctor-codex-") as folder:
            probe = backend.probe(codex, routing, folder, strict=False)
            facts = dict(probe.facts, version=probe.version, destination=routing.destination)
            facts["available"] = bool(facts["login_compatible"] and facts["sandbox"] == "works")
            if store:
                facts["consent"] = _consent(settings, repo, store, "codex", routing.destination, "run consent grant --backend codex")
            if live and facts["available"]:
                try:
                    facts.update(backend.live_probe(routing, folder))
                except Exception:
                    facts["live"] = "unavailable"
            report.facts["codex"] = facts
    except (SwarmError, OSError) as error:
        label = "%s: %s" % (error.code, error) if isinstance(error, SwarmError) else str(error)
        report.facts["codex"] = {"available": False, "status": label, "read_boundary": "machine"}


def _quota(backend, routing, folder: str) -> object:
    """In percent. The protocol behind it is not documented, so a surprise says nothing about whether reviews work."""
    try:
        return backend.usage(routing, folder)
    except Exception:
        return "unavailable"


def examine(cwd: str, has_terminal: bool, live: bool) -> Report:
    report = Report()
    report.facts.update(plugin=base.cli_version(), python=platform.python_version() + " " + sys.executable)
    report.look("git", lambda: "%s %s" % (gitio.binary(), ".".join(map(str, gitio.version()))))
    report.look("state", _state)
    report.look("active_runs_all_repos", lambda: active_runs(base.state_root()))
    hook = os.path.join(PLUGIN_DIR, "hooks", "confirm-hook.py")
    report.facts["hook"] = "comes with the plugin" if os.path.isfile(hook) else "missing; waive and consent then need a terminal"
    settings = _settings(report)
    repo, store = _repository(report, cwd, settings)
    if settings:
        host, codex = settings["host"], settings["codex"]
        has_codex = bool(codex.get("configured") and codex.get("enabled"))
        off_note = "does not review (codex is enabled as second family)" if has_codex else "does not review, so nothing of high risk can be approved"
        report.facts["host"] = "%s reviews" % host["family"] if host["enabled"] else off_note
        _claude_code(report, settings, repo, store, has_terminal, live)
        _codex(report, settings, repo, store, has_terminal, live)
    return report


def render(report: Report) -> str:
    def shown(value) -> str:
        return ", ".join("%s %s" % (key, shown(one)) for key, one in value.items()) if isinstance(value, dict) else str(value)

    return "\n".join("%-11s %s" % (name + ":", shown(value)) for name, value in report.facts.items())
