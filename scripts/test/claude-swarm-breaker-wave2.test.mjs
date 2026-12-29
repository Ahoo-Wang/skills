import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import {
  SLICE_CHECK, STOCK_PYTHON, PY_FLAGS, TMP, git, mode, readJson, write, py, finding, blockers, fixed, Repo, PASS, RED,
  assertGuard, slicedRepo, bindingOf, approving, recordCritic, approve, APPROVED,
} from "./lib/claude-swarm-breaker-helpers.mjs";

describe("Wave 2 R4 — dual-model critic records and tiered fresh review (R4-01..R4-12)", () => {
  test("R4-01 & R4-02: T1 needs no critic; T2-T4 require critic with fresh R1 and emit SIGNOFF line", () => {
    // T1 needs no critic
    {
      const repo = slicedRepo("T1-trivial", { "src/app.py": "x = 1\n" });
      const rev = repo.review([], { receipt: approving(repo) });
      const bound = bindingOf(repo.work, "--base", "main");
      const res = repo.cb(["approval", "--tree", bound.tree, "--patch-id", bound.patch_id, "--base", "main", "--receipt", rev.receipt]);
      assert.equal(res.status, 0, res.stdout + res.stderr);
      const lines = res.stdout.trim().split("\n");
      assert.equal(lines[0], "APPROVED: approved");
      assert.ok(lines[1].startsWith("SIGNOFF "));
      const signoff = JSON.parse(lines[1].slice("SIGNOFF ".length));
      assert.deepEqual(signoff, {
        tier_rank: 1, fresh: true, critic_status: "not_required", critics: [], verdict: "approved",
      });
    }

    // T2: critic_missing without critic; APPROVED with critic (1 Opus review)
    {
      const repo = slicedRepo("T2-localized", { "src/app.py": "x = 1\n" });
      const rev = repo.review([], { receipt: approving(repo) });
      assert.deepEqual(approve(repo, rev.receipt, { critic: false }), [75, "HOLD: critic_missing"]);

      const cr = recordCritic(repo, { model: "gemini-4-neon-high" });
      assert.equal(cr.status, 0, cr.stderr);
      const criticId = cr.stdout.match(/^CRITIC_RECORDED (\S+)/)[1];
      const bound = bindingOf(repo.work, "--base", "main");
      const ok = repo.cb(["approval", "--tree", bound.tree, "--patch-id", bound.patch_id, "--base", "main", "--receipt", rev.receipt]);
      assert.equal(ok.status, 0, ok.stdout + ok.stderr);
      const signoff = JSON.parse(ok.stdout.trim().split("\n")[1].slice("SIGNOFF ".length));
      assert.deepEqual(signoff, {
        tier_rank: 2, fresh: true, critic_status: "approved", critics: [criticId], verdict: "approved",
      });
    }

    // T3: requires critic, passes with 1 fresh Opus review + critic
    {
      const repo = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
      assert.equal(repo.implement().code, 0);
      const rev = repo.review([], { receipt: approving(repo) });
      assert.deepEqual(approve(repo, rev.receipt, { critic: false }), [75, "HOLD: critic_missing"]);
      assert.deepEqual(approve(repo, rev.receipt, { critic: true }), APPROVED);
    }

    // T4: architect + implement + 1 fresh Opus review + critic -> APPROVED
    {
      const repo = slicedRepo("T4-high-risk", { "src/app.py": "x = 1\n" });
      assert.equal(repo.run("architect").code, 0);
      assert.equal(repo.implement().code, 0);
      const rev = repo.review([], { receipt: approving(repo) });
      assert.deepEqual(approve(repo, rev.receipt, { critic: false }), [75, "HOLD: critic_missing"]);
      assert.deepEqual(approve(repo, rev.receipt, { critic: true }), APPROVED);
    }
  });

  test("R4-03: adverse critic on same tree holds with critic_disagreement even after approval by same or another model, including T1", () => {
    for (const tier of ["T1-trivial", "T2-localized"]) {
      const repo = slicedRepo(tier, { "src/app.py": "x = 1\n" });
      const rev = repo.review([], { receipt: approving(repo) });
      assert.equal(recordCritic(repo, { model: "gemini-4-neon-high", verdict: "changes_requested", openBlocking: 1 }).status, 0);
      // Same model approves same tree -> still critic_disagreement
      assert.equal(recordCritic(repo, { model: "gemini-4-neon-high", verdict: "approved", openBlocking: 0 }).status, 0);
      assert.deepEqual(approve(repo, rev.receipt, { critic: false }), [75, "HOLD: critic_disagreement"], `${tier} same model`);
      // Another model approves same tree -> still critic_disagreement
      assert.equal(recordCritic(repo, { model: "gpt-5.4-high", verdict: "approved", openBlocking: 0 }).status, 0);
      assert.deepEqual(approve(repo, rev.receipt, { critic: false }), [75, "HOLD: critic_disagreement"], `${tier} other model`);
    }
  });

  test("R4-04: D7 same-model lift: model B approving after a 1-byte commit does not lift model A's objection until model A approves", () => {
    const repo = slicedRepo("T2-localized", { "src/app.py": "x = 1\n" });
    assert.equal(recordCritic(repo, { model: "model-a", verdict: "changes_requested", openBlocking: 1 }).status, 0);

    // 1-byte edit commit
    repo.commit({ "src/app.py": "x = 2\n" });
    const rev = repo.review([], { receipt: approving(repo) });
    assert.equal(rev.code, 0);

    // Model B approves new commit -> STILL held by model-a's unlifted objection
    assert.equal(recordCritic(repo, { model: "model-b", verdict: "approved", openBlocking: 0 }).status, 0);
    assert.deepEqual(approve(repo, rev.receipt, { critic: false }), [75, "HOLD: critic_disagreement"]);

    // Model A approves new commit -> lifts its earlier objection -> APPROVED
    assert.equal(recordCritic(repo, { model: "model-a", verdict: "approved", openBlocking: 0 }).status, 0);
    assert.deepEqual(approve(repo, rev.receipt, { critic: false }), APPROVED);
  });

  test("R4-05: record-critic rejects forbidden/invalid models, dirty trees, empty reports, inconsistent counts, and reused reports (exit 64, writes nothing), and works on corrupt breaker state", () => {
    const repo = slicedRepo("T2-localized", { "src/app.py": "x = 1\n" });
    const criticsDir = path.join(repo.git, "collab/critics");
    const validReport = path.join(TMP, "r405-valid.md");
    write(validReport, "Detailed independent review findings.\n");

    const badModels = ["Opus", " claude-x", "anthropic/x", "\u0441ritic-model", "", "default", "best", "auto", "unknown", "none", "test", "human", "sonnet-4", "haiku", "fable-1"];
    for (const model of badModels) {
      const r = repo.cb(["record-critic", "--model", model, "--verdict", "approved", "--open-blocking", "0", "--report", validReport, "--base", "main"]);
      assert.equal(r.status, 64, `model ${JSON.stringify(model)} should exit 64`);
    }

    // Invalid verdict & inconsistent approved + open_blocking > 0
    assert.equal(repo.cb(["record-critic", "--model", "gemini-4-neon-high", "--verdict", "lgtm", "--open-blocking", "0", "--report", validReport, "--base", "main"]).status, 64);
    assert.equal(repo.cb(["record-critic", "--model", "gemini-4-neon-high", "--verdict", "approved", "--open-blocking", "1", "--report", validReport, "--base", "main"]).status, 64);
    assert.equal(repo.cb(["record-critic", "--model", "gemini-4-neon-high", "--verdict", "approved", "--open-blocking", "-1", "--report", validReport, "--base", "main"]).status, 64);

    // Empty and whitespace-only reports
    const emptyRep = path.join(TMP, "r405-empty.md");
    const wsRep = path.join(TMP, "r405-ws.md");
    write(emptyRep, "");
    write(wsRep, "   \n\t  \n");
    assert.equal(repo.cb(["record-critic", "--model", "gemini-4-neon-high", "--verdict", "approved", "--open-blocking", "0", "--report", emptyRep, "--base", "main"]).status, 64);
    assert.equal(repo.cb(["record-critic", "--model", "gemini-4-neon-high", "--verdict", "approved", "--open-blocking", "0", "--report", wsRep, "--base", "main"]).status, 64);

    // Dirty tree (untracked file) and hidden index entry (--assume-unchanged edit)
    repo.edit({ "dirty.tmp": "1\n" });
    assert.equal(repo.cb(["record-critic", "--model", "gemini-4-neon-high", "--verdict", "approved", "--open-blocking", "0", "--report", validReport, "--base", "main"]).status, 64);
    fs.rmSync(path.join(repo.work, "dirty.tmp"));

    git(repo.work, "update-index", "--assume-unchanged", "src/app.py");
    repo.edit({ "src/app.py": "x = 999\n" });
    assert.equal(repo.cb(["record-critic", "--model", "gemini-4-neon-high", "--verdict", "approved", "--open-blocking", "0", "--report", validReport, "--base", "main"]).status, 64);
    git(repo.work, "update-index", "--no-assume-unchanged", "src/app.py");
    git(repo.work, "checkout", "--", "src/app.py");

    assert.equal(fs.existsSync(criticsDir), false, "no critic record written on any 64 failure");

    // Valid write succeeds with 0600 permissions
    const ok = repo.cb(["record-critic", "--model", "gemini-4-neon-high", "--verdict", "approved", "--open-blocking", "0", "--report", validReport, "--base", "main"]);
    assert.equal(ok.status, 0, ok.stderr);
    const id = ok.stdout.match(/^CRITIC_RECORDED (\S+)/)[1];
    assert.equal(mode(path.join(criticsDir, `${id}.json`)), "600");
    assert.equal(mode(path.join(criticsDir, `${id}.report`)), "600");

    // Reusing exact same report on a DIFFERENT tree AND patch is refused (64)
    repo.commit({ "src/app.py": "x = 2\n" });
    const reused = repo.cb(["record-critic", "--model", "gemini-4-neon-high", "--verdict", "approved", "--open-blocking", "0", "--report", validReport, "--base", "main"]);
    assert.equal(reused.status, 64, reused.stdout + reused.stderr);

    // Works even when breaker state file is corrupt
    repo.review([]);
    fs.writeFileSync(repo.scopeFile(), "{");
    const okCorrupt = recordCritic(repo, { model: "gpt-5.4-high" });
    assert.equal(okCorrupt.status, 0, okCorrupt.stderr);
  });

  test("R4-06: critic survives a pure rebase by patch_id; partial-base critic does not satisfy approval", () => {
    const repo = slicedRepo("T2-localized", { "src/app.py": "x = 1\n" });
    const first = git(repo.work, "rev-parse", "HEAD");
    repo.commit({ "src/app.py": "x = 2\n" });
    const rev = repo.review([], { receipt: approving(repo) });

    // Partial-base critic (--base first) -> critic_missing against main
    assert.equal(recordCritic(repo, { base: first }).status, 0);
    assert.deepEqual(approve(repo, rev.receipt, { critic: false }), [75, "HOLD: critic_missing"]);

    // Full-base critic -> APPROVED
    assert.equal(recordCritic(repo, { base: "main" }).status, 0);
    assert.deepEqual(approve(repo, rev.receipt, { critic: false }), APPROVED);

    // Pure rebase onto moved main changes tree while keeping patch_id -> critic survives!
    git(repo.work, "checkout", "-q", "main");
    repo.commit({ "docs/upstream.md": "hello\n" });
    git(repo.work, "checkout", "-q", "feat/sample");
    git(repo.work, "rebase", "-q", "main");
    assert.notEqual(git(repo.work, "rev-parse", "HEAD^{tree}"), rev.after.tree);
    assert.deepEqual(approve(repo, rev.receipt, { critic: false }), APPROVED);
  });

  test("R4-11: override --fresh and --critic waive this tree only, log events, and reject mutually exclusive flags", () => {
    const repo = slicedRepo("T2-localized", { "src/app.py": "x = 1\n" });
    const r1 = repo.review([finding("B1")], { receipt: approving(repo, { verdict: "changes_requested", open_blocking: 1 }) });
    repo.commit({ "src/app.py": "x = 2\n" });
    const r2 = repo.run("rereview", { resume: r1.sid, findings: [fixed("B1")], receipt: approving(repo, { independence: "resumed" }) });
    assert.equal(r2.code, 0);

    // Mutually exclusive flags -> 64
    assert.equal(repo.cb(["override", "--scope", "branch:feat/sample", "--reason", "x", "--fresh", "--critic", "missing"]).status, 64);
    assert.equal(repo.cb(["override", "--scope", "branch:feat/sample", "--reason", "x", "--fresh", "--review", r1.sid]).status, 64);
    assert.equal(repo.cb(["override", "--scope", "branch:feat/sample", "--reason", "x", "--critic", "missing", "--slice", "s-1"]).status, 64);

    // Without critic -> critic_missing; waive critic missing
    assert.deepEqual(approve(repo, r2.receipt, { critic: false }), [75, "HOLD: critic_missing"]);
    const wCritic = repo.cb(["override", "--scope", "branch:feat/sample", "--reason", "owner approves without critic", "--critic", "missing", "--base", "main"]);
    assert.equal(wCritic.status, 0, wCritic.stderr);

    // Now holds on fresh_review_required; waive fresh
    assert.deepEqual(approve(repo, r2.receipt, { critic: false }), [75, "HOLD: fresh_review_required"]);
    const wFresh = repo.cb(["override", "--scope", "branch:feat/sample", "--reason", "owner waives fresh", "--fresh", "--base", "main"]);
    assert.equal(wFresh.status, 0, wFresh.stderr);

    // Both waived -> APPROVED with critic_status="waived"
    const bound = bindingOf(repo.work, "--base", "main");
    const ok = repo.cb(["approval", "--tree", bound.tree, "--patch-id", bound.patch_id, "--base", "main", "--receipt", r2.receipt]);
    assert.equal(ok.status, 0, ok.stdout + ok.stderr);
    const signoff = JSON.parse(ok.stdout.trim().split("\n")[1].slice("SIGNOFF ".length));
    assert.equal(signoff.critic_status, "waived");

    // Next commit invalidates tree-bound critic_missing and fresh waivers
    repo.commit({ "src/app.py": "x = 3\n" });
    const r3 = repo.run("rereview", { resume: r1.sid, subject: "tree-3", findings: [], receipt: approving(repo, { independence: "resumed" }) });
    assert.deepEqual(approve(repo, r3.receipt, { critic: false }), [75, "HOLD: critic_missing"]);
    assert.deepEqual(approve(repo, r3.receipt, { critic: true }), [75, "HOLD: fresh_review_required"]);

    // Adverse critic record can be waived by record id for this tree only
    const badCritic = recordCritic(repo, { model: "gemini-4-neon-high", verdict: "changes_requested", openBlocking: 1 });
    assert.equal(badCritic.status, 0);
    const badId = badCritic.stdout.match(/^CRITIC_RECORDED (\S+)/)[1];
    assert.deepEqual(approve(repo, r3.receipt, { critic: false }), [75, "HOLD: critic_disagreement"]);
    assert.equal(repo.cb(["override", "--scope", "branch:feat/sample", "--reason", "owner disagrees with critic", "--critic", badId, "--base", "main"]).status, 0);
    // Still needs fresh waiver on tree 3, and critic_disagreement is now lifted
    assert.deepEqual(approve(repo, r3.receipt, { critic: false }), [75, "HOLD: fresh_review_required"]);
    // Next commit invalidates the critic_record waiver too (adverse critic on ancestor stays unlifted)
    repo.commit({ "src/app.py": "x = 4\n" });
    const r4 = repo.run("rereview", { resume: r1.sid, subject: "tree-4", findings: [], receipt: approving(repo, { independence: "resumed" }) });
    assert.deepEqual(approve(repo, r4.receipt, { critic: false }), [75, "HOLD: critic_disagreement"]);

    // Verify override events were logged with rules
    const rules = repo.events("override").map((e) => e.rule);
    assert.deepEqual(rules, [
      "critic_missing",
      "fresh_review_required",
      "critic_disagreement",
    ]);
  });

  test("R4-12: effective tier takes highest rank over slices, --slice-file, and inherited T3; waived contract and receipt tier do not count", () => {
    const repo = slicedRepo("T1-trivial", { "src/app.py": "x = 1\n" });
    // Receipt's own tier="T4-high-risk" does NOT raise effective tier above T1
    const rev = repo.review([], { receipt: approving(repo, { tier: "T4-high-risk" }) });
    assert.deepEqual(approve(repo, rev.receipt, { critic: false }), APPROVED);

    // Passing --slice-file with T2 raises effective tier -> critic_missing
    const extSlice = path.join(TMP, "ext-t2.json");
    write(extSlice, JSON.stringify({ slice_id: "s-ext", tier: "T2-localized", branch: "feat/sample", allowed_paths: ["**"] }));
    assert.deepEqual(approve(repo, rev.receipt, { critic: false, extra: ["--slice-file", extSlice] }), [75, "HOLD: critic_missing"]);

    // Second T2 slice on branch also raises effective tier
    repo.slice("s-2", "T2-localized");
    assert.deepEqual(approve(repo, rev.receipt, { critic: false }), [75, "HOLD: critic_missing"]);
    fs.rmSync(path.join(repo.git, "collab/slices/s-2.json"));

    // Inherited T3 from parent branch raises effective tier unless waived
    const inherited = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    assert.equal(inherited.implement().code, 0);
    assert.equal(inherited.review([], { receipt: approving(inherited) }).code, 0);
    git(inherited.work, "checkout", "-qb", "feat/child");
    inherited.branch = "feat/child";
    inherited.slice("s-child", "T1-trivial");
    inherited.commit({ "src/app.py": "x = 2\n" });
    // Waive inherited T3 contract -> effective tier drops back to T1 -> no critic required
    assert.equal(inherited.cb(["override", "--scope", "branch:feat/child", "--slice", "s-1", "--reason", "waived inherited T3"]).status, 0);
    const childRev = inherited.review([], { receipt: approving(inherited) });
    assert.deepEqual(approve(inherited, childRev.receipt, { critic: false }), APPROVED);
  });
});

