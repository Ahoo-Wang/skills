import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import {
  PLUGIN, CB, STOCK_PYTHON, PY_FLAGS, TMP, STATE_DIR, ENV, SYNTHETIC, git, mode, readJson, readLines, write, cb, py,
  finding, blockers, minor, fixed, Repo, PASS, RED, assertGuard, slicedRepo,
} from "./lib/claude-swarm-breaker-helpers.mjs";

describe("circuit breaker: incident traces", () => {
  test("R1-R4: a review loop that does not converge trips in round 3, refuses round 4, and implement closes it", () => {
    const repo = new Repo();
    const first = blockers(8);
    const r1 = repo.review(first);
    assert.equal(r1.code, 0, r1.stderr);

    // R1: 8 -> 7, with what is new being minor, is progress; 4 in round 3 is still no convergence.
    const r2 = repo.run("rereview", { resume: r1.sid, subject: "tree-2", findings: [...first.slice(0, 7), minor("B9", "src/mB1.py")] });
    assert.equal(r2.code, 0, r2.stderr);
    const r3 = repo.run("rereview", { resume: r1.sid, subject: "tree-3", findings: first.slice(0, 4) });
    assert.equal(r3.code, 76);
    assert.equal(r3.after.status, "ok", "the run itself succeeded, and its receipt has to say so");
    assert.deepEqual(
      { ...r3.cb, reason: undefined, breaker_file: path.basename(r3.cb.breaker_file) },
      {
        phase: "record", synthetic: false, state: "OPEN", tripped: true, rule: "round3_non_convergence", required_action: "implement",
        round: 3, cycle_id: 1, reason: undefined, scope_key: "branch:feat/sample", breaker_file: path.basename(repo.scopeFile()), routing: null,
        ledger_open: 8, // four are open, and nobody has said what became of the others
      },
    );
    assert.match(r3.stderr, /^CIRCUIT_BREAKER_OPEN scope=branch:feat\/sample rule=round3_non_convergence required_action=implement round=3 open_blocking=4/);
    const { breaker } = repo.state();
    assert.equal(breaker.level, "block");
    assert.equal(breaker.open_blocking, 4);
    assert.equal(breaker.receipt, r3.receipt);

    // R3: the fourth round is refused before it costs anything.
    const r4 = repo.preflight("rereview", { resume: r1.sid });
    assert.equal(r4.code, 76);
    const refused = readJson(r4.receipt);
    assert.equal(refused.status, "breaker_refused");
    assert.equal(refused.session_cost_usd, 0);
    assert.equal(refused.verdict, null);
    assert.equal(refused.circuit_breaker.phase, "preflight");
    assert.equal(refused.circuit_breaker.rule, "round3_non_convergence");
    assert.ok(!fs.existsSync(r4.ticket));

    // R4: implement, then an approved review.
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.state().breaker, null);
    const approved = repo.review([]);
    assert.equal(approved.code, 0, approved.stderr);
    assert.equal(approved.cb.state, "CLOSED");
    assert.equal(repo.state().breaker, null);
    assert.deepEqual(repo.events().map((e) => e.event), ["trip", "refuse", "clear"]);
  });

  test("R2: 8 -> 7 with a new blocker in a file that was blocked before trips in round 2", () => {
    const repo = new Repo();
    const first = blockers(8);
    const r1 = repo.review(first);
    const r2 = repo.run("rereview", { resume: r1.sid, subject: "tree-2", findings: [...first.slice(0, 6), finding("N1", "src/mB1.py")] });
    assert.equal(r2.code, 76);
    assert.equal(r2.cb.rule, "round2_same_file");
    assert.equal(r2.cb.required_action, "implement");
  });
});

describe("circuit breaker: review rounds", () => {
  test("1: halving the blockers is progress, even with a new medium one in the same file; a new high trips new_severe_blocker", () => {
    for (const [before, now] of [[3, 1], [4, 2], [5, 2]]) {
      const repo = new Repo();
      const first = blockers(before);
      const r1 = repo.review(first);
      const findings = [...first.slice(0, now - 1), finding("N1", "src/mB1.py", { severity: "medium" })];
      const r2 = repo.run("rereview", { resume: r1.sid, subject: "tree-2", findings });
      assert.equal(r2.code, 0, `${before} -> ${now}: ${r2.stderr}`);
    }
    const repo = new Repo();
    const first = blockers(5);
    const r1 = repo.review(first);
    const r2 = repo.run("rereview", { resume: r1.sid, subject: "tree-2", findings: [...first.slice(0, 1), finding("N1", "src/mB1.py", { severity: "high" })] });
    assert.equal(r2.code, 76);
    assert.equal(r2.cb.rule, "new_severe_blocker");
    assert.equal(r2.cb.required_action, "implement");
  });

  test("2: as many blockers as before is no progress, whatever files they are in", () => {
    const repo = new Repo();
    repo.review(blockers(2));
    const r2 = repo.review(blockers(2, "C"));
    assert.equal(r2.code, 76);
    assert.equal(r2.cb.rule, "round2_no_progress");
  });

  test("3: escalate_architecture goes to the architect at once", () => {
    const repo = new Repo();
    const r1 = repo.review(blockers(1), { verdict: "escalate_architecture" });
    assert.equal(r1.code, 76);
    assert.equal(r1.cb.rule, "escalate_architecture");
    assert.equal(r1.cb.required_action, "architect");
    assert.equal(repo.preflight("implement").code, 76);
    assert.equal(repo.preflight("review").code, 76);
    assert.equal(repo.run("architect").code, 0);
    assert.equal(repo.state().breaker, null);
    assert.deepEqual(repo.state().implement, { pending: null, fix_ok: false, stalls: 0 });
  });

  test("4: reviews without a schema approve nothing, so the third one trips", () => {
    const repo = new Repo();
    assert.equal(repo.run("review").code, 0);
    assert.equal(repo.state().rounds[0].reviews[Object.keys(repo.state().rounds[0].reviews)[0]].verdict, null);
    assert.equal(repo.run("review").code, 0);
    assert.equal(repo.run("review").cb.rule, "round3_non_convergence");
  });

  test("5: two reviewers of one tree are one round, and one approval does not outvote the other", () => {
    for (const order of [["approve", "block"], ["block", "approve"]]) {
      const repo = new Repo();
      const runs = { approve: repo.preflight("review"), block: repo.preflight("review") };
      const findings = { approve: [], block: blockers(2) };
      for (const who of order) assert.equal(repo.record(runs[who], { findings: findings[who], subject: "tree-1" }).code, 0);
      assert.equal(repo.state().rounds.length, 1);
      assert.equal(Object.keys(repo.state().rounds[0].reviews).length, 2);
      // Had the round converged, the next subject would begin a new cycle.
      repo.review(blockers(1), { subject: "tree-2" });
      assert.equal(repo.state().rounds.length, 2, order.join());
      assert.equal(repo.state().cycle_id, 1);
    }
  });

  test("5b: after a converged round the next subject begins a new cycle", () => {
    const repo = new Repo();
    repo.review(blockers(3));
    repo.settle();
    repo.review(blockers(3));
    assert.equal(repo.state().cycle_id, 2);
    assert.equal(repo.state().rounds.length, 1);
  });

  test("6: every state of a dirty tree is a round of its own", () => {
    const repo = new Repo();
    assert.equal(repo.review(blockers(6), { subject: "tree+fp1" }).code, 0);
    assert.equal(repo.review(blockers(3), { subject: "tree+fp2" }).code, 0);
    assert.equal(repo.review(blockers(2), { subject: "tree+fp3" }).cb.rule, "round3_non_convergence");
    assert.deepEqual(repo.state().rounds.map((r) => r.subject), ["tree+fp1", "tree+fp2", "tree+fp3"]);
  });

  test("a failed review is not a round, and findings are stored as plain relative paths", () => {
    const repo = new Repo();
    for (const status of ["timeout", "api_error", "no_structured_output"]) {
      const r = repo.run("review", { status });
      assert.equal(r.code, 0, "claude-run.sh exits with 1 for the status itself");
      assert.equal(r.cb.state, "CLOSED");
    }
    assert.deepEqual(repo.state().rounds, []);
    const findings = [
      finding("A", `${repo.work}/src/a.py:12`),
      finding("B", "./src/b.py"),
      finding("C", "src/c.py", { status: "fixed" }),
      minor("D", "src/d.py"),
    ];
    const r = repo.review(findings);
    const review = repo.state().rounds[0].reviews[r.sid];
    assert.deepEqual(review.blockers, [{ id: "A", file: "src/a.py" }, { id: "B", file: "src/b.py" }]);
    assert.equal(review.findings_total, 4);
  });

  test("the outcome of a run that another run has overtaken is stale", () => {
    const repo = new Repo();
    const slow = repo.preflight("review");
    assert.equal(repo.implement().code, 0);
    repo.record(slow, { findings: blockers(2) });
    assert.equal(slow.code, 0);
    assert.match(slow.cb.reason, /not counted/);
    assert.deepEqual(repo.state().rounds, []);
    assert.equal(repo.events("stale").length, 1);

    // Not counted, but a scope that is blocked by now still says so.
    assert.equal(repo.test(...PASS).status, 0);
    const slower = repo.preflight("review");
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.cb(["arm", "--scope", "branch:feat/sample", "--action", "implement", "--reason", "by hand"]).status, 0);
    assert.equal(repo.record(slower, { findings: [] }).code, 76);
    assert.equal(slower.cb.tripped, false);
    assert.equal(slower.cb.rule, "manual");
  });

  test("F-03: after an approved round, two parallel reviews of the next tree both count, in either order", () => {
    for (const verdict of [undefined, "escalate_architecture"]) {
      for (const order of [["approve", "block"], ["block", "approve"]]) {
        const repo = slicedRepo("T2-localized");
        assert.equal(repo.review([], { subject: "tree-1" }).code, 0);
        const runs = { approve: repo.preflight("review", { slice: "s-1" }), block: repo.preflight("review", { slice: "s-1" }) };
        const results = { approve: { findings: [] }, block: { findings: blockers(1), verdict } };
        const codes = order.map((who) => repo.record(runs[who], { ...results[who], subject: "tree-2" }).code);
        const what = `${verdict} ${order}`;
        const { rounds, cycle_id, slices, breaker } = repo.state();
        assert.deepEqual([cycle_id, rounds.length, Object.keys(rounds[0].reviews).length], [2, 1, 2], what);
        assert.equal(slices["s-1"].closed, false, what);
        assert.equal(breaker?.rule, verdict, what);
        assert.equal(codes.at(-1), verdict ? 76 : 0, what);
        assert.equal(repo.events("stale").length, 0, what);
      }
    }

    // What an implement or architect run has begun anew is something else, also when the tree is the same.
    for (const role of ["implement", "architect"]) {
      const repo = new Repo();
      assert.equal(repo.review([], { subject: "tree-1" }).code, 0);
      const late = repo.preflight("review");
      if (role === "architect") repo.cb(["arm", "--scope", "branch:feat/sample", "--action", "architect", "--reason", "by hand"]);
      assert.equal(repo.run(role).code, 0);
      assert.equal(repo.review([], { subject: "tree-2" }).code, 0);
      assert.equal(repo.record(late, { findings: blockers(1), subject: "tree-2" }).code, 0);
      assert.match(late.cb.reason, /not counted/, role);
      assert.equal(Object.keys(repo.state().rounds[0].reviews).length, 1, role);
    }
  });

  test("findings that name no file are not in the same one", () => {
    const repo = new Repo();
    const nowhere = (severity, ...ids) => ids.map((id) => finding(id, "", { severity }));
    assert.equal(repo.review(nowhere("high", "A", "B", "C")).code, 0);
    const r2 = repo.review(nowhere("medium", "D", "E"));
    assert.equal(r2.code, 0, r2.stderr);
    assert.equal(repo.state().rounds.length, 2);
  });
});

