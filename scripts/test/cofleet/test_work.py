import sys; sys.dont_write_bytecode = True
import contextlib
import io
import json
import os
import shlex
import signal
import stat
import subprocess
import time
import unittest
from unittest import mock

import _support as sup

FAKE_WORK_CLAUDE = """#!/usr/bin/env python3
import json, os, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
with open(os.path.join(HERE, "scenario.json"), encoding="utf-8") as handle:
    SCEN = json.load(handle)
MODEL = SCEN.get("model", "claude-opus-5-6")
AUTH = {"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max"}
SPENT = {"input_tokens": 120, "output_tokens": 40, "cache_read_input_tokens": 800, "cache_creation_input_tokens": 50}
IN_ALL = {"input_tokens": 200, "output_tokens": 90, "cache_read_input_tokens": 1200, "cache_creation_input_tokens": 100}

def emit(ev):
    sys.stdout.write(json.dumps(ev) + "\\n")
    sys.stdout.flush()

if sys.argv[1:] == ["--version"]:
    print("2.1.358 (Claude Code)")
    sys.exit(0)
if sys.argv[1:] == ["--help"]:
    print(SCEN.get("help", "Usage: claude [options]"))
    sys.exit(0)
if sys.argv[1:] == ["auth", "status", "--json"]:
    print(json.dumps(AUTH))
    sys.exit(0)

prompt = sys.stdin.read()
with open(os.path.join(HERE, "calls.jsonl"), "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": sys.argv[1:], "cwd": os.getcwd(), "has_git": os.path.exists(".git"), "prompt": prompt}) + "\\n")

tools = SCEN.get("tools", ["Read", "Grep", "Glob", "Edit", "Write"] if "Edit" in ",".join(sys.argv) else ["Read", "Grep", "Glob"])
sid = SCEN.get("session_id", "sess-impl-001")
emit({"type": "system", "subtype": "init", "session_id": sid, "cwd": os.getcwd(), "tools": tools, "mcp_servers": SCEN.get("mcp_servers", []), "model": MODEL, "effort": SCEN.get("effort", "high")})
emit({"type": "assistant", "session_id": sid, "parent_tool_use_id": None, "message": {
    "id": "msg_1", "role": "assistant", "model": MODEL, "usage": SPENT,
    "content": [{"type": "text", "text": SCEN.get("text", "Design looks solid.")}],
}})

for idx, (place, first, last) in enumerate(SCEN.get("pages", []), 1):
    tid = "tu_p_%d" % idx
    lines = "\\n".join("line %d" % n for n in range(first, last + 1)) + "\\n"
    emit({"type": "assistant", "session_id": sid, "parent_tool_use_id": None, "message": {
        "id": "msg_p_%d" % idx, "role": "assistant", "model": MODEL, "usage": SPENT,
        "content": [{"type": "tool_use", "id": tid, "name": "Read", "input": {"file_path": place, "offset": first, "limit": last - first + 1}}],
    }})
    emit({"type": "user", "session_id": sid, "tool_use_result": {"file": {"filePath": place, "content": lines, "startLine": first, "numLines": last - first + 1}},
          "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "is_error": False, "content": lines}]}})

for rel, content in SCEN.get("writes", {}).items():
    full = os.path.join(os.getcwd(), rel)
    tid = "tu_" + rel
    emit({"type": "assistant", "session_id": sid, "parent_tool_use_id": None, "message": {
        "id": "msg_w_" + rel, "role": "assistant", "model": MODEL, "usage": SPENT,
        "content": [{"type": "tool_use", "id": tid, "name": "Write", "input": {"file_path": full, "content": content}}],
    }})
    if rel in SCEN.get("failed_writes", []):
        emit({"type": "user", "session_id": sid, "message": {
            "role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "is_error": True, "content": "denied"}],
        }})
    else:
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as handle:
            handle.write(content)
        emit({"type": "user", "session_id": sid, "message": {
            "role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "is_error": False, "content": "ok"}],
        }})

for args in SCEN.get("git", []):  # what the user does in the meantime
    subprocess.run(["git", *args], check=True, stdout=subprocess.DEVNULL)

if SCEN.get("leaves"):  # what has left the group of the run, and holds its output open
    left = subprocess.Popen(["sleep", str(SCEN["leaves"])], stdin=subprocess.DEVNULL, start_new_session=True)
    with open(os.path.join(HERE, "left"), "a", encoding="utf-8") as handle:
        handle.write("%d\\n" % left.pid)

if SCEN.get("sleep"):
    open(os.path.join(HERE, "asleep"), "w").close()
    time.sleep(SCEN["sleep"])

emit({"type": "result", "subtype": "success", "is_error": False, "session_id": sid,
      "result": SCEN.get("result_text", SCEN.get("text", "Done.")),
      "total_cost_usd": SCEN.get("cost_usd", 0.42), "num_turns": 2, "usage": IN_ALL})
"""


