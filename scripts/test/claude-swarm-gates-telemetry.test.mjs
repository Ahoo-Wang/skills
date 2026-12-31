import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import {
  PLUGIN, CB, SCRIPTS, TMP, write, readLines, writeLines, stubBin, GH_BROKEN, ENV, git, Repo, docsRepo, section, NO_HOME,
  ghWithMerged, MERGED_PR, shippedEvent,
} from "./lib/claude-swarm-gates-helpers.mjs";

const TELEMETRY = path.join(PLUGIN, "skills/swarm-coordination/scripts/telemetry.py");
/** A HOME that is not there, and in no directory for temporary files: whoever tried to write there would fail. */
const NOBODY = "/nonexistent-claude-swarm-home";

const lockOf = (dir) => path.join(dir, ".synced_prs.lock");
const python = (code, ...args) => ["-B", "-I", "-S", "-c", code, ...args];
/** Whether nobody holds this lock. */
const canLock = (lock) => {
  const code = `
import fcntl, os, sys
try:
    fcntl.flock(os.open(sys.argv[1], os.O_RDWR | os.O_CREAT), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    print("held")
else:
    print("free")
`;
  const r = spawnSync("python3", python(code, lock), { encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  return r.stdout === "free\n";
};
/** Has another process hold the sync lock of this repository until the test ends, or until that process does. */
const holdLock = async (t, repo) => {
  const lock = lockOf(repo.telemetry);
  fs.mkdirSync(repo.telemetry, { recursive: true });
  const code = `
import fcntl, os, sys
fcntl.flock(os.open(sys.argv[1], os.O_RDWR | os.O_CREAT), fcntl.LOCK_EX)
print("held", flush=True)
sys.stdin.read()
`;
  const child = spawn("python3", python(code, lock), { stdio: ["pipe", "pipe", "inherit"] });
  t.after(() => child.kill("SIGKILL"));
  const { value } = await child.stdout[Symbol.asyncIterator]().next();
  assert.equal(String(value), "held\n");
  return { lock, child };
};

describe("retro.sh: anomalies, breaker events and --strict (case 24)", () => {
  const outcome = (more = {}) => ({
    ts: "2026-12-27T00:00:00Z", plugin_version: "1.0.0", repo: "sample", slice_id: "s-1", tier: "T2-localized", pr: 0,
    impl_combo: "neon-only", reviewer_combo: "opus-xhigh", review_rounds: 1, blockers_found: 0, blockers_confirmed: 0,
    first_push_green: true, ci_failure_class: "none", escaped_defect: false, dirty_conflict: false, review_wait_min: 0,
    wall_clock_min: 1, total_claude_usd: 1, conflict_files: [], note: "", ...more,
  });
  const run = (more = {}) => ({
    ts: "2026-12-27T00:00:00Z", plugin_version: "1.0.0", repo: "sample", branch: "feat/x", tier: "T2-localized", role: "review",
    model: "claude-opus-5-6", status: "ok", session_id: "", session_cost_usd: 1, duration_ms: 1000, thinking_tokens: 10, ...more,
  });
  const event = (rule, name) => ({
    ts: "2026-12-27T00:00:00Z", plugin_version: "1.0.0", repo: "sample", scope_key: "branch:feat/x", event: name, rule,
    required_action: null, round: 0, seq: 1, actor: "runner:review", reason: "",
  });
  const times = (n, row) => Array.from({ length: n }, () => row);
  const ESCAPED = outcome({ escaped_defect: true });

  /** A repository with these ledgers; `dir` puts them elsewhere than in the repository. */
  const withLedgers = ({ outcomes = [], runs = [], events = [], dir }) => {
    const repo = new Repo();
    const target = dir === "global" ? repo.stateDir : repo.telemetry;
    for (const [name, rows] of [["outcomes", outcomes], ["runs", runs], ["breaker_events", events]]) {
      if (rows.length) writeLines(path.join(target, `${name}.jsonl`), rows);
    }
    return repo;
  };
  const retro = (repo, args = [], env) => repo.run(SCRIPTS.retro, args, env);
  const anomalies = (r) => Number(r.stdout.match(/^anomalies_detected=(\d+)$/m)[1]);
  /** All JSON blocks of section 0 in one object. */
  const alerts = (r) => Object.assign({}, ...section(r.stdout, "0. ANOMALY").match(/^\{\n[^]*?^\}$/gm).map((text) => JSON.parse(text)));
  const byRule = (r) => JSON.parse(section(r.stdout, "0B. CIRCUIT BREAKER EVENTS (BY RULE)"));
  const counts = (rule, more) => ({ rule, trips: 0, refusals: 0, denials: 0, overrides: 0, clears: 0, arms: 0, stale: 0, ...more });

  test("reports anomalies and breaker events by rule, and exits 0", () => {
    const repo = withLedgers({
      outcomes: [ESCAPED, outcome()],
      runs: [run({ status: "wrong_model" }), run({ status: "tree_modified" }), run()],
      events: [
        event("cli_integrity", "trip"), event("cli_integrity", "refuse"), event("cli_integrity", "override"),
        event("round3_non_convergence", "trip"), event("round3_non_convergence", "refuse"),
        event("round3_non_convergence", "refuse"), event("round3_non_convergence", "clear"),
        event(null, "test"), event(null, "stale"), event("tier_routing", "deny"), event("tier_routing", "deny"),
      ],
    });
    const r = retro(repo);
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /"escaped_defects_alert": true/);
    assert.match(r.stdout, /"wrong_model_alert": true/);
    assert.match(r.stdout, /"tree_modified_alert": true/);
    assert.equal(anomalies(r), 3);
    assert.deepEqual(byRule(r), [
      counts("round3_non_convergence", { trips: 1, refusals: 2, clears: 1, total: 4 }),
      counts("cli_integrity", { trips: 1, refusals: 1, overrides: 1, total: 3 }),
      counts("tier_routing", { denials: 2, total: 2 }),
      counts("unspecified", { stale: 1, total: 1 }),
    ]);
  });

  test("section 0 looks for unresolved escaped defects in all outcomes, and counts those of the last 20 as well", () => {
    for (const [name, later, recent] of [["21st from the end", 20, 0], ["20th from the end", 19, 1], ["the last one", 0, 1]]) {
      const r = retro(withLedgers({ outcomes: [ESCAPED, ...times(later, outcome())] }));
      assert.equal(r.status, 0, r.stderr);
      const {
        escaped_defects_alert: alert, unresolved_escapes: unresolved, escaped_defects_recent_count: last20, escaped_defects_count: all,
      } = alerts(r);
      assert.deepEqual({ alert, unresolved, last20, all }, { alert: true, unresolved: 1, last20: recent, all: 1 }, name);
      assert.equal(anomalies(r), 1, name);
    }
  });

  test("an escaped defect is resolved by a later outcome of the same slice and repository, and by no other", () => {
    const FIXED = outcome({ escape_resolution: "fixed in PR #99" });
    for (const [name, outcomes, unresolved] of [
      ["resolved later", [ESCAPED, outcome(), FIXED], 0],
      ["twice, and then resolved", [ESCAPED, ESCAPED, FIXED], 0],
      ["resolved before", [FIXED, ESCAPED], 1],
      ["escaped again after that", [ESCAPED, FIXED, ESCAPED], 1],
      ["by itself", [{ ...ESCAPED, ...FIXED, escaped_defect: true }], 1],
      ["another slice", [ESCAPED, { ...FIXED, slice_id: "s-2" }], 1],
      ["another repository", [ESCAPED, { ...FIXED, repo: "other" }], 1],
      ["a blank resolution", [ESCAPED, { ...FIXED, escape_resolution: " \t" }], 1],
      ["counted by number alone", [outcome({ escaped_defect: null, escaped_defects: 2 })], 1],
    ]) {
      const repo = withLedgers({ outcomes });
      const r = retro(repo);
      assert.equal(r.status, 0, r.stderr);
      assert.equal(alerts(r).unresolved_escapes, unresolved, name);
      assert.equal(alerts(r).escaped_defects_alert, unresolved > 0, name);
      assert.equal(retro(repo, ["--strict"]).status, unresolved > 0 ? 1 : 0, name);
    }
  });

  test("section 0 looks for recurring gate escapes in the last 20 outcomes", () => {
    const RED = outcome({ first_push_green: false, ci_failure_class: "lint" });
    for (const [name, outcomes, escapes] of [
      ["both before the last 20", [RED, RED, ...times(20, outcome())], []],
      ["one of them before the last 20", [RED, ...times(19, outcome()), RED], []],
      ["both within the last 20", [RED, RED, ...times(18, outcome())], [{ class: "lint", count: 2 }]],
    ]) {
      const r = retro(withLedgers({ outcomes }));
      assert.equal(r.status, 0, r.stderr);
      assert.deepEqual(alerts(r).recurring_gate_escapes, escapes, name);
      assert.equal(alerts(r).low_first_push_green_alert, false, name);
      assert.equal(anomalies(r), escapes.length, name);
    }
  });

  test("section 0 looks for untrusted runs and scope violations in the last 50 runs", () => {
    for (const [field, bad] of [
      ["wrong_model_alert", run({ status: "wrong_model" })],
      ["tree_modified_alert", run({ status: "tree_modified" })],
      ["scope_violation_alert", run({ status: "scope_violation" })],
      ["scope_violation_alert", run({ status: "error_max_budget_usd", scope_violated: true })],
    ]) {
      for (const [name, later, alert] of [["51st from the end", 50, false], ["50th from the end", 49, true], ["the last one", 0, true]]) {
        const r = retro(withLedgers({ runs: [bad, ...times(later, run())] }));
        assert.equal(r.status, 0, r.stderr);
        const { wrong_model_alert, tree_modified_alert, scope_violation_alert } = alerts(r);
        assert.deepEqual(
          { wrong_model_alert, tree_modified_alert, scope_violation_alert },
          { wrong_model_alert: false, tree_modified_alert: false, scope_violation_alert: false, [field]: alert },
          `${bad.status}, ${name}`,
        );
        assert.equal(anomalies(r), alert ? 1 : 0, `${bad.status}, ${name}`);
      }
    }
  });

  test("W4-6: section 0 and --strict also look at every run of the last 24 h, however many came after it", () => {
    const ago = (hours) => new Date(Date.now() - hours * 3600_000).toISOString().replace(/\.\d+Z$/, "Z");
    const offset = (hours) => ago(hours - 8).replace("Z", "+08:00"); // the same time on a clock that is 8 h ahead
    const BAD = [
      ["wrong_model_alert", { status: "wrong_model" }, 1],
      ["tree_modified_alert", { status: "tree_modified" }, 1],
      ["scope_violation_alert", { status: "scope_violation" }, 0],
      ["scope_violation_alert", { status: "error_max_budget_usd", scope_violated: true }, 0],
    ];
    const repo = new Repo();
    for (const [field, bad, strict] of BAD) {
      for (const [name, ts, alert] of [
        ["just now", ago(0), true], ["23 h ago", ago(23), true], ["23 h ago elsewhere", offset(23), true],
        ["25 h ago", ago(25), false], ["25 h ago elsewhere", offset(25), false], ["at no time", "soon", false],
      ]) {
        const label = `${field}, ${name}`;
        writeLines(path.join(repo.telemetry, "runs.jsonl"), [run({ ...bad, ts }), ...times(60, run({ ts: ago(0) }))]);
        const r = retro(repo, ["--strict"]);
        assert.equal(r.status, alert ? strict : 0, `${label}: ${r.stdout}${r.stderr}`);
        assert.equal(alerts(r)[field], alert, label);
        assert.equal(anomalies(r), alert ? 1 : 0, label);
        const breach = "STRICT_BREACH: 0 unresolved escaped defect(s) in all outcomes, 1 wrong_model/tree_modified run(s) in the last 50 runs or 24h\n";
        assert.equal(r.stderr, alert && strict ? breach : "", label);
      }
    }
  });

  describe("rework churn", () => {
    const ago = (hours) => new Date(Date.now() - hours * 3600_000).toISOString().replace(/\.\d+Z$/, "Z");
    const NONE = { rework_churn_alert: false, high_review_rounds_count: 0, high_review_rounds: [], implement_stall_trips: 0 };
    const high = (review_rounds, more = {}) => ({ repo: "sample", slice_id: "s-1", pr: 0, review_rounds, ...more });
    const STALL = { ...event("implement_stall", "trip"), ts: ago(48) };
    const REFUSED = { ...event("implement_stall", "refuse"), ts: ago(48) };
    const synced = (more = {}) => ({
      ts: "2026-12-27T00:00:00Z", repo: "sample", forge: "github", pr: 7, branch: "feat/x", slice_id: "s-1", tier: "T2-localized",
      commits_count: 2, review_rounds: 5, total_claude_usd: 1.5, first_push_green_inferred: true, ...more,
    });
    /** Section 0 says this of the rework and counts it as an anomaly. It is no breach: --strict says and does nothing more. */
    const assertRework = (ledgers, expected, name) => {
      const repo = withLedgers(ledgers);
      if (ledgers.synced) writeLines(path.join(repo.telemetry, "synced_prs.jsonl"), ledgers.synced);
      const wanted = { ...NONE, ...expected };
      const isAlert = wanted.high_review_rounds_count + wanted.implement_stall_trips > 0;
      for (const args of [[], ["--strict"]]) {
        const r = retro(repo, args);
        assert.deepEqual([r.status, r.stderr], [0, ""], `${name} ${args}`);
        const found = alerts(r);
        assert.deepEqual(Object.fromEntries(Object.keys(NONE).map((key) => [key, found[key]])), { ...wanted, rework_churn_alert: isAlert }, `${name} ${args}`);
        assert.equal(anomalies(r), isAlert ? 1 : 0, `${name} ${args}`);
      }
    };

    test("a slice was reworked too often from four review rounds on", () => {
      for (const rounds of [1, 2, 3, null, "4", undefined]) assertRework({ outcomes: [outcome({ review_rounds: rounds })] }, {}, `${rounds} rounds`);
      for (const rounds of [4, 5]) {
        assertRework({ outcomes: [outcome({ review_rounds: rounds }), outcome()] }, {
          high_review_rounds_count: 1, high_review_rounds: [high(rounds)],
        }, `${rounds} rounds`);
      }
    });

    test("only the 20 latest outcomes count, by their time and not by their place", () => {
      const HIGH = outcome({ review_rounds: 4 });
      const one = { high_review_rounds_count: 1, high_review_rounds: [high(4)] };
      assertRework({ outcomes: [HIGH, ...times(19, outcome())] }, one, "20th from the end");
      assertRework({ outcomes: [HIGH, ...times(20, outcome())] }, {}, "21st from the end");
      assertRework({ outcomes: [...times(20, outcome()), { ...HIGH, ts: "2026-12-26T00:00:00Z" }] }, {}, "the last one, and the oldest");
      assertRework({ outcomes: [{ ...HIGH, ts: "2026-12-28T00:00:00Z" }, ...times(20, outcome())] }, one, "the first one, and the newest");
    });

    test("all of them are counted, and the last ten are listed", () => {
      const outcomes = Array.from({ length: 12 }, (_, i) => outcome({ slice_id: `s-${i}`, pr: i + 1, review_rounds: 4 }));
      assertRework({ outcomes }, {
        high_review_rounds_count: 12,
        high_review_rounds: outcomes.slice(2).map(({ slice_id, pr }) => high(4, { slice_id, pr })),
      }, "twelve slices");
    });

    test("a merged PR counts with what the forge knows, unless an outcome of its slice or its number is recorded", () => {
      const fromForge = { high_review_rounds_count: 1, high_review_rounds: [high(5, { pr: 7 })] };
      assertRework({ synced: [synced()] }, fromForge, "nothing is recorded");
      assertRework({ outcomes: [outcome({ slice_id: "s-2", pr: 8 })], synced: [synced()] }, fromForge, "another slice is recorded");
      assertRework({ outcomes: [outcome({ review_rounds: 2 })], synced: [synced()] }, {}, "the slice is recorded");
      assertRework({ outcomes: [outcome({ slice_id: "s-2", pr: 7 })], synced: [synced({ slice_id: "" })] }, {}, "the PR is recorded");
      assertRework({ outcomes: [outcome({ review_rounds: 4 })], synced: [synced()] }, {
        high_review_rounds_count: 1, high_review_rounds: [high(4)],
      }, "recorded and synced: it counts once");
    });

    test("an implement_stall trip counts within the last 50 breaker events, and within 24 h however many came after it", () => {
      const one = { implement_stall_trips: 1 };
      assertRework({ events: [STALL] }, one, "the last one");
      assertRework({ events: [STALL, ...times(49, REFUSED)] }, one, "50th from the end");
      assertRework({ events: [STALL, ...times(50, REFUSED)] }, {}, "51st from the end");
      assertRework({ events: [{ ...STALL, ts: ago(23) }, ...times(50, REFUSED)] }, one, "51st from the end, 23 h ago");
      assertRework({ events: [{ ...STALL, ts: ago(25) }, ...times(50, REFUSED)] }, {}, "51st from the end, 25 h ago");
      assertRework({ events: [STALL, ...times(60, event(null, "test"))] }, one, "gate runs push none out");
      assertRework({ events: [REFUSED, event("round3_non_convergence", "trip"), { ...STALL, synthetic: true }] }, {}, "none of them is a stall");
    });

    test("both kinds are one anomaly, and --strict still fails on a breach beside them", () => {
      const churned = { outcomes: [outcome({ review_rounds: 4 }), outcome({ slice_id: "s-2", review_rounds: 6 })], events: [STALL, STALL, STALL] };
      assertRework(churned, {
        high_review_rounds_count: 2, high_review_rounds: [high(4), high(6, { slice_id: "s-2" })], implement_stall_trips: 3,
      }, "both");
      const r = retro(withLedgers({ ...churned, runs: [run({ status: "wrong_model" })] }), ["--strict"]);
      assert.equal(r.status, 1);
      assert.equal(
        r.stderr,
        "STRICT_BREACH: 0 unresolved escaped defect(s) in all outcomes, 1 wrong_model/tree_modified run(s) in the last 50 runs or 24h\n",
      );
    });
  });

  test("section 0B leaves gate runs out", () => {
    const GATES = [event(null, "test"), event("neon_test_stall", "test")];
    let r = retro(withLedgers({ events: GATES }));
    assert.equal(r.status, 0, r.stderr);
    assert.deepEqual(byRule(r), []);

    const real = ["trip", "refuse", "override", "clear", "arm", "stale"].map((name) => event("manual", name));
    r = retro(withLedgers({ events: [...GATES, ...real, ...GATES, event("tier_routing", "refuse")] }));
    assert.deepEqual(byRule(r), [
      counts("manual", { trips: 1, refusals: 1, overrides: 1, clears: 1, arms: 1, stale: 1, total: 6 }),
      counts("tier_routing", { refusals: 1, total: 1 }),
    ]);

    const repo = new Repo();
    repo.mustCb("test", "--", "true");
    assert.deepEqual(readLines(path.join(repo.telemetry, "breaker_events.jsonl")).map((row) => row.event), ["test"]);
    assert.deepEqual(byRule(retro(repo)), []);
  });

  describe("section 0C", () => {
    const HINT = "Hint: run record-outcome.sh -s <slice_id> -T <tier> -B <branch> -c <impl_combo> -r <reviewer_combo> to record each slice outcome.";
    const at = (hour) => `2026-12-27T${String(hour).padStart(2, "0")}:00:00Z`;
    const approved = (slice_id, more = {}) => run({ slice_id, verdict: "approved", ...more });
    /** What the section lists and its last line, or null when it is left out. */
    const unrecorded = (repo, args = [], env) => {
      const r = retro(repo, args, env);
      assert.equal(r.status, 0, r.stderr);
      if (!r.stdout.includes("=== 0C.")) return null;
      const places = ["0B. ", "0C. UNRECORDED APPROVED SLICES ===", "1. "].map((title) => r.stdout.indexOf(`=== ${title}`));
      assert.ok(places.every((pos, i) => pos > (places[i - 1] ?? -1)), r.stdout);
      const text = section(r.stdout, "0C. UNRECORDED APPROVED SLICES");
      const end = text.lastIndexOf("\n");
      return { slices: JSON.parse(text.slice(0, end)), hint: text.slice(end + 1) };
    };
    const ids = (found) => found.slices.map((slice) => slice.slice_id);

    test("lists approved slices until their outcome is recorded", () => {
      const repo = withLedgers({
        runs: [
          approved("s-1", { ts: at(1) }),
          approved("s-1", { ts: at(3), role: "rereview", tier: "unspecified", branch: "" }),
          approved("", {
            ts: at(2), tier: "unspecified",
            circuit_breaker: { synthetic: false, routing: { slice_id: "s-2", tier: "T3-cross-file", routed: "implement" } },
          }),
          approved("s-3", { ts: at(1), tier: "unspecified" }),
        ],
      });
      const [s1, s2, s3] = [
        { repo: "sample", slice_id: "s-1", tier: "T2-localized", branch: "feat/x", last_ts: at(3) },
        { repo: "sample", slice_id: "s-2", tier: "T3-cross-file", branch: "feat/x", last_ts: at(2) },
        { repo: "sample", slice_id: "s-3", tier: "unspecified", branch: "feat/x", last_ts: at(1) },
      ];
      assert.deepEqual(unrecorded(repo), { slices: [s1, s2, s3], hint: HINT });
      assert.deepEqual(unrecorded(repo, [], NO_HOME), { slices: [s1, s2, s3], hint: HINT });

      const record = (slice) => {
        const r = repo.run(SCRIPTS.recordOutcome, ["-s", slice, "-c", "neon-only", "-r", "opus-xhigh"]);
        assert.equal(r.status, 0, r.stderr);
      };
      record("s-2");
      assert.deepEqual(unrecorded(repo), { slices: [s1, s3], hint: HINT });
      record("s-1");
      record("s-3");
      assert.equal(unrecorded(repo), null);
    });

    test("is left out when no real review approved a slice", () => {
      assert.equal(unrecorded(new Repo()), null);
      assert.equal(unrecorded(new Repo(), ["--global"], NO_HOME), null);
      const repo = withLedgers({
        runs: [
          approved("s-1", { synthetic: true }),
          approved("s-2", { circuit_breaker: { synthetic: true } }),
          run({ slice_id: "s-3", verdict: "changes_requested" }),
          run({ slice_id: "s-4" }),
          approved("s-5", { role: "implement" }),
          approved("s-6", { role: "architect" }),
          approved(""),
          approved(undefined),
          approved(7, { circuit_breaker: { routing: { slice_id: 7 } } }),
          approved(null, { circuit_breaker: "s-7" }),
        ],
      });
      assert.equal(unrecorded(repo), null);
    });

    test("goes by the latest valid review of a slice", () => {
      const changes = (hour, more = {}) => approved("s-1", { ts: at(hour), role: "rereview", verdict: "changes_requested", ...more });
      const listed = { repo: "sample", slice_id: "s-1", tier: "T2-localized", branch: "feat/x" };
      for (const [name, runs, last_ts] of [
        ["another model approved", [approved("s-1", { status: "wrong_model" })]],
        ["the review changed the tree", [approved("s-1", { status: "tree_modified" })]],
        ["one open blocker", [approved("s-1", { open_blocking: 1 })]],
        ["two open blockers", [approved("s-1", { open_blocking: 2 })]],
        ["open blockers that are no number", [approved("s-1", { open_blocking: "0" })]],
        ["a later review requested changes", [approved("s-1", { ts: at(1) }), changes(2)]],
        ["a later review requested changes, first in the ledger", [changes(2), approved("s-1", { ts: at(1) })]],
        ["a later review of the same time requested changes", [approved("s-1", { ts: at(1) }), changes(1)]],
        ["a later approval has an open blocker", [approved("s-1", { ts: at(1) }), changes(2, { verdict: "approved", open_blocking: 1 })]],
        ["a later review requested changes, by the routing", [
          approved("s-1", { ts: at(1) }), changes(2, { slice_id: "", circuit_breaker: { routing: { slice_id: "s-1" } } }),
        ]],
        ["changes, then an approval", [changes(1, { role: "review", open_blocking: 2 }), approved("s-1", { ts: at(2), role: "rereview", open_blocking: 0 })], at(2)],
        ["an approval that names no number of blockers", [approved("s-1", { ts: at(1), open_blocking: null })], at(1)],
        ["a later review that is void", [approved("s-1", { ts: at(1) }), changes(2, { status: "wrong_model" })], at(1)],
        ["a later review that is synthetic", [approved("s-1", { ts: at(1) }), changes(2, { synthetic: true })], at(1)],
      ]) {
        assert.deepEqual(unrecorded(withLedgers({ runs })), last_ts ? { slices: [{ ...listed, last_ts }], hint: HINT } : null, name);
      }
    });

    test("shows the 10 most recent slices, and says how many there are", () => {
      const slices = (n) => Array.from({ length: n }, (_, i) => approved(`s-${i}`, { ts: at(i) }));
      const newest = (from) => Array.from({ length: 10 }, (_, i) => `s-${from - i}`);
      let found = unrecorded(withLedgers({ runs: slices(10) }));
      assert.deepEqual([ids(found), found.hint], [newest(9), HINT]);
      found = unrecorded(withLedgers({ runs: slices(12) }));
      assert.deepEqual([ids(found), found.hint], [newest(11), `${HINT} Showing 10 most recent of 12 unrecorded slices.`]);
      // Of the same time: by name.
      assert.deepEqual(ids(unrecorded(withLedgers({ runs: [approved("b"), approved("a"), approved("c", { ts: at(1) })] }))), ["c", "a", "b"]);
    });

    test("goes by the slice in a repository, and by repository and slice with --global", () => {
      const ledgers = {
        runs: [approved("s-1", { repo: "one" }), approved("s-1", { repo: "two" }), approved("s-1", { repo: undefined })],
        outcomes: [outcome({ repo: "one", slice_id: "s-1" })],
      };
      assert.equal(unrecorded(withLedgers(ledgers)), null);
      const repo = withLedgers({ ...ledgers, dir: "global" });
      assert.equal(unrecorded(repo), null);
      const found = unrecorded(repo, ["--global"]);
      assert.deepEqual(found.slices.map((slice) => [slice.repo, slice.slice_id]), [["", "s-1"], ["two", "s-1"]]);
      // record-outcome.sh knows only the repository that it is run in.
      const HINT_GLOBAL = "Hint: run record-outcome.sh -s <slice_id> -T <tier> -B <branch> -c <impl_combo> -r <reviewer_combo> inside each slice's repo directory to record each slice outcome.";
      assert.equal(found.hint, HINT_GLOBAL);
      const many = withLedgers({ dir: "global", runs: Array.from({ length: 11 }, (_, i) => approved(`s-${i}`, { ts: at(i) })) });
      assert.equal(unrecorded(many, ["--global"]).hint, `${HINT_GLOBAL} Showing 10 most recent of 11 unrecorded slices.`);

      // The review of one repository does not take back the approval of another.
      const both = [approved("s-1", { repo: "one", ts: at(1) }), run({ repo: "two", ts: at(2), slice_id: "s-1", verdict: "changes_requested" })];
      assert.deepEqual(unrecorded(withLedgers({ dir: "global", runs: both }), ["--global"]).slices.map((slice) => slice.repo), ["one"]);
    });
  });

  test("counts every kind of alert, and none on clean ledgers", () => {
    const red = outcome({ first_push_green: false, ci_failure_class: "lint" });
    const rereview = run({ role: "rereview", cache_hit_pct: 10, resume_gap_sec: 60 });
    let r = retro(withLedgers({ outcomes: [ESCAPED, ...times(4, red)], runs: [rereview, run({ status: "scope_violation" })] }));
    assert.equal(r.status, 0, r.stderr);
    // Escaped defect, low first-push rate, recurring gate escape; scope violation. A low cache hit rate is only said.
    assert.equal(anomalies(r), 4);
    assert.equal(alerts(r).low_cache_hit_info, true);
    assert.equal("low_cache_hit_alert" in alerts(r), false);

    r = retro(withLedgers({ outcomes: [outcome()], runs: [run()] }));
    assert.equal(anomalies(r), 0);
    r = retro(new Repo());
    assert.equal(r.status, 0, r.stderr);
    assert.equal(anomalies(r), 0);
    assert.equal(section(r.stdout, "0B."), "NO_BREAKER_EVENTS_RECORDED");
  });

  test("--global reads the ledgers of AHOO_SWARM_STATE_DIR", () => {
    const repo = withLedgers({
      dir: "global",
      outcomes: [ESCAPED],
      events: [event("tier_routing", "refuse"), event("implement_stall", "trip")],
    });
    assert.equal(section(retro(repo).stdout, "0B."), "NO_BREAKER_EVENTS_RECORDED");
    const r = retro(repo, ["--global"]);
    assert.equal(r.status, 0, r.stderr);
    assert.equal(anomalies(r), 2); // the escaped defect, and the stalled implementation
    // As many events each: then by name.
    assert.deepEqual(byRule(r), [
      counts("implement_stall", { trips: 1, total: 1 }),
      counts("tier_routing", { refusals: 1, total: 1 }),
    ]);
    assert.equal(retro(repo, ["--strict"]).status, 0);
    assert.equal(retro(repo, ["--strict", "--global"]).status, 1);
  });

  test("understands what circuit-breaker.py writes", () => {
    const repo = new Repo();
    repo.arm();
    repo.mustCb("override", "--scope", "branch:feat/x", "--reason", "accepted by the owner");
    repo.tripRepo();
    const expected = [
      counts("manual", { arms: 1, overrides: 1, total: 2 }),
      counts("cli_integrity", { trips: 1, total: 1 }),
    ];
    assert.deepEqual(byRule(retro(repo)), expected);
    assert.deepEqual(byRule(retro(repo, ["--global"])), expected);
  });

  test("an unreadable breaker ledger does not cost the rest of the report", () => {
    const repo = withLedgers({ outcomes: [outcome()] });
    write(path.join(repo.telemetry, "breaker_events.jsonl"), "{broken\n");
    const r = retro(repo);
    assert.equal(r.status, 0, r.stderr);
    assert.match(section(r.stdout, "0B."), /BREAKER_EVENTS_UNREADABLE/);
    assert.match(r.stdout, /=== 4C\. /);
  });

  describe("malformed ledgers", () => {
    const TORN = '{"ts":"2026-12-27T02:0';
    const JUNK = [TORN, "42", '"text"', "[1]"];
    const SYNCED = {
      ts: "2026-12-27T00:00:00Z", repo: "sample", forge: "github", pr: 7, branch: "feat/x", tier: "T2-localized", commits_count: 2,
      review_rounds: 1, total_claude_usd: 1.5, first_push_green_inferred: true,
    };
    /** A ledger of these rows with malformed and blank lines around each, and none at the end of the last line. */
    const writeTorn = (file, rows) => write(file, [...rows.flatMap((row) => [...JUNK, "", " \t", JSON.stringify(row)]), TORN].join("\n"));
    const warnings = (r) => r.stderr.split("\n").filter(Boolean);
    const list = (r, title) => JSON.parse(section(r.stdout, title));

    test("lines that are no JSON object are skipped in every section, and said on stderr", () => {
      for (const [dir, args] of [["telemetry", []], ["telemetry", ["--strict"]], ["stateDir", ["--global"]]]) {
        const repo = new Repo();
        const file = (name) => path.join(repo[dir], `${name}.jsonl`);
        writeTorn(file("outcomes"), [outcome(), outcome({ slice_id: "s-2", first_push_green: false, ci_failure_class: "lint", dirty_conflict: true, conflict_files: ["a.txt"] })]);
        writeTorn(file("runs"), [run({ slice_id: "s-1", verdict: "approved" }), run({ slice_id: "s-3", verdict: "approved" }), run({ role: "implement" })]);
        writeTorn(file("synced_prs"), [SYNCED]);
        writeTorn(file("breaker_events"), [event("tier_routing", "refuse"), event("tier_routing", "trip")]);

        const r = retro(repo, [...args, "--compare-versions", "1.0.0", "1.1.0"]);
        const isStrict = args.includes("--strict"); // the report is the same, but then what was skipped fails it
        assert.equal(r.status, isStrict ? 1 : 0, r.stdout + r.stderr);
        const breaches = [["outcomes", 9], ["runs", 13]]
          .map(([name, skipped]) => `STRICT_BREACH: ${name}.jsonl holds ${skipped} malformed line(s), and nobody can tell what they would say (${file(name)})`);
        assert.deepEqual(warnings(r), [...[["outcomes", 9], ["runs", 13], ["synced_prs", 5], ["breaker_events", 9]]
          .map(([name, skipped]) => `WARN: skipped ${skipped} malformed line(s) in ${file(name)}`), ...(isStrict ? breaches : [])]);
        assert.equal(alerts(r).last10_first_push_green_pct, 100); // what the forge says, and not the outcomes with their 50
        assert.equal(alerts(r).first_push_green_source, "synced_prs");
        assert.equal(alerts(r).wrong_model_alert, false);
        assert.equal(anomalies(r), 0);
        assert.deepEqual(byRule(r), [counts("tier_routing", { trips: 1, refusals: 1, total: 2 })]);
        const unrecorded = section(r.stdout, "0C. UNRECORDED APPROVED SLICES");
        assert.deepEqual(JSON.parse(unrecorded.slice(0, unrecorded.lastIndexOf("\n"))).map((slice) => slice.slice_id), ["s-3"]);
        // PR 7 has no outcome, so it counts with what the forge knows of it.
        assert.deepEqual(list(r, "1. ").map((row) => [row.combo, row.slices]), [["forge-synced", 1], ["neon-only", 2]]);
        assert.deepEqual(list(r, "2. ").map((row) => [row.reviewer, row.slices]), [["forge-synced", 1], ["opus-xhigh", 2]]);
        assert.deepEqual(list(r, "3. ").map((row) => row.file), ["a.txt"]);
        const perRole = [["implement", 1], ["review", 2]];
        assert.deepEqual(list(r, "4. ").map((row) => [row.role, row.runs]), perRole);
        assert.deepEqual(list(r, "4B. ").map((row) => [row.role, row.runs]), perRole);
        assert.deepEqual(list(r, "4C. ").map((row) => [row.tier, row.merged_prs]), [["T2-localized", 1]]);
        assert.equal(list(r, "5. ").baseline.slices, 2);
      }
    });

    test("--strict still sees the breaches between malformed lines", () => {
      for (const [name, rows] of [["outcomes", [ESCAPED]], ["runs", [run({ status: "wrong_model" })]]]) {
        const repo = new Repo();
        writeTorn(path.join(repo.telemetry, `${name}.jsonl`), rows);
        const r = retro(repo, ["--strict"]);
        assert.equal(r.status, 1, r.stdout + r.stderr);
        assert.match(r.stderr, /^STRICT_BREACH: [01] unresolved escaped defect\(s\) in all outcomes, [01] wrong_model\/tree_modified run\(s\)/m);
      }
    });

    test("W3-N6: --strict fails on outcomes.jsonl and runs.jsonl when it cannot read all of them, and on no ledger that is not there", () => {
      const clean = { outcomes: [outcome()], runs: [run()] };
      const unreadable = [
        ["a torn line behind good ones", (file, row) => write(file, `${JSON.stringify(row)}\n${TORN}`), /holds 1 malformed line\(s\)/],
        ["nothing but junk", (file) => write(file, `${JUNK.join("\n")}\n`), /holds nothing that can be read/],
        ["no file", (file) => fs.mkdirSync(file, { recursive: true }), /holds nothing that can be read/],
      ];
      if (process.getuid() !== 0) {
        const locked = (file, row) => {
          writeLines(file, [row]);
          fs.chmodSync(file, 0o000);
        };
        unreadable.push(["a file that nobody may read", locked, /holds nothing that can be read/]);
      }
      for (const [dir, flags] of [["telemetry", []], ["stateDir", ["--global"]]]) {
        for (const [name, other] of [["outcomes", "runs"], ["runs", "outcomes"]]) {
          for (const [what, make, said] of unreadable) {
            const label = `${name}, ${what} ${flags}`;
            const repo = new Repo();
            const file = path.join(repo[dir], `${name}.jsonl`);
            fs.mkdirSync(path.dirname(file), { recursive: true });
            make(file, clean[name][0]);
            writeLines(path.join(repo[dir], `${other}.jsonl`), clean[other]);
            const r = retro(repo, ["--strict", ...flags]);
            assert.equal(r.status, 1, `${label}: ${r.stdout}${r.stderr}`);
            const breaches = warnings(r).filter((line) => line.startsWith("STRICT_BREACH: "));
            assert.equal(breaches.length, 1, `${label}: ${r.stderr}`);
            assert.ok(breaches[0].startsWith(`STRICT_BREACH: ${name}.jsonl `) && breaches[0].includes(file), `${label}: ${breaches[0]}`);
            assert.match(breaches[0], said, label);
            assert.match(r.stdout, /=== 4C\. /, `${label}: the report is complete`);
            assert.equal(retro(repo, flags).status, 0, `${label}: only --strict fails`);
          }
          const alone = new Repo();
          writeLines(path.join(alone[dir], `${name}.jsonl`), clean[name]);
          const r = retro(alone, ["--strict", ...flags]);
          assert.deepEqual([r.status, r.stderr], [0, ""], `${other}.jsonl is not there`);
        }
      }
      // The others say nothing about the two targets.
      const others = withLedgers(clean);
      for (const name of ["synced_prs", "breaker_events"]) write(path.join(others.telemetry, `${name}.jsonl`), `${TORN}\n`);
      assert.equal(retro(others, ["--strict"]).status, 0);
    });

    test("a ledger without any valid row, and one that is no file, count as empty", () => {
      const names = ["outcomes", "runs", "synced_prs", "breaker_events"];
      for (const [make, said] of [
        [(file) => write(file, `${JUNK.join("\n")}\n`), (file) => `WARN: skipped 4 malformed line(s) in ${file}`],
        [(file) => fs.mkdirSync(file, { recursive: true }), (file) => `WARN: cannot read ${file}`],
      ]) {
        const repo = new Repo();
        const files = names.map((name) => path.join(repo.telemetry, `${name}.jsonl`));
        files.forEach((file) => make(file));
        const r = retro(repo);
        assert.equal(r.status, 0, r.stdout + r.stderr);
        assert.deepEqual(warnings(r), files.map(said));
        assert.equal(section(r.stdout, "0B."), `BREAKER_EVENTS_UNREADABLE (${files[3]})`);
        for (const title of ["1. ", "2. ", "3. "]) assert.equal(section(r.stdout, title), "NO_OUTCOMES_RECORDED");
        for (const title of ["4. ", "4B. "]) assert.equal(section(r.stdout, title), "NO_RUNS_RECORDED");
        assert.match(section(r.stdout, "4C. "), /^NO_SYNCED_PRS_RECORDED/);
      }
    });

    test("says nothing about clean ledgers and blank lines, and leaves no temporary files", () => {
      const repo = withLedgers({ outcomes: [outcome()], runs: [run()], events: [event("tier_routing", "refuse")] });
      write(path.join(repo.telemetry, "synced_prs.jsonl"), `\n${JSON.stringify(SYNCED)}\n \t\n\r\n`);
      const tmp = path.join(repo.out, "tmp");
      fs.mkdirSync(tmp);
      for (const args of [[], ["--strict"], ["--global"]]) {
        const r = retro(repo, args, { TMPDIR: tmp });
        assert.deepEqual([r.status, r.stderr], [0, ""], `${args}`);
      }
      writeLines(path.join(repo.telemetry, "outcomes.jsonl"), [ESCAPED]);
      assert.equal(retro(repo, ["--strict"], { TMPDIR: tmp }).status, 1);
      assert.deepEqual(fs.readdirSync(tmp), []);
    });
  });

  test("--strict fails on every unresolved escaped defect, and on breaches in the last 50 runs, but on no older one", () => {
    const WRONG = run({ status: "wrong_model" });
    const MODIFIED = run({ status: "tree_modified" });
    const cases = [
      ["recent escaped defect", 1, { outcomes: [outcome(), ESCAPED] }],
      ["escaped defect, 20th from the end", 1, { outcomes: [ESCAPED, ...times(19, outcome())] }],
      ["escaped defect, 21st from the end", 1, { outcomes: [ESCAPED, ...times(20, outcome())] }],
      ["escaped defect that was resolved", 0, { outcomes: [ESCAPED, outcome({ escape_resolution: "fixed in PR #99" })] }],
      ["recent wrong_model", 1, { runs: [run(), WRONG] }],
      ["wrong_model, 50th from the end", 1, { runs: [WRONG, ...times(49, run())] }],
      ["wrong_model, 51st from the end", 0, { runs: [WRONG, ...times(50, run())] }],
      ["recent tree_modified", 1, { runs: [run(), MODIFIED] }],
      ["tree_modified, 50th from the end", 1, { runs: [MODIFIED, ...times(49, run())] }],
      ["tree_modified, 51st from the end", 0, { runs: [MODIFIED, ...times(50, run())] }],
      ["other anomalies", 0, { runs: [run({ status: "scope_violation" })] }],
      ["clean", 0, { outcomes: [outcome()], runs: [run()] }],
      ["no telemetry", 0, {}],
    ];
    for (const [name, status, ledgers] of cases) {
      const repo = withLedgers(ledgers);
      const r = retro(repo, ["--strict"]);
      assert.equal(r.status, status, `${name}: ${r.stdout}${r.stderr}`);
      assert.match(r.stdout, /=== 4C\. /, `${name}: the report is complete`);
      if (status) assert.match(r.stderr, /^STRICT_BREACH: /m, name);
      else assert.doesNotMatch(r.stderr, /STRICT_BREACH/, name);
      assert.equal(retro(repo).status, 0, `${name}: only --strict fails`);
    }
  });

  test("refuses unknown flags", () => {
    const repo = new Repo();
    for (const args of [["--bogus"], ["--strict", "--bogus"], ["--compare-versions", "1.0.0"]]) {
      const r = retro(repo, args);
      assert.equal(r.status, 64);
      assert.match(r.stderr, /Usage: retro\.sh \[--global\] \[--sync\] \[--strict\] \[--compare-versions OLD NEW\]/);
    }
  });

  test("works without HOME", () => {
    const repo = withLedgers({ outcomes: [ESCAPED], events: [event("tier_routing", "refuse")] });
    let r = retro(repo, [], NO_HOME);
    assert.equal(r.status, 0, r.stderr);
    assert.equal(anomalies(r), 1);
    assert.equal(byRule(r)[0].rule, "tier_routing");
    assert.equal(retro(repo, ["--strict"], NO_HOME).status, 1);

    r = retro(repo, ["--global", "--strict", "--compare-versions", "1.0.0", "1.1.0"], NO_HOME);
    assert.equal(r.status, 0, r.stderr);
    assert.equal(anomalies(r), 0);
    assert.equal(section(r.stdout, "0B."), "NO_BREAKER_EVENTS_RECORDED");
    assert.match(r.stderr, /no global telemetry/);

    r = retro(repo, ["--sync"], NO_HOME);
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stderr, /WARN: --sync needs/);
  });
});

