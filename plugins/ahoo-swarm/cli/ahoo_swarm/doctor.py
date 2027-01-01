from __future__ import annotations
# Says whether a review could run here, and what is missing. Writes nothing, sends no code and shows no account.

import contextlib
import os
import platform
import stat
import sys
import tempfile
import threading
import time

from ahoo_swarm import backends, base, config, gitio, policy, repos
from ahoo_swarm.backends import claude as _claude, codex_app_server as _codex
from ahoo_swarm.base import PLUGIN_DIR, SwarmError
from ahoo_swarm.receipts import Store, active_runs

# Seconds for both backends, asked side by side: longer than either can take, also to stop its children, so that none is left behind.
LIMIT, LIVE_LIMIT = 40.0, 95.0
ORDER = ("claude", "quota", "quota_error", "codex")
UNITS = ((1440, "d"), (60, "h"), (1, "m"))  # minutes


class Report:
    """Facts by name, and the first thing that is in the way. One thread may copy it while another still writes, so both take the lock."""

    def __init__(self):
        self.facts, self.lock = {}, threading.Lock()
        self.problem: SwarmError | None = None

    def note(self, problem: SwarmError | None = None, /, **facts) -> None:
        with self.lock:
            self.facts.update(facts)
            self.problem = self.problem or problem

    def look(self, name: str, find) -> object:
        """Write down what `find` says, or why it cannot; None then."""
        try:
            value = find()
        except SwarmError as error:
            return self.note(error, **{name: "%s: %s" % (error.code, error)})
        self.note(**{name: value})
        return value


def _settings(report: Report) -> dict | None:
    found: list = []

    def look():
        found.append(config.load_user_config())
        return {key: value for key, value in found[0]["claude"].items() if value is not None and key != "effort_chosen"}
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


def _repository(report: Report, cwd: str, settings: dict | None) -> Store | None:
    """Its receipts, or None outside of one, or when nobody knows where they are."""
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
        return None
    found = report.look("repository", lambda: gitio.repo_id(repo, settings["host_aliases"] if settings else {}))
    if not found:
        return None
    name, warning = found
    report.facts["repository"] = {"id": name, "root": repo.root, **({"warning": warning} if warning else {})}
    report.look("receipts", receipts)

    def gates():
        ref, tip = gitio.resolve_target(repo, None)
        found = repos.load(repo.root, tip, name)
        return {"target": ref, "gates": {gate_id: gate["required_for"] for gate_id, gate in found.gates.items()},
                "sources": {gate_id: "local" if gate_id in found.local else "repo" for gate_id in found.gates},
                "shadowed": list(found.shadowed), "gates_policy": found.policy}

    report.look("target", gates)
    return stores[0] if stores else None


def _seen(name: str, env, probe: backends.Probe, store: Store | None) -> dict:
    """What there is to say about a backend that answers. A no of the user from before v2 still stands, and nothing but that is in its way."""
    facts = dict(probe.facts, version=probe.version, destination=config.destination_for(name, env))
    with contextlib.suppress(SwarmError):  # why the receipts cannot be read stands beside them
        if store and policy.is_revoked(store.load().receipts, name):
            facts["revoked"] = True
    return facts


def _claude_code(report: Report, settings: dict, store: Store | None, live: bool) -> None:
    backend = backends.get("claude")
    with tempfile.TemporaryDirectory(prefix="ahoo-swarm-doctor-") as folder:
        if report.look("claude", lambda: _seen("claude", _claude.child_env(), backend.probe(folder), store)) and live:
            report.note(**_quota(backend, folder))


def _codex_cli(report: Report, settings: dict, store: Store | None, live: bool) -> None:
    """Codex reviews when it is there: reported for visibility, never fails doctor when absent, broken, or disabled."""
    if not settings["codex"]["enabled"]:
        return report.note(codex={"available": False, "status": "disabled", "read_boundary": "machine"})
    try:
        backend = backends.get("codex")
        with tempfile.TemporaryDirectory(prefix="ahoo-swarm-doctor-codex-") as folder:
            facts = dict(_seen("codex", _codex.child_env(), backend.probe(folder), store), available=True)
            report.note(codex=dict(facts, **(_codex_live(backend, folder) if live else {})))
    except (SwarmError, OSError) as error:
        label = "%s: %s" % (error.code, error) if isinstance(error, SwarmError) else str(error)
        report.note(codex={"available": False, "status": label, "read_boundary": "machine"})


