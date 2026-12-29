import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import { SCRIPTS, write, readLines, git, makeFinding, Harness } from "./lib/claude-swarm-approval-helpers.mjs";

describe("Wave 1 R13 — isolated blind review tree across two rounds and ship from author worktree", () => {
  test("R13-05: two review rounds in an isolated review tree keep state in author repo and ship cleanly", () => {
    const h = new Harness("feat/r13-05");
    h.slice({
      slice_id: "s-iso",
      tier: "T2-localized",
      acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('iso-ok')"] }],
    });

    const reviewWt = path.join(h.dir, "review-wt");

    // Round 1: build isolated review tree and return a blocking finding
    let rt = spawnSync("/bin/bash", [SCRIPTS.reviewTree, h.work, "origin/main", reviewWt], {
      env: h.env(),
      encoding: "utf8",
    });
    assert.equal(rt.status, 0, rt.stdout + rt.stderr);
    assert.ok(fs.existsSync(path.join(reviewWt, ".git/collab-gitdir")));

    const r1 = h.review({
      cwd: reviewWt,
      verdict: "changes_requested",
      findings: [makeFinding({ id: "B1" })],
      outDir: path.join(h.collab, "runs/iso-r1"),
    });
    assert.equal(r1.status, 0, r1.stderr);
    assert.equal(r1.receipt.receipt_version, 2);
    assert.equal(r1.receipt.independence, "fresh");
    assert.equal(r1.receipt.session_origin_role, "review");
    assert.equal(r1.receipt.branch, "feat/r13-05");

    // State was written into the AUTHOR repository, not inside the isolated review tree
    assert.ok(!fs.existsSync(path.join(reviewWt, ".git/collab")));
    const breakerFiles = fs.readdirSync(path.join(h.collab, "breakers")).filter((n) => n.endsWith(".json"));
    assert.ok(breakerFiles.length > 0);

    // Author fixes code in author worktree, commits, and runs acceptance gate
    write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 999\n");
    h.commit("author fixes B1");
    assert.equal(h.cb("test", "--gate", "unit").status, 0);

    // Rebuild isolated review tree at the exact same path for Round 2
    rt = spawnSync("/bin/bash", [SCRIPTS.reviewTree, h.work, "origin/main", reviewWt], {
      env: h.env(),
      encoding: "utf8",
    });
    assert.equal(rt.status, 0, rt.stdout + rt.stderr);

    const r2 = h.rereview(r1.sid, {
      cwd: reviewWt,
      verdict: "approved",
      findings: [
        makeFinding({
          id: "B1",
          status: "fixed",
          evidence: "executed",
          disposition_rationale: "Re-ran probe on updated commit; None input is now safely guarded.",
        }),
      ],
      outDir: path.join(h.collab, "runs/iso-r2"),
    });
    assert.equal(r2.status, 0, r2.stderr);
    assert.equal(r2.receipt.receipt_version, 2);
    assert.equal(r2.receipt.independence, "resumed");
    assert.equal(r2.receipt.session_origin_role, "review");

    // Wave 2 R4: resumed approval after a block holds until a fresh review approves the same tree
    const held = h.shipGate(r2.receiptPath);
    assert.equal(held.status, 75, held.stdout + held.stderr);
    assert.match(held.stdout, /fresh_review_required/);

    const r3 = h.review({
      cwd: reviewWt,
      verdict: "approved",
      findings: [],
      outDir: path.join(h.collab, "runs/iso-r3"),
    });
    assert.equal(r3.status, 0, r3.stderr);
    assert.equal(r3.receipt.independence, "fresh");

    // Ship from the author worktree using the fresh review receipt
    const gate = h.shipGate(r3.receiptPath);
    assert.equal(gate.status, 0, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /SHIP_GATE_OK/);

    // Verify telemetry runs live in the author repo, behind the implement run that slice() has put there
    const runs = readLines(path.join(h.collab, "telemetry/runs.jsonl")).filter((x) => x.role !== "implement");
    assert.equal(runs.length, 3);
    assert.deepEqual(
      runs.map((x) => x.role),
      ["review", "rereview", "review"],
    );
  });
});