describe("circuit breaker: approved reviews that left something material unchecked", () => {
  const UNSOUND = /^REVIEW_UNSOUND: approved review left material surfaces unchecked; nothing settled$/m;
  const incomplete = (repo, o = {}) => {
    const r = repo.review([], { ...o, receipt: { not_checked_material: 1 } });
    assert.match(r.stderr, UNSOUND);
    return r;
  };

  test("such a review settles nothing, and the same reviewer settles it by checking the rest", () => {
    const repo = slicedRepo("T3-cross-file");
    const isClosed = () => repo.state().slices["s-1"].closed;
    const arm = () => repo.cb(["arm", "--scope", "branch:feat/sample", "--action", "implement", "--level", "directive", "--reason", "by hand"]);
    assert.equal(repo.implement().code, 0);
    assert.equal(arm().status, 0);
    const first = incomplete(repo);
    assert.equal(first.code, 0, first.stderr);
    assert.deepEqual([isClosed(), repo.state().breaker?.level], [false, "directive"]);
    assert.deepEqual(repo.state().implement, { pending: "build", fix_ok: false, stalls: 0 });
    assert.equal(repo.state().rounds[0].reviews[first.sid].not_checked_material, 1);

    const again = repo.run("rereview", { resume: first.sid, findings: [], receipt: { not_checked_material: 0 } });
    assert.equal(again.code, 0, again.stderr);
    assert.doesNotMatch(again.stderr, UNSOUND);
    assert.deepEqual([repo.state().rounds.length, isClosed(), repo.state().breaker], [1, true, null]);
    assert.equal(repo.state().implement.pending, null);

    // What is closed stays closed, until somebody has something to say against the code.
    assert.equal(incomplete(repo).code, 0);
    assert.deepEqual([repo.state().cycle_id, repo.state().rounds.length, isClosed()], [first.cb.cycle_id + 1, 1, true]);
    assert.equal(repo.review(blockers(1)).code, 0);
    assert.equal(isClosed(), false);
  });

  test("it is no word against a fix either", () => {
    const repo = new Repo();
    repo.tripRound3();
    assert.equal(repo.implement().code, 0);
    const open = repo.openFindings();
    assert.equal(incomplete(repo).code, 0);
    assert.deepEqual(repo.state().implement, { pending: "fix", fix_ok: true, stalls: 0 });
    assert.deepEqual(repo.state().fixes, { unreviewed: true, blocked: 0 });
    assert.deepEqual(repo.openFindings(), open);
    assert.equal(repo.review(blockers(1)).code, 0);
    assert.deepEqual(repo.state().implement, { pending: null, fix_ok: true, stalls: 1 });
  });

  test("W4-3: it closes no finding, whatever it says of it, and opens what it has found all the same", () => {
    const statuses = (repo) => Object.fromEntries(Object.values(repo.state().findings_ledger).map((e) => [e.id, e.status]));
    const unchecked = { receipt: { not_checked_material: 1 } };
    const repo = new Repo();
    const r1 = repo.review(blockers(2));
    assert.equal(r1.code, 0, r1.stderr);
    const before = repo.state().findings_ledger;
    assert.deepEqual(statuses(repo), { B1: "open", B2: "open" });

    // The reviewer that found both approves other code, and says with evidence and a reason that one of them is mended.
    const partial = repo.run("rereview", { resume: r1.sid, subject: "tree-2", findings: [fixed("B1")], ...unchecked });
    assert.equal(partial.code, 0, partial.stderr);
    assert.match(partial.stderr, UNSOUND);
    assert.deepEqual(repo.state().findings_ledger, before, "B1 is not closed, and B2 is not held for being left out");

    // One that asks for changes closes nothing either, but what it has found itself is open from now on.
    const adverse = repo.run("rereview", {
      resume: r1.sid, subject: "tree-3", findings: [fixed("B1"), finding("N1", "src/n1.py", { severity: "medium" })], ...unchecked,
    });
    assert.equal(adverse.code, 0, adverse.stderr);
    assert.doesNotMatch(adverse.stderr, UNSOUND);
    assert.deepEqual(statuses(repo), { B1: "open", B2: "open", N1: "open" });

    // The very same word closes the finding when nothing material was left unchecked.
    const whole = new Repo();
    const first = whole.review(blockers(1));
    const settled = whole.run("rereview", { resume: first.sid, subject: "tree-2", findings: [fixed("B1")], receipt: { not_checked_material: 0 } });
    assert.equal(settled.code, 0, settled.stderr);
    assert.deepEqual(statuses(whole), { B1: "fixed" });
  });

  test("three of them in a row trip the breaker, when each is about another tree", () => {
    const repo = new Repo();
    for (let i = 0; i < 2; i++) assert.equal(incomplete(repo).code, 0);
    const third = incomplete(repo);
    assert.deepEqual([third.code, third.cb.rule, third.cb.required_action], [76, "round3_non_convergence", "implement"]);
    assert.equal(third.cb.reason, "3 consecutive incomplete reviews with unchecked material surfaces");

    const same = new Repo();
    for (let i = 0; i < 3; i++) assert.equal(incomplete(same, { subject: "tree-1" }).code, 0);
    assert.deepEqual([same.state().rounds.length, same.state().breaker], [1, null]);

    const apart = new Repo();
    for (let i = 0; i < 2; i++) assert.equal(incomplete(apart).code, 0);
    assert.equal(apart.review(blockers(1)).code, 0);
    assert.equal(incomplete(apart).code, 0, "they are not in a row");
    assert.equal(apart.state().breaker, null);
  });

  test("what comes after it is not compared with it", () => {
    const repo = new Repo();
    assert.equal(incomplete(repo).code, 0);
    const adverse = repo.review(blockers(2));
    assert.deepEqual([adverse.code, repo.state().rounds.length, repo.state().breaker], [0, 2, null], adverse.stderr);
    const next = repo.review(blockers(2, "C"));
    assert.deepEqual([next.code, next.cb.rule, next.cb.reason], [76, "round2_no_progress", "open blockers per round: 2 -> 2"]);
  });

  test("an implement run after nothing else than such reviews builds, and fixes nothing", () => {
    const repo = new Repo();
    assert.equal(incomplete(repo).code, 0);
    assert.equal(repo.implement().code, 0);
    assert.deepEqual(repo.state().implement, { pending: "build", fix_ok: false, stalls: 0 });
    assert.equal(repo.state().fixes.unreviewed, false);

    const judged = new Repo();
    assert.equal(judged.review(blockers(1)).code, 0);
    assert.equal(incomplete(judged).code, 0);
    assert.equal(judged.implement().code, 0);
    assert.equal(judged.state().implement.pending, "fix");
  });

  test("a receipt that does not say what was left unchecked settles the round as before", () => {
    for (const receipt of [{ not_checked_material: null }, { not_checked_material: 0 }, {}]) {
      const repo = slicedRepo("T2-localized");
      const r = repo.review([], { receipt });
      assert.equal(r.code, 0, r.stderr);
      assert.doesNotMatch(r.stderr, UNSOUND);
      assert.equal(repo.state().rounds[0].reviews[r.sid].not_checked_material, receipt.not_checked_material ?? null);
      assert.equal(repo.state().slices["s-1"].closed, true, JSON.stringify(receipt));
      // A review that an earlier version has stored has no such field at all.
      const state = repo.state();
      delete state.rounds[0].reviews[r.sid].not_checked_material;
      write(repo.scopeFile(), JSON.stringify(state));
      assert.equal(repo.review(blockers(1)).code, 0);
      assert.deepEqual([repo.state().cycle_id, repo.state().rounds.length], [2, 1], JSON.stringify(receipt));
    }
  });
});

