from __future__ import annotations
# What every other module stands on: errors with their exit codes, ids, canonical JSON, paths and durable writes.

import fcntl
import functools
import hashlib
import json
import os
import pwd
import secrets
import stat
import sys
import time

FAMILIES = ("claude", "gemini", "openai", "human", "other")
CLI_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_DIR = os.path.dirname(CLI_DIR)
OK, CHANGES, HELD, CAPPED, NO_REVIEWER, USAGE, BACKEND, INVALID, CONFIG, TIMEOUT = 0, 10, 20, 21, 22, 64, 69, 70, 78, 124

# code: (exit, outcome in the DONE line, whether the same command may be tried again)
CODES: dict = {}
for _exit, _outcome, _again, _names in (
    (HELD, "held", False, "corrupt_receipt active_review_in_flight main_broken open_blocking partial_review review_missing "
     "second_family_missing coverage_gap gates_missing rework_cap architect_missing pre_disclosure_secret confirmation_required worktree_dirty retro_anomaly"),
    (HELD, "scope_violation", False, "scope_violation"),
    (HELD, "failed", False, "gate_failed merge_conflict gate_spawn_failed"),
    (CAPPED, "refused", False, "run_cap continuation_cap"),
    (NO_REVIEWER, "refused", False, "independent_reviewer_unavailable"),
    (USAGE, "refused", False, "usage author_missing empty_change repo_shallow repo_replaced ambiguous_merge_base "
     "object_missing snapshot_too_large nothing_to_recheck unsupported_operation"),
    (BACKEND, "failed", False, "backend_missing state_unwritable"),
    (BACKEND, "failed", True, "api_error rate_limited state_locked"),
    (INVALID, "failed", True, "schema_invalid token_mismatch unread_files no_result interrupted"),
    (INVALID, "failed", False, "model_mismatch model_unconfirmed effort_mismatch isolation_violation refused_by_model "
     "budget_exhausted unsafe_tree gate_mutated_tree cleanup_unconfirmed internal"),
    (CONFIG, "refused", False, "config_missing config_invalid repo_config_invalid routing_conflict auth_required "
     "attended_required consent_required"),
    (TIMEOUT, "timeout", True, "timeout idle_timeout"),
):
    CODES.update((_name, (_exit, _outcome, _again)) for _name in _names.split())


class SwarmError(Exception):
    """Why a command ends without what it was asked for. `receipt` is the path of what was written all the same."""

    def __init__(self, code: str, message: str, receipt: str | None = None):
        super().__init__(message)
        self.code, self.receipt = code, receipt
        self.exit, self.outcome, self.retryable = CODES[code]


def printable(text: str) -> str:
    """Without what a path or a model could use to move the cursor, or what a terminal cannot encode."""
    return "".join(char if char in "\n\t" or char.isprintable() else "?" for char in text)


def say(text: str) -> None:
    """A line for whoever reads along. stdout belongs to results."""
    sys.stderr.write(printable(text) + "\n")
    sys.stderr.flush()


def now_ns() -> int:
    return time.time_ns()


def new_id(prefix: str) -> str:
    return prefix + "-" + secrets.token_hex(8)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonical(value) -> bytes:
    """One spelling for equal values. ASCII, so that a path that is no UTF-8 comes out as it went in."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")


def _refuse_constant(name):
    raise ValueError("%s is no JSON" % name)


def _unique(pairs):
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a key is there twice")
    return found


def parse_json(data: bytes | str):
    """JSON as the standard has it: no NaN, and no key twice. Raises ValueError."""
    try:
        text = data.decode("utf-8") if isinstance(data, bytes) else data
        return json.loads(text, parse_constant=_refuse_constant, object_pairs_hook=_unique)
    except RecursionError:
        raise ValueError("it is nested too deeply")


def account_home() -> str:
    """The home of the account, whatever HOME says."""
    return pwd.getpwuid(os.getuid()).pw_dir


def state_root() -> str:
    root = os.environ.get("AHOO_SWARM_STATE_DIR")
    if root is not None and not root.strip():
        raise SwarmError("state_unwritable", "AHOO_SWARM_STATE_DIR is set but empty; unset it to use the default state directory")
    return root or os.path.join(account_home(), ".local", "state", "ahoo-swarm")


def config_dir() -> str:
    return os.environ.get("AHOO_SWARM_CONFIG_DIR") or os.path.join(account_home(), ".config", "ahoo-swarm")


@functools.lru_cache(maxsize=1)  # an update of the plugin during a run does not change the code that is running
def cli_version() -> str:
    try:
        with open(os.path.join(PLUGIN_DIR, ".antigravity-plugin", "plugin.json"), "rb") as handle:
            return str(parse_json(handle.read()).get("version", "unknown"))
    except (OSError, ValueError):
        return "unknown"


def private_dir(path: str, readable: bool = False) -> str:
    """Make a directory that only the user can look into, or make sure that it is one. Others may read a `readable` one."""
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
        info = os.lstat(path)
    except OSError as error:
        raise SwarmError("state_unwritable", "cannot make %s (%s)" % (path, error.strerror))
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & (0o022 if readable else 0o077):
        raise SwarmError("state_unwritable", "%s must be a directory of yours with mode 0700, and no link" % path)
    return path


def _sync(descriptor: int) -> None:
    try:
        fcntl.fcntl(descriptor, fcntl.F_FULLFSYNC)
    except (AttributeError, OSError):
        os.fsync(descriptor)


def durable_write(folder: str, name: str, data: bytes, replace: bool = False) -> str:
    """A new file that is there whole or not at all, also after a crash. Default link never overwrites; replace=True atomically replaces."""
    temporary, final = os.path.join(folder, ".tmp-" + secrets.token_hex(8)), os.path.join(folder, name)
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    replaced = False
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            _sync(handle.fileno())
        if replace:
            os.replace(temporary, final)
            replaced = True
        else:
            os.link(temporary, final)
    finally:
        if not replaced:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
    directory = os.open(folder, os.O_RDONLY)
    try:
        _sync(directory)
    finally:
        os.close(directory)
    return final
