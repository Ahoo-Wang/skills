import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import {
  PLUGIN, CB, SCRIPTS, TMP, write, readJson, readLines, writeLines, stubBin, GH_BROKEN, GH_SHIPS, ENV, git,
  nextRepoCount, Repo, section, NO_HOME, MERGED_PR, shippedEvent,
} from "./lib/claude-swarm-gates-helpers.mjs";

describe("record-outcome.sh -x main_regression (case 25)", () => {
  const ARGS = ["-s", "s-1", "-c", "neon-only", "-r", "opus-xhigh"];
  const record = (repo, more = ["-x", "main_regression"], env) => {
    const r = repo.run(SCRIPTS.recordOutcome, [...ARGS, ...more], env);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stdout, /^RECORDED s-1 /m);
    return r;
  };
  const outcomes = (repo, dir = repo.telemetry) => readLines(path.join(dir, "outcomes.jsonl"));
  const command = (r) => r.stderr.split("\n").find((line) => line.includes("main-broken arm --base"))?.trim();

  test("prints the command that arms main-broken.json, and leaves arming to the reader", () => {
    const repo = new Repo();
    const r = record(repo);
    assert.equal(outcomes(repo).length, 1);
    assert.equal(outcomes(repo)[0].ci_failure_class, "main_regression");
    assert.deepEqual(outcomes(repo, repo.stateDir), outcomes(repo));
    const sha = git(repo.work, "rev-parse", "--short", "origin/main");
    assert.match(r.stderr, /NOTE: main-broken\.json is not armed/);
    assert.equal(
      command(r),
      `python3 -B -I -S "${CB}" main-broken arm --base "main" --sha "${sha}" --symptom "<symptom>" --owner "<owner>"`,
    );
    assert.equal(fs.existsSync(repo.mainBroken), false);

    // The command works as printed, and then there is nothing more to say.
    assert.equal(repo.run("-c", [command(r)]).status, 0);
    const armed = fs.readFileSync(repo.mainBroken, "utf8");
    assert.equal(JSON.parse(armed).base, "main");
    assert.equal(JSON.parse(armed).sha, sha);
    const again = record(repo);
    assert.equal(again.stderr, "");
    assert.equal(outcomes(repo).length, 2);
    assert.equal(fs.readFileSync(repo.mainBroken, "utf8"), armed);
  });

  test("guesses the base from origin/HEAD, else main and the present commit", () => {
    const trunk = new Repo({ base: "trunk" });
    assert.match(command(record(trunk)), new RegExp(`--base "trunk" --sha "${git(trunk.work, "rev-parse", "--short", "origin/trunk")}"`));
    const alone = new Repo({ origin: false });
    assert.match(command(record(alone)), new RegExp(`--base "main" --sha "${git(alone.work, "rev-parse", "--short", "HEAD")}"`));
  });

  test("says nothing about other failures", () => {
    const repo = new Repo();
    for (const more of [[], ["-x", "flake"], ["-x", "lint", "-g", "false"]]) assert.equal(record(repo, more).stderr, "");
    assert.equal(fs.existsSync(repo.mainBroken), false);
  });

  test("works without HOME, and records in the repository only", () => {
    const repo = new Repo();
    assert.match(command(record(repo, undefined, NO_HOME)), /--base "main"/);
    assert.equal(outcomes(repo).length, 1);
    assert.equal(fs.existsSync(repo.stateDir), false);
  });
});