describe("circuit breaker: one trip per round", () => {
  const APPROVE = { findings: [] };
  const UNSOUND = { findings: [], receipt: { not_checked_material: 1 } };
  const ESCALATE = { findings: blockers(1, "E"), verdict: "escalate_architecture" };
  const block = (prefix = "C") => ({ findings: blockers(2, prefix) });
  const trips = (repo) => repo.events("trip").map((e) => e.rule);

  /**
   * Reviews of one new tree that were all running before the first of them came back, recorded in this order. For each:
   * its exit code, whether it tripped the breaker, and the breaker that it left.
   */
  const inFlight = (repo, results, o = {}) => {
    const runs = results.map(() => repo.preflight("review", o));
    for (const run of runs) assert.equal(run.code, 0, run.stderr);
    return runs.map((run, i) => {
      repo.record(run, { ...o, ...results[i], subject: `tree-of-${runs[0].sid}` });
      return { code: run.code, tripped: run.cb.tripped, breaker: repo.state().breaker };
    });
  };
  const codes = (outcomes) => outcomes.map(({ code, tripped }) => [code, tripped]);

  /** Round 1 has two blockers, so round 2 trips round2_no_progress as soon as it has as many. */
  const secondRound = () => {
    const repo = new Repo();
    assert.equal(repo.review(blockers(2)).code, 0);
    return repo;
  };
  /** Two fixes, of which the first one was blocked again: the next blocked review is an implement_stall. */
  const afterTwoFixes = () => {
    const repo = new Repo();
    repo.tripRound3();
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.review(blockers(2)).code, 0);
    assert.equal(repo.implement().code, 0);
    assert.deepEqual(trips(repo), ["round3_non_convergence"]);
    return repo;
  };

  test("whatever a second review of the tree says, the breaker stays the one that the first has opened", () => {
    for (const [name, second] of Object.entries({ APPROVE, UNSOUND, "the same": block(), "other blockers": block("D") })) {
      const repo = secondRound();
      const [first, next] = inFlight(repo, [block(), second]);
      assert.deepEqual(codes([first, next]), [[76, true], [76, false]], name);
      assert.deepEqual([first.breaker.rule, first.breaker.required_action], ["round2_no_progress", "implement"], name);
      assert.deepEqual(next.breaker, first.breaker, `${name}: trip_seq, receipt and all else`);
      assert.deepEqual(trips(repo), ["round2_no_progress"], name);
      assert.equal(repo.state().rounds.length, 2, name);
    }
  });

  test("what the second review has found is in the ledger, though it trips nothing", () => {
    const repo = secondRound();
    inFlight(repo, [block("C"), block("D")]);
    assert.deepEqual(repo.openFindings().map((key) => key.split("@")[0]).sort(), ["B1", "B2", "C1", "C2", "D1", "D2"]);
  });

  test("escalate_architecture overrides the breaker of its round, and nothing else overrides it", () => {
    const repo = secondRound();
    const [first, next] = inFlight(repo, [block(), ESCALATE]);
    assert.deepEqual(codes([first, next]), [[76, true], [76, true]]);
    assert.deepEqual([next.breaker.rule, next.breaker.required_action], ["escalate_architecture", "architect"]);
    assert.ok(next.breaker.trip_seq > first.breaker.trip_seq);
    assert.deepEqual(trips(repo), ["round2_no_progress", "escalate_architecture"]);

    for (const [name, second] of Object.entries({ APPROVE, UNSOUND, block: block(), ESCALATE })) {
      const escalated = secondRound();
      const outcomes = inFlight(escalated, [ESCALATE, second]);
      assert.deepEqual(codes(outcomes), [[76, true], [76, false]], name);
      assert.deepEqual(outcomes[1].breaker, outcomes[0].breaker, name);
      assert.deepEqual(trips(escalated), ["escalate_architecture"], name);
    }
  });

  test("in round 1 two reviews that block trip nothing", () => {
    const repo = new Repo();
    const outcomes = inFlight(repo, [block("C"), block("D")]);
    assert.deepEqual(outcomes, Array(2).fill({ code: 0, tripped: false, breaker: null }));
    assert.deepEqual(trips(repo), []);
  });

  test("a review that blocks after one that did not trips once, and opens the slice again", () => {
    const SLICE = { slice: "s-1" };
    for (const isApproved of [true, false]) {
      const repo = slicedRepo("T2-localized");
      assert.equal(repo.review(blockers(2), SLICE).code, 0);
      // The approval accounts for all that was found, so that it settles the slice until the other review comes back.
      const first = isApproved ? { findings: repo.openFindings().map((key) => fixed(key)) } : UNSOUND;
      const runs = [repo.preflight("review", SLICE), repo.preflight("review", SLICE)];
      const isClosed = () => repo.state().slices["s-1"].closed;
      assert.equal(repo.record(runs[0], { ...first, subject: "tree-2" }).code, 0, runs[0].stderr);
      assert.equal(isClosed(), isApproved);
      assert.equal(repo.record(runs[1], { ...block(), subject: "tree-2" }).code, 76);
      assert.deepEqual([runs[1].cb.tripped, runs[1].cb.rule, isClosed()], [true, "round2_no_progress", false]);
      assert.deepEqual(trips(repo), ["round2_no_progress"]);
    }
  });

  test("two incomplete reviews of the third tree in a row that was not looked at whole trip once", () => {
    const repo = new Repo();
    for (let i = 0; i < 2; i++) assert.equal(repo.review([], UNSOUND).code, 0);
    const outcomes = inFlight(repo, [UNSOUND, UNSOUND]);
    assert.deepEqual(codes(outcomes), [[76, true], [76, false]]);
    assert.deepEqual(outcomes[1].breaker, outcomes[0].breaker);
    assert.deepEqual(trips(repo), ["round3_non_convergence"]);
  });

  test("a stalled fix is counted once for its round, and trips once", () => {
    const repo = afterTwoFixes();
    const outcomes = inFlight(repo, [block("C"), APPROVE, block("D")]);
    assert.deepEqual(codes(outcomes), [[76, true], [76, false], [76, false]]);
    assert.deepEqual(outcomes[2].breaker, outcomes[0].breaker);
    assert.deepEqual(trips(repo), ["round3_non_convergence", "implement_stall"]);
    assert.deepEqual([repo.state().implement.stalls, repo.state().fixes.blocked], [2, 2]);

    // An approval that comes first takes the stall away, but not the fix that no review has seen yet.
    const approved = afterTwoFixes();
    assert.deepEqual(codes(inFlight(approved, [APPROVE, block()])), [[0, false], [76, true]]);
    assert.deepEqual([approved.state().implement.stalls, approved.state().fixes.blocked], [1, 2]);
    assert.deepEqual(trips(approved), ["round3_non_convergence", "implement_stall"]);
  });

  test("escalate_architecture is the rule in the end also beside an implement_stall, in either order", () => {
    for (const [results, rules] of [
      [[block(), ESCALATE], ["implement_stall", "escalate_architecture"]], // both ask for the architect
      [[ESCALATE, block()], ["escalate_architecture"]],
    ]) {
      const repo = afterTwoFixes();
      const { breaker } = inFlight(repo, results).at(-1);
      assert.deepEqual([breaker.rule, breaker.required_action], ["escalate_architecture", "architect"], `${rules}`);
      assert.deepEqual(trips(repo).slice(1), rules);
    }
  });

  test("a round trips once also under a stronger breaker from elsewhere, which keeps its rule and its receipt", () => {
    const arm = (repo) => {
      const args = ["arm", "--scope", "branch:feat/sample", "--action", "architect", "--reason", "by hand"];
      assert.equal(repo.cb(args).status, 0);
    };
    // Either somebody arms it while the reviews are running, or a review of an earlier tree comes back late.
    const byHand = () => {
      const repo = secondRound();
      const runs = [0, 1, 2].map(() => repo.preflight("review"));
      arm(repo);
      return { repo, runs, rule: "manual" };
    };
    const byReview = () => {
      const repo = new Repo();
      const [late, ...runs] = [0, 1, 2, 3].map(() => repo.preflight("review"));
      assert.equal(repo.record(late, { ...ESCALATE, subject: "tree-1" }).code, 76);
      return { repo, runs, rule: "escalate_architecture" };
    };
    const record = (repo, run, result) => {
      repo.record(run, { ...result, subject: "tree-2" });
      return [run.code, run.cb.tripped];
    };
    for (const setUp of [byHand, byReview]) {
      const { repo, runs, rule } = setUp();
      const outside = repo.state().breaker;
      const before = trips(repo).length;
      assert.deepEqual([outside.rule, outside.required_action], [rule, "architect"]);

      assert.deepEqual(record(repo, runs[0], block("C")), [76, true], rule);
      const { breaker, rounds } = repo.state();
      assert.deepEqual([breaker.rule, breaker.required_action, breaker.receipt], [rule, "architect", outside.receipt]);
      assert.ok(breaker.trip_seq > outside.trip_seq);
      assert.equal(rounds.at(-1).trip_seq, breaker.trip_seq);

      assert.deepEqual(record(repo, runs[1], block("D")), [76, false], rule);
      assert.deepEqual(repo.state().breaker, breaker, `${rule}: trip_seq and all else`);
      assert.equal(trips(repo).length, before + 1, rule);

      // Only the demand for another design still gets through, unless that is what the breaker says already.
      const isNews = rule === "manual";
      assert.deepEqual(record(repo, runs[2], ESCALATE), [76, isNews], rule);
      assert.equal(repo.state().breaker.rule, "escalate_architecture");
      assert.equal(trips(repo).length, before + (isNews ? 2 : 1), rule);
    }

    // The same for rounds that nobody has looked at whole.
    const repo = new Repo();
    for (let i = 0; i < 2; i++) assert.equal(repo.review([], UNSOUND).code, 0);
    const runs = [0, 1].map(() => repo.preflight("review"));
    arm(repo);
    assert.deepEqual(runs.map((run) => record(repo, run, UNSOUND)), [[76, true], [76, false]]);
    assert.equal(trips(repo).length, 1);
  });

  test("after an override of three incomplete rounds a sound approval never trips, and another incomplete review does", () => {
    const overridden = () => {
      const repo = new Repo();
      const reviews = ["tree-1", "tree-2", "tree-3"].map((subject) => repo.review([], { ...UNSOUND, subject }));
      assert.deepEqual(codes(reviews.map((r) => ({ code: r.code, tripped: r.cb.tripped }))), [[0, false], [0, false], [76, true]]);
      assert.equal(repo.override().status, 0);
      assert.equal(repo.state().breaker, null);
      return { repo, sid: reviews[2].sid };
    };
    const SOUND = { findings: [], receipt: { not_checked_material: 0 }, subject: "tree-3" };

    // Another reviewer does not make the round whole, and the one that left something out does.
    for (const isResumed of [false, true]) {
      const { repo, sid } = overridden();
      const r = isResumed ? repo.run("rereview", { ...SOUND, resume: sid }) : repo.run("review", SOUND);
      assert.deepEqual([r.code, r.cb.tripped, r.cb.state, repo.state().breaker], [0, false, "CLOSED", null], r.stderr);
      assert.equal(repo.state().rounds.length, 3);
      assert.equal(/^REVIEW_UNSOUND/m.test(r.stderr), !isResumed);
      assert.deepEqual(trips(repo), ["round3_non_convergence"]);
    }

    for (const subject of ["tree-3", "tree-4"]) {
      const { repo } = overridden();
      const r = repo.review([], { ...UNSOUND, subject });
      assert.deepEqual([r.code, r.cb.tripped, r.cb.rule], [76, true, "round3_non_convergence"], subject);
      assert.deepEqual(trips(repo), Array(2).fill("round3_non_convergence"), subject);
    }
  });

  test("after an override of a round with blockers only a review that blocks trips again, also when it was running before", () => {
    for (const [name, late, isTripped] of [["APPROVE", APPROVE, false], ["UNSOUND", UNSOUND, false], ["block", block("D"), true]]) {
      const repo = secondRound();
      const runs = [repo.preflight("review"), repo.preflight("review")];
      assert.equal(repo.record(runs[0], { ...block(), subject: "tree-2" }).code, 76, name);
      assert.equal(repo.override().status, 0, name);
      assert.equal(repo.state().breaker, null, name);
      repo.record(runs[1], { ...late, subject: "tree-2" });
      assert.deepEqual([runs[1].code, runs[1].cb.tripped], isTripped ? [76, true] : [0, false], name);
      assert.equal(repo.state().breaker?.rule, isTripped ? "round2_no_progress" : undefined, name);
      assert.equal(trips(repo).length, isTripped ? 2 : 1, name);
      assert.equal(repo.events("stale").length, 0, `${name}: it counts for its round`);
    }
  });
});

