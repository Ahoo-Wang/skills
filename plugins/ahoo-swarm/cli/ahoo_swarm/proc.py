from __future__ import annotations
# Child processes: never through a shell, in a session of their own, and gone with all their children when we are done.

import hashlib
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from typing import Callable

from ahoo_swarm.base import SwarmError

MAX_LINE = 8 * 1024 * 1024
KEPT_STDERR = 64 * 1024
CHUNK = 64 * 1024
# What the group gets at the limit, and how long it has to go after each.
GRACE = [(signal.SIGINT, 20.0), (signal.SIGTERM, 10.0), (signal.SIGKILL, 5.0)]
DRAIN = 5.0
SETTLE = 0.5
# By these a tool takes itself for a part of the session that started it.
MARKERS = frozenset(("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "AI_AGENT"))


@dataclass
class Result:
    exit: int | None  # None when we ended it
    ended: str  # "exit", "timeout", "idle" or "interrupted"
    cleanup: str  # "confirmed" or "unconfirmed"
    duration_ms: int
    stderr: bytes


def find_binary(name: str, env=None) -> str | None:
    """An executable of an absolute PATH entry: a relative one would run what the repository holds."""
    for folder in (os.environ if env is None else env).get("PATH", "").split(os.pathsep):
        path = os.path.join(folder, name)
        if os.path.isabs(folder) and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def scrub(env) -> dict:
    """The environment without the markers of an agent's session."""
    return {
        key: value for key, value in env.items()
        if key not in MARKERS and (not key.startswith("ANTIGRAVITY_") or key == "ANTIGRAVITY_DATA_DIR")
    }


def capture(argv: list, cwd: str, env: dict, data: bytes | None = None, timeout: float = 600.0) -> tuple:
    """(exit code, stdout, stderr) of a short helper such as git. The exit code is None when it did not end in time."""
    given = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
    try:
        done = subprocess.run(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, **given)
    except subprocess.TimeoutExpired as late:
        return None, late.stdout or b"", late.stderr or b""
    return done.returncode, done.stdout, done.stderr


class Lines:
    """Cuts a stream into lines for `sink`. What is longer than the limit goes on in pieces, so memory stays bounded."""

    def __init__(self, sink: Callable, carriage: bool = False, limit: int = MAX_LINE):
        self.sink, self.carriage, self.limit, self.rest = sink, carriage, limit, bytearray()

    def feed(self, chunk: bytes) -> None:
        *lines, rest = (chunk.replace(b"\r", b"\n") if self.carriage else chunk).split(b"\n")
        for line in lines:
            self.sink(bytes(self.rest) + line)
            self.rest.clear()
        self.rest += rest
        if len(self.rest) > self.limit:
            self.close()

    def close(self) -> None:
        if self.rest:
            self.sink(bytes(self.rest))
            self.rest.clear()


class Tail:
    """The last bytes of a stream."""

    def __init__(self, limit: int = KEPT_STDERR):
        self.limit, self.kept = limit, bytearray()

    def feed(self, chunk: bytes) -> None:
        self.kept += chunk
        del self.kept[:-self.limit]

    def close(self) -> None:
        pass


class Log:
    """What a child writes, for a file. Once it is closed nothing is added: who has left the group may hold the pipe for longer,
    and the file, its digest and whoever reads it have to agree."""

    def __init__(self, path: str, limit: int | None = None):
        self.path, self.limit, self.size, self.digest = path, limit, 0, hashlib.sha256()
        self.lock = threading.Lock()
        self.handle = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600), "wb")

    def feed(self, chunk: bytes) -> None:
        with self.lock:
            if not self.handle.closed:
                self._add(chunk)

    def close(self) -> None:
        with self.lock:
            if not self.handle.closed:
                try:
                    self._end()
                finally:
                    self.handle.close()

    def _add(self, chunk: bytes) -> None:
        kept = chunk if self.limit is None else chunk[:max(0, self.limit - self.size)]
        self.handle.write(kept)
        self.handle.flush()  # nobody empties a buffer of ours after a SIGKILL, and what the child did has to be on record then
        self.digest.update(kept)
        self.size += len(kept)

    def _end(self) -> None:
        """What is left to do below the lock, before the file is closed."""


def _pump(pipe, sink, heard: list | None = None) -> None:
    """Give a pipe to its sink. `heard` has one entry: when something came last, on whichever pipe of the child."""
    with pipe:
        for chunk in iter(lambda: os.read(pipe.fileno(), CHUNK), b""):
            if heard:
                heard[0] = time.monotonic()
            sink.feed(chunk)
    sink.close()


def _feed(pipe, data: bytes) -> None:
    try:
        with pipe:
            pipe.write(data)
    except OSError:
        pass  # it ended before it had read everything


def _thread(work: Callable, *args) -> threading.Thread:
    thread = threading.Thread(target=work, args=args, daemon=True)
    thread.start()
    return thread


def _group_is_gone(group: int) -> bool:
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return sys.platform == "darwin"  # which says so when only zombies are left
    return False