describe("retro.sh: section 4C says how to fill synced_prs.jsonl", () => {
  const EMPTY = "NO_SYNCED_PRS_RECORDED\nHint: run retro.sh --sync (or sync-outcomes.sh) to populate forge PR truth.";
  const ROW = {
    ts: "2026-12-27T00:00:00Z", repo: "sample", forge: "github", pr: 7, branch: "feat/x", plugin_version: "1.0.0",
    tier: "T2-localized", commits_count: 2, review_rounds: 3, total_claude_usd: 1.5, first_push_green_inferred: true,
  };
  const section4C = (repo, args = [], env) => {
    const r = repo.run(SCRIPTS.retro, args, env);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    return section(r.stdout, "4C. FORGE SYNCED PR TRUTH (OBJECTIVE)");
  };

  test("prints the hint while the ledger is missing or has no rows", () => {
    const repo = new Repo();
    const everywhere = (name) => {
      for (const env of [{}, NO_HOME]) {
        for (const args of [[], ["--global"], ["--strict"]]) assert.equal(section4C(repo, args, env), EMPTY, `${name} ${args}`);
      }
    };
    everywhere("missing");
    for (const [name, text] of [["empty", ""], ["blank lines", "\n \n"]]) {
      for (const dir of [repo.telemetry, repo.stateDir]) write(path.join(dir, "synced_prs.jsonl"), text);
      everywhere(name);
    }
    // The section still ends before the next one.
    assert.equal(section4C(repo, ["--compare-versions", "1.0.0", "1.1.0"]), EMPTY);
  });

  test("does not hint at --sync when that was just tried and brought no rows", () => {
    const repo = new Repo();
    for (const [name, args, env, said] of [
      ["nothing was merged", ["--sync"], {}, /^SYNCED 0 new PRs/m],
      ["nothing was merged, globally", ["--global", "--sync"], {}, /^SYNCED 0 new PRs/m],
      ["the forge does not answer", ["--sync"], { PATH: `${GH_BROKEN}:${ENV.PATH}` }, /^WARN: sync-outcomes\.sh failed/m],
      ["there is no state directory", ["--sync"], NO_HOME, /^WARN: --sync needs /m],
    ]) {
      assert.equal(section4C(repo, args, env), "NO_SYNCED_PRS_RECORDED", name);
      assert.match(repo.run(SCRIPTS.retro, args, env).stderr, said, name);
    }
    assert.equal(section4C(repo), EMPTY);
  });

  test("prints the summary only once there are rows", () => {
    const summary = [{
      tier: "T2-localized", merged_prs: 1, unknown_first_push_prs: 0, first_push_green_inferred_pct: 100, avg_commits: 2,
      avg_review_rounds: 3, avg_claude_usd: 1.5,
    }];
    const repo = new Repo();
    writeLines(path.join(repo.telemetry, "synced_prs.jsonl"), [ROW]);
    for (const env of [{}, NO_HOME]) assert.deepEqual(JSON.parse(section4C(repo, [], env)), summary);
    assert.equal(section4C(repo, ["--global"]), EMPTY);
    writeLines(path.join(repo.stateDir, "synced_prs.jsonl"), [ROW]);
    assert.deepEqual(JSON.parse(section4C(repo, ["--global"])), summary);
  });
});

