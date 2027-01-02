import sys; sys.dont_write_bytecode = True
import io
import json
import os
import subprocess
import threading
import unittest
from unittest import mock

import _support as sup
import test_dashboard
from cofleet import base, config, dashboard, gitio, mcp_app, proc
from cofleet.base import SwarmError

CLI_DIR = os.path.dirname(sup.CLI)
SERVER = os.path.join(CLI_DIR, "mcp_server.py")
URI = "ui://cofleet/dashboard-v1.html"


class Client:
    """The server as a host starts it, which is asked one thing after the other."""

    def __init__(self, case, cwd):
        env = sup.clean_env(**{key: os.environ[key] for key in ("COFLEET_STATE_DIR", "COFLEET_CONFIG_DIR", "HOME", "TMPDIR", "PATH")})
        self.case, self.count = case, 0
        self.child = subprocess.Popen(["python3", "-B", "-I", "-S", "-u", SERVER], cwd=cwd, env=env,
                                      stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.guard = threading.Timer(90, self.child.kill)  # so that no answer ends the test, and does not stop it
        self.guard.start()
        case.addCleanup(self.stop)

    def stop(self):
        self.guard.cancel()
        if self.child.poll() is None:
            self.child.kill()
        self.child.wait()
        for pipe in (self.child.stdin, self.child.stdout, self.child.stderr):
            pipe.close()

    def write(self, line):
        self.child.stdin.write(line + b"\n")
        self.child.stdin.flush()

    def read(self):
        line = self.child.stdout.readline()
        self.case.assertTrue(line.endswith(b"\n"), "the server has ended: %s" % line)
        return json.loads(line)

    def ask(self, method, **params):
        """The whole answer to a request."""
        self.count += 1
        self.write(json.dumps({"jsonrpc": "2.0", "id": self.count, "method": method, "params": params}).encode())
        answer = self.read()
        self.case.assertEqual((answer["jsonrpc"], answer["id"]), ("2.0", self.count))
        return answer

    def result(self, method, **params):
        answer = self.ask(method, **params)
        self.case.assertNotIn("error", answer)
        return answer["result"]

    def tool(self, name, **arguments):
        return self.result("tools/call", name=name, arguments=arguments)

    def end(self):
        """What is left on stdout and stderr when the host goes away."""
        self.child.stdin.close()
        rest = self.child.stdout.read(), self.child.stderr.read()
        self.case.assertEqual(self.child.wait(), 0)
        return rest


class Spoken(test_dashboard.Board):
    """What goes over the pipes."""

    def test_the_host_and_the_server_agree(self):
        client = Client(self, self.repo)
        for asked, said in (("2025-06-18", "2025-06-18"), ("2024-11-05", "2024-11-05"), ("1999-01-01", "2025-06-18")):
            result = client.result("initialize", protocolVersion=asked, capabilities={}, clientInfo={"name": "host", "version": "1"})
            self.assertEqual(result, {
                "protocolVersion": said, "capabilities": {"tools": {"listChanged": False}, "resources": {"listChanged": False}},
                "serverInfo": {"name": "cofleet-dashboard", "version": base.cli_version()}})
        for method in ("notifications/initialized", "notifications/cancelled", "notifications/unknown"):
            client.write(json.dumps({"jsonrpc": "2.0", "method": method, "params": {"requestId": 1}}).encode())
        client.write(b"")
        self.assertEqual(client.result("ping"), {}, "nothing was said to the notifications")
        self.assertEqual(client.end(), (b"", b""))

    def test_what_is_no_request_does_not_end_it(self):
        client = Client(self, self.repo)
        for line, code in ((b"{", -32700), (b"\xff", -32700), (b"[]", -32600), (b'{"id":1,"method":"ping"}', -32600),
                           (b'{"jsonrpc":"2.0","id":null,"method":"ping"}', -32600), (b'{"jsonrpc":"2.0","id":1,"method":7}', -32600)):
            client.write(line)
            answer = client.read()
            self.assertEqual((answer["id"], answer["error"]["code"]), (None, code), line)
        self.assertEqual(client.ask("tools/unknown")["error"]["code"], -32601)
        self.assertEqual(client.ask("tools/call", name="write_dashboard", arguments={})["error"]["code"], -32601)
        self.assertEqual(client.ask("tools/call")["error"]["code"], -32601)
        client.write(b'{"jsonrpc":"2.0","id":"x","method":"ping","params":[1]}')
        self.assertEqual(client.read()["error"]["code"], -32602)
        self.assertEqual(client.result("ping"), {})

    def test_the_page(self):
        client = Client(self, self.repo)
        about = {"uri": URI, "mimeType": "text/html;profile=mcp-app", "_meta": {"ui": {"prefersBorder": False}}}
        self.assertEqual(client.result("resources/list"), {"resources": [dict(about, name="CoFleet Dashboard")]})
        with open(os.path.join(CLI_DIR, "ui", "dashboard.html"), encoding="utf-8") as handle:
            page = handle.read()
        self.assertEqual(client.result("resources/read", uri=URI), {"contents": [dict(about, text=page)]})
        for uri in ("ui://cofleet/other.html", "file:///etc/passwd", None):
            self.assertEqual(client.ask("resources/read", uri=uri)["error"]["code"], -32602, uri)

    def test_the_tools(self):
        tools = {tool["name"]: tool for tool in Client(self, self.repo).result("tools/list")["tools"]}
        self.assertEqual({name: tool["_meta"] for name, tool in tools.items()}, {
            "open_dashboard": {"ui": {"resourceUri": URI}, "com.google.antigravity/ui": {
                "entrypoints": [{"type": "aux_pane", "title": "CoFleet", "hideFloatingComposer": True}]}},
            "show_summary": {"ui": {"resourceUri": URI}}, "read_live": {"ui": {"visibility": ["app"]}}, "read_dashboard": {"ui": {"visibility": ["app"]}}})
        self.assertEqual({name: list(tool["inputSchema"]["properties"]) for name, tool in tools.items()}, {
            "open_dashboard": ["cwd", "base", "redact"], "show_summary": ["cwd", "base", "redact"], "read_live": ["cwd", "redact"],
            "read_dashboard": ["cwd", "base", "redact", "force"]})
        for tool in tools.values():
            self.assertNotIn("required", tool["inputSchema"], "the host opens the pane without any argument")
            self.assertEqual((tool["annotations"]["readOnlyHint"], tool["annotations"]["destructiveHint"]), (True, False))
            self.assertNotRegex(tool["title"] + " " + tool["description"], r"(?i)\bgates?\b", "nothing of them is counted")

    def test_it_shows_what_the_command_shows(self):
        self.review(found=[sup.finding(file="src/app.py")])
        client, told = Client(self, self.repo), self.ok("dashboard", "--json").result()
        for name, view, given in (("open_dashboard", "pane", {}), ("show_summary", "card", {"base": "main"})):
            result = client.tool(name, **given)
            data = result["structuredContent"]
            self.assertEqual((data["view"], data["cwd"], data["base"], "isError" in result), (view, self.repo, given.get("base"), False))
            self.assertEqual({key: data["dashboard"][key] for key in told if key != "generated_ns"},
                             {key: value for key, value in told.items() if key != "generated_ns"})
            self.assertEqual(result["content"], [{"type": "text", "text": dashboard.render(data["dashboard"])}])

        data = client.tool("read_dashboard", force=True)["structuredContent"]
        self.assertEqual((set(data), data["cwd"]), ({"cwd", "base", "repos", "dashboard", "evidence"}, self.repo), "the page knows which view it is")
        live = client.tool("read_live")["structuredContent"]
        self.assertEqual((live["schema"], live["repo_id"], live["runs"], live["corrupt_receipts"]), (dashboard.LIVE_SCHEMA, sup.REPO_ID, [], 0))
        self.assertEqual(live["newest_receipt_ns"], data["evidence"]["newest_receipt_ns"])
        self.assertEqual(client.end(), (b"", b""))

    def test_it_makes_and_changes_nothing(self):
        self.fake_claude()
        os.rmdir(self.state)
        for is_used in (False, True):
            if is_used:
                self.review(found=[sup.finding(file="src/app.py")])
                self.crash(self.repo)
                self.ship()
            self.put(os.path.join(self.repo, "left.txt"), "x\n")
            before = sup.tree_hash(self.tmp, CLI_DIR)
            client = Client(self, self.repo)
            client.result("initialize", protocolVersion="2025-06-18")
            client.result("resources/read", uri=URI)
            for name in ("open_dashboard", "show_summary", "read_live", "read_dashboard"):
                for redact in (False, True):
                    self.assertNotIn("isError", client.tool(name, redact=redact))
            self.assertTrue(client.tool("open_dashboard", cwd=self.home)["isError"])
            self.assertEqual(client.end(), (b"", b""))
            self.assertEqual(sup.tree_hash(self.tmp, CLI_DIR), before)
            self.assertEqual(os.path.exists(self.state), is_used)
        self.assertEqual(self.calls(), [], "nobody was asked")


class Inside(test_dashboard.Board):
    """The same without a process around it."""

    def setUp(self):
        super().setUp()
        self.out = io.BytesIO()
        self.server = mcp_app.Server(self.out)

    def call(self, name, **arguments):
        return self.server.call({"name": name, "arguments": dict({"cwd": self.repo}, **arguments)})

    def failed(self, name, **arguments):
        result = self.call(name, **arguments)
        self.assertTrue(result["isError"])
        data = result["structuredContent"]
        self.assertEqual(result["content"], [{"type": "text", "text": "error[%s]: %s" % (data["error"], data["message"])}])
        return data["error"], data["message"]

    def test_a_look_at_the_runs_asks_no_git(self):
        self.call("open_dashboard")
        gate = self.gate()
        refused = AssertionError("this asks another program")
        with mock.patch.object(proc, "capture", side_effect=refused), mock.patch.object(proc, "spawn", side_effect=refused):
            live = self.call("read_live")["structuredContent"]
        self.assertEqual([(run["run_id"], run["state"]) for run in live["runs"]], [(gate, "running")])

    def test_every_new_receipt_is_news(self):
        newest = lambda: self.call("read_live")["structuredContent"]["newest_receipt_ns"]
        seen = [newest()]
        for more in (self.review, self.ship, lambda: self.ok("main-broken", "arm", "--reason", sup.REASON)):
            more()
            seen.append(newest())
        self.assertIsNone(seen[0])
        self.assertEqual(seen[1:], sorted(set(seen[1:])), "each is later than the one before")
        data = self.call("read_dashboard")["structuredContent"]
        self.assertEqual(data["evidence"]["newest_receipt_ns"], seen[-1], "so the page sees that it is up to date")

    def test_what_stands_beside_the_dashboard(self):
        """How often the user has let something go, and when the last receipt came. That of a gate is news like any other, and counted nowhere."""
        evidence = lambda: self.call("read_dashboard", force=True)["structuredContent"]["evidence"]
        written_ns = lambda path: int(os.path.basename(path)[:20])
        self.assertEqual(evidence(), {"waivers": 0, "newest_receipt_ns": None})
        subject = gitio.load_subject(gitio.open_repo(self.repo), None).data
        for outcome in ("passed", "failed", "timeout"):
            path = self.store.append("gate", subject, {
                "gate_id": "unit", "scope": "head", "authority": "base_config", "config_oid": None, "argv": ["true"], "tested_tree": None,
                "outcome": outcome, "child_exit": None, "timeout_sec": 60, "duration_ms": 1000, "cleanup": "confirmed", "log_path": None, "log_sha256": None})
        self.assertEqual(evidence(), {"waivers": 0, "newest_receipt_ns": written_ns(path)})
        for waivers in (1, 2):
            path = self.store.append("waiver", subject, {
                "hold": "coverage_gap", "finding_uids": [], "gate_ids": [], "reason": sup.REASON, "confirmation": {"method": "tty", "at_ns": 1}})
            self.assertEqual(evidence(), {"waivers": waivers, "newest_receipt_ns": written_ns(path)})

    def test_what_the_page_reads_is_there(self):
        """The page is tried with data by hand, so this holds that the real one has the same names."""
        uids = self.review(found=[sup.finding(file="src/app.py")])
        self.ship()
        self.gate()
        self.spoil()
        data = self.call("open_dashboard")["structuredContent"]
        found = data["dashboard"]
        [lane], [run] = found["lanes"], found["live"]["runs"]
        for where, names in (
            (data, "view cwd base dashboard evidence"), (data["evidence"], "waivers newest_receipt_ns"),
            (found, "decisions lanes live corrupt_receipts unscanned_branches target spend delivery health unmerged_shipped repo_id redacted generated_ns"),
            (found["target"], "ref tip"), (found["health"], "anomalies"), (found["decisions"][0], "kind lane_id text"),
            (found["spend"], "total_usd estimated_partial_usd uncosted_runs lost_runs is_lower_bound"),
            (found["delivery"], "shipped_prs merged_prs first_push_green_rate"), (found["unmerged_shipped"][0], "pr_number branch head_sha"),
            (lane, "lane_id kind branch path worktree_id head_sha stage risk dirty ahead holds error blocking_trees rework_limit findings next_actions runs"),
            (lane["findings"][0], "uid severity file line title family"), (lane["next_actions"][0], "action"),
            (run, "run_id kind state backend mode gate_id branch worktree_id elapsed_sec quiet_sec"),
        ):
            self.assertEqual(set(names.split()) - set(where), set())
        self.assertEqual([one["uid"] for one in lane["findings"]], uids)

    def test_an_error_is_told_and_nothing_ends(self):
        for name in ("open_dashboard", "show_summary", "read_live", "read_dashboard"):
            code, message = self.failed(name, cwd=self.home)
            self.assertEqual((code, self.home in message), ("usage", True), name)
            for more in ({"cwd": os.path.join(self.tmp, "away")}, {"cwd": ""}, {"cwd": 1}, {"redact": "yes"}, {"redcat": True}):
                self.assertEqual(self.failed(name, **more)[0], "usage", more)
        self.assertEqual(self.server.call({"name": "read_live", "arguments": []})["structuredContent"]["error"], "usage")
        for error, text in ((PermissionError(13, "Permission denied", "/a/secret"), "PermissionError (Permission denied) in "), (ValueError("secret"), "ValueError in ")):
            with mock.patch.object(config, "load_user_config", side_effect=error):
                code, message = self.failed("read_dashboard", force=True)
            self.assertEqual((code, message.startswith(text), "secret" in message), ("internal", True, False), message)
        self.assertNotIn("isError", self.call("read_dashboard"), "the next look works")

    def test_no_name_gets_out(self):
        self.review(found=[sup.finding(file="src/app.py")])
        self.ship()
        self.gate("secret-gate", "feat/x")
        self.spoil()
        names = (self.tmp, sup.REPO_ID, "feat/x", "secret-gate", "src/app.py", "It breaks")
        plain, told = ("".join(json.dumps(self.call(name, redact=redact)) for name in ("open_dashboard", "show_summary", "read_live", "read_dashboard"))
                       for redact in (False, True))
        for name in names:
            self.assertIn(name, plain, "or the test says nothing")
            self.assertNotIn(name, told)
        for more in ({"cwd": self.home}, {"cwd": os.path.join(self.tmp, "away")}, {"base": 7}, {self.tmp: 1}):
            self.assertNotIn(self.tmp, "".join(self.failed("open_dashboard", redact=True, **more)))

    def test_a_ping_need_not_wait_for_git(self):
        begun, goes_on, examine = threading.Event(), threading.Event(), dashboard.examine
        self.addCleanup(goes_on.set)

        def slow(*given):
            begun.set()
            goes_on.wait(60)
            return examine(*given)

        said = lambda: [json.loads(line)["id"] for line in self.out.getvalue().splitlines()]
        call = {"jsonrpc": "2.0", "id": "slow", "method": "tools/call", "params": {"name": "read_dashboard", "arguments": {"cwd": self.repo}}}
        with mock.patch.object(dashboard, "examine", slow):
            self.server.take(json.dumps(call).encode())
            self.assertTrue(begun.wait(60))
            self.server.take(b'{"jsonrpc":"2.0","id":"fast","method":"ping"}')
            self.assertEqual(said(), ["fast"])
            goes_on.set()
            self.server.serve([])
        self.assertEqual(said(), ["fast", "slow"], "what was asked is still answered at the end")

    def test_empty_args_from_non_git_cwd_opens_most_recently_tracked_repo(self):
        outside = os.path.join(self.tmp, "plugin-root")
        os.makedirs(outside, exist_ok=True)
        before = os.getcwd()
        os.chdir(outside)
        try:
            self.assertEqual(self.server.call({"name": "open_dashboard", "arguments": {}})["structuredContent"]["error"], "usage", "no tracked repo yet")
            self.gate("unit", "feat/x")  # real runs.note writes root.txt
            store = mcp_app.receipts.Store(sup.REPO_ID)
            self.assertTrue(os.path.isfile(os.path.join(store.folder, "root.txt")), "runs.note must persist root.txt")
            bad = os.path.join(mcp_app.base.state_root(), "repos", "aa-broken-repo")
            os.makedirs(bad, exist_ok=True)
            with open(os.path.join(bad, "root.txt"), "w", encoding="utf-8") as handle:
                handle.write(os.path.realpath(self.repo) + "\n")
            os.utime(bad, (1, 1))
            data = self.server.call({"name": "open_dashboard", "arguments": {}})["structuredContent"]
            self.assertEqual(data["cwd"], os.path.realpath(self.repo), "retry succeeds once a repo becomes tracked")
            self.assertEqual(data["dashboard"]["repo_id"], sup.REPO_ID)
            self.assertEqual([r["cwd"] for r in data["repos"]], [os.path.realpath(self.repo)])
            self.assertEqual(data["repos"][0]["id"], os.path.basename(store.folder), "newest state folder wins deduplication")
            with mock.patch.object(mcp_app.gitio, "attempt", side_effect=AssertionError("read_live must not spawn git after initial default resolution")):
                live = self.server.call({"name": "read_live", "arguments": {}})["structuredContent"]
            self.assertIn("runs", live)
            redacted = self.server.call({"name": "open_dashboard", "arguments": {"redact": True}})["structuredContent"]
            self.assertEqual((redacted["cwd"], redacted["repos"]), (None, []))
        finally:
            os.chdir(before)


class Once(unittest.TestCase):
    """What is read for one is read for all who want the same."""

    KEY = ("/a", None, False)

    def setUp(self):
        self.now, self.calls = 100.0, []
        patched = mock.patch.object(mcp_app, "time", mock.Mock(monotonic=lambda: self.now))
        patched.start()
        self.addCleanup(patched.stop)
        self.snapshots = mcp_app.Snapshots(self.read)

    def read(self, *key):
        self.calls.append(key)
        return {"number": len(self.calls)}

    def number(self, key=KEY, force=False):
        return self.snapshots.get(key, force)["number"]

    def test_a_fresh_one_is_used_again(self):
        self.assertEqual((self.number(), self.number()), (1, 1))
        self.assertEqual(self.number(force=True), 2)
        self.assertEqual(self.number(), 2, "the last one that was finished counts")
        self.now += mcp_app.FRESH_SEC
        self.assertEqual(self.number(), 3)

    def test_each_question_has_its_own(self):
        keys = [("/a", None, False), ("/b", None, False), ("/a", "next", False), ("/a", None, True)]
        self.assertEqual([self.number(key) for key in keys + keys], [1, 2, 3, 4] * 2)
        self.assertEqual(self.calls, keys)
        self.now += mcp_app.FRESH_SEC
        self.number()
        self.assertEqual(list(self.snapshots.last), [self.KEY], "what is too old for an answer is not kept")

    def test_a_failure_is_not_kept(self):
        self.number()
        self.snapshots.read = mock.Mock(side_effect=[SwarmError("state_locked", "busy"), {"number": 9}])
        with self.assertRaises(SwarmError):
            self.number(force=True)
        self.assertEqual((self.number(), self.snapshots.flights), (9, {}))

    def test_whoever_comes_meanwhile_waits_for_the_one_that_goes_on(self):
        begun, goes_on, joined, answers = threading.Event(), threading.Event(), threading.Semaphore(0), []
        self.addCleanup(goes_on.set)

        class Counted(threading.Event):
            def wait(self, timeout=None):
                joined.release()
                return super().wait(timeout)

        def slow(*key):
            self.snapshots.flights[key].done = Counted()
            begun.set()
            goes_on.wait(60)
            return self.read(*key)

        self.snapshots.read = slow
        threads = [threading.Thread(target=lambda force=bool(index % 2): answers.append(self.number(force=force))) for index in range(8)]
        threads[0].start()
        self.assertTrue(begun.wait(60))
        for thread in threads[1:]:
            thread.start()
        for _ in threads[1:]:
            self.assertTrue(joined.acquire(timeout=60))
        goes_on.set()
        for thread in threads:
            thread.join(60)
        self.assertEqual((answers, len(self.calls)), ([1] * 8, 1))


class EvidenceWithoutGatesTests(test_dashboard.Board):
    def test_mcp_evidence_has_only_waivers_and_newest_receipt_ns(self):
        subject = gitio.load_subject(gitio.open_repo(self.repo), None).data
        self.store.append("gate", subject, {
            "gate_id": "unit", "scope": "head", "authority": "base_config", "config_oid": None, "argv": ["true"], "tested_tree": None,
            "outcome": "passed", "child_exit": 0, "timeout_sec": 60, "duration_ms": 1000, "cleanup": "confirmed", "log_path": None, "log_sha256": None})
        self.store.append("waiver", subject, {
            "hold": "coverage_gap", "finding_uids": [], "gate_ids": [], "reason": sup.REASON, "confirmation": {"method": "tty", "at_ns": 1}})
        data = mcp_app.Server(io.BytesIO()).call({"name": "read_dashboard", "arguments": {"cwd": self.repo}})["structuredContent"]
        self.assertEqual(set(data["evidence"]), {"waivers", "newest_receipt_ns"})
        self.assertEqual(data["evidence"]["waivers"], 1)


if __name__ == "__main__":
    unittest.main()