def group_alive(pgid: int) -> bool:
    """Whether anything is left of a process group that another process of ours has started. One that may not be asked counts as there."""
    if pgid <= 0:
        return False  # these stand for our own group, or for everybody
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _wait_for(done: Callable, seconds: float):
    """What `done` gives as soon as that is something, or False when the time is over."""
    end = time.monotonic() + seconds
    while True:
        found = done()
        if found or time.monotonic() >= end:
            return found or False
        time.sleep(0.02)


def stop_group(child: subprocess.Popen) -> bool:
    """End the child and all that it started in its session. False when something is left."""
    def gone():
        return child.poll() is not None and _group_is_gone(child.pid)

    for number, seconds in GRACE:
        try:
            os.killpg(child.pid, number)
        except OSError:
            pass
        if _wait_for(gone, seconds):
            return True
    return False


def spawn(argv: list, cwd: str, env: dict, **pipes) -> subprocess.Popen:
    try:
        return subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True, close_fds=True, **pipes)
    except (OSError, ValueError) as error:
        raise SwarmError("backend_missing", "cannot start %s (%s)" % (argv[0], getattr(error, "strerror", None) or error))


class _Signals:
    """While a child runs, a signal to us only takes a note: the child has to be stopped and the receipt written first."""

    def __enter__(self):
        self.seen = threading.Event()
        self.before = {}
        if threading.current_thread() is threading.main_thread():
            for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                self.before[number] = signal.signal(number, lambda *_: self.seen.set())
        return self.seen

    def __exit__(self, *_):
        for number, handler in self.before.items():
            signal.signal(number, handler)


def stream(argv: list, cwd: str, env: dict, sink, timeout: float, data: bytes | None = None, merged: bool = False,
           idle_sec: float | None = None, on_start: Callable | None = None) -> Result:
    """Run a child to its end, its stdout into `sink`. `merged` sends stderr the same way, else its end is kept. A child that
    writes nothing at all for `idle_sec` is ended early. `on_start` is given the id of the child, which is that of its group too,
    before the child gets `data`. However this ends, `sink` is closed then, also when somebody still holds the pipe."""
    try:
        return _stream(argv, cwd, env, sink, timeout, data, merged, idle_sec, on_start)
    finally:
        sink.close()


def _tell_start(child: subprocess.Popen, on_start: Callable) -> None:
    """A child of which nobody could keep a record must not go on: after a crash of ours it would be found by no one."""
    try:
        on_start(child.pid)
    except BaseException:
        stop_group(child)
        raise


def _ending(child: subprocess.Popen, interrupted: threading.Event, heard: list, idle_sec: float | None) -> str | None:
    """Why a run is over before its limit, or None while it goes on."""
    if child.poll() is not None:
        return "exit"
    if interrupted.is_set():
        return "interrupted"
    return "idle" if idle_sec is not None and time.monotonic() - heard[0] >= idle_sec else None


def _stream(argv: list, cwd: str, env: dict, sink, timeout: float, data: bytes | None, merged: bool, idle_sec: float | None,
            on_start: Callable | None) -> Result:
    begun = time.monotonic()
    tail, heard = Tail(), [begun]
    with _Signals() as interrupted:
        child = spawn(
            argv, cwd, env, stdin=subprocess.DEVNULL if data is None else subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT if merged else subprocess.PIPE,
        )
        if on_start is not None:
            _tell_start(child, on_start)
        readers = [_thread(_pump, child.stdout, sink, heard)] + ([] if merged else [_thread(_pump, child.stderr, tail, heard)])
        if data is not None:
            _thread(_feed, child.stdin, data)
        ended = _wait_for(lambda: _ending(child, interrupted, heard, idle_sec), timeout) or "timeout"
        gone = (ended == "exit" and _wait_for(lambda: _group_is_gone(child.pid), SETTLE)) or stop_group(child)
        # A pipe that stays open is held by something that left the group.
        drained = _wait_for(lambda: not any(reader.is_alive() for reader in readers), DRAIN)
    return Result(
        exit=child.returncode if ended == "exit" else None, ended=ended, cleanup="confirmed" if gone and drained else "unconfirmed",
        duration_ms=int((time.monotonic() - begun) * 1000), stderr=bytes(tail.kept),
    )


def converse(argv: list, cwd: str, env: dict, turns: list, timeout: float, limit: int = MAX_LINE) -> list:
    """Send each request and wait for the line that answers it. `turns` are (request, whether a line is its answer)."""
    heard: queue.Queue = queue.Queue()
    lines = Lines(heard.put, limit=limit)
    child = spawn(argv, cwd, env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    _thread(lambda: (_pump(child.stdout, lines), heard.put(None)))  # None: nothing more comes
    end, answers = time.monotonic() + timeout, []
    try:
        for request, is_answer in turns:
            child.stdin.write(request + b"\n")
            child.stdin.flush()
            for line in iter(lambda: heard.get(timeout=max(0.0, end - time.monotonic())), None):
                if is_answer(line):
                    answers.append(line)
                    break
            else:
                raise EOFError
    except queue.Empty:
        raise SwarmError("api_error", "no answer within %d seconds" % timeout)
    except (OSError, EOFError):
        raise SwarmError("api_error", "it ended before it had answered")
    finally:
        try:
            child.stdin.close()
        except OSError:
            pass
        _wait_for(lambda: child.poll() is not None, SETTLE)
        stop_group(child)
    return answers
