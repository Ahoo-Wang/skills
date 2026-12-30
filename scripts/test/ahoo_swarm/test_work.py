import sys; sys.dont_write_bytecode = True
import json
import os
import stat
import unittest

import _support as sup

FAKE_WORK_CLAUDE = """#!/usr/bin/env python3
import json, os, sys, time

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

if SCEN.get("sleep"):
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
        self.assertFalse(self.calls()[-1]["has_git"])

    def test_implement_accept_edits_and_data_only_requested_operations(self):
        self.trust()
        self.commit("add scripts", {"src/old.py": "x = 1\n", "src/drop.py": "bye\n", "src/run.sh": "#!/bin/sh\necho hi\n"})
        ops_block = (
            "Applied edits.\n```ahoo-swarm-ops\n"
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
        self.assertIn("--setting-sources", call["argv"])
        self.assertIn("Read,Grep,Glob,Edit,Write", call["argv"])
        self.assertNotIn("Bash", ",".join(call["argv"]))
        # Model must receive contract allowed_paths, forbidden_paths, and ahoo-swarm-ops syntax on stdin!
        self.assertIn("src/", call["prompt"])
        self.assertIn("src/secret.py", call["prompt"])
        self.assertIn("ahoo-swarm-ops", call["prompt"])
        self.assertEqual(len(self.receipts().of("implement")), 1)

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
        self.fake_work_claude(result_text='```ahoo-swarm-ops\n[{"op":"derive","cmd":"touch pwn"}]\n```')
        bad_model = self.swarm("implement", "--contract", good_contract, "--prompt", prompt)
        self.assertEqual(bad_model.error, "unsupported_operation")
        self.assertFalse(os.path.exists(os.path.join(self.repo, "pwn")))

        # 3) Atomic contract validation: valid delete + out-of-scope chmod -> ZERO files mutated!
        self.commit("prep atomic", {"src/keep.py": "stay\n"})
        atomic_ops = '```ahoo-swarm-ops\n' + json.dumps([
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
        self.fake_work_claude(result_text='```ahoo-swarm-ops\n[{"op":"delete","path":"src/Secret.py"}]\n```')
        case_viol = self.swarm("implement", "--contract", c_case, "--prompt", prompt)
        self.assertEqual(case_viol.error, "scope_violation")
        self.assertTrue(os.path.isfile(os.path.join(self.repo, "src/secret.py")))
        from ahoo_swarm import work_ops
        self.assertFalse(work_ops.Contract(("src/",), ("src/secret.py", "src/private/"), (), "0" * 64).allows("src/Private/new.py"))

    def test_implement_timeout_preserves_scope_violated_and_partial_usage(self):
        self.trust()
        self.fake_work_claude(writes={"src/app.py": "ok\n", "README.md": "OUT OF SCOPE\n"}, sleep=5)
        contract = self.put("c.json", json.dumps({"allowed_paths": ["src/"]}))
        prompt = self.put("p.md", "Edit src/app.py")

        ran = self.swarm("implement", "--contract", contract, "--prompt", prompt, AHOO_SWARM_TEST_TIMEOUT="1")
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

    def test_implement_catches_gitignored_write_gitignored_env_secret_and_timeout_isolation(self):
        self.trust()
        self.commit("add gitignore", {".gitignore": ".env\nlocal.secret\n"})
        contract = self.put("c-ign.json", json.dumps({"allowed_paths": ["src/"]}))
        prompt = self.put("p-ign.md", "Edit src/app.py")

        # F2: gitignored .env holding a secret blocks pre-disclosure BEFORE calling Claude!
        env_file = self.put(os.path.join(self.repo, ".env"), "API_KEY=sk-ant-api03-" + "B" * 48 + "\n")
        self.fake_work_claude(writes={"src/app.py": "ok\n"})
        blocked = self.swarm("implement", "--contract", contract, "--prompt", prompt)
        self.assertEqual(blocked.code, 20)
        self.assertEqual(blocked.error, "pre_disclosure_secret")
        self.assertEqual(len(self.calls()), 0)
        os.unlink(env_file)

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
        iso = self.swarm("implement", "--contract", contract, "--prompt", prompt, AHOO_SWARM_TEST_TIMEOUT="1")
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

    def test_adversarial_symlink_chain_realpath_git_tainted_lineage_pre_op_scope_and_binary_secret_name(self):
        from ahoo_swarm import work_ops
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

        # M4-02: Symlink inside allowed_paths resolving outside root or case-insensitive .GIT -> isolation_violation!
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

        # M4-05: Binary sensitive filename (.p12) in worktree is caught by pre-disclosure scan!
        p12 = self.put(os.path.join(self.repo, "prod.p12"), b"\x00\x01\x02binary-keystore")
        self.fake_work_claude(writes={"src/app.py": "v2\n"})
        sec = self.swarm("implement", "--contract", contract, "--prompt", prompt)
        self.assertEqual(sec.code, 20)
        self.assertEqual(sec.error, "pre_disclosure_secret")
        os.unlink(p12)


if __name__ == "__main__":
    unittest.main()
