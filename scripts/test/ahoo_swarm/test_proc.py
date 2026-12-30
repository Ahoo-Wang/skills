import sys; sys.dont_write_bytecode = True
import hashlib
import os
import signal
import subprocess
import threading
import time
import unittest
from unittest import mock

from _support import TempCase, environment

from ahoo_swarm import proc

FAST = [(signal.SIGINT, 0.5), (signal.SIGTERM, 0.5), (signal.SIGKILL, 5.0)]


class Kept(list):
    def feed(self, chunk):
        self.append(chunk)

    def close(self):
        pass


def alive(pid):
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class Environment(TempCase):
    def test_the_marks_of_a_session_are_taken_away(self):
        marks = {name: "x" for name in proc.MARKERS}
        env = dict(marks, ANTIGRAVITY_SESSION="x", ANTIGRAVITY_DATA_DIR="/d", PATH="/bin", CLAUDE_CONFIG_DIR="/c")
        self.assertEqual(proc.scrub(env), {"ANTIGRAVITY_DATA_DIR": "/d", "PATH": "/bin", "CLAUDE_CONFIG_DIR": "/c"})

    def test_only_an_absolute_entry_of_path_counts(self):
        tool = self.put("bin/tool", "#!/bin/sh\n", 0o755)
        self.put("bin/data", "x", 0o644)
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, "/")
        self.assertIsNone(proc.find_binary("tool", {"PATH": "bin::."}))
        self.assertEqual(proc.find_binary("tool", {"PATH": "bin:" + os.path.dirname(tool)}), tool)
        self.assertIsNone(proc.find_binary("data", {"PATH": os.path.dirname(tool)}))
        self.assertIsNone(proc.find_binary("tool", {}))


class Streams(TempCase):
    def run_it(self, code, timeout=20.0, grace=FAST, **options):
        """Run Python code as a child."""
        kept = Kept()
        with mock.patch.object(proc, "GRACE", grace):
            done = proc.stream([sys.executable, "-B", "-c", code], self.tmp, dict(os.environ), kept, timeout, **options)
        return done, b"".join(kept)

    def test_a_child_that_ends_by_itself(self):
        done, out = self.run_it("import sys; print(sys.stdin.read().upper()); sys.exit(3)", data=b"hello")
        self.assertEqual((done.exit, done.ended, done.cleanup, out), (3, "exit", "confirmed", b"HELLO\n"))

    def test_much_on_stderr_blocks_nothing_and_its_end_is_kept(self):
        done, out = self.run_it("import sys; sys.stderr.write('e' * 10 * 2**20 + 'END'); print('out')")
        self.assertEqual((done.exit, out), (0, b"out\n"))
        self.assertEqual(len(done.stderr), proc.KEPT_STDERR)
        self.assertTrue(done.stderr.endswith(b"END"))

    def test_a_child_that_reads_nothing_of_a_long_text(self):
        done, _ = self.run_it("pass", data=b"x" * 2**22)
        self.assertEqual((done.exit, done.cleanup), (0, "confirmed"))

    def test_the_limit_ends_a_child_and_all_that_it_started(self):
        code = "import subprocess, sys, time; c = subprocess.Popen(['sleep', '60']); print(c.pid, flush=True); time.sleep(60)"
        done, out = self.run_it(code, timeout=1.0)
        self.assertEqual((done.exit, done.ended, done.cleanup), (None, "timeout", "confirmed"))
        self.assertFalse(alive(int(out)))
        self.assertLess(done.duration_ms, 10000)

    def test_a_child_that_says_nothing_any_more_is_ended_long_before_its_limit(self):
        code = "import subprocess, time; print(subprocess.Popen(['sleep', '60']).pid, flush=True); time.sleep(60)"
        done, out = self.run_it(code, timeout=50.0, idle_sec=2.0)
        self.assertEqual((done.exit, done.ended, done.cleanup), (None, "idle", "confirmed"))
        self.assertFalse(alive(int(out)))
        self.assertTrue(2000 <= done.duration_ms < 20000, done.duration_ms)

    def test_a_child_that_goes_on_is_left_alone_however_little_it_says(self):
        """On either pipe, and for longer than it may be silent."""
        for pipe in ("stdout", "stderr"):
            code = "import sys, time\nfor _ in range(12): print('.', file=sys.%s, flush=True); time.sleep(0.25)" % pipe
            done, _ = self.run_it(code, idle_sec=2.0)
            self.assertEqual((done.exit, done.ended), (0, "exit"), pipe)
            self.assertGreater(done.duration_ms, 2900, pipe)

    def test_silence_is_no_matter_unless_somebody_asks(self):
        done, _ = self.run_it("import time; time.sleep(60)", timeout=1.0)
        self.assertEqual(done.ended, "timeout")

    def test_a_child_that_does_not_listen_is_killed(self):
        code = "import signal, time\nfor s in (2, 15): signal.signal(s, signal.SIG_IGN)\nprint('up', flush=True); time.sleep(60)"
        done, out = self.run_it(code, timeout=1.0)
        self.assertEqual((done.ended, done.cleanup, out), ("timeout", "confirmed", b"up\n"))

    def test_what_a_child_leaves_behind_is_ended_too(self):
        code = "import subprocess; print(subprocess.Popen(['sleep', '60']).pid, flush=True)"
        done, out = self.run_it(code)
        self.assertEqual((done.exit, done.ended, done.cleanup), (0, "exit", "confirmed"))
        self.assertFalse(alive(int(out)))

    def test_who_leaves_the_group_and_holds_the_pipe_is_not_hidden(self):
        code = "import subprocess; print(subprocess.Popen(['sleep', '4'], start_new_session=True).pid, flush=True)"
        with mock.patch.object(proc, "DRAIN", 0.3):
            done, _ = self.run_it(code)
        self.assertEqual((done.exit, done.cleanup), (0, "unconfirmed"))

    def test_a_signal_to_us_ends_the_child_first(self):
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            before = signal.getsignal(number)
            timer = threading.Timer(0.7, os.kill, (os.getpid(), number))
            timer.start()
            done, out = self.run_it("import os, time; print(os.getpid(), flush=True); time.sleep(60)")
            timer.join()
            self.assertEqual((done.exit, done.ended, done.cleanup), (None, "interrupted", "confirmed"))
            self.assertFalse(alive(int(out)))
            self.assertEqual(signal.getsignal(number), before)

    def test_what_cannot_be_started(self):
        started = []
        self.assertRaisesCode("backend_missing", proc.stream, [os.path.join(self.tmp, "nothing")], self.tmp, {}, Kept(), 1.0, on_start=started.append)
        self.assertEqual(started, [])

    def test_who_keeps_a_record_is_told_the_group_of_the_child_before_that_gets_its_text(self):
        started = []

        def note(group):
            time.sleep(0.5)  # for as long as this takes, the child waits
            started.append((group, time.time()))

        done, out = self.run_it("import os, sys, time; sys.stdin.read(); print(os.getpgrp(), time.time())", data=b"x", on_start=note)
        [(group, at)], (own, read_at) = started, out.split()
        self.assertEqual((done.exit, int(own)), (0, group))
        self.assertGreaterEqual(float(read_at), at)

    def test_a_child_that_nobody_can_record_does_not_go_on(self):
        started = []

        def fail(group):
            started.append(group)
            raise OSError("the disk is full")

        self.assertRaises(OSError, self.run_it, "import time; time.sleep(60)", on_start=fail)
        self.assertFalse(proc.group_alive(started[0]))


