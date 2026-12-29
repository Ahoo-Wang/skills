import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import { write, git, makeFinding, Harness } from "./lib/claude-swarm-approval-helpers.mjs";

describe("Wave 1 R1 — receipt authenticity, base ancestry, verdict shopping, and findings ledger", () => {
  test("R1-01: partial diff review (-M HEAD^) is rejected with partial_diff", () => {
    const h = new Harness("feat/r1-01");
    h.slice();
    write(path.join(h.work, "src/second.py"), "y = 2\n");
    h.commit("second commit");

    const rev = h.review({ args: ["-M", "HEAD^"] });
    assert.equal(rev.status, 0, rev.stderr);

    const gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /partial_diff/);
    assert.equal(h.lastShipEvent().detail, "partial_diff");
  });

  test("R1-02: verdict shopping on the same tree holds with review_disagreement", () => {
    const h = new Harness("feat/r1-02");
    h.slice();

    const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding()] });
    assert.equal(r1.status, 0, r1.stderr);

    const r2 = h.review({ verdict: "approved", findings: [] });
    assert.equal(r2.status, 0, r2.stderr);

    const gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /review_disagreement/);
    assert.equal(h.lastShipEvent().detail, "review_disagreement");
  });

  test("R1-03: verdict shopping after renaming the branch still holds with review_disagreement", () => {
    const h = new Harness("feat/r1-03-old");
    h.slice();

    const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding()] });
    assert.equal(r1.status, 0, r1.stderr);

    git(h.work, "branch", "-m", "feat/r1-03-new");
    h.slice({ slice_id: "s-2" });

    const r2 = h.review({ verdict: "approved", findings: [] });
    assert.equal(r2.status, 0, r2.stderr);

    const gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /review_disagreement/);
    assert.equal(h.lastShipEvent().detail, "review_disagreement");
  });

  test("R1-04: omitting a prior blocker in round 2 holds with open_findings", () => {
    const h = new Harness("feat/r1-04");
    h.slice();

    const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
    assert.equal(r1.status, 0, r1.stderr);

    write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 81\n");
    h.commit("attempt fix");

    const r2 = h.rereview(r1.sid, { verdict: "approved", findings: [] });
    assert.equal(r2.status, 0, r2.stderr);
    assert.match(r2.stderr, /REVIEW_NOT_SETTLED/);

    const gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /open_findings/);
    assert.equal(h.lastShipEvent().detail, "open_findings");
  });

  test("R1-05: downgrading high to minor without rationale holds with open_findings", () => {
    const h = new Harness("feat/r1-05");
    h.slice();

    const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1", severity: "high" })] });
    assert.equal(r1.status, 0, r1.stderr);

    const r2 = h.rereview(r1.sid, {
      verdict: "approved",
      findings: [makeFinding({ id: "B1", severity: "minor", status: "open", disposition_rationale: "" })],
    });
    assert.equal(r2.status, 0, r2.stderr);
    assert.match(r2.stderr, /REVIEW_NOT_SETTLED/);

    const gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /open_findings/);
    assert.equal(h.lastShipEvent().detail, "open_findings");
  });

  test("R1-06: marking a finding fixed on unchanged code holds with open_findings", () => {
    const h = new Harness("feat/r1-06");
    h.slice();

    const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
    assert.equal(r1.status, 0, r1.stderr);

    const r2 = h.rereview(r1.sid, {
      verdict: "approved",
      findings: [
        makeFinding({
          id: "B1",
          status: "fixed",
          evidence: "executed",
          disposition_rationale: "Claimed fixed without any commit changing the reviewed tree.",
        }),
      ],
    });
    assert.equal(r2.status, 0, r2.stderr);
    assert.match(r2.stderr, /REVIEW_NOT_SETTLED/);

    const gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /open_findings/);
    assert.equal(h.lastShipEvent().detail, "open_findings");
  });

  test("R1-07: a foreign session withdrawing another session's finding holds (review_disagreement on same tree, open_findings on new tree)", () => {
    const h = new Harness("feat/r1-07");
    h.slice();

    const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
    assert.equal(r1.status, 0, r1.stderr);

    // Same tree: fresh reviewer tries to withdraw session 1's blocker -> review_disagreement
    const r2 = h.review({
      verdict: "approved",
      findings: [
        makeFinding({
          id: "B1",
          status: "withdrawn",
          evidence: "traced",
          disposition_rationale: "Second reviewer claims the first reviewer's blocker was not applicable.",
        }),
      ],
    });
    assert.equal(r2.status, 0, r2.stderr);
    let gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /review_disagreement/);
    assert.equal(h.lastShipEvent().detail, "review_disagreement");

    // New tree: fresh reviewer still cannot withdraw session 1's finding -> open_findings
    write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 82\n");
    h.commit("unrelated tweak");
    const r3 = h.review({
      verdict: "approved",
      findings: [
        makeFinding({
          id: "B1",
          status: "withdrawn",
          evidence: "traced",
          disposition_rationale: "Foreign session tries to withdraw original finding on a new commit.",
        }),
      ],
    });
    assert.equal(r3.status, 0, r3.stderr);
    gate = h.shipGate(r3.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /open_findings/);
  });

  test("R1-08: material=true in not_checked is rejected with material_unchecked", () => {
    const h = new Harness("feat/r1-08");
    h.slice();

    const rev = h.review({
      verdict: "approved",
      findings: [],
      not_checked: [{ surface: "authz boundary", material: true, reason: "Ran out of time" }],
    });
    assert.equal(rev.status, 0, rev.stderr);
    assert.equal(rev.receipt.not_checked_material, 1);

    const gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /material_unchecked/);
    assert.equal(h.lastShipEvent().detail, "material_unchecked");
  });

  test("R1-09: forged six-field receipt and edited real receipt are both rejected", () => {
    const h = new Harness("feat/r1-09");
    h.slice();

    // 1. Forged six-field v1 receipt
    const tree = git(h.work, "rev-parse", "HEAD^{tree}");
    const forged = path.join(h.dir, "forged.json");
    write(forged, JSON.stringify({ role: "review", status: "ok", verdict: "approved", open_blocking: 0, tree, patch_id: "fake" }));
    let gate = h.shipGate(forged);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /receipt_version/);

    // 2. Real recorded receipt tampered after recording
    const real = h.review();
    assert.equal(real.status, 0, real.stderr);
    const tampered = path.join(h.dir, "tampered.json");
    const edited = { ...real.receipt, open_minor: 99 };
    write(tampered, JSON.stringify(edited));
    gate = h.shipGate(tampered);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /unrecorded_receipt/);
    assert.equal(h.lastShipEvent().detail, "unrecorded_receipt");
  });

  test("R1-13: legitimate controls all ship (clean approval, fixed on new code, withdrawn by own reviewer, immaterial unchecked, pure rebase)", () => {
    // 1. Clean approval + immaterial not_checked
    {
      const h = new Harness("feat/r1-13-clean");
      h.slice();
      const rev = h.review({
        verdict: "approved",
        findings: [],
        not_checked: [{ surface: "code formatting", material: false, reason: "Checked separately by formatter." }],
      });
      assert.equal(rev.status, 0, rev.stderr);
      assert.equal(rev.receipt.not_checked_count, 1);
      assert.equal(rev.receipt.not_checked_material, 0);
      const gate = h.shipGate(rev.receiptPath);
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }

    // 2. Blocker fixed on new code by rereview with executed evidence and rationale
    {
      const h = new Harness("feat/r1-13-fixed");
      h.slice();
      const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
      assert.equal(r1.status, 0, r1.stderr);

      write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 88\n");
      h.commit("fix B1");

      const r2 = h.rereview(r1.sid, {
        verdict: "approved",
        findings: [
          makeFinding({
            id: "B1",
            status: "fixed",
            evidence: "executed",
            disposition_rationale: "Verified guard handles None and executed unit probe cleanly.",
          }),
        ],
      });
      assert.equal(r2.status, 0, r2.stderr);
      // Wave 2 R4: resumed approval after a block holds until a fresh review approves the same tree
      const held = h.shipGate(r2.receiptPath);
      assert.equal(held.status, 75, held.stdout + held.stderr);
      assert.match(held.stdout, /fresh_review_required/);

      const r3 = h.review({ verdict: "approved", findings: [] });
      assert.equal(r3.status, 0, r3.stderr);
      const gate = h.shipGate(r3.receiptPath);
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }

    // 3. Blocker withdrawn by its own reviewer on the same tree with traced evidence and rationale
    {
      const h = new Harness("feat/r1-13-withdrawn");
      h.slice();
      const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
      assert.equal(r1.status, 0, r1.stderr);

      const r2 = h.rereview(r1.sid, {
        verdict: "approved",
        findings: [
          makeFinding({
            id: "B1",
            status: "withdrawn",
            evidence: "traced",
            disposition_rationale: "Traced all callers; input is validated non-null at entry point.",
          }),
        ],
      });
      assert.equal(r2.status, 0, r2.stderr);
      // Wave 2 R4: resumed approval after a block holds until a fresh review approves the same tree
      const held = h.shipGate(r2.receiptPath);
      assert.equal(held.status, 75, held.stdout + held.stderr);
      assert.match(held.stdout, /fresh_review_required/);

      const r3 = h.review({ verdict: "approved", findings: [] });
      assert.equal(r3.status, 0, r3.stderr);
      const gate = h.shipGate(r3.receiptPath);
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }

    // 4. Pure rebase onto moved origin/main changes tree while preserving verbatim patch_id
    {
      const h = new Harness("feat/r1-13-rebase");
      h.slice();
      const rev = h.review();
      assert.equal(rev.status, 0, rev.stderr);

      git(h.work, "checkout", "-q", "main");
      write(path.join(h.work, "README.md"), "upstream docs\n");
      h.commit("move main");
      git(h.work, "push", "-q", "origin", "main");

      git(h.work, "checkout", "-q", "feat/r1-13-rebase");
      git(h.work, "rebase", "-q", "origin/main");

      assert.notEqual(git(h.work, "rev-parse", "HEAD^{tree}"), rev.receipt.tree);
      const gate = h.shipGate(rev.receiptPath);
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }
  });
});

