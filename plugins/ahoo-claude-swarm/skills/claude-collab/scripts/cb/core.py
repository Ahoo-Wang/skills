"""What every other module of cb/ builds on: constants, the paths of the scripts, files, the lock and plain texts."""

from __future__ import annotations

import json
import os
import re
import sys
import time

SCHEMA = 1
TICKET_SCHEMA = 2  # of the ticket that `record` takes: since 2 it says which version of the plugin has issued it
EX_ERROR = 1
EX_USAGE = 64
EX_HOLD = 75
EX_REFUSED = 76

ROLES = ("architect", "review", "rereview", "implement")
REVIEW_ROLES = ("review", "rereview")
RECEIPT_VERSION = 2

# As in slice-check.py, which is not loaded for every question of a hook.
TIERS = {"T1-trivial": 1, "T2-localized": 2, "T3-cross-file": 3, "T4-high-risk": 4}
TIER_NAMES = {rank: name for name, rank in TIERS.items()}
ROUTED_MIN_TIER = 2  # from this tier on, production code comes from an implement run
# What a slice waits for before its production code is reviewed or shipped, and the run that provides it.
STAGE_ACTION = {"architect_routing": "architect", "tier_routing": "implement"}
ACTION_RANK = {"implement": 1, "architect": 2, "doctor": 3}
LEVEL_RANK = {"directive": 1, "block": 2}
MAX_STALLS = 2
CLI_LOCK_TIMEOUT = 5.0

# Subcommands that push-gate.py implements.
PUSH_GATE_COMMANDS = {
    "push-token": "Issue or check the token that lets one reviewed commit be pushed.",
    "install-hooks": "Install the git hooks that ask for a push token.",
    "pre-push": "Decide on a push, as the pre-push hook of git.",
}

# What is called is circuit-breaker.py, one directory above this file: printed commands and installed hooks name it.
SCRIPT_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "circuit-breaker.py")
SCRIPT_DIR = os.path.dirname(SCRIPT_PATH)
SLICE_CHECK = os.path.join(SCRIPT_DIR, "slice-check.py")
CHANGE_EVIDENCE = os.path.join(SCRIPT_DIR, "change-evidence.py")
DEFAULT_SCHEMA = os.path.join(os.path.dirname(SCRIPT_DIR), "schemas", "findings.json")
PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT_DIR)))


class UsageError(Exception):
    """Wrong call; exit 64."""


class StateUnavailable(Exception):
    """The breaker state could not be locked or written; exit 1."""


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _warn(text: str) -> None:
    sys.stderr.write(text.rstrip("\n") + "\n")


def _clone(value):
    return json.loads(json.dumps(value))


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="surrogateescape") as f:
            return f.read()
    except OSError:
        return ""


def _is_synthetic() -> bool:
    return os.environ.get("AHOO_SWARM_NO_TELEMETRY", "0") == "1"


def tier_rank(tier) -> int:
    """1 to 4 for the four names of a tier. Anything else that a slice says is as strict as the highest one.

    None means that there is no slice file to ask, which decides nothing (0).
    """
    if tier is None:
        return 0
    return TIERS.get(tier, 4) if isinstance(tier, str) else 4


def _is_real(object_id) -> bool:
    """Whether a tree or patch id of a receipt names something, and does not only say why there is none."""
    return isinstance(object_id, str) and object_id not in ("", "empty", "unbound", "no-head", "non-git")


def _is_full_sha(value) -> bool:
    return isinstance(value, str) and re.match(r"\A[0-9a-f]{40,64}\Z", value) is not None


def atomic_write_json(path: str, obj, mode: int = 0o666) -> None:
    atomic_write(path, (json.dumps(obj, indent=2) + "\n").encode("utf-8"), mode)


def atomic_write(path: str, data: bytes, mode: int = 0o666) -> None:
    """Replace `path` by way of a synced temporary file in the same directory.

    Any other `mode` than the default holds exactly, whatever the umask is, and before the first byte is written.
    """
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    tmp = os.path.join(directory, ".tmp-%d-%d-%s" % (os.getpid(), time.time_ns(), os.path.basename(path)))
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as f:
            if mode != 0o666:
                os.fchmod(f.fileno(), mode)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _list_names(directory: str, suffix: str = "") -> list[str]:
    try:
        return sorted(n for n in os.listdir(directory) if not n.startswith(".") and n.endswith(suffix))
    except OSError:
        return []


def _collab(gitdir: str, *parts: str) -> str:
    return os.path.join(gitdir, "collab", *parts)


def _breakers_dir(gitdir: str) -> str:
    return _collab(gitdir, "breakers")


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class _Lock:
    """Exclusive lock over all breaker files of a repository, held for a few milliseconds."""

    def __init__(self, gitdir: str, timeout: float) -> None:
        self.gitdir, self.timeout, self.fd = gitdir, timeout, -1

    def __enter__(self) -> "_Lock":
        import fcntl
        path = os.path.join(_breakers_dir(self.gitdir), ".lock")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            self.fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
        except OSError as exc:
            raise StateUnavailable("cannot open breaker lock: %s" % exc)
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except (BlockingIOError, InterruptedError):
                if time.monotonic() >= deadline:
                    os.close(self.fd)
                    raise StateUnavailable("breaker lock is held by another process (waited %.1fs)" % self.timeout)
                time.sleep(0.02)
            except OSError as exc:
                os.close(self.fd)
                raise StateUnavailable("cannot lock breaker state: %s" % exc)

    def __exit__(self, *_exc) -> None:
        os.close(self.fd)  # closing releases the lock


def sanitize_message_token(text: str, max_len: int = 80) -> str:
    """One word without quotes, spaces, control characters or shell syntax."""
    token = re.sub(r"[^A-Za-z0-9_./:@+=,#-]+", "_", str(text or ""))
    if len(token) > max_len:
        token = token[: max(0, max_len - 3)] + "..."
    return token or "-"


def _sanitize_text(text, max_len: int = 200) -> str:
    """One line of plain text."""
    line = re.sub(r"[^\w ./:@+=,#()%-]+", " ", str(text or ""))
    line = re.sub(r" {2,}", " ", line).strip()
    return line if len(line) <= max_len else line[: max_len - 3] + "..."


def load_script(name: str, path: str):
    """A script of this plugin as a module: `import` takes none with a hyphen in its name."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def argument_parser(**options):
    """A parser of a command line, like those of its subcommands: a wrong call exits with 64, and nothing is abbreviated."""
    import argparse
    class Parser(argparse.ArgumentParser):
        def __init__(self, *args, **kwargs) -> None:
            super().__init__(*args, allow_abbrev=False, **kwargs)

        def error(self, message: str) -> None:
            self.print_usage(sys.stderr)
            self.exit(EX_USAGE, "ERROR: %s\n" % message)

    return Parser(**options)


def _need_text(value: str, flag: str) -> str:
    if not value or not value.strip():
        raise UsageError("%s must not be empty" % flag)
    return value.strip()
