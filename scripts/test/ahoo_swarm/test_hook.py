import sys; sys.dont_write_bytecode = True
import json
import os
import stat
import subprocess
import unittest

from _support import HOOK, TempCase, clean_env

from ahoo_swarm import waive

CLI = "/opt/plugins/ahoo-swarm/cli/swarm.py"
REFUSED = "As it stands it will be refused"


class Hook(TempCase):
    def ask(self, data, **env):
        done = subprocess.run(["python3", "-B", "-I", "-S", HOOK], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=clean_env(**dict({"AHOO_SWARM_STATE_DIR": self.state}, **env)))
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        return json.loads(done.stdout)

    def call(self, line, name="run_command", key="CommandLine", args=None, **event):
        given = {key: line}
        given.update(args or {})
        return json.dumps(dict(event, toolCall={"name": name, "args": given})).encode()

    def asked(self, line, **event):
        """The answer to a command that is to run in the directory of the test."""
        return self.ask(self.call(line, cwd=self.tmp, **event))

    def tickets(self):
        folder = os.path.join(self.state, "hook-asks")
        return sorted(os.path.join(folder, name) for name in os.listdir(folder)) if os.path.isdir(folder) else []

    def is_confirmed(self, *argv, cwd=None, conv=None):
        """Whether the CLI finds a yes for a call that runs in a directory (and conversation), which it then uses up."""
        before = os.getcwd()
        os.chdir(cwd or self.tmp)
        old_conv = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        try:
            if conv is None:
                os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
            else:
                os.environ["ANTIGRAVITY_CONVERSATION_ID"] = conv
            return waive.use_ticket(list(argv)) > 0
        finally:
            if old_conv is None:
                os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
            else:
                os.environ["ANTIGRAVITY_CONVERSATION_ID"] = old_conv
            os.chdir(before)

    def test_asks_for_every_decision_of_the_user(self):
        for line, argv in (
            ("python3 -B -I %s waive --hold run_cap --reason 'x y z'", ["waive", "--hold", "run_cap", "--reason", "x y z"]),
            ("python3 %s migrate --apply", ["migrate", "--apply"]), ("python3 %s migrate '--apply'", ["migrate", "--apply"]),
            ('python3 %s migrate "--apply"', ["migrate", "--apply"]), ("python3 %s migrate --verbose --apply", ["migrate", "--verbose", "--apply"]),
            ("python3 '%s' waive --hold x", ["waive", "--hold", "x"]), ('python3 "%s"   waive   --hold x ', ["waive", "--hold", "x"]),
            ("python3 %s \\\n  waive --hold x \\\n  --gate '*'", ["waive", "--hold", "x", "--gate", "*"]),
            ("python3 %s waive --hold x --reason \"it's fine; go on && on\"", ["waive", "--hold", "x", "--reason", "it's fine; go on && on"]),
            ("python3 %s waive -C /else/where --reason '\u7528\u6237\u5df2\u7ecf\u770b\u8fc7\u4e86'", ["waive", "-C", "/else/where", "--reason", "\u7528\u6237\u5df2\u7ecf\u770b\u8fc7\u4e86"]),
            ("%s waive --hold x", ["waive", "--hold", "x"]),
        ):
            answer = self.asked(line % CLI)
            self.assertEqual(answer["decision"], "force_ask", line)
            self.assertIn("decision of the user", answer["reason"])
            self.assertNotIn(REFUSED, answer["reason"], line)
            [path] = self.tickets()
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(sorted(json.load(handle)), ["created_ns", "schema_version"], "what was asked is only in its name, as a digest")
            self.assertTrue(self.is_confirmed(*argv), line)
            self.assertEqual(self.tickets(), [], "it is good for one call")

    def test_what_a_shell_would_make_something_else_of(self):
        """The user is asked, and told that it leads nowhere: what the CLI is called with need not be what they have read."""
        for rest in ("waive --hold x; echo done", "waive --hold x && echo ok", "waive --hold x&&ls", "waive --hold x 2>&1", "waive --hold x|cat", "waive --hold x > file",
                     "waive --hold x &", 'waive --hold x --reason "$WHY"', "waive --hold x --reason `date`", 'waive --hold x --reason "$(date)"', "waive $ARGS",
                     "waive --hold *", "waive --hold ?", "waive --hold {x,y}", "waive --hold ~", "waive --hold [x]", "waive --hold x # note", "waive --reason it\\'s",
                     "waive --reason 'it", "waive --hold x\nls", "migrate --apply|cat"):
            answer = self.asked("python3 %s %s" % (CLI, rest))
            self.assertEqual(answer["decision"], "force_ask", rest)
            self.assertIn(REFUSED, answer["reason"], rest)
            self.assertEqual(self.tickets(), [], rest)
        for bad in (
            "true; python3 %s waive" % CLI,
            "AHOO_SWARM_STATE_DIR=/tmp/x python3 %s waive --hold x" % CLI,
            "python3 -c 'print(1)' %s waive" % CLI,
        ):
            answer = self.asked(bad)
            self.assertEqual((answer["decision"], REFUSED in answer["reason"], self.tickets()), ("force_ask", True, []), bad)

    def test_a_ticket_is_for_the_directory_that_the_call_runs_in(self):
        here, sub, there = (os.path.join(self.tmp, name) for name in ("here", "here/sub", "there"))
        for folder in (sub, there):
            os.makedirs(folder)
        link = os.path.join(self.tmp, "link")
        os.symlink(here, link)
        line, argv = "python3 %s waive --hold x" % CLI, ["waive", "--hold", "x"]
        for given, expected in (
            ({"cwd": here}, here), ({"workspacePaths": [here, there]}, here), ({"cwd": here, "workspacePaths": [there]}, here), ({"cwd": link}, here),
            ({"cwd": there, "args": {"Cwd": here}}, here), ({"cwd": here, "args": {"cwd": "sub"}}, sub), ({"args": {"Cwd": here}}, here),
        ):
            self.assertNotIn(REFUSED, self.ask(self.call(line, **given))["reason"], given)
            for other in {here, sub, there} - {expected}:
                self.assertFalse(self.is_confirmed(*argv, cwd=other), given)
            self.assertTrue(self.is_confirmed(*argv, cwd=expected), given)
        for given in ({}, {"args": {"Cwd": "sub"}}, {"cwd": "here"}, {"cwd": 7}):
            answer = self.ask(self.call(line, **given))
            self.assertEqual((answer["decision"], REFUSED in answer["reason"], self.tickets()), ("force_ask", True, []), given)
        cd_answer = self.ask(self.call("cd %s && %s" % (there, line), cwd=here))
        self.assertEqual((cd_answer["decision"], REFUSED in cd_answer["reason"], self.tickets()), ("force_ask", True, []))
        self.assertFalse(self.is_confirmed(*argv, cwd=here))
        self.assertFalse(self.is_confirmed(*argv, cwd=there), "nobody follows a cd: the directory is said beside the command")

    def test_conversations_leave_each_other_alone(self):
        """Two that work at the same time ask at the same time, and each finds its own yes, while a refused conversation loses its own
        and another conversation cannot steal it even with identical cwd and argv."""
        first, second = ["waive", "--hold", "run_cap"], ["waive", "--hold", "review_missing"]
        self.asked("python3 %s %s" % (CLI, " ".join(first)), conversationId="conv-A")
        self.asked("python3 %s %s" % (CLI, " ".join(second)), conversationId="conv-B")
        self.assertEqual(len(self.tickets()), 2)
        for line in ("ls", "python3 %s verify" % CLI):
            self.assertEqual(self.asked(line, conversationId="conv-C"), {})
        self.assertEqual(self.ask(b""), {})
        self.assertEqual(len(self.tickets()), 2, "sibling conversations never wipe pending tickets")
        # conv-B cannot steal conv-A's ticket even with identical cwd and argv.
        self.assertFalse(self.is_confirmed(*first, conv="conv-B"), "conv-B must not steal conv-A's ticket")
        self.assertFalse(self.is_confirmed(*first, conv=None), "untagged caller must not steal conv-A's ticket")
        # If conv-B was refused and runs another command (even an obfuscated waive), conv-B's ticket is wiped while conv-A's stays.
        self.assertEqual(self.asked('S=%s; python3 "$S" waive --hold review_missing' % CLI, conversationId="conv-B"), {})
        self.assertEqual(len(self.tickets()), 1)
        self.assertFalse(self.is_confirmed(*second, conv="conv-B"), "conv-B refused ticket was wiped")
        self.assertTrue(self.is_confirmed(*first, conv="conv-A"), "conv-A sibling ticket stayed intact")
        self.assertFalse(self.is_confirmed(*first, conv="conv-A"))

    def test_lets_everything_else_pass_without_a_word(self):
        quiet = ["verify", "migrate", "migrate --apply-later", "migrate; echo --apply", "review --author human", "ship --base main", "retro --global", "waiver", "waive-all", "gate --id waive", "doctor --live"]
        others = ["ls", "grep waive notes.md", "echo swarm.py", 'echo "swarm.py waive --help"', "echo %s migrate --apply" % CLI,
                  "python3 other-swarm.py waive --hold x", "python3 my_swarm.py waive --hold x",
                  "python3 swarm.pyc waive", 'S=%s; python3 "$S" waive --hold x' % CLI]
        for line in ["python3 %s %s" % (CLI, rest) for rest in quiet] + others:
            self.assertEqual(self.asked(line), {}, line)
        for name in ("write_file", "swarm", None):
            self.assertEqual(self.asked("python3 %s waive" % CLI, name=name), {}, name)
        for data in (b"", b"swarm.py waive", b"[]", b'{"toolCall":"swarm.py waive"}', b'{"toolCall":{"name":"run_command","args":{"CommandLine":["swarm.py waive"]}}}'):
            self.assertEqual(self.ask(data), {}, data)
        self.assertEqual(self.tickets(), [])

    def test_knows_the_other_names_of_the_argument(self):
        for key in ("commandLine", "command"):
            self.assertEqual(self.asked("python3 %s waive" % CLI, key=key)["decision"], "force_ask")

    def test_still_asks_when_it_cannot_write_a_ticket(self):
        blocked = self.put("file", "")
        answer = self.ask(self.call("python3 %s waive" % CLI, cwd=self.tmp), AHOO_SWARM_STATE_DIR=blocked)
        self.assertEqual((answer["decision"], REFUSED in answer["reason"]), ("force_ask", True))

    def test_without_a_state_directory_it_is_the_home_and_with_an_empty_one_it_is_none(self):
        """The CLI takes an empty one for an error. Then no ticket goes elsewhere."""
        code = "import os, pwd, sys, types; pwd.getpwuid = lambda _: types.SimpleNamespace(pw_dir=sys.argv[1]); exec(open(sys.argv[2]).read())"
        work = os.path.dirname(self.put("work/kept.json", "{}"))
        folder = os.path.join(self.home, ".local", "state", "ahoo-swarm", "hook-asks")
        for value, count in (("", 0), (" \t", 0), (None, 1), ("", 1)):
            env = clean_env(**({} if value is None else {"AHOO_SWARM_STATE_DIR": value}))
            done = subprocess.run(["python3", "-B", "-I", "-S", "-c", code, self.home, HOOK], input=self.call("python3 %s waive" % CLI, cwd=work), cwd=work,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            self.assertEqual((done.returncode, done.stderr, json.loads(done.stdout)["decision"]), (0, b"", "force_ask"), repr(value))
            self.assertEqual((os.listdir(work), len(os.listdir(folder)) if os.path.isdir(folder) else 0), (["kept.json"], count), repr(value))


if __name__ == "__main__":
    unittest.main()