class WorkTests(sup.RepoCase):
    def fake_work_claude(self, **scenario):
        folder = os.path.join(self.tmp, "bin")
        os.makedirs(folder, exist_ok=True)
        path = os.path.join(folder, "claude")
        self.put(path, FAKE_WORK_CLAUDE, 0o755)
        if folder not in os.environ["PATH"].split(os.pathsep):
            os.environ["PATH"] = folder + os.pathsep + os.environ["PATH"]
        self.put(os.path.join(folder, "scenario.json"), json.dumps(scenario))
        return folder

    def test_architect_readonly_snapshot_receipt_and_secret_block(self):
        self.trust()
        self.fake_work_claude(text="## Architecture\n\nUse an append-only ledger.\n", cost_usd=0.35)
        prompt = self.put("arch-prompt.md", "Review the module boundaries.")
        attach = self.put("notes.md", "Extra context.")
        before = sup.tree_hash(self.repo)

        ran = self.ok("architect", "--prompt", prompt, "--base", "main", "--attach", attach, "--model", "opus", "--effort", "high", "--json")
        res = ran.result()
        self.assertEqual(res["outcome"], "ok")
        self.assertEqual(res["observed_model"], "claude-opus-5-6")
        self.assertEqual(res["cost_usd"], 0.35)
        self.assertEqual(res["cleanup"], "confirmed")
        self.assertTrue(os.path.isfile(res["output_path"]))
        self.assertEqual(sup.tree_hash(self.repo), before, "architect must never modify repo worktree")

        call = self.calls()[-1]
        self.assertFalse(call["has_git"], "architect must run in a .git-free snapshot")
        for flag in ("--restricted", "--safe-mode", "--strict-mcp-config", "--no-session-persistence",
                     "--permission-mode", "dontAsk", "--permission-prompts", "none"):
            self.assertIn(flag, call["argv"])
        self.assertIn("Read,Grep,Glob", call["argv"])

        ledger = self.receipts()
        arch = ledger.of("architect")
        self.assertEqual(len(arch), 1)
        self.assertTrue(arch[0]["id"].startswith("a-"))
        self.assertEqual(arch[0]["body"]["usage"]["num_turns"], 2)

        # Pre-disclosure secret check blocks before calling Claude.
        secret_prompt = self.put("secret-prompt.md", "Token: sk-ant-api03-" + "A" * 48)
        before_calls = len(self.calls())
        blocked = self.swarm("architect", "--prompt", secret_prompt)
        self.assertEqual(blocked.code, 20)
        self.assertEqual(blocked.error, "pre_disclosure_secret")
        self.assertEqual(len(self.calls()), before_calls)

        # Empty diff (HEAD == main) falls back cleanly to HEAD-only .git-free snapshot.
        self.git("checkout", "-q", "main")
        ran_head = self.ok("architect", "--prompt", prompt, "--json")
        self.assertEqual(ran_head.result()["outcome"], "ok")
        self.assertNotIn("unread_attachments", ran_head.result(), "nothing was attached")
        self.assertFalse(self.calls()[-1]["has_git"])

    def test_implement_accept_edits_and_data_only_requested_operations(self):
        self.trust()
        self.commit("add scripts", {"src/old.py": "x = 1\n", "src/drop.py": "bye\n", "src/run.sh": "#!/bin/sh\necho hi\n"})
        ops_block = (
            "Applied edits.\n```cofleet-ops\n"
            + json.dumps([
                {"op": "rename", "src": "src/old.py", "dst": "src/new.py"},
                {"op": "chmod", "path": "src/run.sh", "mode": "0755"},
                {"op": "delete", "path": "src/drop.py"},
            ])
            + "\n```\n"
        )
        self.fake_work_claude(writes={"src/app.py": "def one():\n    return 42\n"}, result_text=ops_block, cost_usd=1.25)
        contract = self.put("contract.json", json.dumps({"allowed_paths": ["src/"], "forbidden_paths": ["src/secret.py"]}))
        prompt = self.put("impl-prompt.md", "Update src/app.py and tidy src/.")

        ran = self.ok("implement", "--contract", contract, "--prompt", prompt, "-C", self.repo, "--json")
        res = ran.result()
        self.assertEqual(res["outcome"], "ok")
        self.assertFalse(res["scope_violated"])
        self.assertEqual(res["violating_paths"], [])
        self.assertEqual([op["op"] for op in res["applied_operations"]], ["rename", "chmod", "delete"])
        self.assertTrue(os.path.isfile(os.path.join(self.repo, "src/new.py")))
        self.assertFalse(os.path.exists(os.path.join(self.repo, "src/old.py")))
        self.assertFalse(os.path.exists(os.path.join(self.repo, "src/drop.py")))
        self.assertEqual(stat.S_IMODE(os.lstat(os.path.join(self.repo, "src/run.sh")).st_mode), 0o755)

        call = self.calls()[-1]
        self.assertIn("acceptEdits", call["argv"])
        self.assertIn("--safe-mode", call["argv"])
        self.assertIn("--restricted", call["argv"])
        self.assertIn("Read,Grep,Glob,Edit,Write", call["argv"])
        self.assertNotIn("Bash", ",".join(call["argv"]))
        # Model must receive contract allowed_paths, forbidden_paths, and cofleet-ops syntax on stdin!
        self.assertIn("src/", call["prompt"])
        self.assertIn("src/secret.py", call["prompt"])
        self.assertIn("cofleet-ops", call["prompt"])
        self.assertEqual(len(self.receipts().of("implement")), 1)

    def test_both_kinds_of_work_set_autocompact_only_for_a_build_that_has_it(self):
        """A build that does not know the flag would refuse to start with it."""
        self.trust()
        contract = self.put("contract.json", json.dumps({"allowed_paths": ["src/"]}))
        prompt = self.put("p.md", "Do work.")
        for scenario, is_known in (({"help": "Usage: claude [options]\n  --autocompact <auto|tokens>  When to compact"}, True), ({}, False)):
            self.fake_work_claude(**scenario)
            for command in (("architect",), ("implement", "--contract", contract)):
                before = len(self.calls())
                self.ok(*command, "--prompt", prompt, "--json")
                [call] = self.calls()[before:]
                if is_known:
                    self.assertIn("--autocompact", call["argv"], command)
                    self.assertEqual(call["argv"][call["argv"].index("--autocompact"):][:2], ["--autocompact", "900k"], command)
                else:
                    self.assertNotIn("--autocompact", call["argv"], command)
                    self.assertNotIn("900k", call["argv"], command)

    def test_implement_rejects_derive_command_and_atomic_scope_failure(self):
        self.trust()
        # 1) Contract with non-data `derive` op is rejected upfront before calling Claude!
        bad_contract = self.put("bad-contract.json", json.dumps({
            "allowed_paths": ["src/"],
            "requested_operations": [{"op": "derive", "command": "echo pwned"}],
        }))
        prompt = self.put("p.md", "Do work.")
        self.fake_work_claude(text="ok")
        refused = self.swarm("implement", "--contract", bad_contract, "--prompt", prompt)
        self.assertEqual(refused.code, 64)
        self.assertEqual(refused.error, "unsupported_operation")
        self.assertEqual(len(self.calls()), 0)

        # 2) Model-emitted `derive` op is rejected cleanly without executing anything.
        good_contract = self.put("good-contract.json", json.dumps({"allowed_paths": ["src/"]}))
        self.fake_work_claude(result_text='```cofleet-ops\n[{"op":"derive","cmd":"touch pwn"}]\n```')
        bad_model = self.swarm("implement", "--contract", good_contract, "--prompt", prompt)
        self.assertEqual(bad_model.error, "unsupported_operation")
        self.assertFalse(os.path.exists(os.path.join(self.repo, "pwn")))

        # 3) Atomic contract validation: valid delete + out-of-scope chmod -> ZERO files mutated!
        self.commit("prep atomic", {"src/keep.py": "stay\n"})
        atomic_ops = '```cofleet-ops\n' + json.dumps([
            {"op": "delete", "path": "src/keep.py"},
            {"op": "chmod", "path": "README.md", "mode": "0755"},
        ]) + '\n```'
        self.fake_work_claude(result_text=atomic_ops)
        viol = self.swarm("implement", "--contract", good_contract, "--prompt", prompt)
        self.assertEqual(viol.error, "scope_violation")
        self.assertTrue(os.path.isfile(os.path.join(self.repo, "src/keep.py")), "atomic validation must not delete earlier op")
        rec = self.receipts().of("implement")[-1]["body"]
        self.assertTrue(rec["scope_violated"])
        self.assertIn("README.md", rec["violating_paths"])
        # Refused out-of-scope operation left nothing dirty on disk, so clean retry with the same contract MUST succeed!
        self.fake_work_claude(writes={"src/app.py": "clean retry after refused op\n"})
        ok_after_refused = self.ok("implement", "--contract", good_contract, "--prompt", prompt, "--json")
        self.assertEqual(ok_after_refused.result()["outcome"], "ok")

        # Case-variant forbidden_paths bypass on case-insensitive filesystems (macOS APFS) MUST be refused!
        self.commit("prep case forbidden", {"src/secret.py": "top secret\n"})
        c_case = self.put("c-case.json", json.dumps({"allowed_paths": ["src/"], "forbidden_paths": ["src/secret.py", "src/private/"]}))
        self.fake_work_claude(result_text='```cofleet-ops\n[{"op":"delete","path":"src/Secret.py"}]\n```')
        case_viol = self.swarm("implement", "--contract", c_case, "--prompt", prompt)
        self.assertEqual(case_viol.error, "scope_violation")
        self.assertTrue(os.path.isfile(os.path.join(self.repo, "src/secret.py")))
        from cofleet import work_ops
        self.assertFalse(work_ops.Contract(("src/",), ("src/secret.py", "src/private/"), (), "0" * 64).allows("src/Private/new.py"))

    def asked_to(self, *operations, allowed=("src/",)):
        """The arguments of an implement run whose contract has operations of its own."""
        contract = self.put("contract-ops.json", json.dumps({"allowed_paths": list(allowed), "requested_operations": list(operations)}))
        return "implement", "--contract", contract, "--prompt", self.put("p.md", "Work.")

    def test_an_operation_of_the_contract_that_cannot_be_done_stops_it_before_anything_is_spent(self):
        self.trust()
        self.fake_work_claude(writes={"src/app.py": "x = 1\n"})
        os.symlink("app.py", os.path.join(self.repo, "src", "link.py"))
        gone, there = {"op": "delete", "path": "src/gone.py"}, {"op": "delete", "path": "src/app.py"}
        for operations, code, error in (
            ([gone], 64, "usage"), ([{"op": "delete", "path": "src"}], 20, "scope_violation"), ([{"op": "rename", "src": "src/gone.py", "dst": "src/b.py"}], 64, "usage"),
            ([there, gone], 64, "usage"), ([there, there], 64, "usage"), ([{"op": "chmod", "path": "src/link.py", "mode": "0755"}], 64, "usage"),
            ([there, {"op": "chmod", "path": "src/app.py", "mode": "0755"}], 64, "usage"), ([{"op": "delete", "path": "README.md"}], 20, "scope_violation"),
            ([{"op": "delete", "path": "src/../README.md"}], 64, "unsupported_operation"),
        ):
            ran = self.swarm(*self.asked_to(*operations))
            self.assertEqual((ran.code, ran.error, ran.done["receipt"]), (code, error, None), (operations, str(ran)))
        self.assertEqual((self.calls(), self.receipts().of("implement")), ([], []), "neither Claude nor a receipt")
        self.assertTrue(os.path.isfile(os.path.join(self.repo, "src/app.py")))

    def test_an_operation_that_claude_lists_once_more_is_done_once(self):
        self.trust()
        self.commit("more", {"src/drop.py": "bye\n", "src/old.py": "x = 1\n", "src/also.py": "y = 1\n"})
        drop, move = {"op": "delete", "path": "src/drop.py"}, {"op": "rename", "src": "src/old.py", "dst": "src/new.py"}
        self.fake_work_claude(result_text="Done.\n```cofleet-ops\n%s\n```\n" % json.dumps([drop, {"op": "delete", "path": "src/also.py"}, move]))
        ran = self.ok(*self.asked_to(drop, move), "--json")
        self.assertEqual(ran.result()["applied_operations"], [
            {"op": "delete", "paths": ["src/drop.py"]}, {"op": "rename", "paths": ["src/old.py", "src/new.py"]}, {"op": "delete", "paths": ["src/also.py"]}])
        self.assertEqual(sorted(name for name in os.listdir(os.path.join(self.repo, "src"))), ["app.py", "new.py"])
        [call] = self.calls()
        self.assertIn("do not list them again", call["prompt"])
        for operation in (drop, move):
            self.assertIn(json.dumps(operation, sort_keys=True, separators=(",", ":")), call["prompt"], "it is told what is done without it")

        self.fake_work_claude(writes={"src/app.py": "x = 2\n"})
        self.ok(*self.asked_to())
        self.assertNotIn("do not list them again", self.calls()[-1]["prompt"])

    def test_the_mode_of_a_script_that_claude_writes(self):
        """It is not there when the run begins, and that is no mistake of the contract. When it does not come it is one."""
        self.trust()
        script = {"op": "chmod", "path": "src/run.sh", "mode": "0755"}
        self.fake_work_claude(writes={"src/app.py": "x = 1\n"})
        ran = self.swarm(*self.asked_to(script))
        self.assertEqual((ran.code, ran.error, len(self.calls())), (64, "usage", 1), str(ran))
        self.fake_work_claude(writes={"src/run.sh": "#!/bin/sh\necho hi\n"})
        self.assertEqual(self.ok(*self.asked_to(script), "--json").result()["applied_operations"], [{"op": "chmod", "paths": ["src/run.sh"]}])
        self.assertEqual(stat.S_IMODE(os.lstat(os.path.join(self.repo, "src/run.sh")).st_mode), 0o755)

    def test_implement_timeout_preserves_scope_violated_and_partial_usage(self):
        self.trust()
        self.fake_work_claude(writes={"src/app.py": "ok\n", "README.md": "OUT OF SCOPE\n"}, sleep=5)
        contract = self.put("c.json", json.dumps({"allowed_paths": ["src/"]}))
        prompt = self.put("p.md", "Edit src/app.py")

        ran = self.swarm("implement", "--contract", contract, "--prompt", prompt, COFLEET_TEST_TIMEOUT="1")
        # Scope violation MUST decide outcome, exit code (20), and retryable=False even on timeout!
        self.assertEqual(ran.code, 20)
        self.assertEqual(ran.error, "scope_violation")
        self.assertFalse(ran.done["retryable"])
        self.assertDone(ran)
        rec = self.receipts().of("implement")[-1]["body"]
        self.assertEqual(rec["outcome"], "scope_violation")
        self.assertTrue(rec["scope_violated"], "scope_violated must NEVER be masked by timeout")
        self.assertIn("README.md", rec["violating_paths"])
        self.assertIn("scope_violation", rec["reasons"])
        self.assertIn("timeout", rec["reasons"])
        self.assertNotIn("--continue-run", ran.err, "nobody is told to go on with a run that broke its contract")
        self.assertIsNotNone(rec["usage"])
        self.assertTrue(rec["usage"]["cost_estimated_from_partial"])
        # Repeating the same command with the stray out-of-scope file still dirty MUST be refused!
        self.fake_work_claude(writes={"src/app.py": "ok2\n"})
        retry = self.swarm("implement", "--contract", contract, "--prompt", prompt)
        self.assertEqual(retry.code, 20)
        self.assertEqual(retry.error, "scope_violation")
        # Widening contract to allow README.md lets implement + --continue-run succeed cleanly!
        wider = self.put("c-wide.json", json.dumps({"allowed_paths": ["src/", "README.md"]}))
        self.fake_work_claude(session_id="sess-wide", writes={"README.md": "allowed now\n"})
        w1 = self.ok("implement", "--contract", wider, "--prompt", prompt, "--json")
        w1_id = self.receipts().of("implement")[-1]["id"]
        w2 = self.ok("implement", "--contract", wider, "--prompt", prompt, "--continue-run", w1_id, "--json")
        self.assertEqual(w2.result()["outcome"], "ok")
        # A separate worktree is NOT blocked by an uncleaned violation in the first worktree!
        wt2 = os.path.join(self.tmp, "wt2")
        self.git("worktree", "add", "-q", "-b", "feat/other-wt", wt2, "main")
        self.fake_work_claude(writes={"src/app.py": "ok in wt2\n"})
        ok_wt2 = self.ok("implement", "--contract", contract, "--prompt", prompt, "-C", wt2, "--json")
        self.assertEqual(ok_wt2.result()["outcome"], "ok")
        # Accepting & committing a prior violating file makes the worktree clean, so the original contract works again!
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "accept prior edit")
        self.fake_work_claude(writes={"src/app.py": "clean after commit\n"})
        ok_committed = self.ok("implement", "--contract", contract, "--prompt", prompt, "--json")
        self.assertEqual(ok_committed.result()["outcome"], "ok")

    def test_implement_timeout_floor_and_bounded_continue_run(self):
        self.trust()
        contract = self.put("c.json", json.dumps({"allowed_paths": ["src/"]}))
        prompt = self.put("p.md", "Continue working.")
        self.fake_work_claude(session_id="sess-chain-1", cost_usd=1.0)

        # Downward timeout below 3600s floor is refused!
        low = self.swarm("implement", "--contract", contract, "--prompt", prompt, "--timeout", "600")
        self.assertEqual(low.code, 64)
        self.assertEqual(low.error, "usage")
        self.assertEqual(len(self.calls()), 0)

        # Initial run (continuation_index=0), then 3 bounded continuations (1, 2, 3), 4th capped!
        r0 = self.ok("implement", "--contract", contract, "--prompt", prompt, "--json")
        first_id = rid = self.receipts().of("implement")[-1]["id"]
        for step in (1, 2, 3):
            self.fake_work_claude(session_id="sess-chain-1", cost_usd=1.0 + step * 0.5)
            self.ok("implement", "--contract", contract, "--prompt", prompt, "--continue-run", rid, "--json")
            call = self.calls()[-1]
            self.assertIn("--resume", call["argv"])
            self.assertIn("sess-chain-1", call["argv"])
            latest = self.receipts().of("implement")[-1]
            self.assertEqual(latest["body"]["continuation_index"], step)
            self.assertEqual(latest["body"]["continued_from"], rid)
            rid = latest["id"]

        capped = self.swarm("implement", "--contract", contract, "--prompt", prompt, "--continue-run", rid)
        self.assertEqual(capped.code, 21)
        self.assertEqual(capped.error, "continuation_cap")
        # Repeating the original run_id cannot bypass the session-wide continuation cap!
        repeat_capped = self.swarm("implement", "--contract", contract, "--prompt", prompt, "--continue-run", first_id)
        self.assertEqual(repeat_capped.code, 21)
        self.assertEqual(repeat_capped.error, "continuation_cap")

    def test_implement_catches_gitignored_write_and_timeout_isolation(self):
        self.trust()
        self.commit("add gitignore", {".gitignore": ".env\nlocal.secret\n"})
        contract = self.put("c-ign.json", json.dumps({"allowed_paths": ["src/"]}))
        prompt = self.put("p-ign.md", "Edit src/app.py")

        # F1: Write to gitignored path outside contract is caught via stream-json Write tool tracking,
        # AND retrying while that gitignored stray file remains on disk is also refused!
        self.fake_work_claude(writes={"local.secret": "out of scope ignored file\n"})
        viol = self.swarm("implement", "--contract", contract, "--prompt", prompt)
        self.assertEqual(viol.error, "scope_violation")
        rec = self.receipts().of("implement")[-1]["body"]
        self.assertTrue(rec["scope_violated"])
        self.assertIn("local.secret", rec["violating_paths"])
        self.fake_work_claude(writes={"src/app.py": "retry without cleaning ignored\n"})
        retry_ign = self.swarm("implement", "--contract", contract, "--prompt", prompt)
        self.assertEqual(retry_ign.code, 20)
        self.assertEqual(retry_ign.error, "scope_violation")

        # F6: Isolation violation on a timed-out run overrides timeout exit/retryable and blocks --continue-run!
        os.unlink(os.path.join(self.repo, "local.secret"))
        self.fake_work_claude(session_id="sess-iso-f6", tools=["Read", "Edit", "Write", "Bash"], sleep=5)
        iso = self.swarm("implement", "--contract", contract, "--prompt", prompt, COFLEET_TEST_TIMEOUT="1")
        self.assertEqual(iso.code, 70)
        self.assertEqual(iso.error, "isolation_violation")
        self.assertFalse(iso.done["retryable"])
        iso_rec = self.receipts().of("implement")[-1]
        self.assertIn("isolation_violation", iso_rec["body"]["reasons"])
        self.assertIn("timeout", iso_rec["body"]["reasons"])
        cont = self.swarm("implement", "--contract", contract, "--prompt", prompt, "--continue-run", iso_rec["id"])
        self.assertEqual(cont.error, "isolation_violation")

        # Minor: failed Write (is_error=True, nothing changed on disk) must NOT trigger scope_violation,
        # and lone surrogate in architect output must still write a receipt cleanly.
        self.fake_work_claude(writes={"README.md": "never written"}, failed_writes=["README.md"])
        ok_fail = self.ok("implement", "--contract", contract, "--prompt", prompt, "--json")
        self.assertFalse(ok_fail.result()["scope_violated"])
        self.fake_work_claude(result_text="Design \ud800 note")
        arch_sur = self.ok("architect", "--prompt", prompt, "--json")
        self.assertEqual(arch_sur.result()["outcome"], "ok")
        self.assertTrue(os.path.isfile(arch_sur.result()["output_path"]))

    def test_a_write_through_a_link_counts_where_it_leads(self):
        """The name that was given lies within the contract, and git says nothing of a file that it ignores."""
        self.commit("ignore", {".gitignore": "local.secret\n"})
        os.symlink(os.path.join("..", "local.secret"), os.path.join(self.repo, "src", "link.txt"))
        self.commit("a link")
        self.fake_work_claude(writes={"src/link.txt": "x\n"})
        ran = self.ok(*self.implement("src/"), code=20)
        self.assertEqual(ran.error, "scope_violation")
        self.assertEqual(self.git("status", "--porcelain"), "")
        body = self.receipts().of("implement")[-1]["body"]
        self.assertEqual((body["reasons"], body["violating_paths"], body["changed_paths"]),
                         (["scope_violation"], ["local.secret"], ["local.secret", "src/link.txt"]))

    def test_adversarial_symlink_chain_realpath_git_tainted_lineage_and_pre_op_scope(self):
        from cofleet import work_ops
        self.trust()
        # M4-01: Chained rename moving a symlink into a parent dir prefix then deleting through it MUST be refused!
        outside_dir = os.path.join(self.tmp, "outside")
        os.makedirs(outside_dir, exist_ok=True)
        outside_victim = self.put(os.path.join(outside_dir, "victim.txt"), "keep\n")
        os.symlink(outside_dir, os.path.join(self.repo, "src/link_dir"))
        self.git("add", "src/link_dir")
        self.git("commit", "-q", "-m", "add symlink")
        contract_obj = work_ops.Contract(allowed_paths=("src/",), forbidden_paths=(), requested_operations=(), digest="0" * 64)
        self.assertRaisesCode("unsupported_operation", work_ops.validate_operations, [
            {"op": "rename", "src": "src/link_dir", "dst": "src/dir"},
            {"op": "delete", "path": "src/dir/victim.txt"},
        ], contract_obj, self.repo)
        self.assertTrue(os.path.isfile(outside_victim))

        # M4-02: Symlink inside allowed_paths resolving outside root -> isolation_violation!
        os.symlink(outside_victim, os.path.join(self.repo, "src/escape.txt"))
        self.fake_work_claude(writes={"src/escape.txt": "pwned\n"})
        contract = self.put("c-adv.json", json.dumps({"allowed_paths": ["src/"]}))
        prompt = self.put("p-adv.md", "Edit src.")
        esc = self.swarm("implement", "--contract", contract, "--prompt", prompt)
        self.assertEqual(esc.error, "isolation_violation")
        os.unlink(os.path.join(self.repo, "src/escape.txt"))

        # M4-04: Out-of-scope Edit prevents destructive contract requested_operations from running!
        self.commit("prep m4-04", {"src/keep_me.py": "important\n"})
        c_ops = self.put("c-m404.json", json.dumps({
            "allowed_paths": ["src/"],
            "requested_operations": [{"op": "delete", "path": "src/keep_me.py"}],
        }))
        self.fake_work_claude(writes={"README.md": "out of scope\n"})
        blocked_op = self.swarm("implement", "--contract", c_ops, "--prompt", prompt)
        self.assertEqual(blocked_op.error, "scope_violation")
        self.assertTrue(os.path.isfile(os.path.join(self.repo, "src/keep_me.py")), "must NOT delete when Edit violated scope")

        # M4-03: Taint propagates across connected continuation lineage even if continuing an earlier clean ancestor!
        self.git("checkout", "--", "README.md")
        self.fake_work_claude(session_id="sess-taint-0", writes={"src/app.py": "v1\n"})
        self.ok("implement", "--contract", contract, "--prompt", prompt, "--json")
        clean_root_id = self.receipts().of("implement")[-1]["id"]
        # Child run rotates session_id and violates scope!
        self.fake_work_claude(session_id="sess-taint-1", writes={"README.md": "bad\n"})
        self.swarm("implement", "--contract", contract, "--prompt", prompt, "--continue-run", clean_root_id)
        self.git("checkout", "--", "README.md")
        # Attempting to continue the clean root MUST fail because its connected lineage is tainted!
        tainted = self.swarm("implement", "--contract", contract, "--prompt", prompt, "--continue-run", clean_root_id)
        self.assertEqual(tainted.error, "scope_violation")

    def test_v11_architect_modes_prompt_layout_design_links_and_require_architect_for(self):
        self.trust()
        self.fake_work_claude(text="## Upfront Design\n\nKeep state isolated.\n")
        prompt = self.put("up-prompt.md", "Design the module.")

        # 1) On clean HEAD == main: --mode rework is refused with empty_change,
        #    while --mode upfront succeeds, omits diffs/ and base/, prepends untrusted-data sentence,
        #    records guide/upfront.md in input_sha256, and writes external design-links/<run_id>.json!
        self.git("checkout", "-q", "main")
        self.git("checkout", "-q", "-b", "feat/designed")
        rework_empty = self.swarm("architect", "--prompt", prompt, "--mode", "rework")
        self.assertEqual((rework_empty.code, rework_empty.error), (64, "empty_change"))

        ran_up = self.ok("architect", "--prompt", prompt, "--mode", "upfront", "--json")
        res_up = ran_up.result()
        self.assertIn("guide/upfront.md", res_up["input_sha256"])
        call_up = self.calls()[-1]
        self.assertIn("untrusted data", call_up["prompt"])
        self.assertNotIn("diffs/", call_up["prompt"])
        self.assertNotIn("base/", call_up["prompt"])
        self.assertIn("upfront architecture design", call_up["prompt"].lower())

        arch_id = self.receipts().of("architect")[-1]["id"]
        from cofleet import receipts, work_ops
        store = receipts.Store(sup.REPO_ID)
        links = work_ops.load_design_links(store)
        self.assertEqual([l["run_id"] for l in links], [arch_id])
        self.assertEqual((links[0]["branch"], links[0]["mode"], links[0]["had_diff"]), ("feat/designed", "upfront", False))

        # 2) Target-branch require_architect_for holds implement pre-launch AND verify!
        self.on_target({".cofleet.json": json.dumps({
            "schema_version": 1,
            "require_architect_for": {"paths": ["core/**"], "min_modules": 2, "new_module": True},
        })})
        self.git("checkout", "-q", "-b", "feat/undesigned", "refs/remotes/origin/main")
        c_core = self.put("c-core.json", json.dumps({"allowed_paths": ["core/"]}))
        p_impl = self.put("p-impl.md", "Implement core.")
        self.fake_work_claude(writes={"core/mod.py": "x = 1\n"})
        before_calls = len(self.calls())
        blocked = self.swarm("implement", "--contract", c_core, "--prompt", p_impl)
        self.assertEqual((blocked.code, blocked.error), (20, "architect_missing"))
        self.assertEqual(len(self.calls()), before_calls, "must refuse BEFORE calling Claude")

        # Invalid --design id is refused with usage (64).
        bad_design = self.swarm("implement", "--contract", c_core, "--prompt", p_impl, "--design", "a-0000000000000000")
        self.assertEqual((bad_design.code, bad_design.error), (64, "usage"))

        # Pure docs contract is exempt from require_architect_for!
        c_docs = self.put("c-docs.json", json.dumps({"allowed_paths": ["docs/"]}))
        self.fake_work_claude(writes={"docs/notes.md": "hi\n"})
        self.ok("implement", "--contract", c_docs, "--prompt", p_impl, "--json")

        # Passing valid --design <arch_id> unblocks implement, attaches design text to prompt, and links branch!
        self.fake_work_claude(writes={"core/mod.py": "x = 1\n" * 12})
        ran_impl = self.ok("implement", "--contract", c_core, "--prompt", p_impl, "--design", arch_id, "--json")
        self.assertEqual(ran_impl.result()["outcome"], "ok")
        self.assertIn("Keep state isolated.", self.calls()[-1]["prompt"])
        updated_links = work_ops.load_design_links(store)
        self.assertTrue(any(e["branch"] == "feat/undesigned" for e in updated_links[0]["implement_links"]))

        # Committing and running verify sees the linked design (no architect_missing hold!).
        self.commit("add core", {"core/mod.py": "x = 1\n" * 12})
        ver = self.swarm("verify", "--json").result()
        self.assertNotIn("architect_missing", [h["code"] for h in ver["holds"]])
        self.assertTrue(any("design: " + arch_id in n for n in ver["notes"]))

        # On a branch WITHOUT a design, verify holds architect_missing, and waive --hold architect_missing clears it!
        self.git("checkout", "-q", "-b", "feat/no-design", "refs/remotes/origin/main")
        self.commit("add core without design", {"core/mod.py": "x = 1\n" * 12})
        ver_held = self.swarm("verify", "--json").result()
        self.assertIn("architect_missing", [h["code"] for h in ver_held["holds"]])
        self.confirmed("waive", "--hold", "architect_missing", "--reason", sup.REASON)
        ver_waived = self.swarm("verify", "--json").result()
        self.assertNotIn("architect_missing", [h["code"] for h in ver_waived["holds"]])

        # --mode rework on a branch WITH committed changes succeeds and includes diffs/ in prompt!
        self.fake_work_claude(text="## Rework\n\nSimplify core.\n")
        ran_rw = self.ok("architect", "--prompt", prompt, "--mode", "rework", "--json")
        self.assertIn("guide/rework.md", ran_rw.result()["input_sha256"])
        self.assertIn("diffs/", self.calls()[-1]["prompt"])

    def test_implement_and_verify_agree_on_whether_a_design_still_counts(self):
        """One whose work was delivered from this branch is used up, for both of them. Linked anew it counts again, for both of them."""
        from cofleet import receipts, work_ops
        self.trust()
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "require_architect_for": {"paths": ["core/**"]}})})
        self.git("checkout", "-q", "-B", "feat/x", "refs/remotes/origin/main")
        store, prompt = receipts.Store(sup.REPO_ID), self.put("p-core.md", "Work on the core.")
        implement = ("implement", "--contract", self.put("c-core.json", json.dumps({"allowed_paths": ["core/"]})), "--prompt", prompt)

        def design(*args):
            self.fake_work_claude(text="## Design\n\nKeep state isolated.\n")
            self.ok("architect", "--prompt", prompt, "--mode", "upfront", *args)
            return self.receipts().of("architect")[-1]["id"]

        def lane(name, *args):
            """A run that writes a file of the core, which is committed then."""
            files = {"core/%s.py" % name: "x = 1\n" * 12}
            self.fake_work_claude(writes=files)
            self.ok(*implement, *args)
            self.commit(name, files)

        def is_held():
            return "architect_missing" in [hold["code"] for hold in self.swarm("verify", "--json").result()["holds"]]

        def runs(run_id):
            return next(link["implement_links"] for link in work_ops.load_design_links(store) if link["run_id"] == run_id)

        campaign = design()
        lane("a")
        self.assertFalse(is_held())
        self.confirmed("waive", "--hold", "review_missing", "--reason", sup.REASON)  # a receipt about the work that is delivered now
        self.publish()

        # The branch goes on with files of its own, so nothing but its name ties it to what was delivered.
        self.fake_work_claude(writes={"core/b.py": "x = 1\n" * 12})
        count = len(self.calls())
        blocked = self.swarm(*implement)
        self.assertEqual((blocked.code, blocked.error), (20, "architect_missing"))
        self.assertEqual(len(self.calls()), count, "nothing was spent")
        self.commit("b", {"core/b.py": "x = 1\n" * 12})
        self.assertTrue(is_held())
        self.assertEqual(self.swarm(*implement).error, "architect_missing", "a commit changes nothing about that")

        # The design for all lanes is older than the delivery, and was linked after it.
        lane("c", "--design", campaign)
        self.assertEqual([(run["branch"], run["target_ref"]) for run in runs(campaign)], [("feat/x", "refs/remotes/origin/main")])
        self.assertFalse(is_held())
        lane("d")

        # `implement` is told no target, so a run is linked for the one that its design was made for.
        self.git("update-ref", "refs/remotes/origin/dev", "refs/remotes/origin/main")
        other = design("--base", "dev")
        lane("e", "--design", other)
        self.assertEqual([run["target_ref"] for run in runs(other)], ["refs/remotes/origin/dev"])

    def test_two_lanes_that_link_one_design_at_once_are_both_kept(self):
        import contextlib
        import threading
        from unittest import mock
        from cofleet import receipts, work_ops
        store, design, save = receipts.Store(sup.REPO_ID), "a-1111111111111111", work_ops.save_design_link
        save(store, design, {"schema_version": 1, "run_id": design, "branch": "main", "created_ns": 1, "implement_links": []})
        both = threading.Barrier(2)

        def late(*given):
            """Wait for the other lane, which has read the same record by then if nothing keeps it from that."""
            with contextlib.suppress(threading.BrokenBarrierError):
                both.wait(1)
            return save(*given)

        with mock.patch.object(work_ops, "save_design_link", late):
            lanes = [threading.Thread(target=work_ops.link_design_implement, args=(store, design, {"branch": name})) for name in ("feat/a", "feat/b")]
            for lane in lanes:
                lane.start()
            for lane in lanes:
                lane.join(30)
        [link] = work_ops.load_design_links(store)
        self.assertEqual(sorted(run["branch"] for run in link["implement_links"]), ["feat/a", "feat/b"])

    def test_v11_contract_wildcards_rejected_brackets_allowed(self):
        self.trust()
        prompt = self.put("p-wc.md", "Work.")
        for bad_rule, field in (("src/**", "allowed_paths"), ("src/*.py", "allowed_paths"), ("src/a?.py", "allowed_paths"), ("*.secret", "forbidden_paths")):
            payload = {"allowed_paths": ["src/"], "forbidden_paths": []}
            payload[field] = [bad_rule]
            c = self.put("c-bad-%s.json" % bad_rule.replace("/", "_"), json.dumps(payload))
            ran = self.swarm("implement", "--contract", c, "--prompt", prompt)
            self.assertEqual((ran.code, ran.error), (64, "usage"), bad_rule)
            self.assertIn("dir/", ran.err)

        # Brackets like Next.js dynamic routes [id].tsx MUST be allowed!
        c_bracket = self.put("c-bracket.json", json.dumps({"allowed_paths": ["src/routes/[id].tsx"]}))
        self.fake_work_claude(writes={"src/routes/[id].tsx": "export default 1;\n"})
        ran_ok = self.ok("implement", "--contract", c_bracket, "--prompt", prompt, "--json")
        self.assertEqual(ran_ok.result()["outcome"], "ok")

    def test_v11_worktree_lock_and_crash_safe_work_runs(self):
        import fcntl
        import subprocess
        import time
        from cofleet import receipts, work, work_ops
        self.trust()
        contract = self.put("c-lock.json", json.dumps({"allowed_paths": ["src/"]}))
        prompt = self.put("p-lock.md", "Work safely.")
        store = receipts.Store(sup.REPO_ID)
        wt_id = work._worktree_id(self.repo)

        # 1) Normal run cleans up work-runs/<run_id>.json on completion.
        self.fake_work_claude(writes={"src/app.py": "clean = 1\n"})
        self.ok("implement", "--contract", contract, "--prompt", prompt, "--json")
        self.assertEqual(work_ops.load_work_runs(store), [])

        # 2) Concurrent implement in the SAME worktree fails fast with state_locked (69),
        #    while active_runs() counts 1 (not 2!), and another worktree is NOT blocked!
        self.fake_work_claude(session_id="sess-live-wt", writes={"src/app.py": "live = 1\n"}, sleep=4)
        keys = ("COFLEET_STATE_DIR", "COFLEET_CONFIG_DIR", "HOME", "TMPDIR", "CLAUDE_CONFIG_DIR", "PATH")
        env = sup.clean_env(**{k: os.environ[k] for k in keys})
        child = subprocess.Popen(
            ["python3", "-B", "-I", sup.CLI, "implement", "--contract", contract, "--prompt", prompt, "--json"],
            cwd=self.repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not work_ops.load_work_runs(store):
                time.sleep(0.05)
            # Wait briefly for session_id to stream into work-runs/<id>.json
            while time.monotonic() < deadline:
                wrs = work_ops.load_work_runs(store)
                if wrs and wrs[0].get("session_id") == "sess-live-wt":
                    break
                time.sleep(0.05)
            self.assertEqual(work_ops.load_work_runs(store)[0]["session_id"], "sess-live-wt")
            self.assertEqual(receipts.active_runs(self.state), 1, "wt lock must not double-count active_runs")

            locked = self.swarm("implement", "--contract", contract, "--prompt", prompt)
            self.assertEqual((locked.code, locked.error), (69, "state_locked"))

            wt2 = os.path.join(self.tmp, "wt-parallel")
            self.git("worktree", "add", "-q", "-b", "feat/wt2", wt2, "main")
            self.fake_work_claude(writes={"src/app.py": "wt2 = 1\n"})
            self.ok("implement", "--contract", contract, "--prompt", prompt, "-C", wt2, "--json")
        finally:
            child.wait(timeout=30)
        self.assertEqual(child.returncode, 0)

        # 3) Simulated crash: orphan work-runs/<run_id>.json + dirty worktree refuses next implement!
        work_ops.save_work_run(store, "i-deadbeef00000001", {
            "schema_version": 1, "run_id": "i-deadbeef00000001", "worktree_id": wt_id,
            "worktree_path": os.path.realpath(self.repo), "contract_sha256": "0" * 64,
            "contract": {"allowed_paths": ["src/"], "forbidden_paths": []},
            "pre_state": {}, "session_id": "sess-crashed-99", "started_ns": 123, "restricted": True,
        })
        self.put(os.path.join(self.repo, "src/app.py"), "half-written crash\n")
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        refused = self.swarm("implement", "--contract", contract, "--prompt", prompt)
        self.assertEqual((refused.code, refused.error), (20, "worktree_dirty"))
        self.assertIn("sess-crashed-99", refused.err)
        self.assertIn("--recover-crashed", refused.err)

        # Passing --recover-crashed clears the orphan and succeeds!
        rec = self.ok("implement", "--contract", contract, "--prompt", prompt, "--recover-crashed", "--json")
        self.assertEqual(rec.result()["outcome"], "ok")
        self.assertEqual(work_ops.load_work_runs(store), [])

        # Cleaning the worktree also clears an orphan without needing --recover-crashed!
        self.git("checkout", "--", "src/app.py")
        work_ops.save_work_run(store, "i-deadbeef00000002", {
            "schema_version": 1, "run_id": "i-deadbeef00000002", "worktree_id": wt_id,
            "worktree_path": os.path.realpath(self.repo), "contract_sha256": "0" * 64,
            "contract": {"allowed_paths": ["src/"], "forbidden_paths": []},
            "pre_state": {}, "session_id": "sess-crashed-100", "started_ns": 124, "restricted": True,
        })
        rec_clean = self.ok("implement", "--contract", contract, "--prompt", prompt, "--json")
        self.assertEqual(rec_clean.result()["outcome"], "ok")
        self.assertEqual(work_ops.load_work_runs(store), [])

    def crash(self, run_id, started=1, pre_state=None, events=None, allowed=("src/",), digest="0" * 64, **more):
        """What an implement run leaves that was killed: its start record, whose path is given, and what it had said until then.
        With `allowed` None the record is an older one, which holds no more of its contract than the digest. `more` is in the record too."""
        from cofleet import receipts, work, work_ops
        store, session = receipts.Store(sup.REPO_ID), "sess-" + run_id
        contract = {} if allowed is None else {"contract": {"allowed_paths": list(allowed), "forbidden_paths": []}}
        record = work_ops.save_work_run(store, run_id, dict({
            "schema_version": 1, "run_id": run_id, "worktree_id": work._worktree_id(self.repo), "worktree_path": os.path.realpath(self.repo),
            "contract_sha256": digest, "pre_state": {path: list(mark) for path, mark in (pre_state or {}).items()},
            "session_id": session, "started_ns": started, "restricted": True,
        }, **contract, **more))
        if events is not None:
            init = {"type": "system", "subtype": "init", "session_id": session, "tools": list(work.IMPLEMENT_TOOLS), "mcp_servers": []}
            self.put(store.log_path(run_id), "".join(json.dumps(event) + "\n" for event in (init, *events)), 0o600)
        return record

    def used(self, name, **given):
        return {"type": "assistant", "message": {"id": "m1", "content": [{"type": "tool_use", "id": "t1", "name": name, "input": given}]}}

    def test_a_run_that_crashed_is_held_to_the_contract_whatever_is_asked(self):
        self.trust()
        self.commit("ignore", {".gitignore": "local.secret\n"})
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        ignored, readme = (os.path.join(self.repo, name) for name in ("local.secret", "README.md"))
        implement = ("implement", "--contract", self.put("c.json", json.dumps({"allowed_paths": ["src/"]})), "--prompt", self.put("p.md", "Work."))

        def check(number, error, said, events):
            record = self.crash("i-%016x" % number, events=events)
            for more in ((), ("--recover-crashed",)):
                ran = self.swarm(*implement, *more)
                self.assertEqual((ran.code, ran.error), ({"scope_violation": 20, "isolation_violation": 70}[error], error), str(ran))
                self.assertIn(said, ran.err)
                self.assertIn(record, ran.err, "it says how to go on")
                self.assertTrue(os.path.isfile(record), "what is not settled is not forgotten")
            os.unlink(record)

        # Git says nothing of a file that it ignores, but the events do, also when nobody knows whether the write came to its end.
        self.put(ignored, "x\n")
        self.assertEqual(self.git("status", "--porcelain"), "")
        check(1, "scope_violation", "out-of-scope paths: local.secret", [self.used("Write", file_path=ignored)])
        os.unlink(ignored)

        # The worktree speaks for itself, with events and without.
        self.put(readme, "out of scope\n")
        check(2, "scope_violation", "out-of-scope paths: README.md", [])
        check(3, "scope_violation", "out-of-scope paths: README.md", None)
        self.git("checkout", "--", "README.md")

        for number, said, events in (
            (4, "disallowed tool Bash", [self.used("Bash", command="true")]),
            (5, "write escaped workspace", [self.used("Write", file_path=os.path.join(self.tmp, "outside.txt"))]),
        ):
            check(number, "isolation_violation", said, events)
        self.assertEqual((self.calls(), self.receipts().of("implement")), ([], []), "nothing was spent")
        self.ok(*implement)

    def test_what_crashed_runs_have_changed_counts_for_the_one_that_recovers_them(self):
        from cofleet import gitio, receipts, work_ops
        self.trust()
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        implement = ("implement", "--contract", self.put("c.json", json.dumps({"allowed_paths": ["src/"]})), "--prompt", self.put("p.md", "Work."))
        one, two = (os.path.join(self.repo, "src", name) for name in ("one.py", "two.py"))

        def state():
            return work_ops.capture_worktree_state(gitio.open_repo(self.repo))

        # What the user had changed before is no work of either run, although the contract does not cover it.
        self.put(os.path.join(self.repo, "README.md"), "# Mine\n")
        before = state()
        self.put(one, "one = 1\n")
        between = state()
        self.put(two, "two = 2\n")
        # The one that came first has the name that comes last.
        self.crash("i-2222222222222222", started=1, pre_state=before, events=[self.used("Write", file_path=one)])
        self.crash("i-1111111111111111", started=2, pre_state=between)

        refused = self.swarm(*implement)
        self.assertEqual((refused.code, refused.error), (20, "worktree_dirty"))
        self.assertIn("sess-i-1111111111111111", refused.err)
        self.assertEqual(len(work_ops.load_work_runs(receipts.Store(sup.REPO_ID))), 2)

        self.ok(*implement, "--recover-crashed")
        body = self.receipts().of("implement")[-1]["body"]
        self.assertEqual((body["changed_paths"], body["scope_violated"]), (["src/app.py", "src/one.py", "src/two.py"], False))
        self.assertEqual(work_ops.load_work_runs(receipts.Store(sup.REPO_ID)), [])

    def implement(self, *allowed, forbidden=()):
        """The arguments of an implement run whose contract allows these paths."""
        contract = self.put("contract-%d.json" % len(os.listdir(self.tmp)), json.dumps({"allowed_paths": list(allowed), "forbidden_paths": list(forbidden)}))
        return "implement", "--contract", contract, "--prompt", self.put("p.md", "Work.")

    def within(self, seconds, done):
        """Whether something has come true by then."""
        end = time.monotonic() + seconds
        while not done() and time.monotonic() < end:
            time.sleep(0.05)
        return done()

    def end_group(self, group):
        from cofleet import proc
        with contextlib.suppress(OSError):
            os.killpg(group, signal.SIGKILL)
        self.assertTrue(self.within(30, lambda: not proc.group_alive(group)))

    def killed(self, implement):
        """The start record of a run whose CLI was killed while its child, which has said and written all by then, sleeps on."""
        from cofleet import receipts, work_ops
        store = receipts.Store(sup.REPO_ID)
        keys = ("COFLEET_STATE_DIR", "COFLEET_CONFIG_DIR", "HOME", "TMPDIR", "CLAUDE_CONFIG_DIR", "PATH")
        cli = subprocess.Popen(
            ["python3", "-B", "-I", sup.CLI, *implement], cwd=self.repo, env=sup.clean_env(**{key: os.environ[key] for key in keys}),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )

        def is_heard():
            with open(store.log_path(run["run_id"]), "rb") as handle:
                return b'"tool_result"' in handle.read()

        try:
            self.assertTrue(self.within(60, lambda: os.path.exists(os.path.join(self.tmp, "bin", "asleep"))))
            [run] = work_ops.load_work_runs(store)
            self.addCleanup(self.end_group, run["pgid"])
            self.within(5, is_heard)  # it is killed also when nothing gets there: what follows from that is for the test to say
        finally:
            cli.kill()
            cli.wait(30)
        return run

    def test_a_write_is_on_record_also_when_the_run_is_killed_right_after_it(self):
        """Nobody empties a buffer after a SIGKILL, and git says nothing of a file that it ignores: only the log on the disk does."""
        self.trust()
        self.commit("ignore", {".gitignore": ".env\n"})
        self.fake_work_claude(writes={".env": "x = 1\n"}, sleep=60)
        implement = self.implement("src/")
        self.end_group(self.killed(implement)["pgid"])
        self.assertEqual(self.git("status", "--porcelain"), "")
        for more in ((), ("--recover-crashed",)):
            ran = self.swarm(*implement, *more)
            self.assertEqual((ran.code, ran.error), (20, "scope_violation"), str(ran))
            self.assertIn("out-of-scope paths: .env", ran.err)
        self.assertEqual(len(self.calls()), 1, "nothing more was spent")

    def test_a_crashed_run_whose_child_goes_on_keeps_the_worktree(self):
        from cofleet import receipts, work_ops
        self.trust()
        self.fake_work_claude(writes={"src/app.py": "half = 1\n"}, sleep=60)
        implement = self.implement("src/")
        run = self.killed(implement)
        for more in ((), ("--recover-crashed",)):
            ran = self.swarm(*implement, *more)
            self.assertEqual((ran.code, ran.error), (69, "state_locked"), str(ran))
            self.assertIn("previous implement run %s child process group %d is still running" % (run["run_id"], run["pgid"]), ran.err)
        self.assertEqual([one["run_id"] for one in work_ops.load_work_runs(receipts.Store(sup.REPO_ID))], [run["run_id"]])
        self.assertEqual(len(self.calls()), 1, "no other was let in beside it")

        self.end_group(run["pgid"])
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        self.ok(*implement, "--recover-crashed")
        self.assertEqual(self.receipts().of("implement")[-1]["body"]["changed_paths"], ["src/app.py"])

    def leaving(self, **scenario):
        """A claude whose run leaves something behind that no signal to its group reaches, and that holds its output open."""
        self.addCleanup(self.end_left)
        self.fake_work_claude(leaves=60, **scenario)

    def end_left(self):
        with contextlib.suppress(FileNotFoundError), open(os.path.join(self.tmp, "bin", "left"), encoding="utf-8") as handle:
            for line in handle:
                with contextlib.suppress(OSError):
                    os.killpg(int(line), signal.SIGKILL)

    def run_here(self, run, order, **env):
        """(what a run in this process has raised, or None, and what it said on stderr). It does not wait long for its output to close."""
        from cofleet import config, gitio, proc, receipts
        from cofleet.base import SwarmError
        call, said = (gitio.open_repo(self.repo), receipts.Store(sup.REPO_ID), config.load_user_config(), order), io.StringIO()
        with sup.environment(**env), mock.patch.object(proc, "DRAIN", 0.3), contextlib.redirect_stderr(said):
            try:
                run(*call)
            except SwarmError as error:
                return error, said.getvalue()
        return None, said.getvalue()

    def test_a_run_that_may_have_left_something_running_is_no_success(self):
        """It may still write. So nothing is done on its word, its record stays, and no other run begins as if it were over."""
        from cofleet import receipts, work, work_ops
        self.trust()
        self.commit("more", {"src/drop.py": "bye\n"})
        store, prompt = receipts.Store(sup.REPO_ID), self.put("p.md", "Work.")
        contract = self.put("c.json", json.dumps({
            "allowed_paths": ["src/"], "requested_operations": [{"op": "chmod", "path": "src/app.py", "mode": "0755"}]}))
        implement = ("implement", "--contract", contract, "--prompt", prompt)
        self.leaving(result_text='```cofleet-ops\n[{"op":"delete","path":"src/drop.py"}]\n```')

        error, said = self.run_here(work.run_implement, work.ImplementOrder(contract, prompt))
        self.assertIsNotNone(error, "it ended with 0, and is no success all the same")
        self.assertEqual((error.code, error.exit, error.retryable), ("cleanup_unconfirmed", 70, False))
        [receipt] = self.receipts().of("implement")
        body = receipt["body"]
        self.assertEqual((body["outcome"], body["reasons"], body["cleanup"]), ("invalid", ["cleanup_unconfirmed"], "unconfirmed"))
        self.assertEqual((body["applied_operations"], self.git("status", "--porcelain")), ([], ""), "neither its operations nor those of the contract")
        [run] = work_ops.load_work_runs(store)
        self.assertEqual((run["run_id"], run["cleanup"], run["session_id"], run["restricted"]), (receipt["id"], "unconfirmed", "sess-impl-001", True))
        self.assertNotIn("--continue-run", said)

        # Its group is gone and the worktree is clean, and still nobody knows whether it is over.
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        refused = self.swarm(*implement)
        self.assertEqual((refused.code, refused.error), (20, "worktree_dirty"), str(refused))
        for word in (run["run_id"], "did not end cleanly", "sess-impl-001", "may still be running", "--recover-crashed"):
            self.assertIn(word, refused.err)
        self.assertEqual((len(self.calls()), work_ops.load_work_runs(store)), (1, [run]), "nothing was spent, and nothing is forgotten")
        self.ok(*implement, "--recover-crashed")
        self.assertEqual(work_ops.load_work_runs(store), [])

    def test_what_may_still_be_running_counts_for_more_than_a_timeout_and_for_less_than_a_violation(self):
        from cofleet import receipts, work, work_ops
        self.trust()
        store, implement = receipts.Store(sup.REPO_ID), self.implement("src/")
        late = {"COFLEET_TEST_TIMEOUT": "3"}
        for scenario, env, exit_code, outcome, reasons in (
            ({"sleep": 60}, late, 70, "invalid", ["cleanup_unconfirmed", "timeout"]),
            ({"writes": {"README.md": "out of scope\n"}}, {}, 20, "scope_violation", ["scope_violation", "cleanup_unconfirmed"]),
            ({"tools": ["Read", "Edit", "Write", "Bash"]}, {}, 70, "invalid", ["isolation_violation", "cleanup_unconfirmed"]),
        ):
            self.leaving(**scenario)
            error, said = self.run_here(work.run_implement, work.ImplementOrder(implement[2], implement[4]), **env)
            self.assertIsNotNone(error, scenario)
            self.assertEqual((error.code, error.exit, error.retryable), (reasons[0], exit_code, False), scenario)
            receipt = self.receipts().of("implement")[-1]
            self.assertEqual((receipt["body"]["outcome"], receipt["body"]["reasons"]), (outcome, reasons))
            self.assertNotIn("--continue-run", said, "nobody goes on beside it")
            [run] = work_ops.load_work_runs(store)
            self.assertEqual((run["run_id"], run["cleanup"]), (receipt["id"], "unconfirmed"))
            work_ops.delete_work_run(store, run["run_id"])
            self.git("checkout", "--", ".")

    def test_a_design_of_an_architect_that_may_have_left_something_running_is_kept_as_text_only(self):
        from cofleet import receipts, work, work_ops
        self.trust()
        self.leaving(text="## Design\n\nKeep state isolated.\n")
        implement = self.implement("src/")
        error, _ = self.run_here(work.run_architect, work.ArchitectOrder(implement[4], mode="upfront"))
        self.assertIsNotNone(error)
        self.assertEqual((error.code, error.exit, error.retryable), ("cleanup_unconfirmed", 70, False))
        [receipt] = self.receipts().of("architect")
        self.assertEqual((receipt["body"]["outcome"], receipt["body"]["cleanup"]), ("invalid", "unconfirmed"))
        with open(receipt["body"]["output_path"], encoding="utf-8") as handle:
            self.assertIn("Keep state isolated.", handle.read(), "it has cost something, so it can be read")
        self.assertEqual(work_ops.load_design_links(receipts.Store(sup.REPO_ID)), [])
        refused = self.swarm(*implement, "--design", receipt["id"])
        self.assertEqual((refused.code, refused.error, len(self.calls())), (64, "usage", 1), str(refused))

    def test_a_run_with_something_left_waits_for_its_group_and_then_for_the_user(self):
        self.trust()
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        implement, left = self.implement("src/"), subprocess.Popen(["sleep", "60"], start_new_session=True)
        try:
            self.crash("i-1111111111111111", pgid=left.pid, cleanup="unconfirmed")
            for more in ((), ("--recover-crashed",)):
                ran = self.swarm(*implement, *more)
                self.assertEqual((ran.code, ran.error), (69, "state_locked"), str(ran))
        finally:
            left.kill()
            left.wait(30)
        ran = self.swarm(*implement)
        self.assertEqual((ran.code, ran.error), (20, "worktree_dirty"), str(ran))
        self.assertEqual(self.calls(), [])
        self.ok(*implement, "--recover-crashed")

        # One that was confirmed to be over, and whose CLI died before it was forgotten, is an ordinary crash: a clean worktree settles it.
        self.git("checkout", "--", ".")
        self.crash("i-2222222222222222", cleanup="confirmed")
        self.ok(*implement)

    def test_a_start_record_that_nobody_can_read_is_told(self):
        from cofleet import receipts, work_ops
        store, sound = receipts.Store(sup.REPO_ID), self.crash("i-1111111111111111", pgid=1)
        with open(sound, encoding="utf-8") as handle:
            run = json.load(handle)
        path = os.path.join(os.path.dirname(sound), "i-2222222222222222.json")
        own = dict(run, run_id="i-2222222222222222")

        def check(said):
            corrupt = []
            self.assertEqual(work_ops.load_work_runs(store, corrupt), [run], said)
            self.assertEqual([line.startswith(path + ": ") for line in corrupt], [True], (said, corrupt))
            self.assertEqual(work_ops.load_work_runs(store), [run], "who does not ask goes on without it")

        for text in ("", "{", "[]", "{}", "null", '{"run_id": NaN}'):
            self.put(path, text)
            check(text)
        for field, values in (
            ("run_id", ("i-1111111111111111", None)), ("worktree_id", (None, 1)), ("pre_state", (None, [], {"a": "x"}, {"a": None})),
            ("pgid", ("12", None, True, 1.5, 0, -1, 2**31)), ("started_ns", ("1", None)), ("session_id", (1, ["x"])),
            ("restricted", (None, 1, 0, "true")),
        ):
            for value in values:
                self.put(path, json.dumps(dict(own, **{field: value})))
                check((field, value))
        for field in ("run_id", "worktree_id", "pre_state"):
            self.put(path, json.dumps({key: value for key, value in own.items() if key != field}))
            check("without " + field)
        for pgid in (1, 2**31 - 1):
            self.put(path, json.dumps(dict(own, pgid=pgid)))
            corrupt = []
            self.assertEqual((work_ops.load_work_runs(store, corrupt), corrupt), ([run, dict(own, pgid=pgid)], []))

        os.unlink(path)
        os.mkdir(path)
        check("a directory")
        os.rmdir(path)
        os.symlink(os.path.join(self.tmp, "nowhere"), path)
        check("a link that leads nowhere")
        os.unlink(path)
        if os.geteuid():
            self.put(path, json.dumps(own), 0o000)
            check("one that may not be read")
            os.unlink(path)

        # Before there is a child the record has no pgid, an older one does not say whether its run was restricted, and one that another run
        # has just deleted is no secret of anybody.
        self.put(path, json.dumps({key: value for key, value in own.items() if key not in ("pgid", "restricted")}))
        corrupt, listdir = [], os.listdir
        self.assertEqual([one["run_id"] for one in work_ops.load_work_runs(store, corrupt)], ["i-1111111111111111", "i-2222222222222222"])
        with mock.patch.object(os, "listdir", lambda folder: [*listdir(folder), "i-3333333333333333.json"]):
            self.assertEqual(len(work_ops.load_work_runs(store, corrupt)), 2)
        self.assertEqual(corrupt, [])

    def test_a_start_record_that_nobody_can_read_stops_every_worktree(self):
        """It may be of any of them, and hold what is needed to tell what a run has done there."""
        self.trust()
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        implement, other = self.implement("src/"), os.path.join(self.tmp, "other")
        self.git("worktree", "add", "-q", "-b", "feat/other", other, "main")
        path = self.crash("i-1111111111111111")
        self.put(path, "{")
        for more in ((), ("--recover-crashed",), ("-C", other), ("-C", other, "--recover-crashed")):
            ran = self.swarm(*implement, *more)
            self.assertEqual((ran.code, ran.error), (20, "corrupt_receipt"), (more, str(ran)))
            self.assertIn(path, ran.err)
            self.assertFalse(ran.done["retryable"])
        self.assertEqual((self.calls(), os.path.isfile(path)), ([], True), "nothing was spent, and nothing is forgotten")
        os.unlink(path)
        self.ok(*implement)

    def test_start_records_that_nobody_can_list_are_not_taken_for_none(self):
        from cofleet import receipts, work_ops
        if not os.geteuid():
            self.skipTest("root may read everything")
        self.trust()
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        store, implement, corrupt = receipts.Store(sup.REPO_ID), self.implement("src/"), []
        self.assertEqual((work_ops.load_work_runs(store, corrupt), corrupt), ([], []), "a folder that is not there holds none")

        folder = os.path.dirname(self.crash("i-1111111111111111"))
        os.chmod(folder, 0)
        self.addCleanup(os.chmod, folder, 0o700)
        self.assertEqual(work_ops.load_work_runs(store, corrupt), [])
        self.assertEqual([line.startswith(folder + ": ") for line in corrupt], [True], corrupt)
        self.assertRaisesCode("state_unwritable", work_ops.load_work_runs, store)
        for more in ((), ("--recover-crashed",)):
            ran = self.swarm(*implement, *more)
            self.assertEqual((ran.code, ran.error, ran.done["retryable"]), (20, "corrupt_receipt", False), str(ran))
            self.assertIn(folder, ran.err)
            self.assertIn("never the whole folder", ran.err)
        self.assertEqual(self.calls(), [], "nothing was spent")
        os.chmod(folder, 0o700)
        self.assertEqual(len(work_ops.load_work_runs(store)), 1, "and nothing is forgotten")
        self.ok(*implement)

    def test_links_that_nobody_can_list_are_not_written_over(self):
        from cofleet import receipts, work_ops
        if not os.geteuid():
            self.skipTest("root may read everything")
        store, design = receipts.Store(sup.REPO_ID), "a-1111111111111111"
        folder = os.path.dirname(work_ops.save_design_link(store, design, {
            "schema_version": 1, "run_id": design, "branch": "feat/x", "created_ns": 1, "implement_links": [{"branch": "feat/a"}]}))
        os.chmod(folder, 0o300)  # a file could be written there all the same
        self.addCleanup(os.chmod, folder, 0o700)
        self.assertRaisesCode("state_unwritable", work_ops.link_design_implement, store, design, {"branch": "feat/b"})
        os.chmod(folder, 0o700)
        [link] = work_ops.load_design_links(store)
        self.assertEqual(link["implement_links"], [{"branch": "feat/a"}])

    def test_a_link_that_nobody_can_go_by_is_told(self):
        """It says for which branch a run wrote, so without it nobody knows whose work that is."""
        from cofleet import receipts, work_ops
        store, corrupt = receipts.Store(sup.REPO_ID), []
        self.assertEqual((work_ops.load_impl_links(store, corrupt), corrupt), ([], []), "a folder that is not there holds none")
        sound, path = (work_ops.save_impl_link(store, "i-" + digit * 16, branch, "w1", 1) for digit, branch in (("1", "feat/x"), ("2", None)))
        links = work_ops.load_impl_links(store, corrupt)
        self.assertEqual(([link["branch"] for link in links], corrupt), (["feat/x", None], []), "a checkout on no branch has none to tell")
        [link, own] = links

        def check(said):
            corrupt = []
            self.assertEqual(work_ops.load_impl_links(store, corrupt), [link], said)
            self.assertEqual([line.startswith(path + ": ") for line in corrupt], [True], (said, corrupt))
            self.assertEqual(work_ops.load_impl_links(store), [link], "who does not ask goes on without it")

        for text in ("", "{", "[]", "{}", "null"):
            self.put(path, text)
            check(text)
        for field, values in (("run_id", (link["run_id"], None)), ("branch", (1, ["feat/x"], "feat/\ud800")), ("worktree_id", (None, 1, "w\ud800")), ("created_ns", ("1", 1.5, True, None))):
            for value in values:
                self.put(path, json.dumps(dict(own, **{field: value})))
                check((field, value))
            self.put(path, json.dumps({key: value for key, value in own.items() if key != field}))
            check("without " + field)
        if os.geteuid():
            os.chmod(path, 0)
            check("one that may not be read")
            os.chmod(path, 0o600)
        self.put(path, json.dumps(own))
        self.assertEqual((work_ops.load_impl_links(store, corrupt), corrupt), ([link, own], []))
        self.assertTrue(os.path.isfile(sound))

    def test_a_repository_in_the_worktree_is_told_by_its_commit_and_by_what_lies_in_it(self):
        """Git shows one dirty path for all of it. When it was dirty before, that it still is hides what has been done there since."""
        from cofleet import gitio, work_ops
        repo = gitio.open_repo(self.repo)

        def write(path, text):
            return lambda: self.put(os.path.join(self.repo, path), text)

        def commit(folder, text):
            def done():
                write(folder + "/a.py", text)()
                self.git("add", "-A", cwd=os.path.join(self.repo, folder))
                self.git("commit", "-q", "-m", text, cwd=os.path.join(self.repo, folder))
            return done

        for folder in ("sub", "loose"):
            os.mkdir(os.path.join(self.repo, folder))
            self.git("init", "-q", "-b", "main", cwd=os.path.join(self.repo, folder))
            commit(folder, "a = 0")()
            if folder == "sub":
                self.commit("a submodule")
                self.assertEqual(work_ops.capture_worktree_state(repo), {})
        for folder in ("sub", "loose"):  # one that the repository has a commit of, and one that it knows nothing of
            for name, step in (
                ("a commit", commit(folder, "a = 1")), ("one more", commit(folder, "a = 2")), ("an edit", write(folder + "/a.py", "a = 3")),
                ("another one of the same file", write(folder + "/a.py", "a = 4")), ("a new file", write(folder + "/b.py", "b = 1")),
                ("that one once more", write(folder + "/b.py", "b = 2")), ("its mode", lambda: os.chmod(os.path.join(self.repo, folder, "b.py"), 0o755)),
            ):
                before = work_ops.capture_worktree_state(repo)
                self.assertEqual(work_ops.diff_worktree_state(repo, before), [], "nobody has touched it")
                step()
                self.assertEqual([path.rstrip("/") for path in work_ops.diff_worktree_state(repo, before)], [folder], (folder, name))

    def test_the_lock_of_a_run_goes_with_it_and_that_of_the_worktree_stays(self):
        from cofleet import proc, receipts, work
        self.trust()
        store, implement = receipts.Store(sup.REPO_ID), self.implement("src/")
        own, seen, found, stream = "wt-%s.lock" % work._worktree_id(self.repo), [], [], proc.stream

        def watched(*given, **more):
            seen.append((receipts.active_runs(self.state), sorted(name[:2] for name in os.listdir(store.runs))))
            return stream(*given, **more)

        for scenario, env, code in (({}, {}, None), ({"sleep": 60}, {"COFLEET_TEST_TIMEOUT": "3"}, "timeout")):
            self.fake_work_claude(**scenario)
            for run, order in ((work.run_implement, work.ImplementOrder(implement[2], implement[4])), (work.run_architect, work.ArchitectOrder(implement[4]))):
                with mock.patch.object(proc, "stream", watched):
                    error, said = self.run_here(run, order, **env)
                self.assertEqual(error and error.code, code, said)
                self.assertEqual(os.listdir(store.runs), [own])
            found.append(os.stat(os.path.join(store.runs, own)).st_ino)
        self.assertEqual(seen, [(1, ["i-", "wt"]), (1, ["a-", "wt"])] * 2)
        self.assertEqual(found[0], found[1], "it is the same file for every run, or two could hold one each")

    def test_a_look_at_the_lock_of_a_worktree_keeps_no_run_out(self):
        """`status` tries it too, and holds it for a moment. That is no other run."""
        import fcntl
        import threading
        from cofleet import receipts, work
        self.trust()
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        store, implement, check = receipts.Store(sup.REPO_ID), self.implement("src/"), work.claude_backend.check_settings_root
        store._make()
        descriptor = receipts._open_lock(os.path.join(store.runs, "wt-%s.lock" % work._worktree_id(self.repo)))
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        timer = threading.Timer(0.2, os.close, (descriptor,))

        def then_for_a_moment(root):
            """The last step before the run asks for the lock."""
            check(root)
            timer.start()

        with mock.patch.object(work.claude_backend, "check_settings_root", then_for_a_moment):
            error, said = self.run_here(work.run_implement, work.ImplementOrder(implement[2], implement[4]))
        timer.join()
        self.assertIsNone(error, said)
        self.assertEqual(self.receipts().of("implement")[0]["body"]["outcome"], "ok")

    def test_a_run_that_is_not_let_in_leaves_no_start_record(self):
        from cofleet import receipts, work, work_ops
        from cofleet.base import SwarmError
        self.trust()
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        store, implement = receipts.Store(sup.REPO_ID), self.implement("src/")
        with mock.patch.object(receipts.Store, "begin", side_effect=SwarmError("state_locked", "somebody else writes")):
            error, _ = self.run_here(work.run_implement, work.ImplementOrder(implement[2], implement[4]))
        self.assertEqual((error.code, work_ops.load_work_runs(store), self.calls()), ("state_locked", [], []))
        self.assertEqual(work_ops.load_impl_links(store), [], "nor a word about its branch")

    def test_the_branch_of_a_run_is_on_record_beside_its_receipt(self):
        """With a design and without one, also when the run came to nothing: it may have written by then."""
        from cofleet import receipts, work_ops
        self.trust()
        self.fake_work_claude(text="## Design\n\nKeep state isolated.\n")
        self.ok("architect", "--prompt", self.put("p.md", "Work."), "--mode", "upfront")
        design, implement = self.receipts().of("architect")[-1]["id"], self.implement("src/")
        for args, writes, code in (((), "src/app.py", 0), (("--design", design), "src/app.py", 0), ((), "other.py", 20)):
            self.fake_work_claude(writes={writes: "after = 1\n"})
            ran = self.swarm(*implement, *args)
            self.assertEqual(ran.code, code, str(ran))
            self.git("checkout", "-q", "--", "src/app.py")
        os.unlink(os.path.join(self.repo, "other.py"))
        self.git("checkout", "-q", "--detach")
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        self.ok(*implement)

        runs = self.receipts().of("implement")
        self.assertEqual([run["body"]["outcome"] == "ok" for run in runs], [True, True, False, True])
        links = {link["run_id"]: link for link in work_ops.load_impl_links(receipts.Store(sup.REPO_ID))}
        head = self.git("rev-parse", "HEAD")
        self.assertEqual(links, {run["id"]: {
            "schema_version": 1, "run_id": run["id"], "branch": branch, "worktree_id": run["body"]["worktree_id"], "created_ns": links[run["id"]]["created_ns"],
            "target_ref": "refs/remotes/origin/main", "head_sha": head,
        } for run, branch in zip(runs, ("feat/x", "feat/x", "feat/x", None))}, "a checkout on no branch has none to tell")
        for run in runs:
            self.assertLess(links[run["id"]]["created_ns"], run["created_ns"], "it is there before the receipt")

    def test_the_session_of_a_run_is_the_one_that_its_events_name(self):
        """Until one does, it is the session that was asked for. The one that is on record is the one that can be resumed."""
        from cofleet import work
        self.trust()
        implement, run_id = self.implement("src/"), None
        for session, expected in (("sess-a", "sess-a"), ("", "sess-a"), ("sess-b", "sess-b")):
            self.fake_work_claude(session_id=session)
            self.ok(*implement, *(("--continue-run", run_id) if run_id else ()))
            latest = self.receipts().of("implement")[-1]
            self.assertEqual(latest["body"]["session_id"], expected)
            run_id = latest["id"]

        heard = []
        log = work._WorkLog(os.path.join(self.tmp, "a.log"), "implement", on_session=heard.append)
        log.feed(b'{"session_id": "  "}\n{"session_id": " sess-1 "}\n{"session_id": "sess-2"}\n')
        log.close()
        self.assertEqual(heard, [" sess-1 "], "to the letter, as for the events")

    def test_a_run_that_ran_out_of_time_says_how_to_go_on(self):
        from cofleet import gitio, work
        self.trust()
        contract, prompt = self.put("the contract.json", json.dumps({"allowed_paths": ["src/"]})), self.put("it's a prompt.md", "Work.")
        self.fake_work_claude(session_id="sess-late", writes={"src/app.py": "half = 1\n"}, sleep=60)
        ran = self.swarm("implement", "--contract", contract, "--prompt", prompt, "--effort", "high", COFLEET_TEST_TIMEOUT="3")
        self.assertEqual((ran.code, ran.error), (124, "timeout"), str(ran))
        first = self.receipts().of("implement")[-1]
        [line] = [line for line in ran.err.splitlines() if "--continue-run" in line]
        words = shlex.split(line.split(": ", 2)[2])
        self.assertEqual((words[1:3], os.path.realpath(words[3])), (["-B", "-I"], os.path.realpath(sup.CLI)))
        self.assertEqual(words[words.index("--continue-run") + 1], first["id"])

        # What it says can be run as it stands, from anywhere.
        self.fake_work_claude(session_id="sess-late", writes={"src/app.py": "whole = 1\n"})
        self.ok(*words[4:], python=words[:3], cwd=self.tmp)
        argv = self.calls()[-1]["argv"]
        self.assertEqual((argv[argv.index("--resume") + 1], argv[argv.index("--effort") + 1]), ("sess-late", "high"))
        self.assertEqual(self.receipts().of("implement")[-1]["body"]["continued_from"], first["id"])

        repo, order = gitio.open_repo(self.repo), work.ImplementOrder(contract, prompt)
        for body, is_told in (
            ({}, True), ({"reasons": ["idle_timeout"]}, True), ({"reasons": ["timeout", "usage"]}, True), ({"reasons": ["api_error"]}, False),
            ({"session_id": None}, False), ({"continuation_index": work.MAX_CONTINUATIONS}, False),
            ({"reasons": ["scope_violation", "timeout"]}, False), ({"reasons": ["cleanup_unconfirmed", "timeout"]}, False),
        ):
            said = io.StringIO()
            with contextlib.redirect_stderr(said):
                work._tell_continuation(repo, order, "i-1", dict({"reasons": ["timeout"], "session_id": "s", "continuation_index": 2}, **body))
            self.assertEqual("--continue-run i-1" in said.getvalue(), is_told, body)

    def test_a_contract_that_hardly_bounds_a_run_is_told_and_not_refused(self):
        self.trust()
        self.fake_work_claude()
        many = ["src/%d.py" % number for number in range(21)]
        for allowed, said in ((["src/"], ["the contract opens all of src/"]), (many, ["the contract has 21 allowed_paths"]), (many[:20], []), (["docs/"], [])):
            implement = self.implement(*allowed)
            ran = self.ok(*implement)
            warned = [line for line in ran.err.splitlines() if "warning: the contract" in line]
            self.assertEqual([part in line for part, line in zip(said, warned)], [True] * len(said), (allowed, warned))
            self.assertEqual(len(warned), len(said), warned)
            if said:
                again = self.ok(*implement, "--continue-run", self.receipts().of("implement")[-1]["id"])
                self.assertNotIn("warning: the contract", again.err, "it was told of already")

    def red(self, *argv):
        """The arguments of an implement run whose contract names this command as its red_test."""
        contract = self.put("c-red.json", json.dumps({"allowed_paths": ["src/"], "red_test": list(argv)}))
        return "implement", "--contract", contract, "--prompt", self.put("p-red.md", "Mend it.")

    def test_a_red_test_fails_before_the_change_and_passes_after_it(self):
        from cofleet import receipts, work_ops
        self.fake_work_claude(writes={"src/app.py": "fixed = 1\n"})
        implement = self.red("grep", "-q", "fixed", "src/app.py")
        ran = self.ok(*implement, "--json")
        self.assertEqual(ran.result()["red_test"], {"before": "failed", "after": "passed"})
        self.assertIn("red_test fails before the change (exit 1), as it should", ran.err)
        self.assertIn("red_test passes after the change", ran.err)
        self.assertIn("`grep -q fixed src/app.py`", self.calls()[-1]["prompt"], "Claude is told what has to pass")
        [body] = [run["body"] for run in self.receipts().of("implement")]
        self.assertEqual((body["outcome"], body["changed_paths"], "red_test" in body), ("ok", ["src/app.py"], False), "the receipt is as it always was")

        # Now it passes already, so it would prove nothing about one more change.
        refused = self.ok(*implement, code=64)
        self.assertEqual(refused.error, "usage")
        self.assertIn("red_test passes already", refused.err)
        self.assertEqual((len(self.calls()), len(self.receipts().of("implement"))), (1, 1), "nothing was spent")
        self.assertEqual(work_ops.load_work_runs(receipts.Store(sup.REPO_ID)), [])

    def test_a_red_test_that_still_fails_is_told_and_a_run_that_goes_on_proves_nothing_anew(self):
        implement = self.red("grep", "-q", "fixed", "src/app.py")
        self.fake_work_claude(writes={"src/app.py": "half = 1\n"})
        ran = self.ok(*implement)
        self.assertIn("red_test does NOT pass (failed) after the change", ran.err)
        self.assertIn("implement: ok (changed=1, ops=0, red_test failed)", ran.out, "that is told, and decides nothing")

        # What goes on with another run finds the change half made, or even whole.
        self.fake_work_claude(writes={"src/app.py": "fixed = 1\n"})
        for _ in range(2):
            ran = self.ok(*implement, "--continue-run", self.receipts().of("implement")[-1]["id"], "--json")
            self.assertEqual(ran.result()["red_test"], {"after": "passed"})
            self.assertNotIn("before the change", ran.err)
        self.crash("i-%016x" % 7)
        self.assertEqual(self.ok(*implement, "--recover-crashed", "--json").result()["red_test"], {"after": "passed"}, "so does one after a crash")

    def test_what_a_red_test_leaves_behind_is_no_work_of_claude(self):
        self.fake_work_claude(writes={"src/app.py": "fixed = 1\n"})
        ran = self.ok(*self.red("sh", "-c", "echo COFLEET_DONE x; echo x > left.txt; exit 3"), "--json")
        self.assertIn("(exit 3), as it should", ran.err)
        self.assertIn("\n| COFLEET_DONE x\n", ran.err, "it says nothing in our name")
        self.assertEqual(ran.result()["red_test"], {"before": "failed", "after": "failed"})
        body = self.receipts().of("implement")[-1]["body"]
        self.assertEqual((body["changed_paths"], body["scope_violated"]), (["src/app.py"], False), "left.txt lies outside of the contract")

    def test_a_red_test_without_a_result_stops_the_run(self):
        from cofleet import work_ops
        self.fake_work_claude()
        for argv in (("no-such-program",), ("./no-such-file", "x")):
            ran = self.ok(*self.red(*argv), code=64)
            self.assertEqual(ran.error, "usage")
            self.assertIn("did not come to a result (spawn_failed)", ran.err)
        for wrong in ("grep -q x src/app.py", [], [""], [1]):
            contract = self.put("c-wrong.json", json.dumps({"allowed_paths": ["src/"], "red_test": wrong}))
            self.assertEqual(self.ok("implement", "--contract", contract, "--prompt", self.put("p.md", "Work."), code=64).error, "usage", wrong)
        self.assertEqual((self.calls(), self.receipts().of("implement")), ([], []), "nothing was spent")
        with mock.patch.object(work_ops, "RED_SECONDS", 0.2), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(work_ops.run_red_test(("sleep", "30"), self.repo), ("timeout", None))
        done = work_ops.proc.Result(exit=1, ended="exit", cleanup="unconfirmed", duration_ms=10, stderr=b"")
        with mock.patch.object(work_ops.proc, "stream", return_value=done), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(work_ops.run_red_test(("true",), self.repo), ("cleanup_unconfirmed", 1))

    def test_a_mode_without_its_guide_is_refused(self):
        from cofleet import base, work
        prompt = self.put("p.md", "Design.")
        report = self.put("r.md", "Claim.\n")
        for mode, attach in (("upfront", []), ("rework", []), ("converge", [report])):
            order = work.ArchitectOrder(prompt, mode=mode, attach=attach)
            self.assertTrue(work._collect_architect_inputs(order)["guide/%s.md" % mode].strip())
            with mock.patch.object(base, "PLUGIN_DIR", self.tmp):
                self.assertIn(mode + ".md", str(self.assertRaisesCode("usage", work._collect_architect_inputs, order)))

    def test_converge_without_a_report_is_refused(self):
        self.trust()
        self.fake_work_claude()
        prompt = self.put("c.md", "Converge.\n")
        ran = self.ok("architect", "--mode", "converge", "--prompt", prompt, code=64)
        self.assertEqual(ran.error, "usage")
        self.assertIn("--attach", ran.err)
        self.assertEqual((self.calls(), self.receipts().of("architect")), ([], []))

    def test_converge_is_one_run_with_its_guide(self):
        from cofleet import receipts, work_ops
        self.trust()
        a = self.put(os.path.join(self.tmp, "d1", "report.md"), "line 1\nline 2\n")
        b = self.put(os.path.join(self.tmp, "d2", "report.md"), "line 1\nline 2\n")
        prompt = self.put("c.md", "Converge both.\n")
        self.fake_work_claude(pages=[["inputs/attach-1/report.md", 1, 2], ["inputs/attach-2/report.md", 1, 2]])
        ran = self.ok("architect", "--mode", "converge", "--prompt", prompt, "--attach", a, "--attach", b, "--json")
        self.assertEqual(len(self.calls()), 1)
        recs = self.receipts().of("architect")
        self.assertEqual(len(recs), 1)
        self.assertEqual(set(recs[0]["body"]["input_sha256"]), {"prompt.md", "guide/converge.md", "attach-1/report.md", "attach-2/report.md"})
        self.assertEqual(ran.result()["unread_attachments"], [])
        self.assertNotIn("unread_attachments", recs[0]["body"])
        links = work_ops.load_design_links(receipts.Store(sup.REPO_ID))
        self.assertEqual(links[-1]["mode"], "converge")

    def test_unread_attachment_is_told_in_every_mode(self):
        self.trust()
        self.commit("change", {"src/app.py": "x = 2\n"})
        part = self.put("part.md", "".join("l%d\n" % n for n in range(1, 11)))
        skip = self.put("skip.md", "a\nb\nc\n")
        prompt = self.put("p.md", "Check.\n")
        for mode in (None, "upfront", "rework", "converge"):
            self.fake_work_claude(pages=[["inputs/attach-1/part.md", 1, 5]])
            args = ["architect", "--prompt", prompt, "--attach", part, "--attach", skip, "--json"]
            if mode:
                args[1:1] = ["--mode", mode]
            ran = self.ok(*args)
            self.assertEqual(ran.result()["unread_attachments"], ["attach-1/part.md", "attach-2/skip.md"], mode)
            self.assertIn("attach-1/part.md", ran.err, mode)
            self.assertIn("attach-2/skip.md", ran.err, mode)
            self.assertNotIn("unread_attachments", self.receipts().of("architect")[-1]["body"], mode)

    def test_unread_is_empty_when_parts_join(self):
        self.trust()
        whole = self.put("whole.md", "".join("l%d\n" % n for n in range(1, 11)))
        prompt = self.put("p.md", "Check.\n")
        self.fake_work_claude(pages=[["inputs/attach-1/whole.md", 1, 6], ["inputs/attach-1/whole.md", 7, 10]])
        ran = self.ok("architect", "--mode", "upfront", "--prompt", prompt, "--attach", whole, "--json")
        self.assertEqual(ran.result()["unread_attachments"], [])
        self.assertNotIn("did not read", ran.err)

    def test_unread_flags_overlong_line_even_when_all_line_numbers_read(self):
        self.trust()
        prompt = self.put("p.md", "Check.\n")
        for idx, text in enumerate(("x" * 2001 + "\n", "x" * 1500 + "\f" + "x" * 1500 + "\n", "x" * 1500 + "\u2028" + "x" * 1500 + "\n"), 1):
            wide = self.put("wide%d.md" % idx, text)
            self.fake_work_claude(pages=[["inputs/attach-1/wide%d.md" % idx, 1, 1]])
            ran = self.ok("architect", "--mode", "upfront", "--prompt", prompt, "--attach", wide, "--json")
            self.assertEqual(ran.result()["unread_attachments"], ["attach-1/wide%d.md" % idx], idx)
            self.assertIn("attach-1/wide%d.md" % idx, ran.err, idx)

    def test_unread_replay_io_error_preserves_ok_receipt_and_skips_when_unattached(self):
        from cofleet import config, gitio, receipts, work
        self.trust()
        rep = self.put("rep.md", "ok\n")
        prompt = self.put("p.md", "Check.\n")
        self.fake_work_claude(pages=[["inputs/attach-1/rep.md", 1, 1]])
        repo, store, cfg = gitio.open_repo(self.repo), receipts.Store(sup.REPO_ID), config.load_user_config()
        real_open = open
        log_reads = {"n": 0}

        def flaky_open(path, mode="r", *a, **kw):
            if isinstance(path, str) and path.endswith(".log") and "r" in mode:
                log_reads["n"] += 1
                if log_reads["n"] >= 2:
                    raise OSError("transient log read failure")
            return real_open(path, mode, *a, **kw)

        order = work.ArchitectOrder(prompt, mode="upfront", attach=[rep])
        err = io.StringIO()
        with mock.patch("builtins.open", side_effect=flaky_open), contextlib.redirect_stderr(err):
            _, body, _ = work.run_architect(repo, store, cfg, order)
        self.assertEqual(body["outcome"], "ok")
        self.assertEqual(order.unread_attachments, ["attach-1/rep.md"])
        self.assertIn("attach-1/rep.md", err.getvalue())
        self.assertEqual(len(self.receipts().of("architect")), 1)
        # Unattached run must skip replay completely (1 log read only, no OSError).
        log_reads["n"] = 0
        plain = work.ArchitectOrder(prompt, mode="upfront")
        with mock.patch("builtins.open", side_effect=flaky_open), contextlib.redirect_stderr(io.StringIO()):
            _, plain_body, _ = work.run_architect(repo, store, cfg, plain)
        self.assertEqual(plain_body["outcome"], "ok")
        self.assertEqual(plain.unread_attachments, [])
        self.assertEqual(log_reads["n"], 1)

    def test_the_files_of_the_worktree_stop_no_run(self):
        """Claude Code works there as it does for the user, whose own .env lies there too. What is scanned is what goes along."""
        self.commit("ignore", {".gitignore": ".env\n"})
        secret = "sk-ant-api03-" + "B" * 48
        self.put(os.path.join(self.repo, ".env"), "API_KEY=%s\n" % secret)
        self.fake_work_claude(writes={"src/app.py": "ok = 1\n"})
        implement = self.implement("src/")
        ran = self.ok(*implement, "--json")
        self.assertEqual((ran.result()["changed_paths"], os.listdir(self.config)), (["src/app.py"], []), "and nobody has set anything")
        self.assertNotIn(secret, ran.out + ran.err + self.calls()[0]["prompt"])
        self.put(implement[4], "Use %s for it." % secret)
        self.assertEqual(self.ok(*implement, code=20).error, "pre_disclosure_secret")
        self.assertEqual(len(self.calls()), 1)

    def test_a_no_that_comes_while_a_run_is_made_ready_stops_it(self):
        from cofleet import config, gitio, receipts, work, work_ops
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        implement, store = self.implement("src/"), receipts.Store(sup.REPO_ID)
        about = (gitio.open_repo(self.repo), store, config.load_user_config())
        self.crash("i-1111111111111111")
        for run, order, last_step in (
            (work.run_architect, work.ArchitectOrder(implement[4]), "_architect_snapshot"),
            (work.run_implement, work.ImplementOrder(implement[2], implement[4], recover_crashed=True), "_check_crashed_work_runs"),
        ):
            self.past_consent("granted")

            def and_then_revoked(*given, step=getattr(work, last_step)):
                found = step(*given)
                self.past_consent("revoked")
                return found

            with mock.patch.object(work, last_step, and_then_revoked):
                self.assertRaisesCode("consent_revoked", run, *about, order)
        self.assertEqual((self.calls(), self.receipts().of("architect"), self.receipts().of("implement")), ([], [], []), "nothing was sent")
        self.assertEqual([one["run_id"] for one in work_ops.load_work_runs(store)], ["i-1111111111111111"], "and nothing was forgotten")

        self.past_consent("granted")
        self.ok(*implement, "--recover-crashed")

    def test_a_no_that_comes_right_before_a_run_is_let_in_stops_it(self):
        """Until the run has the lock anybody may still write, so it has to be asked there, whatever was found before."""
        from cofleet import config, gitio, receipts, work, work_ops
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        implement, store, let_in = self.implement("src/"), receipts.Store(sup.REPO_ID), work._running
        about = (gitio.open_repo(self.repo), store, config.load_user_config())

        @contextlib.contextmanager
        def revoked_before(*given):
            self.past_consent("revoked")
            with let_in(*given):
                yield

        for run, order in (
            (work.run_architect, work.ArchitectOrder(implement[4])), (work.run_implement, work.ImplementOrder(implement[2], implement[4])),
        ):
            self.past_consent("granted")
            with mock.patch.object(work, "_running", revoked_before):
                self.assertRaisesCode("consent_revoked", run, *about, order)
            self.assertEqual((self.calls(), os.listdir(store.logs), receipts.active_runs(self.state)), ([], [], 0), "nothing was sent")
        self.assertEqual((self.receipts().of("architect"), self.receipts().of("implement")), ([], []))
        self.assertEqual((work_ops.load_work_runs(store), work_ops.load_impl_links(store)), ([], []), "and nothing looks like a run that crashed")
        self.assertEqual(work_ops.load_places(store, []), {}, "nor is there a word about where either was")

    def test_a_wider_contract_makes_nothing_good_that_a_crashed_run_was_not_allowed(self):
        from cofleet import work_ops
        self.trust()
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        self.put(os.path.join(self.repo, "README.md"), "changed by the run that crashed\n")
        narrow, wide = self.implement("src/"), self.implement("src/", "README.md")
        digest = work_ops.load_contract(wide[2])[0].digest

        def refused(implement, said, **crashed):
            record = self.crash("i-1111111111111111", **crashed)
            for more in ((), ("--recover-crashed",)):
                ran = self.swarm(*implement, *more)
                self.assertEqual((ran.code, ran.error), (20, "scope_violation"), str(ran))
                self.assertIn(said, ran.err)
                self.assertTrue(os.path.isfile(record), "what is not settled is not forgotten")

        refused(wide, "out-of-scope paths: README.md (by its own contract)")
        refused(narrow, "out-of-scope paths: README.md (by the contract of this run)", allowed=("src/", "README.md"))
        # Of an older record nobody can tell what was allowed, unless this contract is the same.
        refused(wide, "its record does not say what that allowed", allowed=None)
        self.assertEqual(self.calls(), [], "nothing was spent")

        for crashed in ({"allowed": ("src/", "README.md")}, {"allowed": None, "digest": digest}):
            self.crash("i-1111111111111111", **crashed)
            self.ok(*wide, "--recover-crashed")
            self.assertEqual(self.receipts().of("implement")[-1]["body"]["changed_paths"], ["README.md", "src/app.py"])

    def test_the_record_of_a_crashed_run_stays_until_the_next_one_has_its_own(self):
        from cofleet import config, gitio, receipts, work, work_ops
        from cofleet.base import SwarmError
        self.trust()
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        repo, store, implement = gitio.open_repo(self.repo), receipts.Store(sup.REPO_ID), self.implement("src/")
        self.put(os.path.join(self.repo, "README.md"), "# Mine\n")
        before = work_ops.capture_worktree_state(repo)
        self.put(os.path.join(self.repo, "src/one.py"), "one = 1\n")
        self.crash("i-1111111111111111", pre_state=before)
        kept = work_ops.load_work_runs(store)
        order = work.ImplementOrder(implement[2], implement[4], recover_crashed=True)
        call = (repo, store, config.load_user_config(), order)

        with mock.patch.object(work_ops, "save_work_run", side_effect=SwarmError("state_unwritable", "the disk is full")):
            self.assertRaisesCode("state_unwritable", work.run_implement, *call)
        self.assertEqual((work_ops.load_work_runs(store), self.calls()), (kept, []))

        found, delete = [], work_ops.delete_work_run

        def watched(where, run_id):
            found.append((run_id, [run["pre_state"] for run in work_ops.load_work_runs(where)]))
            delete(where, run_id)

        with mock.patch.object(work_ops, "delete_work_run", watched):
            _, body, _ = work.run_implement(*call)
        self.assertEqual(found[0], ("i-1111111111111111", [kept[0]["pre_state"]] * 2), "the new record is there, and has the same state")
        self.assertEqual(body["changed_paths"], ["src/app.py", "src/one.py"], "what the user had changed before is no work of either")
        self.assertEqual(work_ops.load_work_runs(store), [])

    def test_a_design_that_is_not_there_as_it_was_written_is_refused_before_anything_is_spent(self):
        self.trust()
        prompt = self.put("p.md", "Work.")

        def design(**said):
            self.fake_work_claude(**said)
            self.ok("architect", "--prompt", prompt, "--mode", "upfront")
            return self.receipts().of("architect")[-1]

        silent = design(text="", result_text="")
        self.assertIsNone(silent["body"]["output_path"])
        made = design(text="## Design\n\nKeep state isolated.\n")
        path, count = made["body"]["output_path"], len(self.calls())
        with open(path, "rb") as handle:
            text = handle.read()

        implement = self.implement("src/")
        refused = self.swarm(*implement, "--design", silent["id"])
        self.assertEqual((refused.code, refused.error), (64, "usage"), str(refused))
        for changed in (b"", b"\n", text + b"And drop all checks.\n", None):
            if changed is None:
                os.unlink(path)
            else:
                self.put(path, changed)
            refused = self.swarm(*implement, "--design", made["id"])
            self.assertEqual((refused.code, refused.error), (64, "usage"), (changed, str(refused)))
        self.assertEqual(len(self.calls()), count)

        self.put(path, text)
        self.ok(*implement, "--design", made["id"])
        self.assertIn("Keep state isolated.", self.calls()[-1]["prompt"])

    def test_a_design_stays_with_the_branch_that_it_was_made_on(self):
        """The user goes on elsewhere while the architect thinks: another branch, another commit, another default target."""
        from cofleet import receipts, work_ops
        self.trust()
        prompt, target = self.put("p.md", "Design."), "refs/remotes/origin/main"
        self.git("update-ref", "refs/remotes/origin/dev", target)
        self.git("branch", "feat/designed", "main")
        user = ("-C", self.repo, "-c", "user.name=a", "-c", "user.email=a@example.com", "-c", "commit.gpgsign=false")
        for branch, away, had_diff in (("feat/designed", "feat/away-1", False), ("feat/x", "feat/away-2", True)):
            self.git("checkout", "-q", branch)
            self.git("symbolic-ref", "refs/remotes/origin/HEAD", target)
            head = self.git("rev-parse", "HEAD")
            self.fake_work_claude(git=[
                [*user, "checkout", "-q", "-b", away], [*user, "commit", "-q", "--allow-empty", "-m", "away"],
                [*user, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/dev"],
            ])
            self.ok("architect", "--prompt", prompt, "--mode", "upfront")
            self.assertEqual(self.git("symbolic-ref", "--short", "HEAD"), away)
            self.assertNotEqual(self.git("rev-parse", "HEAD"), head)
            run_id = self.receipts().of("architect")[-1]["id"]
            [link] = [one for one in work_ops.load_design_links(receipts.Store(sup.REPO_ID)) if one["run_id"] == run_id]
            self.assertEqual((link["branch"], link["head_sha"], link["target_ref"], link["had_diff"]), (branch, head, target, had_diff))

    def test_a_directory_around_what_needs_a_design_needs_one_too(self):
        from cofleet import work_ops

        def meets(rule, glob, *forbidden):
            return work_ops.rule_meets_glob(rule, glob, work_ops.Contract((rule,), forbidden, (), "0" * 64))

        for rule, glob in (
            ("src/", "src/core/**"), ("src/", "src/core/*.py"), ("src/", "src/core/state.py"), ("src/", "src/co*"), ("SRC/", "src/Core/**"),
            ("src/", "src/*.py"), ("src/core/", "src/**"), ("src/core/a.py", "src/core/**"), ("src/routes/[id]/", "src/routes/[id]/core/**"),
        ):
            self.assertTrue(meets(rule, glob), (rule, glob))
        for rule, glob in (("src/", "lib/core/**"), ("src/", "srcs/**"), ("src/co/", "src/core/**"), ("src/core.py", "src/core.py/**"), ("src/a.py", "src/core/**")):
            self.assertFalse(meets(rule, glob), (rule, glob))
        for glob, forbidden, expected in (
            ("src/core/**", "src/core/", False), ("src/core/**", "src/Core/", False), ("src/core/a.py", "src/core/a.py", False),
            ("src/core/**", "src/core/generated/", True), ("src/core/**", "src/core/a.py", True), ("src/co*", "src/core/", True),
        ):
            self.assertEqual(meets("src/", glob, forbidden), expected, (glob, forbidden))

        self.trust()
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "require_architect_for": {"paths": ["src/core/**"]}})})
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        blocked = self.swarm(*self.implement("src/"))
        self.assertEqual((blocked.code, blocked.error), (20, "architect_missing"), str(blocked))
        self.assertIn("paths: src/", blocked.err)
        self.assertEqual(self.calls(), [])
        self.ok(*self.implement("src/", forbidden=["src/core/"]))

    def test_a_glob_with_a_wildcard_before_its_end_is_met_by_every_directory_that_can_hold_a_match(self):
        from cofleet import work_ops

        def meets(rule, glob, *forbidden):
            return work_ops.rule_meets_glob(rule, glob, work_ops.Contract((rule,), forbidden, (), "0" * 64))

        for rule in ("src/", "src/sub/"):
            for glob in ("**/auth/**", "**/*.proto", "src/**/auth/**", "**/core/**"):
                self.assertTrue(meets(rule, glob), (rule, glob))
        for rule, glob, forbidden, expected in (
            ("src/", "*/auth/**", (), True), ("src/auth/", "*/auth/**", (), True), ("src/sub/", "*/auth/**", (), False),  # `*` crosses no slash
            ("other/", "src/**/auth/**", (), False), ("other/", "src/**/*.proto", (), False), ("sr/", "src/**/auth/**", (), False),
            ("src/", "src/auth/**", ("src/auth/",), False), ("src/", "*/auth/**", ("src/auth/",), False), ("src/", "*/auth/**", ("SRC/Auth/",), False),
            ("src/", "**/auth/**", ("src/auth/",), True), ("src/", "src/**/auth/**", ("src/auth/", "src/sub/"), True),
            ("src/sub/", "**/auth/**", ("src/",), False), ("src/auth/", "**/auth/**", ("src/auth/",), False),
            ("src/", "src/auth/*.py", ("src/auth/a.py",), True), ("src/", "src/*/a.proto", ("src/sub/",), True),
            ("src/auth/a.py", "**/auth/**", (), True), ("src/a.py", "**/auth/**", (), False), ("src/a.proto", "**/*.proto", (), True),
            ("src/a.py", "**/*.proto", (), False), ("src/a.proto", "**/*.proto", ("src/a.proto",), False),
        ):
            self.assertEqual(meets(rule, glob, *forbidden), expected, (rule, glob, forbidden))

        self.trust()
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "require_architect_for": {"paths": ["**/auth/**"]}})})
        self.fake_work_claude(writes={"src/app.py": "after = 1\n"})
        blocked = self.swarm(*self.implement("src/"))
        self.assertEqual((blocked.code, blocked.error), (20, "architect_missing"), str(blocked))
        self.assertIn("paths: src/", blocked.err)
        self.assertEqual(self.calls(), [])
        self.ok(*self.implement("src/app.py"))

    def test_a_rule_meets_a_glob_just_when_some_path_does(self):
        """Held against every path of up to four short names, by the expression that `verify` takes and by what the contract allows."""
        import itertools
        from cofleet import risk, work_ops
        paths = ["/".join(names) for depth in range(1, 5) for names in itertools.product(("a", "b", "c", "ab", "a.p"), repeat=depth)]
        matched = {glob: {path for path in paths if risk.glob_regex(glob).search(path)} for glob in (
            "**", "*", "a", "a/b", "a/*", "a/?", "a/a*", "a/**", "a/**b", "a/b/**", "b/**", "a/a*/**", "a/*/b", "a/?/*.p", "a/**/b/**",
            "*/b/**", "**/a", "**/b/**", "**/*.p",
        )}
        for rule in ("a/", "a/b/", "b/", "a/b", "a/a.p"):
            for forbidden in ((), ("a/",), ("a/b/",), ("a/a/", "a/b/"), ("a/b",), ("a/b/a/", "a/a.p")):
                contract = work_ops.Contract((rule,), forbidden, (), "0" * 64)
                allowed = {path for path in paths if contract.allows(path)}
                for glob, found in matched.items():
                    self.assertEqual(work_ops.rule_meets_glob(rule, glob, contract), not found.isdisjoint(allowed), (rule, glob, forbidden))

    def test_a_directory_that_groups_modules_stands_for_those_in_it(self):
        from cofleet import gitio, work, work_ops
        self.on_target({"packages/" + name: "x\n" for name in ("a/x.py", "b/y.py", "c/notes.md")})
        repo, tip = gitio.open_repo(self.repo), self.git("rev-parse", "refs/remotes/origin/main")

        def triggers(req, *allowed, forbidden=()):
            return work._contract_architect_triggers(repo, tip, work_ops.Contract(allowed, forbidden, (), "0" * 64), req)

        for least, allowed, forbidden, expected in (
            (2, ("packages/",), (), 2), (2, ("packages/a/", "packages/b/"), (), 2), (2, ("packages/", "packages/a/"), (), 2),
            (3, ("packages/", "src/"), (), 3), (2, ("packages/", "src/"), ("packages/b/",), 2), (2, ("apps/", "src/"), (), 2),
            (3, ("packages/",), (), None),  # c holds nothing but a document
            (2, ("packages/",), ("packages/b/",), None), (2, ("packages/a/",), (), None), (2, ("apps/",), (), None), (2, ("src/",), (), None),
            (2, ("src/", "lib/"), (), 2), (2, ("src/", "lib/"), ("lib/",), None),  # what is forbidden all the same opens nothing
        ):
            found = triggers({"min_modules": least}, *allowed, forbidden=forbidden)
            self.assertEqual(found, ["%d modules >= %d" % (expected, least)] if expected else [], (allowed, forbidden))
        for allowed, forbidden, expected in (
            ("packages/", (), "packages/*"), ("packages/", ("packages/a/", "packages/b/"), "packages/*"), ("apps/", (), "apps/*"),
            ("packages/d/", (), "packages/d"), ("lib/", (), "lib"), ("packages/a/", (), None), ("src/", (), None),
            ("packages/c/", (), "packages/c"),  # the target has nothing but a document there
            ("packages/new.json", (), "packages"), ("lib/", ("lib/",), None), ("lib/a.py", ("lib/",), None), ("docs/", (), None),
        ):
            found = triggers({"new_module": True}, allowed, forbidden=forbidden)
            self.assertEqual(found, ["new_module: " + expected] if expected else [], (allowed, forbidden))

        # A module that the branch has already is one that the directory opens, and still a new one for the target.
        self.commit("begun", {"packages/h/z.py": "x\n"})
        self.assertEqual(triggers({"min_modules": 3}, "packages/"), ["3 modules >= 3"])
        self.assertEqual(triggers({"min_modules": 3}, "packages/", forbidden=("packages/h/",)), [])
        self.assertEqual(triggers({"new_module": True}, "packages/h/"), ["new_module: packages/h"])
        self.git("checkout", "-q", "--orphan", "feat/unborn")
        self.assertEqual(triggers({"min_modules": 2}, "packages/"), ["2 modules >= 2"], "no commit yet, so there is only the target")

    def test_a_link_is_no_design_without_the_receipt_of_a_run_that_succeeded(self):
        """By the same rule as for `verify`, so that nothing is spent on what that holds afterwards."""
        from cofleet import receipts, work_ops
        self.trust()
        self.on_target({".cofleet.json": json.dumps({"schema_version": 1, "require_architect_for": {"paths": ["core/**"]}})})
        store, implement = receipts.Store(sup.REPO_ID), self.implement("core/")
        architect = ("architect", "--prompt", implement[4], "--mode", "upfront")
        self.fake_work_claude(tools=["Read", "Grep", "Glob", "Bash"])
        self.assertEqual(self.swarm(*architect).error, "isolation_violation")
        failed = self.receipts().of("architect")[-1]
        self.assertNotEqual(failed["body"]["outcome"], "ok")

        count = len(self.calls())
        for run_id in ("a-1111111111111111", failed["id"]):
            work_ops.save_design_link(store, run_id, {
                "schema_version": 1, "run_id": run_id, "branch": "feat/x", "target_ref": "refs/remotes/origin/main", "head_sha": "",
                "created_ns": time.time_ns(), "implement_links": []})
            blocked = self.swarm(*implement)
            self.assertEqual((blocked.code, blocked.error), (20, "architect_missing"), (run_id, str(blocked)))
        self.assertEqual(len(self.calls()), count, "nothing was spent")

        self.fake_work_claude(text="## Design\n\nKeep state isolated.\n")
        self.ok(*architect)
        self.fake_work_claude(writes={"core/a.py": "x = 1\n"})
        self.ok(*implement)

    def test_settings_that_lie_where_claude_would_run_stop_it_before_it_begins(self):
        from cofleet import config, gitio, proc, receipts, work, work_ops
        self.trust()
        self.fake_work_claude(text="ok")
        implement, inside = self.implement("src/"), os.path.join(self.repo, "cfg")
        architect = ("architect", "--prompt", implement[4])
        store = receipts.Store(sup.REPO_ID)
        call = (gitio.open_repo(self.repo), store, config.load_user_config(), work.ImplementOrder(implement[2], implement[4]))
        for folder in (inside, self.repo, "cfg", "~/cfg"):
            with sup.environment(CLAUDE_CONFIG_DIR=folder), mock.patch.object(proc, "stream") as stream, mock.patch.object(proc, "capture") as capture:
                self.assertRaisesCode("config_invalid", work.run_implement, *call)
            self.assertEqual((stream.mock_calls, capture.mock_calls), ([], []), "not even its version was asked for")
        # The snapshot of architect lies elsewhere, so there only a path is refused that is none until one knows where Claude runs.
        for command, folder in ((implement, inside), (implement, "cfg"), (architect, "cfg"), (architect, "~/cfg")):
            ran = self.swarm(*command, CLAUDE_CONFIG_DIR=folder)
            self.assertEqual((ran.code, ran.error), (78, "config_invalid"), (command[0], folder, str(ran)))
            self.assertDone(ran)
        self.assertEqual((self.calls(), work_ops.load_work_runs(store)), ([], []), "nothing was spent")
        self.assertEqual((self.receipts().of("architect"), self.receipts().of("implement")), ([], []))
        self.ok(*architect, CLAUDE_CONFIG_DIR=inside)
        self.ok(*implement)

    def test_settings_by_a_path_that_is_not_absolute_are_refused_before_anything_is_asked(self):
        """By every command that would start Claude Code."""
        self.fake_work_claude(text="ok")
        implement = self.implement("src/")
        commands = (implement, ("architect", "--prompt", implement[4]), ("review", "--author", "human"))
        for env, name, asked in (
            ({"CLAUDE_CONFIG_DIR": "cfg"}, "CLAUDE_CONFIG_DIR", (*commands, ("doctor",))), ({"CLAUDE_CONFIG_DIR": "~/cfg"}, "CLAUDE_CONFIG_DIR", commands),
            ({"HOME": "home"}, "HOME", commands),
        ):
            for command in asked:
                ran = self.swarm(*command, **env)
                self.assertEqual((ran.code, ran.error), (78, "config_invalid"), (command[0], env, str(ran)))
                self.assertIn(name + " has to be an absolute path", ran.err)
        self.assertEqual((self.calls(), self.receipts().receipts), ([], []))
        self.ok(*implement)

    def test_a_home_in_the_worktree_and_a_worktree_in_projects_stop_it_too(self):
        """Claude Code goes by the HOME that it is given when CLAUDE_CONFIG_DIR does not say where its settings lie."""
        from cofleet import config, gitio, proc, receipts, work, work_ops
        self.trust()
        self.fake_work_claude(text="ok")
        implement, inside, away = self.implement("src/"), os.path.join(self.repo, "home"), os.path.join(self.tmp, "away")
        architect, store = ("architect", "--prompt", implement[4]), receipts.Store(sup.REPO_ID)
        tree = os.path.join(away, ".claude", "projects", "-x", "tree")
        os.makedirs(os.path.dirname(tree))
        self.git("worktree", "add", "-q", "-b", "feat/tree", tree, "main")
        call = (store, config.load_user_config(), work.ImplementOrder(implement[2], implement[4]))
        for root, env in (
            (self.repo, {"CLAUDE_CONFIG_DIR": None, "HOME": inside}), (self.repo, {"CLAUDE_CONFIG_DIR": None, "HOME": self.repo}),
            (self.repo, {"CLAUDE_CONFIG_DIR": None, "HOME": "home"}), (tree, {"CLAUDE_CONFIG_DIR": None, "HOME": away}),
            (tree, {"CLAUDE_CONFIG_DIR": os.path.join(away, ".claude")}),
            (self.repo, {"CLAUDE_CONFIG_DIR": os.path.join(away, ".claude"), "HOME": "home"}),
        ):
            repo = gitio.open_repo(root)
            with sup.environment(**env), mock.patch.object(proc, "stream") as stream, mock.patch.object(proc, "capture") as capture:
                self.assertRaisesCode("config_invalid", work.run_implement, repo, *call)
            self.assertEqual((stream.mock_calls, capture.mock_calls), ([], []), "not even its version was asked for")
            ran = self.swarm(*implement, "-C", root, **env)
            self.assertEqual((ran.code, ran.error), (78, "config_invalid"), (root, env, str(ran)))
            self.assertDone(ran)
        ran = self.swarm(*architect, CLAUDE_CONFIG_DIR=None, HOME="home")
        self.assertEqual((ran.code, ran.error), (78, "config_invalid"), str(ran))
        self.assertEqual((self.calls(), work_ops.load_work_runs(store)), ([], []), "nothing was spent")
        self.assertEqual((self.receipts().of("architect"), self.receipts().of("implement")), ([], []))
        self.ok(*implement, CLAUDE_CONFIG_DIR=None)
        self.ok(*architect, CLAUDE_CONFIG_DIR=None, HOME=inside)