describe("Wave 2 R5 — new_severe_blocker, ancestry inheritance, QF-15/16/17, and R6-13 (R5-01..R5-08)", () => {
  test("R5-01, R5-02, R5-03: 8->3 with new high trips new_severe_blocker (implement, then architect after fix); medium/same-file pass; foreign F-01 in other file trips", () => {
    // R5-01: 8 -> 3 with new high -> new_severe_blocker, implement
    const repo = new Repo();
    const first = blockers(8);
    const r1 = repo.review(first);
    const r2 = repo.run("rereview", { resume: r1.sid, subject: "tree-2", findings: [...first.slice(0, 2), finding("N1", "src/new.py", { severity: "high" })] });
    assert.equal(r2.code, 76);
    assert.equal(r2.cb.rule, "new_severe_blocker");
    assert.equal(r2.cb.required_action, "implement");

    // After a fix (fix_ok=True), another new_severe_blocker routes to architect
    assert.equal(repo.implement().code, 0);
    const r3 = repo.review(blockers(6, "X"), { subject: "tree-3" });
    assert.equal(r3.code, 0);
    const r4 = repo.run("rereview", { resume: r3.sid, subject: "tree-4", findings: [...blockers(6, "X").slice(0, 1), finding("Z1", "src/z.py", { severity: "critical" })] });
    assert.equal(r4.code, 76);
    assert.equal(r4.cb.rule, "new_severe_blocker");
    assert.equal(r4.cb.required_action, "architect");

    // R5-02: new medium OR same id in same file -> no trip
    const medRepo = new Repo();
    const fMed = blockers(4);
    const rm1 = medRepo.review(fMed);
    const rm2 = medRepo.run("rereview", { resume: rm1.sid, subject: "tree-2", findings: [fMed[0], finding("N1", "src/other.py", { severity: "medium" })] });
    assert.equal(rm2.code, 0, rm2.stderr);

    const sameRepo = new Repo();
    const fSame = [finding("F-01", "src/a.py"), finding("F-02", "src/b.py"), finding("F-03", "src/c.py")];
    sameRepo.review(fSame);
    // Different reviewer reports F-01 in the SAME file src/a.py -> counts as known, no new_severe_blocker
    const rs2 = sameRepo.review([finding("F-01", "src/a.py")], { subject: "tree-2" });
    assert.equal(rs2.code, 0, rs2.stderr);

    // R5-03: different reviewer reports F-01 in a DIFFERENT file -> trips new_severe_blocker
    const diffRepo = new Repo();
    diffRepo.review(fSame);
    const rd2 = diffRepo.review([finding("F-01", "src/different.py")], { subject: "tree-2" });
    assert.equal(rd2.code, 76);
    assert.equal(rd2.cb.rule, "new_severe_blocker");
  });

  test("R5-04: escalate_architecture, implement_stall, round3_non_convergence, round2_no_progress, and round2_same_file keep precedence", () => {
    // 1. escalate_architecture beats new_severe_blocker
    {
      const repo = new Repo();
      const first = blockers(4);
      repo.review(first);
      const r2 = repo.review([finding("NEW1", "src/new.py", { severity: "critical" })], { verdict: "escalate_architecture", subject: "tree-2" });
      assert.equal(r2.code, 76);
      assert.equal(r2.cb.rule, "escalate_architecture");
      assert.equal(r2.cb.required_action, "architect");
    }
    // 2. round2_no_progress beats new_severe_blocker
    {
      const repo = new Repo();
      repo.review(blockers(2));
      const r2 = repo.review([finding("N1", "src/n1.py"), finding("N2", "src/n2.py")], { subject: "tree-2" });
      assert.equal(r2.code, 76);
      assert.equal(r2.cb.rule, "round2_no_progress");
    }
    // 3. round2_same_file beats new_severe_blocker
    {
      const repo = new Repo();
      const first = blockers(8);
      const r1 = repo.review(first);
      const r2 = repo.run("rereview", { resume: r1.sid, subject: "tree-2", findings: [...first.slice(0, 6), finding("N1", "src/mB1.py")] });
      assert.equal(r2.code, 76);
      assert.equal(r2.cb.rule, "round2_same_file");
    }
    // 4. round3_non_convergence beats new_severe_blocker
    {
      const repo = new Repo();
      const first = blockers(8);
      const r1 = repo.review(first);
      assert.equal(repo.run("rereview", { resume: r1.sid, subject: "tree-2", findings: first.slice(0, 4) }).code, 0);
      const r3 = repo.run("rereview", { resume: r1.sid, subject: "tree-3", findings: [finding("N3", "src/n3.py", { severity: "high" })] });
      assert.equal(r3.code, 76);
      assert.equal(r3.cb.rule, "round3_non_convergence");
    }
  });

  test("QF-15 & R5-05: T3 contract survives branch rename under a new T1 slice, and slice-init --force as T1 adopts it as T3", () => {
    const repo = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    assert.equal(repo.implement().code, 0);
    const r1 = repo.review([], { receipt: approving(repo) });
    assert.equal(r1.code, 0);

    // Rename branch, create new T1 slice s-2 -> active-slice, gate, approval all hold missing_contract
    git(repo.work, "branch", "-m", "feat/renamed-qf15");
    repo.branch = "feat/renamed-qf15";
    assert.equal(repo.cb(["slice-init", "--id", "s-2", "--tier", "T1-trivial", "--allowed", "src/**"]).status, 0);
    repo.commit({ "src/app.py": "x = 2\n" });

    const act = repo.cb(["active-slice", "--base", "main"]);
    assert.equal(act.status, 75, act.stdout + act.stderr);
    assert.ok(JSON.parse(act.stdout).missing_contracts.some((m) => m.slice_id === "s-1"));

    const gated = repo.cb(["gate", "--base", "main"]);
    assert.equal(gated.status, 75, gated.stdout + gated.stderr);
    assert.match(gated.stdout, /rule=missing_contract /);

    const rev2 = repo.review([], { receipt: approving(repo) });
    assert.equal(rev2.code, 0, rev2.stderr);
    assert.deepEqual(approve(repo, rev2.receipt, { critic: false }), [75, "HOLD: missing_contract"]);

    // R5-05: slice-init --force --id s-1 --tier T1-trivial on new branch adopts the inherited T3 tier (cannot downgrade!)
    const forced = repo.cb(["slice-init", "--force", "--id", "s-1", "--tier", "T1-trivial", "--allowed", "src/**"]);
    assert.equal(forced.status, 0, forced.stderr);
    // Because s-1 was adopted as T3, approval without critic MUST hold critic_missing (rank 3 >= 2)
    assert.deepEqual(approve(repo, rev2.receipt, { critic: false }), [75, "HOLD: critic_missing"]);
  });

  test("R5-06: open breaker on parent branch is inherited on checkout -b + new commit (preflight 76, inspect_scope guard, gate 75)", () => {
    const repo = new Repo("feat/parent");
    repo.slice("s-p", "T2-localized");
    repo.commit({ "src/app.py": "x = 1\n" });
    repo.tripRound3();
    assert.equal(repo.state("branch:feat/parent").breaker.level, "block");
    assert.ok(repo.state("branch:feat/parent").breaker.head_sha);

    git(repo.work, "checkout", "-qb", "feat/child");
    repo.branch = "feat/child";
    repo.slice("s-c", "T2-localized");
    repo.commit({ "src/app.py": "x = 2\n" });

    assert.equal(repo.preflight("review").code, 76);
    assert.equal(repo.cb(["gate"]).status, 75);

    const inspected = py("out(cb.inspect_scope(sys.argv[1], 'feat/child', cwd=sys.argv[2]))", [repo.git, repo.work]);
    assert.ok(inspected.inherited.length >= 1, "inherited breaker file must be listed");
    assert.equal(inspected.guard.rule, "round3_non_convergence");
    assert.equal(inspected.guard.required_action, "implement");
  });

  test("R5-07: merged, squash-merged, GC'd, and base=parent scopes are not inherited; detached HEAD inherits", () => {
    // 1. Detached HEAD inherits open breaker from feat/a
    {
      const repo = new Repo("feat/a");
      repo.slice("s-a", "T2-localized");
      repo.commit({ "src/app.py": "x = 1\n" });
      repo.tripRound3();
      git(repo.work, "checkout", "-q", "--detach", "HEAD");
      const inspected = py("out(cb.inspect_scope(sys.argv[1], '', cwd=sys.argv[2]))", [repo.git, repo.work]);
      assert.ok(inspected.inherited.length >= 1, "detached HEAD must inherit open breaker");
      assert.equal(inspected.guard.rule, "round3_non_convergence");
    }

    // 2. Stacked branch: base=main inherits parent's open breaker; base=feat/a does NOT
    {
      const repo = new Repo("feat/a");
      repo.slice("s-a", "T2-localized");
      repo.commit({ "src/app.py": "x = 1\n" });
      repo.tripRound3();
      git(repo.work, "checkout", "-qb", "feat/stacked");
      repo.branch = "feat/stacked";
      repo.slice("s-st", "T2-localized");
      repo.commit({ "src/other.py": "y = 1\n" });
      assert.equal(repo.cb(["gate", "--base", "main"]).status, 75);
      assert.equal(repo.cb(["gate", "--base", "feat/a"]).status, 0);
    }

    // 3. Merged and squash-merged commits are NOT inherited on a new branch off main
    {
      const repo = new Repo("feat/sq");
      repo.slice("s-sq", "T2-localized");
      repo.commit({ "src/app.py": "x = 1\n" });
      repo.tripRound3();
      git(repo.work, "checkout", "-q", "main");
      git(repo.work, "merge", "-q", "--squash", "feat/sq");
      git(repo.work, "commit", "-qm", "squash merge feat/sq");
      git(repo.work, "checkout", "-qb", "feat/after-sq");
      repo.branch = "feat/after-sq";
      repo.slice("s-after", "T2-localized");
      repo.commit({ "src/b.py": "b = 1\n" });
      assert.equal(repo.cb(["gate", "--base", "main"]).status, 0);
    }

    // 4. Garbage-collected / missing commit SHA is safely ignored
    {
      const repo = new Repo("feat/gc");
      repo.slice("s-gc", "T2-localized");
      repo.commit({ "src/app.py": "x = 1\n" });
      repo.tripRound3();
      const sf = repo.scopeFile("branch:feat/gc");
      const st = readJson(sf);
      st.breaker.head_sha = "f".repeat(40);
      st.breaker.head_tree = "e".repeat(40);
      st.breaker.head_patch_id = "d".repeat(40);
      st.heads = ["f".repeat(40)];
      write(sf, JSON.stringify(st, null, 2));
      git(repo.work, "checkout", "-qb", "feat/other-gc");
      repo.branch = "feat/other-gc";
      repo.slice("s-other", "T2-localized");
      assert.equal(repo.cb(["gate", "--base", "main"]).status, 0);
    }
  });

  test("R5-08: QF-16 keeps a closed non-active T2 closed on blocked review; QF-17 canonical override ignores older-alias slices without --slice", () => {
    // QF-16: blocked review on s-2 does NOT reopen closed non-active T2 slice s-1
    const qf16 = py(`
st = cb._new_scope_state("branch:feat/sample")
st["rounds"] = [{"reviews": {"r1": {"verdict": "changes_requested", "blockers": [{"id": "B1", "file": "src/a.py"}]}}}]
st["slices"] = {
    "s-1": {"tier": "T2-localized", "routed": None, "arch_routed": None, "closed": True, "closed_head": "aaa"},
    "s-2": {"tier": "T2-localized", "routed": None, "arch_routed": None, "closed": True, "closed_head": "bbb"},
}
in_force = [
    {"slice_id": "s-1", "tier": "T2-localized"},
    {"slice_id": "s-2", "tier": "T2-localized"},
]
cb._judge_round(st, {"slice_id": "s-2", "tier": "T2-localized"}, {"receipt": "r.json"}, lambda *a: None, "ccc", "h2", in_force)
out(st["slices"])
`);
    assert.equal(qf16["s-1"].closed, true, "closed non-active T2 slice must stay closed");
    assert.equal(qf16["s-1"].closed_head, "aaa");
    assert.equal(qf16["s-2"].closed, false, "active slice reopens on blocked review");

    // QF-17: override without --slice picks only current branch's contract_branches, not an older alias's unrouted slice
    const repo = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    assert.equal(repo.implement().code, 0);
    const sf = repo.scopeFile();
    const st = readJson(sf);
    st.aliases.push("branch:feat/old-alias", "branch:feat/current");
    write(sf, JSON.stringify(st, null, 2));
    git(repo.work, "checkout", "-qb", "feat/current");
    repo.branch = "feat/current";
    repo.slice("s-1", "T3-cross-file", { branch: "feat/current" });
    repo.slice("s-old", "T3-cross-file", { branch: "feat/old-alias" });
    // Nothing on feat/current needs override -> must exit 1 instead of waiving s-old on feat/old-alias
    const res = repo.override("should not touch old alias", { scope: "branch:feat/sample" });
    assert.equal(res.status, 1, res.stdout + res.stderr);
    // Explicit --slice s-old still finds and waives it across aliases
    const explicit = repo.override("explicit old alias", { scope: "branch:feat/sample", slice: "s-old" });
    assert.equal(explicit.status, 0, explicit.stdout + explicit.stderr);
  });

  test("R6-13 (S1): slice_missing always blocks in inspect_scope, preflight, and gate", () => {
    const repo = new Repo();
    repo.commit({ "src/app.py": "x = 1\n" });
    fs.mkdirSync(path.join(repo.git, "collab/claims"), { recursive: true });
    write(path.join(repo.git, "collab/claims/other.json"), "{}");

    const qInspect = py("out(cb.inspect_scope(sys.argv[1], 'feat/sample', cwd=sys.argv[2]))", [repo.git, repo.work]);
    assert.equal(qInspect.guard.rule, "slice_missing");
    assert.equal(repo.preflight("review").code, 76);
    assert.equal(repo.cb(["gate"]).status, 75);
  });

  test("S1->S2 frozen exports: production_fingerprint, record_shell_write_bypass, settle_shell_writes, and decide_approval", () => {
    const repo = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    const res = py(`
gitdir, cwd = sys.argv[1], sys.argv[2]
fp0 = cb.production_fingerprint(cwd, gitdir, None)
with open(os.path.join(cwd, "src/app.py"), "w") as f:
    f.write("x = 99\\n")
os.makedirs(os.path.join(cwd, "tests"), exist_ok=True)
with open(os.path.join(cwd, "tests/test_x.py"), "w") as f:
    f.write("assert True\\n")
fp1 = cb.production_fingerprint(cwd, gitdir, None)
br = cb.record_shell_write_bypass(gitdir, "feat/sample", cwd, {"rule": "tier_routing", "required_action": "implement"}, fp0, fp1, ["src/app.py"])
st_after_trip = cb.inspect_scope(gitdir, "feat/sample", cwd=cwd)
# Still dirty -> settle returns False
settled_dirty = cb.settle_shell_writes(gitdir, "feat/sample", cwd)
# Revert src/app.py back to HEAD -> settle restores prev_breaker and returns True
with open(os.path.join(cwd, "src/app.py"), "w") as f:
    f.write("x = 1\\n")
settled_clean = cb.settle_shell_writes(gitdir, "feat/sample", cwd)
st_after_settle = cb.inspect_scope(gitdir, "feat/sample", cwd=cwd)
out({
    "fp0_files": fp0["files"],
    "fp1_keys": sorted(fp1["files"].keys()),
    "br_rule": br["rule"],
    "br_action": br["required_action"],
    "guard_after_trip": st_after_trip["guard"]["rule"],
    "settled_dirty": settled_dirty,
    "settled_clean": settled_clean,
    "guard_after_settle": st_after_settle["guard"]["rule"],
})
`, [repo.git, repo.work]);
    assert.deepEqual(res.fp0_files, {});
    assert.deepEqual(res.fp1_keys, ["src/app.py"]);
    assert.equal(res.br_rule, "shell_write_bypass");
    assert.equal(res.br_action, "implement");
    assert.equal(res.guard_after_trip, "shell_write_bypass");
    assert.equal(res.settled_dirty, false);
    assert.equal(res.settled_clean, true);
    assert.equal(res.guard_after_settle, "tier_routing");

    // Direct decide_approval export check
    const apprRepo = slicedRepo("T1-trivial", { "src/app.py": "x = 1\n" });
    const rev = apprRepo.review([], { receipt: approving(apprRepo) });
    const decided = py(
      "out(cb.decide_approval(sys.argv[1], sys.argv[2], 'feat/sample', 's-1', '', 'main', sys.argv[3]))",
      [apprRepo.git, apprRepo.work, rev.receipt],
    );
    assert.equal(decided.code, 0);
    assert.equal(decided.word, "approved");
    assert.equal(decided.text, "");
    assert.equal(decided.signoff.tier_rank, 1);
    assert.equal(decided.signoff.fresh, true);
    assert.equal(decided.signoff.critic_status, "not_required");
  });
});