describe("circuit breaker: implement and architect", () => {
  test("7: a second fix that does not converge goes to the architect", () => {
    const repo = new Repo();
    repo.tripRound3();
    assert.equal(repo.implement().code, 0);
    assert.deepEqual(repo.state().implement, { pending: "fix", fix_ok: true, stalls: 0 });
    assert.equal(repo.review(blockers(2)).code, 0);
    assert.equal(repo.implement().code, 0);
    const r = repo.review(blockers(1));
    assert.equal(r.code, 76);
    assert.equal(r.cb.rule, "implement_stall");
    assert.equal(r.cb.required_action, "architect");
  });

  test("8: two implement runs that fail go to the architect, and so do three in a row that time out", () => {
    const failed = new Repo();
    assert.equal(failed.implement({ status: "api_error" }).code, 0);
    const stalled = failed.implement({ status: "api_error" });
    assert.deepEqual([stalled.code, stalled.cb.rule, stalled.cb.required_action], [76, "implement_stall", "architect"]);

    const repo = new Repo();
    for (let i = 0; i < 2; i++) assert.equal(repo.implement({ status: "timeout", cost: 0 }).code, 0);
    assert.equal(repo.state().implement.stalls, 0, "a run that was cut short is no stall");
    const r = repo.implement({ status: "timeout", cost: 0 });
    assert.equal(r.code, 76);
    assert.equal(r.cb.rule, "implement_runaway");
    assert.equal(r.cb.required_action, "architect");
  });

  test("9: runs that never got to work do not stall", () => {
    const repo = new Repo();
    for (let i = 0; i < 3; i++) assert.equal(repo.implement({ status: "api_error", cost: 0 }).code, 0);
    assert.equal(repo.state().implement.stalls, 0);
    assert.equal(repo.state().breaker, null);
  });

  test("10: leaving the slice goes back to implement once, then to the architect", () => {
    const repo = new Repo();
    const first = repo.implement({ status: "scope_violation", scopeViolated: true });
    assert.equal(first.code, 76);
    assert.equal(first.cb.required_action, "implement");
    assert.equal(repo.preflight("review").code, 76);
    // It also counts when the run failed for another reason.
    const second = repo.implement({ status: "timeout", scopeViolated: true });
    assert.equal(second.code, 76);
    assert.equal(second.cb.rule, "scope_violation");
    assert.equal(second.cb.required_action, "architect");
  });

  test("11: the implement run that built the slice is no failed fix", () => {
    const repo = new Repo();
    assert.equal(repo.implement().code, 0);
    assert.deepEqual(repo.state().implement, { pending: "build", fix_ok: false, stalls: 0 });
    repo.tripRound3();
    assert.equal(repo.state().breaker.required_action, "implement");
  });

  test("an implement run does not close what went to the architect meanwhile", () => {
    const repo = new Repo();
    const run = repo.preflight("implement");
    repo.review(blockers(1), { verdict: "escalate_architecture" });
    assert.equal(repo.record(run).code, 76);
    assert.equal(repo.state().breaker.required_action, "architect");
    assert.equal(repo.state().cycle_id, 1);
  });

  test("a trip only ever tightens an open breaker", () => {
    const repo = new Repo();
    const arm = (action, level) =>
      repo.cb(["arm", "--scope", "branch:feat/sample", "--action", action, "--level", level, "--reason", `${action} ${level}`]);
    const now = () => [repo.state().breaker.required_action, repo.state().breaker.level, repo.state().breaker.reason];
    arm("implement", "directive");
    assert.deepEqual(now(), ["implement", "directive", "implement directive"]);
    const opened = repo.state().breaker.opened_at;
    arm("architect", "directive");
    arm("implement", "block");
    assert.deepEqual(now(), ["architect", "block", "architect directive"]);
    assert.equal(repo.state().breaker.opened_at, opened);
    assert.equal(repo.state().breaker.trip_seq, 3);
    assert.equal(repo.state().seq, 3);
  });

  test("36: blind implement runs are refused until something was verified", () => {
    const repo = new Repo();
    assert.equal(repo.implement().code, 0);
    for (let i = 0; i < 4; i++) {
      const r = repo.implement();
      assertGuard(r, "implement_unverified", "verify");
      assert.match(r.stderr, /circuit-breaker\.py test -- <gate command>/);
    }
    assert.equal(repo.state().breaker, null);
    assert.equal(repo.state().implement.stalls, 0);
    assert.equal(repo.events("refuse").length, 4);
  });

  test("37: the third implement run on red tests goes to the architect instead", () => {
    const repo = new Repo();
    for (let i = 0; i < 2; i++) {
      assert.equal(repo.implement().code, 0);
      assert.equal(repo.test(...RED).status, 3);
    }
    const third = repo.implement();
    assert.equal(third.code, 76);
    assert.equal(third.cb.phase, "preflight");
    assert.equal(third.cb.state, "OPEN");
    assert.equal(third.cb.rule, "implement_stall");
    assert.equal(third.cb.required_action, "architect");
    assert.equal(repo.state().breaker.rule, "implement_stall");
    assert.equal(repo.run("architect").code, 0);
    assert.equal(repo.implement().code, 0);
  });

  test("38: implement runs with passing tests never stall", () => {
    const repo = new Repo();
    for (let i = 0; i < 4; i++) {
      assert.equal(repo.implement().code, 0);
      assert.equal(repo.test(...PASS).status, 0);
    }
    assert.equal(repo.state().implement.stalls, 0);
  });

  test("39: a review is verification, too, and what follows an approved one is no fix (F-02)", () => {
    const repo = new Repo();
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.review([]).code, 0);
    assert.equal(repo.implement().code, 0);
    const NEW = { pending: "build", fix_ok: false, stalls: 0 };
    assert.deepEqual(repo.state().implement, NEW);

    // Neither the fix before the approval nor a stall from there is held against the new work.
    const next = new Repo();
    next.tripRound3();
    for (const review of [() => next.review(blockers(1)), () => next.settle()]) {
      assert.equal(next.implement().code, 0);
      assert.equal(review().code, 0);
    }
    assert.deepEqual([next.state().implement.fix_ok, next.state().implement.stalls], [true, 1]);
    const { cycle_id } = next.state();
    assert.equal(next.implement().code, 0);
    assert.deepEqual(next.state().implement, NEW);
    assert.equal(next.state().cycle_id, cycle_id + 1);
    assert.equal(next.review(blockers(3)).code, 0);
    const r2 = next.review(blockers(3, "C"));
    assert.deepEqual([r2.code, r2.cb.rule, r2.cb.required_action], [76, "round2_no_progress", "implement"]);

    // Nor when the new work leaves its slice.
    const left = new Repo();
    left.tripRound3();
    assert.equal(left.implement().code, 0);
    left.settle();
    assert.equal(left.implement({ status: "scope_violation", scopeViolated: true }).cb.required_action, "implement");
  });

  test("F-04: one red gate counts once, also when the retry never got to work", () => {
    const repo = new Repo();
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.test(...RED).status, 3);
    for (let i = 0; i < 3; i++) {
      assert.equal(repo.implement({ status: "api_error", cost: 0 }).code, 0);
      assert.deepEqual(repo.state().implement, { pending: null, fix_ok: false, stalls: 1 });
    }
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.test(...RED).status, 3);
    assert.equal(repo.implement().cb.rule, "implement_stall", "a second red is a second stall");
  });

  test("F-01: an override of implement_stall lets one implement run through, and keeps the count", () => {
    const repo = new Repo();
    const stall = () => {
      const r = repo.implement();
      assert.deepEqual([r.code, r.cb.phase, r.cb.rule], [76, "preflight", "implement_stall"]);
      assert.equal(repo.preflight("implement").code, 76);
      assert.equal(repo.override().status, 0);
    };
    for (let i = 0; i < 2; i++) {
      assert.equal(repo.implement().code, 0);
      assert.equal(repo.test(...RED).status, 3);
    }
    stall();
    assert.equal(repo.implement().code, 0, "the one that was let through");
    assert.equal(repo.test(...RED).status, 3);
    stall();
    assert.equal(repo.implement({ status: "api_error" }).cb.rule, "implement_stall", "it may not fail either");
    assert.equal(repo.override().status, 0);
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.test(...PASS).status, 0);
    assert.deepEqual(repo.state().implement, { pending: null, fix_ok: false, stalls: 0 });
  });

  test("F-05: a gate that passes settles a run, and the red test of the next step is no stall", () => {
    const repo = slicedRepo();
    for (let step = 0; step < 4; step++) {
      repo.edit({ [`tests/test_${step}.py`]: "assert False\n" });
      assert.equal(repo.test(...RED).status, 3);
      assert.deepEqual([repo.state().tests.reds, repo.state().breaker], [0, null], `step ${step}`);
      assert.equal(repo.implement().code, 0, `step ${step}`);
      assert.equal(repo.test(...PASS).status, 0);
      assert.deepEqual(repo.state().implement, { pending: null, fix_ok: false, stalls: 0 });
    }

    // One red gate is forgiven by the next green one.
    assert.equal(repo.implement().code, 0);
    assertGuard(repo.implement(), "implement_unverified", "verify");
    assert.equal(repo.test(...RED).status, 3);
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.state().implement.stalls, 1);
    assert.equal(repo.test(...PASS).status, 0);
    assert.equal(repo.state().implement.stalls, 0);

    // Under a breaker that blocks, the count stays.
    repo.implement();
    repo.test(...RED);
    repo.implement();
    repo.cb(["arm", "--scope", "branch:feat/sample", "--action", "implement", "--reason", "stop"]);
    assert.equal(repo.test(...PASS).status, 0);
    assert.deepEqual([repo.state().implement.pending, repo.state().implement.stalls], [null, 1]);
  });

  test("green gates do not forgive fixes whose reviews are blocked again, and an approved review does", () => {
    const fix = (repo, findings, code) => {
      assert.equal(repo.implement().code, 0);
      assert.equal(repo.test(...PASS).status, 0);
      assert.equal((findings ? repo.review(findings) : repo.settle()).code, code);
    };
    const repo = new Repo();
    repo.tripRound3();
    fix(repo, blockers(2), 0);
    fix(repo, blockers(1), 76);
    assert.deepEqual([repo.state().breaker.rule, repo.state().breaker.required_action], ["implement_stall", "architect"]);

    const mended = new Repo();
    mended.tripRound3();
    for (const findings of [blockers(2), null, blockers(2), blockers(1)]) fix(mended, findings, 0);
  });

  test("F-19: a finished implement run is not dropped as stale when a review rolled the cycle meanwhile", () => {
    for (const findings of [[], blockers(1)]) {
      const repo = slicedRepo("T3-cross-file", { "docs/plan.md": "# plan\n" });
      assert.equal(repo.review([], { subject: "tree-1" }).code, 0);
      const imp = repo.preflight("implement");
      assert.equal(imp.code, 0, imp.stderr);
      assert.equal(repo.review(findings, { subject: "tree-2" }).code, 0);
      assert.equal(repo.state().cycle_id, 2, "the review rolled the cycle");
      assert.equal(repo.record(imp).code, 0, imp.stderr);
      assert.equal(repo.events("stale").length, 0);
      assert.equal(repo.state().slices["s-1"].routed, "implement");
      assert.equal(repo.state().implement.pending, findings.length ? "fix" : "build");
    }

    // Another implement or architect run still makes the overtaken implement run stale.
    for (const role of ["implement", "architect"]) {
      const repo = new Repo();
      const late = repo.preflight("implement");
      if (role === "architect") repo.cb(["arm", "--scope", "branch:feat/sample", "--action", "architect", "--reason", "by hand"]);
      assert.equal(repo.run(role).code, 0);
      assert.equal(repo.record(late).code, 0);
      assert.match(late.cb.reason, /not counted/, role);
      assert.equal(repo.events("stale").length, 1, role);
    }
  });
});