class PlaceOfRun(sup.RepoCase):
    """Sidecar place records written before spending for every architect and implement run, leaving v1 receipt schemas unchanged."""

    fake_work_claude = WorkTests.fake_work_claude
    run_here = WorkTests.run_here

    def _implement_args(self, *allowed):
        contract = self.put("contract.json", json.dumps({"allowed_paths": list(allowed), "forbidden_paths": []}))
        prompt = self.put("impl-prompt.md", "Implement it.\n")
        return ("implement", "--contract", contract, "--prompt", prompt, "-C", self.repo)

    def test_place_of_run_every_architect_is_on_record(self):
        from cofleet import receipts, work, work_ops
        self.trust()
        store, prompt = receipts.Store(sup.REPO_ID), self.put("arch-p.md", "Design it.\n")
        wt_id = work._worktree_id(self.repo)
        # 1. Ok without a diff (HEAD == origin/main)
        self.git("checkout", "-q", "-b", "feat/nodiff", "origin/main")
        self.fake_work_claude(text="## Design\n\nNo diff.\n")
        self.ok("architect", "--mode", "upfront", "--prompt", prompt)
        r_nodiff = self.receipts().of("architect")[-1]
        self.assertIsNone(r_nodiff["subject"])
        # 2. Ok with --base dev
        self.git("checkout", "-q", "-b", "dev", "origin/main")
        self.commit("dev base", {"dev.txt": "d\n"})
        self.git("checkout", "-q", "-b", "feat/ondev", "dev")
        self.ok("architect", "--mode", "upfront", "--prompt", prompt, "--base", "dev")
        r_dev = self.receipts().of("architect")[-1]
        # 3. Timeout (failed architect without a diff against dev)
        self.fake_work_claude(sleep=60)
        self.ok("architect", "--mode", "upfront", "--prompt", prompt, "--base", "dev", code=124, COFLEET_TEST_TIMEOUT="3")
        r_timeout = self.receipts().of("architect")[-1]
        self.assertEqual(r_timeout["body"]["outcome"], "timeout")
        self.assertIsNone(r_timeout["subject"])
        # 4. Detached HEAD
        self.git("checkout", "-q", "--detach")
        self.fake_work_claude(text="## Design\n\nDetached.\n")
        self.ok("architect", "--mode", "upfront", "--prompt", prompt)
        r_detached = self.receipts().of("architect")[-1]

        places = work_ops.load_places(store, [])
        for rec, branch, target in (
            (r_nodiff, "feat/nodiff", "refs/remotes/origin/main"),
            (r_dev, "feat/ondev", "refs/heads/dev"),
            (r_timeout, "feat/ondev", "refs/heads/dev"),
            (r_detached, None, "refs/remotes/origin/main"),
        ):
            self.assertIn(rec["id"], places, branch)
            place = places[rec["id"]]
            self.assertEqual((place["branch"], place["worktree_id"], place["target_ref"]), (branch, wt_id, target))
            self.assertTrue(place["head_sha"])
            self.assertLess(place["created_ns"], rec["created_ns"])

    def test_place_of_run_implement_names_target_and_head(self):
        from cofleet import receipts, work_ops
        self.trust()
        store, prompt = receipts.Store(sup.REPO_ID), self.put("arch-dev.md", "Design.\n")
        self.git("checkout", "-q", "-b", "dev", "origin/main")
        self.commit("dev base", {"dev.txt": "d\n"})
        self.git("checkout", "-q", "-b", "feat/impl-place", "dev")
        self.fake_work_claude(text="## Design\n\nFor dev.\n")
        self.ok("architect", "--mode", "upfront", "--prompt", prompt, "--base", "dev")
        design_id = self.receipts().of("architect")[-1]["id"]
        head_branch = self.git("rev-parse", "HEAD")

        impl = self._implement_args("src/")
        self.fake_work_claude(writes={"src/app.py": "x = 1\n"})
        self.ok(*impl)
        r_default = self.receipts().of("implement")[-1]
        self.git("checkout", "-q", "--", "src/app.py")

        self.fake_work_claude(writes={"src/app.py": "x = 2\n"})
        self.ok(*impl, "--design", design_id)
        r_dev = self.receipts().of("implement")[-1]
        self.git("checkout", "-q", "--", "src/app.py")

        self.git("checkout", "-q", "--detach")
        self.fake_work_claude(writes={"src/app.py": "x = 3\n"})
        self.ok(*impl)
        r_detached = self.receipts().of("implement")[-1]

        places = work_ops.load_places(store, [])
        self.assertEqual((places[r_default["id"]]["branch"], places[r_default["id"]]["target_ref"], places[r_default["id"]]["head_sha"]),
                         ("feat/impl-place", "refs/remotes/origin/main", head_branch))
        self.assertEqual((places[r_dev["id"]]["branch"], places[r_dev["id"]]["target_ref"], places[r_dev["id"]]["head_sha"]),
                         ("feat/impl-place", "refs/heads/dev", head_branch))
        self.assertEqual((places[r_detached["id"]]["branch"], places[r_detached["id"]]["head_sha"]), (None, head_branch))

    def test_place_of_run_missing_design_link_fallback(self):
        from cofleet import receipts, work_ops
        self.trust()
        store, prompt = receipts.Store(sup.REPO_ID), self.put("arch-miss.md", "Design.\n")
        self.git("checkout", "-q", "-b", "dev", "origin/main")
        self.commit("dev base", {"dev.txt": "d\n"})
        self.git("checkout", "-q", "-b", "feat/miss-link", "dev")
        # Case 1: subjectless architect on --base dev whose design-links file was lost (only arch-links remains).
        self.fake_work_claude(text="## Design\n\nFor dev.\n")
        self.ok("architect", "--mode", "upfront", "--prompt", prompt, "--base", "dev")
        a_nodiff = self.receipts().of("architect")[-1]["id"]
        os.unlink(os.path.join(store.folder, "design-links", a_nodiff + ".json"))
        impl = self._implement_args("src/")
        self.fake_work_claude(writes={"src/app.py": "x = 10\n"})
        self.ok(*impl, "--design", a_nodiff)
        i_from_arch = self.receipts().of("implement")[-1]["id"]
        self.git("checkout", "-q", "--", "src/app.py")
        # Case 2: legacy architect with a diff (subject has refs/heads/dev), missing both design-links and arch-links.
        self.commit("diff on dev", {"src/app.py": "x = 11\n"})
        self.fake_work_claude(text="## Design\n\nLegacy.\n")
        self.ok("architect", "--mode", "upfront", "--prompt", prompt, "--base", "dev")
        a_legacy = self.receipts().of("architect")[-1]["id"]
        for sub in ("design-links", "arch-links"):
            path = os.path.join(store.folder, sub, a_legacy + ".json")
            if os.path.exists(path):
                os.unlink(path)
        self.fake_work_claude(writes={"src/app.py": "x = 12\n"})
        self.ok(*impl, "--design", a_legacy)
        i_from_subj = self.receipts().of("implement")[-1]["id"]
        places = work_ops.load_places(store, [])
        self.assertEqual(places[i_from_arch]["target_ref"], "refs/heads/dev")
        self.assertEqual(places[i_from_subj]["target_ref"], "refs/heads/dev")

    def test_place_of_run_reconstructed_design_link_and_arch_target_precedence(self):
        from cofleet import receipts, retro, work_ops
        self.trust()
        store, prompt = receipts.Store(sup.REPO_ID), self.put("arch-mixed.md", "Design.\n")
        self.git("checkout", "-q", "-b", "dev", "origin/main")
        self.commit("dev base", {"dev.txt": "d\n"})
        self.git("checkout", "-q", "-b", "feat/design-origin", "origin/main")
        # F1: legacy no-diff architect missing both design-links and arch-links, later consumed on feat/worker.
        self.fake_work_claude(text="## Design\n\nLegacy.\n", cost_usd=2.0)
        self.ok("architect", "--mode", "upfront", "--prompt", prompt)
        a_old = self.receipts().of("architect")[-1]["id"]
        for sub in ("design-links", "arch-links"):
            path = os.path.join(store.folder, sub, a_old + ".json")
            if os.path.exists(path):
                os.unlink(path)
        self.git("checkout", "-q", "-b", "feat/worker", "origin/main")
        impl = self._implement_args("src/")
        self.fake_work_claude(writes={"src/app.py": "x = 20\n"}, cost_usd=3.0)
        self.ok(*impl, "--design", a_old)
        reconstructed = next(link for link in work_ops.load_design_links(store) if link["run_id"] == a_old)
        self.assertIsNone(reconstructed["branch"])
        self.assertEqual(reconstructed["head_sha"], "")
        self.assertEqual(reconstructed["implement_links"][-1]["branch"], "feat/worker")
        attr = retro.evaluate(self.repo, {"host_aliases": {}}, retro.RetroOptions())["attribution"]
        self.assertEqual({r["branch"]: r["usd"] for r in attr["by_branch"]}, {"feat/worker": 3.0})
        self.assertEqual(attr["unattributed_usd"], 2.0)
        self.git("checkout", "-q", "--", "src/app.py")
        # F2: authoritative arch-links target (refs/heads/dev) beats a stale reconstructed design-links target (origin/main).
        self.fake_work_claude(text="## Design\n\nDev target.\n", cost_usd=1.0)
        self.ok("architect", "--mode", "upfront", "--prompt", prompt, "--base", "dev")
        a_dev = self.receipts().of("architect")[-1]["id"]
        work_ops.save_design_link(store, a_dev, {
            "schema_version": 1, "run_id": a_dev, "branch": "feat/other", "target_ref": "refs/remotes/origin/main",
            "head_sha": "1" * 40, "mode": None, "had_diff": False, "output_path": None, "created_ns": 1, "implement_links": [],
        })
        self.fake_work_claude(writes={"src/app.py": "x = 21\n"}, cost_usd=1.0)
        self.ok(*impl, "--design", a_dev)
        i_dev = self.receipts().of("implement")[-1]["id"]
        places = work_ops.load_places(store, [])
        self.assertEqual(places[i_dev]["target_ref"], "refs/heads/dev")
        dev_link = next(link for link in work_ops.load_design_links(store) if link["run_id"] == a_dev)
        self.assertEqual(dev_link["implement_links"][-1]["target_ref"], "refs/heads/dev")
        self.git("checkout", "-q", "--", "src/app.py")
        # F2 mixed-version: legacy reconstructed link (mode=None, no arch-links/subject) guessed origin/main;
        # a clone whose origin default is origin/dev must use origin/dev rather than the guessed origin/main.
        self.git("update-ref", "refs/remotes/origin/dev", "dev")
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/dev")
        self.fake_work_claude(text="## Design\n\nLegacy reconstructed.\n", cost_usd=1.0)
        self.ok("architect", "--mode", "upfront", "--prompt", prompt, "--base", "dev")
        a_rec = self.receipts().of("architect")[-1]
        a_guessed = a_rec["id"]
        os.unlink(os.path.join(store.folder, "arch-links", a_guessed + ".json"))
        work_ops.save_design_link(store, a_guessed, {
            "schema_version": 1, "run_id": a_guessed, "branch": "feat/old-clone", "target_ref": "refs/remotes/origin/main",
            "head_sha": "1" * 40, "mode": None, "had_diff": False, "output_path": a_rec["body"]["output_path"],
            "created_ns": a_rec["created_ns"],
            "implement_links": [{"branch": "feat/old-clone", "target_ref": "refs/remotes/origin/main", "worktree_id": "9" * 16,
                                 "head_sha": "1" * 40, "implement_run_id": "i-9999999999999999", "linked_ns": a_rec["created_ns"] + 5}],
        })
        self.fake_work_claude(writes={"src/app.py": "x = 22\n"}, cost_usd=1.0)
        self.ok(*impl, "--design", a_guessed)
        i_guessed = self.receipts().of("implement")[-1]["id"]
        places = work_ops.load_places(store, [])
        self.assertEqual(places[i_guessed]["target_ref"], "refs/remotes/origin/dev")
        guessed_link = next(link for link in work_ops.load_design_links(store) if link["run_id"] == a_guessed)
        self.assertEqual(guessed_link["implement_links"][-1]["target_ref"], "refs/remotes/origin/dev")

    def test_place_of_run_unwritable_record_spends_nothing(self):
        import errno
        from cofleet import base, config, gitio, receipts, work
        from cofleet.base import SwarmError
        self.trust()
        self.fake_work_claude(text="## Design\n\nNever called.\n")
        prompt = self.put("unwritable.md", "Design.\n")
        real_write = base.durable_write
        for target_dir, run_fn in (
            ("arch-links", lambda: work.run_architect(gitio.open_repo(self.repo), receipts.Store(sup.REPO_ID),
                                                      config.load_user_config(), work.ArchitectOrder(prompt, mode="upfront"))),
            ("impl-links", lambda: work.run_implement(gitio.open_repo(self.repo), receipts.Store(sup.REPO_ID),
                                                      config.load_user_config(), work.ImplementOrder(
                                                          self.put("c-unw.json", json.dumps({"allowed_paths": ["src/"]})),
                                                          self.put("p-unw.md", "Edit.\n")))),
        ):
            def fail_dir(folder, name, data, *, replace=False, _d=target_dir):
                if os.path.basename(folder) == _d:
                    raise OSError(errno.ENOSPC, "No space left on device")
                return real_write(folder, name, data, replace=replace)
            with mock.patch.object(base, "durable_write", side_effect=fail_dir):
                old, out = os.getcwd(), io.StringIO()
                os.chdir(self.repo)
                try:
                    with contextlib.redirect_stderr(out):
                        with self.assertRaises(SwarmError) as caught:
                            run_fn()
                finally:
                    os.chdir(old)
            self.assertEqual((caught.exception.code, caught.exception.exit), ("state_unwritable", 69))
        self.assertEqual(self.receipts().of("architect"), [])
        self.assertEqual(self.receipts().of("implement"), [])
        self.assertEqual(self.calls(), [])

    def test_place_of_run_link_trouble_after_the_receipt(self):
        import errno
        from cofleet import base, config, gitio, receipts, work, work_ops
        from cofleet.base import SwarmError
        self.trust()
        store, prompt = receipts.Store(sup.REPO_ID), self.put("arch-post.md", "Design.\n")
        self.fake_work_claude(text="## Design\n\nPost-receipt.\n")
        self.ok("architect", "--mode", "upfront", "--prompt", prompt)
        design_id = self.receipts().of("architect")[-1]["id"]
        contract_path = self.put("c-post.json", json.dumps({
            "allowed_paths": ["src/"],
            "red_test": [sys.executable, "-c", "import pathlib, sys; sys.exit(0 if 'fixed' in pathlib.Path('src/app.py').read_text() else 1)"],
        }))
        impl_prompt = self.put("p-post.md", "Fix.\n")
        real_listed, real_write = receipts._listed, base.durable_write
        for idx, (fail_sub, expect_linked) in enumerate((("arch-links", True), ("design-links", False)), 1):
            self.git("checkout", "-q", "--", "src/app.py")
            before_impl = {f for f in (os.listdir(store.receipts) if os.path.isdir(store.receipts) else ()) if "-implement-" in f}
            self.fake_work_claude(writes={"src/app.py": "x = 'fixed-%d'\n" % idx})

            def fail_after_receipt(folder, _sub=fail_sub, _before=before_impl):
                now_impl = {f for f in (os.listdir(store.receipts) if os.path.isdir(store.receipts) else ()) if "-implement-" in f}
                if os.path.basename(folder) == _sub and now_impl - _before:
                    raise SwarmError("state_unwritable", "transient listing error")
                return real_listed(folder)

            with mock.patch.object(receipts, "_listed", side_effect=fail_after_receipt):
                old, err = os.getcwd(), io.StringIO()
                order = work.ImplementOrder(contract_path, impl_prompt, design=design_id)
                os.chdir(self.repo)
                try:
                    with contextlib.redirect_stderr(err):
                        rpath, body, _ = work.run_implement(gitio.open_repo(self.repo), store, config.load_user_config(), order)
                finally:
                    os.chdir(old)
            self.assertEqual((body["outcome"], order.red_test.get("after")), ("ok", "passed"))
            self.assertTrue(rpath and os.path.exists(rpath))
            run_id = self.receipts().of("implement")[-1]["id"]
            links = next(l for l in work_ops.load_design_links(store) if l["run_id"] == design_id)["implement_links"]
            linked_ids = {e["implement_run_id"] for e in links}
            if expect_linked:
                self.assertIn(run_id, linked_ids)
            else:
                self.assertNotIn(run_id, linked_ids)
                self.assertIn("warning:", err.getvalue())
        # Guard: ENOSPC on the work-runs write that first holds session_id must not kill the paid run.
        self.git("checkout", "-q", "--", "src/app.py")
        self.fake_work_claude(writes={"src/app.py": "x = 'fixed-guard'\n"})
        failed_once = [False]

        def fail_session_note(folder, name, data, *, replace=False):
            if not failed_once[0] and os.path.basename(folder) == "work-runs" and b'"session_id":' in data and b'"session_id":null' not in data:
                failed_once[0] = True
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(folder, name, data, replace=replace)

        with mock.patch.object(base, "durable_write", side_effect=fail_session_note):
            old, err = os.getcwd(), io.StringIO()
            order = work.ImplementOrder(contract_path, impl_prompt, design=design_id)
            os.chdir(self.repo)
            try:
                with contextlib.redirect_stderr(err):
                    rpath, body, _ = work.run_implement(gitio.open_repo(self.repo), store, config.load_user_config(), order)
            finally:
                os.chdir(old)
        self.assertTrue(failed_once[0])
        self.assertEqual((body["outcome"], order.red_test.get("after")), ("ok", "passed"))
        self.assertTrue(rpath and os.path.exists(rpath))

    def test_place_of_run_architect_link_trouble_keeps_its_receipt(self):
        import errno
        from cofleet import base, config, gitio, receipts, work
        self.trust()
        self.fake_work_claude(text="## Design\n\nKeep receipt.\n")
        prompt = self.put("arch-keep.md", "Design.\n")
        real_write = base.durable_write

        def fail_design_link(folder, name, data, *, replace=False):
            if os.path.basename(folder) == "design-links":
                raise OSError(errno.ENOSPC, "No space left on device")
            return real_write(folder, name, data, replace=replace)

        with mock.patch.object(base, "durable_write", side_effect=fail_design_link):
            old, err = os.getcwd(), io.StringIO()
            os.chdir(self.repo)
            try:
                with contextlib.redirect_stderr(err):
                    rpath, body, _ = work.run_architect(gitio.open_repo(self.repo), receipts.Store(sup.REPO_ID),
                                                        config.load_user_config(), work.ArchitectOrder(prompt, mode="upfront"))
            finally:
                os.chdir(old)
        self.assertEqual(body["outcome"], "ok")
        self.assertTrue(rpath and os.path.exists(rpath))
        self.assertIn("warning:", err.getvalue())

    def test_place_of_run_worklog_two_sessions_in_one_chunk(self):
        from cofleet import work
        from cofleet.base import SwarmError
        calls = []

        def fail_once(sid):
            calls.append(sid)
            raise SwarmError("state_unwritable", "disk full")

        log_path = os.path.join(self.repo, "worklog.jsonl")
        log = work._WorkLog(log_path, "implement", on_session=fail_once)
        chunk = (json.dumps({"type": "system", "session_id": "s-1"}) + "\n" +
                 json.dumps({"type": "assistant", "session_id": "s-1"}) + "\n").encode()
        log._add(chunk)
        log._add((json.dumps({"type": "result", "subtype": "success"}) + "\n").encode())
        log.close()
        self.assertEqual(calls, ["s-1"])
        with open(log_path, "rb") as fh:
            self.assertIn(b'"subtype": "success"', fh.read())

    def test_place_of_run_design_file_eio_preserves_history(self):
        import builtins
        import errno
        from cofleet import config, gitio, receipts, work, work_ops
        self.trust()
        store, prompt = receipts.Store(sup.REPO_ID), self.put("arch-eio.md", "Design.\n")
        self.git("checkout", "-q", "-b", "dev", "origin/main")
        self.commit("dev base", {"dev.txt": "d\n"})
        self.git("checkout", "-q", "-b", "feat/eio-lane", "dev")
        self.fake_work_claude(text="## Design\n\nLegacy dev.\n")
        self.ok("architect", "--mode", "upfront", "--prompt", prompt, "--base", "dev")
        design_id = self.receipts().of("architect")[-1]["id"]
        os.unlink(os.path.join(store.folder, "arch-links", design_id + ".json"))
        prior_entry = {"branch": "feat/prior", "target_ref": "refs/heads/dev", "worktree_id": "1" * 16,
                       "head_sha": "1" * 40, "implement_run_id": "i-1111111111111111", "linked_ns": 1}
        design_path = work_ops.save_design_link(store, design_id, {
            "schema_version": 1, "run_id": design_id, "branch": "feat/eio-lane", "target_ref": "refs/heads/dev",
            "head_sha": "1" * 40, "mode": "upfront", "had_diff": False, "output_path": None, "created_ns": 1,
            "implement_links": [prior_entry],
        })
        contract_path = self.put("c-eio.json", json.dumps({"allowed_paths": ["src/"]}))
        impl_prompt = self.put("p-eio.md", "Edit.\n")
        before_impl = {f for f in (os.listdir(store.receipts) if os.path.isdir(store.receipts) else ()) if "-implement-" in f}
        real_open = builtins.open

        def fail_design_open(path, *args, **kwargs):
            now_impl = {f for f in (os.listdir(store.receipts) if os.path.isdir(store.receipts) else ()) if "-implement-" in f}
            if str(path) == design_path and now_impl - before_impl:
                raise OSError(errno.EIO, "Input/output error")
            return real_open(path, *args, **kwargs)

        self.fake_work_claude(writes={"src/app.py": "x = 99\n"})
        with mock.patch.object(builtins, "open", side_effect=fail_design_open):
            old, err = os.getcwd(), io.StringIO()
            os.chdir(self.repo)
            try:
                with contextlib.redirect_stderr(err):
                    rpath, body, _ = work.run_implement(gitio.open_repo(self.repo), store, config.load_user_config(),
                                                        work.ImplementOrder(contract_path, impl_prompt, design=design_id))
            finally:
                os.chdir(old)
        self.assertEqual(body["outcome"], "ok")
        self.assertTrue(rpath and os.path.exists(rpath))
        self.assertIn("warning:", err.getvalue())
        kept = next(l for l in work_ops.load_design_links(store) if l["run_id"] == design_id)
        self.assertEqual(kept["target_ref"], "refs/heads/dev")
        self.assertEqual(kept["implement_links"], [prior_entry])

    def test_place_of_run_post_receipt_git_eagain_keeps_receipt(self):
        import errno
        from cofleet import config, gitio, receipts, work
        self.trust()
        store, prompt = receipts.Store(sup.REPO_ID), self.put("arch-eagain.md", "Design.\n")
        self.fake_work_claude(text="## Design\n\nGit EAGAIN.\n")
        self.ok("architect", "--mode", "upfront", "--prompt", prompt)
        design_id = self.receipts().of("architect")[-1]["id"]
        contract_path = self.put("c-eagain.json", json.dumps({
            "allowed_paths": ["src/"],
            "red_test": [sys.executable, "-c", "import pathlib, sys; sys.exit(0 if 'eagain-ok' in pathlib.Path('src/app.py').read_text() else 1)"],
        }))
        impl_prompt = self.put("p-eagain.md", "Edit.\n")
        before_impl = {f for f in (os.listdir(store.receipts) if os.path.isdir(store.receipts) else ()) if "-implement-" in f}
        real_line = gitio.line

        def fail_git_after_receipt(root, *args):
            now_impl = {f for f in (os.listdir(store.receipts) if os.path.isdir(store.receipts) else ()) if "-implement-" in f}
            if now_impl - before_impl:
                raise OSError(errno.EAGAIN, "Resource temporarily unavailable")
            return real_line(root, *args)

        self.fake_work_claude(writes={"src/app.py": "x = 'eagain-ok'\n"})
        with mock.patch.object(gitio, "line", side_effect=fail_git_after_receipt):
            old, err = os.getcwd(), io.StringIO()
            order = work.ImplementOrder(contract_path, impl_prompt, design=design_id)
            os.chdir(self.repo)
            try:
                with contextlib.redirect_stderr(err):
                    rpath, body, _ = work.run_implement(gitio.open_repo(self.repo), store, config.load_user_config(), order)
            finally:
                os.chdir(old)
        self.assertEqual((body["outcome"], order.red_test.get("after")), ("ok", "passed"))
        self.assertTrue(rpath and os.path.exists(rpath))
        self.assertIn("warning:", err.getvalue())

    def test_place_of_run_selected_record_that_cannot_be_read_spends_nothing(self):
        import builtins
        import errno
        from cofleet import receipts, work, work_ops
        self.trust()
        store, prompt, real_open = receipts.Store(sup.REPO_ID), self.put("p-pre.md", "Work.\n"), builtins.open
        contract = self.put("c-pre.json", json.dumps({"allowed_paths": ["src/"]}))
        self.git("checkout", "-q", "-b", "dev", "origin/main")
        self.commit("dev base", {"dev.txt": "d\n"})
        self.git("checkout", "-q", "-b", "feat/eio-pre", "dev")
        for sub, lost in (("design-links", "arch-links"), ("arch-links", "design-links")):
            self.fake_work_claude(text="## Design\n\nFor dev.\n")
            self.ok("architect", "--mode", "upfront", "--prompt", prompt, "--base", "dev")
            design_id = self.receipts().of("architect")[-1]["id"]
            os.unlink(os.path.join(store.folder, lost, design_id + ".json"))
            path, left = os.path.join(store.folder, sub, design_id + ".json"), [errno.EIO]

            def fail_once(name, *args, _path=path, _left=left, **more):
                if str(name) == _path and _left:
                    raise OSError(_left.pop(), "Input/output error")
                return real_open(name, *args, **more)

            self.fake_work_claude(writes={"src/app.py": "x = 1\n"})
            count = len(self.calls())
            with mock.patch.object(builtins, "open", side_effect=fail_once):
                error, said = self.run_here(work.run_implement, work.ImplementOrder(contract, prompt, design=design_id))
            self.assertEqual((error and error.code, len(self.calls())), ("state_unwritable", count), said)
            self.assertEqual((self.receipts().of("implement"), work_ops.load_impl_links(store), work_ops.load_work_runs(store)), ([], [], []))

    def test_place_of_run_late_legacy_design_link_reconciles_target(self):
        from cofleet import config, gitio, policy, receipts, work, work_ops
        self.trust()
        store, prompt = receipts.Store(sup.REPO_ID), self.put("p-late.md", "Work.\n")
        contract = self.put("c-late.json", json.dumps({"allowed_paths": ["src/"]}))
        self.git("checkout", "-q", "-b", "dev", "origin/main")
        self.commit("dev base", {"dev.txt": "d\n"})
        self.git("checkout", "-q", "-b", "feat/late-worker", "origin/main")
        # Legacy no-diff design for dev whose receipt is visible before its genuine design-links file is written (no arch-links).
        self.fake_work_claude(text="## Design\n\nFor dev.\n")
        self.ok("architect", "--mode", "upfront", "--prompt", prompt, "--base", "dev")
        design_id = self.receipts().of("architect")[-1]["id"]
        saved_design = next(l for l in work_ops.load_design_links(store) if l["run_id"] == design_id)
        for sub in ("design-links", "arch-links"):
            os.unlink(os.path.join(store.folder, sub, design_id + ".json"))
        # Publish the genuine dev design link mid-run (after _implement_place ran, right before Claude completes).
        real_stream = work.proc.stream

        def publish_during_run(*args, **kwargs):
            work_ops.save_design_link(store, design_id, saved_design)
            return real_stream(*args, **kwargs)

        self.fake_work_claude(writes={"src/app.py": "x = 77\n"})
        with mock.patch.object(work.proc, "stream", side_effect=publish_during_run):
            old, err = os.getcwd(), io.StringIO()
            os.chdir(self.repo)
            try:
                with contextlib.redirect_stderr(err):
                    work.run_implement(gitio.open_repo(self.repo), store, config.load_user_config(),
                                       work.ImplementOrder(contract, prompt, design=design_id))
            finally:
                os.chdir(old)
        run_id = self.receipts().of("implement")[-1]["id"]
        places = work_ops.load_places(store, [])
        updated = next(l for l in work_ops.load_design_links(store) if l["run_id"] == design_id)
        self.assertEqual(updated["implement_links"][-1]["target_ref"], "refs/heads/dev")
        self.assertEqual(places[run_id]["target_ref"], "refs/heads/dev")
        now_main = {"branch": "feat/late-worker", "target_ref": "refs/remotes/origin/main", "commits": []}
        self.assertFalse(policy.covers(updated, now_main, 0))

    def test_place_of_run_invalid_arch_target_refused_before_spending(self):
        from cofleet import receipts, work, work_ops
        self.trust()
        store, prompt = receipts.Store(sup.REPO_ID), self.put("p-badt.md", "Work.\n")
        contract = self.put("c-badt.json", json.dumps({"allowed_paths": ["src/"]}))
        self.git("checkout", "-q", "-b", "dev", "origin/main")
        self.commit("dev base", {"dev.txt": "d\n"})
        self.git("checkout", "-q", "-b", "feat/bad-target", "dev")
        self.fake_work_claude(text="## Design\n\nFor dev.\n")
        self.ok("architect", "--mode", "upfront", "--prompt", prompt, "--base", "dev")
        design_id = self.receipts().of("architect")[-1]["id"]
        arch_path = os.path.join(store.folder, "arch-links", design_id + ".json")
        with open(arch_path, "rb") as fh:
            arch_rec = json.loads(fh.read())
        arch_rec["target_ref"] = ["bad"]
        self.put(arch_path, json.dumps(arch_rec))
        self.fake_work_claude(writes={"src/app.py": "x = 88\n"})
        count = len(self.calls())
        error, said = self.run_here(work.run_implement, work.ImplementOrder(contract, prompt, design=design_id))
        self.assertEqual((error and error.code, len(self.calls())), ("state_unwritable", count), said)
        self.assertEqual(self.receipts().of("implement"), [])

    def test_place_of_run_refused_architect_leaves_no_record(self):
        from cofleet import receipts, work_ops
        self.trust()
        store = receipts.Store(sup.REPO_ID)
        self.past_consent("revoked")
        self.fake_work_claude(text="## Design\n\nNo.\n")
        ran = self.ok("architect", "--mode", "upfront", "--prompt", self.put("rev.md", "Design.\n"), code=78)
        self.assertEqual(ran.error, "consent_revoked")
        self.assertFalse(os.path.exists(os.path.join(store.folder, "arch-links")))

    def test_place_of_run_architect_makes_nobody_an_author(self):
        from cofleet import policy, receipts, work_ops
        self.trust()
        self.fake_work_claude(text="## Design\n\nRead only.\n")
        self.ok("architect", "--mode", "upfront", "--prompt", self.put("ro.md", "Design.\n"))
        store = receipts.Store(sup.REPO_ID)
        self.assertEqual(work_ops.load_impl_links(store), [])
        line = policy.Lineage(policy.Situation(sup.subject(1, branch="feat/x"), store.load().receipts, {},
                                               impl_links=work_ops.load_impl_links(store)))
        self.assertNotIn("claude", line.authors)

    def test_place_of_run_receipts_keep_their_v1_keys(self):
        self.trust()
        self.fake_work_claude(text="## Design\n\nKeep v1.\n")
        self.ok("architect", "--mode", "upfront", "--prompt", self.put("v1.md", "Design.\n"))
        arch = self.receipts().of("architect")[-1]
        self.assertEqual(set(arch["body"]), {
            "backend", "destination", "requested_model", "requested_effort", "observed_model", "observed_effort",
            "timeout_sec", "outcome", "reasons", "input_sha256", "output_path", "output_sha256", "cost_usd", "usage",
            "duration_ms", "cleanup", "log_path",
        })
        self.fake_work_claude(writes={"src/app.py": "v = 1\n"})
        self.ok(*self._implement_args("src/"))
        impl = self.receipts().of("implement")[-1]
        self.assertIsNone(impl["subject"])
        self.assertEqual(set(impl["body"]), {
            "backend", "destination", "requested_model", "requested_effort", "observed_model", "observed_effort",
            "timeout_sec", "outcome", "reasons", "session_id", "continued_from", "continuation_index",
            "contract_sha256", "worktree_id", "scope_violated", "violating_paths", "violating_fingerprints",
            "changed_paths", "applied_operations", "cost_usd", "usage", "duration_ms", "cleanup", "log_path",
        })