describe("record-outcome.sh: omitted metrics come from runs.jsonl", () => {
  const run = (more = {}) => ({
    ts: "2026-12-27T00:00:00Z", plugin_version: "1.0.0", repo: "sample", branch: "feat/x", slice_id: "s-1",
    tier: "T2-localized", role: "review", status: "ok", session_id: "", duration_ms: 0, session_cost_usd: 0,
    open_blocking: null, circuit_breaker: { synthetic: false }, ...more,
  });
  /** `run` without some of its fields. */
  const without = (row, ...keys) => Object.fromEntries(Object.entries(row).filter(([key]) => !keys.includes(key)));

  /** A slice with one implement session, two review sessions of which one was resumed twice, and two runs without a session. */
  const SLICE = [
    run({ role: "implement", session_id: "impl", session_cost_usd: 4.111, duration_ms: 600000 }),
    run({ session_id: "rev-a", session_cost_usd: 1.1, duration_ms: 120000, open_blocking: 3 }),
    run({ role: "rereview", session_id: "rev-a", session_cost_usd: 1.9, duration_ms: 60000, open_blocking: 2 }),
    run({ role: "rereview", session_id: "rev-a", session_cost_usd: 2.5, duration_ms: 30000, open_blocking: 0 }),
    run({ session_id: "rev-b", session_cost_usd: 0.25, duration_ms: 15000, open_blocking: 1 }),
    without(run({ session_cost_usd: 0.333, duration_ms: 9000, open_blocking: 2 }), "session_id"),
    run({ role: "architect", session_cost_usd: 0.1, duration_ms: "unknown" }),
  ];
  // 4.111 + 2.5 + 0.25 + 0.333 + 0.1 = 7.294; 834 s = 13.9 min; 5 review runs; 3 + 1 + 2 blockers.
  const FILLED = { total_claude_usd: 7.29, wall_clock_min: 13.9, review_rounds: 5, blockers_found: 6, blockers_confirmed: 0 };
  const DEFAULTS = { total_claude_usd: 0, wall_clock_min: 0, review_rounds: 1, blockers_found: 0, blockers_confirmed: 0 };

  const OTHER_SLICE = run({ slice_id: "s-2", session_id: "other", session_cost_usd: 50, duration_ms: 6000000, open_blocking: 9 });

  const withRuns = (rows) => {
    const repo = new Repo();
    writeLines(path.join(repo.telemetry, "runs.jsonl"), rows);
    return repo;
  };
  const last = (dir) => readLines(path.join(dir, "outcomes.jsonl")).at(-1);
  /** The metrics of the outcome that is recorded with these flags. */
  const metrics = (repo, more = [], env) => {
    const r = repo.run(SCRIPTS.recordOutcome, ["-s", "s-1", "-c", "neon-only", "-r", "opus-xhigh", ...more], env);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.equal(r.stderr, "");
    assert.match(r.stdout, /^RECORDED s-1 \(tier=T2-localized, v=[^)]+\) -> /);
    const row = last(repo.telemetry);
    return Object.fromEntries(Object.keys(DEFAULTS).map((key) => [key, row[key]]));
  };
  /** The metrics of review runs that took a minute each, and cost as much in sum as they found blockers. */
  const sums = (n, runs) => ({ total_claude_usd: n, wall_clock_min: runs, review_rounds: runs, blockers_found: n, blockers_confirmed: 0 });
  /** The outcome that is recorded for any slice, and what was said about it. */
  const record = (repo, slice, more = [], env) => {
    const r = repo.run(SCRIPTS.recordOutcome, ["-s", slice, "-c", "neon-only", "-r", "opus-xhigh", ...more], env);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    return { ...last(repo.telemetry), stderr: r.stderr };
  };

  test("fills cost, time, rounds and blockers, each session once, in both ledgers", () => {
    const repo = withRuns([...SLICE, OTHER_SLICE]);
    assert.deepEqual(metrics(repo), FILLED);
    assert.deepEqual(last(repo.stateDir), last(repo.telemetry));
    assert.equal(readLines(path.join(repo.stateDir, "outcomes.jsonl")).length, 1);
    assert.deepEqual(metrics(repo, ["-k", "2"]), { ...FILLED, blockers_confirmed: 2 });
  });

  test("the cost is what kpi.sh reports for the same runs", () => {
    // `cost_usd` is no field of a run: neither of the two takes it for the cost of a session.
    for (const rows of [SLICE, [...SLICE, without(run({ cost_usd: 40 }), "session_cost_usd"), run({ session_cost_usd: null, cost_usd: 40 })]]) {
      const repo = withRuns(rows);
      const { stdout } = repo.run(SCRIPTS.kpi);
      assert.equal(JSON.parse(section(stdout, "CLAUDE RECEIPT METRICS")).total_cost_usd, FILLED.total_claude_usd);
      assert.equal(metrics(repo).total_claude_usd, FILLED.total_claude_usd);
    }
  });

  test("a passed flag always wins, also with 0, and the others are still filled", () => {
    const repo = withRuns(SLICE);
    assert.deepEqual(metrics(repo, ["-u", "0", "-m", "5", "-n", "2", "-f", "3"]), {
      total_claude_usd: 0, wall_clock_min: 5, review_rounds: 2, blockers_found: 3, blockers_confirmed: 0,
    });
    assert.deepEqual(metrics(repo, ["-u", "0", "-m", "0", "-n", "1", "-f", "0"]), DEFAULTS);
    for (const [flag, value, field] of [
      ["-u", 0, "total_claude_usd"], ["-u", 1.25, "total_claude_usd"], ["-m", 0, "wall_clock_min"], ["-m", 5, "wall_clock_min"],
      ["-n", 1, "review_rounds"], ["-n", 0, "review_rounds"], ["-f", 0, "blockers_found"], ["-f", 3, "blockers_found"],
    ]) {
      assert.deepEqual(metrics(repo, [flag, String(value)]), { ...FILLED, [field]: value }, `${flag} ${value}`);
    }
  });

  test("-B adds the runs of the branch that name no slice, and nothing goes by branch without it", () => {
    const tagged = run({ session_id: "a", session_cost_usd: 1, duration_ms: 60000, open_blocking: 1 });
    const empty = run({ slice_id: "", session_id: "b", session_cost_usd: 2, duration_ms: 60000, open_blocking: 2 });
    const omitted = without(run({ session_id: "c", session_cost_usd: 4, duration_ms: 60000, open_blocking: 4 }), "slice_id");
    const elsewhere = run({ slice_id: "", branch: "feat/y", session_id: "d", session_cost_usd: 8, duration_ms: 60000, open_blocking: 8 });
    const detached = without(run({ branch: "", session_id: "e", session_cost_usd: 16, duration_ms: 60000, open_blocking: 16 }), "slice_id");
    const repo = withRuns([tagged, empty, omitted, OTHER_SLICE, elsewhere, detached]);
    assert.deepEqual(metrics(repo), sums(1, 1));
    assert.deepEqual(metrics(repo, ["-B", ""]), sums(1, 1));
    assert.deepEqual(metrics(repo, ["-B", "feat/x"]), sums(7, 3));
    assert.deepEqual(metrics(repo, ["-B", "feat/y"]), sums(9, 2));
    assert.deepEqual(metrics(repo, ["-B", "feat/x", "-u", "0"]), { ...sums(7, 3), total_claude_usd: 0 });

    // The runs of the slice count on whatever branch they were, and a branch without any run adds nothing.
    assert.deepEqual(metrics(repo, ["-B", "feat/z"]), sums(1, 1));
    assert.deepEqual(metrics(withRuns([empty, omitted])), DEFAULTS);
  });

  test("a run that names no slice counts for the one that the circuit breaker found on its branch", () => {
    const routed = (more) => run({ circuit_breaker: { synthetic: false, routing: { slice_id: "s-1", tier: "T3-cross-file", routed: "implement" } }, ...more });
    const empty = routed({ slice_id: "", session_id: "a", session_cost_usd: 1, duration_ms: 60000, open_blocking: 1 });
    const omitted = without(routed({ session_id: "b", session_cost_usd: 2, duration_ms: 60000, open_blocking: 2 }), "slice_id");
    const named = routed({ slice_id: "s-2", session_id: "c", session_cost_usd: 4, duration_ms: 60000, open_blocking: 4 });
    const repo = withRuns([empty, omitted, named]);
    assert.deepEqual(metrics(repo), sums(3, 2));
    assert.deepEqual(metrics(repo, ["-B", "feat/x"]), sums(3, 2));
    // The slice that a run names itself goes first, and -B does not take the runs of s-1 for another slice.
    for (const more of [[], ["-B", "feat/x"]]) {
      const { total_claude_usd, wall_clock_min, review_rounds, blockers_found } = record(repo, "s-2", more);
      assert.deepEqual([total_claude_usd, wall_clock_min, review_rounds, blockers_found], [4, 1, 1, 4]);
      assert.equal(record(repo, "s-3", more).total_claude_usd, 0);
    }
  });

  test("fields of another shape name neither a slice nor a branch nor a session, and cost no other run", () => {
    const minute = { session_cost_usd: 1, duration_ms: 60000, open_blocking: 1 };
    const breakers = [
      null, "s-1", 7, true, [], ["s-1"], {}, { routing: null }, { routing: "s-1" }, { routing: ["s-1"] }, { routing: {} },
      { routing: { slice_id: 7 } }, { routing: { slice_id: ["s-1"] } },
    ];
    const odd = breakers.map((circuit_breaker, i) => run({
      ...minute, circuit_breaker, slice_id: ["", null, 7, ["s-1"]][i % 4], session_id: [7, null, ["x"], { x: 1 }][i % 4],
    }));
    const nowhere = [7, null, ["feat/x"]].map((branch) => run({ ...minute, slice_id: "", branch, ts: 7, session_id: 7 }));
    const repo = withRuns([...odd, ...nowhere, run({ ...minute, session_id: "a" })]);
    assert.deepEqual(metrics(repo), sums(1, 1));
    assert.deepEqual(metrics(repo, ["-B", "feat/x"]), sums(odd.length + 1, odd.length + 1));
  });

  test("a session that is resumed for another slice costs each slice what its own runs added", () => {
    const shared = (slice_id, session_cost_usd, more = {}) => run({ slice_id, session_id: "shared", session_cost_usd, ...more });
    const costs = (rows) => {
      const repo = withRuns(rows);
      return ["s-1", "s-2"].map((slice) => record(repo, slice).total_claude_usd);
    };
    assert.deepEqual(costs([shared("s-1", 5), shared("s-2", 7)]), [5, 2]);
    assert.deepEqual(costs([shared("s-1", 3), shared("s-2", 5), shared("s-1", 8)]), [6, 2], "there and back");
    assert.deepEqual(costs([shared("s-1", 5), shared("s-1", 6), shared("s-2", 7), shared("s-2", 9)]), [6, 3], "several rounds each");
    assert.deepEqual(costs([shared("s-1", 5), shared("s-2", 4), shared("s-2", 6)]), [5, 1], "a cost that went down adds nothing");
    assert.deepEqual(costs([shared("s-1", 5), shared("", 6), shared("s-2", 7)]), [5, 1], "a run of no slice in between");
    assert.deepEqual(costs([shared("s-1", 5), shared("s-1", 50, { synthetic: true }), shared("s-2", 7)]), [5, 2], "a synthetic run");
    // The time decides what came first, and not the place in the ledger.
    const [early, late] = ["2026-12-27T00:00:00Z", "2026-12-27T01:00:00Z"];
    assert.deepEqual(costs([shared("s-2", 7, { ts: late }), shared("s-1", 5, { ts: early })]), [5, 2]);
  });

  test("warns when -w exceeds the time that was filled in, and records both as they are", () => {
    const repo = withRuns([run({ duration_ms: 600000 })]);
    const check = (where, more, wait, wall, warned) => {
      const row = record(where, "s-1", more);
      assert.deepEqual([row.review_wait_min, row.wall_clock_min], [wait, wall], `${more}`);
      if (!warned) return assert.equal(row.stderr, "", `${more}`);
      assert.match(row.stderr, /^WARN: .*\n$/, `${more}`);
      assert.ok(row.stderr.includes(`-w ${wait} exceeds the auto-filled wall_clock_min ${wall},`), row.stderr);
      assert.match(row.stderr, /pass -m <wall_min>/);
    };
    check(repo, ["-w", "30"], 30, 10, true);
    check(repo, ["-w", "10.5"], 10.5, 10, true);
    check(repo, ["-w", "10"], 10, 10, false);
    check(repo, ["-w", "0"], 0, 10, false);
    check(repo, ["-m", "40", "-w", "30"], 30, 40, false);
    check(repo, ["-w", "30", "-m", "0"], 30, 0, false); // what is passed is taken as it is
    check(new Repo(), ["-w", "30"], 30, 0, true);
    check(new Repo(), [], 0, 0, false);
  });

  test("leaves synthetic runs out", () => {
    const fake = { session_id: "fake", session_cost_usd: 30, duration_ms: 6000000, open_blocking: 7 };
    const synthetic = [run({ ...fake, synthetic: true }), run({ ...fake, circuit_breaker: { synthetic: true } })];
    assert.deepEqual(metrics(withRuns([...synthetic, ...SLICE])), FILLED);
    assert.deepEqual(metrics(withRuns(synthetic)), DEFAULTS);
    assert.deepEqual(metrics(withRuns(synthetic.map((row) => ({ ...row, slice_id: "" }))), ["-B", "feat/x"]), DEFAULTS);
    // Neither `false` nor a field of another shape makes a run synthetic.
    const real = SLICE.map((row, i) => ({ ...row, synthetic: false, circuit_breaker: [null, "open", [], {}][i % 4] }));
    assert.deepEqual(metrics(withRuns(real)), FILLED);
  });

  test("keeps the defaults without matching runs, and one round when nothing was reviewed", () => {
    const repo = new Repo();
    assert.deepEqual(metrics(repo), DEFAULTS);
    assert.equal(fs.existsSync(path.join(repo.telemetry, "runs.jsonl")), false);
    assert.deepEqual(metrics(withRuns([])), DEFAULTS);
    assert.deepEqual(metrics(withRuns([OTHER_SLICE])), DEFAULTS);
    assert.deepEqual(metrics(withRuns([SLICE[0]])), { ...DEFAULTS, total_claude_usd: 4.11, wall_clock_min: 10 });
  });

  test("skips malformed lines, and does without a ledger that cannot be read", () => {
    const repo = new Repo();
    const file = path.join(repo.telemetry, "runs.jsonl");
    const [first, ...rest] = SLICE.map((row) => JSON.stringify(row));
    const junk = ["{broken", "", "not json", "null", "42", '"text"', '[{"slice_id":"s-1"}]', first.slice(0, -5)];
    write(file, [...junk, first, ...junk, ...rest].join("\n")); // the last line has no newline
    assert.deepEqual(metrics(repo), FILLED);
    write(file, junk.join("\n"));
    assert.deepEqual(metrics(repo), DEFAULTS);

    fs.rmSync(file);
    fs.mkdirSync(path.join(file, "sub"), { recursive: true }); // jq fails on a directory
    assert.deepEqual(metrics(repo), DEFAULTS);
  });

  test("refuses unknown flags and a -B without a branch, and records nothing", () => {
    const repo = withRuns(SLICE);
    for (const more of [["-Z"], ["-B"], ["--branch", "feat/x"]]) {
      const r = repo.run(SCRIPTS.recordOutcome, ["-s", "s-1", "-c", "neon-only", "-r", "opus-xhigh", ...more]);
      assert.equal(r.status, 64, r.stdout + r.stderr);
      assert.equal(r.stdout, "");
      assert.match(r.stderr, /^Usage: record-outcome\.sh .*\[-B BRANCH\]$/m);
    }
    assert.equal(fs.existsSync(path.join(repo.telemetry, "outcomes.jsonl")), false);
  });

  test("works without HOME, and records in the repository only", () => {
    const repo = withRuns(SLICE);
    assert.deepEqual(metrics(repo, [], NO_HOME), FILLED);
    assert.deepEqual(metrics(repo, ["-B", "feat/x", "-u", "0"], NO_HOME), { ...FILLED, total_claude_usd: 0 });
    assert.deepEqual(metrics(new Repo(), [], NO_HOME), DEFAULTS);
    assert.equal(fs.existsSync(repo.stateDir), false);
  });
  test("F-06, F-09, F-12, F-14, N12.1: gateless T3 reject, multi-slice enforcement, corrupt active-slice hold, HEAD pin TOCTOU, and origin/ branch norm", () => {
    // F-06: gateless T3 slice rejected by ship-gate.sh with missing_gates
    const gateless = new Repo();
    gateless.approve();
    fs.rmSync(path.join(gateless.slices, "s-default.json"));
    gateless.slice({ slice_id: "s-t3", tier: "T3-cross-file", acceptance_gates: [] });
    writeLines(path.join(gateless.telemetry, "runs.jsonl"), [{ role: "implement", status: "ok", slice_id: "s-t3", branch: "feat/x" }]);
    const rGate = gateless.shipGate();
    gateless.assertReject(rGate, "missing_gate_evidence", { detail: "missing_gates" });

    // F-09: multi-slice branch enforces BOTH closed high-tier slice and open lower-tier slice (forbidden path & red gate)
    const multi = new Repo();
    multi.approve();
    fs.rmSync(path.join(multi.slices, "s-default.json"));
    multi.slice({ slice_id: "s-1", tier: "T2-localized", acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    multi.slice({ slice_id: "s-2", tier: "T1-trivial", forbidden_paths: ["src/**"], acceptance_gates: [{ id: "check", argv: ["false"] }] });
    multi.mustCb("test", "--gate", "unit", "--slice", "s-1");
    const rMulti = multi.shipGate();
    multi.assertReject(rMulti, "slice_scope_violation", { detail: "slice_scope_violation" });

    // F-09 & F-14: corrupt slice JSON in collab/slices holds fail-closed
    const bad = new Repo();
    bad.approve();
    write(path.join(bad.slices, "corrupt.json"), "{");
    const rBad = bad.shipGate();
    bad.assertHold(rBad, "circuit_breaker", { detail: "invalid_slice" });

    // N12.1: --slice with "branch": "origin/feat/x" normalizes cleanly
    const normed = new Repo();
    normed.approve();
    const normSlice = path.join(normed.out, "norm.json");
    write(normSlice, JSON.stringify({ slice_id: "s-norm", tier: "T2-localized", branch: "origin/feat/x", allowed_paths: ["**"] }));
    normed.seedImplement("s-norm");
    normed.assertOk(normed.shipGate(["--slice", normSlice]));

    // F-12: HEAD moving during ship-gate.sh (simulated via stub forge committing during step 9) rejects and aborts push in ship.sh
    const moved = new Repo();
    moved.approve();
    const mutatingBin = path.join(moved.out, "mut-gh");
    fs.mkdirSync(mutatingBin, { recursive: true });
    const mutGh = path.join(mutatingBin, "gh");
    write(
      mutGh,
      `#!/usr/bin/env bash
set -e
if [ "$1" = "pr" ] && [ "$2" = "list" ]; then
  echo "sneaky" > sneaky.txt
  git add sneaky.txt
  git -c user.name=t -c user.email=t@t commit -qm "unreviewed mid-gate commit"
  echo "[]"
  exit 0
fi
exec "${GH_SHIPS}/gh" "$@"
`,
    );
    fs.chmodSync(mutGh, 0o755);
    const beforePushSha = git(moved.work, "rev-parse", "HEAD");
    const rShip = moved.ship([], { PATH: `${mutatingBin}:${ENV.PATH}` });
    assert.equal(rShip.status, 1, rShip.stdout + rShip.stderr);
    assert.match(rShip.stderr, /HEAD moved during ship-gate\.sh/);
    const remoteRef = git(moved.work, "ls-remote", "origin", "refs/heads/feat/x");
    assert.equal(remoteRef, "", "unapproved commit must never be pushed");
    assert.notEqual(git(moved.work, "rev-parse", "HEAD"), beforePushSha);
  });

  test("F-20 & PIN_BRANCH: multi-slice union scope, merged closed slice exclusion, explicit --slice strictness, and same-commit branch switch abort", () => {
    // F-20 Case 1: disjoint allowed_paths across two slices on one branch succeed via check-union; forbidden in either rejects naming slice; explicit --slice stays strict
    const union = new Repo();
    write(path.join(union.work, "src/a/one.py"), "a = 1\n");
    write(path.join(union.work, "src/b/two.py"), "b = 1\n");
    union.commit();
    union.approve({}, { defaultSlice: false });
    const s1 = union.slice({
      slice_id: "s-a", tier: "T2-localized", allowed_paths: ["src/a/**", "src/app.py"],
      forbidden_paths: ["src/b/secret.py"], acceptance_gates: [{ id: "ga", argv: ["true"] }],
    });
    union.slice({
      slice_id: "s-b", tier: "T2-localized", allowed_paths: ["src/b/**"],
      acceptance_gates: [{ id: "gb", argv: ["true"] }],
    });
    union.mustCb("test", "--gate", "ga", "--slice", "s-a");
    union.mustCb("test", "--gate", "gb", "--slice", "s-b");
    // Nobody has touched either slice yet, so the ledger is asked for the newest one first, and the last one asked is current.
    union.assertOk(union.shipGate(), { slice_id: "s-a", tier: "T2-localized" });

    // Explicit --slice s-a.json acts as an additional strict restriction (rejects src/b/two.py and names slice)
    const strict = union.shipGate(["--slice", s1]);
    union.assertReject(strict, "slice_scope_violation", { detail: "slice_scope_violation" });
    assert.match(strict.stderr, /s-a/);
    assert.match(strict.stderr, /OUTSIDE_ALLOWED_PATHS: src\/b\/two\.py/);

    // Forbidden path in s-a still blocks even when s-b allows src/b/**
    write(path.join(union.work, "src/b/secret.py"), "k = 1\n");
    union.commit();
    union.approve({}, { defaultSlice: false });
    union.mustCb("test", "--gate", "ga", "--slice", "s-a");
    union.mustCb("test", "--gate", "gb", "--slice", "s-b");
    const forbid = union.shipGate();
    union.assertReject(forbid, "slice_scope_violation", { detail: "slice_scope_violation" });
    assert.match(forbid.stderr, /FORBIDDEN_PATH: src\/b\/secret\.py \(slice s-a /);

    // F-20 Case 2: reused branch name after PR #1 merged into main excludes already-merged closed s-1
    const reused = new Repo();
    reused.slice({ slice_id: "s-old", tier: "T2-localized", allowed_paths: ["src/app.py"], acceptance_gates: [{ id: "old", argv: ["false"] }] });
    reused.approve({}, { defaultSlice: false });
    // Merge feat/x into main & push origin/main, then advance feat/x with new slice s-new touching only src/new.py
    git(reused.work, "checkout", "-q", "main");
    git(reused.work, "merge", "-q", "--ff-only", "feat/x");
    git(reused.work, "push", "-q", "origin", "main");
    git(reused.work, "checkout", "-q", "feat/x");
    write(path.join(reused.work, "src/new.py"), "n = 1\n");
    reused.commit();
    reused.slice({ slice_id: "s-new", tier: "T2-localized", allowed_paths: ["src/new.py"], acceptance_gates: [{ id: "new", argv: ["true"] }] });
    reused.mustCb("test", "--gate", "new", "--slice", "s-new");
    reused.approve({}, { defaultSlice: false });
    reused.assertOk(reused.shipGate(), { slice_id: "s-new", tier: "T2-localized" });

    // Neon R2 minor 2 (PIN_BRANCH): switching to another branch at the exact same commit SHA during ship-gate.sh aborts push
    const switched = new Repo();
    switched.approve();
    git(switched.work, "branch", "feat/other-same-sha");
    const switchBin = path.join(switched.out, "switch-gh");
    fs.mkdirSync(switchBin, { recursive: true });
    write(
      path.join(switchBin, "gh"),
      `#!/usr/bin/env bash
set -e
if [ "$1" = "pr" ] && [ "$2" = "list" ]; then
  git checkout -q feat/other-same-sha
  echo "[]"
  exit 0
fi
exec "${GH_SHIPS}/gh" "$@"
`,
    );
    fs.chmodSync(path.join(switchBin, "gh"), 0o755);
    const rSwitch = switched.ship([], { PATH: `${switchBin}:${ENV.PATH}` });
    assert.equal(rSwitch.status, 1, rSwitch.stdout + rSwitch.stderr);
    assert.match(rSwitch.stderr, /HEAD moved during ship-gate\.sh/);
    assert.equal(git(switched.work, "ls-remote", "origin", "refs/heads/feat/other-same-sha"), "");
    assert.equal(git(switched.work, "ls-remote", "origin", "refs/heads/feat/x"), "");
  });

  test("F-30/R3-1 & F-31: ship-gate.sh holds with slice_missing after merge+reuse without new slice, catches empty-branch approval, and reopens via slice-init --force", () => {
    // Sub-case A: merge PR #1 into main, commit new prod code on reused branch without a new slice -> ship-gate.sh HOLDs (slice_missing)
    const reused = new Repo();
    reused.slice({ slice_id: "s-1", tier: "T2-localized", allowed_paths: ["src/app.py"] });
    reused.approve({}, { defaultSlice: false });
    git(reused.work, "checkout", "-q", "main");
    git(reused.work, "merge", "-q", "--ff-only", "feat/x");
    git(reused.work, "push", "-q", "origin", "main");
    git(reused.work, "checkout", "-q", "feat/x");
    write(path.join(reused.work, "src/followup.py"), "y = 1\n");
    reused.commit();
    // First confirm preflight itself refuses review with slice_missing (exit 76)
    const preMiss = reused.cb(
      "preflight", "--role", "review", "--branch", "feat/x", "--base", "origin/main",
      "--session-id", "sid-miss", "--ticket", path.join(reused.out, "t-miss.json"), "--receipt", path.join(reused.out, "r-miss.json"),
    );
    assert.equal(preMiss.status, 76, preMiss.stdout + preMiss.stderr);
    assert.match(preMiss.stderr, /rule=slice_missing/);
    // Even with a valid recorded receipt from another branch, ship-gate.sh step 7 MUST HOLD with slice_missing
    reused.approveElsewhere();
    const rMissing = reused.shipGate();
    reused.assertHold(rMissing, "slice_missing", { detail: "slice_missing" });
    assert.match(rMissing.stdout, /rule=slice_missing/);

    // Variant A: overwriting s-1 via slice-init --force reopens it and enforces its new scope/gates
    reused.mustCb("slice-init", "--force", "--id", "s-1", "--tier", "T2-localized", "--allowed", "src/followup.py", "--gate", "check=false");
    const rReopened = reused.shipGate();
    reused.assertReject(rReopened, "missing_gate_evidence", { detail: "missing" });
    reused.mustCb("slice-init", "--force", "--id", "s-1", "--tier", "T2-localized", "--allowed", "src/followup.py", "--gate", "check=true");
    reused.mustCb("test", "--gate", "check", "--slice", "s-1");
    reused.assertOk(reused.shipGate(), { slice_id: "s-1", tier: "T2-localized" });

    // Sub-case B: approved review on empty branch (HEAD == main) does NOT close s-1; subsequent forbidden_paths commit is rejected
    const emptyBr = new Repo();
    git(emptyBr.work, "reset", "-q", "--hard", "main");
    emptyBr.slice({
      slice_id: "s-empty", tier: "T2-localized", allowed_paths: ["**"], forbidden_paths: ["secrets/**"],
      acceptance_gates: [{ id: "g1", argv: ["false"] }],
    });
    emptyBr.approve({}, { defaultSlice: false });
    write(path.join(emptyBr.work, "secrets/prod.env"), "SECRET=1\n");
    emptyBr.commit();
    emptyBr.approve({}, { defaultSlice: false });
    const rForbid = emptyBr.shipGate();
    emptyBr.assertReject(rForbid, "slice_scope_violation", { detail: "slice_scope_violation" });
  });

  test("QF-01, QF-02, QF-03: ship-gate.sh missing T3 contract hold, dirty ignored submodule reject, submodule scope violation, and diff.relative from subdir", () => {
    const SLICE_CHECK = path.join(PLUGIN, "skills/claude-collab/scripts/slice-check.py");

    // QF-01: routed T3 slice deleted + T1 slice added -> ship-gate.sh HOLDs with missing_contract; override clears it
    const qf1 = new Repo();
    qf1.slice({
      slice_id: "s-t3", tier: "T3-cross-file", allowed_paths: ["src/**"], forbidden_paths: ["secrets/**"],
      acceptance_gates: [{ id: "unit", argv: ["true"] }],
    });
    // Record a real implement run so s-t3 is routed in state
    const implTicket = path.join(qf1.out, "t-impl.json");
    const implReceipt = path.join(qf1.out, "r-impl.json");
    qf1.mustCb("preflight", "--role", "implement", "--branch", "feat/x", "--slice", "s-t3", "--base", "origin/main", "--session-id", "sid-impl", "--ticket", implTicket, "--receipt", implReceipt);
    write(implReceipt, JSON.stringify({
      receipt_version: 2, role: "implement", status: "ok", cli_exit_code: 0, verdict: null,
      session_id: "sid-impl", session_origin_role: "implement", model: "claude-opus-5-6", actual_models: ["claude-opus-5-6"],
      effort: "xhigh", branch: "feat/x", slice_id: "s-t3", tier: "T3-cross-file",
    }));
    qf1.mustCb("record", "--ticket", implTicket, "--subject", git(qf1.work, "rev-parse", "HEAD^{tree}"), "--receipt", implReceipt);
    qf1.approve({}, { defaultSlice: false });
    fs.rmSync(path.join(qf1.slices, "s-t3.json"));
    qf1.slice({ slice_id: "s-t1", tier: "T1-trivial", allowed_paths: ["**"] });

    const holdMissing = qf1.shipGate();
    qf1.assertHold(holdMissing, "missing_contract", { detail: "missing_contract" });
    assert.match(holdMissing.stdout, /HOLD: missing T3\/T4 slice contract\(s\): s-t3/);

    qf1.mustCb("override", "--scope", "branch:feat/x", "--slice", "s-t3", "--reason", "owner retired");
    qf1.assertOk(qf1.shipGate(), { slice_id: "s-t1", tier: "T1-trivial" });

    // QF-02 & QF-03: submodule with ignore=all + diff.ignoreSubmodules=all
    const subRepo = new Repo();
    const subOrigin = path.join(TMP, `gates-sub-origin-${nextRepoCount()}`);
    fs.mkdirSync(subOrigin, { recursive: true });
    git(subOrigin, "init", "-q", "-b", "main");
    write(path.join(subOrigin, "mod.py"), "v = 1\n");
    git(subOrigin, "add", "-A");
    git(subOrigin, "commit", "-qm", "init sub");

    git(subRepo.work, "checkout", "-q", "main");
    git(subRepo.work, "-c", "protocol.file.allow=always", "submodule", "add", "-q", subOrigin, "vendor/sub");
    git(subRepo.work, "config", "-f", ".gitmodules", "submodule.vendor/sub.ignore", "all");
    git(subRepo.work, "add", "-A");
    git(subRepo.work, "commit", "-qm", "add ignored submodule on main");
    git(subRepo.work, "push", "-q", "origin", "main");
    git(subRepo.work, "checkout", "-q", "feat/x");
    git(subRepo.work, "rebase", "-q", "origin/main");
    git(subRepo.work, "config", "diff.ignoreSubmodules", "all");

    subRepo.slice({
      slice_id: "s-sub", tier: "T2-localized", allowed_paths: ["src/**"], forbidden_paths: ["vendor/**"],
    });
    subRepo.approve({}, { defaultSlice: false });

    // QF-02: uncommitted edit inside ignored submodule is rejected as dirty_worktree
    write(path.join(subRepo.work, "vendor/sub/mod.py"), "v = 999\n");
    assert.equal(git(subRepo.work, "status", "--porcelain"), "");
    const dirtySub = subRepo.shipGate();
    subRepo.assertReject(dirtySub, "dirty_worktree");
    git(path.join(subRepo.work, "vendor/sub"), "checkout", "--", "mod.py");

    // QF-03a: committed submodule pointer bump into forbidden vendor/** is caught by ship-gate.sh AND slice-check.py check-run
    const snapFile = path.join(subRepo.out, "before-snap.json");
    const beforeHead = git(subRepo.work, "rev-parse", "HEAD");
    const slicePath = path.join(subRepo.slices, "s-sub.json");
    assert.equal(spawnSync("python3", ["-B", "-I", "-S", SLICE_CHECK, "snapshot", subRepo.work, slicePath, snapFile], { env: ENV }).status, 0);

    write(path.join(subOrigin, "mod.py"), "v = 2\n");
    git(subOrigin, "add", "-A");
    git(subOrigin, "commit", "-qm", "bump sub");
    const newSubSha = git(subOrigin, "rev-parse", "HEAD");
    git(path.join(subRepo.work, "vendor/sub"), "-c", "protocol.file.allow=always", "fetch", "-q", "origin", "main");
    git(path.join(subRepo.work, "vendor/sub"), "checkout", "-q", newSubSha);
    git(subRepo.work, "update-index", "--cacheinfo", `160000,${newSubSha},vendor/sub`);
    git(subRepo.work, "commit", "-qm", "bump vendor/sub");

    const checkRun = spawnSync("python3", ["-B", "-I", "-S", SLICE_CHECK, "check-run", subRepo.work, snapFile, beforeHead, slicePath], { env: ENV, encoding: "utf8" });
    assert.equal(checkRun.status, 2, checkRun.stdout + checkRun.stderr);
    assert.match(checkRun.stderr, /FORBIDDEN_PATH: vendor\/sub/);

    subRepo.approve({}, { defaultSlice: false });
    const subForbid = subRepo.shipGate();
    subRepo.assertReject(subForbid, "slice_scope_violation", { detail: "slice_scope_violation" });

    // QF-03b: ship-gate.sh invoked from a subdirectory with diff.relative=true still enforces scope on files outside that subdir
    const relRepo = new Repo();
    write(path.join(relRepo.work, "sub/ok.py"), "a = 1\n");
    write(path.join(relRepo.work, "outside/secret.py"), "s = 1\n");
    relRepo.commit();
    git(relRepo.work, "config", "diff.relative", "true");
    relRepo.slice({ slice_id: "s-rel", tier: "T2-localized", allowed_paths: ["sub/**", "src/**"] });
    relRepo.approve({}, { defaultSlice: false });
    const fromSub = spawnSync("/bin/bash", [SCRIPTS.shipGate, "--local-only", "main", relRepo.receipt], {
      cwd: path.join(relRepo.work, "sub"),
      env: { ...ENV, AHOO_SWARM_STATE_DIR: relRepo.stateDir },
      encoding: "utf8",
    });
    assert.equal(fromSub.status, 1, fromSub.stdout + fromSub.stderr);
    assert.match(fromSub.stderr, /OUTSIDE_ALLOWED_PATHS: outside\/secret\.py/);
  });

  test("Wave 2 R2 (F-02 & F-22): ship-gate.sh strips GIT_GRAFT_FILE and fetches base with explicit refspec", () => {
    // F-02: GIT_GRAFT_FILE cannot hide an intermediate secret commit from ship-gate.sh / leak-scan.sh
    {
      const repo = new Repo();
      const ghTok = ["gh", "p_", "X9w8E7r6T5y4U3i2O1p0A9s8D7f6G5h4J3k2"].join("");
      const mainSha = git(repo.work, "rev-parse", "refs/remotes/origin/main");
      write(path.join(repo.work, "src/app.py"), `TOKEN = "${ghTok}"\n`);
      repo.commit("add secret");
      write(path.join(repo.work, "src/app.py"), "x = 2\n");
      repo.commit("remove secret");
      repo.approve();
      const headSha = git(repo.work, "rev-parse", "HEAD");
      const graft = path.join(repo.out, "f02.graft");
      write(graft, `${headSha} ${mainSha}\n`);
      const r = repo.shipGate([], { GIT_GRAFT_FILE: graft });
      repo.assertReject(r, "leak_scan_failed");
    }

    // F-22: non-matching remote.origin.fetch refspec still updates refs/remotes/origin/main via explicit refspec
    {
      const repo = new Repo();
      const ghTok = ["gh", "p_", "Y9w8E7r6T5y4U3i2O1p0A9s8D7f6G5h4J3k2"].join("");
      write(path.join(repo.work, "src/app.py"), `TOKEN = "${ghTok}"\n`);
      repo.commit("secret on branch");
      repo.approve();
      const realMain = git(repo.work, "rev-parse", "refs/remotes/origin/main");
      const headSha = git(repo.work, "rev-parse", "HEAD");
      // Tamper remote.origin.fetch so `git fetch origin main` wouldn't update refs/remotes/origin/main,
      // and pin refs/remotes/origin/main to HEAD.
      git(repo.work, "config", "remote.origin.fetch", "+refs/heads/zz:refs/remotes/origin/zz");
      git(repo.work, "update-ref", "refs/remotes/origin/main", headSha);
      assert.equal(git(repo.work, "rev-parse", "refs/remotes/origin/main"), headSha);
      const r = repo.shipGate();
      // ship-gate.sh explicit refspec fetch resets refs/remotes/origin/main to realMain and catches the leak
      assert.equal(git(repo.work, "rev-parse", "refs/remotes/origin/main"), realMain);
      repo.assertReject(r, "leak_scan_failed");
    }
  });
});

describe("Wave 3 S4: outcomes, retrospective, KPIs and claims", () => {
  // `repo` is what record-outcome.sh calls the repositories of these tests.
  const outcome = (more = {}) => ({
    ts: "2026-12-27T00:00:00Z", plugin_version: "1.0.0", repo: "work", slice_id: "s-1", tier: "T2-localized", pr: 0,
    impl_combo: "neon+opus-xhigh", reviewer_combo: "opus-xhigh", review_rounds: 1, blockers_found: 0, blockers_confirmed: 0,
    first_push_green: true, ci_failure_class: "none", escaped_defect: false, escaped_defects: 0, dirty_conflict: false,
    review_wait_min: 0, wall_clock_min: 1, total_claude_usd: 1, conflict_files: [], note: "", ...more,
  });
  const run = (more = {}) => ({
    ts: "2026-12-27T00:00:00Z", plugin_version: "1.0.0", repo: "work", branch: "feat/x", tier: "T2-localized", role: "review",
    model: "claude-opus-5-6", status: "ok", session_id: "", session_cost_usd: 1, duration_ms: 1000, ...more,
  });
  const synced = (more = {}) => ({
    ts: "2026-12-27T00:00:00Z", repo: "work", forge: "github", pr: 1, branch: "feat/x", tier: "T2-localized", commits_count: 1,
    ship_holds: 0, review_rounds: 1, total_claude_usd: 1, first_push_green_inferred: true, ...more,
  });
  const list = (n, make) => Array.from({ length: n }, (_, i) => make(i));
  const withLedgers = (ledgers, dir = "telemetry") => {
    const repo = new Repo();
    for (const [name, rows] of Object.entries(ledgers)) writeLines(path.join(repo[dir], `${name}.jsonl`), rows);
    return repo;
  };
  const passes = (repo, script, args = [], env) => {
    const r = repo.run(script, args, env);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    return r;
  };
  /** Both JSON blocks of section 0 of a report in one object. */
  const alerts = (r) => Object.assign({}, ...section(r.stdout, "0. ANOMALY").match(/^\{\n[^]*?^\}$/gm).map((text) => JSON.parse(text)));

  test("W3-R17-01: record-outcome.sh leaves unknown what nobody has said, knows two long flags, and writes nothing on a bad value", () => {
    const FLAGS = ["-s", "s-1", "-c", "neon+opus-xhigh", "-r", "opus-xhigh"];
    const repo = new Repo();
    for (const [more, first_push_green, escaped_defect, escaped_defects] of [
      [[], null, null, null],
      [["-g", "true", "-e", "false"], true, false, 0],
      [["-g", "false", "-e", "true"], false, true, 1],
      [["-e", "0"], null, false, 0],
      [["-e", "3"], null, true, 3],
      [["--first-push-green", "true", "--escaped-defects", "2"], true, true, 2],
      [["--first-push-green=false", "--escaped-defects=0"], false, false, 0],
      [["--escaped-defects", "false", "-N", "--not-a-flag"], null, false, 0], // what a flag is given is no flag
    ]) {
      passes(repo, SCRIPTS.recordOutcome, [...FLAGS, ...more]);
      const row = readLines(path.join(repo.telemetry, "outcomes.jsonl")).at(-1);
      assert.deepEqual(
        [row.first_push_green, row.escaped_defect, row.escaped_defects, "escape_resolution" in row],
        [first_push_green, escaped_defect, escaped_defects, false],
        `${more}`,
      );
      assert.deepEqual(readLines(path.join(repo.stateDir, "outcomes.jsonl")).at(-1), row);
    }
    passes(repo, SCRIPTS.recordOutcome, [...FLAGS, "-R", "fixed in PR #99"]);
    assert.equal(readLines(path.join(repo.telemetry, "outcomes.jsonl")).at(-1).escape_resolution, "fixed in PR #99");

    const untouched = new Repo();
    for (const more of [
      ["-g", "yes"], ["-g", ""], ["-g"], ["-e", "-1"], ["-e", "1.5"], ["-e", "01"], ["-e", "yes"], ["-n", "1.5"], ["-p", "#7"],
      ["-f", "-2"], ["-k", ""], ["-d", "maybe"], ["-w", "-1"], ["-m", "1e3"], ["-u", ".5"], ["-u", "5."],
      ["--foo"], ["--foo", "bar"], ["--first-push-green"], ["--first-push-green=yes"], ["--escaped-defects=-1"], ["stray"], ["--"],
    ]) {
      const r = untouched.run(SCRIPTS.recordOutcome, [...FLAGS, ...more]);
      assert.equal(r.status, 64, `${more}: ${r.stdout}${r.stderr}`);
      assert.equal(r.stdout, "", `${more}`);
      assert.match(r.stderr, /^Usage: record-outcome\.sh /m, `${more}`);
    }
    assert.equal(fs.existsSync(untouched.telemetry), false);
    assert.equal(fs.existsSync(untouched.stateDir), false);
  });

  test("W3-R17-02: retro.sh takes first-push greens from the forge, and from the outcomes only while the forge is silent", () => {
    const fpg = (ledgers) => {
      const { first_push_green_source, last10_first_push_green_pct, low_first_push_green_alert } = alerts(passes(withLedgers(ledgers), SCRIPTS.retro));
      return [first_push_green_source, last10_first_push_green_pct, low_first_push_green_alert];
    };
    const outcomes = list(10, () => outcome());
    const half = list(10, (i) => synced({ pr: i, first_push_green_inferred: i % 2 === 0 }));
    const silent = list(3, (i) => synced({ pr: 100 + i, first_push_green_inferred: null }));
    assert.deepEqual(fpg({ outcomes, synced_prs: [...half, ...silent] }), ["synced_prs", 50, true]);
    assert.deepEqual(fpg({ synced_prs: half }), ["synced_prs", 50, true], "without any outcome");
    assert.deepEqual(fpg({ outcomes, synced_prs: half.slice(0, 4) }), ["synced_prs", 50, false], "too few to be alarmed");
    assert.deepEqual(fpg({ outcomes, synced_prs: silent }), ["outcomes", 100, false]);
    assert.deepEqual(fpg({ outcomes }), ["outcomes", 100, false]);

    // What nobody knows counts neither way, there as here.
    const unknown = list(6, () => outcome({ first_push_green: null }));
    assert.deepEqual(fpg({ outcomes: unknown }), ["outcomes", null, false]);
    assert.deepEqual(fpg({ outcomes: [outcome(), outcome({ first_push_green: false }), ...unknown] }), ["outcomes", 50, false]);
    const r = passes(withLedgers({ outcomes: [outcome(), ...unknown, outcome({ impl_combo: "opus-arch+opus-xhigh", first_push_green: null })] }), SCRIPTS.retro);
    assert.deepEqual(
      JSON.parse(section(r.stdout, "1. ")).map((row) => [row.combo, row.slices, row.first_push_green_pct]),
      [["neon+opus-xhigh", 7, 100], ["opus-arch+opus-xhigh", 1, null]],
    );
    assert.deepEqual(JSON.parse(section(r.stdout, "2. ")).map((row) => row.first_push_green_pct), [100]);

    // One sync appends its PRs as the forge lists them, the newest one first. The last ten are those that merged last.
    const newestFirst = list(15, (i) => synced({
      pr: 50 - i, ts: `2026-12-27T${String(20 - i).padStart(2, "0")}:00:00Z`, first_push_green_inferred: i < 10,
    }));
    assert.deepEqual(fpg({ synced_prs: newestFirst }), ["synced_prs", 100, false]);
  });

  test("W3-R17-03: an escaped defect does not grow old, and counts until record-outcome.sh -R settles it", () => {
    const old = outcome({ slice_id: "s-escaped", escaped_defect: true, escaped_defects: 1 });
    const repo = withLedgers({ outcomes: [old, ...list(20, (i) => outcome({ slice_id: `s-${i}` }))] });
    const state = () => {
      const { unresolved_escapes, escaped_defects_alert, escaped_defects_count, escaped_defects_recent_count } = alerts(passes(repo, SCRIPTS.retro));
      return [unresolved_escapes, escaped_defects_alert, escaped_defects_count, escaped_defects_recent_count];
    };
    assert.deepEqual(state(), [1, true, 1, 0]);
    let r = repo.run(SCRIPTS.retro, ["--strict"]);
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(r.stderr, /^STRICT_BREACH: 1 unresolved escaped defect\(s\)/m);

    passes(repo, SCRIPTS.recordOutcome, ["-s", "s-escaped", "-c", "neon+opus-xhigh", "-r", "opus-xhigh", "-R", "fixed in PR #99"]);
    assert.deepEqual(state(), [0, false, 1, 0]);
    r = repo.run(SCRIPTS.retro, ["--strict"]);
    assert.equal(r.status, 0, r.stdout + r.stderr);
  });

  test("W3-R17-04: retro.sh --compare-versions wants ten canary slices and known first pushes, but no number of slices to roll back an escape", () => {
    const verdict = (outcomes) => {
      const r = passes(withLedgers({ outcomes }), SCRIPTS.retro, ["--compare-versions", "1.0.0", "1.1.0"]);
      const compared = JSON.parse(section(r.stdout, "5. CANARY VERSION COMPARISON"));
      return [compared.canary.slices, compared.verdict];
    };
    const baseline = (more = {}) => list(10, (i) => outcome({ slice_id: `b-${i}`, ...more }));
    const canary = (n, more = () => ({})) => list(n, (i) => outcome({ slice_id: `c-${i}`, plugin_version: "1.1.0", ...more(i) }));
    const TOO_FEW = "INSUFFICIENT_DATA (need >=10 canary slices)";
    const UNKNOWN = "INSUFFICIENT_DATA (need known first_push_green for baseline and canary)";
    const PROMOTE = "PROMOTE_ELIGIBLE (passes lexicographic quality-first checks)";

    assert.deepEqual(verdict([...baseline(), ...canary(9)]), [9, TOO_FEW]);
    assert.deepEqual(verdict([...baseline(), ...canary(9), ...canary(3)]), [9, TOO_FEW], "a slice counts once");
    assert.deepEqual(verdict([...baseline(), ...canary(10)]), [10, PROMOTE]);
    assert.deepEqual(verdict([...baseline(), ...canary(9), outcome({ slice_id: "", plugin_version: "1.1.0" })]), [10, PROMOTE]);
    assert.deepEqual(verdict(canary(10)), [10, UNKNOWN], "no baseline");
    assert.deepEqual(verdict([...baseline({ first_push_green: null }), ...canary(10)]), [10, UNKNOWN]);
    assert.deepEqual(verdict([...baseline(), ...canary(10, () => ({ first_push_green: null }))]), [10, UNKNOWN]);
    const [slices, regressed] = verdict([...baseline(), ...canary(10, (i) => ({ first_push_green: i > 0 }))]);
    assert.equal(slices, 10);
    assert.match(regressed, /^ROLLBACK_RECOMMENDED \(Tier 1 regression/);
    for (const n of [1, 10]) {
      const [, escaped] = verdict([...baseline(), ...canary(n, (i) => (i ? {} : { escaped_defect: true, escaped_defects: 1 }))]);
      assert.match(escaped, /^ROLLBACK_RECOMMENDED \(Tier 0 safety floor breached/, `${n} canary slice(s)`);
    }
  });

  test("W3-R17-05: sync-outcomes.sh asks for 25 PRs, and leaves the commits out above 40 on GitHub", () => {
    const { commits, ...bare } = MERGED_PR;
    const bin = stubBin(
      "bin-gh-limit",
      "gh",
      `case "$1 $2" in
  "pr list")
    echo "$*" >"$GH_ARGS"
    case "$*" in
      *commits*) echo '${JSON.stringify([{ ...bare, commits }])}' ;;
      *) echo '${JSON.stringify([bare])}' ;;
    esac ;;
  "repo view") echo "org/repo" ;;
  *) exit 1 ;;
esac`,
    );
    for (const [args, limit, commitsCount] of [[["main"], 25, 1], [["main", "40"], 40, 1], [["main", "60"], 60, null]]) {
      const repo = withLedgers({ ship_events: [shippedEvent()] });
      const file = path.join(repo.out, "gh-args");
      const r = passes(repo, SCRIPTS.syncOutcomes, args, { PATH: `${bin}:${ENV.PATH}`, GH_ARGS: file });
      const asked = fs.readFileSync(file, "utf8");
      assert.match(asked, new RegExp(`--limit ${limit} `));
      assert.match(asked, /--json number,headRefName,headRefOid,mergedAt,/);
      assert.equal(asked.includes("commits"), commitsCount !== null, asked);
      if (commitsCount === null) assert.match(r.stderr, /^NOTE: .*commits.*limit 60 > 40/m);
      else assert.doesNotMatch(r.stderr, /NOTE/);
      const [row] = readLines(path.join(repo.telemetry, "synced_prs.jsonl"));
      assert.deepEqual([row.pr, row.commits_count, row.first_push_green_inferred], [5, commitsCount, true]);
    }
  });

  test("W3-R18-01: cost and cache are told, but alarm nobody and set no cap", () => {
    const repo = withLedgers({
      runs: list(60, (i) => run({
        role: "rereview", session_id: `sid-${i}`, session_cost_usd: 90, cache_hit_pct: 10, resume_gap_sec: 60,
        cache_read_tokens: 10, cache_creation_tokens: 80, input_tokens: 10,
      })),
      outcomes: [outcome({ review_rounds: 9, blockers_confirmed: 1, total_claude_usd: 900 })],
    });
    const report = passes(repo, SCRIPTS.retro);
    assert.match(report.stdout, /^anomalies_detected=0$/m);
    assert.equal(alerts(report).low_cache_hit_info, true);
    assert.doesNotMatch(report.stdout, /recommended_cap_usd|RECOMMENDED CAP|low_cache_hit_alert/);
    assert.deepEqual(JSON.parse(section(report.stdout, "4. PER-ROLE COST")).map((row) => [row.role, row.sessions, row.session_p95_usd]), [["rereview", 60, 90]]);

    const { stdout } = passes(repo, SCRIPTS.kpi);
    const runs = JSON.parse(section(stdout, "CLAUDE RECEIPT METRICS"));
    assert.deepEqual(runs.informational, { rereview_cache_hit_pct: 10 });
    const delivery = JSON.parse(section(stdout, "SLICE DELIVERY OUTCOMES"));
    assert.deepEqual(delivery.informational, { avg_review_rounds: 9, cost_per_confirmed_blocker_usd: 900 });
    for (const key of ["rereview_cache_hit_pct", "avg_review_rounds", "cost_per_confirmed_blocker_usd"]) {
      assert.equal(key in runs || key in delivery, false, key);
    }
  });

  test("W3-R20-01: ship-gate.sh holds what another branch has claimed, also under --local-only", () => {
    const repo = new Repo();
    repo.approve();
    repo.assertOk(repo.shipGate());
    const claims = path.join(repo.git, "collab/claims");
    assert.equal(fs.existsSync(claims), false, "the gate makes no directory");

    const now = Math.floor(Date.now() / 1000);
    const claim = (more = {}) => write(path.join(claims, "core/claim.json"), typeof more === "string" ? more : JSON.stringify({
      bucket: "core", owner: "lane-2", branch: "feat/y", acquired_at: now - 60, expires_at: now + 3600, paths: ["src/**"], ...more,
    }));
    const LOCAL = [["--local-only"], { PATH: `${GH_BROKEN}:${ENV.PATH}` }];
    for (const gate of [[], LOCAL]) {
      for (const paths of [["src/**"], ["docs/**", "src/app.py"], ["src"], ["**"]]) {
        claim({ paths });
        const r = repo.shipGate(...gate);
        repo.assertHold(r, "claim_conflict", { detail: "claim_conflict", slice_id: "s-default" });
        assert.match(r.stdout, /^HOLD: claim_conflict\nCLAIM_CONFLICT bucket=core owner=lane-2 branch=feat\/y path=src\/app\.py$/m);
      }
      for (const [name, more] of [
        ["expired", { expires_at: now - 1 }],
        ["of this branch", { branch: "feat/x" }],
        ["of this branch by its full name", { branch: "refs/heads/feat/x" }],
        ["other paths", { paths: ["docs/**", "src/*/app.py"] }],
        ["no paths", { paths: [] }],
      ]) {
        claim(more);
        const r = repo.shipGate(...gate);
        assert.equal(r.status, 0, `${name}: ${r.stdout}${r.stderr}`);
        repo.assertOk(r);
      }
      for (const [name, text] of [["torn", '{"bucket":"co'], ["no object", "[]"], ["paths", { paths: "src/**" }], ["pattern", { paths: ["../src"] }]]) {
        claim(text);
        const r = repo.shipGate(...gate);
        repo.assertHold(r, "claim_unreadable", { detail: "claim_unreadable" });
        assert.match(r.stderr, /^ERROR: unreadable claim file: .*\/core\/claim\.json$/m, name);
      }
      // A lock that nobody has filled in yet names no path.
      fs.rmSync(path.join(claims, "core/claim.json"));
      const orphaned = repo.shipGate(...gate);
      repo.assertOk(orphaned);
      assert.match(orphaned.stderr, /^NOTE: orphaned claim lock without claim\.json: core$/m);
    }
  });

  test("F4: two claims overlap when some path is matched by both, wherever their wildcards stand", () => {
    const pairs = {
      true: [
        ["src/**", "*/foo.ts"], ["*/config.json", "app/*.json"], ["*/src/**", "app/**"], ["src-*/x", "src-a/**"], ["*/a*", "*/*b"],
        ["*.ts", "index.*"], ["*.json", "package.*"], ["*/package.json", "packages/**"], ["a**/b", "ab"], ["[!a]x", "bx"],
        ["app/[id]/page.ts", "app/i/*.ts"], ["app/[id]/page.ts", "*/[id]/page.ts"], ["[post-id].ts", "*.ts"], ["*/src/", "app/src/a/b.py"],
        // No file is matched by both, but one is about the very directory of the other.
        ["src/*", "src/api/**"], ["src-*", "src-a/**"],
      ],
      false: [
        ["*.json", "src/api/**"], ["src/**", "docs/**"], ["*.ts", "*.py"], ["*.json", "*/src/**"], ["*/b", "a/b/c"], ["[!a]x", "ax"],
        ["[post-id].ts", "p.ts"], ["[ab]/x", "c/*"], ["src-*/x", "docs-*/**"],
      ],
    };
    // And for patterns that nobody has picked: what slice-check.py matches with both has to be found.
    const code = `
import importlib.util, itertools, json, random, sys
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("claim_check", sys.argv[1])
cc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cc)
compiled = lambda text: cc.slice_check.CompiledPattern(text, is_forbidden=False)
picked = {said: [[cc.overlaps(compiled(a), compiled(b)), cc.overlaps(compiled(b), compiled(a))] for a, b in pairs] for said, pairs in json.loads(sys.argv[2]).items()}

chance = random.Random(7)
names = ["".join(t) for n in (1, 2, 3) for t in itertools.product("ab", repeat=n)]
paths = names + ["/".join(t) for t in itertools.product(names[:6], repeat=2)] + ["/".join(t) for t in itertools.product(["a", "b", "ab"], repeat=3)]
missed, count = [], 0
while count < 1500:
    a, b = ("".join(chance.choice(["a", "b", "*", "?", "[ab]", "[!a]", "/", "**", "**/", "a/"]) for _ in range(chance.randint(1, 5))) for _ in range(2))
    try:
        x, y = compiled(a), compiled(b)
    except ValueError:
        continue
    count += 1
    if any(x.matches(p) and y.matches(p) for p in paths) and not cc.overlaps(x, y):
        missed.append([a, b])
# Two patterns that would take too long are taken for overlapping.
endless = cc._share_a_path(compiled("*a" * 200), compiled("*b" * 200 + "/x"))
print(json.dumps([picked, missed, endless]))
`;
    const r = spawnSync("python3", ["-B", "-I", "-S", "-c", code, SCRIPTS.claimCheck, JSON.stringify(pairs)], { encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    const [picked, missed, endless] = JSON.parse(r.stdout);
    for (const said of ["true", "false"]) {
      for (const [i, pair] of pairs[said].entries()) assert.deepEqual(picked[said][i], [said === "true", said === "true"], pair.join(" and "));
    }
    assert.deepEqual([missed, endless], [[], true]);

    const repo = new Repo();
    passes(repo, SCRIPTS.claim, ["acquire", "core", "lane-1", "feat/a", "60", "src/**"]);
    const refused = repo.run(SCRIPTS.claim, ["acquire", "foo", "lane-2", "feat/b", "60", "*/foo.ts"]);
    assert.equal(refused.status, 75, refused.stdout + refused.stderr);
    assert.match(refused.stderr, /^CLAIM_OVERLAP bucket=core owner=lane-1 branch=feat\/a existing=src\/\*\* requested=\*\/foo\.ts$/m);
  });

  test("F7: claim.sh renew leaves a claim expired whose paths somebody else has claimed meanwhile", () => {
    const repo = new Repo();
    const file = (bucket) => path.join(repo.git, "collab/claims", bucket, "claim.json");
    const now = Math.floor(Date.now() / 1000);
    const renew = (env) => repo.run(SCRIPTS.claim, ["renew", "core", "lane-1", "60"], env);
    const left = () => fs.readdirSync(path.dirname(file("core")));
    passes(repo, SCRIPTS.claim, ["acquire", "core", "lane-1", "feat/a", "60", "src/**", "docs/a b.md"]);
    assert.equal(renew().status, 0, "its own paths are in nobody's way");
    assert.deepEqual(left(), ["claim.json"]);
    write(file("core"), JSON.stringify({ ...readJson(file("core")), expires_at: 1 }));
    const expired = fs.readFileSync(file("core"), "utf8");
    passes(repo, SCRIPTS.claim, ["acquire", "api", "lane-2", "feat/b", "60", "src/api/x.py"]);

    const held = renew();
    assert.deepEqual([held.status, held.stdout], [75, ""], held.stderr);
    assert.match(held.stderr, /^CONFLICT: paths of bucket 'core' overlap with a live claim; renewed nothing:$/m);
    assert.match(held.stderr, /^CLAIM_OVERLAP bucket=api owner=lane-2 branch=feat\/b existing=src\/api\/x\.py requested=src\/\*\*$/m);
    const claim = fs.readFileSync(file("api"), "utf8");
    write(file("api"), "{torn");
    assert.equal(renew().status, 1, "nobody can tell");
    write(file("api"), claim);
    assert.equal(fs.readFileSync(file("core"), "utf8"), expired);
    assert.deepEqual(left(), ["claim.json"], "nothing else is left in the lock");

    // While it is compared it is live already, so whoever claims the same paths at that moment sees it. Then it is as before.
    const [bin, seen] = [path.join(repo.out, "watching"), path.join(repo.out, "seen.json")];
    write(path.join(bin, "python3"), `#!/bin/sh\ncp '${file("core")}' '${seen}'\nPATH='${ENV.PATH}'\nexport PATH\nexec python3 "$@"\n`);
    fs.chmodSync(path.join(bin, "python3"), 0o755);
    for (const [others, status] of [[claim, 75], ["{torn", 1]]) {
      write(file("api"), others);
      fs.rmSync(seen, { force: true });
      assert.equal(renew({ PATH: `${bin}:${ENV.PATH}` }).status, status);
      assert.ok(readJson(seen).expires_at >= now + 3600, `${status}: it is written before it is compared`);
      assert.equal(fs.readFileSync(file("core"), "utf8"), expired, `${status}: byte for byte`);
      assert.deepEqual(left(), ["claim.json"], `${status}: no copy is left`);
    }
    write(file("api"), claim);

    passes(repo, SCRIPTS.claim, ["release", "api", "lane-2"]);
    assert.match(passes(repo, SCRIPTS.claim, ["renew", "core", "lane-1", "60"]).stdout, /^RENEWED core expires_at=\d+$/m);
    assert.ok(readJson(file("core")).expires_at >= now + 3600);
    assert.deepEqual(left(), ["claim.json"]);
    // One that names no paths has nothing to compare.
    passes(repo, SCRIPTS.claim, ["acquire", "pathless", "lane-3", "feat/c"]);
    passes(repo, SCRIPTS.claim, ["renew", "pathless", "lane-3"]);
  });

  test("W3-R21-01: kpi.sh skips torn lines, synthetic rows and, with --global, the repositories that the user names", () => {
    const TORN = '{"ts":"2026-12-27T02:0';
    const torn = (file, rows) => write(file, [TORN, ...rows.map((row) => JSON.stringify(row)), "42", TORN].join("\n"));
    const totals = (r) => ["CLAUDE RECEIPT METRICS", "SLICE DELIVERY OUTCOMES", "FORGE SYNCED PR TRUTH"]
      .map((title) => section(r.stdout, title))
      .map((text) => (text.startsWith("{") ? JSON.parse(text) : text))
      .map((found) => found.total_runs ?? found.total_slices ?? found.synced_prs ?? found);
    const FAKE = [{ synthetic: true }, { circuit_breaker: { synthetic: true } }];

    const repo = new Repo();
    const file = (name, dir = repo.telemetry) => path.join(dir, `${name}.jsonl`);
    const NAMES = ["runs", "outcomes", "synced_prs"];
    torn(file("runs"), [run({ session_cost_usd: 1 }), run({ session_cost_usd: 2, circuit_breaker: { synthetic: false } }), ...FAKE.map((more) => run({ session_cost_usd: 50, ...more }))]);
    torn(file("outcomes"), [outcome(), outcome({ first_push_green: null }), ...FAKE.map((more) => outcome({ first_push_green: false, ...more }))]);
    torn(file("synced_prs"), [synced(), ...FAKE.map((more) => synced({ first_push_green_inferred: false, ...more }))]);
    let r = passes(repo, SCRIPTS.kpi, [], { AHOO_SWARM_KPI_EXCLUDE_REPOS: "work" }); // which is about --global alone
    assert.deepEqual(totals(r), [2, 3, 1], "a synced PR without an outcome is one more slice");
    assert.equal(JSON.parse(section(r.stdout, "CLAUDE RECEIPT METRICS")).total_cost_usd, 3);
    assert.equal(JSON.parse(section(r.stdout, "SLICE DELIVERY OUTCOMES")).first_push_green_pct, 100);
    assert.equal(JSON.parse(section(r.stdout, "FORGE SYNCED PR TRUTH")).first_push_green_inferred_pct, 100);
    assert.deepEqual(r.stderr.split("\n").filter(Boolean), NAMES.map((name) => `WARN: skipped 3 malformed line(s) in ${file(name)}`));

    // Nothing but synthetic rows and junk is nothing.
    torn(file("runs"), FAKE.map(run));
    torn(file("outcomes"), FAKE.map(outcome));
    torn(file("synced_prs"), []);
    assert.deepEqual(totals(passes(repo, SCRIPTS.kpi)), ["NO_RUNS_YET", "NO_OUTCOMES_YET", "NO_SYNCED_PRS_YET"]);

    const REPOS = ["work", "toy", "demo", "toy-shop"].map((name) => ({ repo: name }));
    writeLines(file("runs", repo.stateDir), REPOS.map(run));
    writeLines(file("outcomes", repo.stateDir), REPOS.map(outcome));
    writeLines(file("synced_prs", repo.stateDir), REPOS.map(synced));
    r = passes(repo, SCRIPTS.kpi, ["--global"]);
    assert.deepEqual([totals(r), r.stderr], [[4, 8, 4], ""], "nobody guesses by the name");
    r = passes(repo, SCRIPTS.kpi, ["--global"], { AHOO_SWARM_KPI_EXCLUDE_REPOS: " toy, ,demo" });
    assert.deepEqual(totals(r), [2, 4, 2]);
    assert.equal(r.stderr, "NOTE: excluding repos from global KPIs via AHOO_SWARM_KPI_EXCLUDE_REPOS: toy, demo\n");
  });

  const RECORD = ["-s", "s-1", "-c", "neon+opus-xhigh", "-r", "opus-xhigh"];

  test("W4-4: an empty AHOO_SWARM_STATE_DIR means no ledger for all repositories, and HOME does not step in", () => {
    const repo = new Repo();
    const HOME = path.join(repo.out, "home");
    const inHome = (name) => path.join(HOME, ".gemini/config/state/ahoo-claude-swarm", `${name}.jsonl`);
    const OFF = { AHOO_SWARM_STATE_DIR: "", HOME };
    passes(repo, SCRIPTS.recordOutcome, RECORD, OFF);
    assert.equal(readLines(path.join(repo.telemetry, "outcomes.jsonl")).length, 1);
    assert.equal(fs.existsSync(HOME), false);

    // What is there already is not read either.
    for (const [name, row] of Object.entries({ runs: run(), outcomes: outcome(), synced_prs: synced() })) writeLines(inHome(name), [row]);
    const EMPTY = /^WARN: AHOO_SWARM_STATE_DIR is empty, so there is no global telemetry to read$/m;
    let r = passes(repo, SCRIPTS.kpi, ["--global"], OFF);
    assert.match(r.stdout, /NO_RUNS_YET[^]*NO_OUTCOMES_YET[^]*NO_SYNCED_PRS_YET/);
    assert.match(r.stderr, EMPTY);
    r = passes(repo, SCRIPTS.retro, ["--global"], OFF);
    assert.match(r.stdout, /NO_OUTCOMES_RECORDED[^]*NO_RUNS_RECORDED[^]*NO_SYNCED_PRS_RECORDED/);
    assert.match(r.stderr, EMPTY);

    // Without the variable it is HOME, which is in a directory for temporary files here, as the repository is.
    const UNSET = { ...OFF, AHOO_SWARM_STATE_DIR: undefined };
    r = passes(repo, SCRIPTS.kpi, ["--global"], UNSET);
    assert.equal(JSON.parse(section(r.stdout, "CLAUDE RECEIPT METRICS")).total_runs, 1);
    passes(repo, SCRIPTS.recordOutcome, RECORD, UNSET);
    assert.equal(readLines(inHome("outcomes")).length, 2);
  });

  test("W4-4: a repository among temporary files leaves nothing in the HOME of a user, but goes where it is told", () => {
    const HOME = "/nonexistent-claude-swarm-home"; // nobody may make it: whoever tried to write there would fail
    const repo = new Repo();
    const r = passes(repo, SCRIPTS.recordOutcome, RECORD, { HOME, AHOO_SWARM_STATE_DIR: undefined });
    assert.equal(r.stderr, "");
    assert.equal(fs.existsSync(HOME), false);
    assert.equal(readLines(path.join(repo.telemetry, "outcomes.jsonl")).length, 1);
    passes(repo, SCRIPTS.recordOutcome, RECORD, { HOME });
    assert.equal(readLines(path.join(repo.stateDir, "outcomes.jsonl")).length, 1);
  });

  test("W4-5: a merged PR counts as a slice until an outcome of its slice or of its number is recorded", () => {
    const T3 = { tier: "T3-cross-file" };
    const repo = withLedgers({
      runs: [run({ slice_id: "s-1", verdict: "approved" })],
      synced_prs: [
        synced({ ...T3, pr: 1, slice_id: "s-1", review_rounds: 3, total_claude_usd: 4 }),
        synced({ ...T3, pr: 2, slice_id: "s-2", review_rounds: 1, total_claude_usd: 2, first_push_green_inferred: false }),
        synced({ ...T3, pr: 3, slice_id: "", review_rounds: 2, total_claude_usd: null, first_push_green_inferred: null }),
      ],
    });
    const ledger = path.join(repo.telemetry, "outcomes.jsonl");
    const report = () => passes(repo, SCRIPTS.retro).stdout;
    /** How many slices each implementer has in section 1. */
    const slices = () => JSON.parse(section(report(), "1. ")).map((row) => [row.combo, row.slices]);

    // What nobody knows is null, and no zero in an average.
    assert.deepEqual(JSON.parse(section(passes(repo, SCRIPTS.kpi).stdout, "SLICE DELIVERY OUTCOMES")), {
      total_slices: 3, first_push_green_pct: 50, escaped_defects: 0, dirty_conflict_pct: null, review_wait_pct: null,
      informational: { avg_review_rounds: 2, cost_per_confirmed_blocker_usd: null },
    });
    assert.deepEqual(JSON.parse(section(report(), "1. ")), [{
      ...T3, combo: "forge-synced", slices: 3, first_push_green_pct: 50, avg_review_rounds: 2, escaped_defects: 0, avg_wall_min: null, avg_claude_usd: 3,
    }]);
    assert.deepEqual(JSON.parse(section(report(), "2. ")), [{
      ...T3, reviewer: "forge-synced", slices: 3, blockers_confirmed: null, blockers_found: null, escaped_defects: 0, first_push_green_pct: 50,
    }]);
    assert.match(section(report(), "0C. "), /"slice_id": "s-1"/, "somebody still has to say how it went");
    assert.equal(fs.existsSync(ledger), false, "a baseline is never written down");

    passes(repo, SCRIPTS.recordOutcome, [...RECORD, "-T", T3.tier]);
    assert.deepEqual(slices(), [["forge-synced", 2], ["neon+opus-xhigh", 1]], "by the slice");
    assert.doesNotMatch(report(), /=== 0C\. /);
    passes(repo, SCRIPTS.recordOutcome, [...RECORD, "-T", T3.tier, "-s", "s-renamed", "-p", "2"]);
    assert.deepEqual(slices(), [["forge-synced", 1], ["neon+opus-xhigh", 2]], "by the number of the PR");
    writeLines(ledger, [...readLines(ledger), outcome({ ...T3, repo: "other", slice_id: "", pr: 3 })]);
    assert.deepEqual(slices(), [["forge-synced", 1], ["neon+opus-xhigh", 3]], "not by a PR of another repository, nor by no name at all");
  });

  test("F3: the cost of a confirmed blocker is that of the slices that know both, and no baseline does", () => {
    const cost = (ledgers) => {
      const { stdout } = passes(withLedgers(ledgers), SCRIPTS.kpi);
      return JSON.parse(section(stdout, "SLICE DELIVERY OUTCOMES")).informational.cost_per_confirmed_blocker_usd;
    };
    const recorded = outcome({ blockers_confirmed: 2, total_claude_usd: 10 });
    const baseline = synced({ pr: 2, slice_id: "s-2", total_claude_usd: 90 });
    assert.equal(cost({ outcomes: [recorded], synced_prs: [baseline] }), 5, "and not 50");
    assert.equal(cost({ synced_prs: [baseline] }), null, "nobody knows");
    assert.equal(cost({ outcomes: [outcome({ blockers_confirmed: 0, total_claude_usd: 4 })], synced_prs: [baseline] }), null, "none was confirmed");
    for (const [name, more, expected] of [
      ["one without a cost", { blockers_confirmed: 3, total_claude_usd: null }, 5],
      ["one that does not say how many", { blockers_confirmed: null, total_claude_usd: 90 }, 5],
      ["one that says that there were none", { blockers_confirmed: 0, total_claude_usd: 4 }, 7],
    ]) {
      assert.equal(cost({ outcomes: [recorded, outcome({ slice_id: "s-3", ...more })], synced_prs: [baseline] }), expected, name);
    }

    const { stdout } = passes(withLedgers({ outcomes: [recorded], synced_prs: [baseline] }), SCRIPTS.retro);
    const reviewers = JSON.parse(section(stdout, "2. ")).map((row) => [row.reviewer, row.blockers_confirmed]);
    assert.deepEqual(reviewers, [["forge-synced", null], ["opus-xhigh", 2]]);
  });

  test("kpi.sh and retro.sh count the same outcomes as escaped defects, also one that only has their number", () => {
    const repo = withLedgers({
      outcomes: [
        outcome({ escaped_defect: true, escaped_defects: 1 }), outcome({ escaped_defect: null, escaped_defects: 2 }),
        outcome({ escaped_defect: true, escaped_defects: null }), outcome(), outcome({ escaped_defect: null, escaped_defects: null }),
      ],
    });
    assert.equal(JSON.parse(section(passes(repo, SCRIPTS.kpi).stdout, "SLICE DELIVERY OUTCOMES")).escaped_defects, 3);
    assert.equal(alerts(passes(repo, SCRIPTS.retro)).escaped_defects_count, 3);
  });

  test("W4-5: a baseline settles no escaped defect, pushes none out of the last 20 outcomes, and lets no version stay", () => {
    const escaped = outcome({ escaped_defect: true, escaped_defects: 1 });
    const prs = list(25, (i) => synced({ ts: "2026-12-28T00:00:00Z", pr: i + 1, slice_id: i ? `p-${i}` : "s-1" }));
    // One that somebody has put into the ledger is no better.
    const written = outcome({ source: "forge", impl_combo: "forge-synced", reviewer_combo: "forge-synced", escape_resolution: "merged" });
    for (const outcomes of [[escaped], [escaped, written]]) {
      const repo = withLedgers({ outcomes, synced_prs: prs });
      const found = alerts(passes(repo, SCRIPTS.retro));
      assert.deepEqual(
        [found.unresolved_escapes, found.escaped_defects_alert, found.escaped_defects_count, found.escaped_defects_recent_count],
        [1, true, 1, 1],
      );
      const r = repo.run(SCRIPTS.retro, ["--strict"]);
      assert.equal(r.status, 1, r.stdout + r.stderr);
      assert.match(r.stderr, /^STRICT_BREACH: 1 unresolved escaped defect\(s\)/m);
    }

    const versions = ["1.0.0", "1.1.0"].flatMap((plugin_version, v) => list(10, (i) => synced({ plugin_version, pr: v * 10 + i + 1 })));
    const { stdout } = passes(withLedgers({ synced_prs: versions }), SCRIPTS.retro, ["--compare-versions", "1.0.0", "1.1.0"]);
    assert.equal(section(stdout, "5. CANARY VERSION COMPARISON"), "NO_OUTCOMES_RECORDED");
  });

  test("W4-5: kpi.sh and retro.sh say how many PRs were shipped that nobody has synced", () => {
    const repo = withLedgers({
      ship_events: [
        shippedEvent({ pr: 1 }), shippedEvent({ pr: 2 }), shippedEvent({ pr: 2, action: "update" }), shippedEvent({ pr: 3, forge: "gitea" }),
        shippedEvent({ pr: null }), shippedEvent({ pr: 4, event: "HOLD" }), shippedEvent({ pr: 6, synthetic: true }),
      ],
    });
    const truth = (where, args) => section(passes(where, SCRIPTS.kpi, args).stdout, "FORGE SYNCED PR TRUTH");
    const last = (where, args) => section(passes(where, SCRIPTS.retro, args).stdout, "0. ANOMALY").split("\n").slice(-2);
    assert.equal(truth(repo), "NO_SYNCED_PRS_YET\nunsynced_shipped_prs=3");
    assert.deepEqual(last(repo), ["anomalies_detected=0", "unsynced_shipped_prs=3"]);

    // PR 3 of GitHub is another one than that of Gitea.
    writeLines(path.join(repo.telemetry, "synced_prs.jsonl"), [synced({ pr: 1 }), synced({ pr: 3 })]);
    assert.equal(JSON.parse(truth(repo)).unsynced_shipped_prs, 2);
    assert.deepEqual(last(repo), ["anomalies_detected=0", "unsynced_shipped_prs=2"]);
    assert.equal(alerts(passes(repo, SCRIPTS.retro)).unsynced_shipped_prs, 2);

    // The same number in two repositories is two PRs.
    const shared = withLedgers({ ship_events: ["work", "other"].map((name) => shippedEvent({ pr: 1, repo: name })), synced_prs: [synced({ pr: 1 })] }, "stateDir");
    assert.equal(JSON.parse(truth(shared, ["--global"])).unsynced_shipped_prs, 1);
    assert.deepEqual(last(shared, ["--global"]), ["anomalies_detected=0", "unsynced_shipped_prs=1"]);

    const none = new Repo();
    assert.equal(truth(none), "NO_SYNCED_PRS_YET");
    assert.deepEqual(last(none), ["anomalies_detected=0", "unsynced_shipped_prs=0"]);
  });

  test("W4-6: record-outcome.sh takes the five tiers as they are written, and the reports know older names of them", () => {
    const repo = new Repo();
    for (const tier of ["T5", "foo", "", "T2", "t2-localized", "T2-localized "]) {
      const r = repo.run(SCRIPTS.recordOutcome, [...RECORD, "-T", tier]);
      assert.deepEqual([r.status, r.stdout], [64, ""], `'${tier}': ${r.stderr}`);
      const said = `ERROR: -T takes T1-trivial, T2-localized, T3-cross-file, T4-high-risk or unspecified, not '${tier}'\nUsage: record-outcome.sh `;
      assert.ok(r.stderr.startsWith(said), r.stderr);
    }
    for (const dir of [repo.telemetry, repo.stateDir]) assert.equal(fs.existsSync(dir), false, "nothing is written");
    const TIERS = ["T1-trivial", "T2-localized", "T3-cross-file", "T4-high-risk", "unspecified"];
    for (const tier of TIERS) passes(repo, SCRIPTS.recordOutcome, [...RECORD, "-T", tier]);
    for (const dir of [repo.telemetry, repo.stateDir]) assert.deepEqual(readLines(path.join(dir, "outcomes.jsonl")).map((row) => row.tier), TIERS);

    const old = withLedgers({
      outcomes: [outcome({ tier: "T2" }), outcome(), outcome({ tier: "T9" }), outcome({ tier: 7 })],
      synced_prs: [synced({ tier: "T2", slice_id: "s-1" }), synced({ pr: 2, slice_id: "s-1" })],
    });
    const { stdout } = passes(old, SCRIPTS.retro);
    for (const title of ["1. ", "2. "]) {
      assert.deepEqual(JSON.parse(section(stdout, title)).map((row) => [row.tier, row.slices]), [["T2-localized", 2], ["unspecified", 2]]);
    }
    assert.deepEqual(JSON.parse(section(stdout, "4C. ")).map((row) => [row.tier, row.merged_prs]), [["T2-localized", 2]]);
  });

  test("W4-6: retro.sh leaves out synthetic rows and, with --global, the repositories that the user names, in every section", () => {
    const event = (more = {}) => ({ ts: "2026-12-27T00:00:00Z", repo: "work", scope_key: "branch:feat/x", event: "refuse", rule: "tier_routing", ...more });
    /** A row of this repository, a bad one of another, and that one as two kinds of synthetic rows. */
    const rows = (make, bad) => [make(), ...[{ repo: "toy" }, { synthetic: true }, { circuit_breaker: { synthetic: true } }].map((more) => make({ ...bad, ...more }))];
    const ledgers = {
      outcomes: rows(outcome, { slice_id: "s-9", tier: "T4-high-risk", escaped_defect: true, escaped_defects: 1, dirty_conflict: true, conflict_files: ["a.txt"] }),
      runs: [...rows(run, { role: "architect", status: "wrong_model" }), run({ repo: "toy", slice_id: "s-8", verdict: "approved" })],
      synced_prs: rows((more) => synced({ slice_id: "s-1", ...more }), { pr: 9, slice_id: "s-9", tier: "T4-high-risk" }),
      breaker_events: rows(event, { event: "trip", rule: "cli_integrity" }),
      ship_events: rows(shippedEvent, { pr: 8 }),
    };
    const repo = new Repo();
    for (const dir of [repo.telemetry, repo.stateDir]) {
      for (const [name, found] of Object.entries(ledgers)) writeLines(path.join(dir, `${name}.jsonl`), found);
    }
    const seen = (args, names) => {
      const r = passes(repo, SCRIPTS.retro, [...args, "--compare-versions", "1.0.0", "1.1.0"], { AHOO_SWARM_KPI_EXCLUDE_REPOS: names });
      const of = (title, key) => JSON.parse(section(r.stdout, title)).map((row) => row[key]);
      const { baseline } = JSON.parse(section(r.stdout, "5. CANARY VERSION COMPARISON"));
      return {
        said: r.stderr, counts: section(r.stdout, "0. ANOMALY").split("\n").slice(-2), rules: of("0B. ", "rule"), waiting: r.stdout.includes("=== 0C. "),
        implementers: of("1. ", "tier"), reviewers: of("2. ", "tier"), conflicts: of("3. ", "file"), roles: of("4. ", "role"),
        models: of("4B. ", "role"), synced: of("4C. ", "tier"), versions: [baseline.slices, baseline.escaped_defects],
      };
    };
    const both = ["T2-localized", "T4-high-risk"];
    const all = {
      said: "", counts: ["anomalies_detected=2", "unsynced_shipped_prs=2"], rules: ["cli_integrity", "tier_routing"], waiting: true,
      implementers: both, reviewers: both, conflicts: ["a.txt"], roles: ["architect", "review"], models: ["architect", "review"], synced: both, versions: [2, 1],
    };
    assert.deepEqual(seen(["--global"]), all);
    assert.deepEqual(seen([], "work,toy"), all, "which is about --global alone");
    assert.deepEqual(seen(["--global"], " toy, ,demo"), {
      said: "NOTE: excluding repos from global KPIs via AHOO_SWARM_KPI_EXCLUDE_REPOS: toy, demo\n",
      counts: ["anomalies_detected=0", "unsynced_shipped_prs=1"], rules: ["tier_routing"], waiting: false,
      implementers: ["T2-localized"], reviewers: ["T2-localized"], conflicts: [], roles: ["review"], models: ["review"], synced: ["T2-localized"], versions: [1, 0],
    });
  });

  test("W4-6: kpi.sh counts what the circuit breaker has done, also before the first run", () => {
    const event = (name, more = {}) => ({ ts: "2026-12-27T00:00:00Z", repo: "work", scope_key: "branch:feat/x", event: name, rule: "manual", ...more });
    const names = ["refuse", "refuse", "trip", "deny", "deny", "deny", "override", "arm", "clear", "test", "stale"];
    const breaker_events = [...names.map((name) => event(name)), event("trip", { synthetic: true })];
    const COUNTS = { breaker_refusals: 2, breaker_trips: 1, hook_denials: 3, overrides: 1 };
    const receipts = (r) => section(r.stdout, "CLAUDE RECEIPT METRICS");

    let r = passes(withLedgers({ breaker_events, runs: [run()] }), SCRIPTS.kpi);
    assert.deepEqual(JSON.parse(receipts(r)).guardrails, COUNTS);
    assert.doesNotMatch(r.stdout, /GUARDRAIL METRICS/);
    r = passes(withLedgers({ breaker_events }), SCRIPTS.kpi);
    assert.equal(receipts(r), "NO_RUNS_YET");
    assert.deepEqual(JSON.parse(section(r.stdout, "GUARDRAIL METRICS [REPO (work)] ===")), COUNTS);

    r = passes(withLedgers({ runs: [run()] }), SCRIPTS.kpi);
    assert.deepEqual(JSON.parse(receipts(r)).guardrails, { breaker_refusals: 0, breaker_trips: 0, hook_denials: 0, overrides: 0 });
    r = passes(withLedgers({ breaker_events: [event("arm")] }), SCRIPTS.kpi);
    assert.doesNotMatch(r.stdout, /GUARDRAIL METRICS/, "there is nothing to say");
  });
});

test("no script leaves compiled Python in the plugin", () => {
  const compiled = fs.readdirSync(PLUGIN, { recursive: true }).filter((p) => /(^|[/\\])__pycache__$|\.pyc$/.test(p));
  assert.deepEqual(compiled, []);
});