describe("circuit breaker: repository, scopes and overrides", () => {
  test("12, 43: a run whose CLI cannot be trusted blocks every role of every branch", () => {
    for (const [role, status] of [["review", "wrong_model"], ["architect", "tree_modified"], ["implement", "wrong_model"]]) {
      const repo = new Repo();
      const r = repo.run(role, { status });
      assert.equal(r.code, 76, `${role} ${status}`);
      assert.equal(r.cb.rule, "cli_integrity");
      assert.equal(r.cb.required_action, "doctor");
      assert.equal(r.cb.reason, status);
      assert.equal(path.basename(r.cb.breaker_file), "_repo.json");
      assert.deepEqual([repo.repoState().seq, repo.repoState().breaker.trip_seq], [1, 1]);
      assert.deepEqual(repo.scopes(), {}, "the scope itself has nothing to do with it");
      for (const next of ["architect", "review", "rereview", "implement"]) {
        const refused = repo.preflight(next, { branch: "feat/other", ...(next === "rereview" ? { resume: "sid-x" } : {}) });
        assert.equal(refused.code, 76, next);
        assert.equal(refused.cb.required_action, "doctor");
      }
    }
  });

  test("43: real runs exit with 76, synthetic ones with 0 and leave no trace", () => {
    for (const [role, status] of [["review", "wrong_model"], ["review", "tree_modified"], ["implement", "scope_violation"]]) {
      assert.equal(new Repo().run(role, { status }).code, 76, status);
      const repo = new Repo();
      const r = repo.run(role, { status, env: SYNTHETIC });
      assert.equal(r.code, 0, status);
      assert.equal(r.cb.synthetic, true);
      assert.equal(r.cb.tripped, false);
      assert.ok(!fs.existsSync(path.join(repo.git, "collab")));
    }
  });

  test("13: doctor-passed clears the trip that the doctor has seen, and no later one", () => {
    const repo = new Repo();
    const ticket = () => repo.cb(["repo-ticket"]).stdout.trim();
    assert.equal(ticket(), "0");
    const parallel = repo.preflight("review");
    repo.run("review", { status: "wrong_model" });
    const seen = ticket();
    assert.equal(seen, "1");
    repo.record(parallel, { status: "tree_modified" });
    assert.deepEqual(JSON.parse(repo.cb(["repo-ticket", "--json"]).stdout), { open: true, trip_seq: 2, corrupt: false });

    let r = repo.cb(["doctor-passed", "--trip-seq", seen]);
    assert.equal(r.status, 0);
    assert.match(r.stdout, /STILL_OPEN/);
    assert.equal(repo.preflight("architect").code, 76);
    r = repo.cb(["doctor-passed", "--trip-seq", ticket()]);
    assert.match(r.stdout, /CLEARED/);
    assert.equal(repo.repoState().breaker, null);
    assert.equal(repo.preflight("architect").code, 0);
    assert.match(repo.cb(["doctor-passed", "--trip-seq", "2"]).stdout, /NOTHING_TO_CLEAR/);

    const outside = fs.mkdtempSync(path.join(TMP, "outside-"));
    r = cb(["repo-ticket"], { cwd: outside });
    assert.deepEqual([r.status, r.stdout], [0, "0\n"], r.stderr);
    r = cb(["doctor-passed", "--trip-seq", "0"], { cwd: outside });
    assert.deepEqual([r.status, r.stderr], [0, ""]);
    assert.deepEqual(fs.readdirSync(outside), []);
  });

  test("14: another slice id, another branch name or a resumed session do not get around an open breaker", () => {
    const repo = new Repo();
    repo.tripRound3({ slice: "s-1" });
    const sid = Object.keys(repo.state().rounds[0].reviews)[0];
    assert.deepEqual(repo.state().aliases.slice(0, 2), ["branch:feat/sample", "slice:s-1"]);
    const refused = (o) => repo.preflight(o.resume ? "rereview" : "review", o).code;
    assert.equal(refused({}), 76, "-S omitted");
    assert.equal(refused({ slice: "s-2" }), 76, "-S changed");
    assert.equal(refused({ branch: "refs/heads/feat/sample" }), 76);
    assert.equal(refused({ branch: "origin/feat/sample" }), 76);
    git(repo.work, "branch", "-m", "feat/renamed");
    assert.equal(refused({ branch: "feat/renamed", slice: "s-1" }), 76, "branch renamed, same slice");
    assert.equal(refused({ branch: "feat/renamed", resume: sid }), 76, "branch renamed, same session");
    assert.equal(refused({ branch: "feat/sample" }), 76, "-B with the old name");
    assert.equal(refused({ branch: "feat/renamed", slice: "s-2" }), 0, "a renamed branch without any commit carries nothing that was stopped");
    git(repo.work, "checkout", "-qb", "feat/unrelated", "main");
    assert.equal(refused({ branch: "feat/unrelated", slice: "s-2" }), 0, "other work on a clean branch");
  });

  test("F-06: -B takes no run out of the scope of the branch that is checked out", () => {
    const open = new Repo();
    open.tripRound3();
    const refused = open.preflight("review", { branch: "feat/other" });
    assert.deepEqual([refused.code, refused.cb.rule, refused.cb.scope_key], [76, "round3_non_convergence", "branch:feat/sample"]);
    assert.match(refused.stderr, /^WARNING: branch feat\/other is not the one checked out: this counts for feat\/sample$/m);
    assert.equal(open.cb(["gate", "--branch", "feat/other"]).status, 75);

    // Rounds are counted where the work is, and the claimed names do not stick to it.
    const rounds = new Repo();
    for (const [n, code] of [[6, 0], [3, 0], [2, 76]]) assert.equal(rounds.review(blockers(n), { branch: `feat/other-${n}` }).code, code);
    assert.deepEqual(Object.keys(rounds.scopes()), ["branch:feat/sample"]);
    assert.deepEqual(rounds.state().aliases.filter((a) => a.startsWith("branch:")), ["branch:feat/sample"]);

    assertGuard(slicedRepo().preflight("review", { branch: "feat/other" }), "tier_routing", "implement");

    // An open breaker of the claimed branch refuses as well. A fix made elsewhere does not close it, a design does.
    git(open.work, "checkout", "-qb", "feat/clean");
    assert.equal(open.preflight("review", { branch: "feat/clean" }).code, 0);
    assert.equal(open.preflight("review", { branch: "feat/sample" }).cb.rule, "round3_non_convergence");
    assert.equal(open.implement({ branch: "feat/sample" }).code, 0);
    assert.equal(open.state("branch:feat/sample").breaker.rule, "round3_non_convergence");
    assert.equal(open.run("architect", { branch: "feat/sample" }).code, 0);
    assert.equal(open.state("branch:feat/sample").breaker, null);
  });

  test("14b: the run that a breaker asks for resolves it from a renamed branch as well", () => {
    const repo = new Repo();
    repo.tripRound3({ slice: "s-1" });
    git(repo.work, "branch", "-m", "feat/renamed");
    const renamed = { branch: "feat/renamed", slice: "s-1" };
    assert.equal(repo.review([], renamed).code, 76);
    assert.equal(repo.implement(renamed).code, 0);
    assert.equal(repo.state("branch:feat/sample").breaker, null);
    assert.equal(repo.state("branch:feat/renamed").implement.fix_ok, true, "it was a fix, not a first build");
    assert.equal(repo.review([], renamed).code, 0);
  });

  test("15: without any known name of the work, an open breaker makes a run ambiguous", () => {
    const repo = new Repo();
    git(repo.work, "checkout", "-q", "--detach");
    const detached = { branch: "" };
    assert.equal(repo.review(blockers(1), detached).code, 0, "nothing is open");
    assert.ok(Object.keys(repo.scopes())[0].startsWith("session:"));
    repo.tripRound3({ branch: "feat/sample" });
    const known = Object.keys(repo.state().rounds[0].reviews)[0];
    const r = repo.preflight("review", detached);
    assert.equal(r.code, 64);
    assert.match(r.stderr, /^ERROR: ambiguous scope; pass -B <branch>/m);
    assert.equal(repo.preflight("rereview", { branch: "", resume: "sid-unknown" }).code, 64);
    assert.equal(repo.preflight("rereview", { branch: "", resume: known }).code, 76, "the session tells the scope");
    assert.equal(repo.preflight("review", { branch: "", slice: "s-9" }).code, 0);

    // A slice file names the branch, and so does the marker that review-tree.sh leaves.
    const file = repo.slice("s-1", "T1-trivial", { branch: "feat/sample" });
    assert.equal(repo.preflight("review", { branch: "", slice: "s-1" }).code, 76);
    assert.equal(repo.preflight("review", { branch: "", sliceFile: file }).code, 76);
    write(path.join(repo.git, "collab-branch"), "feat/sample\n");
    assert.equal(repo.preflight("review", detached).code, 76);
  });

  test("16: an override needs a reason and a record, and leaves the counters alone", () => {
    const repo = new Repo();
    repo.tripRound3();
    for (const empty of ["", "  \t"]) assert.equal(repo.override(empty).status, 64);

    // What cannot be put on record is not waived.
    const telemetry = path.join(repo.git, "collab/telemetry");
    const aside = `${telemetry}-aside`;
    fs.renameSync(telemetry, aside);
    fs.writeFileSync(telemetry, "");
    assert.equal(repo.override().status, 1);
    assert.equal(repo.state().breaker.rule, "round3_non_convergence");
    fs.rmSync(telemetry);
    if (process.getuid() !== 0) {
      fs.mkdirSync(telemetry, { mode: 0o555 });
      assert.equal(repo.override().status, 1);
      assert.equal(repo.state().breaker.rule, "round3_non_convergence");
      fs.rmdirSync(telemetry);
    }
    fs.renameSync(aside, telemetry);

    assert.equal(repo.override("see src/app.py and notes.md").status, 0);
    assert.equal(repo.state().breaker, null);
    assert.equal(repo.state().rounds.length, 3);
    const [event] = repo.events("override");
    assert.equal(event.reason, "see src/app.py and notes.md");
    assert.equal(event.rule, "round3_non_convergence");
    assert.equal(event.seq, repo.state().seq);
    assert.equal(repo.override().status, 1, "nothing is left to override");
    assert.equal(repo.review(blockers(1)).cb.rule, "round3_non_convergence");
  });

  test("the global ledger holds no path", () => {
    const repo = slicedRepo();
    const AHOO_SWARM_STATE_DIR = path.join(TMP, "ledger");
    const env = { AHOO_SWARM_STATE_DIR };
    assert.equal(repo.review([], { env }).code, 76);
    assert.equal(repo.override(`see src/app.py, notes.md and ${repo.work}`, { env }).status, 0);
    fs.writeFileSync(repo.scopeFile(), "{");
    const [{ resolve }] = JSON.parse(repo.cb(["status", "--open", "--json"]).stdout);
    assert.equal(repo.override("start over", { env, scope: resolve.at(-1).match(/--scope (\S+)/)[1] }).status, 0);

    const local = repo.events();
    const global = readLines(path.join(AHOO_SWARM_STATE_DIR, "breaker_events.jsonl"));
    assert.deepEqual(global.map((e) => e.event), ["refuse", "override", "override"]);
    assert.match(local[0].reason, /src\/app\.py/);
    assert.equal(global[1].reason, "see <path> <path> and <path>");
    assert.equal(global[2].scope_key, "unknown");
    const keys = ["ts", "plugin_version", "repo", "scope_key", "event", "rule", "required_action", "round", "seq", "actor", "reason"];
    for (const e of [...local, ...global]) assert.deepEqual(Object.keys(e), keys);
    for (const e of global) assert.ok(!/\.(py|json|md)\b|\/repo-/.test(JSON.stringify(e)), JSON.stringify(e));
  });

  test("17: synthetic runs count for nothing, but an open breaker stops them as well", () => {
    const repo = new Repo();
    for (let i = 0; i < 4; i++) {
      const r = repo.review(blockers(3), { env: SYNTHETIC });
      assert.equal(r.code, 0);
      assert.equal(r.cb.synthetic, true);
    }
    assert.ok(!fs.existsSync(path.join(repo.git, "collab")));
    repo.tripRound3();
    const events = repo.events().length;
    const r = repo.preflight("review", { env: SYNTHETIC });
    assert.equal(r.code, 76);
    assert.equal(r.cb.synthetic, true);
    assert.equal(repo.events().length, events);
  });

  test("18: parallel records lose nothing", async () => {
    const repo = new Repo();
    const runs = Array.from({ length: 20 }, () => repo.preflight("review"));
    for (const run of runs) repo.writeResult(run, { findings: blockers(2) });
    const codes = await Promise.all(
      runs.map((run) => new Promise((resolve) => spawn("python3", [...PY_FLAGS, CB, ...run.recordArgs], { env: ENV, stdio: "ignore" }).on("close", resolve))),
    );
    const st = repo.state();
    assert.equal(st.rounds.length, 20);
    assert.equal(st.seq, 20);
    assert.equal(st.aliases.filter((a) => a.startsWith("session:")).length, 20);
    assert.equal(st.breaker.trip_seq, 20);
    // The first is no progress to speak of yet; from the second on there is none.
    assert.deepEqual(codes.sort((a, b) => a - b), [0, ...Array(19).fill(76)]);
    assert.deepEqual(repo.events("trip").map((e) => e.seq), Array.from({ length: 19 }, (_, i) => i + 2));
    assert.deepEqual(fs.readdirSync(repo.breakers).filter((n) => n.startsWith(".tmp")), []);
    // Only the newest 20 sessions are remembered.
    repo.implement();
    const names = repo.state().aliases;
    assert.equal(names.filter((a) => a.startsWith("session:")).length, 20);
    assert.ok(names.includes("branch:feat/sample"));
  });

  test("19: state that cannot be read blocks its own scope until it is overridden, and no other one", () => {
    for (const broken of ["{ not json", "[]", JSON.stringify({ schema: 99, scope_key: "branch:feat/sample" })]) {
      const repo = new Repo();
      repo.review(blockers(1));
      const file = repo.scopeFile();
      fs.writeFileSync(file, broken);
      for (const role of ["architect", "review", "rereview", "implement"]) {
        const r = repo.preflight(role);
        assert.equal(r.code, 76, role);
        assert.equal(r.cb.rule, "state_corrupt");
        assert.equal(r.cb.required_action, null);
      }
      assert.equal(repo.cb(["gate"]).status, 75);
      assert.equal(repo.cb(["arm", "--scope", "branch:feat/sample", "--action", "implement", "--reason", "x"]).status, 1);

      git(repo.work, "checkout", "-qb", "feat/other");
      const other = repo.preflight("review", { branch: "feat/other" });
      git(repo.work, "checkout", "-q", "feat/sample");
      assert.equal(other.code, 0);
      assert.match(other.stderr, /WARNING: breaker state of another scope is corrupt/);
      const [row] = JSON.parse(repo.cb(["status", "--open", "--json"]).stdout);
      assert.equal(row.rule, "state_corrupt");
      assert.equal(row.breaker_file, file);

      // The command that status prints works, also when the file does not tell its scope any more.
      const scope = row.resolve.at(-1).match(/--scope (\S+)/)[1];
      assert.equal(repo.override("start over", { scope }).status, 0);
      assert.ok(!fs.existsSync(file));
      const aside = fs.readdirSync(repo.breakers).filter((n) => n.includes(".json.corrupt."));
      assert.equal(fs.readFileSync(path.join(repo.breakers, aside[0]), "utf8"), broken);
      assert.equal(repo.preflight("review").code, 0);
      assert.equal(repo.events("override")[0].rule, "state_corrupt");
    }

    const repo = new Repo();
    write(path.join(repo.breakers, "_repo.json"), "");
    assert.equal(repo.preflight("architect").cb.rule, "state_corrupt");
    assert.match(repo.cb(["doctor-passed", "--trip-seq", "0"]).stdout, /STILL_OPEN/);
    assert.equal(repo.override("start over", { scope: "repo" }).status, 0);
    assert.equal(repo.preflight("architect").code, 0);
  });

  test("a breaker that an earlier version opened for a shell write is cleared like any other, and what went with it is dropped", () => {
    for (const [how, clear] of [["override", (repo) => repo.override().status], ["implement", (repo) => repo.implement().code]]) {
      const repo = new Repo();
      assert.equal(repo.review([]).code, 0);
      const legacy = {
        shell_writes: { paths: { "src/app.py": "x" }, prev_breaker: null, parked: false },
        dirty: { files: { "src/app.py": "x" } },
        fork_heads: [git(repo.work, "rev-parse", "HEAD")],
        breaker: {
          rule: "shell_write_bypass", required_action: "implement", level: "block", round: 0, open_blocking: 0, trip_seq: 1,
          opened_at: "2026-12-01T00:00:00Z", receipt: null, reason: "a shell has written src/app.py",
          head_sha: null, head_tree: null, head_patch_id: null, reviewed: "whatever",
        },
      };
      write(repo.scopeFile(), JSON.stringify({ ...repo.state(), ...legacy }));
      const refused = repo.preflight("review");
      assert.deepEqual([refused.code, refused.cb.rule], [76, "shell_write_bypass"], how);
      assert.equal(repo.cb(["gate"]).status, 75, how);

      assert.equal(clear(repo), 0, how);
      const saved = repo.state();
      assert.equal(saved.breaker, null, how);
      assert.deepEqual(["shell_writes", "dirty", "fork_heads"].filter((field) => field in saved), [], how);
      assert.equal(repo.preflight("review").code, 0, how);
    }
  });

  test("20: runs with a minimal PATH, without HOME, and on the Python of the system", () => {
    const options = { python: STOCK_PYTHON, fullEnv: { PATH: "/usr/bin:/bin" } };
    const repo = new Repo();
    repo.commit({ "src/app.py": "x = 1\n", "checks/a.py": "" });
    const global = readLines(path.join(STATE_DIR, "breaker_events.jsonl")).length;
    repo.slice("s-1", "T3-cross-file", { test_paths: ["checks"] });
    assertGuard(repo.review([], options), "tier_routing", "implement");
    assert.equal(repo.implement(options).code, 0);
    assert.equal(repo.cb(["test", "--", ...PASS], options).status, 0);
    for (const [n, code] of [[6, 0], [3, 0], [2, 76]]) assert.equal(repo.review(blockers(n), options).code, code);
    assert.equal(repo.cb(["gate"], options).status, 75);
    assert.equal(repo.cb(["status"], options).status, 0);
    assert.deepEqual(repo.events().map((e) => e.event), ["refuse", "test", "trip"]);

    // Every other subcommand as well.
    const arm = ["arm", "--scope", "branch:feat/sample", "--action", "architect", "--reason", "by hand"];
    const broken = ["main-broken", "arm", "--base", "main", "--sha", "abc", "--symptom", "red", "--owner", "me"];
    for (const args of [arm, broken, ["main-broken", "clear"]]) assert.equal(repo.cb(args, options).status, 0, args.join(" "));
    assert.equal(repo.override("by hand", options).status, 0);
    assert.equal(repo.run("architect", { ...options, status: "tree_modified" }).code, 76);
    const ticket = repo.cb(["repo-ticket"], options).stdout.trim();
    assert.match(repo.cb(["doctor-passed", "--trip-seq", ticket], options).stdout, /CLEARED/);
    assert.equal(repo.cb(["status", "--open", "--json"], options).stdout.trim(), "[]");
    assert.equal(readLines(path.join(STATE_DIR, "breaker_events.jsonl")).length, global);

    // With HOME set, the mirror goes where the other scripts of the plugin write.
    const home = path.join(TMP, "home");
    repo.cb(["test", "--", ...PASS], { ...options, fullEnv: { PATH: "/usr/bin:/bin", HOME: home } });
    assert.equal(readLines(path.join(home, ".gemini/config/state/ahoo-claude-swarm/breaker_events.jsonl")).length, 1);
  });

  test("outside of a repository a run is neither guarded nor refused", () => {
    const dir = fs.mkdtempSync(path.join(TMP, "plain-"));
    const [ticket, receipt] = ["ticket.json", "receipt.json"].map((n) => path.join(dir, n));
    assert.equal(cb(["preflight", "--gitdir", "", "--role", "review", "--ticket", ticket, "--receipt", receipt], { cwd: dir }).status, 0);
    write(receipt, JSON.stringify({ role: "review", status: "ok" }));
    assert.equal(cb(["record", "--ticket", ticket, "--subject", "non-git", "--receipt", receipt], { cwd: dir }).status, 0);
    assert.equal(readJson(receipt).circuit_breaker.state, "UNAVAILABLE");
    assert.equal(cb(["gate"], { cwd: dir }).status, 0);
    assert.equal(cb(["arm", "--scope", "branch:x", "--action", "implement", "--reason", "x"], { cwd: dir }).status, 64);
  });

  test("a lock that is held is waited for, then reported, and nothing is counted by halves", () => {
    const repo = new Repo();
    const run = repo.preflight("review");
    repo.writeResult(run, { findings: blockers(1) });
    const result = py(
      [
        "import contextlib, io, time",
        "gitdir, receipt, args = sys.argv[1], sys.argv[2], sys.argv[3:]",
        "assert cb.core.CLI_LOCK_TIMEOUT == 5.0",
        "patch('CLI_LOCK_TIMEOUT', 0.2)",
        "cli = cb.core.load_script('circuit_breaker', cb.core.SCRIPT_PATH)",
        "err = io.StringIO()",
        "with cb.core._Lock(gitdir, 1.0), contextlib.redirect_stderr(err):",
        "    denied = cb.hook_api.record_guard_touch(gitdir, 'feat/sample', {'slice_id': 's-1', 'tier': 'T3'}, lock_timeout=0.1)",
        "    start = time.monotonic()",
        "    held = cli.main(args)",
        "    waited = time.monotonic() - start",
        "state = json.load(open(receipt))['circuit_breaker']['state']",
        "out([denied, held, waited >= 0.2, err.getvalue(), state, cli.main(args)])",
      ].join("\n"),
      [repo.git, run.receipt, ...run.recordArgs],
    );
    const [denied, held, waited, stderr, state, free] = result;
    assert.deepEqual([denied, held, waited, state, free], [null, 1, true, "UNAVAILABLE", 0]);
    assert.match(stderr, /lock is held by another process/);
    assert.equal(repo.state().rounds.length, 1);
    assert.equal(readJson(run.receipt).circuit_breaker.state, "CLOSED");
  });

  // claude-run.sh locks the receipt afterwards as well. Here nobody does.
  test("every receipt is written for its owner alone, and the state with the usual mode", () => {
    const repo = new Repo();
    write(path.join(TMP, "usual"), "");
    const recorded = repo.review([]);
    assert.equal(recorded.code, 0, recorded.stderr);
    assert.equal(mode(recorded.receipt), "600");
    assert.equal(mode(repo.scopeFile()), mode(path.join(TMP, "usual")));

    assert.equal(repo.cb(["arm", "--scope", "branch:feat/sample", "--action", "architect", "--reason", "by hand"]).status, 0);
    const refused = repo.preflight("review");
    assert.equal(refused.code, 76);
    assert.equal(mode(refused.receipt), "600");

    // While somebody else holds the lock, neither half of a run can store what it has to: here a review, and a slice.
    const locked = new Repo();
    const run = locked.preflight("review");
    locked.writeResult(run, { findings: [] });
    locked.slice("s-1", "T3-cross-file");
    const receipt = path.join(run.out, "next.json");
    const preflight = ["preflight", "--gitdir", locked.git, "--cwd", locked.work, "--role", "review", "--session-id", "next"];
    const codes = py(
      [
        "import contextlib, io",
        "patch('CLI_LOCK_TIMEOUT', 0.1)",
        "cli = cb.core.load_script('circuit_breaker', cb.core.SCRIPT_PATH)",
        "with cb.core._Lock(sys.argv[1], 1.0), contextlib.redirect_stderr(io.StringIO()):",
        "    codes = [cli.main(json.loads(args)) for args in sys.argv[2:]]",
        "out(codes)",
      ].join("\n"),
      [locked.git, JSON.stringify(run.recordArgs), JSON.stringify([...preflight, "--ticket", `${receipt}.ticket`, "--receipt", receipt])],
    );
    assert.deepEqual(codes, [1, 1]);
    for (const file of [run.receipt, receipt]) {
      assert.equal(readJson(file).circuit_breaker.state, "UNAVAILABLE");
      assert.equal(mode(file), "600");
    }
  });

  test("a file with a mode of its own has that before the first byte, whatever the umask is", () => {
    const seen = py(
      [
        "seen, real_open, real_fchmod = [], os.open, os.fchmod",
        "def spy_open(name, flags, mode=0o777):",
        "    fd = real_open(name, flags, mode)",
        "    seen.append(oct(os.fstat(fd).st_mode & 0o777))",
        "    return fd",
        "def spy_fchmod(fd, mode):",
        "    seen.append(os.fstat(fd).st_size)",
        "    real_fchmod(fd, mode)",
        "os.open, os.fchmod = spy_open, spy_fchmod",
        "for umask, options in ((0o000, {'mode': 0o600}), (0o277, {'mode': 0o600}), (0o022, {})):",
        "    os.umask(umask)",
        "    cb.core.atomic_write_json(sys.argv[1], {'a': 1}, **options)",
        "    seen.append(oct(os.stat(sys.argv[1]).st_mode & 0o777))",
        "out(seen)",
      ].join("\n"),
      [path.join(TMP, "mode.json")],
    );
    // As it was opened, its size when the mode was set, and the mode in the end.
    assert.deepEqual(seen, ["0o600", 0, "0o600", "0o400", 0, "0o600", "0o644", "0o644"]);
  });
});

