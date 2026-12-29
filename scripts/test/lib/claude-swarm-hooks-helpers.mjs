// What the files claude-swarm-hooks-*.test.mjs share. Node runs each of them in a process of its own, so each has
// its own TMP, its own counters and its own cleanup.

import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after } from "node:test";
import { fileURLToPath } from "node:url";

export const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
export const PLUGIN = path.join(ROOT, "plugins", "ahoo-claude-swarm");
export const HOOKS_JSON = path.join(PLUGIN, "hooks.json");
export const HOOK_SH = path.join(PLUGIN, "hooks/breaker-hook.sh");
export const HOOK_PY = path.join(PLUGIN, "hooks/breaker-hook.py");
export const SCRIPTS = path.join(PLUGIN, "skills/claude-collab/scripts");
export const CB = path.join(SCRIPTS, "circuit-breaker.py");
// The Python that a Mac comes with (3.9) is older than what is usually first in PATH.
export const STOCK_PYTHON = fs.existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
export const PY_FLAGS = ["-B", "-I", "-S"];

export const TMP = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "claude-swarm-hooks-")));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

export const mkdir = (...parts) => {
  const dir = path.join(TMP, ...parts);
  fs.mkdirSync(dir, { recursive: true });
  return dir;
};
export const ENV = { ...process.env, AHOO_SWARM_STATE_DIR: path.join(TMP, "global-state"), TMPDIR: mkdir("tmpdir") };
delete ENV.AHOO_SWARM_NO_TELEMETRY;
delete ENV.AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX;
delete ENV.PLUGIN_DATA;

export const git = (cwd, ...args) =>
  execFileSync("git", ["-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", ...args], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  }).trim();
export const readJson = (file) => JSON.parse(fs.readFileSync(file, "utf8"));
export const write = (file, text) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text);
};

// ---------------------------------------------------------------------------------------------------
// Calling the hook. Cases 15 and 16 hold for every call, so they are asserted here.
// ---------------------------------------------------------------------------------------------------

const bytecode = () => fs.readdirSync(PLUGIN, { recursive: true }).filter((n) => /__pycache__|\.pyc$/.test(n));

/** What Antigravity accepts as the answer to each event: the documented camelCase keys, and nothing else. */
function assertContract(event, answer) {
  assert.ok(answer !== null && typeof answer === "object" && !Array.isArray(answer), JSON.stringify(answer));
  const keys = Object.keys(answer);
  if (keys.length === 0) return;
  if (event === "pre-tool-use") {
    assert.deepEqual(keys, ["decision", "reason"]);
    assert.ok(["deny", "ask", "force_ask"].includes(answer.decision), `decision ${answer.decision}`);
    assert.ok(typeof answer.reason === "string" && answer.reason.length > 0);
  } else if (event === "pre-invocation") {
    assert.deepEqual(keys, ["injectSteps"]);
    assert.equal(answer.injectSteps.length, 1);
    assert.deepEqual(Object.keys(answer.injectSteps[0]), ["systemMessage"]);
    assert.deepEqual(Object.keys(answer.injectSteps[0].systemMessage), ["systemMessage"]);
    assert.ok(answer.injectSteps[0].systemMessage.systemMessage.length > 0);
  } else {
    assert.fail(`${event} answers nothing but {}: ${JSON.stringify(answer)}`);
  }
}