describe("Wave 2 R1 adversarial regressions (F-02..F-05, F-10, F-11, F-15, F-16, W2-N1, W2-N5, W2-N6, W2-N10.1)", () => {
  test("F-04 & W2-N1: partial/empty-diff fresh review (--base HEAD / --base HEAD^) never resets lineage rework", () => {
    const repo = slicedRepo("T2-localized", { "src/app.py": "x = 1\n" });
    // R1 fresh blocks
    const r1 = repo.review([finding("F-1")], { receipt: approving(repo, { verdict: "changes_requested", open_blocking: 1 }) });
    assert.equal(r1.code, 0);
    // Commit fix + resumed rereview approves
    repo.commit({ "src/app.py": "x = 2\n" });
    const r2 = repo.run("rereview", {
      resume: r1.sid,
      findings: [fixed("F-1")],
      receipt: approving(repo, { independence: "resumed" }),
    });
    assert.equal(r2.code, 0);
    const crit = recordCritic(repo, { model: "gemini-4-neon-high", verdict: "approved", openBlocking: 0 });
    assert.equal(crit.status, 0, crit.stderr);

    // Confirm HOLD fresh_review_required before bypass attempts
    assert.deepEqual(approve(repo, r2.receipt, { critic: false }), [75, "HOLD: fresh_review_required"]);

    // Attempt 1: fresh review against --base HEAD (empty diff)
    const headSha = git(repo.work, "rev-parse", "HEAD");
    const emptyRev = repo.review([], { base: "HEAD", receipt: approving(repo, { base_sha: headSha, patch_id: "empty" }) });
    assert.equal(emptyRev.code, 0);
    assert.deepEqual(approve(repo, r2.receipt, { critic: false }), [75, "HOLD: fresh_review_required"], "empty-diff fresh review must not clear rework");

    // Attempt 2: fresh review against --base HEAD^ (partial diff)
    const parentSha = git(repo.work, "rev-parse", "HEAD^");
    const partialRev = repo.review([], { base: "HEAD^", receipt: approving(repo, { base_sha: parentSha }) });
    assert.equal(partialRev.code, 0);
    assert.deepEqual(approve(repo, r2.receipt, { critic: false }), [75, "HOLD: fresh_review_required"], "partial-diff fresh review must not clear rework");
  });

  test("F-10: branch rename + message-only amend AND branch rename + pure rebase preserve open breaker and T3 contract", () => {
    // 1. Open breaker survives rename + message-only amend
    {
      const repo = new Repo("feat/f10-a");
      repo.slice("s-f10-a", "T2-localized");
      repo.commit({ "src/app.py": "x = 1\n" });
      repo.tripRound3();
      git(repo.work, "checkout", "-qb", "feat/f10-a-renamed");
      git(repo.work, "commit", "--amend", "-qm", "reworded message only");
      const ins = py("out(cb.inspect_scope(sys.argv[1], 'feat/f10-a-renamed', cwd=sys.argv[2]))", [repo.git, repo.work]);
      assert.equal(ins.guard?.rule, "round3_non_convergence", "rename + message-only amend must keep breaker");
    }

    // 2. Unrouted T3 contract survives rename + pure rebase onto moved main
    {
      const repo = new Repo("feat/f10-b");
      repo.slice("s-f10-b", "T3-cross-file");
      repo.commit({ "src/app.py": "x = 1\n" });
      // Touch T3 guard so heads are recorded
      py("cb.record_guard_touch(sys.argv[1], 'feat/f10-b', {'slice_id': 's-f10-b', 'tier': 'T3-cross-file'}); out(True)", [repo.git]);
      git(repo.work, "checkout", "-q", "main");
      write(path.join(repo.work, "README.md"), "main moved\n");
      git(repo.work, "add", "-A");
      git(repo.work, "commit", "-qm", "main advance");
      git(repo.work, "checkout", "-q", "feat/f10-b");
      git(repo.work, "checkout", "-qb", "feat/f10-b-rebased");
      git(repo.work, "rebase", "-q", "main");
      const ins = py("out(cb.inspect_scope(sys.argv[1], 'feat/f10-b-rebased', cwd=sys.argv[2]))", [repo.git, repo.work]);
      assert.equal(ins.guard?.rule, "missing_contract", "rename + pure rebase must keep T3 contract");
    }
  });

  test("F-11: sibling branches cut from origin/release/1.0 do not inherit each other's contracts or breakers", () => {
    const repo = new Repo("main");
    git(repo.work, "update-ref", "refs/remotes/origin/main", "main");
    git(repo.work, "checkout", "-qb", "release/1.0");
    write(path.join(repo.work, "src/rel.py"), "rel = 1\n");
    git(repo.work, "add", "-A");
    git(repo.work, "commit", "-qm", "release commit");
    git(repo.work, "update-ref", "refs/remotes/origin/release/1.0", "HEAD");

    // hotfix/a cut from origin/release/1.0 with T3 slice (no commit of its own yet)
    git(repo.work, "checkout", "-qb", "hotfix/a", "refs/remotes/origin/release/1.0");
    repo.branch = "hotfix/a";
    repo.slice("s-hfa", "T3-cross-file");
    py("cb.record_guard_touch(sys.argv[1], 'hotfix/a', {'slice_id': 's-hfa', 'tier': 'T3-cross-file'}); out(True)", [repo.git]);

    // hotfix/b cut from same origin/release/1.0 with its own T2 slice
    git(repo.work, "checkout", "-qb", "hotfix/b", "refs/remotes/origin/release/1.0");
    repo.branch = "hotfix/b";
    repo.slice("s-hfb", "T2-localized");
    const ins = py("out(cb.inspect_scope(sys.argv[1], 'hotfix/b', cwd=sys.argv[2]))", [repo.git, repo.work]);
    assert.equal(ins.guard, null, `hotfix/b must not inherit hotfix/a's T3 contract: ${JSON.stringify(ins.guard)}`);
  });

  test("W2-N5 & W2-N6 & W2-N10.1: critic_disagreement survives T1 amend & T2 rename+amend; critic rework requires fresh review; T0 prints 'this change'", () => {
    // W2-N5 (T1 no-slice amend) + W2-N10.1 ("this change" not "a T0 change")
    {
      const repo = new Repo("feat/w2n5-t1");
      repo.commit({ "README.md": "v1\n" });
      assert.equal(recordCritic(repo, { model: "gemini-4-neon-high", verdict: "changes_requested", openBlocking: 1 }).status, 0);
      write(path.join(repo.work, "README.md"), "v1 \n");
      git(repo.work, "add", "-A");
      git(repo.work, "commit", "--amend", "-qm", "amended t1");
      const rev = repo.review([], { receipt: approving(repo) });
      assert.equal(rev.code, 0);
      assert.deepEqual(approve(repo, rev.receipt, { critic: false }), [75, "HOLD: critic_disagreement"], "amend must not drop T1 critic_disagreement");

      // Same-model critic lifts; now test W2-N10.1 on T0 rework with resumed rereview
      assert.equal(recordCritic(repo, { model: "gemini-4-neon-high", verdict: "approved", openBlocking: 0 }).status, 0);
      repo.commit({ "README.md": "v2\n" });
      const rr = repo.run("rereview", { resume: rev.sid, findings: [], receipt: approving(repo, { independence: "resumed" }) });
      assert.equal(rr.code, 0);
      assert.equal(recordCritic(repo, { model: "gemini-4-neon-high", verdict: "approved", openBlocking: 0 }).status, 0);
      const b0 = bindingOf(repo.work, "--base", "main");
      const ap0 = repo.cb(["approval", "--receipt", rr.receipt, "--base", "main", "--tree", b0.tree, "--patch-id", b0.patch_id]);
      assert.equal(ap0.status, 75, ap0.stdout + ap0.stderr);
      assert.match(ap0.stdout, /fresh_review_required.*this change/);
      assert.equal(/a T0 change/.test(ap0.stdout), false);
    }

    // W2-N6: R1 fresh Claude approves C1, critic objects on C1 -> fix C2 + resumed rereview + critic approve -> fresh_review_required
    {
      const repo = slicedRepo("T2-localized", { "src/app.py": "x = 1\n" });
      const r1 = repo.review([], { receipt: approving(repo) });
      assert.equal(r1.code, 0);
      assert.equal(recordCritic(repo, { model: "gemini-4-neon-high", verdict: "changes_requested", openBlocking: 1 }).status, 0);
      repo.commit({ "src/app.py": "x = 2\n" });
      const r2 = repo.run("rereview", { resume: r1.sid, findings: [], receipt: approving(repo, { independence: "resumed" }) });
      assert.equal(r2.code, 0);
      assert.equal(recordCritic(repo, { model: "gemini-4-neon-high", verdict: "approved", openBlocking: 0 }).status, 0);
      const b2 = bindingOf(repo.work, "--base", "main");
      const ap = repo.cb(["approval", "--receipt", r2.receipt, "--base", "main", "--tree", b2.tree, "--patch-id", b2.patch_id]);
      assert.equal(ap.status, 75, "critic-triggered rework must require fresh review under quality");
      assert.match(ap.stdout, /fresh_review_required.*critic_objection/);
    }
  });

  test("F-16: new_severe_blocker catches cross-session medium->critical ID collision and same-session medium->high escalation", () => {
    const res = py(`
st = cb._new_scope_state("branch:feat/f16")
before = {
    "F-01@s1111111": {"id": "F-01", "sid": "s1111111", "file": "a.py", "severity": "medium", "status": "open"},
    "F-02@s1111111": {"id": "F-02", "sid": "s1111111", "file": "b.py", "severity": "high", "status": "open"},
}
st["findings_ledger"] = {
    # Cross-session collision: same ID + file, but earlier was medium -> NEW severe blocker
    "F-01@s2222222": {"id": "F-01", "sid": "s2222222", "file": "a.py", "severity": "critical", "status": "open"},
    # Same-session escalation: medium -> high -> NEW severe blocker
    "F-01@s1111111": {"id": "F-01", "sid": "s1111111", "file": "a.py", "severity": "high", "status": "open"},
    # Cross-session known high -> critical same ID + file -> already known severe
    "F-02@s2222222": {"id": "F-02", "sid": "s2222222", "file": "b.py", "severity": "critical", "status": "open"},
}
out(cb._new_severe(before, st))
`);
    assert.deepEqual(res, ["F-01@s1111111", "F-01@s2222222"]);
  });

  test("F-05 & F-02 & F-03 & F-15: unreadable collab is active, replace/grafts & shadowed ref reject approval/evidence, evidence --report-status works", () => {
    // F-05
    if (process.getuid() !== 0) {
      const repo = new Repo("feat/f05-cb");
      const collab = path.join(repo.git, "collab");
      fs.mkdirSync(collab, { recursive: true });
      fs.chmodSync(collab, 0o000);
      try {
        const active = py("out([cb.has_swarm_state(sys.argv[1]), cb.swarm_active(sys.argv[1])])", [repo.git]);
        assert.deepEqual(active, [true, true]);
      } finally {
        fs.chmodSync(collab, 0o755);
      }
    }

    // F-15: evidence --report-status prints none_declared and passed_head
    {
      const repo = slicedRepo("T2-localized", { "src/app.py": "x = 1\n" });
      const sf = path.join(repo.git, "collab/slices/s-1.json");
      const evNone = repo.cb(["evidence", "--base", "main", "--slice-file", sf, "--report-status"]);
      assert.equal(evNone.status, 0, evNone.stderr);
      assert.match(evNone.stdout, /^GATES_STATUS none_declared$/m);

      repo.slice("s-1", "T2-localized", { acceptance_gates: [{ id: "g1", argv: ["true"] }] });
      assert.equal(repo.cb(["test", "--gate", "g1"]).status, 0);
      const evHead = repo.cb(["evidence", "--base", "main", "--slice-file", sf, "--report-status"]);
      assert.equal(evHead.status, 0, evHead.stderr);
      assert.match(evHead.stdout, /^GATES_STATUS passed_head$/m);
    }
  });

  test("Wave 2 R2 (F-20, W2-R2-N3, W2-R2-N4): PR refs ignored for inheritance, squash-merged reused branch settles critic, partial resets sum prev_rounds", () => {
    // F-20: fetched origin/pr/*, origin/pull/*, origin/merge-requests/*, and arbitrary origin/zz do NOT switch off inheritance
    {
      const repo = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
      git(repo.work, "update-ref", "refs/remotes/origin/main", "main");
      assert.equal(repo.implement().code, 0);
      const counts = [4, 2, 1];
      for (let i = 0; i < counts.length; i++) {
        repo.commit({ "src/app.py": `x = ${i + 2}\n` });
        const fsList = Array.from({ length: counts[i] }, (_, k) => finding(`F-${k + 1}`, "src/app.py", "medium"));
        repo.review(fsList);
      }
      assert.equal(repo.state().breaker.rule, "round3_non_convergence");
      const sha = git(repo.work, "rev-parse", "HEAD");
      for (const ref of [
        "refs/remotes/origin/feat/sample",
        "refs/remotes/origin/pr/12",
        "refs/remotes/origin/pull/12",
        "refs/remotes/origin/merge-requests/12",
        "refs/remotes/origin/zz",
      ]) {
        git(repo.work, "update-ref", ref, sha);
      }
      git(repo.work, "checkout", "-qb", "feat/f20-renamed");
      const ins = py("out(cb.inspect_scope(sys.argv[1], 'feat/f20-renamed', cwd=sys.argv[2]))", [repo.git, repo.work]);
      assert.equal(ins.guard?.rule, "round3_non_convergence", `F-20: PR/arbitrary refs must not drop breaker: ${JSON.stringify(ins)}`);
    }

    // W2-R2-N3: PR #1 on feat/reuse (C1 rejected, C2 approved by same critic, squash-merged into main) ->
    // new PR #2 reusing branch name feat/reuse must NOT fail with critic_disagreement or critic_objection.
    {
      const repo = new Repo("feat/reuse");
      git(repo.work, "update-ref", "refs/remotes/origin/main", "main");
      repo.commit({ "README.md": "pr1 buggy\n" });
      assert.equal(recordCritic(repo, { model: "gemini-4-neon-high", verdict: "changes_requested", openBlocking: 1 }).status, 0);
      repo.commit({ "README.md": "pr1 fixed\n" });
      assert.equal(recordCritic(repo, { model: "gemini-4-neon-high", verdict: "approved", openBlocking: 0 }).status, 0);
      // Squash-merge PR #1 into main (so C2's tree is in origin/main, but C1 is NOT)
      git(repo.work, "checkout", "-q", "main");
      write(path.join(repo.work, "README.md"), "pr1 fixed\n");
      git(repo.work, "add", "-A");
      git(repo.work, "commit", "-qm", "squash merge PR #1");
      git(repo.work, "update-ref", "refs/remotes/origin/main", "main");
      git(repo.work, "branch", "-qD", "feat/reuse");

      // PR #2 reuses feat/reuse on top of updated main (T1 slice, fresh Opus approval)
      git(repo.work, "checkout", "-qb", "feat/reuse", "main");
      repo.slice("s-reuse-2", "T1-trivial");
      repo.commit({ "docs.md": "pr2 change\n" });
      const rev2 = repo.review([], { receipt: approving(repo), base: "origin/main" });
      assert.equal(rev2.code, 0);
      assert.deepEqual(approve(repo, rev2.receipt, { base: "origin/main", critic: false }), [0, "APPROVED: approved"]);
    }

    // W2-R2-N4: repeated partial-diff fresh reviews (--base HEAD^) must sum prev_rounds (not max) and never clear rework
    {
      const repo = slicedRepo("T2-localized", { "src/app.py": "v = 1\n" });
      git(repo.work, "update-ref", "refs/remotes/origin/main", "main");
      // R1 fresh review on c1
      const r1 = repo.review([], { receipt: approving(repo), base: "origin/main" });
      assert.equal(r1.code, 0);

      // c2 resumed (round 1), then partial fresh from HEAD^
      repo.commit({ "src/app.py": "v = 2\n" });
      assert.equal(repo.run("rereview", { resume: r1.sid, base: "origin/main", findings: [], receipt: approving(repo, { independence: "resumed" }) }).code, 0);
      const p1 = git(repo.work, "rev-parse", "HEAD^");
      assert.equal(repo.review([], { base: "HEAD^", receipt: approving(repo, { base_sha: p1 }) }).code, 0);

      // c3 resumed (round 2), then partial fresh from HEAD^
      repo.commit({ "src/app.py": "v = 3\n" });
      assert.equal(repo.run("rereview", { resume: r1.sid, base: "origin/main", findings: [], receipt: approving(repo, { independence: "resumed" }) }).code, 0);
      const p2 = git(repo.work, "rev-parse", "HEAD^");
      assert.equal(repo.review([], { base: "HEAD^", receipt: approving(repo, { base_sha: p2 }) }).code, 0);

      // c4 resumed (round 3): prev_rounds must sum to >= 3, rework must stay set, and approval MUST hold fresh_review_required!
      repo.commit({ "src/app.py": "v = 4\n" });
      const rFinal = repo.run("rereview", { resume: r1.sid, base: "origin/main", findings: [], receipt: approving(repo, { independence: "resumed" }) });
      assert.equal(rFinal.code, 0);
      assert.equal(recordCritic(repo, { model: "gemini-4-neon-high", verdict: "approved", openBlocking: 0, base: "origin/main" }).status, 0);
      const lin = repo.state().lineage;
      assert.ok(lin.rounds >= 3, `W2-R2-N4: expected summed rounds >= 3, got ${JSON.stringify(lin)}`);
      assert.ok((lin.rework || []).length > 0, `W2-R2-N4: partial fresh reviews must not clear rework: ${JSON.stringify(lin)}`);
      const b = bindingOf(repo.work, "--base", "origin/main");
      const ap = repo.cb(["approval", "--receipt", rFinal.receipt, "--base", "origin/main", "--tree", b.tree, "--patch-id", b.patch_id]);
      assert.equal(ap.status, 75, `W2-R2-N4: accumulated rounds & rework across partial resets must hold: ${ap.stdout} ${ap.stderr}`);
      assert.match(ap.stdout, /fresh_review_required/);
    }
  });

  test("Wave 2 R3 (FRESH-F-01 nonce & lease-pid, FRESH-F-02 deleted adverse critic, FRESH-F-03 0-commit rename/switch-c, R3-F-26 maintenance bases)", () => {
    // FRESH-F-01: forged ticket without nonce or replayed nonce is rejected by record; bogus --lease-pid is rejected by preflight
    {
      const repo = new Repo("feat/r3-f01");
      const run = repo.preflight("review");
      const ticketObj = readJson(run.ticket);
      assert.match(ticketObj.nonce || "", /^[0-9a-f]{32}$/, "preflight must mint a 32-hex nonce");
      assert.ok(fs.existsSync(path.join(repo.git, "collab", ".tickets", ticketObj.nonce)), "nonce marker must exist under .tickets/");

      // Tampering with the ticket body invalidates the digest-bound nonce
      const forgedTicket = path.join(run.out, "forged-ticket.json");
      write(forgedTicket, JSON.stringify({ ...ticketObj, role: "implement" }));
      repo.writeResult(run, { findings: [] });
      const badTamper = repo.cb(["record", "--ticket", forgedTicket, "--subject", "tree-1", "--receipt", run.receipt, "--raw", run.raw]);
      assert.notEqual(badTamper.status, 0, "tampered ticket must be rejected");

      // Missing nonce ticket must be rejected
      const noNonceTicket = path.join(run.out, "no-nonce-ticket.json");
      const { nonce: _drop, ...withoutNonce } = ticketObj;
      write(noNonceTicket, JSON.stringify(withoutNonce));
      const badMissing = repo.cb(["record", "--ticket", noNonceTicket, "--subject", "tree-1", "--receipt", run.receipt, "--raw", run.raw]);
      assert.notEqual(badMissing.status, 0, "forged ticket without nonce must be rejected");

      // Original valid ticket succeeds once and consumes the nonce; replay fails
      const okRec = repo.cb(run.recordArgs);
      assert.equal(okRec.status, 0, okRec.stderr);
      assert.ok(!fs.existsSync(path.join(repo.git, "collab", ".tickets", ticketObj.nonce)), "nonce marker must be unlinked after record");
      const replay = repo.cb(run.recordArgs);
      assert.notEqual(replay.status, 0, "replaying a consumed ticket nonce must fail closed");

      // --lease-pid 1 (init/launchd) or current node process must be rejected by preflight
      const badLease1 = repo.cb(["preflight", "--role", "implement", "--lease-pid", "1", "--ticket", path.join(run.out, "l1.json"), "--receipt", path.join(run.out, "l1-r.json")]);
      assert.notEqual(badLease1.status, 0, "--lease-pid 1 must be rejected");
      const badLeaseNode = repo.cb(["preflight", "--role", "implement", "--lease-pid", String(process.pid), "--ticket", path.join(run.out, "l2.json"), "--receipt", path.join(run.out, "l2-r.json")]);
      assert.notEqual(badLeaseNode.status, 0, "--lease-pid <node pid> must be rejected");
    }

    // FRESH-F-02: deleting an adverse critic file from collab/critics/ fails closed with critic_disagreement (and can be waived by owner)
    {
      const repo = slicedRepo("T2-localized", { "src/app.py": "a = 1\n" });
      git(repo.work, "update-ref", "refs/remotes/origin/main", "main");
      const rev = repo.review([], { receipt: approving(repo), base: "origin/main" });
      assert.equal(rev.code, 0);
      const cr = recordCritic(repo, { model: "gemini-4-neon-high", verdict: "changes_requested", openBlocking: 1, base: "origin/main" });
      assert.equal(cr.status, 0);
      const criticId = cr.stdout.match(/CRITIC_RECORDED\s+([^\s]+)/)?.[1] || "";
      assert.ok(criticId, `expected record_id in ${cr.stdout}`);
      // Delete the adverse critic record file
      fs.rmSync(path.join(repo.git, "collab", "critics", `${criticId}.json`));
      // Even after recording a fresh approving critic, deleting the prior adverse record holds critic_disagreement
      assert.equal(recordCritic(repo, { model: "gemini-4-neon-high", verdict: "approved", openBlocking: 0, base: "origin/main" }).status, 0);
      const b = bindingOf(repo.work, "--base", "origin/main");
      const ap = repo.cb(["approval", "--receipt", rev.receipt, "--base", "origin/main", "--tree", b.tree, "--patch-id", b.patch_id]);
      assert.equal(ap.status, 75, `deleted adverse critic must hold: ${ap.stdout} ${ap.stderr}`);
      assert.match(ap.stdout, /critic_disagreement/);
      // Owner override --critic <deleted id> can still waive it
      assert.equal(repo.cb(["override", "--scope", "branch:feat/sample", "--critic", criticId, "--base", "origin/main", "--reason", "owner reviewed"]).status, 0);
      const apWaived = repo.cb(["approval", "--receipt", rev.receipt, "--base", "origin/main", "--tree", b.tree, "--patch-id", b.patch_id]);
      assert.equal(apWaived.status, 0, `waived deleted critic should approve: ${apWaived.stdout} ${apWaived.stderr}`);
    }

    // FRESH-F-03: dirty-tree 0-commit branch rename (`branch -m`) and re-branch (`switch -c`) inherit BOTH open breaker and T3/T4 contract
    {
      // Breaker inheritance across 0-commit dirty tree rename & switch -c
      const repo = new Repo("feat/zero-a");
      git(repo.work, "update-ref", "refs/remotes/origin/main", "main");
      write(path.join(repo.work, "src/app.py"), "dirty_zero = 1\n");
      assert.equal(repo.cb(["arm", "--scope", "branch:feat/zero-a", "--action", "architect", "--reason", "zero-commit trip"]).status, 0);
      git(repo.work, "branch", "-m", "feat/zero-b");
      assert.equal(repo.cb(["gate"]).status, 75, "0-commit git branch -m must inherit open breaker");
      git(repo.work, "switch", "-q", "-c", "feat/zero-c");
      assert.equal(repo.cb(["gate"]).status, 75, "0-commit git switch -c with same dirty file must inherit open breaker");

      // T3/T4 contract inheritance across 0-commit dirty tree rename (created via slice-init)
      const cRepo = new Repo("feat/zero-t3-a");
      git(cRepo.work, "update-ref", "refs/remotes/origin/main", "main");
      const si1 = cRepo.cb(["slice-init", "--id", "s-zero-t3", "--tier", "T3-cross-file", "--allowed", "**", "--gate", "g1=true"]);
      assert.equal(si1.status, 0, si1.stderr);
      write(path.join(cRepo.work, "src/app.py"), "t3_dirty = 1\n");
      git(cRepo.work, "branch", "-m", "feat/zero-t3-b");
      const ins = py("out(cb.inspect_scope(sys.argv[1], 'feat/zero-t3-b', cwd=sys.argv[2]))", [cRepo.git, cRepo.work]);
      assert.equal(ins.guard?.rule, "missing_contract", `0-commit rename must inherit T3 contract: ${JSON.stringify(ins)}`);
      assert.match(ins.guard?.message || "", /s-zero-t3.*T3-cross-file|T3-cross-file.*s-zero-t3/);
      // Re-initializing as T1-trivial under a new id on the renamed branch must NOT escape the inherited T3 contract
      const si2 = cRepo.cb(["slice-init", "--id", "s-zero-t1", "--tier", "T1-trivial", "--allowed", "**", "--gate", "g1=true"]);
      assert.equal(si2.status, 0, si2.stderr);
      const insAfter = py("out(cb.inspect_scope(sys.argv[1], 'feat/zero-t3-b', cwd=sys.argv[2]))", [cRepo.git, cRepo.work]);
      assert.equal(insAfter.guard?.rule, "missing_contract", `re-init as T1-trivial must not escape inherited T3 contract: ${JSON.stringify(insAfter)}`);
    }

    // R3-F-26 & Neon minor 1: maintenance base branches (1.0.x, v2.x, stable/*, support/*, maintenance/*, releases/*)
    // do NOT bleed sibling breakers onto unrelated hotfixes cut from them
    {
      const repo = new Repo("hotfix/a");
      for (const baseName of ["1.0.x", "v2.x", "stable/2026", "support/lts", "maintenance/3", "releases/1.0"]) {
        git(repo.work, "update-ref", `refs/remotes/origin/${baseName}`, "main");
      }
      const res = py(
        "out([cb._is_base_branch(n) for n in ['1.0.x', 'v2.x', 'stable/2026', 'support/lts', 'maintenance/3', 'releases/1.0', 'feat/x', 'pr/12']])",
        [],
      );
      assert.deepEqual(res, [true, true, true, true, true, true, false, false]);
      // Trip a breaker on a hotfix cut from origin/1.0.x, then cut a clean sibling hotfix/b from origin/1.0.x
      git(repo.work, "checkout", "-qB", "hotfix/a", "refs/remotes/origin/1.0.x");
      repo.commit({ "src/app.py": "fix_a = 1\n" });
      assert.equal(repo.cb(["arm", "--scope", "branch:hotfix/a", "--action", "implement", "--reason", "hotfix a"]).status, 0);
      git(repo.work, "checkout", "-qb", "hotfix/b", "refs/remotes/origin/1.0.x");
      assert.equal(repo.cb(["gate"]).status, 0, "R3-F-26: sibling hotfix cut from 1.0.x must not inherit hotfix/a breaker");
    }
  });
});