describe("Wave 1 R2 — tree-bound acceptance gate evidence and base movement", () => {
  test("R2-01: missing gate, untyped test -- true, and red gate all reject with missing_gate_evidence", () => {
    const h = new Harness("feat/r2-01");
    h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "import sys; sys.exit(0)"] }] });

    const rev = h.review();
    assert.equal(rev.status, 0, rev.stderr);

    // 1. Gate never ran
    let gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /missing_gate_evidence/);
    assert.match(gate.stderr, /reason=missing/);

    // 2. Only `test -- true` ran (never writes gate evidence)
    assert.equal(h.cb("test", "--", "true").status, 0);
    gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /reason=missing/);

    // 3. Red gate overwrites / records failed evidence
    h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "import sys; sys.exit(1)"] }] });
    assert.equal(h.cb("test", "--gate", "unit").status, 1);
    gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /reason=failed/);
  });

  test("R2-02: dirty tree, stale tree, and redefined gate are all rejected", () => {
    const h = new Harness("feat/r2-02");
    h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('ok')"] }] });

    // 1. Gate ran on dirty tree -> skipped, no evidence
    write(path.join(h.work, "untracked.tmp"), "dirty\n");
    const dirtyRun = h.cb("test", "--gate", "unit");
    assert.equal(dirtyRun.status, 0);
    assert.match(dirtyRun.stderr, /GATE_EVIDENCE_SKIPPED.*dirty_tree/);
    fs.rmSync(path.join(h.work, "untracked.tmp"));

    const r1 = h.review();
    assert.equal(r1.status, 0, r1.stderr);
    let gate = h.shipGate(r1.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /reason=missing/);

    // 2. Gate passes on clean tree, then a new commit advances tree -> stale tree rejected
    assert.equal(h.cb("test", "--gate", "unit").status, 0);
    assert.equal(h.shipGate(r1.receiptPath).status, 0);

    write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 90\n");
    h.commit("new tree after gate");
    const r2 = h.rereview(r1.sid);
    assert.equal(r2.status, 0, r2.stderr);
    gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /reason=missing/);

    // 3. Gate passes on new tree, then slice.json redefines the gate command -> stale_command
    assert.equal(h.cb("test", "--gate", "unit").status, 0);
    h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('redefined')"] }] });
    gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /reason=stale_command/);
    assert.equal(h.lastShipEvent().detail, "stale_command");
  });

  test("R2-03: base moved in a disjoint file still ships with existing tree evidence", () => {
    const h = new Harness("feat/r2-03");
    h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('ok')"] }] });

    assert.equal(h.cb("test", "--gate", "unit").status, 0);
    const rev = h.review();
    assert.equal(rev.status, 0, rev.stderr);

    // Move main on an unrelated file
    git(h.work, "checkout", "-q", "main");
    write(path.join(h.work, "docs/notes.md"), "disjoint change\n");
    h.commit("disjoint main commit");
    git(h.work, "push", "-q", "origin", "main");
    git(h.work, "checkout", "-q", "feat/r2-03");

    const gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 0, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /SHIP_GATE_OK/);
  });

  test("R2-04: base moved in the same file requires merged-tree evidence (via --merged with HEAD unmoved, or via rebase and rerun)", () => {
    // Path A: --merged with HEAD unmoved
    {
      const h = new Harness("feat/r2-04-merged");
      h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('ok')"] }] });

      assert.equal(h.cb("test", "--gate", "unit").status, 0);
      const rev = h.review();
      assert.equal(rev.status, 0, rev.stderr);
      const headBefore = git(h.work, "rev-parse", "HEAD");

      // Move main at line 1 of src/app.py (branch modified line 8 -> clean merge-tree, same file touched)
      git(h.work, "checkout", "-q", "main");
      write(
        path.join(h.work, "src/app.py"),
        "line1 = 100\nline2 = 2\nline3 = 3\nline4 = 4\nline5 = 5\nline6 = 6\nline7 = 7\nline8 = 8\n",
      );
      h.commit("main touches line1 of app.py");
      git(h.work, "push", "-q", "origin", "main");
      git(h.work, "checkout", "-q", "feat/r2-04-merged");

      let gate = h.shipGate(rev.receiptPath);
      assert.equal(gate.status, 1, gate.stdout + gate.stderr);
      assert.match(gate.stderr, /needs_merged_tree/);
      assert.equal(h.lastShipEvent().detail, "needs_merged_tree");

      // Satisfy merged-tree evidence without moving HEAD
      const mergedRun = h.cb("test", "--gate", "unit", "--merged", "--base", "origin/main");
      assert.equal(mergedRun.status, 0, mergedRun.stdout + mergedRun.stderr);
      assert.equal(git(h.work, "rev-parse", "HEAD"), headBefore);

      gate = h.shipGate(rev.receiptPath);
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }

    // Path B: rebase onto moved base and rerun gate on the new tree
    {
      const h = new Harness("feat/r2-04-rebase");
      h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('ok')"] }] });

      assert.equal(h.cb("test", "--gate", "unit").status, 0);
      const rev = h.review();
      assert.equal(rev.status, 0, rev.stderr);

      git(h.work, "checkout", "-q", "main");
      write(
        path.join(h.work, "src/app.py"),
        "line1 = 200\nline2 = 2\nline3 = 3\nline4 = 4\nline5 = 5\nline6 = 6\nline7 = 7\nline8 = 8\n",
      );
      h.commit("main touches line1 of app.py");
      git(h.work, "push", "-q", "origin", "main");
      git(h.work, "checkout", "-q", "feat/r2-04-rebase");

      let gate = h.shipGate(rev.receiptPath);
      assert.equal(gate.status, 1, gate.stdout + gate.stderr);
      assert.match(gate.stderr, /needs_merged_tree/);

      git(h.work, "rebase", "-q", "origin/main");
      assert.equal(h.cb("test", "--gate", "unit").status, 0);

      gate = h.shipGate(rev.receiptPath);
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }
  });
});