describe("ship.sh: slice_id, tier and the sync after shipping", () => {
  const GH_NONE_MERGED = ghWithMerged("bin-gh-none-merged", []);
  const GH_ONE_MERGED = ghWithMerged("bin-gh-one-merged", [MERGED_PR]);
  const GH_MERGED_FAILS = ghWithMerged("bin-gh-merged-fails", 'echo "forge is offline" >&2; exit 1');

  const mergedCalls = (repo) => path.join(repo.out, "merged-calls");
  /** Runs ship.sh on feat/x of this repository, with --slice when there are fields for one. */
  const tryShip = (repo, { bin = GH_NONE_MERGED, slice, env = {} } = {}) => {
    const file = path.join(repo.out, "slice.json");
    if (slice) write(file, JSON.stringify({ branch: "feat/x", allowed_paths: ["src/app.py"], ...slice }));
    if (slice?.tier === "T2-localized") repo.seedImplement(slice.slice_id);
    return repo.ship(slice ? ["--slice", file] : [], { PATH: `${bin}:${ENV.PATH}`, MERGED_CALLS: mergedCalls(repo), ...env });
  };
  /** Ships feat/x of this repository; the last line of stdout is the same whatever the sync does. */
  const ship = (repo, options) => {
    const r = tryShip(repo, options);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    const sha = git(repo.work, "rev-parse", "HEAD");
    const line = `SHIPPED pr=#7 sha=${sha} mode=open_manual forge=github url=https://github.com/org/repo/pull/7\n`;
    assert.ok(r.stdout.endsWith(`\n${line}`), r.stdout);
    assert.doesNotMatch(r.stdout + r.stderr, /SYNCED|forge is offline/);
    return { asked: fs.existsSync(mergedCalls(repo)) };
  };
  const synced = (dir) => readLines(path.join(dir, "synced_prs.jsonl"));

  test("logs the slice of --slice, else that of the receipt, in both ledgers", () => {
    const S1 = { slice_id: "s-1", tier: "T2-localized" };
    const REVIEWED = { slice_id: "s-r", tier: "T3-cross-file" };
    const routing = { slice_id: "s-q", tier: "T1-trivial", routed: null };
    for (const [name, slice, receipt, expected] of [
      ["--slice goes first", S1, REVIEWED, S1],
      ["the receipt", undefined, REVIEWED, REVIEWED],
      ["the routing in the receipt", undefined, { slice_id: "", tier: "unspecified", circuit_breaker: { synthetic: false, routing } }, { slice_id: "s-q", tier: "T1-trivial" }],
      ["neither", undefined, {}, { slice_id: "", tier: "unspecified" }],
      ["fields of another shape", undefined, { slice_id: 7, tier: ["T1-trivial"], circuit_breaker: { routing: "s-q" } }, { slice_id: "", tier: "unspecified" }],
    ]) {
      // Only a change without production code ships without any contract, and so with nothing but the receipt to ask.
      const repo = slice ? new Repo() : docsRepo();
      repo.approve(receipt, { defaultSlice: Boolean(slice) });
      ship(repo, { slice });
      const { ts, plugin_version, ...event } = repo.lastShipEvent();
      assert.ok(ts && plugin_version, name);
      assert.deepEqual(event, {
        repo: "work", forge: "github", branch: "feat/x", event: "SHIPPED", pr: 7, sha: git(repo.work, "rev-parse", "HEAD"),
        tree: git(repo.work, "rev-parse", "HEAD^{tree}"), merge_mode: "open_manual", ...expected,
        action: "create",
      }, name);
      assert.deepEqual(repo.lastShipEvent(repo.stateDir), repo.lastShipEvent(), name);
    }
  });

  test("ships nothing under a slice whose tier is missing or no tier", () => {
    const untiered = new Repo();
    untiered.approve({ slice_id: "s-r", tier: "T3-cross-file" });
    let r = tryShip(untiered, { slice: { slice_id: "s-1" } });
    assert.equal(r.status, 75, r.stdout + r.stderr);
    assert.match(r.stdout, /rule=architect_routing/); // it counts as the highest tier
    untiered.assertEvent({ event: "HOLD", reason: "circuit_breaker", detail: "architect_routing", slice_id: "s-1" });

    const unspecified = new Repo();
    unspecified.approve();
    r = tryShip(unspecified, { slice: { slice_id: "s-1", tier: "unspecified" } });
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(r.stderr, /REJECT: invalid slice file .*\n.*tier must be one of/);
    unspecified.assertEvent({ event: "REJECT", reason: "invalid_slice", detail: "invalid_slice", slice_id: "s-1" });

    for (const repo of [untiered, unspecified]) {
      assert.equal(git(repo.work, "ls-remote", "origin", "refs/heads/feat/x"), "", "nothing was pushed");
    }
  });

  test("then syncs the PRs that merged", () => {
    for (const env of [{}, NO_HOME]) {
      const repo = new Repo();
      writeLines(path.join(repo.telemetry, "ship_events.jsonl"), [shippedEvent({ slice_id: "s-5", tier: "T3-cross-file" })]);
      assert.deepEqual(ship(repo, { bin: GH_ONE_MERGED, env }), { asked: true });
      const rows = synced(repo.telemetry);
      assert.deepEqual(rows.map(({ pr, slice_id, tier }) => ({ pr, slice_id, tier })), [{ pr: 5, slice_id: "s-5", tier: "T3-cross-file" }]);
      if (env === NO_HOME) assert.equal(fs.existsSync(repo.stateDir), false);
      else assert.deepEqual(synced(repo.stateDir), rows);
    }
  });

  test("a sync that fails changes nothing", () => {
    const repo = new Repo();
    assert.deepEqual(ship(repo, { bin: GH_MERGED_FAILS }), { asked: true });
    assert.equal(repo.lastShipEvent().event, "SHIPPED");
    assert.deepEqual(synced(repo.telemetry), []);
  });

  /** The seconds that this takes. */
  const seconds = (action) => {
    const start = performance.now();
    action();
    return (performance.now() - start) / 1000;
  };
  const HANGS = 'echo $$ >"$HUNG_PID"; exec sleep 30';
  /** Ships while the forge hangs, and says how long it took. Nothing may be left of the sync. */
  const shipHung = (bin, env) => {
    const repo = new Repo();
    repo.approve(); // before the clock starts
    const pidFile = path.join(repo.out, "hung.pid");
    const took = seconds(() => assert.deepEqual(ship(repo, { bin, env: { HUNG_PID: pidFile, ...env } }), { asked: true }));
    const pid = Number(fs.readFileSync(pidFile, "utf8"));
    const gone = () => {
      try {
        process.kill(pid, 0);
        return false;
      } catch (error) {
        return error.code === "ESRCH";
      }
    };
    for (let i = 0; i < 40 && !gone(); i++) spawnSync("sleep", ["0.05"]); // until init has collected it
    assert.ok(gone(), "the forge command is stopped as well");
    assert.equal(repo.lastShipEvent().event, "SHIPPED");
    assert.deepEqual(synced(repo.telemetry), []);
    assert.ok(canLock(lockOf(repo.telemetry)), "the lock is free");
    return took;
  };

  test("a sync that hangs is stopped", () => {
    const bin = ghWithMerged("bin-gh-merged-hangs", HANGS);
    const took = shipHung(bin, { AHOO_SWARM_POST_SHIP_SYNC_TIMEOUT: "1" });
    assert.ok(took < 12, `${took} s`);
  });

  test("a sync that hangs is stopped without timeout and gtimeout too", () => {
    // Everything on PATH but these two, and a `gh` that hangs.
    const bin = ghWithMerged("bin-no-timeout", HANGS);
    for (const dir of ENV.PATH.split(path.delimiter).filter((d) => d && fs.existsSync(d))) {
      for (const name of fs.readdirSync(dir)) {
        const link = path.join(bin, name);
        if (/^g?timeout$/.test(name) || fs.lstatSync(link, { throwIfNoEntry: false })) continue; // the first one on PATH
        fs.symlinkSync(path.join(dir, name), link);
      }
    }
    const PATH = bin;
    assert.notEqual(spawnSync("/bin/sh", ["-c", "command -v timeout || command -v gtimeout"], { env: { PATH } }).status, 0);
    const took = shipHung(bin, { PATH, AHOO_SWARM_POST_SHIP_SYNC_TIMEOUT: "0.5" });
    assert.ok(took < 12, `${took} s`);

    // And one that does not hang does its work.
    fs.copyFileSync(path.join(GH_ONE_MERGED, "gh"), path.join(bin, "gh"));
    const repo = new Repo();
    writeLines(path.join(repo.telemetry, "ship_events.jsonl"), [shippedEvent()]);
    assert.deepEqual(ship(repo, { env: { PATH } }), { asked: true });
    assert.deepEqual(synced(repo.telemetry).map((row) => row.pr), [5]);
  });

  test("the sync gets 15 s unless a positive number says otherwise, and tries a lock once", () => {
    const bin = stubBin("bin-timeout-args", "timeout", 'echo "$AHOO_SWARM_SYNC_LOCK_TRIES $1 $2 $3 ${4##*/} $5 $6" >"$TIMEOUT_ARGS"; exit 124');
    for (const [value, expected] of [
      [undefined, "15"], ["", "15"], ["0", "15"], ["0.0", "15"], ["-1", "15"], ["5m", "15"], ["1e3", "15"], ["3", "3"], ["0.5", "0.5"],
    ]) {
      const repo = new Repo();
      const args = path.join(repo.out, "timeout-args");
      ship(repo, { bin: `${bin}:${GH_ONE_MERGED}`, env: { TIMEOUT_ARGS: args, AHOO_SWARM_POST_SHIP_SYNC_TIMEOUT: value } });
      assert.equal(fs.readFileSync(args, "utf8"), `1 -k 2 ${expected} sync-outcomes.sh main 30\n`, `${value}`);
    }
  });

  test("does not wait for a sync that holds the lock, and leaves its lock alone", async (t) => {
    const repo = new Repo();
    repo.approve(); // before the clock starts
    const { lock } = await holdLock(t, repo);
    const took = seconds(() => assert.deepEqual(ship(repo, { bin: GH_ONE_MERGED }), { asked: true }));
    assert.ok(took < 10, `${took} s`);
    assert.equal(canLock(lock), false, "the other sync has it still");
    assert.deepEqual(synced(repo.telemetry), []);
  });

  test("AHOO_SWARM_SKIP_POST_SHIP_SYNC=1 and AHOO_SWARM_NO_TELEMETRY=1 skip the sync", () => {
    for (const [name, events] of [["AHOO_SWARM_SKIP_POST_SHIP_SYNC", 2], ["AHOO_SWARM_NO_TELEMETRY", 0]]) {
      const repo = new Repo();
      assert.deepEqual(ship(repo, { bin: GH_ONE_MERGED, env: { [name]: "1" } }), { asked: false }, name);
      assert.equal(readLines(path.join(repo.telemetry, "ship_events.jsonl")).length, events, `${name}: GATE_OK and SHIPPED`);
      assert.deepEqual(synced(repo.telemetry), [], name);
    }
  });
});

