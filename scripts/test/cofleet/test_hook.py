import sys; sys.dont_write_bytecode = True
import json
import os
import subprocess
import unittest

from _support import HOOK, TempCase, clean_env, tree_hash

CLI = "/opt/plugins/cofleet/cli/cofleet.py"


class Hook(TempCase):
    def ask(self, data, **env):
        """The answer to an event. Whatever that is, the hook ends well, says nothing else, and leaves every file as it is."""
        before = tree_hash(self.tmp)
        done = subprocess.run(["python3", "-B", "-I", "-S", HOOK], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.tmp,
                              env=clean_env(**dict({"COFLEET_STATE_DIR": self.state, "HOME": self.home}, **env)))
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        self.assertEqual(tree_hash(self.tmp), before)
        return json.loads(done.stdout)

    def call(self, line, name="run_command", key="CommandLine", **event):
        return json.dumps(dict(event, toolCall={"name": name, "args": {key: line}})).encode()

    def asked(self, line, **event):
        return self.ask(self.call(line, **event))

    def test_asks_for_every_waiver(self):
        for line in (
            "python3 -B -I %s waive --hold run_cap --reason 'x y z'", "%s waive --hold x", "python3 '%s' waive --hold x", 'python3 "%s"   waive   --hold x ',
            "python3 %s 'waive' --hold x", "python3 %s \\\n  waive --hold x \\\n  --gate '*'", "python3 %s waive", "python3 %s waive --reason '\u7528\u6237\u5df2\u7ecf\u770b\u8fc7\u4e86'",
        ):
            answer = self.asked(line % CLI)
            self.assertEqual(sorted(answer), ["decision", "reason"], line)
            self.assertEqual(answer["decision"], "force_ask", line)
            self.assertIn("decision of the user", answer["reason"])

    def test_asks_also_when_something_is_around_it(self):
        """The user reads the whole line, so they are asked rather once too often."""
        for line in ("python3 %s waive --hold x; echo done", "python3 %s waive --hold x 2>&1", "python3 %s waive --hold x|cat", "true; python3 %s waive",
                     "cd /else/where && python3 %s waive --hold x", "COFLEET_STATE_DIR=/tmp/x python3 %s waive --hold x", "echo $(python3 %s waive --hold x)",
                     'python3 %s waive --hold x --reason "$WHY"', "python3 %s waive --hold x\nls", "echo %s waive"):
            self.assertEqual(self.asked(line % CLI)["decision"], "force_ask", line)

    def test_lets_everything_else_pass_without_a_word(self):
        quiet = ["verify", "review --author human", "ship --base main", "retro --global", "waiver", "waive-all", "gate --id waive", "doctor --live"]
        others = ["ls", "", "grep waive notes.md", "echo cofleet.py", "python3 other-cofleet.py waive --hold x", "python3 my_cofleet.py waive --hold x", "python3 cofleet.pyc waive"]
        for line in ["python3 %s %s" % (CLI, rest) for rest in quiet] + others:
            self.assertEqual(self.asked(line), {}, line)
        for name in ("write_file", "swarm", None):
            self.assertEqual(self.asked("python3 %s waive" % CLI, name=name), {}, name)
        for data in (b"", b"\xff", b"cofleet.py waive", b"[]", b"7", b'{"toolCall":"cofleet.py waive"}', b'{"toolCall":{"name":"run_command","args":"cofleet.py waive"}}',
                     b'{"toolCall":{"name":"run_command","args":{"CommandLine":["cofleet.py waive"]}}}', b'{"toolCall":{"name":"run_command","args":{}}}'):
            self.assertEqual(self.ask(data), {}, data)

    def test_knows_the_other_names_of_the_argument(self):
        for key in ("commandLine", "command"):
            self.assertEqual(self.asked("python3 %s waive" % CLI, key=key)["decision"], "force_ask")

    def test_two_conversations_have_nothing_to_do_with_each_other(self):
        """It keeps nothing, so nothing of one lane can be used up or cleared away by another."""
        for conversation in ("conv-A", "conv-B", "conv-A"):
            self.assertEqual(self.asked("python3 %s waive --hold x" % CLI, conversationId=conversation, cwd=self.tmp)["decision"], "force_ask")
            self.assertEqual(self.asked("ls", conversationId=conversation, cwd=self.tmp), {})
        self.assertEqual(os.listdir(self.state), [])

    def test_a_place_that_cannot_be_written_is_no_matter(self):
        for state in (self.put("file", ""), "", "/dev/null/x"):
            self.assertEqual(self.ask(self.call("python3 %s waive" % CLI), COFLEET_STATE_DIR=state)["decision"], "force_ask")


if __name__ == "__main__":
    unittest.main()