describe("Wave 3 R9 — sensitive configuration and evidence for a design", () => {
  const SENSITIVE = {
    ci: [
      ".github/workflows/ci.yml", "./.github/workflows/CI.yml", ".github/actions/setup/action.yml", ".gitea/workflows/a.yaml",
      ".forgejo/workflows/a.yaml", ".circleci/config.yml", ".gitlab-ci.yml", "azure-pipelines.yaml", "Jenkinsfile", "ops/Jenkinsfile",
    ],
    build: [
      "package.json", "web/package.json", "pnpm-workspace.yaml", "pom.xml", "Cargo.toml", "pyproject.toml", "go.mod",
      "gradle/libs.versions.toml", "Makefile", "GNUmakefile", "build.gradle", "app/build.gradle.kts", "settings.gradle",
      "Dockerfile", "Dockerfile.prod", "app.dockerfile", "Containerfile", "compose.yaml", "docker-compose.prod.yml",
    ],
    infra: ["main.tf", "envs/prod.tfvars", "deploy/k8s/app.yaml", "helm/app/values.yaml"],
    control: [
      "hooks.json", "plugins/x/hooks.json", "schemas/event.json", "api/schemas/v1/order.avsc", ".claude-plugin/plugin.json",
      "x/.codex-plugin/plugin.json", ".claude/settings.json", ".claude/settings.local.json", ".mcp.json",
    ],
    security: [
      "CODEOWNERS", ".github/CODEOWNERS", "policy/authz.rego", "rules.cedar", "security.yml", "app-auth.json", "rbac.prod.toml",
      "config/cors.json", "src/main/resources/application-security.yml", "oauth2.yaml",
    ],
    "": [
      "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Cargo.lock", "poetry.lock", "gradlew", "src/schemas/user.ts",
      "retry-policy.yaml", "author.json", "locales/en/auth.json", "src/i18n/security.json", ".github/workflows/README.md",
      "k8s/diagram.png", "docs/.github/workflows/ci.yml", "sub/.gitlab-ci.yml", "src/app.py", "tsconfig.json",
    ],
  };

  test("W3-R9-01: every rule of sensitive_kind, and what looks like one", () => {
    const rows = Object.entries(SENSITIVE).flatMap(([kind, files]) => files.map((file) => [file, kind]));
    for (const python of new Set(["python3", STOCK_PYTHON])) {
      const body = "out([[cb.sensitive_kind(f), *cb.classify_path(f)] for f in json.loads(sys.argv[1])])";
      const found = py(body, [JSON.stringify(rows.map(([file]) => file))], { python });
      for (const [i, [file, kind]] of rows.entries()) {
        assert.equal(found[i][0], kind, `${python}: ${file}`);
        if (kind) assert.deepEqual(found[i].slice(1), [true, "sensitive_config"], `${python}: ${file}`);
        else assert.notEqual(found[i][2], "sensitive_config", `${python}: ${file}`);
      }
    }
  });

  test("W3-R9-02: what lies among tests is a test, and test_paths hide no sensitive configuration", () => {
    const rows = [
      ["tests/fixtures/package.json", null, false, "test_directory"],
      ["src/test/resources/auth.yml", null, false, "jvm_test_source_set"],
      ["src/main/resources/auth.yml", null, true, "sensitive_config"],
      ["package.json", ["package.json"], true, "sensitive_config"],
      [".github/workflows/ci.yml", [".github"], true, "sensitive_config"],
      ["src/app.py", ["src/app.py"], false, "test_paths"],
      ["vite.config.ts", null, false, "build_config"],
      ["src/data.json", null, false, "non_source"],
    ];
    const body = "out([list(cb.classify_path(f, test_paths=t)) for f, t, *_ in json.loads(sys.argv[1])])";
    assert.deepEqual(py(body, [JSON.stringify(rows)]), rows.map(([, , ...expected]) => expected));
  });

  test("F-02: what is live at the root of a repository is no test, whatever it is called", () => {
    const live = [
      ".github/workflows/deploy.test.yml", "./.github/workflows/deploy.test.yml", ".GitHub/Workflows/Deploy.test.yml",
      ".github/workflows/e2e/smoke.spec.yml", ".github/actions/test/action.yml", ".github/actions/test/index.js",
      ".gitea/workflows/test.yml", ".gitea/workflows/deploy.test.yml", ".forgejo/workflows/tests/a.yaml", ".circleci/test/config.yml",
      ".gitlab-ci.yml", "azure-pipelines.yaml", "CODEOWNERS", ".github/CODEOWNERS", ".claude/settings.test.json",
      ".claude/settings.json",
    ];
    const rest = [
      ["tests/fixtures/package.json", "test_directory"],
      ["tests/fixtures/.claude/settings.json", "test_directory"],
      ["tests/fixtures/.claude/settings.test.json", "test_directory"],
      ["web/.claude/settings.test.json", "test_name"],
      ["src/test/resources/auth.yml", "jvm_test_source_set"],
      ["tests/fixtures/.github/workflows/deploy.yml", "non_source"],
      [".github/workflows/README.md", "non_source"],
      [".github/workflows/tests/README.md", "non_source"],
    ];
    const rows = [...live.map((file) => [file, true, "sensitive_config"]), ...rest.map(([file, why]) => [file, false, why])];
    const body = "out([[f, *cb.classify_path(f, test_paths=['.github', '.claude/settings.test.json'])] for f in json.loads(sys.argv[1])])";
    for (const python of new Set(["python3", STOCK_PYTHON])) {
      assert.deepEqual(py(body, [JSON.stringify(rows.map(([file]) => file))], { python }), rows, python);
    }

    // So a T1 slice does not cover a workflow that is named like a test.
    const repo = slicedRepo("T1-trivial", { ".github/workflows/deploy.test.yml": "on: push\n" });
    const refused = repo.preflight("review");
    assertGuard(refused, "tier_routing", "implement");
    assert.match(refused.cb.reason, /by sensitive_config:ci:\.github\/workflows\/deploy\.test\.yml/);
    assert.equal(repo.cb(["gate"]).status, 75);
    assert.equal(slicedRepo("T1-trivial", { "tests/fixtures/package.json": "{}\n" }).preflight("review").code, 0);
  });

  test("W3-R9-03: a T3 slice that may change an auth surface begins with the architect", () => {
    const repo = new Repo();
    repo.slice("s-1", "T3-cross-file", { allowed_paths: ["src/auth/**", "docs/auth/**", "tests/auth/**"] });
    const early = repo.preflight("implement");
    assertGuard(early, "architect_routing", "architect");
    assert.match(early.cb.reason, /surface:auth:src\/auth/);
    assert.deepEqual(early.cb.routing.arch_required, ["surface:auth:src/auth"], "documents and tests are no surface");
    assert.equal(repo.run("architect").code, 0);
    assert.equal(repo.preflight("implement").code, 0);
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.state().slices["s-1"].arch_routed, "architect");

    // A design from before the first touch counts here as it does for T4. A narrower contract takes nothing back.
    const before = new Repo();
    before.slice("s-1", "T3-cross-file", { allowed_paths: ["src/auth/**"] });
    write(path.join(before.git, "collab/telemetry/runs.jsonl"), `${JSON.stringify({ role: "architect", status: "ok", slice_id: "s-1", branch: "" })}\n`);
    assert.equal(before.preflight("implement").code, 0);
    const narrowed = new Repo();
    narrowed.slice("s-1", "T3-cross-file", { allowed_paths: ["k8s/**"] });
    assertGuard(narrowed.preflight("implement"), "architect_routing", "architect");
    narrowed.slice("s-1", "T3-cross-file", { allowed_paths: ["src/**"] });
    assertGuard(narrowed.preflight("implement"), "architect_routing", "architect");

    // What has changed before the first implement run says as much as the contract does.
    const changed = slicedRepo("T3-cross-file", { "src/session/AuthService.ts": "1\n", "src/app.py": "x = 1\n" });
    const asked = changed.preflight("implement");
    assertGuard(asked, "architect_routing", "architect");
    assert.match(asked.cb.reason, /surface:auth:src\/session\/AuthService\.ts/);
    assert.equal(asked.cb.routing.arch_required, undefined, "evidence of a change is never stored");
  });

  test("W3-R9-04: requires_architect asks for a design at every tier, and has to be a boolean", () => {
    const repo = slicedRepo("T1-trivial", undefined, { requires_architect: true });
    for (const role of ["implement", "review"]) assertGuard(repo.preflight(role), "architect_routing", "architect");
    assert.equal(repo.cb(["gate"]).status, 75);
    assert.equal(repo.run("architect").code, 0);
    assert.equal(repo.preflight("review").code, 0);
    assert.equal(repo.cb(["gate"]).status, 0);

    for (const [value, code] of [[true, 0], [false, 0], ["yes", 64], [1, 64], [null, 64]]) {
      const file = repo.slice("s-2", "T1-trivial", { requires_architect: value });
      const r = spawnSync(STOCK_PYTHON, [...PY_FLAGS, SLICE_CHECK, "validate", file], { encoding: "utf8" });
      assert.equal(r.status, code, `${JSON.stringify(value)}: ${r.stderr}`);
      if (code) assert.match(r.stderr, /requires_architect must be a boolean/);
    }
  });

  test("W3-R9-05: a plain T3 slice is implemented without a design, and slice-init says when its paths tell nothing", () => {
    const init = (repo, ...args) => repo.cb(["slice-init", "--id", "s-1", "--tier", "T3-cross-file", "--gate", "unit=true", "--force", ...args]);
    const repo = new Repo();
    const wide = init(repo, "--allowed", "**");
    assert.equal(wide.status, 0, wide.stderr);
    assert.equal(
      wide.stderr,
      "WARNING: allowed_paths names no surface, so architect evidence cannot be read from it; pass --requires-architect or narrow the paths\n",
    );
    repo.commit({ "src/app.py": "x = 1\n" });
    assert.equal(repo.preflight("implement").code, 0);

    const file = path.join(repo.git, "collab/slices/s-1.json");
    assert.equal(init(repo, "--allowed", "src/**").stderr, "");
    assert.equal("requires_architect" in readJson(file), false);
    assert.equal(init(repo, "--allowed", "**", "--requires-architect").stderr, "");
    assert.equal(readJson(file).requires_architect, true);
    assertGuard(repo.preflight("implement"), "architect_routing", "architect");
  });

  test("W3-R9-06: a change that outgrows its implement run needs another one", () => {
    const repo = slicedRepo("T2-localized");
    assert.equal(repo.implement().code, 0);
    assert.deepEqual(repo.state().implemented, { head: git(repo.work, "rev-parse", "HEAD"), files: { "src/app.py": 2 } });
    assert.equal(repo.test(...PASS).status, 0);
    repo.edit({ "src/n1.py": "1\n", "src/n2.py": "2\n" });
    assert.equal(repo.preflight("review").code, 0, "two new files are a detail");
    assert.equal(repo.cb(["gate"]).status, 0);

    repo.edit({ "src/n3.py": "3\n" });
    const grown = repo.preflight("review");
    assertGuard(grown, "tier_routing", "implement");
    assert.match(grown.cb.reason, /outgrown its implement run, 3 new production files/);
    const held = repo.cb(["gate"]);
    assert.equal(held.status, 75);
    assert.match(held.stdout, /^HOLD: T2\/T3\/T4 slice without an implement run$/m);

    for (const n of [1, 2, 3]) fs.rmSync(path.join(repo.work, `src/n${n}.py`));
    assert.equal(repo.preflight("review").code, 0);
    repo.edit({ ".github/workflows/ci.yml": "on: push\n" });
    const workflow = repo.preflight("review");
    assertGuard(workflow, "tier_routing", "implement");
    assert.match(workflow.cb.reason, /new sensitive_config file \.github\/workflows\/ci\.yml/);

    // The user may let it go, and the next implement run answers for it as well.
    const waived = slicedRepo("T2-localized");
    assert.equal(waived.implement().code, 0);
    assert.equal(waived.test(...PASS).status, 0);
    waived.edit({ "src/app.py": `${"y = 1\n".repeat(250)}` });
    assert.match(waived.preflight("review").cb.reason, /more changed lines/);
    assert.equal(waived.override("read it myself", { slice: "s-1" }).status, 0);
    assert.equal(waived.state().implemented, null);
    assert.equal(waived.preflight("review").code, 0);
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.preflight("review").code, 0);
  });

  test("RELOCK-BASELINE-DOUBLE-COUNT: lines that an implement run writes anew count once in what it stands for", () => {
    const repo = new Repo();
    repo.slice("s-1", "T2-localized", { routed: false });
    /** An implement run that leaves src/new.py like this. It is still uncommitted when the run is recorded. */
    const built = (text) => {
      const run = repo.preflight("implement");
      assert.equal(run.code, 0, run.stderr);
      repo.edit({ "src/new.py": text });
      assert.equal(repo.record(run).code, 0, run.stderr);
      assert.deepEqual(repo.state().implemented.files, { "src/new.py": 300 });
      repo.commit({});
      assert.equal(repo.test(...PASS).status, 0);
    };
    built("a = 1\n".repeat(300));
    built("b = 1\n".repeat(300));

    repo.edit({ "src/new.py": "b = 1\n".repeat(300) + "c = 1\n".repeat(200) });
    const small = repo.preflight("review");
    assert.equal(small.code, 0, small.stderr);
    const shipped = repo.cb(["gate"]);
    assert.equal(shipped.status, 0, shipped.stdout + shipped.stderr);

    // One more is too much, committed or not.
    repo.edit({ "src/new.py": "b = 1\n".repeat(300) + "c = 1\n".repeat(201) });
    for (const isCommitted of [false, true]) {
      if (isCommitted) repo.commit({});
      const grown = repo.preflight("review");
      assertGuard(grown, "tier_routing", "implement");
      assert.match(grown.cb.reason, /outgrown its implement run, 201 more changed lines/);
      const held = repo.cb(["gate"]);
      assert.equal(held.status, 75, held.stdout + held.stderr);
      assert.match(held.stdout, /rule=tier_routing required_action=implement slice=s-1 /);
    }
  });
});

