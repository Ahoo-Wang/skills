#!/usr/bin/env python3
"""Starts claude for claude-run.sh and doctor.sh: with a time limit, in a process group of its own, and with only those
environment variables that it needs.

  claude-exec.py check --limit L [--pass-env NAMES]
      Say whether `run` would take these values.
  claude-exec.py run --limit L [--pass-env NAMES] [--kill-after L] [--forward-grace L] -- CMD...
      Run CMD. At the limit its group gets SIGINT, and SIGKILL when something of it is left after --kill-after (60s).
      SIGINT, SIGTERM and SIGHUP are passed on to the group, which then has --forward-grace (10s) to end. So it is as well
      when one of them comes behind the limit, while --kill-after is not over yet.
  claude-exec.py version [--cwd DIR]
      Print the version of claude, or `unknown`, within 5 seconds.

L is a positive number with an optional unit: 90, 1.5s, 45m, 2h or 1d. NAMES are variables, separated by commas, that CMD
gets on top of the usual ones. Tokens of a forge, credentials of a cloud and what changes the thinking of claude are no
such names.

Exit codes:
  0-255  `run`: that of CMD, or 128 + N when signal N has ended it
  64     invalid usage, and nothing was started
  124    `run`: the limit was reached, however CMD has ended then
  126    `run`: CMD cannot be executed
  127    `run`: CMD was not found
  128+N  `run`: signal N was passed on

Standard library only (Python 3.9+), and runs under `python3 -B -I -S`.
"""

from __future__ import annotations

import argparse
import errno
import math
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import time

EX_USAGE = 64
EX_LIMIT = 124
EX_CANNOT_RUN = 126
EX_NOT_FOUND = 127

DEFAULT_KILL_AFTER = "60s"
DEFAULT_FORWARD_GRACE = "10s"
TICK = 0.1  # seconds between two looks at the clock, and at whether a signal has come
REAP_LIMIT = 5.0  # how long to wait for the rest of a group that was killed

VERSION_LIMIT = 5.0
VERSION_BYTES = 200
VERSION_RE = re.compile(r"\A\d+\.\d+\.\d+[\w.+-]*", re.ASCII)
UNKNOWN_VERSION = "unknown"

DURATION_RE = re.compile(r"\A[0-9]+(?:\.[0-9]+)?[smhd]?\Z")
UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}

ALLOWED_NAMES = frozenset(
    "PATH HOME USER LOGNAME SHELL PWD TMPDIR TERM COLORTERM NO_COLOR FORCE_COLOR LANG LANGUAGE TZ "
    "__CF_USER_TEXT_ENCODING XDG_CONFIG_HOME XDG_CACHE_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_RUNTIME_DIR "
    "SSL_CERT_FILE SSL_CERT_DIR NODE_EXTRA_CA_CERTS "
    "GIT_OPTIONAL_LOCKS GIT_CONFIG_GLOBAL GIT_CONFIG_SYSTEM GIT_CONFIG_NOSYSTEM JAVA_HOME "
    "BASH_DEFAULT_TIMEOUT_MS BASH_MAX_TIMEOUT_MS BASH_MAX_OUTPUT_LENGTH API_TIMEOUT_MS "
    "DISABLE_AUTOUPDATER DISABLE_TELEMETRY DISABLE_ERROR_REPORTING "
    "HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy".split()
)
ALLOWED_PREFIXES = ("LC_", "CLAUDE_", "ANTHROPIC_")
# These would win over --effort, and the receipt says what that was.
THINKING_NAMES = frozenset(
    "MAX_THINKING_TOKENS CLAUDE_CODE_DISABLE_THINKING CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING".split()
)

# What nobody can ask for either.
NAME_RE = re.compile(r"\A[A-Za-z_][A-Za-z0-9_]*\Z")
FORGE_TOKEN_RE = re.compile(r"\A(?:GH|GITHUB|GITEA|GITLAB|FORGEJO)(?:_ENTERPRISE)?_TOKEN\Z")
CLOUD_PREFIXES = ("AWS_", "AZURE_", "OPENAI_")
CLOUD_NAMES = frozenset({"GOOGLE_APPLICATION_CREDENTIALS"})

FORWARDED_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
received_sig = 0  # the first signal that is to be passed on


class UsageError(Exception):
    """The arguments cannot be used: exit code 64."""