describe("Wave 1 R1 — end-to-end regressions (F-04/N1 branch rename + edit, F-07/N2 disjoint merged failure)", () => {
  test("F-04 & N1: open findings still hold after branch rename + 1-byte edit (both same slice and new slice on ancestor commit)", () => {
    const h = new Harness("feat/r1-n1-old");
    h.slice({
      slice_id: "s-n1",
      tier: "T2-localized",
      acceptance_gates: [{ id: "unit", argv: ["true"] }],
    });

    // Round 1 on feat/r1-n1-old blocks with F-01
    const r1 = h.review({
      verdict: "changes_requested",
      findings: [makeFinding({ id: "F-01" })],
    });
    assert.equal(r1.status, 0, r1.stderr);

    // Rename branch, re-point slice, make 1-byte comment edit, pass gate, fresh approval omitting F-01
    git(h.work, "branch", "-m", "feat/r1-n1-new");
    h.slice({
      slice_id: "s-n1",
      tier: "T2-localized",
      acceptance_gates: [{ id: "unit", argv: ["true"] }],
    });
    write(path.join(h.work, "src/app.py"), "line1 = 1\n# 1-byte edit\nline8 = 8\n");
    h.commit("trivial edit after rename");
    assert.equal(h.cb("test", "--gate", "unit").status, 0);

    const r2 = h.review({ verdict: "approved", findings: [] });
    assert.equal(r2.status, 0, r2.stderr);

    const g1 = h.shipGate(r2.receiptPath);
    assert.equal(g1.status, 75, g1.stdout + g1.stderr);
    assert.match(g1.stdout, /HOLD: open_findings/);

    // Even switching to a brand-new branch and brand-new slice ID on top of the ancestor commit still holds via head_sha ancestry!
    git(h.work, "checkout", "-qb", "feat/r1-n1-brand-new");
    fs.rmSync(path.join(h.collab, "slices/s-n1.json"));
    h.slice({
      slice_id: "s-brand-new",
      tier: "T2-localized",
      acceptance_gates: [{ id: "unit", argv: ["true"] }],
    });
    write(path.join(h.work, "src/app.py"), "line1 = 1\n# another 1-byte edit\nline8 = 8\n");
    h.commit("second trivial edit");
    assert.equal(h.cb("test", "--gate", "unit").status, 0);

    const r3 = h.review({ verdict: "approved", findings: [] });
    assert.equal(r3.status, 0, r3.stderr);

    const g2 = h.shipGate(r3.receiptPath);
    assert.equal(g2.status, 75, g2.stdout + g2.stderr);
    assert.match(g2.stdout, /HOLD: open_findings/);
  });

  test("F-07 & N2: disjoint base movement rejects when --merged gate failed even though HEAD passed", () => {
    const h = new Harness("feat/r1-n2");
    write(path.join(h.work, "src/compat.txt"), "1\n");
    h.commit("add compat file on branch");
    // Ensure main has compat.txt=1 initially
    git(h.work, "checkout", "-q", "main");
    write(path.join(h.work, "src/other.txt"), "1\n");
    h.commit("add other.txt=1 on main");
    git(h.work, "push", "-q", "origin", "main");
    git(h.work, "checkout", "-q", "feat/r1-n2");
    git(h.work, "rebase", "-q", "origin/main");

    h.slice({
      slice_id: "s-n2",
      tier: "T2-localized",
      acceptance_gates: [{ id: "compat", argv: ["python3", "-c", "assert open('src/other.txt').read().strip() == '1'"] }],
    });
    assert.equal(h.cb("test", "--gate", "compat").status, 0);
    const rev = h.review();
    assert.equal(rev.status, 0, rev.stderr);

    // Advance main in disjoint file src/other.txt -> "2"
    git(h.work, "checkout", "-q", "main");
    write(path.join(h.work, "src/other.txt"), "2\n");
    h.commit("advance disjoint other.txt=2 on main");
    git(h.work, "push", "-q", "origin", "main");
    git(h.work, "checkout", "-q", "feat/r1-n2");

    // Run --merged gate -> fails with exit 1
    const mergedRun = h.cb("test", "--gate", "compat", "--merged", "--base", "origin/main");
    assert.equal(mergedRun.status, 1);

    // ship-gate.sh must reject with reason=failed despite HEAD passing earlier
    const gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /MISSING_GATE_EVIDENCE gate=compat reason=failed/);
    assert.equal(h.lastShipEvent().detail, "failed");
  });
});

