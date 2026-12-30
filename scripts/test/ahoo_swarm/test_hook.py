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

    def call(self, line, name="run_command", key="CommandLine", args=None, **event):
        given = {key: line}
        given.update(args or {})
        return json.dumps(dict(event, toolCall={"name": name, "args": given})).encode()

    def tickets(self):
        folder = os.path.join(self.state, "hook-tickets")
        return sorted(os.path.join(folder, name) for name in os.listdir(folder)) if os.path.isdir(folder) else []

    def ticket(self):
        """The only one that there is."""
        [path] = self.tickets()
        with open(path, encoding="utf-8") as handle:
            return json.load(handle)

    def test_asks_for_every_decision_of_the_user(self):
        lines = {
            "waive": "python3 -B -I %s waive --hold run_cap --reason 'x y z'" % CLI,
            "consent": "cd /repo && python3 -B -I %s consent grant" % CLI,
            "migrate": "python3 %s migrate --apply" % CLI,
            "ship": "python3 -B -I %s ship --base main --waive-overlap 'user approved overlap'" % CLI,
        }
        lines_too = ["python3 '%s' waive --hold x" % CLI, 'python3 "%s"   consent revoke' % CLI, "python3 %s \\\n  waive --hold x" % CLI,
                     "python3 %s migrate --verbose --apply" % CLI, "python3 %s consent grant; echo done" % CLI, "ls;swarm.py waive&&ls",
                     "python3 %s migrate --apply|cat" % CLI, "swarm.py waive", "python3 %s ship --waive-overlap=reason-is-long" % CLI]
        for line in [*lines_too, *lines.values()]:
            answer = self.ask(self.call(line))
            self.assertEqual(answer["decision"], "force_ask", line)
            self.assertIn("decision of the user", answer["reason"])
            self.assertEqual(self.ticket()["command_line"], line, "the one before is gone")
        self.assertEqual((self.ticket()["schema_version"], self.ticket()["subcommand"]), (1, "ship"))
        [path] = self.tickets()
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)

    def test_a_ticket_says_where_the_command_was_to_run(self):
        line = "python3 %s consent grant" % CLI
        for given, expected in (
            ({}, None), ({"cwd": "/a"}, "/a"), ({"workspacePaths": ["/w", "/v"]}, "/w"), ({"cwd": "/a", "workspacePaths": ["/w"]}, "/a"),
            ({"cwd": "/a", "args": {"Cwd": "/b"}}, "/b"), ({"cwd": "/a", "args": {"cwd": "sub"}}, "/a/sub"), ({"args": {"Cwd": "sub"}}, None),
        ):
            self.ask(self.call(line, **given))
            self.assertEqual(self.ticket()["cwd"], expected, given)
        self.assertEqual(self.ask(self.call(line, cwd=7))["decision"], "force_ask", "it still asks")
        self.assertEqual(self.tickets(), [])

    def test_whatever_is_run_next_clears_the_ticket(self):
        """Nobody tells the hook that the user said no. What is run after that must not find a yes."""
        waive = self.call("python3 %s waive --hold x" % CLI)
        hidden = 'S=%s; python3 "$S" waive --hold x' % CLI
        for after in (self.call("ls"), self.call(hidden), self.call("python3 %s verify" % CLI), b"", b"[]"):
            self.ask(waive)
            self.assertEqual(self.ticket()["subcommand"], "waive")
            self.assertEqual(self.ask(after), {})
            self.assertEqual(self.tickets(), [], after)

    def test_a_ticket_that_cannot_be_deleted_keeps_no_other(self):
        stuck = os.path.join(self.state, "hook-tickets", "0.json")
        os.makedirs(stuck)  # nobody unlinks a directory
        self.ask(self.call("python3 %s waive" % CLI))
        self.assertEqual(len(self.tickets()), 2)
        self.assertEqual(self.ask(self.call("ls")), {})
        self.assertEqual(self.tickets(), [stuck])

    def test_lets_everything_else_pass_without_a_word(self):
        quiet = ["verify", "consent status", "consent status; ls", "migrate", "migrate; echo --apply", "migrate --apply-later", "review --author human",
                 "ship --base main", "ship --base main; echo --waive-overlap", "ship --waive-overlap-later", "retro --global",
                 "waiver", "waive-all", "consent-form", "gate --id waive"]
        others = ["ls", "grep waive notes.md", "echo swarm.py", "python3 other-swarm.py waive --hold x", "python3 my_swarm.py consent grant",
                  "python3 swarm.pyc waive", 'S=%s; python3 "$S" consent grant' % CLI]
        for line in ["python3 %s %s" % (CLI, rest) for rest in quiet] + others:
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

    def test_without_a_state_directory_it_is_the_home_and_with_an_empty_one_it_is_none(self):
        """The CLI takes an empty one for an error. Then no ticket goes elsewhere, and nothing is cleared elsewhere either."""
        code = "import os, pwd, sys, types; pwd.getpwuid = lambda _: types.SimpleNamespace(pw_dir=sys.argv[1]); exec(open(sys.argv[2]).read())"
        work = os.path.dirname(self.put("work/kept.json", "{}"))
        folder = os.path.join(self.home, ".local", "state", "ahoo-swarm", "hook-tickets")
        for value, count in (("", 0), (" \t", 0), (None, 1), ("", 1)):
            env = clean_env(**({} if value is None else {"AHOO_SWARM_STATE_DIR": value}))
            done = subprocess.run(["python3", "-B", "-I", "-S", "-c", code, self.home, HOOK], input=self.call("python3 %s waive" % CLI), cwd=work,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            self.assertEqual((done.returncode, done.stderr, json.loads(done.stdout)["decision"]), (0, b"", "force_ask"), repr(value))
            self.assertEqual((os.listdir(work), len(os.listdir(folder)) if os.path.isdir(folder) else 0), (["kept.json"], count), repr(value))


    def test_multi_conversation_isolates_tickets(self):
        """A command in conversation B must not clear an active confirmation ticket for conversation A."""
        waive_a = self.call("python3 %s waive --hold run_cap --reason 'lane a'" % CLI, conversationId="conv-A")
        consent_b = self.call("python3 %s consent grant" % CLI, conversation_id="conv-B")
        self.assertEqual(self.ask(waive_a)["decision"], "force_ask")
        self.assertEqual(self.ticket()["conversation_id"], "conv-A")

        # Conversation B running an unrelated command preserves conversation A's ticket.
        self.assertEqual(self.ask(self.call("ls", conversationId="conv-B")), {})
        self.assertEqual(len(self.tickets()), 1)
        self.assertEqual(self.ticket()["conversation_id"], "conv-A")

        # Conversation B requesting confirmation leaves its own ticket alongside A's.
        self.assertEqual(self.ask(consent_b)["decision"], "force_ask")
        self.assertEqual(len(self.tickets()), 2)

        # Conversation A running an unrelated command drops only A's ticket, keeping B's.
        self.assertEqual(self.ask(self.call("git status", conversationId="conv-A")), {})
        self.assertEqual(self.ticket()["conversation_id"], "conv-B")
        self.assertEqual(self.ticket()["subcommand"], "consent")

        # Unscoped command (no conversationId) falls back to global drop for single-session compatibility.
        self.assertEqual(self.ask(self.call("ls")), {})
        self.assertEqual(self.tickets(), [])


if __name__ == "__main__":
    unittest.main()