describe("sync-outcomes.sh: slice_id and tier", () => {
  const GH = ghWithMerged("bin-gh-sync", [MERGED_PR]);
  const SHIPPED = shippedEvent({ slice_id: "s-5", tier: "T3-cross-file" });
  const run = (more = {}) => ({
    ts: "2026-12-26T00:00:00Z", plugin_version: "1.0.0", repo: "work", branch: "feat/old", tier: "unspecified", role: "review",
    status: "ok", session_id: "", session_cost_usd: 1, ...more,
  });
  /** What the row of the merged PR says, which is the same in both ledgers; null when it was not synced. */
  const sync = (ships, runs = []) => {
    const repo = new Repo();
    writeLines(path.join(repo.telemetry, "ship_events.jsonl"), ships);
    if (runs.length) writeLines(path.join(repo.telemetry, "runs.jsonl"), runs);
    const r = repo.run(SCRIPTS.syncOutcomes, ["main"], { PATH: `${GH}:${ENV.PATH}` });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    const rows = readLines(path.join(repo.telemetry, "synced_prs.jsonl"));
    assert.deepEqual(readLines(path.join(repo.stateDir, "synced_prs.jsonl")), rows);
    if (!rows.length) return null;
    assert.equal(rows.length, 1, r.stdout);
    const { slice_id, tier, claude_runs } = rows[0];
    return { slice_id, tier, claude_runs };
  };
  const FROM_SHIP = { slice_id: "s-5", tier: "T3-cross-file" };

  test("come from the ship event when no run names them", () => {
    assert.deepEqual(sync([{ ...SHIPPED, branch: "feat/renamed" }]), { ...FROM_SHIP, claude_runs: 0 }, "by the number of the PR");
    assert.deepEqual(sync([{ ...SHIPPED, pr: null }]), { ...FROM_SHIP, claude_runs: 0 }, "by the branch");
    // An event of another PR says nothing about this one, though the branch has the same name.
    const OF_ANOTHER = { ...SHIPPED, pr: 99 };
    assert.equal(sync([OF_ANOTHER]), null);
    assert.equal(sync([OF_ANOTHER], [run({ slice_id: "s-5" }), run({ branch: "", tree: "tree-5" })]), null);
    assert.deepEqual(sync([OF_ANOTHER], [run()]), { slice_id: "", tier: "unspecified", claude_runs: 1 });
    assert.deepEqual(sync([SHIPPED], [run()]), { ...FROM_SHIP, claude_runs: 1 });
    assert.deepEqual(sync([SHIPPED], [run({ slice_id: "", tier: null }), run({ slice_id: 7, circuit_breaker: "s-7" })]), { ...FROM_SHIP, claude_runs: 2 });
    // The last event that names them, and not one that does not.
    assert.deepEqual(sync([shippedEvent({ slice_id: "s-4", tier: "T1-trivial" }), SHIPPED, shippedEvent({ slice_id: "", tier: "unspecified" })]), { ...FROM_SHIP, claude_runs: 0 });
  });

  test("come from the ship event also when runs name them, and a run of another slice does not count", () => {
    const named = run({ slice_id: "s-run", tier: "T2-localized" });
    const routed = run({ slice_id: "", circuit_breaker: { routing: { slice_id: "s-routed", tier: "T4-high-risk" } } });
    assert.deepEqual(sync([SHIPPED], [named, routed, run()]), { ...FROM_SHIP, claude_runs: 1 });
    assert.deepEqual(sync([SHIPPED], [run({ tier: "T2-localized" })]), { ...FROM_SHIP, claude_runs: 1 });
  });

  test("come from the runs when the ship event does not name them", () => {
    const named = run({ slice_id: "s-run", tier: "T2-localized" });
    assert.deepEqual(sync([shippedEvent()], [named, run()]), { slice_id: "s-run", tier: "T2-localized", claude_runs: 2 });
    const routed = run({ slice_id: "", circuit_breaker: { routing: { slice_id: "s-routed", tier: "T4-high-risk" } } });
    assert.deepEqual(sync([shippedEvent()], [routed]), { slice_id: "s-routed", tier: "T4-high-risk", claude_runs: 1 });
    // Each of them for itself.
    assert.deepEqual(sync([shippedEvent({ tier: "T3-cross-file" })], [named]), { slice_id: "s-run", tier: "T3-cross-file", claude_runs: 1 });
    assert.deepEqual(sync([shippedEvent({ slice_id: "s-5" })], [run({ tier: "T2-localized" })]), { slice_id: "s-5", tier: "T2-localized", claude_runs: 1 });
  });

  test("runs of the shipped slice count on whatever branch they were", () => {
    const elsewhere = run({ slice_id: "s-5", tier: "T2-localized", branch: "" });
    const other = run({ slice_id: "s-6", tier: "T1-trivial", branch: "feat/y" });
    assert.deepEqual(sync([SHIPPED], [elsewhere, other]), { ...FROM_SHIP, claude_runs: 1 });
  });

  test("are empty and unspecified when nothing names them", () => {
    assert.deepEqual(sync([shippedEvent()]), { slice_id: "", tier: "unspecified", claude_runs: 0 });
    assert.deepEqual(sync([shippedEvent({ slice_id: "", tier: "unspecified" })], [run({ slice_id: "" })]), { slice_id: "", tier: "unspecified", claude_runs: 1 });
  });
});

