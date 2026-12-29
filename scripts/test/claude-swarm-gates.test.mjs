import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const PLUGIN = fs.realpathSync(path.join(ROOT, "plugins", "ahoo-claude-swarm")); // the scripts print real paths
const CB = path.join(PLUGIN, "skills/claude-collab/scripts/circuit-breaker.py");
const SCRIPTS = {
  shipGate: path.join(PLUGIN, "skills/pr-delivery/scripts/ship-gate.sh"),
  reconcile: path.join(PLUGIN, "skills/swarm-coordination/scripts/reconcile.sh"),
  retro: path.join(PLUGIN, "skills/swarm-coordination/scripts/retro.sh"),
  recordOutcome: path.join(PLUGIN, "skills/swarm-coordination/scripts/record-outcome.sh"),
  ship: path.join(PLUGIN, "skills/pr-delivery/scripts/ship.sh"),
  leakScan: path.join(PLUGIN, "skills/pr-delivery/scripts/leak-scan.sh"),
  kpi: path.join(PLUGIN, "skills/swarm-coordination/scripts/kpi.sh"),
  syncOutcomes: path.join(PLUGIN, "skills/swarm-coordination/scripts/sync-outcomes.sh"),
  evalReplay: path.join(PLUGIN, "skills/claude-collab/scripts/eval-replay.sh"),
  claim: path.join(PLUGIN, "skills/swarm-coordination/scripts/claim.sh"),
  claimCheck: path.join(PLUGIN, "skills/swarm-coordination/scripts/claim-check.py"),
};
const SCHEMA_SHA256 = createHash("sha256")
  .update(fs.readFileSync(path.join(PLUGIN, "skills/claude-collab/schemas/findings.json")))
  .digest("hex");

const TMP = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "claude-swarm-gates-")));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

const write = (file, text, mode) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text, mode ? { mode } : undefined);
};
const readJson = (file) => JSON.parse(fs.readFileSync(file, "utf8"));
const readLines = (file) =>
  fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : [];
const writeLines = (file, rows) => write(file, rows.map((r) => `${JSON.stringify(r)}\n`).join(""));

/** A directory for the front of PATH, with one stub command. */
const stubBin = (name, command, body) => {
  write(path.join(TMP, name, command), `#!/bin/sh\n${body}\n`, 0o755);
  return path.join(TMP, name);
};
const GH_NO_PRS = stubBin("bin-gh", "gh", 'echo "[]"');
const GH_BROKEN = stubBin("bin-gh-broken", "gh", "exit 1");
const GH_SHIPS = stubBin(
  "bin-gh-ships",
  "gh",
  `case "$1 $2" in
  "pr list") echo "[]" ;;
  "pr create") echo "https://github.com/org/repo/pull/7" ;;
  "repo view") echo "org/repo" ;;
  *) exit 1 ;;
esac`,
);
const PYTHON_BROKEN = stubBin("bin-python-broken", "python3", "exit 1");

// Nothing of the machine that runs the tests: no settings of this plugin, and an empty home directory.
const ENV = Object.fromEntries(Object.entries(process.env).filter(([k]) => !k.startsWith("AHOO_SWARM_")));
ENV.HOME = path.join(TMP, "home");
ENV.PATH = `${GH_NO_PRS}:${process.env.PATH}`;
fs.mkdirSync(ENV.HOME);

const git = (cwd, ...args) =>
  execFileSync("git", ["-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", ...args], {
    encoding: "utf8",
    env: ENV,
    stdio: ["ignore", "pipe", "pipe"],
  }).trim();

let repoCount = 0;

/**
 * A clone with a commit on feat/x, and a way to run the scripts in it with the bash that macOS ships. Its review is
 * recorded by approve(), at the latest when it is shipped: before that nothing is in .git/collab.
 */
class Repo {
  constructor({ base = "main", origin = true } = {}) {
    const dir = path.join(TMP, `repo-${++repoCount}`);
    this.sidCount = 0;
    this.base = base;
    this.work = path.join(dir, "work");
    this.git = path.join(this.work, ".git");
    this.breakers = path.join(this.git, "collab/breakers");
    this.critics = path.join(this.git, "collab/critics");
    this.slices = path.join(this.git, "collab/slices");
    this.telemetry = path.join(this.git, "collab/telemetry");
    this.mainBroken = path.join(this.git, "collab/main-broken.json");
    this.stateDir = path.join(dir, "state");
    this.out = path.join(dir, "out");
    this.receipt = path.join(this.out, "receipt.json");
    fs.mkdirSync(this.work, { recursive: true });
    fs.mkdirSync(this.out, { recursive: true });
    git(this.work, "init", "-q", "-b", base);
    git(this.work, "config", "user.name", "t");
    git(this.work, "config", "user.email", "t@t");
    write(path.join(this.work, "src/app.py"), "x = 0\n");
    this.commit();
    if (origin) {
      git(dir, "init", "-q", "--bare", "-b", base, "origin.git");
      git(this.work, "remote", "add", "origin", path.join(dir, "origin.git"));
      git(this.work, "push", "-qu", "origin", base);
      git(this.work, "remote", "set-head", "origin", base);
    }
    git(this.work, "checkout", "-qb", "feat/x");
    write(path.join(this.work, "src/app.py"), "x = 1\n");
    this.commit();
  }

  commit() {
    git(this.work, "add", "-A");
    git(this.work, "commit", "-qm", "change");
  }

  branch() {
    return git(this.work, "branch", "--show-current");
  }

  /**
   * Writes a slice contract of the branch that is checked out, and returns its file. A T2 slice counts as implemented
   * already, unless `routed` is false.
   */
  slice({ slice_id, routed = true, ...more }) {
    const file = path.join(this.slices, `${slice_id}.json`);
    const contract = { slice_id, tier: "T2-localized", branch: this.branch(), allowed_paths: ["**"], ...more };
    write(file, JSON.stringify(contract));
    if (contract.tier === "T2-localized" && routed) this.seedImplement(slice_id);
    return file;
  }

  /** What the run ledger has of a slice that an implement run has built, whatever its branch was called then. */
  seedImplement(slice_id) {
    fs.mkdirSync(this.telemetry, { recursive: true });
    fs.appendFileSync(
      path.join(this.telemetry, "runs.jsonl"),
      `${JSON.stringify({ role: "implement", status: "ok", slice_id, branch: "" })}\n`,
    );
  }

  /** A contract that asks for nothing, unless there is one already: a swarm reviews no production code without one. */
  defaultSlice() {
    if (fs.existsSync(this.slices) && fs.readdirSync(this.slices).some((n) => n.endsWith(".json"))) return;
    this.slice({ slice_id: "s-default" });
  }