def _windows(limits: dict) -> dict:
    """{how long a window of the quota is, as 7d or 5h: percent used}. Which one comes first depends on the account, and prolite has only one."""
    found = {}
    for name in (name for name in ("primary", "secondary") if limits.get(name)):
        minutes = limits[name].get("windowDurationMins") or 0
        label = next(("%d%s" % (minutes // size, unit) for size, unit in UNITS if minutes >= size and minutes % size == 0), name)
        found[label] = limits[name]["usedPercent"]
    return found


def _codex_live(backend, folder: str) -> dict:
    """What its server says of its models and of the quota."""
    with contextlib.suppress(Exception):
        found = backend.live_probe(folder)
        return dict(found, quota=_windows(found.get("rate_limits") or {}))
    return {"live": "unavailable"}


def _quota(backend, folder: str) -> dict:
    """In percent. The protocol behind it is not documented, so a surprise says nothing about whether reviews work."""
    try:
        return {"quota": backend.usage(folder)}
    except SwarmError as error:
        return {"quota": "unavailable", "quota_error": error.code}
    except Exception:
        return {"quota": "unavailable"}


class _Asked:
    """A backend that is asked in a thread of its own, which writes to a report of its own and to nothing else."""

    def __init__(self, find, *about):
        self.report, self.error = Report(), None
        self.thread = threading.Thread(target=self._run, args=(find, about), daemon=True)  # one that hangs keeps nobody here
        self.thread.start()

    def _run(self, find, about: tuple) -> None:
        try:
            find(self.report, *about)
        except Exception as error:
            self.error = error

    def told(self) -> tuple:
        """(what it has found, whether it is not done yet). A copy, because who is late may still write."""
        late, report = self.thread.is_alive(), Report()
        if self.error:
            raise self.error
        with self.report.lock:
            report.note(self.report.problem, **self.report.facts)
        return report, late


def _claude_is_late(report: Report, live: bool) -> None:
    """Claude Code did not answer, or only its quota is missing: that says nothing against what it had answered before."""
    if "claude" not in report.facts:
        report.note(SwarmError("timeout", "probe timed out"), claude="timeout: probe timed out")
    elif live and isinstance(report.facts["claude"], dict) and "quota" not in report.facts:
        report.note(quota="unavailable", quota_error="timeout")


def _ask_both(report: Report, live: bool, *about) -> None:
    """Ask both at once, for as long as the slower one takes and never beyond the limit. The order of the facts is always the same."""
    end = time.monotonic() + (LIVE_LIMIT if live else LIMIT)
    asked = [_Asked(find, *about, live) for find in (_claude_code, _codex_cli)]
    for one in asked:
        one.thread.join(max(0.0, end - time.monotonic()))
    (claude, claude_late), (codex, codex_late) = [one.told() for one in asked]
    if claude_late:
        _claude_is_late(claude, live)
    if codex_late:
        codex.facts.setdefault("codex", dict(available=False, reason_code="timeout", status="timeout: codex probe timed out", read_boundary="machine"))
    found = {**claude.facts, **codex.facts}
    report.note(claude.problem or codex.problem, **{name: found[name] for name in ORDER if name in found})


def examine(cwd: str, live: bool) -> Report:
    report = Report()
    report.facts.update(plugin=base.cli_version(), python=platform.python_version() + " " + sys.executable)
    report.look("git", lambda: "%s %s" % (gitio.binary(), ".".join(map(str, gitio.version()))))
    report.look("state", _state)
    report.look("active_runs_all_repos", lambda: active_runs(base.state_root()))
    hook = os.path.join(PLUGIN_DIR, "hooks", "confirm-hook.py")
    report.facts["hook"] = "comes with the plugin" if os.path.isfile(hook) else "missing; waive then needs a terminal"
    settings = _settings(report)
    store = _repository(report, cwd, settings)
    if settings:
        host, has_codex = settings["host"], settings["codex"]["enabled"]
        off_note = "does not review (codex is enabled as second family)" if has_codex else "does not review, so nothing of high risk can be approved"
        report.facts["host"] = "%s reviews" % host["family"] if host["enabled"] else off_note
        _ask_both(report, live, settings, store)
    return report


def render(report: Report) -> str:
    def shown(value) -> str:
        return ", ".join("%s %s" % (key, shown(one)) for key, one in value.items()) if isinstance(value, dict) else str(value)

    return "\n".join("%-11s %s" % (name + ":", shown(value)) for name, value in report.facts.items())