describe("sync-outcomes.sh: what belongs to which PR", () => {
  const run = (more = {}) => ({
    ts: "2026-12-26T00:00:00Z", plugin_version: "1.0.0", repo: "work", branch: "", tier: "unspecified", role: "review", status: "ok",
    session_id: "", slice_id: "", tree: "", session_cost_usd: 1, ...more,
  });
  const merged = (number, headRefName, more = {}) => ({ ...MERGED_PR, number, headRefName, ...more });
  const at = (time) => `2026-12-26T${time}:00Z`;
  const ago = (hours) => new Date(Date.now() - hours * 3600_000).toISOString();
  let stubs = 0;
  /** Runs the script while the forge lists these merged PRs. */
  const runSync = (repo, prs, args = ["main"], env = {}) =>
    repo.run(SCRIPTS.syncOutcomes, args, { PATH: `${ghWithMerged(`bin-gh-prs-${++stubs}`, prs)}:${ENV.PATH}`, ...env });
  /** Syncs these merged PRs, and gives the rows of the ledger by the number of the PR, which has one row at most. */
  const sync = (repo, prs, args) => {
    const r = runSync(repo, prs, args);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    const rows = readLines(path.join(repo.telemetry, "synced_prs.jsonl"));
    const byPr = Object.fromEntries(rows.map((row) => [row.pr, row]));
    assert.equal(Object.keys(byPr).length, rows.length, "one row for each PR");
    return byPr;
  };
  const withTelemetry = (ships, runs = []) => {
    const repo = new Repo();
    writeLines(path.join(repo.telemetry, "ship_events.jsonl"), ships);
    writeLines(path.join(repo.telemetry, "runs.jsonl"), runs);
    return repo;
  };
  const pick = ({ pr, slice_id, tier, claude_runs, total_claude_usd }) => ({ pr, slice_id, tier, claude_runs, total_claude_usd });
  const claimed = (rows) => Object.values(rows).map((row) => [row.pr, row.claude_runs, row.total_claude_usd]);

  describe("the name of a branch that is used again", () => {
    const FIRST = shippedEvent({ pr: 5, branch: "feat/x", tree: "t5", sha: "sha-5", slice_id: "s-1", tier: "T1-trivial", plugin_version: "1.0.0" });
    const SECOND = shippedEvent({ pr: 9, branch: "feat/x", tree: "t9", sha: "sha-9", slice_id: "s-2", tier: "T4-high-risk", plugin_version: "2.0.0" });
    const OF_SECOND = { slice_id: "s-2", tier: "T4-high-risk" };
    const LATER = [
      run({ ...OF_SECOND, session_cost_usd: 2 }),
      run({ ...OF_SECOND, branch: "feat/x", tree: "t9", session_cost_usd: 4 }),
      run({ ...OF_SECOND, branch: "feat/x", tree: "t8", session_cost_usd: 8 }), // an earlier round
      run({ branch: "feat/x", tree: "t9", session_cost_usd: 16 }),
      run({ branch: "feat/x", circuit_breaker: { routing: OF_SECOND }, session_cost_usd: 32 }),
    ];

    test("does not bring the later PR into the row of the earlier one", () => {
      const repo = withTelemetry([FIRST, SECOND], LATER);
      const row = sync(repo, [merged(5, "feat/x", { headRefOid: "sha-5" })])[5];
      assert.deepEqual(pick(row), { pr: 5, slice_id: "s-1", tier: "T1-trivial", claude_runs: 0, total_claude_usd: 0 });
      assert.deepEqual([row.plugin_version, row.first_ship_sha_matched, row.first_push_green_inferred], ["1.0.0", true, true]);
    });

    test("gives each PR its own runs, whether they merge together or one after the other", () => {
      const OWN = [run({ slice_id: "s-1", tier: "T1-trivial", branch: "feat/x", tree: "t5", session_cost_usd: 64 }), run({ slice_id: "s-1", session_cost_usd: 128 })];
      const prs = [merged(9, "feat/x"), merged(5, "feat/x")];
      const together = sync(withTelemetry([FIRST, SECOND], [...OWN, ...LATER]), prs);
      assert.deepEqual(pick(together[5]), { pr: 5, slice_id: "s-1", tier: "T1-trivial", claude_runs: 2, total_claude_usd: 192 });
      assert.deepEqual(pick(together[9]), { pr: 9, ...OF_SECOND, claude_runs: 5, total_claude_usd: 62 });

      const repo = withTelemetry([FIRST], OWN);
      sync(repo, [prs[1]]);
      writeLines(path.join(repo.telemetry, "ship_events.jsonl"), [FIRST, SECOND]);
      writeLines(path.join(repo.telemetry, "runs.jsonl"), [...OWN, ...LATER]);
      assert.deepEqual(sync(repo, prs), together);
    });

    test("runs after the merge of a PR wait for the PR that ships them, and those before it are its own", () => {
      const own = [
        run({ branch: "feat/x", ts: at("00:30") }),
        run({ branch: "feat/x", ts: at("01:30"), tree: "t6", role: "rereview", session_cost_usd: 8 }), // shipped, not merged yet
      ];
      const later = [
        run({ ...OF_SECOND, branch: "feat/x", ts: at("03:00"), session_cost_usd: 2 }),
        run({ tier: OF_SECOND.tier, branch: "feat/x", ts: at("03:30"), session_cost_usd: 4 }),
      ];
      const prs = [merged(9, "feat/x", { mergedAt: at("05:00") }), merged(5, "feat/x", { mergedAt: at("02:00") })];
      for (const names of [{ slice_id: "s-1", tier: "T1-trivial" }, { slice_id: "", tier: "unspecified" }]) {
        const first = { ...FIRST, ...names, ts: at("01:00") };
        const repo = withTelemetry([first], [...own, ...later]);
        const before = sync(repo, [prs[1]]);
        assert.deepEqual(pick(before[5]), { pr: 5, ...names, claude_runs: 2, total_claude_usd: 9 });

        const ships = [first, { ...SECOND, ts: at("04:00") }];
        writeLines(path.join(repo.telemetry, "ship_events.jsonl"), ships);
        const after = sync(repo, prs);
        assert.deepEqual(after[5], before[5]);
        assert.deepEqual(pick(after[9]), { pr: 9, ...OF_SECOND, claude_runs: 2, total_claude_usd: 6 });
        assert.deepEqual(sync(withTelemetry(ships, [...own, ...later]), prs), after, "the same when they merge together");
      }
    });

    test("two PRs of one slice share no run", () => {
      const ships = [{ ...FIRST, ts: at("02:00") }, { ...SECOND, slice_id: "s-1", ts: at("06:00") }];
      const runs = [
        ["01:00", "feat/x", "t4", 1], ["01:30", "feat/x", "t5", 2], ["01:00", "", "", 16], // of PR 5: an earlier round, what it shipped, no branch
        ["04:00", "feat/x", "t8", 4], ["05:00", "feat/x", "t9", 8], ["04:00", "", "", 32], // of PR 9
      ].map(([time, branch, tree, session_cost_usd]) => run({ slice_id: "s-1", ts: at(time), branch, tree, session_cost_usd }));
      const prs = [merged(9, "feat/x", { mergedAt: at("07:00") }), merged(5, "feat/x", { mergedAt: at("03:00") })];
      assert.deepEqual(claimed(sync(withTelemetry(ships, runs), prs)), [[5, 3, 19], [9, 3, 44]]);

      const repo = withTelemetry([ships[0]], runs); // the runs of PR 9 are there before it ships
      assert.deepEqual(claimed(sync(repo, [prs[1]])), [[5, 3, 19]]);
      writeLines(path.join(repo.telemetry, "ship_events.jsonl"), ships);
      assert.deepEqual(claimed(sync(repo, prs)), [[5, 3, 19], [9, 3, 44]]);
    });

    test("a synced PR keeps its runs when the forge does not list it any more", () => {
      const runs = [run({ branch: "feat/x", ts: at("01:00") }), run({ branch: "feat/x", ts: at("04:00"), session_cost_usd: 4 })];
      const repo = withTelemetry([], runs);
      assert.deepEqual(claimed(sync(repo, [merged(5, "feat/x", { mergedAt: at("03:00") })])), [[5, 1, 1]]);
      writeLines(path.join(repo.telemetry, "ship_events.jsonl"), [{ ...SECOND, ts: at("06:00") }]);
      assert.deepEqual(claimed(sync(repo, [merged(9, "feat/x", { mergedAt: at("07:00") })])), [[5, 1, 1], [9, 1, 4]]);
    });

    test("--refresh leaves the runs of a PR that it does not recompute with that PR", () => {
      const runs = [run({ branch: "feat/x", ts: at("01:00") }), run({ branch: "feat/x", ts: at("04:00"), session_cost_usd: 4 })];
      const five = merged(5, "feat/x", { mergedAt: at("03:00") });
      const nine = merged(9, "feat/x", { mergedAt: at("07:00") });
      // PR 5 is known by its row alone, or also by a SHIPPED event, which does not say that it merged.
      for (const ships of [[], [shippedEvent({ pr: 5, branch: "feat/x", tree: "t5", ts: at("02:00") })]]) {
        const repo = withTelemetry(ships, runs);
        sync(repo, [five]);
        writeLines(path.join(repo.telemetry, "ship_events.jsonl"), [...ships, { ...SECOND, ts: at("06:00") }]);
        const rows = sync(repo, [nine]);
        assert.deepEqual(claimed(rows), [[5, 1, 1], [9, 1, 4]]);
        assert.deepEqual(sync(repo, [nine], ["--refresh", "main", "1"]), rows);
        assert.deepEqual(sync(repo, [nine, five], ["--refresh", "main"]), rows);
      }
    });

    test("--refresh takes a PR that the forge lists from the forge, not from its old row", () => {
      const five = merged(5, "feat/x", { mergedAt: ago(3) });
      const stale = withTelemetry([], [run({ slice_id: "s-1", branch: "feat/x", ts: ago(4) })]);
      const right = sync(stale, [five]);
      writeLines(path.join(stale.telemetry, "synced_prs.jsonl"), [{ ...right[5], slice_id: "s-old", claude_runs: 9 }]);
      assert.deepEqual(sync(stale, [five], ["--refresh", "main"]), right);

      // While its checks run again its old row stays, and no other PR gets its run.
      const nine = merged(9, "feat/x", { mergedAt: ago(1) });
      const repo = withTelemetry([{ ...SECOND, ts: ago(1.5) }], [
        run({ branch: "feat/x", ts: ago(4) }), run({ branch: "feat/x", ts: ago(2), session_cost_usd: 4 }),
      ]);
      const rows = sync(repo, [nine, five]);
      assert.deepEqual(claimed(rows), [[5, 1, 1], [9, 1, 4]]);
      assert.deepEqual(sync(repo, [nine, { ...five, statusCheckRollup: [{ state: "PENDING" }] }], ["--refresh", "main"]), rows);
    });

    test("holds and rejects, which name no PR, still count", () => {
      const gate = (event, more = {}) => ({ ts: "2026-12-26T00:00:00Z", plugin_version: "0.9.0", repo: "work", branch: "feat/x", event, reason: "r", tree: "t4", ...more });
      const repo = withTelemetry([gate("HOLD"), gate("REJECT"), FIRST, gate("HOLD"), gate("HOLD", { branch: "feat/y" }), gate("HOLD", { forge: "gitea" })]);
      const row = sync(repo, [merged(5, "feat/x")])[5];
      assert.deepEqual([row.ship_holds, row.ship_rejects, row.slice_id, row.plugin_version], [2, 1, "s-1", "1.0.0"]);
    });
  });

  test("PRs that share a slice count no run twice", () => {
    const ships = [
      shippedEvent({ pr: 6, branch: "feat/b", tree: "t6", slice_id: "s-1" }),
      shippedEvent({ pr: 5, branch: "feat/a", tree: "t5", slice_id: "s-1" }),
    ];
    const onA = run({ slice_id: "s-1", branch: "feat/a", tree: "t5", session_cost_usd: 10 });
    const onB = run({ slice_id: "s-1", branch: "feat/b", tree: "t6", session_cost_usd: 3 });
    const nowhere = run({ slice_id: "s-1", session_cost_usd: 2 });
    const detached = run({ slice_id: "s-1", tree: "t6", session_cost_usd: 4 });
    const earlier = run({ slice_id: "s-1", branch: "feat/b", tree: "t0", session_cost_usd: 8 });
    const prs = [merged(6, "feat/b"), merged(5, "feat/a")];

    assert.deepEqual(claimed(sync(withTelemetry(ships, [onA, onB]), prs)), [[5, 1, 10], [6, 1, 3]]);
    // A run on no branch and of no shipped tree goes to the first PR, one of a tree or a branch to its PR.
    assert.deepEqual(claimed(sync(withTelemetry(ships, [onA, onB, nowhere, detached, earlier]), prs)), [[5, 2, 12], [6, 3, 15]]);

    // The same when the PRs merge one after the other, whichever is first.
    for (const order of [prs, [...prs].reverse()]) {
      const repo = withTelemetry(ships, [onA, onB, nowhere, detached, earlier]);
      sync(repo, [order[0]]);
      assert.deepEqual(claimed(sync(repo, order)), [[5, 2, 12], [6, 3, 15]]);
    }

    // The branch of a merged PR is its own also without a ship event.
    assert.deepEqual(claimed(sync(withTelemetry([ships[1]], [onA, onB, nowhere]), prs)), [[5, 2, 12], [6, 1, 3]]);
  });

  test("a run counts by the slice that the circuit breaker found, also when the branch was renamed", () => {
    const repo = withTelemetry([shippedEvent({ branch: "feat/renamed", tree: "tree-5", slice_id: "s-5", tier: "T3-cross-file" })], [
      run({ branch: "feat/old", tree: "tree-4", circuit_breaker: { routing: { slice_id: "s-5", tier: "T3-cross-file" } }, session_cost_usd: 2.5 }),
      run({ branch: "feat/old", tree: "tree-4", circuit_breaker: { routing: { slice_id: "s-6", tier: "T1-trivial" } }, session_cost_usd: 7 }),
    ]);
    const row = sync(repo, [merged(5, "feat/renamed")])[5];
    assert.deepEqual({ ...pick(row), review_rounds: row.review_rounds }, {
      pr: 5, slice_id: "s-5", tier: "T3-cross-file", claude_runs: 1, total_claude_usd: 2.5, review_rounds: 1,
    });
  });

  test("rework between the SHIPPED event of a PR and its merge counts, and nothing after the merge does", () => {
    const on = (time, session_cost_usd, more = {}) =>
      run({ branch: "feat/old", tree: "t6", role: "rereview", ts: at(time), session_cost_usd, ...more });
    const repo = withTelemetry([shippedEvent({ tree: "t5", slice_id: "s-1", ts: at("01:00") })], [
      on("00:30", 1, { tree: "t5", role: "review" }),
      on("01:30", 2),
      on("02:00", 4, { slice_id: "s-1", role: "implement" }), // at the time of the merge
      on("01:30", 8, { slice_id: "s-2" }),
      on("02:01", 16),
    ]);
    const prs = [merged(5, "feat/old", { mergedAt: at("02:00") })];
    const rows = sync(repo, prs);
    assert.deepEqual([rows[5].claude_runs, rows[5].review_rounds, rows[5].total_claude_usd], [3, 2, 7]);
    assert.deepEqual(sync(repo, prs, ["--refresh", "main"]), rows);
  });

  test("a PR has as many review rounds as trees were reviewed, and only from four on is that churn", () => {
    const TREES = ["a", "b", "c", "d"].map((digit) => digit.repeat(40));
    const reviewsOf = (...trees) => trees.map((tree, i) => run({ branch: "feat/old", tree, role: i ? "rereview" : "review" }));
    const [A, B, C, D] = TREES;
    for (const [trees, rounds] of [[[A, A, B, B, C, C, A], 3], [[A, B, C, D], 4]]) {
      const failed = run({ branch: "feat/old", tree: "e".repeat(40), status: "timeout" });
      const repo = withTelemetry([shippedEvent({ slice_id: "s-1" })], reviewsOf(...trees));
      const row = sync(repo, [merged(5, "feat/old")])[5];
      assert.deepEqual([row.claude_runs, row.review_rounds], [trees.length, rounds]);
      const r = repo.run(SCRIPTS.retro);
      assert.equal(r.status, 0, r.stdout + r.stderr);
      const found = section(r.stdout, "0. ANOMALY");
      assert.match(found, new RegExp(`"rework_churn_alert": ${rounds >= 4}`));
      assert.match(found, new RegExp(`"high_review_rounds_count": ${rounds >= 4 ? 1 : 0}`));

      const withFailed = sync(withTelemetry([shippedEvent({ slice_id: "s-1" })], [...reviewsOf(...trees), failed]), [merged(5, "feat/old")])[5];
      assert.deepEqual([withFailed.claude_runs, withFailed.review_rounds], [trees.length + 1, rounds], "a review that failed is a run and no round");
    }
  });

  test("a run goes to the PR of its slice that shipped first, also when another one merges first", () => {
    const ships = [
      shippedEvent({ pr: 5, branch: "feat/a", tree: "t5", slice_id: "s-1", ts: at("01:00") }),
      shippedEvent({ pr: 6, branch: "feat/b", tree: "t6", slice_id: "s-1", ts: at("02:00") }),
    ];
    const prs = [merged(5, "feat/a", { mergedAt: at("06:00") }), merged(6, "feat/b", { mergedAt: at("03:00") })];
    const repo = withTelemetry(ships, [run({ slice_id: "s-1", ts: at("00:30") })]);
    assert.deepEqual(claimed(sync(repo, [prs[1]])), [[6, 0, 0]]);
    assert.deepEqual(claimed(sync(repo, prs)), [[5, 1, 1], [6, 0, 0]]);
  });

  test("a follow-up PR on another branch gets its own runs, though they were there before it shipped", () => {
    const ships = [
      shippedEvent({ pr: 5, branch: "feat/a", tree: "t5", slice_id: "s-1", ts: at("02:00") }),
      shippedEvent({ pr: 6, branch: "feat/b", tree: "t6", slice_id: "s-1", ts: at("06:00") }),
    ];
    // PR 5 merges at 05:00: until then a run on its branch is its own, and one of its slice elsewhere is not.
    const runs = [["01:00", "feat/a", 1], ["03:00", "feat/b", 2], ["03:30", "feat/a", 16], ["04:00", "feat/b", 4], ["04:30", "", 8]].map(
      ([time, branch, session_cost_usd]) => run({ slice_id: "s-1", ts: at(time), branch, tree: "t0", session_cost_usd }),
    );
    const prs = [merged(6, "feat/b", { mergedAt: at("07:00") }), merged(5, "feat/a", { mergedAt: at("05:00") })];
    const repo = withTelemetry([ships[0]], runs);
    assert.deepEqual(claimed(sync(repo, [prs[1]])), [[5, 2, 17]]);
    writeLines(path.join(repo.telemetry, "ship_events.jsonl"), ships);
    assert.deepEqual(claimed(sync(repo, prs)), [[5, 2, 17], [6, 3, 14]]);
    assert.deepEqual(claimed(sync(withTelemetry(ships, runs), prs)), [[5, 2, 17], [6, 3, 14]], "the same when they merge together");
  });

  test("runs after a PR that was closed without a merge go to the next PR of the slice", () => {
    const ships = [
      shippedEvent({ pr: 5, branch: "feat/a", tree: "t5", slice_id: "s-1", ts: at("01:00") }),
      shippedEvent({ pr: 6, branch: "feat/b", tree: "t6", slice_id: "s-1", ts: at("03:00") }),
    ];
    const runs = [
      run({ slice_id: "s-1", ts: at("02:00"), session_cost_usd: 2 }),
      run({ slice_id: "s-1", ts: at("02:30"), branch: "feat/b", session_cost_usd: 4 }),
      run({ slice_id: "s-1", ts: at("00:30"), session_cost_usd: 8 }), // stays with PR 5, which may be open still
    ];
    assert.deepEqual(claimed(sync(withTelemetry(ships, runs), [merged(6, "feat/b", { mergedAt: at("04:00") })])), [[6, 2, 6]]);
    // On one branch too: of a PR that has not merged, only the time of its SHIPPED event is known.
    const reused = ships.map((event) => ({ ...event, branch: "feat/x" }));
    const onX = [["00:30", 8], ["02:00", 2]].map(([time, session_cost_usd]) => run({ slice_id: "s-1", branch: "feat/x", ts: at(time), session_cost_usd }));
    assert.deepEqual(claimed(sync(withTelemetry(reused, onX), [merged(6, "feat/x", { mergedAt: at("04:00") })])), [[6, 1, 2]]);
  });

  test("times are compared as times, and one that cannot be read rules nothing out", () => {
    const late = run({ branch: "feat/old", ts: at("03:00") });
    // 02:00Z and 04:00Z: as text, both are later than the run.
    assert.deepEqual(sync(withTelemetry([], [late]), [merged(5, "feat/old", { mergedAt: "2026-12-26T10:00:00+08:00" })]), {});
    assert.deepEqual(claimed(sync(withTelemetry([], [late]), [merged(5, "feat/old", { mergedAt: "2026-12-26T12:00:00+08:00" })])), [[5, 1, 1]]);
    const ZONED = "2026-12-25T19:00:00.250-08:00"; // 03:00Z, with a fraction
    const odd = [undefined, null, 7, "", "soon", "2026-13-45T99:00:00Z"].map((ts) => run({ branch: "feat/old", ts }));
    const runs = [late, run({ branch: "feat/old", ts: at("03:01") }), ...odd];
    assert.deepEqual(claimed(sync(withTelemetry([], runs), [merged(5, "feat/old", { mergedAt: ZONED })])), [[5, 7, 7]]);
    // The time of a SHIPPED event too, which limits the runs that match by their slice alone.
    const bySlice = runs.map((r) => ({ ...r, slice_id: "s-5", branch: "" }));
    assert.deepEqual(claimed(sync(withTelemetry([shippedEvent({ slice_id: "s-5", ts: ZONED })], bySlice), [merged(5, "feat/old")])), [[5, 7, 7]]);
  });

  describe("ledgers that are damaged", () => {
    const TORN = '{"ts":"2026-12-26T00:0';
    const SHIPS = [5, 6].map((pr) => shippedEvent({ pr, branch: `feat/${pr}`, tree: `t${pr}` }));
    const RUNS = [5, 6].map((pr) => run({ branch: `feat/${pr}`, tree: `t${pr}` }));
    const PRS = [merged(6, "feat/6"), merged(5, "feat/5")];
    const ledger = (repo, name) => path.join(repo.telemetry, `${name}.jsonl`);
    const ledgers = (repo) => [ledger(repo, "synced_prs"), path.join(repo.stateDir, "synced_prs.jsonl")];
    const assertUnlocked = (repo) => {
      for (const dir of [repo.telemetry, repo.stateDir]) assert.ok(canLock(lockOf(dir)), dir);
    };

    test("a torn last line costs nothing but itself", () => {
      const repo = withTelemetry(SHIPS, RUNS);
      const row5 = sync(repo, [PRS[1]])[5];
      const damaged = ["runs", "ship_events", "synced_prs"].map((name) => ledger(repo, name));
      for (const file of new Set([...damaged, ...ledgers(repo)])) fs.appendFileSync(file, TORN);
      for (const said of [/^SYNCED 1 merged PR\(s\) -> /, /^SYNCED 0 new PRs \(up to date\)$/m]) {
        const r = runSync(repo, PRS);
        assert.equal(r.status, 0, r.stdout + r.stderr);
        assert.match(r.stdout, said);
        assert.deepEqual(r.stderr.trim().split("\n"), damaged.map((file) => `WARN: skipped 1 malformed line(s) in ${file}`));
        for (const file of ledgers(repo)) {
          const lines = fs.readFileSync(file, "utf8").split("\n");
          assert.deepEqual([JSON.parse(lines[0]), lines[1], lines[3], lines.length], [row5, TORN, "", 4], file);
          const { pr, claude_runs } = JSON.parse(lines[2]);
          assert.deepEqual({ pr, claude_runs }, { pr: 6, claude_runs: 1 }, file);
        }
      }

      // --refresh would write the ledger anew, and leaves one alone that it cannot read as a whole.
      const before = ledgers(repo).map((file) => fs.readFileSync(file, "utf8"));
      const r = runSync(repo, PRS, ["--refresh", "main"]);
      assert.notEqual(r.status, 0, r.stdout);
      assert.match(r.stderr, /^ERROR: malformed JSON in .*; left untouched$/m);
      assert.deepEqual(ledgers(repo).map((file) => fs.readFileSync(file, "utf8")), before);
      assertUnlocked(repo);
    });

    test("one that cannot be read fails the sync, and no row is written", () => {
      for (const name of ["synced_prs", "runs", "ship_events"]) {
        const repo = new Repo();
        writeLines(ledger(repo, "ship_events"), SHIPS);
        fs.rmSync(ledger(repo, name), { force: true });
        fs.mkdirSync(ledger(repo, name));
        const r = runSync(repo, PRS);
        assert.notEqual(r.status, 0, r.stdout);
        assert.equal(r.stderr, `ERROR: cannot read ${ledger(repo, name)}\n`);
        assert.doesNotMatch(r.stdout, /SYNCED/);
        for (const file of ledgers(repo)) assert.ok(!fs.existsSync(file) || fs.statSync(file).isDirectory(), file);
        assertUnlocked(repo);
      }
      const repo = withTelemetry(SHIPS);
      const [local, global] = ledgers(repo);
      fs.mkdirSync(global, { recursive: true });
      assert.notEqual(runSync(repo, PRS).status, 0);
      assert.equal(fs.existsSync(local), false, "a row in one ledger alone would never get into the other");
    });
  });

  test("a PR waits until its checks have concluded", () => {
    // Recent, because it does not wait for ever.
    const SHIP = shippedEvent({ slice_id: "s-5", ts: ago(2) });
    const DONE = { conclusion: "SUCCESS", status: "COMPLETED" };
    const withChecks = (statusCheckRollup) => [merged(5, "feat/old", { statusCheckRollup, mergedAt: ago(1) })];
    for (const open of [
      { conclusion: "", status: "IN_PROGRESS" }, { conclusion: "", status: "QUEUED" }, { conclusion: null, status: "PENDING" },
      { status: "waiting" }, { conclusion: "", status: "REQUESTED" }, { conclusion: "" }, { state: "PENDING" }, { state: "EXPECTED" },
    ]) {
      const repo = withTelemetry([SHIP]);
      assert.deepEqual(sync(repo, withChecks([DONE, open])), {}, JSON.stringify(open));
      const row = sync(repo, withChecks([DONE, { conclusion: "FAILURE", status: "COMPLETED" }]))[5];
      assert.deepEqual([row.ci_failed_checks, row.first_push_green_inferred], [1, false], JSON.stringify(open));
    }
    for (const [checks, failed, green] of [
      [[{ state: "SUCCESS" }], 0, true], [[{ conclusion: "SUCCESS" }], 0, true], [[DONE, { conclusion: "SKIPPED", status: "COMPLETED" }], 0, true],
      [[], 0, true], [null, null, null],
    ]) {
      const row = sync(withTelemetry([SHIP]), withChecks(checks))[5];
      assert.deepEqual([row.ci_failed_checks, row.first_push_green_inferred], [failed, green], JSON.stringify(checks));
    }
    // It holds no other PR up.
    const both = [...withChecks([{ state: "PENDING" }]), merged(6, "feat/b")];
    assert.deepEqual(Object.keys(sync(withTelemetry([SHIP, shippedEvent({ pr: 6, branch: "feat/b" })]), both)), ["6"]);
  });

  test("checks that have not concluded 24 h after the merge are unknown, and until then the PR is named as skipped", () => {
    const QUEUED = { conclusion: "", status: "QUEUED" };
    const FAILED = { conclusion: "FAILURE", status: "COMPLETED" };
    const SHIPS = [5, 6].map((pr) => shippedEvent({ pr, branch: `feat/${pr}`, tree: `t${pr}`, ts: ago(48) }));
    const pending = (mergedAt, open = QUEUED) => merged(5, "feat/5", { mergedAt, statusCheckRollup: [FAILED, open] });
    /** The numbers of the synced PRs, and what the script said, without the path of the ledger. */
    const outcome = (prs, ships = SHIPS, runs = []) => {
      const repo = withTelemetry(ships, runs);
      const r = runSync(repo, prs);
      assert.equal(r.status, 0, r.stdout + r.stderr);
      const file = path.join(repo.telemetry, "synced_prs.jsonl");
      return { rows: readLines(file), said: r.stdout.trim().replace(file, "<ledger>") };
    };
    const SKIPPED = { rows: [], said: "SYNCED 0 new PRs (1 skipped pending checks)" };
    /** The time so many hours ago on a clock that is so many hours ahead of UTC. */
    const zoned = (hours, ahead) =>
      ago(hours - ahead).replace(/\.\d+Z$/, `${ahead < 0 ? "-" : "+"}${String(Math.abs(ahead)).padStart(2, "0")}:00`);

    for (const [mergedAt, open] of [[ago(25), QUEUED], [ago(25), { state: "EXPECTED" }], [zoned(25, 8), QUEUED]]) {
      const { rows, said } = outcome([pending(mergedAt, open)]);
      assert.equal(said, "SYNCED 1 merged PR(s) -> <ledger>", mergedAt);
      assert.deepEqual(rows.map((row) => [row.pr, row.ts, row.ci_failed_checks, row.first_push_green_inferred]), [[5, mergedAt, null, null]]);
    }
    for (const [mergedAt, open] of [
      [ago(1), QUEUED], [ago(1), { state: "EXPECTED" }], [ago(23), QUEUED], [zoned(23, 8), QUEUED], [zoned(23, -8), QUEUED], ["soon", QUEUED], [null, QUEUED],
    ]) {
      assert.deepEqual(outcome([pending(mergedAt, open)]), SKIPPED, `${mergedAt}`);
    }

    const beside = outcome([pending(ago(1)), merged(6, "feat/6")]);
    assert.deepEqual(beside.rows.map((row) => row.pr), [6]);
    assert.equal(beside.said, "SYNCED 1 merged PR(s) -> <ledger> (1 skipped pending checks)");
    // One that nothing is known about here is not skipped for its checks.
    assert.deepEqual(outcome([pending(ago(1))], []), { rows: [], said: "SYNCED 0 new PRs (up to date)" });
    // While a PR waits, its run is not taken for one of another PR of the slice, on a branch that was renamed.
    const waiting = outcome([pending(ago(1)), merged(6, "feat/6")], [{ ...SHIPS[1], slice_id: "s-1" }], [run({ slice_id: "s-1", branch: "feat/5", ts: ago(49) })]);
    assert.deepEqual(waiting.rows.map((row) => [row.pr, row.claude_runs]), [[6, 0]]);
    assert.match(waiting.said, /\(1 skipped pending checks\)$/);
  });

  test("AHOO_SWARM_SYNC_LOCK_TRIES limits the attempts to 5 unless told otherwise, and does not wait after the last one", async (t) => {
    const repo = withTelemetry([shippedEvent()]);
    const { lock } = await holdLock(t, repo);
    // What it waits is counted, and not waited for.
    const code = `
import importlib.util, json, sys
sys.dont_write_bytecode = True
spec = importlib.util.spec_from_file_location("telemetry", sys.argv[1])
telemetry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(telemetry)
naps = []
telemetry.time.sleep = naps.append
try:
    telemetry.take_lock(sys.argv[2])
except telemetry.Failure as failure:
    print(json.dumps([failure.code, failure.text, naps]))
`;
    for (const [value, attempts] of [["1", 1], ["3", 3], ["12", 12], ["0", 5], ["05", 5], ["-1", 5], ["2.5", 5], ["many", 5], ["", 5], [undefined, 5]]) {
      const env = value === undefined ? ENV : { ...ENV, AHOO_SWARM_SYNC_LOCK_TRIES: value };
      const r = spawnSync("python3", ["-B", "-I", "-S", "-c", code, TELEMETRY, lock], { env, encoding: "utf8" });
      assert.equal(r.status, 0, r.stderr);
      assert.deepEqual(JSON.parse(r.stdout), [1, `ERROR: timed out waiting for lock: ${lock}`, Array(attempts - 1).fill(0.2)], `${value}`);
    }

    const r = repo.run(SCRIPTS.syncOutcomes, ["main"], { AHOO_SWARM_SYNC_LOCK_TRIES: "1" });
    assert.deepEqual([r.status, r.stdout], [1, ""], r.stderr);
    assert.ok(r.stderr.endsWith(`ERROR: timed out waiting for lock: ${lock}\n`), r.stderr);
    assert.equal(canLock(lock), false, "the other sync has it still");
  });

  test("a sync that is killed gives its lock back by itself, and the lock file stays the same one", async (t) => {
    const repo = withTelemetry([shippedEvent()]);
    const { lock, child } = await holdLock(t, repo);
    const { ino } = fs.statSync(lock);
    const once = { AHOO_SWARM_SYNC_LOCK_TRIES: "1" };
    const held = runSync(repo, [merged(5, "feat/old")], ["main"], once);
    assert.deepEqual([held.status, held.stdout, held.stderr], [1, "", `ERROR: timed out waiting for lock: ${lock}\n`]);

    const ended = new Promise((resolve) => child.once("exit", resolve));
    child.kill("SIGKILL");
    await ended;
    for (const said of [/^SYNCED 1 merged PR\(s\) -> /, /^SYNCED 0 new PRs \(up to date\)$/m]) {
      const r = runSync(repo, [merged(5, "feat/old")], ["main"], once);
      assert.deepEqual([r.status, r.stderr], [0, ""], r.stdout);
      assert.match(r.stdout, said);
      assert.equal(fs.statSync(lock).ino, ino, "whoever removed it could leave two syncs with a lock each");
      assert.ok(canLock(lock));
    }
  });

  test("a directory, which was the lock of an older version, holds while it is fresh, and gives way once it is stale", () => {
    const repo = withTelemetry([shippedEvent()]);
    const lock = lockOf(repo.telemetry);
    const owner = path.join(lock, "owner");
    write(owner, "an-older-sync\n");
    const syncAt = (age) => {
      const then = Date.now() / 1000 - age;
      fs.utimesSync(lock, then, then);
      return runSync(repo, [merged(5, "feat/old")], ["main"], { AHOO_SWARM_SYNC_LOCK_TRIES: "1" });
    };
    for (const age of [0, 60]) {
      const r = syncAt(age);
      assert.deepEqual([r.status, r.stdout, r.stderr], [1, "", `ERROR: timed out waiting for lock: ${lock}\n`], `${age} s`);
      assert.equal(fs.readFileSync(owner, "utf8"), "an-older-sync\n", `${age} s`);
      assert.deepEqual(readLines(path.join(repo.telemetry, "synced_prs.jsonl")), [], `${age} s`);
    }
    const r = syncAt(180);
    assert.deepEqual([r.status, r.stderr], [0, ""], r.stdout);
    assert.deepEqual(readLines(path.join(repo.telemetry, "synced_prs.jsonl")).map((row) => row.pr), [5]);
    assert.ok(fs.statSync(lock).isFile());
    assert.ok(canLock(lock));
  });

  test("W4-5: PRs that share a resumed session cost each what its own runs have added", () => {
    const shared = (branch, time, session_cost_usd, more = {}) => run({ branch, ts: at(time), session_id: "shared", session_cost_usd, ...more });
    const ships = [shippedEvent({ pr: 5, branch: "feat/a", tree: "t5" }), shippedEvent({ pr: 6, branch: "feat/b", tree: "t6" })];
    const prs = [merged(6, "feat/b"), merged(5, "feat/a")];
    const costs = (runs) => claimed(sync(withTelemetry(ships, runs), prs)).map(([pr, , cost]) => [pr, cost]);
    assert.deepEqual(costs([shared("feat/a", "01:00", 5), shared("feat/b", "02:00", 7)]), [[5, 5], [6, 2]]);
    assert.deepEqual(costs([shared("feat/b", "02:00", 7), shared("feat/a", "01:00", 5)]), [[5, 5], [6, 2]], "by the time, not by the place");
    assert.deepEqual(costs([shared("feat/a", "01:00", 3), shared("feat/b", "02:00", 5), shared("feat/a", "03:00", 8)]), [[5, 6], [6, 2]], "there and back");
    // A run of no PR has its share too, and a synthetic one has none.
    assert.deepEqual(costs([shared("feat/a", "01:00", 5), shared("feat/c", "02:00", 6), shared("feat/b", "03:00", 7)]), [[5, 5], [6, 1]]);
    assert.deepEqual(costs([shared("feat/a", "01:00", 5), shared("feat/a", "02:00", 50, { synthetic: true }), shared("feat/b", "03:00", 7)]), [[5, 5], [6, 2]]);

    // The same when the PRs merge one after the other.
    const repo = withTelemetry(ships, [shared("feat/a", "01:00", 5), shared("feat/b", "02:00", 7)]);
    assert.deepEqual(claimed(sync(repo, [prs[1]])), [[5, 1, 5]]);
    assert.deepEqual(claimed(sync(repo, prs)), [[5, 1, 5], [6, 1, 2]]);
  });

  test("W4-4: the merged PRs are mirrored to where AHOO_SWARM_STATE_DIR says, also when that is nowhere", () => {
    const PATH = `${ghWithMerged("bin-gh-mirror", [merged(5, "feat/old")])}:${ENV.PATH}`;
    const synced = (repo) => readLines(path.join(repo.telemetry, "synced_prs.jsonl")).map((row) => row.pr);
    const syncWith = (env) => {
      const repo = withTelemetry([shippedEvent()]);
      const r = repo.run(SCRIPTS.syncOutcomes, ["main"], { PATH, ...env });
      assert.deepEqual([r.status, r.stderr], [0, ""], r.stdout);
      assert.deepEqual(synced(repo), [5]);
      return repo;
    };
    const HOME = path.join(TMP, "home-mirror");
    syncWith({ HOME, AHOO_SWARM_STATE_DIR: "" });
    assert.equal(fs.existsSync(HOME), false);
    // The HOME of a user is none of the directories for temporary files, and this repository lies in one.
    syncWith({ HOME: NOBODY, AHOO_SWARM_STATE_DIR: undefined });
    assert.equal(fs.existsSync(NOBODY), false);
    const told = syncWith({ HOME: NOBODY });
    assert.deepEqual(readLines(path.join(told.stateDir, "synced_prs.jsonl")).map((row) => row.pr), [5]);
    assert.equal(fs.existsSync(NOBODY), false);
  });

  test("a row is written once when AHOO_SWARM_STATE_DIR is the directory of the repository, by whatever name", () => {
    const PATH = `${ghWithMerged("bin-gh-same-place", [merged(5, "feat/old")])}:${ENV.PATH}`;
    for (const name of ["itself", "a link", "another spelling"]) {
      const repo = withTelemetry([shippedEvent()]);
      const link = path.join(repo.out, "state-link");
      fs.symlinkSync(repo.telemetry, link);
      const AHOO_SWARM_STATE_DIR = { itself: repo.telemetry, "a link": link, "another spelling": `${repo.telemetry}/../telemetry/` }[name];
      const count = (ledger) => readLines(path.join(repo.telemetry, `${ledger}.jsonl`)).length;
      const go = (script, args) => {
        const r = repo.run(script, args, { PATH, AHOO_SWARM_STATE_DIR });
        assert.deepEqual([r.status, r.stderr], [0, ""], `${name}: ${r.stdout}`);
      };
      go(SCRIPTS.recordOutcome, ["-s", "s-1", "-c", "neon+opus-xhigh", "-r", "opus-xhigh"]);
      assert.equal(count("outcomes"), 1, name);
      // Two locks in one directory would be the same one, and the sync would wait for itself.
      for (const args of [["main"], ["main"], ["--refresh", "main"]]) {
        go(SCRIPTS.syncOutcomes, args);
        assert.equal(count("synced_prs"), 1, `${name}: ${args}`);
      }
    }
  });

  test("W4-5: --if-stale asks the forge only when the last sync is a while ago", () => {
    const repo = withTelemetry([shippedEvent()]);
    const calls = path.join(repo.out, "merged-calls");
    const file = path.join(repo.telemetry, "synced_prs.jsonl");
    const none = ghWithMerged("bin-gh-stale-none", []);
    const one = ghWithMerged("bin-gh-stale-one", [merged(5, "feat/old")]);
    /** What the script says, and whether it has asked the forge. */
    const go = (args, bin = one, env = {}) => {
      fs.rmSync(calls, { force: true });
      const r = repo.run(SCRIPTS.syncOutcomes, [...args, "main"], { PATH: `${bin}:${ENV.PATH}`, MERGED_CALLS: calls, ...env });
      assert.deepEqual([r.status, r.stderr], [0, ""], r.stdout);
      return [r.stdout.trim().replace(file, "<ledger>"), fs.existsSync(calls)];
    };
    const age = (seconds) => fs.utimesSync(file, Date.now() / 1000 - seconds, Date.now() / 1000 - seconds);
    const FRESH = ["SYNCED 0 new PRs (fresh)", false];
    const NOTHING_NEW = ["SYNCED 0 new PRs (up to date)", true];

    assert.deepEqual(go(["--if-stale"], none), NOTHING_NEW, "there is no ledger yet");
    assert.equal(fs.existsSync(file), false, "and none is made for nothing");
    assert.deepEqual(go(["--if-stale"]), ["SYNCED 1 merged PR(s) -> <ledger>", true]);
    assert.deepEqual(go(["--if-stale"]), FRESH);
    assert.deepEqual(go([]), NOTHING_NEW, "without the flag");
    age(290);
    assert.deepEqual(go(["--if-stale"]), FRESH);
    age(310);
    assert.deepEqual(go(["--if-stale"]), NOTHING_NEW);
    assert.deepEqual(go(["--if-stale"]), FRESH, "a sync without a new PR counts as well");
    assert.equal(readLines(file).length, 1);

    for (const [value, expected] of [["30", NOTHING_NEW], ["90", FRESH], ["0", NOTHING_NEW], ["soon", FRESH], ["", FRESH]]) {
      age(60);
      assert.deepEqual(go(["--if-stale"], one, { AHOO_SWARM_SYNC_STALE_SEC: value }), expected, value);
    }
    age(1);
    assert.deepEqual(go(["--if-stale", "--refresh"]), ["SYNCED 1 merged PR(s) -> <ledger>", true], "--refresh always asks");
  });

  test("W4-5: --timeout ends a forge that hangs, with everything that it has started, and leaves no lock", () => {
    const repo = withTelemetry([shippedEvent()]);
    const [parent, child] = ["parent", "child"].map((name) => path.join(repo.out, `${name}.pid`));
    // It does not listen to SIGTERM, and what it waits for does not either.
    const HANGS = `trap '' TERM; echo $$ >"${parent}"; sleep 30 & echo $! >"${child}"; wait; sleep 30`;
    const PATH = `${ghWithMerged("bin-gh-sync-hangs", HANGS)}:${ENV.PATH}`;
    const start = performance.now();
    const r = repo.run(SCRIPTS.syncOutcomes, ["--timeout", "3", "main"], { PATH }); // the calls before that one take a while too
    const took = (performance.now() - start) / 1000;
    assert.deepEqual([r.status, r.stdout], [1, ""], r.stderr);
    assert.match(r.stderr, /^ERROR: the forge has not answered within 3 s \(forge\.sh list-merged-prs\)$/m);
    assert.ok(took < 20, `${took} s`);
    const isGone = (file) => {
      try {
        process.kill(Number(fs.readFileSync(file, "utf8")), 0);
        return false;
      } catch (error) {
        return error.code === "ESRCH";
      }
    };
    for (const file of [parent, child]) {
      for (let i = 0; i < 40 && !isGone(file); i++) spawnSync("sleep", ["0.05"]); // until init has collected it
      assert.ok(isGone(file), file);
    }
    for (const dir of [repo.telemetry, repo.stateDir]) {
      assert.deepEqual(fs.readdirSync(dir).filter((name) => name.includes("synced_prs")), [], dir);
    }

    // One that answers in time is not disturbed, and what is no number of seconds is no call.
    const answers = `${ghWithMerged("bin-gh-sync-answers", [merged(5, "feat/old")])}:${ENV.PATH}`;
    assert.equal(repo.run(SCRIPTS.syncOutcomes, ["--timeout", "60", "main"], { PATH: answers }).status, 0);
    for (const args of [["--timeout"], ["--timeout", "0"], ["--timeout", "-1"], ["--timeout", "0.0"], ["--timeout", "soon"], ["--timeout", "5m"], ["--timeout", "main"], ["--bogus"]]) {
      const refused = repo.run(SCRIPTS.syncOutcomes, args, { PATH: answers });
      assert.deepEqual([refused.status, refused.stdout], [64, ""], `${args}`);
      assert.match(refused.stderr, /^Usage: sync-outcomes\.sh \[--refresh\] \[--if-stale\] \[--timeout SEC\] /, `${args}`);
    }
  });

  test("W4-5: reconcile.sh brings the merged PRs up to date, and neither waits for them nor fails with them", async (t) => {
    const one = ghWithMerged("bin-gh-reconcile", [merged(5, "feat/old")]);
    const noProcesses = stubBin("bin-no-processes", "ps", "exit 0"); // whatever runs beside this test
    const reconcile = (repo, bin = one, env = {}) => {
      const calls = path.join(repo.out, "merged-calls");
      fs.rmSync(calls, { force: true });
      const r = repo.run(SCRIPTS.reconcile, ["main"], { PATH: `${noProcesses}:${bin}:${ENV.PATH}`, MERGED_CALLS: calls, ...env });
      assert.equal(r.status, 0, r.stdout + r.stderr);
      assert.ok(r.stdout.endsWith("\n=== 5. LIVE LOCAL CLAUDE / BUILD PROCESSES ===\nNONE\n"), "the report says nothing about it");
      assert.doesNotMatch(r.stderr, /SYNCED|forge is offline|timed out/);
      return { asked: fs.existsSync(calls), synced: readLines(path.join(repo.telemetry, "synced_prs.jsonl")).map((row) => row.pr) };
    };
    const repo = withTelemetry([shippedEvent()]);
    assert.deepEqual(reconcile(repo, one, { AHOO_SWARM_NO_TELEMETRY: "1" }), { asked: false, synced: [] });
    assert.deepEqual(reconcile(repo), { asked: true, synced: [5] });
    assert.deepEqual(reconcile(repo), { asked: false, synced: [5] }, "a moment later");

    const offline = withTelemetry([shippedEvent()]);
    assert.deepEqual(reconcile(offline, ghWithMerged("bin-gh-reconcile-fails", 'echo "forge is offline" >&2; exit 1')), { asked: true, synced: [] });
    const locked = withTelemetry([shippedEvent()]);
    await holdLock(t, locked);
    assert.deepEqual(reconcile(locked), { asked: true, synced: [] });

    // Where no swarm is at work it leaves nothing that looks like one.
    const quiet = new Repo();
    assert.deepEqual(reconcile(quiet), { asked: false, synced: [] });
    assert.equal(fs.existsSync(quiet.telemetry), false);
  });
});