# --------------------------------------------------------------------------------------------------
# Arguments
# --------------------------------------------------------------------------------------------------


def parse_duration(text: str, flag: str) -> float:
    """The seconds that a duration like 45m stands for."""
    if DURATION_RE.match(text):
        unit = UNITS.get(text[-1])
        seconds = float(text if unit is None else text[:-1]) * (unit or 1)
        if math.isfinite(seconds) and seconds > 0:
            return seconds
    raise UsageError("%s wants a positive duration such as 90, 1.5s, 45m, 2h or 1d, not %r" % (flag, text))


def parse_pass_env(text: str | None) -> frozenset[str]:
    """The names in a list that is separated by commas."""
    if not text:
        return frozenset()
    names = text.split(",")
    for position, name in enumerate(names, 1):
        if not NAME_RE.match(name):
            # Not quoted: it may be an assignment, and then a secret stands behind the name.
            raise UsageError("--pass-env wants names of variables, separated by commas; entry %d is none" % position)
        if name in THINKING_NAMES:
            raise UsageError("--pass-env cannot name %s, which changes the thinking of claude" % name)
        if FORGE_TOKEN_RE.match(name) or name.startswith(CLOUD_PREFIXES) or name in CLOUD_NAMES:
            raise UsageError("--pass-env cannot name %s, which is a credential" % name)
    return frozenset(names)


def child_environment(opted_in: frozenset[str] = frozenset()) -> dict[str, str]:
    """What a child gets of the variables of this process, and that no python3 of its own leaves bytecode where it imports."""
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in THINKING_NAMES
        and (name in ALLOWED_NAMES or name.startswith(ALLOWED_PREFIXES) or name in opted_in)
    }
    return dict(env, PYTHONDONTWRITEBYTECODE="1")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        raise UsageError(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="claude-exec.py", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", metavar="check|run|version", required=True)
    check = commands.add_parser("check", allow_abbrev=False)
    run = commands.add_parser("run", allow_abbrev=False, usage="%(prog)s --limit L [options] -- CMD...")
    for command in (check, run):
        command.add_argument("--limit", required=True, metavar="L")
        command.add_argument("--pass-env", metavar="NAMES")
    run.add_argument("--kill-after", default=DEFAULT_KILL_AFTER, metavar="L")
    run.add_argument("--forward-grace", default=DEFAULT_FORWARD_GRACE, metavar="L")
    version = commands.add_parser("version", allow_abbrev=False)
    version.add_argument("--cwd", metavar="DIR")
    return parser


# --------------------------------------------------------------------------------------------------
# A process group
# --------------------------------------------------------------------------------------------------


def signal_group(pgid: int, signum: int) -> bool:
    """Send a signal to a process group (0 only asks); False when nobody is left in it."""
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError):  # macOS says the latter when only zombies are left
        return False
    return True


def wait_for_group(proc: subprocess.Popen, seconds: float, forward_grace: float | None = None) -> bool:
    """Whether a child and everything else in its group has ended within this time.

    With `forward_grace`, a signal that this process gets meanwhile is passed on to the group, which has no more than that
    time from then on: whoever sent it does not wait for the rest of the time.
    """
    deadline = time.monotonic() + seconds
    while True:
        # The child first: as long as nobody has asked how it ended, it is still in the group.
        if proc.poll() is not None and not signal_group(proc.pid, 0):
            return True
        if received_sig and forward_grace is not None:
            signal_group(proc.pid, received_sig)
            deadline, forward_grace = min(deadline, time.monotonic() + forward_grace), None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(TICK, remaining))


def stop_group(proc: subprocess.Popen, signum: int, grace: float, forward_grace: float | None = None) -> None:
    """End a child and its whole group: with this signal, and with SIGKILL when that has not worked in time.

    `forward_grace` is that of wait_for_group(), for when `signum` is not itself a signal that is passed on.
    """
    signal_group(proc.pid, signum)
    if wait_for_group(proc, grace, forward_grace):
        return
    signal_group(proc.pid, signal.SIGKILL)
    proc.wait()
    wait_for_group(proc, REAP_LIMIT)


def _note_signal(signum: int, _frame) -> None:
    global received_sig
    received_sig = received_sig or signum