describe("Wave 2 R4 — end-to-end dual-model critic & tiered fresh review through ship-gate.sh", () => {
  test("R4-01 & R4-02: T1 needs no critic; T2 and T3 require critic", () => {
    // T1: fresh R1 approval with NO critic ships with 1 Opus review
    {
      const h = new Harness("feat/w2-r4-01-t1");
      h.slice({ slice_id: "s-t1", tier: "T1-trivial" });
      const rev = h.review();
      assert.equal(rev.status, 0, rev.stderr);
      const gate = h.shipGate(rev.receiptPath, [], { critic: false });
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }

    // T2 without critic -> HOLD critic_missing; with critic -> APPROVED
    {
      const h = new Harness("feat/w2-r4-02-t2");
      h.slice({ slice_id: "s-t2", tier: "T2-localized" });
      const rev = h.review();
      assert.equal(rev.status, 0, rev.stderr);

      const held = h.shipGate(rev.receiptPath, [], { critic: false });
      assert.equal(held.status, 75, held.stdout + held.stderr);
      assert.match(held.stdout, /critic_missing/);

      const ok = h.shipGate(rev.receiptPath, [], { critic: true });
      assert.equal(ok.status, 0, ok.stdout + ok.stderr);
      assert.match(ok.stdout, /SHIP_GATE_OK/);
    }

    // T3 without critic -> HOLD critic_missing; with critic -> APPROVED (1 fresh Opus review)
    {
      const h = new Harness("feat/w2-r4-02-t3");
      const sf = h.slice({
        slice_id: "s-t3",
        tier: "T3-cross-file",
        acceptance_gates: [{ id: "unit", argv: ["true"] }],
      });
      assert.equal(h.runClaude("implement", { args: ["-l", sf] }).status, 0);
      assert.equal(h.cb("test", "--gate", "unit").status, 0);
      const rev = h.review();
      assert.equal(rev.status, 0, rev.stderr);

      const held = h.shipGate(rev.receiptPath, [], { critic: false });
      assert.equal(held.status, 75, held.stdout + held.stderr);
      assert.match(held.stdout, /critic_missing/);

      const ok = h.shipGate(rev.receiptPath, [], { critic: true });
      assert.equal(ok.status, 0, ok.stdout + ok.stderr);
      assert.match(ok.stdout, /SHIP_GATE_OK/);
    }
  });

  test("R4-07, R4-08, R4-09: trivial commit after rework still requires fresh review, and fresh review never hides open_findings", () => {
    // R4-09: fresh review omitting an open finding -> HOLD open_findings
    {
      const h = new Harness("feat/w2-r4-09");
      h.slice({ slice_id: "s-1", tier: "T2-localized" });
      const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
      assert.equal(r1.status, 0, r1.stderr);
      write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 88\n");
      h.commit("fix B1");

      const sneakyFresh = h.review({ verdict: "approved", findings: [] });
      assert.equal(sneakyFresh.status, 0, sneakyFresh.stderr);
      const heldOpen = h.shipGate(sneakyFresh.receiptPath);
      assert.equal(heldOpen.status, 75, heldOpen.stdout + heldOpen.stderr);
      assert.match(heldOpen.stdout, /open_findings/);
    }

    // R4-07 & R4-08: blocked -> fixed -> resumed approval -> fresh_review_required; trivial commit + resumed -> still held; fresh -> OK
    {
      const h = new Harness("feat/w2-r4-07");
      h.slice({ slice_id: "s-1", tier: "T2-localized" });

      const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
      assert.equal(r1.status, 0, r1.stderr);

      write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 88\n");
      h.commit("fix B1");

      // Original reviewer settles B1 via rereview -> HOLD fresh_review_required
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
      const heldFresh1 = h.shipGate(r2.receiptPath);
      assert.equal(heldFresh1.status, 75, heldFresh1.stdout + heldFresh1.stderr);
      assert.match(heldFresh1.stdout, /fresh_review_required/);

      // R4-08: trivial commit + another resumed approval -> STILL fresh_review_required
      write(path.join(h.work, "src/app.py"), "line1 = 1\n# trivial\nline8 = 88\n");
      h.commit("trivial tweak");
      const r3 = h.rereview(r1.sid, { verdict: "approved", findings: [] });
      assert.equal(r3.status, 0, r3.stderr);
      const heldFresh2 = h.shipGate(r3.receiptPath);
      assert.equal(heldFresh2.status, 75, heldFresh2.stdout + heldFresh2.stderr);
      assert.match(heldFresh2.stdout, /fresh_review_required/);

      // Fresh review on same tree -> APPROVED
      const r4 = h.review({ verdict: "approved", findings: [] });
      assert.equal(r4.status, 0, r4.stderr);
      const ok = h.shipGate(r4.receiptPath);
      assert.equal(ok.status, 0, ok.stdout + ok.stderr);
      assert.match(ok.stdout, /SHIP_GATE_OK/);
    }
  });
});