describe("a plugin that is not installed completely", () => {
  const PY = "skills/swarm-coordination/scripts/telemetry.py";
  const FORGE = "skills/pr-delivery/scripts/forge.sh";
  const source = (file) => fs.readFileSync(path.join(PLUGIN, file), "utf8");
  let copies = 0;
  /** A copy of the plugin, whose files can be damaged. */
  const copyPlugin = () => {
    const dir = path.join(TMP, `plugin-${++copies}`);
    fs.cpSync(PLUGIN, dir, { recursive: true });
    return dir;
  };
  const script = (plugin, name) => path.join(plugin, "skills/swarm-coordination/scripts", name);
  const LEDGERS = ["outcomes", "synced_prs"];
  const PATH = `${ghWithMerged("bin-gh-incomplete", [MERGED_PR])}:${ENV.PATH}`;
  const shipped = (...events) => {
    const repo = new Repo();
    writeLines(path.join(repo.telemetry, "ship_events.jsonl"), events);
    return repo;
  };

  test("F1: kpi.sh, retro.sh, sync-outcomes.sh and record-outcome.sh fail without a whole telemetry.py, and write nothing", () => {
    const CALLS = [
      ["kpi.sh", []], ["retro.sh", ["--strict"]], ["sync-outcomes.sh", ["main"]],
      ["record-outcome.sh", ["-s", "s1", "-c", "neon+opus-xhigh", "-r", "opus-xhigh"]],
    ];
    const plugin = copyPlugin();
    const telemetry = path.join(plugin, PY);
    const whole = source(PY);
    const MAIN = '\nif __name__ == "__main__":\n';
    assert.ok(whole.includes(MAIN));
    const written = (repo) =>
      [repo.telemetry, repo.stateDir].flatMap((dir) => LEDGERS.filter((name) => fs.existsSync(path.join(dir, `${name}.jsonl`))));

    for (const [name, text, isSilent] of [
      ["missing", null, false],
      ["empty", "", true],
      ["cut after 100 lines", `${whole.split("\n").slice(0, 100).join("\n")}\n`, true],
      ["cut before the call of main()", whole.slice(0, whole.indexOf(MAIN)), true],
      ["cut within the call of main()", whole.trimEnd().slice(0, -1), false],
    ]) {
      if (text === null) fs.rmSync(telemetry);
      else fs.writeFileSync(telemetry, text);
      if (isSilent) {
        const alone = spawnSync("python3", ["-B", "-I", "-S", telemetry, "kpi"], { env: ENV, encoding: "utf8" });
        assert.deepEqual([alone.status, alone.stdout, alone.stderr], [0, "", ""], `${name}: Python alone finds nothing wrong with it`);
      }
      for (const [wrapper, args] of CALLS) {
        const repo = shipped(shippedEvent());
        const r = repo.run(script(plugin, wrapper), args, { PATH });
        const said = `ERROR: ${telemetry} is missing or was cut short; is the plugin installed completely?\n`;
        assert.deepEqual([r.status, r.stdout, r.stderr], [1, "", said], `${wrapper}, ${name}`);
        assert.deepEqual(written(repo), [], `${wrapper}, ${name}`);
      }
    }

    // The same calls do their work with a whole one.
    fs.writeFileSync(telemetry, whole);
    const repo = shipped(shippedEvent());
    for (const [wrapper, args] of CALLS) {
      const r = repo.run(script(plugin, wrapper), args, { PATH });
      assert.deepEqual([r.status, r.stderr], [0, ""], `${wrapper}: ${r.stdout}`);
    }
    assert.deepEqual(written(repo), [...LEDGERS, ...LEDGERS]);
  });

  test("F2: sync-outcomes.sh takes the silence of the forge for no answer, and leaves the ledger as it is", () => {
    const plugin = copyPlugin();
    const forge = path.join(plugin, FORGE);
    const whole = source(FORGE);
    const ENTRY = "\n# Only when executed: ";
    assert.ok(whole.includes(ENTRY));
    const files = (repo) => [repo.telemetry, repo.stateDir].map((dir) => path.join(dir, "synced_prs.jsonl"));
    const SIX = shippedEvent({ pr: 6, branch: "feat/six", tree: "tree-6" });
    const both = ghWithMerged("bin-gh-incomplete-both", [{ ...MERGED_PR, number: 6, headRefName: "feat/six" }, MERGED_PR]);
    const go = (repo, bin = both) => repo.run(script(plugin, "sync-outcomes.sh"), ["main"], { PATH: `${bin}:${ENV.PATH}` });

    const NO_FORGE = `ERROR: ${forge} has named neither github nor gitea as the forge; is the plugin installed completely?\n`;
    const NO_LIST = "ERROR: the forge has answered nothing instead of a list of merged PRs\n";
    for (const [name, text, bin, said] of [
      ["an empty forge.sh", "", both, NO_FORGE],
      ["one that was cut before its entry point", whole.slice(0, whole.indexOf(ENTRY)), both, NO_FORGE],
      ["one that names another forge", "echo gitlab\n", both, NO_FORGE],
      ["one that names two", "echo github; echo gitea\n", both, NO_FORGE],
      ["one that says nothing about the merged PRs", '[ "$1" != detect ] || echo github\n', both, NO_LIST],
      ["a CLI that says nothing", whole, ghWithMerged("bin-gh-silent", ":"), NO_LIST],
      ["a CLI that says a blank line", whole, ghWithMerged("bin-gh-blank", "echo '  '"), NO_LIST],
    ]) {
      const repo = shipped(shippedEvent(), SIX);
      // PR 5 was synced a while ago, and PR 6 is still to come.
      fs.writeFileSync(forge, whole);
      assert.equal(go(repo, ghWithMerged("bin-gh-incomplete-one", [MERGED_PR])).status, 0, name);
      const old = Math.floor(Date.now() / 1000) - 1000;
      for (const file of files(repo)) fs.utimesSync(file, old, old);
      const before = files(repo).map((file) => fs.readFileSync(file, "utf8"));

      fs.writeFileSync(forge, text);
      const r = go(repo, bin);
      assert.deepEqual([r.status, r.stdout, r.stderr], [1, "", said], name);
      // --if-stale would take a new time for a sync that went well.
      for (const file of files(repo)) assert.equal(fs.statSync(file).mtimeMs, old * 1000, name);
      assert.deepEqual(files(repo).map((file) => fs.readFileSync(file, "utf8")), before, name);

      fs.writeFileSync(forge, whole);
      assert.equal(go(repo).status, 0, name);
      for (const file of files(repo)) assert.deepEqual(readLines(file).map((row) => row.pr), [5, 6], name);
    }

    // `[]` is an answer: nothing was merged.
    const r = go(shipped(shippedEvent()), ghWithMerged("bin-gh-incomplete-none", []));
    assert.deepEqual([r.status, r.stdout, r.stderr], [0, "SYNCED 0 new PRs (up to date)\n", ""]);
  });
});