  hasCriticForHead() {
    if (!fs.existsSync(this.critics)) return false;
    const headTree = git(this.work, "rev-parse", "HEAD^{tree}");
    for (const name of fs.readdirSync(this.critics)) {
      if (!name.endsWith(".json")) continue;
      try {
        if (readJson(path.join(this.critics, name)).tree === headTree) return true;
      } catch {
        // ignore unreadable critic files
      }
    }
    return false;
  }

  /** Records a non-Claude critic review for HEAD. */
  recordCritic({ model = "gemini-4-neon-high", verdict = "approved", openBlocking = 0, base, reportText } = {}) {
    const remote = `origin/${this.base}`;
    const baseRef = base ?? (git(this.work, "for-each-ref", `refs/remotes/${remote}`) ? remote : this.base);
    const seq = ++this.sidCount;
    const report = path.join(this.out, `critic-${seq}.md`);
    write(report, reportText ?? `Critic review #${seq}: diff verified.\n`);
    return this.mustCb(
      "record-critic",
      "--model", model,
      "--verdict", verdict,
      "--open-blocking", String(openBlocking),
      "--report", report,
      "--base", baseRef,
    );
  }

  /**
   * A review of HEAD that approves it, recorded as claude-run.sh does it. `more` goes into the receipt, also over what
   * `record` says in `circuit_breaker`, and `findings` into the output of the reviewer.
   * With `record: false` only the receipt is written, and no circuit breaker knows it.
   * Records a second-model critic unless `critic: false`, the review did not approve, or the diff is empty.
   */
  approve(more = {}, { defaultSlice = true, record = true, critic = true, base, findings = [] } = {}) {
    if (record && defaultSlice) this.defaultSlice();
    const branch = this.branch();
    const remote = `origin/${this.base}`;
    const baseRef = base ?? (git(this.work, "for-each-ref", `refs/remotes/${remote}`) ? remote : this.base);
    const bind = JSON.parse(this.mustCb("binding", "--base", baseRef, "--branch", branch).stdout);
    const sid = more.session_id || `sid-${++this.sidCount}`;
    const receipt = {
      receipt_version: 2,
      role: "review",
      session_origin_role: "review",
      status: "ok",
      cli_exit_code: 0,
      verdict: "approved",
      open_blocking: 0,
      open_minor: 0,
      not_checked_count: 0,
      not_checked_material: 0,
      reviewed_files_count: 1,
      minor_undisposed: 0,
      open_suspected: 0,
      independence: "fresh",
      model: "claude-opus-5-6",
      actual_models: ["claude-opus-5-6"],
      effort: "xhigh",
      schema_sha256: SCHEMA_SHA256,
      session_id: sid,
      ...bind,
      ...more,
    };
    if (!record) return write(this.receipt, JSON.stringify(receipt));

    const ticket = path.join(this.out, "ticket.json");
    const raw = path.join(this.out, "raw.json");
    this.mustCb(
      "preflight", "--role", receipt.role, "--branch", branch, "--base", baseRef, "--session-id", sid,
      "--ticket", ticket, "--receipt", this.receipt,
    );
    write(raw, JSON.stringify({ subtype: "success", structured_output: { verdict: receipt.verdict, findings, not_checked: [] } }));
    write(this.receipt, JSON.stringify(receipt));
    this.mustCb("record", "--ticket", ticket, "--subject", bind.tree, "--receipt", this.receipt, "--raw", raw);
    if (more.circuit_breaker) {
      const recorded = readJson(this.receipt);
      write(this.receipt, JSON.stringify({ ...recorded, circuit_breaker: { ...recorded.circuit_breaker, ...more.circuit_breaker } }));
    }
    if (
      critic
      && receipt.verdict === "approved"
      && (receipt.open_blocking ?? 0) === 0
      && bind.patch_id
      && bind.patch_id !== "empty"
      && !this.hasCriticForHead()
    ) {
      this.recordCritic({ base: baseRef });
    }
  }

  /**
   * Has HEAD reviewed on another branch, whose slice waits for no run, as if its code had come from there.
   * Existing scope files are moved aside during the elsewhere review and restored afterwards so ship-time defences
   * remain testable even though preflight now blocks the QF-15 evasion directly.
   */
  approveElsewhere() {
    const branch = this.branch();
    const stashDir = path.join(this.out, `stash-breakers-${++this.sidCount}`);
    const stashed = [];
    if (fs.existsSync(this.breakers)) {
      for (const name of fs.readdirSync(this.breakers)) {
        if (!name.endsWith(".json") || name.startsWith("_")) continue;
        fs.mkdirSync(stashDir, { recursive: true });
        fs.renameSync(path.join(this.breakers, name), path.join(stashDir, name));
        stashed.push(name);
      }
    }
    try {
      git(this.work, "checkout", "-qB", "feat/other");
      const file = this.slice({ slice_id: "s-other" });
      this.approve();
      fs.rmSync(file);
    } finally {
      git(this.work, "checkout", "-q", branch);
      for (const name of stashed) {
        fs.renameSync(path.join(stashDir, name), path.join(this.breakers, name));
      }
      fs.rmSync(stashDir, { recursive: true, force: true });
    }
  }

  /** `env` entries that are undefined are unset. */
  run(script, args = [], env = {}) {
    const merged = { ...ENV, AHOO_SWARM_STATE_DIR: this.stateDir, ...env };
    for (const key of Object.keys(merged)) if (merged[key] === undefined) delete merged[key];
    const r = spawnSync("/bin/bash", [script, ...args], { cwd: this.work, env: merged, encoding: "utf8" });
    assert.doesNotMatch(r.stderr, /unbound variable/);
    return r;
  }

  shipGate(args = [], env) {
    if (!fs.existsSync(this.receipt)) this.approve();
    return this.run(SCRIPTS.shipGate, [...args, this.base, this.receipt], env);
  }

  ship(args = [], env) {
    if (!fs.existsSync(this.receipt)) this.approve();
    const body = path.join(this.out, "body.md");
    write(body, "A summary.\n");
    return this.run(SCRIPTS.ship, [...args, this.base, this.receipt, "feat: change", body], env);
  }

  cb(...args) {
    return spawnSync("python3", ["-B", "-I", "-S", CB, ...args], {
      cwd: this.work,
      env: { ...ENV, AHOO_SWARM_STATE_DIR: this.stateDir },
      encoding: "utf8",
    });
  }

  mustCb(...args) {
    const r = this.cb(...args);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    return r;
  }