/** Runs a hook as hooks.json does, or breaker-hook.py directly with `direct: [python, ...flags]`. */
export function hook(event, payload, { env = {}, fullEnv, direct, script = "./hooks/breaker-hook.sh", cwd = PLUGIN } = {}) {
  const [command, ...args] = direct ? [...direct, HOOK_PY, event] : ["sh", script, event];
  const input = typeof payload === "string" ? payload : JSON.stringify(payload);
  const r = spawnSync(command, args, { cwd, env: fullEnv ?? { ...ENV, ...env }, input, encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  const answer = JSON.parse(r.stdout);
  assertContract(event, answer);
  assert.deepEqual(bytecode(), []);
  return answer;
}

export const payload = (cwd, more = {}) => ({ conversationId: "c-1", cwd, workspacePaths: [cwd], ...more });
export const toolCall = (cwd, name, args, more) => payload(cwd, { toolCall: { name, args }, ...more });

export const edit = (cwd, file, more, options) => hook("pre-tool-use", toolCall(cwd, "edit_file", { Path: file }, more), options);
export const run = (cwd, line, more, options) => hook("pre-tool-use", toolCall(cwd, "run_command", { CommandLine: line }, more), options);
export const ran = (cwd, line, error, options) =>
  hook("post-tool-use", toolCall(cwd, "run_command", { CommandLine: line }, error ? { error } : {}), options);

export const assertAllowed = (answer, what) => assert.deepEqual(answer, {}, what);
export const assertDecision = (answer, decision, pattern, what = "") => {
  assert.equal(answer.decision, decision, `${what}: ${JSON.stringify(answer)}`);
  if (pattern) assert.match(answer.reason, pattern, what);
};
export const assertDenied = (answer, pattern, what) => assertDecision(answer, "deny", pattern, what);
export const assertPushGate = (answer, what) => assertDenied(answer, /^PUSH_GATE /, what);

/** The text that an answer to PreInvocation injects, or null. */
const injected = (answer) => answer.injectSteps?.[0].systemMessage.systemMessage ?? null;

/** Runs Python with breaker-hook.py loaded as `hook` and returns what `out(...)` printed. */
export function py(body, args = [], python = STOCK_PYTHON) {
  const code = [
    "import importlib.util, json, sys",
    `spec = importlib.util.spec_from_file_location("breaker_hook", ${JSON.stringify(HOOK_PY)})`,
    "hook = importlib.util.module_from_spec(spec)",
    "sys.dont_write_bytecode = True",
    "spec.loader.exec_module(hook)",
    "out = lambda value: print(json.dumps(value))",
    body,
  ].join("\n");
  const r = spawnSync(python, [...PY_FLAGS, "-c", code, ...args], { cwd: TMP, env: ENV, encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  return JSON.parse(r.stdout);
}

// ---------------------------------------------------------------------------------------------------
// Repositories
// ---------------------------------------------------------------------------------------------------

let count = 0;
/** The next number, for a test that needs one too: it cannot assign to what it imports. */
export const nextCount = () => ++count;

/** A repository with one production file, checked out on `branch`, and what the scripts store in it. */
export class Repo {
  constructor(branch = "feat/sample", initOptions = []) {
    this.work = path.join(TMP, `repo-${++count}`);
    this.git = path.join(this.work, ".git");
    this.collab = path.join(this.git, "collab");
    this.breakers = path.join(this.collab, "breakers");
    this.branch = branch;
    this.app = path.join(this.work, "src/app.py");
    fs.mkdirSync(this.work);
    git(this.work, "init", "-q", "-b", "main", ...initOptions);
    write(this.app, "x = 0\n");
    this.commit();
    if (branch !== "main") git(this.work, "checkout", "-qb", branch);
  }

  commit() {
    git(this.work, "add", "-A");
    git(this.work, "commit", "-qm", "change");
  }

  /** An attempt to fix something: production code that was not there before. */
  change() {
    write(this.app, `x = ${++count}\n`);
  }

  cb(...args) {
    const r = spawnSync("python3", [...PY_FLAGS, CB, ...args], { cwd: this.work, env: ENV, encoding: "utf8" });
    assert.ok([0, 76].includes(r.status), r.stderr);
    return r;
  }

  arm(action = "implement", { level = "block", scope = `branch:${this.branch}`, reason = "stop here" } = {}) {
    assert.equal(this.cb("arm", "--scope", scope, "--action", action, "--level", level, "--reason", reason).status, 0);
    return this;
  }

  /** What a run with the wrong model leaves: the breaker of the whole repository. */
  armRepo() {
    const breaker = {
      rule: "cli_integrity", required_action: "doctor", level: "block", round: 0, open_blocking: 0, trip_seq: 1,
      opened_at: "2026-12-27T00:00:00Z", receipt: null, reason: "wrong_model",
    };
    write(path.join(this.breakers, "_repo.json"), JSON.stringify({ schema: 1, scope_key: "repo", seq: 1, breaker, updated_at: null }));
    return this;
  }

  /** Writes a contract. That of a T2 slice counts as implemented already, unless `routed` is false. */
  slice(id = "s-1", tier = "T3-cross-file", { routed, ...more } = {}) {
    const file = path.join(this.collab, "slices", `${id}.json`);
    write(file, JSON.stringify({ slice_id: id, tier, branch: this.branch, allowed_paths: ["**"], ...more }));
    if (tier.startsWith("T2") && routed !== false) this.seedImplement(id);
    return this;
  }

  /** What the run ledger has of a slice that an implement run has built, on whatever branch. */
  seedImplement(id) {
    const ledger = path.join(this.collab, "telemetry", "runs.jsonl");
    fs.mkdirSync(path.dirname(ledger), { recursive: true });
    fs.appendFileSync(ledger, JSON.stringify({ role: "implement", status: "ok", slice_id: id, branch: "" }) + "\n");
  }

  /** What the hook has put on record about the calls that it has denied. */
  denials() {
    const file = path.join(this.collab, "telemetry", "breaker_events.jsonl");
    const rows = fs.existsSync(file) ? fs.readFileSync(file, "utf8").trim().split("\n").map((line) => JSON.parse(line)) : [];
    return rows.filter((row) => row.event === "deny");
  }

  /** A run that finished: what claude-run.sh feeds to `preflight` and, unless that refuses, to `record`. Its exit code. */
  go(role) {
    const out = mkdir("runs", String(++count));
    const [ticket, receipt] = ["ticket.json", "receipt.json"].map((n) => path.join(out, n));
    const refused = this.cb("preflight", "--role", role, "--ticket", ticket, "--receipt", receipt).status;
    if (refused) return refused;
    write(receipt, JSON.stringify({ role, status: "ok", session_id: `sid-${count}`, session_cost_usd: 1 }));
    return this.cb("record", "--ticket", ticket, "--subject", `tree-${count}`, "--receipt", receipt).status;
  }

  implement() {
    assert.equal(this.go("implement"), 0);
    return this;
  }

  /** The same repository in another place, which may have spaces in its name. */
  move(...parts) {
    const to = path.join(TMP, ...parts);
    fs.mkdirSync(path.dirname(to), { recursive: true });
    fs.renameSync(this.work, to);
    return to;
  }

  override(reason = "accepted by the owner", scope = `branch:${this.branch}`) {
    assert.equal(this.cb("override", "--scope", scope, "--reason", reason).status, 0);
    return this;
  }

  checkout(branch) {
    git(this.work, "checkout", "-qB", branch);
    return this;
  }

  /** What `circuit-breaker.py main-broken arm` leaves, or any other text in that file. */
  breakMain(row = { base: "main", sha: "abc1234", owner: "alice", symptom: "FREE TEXT" }) {
    write(path.join(this.collab, "main-broken.json"), typeof row === "string" ? row : JSON.stringify(row));
    return this;
  }

  /** A valid push token for `branch` (default: checked-out branch) at its current commit and tree. */
  writeToken(branch = this.branch) {
    const ref = branch ? `refs/heads/${branch}` : "HEAD";
    const sha = git(this.work, "rev-parse", ref);
    const tree = git(this.work, "rev-parse", `${ref}^{tree}`);
    const now = Math.floor(Date.now() / 1000);
    const token = {
      token_version: 1, sha, tree, branch, base: "main", receipt_sha256: "0".repeat(64),
      created_at: new Date(now * 1000).toISOString().replace(/\.\d+Z$/, "Z"),
      expires_at: new Date((now + 120) * 1000).toISOString().replace(/\.\d+Z$/, "Z"),
      created_unix: now, expires_unix: now + 120,
      nonce: "a".repeat(32), pid: process.pid, action: "create", pr: null,
      signoff: { tier_rank: 1, fresh: true, critic_status: "not_required", critics: [], verdict: "approved" },
    };
    const file = path.join(this.collab, "push-tokens", `${sha}.json`);
    write(file, JSON.stringify(token));
    fs.chmodSync(file, 0o600);
    return file;
  }

  scopeFiles() {
    const names = fs.existsSync(this.breakers) ? fs.readdirSync(this.breakers) : [];
    return names.filter((n) => n.endsWith(".json") && !n.startsWith("_")).map((n) => path.join(this.breakers, n));
  }

  state(key = `branch:${this.branch}`) {
    return this.scopeFiles().map(readJson).find((s) => s.scope_key === key);
  }

  tests() {
    const { last, reds, fp } = this.state().tests;
    return { last, reds, baseline: fp !== null };
  }
}

export const slicedRepo = (tier, more) => new Repo().slice("s-1", tier, more);

/** A repository of its own to review a copy of HEAD in. It has no swarm state, but notes that name its author. */
export function isolatedTree(repo) {
  const dir = path.join(TMP, `isolated-${++count}`);
  const base = git(repo.work, "merge-base", "main", "HEAD");
  const neutral = git(repo.work, "commit-tree", "HEAD^{tree}", "-p", base, "-m", "change under review");
  git(repo.work, "update-ref", "refs/collab/neutral", neutral);
  git(TMP, "init", "-q", "-b", "review", dir);
  git(dir, "fetch", "-q", repo.git, "refs/collab/neutral");
  git(dir, "checkout", "-q", "--detach", neutral);
  git(repo.work, "update-ref", "-d", "refs/collab/neutral");
  const notes = { "collab-gitdir": repo.git, "collab-base": base, "collab-branch": repo.branch };
  for (const [name, text] of Object.entries(notes)) write(path.join(dir, ".git", name), `${text}\n`);
  return dir;
}

/** Ways to start `role` in a worktree that only the shell knows. */
export const somewhere = (role) => [
  `claude-run.sh ${role} -C "$WT" -p p -o o`,
  `cd "$WT" && claude-run.sh ${role} -p p -o o`,
  `claude-run.sh ${role} -C $(git rev-parse --show-toplevel) -p p -o o`,
];

/** Counts what a session is told, one invocation after another. */
export class Session {
  constructor(repo, more = {}) {
    this.repo = repo;
    this.more = { conversationId: `session-${++count}`, artifactDirectoryPath: mkdir("artifacts", String(count)), ...more };
  }

  invoke(invocationNum, initialNumSteps, options) {
    return injected(hook("pre-invocation", payload(this.repo.work, { ...this.more, invocationNum, initialNumSteps }), options));
  }
}
