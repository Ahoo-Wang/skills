// What the files claude-swarm-gates-*.test.mjs share. Node runs each of them in a process of its own, so each has
// its own TMP, its own counters and its own cleanup.

import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after } from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
export const PLUGIN = fs.realpathSync(path.join(ROOT, "plugins", "ahoo-claude-swarm")); // the scripts print real paths
export const CB = path.join(PLUGIN, "skills/claude-collab/scripts/circuit-breaker.py");
export const SCRIPTS = {
  shipGate: path.join(PLUGIN, "skills/pr-delivery/scripts/ship-gate.sh"),
  reconcile: path.join(PLUGIN, "skills/swarm-coordination/scripts/reconcile.sh"),
  retro: path.join(PLUGIN, "skills/swarm-coordination/scripts/retro.sh"),
  recordOutcome: path.join(PLUGIN, "skills/swarm-coordination/scripts/record-outcome.sh"),
  ship: path.join(PLUGIN, "skills/pr-delivery/scripts/ship.sh"),
  leakScan: path.join(PLUGIN, "skills/pr-delivery/scripts/leak-scan.sh"),
  kpi: path.join(PLUGIN, "skills/swarm-coordination/scripts/kpi.sh"),
  syncOutcomes: path.join(PLUGIN, "skills/swarm-coordination/scripts/sync-outcomes.sh"),
  claim: path.join(PLUGIN, "skills/swarm-coordination/scripts/claim.sh"),
  claimCheck: path.join(PLUGIN, "skills/swarm-coordination/scripts/claim-check.py"),
};
const SCHEMA_SHA256 = createHash("sha256")
  .update(fs.readFileSync(path.join(PLUGIN, "skills/claude-collab/schemas/findings.json")))
  .digest("hex");

export const TMP = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "claude-swarm-gates-")));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

export const write = (file, text, mode) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text, mode ? { mode } : undefined);
};
export const readJson = (file) => JSON.parse(fs.readFileSync(file, "utf8"));
export const readLines = (file) =>
  fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : [];
export const writeLines = (file, rows) => write(file, rows.map((r) => `${JSON.stringify(r)}\n`).join(""));

/** A directory for the front of PATH, with one stub command. */
export const stubBin = (name, command, body) => {
  write(path.join(TMP, name, command), `#!/bin/sh\n${body}\n`, 0o755);
  return path.join(TMP, name);
};
const GH_NO_PRS = stubBin("bin-gh", "gh", 'echo "[]"');
export const GH_BROKEN = stubBin("bin-gh-broken", "gh", "exit 1");
export const GH_SHIPS = stubBin(
  "bin-gh-ships",
  "gh",
  `case "$1 $2" in
  "pr list") echo "[]" ;;
  "pr create") echo "https://github.com/org/repo/pull/7" ;;
  "repo view") echo "org/repo" ;;
  *) exit 1 ;;
esac`,
);
export const PYTHON_BROKEN = stubBin("bin-python-broken", "python3", "exit 1");

// Nothing of the machine that runs the tests: no settings of this plugin, and an empty home directory.
export const ENV = Object.fromEntries(Object.entries(process.env).filter(([k]) => !k.startsWith("AHOO_SWARM_")));
ENV.HOME = path.join(TMP, "home");
ENV.PATH = `${GH_NO_PRS}:${process.env.PATH}`;
fs.mkdirSync(ENV.HOME);

/** A push by the tests themselves stands for what the forge has merged: it runs no pre-push hook, as nothing there does. */
const NO_HOOKS = ["-c", "core.hooksPath=/dev/null"];
export const git = (cwd, ...args) =>
  execFileSync("git", ["-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", ...(args[0] === "push" ? NO_HOOKS : []), ...args], {
    encoding: "utf8",
    env: ENV,
    stdio: ["ignore", "pipe", "pipe"],
  }).trim();

let repoCount = 0;
/** The next number, for a test that needs one too: it cannot assign to what it imports. */
export const nextRepoCount = () => ++repoCount;

/**
 * A clone with a commit on feat/x, and a way to run the scripts in it with the bash that macOS ships. Its review is
 * recorded by approve(), at the latest when it is shipped: before that nothing is in .git/collab.
 */
export class Repo {
  constructor({ base = "main", origin = true, installHook = origin } = {}) {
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
    if (installHook) this.mustCb("install-hooks"); // ship-gate.sh holds without it, and it leaves .git/collab alone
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
export const docsRepo = () => {
  const repo = new Repo();
  git(repo.work, "reset", "--hard", "-q", "main");
  write(path.join(repo.work, "docs/note.md"), "# note\n");
  repo.commit();
  return repo;
};

/** The text of one `=== <title> ... ===` section of a report. */
export const section = (stdout, title) => {
  const start = stdout.indexOf(`=== ${title}`);
  assert.notEqual(start, -1, `no section ${title} in:\n${stdout}`);
  const body = stdout.slice(stdout.indexOf("\n", start) + 1);
  const end = body.search(/^=== /m);
  return (end === -1 ? body : body.slice(0, end)).trim();
};

export const NO_HOME = { HOME: undefined, AHOO_SWARM_STATE_DIR: undefined };

/** A `gh` that lists these merged PRs, or runs this command for them, and notes in $MERGED_CALLS that it was asked. */
export const ghWithMerged = (name, merged) => stubBin(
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
export const MERGED_PR = {
  number: 5, headRefName: "feat/old", headRefOid: "abc", mergedAt: "2026-12-27T00:00:00Z", commits: [{ oid: "abc" }],
  statusCheckRollup: [{ conclusion: "SUCCESS" }], files: [{ path: "src/app.py" }],
};
export const shippedEvent = (more = {}) => ({
  ts: "2026-12-26T00:00:00Z", plugin_version: "1.0.0", repo: "work", forge: "github", branch: "feat/old", event: "SHIPPED",
  pr: 5, sha: "abc", tree: "tree-5", merge_mode: "open_manual", ...more,
});