def run_command(command: list[str], env: dict[str, str], limit: float, kill_after: float, forward_grace: float) -> int:
    """Run a command to its end, to its limit, or until a signal comes; returns the exit code."""
    # Before the child is there, so that no signal is missed in between. It is also why the child can be interrupted
    # when this process was started with SIGINT ignored, as in the background of a script: a signal that has a handler
    # is reset to its default for a new program, and one that is ignored stays so.
    for signum in FORWARDED_SIGNALS:
        signal.signal(signum, _note_signal)
    # py_compile writes its bytecode also when nothing else does. In $TMPDIR, which is the scratch directory of the run, so
    # that claude may write there, and it goes with the run.
    bytecode = tempfile.mkdtemp(prefix="pycache-")
    try:
        return _run_to_end(command, dict(env, PYTHONPYCACHEPREFIX=bytecode), limit, kill_after, forward_grace)
    finally:
        shutil.rmtree(bytecode, ignore_errors=True)


def _run_to_end(command: list[str], env: dict[str, str], limit: float, kill_after: float, forward_grace: float) -> int:
    try:
        proc = subprocess.Popen(command, start_new_session=True, env=env)
    except OSError as exc:
        sys.stderr.write("ERROR: cannot run %s: %s\n" % (command[0], exc.strerror or exc))
        return EX_NOT_FOUND if exc.errno == errno.ENOENT else EX_CANNOT_RUN

    deadline = time.monotonic() + limit
    while True:
        if received_sig:
            stop_group(proc, received_sig, forward_grace)
            return 128 + received_sig
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            stop_group(proc, signal.SIGINT, kill_after, forward_grace)
            return EX_LIMIT
        try:
            rc = proc.wait(timeout=min(TICK, remaining))
        except subprocess.TimeoutExpired:
            continue
        return rc if rc >= 0 else 128 - rc


# --------------------------------------------------------------------------------------------------
# The version of claude
# --------------------------------------------------------------------------------------------------


def _read_start(proc: subprocess.Popen, deadline: float) -> bytes:
    """The first bytes that a child prints, as far as they are there before it ends or the deadline is reached."""
    fd = proc.stdout.fileno()
    start = b""
    while len(start) < VERSION_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        # Asked before the pipe is: what a child has printed is there once it has ended. Somebody else may keep the
        # pipe open for longer.
        has_ended = proc.poll() is not None
        if select.select([fd], [], [], 0 if has_ended else min(TICK, remaining))[0]:
            chunk = os.read(fd, VERSION_BYTES - len(start))
            if not chunk:
                break
            start += chunk
        elif has_ended:
            break
    return start


def claude_version(cwd: str | None) -> str:
    """What `claude --version` says, reduced to the number; `unknown` when it says something else, fails or hangs."""
    deadline = time.monotonic() + VERSION_LIMIT
    proc = subprocess.Popen(
        ["claude", "--version"],
        cwd=cwd if cwd and os.path.isdir(cwd) else "/",
        env=child_environment(),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        start = _read_start(proc, deadline)
        proc.stdout.close()  # whoever has more to say does not wait for a reader
        rc = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        return UNKNOWN_VERSION
    finally:
        if proc.poll() is None:
            signal_group(proc.pid, signal.SIGKILL)
            proc.wait()
    found = VERSION_RE.match(start.decode("utf-8", "replace").strip()) if rc == 0 else None
    return found.group() if found else UNKNOWN_VERSION


# --------------------------------------------------------------------------------------------------


def main(argv: list[str]) -> int:
    command: list[str] = []
    if argv[:1] == ["run"] and "--" in argv:
        # Taken apart here, because argparse has views of its own on what comes behind `--`.
        split = argv.index("--")
        argv, command = argv[:split], argv[split + 1 :]
    try:
        args = _parser().parse_args(argv)
        if args.command == "version":
            try:
                version = claude_version(args.cwd)
            except Exception:  # not worth a failed run: it only goes into the receipt
                version = UNKNOWN_VERSION
            print(version)
            return 0
        limit, opted_in = parse_duration(args.limit, "--limit"), parse_pass_env(args.pass_env)
        if args.command == "check":
            return 0
        kill_after = parse_duration(args.kill_after, "--kill-after")
        forward_grace = parse_duration(args.forward_grace, "--forward-grace")
        if not command:
            raise UsageError("run wants a command behind --")
    except UsageError as exc:
        sys.stderr.write("ERROR: %s\n" % exc)
        return EX_USAGE
    return run_command(command, child_environment(opted_in), limit, kill_after, forward_grace)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
