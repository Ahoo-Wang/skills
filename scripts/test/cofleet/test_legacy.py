import sys; sys.dont_write_bytecode = True
# Red-Before-Fix & V1/legacy compatibility guards for removing CoFleet's local gate and main-broken subsystem.

import json
import os
import re
import unittest

from _support import CONFIG, CONVERSATION, PLUGIN, REPO_ID, ROOT, RepoCase, tree_hash
from cofleet import config, dashboard, gitio, receipts, runs

FORBIDDEN_DOC_TERMS = (
    "cofleet.py gate", "gate --merged", "run_gate", "fix_gate",
    "gates_missing", "no_base_gates", "gate_carried", "merged_argv",
    "main-broken", "main_broken",
)


def _legacy_gate_body(about, outcome):
    return {
        "gate_id": "unit", "scope": "head", "authority": "base_config", "config_oid": None,
        "argv": ["true"], "tested_tree": None if outcome == "conflict" else about["head_tree"],
        "outcome": outcome, "child_exit": 0, "timeout_sec": 60, "duration_ms": 1,
        "cleanup": "confirmed", "log_path": None, "log_sha256": None,
    }


class GateRemovalTests(RepoCase):
    """Local gates and main-broken are removed while V1 schemas and legacy artifacts remain readable."""

    base_files = dict(RepoCase.base_files, **{".cofleet.json": json.dumps({
        "schema_version": 1,
        "gates": {"unit": {"argv": ["false"]}},
        "high_risk_paths": ["db/**"],
        "require_architect_for": {"paths": ["core/**"]},
    })})

    def _approve_head(self):
        self.fake_claude()
        ran = self.swarm("review", "--author", "human", "--json")
        self.assertEqual(ran.code, 0, ran)
        return ran.result()

    def _store(self):
        return receipts.Store(REPO_ID)

    def _subject(self):
        return gitio.load_subject(gitio.open_repo(self.repo), None).data

    def test_removed_subcommands_and_waive_flags_exit_64(self):
        before = tree_hash(self.state)
        for argv in (
            ("gate",),
            ("gate", "--merged"),
            ("main-broken", "arm", "--reason", "red target mark"),
            ("waive", "--hold", "gates_missing", "--reason", "unused waiver reason"),
            ("waive", "--hold", "main_broken", "--reason", "unused waiver reason"),
            ("waive", "--hold", "review_missing", "--gate", "unit", "--reason", "unused waiver reason"),
        ):
            ran = self.swarm(*argv, **CONVERSATION)
            self.assertEqual(ran.code, 64, f"{argv}: {ran}")
            self.assertEqual(ran.error, "usage", f"{argv}: {ran}")
        self.assertEqual(tree_hash(self.state), before)

    def test_approved_tree_with_legacy_gate_and_armed_main_broken_verifies_ok(self):
        self._approve_head()
        about = self._subject()
        store = self._store()
        store.append("main_broken", None, {"action": "armed", "target_ref": "refs/remotes/origin/main", "reason": "legacy mark for test"})
        store.append("gate", about, _legacy_gate_body(about, "failed"))
        ran = self.swarm("verify", "--json")
        self.assertEqual(ran.code, 0, ran)
        body = ran.result()
        self.assertEqual(body["holds"], [])
        self.assertEqual(body["next_actions"], [{"action": "ready_to_ship"}])

    def test_status_dashboard_and_doctor_omit_gates_and_main_broken(self):
        self._store().append("main_broken", None, {"action": "armed", "target_ref": "refs/remotes/origin/main", "reason": "legacy mark for test"})
        st = self.swarm("status", "--json")
        self.assertEqual(st.code, 0, st)
        self.assertNotIn("main_broken", st.result())
        db = self.swarm("dashboard", "--json")
        self.assertEqual(db.code, 0, db)
        db_body = db.result()
        self.assertNotIn("main_broken", db_body)
        self.assertFalse(any(d.get("kind") == "main_broken" for d in db_body["decisions"]))
        self.fake_claude()  # without one the doctor ends with backend_missing, whatever the target says
        doc = self.swarm("doctor", "--json")
        self.assertEqual(doc.code, 0, doc)
        self.assertNotIn("gates", doc.result()["target"])

    def test_historical_gate_and_main_broken_receipts_load_without_corruption(self):
        about = self._subject()
        store = self._store()
        for outcome in ("passed", "failed", "timeout", "conflict", "mutated", "spawn_failed", "interrupted"):
            store.append("gate", about, _legacy_gate_body(about, outcome))
        store.append("main_broken", None, {"action": "armed", "target_ref": "refs/remotes/origin/main", "reason": "old armed mark"})
        store.append("main_broken", None, {"action": "cleared", "target_ref": "refs/remotes/origin/main", "reason": "old cleared mark"})
        store.append("waiver", about, {
            "hold": "gates_missing", "reason": "legacy waiver for test", "declared_risk": "high",
            "finding_uids": [], "gate_ids": ["unit"], "confirmation": {"method": "hook", "at_ns": 1},
        })
        ledger = store.load()
        self.assertEqual(ledger.corrupt, [])
        # Legacy gates_missing waiver with declared_risk=high still elevates risk.
        ver = self.swarm("verify", "--json")
        self.assertEqual(ver.result()["risk"], "high")

    def test_legacy_gates_block_preserves_high_risk_paths_and_require_architect(self):
        self.commit("touch-core", {"core/x.py": "x = 1\n", "db/schema.sql": "select 1;\n"})
        ver = self.swarm("verify", "--json")
        body = ver.result()
        self.assertEqual(body["risk"], "high")
        self.assertIn("architect_missing", [h["code"] for h in body["holds"]])

    def test_legacy_user_gate_config_still_validates(self):
        self.settings(dict(CONFIG, gate={"max_concurrent": 4}))
        self.assertIsInstance(config.load_user_config(), dict)
        self.settings(dict(CONFIG, gate={"max_concurrent": 33}))
        self.assertRaisesCode("config_invalid", config.load_user_config)

    def test_legacy_in_flight_and_killed_gate_lock_safe_and_zero_lost_runs(self):
        store = self._store()
        with store.locked():
            run = store.begin("g-" + "d" * 16)
            runs.note(run, root=self.repo, kind="gate", gate_id="unit", scope="head", branch="feat/x")
        try:
            running_db = dashboard.examine(gitio.open_repo(self.repo), store, config.load_user_config(), redact=True)
            g_runs = [r for r in running_db["live"]["runs"] if r["kind"] == "gate"]
            self.assertEqual(len(g_runs), 1)
            self.assertNotIn("unit", json.dumps(g_runs))
        finally:
            os.close(run.descriptor)
        # Unheld lock file simulates a killed legacy gate run: shown as crashed, zero lost_runs.
        after_db = dashboard.examine(gitio.open_repo(self.repo), store, config.load_user_config(), redact=False)
        self.assertEqual(after_db["spend"]["lost_runs"], 0)
        self.assertTrue(any(r["kind"] == "gate" and r["state"] == "crashed" for r in after_db["live"]["runs"]))

    def test_dashboard_waive_offer_keeps_gate_ids_empty_list(self):
        self.commit("touch-core", {"core/x.py": "x = 1\n"})
        db = dashboard.examine(gitio.open_repo(self.repo), self._store(), config.load_user_config(), redact=False)
        offers = [d["waive"] for d in db["decisions"] if d.get("waive")]
        for offer in offers:
            self.assertEqual(offer["gate_ids"], [])

    def test_repo_cofleet_json_drops_gates_and_keeps_high_risk_paths(self):
        with open(os.path.join(ROOT, ".cofleet.json"), encoding="utf-8") as handle:
            cfg = json.load(handle)
        self.assertNotIn("gates", cfg)
        self.assertNotIn("plugins/cofleet/**", cfg["high_risk_paths"])
        self.assertIn("plugins/cofleet/cli/schemas/**", cfg["high_risk_paths"])
        self.assertIn("plugins/cofleet/cli/cofleet/policy.py", cfg["high_risk_paths"])

    def test_living_docs_drop_gate_and_main_broken_terms(self):
        targets = [os.path.join(ROOT, "scripts", "AGENTS.md")]
        for top, _, names in os.walk(PLUGIN):
            for name in sorted(names):
                if name.endswith(".md") and name != "README.md":
                    targets.append(os.path.join(top, name))
        hits = []
        for path in targets:
            with open(path, encoding="utf-8") as handle:
                text = handle.read()
            rel = os.path.relpath(path, ROOT)
            for term in FORBIDDEN_DOC_TERMS:
                if re.search(r"(?<![A-Za-z0-9_-])" + re.escape(term) + r"(?![A-Za-z0-9_-])", text):
                    hits.append(f"{rel}: {term}")
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