describe("Wave 3 R10 — a T2 slice is routed, and a change has a lowest tier of its own", () => {
  test("W3-R10-01: production code of a T2 slice waits for its implement run", () => {
    const repo = slicedRepo("T2-localized", undefined, { routed: false });
    const refused = repo.preflight("review");
    assertGuard(refused, "tier_routing", "implement");
    assert.deepEqual(refused.cb.routing, { slice_id: "s-1", tier: "T2-localized", routed: null });
    const held = repo.cb(["gate"]);
    assert.equal(held.status, 75);
    assert.equal(held.stdout.split("\n")[0], "HOLD: T2/T3/T4 slice without an implement run");
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.preflight("review").code, 0);
    assert.equal(repo.cb(["gate"]).status, 0);

    assert.equal(slicedRepo("T2-localized", { "docs/a.md": "a\n" }, { routed: false }).preflight("review").code, 0);
  });

  test("W3-R10-03: a T1 slice does not cover a change that is none of T1, for as long as it is none", () => {
    const repo = slicedRepo("T1-trivial", { "src/app.py": "x = 1\n", "src/b.py": "b = 1\n" });
    const refused = repo.preflight("review");
    assertGuard(refused, "tier_routing", "implement");
    assert.deepEqual(refused.cb.routing, { slice_id: "s-1", tier: "T1-trivial", routed: null, effective_tier: "T2-localized" });
    assert.match(refused.stderr, /tier=T1-trivial effective_tier=T2-localized$/m);
    assert.match(refused.cb.reason, /counts as T2-localized by 2 production files/);
    assert.equal(repo.cb(["gate"]).status, 75);
    assert.doesNotMatch(JSON.stringify(repo.state() ?? {}), /effective_tier|T2-localized/, "it is asked of the change each time");

    git(repo.work, "rm", "-q", "src/b.py");
    git(repo.work, "commit", "-qm", "take it back");
    assert.equal(repo.preflight("review").code, 0);
    assert.equal(repo.cb(["gate"]).status, 0);

    // Only whoever names the slice waives what no contract asks for.
    const waived = slicedRepo("T1-trivial", { "src/app.py": "x = 1\n", "src/b.py": "b = 1\n" });
    assert.equal(waived.override("two one-line files").status, 1);
    assert.equal(waived.override("two one-line files", { slice: "s-1" }).status, 0);
    assert.equal(waived.preflight("review").code, 0);

    // Nobody ships a T1 change that cannot be told, but it may be reviewed.
    const unknown = slicedRepo("T1-trivial");
    git(unknown.work, "branch", "-m", "main", "develop");
    assert.equal(unknown.preflight("review").code, 0);
    const held = unknown.cb(["gate"]);
    assert.equal(held.status, 75);
    assert.match(held.stdout, /^HOLD: cannot determine the base of this change; pass -M <base>\n/);
    assert.equal(unknown.cb(["gate", "--base", "develop"]).status, 0);
  });

  test("W3-R10-05: a T2 slice that was closed without an implement run stays closed until its contract changes", () => {
    const repo = slicedRepo("T2-localized");
    assert.equal(repo.review([], { receipt: approving(repo) }).code, 0);
    const state = repo.state();
    assert.equal(state.slices["s-1"].closed, true);
    // As a version left it that asked no T2 slice for one.
    state.slices["s-1"].routed = null;
    delete state.continuation;
    delete state.implemented;
    write(repo.scopeFile(), JSON.stringify(state));
    fs.rmSync(path.join(repo.git, "collab/telemetry/runs.jsonl"));
    assert.equal(repo.preflight("review").code, 0);
    assert.equal(repo.cb(["gate"]).status, 0);
    assert.equal(repo.state().slices["s-1"].closed, true);

    repo.slice("s-1", "T2-localized", { routed: false, allowed_paths: ["src/**"] });
    assertGuard(repo.preflight("review"), "tier_routing", "implement");
    assert.equal(repo.cb(["gate"]).status, 75);
    assert.equal(repo.state().slices["s-1"].closed, false);
  });

  /** An approved review of all that the branch has so far closes s-1. Nothing of it is merged. */
  const close = (repo) => {
    assert.equal(repo.review([], { receipt: approving(repo) }).code, 0);
    assert.equal(repo.state().slices["s-1"].closed, true);
    return repo;
  };
  const assertFree = (repo, what) => {
    const allowed = repo.preflight("review");
    assert.equal(allowed.code, 0, `${what}: ${allowed.stderr}`);
    const { status, stdout } = repo.cb(["gate"]);
    assert.equal(status, 0, `${what}: ${stdout}`);
  };
  /** Neither a review nor the gate lets the branch go, whether they are told of the slice or not. */
  const assertHeld = (repo, rule, action, reason) => {
    for (const opts of [{}, { slice: "s-1" }]) {
      const refused = repo.preflight("review", opts);
      assertGuard(refused, rule, action);
      assert.equal(refused.cb.routing.slice_id, "s-1");
      assert.match(refused.cb.reason, reason);
    }
    for (const args of [[], ["--slice", "s-1"]]) {
      const held = repo.cb(["gate", ...args]);
      assert.equal(held.status, 75, held.stdout + held.stderr);
      assert.match(held.stdout, new RegExp(`rule=${rule} required_action=${action} slice=s-1 `));
    }
    assert.equal(repo.state().slices["s-1"].closed, true, "to ask about it opens nothing");
  };

  test("W3-R10-07: a T1 slice that a review has closed does not cover what the change grows to after it", () => {
    const rows = [
      [{ "src/b.py": "b = 1\n" }, "tier_routing", "implement", "T2-localized", /counts as T2-localized by 2 production files/],
      [{ "src/app.py": "y = 1\n".repeat(20) }, "tier_routing", "implement", "T2-localized", /counts as T2-localized by 21 changed lines/],
      [{ ".github/workflows/ci.yml": "on: push\n" }, "tier_routing", "implement", "T3-cross-file", /by sensitive_config:ci:\.github\/workflows\/ci\.yml/],
      [{ "k8s/deploy.yaml": "kind: Deployment\n" }, "architect_routing", "architect", "T3-cross-file", /by sensitive_config:infra:k8s\/deploy\.yaml/],
    ];
    for (const [files, rule, action, effective_tier, reason] of rows) {
      const what = Object.keys(files)[0];
      const repo = close(slicedRepo("T1-trivial"));
      repo.commit({ "src/app.py": "x = 2\n" });
      assertFree(repo, `${what}: still T1`);
      repo.commit(files);
      assertHeld(repo, rule, action, reason);
      assert.deepEqual(repo.preflight("review").cb.routing, { slice_id: "s-1", tier: "T1-trivial", routed: null, effective_tier });

      // The runs that the message asks for name no slice, and count for this one all the same.
      if (action === "architect") {
        assert.equal(repo.run("architect").code, 0);
        assertHeld(repo, "tier_routing", "implement", reason);
      }
      assert.equal(repo.implement().code, 0);
      assert.equal(repo.state().slices["s-1"].routed, "implement", what);
      assertFree(repo, `${what}: implemented`);
    }

    // An open slice of the branch comes before the closed one.
    const next = close(slicedRepo("T1-trivial"));
    next.commit({ "src/b.py": "b = 1\n" });
    next.slice("s-2", "T2-localized");
    assertFree(next, "s-2 has had its implement run");
    assert.equal(next.state().current_slice, "s-2");
  });

  test("W3-R10-08: a change that outgrows its implement run after the review needs another one as well", () => {
    const THREE = { "src/n1.py": "1\n", "src/n2.py": "2\n", "src/n3.py": "3\n" };
    const rows = [
      ["T2-localized", THREE, /outgrown its implement run, 3 new production files/],
      ["T2-localized", { "src/app.py": "y = 1\n".repeat(250) }, /outgrown its implement run, 249 more changed lines/],
      ["T3-cross-file", THREE, /outgrown its implement run, 3 new production files/],
      [
        "T3-cross-file", { ".github/workflows/ci.yml": "on: push\n" },
        /outgrown its implement run, new sensitive_config file \.github\/workflows\/ci\.yml/,
      ],
    ];
    for (const [tier, files, reason] of rows) {
      const what = `${tier}: ${Object.keys(files)[0]}`;
      const repo = slicedRepo(tier, undefined, { routed: false });
      assert.equal(repo.implement().code, 0);
      close(repo);
      repo.edit({ "src/small.py": "1\n" });
      assertFree(repo, `${what}: one new file is a detail`);
      fs.rmSync(path.join(repo.work, "src/small.py"));
      repo.commit(files);
      assertHeld(repo, "tier_routing", "implement", reason);

      assert.equal(repo.implement().code, 0);
      assertFree(repo, `${what}: implemented again`);
    }
  });

  test("F5: a change that asks for a design is not implemented without one, whatever tier its contract names", () => {
    const slices = {
      "an open T1": ["T1-trivial", () => slicedRepo("T1-trivial")],
      "an open T2": ["T2-localized", () => slicedRepo("T2-localized", undefined, { routed: false })],
      "a closed T1": ["T1-trivial", () => close(slicedRepo("T1-trivial"))],
    };
    const DESIGNED = {
      "k8s/deploy.yaml": ["infra", "kind: Deployment\n"],
      "hooks.json": ["control", "{}\n"],
      "policy/authz.rego": ["security", "package authz\n"],
    };
    for (const [name, [tier, make]] of Object.entries(slices)) {
      for (const [file, [kind, text]] of Object.entries(DESIGNED)) {
        const what = `${name}: ${file}`;
        const repo = make();
        repo.commit({ [file]: text });
        for (const role of ["implement", "review"]) {
          for (const opts of [{}, { slice: "s-1" }]) {
            const refused = repo.preflight(role, opts);
            assertGuard(refused, "architect_routing", "architect");
            assert.deepEqual(refused.cb.routing, { slice_id: "s-1", tier, routed: null, effective_tier: "T3-cross-file" }, `${what}, ${role}`);
            assert.ok(refused.cb.reason.includes(`which sensitive_config:${kind}:${file} asks for`), `${what}, ${role}: ${refused.cb.reason}`);
          }
        }
        assert.doesNotMatch(JSON.stringify(repo.state()), /effective_tier|T3-cross-file/, `${what}: it is asked of the change each time`);

        assert.equal(repo.run("architect").code, 0, what);
        assert.equal(repo.implement().code, 0, what);
        assert.equal(repo.preflight("review").code, 0, what);
      }
    }

    // What raises the tier alone, and a surface in a change below T3, ask for the implement run itself.
    for (const file of [".github/workflows/ci.yml", "src/auth/token.py"]) {
      const repo = slicedRepo("T1-trivial", { "src/app.py": "x = 1\n", [file]: "1\n" });
      const allowed = repo.preflight("implement");
      assert.equal(allowed.code, 0, `${file}: ${allowed.stderr}`);
      assert.deepEqual(readJson(allowed.ticket).routing, { slice_id: "s-1", tier: "T1-trivial", routed: null }, file);
    }

    // Of a change that nobody can tell, nobody knows that it needs a design.
    for (const tier of ["T1-trivial", "T2-localized"]) {
      const repo = slicedRepo(tier, { "src/app.py": "x = 1\n", "k8s/deploy.yaml": "kind: Deployment\n" }, { routed: false });
      git(repo.work, "branch", "-m", "main", "develop");
      const allowed = repo.preflight("implement");
      assert.equal(allowed.code, 0, `${tier}: ${allowed.stderr}`);
      assert.deepEqual(readJson(allowed.ticket).routing, { slice_id: "s-1", tier, routed: null }, tier);
    }
  });
});