describe("Wave 1 R3 — full T4 lifecycle (architect_routing -> tier_routing -> implement -> review -> ship)", () => {
  test("R3-04: T4 enforces architect_routing, then tier_routing, then unlocks edits, review, and ship", () => {
    const h = new Harness("feat/r3-04-t4");
    // Reset feat/r3-04-t4 back to main so we trace from the very first edit
    git(h.work, "reset", "--hard", "origin/main");

    const sliceFile = h.slice({
      slice_id: "s-t4",
      tier: "T4-high-risk",
      allowed_paths: ["src/**"],
      acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('t4-ok')"] }],
    });

    // 1. Production edit before architect -> denied with architect_routing
    let ans = h.hookEdit("src/app.py");
    assert.equal(ans.decision, "deny");
    assert.match(ans.reason, /architect_routing/);
    assert.match(ans.reason, /required_action=architect/);

    // Also implement before architect is refused (76)
    const implBlocked = h.runClaude("implement", { args: ["-l", sliceFile] });
    assert.equal(implBlocked.status, 76, implBlocked.stdout + implBlocked.stderr);
    assert.match(implBlocked.stderr, /architect_routing/);

    // 2. Run architect -> succeeds
    const arch = h.runClaude("architect", { args: ["-S", "s-t4"] });
    assert.equal(arch.status, 0, arch.stdout + arch.stderr);

    // 3. Production edit after architect but before implement -> denied with tier_routing
    ans = h.hookEdit("src/app.py");
    assert.equal(ans.decision, "deny");
    assert.match(ans.reason, /tier_routing/);
    assert.match(ans.reason, /required_action=implement/);

    // Test-file edit is allowed (Red-Before-Fix)
    assert.deepEqual(h.hookEdit("tests/test_app.py"), {});

    // 4. Run implement -> modifies src/app.py in scope and succeeds
    const impl = h.runClaude("implement", {
      args: ["-l", sliceFile],
      scriptBody: `printf 'line1 = 1\\nline8 = 42\\n' > src/app.py`,
    });
    assert.equal(impl.status, 0, impl.stdout + impl.stderr);

    // 5. Production edit after implement -> free
    assert.deepEqual(h.hookEdit("src/app.py"), {});
    h.commit("t4 implementation");

    // 6. Gate evidence -> review -> ship
    assert.equal(h.cb("test", "--gate", "unit").status, 0);
    const rev = h.review();
    assert.equal(rev.status, 0, rev.stderr);

    const gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 0, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /SHIP_GATE_OK/);
  });
});