describe("Wave 3 R10 & R14 — the lowest tier of a change, and what a review has to say before it ships", () => {
  test("W3-R10-04: a T2 slice that changes a workflow is shipped as T3, with a critic and a gate", () => {
    const h = new Harness("feat/w3-r10-04");
    const file = h.slice();
    write(path.join(h.work, ".github/workflows/ci.yml"), "on: push\n");
    h.commit("add a workflow");
    const rev = h.review({ reviewed_files: ["src/app.py", ".github/workflows/ci.yml"] });
    assert.equal(rev.status, 0, rev.stderr);

    const held = h.approval(rev.receiptPath);
    assert.equal(held.status, 75, held.stdout + held.stderr);
    assert.match(held.stdout, /^HOLD: critic_missing a T3 change /);

    const evidence = h.cb("evidence", "--base", "main", "--slice-file", file);
    assert.equal(evidence.status, 1, evidence.stdout + evidence.stderr);
    assert.match(evidence.stdout, /^MISSING_GATE_EVIDENCE gate=- reason=missing_gates .*slice=s-1$/m);
    const gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stdout + gate.stderr, /missing_gates/);

    // One gate is enough, of whichever slice.
    h.slice({ acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    const other = h.slice({ slice_id: "s-2", tier: "T1-trivial" });
    assert.equal(h.cb("test", "--gate", "unit", "--slice", "s-1").status, 0);
    const proven = h.cb("evidence", "--base", "main", "--slice-file", file, "--slice-file", other);
    assert.equal(proven.status, 0, proven.stdout + proven.stderr);
  });

  test("W3-R14-01: a reviewer who lists no file has approved nothing, unless there was none", () => {
    const listed = (reviewed_files) => {
      const h = new Harness("feat/w3-r14-01");
      h.slice();
      const rev = h.review({ reviewed_files });
      return [h.approval(rev.receiptPath), h.shipGate(rev.receiptPath)];
    };
    for (const r of listed([])) assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(listed([])[0].stdout, /^REJECT: reviewed_files_missing /);
    for (const r of listed(null)) assert.equal(r.status, 1, r.stdout + r.stderr);

    const empty = new Harness("feat/w3-r14-01-empty");
    git(empty.work, "reset", "-q", "--hard", "origin/main");
    empty.slice();
    const rev = empty.review({ reviewed_files: [] });
    assert.equal(rev.receipt.patch_id, "empty");
    const r = empty.approval(rev.receiptPath);
    assert.doesNotMatch(r.stdout, /reviewed_files_missing/);
  });

  test("W3-R14-02: an open minor finding needs a decision and its reason", () => {
    const minor = (overrides) => makeFinding({ id: "M1", severity: "minor", title: "Unclear name", ...overrides });
    const ship = (branch, findings) => {
      const h = new Harness(branch);
      h.slice();
      const rev = h.review({ findings });
      assert.equal(rev.status, 0, rev.stderr);
      return h.shipGate(rev.receiptPath);
    };
    for (const [n, open] of [minor(), minor({ minor_disposition: "accept", disposition_rationale: "fine" })].entries()) {
      const held = ship(`feat/w3-r14-02-${n}`, [open]);
      assert.equal(held.status, 75, held.stdout + held.stderr);
      assert.match(held.stdout, /minor_undisposed/);
    }
    const reason = "Only a local variable, and the next refactoring of this module renames it.";
    const ok = ship("feat/w3-r14-02-ok", [minor({ minor_disposition: "accept", disposition_rationale: reason })]);
    assert.equal(ok.status, 0, ok.stdout + ok.stderr);
    assert.match(ok.stdout, /SHIP_GATE_OK/);
  });

  test("W3-R14-03: what is only suspected is looked into before it ships", () => {
    const h = new Harness("feat/w3-r14-03");
    h.slice();
    const suspected = makeFinding({
      id: "M1",
      severity: "minor",
      evidence: "suspected",
      minor_disposition: "accept",
      disposition_rationale: "Could not be reproduced with the inputs that are known here.",
    });
    const rev = h.review({ findings: [suspected] });
    assert.equal(rev.status, 0, rev.stderr);
    const held = h.shipGate(rev.receiptPath);
    assert.equal(held.status, 75, held.stdout + held.stderr);
    assert.match(held.stdout, /suspected_open/);
  });
});