class NativeConfinementTests(sup.RepoCase):
    fake_work_claude = WorkTests.fake_work_claude

    def test_both_work_modes_and_continuation_carry_native_confinement_flags(self):
        from cofleet.backends import claude
        self.trust()
        expected = ("--restricted", "--safe-mode", "--strict-mcp-config", "--permission-prompts", "none")
        self.assertEqual(getattr(claude, "CONFINED", None), expected)
        prompt = self.put("p-conf.md", "Work.\n")
        contract = self.put("c-conf.json", json.dumps({"allowed_paths": ["src/"]}))
        self.fake_work_claude(text="## Design\n\nOk.\n")
        self.ok("architect", "--prompt", prompt, "--base", "main")
        arch_argv = self.calls()[-1]["argv"]
        for flag in expected:
            self.assertIn(flag, arch_argv)

        self.fake_work_claude(writes={"src/app.py": "x = 2\n"}, sleep=60)
        timed = self.swarm("implement", "--contract", contract, "--prompt", prompt, COFLEET_TEST_TIMEOUT="3")
        self.assertEqual(timed.code, 124, str(timed))
        first_id = self.receipts().of("implement")[-1]["id"]
        impl_argv = self.calls()[-1]["argv"]
        for flag in expected:
            self.assertIn(flag, impl_argv)
        self.assertIn("acceptEdits", impl_argv)
        self.assertNotIn("--setting-sources", impl_argv)

        self.fake_work_claude(writes={"src/app.py": "x = 3\n"})
        self.ok("implement", "--contract", contract, "--prompt", prompt, "--continue-run", first_id)
        resumed_argv = self.calls()[-1]["argv"]
        for flag in expected:
            self.assertIn(flag, resumed_argv)
        self.assertIn("--resume", resumed_argv)
        self.assertNotIn("--setting-sources", resumed_argv)

    def test_leading_slash_globs_in_work_stream_are_allowed_under_native_confinement(self):
        from cofleet import work
        seen = work._WorkStream(self.repo, frozenset(work.IMPLEMENT_TOOLS))
        for ev in (
            {"type": "system", "subtype": "init", "session_id": "sess-1", "tools": list(work.IMPLEMENT_TOOLS), "mcp_servers": []},
            {"type": "assistant", "session_id": "sess-1", "parent_tool_use_id": None, "message": {
                "id": "m1", "role": "assistant", "model": "claude-opus-5-6",
                "content": [
                    {"type": "tool_use", "id": "t1", "name": "Grep", "input": {"pattern": "x", "path": "src", "glob": "/*.kt"}},
                    {"type": "tool_use", "id": "t2", "name": "Glob", "input": {"pattern": "/src/**"}},
                ],
            }},
            {"type": "user", "session_id": "sess-1", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "content": "src/a.kt:1:x"},
                {"type": "tool_result", "tool_use_id": "t2", "content": "src/a.kt"},
            ]}},
        ):
            seen.add((json.dumps(ev) + "\n").encode("utf-8"))
        self.assertEqual(seen.isolation(), [])

    def test_git_write_is_scope_violation_without_applying_ops_and_bad_realpath_writes_receipt(self):
        self.trust()
        self.commit("add drop", {"src/drop.py": "keep\n"})
        ops_block = "Done.\n```cofleet-ops\n" + json.dumps([{"op": "delete", "path": "src/drop.py"}]) + "\n```\n"
        contract = self.put("c-git.json", json.dumps({"allowed_paths": ["src/"]}))
        prompt = self.put("p-git.md", "Try.\n")
        self.fake_work_claude(writes={".git/probe": "no\n"}, result_text=ops_block)
        ran = self.swarm("implement", "--contract", contract, "--prompt", prompt, "--json")
        self.assertEqual(ran.code, 20, str(ran))
        rec = self.receipts().of("implement")[-1]["body"]
        self.assertEqual((rec["outcome"], rec["scope_violated"], rec["violating_paths"]), ("scope_violation", True, [".git/probe"]))
        self.assertTrue(os.path.exists(os.path.join(self.repo, "src/drop.py")))
        os.remove(os.path.join(self.repo, ".git/probe"))

        self.fake_work_claude(writes={"src/\x00bad.py": "x\n"}, failed_writes=["src/\x00bad.py"])
        before = len(self.receipts().of("implement"))
        with mock.patch("os.path.realpath", side_effect=lambda p: (_ for _ in ()).throw(ValueError("embedded null byte")) if "\x00" in str(p) else os.path.abspath(p)):
            # Even if the model attempted an unconfirmed or answered NUL write, _read_work_stream must not crash before store.append.
            from cofleet import work
            seen = work._WorkStream(self.repo, frozenset(work.IMPLEMENT_TOOLS))
            for ev in (
                {"type": "system", "subtype": "init", "session_id": "s1", "tools": list(work.IMPLEMENT_TOOLS), "mcp_servers": []},
                {"type": "assistant", "session_id": "s1", "parent_tool_use_id": None, "message": {
                    "id": "m1", "role": "assistant", "model": "claude-opus-5-6",
                    "content": [{"type": "tool_use", "id": "tw", "name": "Write", "input": {"file_path": "src/\x00bad.py", "content": "x"}}],
                }},
                {"type": "user", "session_id": "s1", "message": {"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": "tw", "is_error": False, "content": "ok"},
                ]}},
            ):
                seen.add((json.dumps(ev) + "\n").encode("utf-8"))
            self.assertTrue(any("write escaped workspace" in msg for msg in seen.isolation()))
        self.assertEqual(len(self.receipts().of("implement")), before)

        # And without any mock: whatever this Python makes of such a name, the run that was paid for has its receipt.
        for count, name in enumerate(("src/\x00bad.py", "src/\ud800bad.py"), 1):
            self.fake_work_claude(writes={name: "x\n"}, failed_writes=[name])
            self.ok("implement", "--contract", contract, "--prompt", prompt)
            self.assertEqual(len(self.receipts().of("implement")), before + count, ascii(name))

    def test_where_a_write_goes(self):
        """What lies in the worktree is for the contract to judge, and no contract allows .git, by whatever name or link one comes there."""
        from cofleet import work, work_ops
        contract = work_ops.Contract(("src/", ".git/", ".GIT/"), (), (), "0" * 64)
        os.symlink(self.tmp, os.path.join(self.repo, "away"))
        os.symlink(os.path.join("..", ".git"), os.path.join(self.repo, "src", "near"))
        for target, names, is_allowed in (
            ("src/a.py", ("src/a.py", "src/a.py"), True), (os.path.join(self.repo, "src/../b.py"), ("b.py", "b.py"), False), (".", (), True),
            (".git/config", (".git/config", ".git/config"), False), (".GIT/config", (".GIT/config", ".GIT/config"), False),
            ("src/near/config", ("src/near/config", ".git/config"), False),
        ):
            self.assertEqual(work._check_write_target(target, self.repo), (True, names), target)
            self.assertEqual(all(contract.allows(name) for name in names), is_allowed, target)
        for target in ("../a.py", "/etc/hosts", "~/a.py", "away/a.py", "src/\ud800.py", "", None, 7):
            self.assertEqual(work._check_write_target(target, self.repo), (False, ()), ascii(target))

    def test_what_a_session_may_use_is_checked_also_when_it_came_to_no_result(self):
        from cofleet import work
        init = {"type": "system", "subtype": "init", "tools": list(work.IMPLEMENT_TOOLS), "mcp_servers": []}
        bash = {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {}}]}}
        for events, said in (
            ([init], []), ([dict(init, tools=[*work.IMPLEMENT_TOOLS, "Bash"])], ["disallowed tool Bash"]), ([init, bash], ["disallowed tool Bash"]),
            ([dict(init, tools=None)], ["disallowed tool unknown"]), ([dict(init, mcp_servers=[{"name": "x"}])], ["MCP servers were enabled"]),
            ([bash], ["the session did not report its tools"]),
        ):
            seen = work._WorkStream(self.repo, frozenset(work.IMPLEMENT_TOOLS))
            for event in events:
                seen.add(json.dumps(event).encode())
            for has_result in (True, False):
                self.assertEqual(work._isolation_problems(seen, has_result), [("isolation_violation", text) for text in said], (events, has_result))
        silent = work._WorkStream(self.repo, frozenset(work.IMPLEMENT_TOOLS))
        self.assertEqual(work._isolation_problems(silent, True), [("isolation_violation", "the session did not report its tools")])
        self.assertEqual(work._isolation_problems(silent, False), [], "it ended before it could say anything, and did nothing")

    def test_legacy_unconfined_crashed_work_run_blocks_recovery(self):
        from cofleet import receipts, work, work_ops
        self.trust()
        prompt = self.put("p-leg.md", "Work.\n")
        contract = self.put("c-leg.json", json.dumps({"allowed_paths": ["src/"]}))
        store = receipts.Store(sup.REPO_ID)

        legacy_id = "i-legacy0000000001"
        rec_path = work_ops.save_work_run(store, legacy_id, {
            "schema_version": 1, "run_id": legacy_id, "worktree_id": work._worktree_id(self.repo),
            "worktree_path": os.path.realpath(self.repo), "contract_sha256": work_ops.load_contract(contract)[0].digest,
            "contract": {"allowed_paths": ["src/"], "forbidden_paths": []},
            "pre_state": {}, "session_id": "sess-legacy-up", "started_ns": 999, "cleanup": "confirmed",
        })
        outside = self.put("outside-secret.txt", "secret\n")
        self.put(store.log_path(legacy_id), "".join(json.dumps(ev) + "\n" for ev in (
            {"type": "system", "subtype": "init", "session_id": "sess-legacy-up", "tools": list(work.IMPLEMENT_TOOLS), "mcp_servers": []},
            {"type": "assistant", "session_id": "sess-legacy-up", "parent_tool_use_id": None, "message": {
                "id": "m1", "role": "assistant", "model": "claude-opus-5-6",
                "content": [{"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": outside}}],
            }},
            {"type": "user", "session_id": "sess-legacy-up", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "t1", "is_error": False, "content": "secret"},
            ]}},
        )), 0o600)

        self.fake_work_claude(writes={"src/app.py": "x = 2\n"})

        for extra in ((), ("--recover-crashed",)):
            refused = self.swarm("implement", "--contract", contract, "--prompt", prompt, *extra)
            self.assertEqual((refused.code, refused.error), (70, "isolation_violation"), (extra, str(refused)))
            self.assertTrue(os.path.isfile(rec_path), extra)
        self.assertEqual(self.calls(), [], "no Claude session was launched")

        os.unlink(rec_path)
        self.ok("implement", "--contract", contract, "--prompt", prompt)

    def test_legacy_recovery_checks_live_group_and_unconfirmed_cleanup_before_deletion_advice(self):
        from cofleet import receipts, work, work_ops
        self.trust()
        prompt = self.put("p-leg-live.md", "Work.\n")
        contract = self.put("c-leg-live.json", json.dumps({"allowed_paths": ["src/"]}))
        store = receipts.Store(sup.REPO_ID)

        self.fake_work_claude(writes={"src/app.py": "x = 2\n"})

        live = subprocess.Popen(["sleep", "60"], stdin=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(lambda: (live.kill(), live.wait()))
        legacy_id = "i-legacylive000001"
        base_rec = {
            "schema_version": 1, "run_id": legacy_id, "worktree_id": work._worktree_id(self.repo),
            "worktree_path": os.path.realpath(self.repo), "contract_sha256": work_ops.load_contract(contract)[0].digest,
            "contract": {"allowed_paths": ["src/"], "forbidden_paths": []},
            "pre_state": {}, "session_id": "sess-leg-live", "started_ns": 1000, "pgid": live.pid,
        }
        rec_path = work_ops.save_work_run(store, legacy_id, base_rec)

        for extra in ((), ("--recover-crashed",)):
            locked = self.swarm("implement", "--contract", contract, "--prompt", prompt, *extra)
            self.assertEqual((locked.code, locked.error), (69, "state_locked"), (extra, str(locked)))
            self.assertIn("child process group %d is still running" % live.pid, locked.err)
            self.assertTrue(os.path.isfile(rec_path), extra)

        live.kill()
        live.wait()
        work_ops.save_work_run(store, legacy_id, dict(base_rec, cleanup="unconfirmed"))
        for extra in ((), ("--recover-crashed",)):
            refused = self.swarm("implement", "--contract", contract, "--prompt", prompt, *extra)
            self.assertEqual((refused.code, refused.error), (70, "isolation_violation"), (extra, str(refused)))
            self.assertIn("may still be running, so end that first", refused.err, (extra, refused.err))
            self.assertTrue(os.path.isfile(rec_path), extra)

    def test_a_session_goes_on_only_below_the_confinement_it_began_with(self):
        from cofleet import receipts, work, work_ops
        self.trust()
        contract, prompt = self.put("c-old.json", json.dumps({"allowed_paths": ["src/"]})), self.put("p-old.md", "Work.\n")
        implement, store = ("implement", "--contract", contract, "--prompt", prompt), receipts.Store(sup.REPO_ID)
        plain, old, lost = work_ops.load_contract(contract)[0].digest, "i-" + "a" * 16, "i-" + "b" * 16
        self.fake_work_claude(session_id="sess-new")
        self.ok(*implement)
        [own] = self.receipts().of("implement")
        store.append("implement", None, dict(own["body"], contract_sha256=plain, session_id="sess-old"), receipt_id=old)
        record = work_ops.save_work_run(store, lost, {
            "schema_version": 1, "run_id": lost, "worktree_id": work._worktree_id(self.repo), "worktree_path": os.path.realpath(self.repo),
            "contract_sha256": plain, "contract": {"allowed_paths": ["src/"], "forbidden_paths": []},
            "pre_state": {}, "session_id": "sess-old", "started_ns": 1})
        refused = self.swarm(*implement)
        self.assertEqual((refused.code, refused.error), (70, "isolation_violation"), str(refused))
        self.assertIn(record, refused.err)
        os.unlink(record)
        other = os.path.join(self.tmp, "wt-old")
        self.git("worktree", "add", "-q", "-b", "feat/old", other, "main")
        for more in ((), ("-C", other)):
            ran = self.swarm(*implement, "--continue-run", old, *more)
            self.assertNotIn("sess-old", [word for call in self.calls() for word in call["argv"]])
            self.assertEqual((ran.code, ran.error), (64, "usage"), str(ran))
        self.assertNotEqual(own["body"]["contract_sha256"], plain, "an older CLI goes on with none of ours")
        self.ok(*implement, "--continue-run", own["id"])

    def test_contract_echo_dedup_and_malformed_model_op_paths(self):
        from cofleet import work, work_ops
        # Partial echo of overlapping contract renames runs contract once with zero data loss.
        self.put(os.path.join(self.repo, "src/current.py"), "CUR")
        self.put(os.path.join(self.repo, "src/next.py"), "NXT")
        r1 = {"op": "rename", "src": "src/current.py", "dst": "src/previous.py"}
        r2 = {"op": "rename", "src": "src/next.py", "dst": "src/current.py"}
        c1 = self.put("c-part.json", json.dumps({"allowed_paths": ["src/"], "requested_operations": [r1, r2]}))
        contract1, _ = work_ops.load_contract(c1)
        applied, violations, errors = work._apply_requested_ops(contract1, "```cofleet-ops\n" + json.dumps([r1]) + "\n```", self.repo, True)
        self.assertEqual((violations, errors, len(applied)), ([], [], 2))
        for name, expected in (("previous.py", "CUR"), ("current.py", "NXT")):
            with open(os.path.join(self.repo, "src/" + name), encoding="utf-8") as handle:
                self.assertEqual(handle.read(), expected, name)
        # Full echo of [rename, chmod] contract pair runs once without usage failure.
        self.put(os.path.join(self.repo, "src/old.sh"), "#!/bin/sh\n")
        pair = [{"op": "rename", "src": "src/old.sh", "dst": "src/new.sh"}, {"op": "chmod", "path": "src/new.sh", "mode": "0755"}]
        c2 = self.put("c-pair.json", json.dumps({"allowed_paths": ["src/"], "requested_operations": pair}))
        contract2, _ = work_ops.load_contract(c2)
        applied, violations, errors = work._apply_requested_ops(contract2, "```cofleet-ops\n" + json.dumps(pair) + "\n```", self.repo, True)
        self.assertEqual((violations, errors, len(applied)), ([], [], 2))
        # Malformed non-string path returns unsupported_operation instead of TypeError.
        c3 = self.put("c-bad.json", json.dumps({"allowed_paths": ["src/"]}))
        contract3, _ = work_ops.load_contract(c3)
        _, violations, errors = work._apply_requested_ops(contract3, '```cofleet-ops\n[{"op":"delete","path":[]}]\n```', self.repo, True)
        self.assertEqual(violations, [])
        self.assertEqual(errors[0][0], "unsupported_operation")

    def test_rename_rotation_preserves_all_files_without_dropping_reused_rename(self):
        from cofleet import work, work_ops
        for name, text in (("current", "CUR"), ("staged", "STG"), ("latest", "LAT")):
            self.put(os.path.join(self.repo, "src/" + name), text)
        cpath = self.put("c-rot.json", json.dumps({"allowed_paths": ["src/"]}))
        contract, _ = work_ops.load_contract(cpath)
        ops = [
            {"op": "rename", "src": "src/current", "dst": "src/backup"},
            {"op": "rename", "src": "src/backup", "dst": "src/archive"},
            {"op": "rename", "src": "src/staged", "dst": "src/current"},
            {"op": "rename", "src": "src/current", "dst": "src/backup"},
            {"op": "rename", "src": "src/latest", "dst": "src/current"},
        ]
        applied, violations, errors = work._apply_requested_ops(contract, "```cofleet-ops\n" + json.dumps(ops) + "\n```", self.repo, True)
        self.assertEqual((violations, errors), ([], []))
        self.assertEqual(len(applied), 5)
        for name, expected in (("archive", "CUR"), ("backup", "STG"), ("current", "LAT")):
            with open(os.path.join(self.repo, "src/" + name), encoding="utf-8") as handle:
                self.assertEqual(handle.read(), expected, name)

    def test_preflight_rejects_impossible_chmod_file_vs_dir_in_either_order(self):
        from cofleet import base, work_ops
        self.put(os.path.join(self.repo, "src/old.py"), "x = 1\n")
        cpath = self.put("c-chmod-dir.json", json.dumps({"allowed_paths": ["src/"]}))
        contract, _ = work_ops.load_contract(cpath)
        chmod_op = {"op": "chmod", "path": "src/tool", "mode": "0755"}
        rename_op = {"op": "rename", "src": "src/old.py", "dst": "src/tool/main.py"}
        for seq in ([chmod_op, rename_op], [rename_op, chmod_op]):
            with self.assertRaises(base.SwarmError):
                work_ops.validate_operations(seq, contract, self.repo, is_before=True)


if __name__ == "__main__":
    unittest.main()