describe("circuit-breaker.py: where its events go", () => {
  const BLOCKED = ["arm", "--scope", "branch:feat/x", "--action", "implement", "--level", "block", "--reason", "rounds do not converge"];
  const OVERRIDE = ["override", "--scope", "branch:feat/x", "--reason", "accepted by the owner"];
  const MAIN_BROKEN = ["main-broken", "arm", "--base", "main", "--sha", "abc1234", "--symptom", "build is red", "--owner", "lane-1"];
  /** Runs it with these variables; those that are undefined are unset. */
  const breaker = (repo, args, env = {}) => {
    const merged = { ...ENV, AHOO_SWARM_STATE_DIR: repo.stateDir, ...env };
    for (const key of Object.keys(merged)) if (merged[key] === undefined) delete merged[key];
    const r = spawnSync("python3", ["-B", "-I", "-S", CB, ...args], { cwd: repo.work, env: merged, encoding: "utf8" });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.doesNotMatch(r.stderr, /not logged/);
  };
  const events = (dir) => readLines(path.join(dir, "breaker_events.jsonl")).map((row) => row.event);

  test("W4-4: a synthetic run leaves an override on record in its repository, and nothing anywhere else", () => {
    const SYNTHETIC = { AHOO_SWARM_NO_TELEMETRY: "1" };
    const repo = new Repo();
    for (const args of [BLOCKED, MAIN_BROKEN, ["main-broken", "clear", "--reason", "it is green again"]]) breaker(repo, args, SYNTHETIC);
    assert.deepEqual([events(repo.telemetry), events(repo.stateDir)], [[], []]);
    breaker(repo, OVERRIDE, SYNTHETIC);
    assert.deepEqual([events(repo.telemetry), events(repo.stateDir)], [["override"], []]);
    const HOME = path.join(repo.out, "home");
    breaker(repo, BLOCKED, { ...SYNTHETIC, HOME, AHOO_SWARM_STATE_DIR: undefined });
    breaker(repo, OVERRIDE, { ...SYNTHETIC, HOME, AHOO_SWARM_STATE_DIR: undefined });
    assert.deepEqual([events(repo.telemetry), events(repo.stateDir)], [["override", "override"], []]);
    assert.equal(fs.existsSync(HOME), false);

    // A real run leaves both, here and there.
    for (const args of [BLOCKED, OVERRIDE, MAIN_BROKEN]) breaker(repo, args);
    assert.deepEqual(events(repo.stateDir), ["arm", "override", "arm"]);
    assert.deepEqual(events(repo.telemetry), ["override", "override", "arm", "override", "arm"]);
  });

  test("W4-4: an override that cannot be put on record waives nothing, in a synthetic run too", () => {
    const repo = new Repo();
    breaker(repo, BLOCKED);
    fs.rmSync(repo.telemetry, { recursive: true });
    write(repo.telemetry, "in the way\n");
    const before = fs.readFileSync(repo.scopeFile(), "utf8");
    for (const env of [{}, { AHOO_SWARM_NO_TELEMETRY: "1" }]) {
      const r = spawnSync("python3", ["-B", "-I", "-S", CB, ...OVERRIDE], {
        cwd: repo.work, env: { ...ENV, AHOO_SWARM_STATE_DIR: repo.stateDir, ...env }, encoding: "utf8",
      });
      assert.notEqual(r.status, 0, r.stdout);
      assert.match(r.stderr, /cannot write breaker telemetry/);
      assert.equal(fs.readFileSync(repo.scopeFile(), "utf8"), before);
    }
  });

  test("W4-4: an empty AHOO_SWARM_STATE_DIR means nowhere, and a repository among temporary files leaves nothing in the HOME of a user", () => {
    const HOME = path.join(TMP, "home-breaker");
    const inHome = path.join(HOME, ".gemini/config/state/ahoo-claude-swarm");
    const armed = (env) => {
      const repo = new Repo();
      breaker(repo, BLOCKED, env);
      assert.deepEqual(events(repo.telemetry), ["arm"]);
      return repo;
    };
    armed({ HOME, AHOO_SWARM_STATE_DIR: "" });
    assert.equal(fs.existsSync(HOME), false);
    armed({ HOME: NOBODY, AHOO_SWARM_STATE_DIR: undefined });
    assert.deepEqual(events(armed({ HOME: NOBODY }).stateDir), ["arm"], "where it is told, it writes");
    assert.equal(fs.existsSync(NOBODY), false);
    armed({ HOME, AHOO_SWARM_STATE_DIR: undefined }); // this one is among temporary files itself
    assert.deepEqual(events(inHome), ["arm"]);
  });

  test("W4-4: circuit-breaker.py and telemetry.py agree about where that is", () => {
    const code = `
import importlib.util, json, os, sys, tempfile
sys.dont_write_bytecode = True
def load(name, file):
    spec = importlib.util.spec_from_file_location(name, file)
    sys.modules[name] = module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module
sys.path.insert(0, os.path.dirname(sys.argv[1]))
import cb.state
telemetry = load("telemetry", sys.argv[2])
temp = tempfile.gettempdir()
places = ["/tmp", "/tmp/x/.git", "/tmpfoo/.git", "/private/tmp/x", "/var/folders/a/b/T/x", "/var/foldersx", "/srv/work/.git", "/", temp, temp + "/x", sys.argv[3] + "/x"]
found = {place: [cb.state._is_temp_path(place), telemetry.is_temp_path(place)] for place in places}
mirrors = []
for state in (None, "", "/srv/state"):
    for home in (None, "", "/srv/home", "/tmp/home"):
        for name, value in (("AHOO_SWARM_STATE_DIR", state), ("HOME", home)):
            os.environ.pop(name, None)
            if value is not None:
                os.environ[name] = value
        for gitdir in ("/srv/work/.git", "/tmp/work/.git"):
            mirrors.append([state, home, gitdir, cb.state._mirror_dir(gitdir), telemetry.mirror_dir(gitdir)])
print(json.dumps([temp, found, mirrors]))
`;
    const scratch = path.join(TMP, "scratch"); // a TMPDIR of its own
    fs.mkdirSync(scratch);
    const r = spawnSync("python3", ["-B", "-I", "-S", "-c", code, CB, TELEMETRY, scratch], { cwd: TMP, env: { ...ENV, TMPDIR: scratch }, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    const [temp, found, mirrors] = JSON.parse(r.stdout);
    const TEMPORARY = ["/tmp", "/tmp/x/.git", "/private/tmp/x", "/var/folders/a/b/T/x", temp, `${temp}/x`, `${scratch}/x`];
    for (const [place, said] of Object.entries(found)) {
      const expected = TEMPORARY.includes(place);
      assert.deepEqual(said, [expected, expected], place);
    }
    const IN_HOME = ".gemini/config/state/ahoo-claude-swarm";
    for (const [state, home, gitdir, ...said] of mirrors) {
      const isScratch = gitdir.startsWith("/tmp/") && home === "/srv/home";
      const expected = state ?? (home && !isScratch ? `${home}/${IN_HOME}` : "");
      assert.deepEqual(said, [expected, expected], JSON.stringify([state, home, gitdir]));
    }
  });
});