  arm({ scope = "branch:feat/x", action = "implement", level = "block" } = {}) {
    this.mustCb("arm", "--scope", scope, "--action", action, "--level", level, "--reason", "rounds do not converge");
  }

  armMainBroken() {
    this.mustCb("main-broken", "arm", "--base", this.base, "--sha", "abc1234", "--symptom", "build is red", "--owner", "lane-1");
  }

  /** The repository breaker cannot be armed by hand: feed back a run that another model answered. */
  tripRepo() {
    this.defaultSlice();
    const ticket = path.join(this.out, "ticket.json");
    const receipt = path.join(this.out, "run/receipt.json");
    const run = ["--role", "review", "--branch", "feat/x", "--session-id", "sid-1", "--ticket", ticket, "--receipt", receipt];
    this.mustCb("preflight", ...run);
    write(receipt, JSON.stringify({ role: "review", status: "wrong_model", session_id: "sid-1" }));
    assert.equal(this.cb("record", "--ticket", ticket, "--subject", "t", "--receipt", receipt).status, 76);
    assert.equal(readJson(path.join(this.breakers, "_repo.json")).breaker.required_action, "doctor");
  }

  scopeFile() {
    const names = fs.readdirSync(this.breakers).filter((n) => n.endsWith(".json") && !n.startsWith("_"));
    assert.equal(names.length, 1);
    return path.join(this.breakers, names[0]);
  }

  lastShipEvent(dir = this.telemetry) {
    return readLines(path.join(dir, "ship_events.jsonl")).at(-1);
  }

  /** The last ship event has these fields, whatever its others say, and both ledgers have it. */
  assertEvent(expected) {
    const last = this.lastShipEvent();
    assert.deepEqual(Object.fromEntries(Object.keys(expected).map((key) => [key, last[key]])), expected);
    assert.deepEqual(this.lastShipEvent(this.stateDir) ?? last, last);
  }

  /** `more` holds other fields of the event, such as its `detail`. */
  assertHold(r, reason, more = {}) {
    assert.equal(r.status, 75, r.stdout + r.stderr);
    assert.match(r.stdout, /^HOLD/m);
    assert.doesNotMatch(r.stdout, /SHIP_GATE_OK/);
    this.assertEvent({ event: "HOLD", reason, ...more });
  }

  assertReject(r, reason, more = {}) {
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.doesNotMatch(r.stdout, /SHIP_GATE_OK/);
    this.assertEvent({ event: "REJECT", reason, ...more });
  }

  assertOk(r, more = {}) {
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stdout, /SHIP_GATE_OK/);
    this.assertEvent({ event: "GATE_OK", reason: "clear", detail: "clear", ...more });
  }
}

/** feat/x changes a document only, which needs no slice. */
const docsRepo = () => {
  const repo = new Repo();
  git(repo.work, "reset", "--hard", "-q", "main");
  write(path.join(repo.work, "docs/note.md"), "# note\n");
  repo.commit();
  return repo;
};

/** The text of one `=== <title> ... ===` section of a report. */
const section = (stdout, title) => {
  const start = stdout.indexOf(`=== ${title}`);
  assert.notEqual(start, -1, `no section ${title} in:\n${stdout}`);
  const body = stdout.slice(stdout.indexOf("\n", start) + 1);
  const end = body.search(/^=== /m);
  return (end === -1 ? body : body.slice(0, end)).trim();
};

const NO_HOME = { HOME: undefined, AHOO_SWARM_STATE_DIR: undefined };