describe("Wave 3 R11, R12 and R14 — runs that were cut short, red tests, and what a reviewer has read", () => {
  test("W3-R11-01: an implement run that was cut short is continued, and counts once it has finished", () => {
    const repo = slicedRepo("T2-localized", undefined, { routed: false });
    const one = repo.implement({ status: "timeout", cost: 0 });
    assert.equal(one.code, 0, one.stderr);
    const next = (n, status, sid) =>
      `IMPLEMENT_CONTINUES ${n}/3 status=${status}: resume with claude-run.sh implement -r ${sid}, or start a fresh implement run\n`;
    assert.equal(one.stderr, next(1, "timeout", one.sid));
    const { ts, ...cut } = repo.state().continuation;
    assert.match(ts, /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/);
    assert.deepEqual(cut, { count: 1, session_id: one.sid, status: "timeout" });
    assert.deepEqual(repo.state().implement, { pending: null, fix_ok: false, stalls: 0 });

    const again = repo.implement({ resume: one.sid, status: "error_max_budget_usd" });
    assert.equal(again.code, 0, "nothing was built yet that somebody could verify");
    assert.equal(again.stderr, next(2, "error_max_budget_usd", one.sid));
    assert.equal(repo.state().slices["s-1"].routed, null);
    assertGuard(repo.preflight("review"), "tier_routing", "implement");

    const done = repo.implement({ resume: one.sid });
    assert.equal(done.code, 0, done.stderr);
    assert.equal(repo.state().slices["s-1"].routed, "implement");
    assert.equal(repo.state().continuation, null);
    assert.deepEqual(repo.state().implement, { pending: "build", fix_ok: false, stalls: 0 });
  });

  test("W3-R11-02: the third run in a row that was cut short goes to the architect", () => {
    const repo = new Repo();
    const cut = (status = "timeout") => repo.implement({ status });
    assert.deepEqual([cut(), cut("error_max_budget_usd")].map((r) => r.code), [0, 0]);
    const third = cut();
    assert.deepEqual([third.code, third.cb.rule, third.cb.required_action, third.cb.tripped], [76, "implement_runaway", "architect", true]);
    assert.match(third.cb.reason, /3 continuations in a row/);
    assert.equal(repo.preflight("implement").code, 76);
    assert.equal(repo.run("architect").code, 0);
    assert.deepEqual([repo.state().breaker, repo.state().continuation], [null, null]);
    assert.equal(cut().code, 0);

    // One that finishes in between begins the count anew, and one that fails otherwise ends it as a stall.
    const mended = new Repo();
    for (let i = 0; i < 2; i++) assert.equal(mended.implement({ status: "timeout" }).code, 0);
    assert.equal(mended.implement().code, 0);
    assert.equal(mended.test(...PASS).status, 0);
    assert.equal(mended.implement({ status: "timeout" }).code, 0);
    assert.equal(mended.state().continuation.count, 1);
    assert.equal(mended.implement({ status: "breaker_refused", cost: 0 }).code, 0);
    assert.equal(mended.state().continuation.count, 1, "that one never got to work");
    assert.equal(mended.implement({ status: "api_error" }).code, 0);
    assert.deepEqual([mended.state().continuation, mended.state().implement.stalls], [null, 1]);

    // To leave the slice is something else, however the run has ended.
    const left = new Repo();
    assert.equal(left.implement({ status: "timeout" }).code, 0);
    assert.equal(left.implement({ status: "timeout", scopeViolated: true }).cb.rule, "scope_violation");
    assert.equal(left.state().continuation, null);

    for (const broken of [{ continuation: { count: "1" } }, { continuation: [] }, { implemented: { head: 1, files: {} } }, { implemented: { head: "", files: { a: "1" } } }]) {
      write(left.scopeFile(), JSON.stringify({ ...left.state(), breaker: null, ...broken }));
      assert.equal(left.preflight("review").cb.rule, "state_corrupt", JSON.stringify(broken));
      write(left.scopeFile("branch:feat/sample"), JSON.stringify({ ...left.state(), continuation: null, implemented: null }));
    }
  });

  test("W3-R12-03: `test --` counts a red as a hook does, unless an implement run waits for it", () => {
    const repo = new Repo();
    assert.equal(repo.test(...RED).status, 3);
    assert.deepEqual([repo.state().tests.last, repo.state().tests.reds, repo.state().breaker], ["red", 0, null], "the first one is free");
    assert.equal(repo.test(...RED).status, 3);
    assert.equal(repo.state().breaker, null, "nothing has changed since");

    repo.edit({ "src/app.py": "a\n" });
    const directed = repo.test(...RED);
    assert.equal(directed.status, 3);
    assert.match(directed.stderr, /^CIRCUIT_BREAKER_DIRECTIVE .*rule=neon_test_stall required_action=implement /m);
    assert.deepEqual([repo.state().tests.reds, repo.state().breaker.level], [1, "directive"]);
    assert.match(repo.cb(["gate"]).stdout, /^HOLD: circuit breaker directive is unresolved\n/);

    // Whatever was killed or never began says nothing about the code.
    repo.edit({ "src/app.py": "b\n" });
    for (const code of [124, 126, 127, 130, 137, 143]) assert.equal(repo.test("sh", "-c", `exit ${code}`).status, code);
    assert.equal(repo.state().tests.reds, 1);
    assert.equal(repo.test(...RED).status, 3);
    assert.deepEqual([repo.state().tests.reds, repo.state().breaker.level], [2, "block"]);
    assert.deepEqual(repo.events("trip").map((e) => [e.rule, e.actor]), [["neon_test_stall", "cli:test"], ["neon_test_stall", "cli:test"]]);

    const built = new Repo();
    assert.equal(built.implement().code, 0);
    for (const change of ["a", "b", "c"]) {
      built.edit({ "src/app.py": `${change}\n` });
      assert.equal(built.test(...RED).status, 3);
    }
    assert.deepEqual([built.state().tests.reds, built.state().tests.fp, built.state().breaker], [0, null, null]);
    assert.equal(built.implement().code, 0);
    assert.equal(built.state().implement.stalls, 1, "three reds behind one run are one stall");
  });

  test("a review that does not name a changed file is counted all the same, with a warning", () => {
    const raw = (reviewed_files) => JSON.stringify({ structured_output: { verdict: "approved", findings: [], reviewed_files } });
    const files = { "src/app.py": "x = 1\n", "src/b.py": "1\n", "docs/a.md": "a\n" };
    const repo = slicedRepo("T2-localized", files);
    const partial = repo.review([], { raw: raw(["./src/b.py:3"]), receipt: approving(repo) });
    assert.equal(partial.code, 0);
    assert.match(partial.stderr, /^REVIEW_COVERAGE: 1 changed production file\(s\) not listed$/m);
    assert.deepEqual(repo.state().review_log.at(-1).missing_reviewed_files, ["src/app.py"]);
    assert.equal(repo.state().slices["s-1"].closed, true, "it holds nothing back");

    for (const all of [[`${repo.work}/src/app.py`, "src/b.py"], undefined]) {
      const run = repo.review([], { raw: raw(all), receipt: approving(repo) });
      assert.doesNotMatch(run.stderr, /REVIEW_COVERAGE/);
      assert.equal("missing_reviewed_files" in repo.state().review_log.at(-1), false);
    }
  });

  test("open minor and suspected findings hold what was approved, behind open findings", () => {
    const cases = [
      [{ minor_undisposed: 1 }, "HOLD: minor_undisposed"],
      [{ minor_undisposed: null }, "HOLD: minor_undisposed"],
      [{ open_suspected: 2 }, "HOLD: suspected_open"],
      [{ open_suspected: null }, "HOLD: suspected_open"],
      [{ minor_undisposed: 1, open_suspected: 1 }, "HOLD: minor_undisposed"],
    ];
    for (const [change, word] of cases) {
      const repo = slicedRepo("T2-localized");
      const run = repo.review([], { receipt: approving(repo, change) });
      assert.deepEqual(approve(repo, run.receipt), [75, word], JSON.stringify(change));
    }
    const repo = slicedRepo("T2-localized");
    assert.equal(repo.review([finding("B1")], { receipt: approving(repo) }).code, 0);
    repo.commit({ "src/app.py": "x = 2\n" });
    const run = repo.review([], { receipt: approving(repo, { minor_undisposed: 1 }) });
    assert.deepEqual(approve(repo, run.receipt), [75, "HOLD: open_findings"]);
  });
});