class Groups(TempCase):
    def test_whether_a_group_is_alive(self):
        child = subprocess.Popen(["sleep", "60"], start_new_session=True)
        try:
            self.assertTrue(proc.group_alive(child.pid))
        finally:
            child.kill()
            child.wait()
        self.assertFalse(proc.group_alive(child.pid))

    def test_a_number_that_names_no_group_is_none(self):
        for number in (0, -1, -os.getpgrp()):
            self.assertFalse(proc.group_alive(number), number)

    def test_one_that_may_not_be_asked_counts_as_alive(self):
        with mock.patch.object(proc.os, "killpg", side_effect=PermissionError):
            self.assertTrue(proc.group_alive(4242))


class Logs(TempCase):
    def content(self, log):
        with open(log.path, "rb") as handle:
            return handle.read()

    def test_nothing_is_added_once_it_is_closed(self):
        log = proc.Log(os.path.join(self.tmp, "log"))
        log.feed(b"one\n")
        log.close()
        log.feed(b"two\n")
        log.close()
        self.assertEqual((self.content(log), log.size, log.digest.hexdigest()), (b"one\n", 4, hashlib.sha256(b"one\n").hexdigest()))

    def test_what_it_was_given_is_in_the_file_at_once(self):
        """However little it is: this process may be killed the moment after, and with it goes every buffer."""
        log = proc.Log(os.path.join(self.tmp, "log"))
        self.addCleanup(log.close)
        for text in (b"one\n", b"one\ntwo\n"):
            log.feed(text[-4:])
            self.assertEqual(self.content(log), text)

    def test_the_limit(self):
        log = proc.Log(os.path.join(self.tmp, "log"), limit=6)
        for _ in range(3):
            log.feed(b"abcd")
        log.close()
        self.assertEqual((self.content(log), log.digest.hexdigest()), (b"abcdab", hashlib.sha256(b"abcdab").hexdigest()))

    def test_many_that_write_while_it_is_closed(self):
        """A chunk is there with its digest, or not at all."""
        for number in range(20):
            log = proc.Log(os.path.join(self.tmp, "log-%d" % number))
            threads = [threading.Thread(target=lambda: [log.feed(b"x" * 1000) for _ in range(200)]) for _ in range(4)]
            for thread in threads:
                thread.start()
            log.close()
            for thread in threads:
                thread.join()
            found = self.content(log)
            self.assertEqual((len(found), hashlib.sha256(found).hexdigest()), (log.size, log.digest.hexdigest()))

    def test_it_is_closed_however_a_child_ends(self):
        for argv, code in ((["sh", "-c", "echo x"], None), (["sh", "-c", "exit 3"], None), ([os.path.join(self.tmp, "nothing")], "backend_missing")):
            log = proc.Log(os.path.join(self.tmp, "log-%s-%d" % (code, len(os.listdir(self.tmp)))))
            call = (argv, self.tmp, dict(os.environ), log, 20.0)
            self.assertRaisesCode(code, proc.stream, *call) if code else proc.stream(*call)
            self.assertTrue(log.handle.closed)

    def test_the_file_is_closed_also_when_its_end_fails(self):
        class Failing(proc.Log):
            def _end(self):
                raise OSError("no")

        log = Failing(os.path.join(self.tmp, "log"))
        self.assertRaises(OSError, log.close)
        self.assertTrue(log.handle.closed)


