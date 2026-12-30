import sys; sys.dont_write_bytecode = True
import json
import os
import stat
import subprocess
import unittest

from _support import HOOK, TempCase, clean_env

CLI = "/opt/plugins/ahoo-swarm/cli/swarm.py"


class Hook(TempCase):
    def ask(self, data, **env):
        done = subprocess.run(["python3", "-B", "-I", "-S", HOOK], input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=clean_env(**dict({"AHOO_SWARM_STATE_DIR": self.state}, **env)))
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        return json.loads(done.stdout)

    def call(self, line, name="run_command", key="CommandLine"):
        return json.dumps({"toolCall": {"name": name, "args": {key: line}}}).encode()

    def tickets(self):
        folder = os.path.join(self.state, "hook-tickets")
        return sorted(os.path.join(folder, name) for name in os.listdir(folder)) if os.path.isdir(folder) else []

    def test_asks_for_every_decision_of_the_user(self):
        lines = {
            "waive": "python3 -B -I %s waive --hold run_cap --reason 'x y z'" % CLI,
            "consent": "cd /repo && python3 -B -I %s consent grant" % CLI,
            "migrate": "python3 %s migrate --apply" % CLI,
        }
        lines_too = ["python3 '%s' waive --hold x" % CLI, 'python3 "%s"   consent revoke' % CLI, "python3 %s \\\n  waive --hold x" % CLI,
                     "python3 %s migrate --verbose --apply" % CLI]
        for line in [*lines.values(), *lines_too]:
            answer = self.ask(self.call(line))
            self.assertEqual(answer["decision"], "force_ask", line)
            self.assertIn("decision of the user", answer["reason"])
        self.assertEqual(len(self.tickets()), 7)
        with open(self.tickets()[0], encoding="utf-8") as handle:
            ticket = json.load(handle)
        self.assertEqual((ticket["schema_version"], ticket["subcommand"], ticket["command_line"]), (1, "waive", lines["waive"]))
        for path in self.tickets():
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(self.tickets()[0])).st_mode), 0o700)

    def test_lets_everything_else_pass_without_a_word(self):
        quiet = ["verify", "consent status", "migrate", "migrate; echo --apply", "review --author human", "waiver", "gate --id waive"]
        for line in ["python3 %s %s" % (CLI, rest) for rest in quiet] + ["ls", "grep waive notes.md", "echo swarm.py"]:
            self.assertEqual(self.ask(self.call(line)), {}, line)
        for name in ("write_file", "swarm", None):
            self.assertEqual(self.ask(self.call("python3 %s waive" % CLI, name=name)), {}, name)
        for data in (b"", b"swarm.py waive", b"[]", b'{"toolCall":"swarm.py waive"}', b'{"toolCall":{"name":"run_command","args":{"CommandLine":["swarm.py waive"]}}}'):
            self.assertEqual(self.ask(data), {}, data)
        self.assertEqual(self.tickets(), [])

    def test_knows_the_other_names_of_the_argument(self):
        for key in ("commandLine", "command"):
            self.assertEqual(self.ask(self.call("python3 %s waive" % CLI, key=key))["decision"], "force_ask")

    def test_still_asks_when_it_cannot_write_a_ticket(self):
        blocked = self.put("file", "")
        self.assertEqual(self.ask(self.call("python3 %s waive" % CLI), AHOO_SWARM_STATE_DIR=blocked)["decision"], "force_ask")


if __name__ == "__main__":
    unittest.main()