describe("ship-gate.sh: circuit breaker and synthetic receipts (case 21)", () => {
  test("an open scope breaker holds the push until it is resolved", () => {
    const repo = new Repo();
    repo.assertOk(repo.shipGate());
    repo.arm();
    const r = repo.shipGate();
    repo.assertHold(r, "circuit_breaker", { detail: "manual" });
    assert.match(r.stdout, /HOLD: circuit breaker is OPEN/);
    assert.match(r.stdout, /scope=branch:feat\/x rule=manual required_action=implement/);
    const event = repo.lastShipEvent();
    assert.equal(event.branch, "feat/x");
    assert.equal(event.tree, git(repo.work, "rev-parse", "HEAD^{tree}"));
    assert.deepEqual(repo.lastShipEvent(repo.stateDir), event, "the global ledger gets the same event");

    repo.mustCb("override", "--scope", "branch:feat/x", "--reason", "accepted by the owner");
    repo.assertOk(repo.shipGate());
  });

  test("a breaker of another branch does not hold", () => {
    const repo = new Repo();
    repo.arm({ scope: "branch:feat/y" });
    repo.assertOk(repo.shipGate());
  });

  test("a breaker of the slice holds when --slice names it", () => {
    const repo = new Repo();
    repo.approve();
    const slice = path.join(repo.out, "s-1.json");
    write(slice, JSON.stringify({ slice_id: "s-1", tier: "T2-localized", branch: "feat/x", allowed_paths: ["src/app.py"] }));
    repo.arm({ scope: "slice:s-1", action: "architect" });
    repo.assertOk(repo.shipGate());
    const r = repo.shipGate(["--slice", slice]);
    repo.assertHold(r, "circuit_breaker", { detail: "manual", slice_id: "s-1" });
    assert.match(r.stdout, /scope=slice:s-1 .*required_action=architect/);
  });

  test("an open repository breaker holds every branch", () => {
    const repo = new Repo();
    repo.approve(); // the breaker refuses every review from then on
    repo.tripRepo();
    const r = repo.shipGate();
    repo.assertHold(r, "circuit_breaker", { detail: "cli_integrity" });
    assert.match(r.stdout, /scope=repo rule=cli_integrity required_action=doctor/);
  });

  test("corrupt state of this scope or of the repository holds, that of another scope only warns", () => {
    const repo = new Repo();
    repo.approve();
    repo.arm();
    const own = repo.scopeFile();
    fs.writeFileSync(own, "{broken");
    let r = repo.shipGate();
    repo.assertHold(r, "circuit_breaker", { detail: "state_corrupt" });
    assert.match(r.stdout, /rule=state_corrupt/);

    fs.renameSync(own, path.join(repo.breakers, "_repo.json"));
    r = repo.shipGate();
    repo.assertHold(r, "circuit_breaker", { detail: "state_corrupt" });
    assert.match(r.stdout, /scope=repo rule=state_corrupt/);

    fs.renameSync(path.join(repo.breakers, "_repo.json"), path.join(repo.breakers, "feat-y-0123456789ab.json"));
    // What was recorded is lost with the state, and nothing else knows the receipt.
    repo.assertReject(repo.shipGate(), "invalid_or_unbound_receipt", { detail: "unrecorded_receipt" });
    repo.approve();
    r = repo.shipGate();
    repo.assertOk(r);
    assert.match(r.stderr, /WARNING: breaker state of another scope is corrupt/);
  });

  test("a breaker that only directs holds the push too, until it is resolved", () => {
    const repo = new Repo();
    repo.approve(); // a review that approves clears it
    repo.arm({ level: "directive" });
    for (const args of [[], ["--local-only"]]) {
      const r = repo.shipGate(args);
      repo.assertHold(r, "circuit_breaker", { detail: "manual" });
      assert.match(r.stdout, /HOLD: circuit breaker directive is unresolved/);
    }
    repo.mustCb("override", "--scope", "branch:feat/x", "--reason", "accepted by the owner");
    repo.assertOk(repo.shipGate());
  });

  test("W3-R12-04: a directive holds with its rule, and a green gate clears it", () => {
    const repo = new Repo();
    repo.slice({ slice_id: "s-1", acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    repo.mustCb("test", "--gate", "unit");
    repo.approve({}, { defaultSlice: false });
    repo.assertOk(repo.shipGate());

    repo.arm({ level: "directive" });
    const r = repo.shipGate();
    repo.assertHold(r, "circuit_breaker", { detail: "manual", slice_id: "s-1" });
    assert.match(r.stdout, /^HOLD: circuit breaker directive is unresolved\nCIRCUIT_BREAKER_DIRECTIVE scope=branch:feat\/x rule=manual /m);

    repo.mustCb("test", "--gate", "unit");
    repo.assertOk(repo.shipGate());
  });

  test("a check that cannot run holds as well", () => {
    const repo = new Repo();
    repo.approve();
    repo.arm({ level: "directive" });
    const r = repo.shipGate([], { PATH: `${PYTHON_BROKEN}:${ENV.PATH}` });
    repo.assertHold(r, "circuit_breaker", { detail: "invalid_slice" });
    assert.match(r.stdout, /HOLD: cannot determine active slice contracts/);
  });

  test("a synthetic receipt is rejected, however well it is bound, and so is one that nobody recorded", () => {
    const repo = new Repo();
    for (const [circuit_breaker, detail] of [
      [{ synthetic: true, state: "CLOSED" }, "synthetic_receipt"],
      [{}, "synthetic_receipt"],
      [null, "synthetic_receipt"],
      [{ synthetic: false, state: "CLOSED" }, "unrecorded_receipt"],
      [{ synthetic: false, phase: "record", state: "CLOSED" }, "unrecorded_receipt"],
    ]) {
      repo.approve({ circuit_breaker }, { record: false });
      const r = repo.shipGate();
      repo.assertReject(r, "invalid_or_unbound_receipt", { detail });
      assert.match(r.stderr, /REJECT: .*non-synthetic/);
    }
    repo.approve();
    repo.assertOk(repo.shipGate());
  });

  test("--local-only and AHOO_SWARM_NO_TELEMETRY=1 do not get past an open breaker", () => {
    const repo = new Repo();
    const offline = { PATH: `${GH_BROKEN}:${ENV.PATH}` };
    repo.assertOk(repo.shipGate(["--local-only"], offline));
    repo.arm();
    repo.assertHold(repo.shipGate(["--local-only"], offline), "circuit_breaker");
    const r = repo.shipGate(["--local-only"], { ...offline, AHOO_SWARM_NO_TELEMETRY: "1" });
    assert.equal(r.status, 75, r.stdout + r.stderr);
  });

  test("works without HOME, and logs to the repository only", () => {
    const repo = new Repo();
    repo.assertOk(repo.shipGate([], NO_HOME));
    repo.assertOk(repo.shipGate(["--local-only"], NO_HOME));
    repo.arm();
    fs.rmSync(repo.stateDir, { recursive: true });
    repo.assertHold(repo.shipGate([], NO_HOME), "circuit_breaker");
    assert.equal(fs.existsSync(repo.stateDir), false);
  });

  test("production code of a T2/T3/T4 slice without its architect or implement run holds, wherever its review came from", () => {
    /** Approved under a slice that waits for no run, which this one then replaces. */
    const slicedRepo = (tier, runs = []) => {
      const repo = new Repo();
      repo.approve();
      fs.rmSync(path.join(repo.slices, "s-default.json"));
      const gates = tier.startsWith("T3") || tier.startsWith("T4") ? [{ id: "unit", argv: ["true"] }] : [];
      repo.slice({ slice_id: "s-1", tier, routed: false, acceptance_gates: gates });
      if (gates.length) repo.mustCb("test", "--gate", "unit");
      const rows = runs.map((role) => ({ role, status: "ok", slice_id: "s-1", branch: "feat/x" }));
      if (rows.length) writeLines(path.join(repo.telemetry, "runs.jsonl"), rows);
      return repo;
    };
    const repo = slicedRepo("T3-cross-file");
    for (const args of [[], ["--local-only"]]) {
      const r = repo.shipGate(args);
      repo.assertHold(r, "circuit_breaker", { detail: "tier_routing", slice_id: "s-1", tier: "T3-cross-file" });
      assert.match(r.stdout, /rule=tier_routing required_action=implement slice=s-1 tier=T3-cross-file/);
      assert.match(r.stdout, /src\/app\.py/);
    }
    repo.mustCb("override", "--scope", "slice:s-1", "--reason", "accepted by the owner");
    repo.assertOk(repo.shipGate());

    const lower = slicedRepo("T2-localized");
    const unbuilt = lower.shipGate();
    lower.assertHold(unbuilt, "circuit_breaker", { detail: "tier_routing", slice_id: "s-1", tier: "T2-localized" });
    assert.match(unbuilt.stdout, /rule=tier_routing required_action=implement slice=s-1 tier=T2-localized/);
    const built = slicedRepo("T2-localized", ["implement"]);
    built.assertOk(built.shipGate());
    const trivial = slicedRepo("T1-trivial");
    trivial.assertOk(trivial.shipGate());

    const undesigned = slicedRepo("T4-high-risk", ["implement"]);
    const r = undesigned.shipGate();
    undesigned.assertHold(r, "circuit_breaker", { detail: "architect_routing", slice_id: "s-1", tier: "T4-high-risk" });
    assert.match(r.stdout, /rule=architect_routing required_action=architect slice=s-1 tier=T4-high-risk/);
    const implemented = slicedRepo("T4-high-risk", ["architect", "implement"]);
    implemented.assertOk(implemented.shipGate());
  });

  test("F-16: ship-gate.sh still holds production code after an approved test-only review of an unrouted T3 slice", () => {
    const repo = new Repo();
    git(repo.work, "reset", "--hard", "-q", "main");
    repo.slice({ slice_id: "s-1", tier: "T3-cross-file", acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    write(path.join(repo.work, "tests/test_a.py"), "assert True\n");
    repo.commit();
    repo.mustCb("test", "--gate", "unit");
    repo.approve({}, { defaultSlice: false });
    repo.assertOk(repo.shipGate());

    write(path.join(repo.work, "src/a.py"), "x = 1\n");
    repo.commit();
    repo.approveElsewhere();
    const r = repo.shipGate();
    repo.assertHold(r, "circuit_breaker", { detail: "tier_routing" });
    assert.match(r.stdout, /rule=tier_routing required_action=implement slice=s-1/);
    // Without moving feat/x's scope aside, preflight itself blocks the elsewhere review (QF-15).
    const qf15 = new Repo();
    git(qf15.work, "reset", "--hard", "-q", "main");
    qf15.slice({ slice_id: "s-1", tier: "T3-cross-file", acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    write(path.join(qf15.work, "tests/test_a.py"), "assert True\n");
    qf15.commit();
    qf15.mustCb("test", "--gate", "unit");
    qf15.approve({}, { defaultSlice: false });
    write(path.join(qf15.work, "src/a.py"), "x = 1\n");
    qf15.commit();
    git(qf15.work, "checkout", "-qB", "feat/other");
    qf15.slice({ slice_id: "s-other", tier: "T1-trivial" });
    const preRefused = qf15.cb(
      "preflight", "--role", "review", "--branch", "feat/other", "--base", "origin/main",
      "--session-id", "sid-evade", "--ticket", path.join(qf15.out, "t-evade.json"), "--receipt", path.join(qf15.out, "r-evade.json"),
    );
    assert.equal(preRefused.status, 76, preRefused.stdout + preRefused.stderr);
    assert.match(preRefused.stderr, /rule=missing_contract/);
  });

  test("F-18: ship-gate.sh passes a docs-only T3 branch targeting a non-default base branch ahead of main", () => {
    const repo = new Repo();
    git(repo.work, "checkout", "-q", "main");
    git(repo.work, "checkout", "-qb", "develop");
    write(path.join(repo.work, "src/lib.py"), "lib = 1\n");
    repo.commit();
    git(repo.work, "push", "-qu", "origin", "develop");
    git(repo.work, "checkout", "-qB", "feat/x", "develop");
    write(path.join(repo.work, "docs/plan.md"), "# plan\n");
    repo.commit();
    repo.slice({ slice_id: "s-1", tier: "T3-cross-file", acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    repo.base = "develop";
    repo.mustCb("test", "--gate", "unit");
    repo.approve({}, { defaultSlice: false });
    repo.assertOk(repo.shipGate());

    // Adding production code on feat/x still holds.
    write(path.join(repo.work, "src/a.py"), "x = 1\n");
    repo.commit();
    repo.approveElsewhere();
    repo.assertHold(repo.shipGate(), "circuit_breaker", { detail: "tier_routing" });
  });

  test("F-14: ship.sh works without HOME, and logs to the repository only", () => {
    const repo = new Repo();
    const PATH = `${GH_SHIPS}:${ENV.PATH}`;
    const r = repo.ship([], { ...NO_HOME, PATH });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stdout, /^SHIPPED pr=#7 /m);
    assert.equal(repo.lastShipEvent().event, "SHIPPED");
    assert.equal(fs.existsSync(repo.stateDir), false);

    // With a directory for it, the global ledger gets the same event.
    const other = new Repo();
    assert.equal(other.ship([], { PATH }).status, 0);
    assert.deepEqual(other.lastShipEvent(other.stateDir), other.lastShipEvent());
  });

  test("F-14: the other scripts that know HOME do without it, or say what they need", () => {
    const repo = new Repo();
    const run = (script, args) => repo.run(script, args, NO_HOME); // it refuses any `unbound variable`
    const passes = (script, args) => {
      const r = run(script, args);
      assert.equal(r.status, 0, r.stdout + r.stderr);
      return r;
    };
    assert.match(passes(SCRIPTS.leakScan, ["main"]).stdout, /^LEAK_SCAN_OK$/m);
    assert.match(passes(SCRIPTS.syncOutcomes, ["main"]).stdout, /^SYNCED 0 new PRs/m);
    assert.match(passes(SCRIPTS.kpi, []).stdout, /^NO_RUNS_YET$/m);
    const global = passes(SCRIPTS.kpi, ["--global"]);
    assert.match(global.stdout, /^NO_RUNS_YET$/m);
    assert.match(global.stderr, /no global telemetry/);
    const replay = run(SCRIPTS.evalReplay, ["list"]);
    assert.equal(replay.status, 1);
    assert.match(replay.stderr, /^ERROR: golden cases need AHOO_SWARM_STATE_DIR or HOME$/m);
    assert.equal(fs.existsSync(repo.stateDir), false);
  });

  test("the private denylist below AHOO_SWARM_TEST_HOME applies while HOME alone is ignored (F-21)", () => {
    const repo = new Repo();
    const home = path.join(repo.out, "home");
    write(path.join(home, ".gemini/config/private-denylist.txt"), "src/app\n");
    const ignored = repo.shipGate([], { HOME: home, AHOO_SWARM_TEST_HOME: undefined });
    assert.equal(ignored.status, 0, "F-21: HOME must not redirect private-denylist.txt");
    const r = repo.shipGate([], { AHOO_SWARM_TEST_HOME: home });
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.equal(repo.lastShipEvent().reason, "leak_scan_failed");
  });
});

describe("ship-gate.sh: AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1 (case 22)", () => {
  const FIX = { AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX: "1" };

  test("lets the unblock PR past main-broken.json, but not past a scope breaker", () => {
    const repo = new Repo();
    repo.armMainBroken();
    repo.assertHold(repo.shipGate(), "main_broken");
    repo.assertOk(repo.shipGate([], FIX));

    repo.arm();
    // Step 3 (approval) now catches an open scope breaker before step 6 (main-broken.json), with or without FIX.
    repo.assertHold(repo.shipGate(), "circuit_breaker");
    repo.assertHold(repo.shipGate([], FIX), "circuit_breaker");
    repo.assertHold(repo.shipGate(["--local-only"], FIX), "circuit_breaker");

    repo.mustCb("override", "--scope", "branch:feat/x", "--reason", "accepted by the owner");
    repo.assertHold(repo.shipGate(), "main_broken");
    repo.assertOk(repo.shipGate([], FIX));
    repo.mustCb("main-broken", "clear", "--reason", "unblock PR merged");
    repo.assertOk(repo.shipGate());
  });

  test("does not get past the repository breaker", () => {
    const repo = new Repo();
    repo.approve();
    repo.armMainBroken();
    repo.tripRepo();
    repo.assertHold(repo.shipGate([], FIX), "circuit_breaker", { detail: "cli_integrity" });
  });
});

describe("ship-gate.sh and ship.sh: the slice contract that a branch ships under", () => {
  const AUTO = { slice_id: "s-auto", tier: "T2-localized" };
  const UNIT = { id: "unit", argv: ["true"] };
  const SHIPS = { PATH: `${GH_SHIPS}:${ENV.PATH}` };

  test("R3-06: ship without --slice enforces discovered slice scope, gate evidence, and telemetry", () => {
    const repo = new Repo();
    repo.slice({ ...AUTO, allowed_paths: ["src/app.py"], acceptance_gates: [UNIT] });
    write(path.join(repo.work, "extra/bad.txt"), "bad\n");
    repo.commit();
    repo.approve({}, { defaultSlice: false });
    let r = repo.shipGate();
    repo.assertReject(r, "slice_scope_violation", { detail: "slice_scope_violation", ...AUTO });
    assert.match(r.stderr, /OUTSIDE_ALLOWED_PATHS: extra\/bad\.txt/);

    git(repo.work, "reset", "--hard", "-q", "HEAD~1");
    repo.approve({}, { defaultSlice: false });
    r = repo.shipGate();
    repo.assertReject(r, "missing_gate_evidence", { detail: "missing", ...AUTO });
    assert.match(r.stderr, /^REJECT: missing_gate_evidence\nMISSING_GATE_EVIDENCE gate=unit reason=missing /m);

    repo.mustCb("test", "--gate", "unit");
    repo.assertOk(repo.shipGate(), AUTO);

    r = repo.ship([], SHIPS);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    repo.assertEvent({ event: "SHIPPED", ...AUTO });
    assert.deepEqual(repo.lastShipEvent(repo.stateDir), repo.lastShipEvent());
  });

  test("R3-06: --slice adds its contract to that of the branch, and goes first in the telemetry", () => {
    const repo = new Repo();
    const branchSlice = (more) => repo.slice({ ...AUTO, acceptance_gates: [UNIT], ...more });
    const own = branchSlice();
    repo.approve({}, { defaultSlice: false });
    const NAMED = { slice_id: "s-named", tier: "T1-trivial" };
    const file = path.join(repo.out, "s-named.json");
    const gateNamed = (more) => {
      write(file, JSON.stringify({ ...NAMED, branch: "feat/x", allowed_paths: ["**"], ...more }));
      return repo.shipGate(["--slice", file]);
    };

    // The paths of both hold.
    const outside = (r) => {
      repo.assertReject(r, "slice_scope_violation", { detail: "slice_scope_violation", ...NAMED });
      assert.match(r.stderr, /OUTSIDE_ALLOWED_PATHS: src\/app\.py/);
    };
    outside(gateNamed({ allowed_paths: ["docs/**"] }));
    branchSlice({ allowed_paths: ["docs/**"] });
    outside(gateNamed());
    branchSlice();

    // And so do the gates of both.
    const unproven = (r, gate) => {
      repo.assertReject(r, "missing_gate_evidence", { detail: "missing", ...NAMED });
      assert.deepEqual(r.stderr.match(/gate=\S+ reason=\S+/g), [`gate=${gate} reason=missing`]);
    };
    unproven(gateNamed(), "unit");
    repo.mustCb("test", "--gate", "unit");
    unproven(gateNamed({ acceptance_gates: [{ id: "lint", argv: ["true"] }] }), "lint");
    repo.assertOk(gateNamed(), NAMED);
    const r = repo.ship(["--slice", file], SHIPS);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    repo.assertEvent({ event: "SHIPPED", ...NAMED });

    repo.assertOk(repo.shipGate(["--slice", own]), AUTO);
  });

  test("a malformed contract is rejected, whether --slice names it or the branch ships under it", () => {
    const repo = new Repo();
    repo.approve();
    const file = repo.slice({ slice_id: "s-default", acceptance_gates: "make test" });
    for (const args of [[], ["--slice", file]]) {
      const r = repo.shipGate(args);
      repo.assertReject(r, "invalid_slice", { detail: "invalid_slice", slice_id: "s-default" });
      assert.match(r.stderr, /REJECT: invalid slice file .*s-default\.json\n.*acceptance_gates must be an array/);
    }
  });

  test("--slice of another branch is rejected", () => {
    const repo = new Repo();
    const SLICE = { slice_id: "s-1", tier: "T2-localized" };
    repo.approve();
    repo.seedImplement("s-1"); // its contract lies outside of .git/collab/slices
    const file = path.join(repo.out, "s-1.json");
    const gateOn = (branch) => {
      write(file, JSON.stringify({ ...SLICE, branch, allowed_paths: ["**"] }));
      return repo.shipGate(["--slice", file]);
    };
    for (const branch of ["feat/other", "refs/heads/feat/other"]) {
      const r = gateOn(branch);
      repo.assertReject(r, "slice_branch_mismatch", { detail: "slice_branch_mismatch", ...SLICE });
      assert.match(r.stderr, /^REJECT: slice belongs to another branch$/m);
    }
    for (const branch of ["feat/x", "refs/heads/feat/x", undefined]) repo.assertOk(gateOn(branch), SLICE);
  });

  test("production code that no contract covers holds as slice_missing", () => {
    const repo = new Repo();
    repo.approve({}, { defaultSlice: false }); // the very first review: until it is recorded, no swarm works here
    const r = repo.shipGate();
    repo.assertHold(r, "slice_missing", { detail: "slice_missing", slice_id: "", tier: "unspecified" });
    assert.match(r.stdout, /rule=slice_missing required_action=slice_init/);
    repo.defaultSlice();
    repo.assertOk(repo.shipGate(), { slice_id: "s-default", tier: "T2-localized" });
  });
});

describe("ship-gate.sh: what ship_events.jsonl says of a verdict", () => {
  test("`detail` says why a receipt approves nothing", () => {
    const repo = new Repo();
    const RECORDED = { synthetic: false, phase: "record", state: "CLOSED" };
    const ZEROS = "0".repeat(40);
    for (const [detail, more] of [
      ["receipt_version", { receipt_version: 1 }],
      ["synthetic_receipt", { circuit_breaker: { ...RECORDED, synthetic: true } }],
      ["unrecorded_receipt", { circuit_breaker: { ...RECORDED, phase: "preflight" } }],
      ["verdict", { verdict: "changes_requested" }],
      ["material_unchecked", { not_checked_material: 1 }],
      ["unbound_receipt", { tree: ZEROS, patch_id: ZEROS }],
      ["unrecorded_receipt", {}], // it looks well, but no circuit breaker knows it
    ]) {
      repo.approve({ circuit_breaker: RECORDED, ...more }, { record: false });
      const r = repo.shipGate();
      repo.assertReject(r, "invalid_or_unbound_receipt", { detail, slice_id: "", tier: "unspecified" });
      assert.ok(r.stderr.includes(`): ${detail} `), r.stderr);
    }
  });

  test("a veto and open findings hold, each under its own name", () => {
    const vetoed = new Repo();
    vetoed.approve({ verdict: "changes_requested", session_id: "rev-a" });
    vetoed.approve({ session_id: "rev-b" });
    let r = vetoed.shipGate();
    vetoed.assertHold(r, "review_disagreement", { detail: "review_disagreement" });
    assert.match(r.stdout, /^HOLD: review_disagreement .*rev-a/m);

    const unsettled = new Repo();
    const finding = { id: "F-1", severity: "blocker", status: "open", file: "src/app.py" };
    unsettled.approve({ verdict: "changes_requested", open_blocking: 1, session_id: "rev-a" }, { findings: [finding] });
    write(path.join(unsettled.work, "src/app.py"), "x = 2\n");
    unsettled.commit();
    unsettled.approve({ session_id: "rev-b" }); // it does not say what became of F-1
    r = unsettled.shipGate();
    unsettled.assertHold(r, "open_findings", { detail: "open_findings" });
    assert.match(r.stdout, /^HOLD: open_findings .*F-1/m);

    for (const repo of [vetoed, unsettled]) {
      repo.mustCb("override", "--scope", "branch:feat/x", "--review", "rev-a", "--reason", "accepted by the owner");
      repo.assertOk(repo.shipGate());
    }
  });

  test("slice_id and tier come from --slice, else the slice of the branch, else the receipt, each for itself", () => {
    const REVIEWED = { slice_id: "s-r", tier: "T3-cross-file" };
    const AUTO = { slice_id: "s-auto", tier: "T2-localized" };
    const NAMED = { slice_id: "s-1", tier: "T1-trivial" };
    const NONE = { slice_id: "", tier: "unspecified" };
    const repo = docsRepo();
    const named = (fields) => {
      const file = path.join(repo.out, "s-1.json");
      write(file, JSON.stringify({ allowed_paths: ["**"], ...fields }));
      return ["--slice", file];
    };
    /** An event of the first step, which comes before the slice of the branch is looked up. */
    const rejectDirty = (args, expected) => {
      const dirt = path.join(repo.work, "dirt.txt");
      write(dirt, "dirt\n");
      repo.assertReject(repo.shipGate(args), "dirty_worktree", { detail: "dirty_worktree", ...expected });
      fs.rmSync(dirt);
    };

    const r = repo.run(SCRIPTS.shipGate, [repo.base, path.join(repo.out, "none.json")]);
    repo.assertReject(r, "missing_receipt", { detail: "missing_receipt", ...NONE });
    repo.approve({}, { defaultSlice: false });
    repo.assertOk(repo.shipGate(), NONE);
    assert.deepEqual(Object.keys(repo.lastShipEvent()), [
      "ts", "plugin_version", "repo", "branch", "event", "reason", "detail", "tree", "patch_id", "slice_id", "tier",
    ]);

    repo.approve(REVIEWED, { defaultSlice: false });
    rejectDirty([], REVIEWED);
    rejectDirty(named(NAMED), NAMED);
    repo.assertOk(repo.shipGate(), REVIEWED);

    repo.slice(AUTO);
    repo.assertOk(repo.shipGate(), AUTO);
    repo.assertOk(repo.shipGate(named(NAMED)), NAMED);
    repo.assertOk(repo.shipGate(named({ tier: NAMED.tier })), { slice_id: AUTO.slice_id, tier: NAMED.tier });
    const tierless = named({ slice_id: NAMED.slice_id, acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    repo.mustCb("test", "--gate", "unit", "--slice-file", tierless[1]);
    repo.assertOk(repo.shipGate(tierless), { slice_id: NAMED.slice_id, tier: AUTO.tier });
  });

  test("a base that cannot be fetched is rejected, and only --local-only goes on with what is there", () => {
    const repo = new Repo();
    repo.approve();
    git(repo.work, "remote", "set-url", "origin", path.join(repo.out, "none.git"));
    repo.assertReject(repo.shipGate(), "missing_base_ref", { detail: "missing_base_ref" });
    repo.assertOk(repo.shipGate(["--local-only"]));
  });
});

describe("reconcile.sh: section 2C (case 23)", () => {
  const reconcile = (repo, env) => {
    const r = repo.run(SCRIPTS.reconcile, ["main"], env);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    const at = ["2. ACTIVE HOTSPOT CLAIMS", "2C. OPEN CIRCUIT BREAKERS", "3. RECENT REVIEW RECEIPTS", "4. OPEN PRS", "5. LIVE LOCAL"].map(
      (title) => r.stdout.indexOf(`=== ${title}`),
    );
    assert.ok(at.every((pos, i) => pos > (at[i - 1] ?? -1)), r.stdout);
    return section(r.stdout, "2C. OPEN CIRCUIT BREAKERS");
  };

  test("lists open and corrupt breakers with what resolves them", () => {
    const repo = new Repo();
    repo.arm();
    write(path.join(repo.breakers, "feat-y-0123456789ab.json"), "{broken");
    for (const env of [{}, NO_HOME]) {
      const text = reconcile(repo, env);
      assert.match(text, /^OPEN +branch:feat\/x rule=manual required_action=implement level=block/m);
      // A path with a space in it is quoted.
      assert.match(text, /resolve: .*claude-run\.sh'? implement -B feat\/x /);
      assert.match(text, /resolve: .*circuit-breaker\.py'? override --scope branch:feat\/x /);
      assert.match(text, /^CORRUPT file:feat-y-0123456789ab\.json rule=state_corrupt/m);
      assert.match(text, /resolve: .*circuit-breaker\.py'? override --scope file:feat-y-0123456789ab\.json /);
    }
  });

  test("says when nothing is open, and changes nothing", () => {
    const repo = new Repo();
    for (const env of [{}, NO_HOME]) assert.equal(reconcile(repo, env), "NO_OPEN_BREAKERS");
    assert.equal(fs.existsSync(repo.breakers), false);
  });

  test("shows main-broken.json in 2B, before 2C", () => {
    const repo = new Repo();
    repo.armMainBroken();
    const { stdout } = repo.run(SCRIPTS.reconcile, ["main"]);
    assert.match(section(stdout, "2B. ACTIVE MAIN-BROKEN CIRCUIT BREAKER"), /"symptom": "build is red"/);
    assert.ok(stdout.indexOf("=== 2B.") < stdout.indexOf("=== 2C."));
  });

  test("goes on when python3 fails", () => {
    const repo = new Repo();
    repo.arm();
    assert.equal(reconcile(repo, { PATH: `${PYTHON_BROKEN}:${ENV.PATH}` }), "BREAKERS_UNAVAILABLE");
  });
});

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
  /** Both JSON blocks of section 0 in one object. */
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
          approved("s-6", { role: "audit" }),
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
    assert.equal(anomalies(r), 1);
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
        assert.deepEqual(list(r, "1. ").map((row) => row.slices), [2]);
        assert.deepEqual(list(r, "2. ").map((row) => row.slices), [2]);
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

  test("--strict fails on every unresolved escaped defect, and on breaches in the last 50 runs only", () => {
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

/** A `gh` that lists these merged PRs, or runs this command for them, and notes in $MERGED_CALLS that it was asked. */
const ghWithMerged = (name, merged) => stubBin(
  name,
  "gh",
  `case "$1 $2 $3 $4" in
  "pr list --state merged") echo asked >>"\${MERGED_CALLS:-/dev/null}"; ${Array.isArray(merged) ? `echo '${JSON.stringify(merged)}'` : merged} ;;
  "pr list "*) echo "[]" ;;
  "pr create "*) echo "https://github.com/org/repo/pull/7" ;;
  "repo view "*) echo "org/repo" ;;
  *) exit 1 ;;
esac`,
);
const MERGED_PR = {
  number: 5, headRefName: "feat/old", headRefOid: "abc", mergedAt: "2026-12-27T00:00:00Z", commits: [{ oid: "abc" }],
  statusCheckRollup: [{ conclusion: "SUCCESS" }], files: [{ path: "src/app.py" }],
};
const shippedEvent = (more = {}) => ({
  ts: "2026-12-26T00:00:00Z", plugin_version: "1.0.0", repo: "work", forge: "github", branch: "feat/old", event: "SHIPPED",
  pr: 5, sha: "abc", tree: "tree-5", merge_mode: "open_manual", ...more,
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
    assert.equal(fs.existsSync(path.join(repo.telemetry, ".synced_prs.lock")), false);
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

  test("does not wait for a sync that holds the lock, and leaves its lock alone", () => {
    const repo = new Repo();
    repo.approve(); // before the clock starts
    const lock = path.join(repo.telemetry, ".synced_prs.lock");
    const held = { owner: "another-sync\n", pid: `${process.pid}\n`, ts: `${Math.floor(Date.now() / 1000)}\n` };
    for (const [name, text] of Object.entries(held)) write(path.join(lock, name), text);
    const took = seconds(() => assert.deepEqual(ship(repo, { bin: GH_ONE_MERGED }), { asked: true }));
    assert.ok(took < 10, `${took} s`);
    assert.deepEqual(Object.fromEntries(fs.readdirSync(lock).map((name) => [name, fs.readFileSync(path.join(lock, name), "utf8")])), held);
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
  const runSync = (repo, prs, args = ["main"]) =>
    repo.run(SCRIPTS.syncOutcomes, args, { PATH: `${ghWithMerged(`bin-gh-prs-${++stubs}`, prs)}:${ENV.PATH}` });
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
      for (const dir of [repo.telemetry, repo.stateDir]) assert.equal(fs.existsSync(path.join(dir, ".synced_prs.lock")), false);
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

  test("AHOO_SWARM_SYNC_LOCK_TRIES limits the attempts, and does not wait after the last one", () => {
    const repo = withTelemetry([shippedEvent()]);
    const lock = path.join(repo.telemetry, ".synced_prs.lock");
    write(path.join(lock, "owner"), "another-sync\n");
    write(path.join(lock, "pid"), `${process.pid}\n`);
    write(path.join(lock, "ts"), `${Math.floor(Date.now() / 1000)}\n`);
    const naps = path.join(repo.out, "naps");
    const bin = stubBin("bin-sleep", "sleep", 'echo "$1" >>"$NAPS"');
    for (const [value, expected] of [["1", 0], ["3", 2], ["0", 49], ["many", 49], [undefined, 49]]) {
      fs.rmSync(naps, { force: true });
      const r = repo.run(SCRIPTS.syncOutcomes, ["main"], { PATH: `${bin}:${ENV.PATH}`, NAPS: naps, AHOO_SWARM_SYNC_LOCK_TRIES: value });
      assert.equal(r.status, 1, r.stdout);
      assert.match(r.stderr, /^ERROR: timed out waiting for lock: /m);
      assert.equal(fs.existsSync(naps) ? fs.readFileSync(naps, "utf8").split("\n").length - 1 : 0, expected, `${value}`);
    }
    assert.equal(fs.readFileSync(path.join(lock, "owner"), "utf8"), "another-sync\n");
  });
});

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
    without(run({ cost_usd: 0.333, duration_ms: 9000, open_blocking: 2 }), "session_id", "session_cost_usd"),
    run({ role: "architect", session_cost_usd: null, cost_usd: 0.1, duration_ms: "unknown" }),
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
    const rows = SLICE.filter((row) => typeof row.session_cost_usd === "number"); // kpi.sh does not know cost_usd
    const repo = withRuns(rows);
    const { stdout } = repo.run(SCRIPTS.kpi);
    assert.equal(metrics(repo).total_claude_usd, JSON.parse(section(stdout, "CLAUDE RECEIPT METRICS")).total_cost_usd);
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
    const subOrigin = path.join(TMP, `gates-sub-origin-${++repoCount}`);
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
    assert.deepEqual(totals(r), [2, 2, 1]);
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
    assert.deepEqual([totals(r), r.stderr], [[4, 4, 4], ""], "nobody guesses by the name");
    r = passes(repo, SCRIPTS.kpi, ["--global"], { AHOO_SWARM_KPI_EXCLUDE_REPOS: " toy, ,demo" });
    assert.deepEqual(totals(r), [2, 2, 2]);
    assert.equal(r.stderr, "NOTE: excluding repos from global KPIs via AHOO_SWARM_KPI_EXCLUDE_REPOS: toy, demo\n");
  });
});

test("no script leaves compiled Python in the plugin", () => {
  const compiled = fs.readdirSync(PLUGIN, { recursive: true }).filter((p) => /(^|[/\\])__pycache__$|\.pyc$/.test(p));
  assert.deepEqual(compiled, []);
});