class Lines(unittest.TestCase):
    def cut(self, *chunks, **options):
        found = []
        lines = proc.Lines(found.append, **options)
        for chunk in chunks:
            lines.feed(chunk)
        lines.close()
        return found

    def test_lines_come_whole_however_they_arrive(self):
        self.assertEqual(self.cut(b"a\nb", b"c\n\nd"), [b"a", b"bc", b"", b"d"])
        self.assertEqual(self.cut(b"a\rb\nc", carriage=True), [b"a", b"b", b"c"])
        self.assertEqual(self.cut(b"a\rb\n"), [b"a\rb"])

    def test_a_line_without_end_comes_in_pieces(self):
        found = self.cut(b"x" * 10, b"x" * 10, b"\ny", limit=15)
        self.assertEqual(b"".join(found), b"x" * 20 + b"y")
        self.assertLessEqual(max(map(len, found)), 20)


class Talk(TempCase):
    CHILD = "import sys, time\nfor line in sys.stdin:\n    print('noise'); print('for ' + line.strip() + ' ' + 'z' * %d, flush=True)"

    def talk(self, code, timeout=10.0, **options):
        turns = [(name, lambda line, name=name: line.startswith(b"for " + name)) for name in (b"one", b"two")]
        with mock.patch.object(proc, "GRACE", FAST):
            return proc.converse([sys.executable, "-B", "-c", code], self.tmp, dict(os.environ), turns, timeout, **options)

    def test_nobody_waits_for_a_child_that_has_ended(self):
        """Before the first answer, after a line that is none, and between two answers."""
        for code in ("pass", "import sys; sys.stdin.readline(); print('noise')", "import sys; print('for ' + sys.stdin.readline())"):
            begun = time.monotonic()
            error = self.assertRaisesCode("api_error", self.talk, code, 60.0)
            self.assertIn("ended before it had answered", str(error))
            self.assertLess(time.monotonic() - begun, 15, code)

    def test_a_line_that_comes_in_pieces_is_not_the_end(self):
        code = "import sys\nfor line in sys.stdin:\n    print('n' * 300000); print('for ' + line.strip(), flush=True)"
        self.assertEqual(self.talk(code, limit=1000), [b"for one", b"for two"])

    def test_each_request_gets_its_answer_also_a_very_long_one(self):
        found = self.talk(self.CHILD % (4 * 2**20))
        self.assertEqual([len(line) for line in found], [4 * 2**20 + 8] * 2)

    def test_silence_is_no_answer(self):
        begun = time.monotonic()
        self.assertRaisesCode("api_error", self.talk, "import time; time.sleep(60)", 0.5)
        self.assertRaisesCode("api_error", self.talk, "pass", 0.5)
        self.assertLess(time.monotonic() - begun, 10)


class Helper(TempCase):
    def test_capture_gives_everything_and_does_not_wait_for_ever(self):
        code, out, err = proc.capture(["sh", "-c", "cat; echo e >&2; exit 4"], self.tmp, dict(os.environ), b"in")
        self.assertEqual((code, out, err), (4, b"in", b"e\n"))
        self.assertIsNone(proc.capture(["sleep", "30"], self.tmp, dict(os.environ), timeout=0.2)[0])

    def test_no_shell_is_involved(self):
        out = subprocess.run([sys.executable, "-c", "import sys; print(sys.argv[1])", "$(id) `id`"], stdout=subprocess.PIPE).stdout
        self.assertEqual(proc.capture([sys.executable, "-c", "import sys; print(sys.argv[1])", "$(id) `id`"], self.tmp, dict(os.environ))[1], out)
        with environment(PATH="/usr/bin"):
            self.assertRaisesCode("backend_missing", proc.spawn, ["echo; id"], self.tmp, dict(os.environ))


if __name__ == "__main__":
    unittest.main()