describe("circuit breaker: subcommands", () => {
  test("every subcommand explains itself, and wrong usage exits with 64", () => {
    const names = [
      "preflight", "record", "gate", "binding", "session-origin", "approval", "record-critic",
      "active-slice", "evidence", "slice-init", "repo-ticket", "doctor-passed", "status", "test", "arm",
      "override", "main-broken", "push-token", "install-hooks", "pre-push",
    ];
    const forwarded = new Set(["push-token", "install-hooks", "pre-push"]);
    const hasPushGate = fs.existsSync(path.join(PLUGIN, "skills/claude-collab/scripts/push-gate.py"));
    const help = cb(["--help"]);
    assert.equal(help.status, 0);
    for (const name of names) {
      assert.match(help.stdout, new RegExp(`^ +${name}\\b`, "m"));
      const r = cb([name, "--help"]);
      if (forwarded.has(name) && !hasPushGate) {
        assert.equal(r.status, 1, name);
        assert.match(r.stderr, /push-gate\.py/);
      } else {
        assert.equal(r.status, 0, name);
        assert.match(r.stdout, /^usage: /);
      }
    }
    const wrong = [
      [], ["nope"], ["gate", "--nope"], ["arm", "--scope", "branch:x"], ["test"], ["gate", "--gitdir", path.join(TMP, "missing")],
      ["session-origin"], ["approval"], ["evidence", "--base", "main"], ["slice-init", "--id", "s-1"],
      ["test", "--merged", "--", "true"], ["test", "--base", "main", "--", "true"],
    ];
    for (const args of wrong) {
      assert.equal(cb(args, { cwd: new Repo().work }).status, 64, args.join(" "));
    }
    const repo = new Repo();
    for (const scope of ["feat/sample", "branch:", "file:../x.json", "file:none.json"]) assert.equal(repo.override("x", { scope }).status, 64, scope);
    assert.equal(repo.cb(["arm", "--scope", "repo", "--action", "architect", "--reason", "x"]).status, 64);
    assert.equal(repo.cb(["arm", "--scope", "branch:x", "--action", "architect", "--reason", " "]).status, 64);
    write(path.join(TMP, "bad-slice.json"), "{");
    assert.equal(repo.preflight("review", { sliceFile: path.join(TMP, "bad-slice.json") }).code, 64);
  });

  test("gate holds what is blocked, and only that; status says what resolves it", () => {
    const repo = new Repo();
    const arm = (level) => repo.cb(["arm", "--scope", "branch:feat/sample", "--action", "implement", "--level", level, "--reason", "two red runs"]);
    assert.equal(repo.cb(["gate"]).status, 0);
    assert.match(repo.cb(["status"]).stdout, /^NO_BREAKERS/);

    assert.equal(arm("directive").status, 0);
    const directed = repo.cb(["gate"]);
    assert.equal(directed.status, 75, "nothing ships while a directive is open");
    assert.match(directed.stdout, /^HOLD: circuit breaker directive is unresolved\nCIRCUIT_BREAKER_DIRECTIVE .*rule=manual /);
    assert.equal(repo.preflight("review").code, 0, "but it refuses nothing");
    let rows = JSON.parse(repo.cb(["status", "--open", "--json"]).stdout);
    assert.deepEqual(rows.map((r) => [r.scope_key, r.level, r.rule, r.required_action]), [["branch:feat/sample", "directive", "manual", "implement"]]);

    arm("block");
    const held = repo.cb(["gate"]);
    assert.equal(held.status, 75);
    assert.match(held.stdout, /^HOLD: /);
    // From outside of the checkout, the name alone tells the branch.
    assert.equal(cb(["gate", "--gitdir", repo.git, "--branch", "feat/other"]).status, 0);
    assert.equal(cb(["gate", "--gitdir", repo.git, "--branch", "feat/sample"]).status, 75);
    assert.equal(repo.preflight("implement").code, 0);
    const text = repo.cb(["status"]).stdout;
    assert.match(text, /^OPEN +branch:feat\/sample rule=manual required_action=implement level=block/m);
    assert.match(text, /resolve: .*claude-run\.sh implement -B feat\/sample/);
    assert.match(text, /resolve: .*circuit-breaker\.py override --scope branch:feat\/sample/);

    git(repo.work, "checkout", "-qb", "feat/other");
    assert.equal(repo.cb(["gate"]).status, 0);
    repo.run("review", { branch: "feat/other", status: "wrong_model" });
    assert.equal(repo.cb(["gate"]).status, 75, "the repository breaker holds every branch");
    rows = JSON.parse(repo.cb(["status", "--open", "--json"]).stdout);
    assert.deepEqual(rows.map((r) => r.scope_key), ["repo", "branch:feat/sample"]);
    assert.equal(repo.events("arm").length, 2);
  });

  test("test -- returns the code of the command, and only a pass closes a directive", () => {
    const repo = new Repo();
    repo.cb(["arm", "--scope", "branch:feat/sample", "--action", "implement", "--level", "directive", "--reason", "two red runs"]);
    assert.equal(repo.test(...RED).status, 3);
    assert.equal(repo.state().tests.last, "red");
    assert.equal(repo.state().breaker.level, "directive");
    const r = repo.test("sh", "-c", "echo out; echo err >&2; pwd");
    assert.equal(r.status, 0);
    assert.equal(r.stdout, `out\n${repo.work}\n`);
    assert.equal(r.stderr, "err\n");
    const [head, tree] = ["HEAD", "HEAD^{tree}"].map((ref) => git(repo.work, "rev-parse", ref));
    assert.deepEqual(repo.state().tests, { last: "pass", reds: 0, head, tree, fp: null });
    assert.equal(repo.state().breaker, null);
    assert.deepEqual(repo.events().map((e) => e.event), ["arm", "test", "test", "clear"]);

    // It does not close what blocks, and what did not run proves nothing.
    repo.cb(["arm", "--scope", "branch:feat/sample", "--action", "implement", "--reason", "stop"]);
    assert.equal(repo.test(...PASS).status, 0);
    assert.equal(repo.state().breaker.level, "block");
    assert.equal(repo.test(path.join(TMP, "no-such-command")).status, 127);
    assert.equal(repo.state().tests.last, "pass");
    assert.equal(repo.test("sh", "-c", "kill -9 $$").status, 137);
    assert.equal(repo.state().tests.last, "red");

    // The code is that of the command, whatever happens to the record.
    git(repo.work, "checkout", "-q", "--detach");
    const lost = repo.test(...RED);
    assert.equal(lost.status, 3);
    assert.match(lost.stderr, /test result not recorded/);
  });

  test("main-broken arms and clears what ship-gate.sh reads", () => {
    const repo = new Repo();
    const file = path.join(repo.git, "collab/main-broken.json");
    const arm = (...more) => repo.cb(["main-broken", "arm", "--base", "origin/main", "--sha", "abc123", "--symptom", "build fails", ...more]);
    assert.equal(arm().status, 64);
    assert.equal(arm("--owner", " ").status, 64);
    assert.equal(arm("--owner", "lane-1").status, 0);
    const { armed_at, ...row } = readJson(file);
    assert.deepEqual(row, { base: "main", sha: "abc123", symptom: "build fails", owner: "lane-1" });
    assert.match(armed_at, /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/);
    assert.match(arm("--owner", "lane-2").stdout, /REPLACED sha=abc123 owner=lane-1/);
    assert.match(repo.cb(["main-broken", "clear", "--reason", "mended"]).stdout, /CLEARED/);
    assert.ok(!fs.existsSync(file));
    const again = repo.cb(["main-broken", "clear"]);
    assert.deepEqual([again.status, again.stdout], [0, "NOT_ARMED main-broken\n"]);
    assert.deepEqual(repo.events().map((e) => [e.event, e.scope_key]), [["arm", "base:main"], ["arm", "base:main"], ["clear", "base:main"]]);
  });
});
