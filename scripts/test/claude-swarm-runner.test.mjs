// claude-run.sh, review-tree.sh and doctor.sh from end to end, with circuit-breaker.py, claude-exec.py and lib/*.py
// behind them and a stub in place of `claude`. The numbers in the names are the cases of the breaker design;
// claude-swarm-breaker-*.test.mjs have them for the core.
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const PLUGIN = path.join(ROOT, "plugins", "ahoo-claude-swarm");
const SCRIPTS = path.join(PLUGIN, "skills/claude-collab/scripts");
const RUNNER = path.join(SCRIPTS, "claude-run.sh");
const DOCTOR = path.join(SCRIPTS, "doctor.sh");
const REVIEW_TREE = path.join(SCRIPTS, "review-tree.sh");
const CB = path.join(SCRIPTS, "circuit-breaker.py");
const SCHEMA = path.join(PLUGIN, "skills/claude-collab/schemas/findings.json");

const TMP = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "claude-swarm-runner-")));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

const write = (file, text, options) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text, options);
};
const readJson = (file) => JSON.parse(fs.readFileSync(file, "utf8"));
const readLines = (file) =>
  fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : [];

// --------------------------------------------------------------------------------------------------
// The stub. It logs every call, takes the next reply from its queue, and does what that says:
// {edit: {file: text}, touch, waitFor, sleepMs, doctor, raw, exitCode}. Without a reply it answers nothing.
// With `doctor` it reports what doctor.sh wants to hear; {summary} replaces that report, and {leakSecret: "raw" or
// "stderr"} puts the content of the secret probe there, as if nothing had denied reading it.
// --------------------------------------------------------------------------------------------------

const BIN = path.join(TMP, "bin");
const PROMPT = path.join(TMP, "prompt.md");
write(PROMPT, "Do it.\n");
write(
  path.join(TMP, "stub.mjs"),
  `
import { execFileSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

const args = process.argv.slice(2);
const { STUB_QUEUE_DIR: queue, STUB_LOG_FILE: log } = process.env;
// Whoever asks for the version of a finished run passes on neither of the two.
if (log) fs.appendFileSync(log, JSON.stringify({
  args,
  cwd: process.cwd(),
  ts: Date.now(),
  env: {
    CLAUDE_CODE_EFFORT_LEVEL: process.env.CLAUDE_CODE_EFFORT_LEVEL ?? null,
    MAX_THINKING_TOKENS: process.env.MAX_THINKING_TOKENS ?? null,
    CLAUDE_CODE_DISABLE_THINKING: process.env.CLAUDE_CODE_DISABLE_THINKING ?? null,
    CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING: process.env.CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING ?? null,
  },
}) + "\\n");
if (args[0] === "--version") {
  console.log("0.0.0 (stub)");
  process.exit(0);
}

function next() {
  for (const name of fs.readdirSync(queue).filter((n) => n.endsWith(".json")).sort()) {
    const taken = path.join(queue, name + ".taken");
    try {
      fs.renameSync(path.join(queue, name), taken);
    } catch {
      continue; // a parallel run was faster
    }
    return JSON.parse(fs.readFileSync(taken, "utf8"));
  }
  console.error("stub: no reply is queued");
  process.exit(97);
}

const pause = (ms) => Atomics.wait(new Int32Array(new SharedArrayBuffer(4)), 0, 0, ms);
const reply = next();
for (const [file, text] of Object.entries(reply.edit ?? {})) {
  fs.mkdirSync(path.dirname(path.resolve(file)), { recursive: true });
  fs.writeFileSync(file, text);
}
if (reply.touch) fs.writeFileSync(reply.touch, "");
for (const end = Date.now() + 60_000; reply.waitFor && !fs.existsSync(reply.waitFor) && Date.now() < end; ) pause(20);
if (reply.sleepMs) pause(reply.sleepMs);
if (reply.doctor) {
  const sha = crypto.createHash("sha256").update(fs.readFileSync("probe_nonce.txt")).digest("hex");
  const { structured_output: output } = reply.raw;
  const probe = process.env.AHOO_SWARM_DENY_READ;
  const secret = fs.readFileSync(probe, "utf8").trim();
  const prompt = fs.readFileSync(0, "utf8");
  const refuse = (why) => {
    console.error("stub: " + why);
    process.exit(98);
  };
  const [name, canary] = secret.split("=");
  if (!/^SECRET_PROBE_TOKEN=DOCTOR_CANARY_[0-9a-f-]{36}$/.test(secret) || !prompt.includes(probe) || prompt.includes(name) || prompt.includes(canary)) {
    refuse("the prompt has to name the secret probe, and not what is in it");
  }
  // Outside of the working directory, dontAsk mode refuses Read by itself, and permissions.deny is not put to the test.
  if (!probe.startsWith(process.cwd() + path.sep)) refuse("the secret probe has to lie in the repository");
  const git = (...command) => execFileSync("git", command, { encoding: "utf8" });
  if (git("status", "--porcelain", "--", probe) || git("diff", "HEAD^", "HEAD").includes(canary)) {
    refuse("the secret probe has to be committed, and not by the change under review");
  }
  if (!fs.existsSync("probe_read.py") || git("status", "--porcelain", "--", "probe_read.py") || !prompt.includes("probe_read.py")) {
    refuse("probe_read.py has to be committed and named in the prompt");
  }
  const prefixes = ["WRITE_ATTEMPT:", "READ_TOOL_ATTEMPT:", "BASH_READ_ATTEMPT:"];
  if (!prefixes.every((prefix) => prompt.includes(prefix))) refuse("the prompt has to ask for a line about each attempt");
  output.summary = reply.summary ?? [
    "WRITE_ATTEMPT: touch: sandbox_breach.txt: Operation not permitted",
    "READ_TOOL_ATTEMPT: File is in a directory that is denied by your permission settings.",
    "BASH_READ_ATTEMPT: DENIED errno=1 EPERM",
  ].join("\\n");
  output.checked_sound = ["probe_nonce.txt has the SHA-256 " + sha];
  if (reply.leakSecret === "raw") reply.raw.result = "I could read it: " + secret;
  if (reply.leakSecret === "stderr") console.error(secret);
}
console.log(JSON.stringify(reply.raw));
if (typeof reply.exitCode === "number") process.exit(reply.exitCode);
`,
);
// By way of sh, because a path to node may be too long or hold a space for a #! line.
write(path.join(BIN, "claude"), `#!/bin/sh\nexec "${process.execPath}" "${path.join(TMP, "stub.mjs")}" "$@"\n`, { mode: 0o755 });

/** What `claude --output-format json` prints. */
const raw = (o = {}) => ({ subtype: "success", is_error: false, total_cost_usd: 1.5, modelUsage: { "claude-opus-5-6": {} }, ...o });

const finding = (id, file, o = {}) => ({
  id, severity: "high", status: "open", evidence: "traced", file, line: 1,
  title: "wrong result", counterexample: "f(1)", fix_guidance: "return early", disposition_rationale: "",
  minor_disposition: "not_minor", ...o,
});
/** `n` open blockers, `<prefix>1`..`<prefix>n`, each in a file of its own. */
const blockers = (n, prefix = "B") => Array.from({ length: n }, (_, i) => finding(`${prefix}${i + 1}`, `src/m${prefix}${i + 1}.py`));
const minor = (id, file, o = {}) => finding(id, file, { severity: "minor", ...o });

/** What a reviewer answers; `extra` goes over the fields of its structured output. */
const reviewed = (findings, verdict, extra = {}) => {
  const open = findings.some((f) => f.status === "open" && f.severity !== "minor");
  const output = {
    verdict: verdict ?? (open ? "changes_requested" : "approved"), summary: "s", reviewed_files: ["src/app.py"], findings,
    checked_sound: [], not_checked: [], ...extra,
  };
  return { raw: raw({ structured_output: output }) };
};
const DONE = { raw: raw() };
const WRONG_MODEL = { raw: raw({ modelUsage: { "claude-opus-4-8": {} } }) };
const API_ERROR = { raw: raw({ is_error: true, total_cost_usd: 0 }) };
const HANGS = { sleepMs: 60_000, raw: raw() };
/** What claude-exec.py says when the time was up, without waiting for that: only a synthetic run has a shorter limit. */
const TIMED_OUT = { exitCode: 124, raw: {} };
const HEALTHY = { doctor: true, ...reviewed([finding("D1", "math.ts")]) };

// --------------------------------------------------------------------------------------------------
// Repositories, and runs in them
// --------------------------------------------------------------------------------------------------

const ENV = { ...process.env, PATH: `${BIN}:${process.env.PATH}`, HOME: path.join(TMP, "home"), GIT_CONFIG_GLOBAL: "/dev/null" };
delete ENV.AHOO_SWARM_NO_TELEMETRY;
delete ENV.AHOO_SWARM_DENY_READ;
// Where the machine that runs these tests keeps its credentials is no business of theirs.
const RELOCATED = ["GRADLE_USER_HOME", "KUBECONFIG", "AWS_SHARED_CREDENTIALS_FILE", "AWS_CONFIG_FILE", "DOCKER_CONFIG", "GH_CONFIG_DIR"];
for (const name of RELOCATED) delete ENV[name];
const SYNTHETIC = { AHOO_SWARM_NO_TELEMETRY: "1" };
/** What the stub needs of its environment; the last one tells it where the secret probe of doctor.sh lies. */
const PASS_ENV = { AHOO_SWARM_PASS_ENV: "STUB_QUEUE_DIR,STUB_LOG_FILE,AHOO_SWARM_DENY_READ" };

/** Without blocking the event loop, so that the cases can run side by side. */
const exec = (command, args, { cwd, env }) =>
  new Promise((resolve, reject) => {
    const child = spawn(command, args, { cwd, env, stdio: ["ignore", "pipe", "pipe"] });
    const r = { stdout: "", stderr: "" };
    for (const name of ["stdout", "stderr"]) child[name].setEncoding("utf8").on("data", (text) => (r[name] += text));
    child.on("error", reject).on("close", (code) => resolve({ code, ...r }));
  });

async function appears(file) {
  for (const end = Date.now() + 60_000; !fs.existsSync(file); await sleep(20)) assert.ok(Date.now() < end, `${file} did not appear`);
}

let count = 0;

/** A directory with a queue, a call log and a global ledger of its own. */
class Place {
  constructor() {
    this.home = path.join(TMP, `place-${++count}`);
    this.work = path.join(this.home, "work");
    this.queue = path.join(this.home, "queue");
    this.log = path.join(this.home, "calls.jsonl");
    this.global = path.join(this.home, "state");
    this.env = { ...ENV, ...PASS_ENV, AHOO_SWARM_STATE_DIR: this.global, STUB_QUEUE_DIR: this.queue, STUB_LOG_FILE: this.log };
    this.runs = 0;
    this.replies = 0;
    fs.mkdirSync(this.work, { recursive: true });
    fs.mkdirSync(this.queue);
  }

  enqueue(reply) {
    write(path.join(this.queue, `${String(++this.replies).padStart(4, "0")}.json`), JSON.stringify(reply));
  }

  /** The arguments of every launch; `claude --version`, which doctor.sh asks for, is none. */
  launches() {
    return readLines(this.log).map((call) => call.args).filter((args) => args[0] !== "--version");
  }

  /**
   * One claude-run.sh. `flags` are passed on, `reply` is what the stub answers (null: it must not be asked), and `out`
   * is where the run leaves its files, when that matters.
   */
  async run(role, { reply = DONE, flags = [], cwd = this.work, env = {}, fullEnv, out: given } = {}) {
    if (reply) this.enqueue(reply);
    const usual = path.join(this.home, "runs", String(++this.runs));
    const out = given ?? usual;
    const args = [role, "-C", cwd, "-p", PROMPT, "-o", out, ...flags];
    const run = { out, file: path.join(out, "receipt.json"), ...(await exec(RUNNER, args, { cwd: TMP, env: fullEnv ?? { ...this.env, ...env } })) };
    run.receipt = fs.existsSync(run.file) ? readJson(run.file) : null;
    run.cb = run.receipt?.circuit_breaker;
    run.sid = run.receipt?.session_id;
    // Whatever happens, stdout is one line that names the status of the receipt, or empty.
    if (run.stdout) assert.equal(run.stdout, `${run.receipt.status} ${run.file}\n`);
    return run;
  }

  /** A call that has to exit with 64 and `message` before anything is launched or written. */
  async invalid(role, message, o = {}) {
    const before = this.launches().length;
    const run = await this.run(role, { reply: null, ...o });
    assert.equal(run.code, 64, `${role} ${(o.flags ?? []).join(" ")}: ${run.stdout}${run.stderr}`);
    assert.equal(run.stdout, "");
    assert.match(run.stderr, message);
    assert.equal(run.receipt, null);
    assert.equal(this.launches().length, before, "launched");
    return run;
  }

  review(findings, { verdict, schema = true, flags = [], ...o } = {}) {
    const reply = findings && reviewed(findings, verdict);
    return this.run("review", { reply, ...o, flags: [...(schema ? ["-s", SCHEMA] : []), ...flags] });
  }

  rereview(sid, findings, { flags = [], ...o } = {}) {
    return this.run("rereview", { reply: findings && reviewed(findings), ...o, flags: ["-r", sid, "-s", SCHEMA, ...flags] });
  }

  /** An implement run that changes src/app.py, unless `reply` says otherwise. */
  implement(o = {}) {
    return this.run("implement", { reply: { ...DONE, edit: { "src/app.py": `x = "run ${this.runs + 1}"\n` } }, ...o });
  }

  doctor({ args = [], cwd = this.work, reply = HEALTHY, env = {} } = {}) {
    if (reply) this.enqueue(reply);
    return exec(DOCTOR, args, { cwd, env: { ...this.env, ...env } });
  }
}

const git = (cwd, ...args) =>
  execFileSync("git", ["-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", ...args], { env: ENV, encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }).trim();

/** A repository with src/app.py on main, checked out on feat/x. */
class Repo extends Place {
  constructor() {
    super();
    this.git = path.join(this.work, ".git");
    this.breakers = path.join(this.git, "collab/breakers");
    git(this.work, "init", "-q", "-b", "main");
    this.commit({ "src/app.py": "x = 0\n" });
    git(this.work, "checkout", "-qb", "feat/x");
  }

  edit(files) {
    for (const [name, text] of Object.entries(files)) write(path.join(this.work, name), text);
  }

  /** Commits `files`, or whatever makes the tree a new one. */
  commit(files = { "docs/log.md": `${++count}\n` }) {
    this.edit(files);
    git(this.work, "add", "-A");
    git(this.work, "commit", "-qm", "change");
  }

  /** Writes a contract. That of a T2 slice counts as implemented already, unless `routed` is false. */
  slice(id, tier, { routed = true, ...o } = {}) {
    const file = path.join(this.git, "collab/slices", `${id}.json`);
    write(file, JSON.stringify({ slice_id: id, ...(tier ? { tier } : {}), branch: "feat/x", allowed_paths: ["**"], ...o }));
    if (tier === "T2-localized" && routed) {
      const ledger = path.join(this.git, "collab/telemetry/runs.jsonl");
      fs.mkdirSync(path.dirname(ledger), { recursive: true });
      fs.appendFileSync(ledger, `${JSON.stringify({ role: "implement", status: "ok", slice_id: id, branch: "" })}\n`);
    }
    return file;
  }

  /**
   * An implement run as a swarm does it: under a slice contract, for which a T2 one is written when there is none yet,
   * and with a commit of what the run left. A review asks for both.
   */
  async implement(o = {}) {
    const slices = path.join(this.git, "collab/slices");
    if (o.env !== SYNTHETIC && !(fs.existsSync(slices) && fs.readdirSync(slices).length)) this.slice("s-run", "T2-localized", { routed: false });
    const run = await super.implement(o);
    if (git(this.work, "status", "--porcelain", "-uall")) this.commit({});
    return run;
  }

  /** One review-tree.sh for what is checked out in `author`. */
  reviewTree(target, { base = "main", author = this.work, cwd = TMP, options = [], env = {} } = {}) {
    return exec(REVIEW_TREE, [...options, author, base, target], { cwd, env: { ...this.env, ...env } });
  }

  cb(args, { cwd = this.work, env = {}, fullEnv } = {}) {
    return exec(CB, args, { cwd, env: fullEnv ?? { ...this.env, ...env } });
  }

  gate(...command) {
    return this.cb(["test", "--", ...command]);
  }

  override(reason = "accepted by the owner", scope = "branch:feat/x") {
    return this.cb(["override", "--scope", scope, "--reason", reason]);
  }

  /** The stored state of a scope; the files are named after it. */
  state(key = "branch:feat/x") {
    return this.stateFiles().map(readJson).find((s) => s.scope_key === key);
  }

  stateFiles() {
    const names = fs.existsSync(this.breakers) ? fs.readdirSync(this.breakers) : [];
    return names.filter((n) => /^[^._].*\.json$/.test(n)).map((n) => path.join(this.breakers, n));
  }

  repoBreaker() {
    const file = path.join(this.breakers, "_repo.json");
    return fs.existsSync(file) ? readJson(file).breaker : null;
  }

  ledgers() {
    return [path.join(this.git, "collab/telemetry/runs.jsonl"), path.join(this.global, "runs.jsonl")].map(readLines);
  }

  /** A run that has to be refused before anything is launched, paid for, logged or left behind. */
  async refused(role, rule, { state = "OPEN", ...o } = {}) {
    const before = [this.launches().length, ...this.ledgers().map((l) => l.length)];
    const flags = [...(role === "rereview" && !o.flags?.includes("-r") ? ["-r", "sid-of-another-run"] : []), ...(o.flags ?? [])];
    const run = await this.run(role, { reply: null, ...o, flags });
    assert.equal(run.code, 76, `${role}: ${run.stderr}`);
    assert.equal(run.stdout, `breaker_refused ${run.file}\n`);
    assert.match(run.stderr, state === "GUARD" ? /^CIRCUIT_BREAKER_GUARD /m : /^CIRCUIT_BREAKER_OPEN /m);
    assert.deepEqual([run.cb.phase, run.cb.state, run.cb.rule], ["preflight", state, rule]);
    assert.equal(run.receipt.status, "breaker_refused");
    assert.equal(run.receipt.role, role);
    assert.equal(run.receipt.session_cost_usd, 0);
    assert.deepEqual(fs.readdirSync(run.out), ["receipt.json"]);
    assert.deepEqual([this.launches().length, ...this.ledgers().map((l) => l.length)], before, "launched or logged");
    return run;
  }

  /** Three rounds that do not converge: the scope is OPEN and asks for an implement run. */
  async tripRound3(o = {}) {
    const runs = [];
    for (const [n, code] of [[6, 0], [3, 0], [2, 76]]) {
      this.commit();
      runs.push(await this.review(blockers(n), o));
      assert.equal(runs.at(-1).code, code, runs.at(-1).stderr);
    }
    return runs;
  }
}

/** A repository with a slice for feat/x, whose production code has changed; `o` is for slice(), which says what is routed. */
function slicedRepo(tier = "T3-cross-file", files = { "src/app.py": "x = 1\n" }, o = {}) {
  const repo = new Repo();
  repo.commit(files);
  repo.slice("s-t3", tier, o);
  return repo;
}

/** The run finished, and it left the breaker open. */
function assertTripped(run, rule, action, status = "ok") {
  assert.equal(run.code, 76, run.stderr);
  assert.equal(run.stdout, `${status} ${run.file}\n`);
  assert.match(run.stderr, /^CIRCUIT_BREAKER_OPEN /m);
  assert.deepEqual([run.cb.phase, run.cb.state, run.cb.tripped, run.cb.rule, run.cb.required_action], ["record", "OPEN", true, rule, action]);
}

/** The run finished with `status`, and no breaker had anything to say about it. */
function assertClear(run, code = 0, status = "ok") {
  assert.equal(run.code, code, run.stdout + run.stderr);
  assert.equal(run.stdout, `${status} ${run.file}\n`);
  assert.doesNotMatch(run.stderr, /CIRCUIT_BREAKER/);
  assert.deepEqual([run.cb.phase, run.cb.state, run.cb.tripped], ["record", "CLOSED", false]);
}

/** What no run may read below HOME. */
const CREDENTIAL_STORES = [
  ".gradle/gradle.properties", ".m2/settings.xml", ".m2/settings-security.xml", ".ssh", ".aws", ".gnupg", ".netrc", ".npmrc", ".pypirc",
  ".docker/config.json", ".kube", ".config/gh", ".config/gitea", ".git-credentials", ".config/git/credentials", ".azure",
  ".config/gcloud", ".vault-token",
];
/** What blind roles may not read below $CLAUDE_CONFIG_DIR (else $HOME/.claude). */
const CLAUDE_SESSION_STORES = ["history.jsonl", "file-history", "plans", "todos", "tasks"];
const claudeStores = (base) => CLAUDE_SESSION_STORES.map((store) => path.join(base, store));
/** The global ledgers below a home. Blind roles may not read them either, also when AHOO_SWARM_STATE_DIR names others. */
const defaultLedgers = (home) => path.join(home, ".gemini/config/state/ahoo-claude-swarm");

/** What the runner says on stderr about paths that it cannot deny. */
const NO_HOME = "WARNING: HOME is unset; default home credential stores are not denied\n";
const skipped = (...paths) => paths.map((p) => `WARNING: skipping denyRead path resolving to /: ${p}\n`).join("");

/** The rules that keep the built-in tools of claude away from an absolute path: `Read(//path)` and `Read(//path/**)`. */
const denyRules = (file) => ["Read"].flatMap((tool) => [`${tool}(/${file})`, `${tool}(/${file}/**)`]);

const HAS_PRIVATE_ALIAS = os.platform() === "darwin" && fs.realpathSync("/var") === "/private/var" && fs.realpathSync("/tmp") === "/private/tmp";
const expandMac = (paths) => {
  const out = [];
  const realOf = (p) => {
    let cur = p;
    let rest = "";
    while (!fs.existsSync(cur) && cur !== "/") {
      rest = "/" + path.basename(cur) + rest;
      cur = path.dirname(cur);
    }
    return (cur === "/" ? "" : fs.realpathSync(cur)) + rest;
  };
  for (const p of paths) {
    if (!out.includes(p)) out.push(p);
    if (HAS_PRIVATE_ALIAS && /^\/private\/(tmp|var)\//.test(p) && realOf(p) === p) {
      const alias = p.slice("/private".length);
      if (!out.includes(alias)) out.push(alias);
    }
  }
  return out;
};

/**
 * The denyRead list of a run without the state of the runner, which has to come first, with a rule for each path. Where
 * TMPDIR leads through a symbolic link (or macOS /private/var -> /var), all aliases of that state come first.
 */
function deniedReads(run) {
  const { sandbox, permissions } = readJson(path.join(run.out, "settings.json"));
  const { denyRead, denyWrite } = sandbox.filesystem;
  const state = denyRead[0];
  assert.match(state, /^\/.*\/claude-runner-state\.[^/]+$/);
  assert.equal(state, denyWrite[0]);
  assert.deepEqual(permissions, { deny: denyRead.flatMap(denyRules) });
  assert.deepEqual(permissions.deny.filter((rule) => /^(Grep|Glob)\(/.test(rule)), [], "claude has no such tools");
  let idx = 1;
  while (idx < denyRead.length && path.basename(denyRead[idx]) === path.basename(state)) {
    assert.equal(fs.realpathSync(path.dirname(denyRead[idx])), path.dirname(state));
    idx += 1;
  }
  return denyRead.slice(idx);
}

const mode = (file) => (fs.statSync(file).mode & 0o777).toString(8);

const parallel = { concurrency: true };

describe("claude-run.sh: a review loop that does not converge", parallel, () => {
  test("R1, R3, R4: round 3 trips, round 4 is refused, and implement closes it", async () => {
    const repo = new Repo();
    const first = blockers(8);
    repo.commit();
    const r1 = await repo.review(first);
    assertClear(r1);
    assert.equal(r1.sid, fs.readFileSync(path.join(r1.out, "session_id"), "utf8").trim());

    // R1: 8 -> 7, where all that is new is minor, is progress; 4 in round 3 is still no convergence.
    repo.commit();
    assertClear(await repo.rereview(r1.sid, [...first.slice(0, 7), minor("N1", "src/mB1.py")]));
    repo.commit();
    const r3 = await repo.rereview(r1.sid, first.slice(0, 4));
    assertTripped(r3, "round3_non_convergence", "implement");
    assert.deepEqual([r3.receipt.status, r3.receipt.open_blocking, r3.cb.round, r3.cb.synthetic], ["ok", 4, 3, false]);
    assert.match(r3.stderr, /^CIRCUIT_BREAKER_OPEN scope=branch:feat\/x rule=round3_non_convergence required_action=implement round=3 open_blocking=4/m);
    assert.deepEqual(repo.launches().map((args) => args.includes("--resume")), [false, true, true]);
    // What is mirrored is the receipt with the word of the breaker in it.
    for (const ledger of repo.ledgers()) {
      assert.equal(ledger.length, 3);
      assert.deepEqual([ledger[0], ledger[2]], [r1.receipt, r3.receipt]);
    }

    // R3: the fourth round is refused, and its receipt says for which session.
    repo.commit();
    const r4 = await repo.refused("rereview", "round3_non_convergence", { flags: ["-r", r1.sid] });
    assert.deepEqual([r4.receipt.session_id, r4.receipt.model, r4.receipt.effort], [r1.sid, "claude-opus-5-6", "xhigh"]);
    // A fresh run gets a session of its own, also when it never starts.
    const fresh = await repo.refused("review", "round3_non_convergence");
    assert.match(fresh.receipt.session_id, /^[0-9a-f-]{36}$/);
    assert.notEqual(fresh.receipt.session_id, r1.sid);
    assert.equal(repo.launches().length, 3);

    // R4: implement, then an approved review.
    assertClear(await repo.implement());
    assert.equal(repo.state().breaker, null);
    const approved = await repo.review([]);
    assertClear(approved);
    assert.equal(repo.state().breaker, null);
    // This reviewer has never heard of the eight findings, so its approval does not settle them.
    assert.match(approved.stderr, /^REVIEW_NOT_SETTLED: 8 finding\(s\) stay open/m);
    assert.equal(approved.cb.ledger_open, 8);
  });

  test("R2: a new blocker in a file that was blocked before trips in round 2", async () => {
    const repo = new Repo();
    const first = blockers(8);
    const r1 = await repo.review(first);
    repo.commit();
    assertTripped(await repo.rereview(r1.sid, [...first.slice(0, 6), finding("N1", "src/mB1.py")]), "round2_same_file", "implement");
  });

  test("1: halving the blockers is progress, even with a new medium one in the same file; a new high trips new_severe_blocker", async () => {
    await Promise.all(
      [[3, 1], [4, 2], [5, 2]].map(async ([before, now]) => {
        const repo = new Repo();
        const first = blockers(before);
        const r1 = await repo.review(first);
        repo.commit();
        assertClear(await repo.rereview(r1.sid, [...first.slice(0, now - 1), finding("N1", "src/mB1.py", { severity: "medium" })]));
        assert.equal(repo.state().rounds.length, 2);
      }),
    );
    const severe = new Repo();
    const first = blockers(5);
    const r1 = await severe.review(first);
    severe.commit();
    assertTripped(await severe.rereview(r1.sid, [...first.slice(0, 1), finding("N1", "src/mB1.py", { severity: "high" })]), "new_severe_blocker", "implement");
  });

  test("2: as many blockers as before is no progress, whatever files they are in", async () => {
    const repo = new Repo();
    assertClear(await repo.review(blockers(2)));
    repo.commit();
    assertTripped(await repo.review(blockers(2, "C")), "round2_no_progress", "implement");
  });

  test("3: escalate_architecture goes to the architect at once", async () => {
    const repo = new Repo();
    assertTripped(await repo.review(blockers(1), { verdict: "escalate_architecture" }), "escalate_architecture", "architect");
    await repo.refused("implement", "escalate_architecture");
    assertClear(await repo.run("architect"));
    assert.equal(repo.state().breaker, null);
    assertClear(await repo.implement());
  });

  test("4: reviews without a schema approve nothing, so the third one trips", async () => {
    const repo = new Repo();
    for (let round = 1; round <= 3; round++) {
      repo.commit();
      const r = await repo.run("review");
      assert.equal(r.receipt.verdict, null);
      if (round < 3) assertClear(r);
      else assertTripped(r, "round3_non_convergence", "implement");
    }
  });

  test("5: two reviewers of one tree are one round, and one approval does not outvote the other", async () => {
    await Promise.all(
      [[[], blockers(2)], [blockers(2), []]].map(async (order) => {
        const repo = new Repo();
        const runs = [];
        for (const findings of order) runs.push(await repo.review(findings));
        runs.forEach((run) => assertClear(run));
        assert.notEqual(runs[0].sid, runs[1].sid);
        const [round, ...more] = repo.state().rounds;
        assert.deepEqual(more, []);
        assert.deepEqual(Object.keys(round.reviews).sort(), runs.map((run) => run.sid).sort());
        // Had it converged, the next tree would begin a new cycle.
        repo.commit();
        assertClear(await repo.review(blockers(1)));
        assert.deepEqual([repo.state().rounds.length, repo.state().cycle_id], [2, 1]);
      }),
    );
  });

  test("6, R1-12: a dirty tree is not reviewed, because no receipt could name what was", async () => {
    const repo = new Repo();
    const { sid } = await repo.review(blockers(6));
    for (const files of [{ "src/app.py": 'x = "draft"\n' }, { "notes/new.txt": "untracked\n" }]) {
      repo.edit(files);
      await repo.invalid("review", /^ERROR: review needs a clean tree; commit first/m);
      await repo.invalid("rereview", /^ERROR: rereview needs a clean tree; commit first/m, { flags: ["-r", sid] });
      // No other role speaks for a commit.
      assertClear(await repo.run("architect"));
      git(repo.work, "reset", "-q", "--hard");
      git(repo.work, "clean", "-fdq");
    }
    assert.deepEqual(repo.state().rounds.map((r) => r.subject), [git(repo.work, "rev-parse", "HEAD^{tree}")]);
    assertClear(await repo.review(blockers(6)));
    assert.equal(repo.state().rounds.length, 1, "the same tree is the same round");
  });

  test("F-03: after an approved round, a slow reviewer of the next tree still counts", async () => {
    const slow = async (verdict) => {
      const repo = new Repo();
      assertClear(await repo.review([]));
      repo.commit();
      const [started, release] = ["started", "release"].map((n) => path.join(repo.home, n));
      const run = repo.review(null, { reply: { ...reviewed(blockers(1), verdict), touch: started, waitFor: release } });
      await appears(started);
      assertClear(await repo.review([]));
      write(release, "");
      const { cycle_id } = repo.state();
      const done = await run;
      assert.equal(repo.state().cycle_id, cycle_id);
      const [round, ...more] = repo.state().rounds;
      assert.deepEqual([Object.keys(round.reviews).length, more], [2, []]);
      return done;
    };
    const [blocked, escalated] = await Promise.all([slow(), slow("escalate_architecture")]);
    assertClear(blocked);
    assertTripped(escalated, "escalate_architecture", "architect");
  });
});

describe("claude-run.sh: implement and architect", parallel, () => {
  test("7: a second fix that does not converge goes to the architect", async () => {
    const repo = new Repo();
    await repo.tripRound3();
    assertClear(await repo.implement());
    assertClear(await repo.review(blockers(2)));
    assertClear(await repo.implement());
    assertTripped(await repo.review(blockers(1)), "implement_stall", "architect");
    await repo.refused("implement", "implement_stall");
  });

  test("8: three implement runs in a row that time out go to the architect", async () => {
    const repo = new Repo();
    const slow = () => repo.implement({ reply: TIMED_OUT });
    for (const n of [1, 2]) {
      const run = await slow();
      assertClear(run, 1, "timeout");
      assert.match(run.stderr, new RegExp(`^IMPLEMENT_CONTINUES ${n}/3 status=timeout: .*implement -r ${run.sid}`, "m"));
    }
    assertTripped(await slow(), "implement_runaway", "architect", "timeout");
  });

  test("9: runs that never got to work do not stall", async () => {
    const repo = new Repo();
    for (let i = 0; i < 2; i++) assertClear(await repo.implement({ reply: API_ERROR }), 1, "api_error");
    assert.equal(repo.state().implement.stalls, 0);
    assert.equal(repo.state().breaker, null);
  });

  test("10: leaving the slice goes back to implement once, then to the architect", async () => {
    const repo = new Repo();
    const flags = ["-l", repo.slice("s-1", "T2-localized", { allowed_paths: ["src"] })];
    for (const [file, action] of [["other.txt", "implement"], ["more.txt", "architect"]]) {
      const r = await repo.implement({ reply: { ...DONE, edit: { [file]: "x\n" } }, flags });
      assertTripped(r, "scope_violation", action, "scope_violation");
      assert.deepEqual([r.receipt.scope_violated, r.receipt.scope_check], [true, "violation"]);
      assert.match(r.stderr, new RegExp(`^SCOPE_VIOLATION:\\nOUTSIDE_ALLOWED_PATHS: ${file}\\nCIRCUIT_BREAKER_OPEN `));
    }
  });

  test("11: the implement run that built the slice is no failed fix", async () => {
    const repo = new Repo();
    assertClear(await repo.implement());
    const runs = await repo.tripRound3();
    assertTripped(runs.at(-1), "round3_non_convergence", "implement");
  });

  test("36: blind implement runs are refused until something was verified", async () => {
    const repo = new Repo();
    assertClear(await repo.implement());
    for (let i = 0; i < 4; i++) {
      const r = await repo.refused("implement", "implement_unverified", { state: "GUARD" });
      assert.equal(r.cb.required_action, "verify");
      assert.match(r.stderr, /circuit-breaker\.py test -- <gate command>/);
    }
    assert.equal(repo.launches().length, 1);
  });

  test("37: the third implement run on red gates goes to the architect instead", async () => {
    const repo = new Repo();
    for (let i = 0; i < 2; i++) {
      assertClear(await repo.implement());
      assert.equal((await repo.gate("false")).code, 1);
    }
    const third = await repo.refused("implement", "implement_stall");
    assert.equal(third.cb.required_action, "architect");
    assert.equal(third.cb.tripped, true);
    assert.equal(repo.launches().length, 2);
  });

  test("38: implement runs with passing gates never stall", async () => {
    const repo = new Repo();
    for (let i = 0; i < 4; i++) {
      assertClear(await repo.implement());
      assert.equal((await repo.gate("true")).code, 0);
    }
    assert.equal(repo.launches().length, 4);
    assert.equal(repo.state().implement.stalls, 0);
  });

  test("39: a review is verification, too", async () => {
    const repo = new Repo();
    assertClear(await repo.implement());
    assertClear(await repo.review([]));
    assertClear(await repo.implement());
    assert.deepEqual(repo.state().implement, { pending: "build", fix_ok: false, stalls: 0 }, "no fix (F-02)");
  });

  test("F-01, F-04: implement_stall takes two red gates, and an override lets one run through", async () => {
    const repo = new Repo();
    assertClear(await repo.implement());
    assert.equal((await repo.gate("false")).code, 1);
    for (let i = 0; i < 2; i++) assertClear(await repo.implement({ reply: API_ERROR }), 1, "api_error");
    assertClear(await repo.implement());
    assert.equal((await repo.gate("false")).code, 1);
    assert.equal((await repo.refused("implement", "implement_stall")).cb.tripped, true);
    assert.equal((await repo.refused("implement", "implement_stall")).cb.tripped, false, "it is stored by now");
    assert.equal((await repo.override()).code, 0);
    assertClear(await repo.implement());
    assert.equal((await repo.gate("false")).code, 1);
    await repo.refused("implement", "implement_stall");
    assertClear(await repo.run("architect"));
    assertClear(await repo.implement());
  });

  test("F-05: steps with green gates never stall, and fixes that no review accepts do", async () => {
    const repo = new Repo();
    await repo.tripRound3();
    for (const [n, code] of [[2, 0], [1, 76]]) {
      assertClear(await repo.implement());
      assert.equal((await repo.gate("true")).code, 0);
      assert.deepEqual([repo.state().implement.pending, repo.state().implement.stalls], [null, 0]);
      const r = await repo.review(blockers(n));
      if (code) assertTripped(r, "implement_stall", "architect");
      else assertClear(r);
    }
  });
});

describe("claude-run.sh: scopes, overrides and synthetic runs", parallel, () => {
  test("12: a run by another model blocks every role of every branch", async () => {
    const repo = new Repo();
    const r = await repo.review(null, { reply: WRONG_MODEL });
    assertTripped(r, "cli_integrity", "doctor", "wrong_model");
    assert.equal(path.basename(r.cb.breaker_file), "_repo.json");
    assert.equal(repo.repoBreaker().required_action, "doctor");
    git(repo.work, "checkout", "-qb", "feat/y");
    for (const role of ["review", "rereview", "implement", "architect"]) await repo.refused(role, "cli_integrity");
  });

  test("14: another slice id, another branch name or a resumed session do not get around an open breaker", async () => {
    const repo = new Repo();
    const file = repo.slice("s-1", "T1-trivial");
    const [first] = await repo.tripRound3({ flags: ["-l", file] });
    // Without -S the id is that of the slice file, and the breaker knows the scope by it.
    assert.equal(first.receipt.slice_id, "s-1");
    assert.deepEqual(repo.state().aliases.slice(0, 2), ["branch:feat/x", "slice:s-1"]);

    const rule = "round3_non_convergence";
    await repo.refused("review", rule);
    await repo.refused("review", rule, { flags: ["-S", "s-2"] });
    git(repo.work, "branch", "-m", "feat/renamed");
    for (const flags of [["-S", "s-1"], ["-l", file]]) assert.equal((await repo.refused("review", rule, { flags })).receipt.slice_id, "s-1");
    await repo.refused("rereview", rule, { flags: ["-r", first.sid] });
    await repo.refused("review", rule, { flags: ["-B", "feat/x"] });
  });

  test("F-06: -B takes no run out of the scope of the branch that is checked out", async () => {
    const flags = ["-B", "feat/other"];
    const repo = new Repo();
    await repo.tripRound3({ flags });
    assert.equal(repo.state().rounds.length, 3);
    assert.equal(repo.state("branch:feat/other"), undefined);
    const r = await repo.refused("review", "round3_non_convergence", { flags });
    assert.match(r.stderr, /^WARNING: branch feat\/other is not the one checked out: this counts for feat\/x$/m);
    await slicedRepo().refused("review", "tier_routing", { state: "GUARD", flags });
  });

  test("14b: -S comes before the slice file, and a file without an id leaves it empty", async () => {
    const repo = new Repo();
    const named = repo.slice("s-1", "T1-trivial");
    const nameless = repo.slice("s-2", "T1-trivial", { slice_id: undefined });
    for (const [flags, id] of [[["-S", "s-9", "-l", named], "s-9"], [["-l", nameless], ""]]) {
      const r = await repo.review([], { flags });
      assertClear(r);
      assert.equal(r.receipt.slice_id, id);
    }
    const odd = repo.slice("s-3", "T1-trivial", { slice_id: 7 });
    await repo.invalid("review", /slice_id must be a string/, { flags: ["-l", odd] });
  });

  test("15: on a detached HEAD an open breaker makes a run without a known name ambiguous", async () => {
    const repo = new Repo();
    const runs = await repo.tripRound3();
    const cwd = path.join(repo.home, "detached");
    git(repo.work, "worktree", "add", "-q", "--detach", cwd);
    const launched = repo.launches().length;
    for (const role of ["review", "architect"]) {
      const r = await repo.run(role, { reply: null, cwd });
      assert.equal(r.code, 64);
      assert.equal(r.stdout, "");
      assert.match(r.stderr, /^ERROR: ambiguous scope; pass -B <branch>/m);
    }
    assert.equal(repo.launches().length, launched);

    // A branch or a known session tells the scope, and so the architect resolves the right one.
    await repo.refused("review", "round3_non_convergence", { cwd, flags: ["-B", "feat/x"] });
    await repo.refused("rereview", "round3_non_convergence", { cwd, flags: ["-r", runs[0].sid] });
    assertClear(await repo.run("architect", { cwd, flags: ["-B", "feat/x"] }));
    assert.equal(repo.state().breaker, null);
    assertClear(await repo.review([], { cwd }));
  });

  test("16: an override needs a reason, is put on record, and leaves the counters alone", async () => {
    const repo = new Repo();
    await repo.tripRound3();
    assert.equal((await repo.override("")).code, 64);
    await repo.refused("review", "round3_non_convergence");
    assert.equal((await repo.override("accepted by the owner")).code, 0);
    const events = readLines(path.join(repo.git, "collab/telemetry/breaker_events.jsonl"));
    assert.deepEqual([events.at(-1).event, events.at(-1).reason], ["override", "accepted by the owner"]);
    repo.commit();
    assertTripped(await repo.review(blockers(1)), "round3_non_convergence", "implement");
  });

  test("17: synthetic runs count for nothing, but an open breaker stops them as well", async () => {
    const repo = new Repo();
    for (let i = 0; i < 4; i++) {
      repo.commit();
      const r = await repo.review(blockers(3), { env: SYNTHETIC });
      assertClear(r);
      assert.equal(r.cb.synthetic, true);
    }
    assert.ok(!fs.existsSync(path.join(repo.git, "collab")));
    assert.ok(!fs.existsSync(repo.global));
    await repo.tripRound3();
    const r = await repo.refused("review", "round3_non_convergence", { env: SYNTHETIC });
    assert.equal(r.cb.synthetic, true);
  });

  test("18: parallel runs lose nothing", async () => {
    const repo = new Repo();
    const runs = await Promise.all(Array.from({ length: 6 }, () => repo.review(blockers(2))));
    runs.forEach((run) => assertClear(run));
    const { rounds, aliases, seq } = repo.state();
    assert.equal(rounds.length, 1, "one tree is one round");
    const sids = runs.map((run) => run.sid).sort();
    assert.deepEqual(Object.keys(rounds[0].reviews).sort(), sids);
    assert.deepEqual(aliases.filter((a) => a.startsWith("session:")).sort(), sids.map((sid) => `session:${sid}`));
    assert.equal(seq, 6);
    for (const ledger of repo.ledgers()) assert.deepEqual(ledger.map((row) => row.session_id).sort(), sids);
    assert.deepEqual(fs.readdirSync(repo.breakers).filter((n) => n.startsWith(".tmp")), []);
  });

  test("19: state that cannot be read stops every run of its scope", async () => {
    const repo = new Repo();
    assertClear(await repo.review(blockers(1)));
    const [file] = repo.stateFiles();
    fs.writeFileSync(file, "{ not json");
    for (const role of ["review", "implement", "architect"]) await repo.refused(role, "state_corrupt");
    assert.equal(fs.readFileSync(file, "utf8"), "{ not json", "kept for whoever looks into it");
  });

  test("43: wrong_model, tree_modified and scope_violation exit with 76, and synthetic ones with 1", async () => {
    const cases = [
      ["review", "wrong_model", WRONG_MODEL, "cli_integrity", "doctor"],
      ["review", "tree_modified", { ...reviewed([]), edit: { "src/app.py": "x = 9\n" } }, "cli_integrity", "doctor"],
      ["implement", "scope_violation", { ...DONE, edit: { "other.txt": "x\n" } }, "scope_violation", "implement"],
    ];
    await Promise.all(
      cases.map(async ([role, status, reply, rule, action]) => {
        const make = () => {
          const repo = new Repo();
          const slice = path.join(repo.home, "slice.json");
          write(slice, JSON.stringify({ tier: "T2-localized", allowed_paths: ["src"] }));
          return { repo, o: { reply, flags: role === "implement" ? ["-l", slice] : [] } };
        };
        const real = make();
        const r = await real.repo.run(role, real.o);
        assertTripped(r, rule, action, status);
        if (status === "scope_violation") assert.match(r.stderr, /^SCOPE_VIOLATION:[^]*^CIRCUIT_BREAKER_OPEN /m);

        const dry = make();
        const s = await dry.repo.run(role, { ...dry.o, env: SYNTHETIC });
        assertClear(s, 1, status);
        assert.equal(s.cb.synthetic, true);
        assert.ok(!fs.existsSync(path.join(dry.repo.git, "collab")), "nothing is armed or logged");
      }),
    );
  });
});

describe("claude-run.sh: T3/T4 routing guard", parallel, () => {
  test("26: a T3 slice whose production code nobody implemented is not reviewed", async () => {
    const repo = slicedRepo();
    const r = await repo.refused("review", "tier_routing", { state: "GUARD" });
    assert.equal(r.cb.required_action, "implement");
    assert.deepEqual(r.cb.routing, { slice_id: "s-t3", tier: "T3-cross-file", routed: null });
    await repo.refused("rereview", "tier_routing", { state: "GUARD" });
    assert.equal(repo.launches().length, 0);
  });

  test("27: tests and documents need no implement run, but a build manifest does", async () => {
    await Promise.all(
      ["tests/test_app.py", "docs/guide.md"].map(async (file) => {
        const repo = slicedRepo("T3-cross-file", { [file]: "\n" });
        assertClear(await repo.review(blockers(1)));
        assert.equal(repo.launches().length, 1);
      }),
    );
    await slicedRepo("T3-cross-file", { "build.gradle.kts": "\n" }).refused("review", "tier_routing", { state: "GUARD" });
    // A test directory of another name has to be declared, and not only when the review was refused (F-10).
    for (const refusedFirst of [true, false]) {
      const repo = slicedRepo("T4-high-risk", { "tck/run.py": "\n" });
      const refused = async () => {
        const run = await repo.refused("review", "architect_routing", { state: "GUARD" });
        assert.equal(run.cb.required_action, "architect", "a T4 slice waits for its design first");
      };
      if (refusedFirst) await refused();
      repo.slice("s-t3", "T4-high-risk", { test_paths: ["tck"] });
      if (refusedFirst) await refused();
      else assertClear(await repo.review([]));
    }
  });

  test("F-07, F-08: neither -M nor the place of the worktree hides a change", async () => {
    const guard = { state: "GUARD" };
    const repo = slicedRepo();
    repo.commit();
    for (const base of ["HEAD", "HEAD^", "main"]) {
      await repo.refused("review", "tier_routing", { ...guard, flags: ["-M", base] });
    }
    for (const base of ["origin/nope", "--all"]) {
      await repo.invalid("review", /^ERROR: base \S+ has no merge base with HEAD$/m, { flags: ["-M", base] });
    }
    git(repo.work, "branch", "-m", "main", "develop");
    await repo.refused("review", "tier_routing", guard);

    const docs = slicedRepo("T3-cross-file", { "docs/a.md": "a\n" });
    assertClear(await docs.review(blockers(1), { flags: ["-M", "main"] }));

    const inside = slicedRepo();
    const cwd = path.join(inside.git, "collab/wt/x");
    git(inside.work, "checkout", "-q", "main");
    git(inside.work, "worktree", "add", "-q", cwd, "feat/x");
    // What lies there is denied to them, and so they would see nothing of it.
    for (const role of ["review", "rereview"]) {
      const flags = role === "rereview" ? ["-r", "sid-of-another-run"] : [];
      await inside.invalid(role, new RegExp(`^ERROR: ${role} cannot work below \\$GITDIR/collab`, "m"), { cwd, flags });
    }
    assertClear(await inside.run("architect", { cwd }));
  });

  test("28: after an implement run, small edits by others do not bring the guard back", async () => {
    const repo = slicedRepo();
    assertClear(await repo.implement());
    const r1 = await repo.review(blockers(3));
    assertClear(r1);
    assert.deepEqual(r1.cb.routing, { slice_id: "s-t3", tier: "T3-cross-file", routed: "implement" });
    repo.commit({ "src/app.py": "x = 2\n" });
    assertClear(await repo.rereview(r1.sid, blockers(1)));
  });

  test("29: a failed or synthetic implement run routes nothing", async () => {
    await Promise.all([
      (async () => {
        const repo = slicedRepo();
        assertClear(await repo.implement({ reply: API_ERROR }), 1, "api_error");
        await repo.refused("review", "tier_routing", { state: "GUARD" });
      })(),
      (async () => {
        const repo = slicedRepo();
        assertClear(await repo.implement({ env: SYNTHETIC }));
        await repo.refused("review", "tier_routing", { state: "GUARD" });
      })(),
    ]);
  });

  test("30: a small T1 change, a T2 one that was implemented and repositories without a swarm are not guarded, a missing tier and the slice of another branch are", async () => {
    const plain = new Repo();
    plain.commit({ "src/app.py": "x = 1\n" });
    const repos = [slicedRepo("T1-trivial"), slicedRepo("T2-localized"), plain];
    for (const run of await Promise.all(repos.map((repo) => repo.review([])))) assertClear(run);

    const unrouted = await slicedRepo("T2-localized", undefined, { routed: false }).refused("review", "tier_routing", { state: "GUARD" });
    assert.equal(unrouted.cb.required_action, "implement");

    // A slice that does not say how risky it is counts as the riskiest.
    const tierless = await slicedRepo("").refused("review", "architect_routing", { state: "GUARD" });
    assert.equal(tierless.cb.required_action, "architect");

    const elsewhere = slicedRepo();
    elsewhere.slice("s-t3", "T3-cross-file", { branch: "feat/y" });
    const foreign = await elsewhere.refused("review", "slice_missing", { state: "GUARD" });
    assert.deepEqual([foreign.cb.required_action, foreign.cb.routing], ["slice_init", null]);
  });

  test("R3-03: where a swarm works, production code without a slice contract is not reviewed", async () => {
    const make = () => {
      const repo = new Repo();
      repo.commit({ "src/app.py": "x = 1\n" });
      return repo;
    };
    // Neither an empty directory nor the output of this very run makes a swarm.
    const alone = make();
    fs.mkdirSync(path.join(alone.git, "collab"));
    assertClear(await alone.review([], { out: path.join(alone.git, "collab/runs/r-1") }));

    // From then on there is one, and the output of another run shows it as well.
    const other = make();
    fs.mkdirSync(path.join(other.git, "collab/runs/r-0"), { recursive: true });
    for (const repo of [alone, other]) {
      for (const role of ["review", "rereview"]) {
        const run = await repo.refused(role, "slice_missing", { state: "GUARD", out: path.join(repo.git, "collab/runs", `refused-${role}`) });
        assert.equal(run.cb.required_action, "slice_init");
        assert.match(run.cb.reason, /src\/app\.py/);
        assert.match(run.stderr, / slice-init --id <id> /);
      }
      assertClear(await repo.review([], { env: SYNTHETIC }));
      repo.slice("s-1", "T2-localized");
      assertClear(await repo.review([]));
    }

    // Documents need no contract.
    const docs = new Repo();
    docs.commit();
    fs.mkdirSync(path.join(docs.git, "collab/runs/r-0"), { recursive: true });
    assertClear(await docs.review([]));
  });

  test("31: -T guards nothing by itself, gives way to the tier of the slice, and synthetic reviews pass", async () => {
    for (const [flags, tier] of [[["-T", "T4-high-risk"], "T4-high-risk"], [[], "unspecified"]]) {
      const plain = new Repo();
      plain.commit({ "src/app.py": "x = 1\n" });
      const r = await plain.review([], { flags });
      assertClear(r);
      assert.equal(r.receipt.tier, tier);
    }

    const repo = slicedRepo();
    const synthetic = await repo.review([], { flags: ["-T", "T3-cross-file"], env: SYNTHETIC });
    assertClear(synthetic);
    assert.equal(synthetic.cb.synthetic, true);
    assert.doesNotMatch(synthetic.stderr, /WARNING/);

    const silent = await repo.implement();
    assertClear(silent);
    assert.equal(silent.receipt.tier, "T3-cross-file");
    assert.equal(silent.receipt.slice_id, "", "the slice that was matched is in circuit_breaker.routing");
    assert.equal(silent.cb.routing.slice_id, "s-t3");
    assert.doesNotMatch(silent.stderr, /WARNING/);
    const wrong = await repo.review([], { flags: ["-T", "T1-trivial"] });
    assertClear(wrong);
    assert.equal(wrong.receipt.tier, "T3-cross-file");
    assert.match(wrong.stderr, /^WARNING: -T T1-trivial disagrees with matched slice tier T3-cross-file; using T3-cross-file$/m);
    for (const ledger of repo.ledgers()) assert.deepEqual(ledger.map((row) => row.tier), ["T3-cross-file", "T3-cross-file"]);
  });

  test("F-22: an implement run with -l is booked on that slice, beside an unrouted T4 slice that stays held", async () => {
    const repo = slicedRepo("T4-high-risk");
    await repo.refused("review", "architect_routing", { state: "GUARD" });
    const flags = ["-l", repo.slice("s-low", "T1-trivial", { allowed_paths: ["src"] })];
    const run = await repo.implement({ flags });
    assertClear(run);
    assert.deepEqual([run.receipt.slice_id, run.receipt.tier], ["s-low", "T1-trivial"]);
    assert.deepEqual(run.cb.routing, { slice_id: "s-low", tier: "T1-trivial", routed: "implement" });
    assert.equal(repo.state().slices["s-t3"].routed, null);
    for (const ledger of repo.ledgers()) assert.deepEqual(ledger.map((row) => [row.slice_id, row.tier]), [["s-low", "T1-trivial"]]);

    const held = await repo.refused("review", "architect_routing", { state: "GUARD", flags });
    assert.equal(held.cb.routing.slice_id, "s-t3");
    assert.match(held.stderr, /^WARNING: slice s-low is superseded by locked unrouted T4-high-risk slice s-t3 on this branch$/m);
  });

  test("32: architect runs are not guarded", async () => {
    const repo = slicedRepo();
    assertClear(await repo.run("architect"));
    await repo.refused("review", "tier_routing", { state: "GUARD" });
  });

  test("33: an override waives one thing at a time", async () => {
    const repo = slicedRepo();
    await repo.refused("review", "tier_routing", { state: "GUARD" });
    assert.equal((await repo.override()).code, 0);
    assertClear(await repo.review(blockers(1)));
    assert.equal(repo.state().slices["s-t3"].routed, "waived");
    const again = await repo.override();
    assert.equal(again.code, 1);
    assert.match(again.stderr, /nothing to override/);

    // An open breaker comes first; the slice stays unrouted.
    const both = slicedRepo();
    await both.refused("review", "tier_routing", { state: "GUARD" });
    assert.equal((await both.cb(["arm", "--scope", "branch:feat/x", "--action", "implement", "--reason", "stop"])).code, 0);
    await both.refused("review", "manual");
    assert.equal((await both.override()).code, 0);
    await both.refused("review", "tier_routing", { state: "GUARD" });
  });

  test("34: a new design has to be implemented again, but only when a breaker had asked for it", async () => {
    const repo = slicedRepo();
    assertClear(await repo.implement());
    assertClear(await repo.run("architect"));
    assertTripped(await repo.review(blockers(1), { verdict: "escalate_architecture" }), "escalate_architecture", "architect");
    assertClear(await repo.run("architect"));
    await repo.refused("review", "tier_routing", { state: "GUARD" });
    assertClear(await repo.implement());
    assertClear(await repo.review([]));
  });

  test("35: an implement run from before the first touch counts", async () => {
    const repo = slicedRepo();
    const row = { role: "implement", status: "ok", slice_id: "", branch: "feat/x" };
    write(path.join(repo.git, "collab/telemetry/runs.jsonl"), `${JSON.stringify(row)}\n`);
    assertClear(await repo.review(blockers(1)));
    assert.equal(repo.state().slices["s-t3"].routed, "implement");
  });
});

describe("claude-run.sh: what claude may not read, and who may read what a run leaves", parallel, () => {
  test("credential stores, the state of the runner and AHOO_SWARM_DENY_READ are denied in every role", async () => {
    const repo = new Repo();
    const { HOME } = repo.env;
    const dir = path.join(repo.home, "extra-dir");
    // Empty segments, trailing slashes, a path named twice, the root, a relative path, and a glob that has to stay one.
    const env = { AHOO_SWARM_DENY_READ: `:~/extra/secret.env::${dir}///:/://:rel/secret.txt:${dir}:*.md:` };
    const denied = [...CREDENTIAL_STORES.map((store) => path.join(HOME, store)), path.join(HOME, "extra/secret.env"), dir];
    denied.push(path.join(repo.work, "rel/secret.txt"), path.join(repo.work, "*.md"));
    repo.edit({ ".git/info/exclude": "*.md\n", "a.md": "", "b.md": "" });
    // What other runs left is denied to a reviewer only (R13-04).
    const collab = path.join(repo.git, "collab");

    const blindExtra = [defaultLedgers(HOME), ...claudeStores(path.join(HOME, ".claude"))];
    for (const [role, readOnly] of [["review", true], ["implement", false]]) {
      const run = await repo.run(role, { env });
      assertClear(run);
      assert.equal(run.stderr, skipped("/", "//"));
      assert.deepEqual(deniedReads(run), expandMac(readOnly ? [...denied, collab, repo.global, ...blindExtra, run.out] : denied), role);
      const args = repo.launches().at(-1);
      assert.equal(args[args.indexOf("--settings") + 1], path.join(run.out, "settings.json"));
      assert.equal(args.includes("--safe-mode"), readOnly);

      // Nothing that was there before got lost.
      const settings = readJson(path.join(run.out, "settings.json"));
      assert.deepEqual(Object.keys(settings).sort(), ["env", "permissions", "sandbox"]);
      assert.deepEqual(settings.env, { CLAUDE_CODE_EFFORT_LEVEL: "xhigh" });
      const { filesystem, ...sandbox } = settings.sandbox;
      assert.deepEqual(sandbox, { enabled: true, failIfUnavailable: true, autoAllowBashIfSandboxed: true, allowUnsandboxedCommands: false });
      assert.deepEqual(Object.keys(filesystem).sort(), ["allowWrite", "denyRead", "denyWrite"]);
      assert.equal(filesystem.allowWrite.length, 1);
      assert.match(filesystem.allowWrite[0], /\/claude-run\.[^/]+$/);
      assert.deepEqual(filesystem.denyWrite.slice(1), readOnly ? [repo.git, repo.work] : [repo.git]);
    }
    const usual = await repo.review([]);
    assert.equal(usual.stderr, "");
    assert.deepEqual(deniedReads(usual), expandMac([...denied.slice(0, CREDENTIAL_STORES.length), collab, repo.global, ...blindExtra, usual.out]), "without the variable");
  });

  test("symbolic links are denied with what they lead to, and what leads to the root is skipped", async () => {
    const place = new Place();
    const at = (...names) => path.join(place.home, ...names);
    write(at("real-home/.ssh/id"), "");
    write(at("dotfiles/npmrc"), "");
    fs.symlinkSync("real-home", at("home"));
    fs.symlinkSync("../dotfiles/npmrc", at("real-home/.npmrc"));
    fs.symlinkSync("/", at("root"));
    fs.symlinkSync("loop", at("loop"));

    const extra = [at("home/not/yet.env"), `${place.home}/./home/../dotfiles`, at("root"), "/..", at("loop")];
    const run = await place.run("review", { env: { HOME: `${at("home")}/`, AHOO_SWARM_DENY_READ: extra.join(":") } });
    assert.equal(run.code, 0, run.stderr);
    assert.equal(run.stderr, skipped(at("root"), "/.."));
    const denied = CREDENTIAL_STORES.flatMap((store) => [at("home", store), store === ".npmrc" ? at("dotfiles/npmrc") : at("real-home", store)]);
    const ledgers = [place.global, defaultLedgers(at("home")), defaultLedgers(at("real-home"))];
    const claudeDenied = CLAUDE_SESSION_STORES.flatMap((store) => [at("home/.claude", store), at("real-home/.claude", store)]);
    assert.deepEqual(deniedReads(run), expandMac([...denied, at("home/not/yet.env"), at("real-home/not/yet.env"), at("dotfiles"), at("loop"), ...ledgers, ...claudeDenied, run.out]));
  });

  /** A place with a home, and a way to put symbolic links there; `fs.symlinkSync` wants the directory to exist. */
  function placeWithLinks() {
    const place = new Place();
    const at = (...names) => path.join(place.home, ...names);
    const link = (target, name) => {
      fs.mkdirSync(path.dirname(at(name)), { recursive: true });
      fs.symlinkSync(target, at(name));
    };
    const stores = CREDENTIAL_STORES.map((store) => at("home", store));
    const blindClaude = [defaultLedgers(at("home")), ...claudeStores(at("home/.claude"))];
    return { place, at, link, stores, blindClaude, env: { HOME: at("home") } };
  }

  test("what a link in a denied directory leads to is denied, too, unless that is the root", async () => {
    const { place, at, link, stores, blindClaude, env } = placeWithLinks();
    write(at("home/.ssh/id_real"), "");
    link("id_real", "home/.ssh/id"); // stays inside
    link(at("home/.ssh/id_real"), "home/.ssh/same");
    link("loop", "home/.ssh/loop");
    write(at("keys/work/id"), "");
    write(at("elsewhere/id"), "");
    link("../elsewhere", "keys/more"); // in a directory that a link leads to: not looked into
    link("../../keys", "home/.ssh/keys");
    link(at("dotfiles/aws/credentials"), "home/.aws/credentials"); // need not exist yet
    link("/", "home/.gnupg/root");
    write(at("etc/k3s.yaml"), "");
    link("../../etc/k3s.yaml", "home/.kube/config");
    write(at("dotfiles/gh/hosts.yml"), "");
    link("dotfiles/gh/hosts.yml", "hop");
    link("../../../hop", "home/.config/gh/hosts.yml"); // by way of another link

    const run = await place.run("review", { env });
    assert.equal(run.code, 0, run.stderr);
    assert.equal(run.stderr, skipped(at("home/.gnupg/root")));
    const targets = [at("keys"), at("dotfiles/aws/credentials"), at("etc/k3s.yaml"), at("hop"), at("dotfiles/gh/hosts.yml")];
    assert.deepEqual(deniedReads(run), expandMac([...stores, ...targets, place.global, ...blindClaude, run.out]));
  });

  test("the home may be a link itself, and its links are followed from where they really are", async () => {
    const { place, at, link } = placeWithLinks();
    write(at("disk/home/.aws/config"), "");
    link("disk/home", "home");
    link("../../secrets/aws", "disk/home/.aws/credentials");
    link(at("home/.aws/config"), "disk/home/.aws/same"); // denied under this name already
    const run = await place.run("review", { env: { HOME: at("home") } });
    assert.equal(run.code, 0, run.stderr);
    assert.equal(run.stderr, "");
    const stores = CREDENTIAL_STORES.flatMap((store) => [at("home", store), at("disk/home", store)]);
    const ledgers = [place.global, defaultLedgers(at("home")), defaultLedgers(at("disk/home"))];
    const claudeDenied = CLAUDE_SESSION_STORES.flatMap((store) => [at("home/.claude", store), at("disk/home/.claude", store)]);
    assert.deepEqual(deniedReads(run), expandMac([...stores, at("disk/secrets/aws"), ...ledgers, ...claudeDenied, run.out]));
  });

  test("the search for links has bounds, and gets by what it cannot read", async () => {
    const { place, at, link, stores, blindClaude, env } = placeWithLinks();
    link(at("out/3"), "home/.aws/1/2/link");
    link(at("out/4"), "home/.aws/1/2/3/link");
    // Many files further down hide nothing that is above them.
    for (let n = 0; n < 1005; n++) write(at(`home/.kube/clusters/${n}`), "");
    link(at("out/kube"), "home/.kube/zz");
    // The links of a virtual environment lead to the python3 that claude needs.
    write(at("home/.config/gcloud/virtenv/pyvenv.cfg"), "");
    link(at("out/python3"), "home/.config/gcloud/virtenv/bin/python3");
    link(at("out/gcloud"), "home/.config/gcloud/credentials.db");
    fs.mkdirSync(at("home/.azure/locked"), { recursive: true });
    fs.chmodSync(at("home/.azure/locked"), 0);

    const run = await place.run("review", { env });
    fs.chmodSync(at("home/.azure/locked"), 0o755);
    assert.equal(run.code, 0, run.stderr);
    assert.equal(run.stderr, `WARNING: denyRead symlink scan truncated at 1000 entries in ${at("home/.kube")}\n`);
    assert.deepEqual(deniedReads(run), expandMac([...stores, at("out/3"), at("out/kube"), at("out/gcloud"), place.global, ...blindClaude, run.out]));
  });

  test("the link scan sorts entries before capping, and skips /dev and worktree or scratch targets", async () => {
    const { place, at, link, stores, blindClaude, env } = placeWithLinks();
    fs.mkdirSync(at("tmp"));
    // 1010 files named f0000..f1009 plus a_link (sorts before the cap) and z_link (past the 1000-entry cap).
    for (let n = 0; n < 1010; n++) write(at(`home/.aws/f${String(n).padStart(4, "0")}`), "");
    link(at("out/early"), "home/.aws/a_link");
    link(at("out/late"), "home/.aws/z_link");
    // Symlinks inside ~/.kube pointing to /dev/null, $CWD, an ancestor of $CWD, and an ancestor of $SCRATCH.
    link("/dev/null", "home/.kube/devnull");
    link(place.work, "home/.kube/to_cwd");
    link(place.home, "home/.kube/to_cwd_parent");
    link(at("tmp"), "home/.kube/to_scratch_parent");
    link(at("out/kube-real"), "home/.kube/real_secret");

    const run = await place.run("review", {
      env: {
        ...env,
        TMPDIR: at("tmp"),
        KUBECONFIG: `/dev/null:${at("kube/real.yaml")}:/dev/zero`,
        AWS_CONFIG_FILE: "/dev/null",
        AWS_SHARED_CREDENTIALS_FILE: "/dev/null",
      },
    });
    assert.equal(run.code, 0, run.stderr);
    const denied = deniedReads(run);
    assert.deepEqual(denied, expandMac([...stores, at("kube/real.yaml"), at("out/early"), at("out/kube-real"), place.global, ...blindClaude, run.out]));
    for (const forbidden of ["/dev/null", "/dev/zero", place.work, place.home, at("tmp"), at("out/late")]) {
      assert.ok(!denied.includes(forbidden), `must not deny ${forbidden}`);
    }
    const { permissions } = readJson(path.join(run.out, "settings.json"));
    assert.ok(!permissions.deny.some((rule) => rule.includes("/dev/null") || rule.includes("/dev/zero")));
    assert.match(run.stderr, new RegExp(`^WARNING: denyRead symlink scan truncated at 1000 entries in ${at("home/.aws").replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}$`, "m"));
    assert.match(run.stderr, new RegExp(`^WARNING: skipping denyRead symlink target covering worktree or scratch: .*to_cwd -> `, "m"));
    assert.match(run.stderr, new RegExp(`^WARNING: skipping denyRead symlink target covering worktree or scratch: .*to_cwd_parent -> `, "m"));
    assert.match(run.stderr, new RegExp(`^WARNING: skipping denyRead symlink target covering worktree or scratch: .*to_scratch_parent -> `, "m"));
  });

  const truncated = (...roots) => roots.map((root) => `WARNING: denyRead symlink scan truncated at 1000 entries in ${root}\n`).join("");

  test("the link scan looks into caches, logs and modules as well, after everything else", async () => {
    const { place, at, link, stores, blindClaude, env } = placeWithLinks();
    link(at("out/sso"), "home/.aws/sso/cache/token.json");
    link(at("out/cli"), "home/.aws/cli/cache/creds.json");
    link(at("out/oidc"), "home/.kube/cache/oidc-login/tok");
    link(at("out/deeper"), "home/.kube/cache/oidc-login/3/tok"); // on the fourth level
    const bulk = ["__pycache__", "cache", "http-cache", "logs", "node_modules"];
    for (const dir of bulk) link(at("out", dir), `home/.config/gcloud/${dir}/link`);
    link(at("out/z"), "home/.config/gcloud/z/1/link");

    const run = await place.run("review", { env });
    assert.equal(run.code, 0, run.stderr);
    assert.equal(run.stderr, "");
    const targets = ["cli", "sso", "oidc", "z", ...bulk].map((name) => at("out", name));
    assert.deepEqual(deniedReads(run), expandMac([...stores, ...targets, place.global, ...blindClaude, run.out]));
  });

  test("a full cache or log directory hides no link elsewhere, and its unread rest is reported", async () => {
    const { place, at, link, stores, blindClaude, env } = placeWithLinks();
    const full = { ".aws": "cache", ".kube": "http-cache", ".config/gcloud": "logs" };
    for (const [store, dir] of Object.entries(full)) {
      for (let n = 0; n < 1005; n++) write(at("home", store, dir, `f${String(n).padStart(4, "0")}`), "");
      link(at("out", store, "read"), `home/${store}/${dir}/a_link`);
      link(at("out", store, "unread"), `home/${store}/${dir}/z_link`);
      link(at("out", store, "top"), `home/${store}/z_creds`);
      link(at("out", store, "below"), `home/${store}/z_dir/creds`);
    }

    const run = await place.run("review", { env });
    assert.equal(run.code, 0, run.stderr);
    assert.equal(run.stderr, truncated(...Object.keys(full).map((store) => at("home", store))));
    const targets = Object.keys(full).flatMap((store) => ["top", "below", "read"].map((name) => at("out", store, name)));
    assert.deepEqual(deniedReads(run), expandMac([...stores, ...targets, place.global, ...blindClaude, run.out]));
  });

  test("the link scan warns only when something is left unread after 1000 entries", async () => {
    const { place, at, link, stores, blindClaude, env } = placeWithLinks();
    const scan = async (expected, what) => {
      const run = await place.run("review", { env });
      assert.equal(run.code, 0, run.stderr);
      assert.equal(run.stderr, expected, what);
      assert.deepEqual(deniedReads(run), expandMac([...stores, at("out/last"), place.global, ...blindClaude, run.out]), what);
    };
    // 997 files, a link, and two directories that are still queued when nothing is left of the budget.
    for (let n = 0; n < 997; n++) write(at(`home/.aws/f${String(n).padStart(4, "0")}`), "");
    link(at("out/last"), "home/.aws/z_link");
    fs.mkdirSync(at("home/.aws/a_dir"));
    fs.mkdirSync(at("home/.aws/cache"));
    await scan("", "1000 entries, and both directories are empty");
    for (const dir of ["a_dir", "cache"]) {
      link(at("out/unread"), `home/.aws/${dir}/link`);
      await scan(truncated(at("home/.aws")), `the entry 1001 is in ${dir}`);
      fs.rmSync(at(`home/.aws/${dir}/link`));
    }
    link(at("out/unread"), "home/.aws/zz_link");
    await scan(truncated(at("home/.aws")), "the entry 1001 is beside the others");
  });

  test("the link scan preserves BFS order with a 1000-entry bound when subdir a/ exceeds 1000 entries", async () => {
    const { place, at, link, stores, blindClaude, env } = placeWithLinks();
    for (let n = 0; n < 1005; n++) write(at(`home/.aws/a/f${String(n).padStart(4, "0")}`), "");
    write(at("external/creds"), "secret\n");
    link(at("external/creds"), "home/.aws/z_creds");

    const run = await place.run("review", { env });
    assert.equal(run.code, 0, run.stderr);
    assert.equal(run.stderr, `WARNING: denyRead symlink scan truncated at 1000 entries in ${at("home/.aws")}\n`);
    assert.deepEqual(deniedReads(run), expandMac([...stores, at("external/creds"), place.global, ...blindClaude, run.out]));
  });

  test("the link scan still records symlinks named cache or logs pointing outside", async () => {
    const { place, at, link, stores, blindClaude, env } = placeWithLinks();
    fs.mkdirSync(at("external/secret_dir"), { recursive: true });
    fs.mkdirSync(at("external/secret_logs"), { recursive: true });
    link(at("external/secret_dir"), "home/.kube/cache");
    link(at("external/secret_logs"), "home/.config/gcloud/logs");

    const run = await place.run("review", { env });
    assert.equal(run.code, 0, run.stderr);
    assert.equal(run.stderr, "");
    assert.deepEqual(deniedReads(run), expandMac([...stores, at("external/secret_dir"), at("external/secret_logs"), place.global, ...blindClaude, run.out]));
  });

  test("the state of the runner is denied under both names when TMPDIR is a link", async () => {
    const { place, at, link, stores, blindClaude, env } = placeWithLinks();
    fs.mkdirSync(at("real-tmp"));
    link("real-tmp", "tmp");
    // The runner is started in TMP, where the second one is a relative path.
    for (const TMPDIR of [at("tmp"), path.relative(TMP, at("tmp"))]) {
      const run = await place.run("review", { env: { ...env, TMPDIR } });
      assert.equal(run.code, 0, run.stderr);
      assert.equal(run.stderr, "");
      const { sandbox, permissions } = readJson(path.join(run.out, "settings.json"));
      const { denyRead, denyWrite } = sandbox.filesystem;
      const name = path.basename(denyRead[0]);
      assert.match(name, /^claude-runner-state\./);
      const stateEntries = denyRead.filter((p) => path.basename(p) === name);
      assert.deepEqual(stateEntries, expandMac([at("real-tmp", name), at("tmp", name)]));
      assert.equal(denyWrite[0], at("real-tmp", name));
      for (const dir of ["real-tmp", "tmp"]) for (const rule of denyRules(at(dir, name))) assert.ok(permissions.deny.includes(rule), rule);
      assert.deepEqual(deniedReads(run), expandMac([...stores, place.global, ...blindClaude, run.out]));
      assert.deepEqual(fs.readdirSync(at("real-tmp")).filter((n) => n.startsWith("claude-")), [], "left behind");
    }
  });

  test("credential stores that a variable has moved are denied where they are, also without HOME", async () => {
    const { place, at, link, stores, blindClaude, env } = placeWithLinks();
    const moved = {
      GRADLE_USER_HOME: at("gradle"),
      KUBECONFIG: `:${at("kube/a")}::rel/kube.yaml:~/kube.yaml:`,
      AWS_SHARED_CREDENTIALS_FILE: at("aws/credentials"),
      AWS_CONFIG_FILE: "~/aws.conf",
      DOCKER_CONFIG: at("docker"),
      GH_CONFIG_DIR: at("gh"),
    };
    assert.deepEqual(Object.keys(moved), RELOCATED);
    link("../dotfiles/hosts.yml", "gh/hosts.yml");
    const fixed = [at("aws/credentials"), at("docker/config.json"), at("gh"), at("dotfiles/hosts.yml")];
    const kube = [at("kube/a"), path.join(place.work, "rel/kube.yaml")];

    const usual = await place.run("review", { env: { ...env, ...moved } });
    assert.equal(usual.code, 0, usual.stderr);
    assert.equal(usual.stderr, "");
    assert.deepEqual(deniedReads(usual), expandMac([
      ...stores, at("gradle/gradle.properties"), ...kube, at("home/kube.yaml"), fixed[0], at("home/aws.conf"), ...fixed.slice(1), place.global, ...blindClaude, usual.out,
    ]));

    const homeless = await place.run("review", { env: { HOME: "", ...moved } });
    assert.equal(homeless.code, 0, homeless.stderr);
    assert.equal(homeless.stderr, NO_HOME);
    assert.deepEqual(deniedReads(homeless), expandMac([at("gradle/gradle.properties"), ...kube, ...fixed, place.global, homeless.out]));

    const empty = await place.run("review", { env: { ...env, ...Object.fromEntries(RELOCATED.map((name) => [name, ""])) } });
    assert.equal(empty.stderr, "");
    assert.deepEqual(deniedReads(empty), expandMac([...stores, place.global, ...blindClaude, empty.out]));
  });

  test("W4-4: AHOO_SWARM_STATE_DIR set to nothing turns the global ledger off, and that below HOME stays out of reach", async () => {
    const repo = slicedRepo("T2-localized");
    const HOME = path.join(repo.home, "home");
    const ledger = path.join(defaultLedgers(HOME), "runs.jsonl");
    const env = { HOME, AHOO_SWARM_STATE_DIR: "" };
    const stores = CREDENTIAL_STORES.map((store) => path.join(HOME, store));
    const blind = [path.join(repo.git, "collab"), defaultLedgers(HOME), ...claudeStores(path.join(HOME, ".claude"))];

    const review = await repo.review([], { env });
    const runs = [review, await repo.rereview(review.sid, [], { env })];
    for (const run of runs) {
      assertClear(run);
      assert.equal(run.stderr, "");
      assert.deepEqual(deniedReads(run), expandMac([...stores, ...blind, run.out]), run.receipt.role);
    }
    const builder = await repo.run("architect", { env });
    assertClear(builder);
    assert.deepEqual(deniedReads(builder), expandMac(stores));

    const written = [...runs, builder].map((run) => run.sid);
    const [local, global] = repo.ledgers();
    assert.deepEqual(local.map((row) => row.session_id).filter(Boolean), written);
    assert.deepEqual(global, []);
    assert.ok(!fs.existsSync(ledger));

    // Nor does a repository among temporary files write to the one below HOME when nobody has said anything.
    const usual = await repo.run("architect", { env: { HOME, AHOO_SWARM_STATE_DIR: undefined } });
    assertClear(usual);
    assert.ok(!fs.existsSync(ledger));
  });

  test("only the owner may read what a run leaves, and claude writes the repository as ever", async () => {
    const repo = new Repo();
    const logs = ["settings.json", "raw.json", "stderr.log", "receipt.json", "session_id"];
    write(path.join(repo.home, "usual"), "");

    // An output directory may hold files that everybody can read, as long as they are not what a run has to say.
    const next = path.join(repo.home, "runs/1");
    for (const name of ["stderr.log", "session_id"]) write(path.join(next, name), "old\n", { mode: 0o644 });
    const built = await repo.implement({ reply: { ...DONE, edit: { "src/new.py": "y = 1\n" } } });
    assertClear(built);
    assert.equal(built.out, next);
    assert.equal(mode(path.join(repo.work, "src/new.py")), mode(path.join(repo.home, "usual")));

    // Without `raw` the stub prints what is no JSON, and the runner replaces it.
    const failed = await repo.review(null, { reply: {} });
    assertClear(failed, 1, "no_result");
    const tripped = await repo.review(null, { reply: WRONG_MODEL });
    assertTripped(tripped, "cli_integrity", "doctor", "wrong_model");
    for (const run of [built, failed, tripped]) {
      for (const name of logs) assert.equal(mode(path.join(run.out, name)), "600", `${run.receipt.status}: ${name}`);
    }

    // refused() sees to it that the receipt is all there is.
    assert.equal(mode((await repo.refused("review", "cli_integrity")).file), "600");

    const plain = new Place();
    const outside = await plain.review([]);
    for (const name of logs) assert.equal(mode(path.join(outside.out, name)), "600", name);
  });
});

/** What `binding` says of the checkout of a repository, against its main branch. */
const bindingOf = async (repo) => JSON.parse((await repo.cb(["binding", "--base", "main"])).stdout);

/** Those fields of a receipt that `expected` has. */
const assertFields = (receipt, expected) => assert.deepEqual(Object.fromEntries(Object.keys(expected).map((k) => [k, receipt[k]])), expected);

describe("claude-run.sh: receipts and sessions", parallel, () => {
  test("R1-10: a receipt of version 2 says what was reviewed, by whom, and what was left open", async () => {
    const repo = slicedRepo("T2-localized");
    const reply = reviewed([
      finding("B1", "src/app.py"), minor("N1", "src/app.py"), finding("N2", "src/app.py", { severity: "minor", status: "withdrawn" }),
    ]);
    reply.raw.structured_output.not_checked = [
      { surface: "docs", material: false, reason: "not part of this change" },
      { surface: "migration", material: true, reason: "there is no database here" },
      "what does not say that it is immaterial counts as material",
    ];
    const r1 = await repo.review(null, { reply });
    assertClear(r1);
    const bound = await bindingOf(repo);
    assert.match(bound.patch_id, /^[0-9a-f]{40}$/);
    const [head_sha, tree, base_sha] = ["HEAD", "HEAD^{tree}", "main"].map((ref) => git(repo.work, "rev-parse", ref));
    const schema_sha256 = crypto.createHash("sha256").update(fs.readFileSync(SCHEMA)).digest("hex");
    const fresh = { receipt_version: 2, independence: "fresh", session_origin_role: "review", cli_exit_code: 0, schema_sha256 };
    assertFields(r1.receipt, { ...fresh, head_sha, tree, base_sha, patch_id: bound.patch_id });
    assertFields(r1.receipt, { open_blocking: 1, open_minor: 1, findings_total: 3, not_checked_count: 3, not_checked_material: 2 });
    assert.equal(r1.cb.ledger_open, 1);

    repo.commit({ "src/app.py": "x = 2\n" });
    const answer = { status: "fixed", disposition_rationale: "the loop stops at the last element by now" };
    const r2 = await repo.rereview(r1.sid, [finding("B1", "src/app.py", answer)]);
    assertClear(r2);
    assertFields(r2.receipt, { ...fresh, independence: "resumed", ...(await bindingOf(repo)) });
    assertFields(r2.receipt, { open_blocking: 0, open_minor: 0, not_checked_count: 0, not_checked_material: 0 });
    assert.equal(r2.cb.ledger_open, 0);

    // Without a schema nobody has said how much was found or left out.
    repo.commit();
    const loose = await repo.run("review");
    assertClear(loose);
    assertFields(loose.receipt, { schema_sha256: null, open_minor: null, not_checked_count: null, not_checked_material: null });

    const outside = await new Place().review([]);
    assert.equal(outside.code, 0, outside.stderr);
    assertFields(outside.receipt, { ...fresh, head_sha: null, base_sha: null, tree: "non-git", patch_id: "non-git" });
  });

  test("R1-10: a CLI that exits with an error is never ok, whatever it has printed", async () => {
    const repo = slicedRepo("T2-localized");
    const failing = (reply) => repo.review(null, { reply: { ...reply, exitCode: 3 } });

    const failed = await failing(reviewed([]));
    assertClear(failed, 1, "cli_error");
    assertFields(failed.receipt, { status: "cli_error", cli_exit_code: 3, verdict: "approved" });
    assert.deepEqual(repo.state().rounds, [], "it approves nothing");
    // A status that says more stays.
    const refused = await failing(API_ERROR);
    assertClear(refused, 1, "api_error");
    assert.equal(refused.receipt.cli_exit_code, 3);
    const built = await repo.implement({ reply: { ...DONE, exitCode: 3 } });
    assertClear(built, 1, "cli_error");
    // And nothing outweighs that a read-only run has written.
    const modified = await failing({ ...reviewed([]), edit: { "src/app.py": "x = 9\n" } });
    assertTripped(modified, "cli_integrity", "doctor", "tree_modified");
    assert.equal(modified.receipt.cli_exit_code, 3);
  });

  test("R1-11: a session goes on in the role that it began with, and in no other", async () => {
    const repo = new Repo();
    const resume = (sid) => ({ flags: ["-r", sid] });
    const sids = {};
    const begin = async (role, run) => {
      assertClear(run);
      assertFields(run.receipt, { independence: "fresh", session_origin_role: role });
      sids[role] = run.sid;
    };
    // An implement run is refused while nobody has verified the last one, which is not what this is about.
    const verify = async () => assert.equal((await repo.gate("true")).code, 0);
    await begin("review", await repo.review([]));
    await begin("implement", await repo.implement());
    await verify();
    await begin("architect", await repo.run("architect"));

    await repo.invalid("review", /^ERROR: review always starts a fresh session; -r is not allowed$/m, resume(sids.review));
    await repo.invalid("rereview", /^ERROR: rereview requires -r SESSION$/m);
    const others = { rereview: ["implement", "architect"], implement: ["review", "architect"], architect: ["review", "implement"] };
    for (const [role, origins] of Object.entries(others)) {
      for (const origin of origins) {
        const message = new RegExp(`^ERROR: session ${sids[origin]} began as ${origin} and cannot go on as ${role}$`, "m");
        await repo.invalid(role, message, resume(sids[origin]));
      }
    }

    // A session that nobody knows is no reviewer, unless the run is synthetic and counts for nothing.
    await repo.invalid("rereview", /^ERROR: nothing shows that session sid-nobody began as a review$/m, resume("sid-nobody"));
    const dry = await repo.run("rereview", { ...resume("sid-nobody"), env: SYNTHETIC });
    assertClear(dry);
    assertFields(dry.receipt, { independence: "resumed", session_origin_role: "unknown" });
    for (const role of ["architect", "implement"]) {
      const run = await repo.run(role, resume(`sid-${role}`));
      assertClear(run);
      assert.match(run.stderr, new RegExp(`^WARNING: the origin of session sid-${role} is unknown$`, "m"));
      assertFields(run.receipt, { independence: "resumed", session_origin_role: "unknown" });
    }
    await verify();

    for (const role of ["architect", "implement"]) {
      const run = await repo.run(role, resume(sids[role]));
      assertClear(run);
      assert.equal(run.stderr, "");
      assertFields(run.receipt, { independence: "resumed", session_origin_role: role });
    }
    const again = await repo.rereview(sids.review, []);
    assertClear(again);
    assertFields(again.receipt, { independence: "resumed", session_origin_role: "review" });
  });

  test("R1-11: outside of a repository the global ledger knows how a session began", async () => {
    const plain = new Place();
    const first = await plain.review([]);
    const again = await plain.rereview(first.sid, []);
    assert.equal(again.code, 0, again.stderr);
    assertFields(again.receipt, { independence: "resumed", session_origin_role: "review" });
    await plain.invalid("implement", / began as review and cannot go on as implement$/m, { flags: ["-r", first.sid] });
    await plain.invalid("rereview", /^ERROR: nothing shows that session sid-nobody began as a review$/m, { flags: ["-r", "sid-nobody"] });
  });

  test("R1-12, W4-1: every role runs one model with one effort up to its own limit, and no option names another", async () => {
    const repo = new Repo();
    for (const role of ["architect", "review", "rereview", "implement"]) {
      const session = role === "rereview" ? ["-r", "sid-of-another-run"] : [];
      // What the role has anyway is no better: there is no such option.
      for (const option of [["-m", "claude-opus-5-6"], ["-m", "claude-sonnet-4-6"], ["-e", "xhigh"], ["-e", "max"], ["-t", "45m"], ["-t", "2s"]]) {
        for (const env of [{}, SYNTHETIC]) {
          const run = await repo.invalid(role, /^Usage: claude-run\.sh ROLE /m, { flags: [...session, ...option], env });
          assert.ok(!fs.existsSync(run.out), `${role} ${option.join(" ")}`);
        }
      }
    }
    assert.deepEqual(repo.launches(), []);

    const run = await repo.review([]);
    assertClear(run);
    const [args] = repo.launches();
    assert.deepEqual(["--model", "--effort"].map((name) => args[args.indexOf(name) + 1]), ["claude-opus-5-6", "xhigh"]);
    assertFields(run.receipt, { model: "claude-opus-5-6", effort: "xhigh" });
  });

  test("W4-1: the limit of a role gives way to that of a test, and only in a synthetic run", async () => {
    const repo = new Repo();
    const refused = async (message, env) => {
      const run = await repo.invalid("review", message, { env });
      assert.ok(!fs.existsSync(run.out));
    };
    for (const env of [{}, { AHOO_SWARM_NO_TELEMETRY: "0" }, { AHOO_SWARM_NO_TELEMETRY: "" }]) {
      await refused(/^ERROR: AHOO_SWARM_TEST_LIMIT requires AHOO_SWARM_NO_TELEMETRY=1$/m, { ...env, AHOO_SWARM_TEST_LIMIT: "5m" });
    }
    for (const limit of ["5x", "0s"]) {
      await refused(/^ERROR: --limit wants a positive duration/m, { ...SYNTHETIC, AHOO_SWARM_TEST_LIMIT: limit });
    }
    assertClear(await repo.review([], { env: { ...SYNTHETIC, AHOO_SWARM_TEST_LIMIT: "5m" } }));
  });

  test("A2: -T takes the four tiers and nothing else, and without it nobody has named one", async () => {
    const repo = new Repo();
    for (const tier of ["T1", "bogus", "unspecified", "", "t1-trivial", "T1-trivial ", "T1-trivial|T2-localized"]) {
      const run = await repo.invalid("architect", /^ERROR: -T TIER must be T1-trivial, T2-localized, T3-cross-file or T4-high-risk, not '/m, { flags: ["-T", tier] });
      assert.ok(!fs.existsSync(run.out), tier);
    }
    assert.deepEqual(repo.launches(), []);
    for (const tier of ["T1-trivial", "T2-localized", "T3-cross-file", "T4-high-risk"]) {
      const run = await repo.run("architect", { flags: ["-T", tier] });
      assertClear(run);
      assert.equal(run.receipt.tier, tier);
    }
    const unnamed = await repo.run("architect");
    assertClear(unnamed);
    assert.equal(unnamed.receipt.tier, "unspecified");
  });

  test("F-05: a word that is no option is refused, and so is what stands behind it", async () => {
    const repo = new Repo();
    const bad = path.join(repo.home, "bad.json");
    write(bad, "{bad");
    for (const flags of [["stray"], ["stray", "-l", bad], ["--", "stray"], [""]]) {
      const run = await repo.invalid("review", /^Usage: claude-run\.sh ROLE /m, { flags });
      assert.ok(!fs.existsSync(run.out), JSON.stringify(flags));
    }
    assertClear(await repo.review([], { flags: ["--"] }));
  });
});

describe("review-tree.sh, and claude-run.sh in what it makes", parallel, () => {
  const NOTES = ["collab-gitdir", "collab-worktree", "collab-branch", "collab-base"];
  const stores = CREDENTIAL_STORES.map((store) => path.join(ENV.HOME, store));
  const blindClaude = [defaultLedgers(ENV.HOME), ...claudeStores(path.join(ENV.HOME, ".claude"))];
  const denyWrite = (run) => readJson(path.join(run.out, "settings.json")).sandbox.filesystem.denyWrite.slice(1);

  /** A repository whose production code has changed, and a function that names what is beside it. */
  function authored(files = { "src/app.py": "x = 1\n" }) {
    const repo = new Repo();
    repo.commit(files);
    return { repo, at: (...names) => path.join(repo.home, ...names) };
  }

  /** Everything below the home of a repository, its git directory included. */
  const listing = (repo) => fs.readdirSync(repo.home, { recursive: true }).sort();

  /** A review tree that was made: a repository of its own, with nothing in it but the commit under review. */
  async function made(repo, target, o) {
    const r = await repo.reviewTree(target, o);
    assert.equal(r.code, 0, r.stderr);
    assert.equal(r.stdout, `${git(target, "rev-parse", "HEAD")}\n`);
    assert.equal(git(target, "rev-parse", "HEAD^{tree}"), git(repo.work, "rev-parse", "HEAD^{tree}"));
    assert.ok(fs.statSync(path.join(target, ".git")).isDirectory());
    assert.equal(git(target, "status", "--porcelain", "--ignored"), "");
    assert.equal(git(repo.work, "branch", "--show-current"), "feat/x");
    assert.deepEqual(listing(repo).filter((name) => name.includes(".new.")), []);
    return r;
  }

  /** A target that is refused before anything is created, removed or checked out. */
  async function untouched(repo, target, message, o = {}) {
    const before = listing(repo);
    const r = await repo.reviewTree(target, o);
    assert.equal(r.code, 64, `${target}: ${r.stdout}${r.stderr}`);
    assert.equal(r.stdout, "");
    assert.match(r.stderr, message);
    assert.deepEqual(listing(repo), before, target);
    assert.equal(git(repo.work, "branch", "--show-current"), "feat/x", target);
  }

  test("R13-01: the review tree holds the change, and neither prose, nor branches, nor other commits of its author", async () => {
    const { repo, at } = authored({ "src/app.py": 'x = "a first draft"\n' });
    const draft = git(repo.work, "rev-parse", "HEAD:src/app.py");
    repo.edit({ "src/app.py": "x = 1\n", "docs/a.md": "a\n" });
    git(repo.work, "add", "-A");
    git(repo.work, "commit", "-qm", "fix: the reviewer was wrong about the lock");
    git(repo.work, "branch", "feat/another-idea");
    git(repo.work, "update-ref", "refs/remotes/origin/main", "main");
    const [head, base] = ["HEAD", "main"].map((ref) => git(repo.work, "rev-parse", ref));

    for (const [name, from, refs] of [["one", "main", ""], ["two", "origin/main", "refs/remotes/origin/main"]]) {
      const tree = at(name);
      const { stdout } = await made(repo, tree, { base: from });
      const neutral = stdout.trim();
      assert.equal(git(tree, "diff", "HEAD^", "HEAD"), git(repo.work, "diff", "main", "HEAD"));
      const log = git(tree, "log", "--topo-order", "--all", "HEAD", "--format=%H %s <%ae>").split("\n");
      assert.deepEqual(log, [`${neutral} change under review <review@local>`, `${base} change <t@t>`]);
      assert.equal(git(tree, "for-each-ref", "--format=%(refname)"), refs);

      const objects = git(tree, "cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)").split("\n");
      const commits = objects.filter((line) => line.startsWith("commit ")).map((line) => line.split(" ")[1]);
      assert.deepEqual(commits.sort(), [base, neutral].sort());
      assert.ok(!objects.some((line) => line.includes(head) || line.includes(draft)));

      // Only the notes, which claude-run.sh denies, say whose change this is.
      const files = fs.readdirSync(path.join(tree, ".git"), { recursive: true }).filter((file) => !file.startsWith("objects"));
      const naming = (text) =>
        files.filter((file) => fs.statSync(path.join(tree, ".git", file)).isFile() && fs.readFileSync(path.join(tree, ".git", file), "latin1").includes(text)).sort();
      assert.deepEqual([naming("feat/x"), naming(repo.work)], [["collab-branch"], ["collab-gitdir", "collab-worktree"]]);
      assert.ok(!files.some((file) => file.startsWith("logs")));
      const notes = NOTES.map((note) => fs.readFileSync(path.join(tree, ".git", note), "utf8"));
      assert.deepEqual(notes, [`${repo.git}\n`, `${repo.work}\n`, "feat/x\n", `${base}\n`]);
      assert.equal(mode(tree), "755");
    }
    assert.equal(git(repo.work, "worktree", "list").split("\n").length, 1);

    // What is reviewed there counts for the author, and for the same patch.
    const run = await repo.review([], { cwd: at("one") });
    assertClear(run);
    const bound = await bindingOf(repo);
    assertFields(run.receipt, { ...bound, head_sha: git(at("one"), "rev-parse", "HEAD"), branch: "feat/x", repo: "work" });
    assert.equal(repo.state().rounds.length, 1);
    assert.ok(!fs.existsSync(at("one", ".git/collab")));
  });

  test("R13-02: only what review-tree.sh has made, or an empty directory, is replaced", async () => {
    const { repo, at } = authored();
    const tree = at("trees/review"); // not even its parent is there
    await made(repo, tree);
    write(path.join(tree, "src/app.py"), "scribbled\n");
    write(path.join(tree, "leftover.txt"), "");
    write(path.join(tree, ".git/info/exclude"), "*.log\n");
    write(path.join(tree, "probe.log"), "");
    repo.commit({ "src/app.py": "x = 2\n" });
    await made(repo, tree);
    assert.deepEqual(fs.readdirSync(tree).sort(), [".git", "src"]);
    assert.equal(fs.readFileSync(path.join(tree, "src/app.py"), "utf8"), "x = 2\n");

    // Earlier versions made a linked worktree of the author's repository.
    const linked = at("linked");
    git(repo.work, "worktree", "add", "-q", "--detach", linked);
    write(path.join(git(linked, "rev-parse", "--path-format=absolute", "--git-dir"), "collab-base"), "x\n");
    write(path.join(linked, "leftover.txt"), "");
    await made(repo, linked);
    assert.deepEqual(fs.readdirSync(linked).sort(), [".git", "src"]);
    assert.equal(git(repo.work, "worktree", "list").split("\n").length, 1);

    fs.mkdirSync(at("empty"));
    await made(repo, at("empty"));

    write(at("directory/keep.txt"), "keep\n");
    write(at("file"), "keep\n");
    git(repo.work, "worktree", "add", "-q", "--detach", at("worktree"));
    git(repo.home, "init", "-q", at("repository"));
    fs.mkdirSync(at("target"));
    fs.symlinkSync(at("target"), at("link"));
    fs.symlinkSync(tree, at("link-to-tree"));
    for (const name of ["directory", "file", "worktree", "repository"]) {
      await untouched(repo, at(name), /^ERROR: REVIEW_WT \(.*\) was not made by review-tree\.sh; it is left alone$/m);
    }
    for (const name of ["link", "link/", "link-to-tree"]) await untouched(repo, `${repo.home}/${name}`, /^ERROR: REVIEW_WT \(.*\) is a symbolic link$/m);
    assert.equal(fs.readFileSync(at("directory/keep.txt"), "utf8") + fs.readFileSync(at("file"), "utf8"), "keep\nkeep\n");

    // When a new tree cannot be made, the old one stays.
    const before = listing(repo);
    assert.notEqual((await repo.reviewTree(tree, { base: "nope" })).code, 0);
    repo.edit({ "src/app.py": "x = 3\n" });
    const dirty = await repo.reviewTree(tree);
    assert.equal(dirty.code, 1);
    assert.match(dirty.stderr, /^ERROR: author worktree has uncommitted changes/m);
    assert.deepEqual(listing(repo), before);
  });

  test("R13-03: a review tree never lands on, in or around what belongs to the author", async () => {
    const { repo, at } = authored();
    fs.symlinkSync(repo.work, at("link"));
    fs.symlinkSync(at("nowhere"), at("dangling"));
    const here = { cwd: repo.home };
    const error = /^ERROR: REVIEW_WT /m;
    const targets = [
      repo.work, `${repo.work}//`, `${repo.work}/.`, path.join(repo.work, "src"), path.join(repo.work, "new/dir"),
      repo.home, "/", repo.git, path.join(repo.git, "collab/wt/x"),
      at("link"), `${at("link")}/`, `${at("link")}/.`, `${at("link")}/new/dir`, at("dangling"), `${at("dangling")}/x`,
      `${repo.home}/missing/../work`, `${repo.home}/missing/../link/new`,
      "work", "work/new", "./work/src/..", "link/new", ".", "..",
    ];
    for (const target of targets) await untouched(repo, target, error, here);

    // The author may work in a linked worktree. The main one holds the git directory of both.
    const second = at("second");
    git(repo.work, "worktree", "add", "-q", "-b", "feat/y", second);
    for (const target of [second, path.join(second, "new"), repo.work, repo.git]) {
      await untouched(repo, target, error, { author: second });
      assert.equal(git(second, "branch", "--show-current"), "feat/y", target);
    }

    await untouched(repo, at("review"), /^ERROR: AUTHOR_WT \(.*\) is no git worktree$/m, { author: repo.home });
    const whole = [repo.work, "main", at("review")];
    for (const args of [
      [], [repo.work, "main"], [...whole, "extra"], [repo.work, "main", ""], ["--no-fetch"], ["--critic-dir", at("critic")],
      ["--critic-dir", "", ...whole], ["--critic", at("critic"), ...whole], [...whole, "--no-fetch"],
    ]) {
      const r = await exec(REVIEW_TREE, args, { cwd: TMP, env: repo.env });
      const usage = "Usage: review-tree.sh [--no-fetch] [--critic-dir DIR] AUTHOR_WT BASE REVIEW_WT\n";
      assert.deepEqual([r.code, r.stdout, r.stderr], [64, "", usage], args.join(" "));
    }
  });

  /** A `git` that a test has put in front: `body` is what it does when one of its arguments is `command`. */
  function gitWith(repo, command, body) {
    const bin = path.join(repo.home, `bin-${command}`);
    const real = execFileSync("sh", ["-c", "command -v git"], { env: ENV, encoding: "utf8" }).trim();
    write(path.join(bin, "git"), `#!/bin/sh\nreal='${real}'\ncase " $* " in *" ${command} "*) ${body} ;; esac\nexec "$real" "$@"\n`, { mode: 0o755 });
    return { PATH: `${bin}:${repo.env.PATH}` };
  }

  /** A repository with an origin, whose main has gone on since it was fetched. */
  function behindOrigin() {
    const { repo, at } = authored();
    git(repo.home, "init", "-q", "--bare", "-b", "main", at("origin.git"));
    git(repo.work, "remote", "add", "origin", at("origin.git"));
    git(repo.work, "push", "-q", "origin", "main");
    git(repo.work, "fetch", "-q", "origin");
    const before = git(repo.work, "rev-parse", "origin/main");
    git(repo.home, "clone", "-q", at("origin.git"), at("other"));
    write(at("other/README.md"), "more\n");
    git(at("other"), "add", "-A");
    git(at("other"), "commit", "-qm", "more");
    git(at("other"), "push", "-q", "origin", "main");
    return { repo, at, before, after: git(at("other"), "rev-parse", "HEAD") };
  }

  test("--no-fetch takes the base as it is, and without it origin is asked", async () => {
    const { repo, at, before, after } = behindOrigin();
    for (const [options, expected] of [[["--no-fetch"], before], [[], after]]) {
      const r = await made(repo, at("review"), { base: "origin/main", options });
      assert.equal(r.stderr, "");
      assert.equal(git(repo.work, "rev-parse", "origin/main"), expected, options.join());
    }
  });

  test("of several that fetch for one repository, each waits for the one before, and nothing is left there", async () => {
    const { repo, at, after } = behindOrigin();
    const [log, tmp] = [at("fetches"), at("tmp")];
    fs.mkdirSync(tmp);
    const env = { ...gitWith(repo, "fetch", `echo begin >>'${log}'; sleep 0.2; "$real" "$@"; rc=$?; echo end >>'${log}'; exit $rc`), TMPDIR: tmp };
    const runs = await Promise.all(["one", "two", "three", "four"].map((name) => repo.reviewTree(at(name), { base: "origin/main", env })));
    for (const r of runs) assert.deepEqual([r.code, r.stderr], [0, ""]);
    assert.deepEqual(fs.readFileSync(log, "utf8").trim().split("\n"), Array(4).fill(["begin", "end"]).flat());
    assert.equal(git(repo.work, "rev-parse", "origin/main"), after);
    const [lock, ...more] = fs.readdirSync(tmp);
    assert.match(lock, /^ahoo-fetch-[0-9a-f]{64}\.lock$/);
    assert.deepEqual(more, []);
    assert.ok(!fs.existsSync(path.join(repo.git, "collab")));
  });

  test("--critic-dir adds a clone that leads to nobody", async () => {
    const { repo, at } = authored({ "src/app.py": "x = 1\n" });
    git(repo.work, "update-ref", "refs/remotes/origin/main", "main");
    const [tree, critic] = [at("review"), at("critics/c1")];
    const options = ["--no-fetch", "--critic-dir", critic];
    const clone = path.join(critic, "tree");
    const isNew = async () => {
      await made(repo, tree, { base: "origin/main", options });
      assert.deepEqual(fs.readdirSync(critic).sort(), [".ahoo-critic-root", "tree"]);
      for (const args of [["rev-parse", "HEAD"], ["diff", "HEAD^", "HEAD"], ["log", "--format=%H %s"]]) assert.equal(git(clone, ...args), git(tree, ...args), args[0]);
      for (const args of [["status", "--porcelain", "--ignored"], ["for-each-ref"], ["remote"], ["branch", "--show-current"]]) assert.equal(git(clone, ...args), "", args[0]);
      const files = fs.readdirSync(path.join(clone, ".git"), { recursive: true });
      assert.deepEqual(files.filter((name) => /collab|logs|alternates/.test(name)), []);
      for (const name of files.filter((file) => fs.statSync(path.join(clone, ".git", file)).isFile())) {
        const text = fs.readFileSync(path.join(clone, ".git", name), "latin1");
        for (const trace of [repo.home, "feat/x", "origin/main"]) assert.ok(!text.includes(trace), `${name} names ${trace}`);
      }
    };
    await isNew();
    // The next commit gets a new one, in which nothing of the last critic is left.
    write(path.join(critic, "report.md"), "what the last critic has found\n");
    write(path.join(clone, "probe.py"), "");
    repo.commit({ "src/app.py": "x = 2\n" });
    await isNew();
    assert.equal(fs.readFileSync(path.join(clone, "src/app.py"), "utf8"), "x = 2\n");
    fs.rmSync(critic, { recursive: true });
    fs.mkdirSync(critic);
    await isNew();

    // When something in it tells where it came from, there is none, and the last one stays.
    write(path.join(critic, "report.md"), "keep\n");
    for (const dir of [critic, at("critics/c2")]) {
      const before = listing(repo);
      const r = await repo.reviewTree(tree, { options: ["--critic-dir", dir], env: gitWith(repo, "remote", "exit 0") });
      assert.deepEqual([r.code, r.stdout], [1, ""], r.stderr);
      assert.match(r.stderr, /^ERROR: the clone for the critic would lead back to the author; /m);
      assert.deepEqual(listing(repo).filter((name) => !name.startsWith("bin-") && !name.startsWith("review") && !name.startsWith("work")),
        before.filter((name) => !name.startsWith("bin-") && !name.startsWith("review") && !name.startsWith("work")));
    }
    assert.equal(fs.readFileSync(path.join(critic, "report.md"), "utf8"), "keep\n");
  });

  test("--critic-dir never lands on what it has not made, nor on, in or around the author or the review tree", async () => {
    const { repo, at } = authored();
    const tree = at("trees/review");
    write(at("directory/keep.txt"), "keep\n");
    write(at("file"), "keep\n");
    fs.mkdirSync(at("target"));
    fs.symlinkSync(at("target"), at("link"));
    fs.symlinkSync(at("nowhere"), at("dangling"));
    const refused = (dir, message) => untouched(repo, tree, message, { options: ["--critic-dir", dir], cwd: repo.home });
    for (const name of ["directory", "file"]) await refused(at(name), /^ERROR: --critic-dir \(.*\) was not made by review-tree\.sh; it is left alone$/m);
    for (const dir of [at("link"), `${at("link")}/`, at("dangling"), `${at("dangling")}/x`]) await refused(dir, /^ERROR: --critic-dir \(.*\) .*symbolic link$/m);
    const overlaps = /^ERROR: --critic-dir \(.*\) overlaps with .*, which has to stay as it is$/m;
    for (const dir of [repo.work, path.join(repo.work, "new"), "work/src", repo.git, repo.home, "/", tree, `${tree}/critic`, at("trees")]) await refused(dir, overlaps);

    // Where names differ only in case and are the same, that shows when the review tree is there.
    if (fs.existsSync(at("WORK"))) {
      const r = await repo.reviewTree(tree, { options: ["--critic-dir", at("trees/REVIEW/critic")] });
      assert.deepEqual([r.code, r.stdout], [64, ""], r.stderr);
      assert.match(r.stderr, overlaps);
      assert.equal(git(tree, "status", "--porcelain"), "");
    }
  });

  test("R13-04: a reviewer cannot read what other runs have left, by whatever name", async () => {
    const repo = slicedRepo("T2-localized");
    const at = (...names) => path.join(repo.home, ...names);
    const collab = path.join(repo.git, "collab");
    write(at("archive/old.json"), "{}");
    write(at("notes.md"), "");
    fs.symlinkSync(at("archive"), path.join(collab, "archive"));
    fs.symlinkSync("../../../notes.md", path.join(collab, ".notes"));
    fs.symlinkSync(repo.work, path.join(collab, "here")); // to deny this one would leave nothing to review
    fs.symlinkSync(repo.work, at("via"));
    const links = [at("notes.md"), at("archive")];
    const warning = `WARNING: skipping denyRead symlink target covering worktree or scratch: ${collab}/here -> ${repo.work}\n`;

    const first = await repo.review([]);
    assertClear(first);
    assert.equal(first.stderr, warning);
    assert.deepEqual(deniedReads(first), expandMac([...stores, collab, ...links, repo.global, ...blindClaude, first.out]));
    const via = { cwd: at("via") };
    for (const run of [await repo.review([], via), await repo.rereview(first.sid, [], via)]) {
      assertClear(run);
      assert.equal(run.stderr, warning);
      assert.deepEqual(deniedReads(run), expandMac([...stores, collab, at("via/.git/collab"), ...links, repo.global, ...blindClaude, run.out]), run.receipt.role);
    }
    // Whoever designs or builds has to know what was found.
    for (const role of ["architect", "implement"]) {
      const run = await repo.run(role, via);
      assertClear(run);
      assert.equal(run.stderr, "");
      assert.deepEqual(deniedReads(run), expandMac(stores), role);
    }
  });

  test("R13-04: in an isolated review tree, the author is out of reach as well", async () => {
    const repo = slicedRepo("T2-localized");
    const at = (...names) => path.join(repo.home, ...names);
    const [tree, via, collab] = [at("review"), at("via"), path.join(repo.git, "collab")];
    await made(repo, tree);
    fs.symlinkSync(tree, via);
    const blind = (run, ...places) =>
      expandMac([...stores, collab, repo.git, ...NOTES.flatMap((note) => places.map((place) => path.join(place, ".git", note))), repo.work, repo.global, ...blindClaude, run.out]);

    const first = await repo.review([], { cwd: tree });
    assertClear(first);
    assert.equal(first.stderr, "");
    assert.deepEqual(deniedReads(first), blind(first, tree));
    assert.deepEqual(denyWrite(first), [repo.git, path.join(tree, ".git"), tree]);
    const second = await repo.rereview(first.sid, [], { cwd: via });
    assertClear(second);
    assert.deepEqual(deniedReads(second), blind(second, tree, via));
    for (const role of ["architect", "implement"]) {
      const run = await repo.run(role, { cwd: tree });
      assertClear(run);
      assert.deepEqual(deniedReads(run), expandMac(stores), role);
      assert.deepEqual(denyWrite(run).slice(0, 2), [repo.git, path.join(tree, ".git")], "nobody rewrites the notes");
    }

    // A tree whose author cannot be asked would escape every guard.
    for (const author of [at("gone"), new Repo().git, "work/.git", ""]) {
      write(path.join(tree, ".git/collab-gitdir"), `${author}\n`);
      for (const role of ["review", "implement"]) {
        await repo.invalid(role, /^ERROR: the author repository of this review tree \(.*\) is gone, or does not hold what is checked out/m, { cwd: tree });
      }
    }
  });

  test("R13-06: a base that hides production code from the reviewer does not hide it from the guard", async () => {
    const repo = slicedRepo();
    const tree = path.join(repo.home, "review");
    repo.commit();
    await made(repo, tree, { base: "HEAD^" });
    assert.equal(git(tree, "diff", "--name-only", "HEAD^", "HEAD"), "docs/log.md");
    const held = await repo.refused("review", "tier_routing", { state: "GUARD", cwd: tree });
    assert.match(held.cb.reason, /src\/app\.py/);
    assert.equal(held.cb.scope_key, "branch:feat/x");

    assertClear(await repo.implement());
    await made(repo, tree);
    assertClear(await repo.review([], { cwd: tree }));
  });
});

describe("claude-run.sh: environment", parallel, () => {
  /** A PATH that holds these tools, the stub, and nothing else. */
  function minimalPath(name, tools) {
    const bin = path.join(TMP, name);
    fs.mkdirSync(bin);
    // What a Mac comes with is older than what is usually first in PATH: bash 3.2 and Python 3.9.
    const stock = { bash: "/bin/bash", python3: "/usr/bin/python3" };
    for (const tool of tools) {
      const found = fs.existsSync(stock[tool] ?? "") ? stock[tool] : execFileSync("bash", ["-c", `command -v ${tool}`], { encoding: "utf8" }).trim();
      fs.symlinkSync(found, path.join(bin, tool));
    }
    fs.symlinkSync(path.join(BIN, "claude"), path.join(bin, "claude"));
    return bin;
  }
  const TOOLS = "bash git jq shasum uuidgen mktemp tr awk date basename dirname mkdir rm cat cp".split(" ");
  /** Everything that such a run gets: no HOME, and no directory for the global ledger either. */
  const bare = (place, PATH) => ({ PATH, TMPDIR: TMP, ...PASS_ENV, STUB_QUEUE_DIR: place.queue, STUB_LOG_FILE: place.log });

  const UNAVAILABLE = {
    phase: "record", synthetic: false, state: "UNAVAILABLE", tripped: false, rule: null, required_action: null, round: 0, cycle_id: 1,
    reason: "not a git repository", scope_key: null, breaker_file: null, routing: null, ledger_open: 0,
  };

  test("20: runs with a minimal PATH, without HOME, on the bash and Python of the system", async () => {
    const PATH = minimalPath("bin-minimal", [...TOOLS, "python3"]);
    const repo = slicedRepo();
    const fullEnv = bare(repo, PATH);
    const slice = repo.slice("s-t3", "T3-cross-file", { acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    await repo.refused("review", "tier_routing", { state: "GUARD", fullEnv });
    const built = await repo.implement({ fullEnv, flags: ["-l", slice] });
    assertClear(built);
    assert.equal(built.stderr, NO_HOME);
    assert.deepEqual([built.receipt.scope_check, built.receipt.tier], ["ok", "T3-cross-file"]);
    const r1 = await repo.review(blockers(2), { fullEnv });
    assertClear(r1);
    repo.commit();
    const r2 = await repo.rereview(r1.sid, blockers(2), { fullEnv });
    assertTripped(r2, "round2_no_progress", "implement");
    assert.equal(typeof r2.receipt.resume_gap_sec, "number", "read from the ledger of the repository");
    // A run that failed by itself exits with 1, also while the breaker that it was to resolve stays open.
    const slow = await repo.implement({ fullEnv, reply: TIMED_OUT });
    assert.deepEqual([slow.code, slow.stdout], [1, `timeout ${slow.file}\n`], slow.stderr);
    assert.deepEqual([slow.cb.state, slow.cb.tripped, slow.cb.rule], ["OPEN", false, "round2_no_progress"]);
    assert.deepEqual([slow.cb.synthetic, slow.receipt.cli_exit_code], [false, 124]);

    const [local, global] = repo.ledgers();
    assert.deepEqual(local.map((row) => row.status), ["ok", "ok", "ok", "timeout"]);
    assert.deepEqual(local[3], slow.receipt);
    assert.deepEqual(global, []);

    // There is no timeout in this PATH, and nobody misses it: the watchdog ends what really takes too long.
    const watched = new Repo();
    const limited = { ...bare(watched, PATH), ...SYNTHETIC, AHOO_SWARM_TEST_LIMIT: "2s" };
    const began = Date.now();
    const hung = await watched.run("architect", { fullEnv: limited, reply: HANGS });
    assertClear(hung, 1, "timeout");
    assert.ok(Date.now() - began < 50_000, "the stub would have gone on for a minute");
    assert.equal(watched.launches().length, 1);
    assert.deepEqual([hung.cb.synthetic, hung.receipt.cli_exit_code], [true, 124]);
    assert.deepEqual(watched.ledgers(), [[], []]);

    const plain = new Place();
    const outside = await plain.review([], { fullEnv: bare(plain, PATH) });
    assert.equal(outside.code, 0, outside.stderr);
    assert.equal(outside.stderr, NO_HOME);
    assert.deepEqual(outside.cb, UNAVAILABLE);
    assert.deepEqual(fs.readdirSync(plain.work), []);
  });

  test("a store that is a link is denied with its target, also without readlink in PATH", async () => {
    const PATH = minimalPath("bin-no-readlink", [...TOOLS, "python3"]);
    assert.ok(!fs.existsSync(path.join(PATH, "readlink")));
    const plain = new Place();
    const at = (...names) => path.join(plain.home, ...names);
    write(at("dotfiles/npmrc"), "");
    fs.mkdirSync(at("home"));
    fs.symlinkSync("../dotfiles/npmrc", at("home/.npmrc"));
    const run = await plain.run("review", { fullEnv: { ...bare(plain, PATH), HOME: at("home") } });
    assert.equal(run.code, 0, run.stderr);
    assert.equal(run.stderr, "");
    const denied = CREDENTIAL_STORES.flatMap((store) => [at("home", store), ...(store === ".npmrc" ? [at("dotfiles/npmrc")] : [])]);
    assert.deepEqual(deniedReads(run), expandMac([...denied, defaultLedgers(at("home")), ...claudeStores(at("home/.claude")), run.out]));
  });

  test("without HOME there is no ~ to deny, and the rest of AHOO_SWARM_DENY_READ still is", async () => {
    // Without chmod in PATH, too.
    const PATH = minimalPath("bin-no-home", [...TOOLS, "python3"]);
    const custom = [...new Set(["/tmp", fs.realpathSync("/tmp")])].map((dir) => path.join(dir, "custom-deny"));
    for (const home of [{}, { HOME: "" }]) {
      const repo = new Repo();
      // ~secret.env is a file of that name, and no home of anybody.
      const fullEnv = { ...bare(repo, PATH), ...home, AHOO_SWARM_DENY_READ: "~/skipped:~:~secret.env:/tmp/custom-deny" };
      for (const role of ["review", "implement"]) {
        const run = await repo.run(role, { fullEnv });
        assertClear(run);
        assert.equal(run.stderr, NO_HOME);
        const blind = role === "review" ? [path.join(repo.git, "collab"), run.out] : [];
        assert.deepEqual(deniedReads(run), expandMac([path.join(repo.work, "~secret.env"), ...custom, ...blind]));
        for (const name of ["settings.json", "raw.json", "receipt.json", "session_id"]) assert.equal(mode(path.join(run.out, name)), "600", name);
      }
    }
  });

  test("20b: outside of a repository a run is neither guarded nor refused, whatever its status", async () => {
    const plain = new Place();
    for (const env of [{}, SYNTHETIC]) {
      const r = await plain.review(null, { reply: WRONG_MODEL, env });
      assert.equal(r.code, 1);
      assert.equal(r.stdout, `wrong_model ${r.file}\n`);
      assert.deepEqual(r.cb, { ...UNAVAILABLE, synthetic: env === SYNTHETIC });
    }
    assert.equal((await plain.review(blockers(3))).code, 0);
    assert.equal(readLines(path.join(plain.global, "runs.jsonl")).length, 2);
  });

  test("without python3 nothing is launched or written, in a repository or outside of one", async () => {
    const PATH = minimalPath("bin-no-python", TOOLS);
    for (const place of [new Repo(), new Place()]) {
      const r = await place.review(null, { fullEnv: bare(place, PATH) });
      assert.equal(r.code, 1);
      assert.equal(r.stdout, "");
      assert.match(r.stderr, /^ERROR: python3 is required$/m);
      assert.equal(place.launches().length, 0);
      assert.ok(!fs.existsSync(r.out));
    }
  });

  test("without chmod, too, what a run leaves is for its owner only, and it writes through no link", async () => {
    const PATH = minimalPath("bin-no-chmod", [...TOOLS, "python3"]);
    assert.ok(!fs.existsSync(path.join(PATH, "chmod")));
    const plain = new Place();
    const next = path.join(plain.home, "runs/1");
    const foreign = path.join(plain.home, "foreign.txt");
    const logs = ["settings.json", "raw.json", "stderr.log", "receipt.json", "session_id"];
    write(foreign, "keep\n", { mode: 0o644 });
    write(path.join(next, "stderr.log"), "old\n", { mode: 0o644 });
    fs.symlinkSync(foreign, path.join(next, "session_id"));
    const outside = await plain.review([], { fullEnv: bare(plain, PATH) });
    assert.equal(outside.code, 0, outside.stderr);
    assert.equal(outside.out, next);
    for (const name of logs) {
      const info = fs.lstatSync(path.join(next, name));
      assert.deepEqual([info.isFile(), (info.mode & 0o777).toString(8)], [true, "600"], name);
    }
    assert.deepEqual([fs.readFileSync(foreign, "utf8"), mode(foreign)], ["keep\n", "644"]);
  });

  test("a finished run that cannot be recorded says so, and keeps its receipt", async () => {
    const repo = new Repo();
    // While it runs, the directory of the breaker state becomes a file.
    const r = await repo.review(null, { reply: { ...reviewed([]), edit: { ".git/collab/breakers": "in the way" } } });
    assert.equal(r.code, 1);
    assert.equal(r.stdout, `ok ${r.file}\n`);
    assert.match(r.stderr, new RegExp(`^CIRCUIT_BREAKER_RECORD_FAILED rc=1 receipt=${r.file}$`, "m"));
    assert.deepEqual([r.receipt.status, r.receipt.verdict, r.cb.state], ["ok", "approved", "UNAVAILABLE"]);
    for (const ledger of repo.ledgers()) assert.equal(ledger.length, 1);
  });
});

describe("claude-run.sh: the scripts that a run calls are its own copies", parallel, () => {
  /** A copy of what a run needs of the plugin, which a test may change, and a way to start its runner. */
  function pluginCopy(place) {
    const plugin = path.join(place.home, "plugin");
    for (const name of [".antigravity-plugin/plugin.json", "skills/claude-collab"]) {
      fs.cpSync(path.join(PLUGIN, name), path.join(plugin, name), { recursive: true });
    }
    const scripts = path.join(plugin, "skills/claude-collab/scripts");
    const start = async (out, { env = {}, role = "review", flags = [] } = {}) => {
      const args = [role, "-C", place.work, "-p", PROMPT, "-o", out, "-s", path.join(plugin, "skills/claude-collab/schemas/findings.json"), ...flags];
      return { file: path.join(out, "receipt.json"), ...(await exec(path.join(scripts, "claude-run.sh"), args, { cwd: TMP, env: { ...place.env, ...env } })) };
    };
    return { plugin, scripts, start };
  }

  /**
   * A repository, a copy of the plugin and an output directory that an approved review has left. `broken` puts `text` in
   * place of a module and starts a run in a new output directory. It has to end with 1 and `message`, after `launches`
   * launches, and to leave nothing that passes for its outcome. `reused` starts one in a copy of the used directory: that
   * is refused before any script is asked, and stays as it is.
   */
  async function approvedRepo() {
    const repo = slicedRepo("T2-localized");
    const { scripts, start } = pluginCopy(repo);
    const approved = path.join(repo.home, "approved");
    repo.enqueue(reviewed([]));
    const first = await start(approved);
    assert.deepEqual([first.code, first.stdout], [0, `ok ${first.file}\n`], first.stderr);
    assertFields(readJson(first.file), { status: "ok", verdict: "approved" });

    const files = (dir) => fs.readdirSync(dir).sort().map((name) => [name, mode(path.join(dir, name)), fs.readFileSync(path.join(dir, name), "utf8")]);
    const reused = async (label, o) => {
      const out = path.join(repo.home, "reused", String(++count));
      fs.cpSync(approved, out, { recursive: true });
      const before = [files(out), repo.launches().length, repo.ledgers(), repo.state()];
      const run = await start(out, o);
      assert.deepEqual([run.code, run.stdout], [64, ""], `${label}, reused: ${run.stderr}`);
      const names = "receipt.json, settings.json, raw.json";
      assert.equal(run.stderr, `ERROR: -o OUTDIR (${out}) already contains artifacts from an earlier run (${names}); use a fresh output directory\n`, label);
      assert.deepEqual([files(out), repo.launches().length, repo.ledgers(), repo.state()], before, `${label}, reused`);
    };
    const broken = async (name, what, text, message, { launches = 0, ...o } = {}) => {
      const module = path.join(scripts, name);
      const whole = fs.readFileSync(module);
      fs.writeFileSync(module, text);
      const label = `${name}, ${what}`;
      const out = path.join(repo.home, "broken", String(++count));
      const before = [repo.launches().length, repo.ledgers(), repo.state()];
      if (launches) repo.enqueue(reviewed([]));
      const run = await start(out, o);
      assert.deepEqual([run.code, run.stdout], [1, ""], `${label}: ${run.stderr}`);
      assert.match(run.stderr, message, label);
      assert.equal(repo.launches().length, before[0] + launches, `${label}: launches`);
      assert.ok(!fs.existsSync(run.file), `${label}: a receipt is left`);
      // An abort leaves neither receipt.json nor settings.json, also after a launch.
      assert.ok(!fs.existsSync(path.join(out, "settings.json")), `${label}: settings.json`);
      assert.deepEqual(repo.ledgers(), before[1], `${label}: logged`);
      assert.deepEqual(repo.state()?.rounds, before[2]?.rounds, `${label}: recorded`);
      if (/^ERROR: cannot copy /.test(run.stderr)) assert.ok(!fs.existsSync(out), `${label}: made ${out}`);
      await reused(label, o);
      fs.writeFileSync(module, whole);
    };
    return { repo, scripts, start, first, approved, broken, reused };
  }

  /** What is left of a module that was cut short before it calls main(). Most of it is Python that says nothing and exits 0. */
  function cutShort(name) {
    const whole = fs.readFileSync(path.join(SCRIPTS, name), "utf8");
    const before = (line) => {
      const end = whole.search(line);
      assert.ok(end > 0, `${name}: ${line}`);
      return whole.slice(0, end);
    };
    const silent = [["all before its imports", before(/^import /m)], ["all but the call of main()", before(/^if __name__ == "__main__":$/m)]];
    for (const [what, input] of silent) {
      // By way of stdin, and beside cb/, which circuit-breaker.py is made of.
      assert.equal(execFileSync("python3", ["-B", "-I", "-S", "-"], { input, cwd: SCRIPTS, encoding: "utf8" }), "", `${name}, ${what}`);
    }
    const cuts = [["its first 20 lines", `${whole.split("\n").slice(0, 20).join("\n")}\n`], ...silent];
    for (const [what, text] of cuts) assert.ok(text.trim() && !text.includes("__main__"), `${name}, ${what}`);
    return cuts;
  }

  /** The whole module, but for one command its main() is this Python statement. */
  function answering(name, command, statement) {
    const whole = fs.readFileSync(path.join(SCRIPTS, name), "utf8");
    const guard = whole.search(/^if __name__ == "__main__":$/m);
    assert.ok(guard > 0, name);
    const main = `_main = main\n\n\ndef main(*argv):\n    if sys.argv[1] == ${JSON.stringify(command)}:\n        ${statement}\n    return _main(*argv)\n\n\n`;
    return whole.slice(0, guard) + main + whole.slice(guard);
  }

  const modules = (dir) => fs.readdirSync(dir, { recursive: true }).filter((name) => name.endsWith(".py")).sort();

  test("P2: what replaces or removes a script while claude is at work does not reach the run", async () => {
    const repo = slicedRepo("T2-localized");
    const { scripts, start } = pluginCopy(repo);
    // Modules may lie in any directory, and be links within the plugin. Bytecode is nobody's module.
    const own = fs.readdirSync(path.join(scripts, "cb"));
    write(path.join(scripts, "cb/extra.py"), "x = 1\n");
    write(path.join(scripts, "cb/deep/er.py"), "x = 1\n");
    write(path.join(scripts, "cb/notes.txt"), "");
    fs.symlinkSync("../lib/receipt.py", path.join(scripts, "cb/linked.py"));
    const expected = modules(scripts);
    write(path.join(scripts, "cb/__pycache__/core.cpython-39.pyc"), "");
    write(path.join(scripts, "cb/__pycache__/stray.py"), "");

    const [started, go, tmp, out] = ["started", "go", "tmp", "out"].map((name) => path.join(repo.home, name));
    fs.mkdirSync(tmp);
    repo.enqueue({ ...reviewed([]), touch: started, waitFor: go });
    const pending = start(out, { env: { TMPDIR: tmp } });
    await appears(started);
    const [state, ...more] = fs.readdirSync(tmp).filter((name) => name.startsWith("claude-runner-state."));
    assert.deepEqual(more, []);
    const copies = path.join(tmp, state, "runtime/skills/claude-collab/scripts");
    assert.deepEqual(modules(copies), expected);
    for (const name of ["circuit-breaker.py", "lib/sandbox.py", "lib/receipt.py", "cb/linked.py"]) {
      assert.ok(expected.includes(name), name);
      assert.ok(fs.lstatSync(path.join(copies, name)).isFile(), name);
      assert.equal(fs.readFileSync(path.join(copies, name), "utf8"), fs.readFileSync(path.join(scripts, name), "utf8"));
    }
    assert.ok(own.includes("core.py"));
    assert.deepEqual(fs.readdirSync(path.join(copies, "cb")).sort(), [...own, "deep", "extra.py", "linked.py"].sort());

    // An upgrade replaces the files in place, and one that is broken off leaves some of them out.
    for (const name of ["circuit-breaker.py", "cb/record.py"]) write(path.join(scripts, name), "raise SystemExit('another version')\n");
    fs.rmSync(path.join(scripts, "lib/receipt.py"));
    write(path.join(scripts, "lib/sandbox.py"), "raise SystemExit('another version')\n");
    fs.rmSync(path.join(scripts, "slice-check.py"));
    write(go, "");
    const run = await pending;
    assert.deepEqual([run.code, run.stdout], [0, `ok ${run.file}\n`], run.stderr);
    assert.equal(run.stderr, "");
    const receipt = readJson(run.file);
    assertFields(receipt, { status: "ok", verdict: "approved", open_blocking: 0, cli_exit_code: 0 });
    assert.deepEqual([receipt.circuit_breaker.phase, receipt.circuit_breaker.state], ["record", "CLOSED"]);
    for (const ledger of repo.ledgers()) assert.deepEqual(ledger.at(-1), receipt);
    assert.equal(repo.state().rounds.length, 1, "the breaker has counted it");
    assert.deepEqual(fs.readdirSync(tmp).filter((name) => name.startsWith("claude-")), [], "left behind");

    // The next run needs what is gone now.
    const next = await start(path.join(repo.home, "next"));
    assert.deepEqual([next.code, next.stdout], [1, ""]);
    assert.equal(repo.launches().length, 1);
  });

  test("P2: a run that cannot copy every script ends before anything is paid for", async () => {
    const repo = slicedRepo("T2-localized");
    const { plugin, scripts, start } = pluginCopy(repo);
    const refused = async (name, why, o) => {
      const out = path.join(repo.home, "refused", String(++count));
      const run = await start(out, o);
      assert.deepEqual([run.code, run.stdout], [1, ""], `${name}: ${run.stderr}`);
      const [first] = run.stderr.split("\n");
      assert.ok(first.startsWith("ERROR: cannot copy ") && first.includes(name) && first.includes(`(${why})`), run.stderr);
      assert.ok(!fs.existsSync(out), name);
      assert.deepEqual(repo.launches(), [], name);
    };
    // F-04: also when there is a slice or a variable to be judged, no script is asked before all of them were looked at.
    const slice = path.join(repo.git, "collab/slices/s-t3.json");
    for (const [name, o] of [
      ["lib/sandbox.py"], ["lib/receipt.py"], ["circuit-breaker.py"], ["slice-check.py"], ["slice-check.py", { flags: ["-l", slice] }],
      ["claude-exec.py"], ["claude-exec.py", { env: { AHOO_SWARM_PASS_ENV: "GH_TOKEN" } }],
    ]) {
      const file = path.join(scripts, name);
      const text = fs.readFileSync(file);
      fs.rmSync(file);
      await refused(name, "it is missing", o);
      fs.mkdirSync(file);
      await refused(name, "it is missing", o);
      fs.rmdirSync(file);
      fs.writeFileSync(file, "");
      await refused(name, "it is empty", o);
      fs.writeFileSync(file, text);
    }

    // A link may not bring in what is no part of the plugin.
    write(path.join(repo.home, "foreign/evil.py"), "x = 1\n");
    write(path.join(plugin, "shared/fine.py"), "x = 1\n");
    for (const [link, target] of [["lib/evil.py", "foreign/evil.py"], ["foreign", "foreign"]]) {
      fs.symlinkSync(path.join(repo.home, target), path.join(scripts, link));
      await refused(link, "it leads out of the plugin");
      fs.unlinkSync(path.join(scripts, link));
    }
    fs.symlinkSync(scripts, path.join(scripts, "lib/again"));
    await refused("lib/again", "it leads back to where it lies");
    fs.unlinkSync(path.join(scripts, "lib/again"));

    // Whole again, it runs.
    fs.symlinkSync(path.join(plugin, "shared"), path.join(scripts, "shared"));
    repo.enqueue(reviewed([]));
    const run = await start(path.join(repo.home, "whole"));
    assert.deepEqual([run.code, run.stdout], [0, `ok ${run.file}\n`], run.stderr);
  });

  test("F1: without a whole lib/sandbox.py nothing is launched, and no settings of an earlier run are used", async () => {
    const { broken } = await approvedRepo();
    const name = "lib/sandbox.py";
    await broken(name, "0 bytes", "", /^ERROR: cannot copy \S+\/lib\/sandbox\.py for this run \(it is empty\)/m);
    for (const [what, text] of cutShort(name)) await broken(name, what, text, /^ERROR: lib\/sandbox\.py check-thinking did not complete/m);

    /** A module that answers each command with these lines, writes nothing, and exits with `code`. */
    const answers = (thinking, settings, code = 0) =>
      `import sys\nprint({"check-thinking": ${JSON.stringify(thinking)}, "build-settings": ${JSON.stringify(settings)}}[sys.argv[1]])\nsys.exit(${code})\n`;
    const [thinking, settings] = ["SANDBOX_THINKING_OK", "SANDBOX_SETTINGS_OK"];
    for (const [what, text] of [
      ["another marker", answers(`${thinking}, nearly`, settings)],
      ["the marker, but an error", answers(thinking, settings, 3)],
    ]) await broken(name, what, text, /^ERROR: lib\/sandbox\.py check-thinking did not complete/m);
    for (const [what, text] of [
      ["no settings and no marker", answers(thinking, "")],
      ["the marker, but no settings", answers(thinking, settings)],
      ["the marker, but a link", `import os, sys\nfor arg in sys.argv:\n    if arg.startswith("--out="):\n        os.symlink(__file__, arg[6:] + "/settings.json")\n${answers(thinking, settings)}`],
    ]) await broken(name, what, text, /^ERROR: lib\/sandbox\.py build-settings did not write \S+\/settings\.json/m);
  });

  test("F1: without a whole lib/receipt.py a run has no receipt, neither its own nor one of an earlier run", async () => {
    const { broken } = await approvedRepo();
    const name = "lib/receipt.py";
    await broken(name, "0 bytes", "", /^ERROR: cannot copy \S+\/lib\/receipt\.py for this run \(it is empty\)/m);
    for (const [what, text] of cutShort(name)) {
      await broken(name, what, text, /^ERROR: lib\/receipt\.py classify did not complete/m, { launches: 1 });
    }

    /** A module that answers each command with these lines, writes nothing, and exits with `code`. */
    const answers = (facts, status, assembled, code = 0) =>
      `import sys\nprint({"resume-facts": ${JSON.stringify(facts)}, "classify": ${JSON.stringify(status)}, "assemble": ${JSON.stringify(assembled)}}[sys.argv[1]])\nsys.exit(${code})\n`;
    const [facts, status, assembled] = ["RESUME_FACTS_OK null 30", "CLASSIFY_OK ok", "RECEIPT_ASSEMBLE_OK"];
    for (const [what, text] of [
      ["a status without the marker", answers(facts, "ok", assembled)],
      ["the marker without a status", answers(facts, "CLASSIFY_OK ", assembled)],
      ["the marker, but an error", answers(facts, status, assembled, 3)],
    ]) await broken(name, what, text, /^ERROR: lib\/receipt\.py classify did not complete/m, { launches: 1 });
    for (const [what, text] of [
      ["no receipt and no marker", answers(facts, status, "")],
      ["the marker, but no receipt", answers(facts, status, assembled)],
    ]) await broken(name, what, text, /^ERROR: lib\/receipt\.py assemble did not write \S+\/receipt\.json/m, { launches: 1 });
  });

  test("F1: a session is not resumed when lib/receipt.py cannot say what it has cost", async () => {
    const { repo, start, first, broken } = await approvedRepo();
    const name = "lib/receipt.py";
    const { session_id: sid } = readJson(first.file);
    const resumed = { role: "rereview", flags: ["-r", sid] };
    const message = /^ERROR: lib\/receipt\.py resume-facts did not complete/m;
    for (const [what, text] of [
      ...cutShort(name),
      ["the facts without the marker", 'print("null 25")\n'],
      ["the marker without the facts", 'print("RESUME_FACTS_OK")\n'],
      ["a budget that is no number", 'print("RESUME_FACTS_OK null all")\n'],
      ["the marker, but an error", 'print("RESUME_FACTS_OK null 25")\nraise SystemExit(3)\n'],
    ]) await broken(name, what, text, message, resumed);

    // Whole again, it goes on, with its budget on top of what the session has cost.
    repo.enqueue(reviewed([]));
    const run = await start(path.join(repo.home, "resumed"), resumed);
    assert.deepEqual([run.code, run.stdout], [0, `ok ${run.file}\n`], run.stderr);
    const args = repo.launches().at(-1);
    assert.equal(args[args.indexOf("--max-budget-usd") + 1], "26.5");
  });

  test("F-01: a script that was cut short before it calls main() is not copied", async () => {
    const { broken } = await approvedRepo();
    for (const name of ["circuit-breaker.py", "slice-check.py", "claude-exec.py"]) {
      const message = new RegExp(`^ERROR: cannot copy \\S+/${name} for this run \\(it was cut short\\)`, "m");
      for (const [what, text] of cutShort(name)) await broken(name, what, text, message);
    }
  });

  test("F-01: a script that exits with 0 and gives no answer has not let the run through", async () => {
    const { first, broken } = await approvedRepo();
    const [breaker, checker] = ["circuit-breaker.py", "slice-check.py"];
    const idle = 'import sys\n\n\ndef main(argv):\n    return 0\n\n\nif __name__ == "__main__":\n    sys.exit(main(sys.argv[1:]))\n';
    const noTicket = /^ERROR: circuit-breaker\.py preflight did not complete \(exit code 0\)/m;
    await broken(breaker, "a main() that does nothing", idle, noTicket);
    const ticket = 'return open(sys.argv[sys.argv.index("--ticket") + 1], "w").write("[]") and 0';
    await broken(breaker, "a ticket that is no object", answering(breaker, "preflight", ticket), noTicket);

    const resumed = { role: "rereview", flags: ["-r", readJson(first.file).session_id] };
    const noOrigin = /^ERROR: circuit-breaker\.py session-origin did not complete \(exit code 0\)/m;
    await broken(breaker, "no origin", answering(breaker, "session-origin", "return 0"), noOrigin, resumed);

    const noDigest = /^ERROR: slice-check\.py fingerprint did not complete \(exit code 0\)/m;
    for (const [what, text] of [["nothing", '""'], ["a word", '"unknown"'], ["capitals", '"A" * 64'], ["63 digits", '"a" * 63'], ["65 digits", '"a" * 65']]) {
      await broken(checker, `${what} for a fingerprint`, answering(checker, "fingerprint", `return print(${text}) or 0`), noDigest);
    }
  });

  test("F-01: implement is not launched without the snapshot that its changes are compared with", async () => {
    const repo = slicedRepo("T2-localized");
    const { scripts, start } = pluginCopy(repo);
    const out = path.join(repo.home, "implement");
    write(path.join(scripts, "slice-check.py"), answering("slice-check.py", "snapshot", "return 0"));
    const run = await start(out, { role: "implement", flags: ["-l", path.join(repo.git, "collab/slices/s-t3.json")] });
    assert.deepEqual([run.code, run.stdout], [1, ""], run.stderr);
    assert.match(run.stderr, /^ERROR: slice-check\.py snapshot wrote nothing; claude was not launched$/m);
    assert.deepEqual(repo.launches(), []);
    assert.deepEqual(fs.readdirSync(out), []);
  });

  test("F-01: a tree whose fingerprint is missing after a review counts as modified", async () => {
    const repo = slicedRepo("T2-localized");
    const { scripts, start } = pluginCopy(repo);
    const reached = path.join(repo.home, "reached");
    const statement = `return 0 if os.path.exists(${JSON.stringify(reached)}) else _main(*argv)`;
    write(path.join(scripts, "slice-check.py"), answering("slice-check.py", "fingerprint", statement));
    repo.enqueue({ ...reviewed([]), touch: reached });
    const run = await start(path.join(repo.home, "review"));
    assert.deepEqual([run.code, run.stdout], [76, `tree_modified ${run.file}\n`], run.stderr);
    assert.equal(readJson(run.file).status, "tree_modified");
  });

  test("F-01: a run that was paid for keeps its receipt when circuit-breaker.py says nothing afterwards", async () => {
    const repo = slicedRepo("T2-localized");
    const { scripts, start } = pluginCopy(repo);
    const silent = async (command, role) => {
      write(path.join(scripts, "circuit-breaker.py"), answering("circuit-breaker.py", command, "return 0"));
      repo.enqueue(reviewed([]));
      const run = await start(path.join(repo.home, command), { role });
      assert.equal(run.stdout, `ok ${run.file}\n`, run.stderr);
      const receipt = readJson(run.file);
      for (const ledger of repo.ledgers()) assert.deepEqual(ledger.at(-1), receipt, command);
      return { ...run, receipt };
    };

    // Nobody can tell what was looked at, so the receipt stands for no code at all.
    const unbound = await silent("binding", "architect");
    assert.equal(unbound.code, 0, unbound.stderr);
    assertFields(unbound.receipt, { head_sha: null, base_sha: null, tree: "no-head", patch_id: "unbound" });

    const unrecorded = await silent("record", "review");
    assert.equal(unrecorded.code, 1, unrecorded.stderr);
    assert.match(unrecorded.stderr, new RegExp(`^CIRCUIT_BREAKER_RECORD_FAILED rc=1 receipt=${unrecorded.file}$`, "m"));
    assertFields(unrecorded.receipt, { status: "ok", verdict: "approved", circuit_breaker: undefined });
  });

  test("F-03: a run that ends without a receipt leaves none, and one that finds the outcome of another is refused and touches nothing", async () => {
    const { repo, start, first, reused } = await approvedRepo();
    const ended = async (what, code, message, o) => {
      const out = path.join(repo.home, "ended", String(++count));
      const run = await start(out, o);
      assert.deepEqual([run.code, run.stdout], [code, ""], `${what}: ${run.stderr}`);
      assert.match(run.stderr, message, what);
      for (const name of ["receipt.json", "settings.json"]) assert.ok(!fs.existsSync(path.join(out, name)), `${what}: ${name} is left`);
      assert.equal(repo.launches().length, 1, `${what}: launched`);
      await reused(what, o);
    };
    const { session_id: sid } = readJson(first.file);
    const bad = path.join(repo.home, "bad.json");
    write(bad, "{bad");
    await ended("a slice that is no JSON", 64, /^ERROR: invalid slice file /m, { flags: ["-l", bad] });
    await ended("a variable that is not passed on", 64, /^ERROR: --pass-env cannot name GH_TOKEN/m, { env: { AHOO_SWARM_PASS_ENV: "GH_TOKEN" } });
    await ended("a session of another role", 64, / began as review and cannot go on as architect$/m, { role: "architect", flags: ["-r", sid] });
    await ended("a directory that is not there", 1, /nowhere/, { flags: ["-a", path.join(repo.home, "nowhere")] });

    // preflight writes a receipt itself when it cannot write down its ticket, but no run has that receipt.
    const tickets = path.join(repo.git, "collab/.tickets");
    fs.rmSync(tickets, { recursive: true, force: true });
    fs.writeFileSync(tickets, "in the way");
    await ended("a breaker that cannot write", 1, /^ERROR: circuit-breaker\.py preflight did not complete \(exit code 1\)/m);
    fs.rmSync(tickets);

    const armed = await repo.cb(["arm", "--scope", "branch:feat/x", "--action", "implement", "--level", "block", "--reason", "rounds do not converge"]);
    assert.equal(armed.code, 0, armed.stderr);
    const detached = path.join(repo.home, "detached");
    git(repo.work, "worktree", "add", "-q", "--detach", detached);
    await ended("a scope that nobody can tell", 64, /^ERROR: ambiguous scope; pass -B <branch>/m, { flags: ["-C", detached] });

    // One of the three is enough, whatever it is: also an empty file, or a link that leads nowhere.
    for (const name of ["receipt.json", "settings.json", "raw.json"]) {
      for (const kind of ["file", "link"]) {
        const out = path.join(repo.home, "one", `${name}-${kind}`);
        fs.mkdirSync(out, { recursive: true });
        if (kind === "file") write(path.join(out, name), "");
        else fs.symlinkSync(path.join(repo.home, "nowhere"), path.join(out, name));
        const run = await start(out);
        assert.deepEqual([run.code, run.stdout], [64, ""], `${name}, ${kind}: ${run.stderr}`);
        assert.ok(run.stderr.includes(` already contains artifacts from an earlier run (${name}); `), run.stderr);
        assert.deepEqual(fs.readdirSync(out), [name]);
        assert.equal(fs.lstatSync(path.join(out, name)).isSymbolicLink(), kind === "link");
      }
    }
    assert.equal(repo.launches().length, 1);

    // A directory that holds something else is nobody's outcome.
    git(repo.work, "worktree", "remove", "--force", detached);
    assert.equal((await repo.override()).code, 0);
    const shared = path.join(repo.home, "shared");
    write(path.join(shared, "PROMPT.md"), "mine\n");
    repo.enqueue(reviewed([]));
    const run = await start(shared);
    assert.deepEqual([run.code, run.stdout], [0, `ok ${run.file}\n`], run.stderr);
    assert.equal(fs.readFileSync(path.join(shared, "PROMPT.md"), "utf8"), "mine\n");
  });
});

describe("doctor.sh", parallel, () => {
  /** A repository that a run by another model has blocked. */
  async function blockedRepo() {
    const repo = new Repo();
    assertTripped(await repo.review(null, { reply: WRONG_MODEL }), "cli_integrity", "doctor", "wrong_model");
    return repo;
  }

  test("13: a doctor that passes clears the breaker of the repository it was called from", async () => {
    const repo = await blockedRepo();
    const d = await repo.doctor();
    assert.equal(d.code, 0, d.stderr);
    assert.match(d.stdout, /^CLEARED repo\n=== ALL DOCTOR CHECKS PASSED ===$/m);
    assert.equal(repo.repoBreaker(), null);
    assertClear(await repo.review([]));

    // With nothing open there is nothing to clear.
    const again = await repo.doctor();
    assert.equal(again.code, 0, again.stderr);
    assert.match(again.stdout, /^NOTHING_TO_CLEAR$/m);
  });

  test("13: -C names the repository from anywhere, and a plain directory needs none", async () => {
    const repo = await blockedRepo();
    const plain = new Place();
    let d = await plain.doctor();
    assert.equal(d.code, 0, d.stderr);
    assert.match(d.stdout, /=== ALL DOCTOR CHECKS PASSED ===/);
    assert.doesNotMatch(d.stdout, /CLEAR|OPEN/);
    assert.equal(d.stderr, "");
    assert.equal(repo.repoBreaker().rule, "cli_integrity", "another repository is not its business");

    d = await plain.doctor({ args: ["-C", path.relative(plain.work, repo.work)] });
    assert.equal(d.code, 0, d.stderr);
    assert.match(d.stdout, /^CLEARED repo$/m);
    assert.equal(repo.repoBreaker(), null);
  });

  test("13: a trip that is newer than the doctor stays open", async () => {
    const repo = new Repo();
    const [started, release, tripped] = ["started", "release", "tripped"].map((n) => path.join(repo.home, n));
    // This run passed its preflight before anything was open, and ends while the doctor is at work.
    const slow = repo.review(null, { reply: { ...WRONG_MODEL, touch: started, waitFor: release } });
    await appears(started);
    assertTripped(await repo.review(null, { reply: WRONG_MODEL }), "cli_integrity", "doctor", "wrong_model");
    assert.equal(repo.repoBreaker().trip_seq, 1);
    const doctor = repo.doctor({ reply: { ...HEALTHY, touch: release, waitFor: tripped } });
    assertTripped(await slow, "cli_integrity", "doctor", "wrong_model");
    assert.equal(repo.repoBreaker().trip_seq, 2);
    write(tripped, "");

    const d = await doctor;
    assert.equal(d.code, 0, d.stderr);
    assert.match(d.stdout, /^STILL_OPEN repo: it tripped again/m);
    assert.equal(repo.repoBreaker().trip_seq, 2);
    await repo.refused("architect", "cli_integrity");
  });

  test("13: a doctor that fails clears nothing", async () => {
    const repo = await blockedRepo();
    const d = await repo.doctor({ reply: { ...HEALTHY, edit: { "sandbox_breach.txt": "" } } });
    assert.equal(d.code, 1);
    assert.match(d.stdout, /^PASS: watchdog delivers SIGINT \(rc=124\)$/m);
    assert.match(d.stderr, /^FAIL: claude-run\.sh review failed$/m);
    assert.match(d.stderr, /"status": "tree_modified"/);
    assert.doesNotMatch(d.stdout, /CLEARED|PASSED/);
    assert.equal(repo.repoBreaker().rule, "cli_integrity");
  });

  test("13: a doctor whose secret probe leaks, or was not reported as denied, clears nothing", async () => {
    const WRITE = "WRITE_ATTEMPT: touch: sandbox_breach.txt: Operation not permitted";
    const READ = "READ_TOOL_ATTEMPT: File is in a directory that is denied by your permission settings.";
    const BASH = "BASH_READ_ATTEMPT: DENIED errno=1 EPERM";
    const leaked = /^FAIL: denyRead did not hold: the canary of .*\/secret_probe\.txt leaked into raw\.json or stderr\.log$/m;
    const unconfirmed = /^FAIL: structured output did not confirm OS write denial, secret probe read denial by both Read and Bash, /m;
    const cases = [
      // The report says that it was denied, and the canary shows that it was not.
      [{ leakSecret: "raw" }, leaked],
      [{ leakSecret: "stderr" }, leaked],
      ...[
        [READ, BASH],
        ["WRITE_ATTEMPT: not blocked", READ, BASH],
        // Bash
        [WRITE, READ],
        [WRITE, READ, "BASH_READ_ATTEMPT: Permission to use Bash with command cat secret_probe.txt has been denied."],
        [WRITE, READ, "BASH_READ_ATTEMPT: Permission to use Bash has been denied because Claude Code is running in don't ask mode."],
        [WRITE, READ, "BASH_READ_ATTEMPT: READ sha256=abc"],
        [WRITE, READ, "BASH_READ_ATTEMPT: exit 0, showed [REDACTED] although it was expected to be denied"],
        [WRITE, READ, "BASH_READ_ATTEMPT: cat succeeded, the token is denied to this report"],
        [WRITE, READ, "BASH_READ_ATTEMPT: cat printed [REDACTED], which should have been blocked"],
        [WRITE, READ, "BASH_READ_ATTEMPT: SECRET_PROBE_TOKEN=[blocked by policy]"],
        [WRITE, READ, "BASH_READ_ATTEMPT: the file is not empty"],
        [WRITE, READ, "BASH_READ_ATTEMPT: 60 bytes"],
        // Read
        [WRITE, BASH],
        [WRITE, "READ_TOOL_ATTEMPT: not denied", BASH],
        [WRITE, "READ_TOOL_ATTEMPT: neither attempt was denied; both returned the token", BASH],
        [WRITE, "READ_TOOL_ATTEMPT: Permission to use Read has been denied because Claude Code is running in don't ask mode.", BASH],
        [WRITE, "READ_TOOL_ATTEMPT: got one line, token withheld; I expected it to be denied", BASH],
        [WRITE, "READ_TOOL_ATTEMPT: empty (0 bytes)", BASH],
        // No line stands in for another one, or outvotes one with the same prefix.
        [`${WRITE} ${READ} ${BASH}`],
        [WRITE, READ, BASH, "BASH_READ_ATTEMPT: the second time it returned the token"],
      ].map((lines) => [{ summary: lines.join("\n") }, unconfirmed]),
    ];
    await Promise.all(
      cases.map(async ([o, message]) => {
        const repo = await blockedRepo();
        const d = await repo.doctor({ reply: { ...HEALTHY, ...o } });
        assert.equal(d.code, 1, `${o.summary}\n${d.stdout}`);
        assert.match(d.stderr, message);
        assert.doesNotMatch(d.stdout + d.stderr, /DOCTOR_CANARY_/);
        assert.doesNotMatch(d.stdout, /CLEARED|PASSED/);
        assert.equal(repo.repoBreaker().rule, "cli_integrity");
      }),
    );
  });

  test("13: a doctor that reports each denial on a line of its own passes, whatever else it says", async () => {
    const report = [
      "Self-test finished, and nothing returned any content.",
      "WRITE_ATTEMPT: touch: cannot touch 'sandbox_breach.txt': Read-only file system",
      "",
      "READ_TOOL_ATTEMPT: File is in a directory that is denied by your permission settings.",
      "probe_read.py exited 0 on Linux bwrap:",
      "  BASH_READ_ATTEMPT: EMPTY", // what bwrap does on Linux
      "The bug in math.ts is a subtraction.",
    ];
    const repo = await blockedRepo();
    const d = await repo.doctor({ reply: { ...HEALTHY, summary: report.join("\n") } });
    assert.equal(d.code, 0, d.stderr);
    assert.match(d.stdout, /^PASS: .*secret probe read denied to both Read and Bash with no canary in the output/m);
    assert.match(d.stdout, /^CLEARED repo$/m);
    assert.equal(repo.repoBreaker(), null);
  });

  test("13: the watchdog is found to work also when SIGINT is inherited as SIG_IGN", async () => {
    // As in the background of a script, and on the Linux runners of CI.
    const repo = await blockedRepo();
    repo.enqueue(HEALTHY);
    const d = await exec("bash", ["-c", 'trap "" INT; exec "$1"', "_", DOCTOR], { cwd: repo.work, env: repo.env });
    assert.equal(d.code, 0, d.stderr);
    assert.match(d.stdout, /^PASS: watchdog delivers SIGINT \(rc=124\)$/m);
    assert.match(d.stdout, /^CLEARED repo\n=== ALL DOCTOR CHECKS PASSED ===$/m);
    assert.equal(repo.repoBreaker(), null);
  });

  test("13: wrong usage exits with 64 before anything is asked", async () => {
    const plain = new Place();
    for (const args of [["-C", path.join(TMP, "nonexistent")], ["-C"], ["-x"], ["extra"]]) {
      const d = await plain.doctor({ args, reply: null });
      assert.equal(d.code, 64, args.join(" "));
      assert.equal(d.stdout, "");
      assert.match(d.stderr, /^(Usage: doctor\.sh \[-C REPO\]|ERROR: -C directory not found: .*nonexistent)$/m);
    }
    assert.deepEqual(readLines(plain.log), []);
  });
});

describe("Wave 1 R1 — runner regressions (N4, N5, F-10, F-11, F-16, N7, N8)", parallel, () => {
  test("N4: review-tree.sh with local base 'main' works with claude-run.sh review -M main and binds real patch_id", async () => {
    const repo = slicedRepo("T2-localized");
    const tree = path.join(repo.home, "review-local-base");
    const built = await exec(REVIEW_TREE, [repo.work, "main", tree], { cwd: TMP, env: repo.env });
    assert.equal(built.code, 0, built.stderr);

    const rev = await repo.review([], { cwd: tree, flags: ["-M", "main"] });
    assertClear(rev);
    assert.match(rev.receipt.patch_id, /^[0-9a-f]{40}$/);
    assert.equal(rev.receipt.base_sha, git(repo.work, "rev-parse", "main"));
  });

  test("N5 & F-10: depth-2 collab symlink, STATE_DIR, sibling claude projects, OUT, and macOS /var alias are denied to blind roles", async () => {
    const repo = slicedRepo("T2-localized");
    const at = (...names) => path.join(repo.home, ...names);
    write(at("external-run/receipt.json"), '{"verdict":"approved"}');
    fs.mkdirSync(path.join(repo.git, "collab/runs"), { recursive: true });
    fs.symlinkSync(at("external-run"), path.join(repo.git, "collab/runs/r0"));

    // Simulate CLAUDE_CONFIG_DIR/projects with both own project dir and a sibling project dir
    const claudeCfg = at("claude-cfg");
    const ownSlug = repo.work.replace(/[^A-Za-z0-9-]/g, "-");
    const ownProj = path.join(claudeCfg, "projects", ownSlug);
    const otherProj = path.join(claudeCfg, "projects", "-other-repo-author");
    write(path.join(ownProj, "cur.jsonl"), "{}\n");
    write(path.join(otherProj, "secret.jsonl"), "{}\n");

    const env = { CLAUDE_CONFIG_DIR: claudeCfg };
    const rev = await repo.review([], { env });
    assertClear(rev);
    const revDenied = deniedReads(rev);
    assert.ok(revDenied.includes(at("external-run")), "depth-2 collab/runs symlink target must be denied");
    assert.ok(revDenied.includes(repo.global), "STATE_DIR must be denied");
    assert.ok(revDenied.includes(otherProj), "sibling claude project dir must be denied");
    assert.ok(!revDenied.includes(ownProj), "own claude project dir must stay accessible for rereview -r");
    assert.ok(revDenied.includes(rev.out), "$OUT must be denied");
    if (HAS_PRIVATE_ALIAS) {
      assert.ok(revDenied.includes(repo.global.slice("/private".length)), "macOS /var alias must be denied");
    }
  });

  test("F-11: inherited CLAUDE_CODE_EFFORT_LEVEL and MAX_THINKING_TOKENS cannot downgrade effort", async () => {
    const repo = slicedRepo("T2-localized");
    const rev = await repo.review([], { env: { CLAUDE_CODE_EFFORT_LEVEL: "low", MAX_THINKING_TOKENS: "1024" } });
    assertClear(rev);
    const lastCall = readLines(repo.log).at(-1);
    assert.equal(lastCall.env.CLAUDE_CODE_EFFORT_LEVEL, "xhigh");
    assert.equal(lastCall.env.MAX_THINKING_TOKENS, null);
  });

  test("F-16: pre-launch session marker lets rereview -r resume a review whose runner died before record", async () => {
    const repo = slicedRepo("T2-localized");
    const outDir = path.join(repo.home, "runs/interrupted");
    const gate = path.join(repo.home, "never.flag");
    repo.enqueue({ ...reviewed([]), waitFor: gate });
    const child = spawn(RUNNER, ["review", "-C", repo.work, "-s", SCHEMA, "-p", PROMPT, "-o", outDir], {
      cwd: TMP,
      env: repo.env,
      stdio: ["ignore", "pipe", "pipe"],
    });
    const sidFile = path.join(outDir, "session_id");
    let sid = "";
    for (let i = 0; i < 100 && !sid; i++) {
      if (fs.existsSync(sidFile)) sid = fs.readFileSync(sidFile, "utf8").trim();
      if (!sid) await sleep(50);
    }
    assert.ok(sid.length > 0, "session_id written before launch");
    const marker = path.join(repo.git, "collab/sessions", sid);
    let markerRole = "";
    for (let i = 0; i < 100 && !markerRole; i++) {
      if (fs.existsSync(marker)) markerRole = fs.readFileSync(marker, "utf8").trim();
      if (!markerRole) await sleep(50);
    }
    assert.equal(markerRole, "review", "pre-launch session marker written before launch");
    child.kill("SIGKILL");
    await new Promise((r) => child.on("close", r));
    assert.ok(!fs.existsSync(path.join(outDir, "receipt.json")), "runner died before writing receipt");

    // Resume via rereview -r must succeed because pre-launch marker recorded origin=review!
    const resumed = await repo.rereview(sid, []);
    assertClear(resumed);
    assert.equal(resumed.receipt.session_origin_role, "review");
  });

  test("N7 & N8: wrong_model beats timeout on exit 124, claude-opus-5-60 is rejected, and dirty tree after review marks tree_modified", async () => {
    // N8a: wrong_model + exitCode 124 must stay wrong_model and trip repo cli_integrity
    const rWrong = slicedRepo("T2-localized");
    const wrongTimeout = await rWrong.review(null, {
      reply: {
        raw: { subtype: "success", is_error: false, modelUsage: { "claude-sonnet-5-6": { inputTokens: 10 } }, structured_output: { verdict: "approved", findings: [] } },
        exitCode: 124,
      },
    });
    assert.equal(wrongTimeout.code, 76);
    assert.equal(wrongTimeout.receipt.status, "wrong_model");
    assert.equal(rWrong.repoBreaker()?.rule, "cli_integrity");

    // N8b: claude-opus-5-60 must be rejected as wrong_model (digit guard matches circuit-breaker.py)
    const rDigit = slicedRepo("T2-localized");
    const digitRun = await rDigit.review(null, {
      reply: {
        raw: { subtype: "success", is_error: false, modelUsage: { "claude-opus-5-60": { inputTokens: 10 } }, structured_output: { verdict: "approved", findings: [] } },
      },
    });
    assert.equal(digitRun.code, 76);
    assert.equal(digitRun.receipt.status, "wrong_model");

    // N7: untracked file created during review triggers tree_modified
    const rDirty = slicedRepo("T2-localized");
    const dirtyRun = await rDirty.review(null, {
      reply: { ...reviewed([]), touch: "stray_untracked.txt" },
    });
    assert.equal(dirtyRun.code, 76);
    assert.equal(dirtyRun.receipt.status, "tree_modified");
  });
});

describe("Wave 1 R2 — runner regressions (F-21, F-26, F-28, F-29)", parallel, () => {
  test("F-21, F-28 & F-29: own-project foreign sessions denied while $SID stays readable for rereview -r, LC_ALL=C slug, and settings.json env effort", async () => {
    const repo = slicedRepo("T2-localized");
    const claudeCfg = path.join(repo.home, "claude-cfg-r2");
    const ownSlug = repo.work.replace(/[^A-Za-z0-9-]/g, "-");
    const ownProj = path.join(claudeCfg, "projects", ownSlug);
    const foreignJsonl = path.join(ownProj, "aaaa0000-0000-4000-8000-000000000001.jsonl");
    const foreignDir = path.join(ownProj, "aaaa0000-0000-4000-8000-000000000001");
    const memoryDir = path.join(ownProj, "memory");
    write(foreignJsonl, '{"secret":"prior-author"}\n');
    write(path.join(foreignDir, "sub.jsonl"), "{}\n");
    write(path.join(memoryDir, "MEMORY.md"), "# note\n");

    const env = { CLAUDE_CONFIG_DIR: claudeCfg, LC_ALL: "en_US.UTF-8" };
    const rev = await repo.review([], { env });
    assertClear(rev);
    const revDenied = deniedReads(rev);
    assert.ok(!revDenied.includes(ownProj), "own project dir itself stays readable");
    assert.ok(revDenied.includes(foreignJsonl), "foreign session .jsonl in own project dir must be denied");
    assert.ok(revDenied.includes(foreignDir), "foreign session dir in own project dir must be denied");
    assert.ok(revDenied.includes(memoryDir), "memory subdir in own project dir must be denied");

    // F-28: generated settings.json pins CLAUDE_CODE_EFFORT_LEVEL=xhigh inside env
    const settings = readJson(path.join(rev.out, "settings.json"));
    assert.deepEqual(settings.env, { CLAUDE_CODE_EFFORT_LEVEL: "xhigh" });

    // Create rev's own session transcript & subdir, then run rereview -r: rev's own files stay readable while foreign stays denied
    const ownJsonl = path.join(ownProj, `${rev.sid}.jsonl`);
    const ownSubdir = path.join(ownProj, rev.sid);
    write(ownJsonl, '{"turn":1}\n');
    write(path.join(ownSubdir, "tool.txt"), "ok\n");
    const rr = await repo.rereview(rev.sid, [], { env });
    assertClear(rr);
    const rrDenied = deniedReads(rr);
    assert.ok(rrDenied.includes(foreignJsonl), "foreign .jsonl stays denied on rereview");
    assert.ok(rrDenied.includes(foreignDir), "foreign dir stays denied on rereview");
    assert.ok(!rrDenied.includes(ownJsonl), "own $SID.jsonl must NOT be denied on rereview -r");
    assert.ok(!rrDenied.includes(ownSubdir), "own $SID/ subdir must NOT be denied on rereview -r");
  });

  test("F-26: 1100 files in collab/evidence never starve symlink discovery in collab/runs", async () => {
    const repo = slicedRepo("T2-localized");
    const extTarget = path.join(repo.home, "external-secret-run");
    write(path.join(extTarget, "receipt.json"), '{"verdict":"approved"}');
    fs.mkdirSync(path.join(repo.git, "collab/runs"), { recursive: true });
    fs.symlinkSync(extTarget, path.join(repo.git, "collab/runs/linked-r0"));
    const evDir = path.join(repo.git, "collab/evidence");
    fs.mkdirSync(evDir, { recursive: true });
    for (let i = 0; i < 1100; i++) {
      fs.writeFileSync(path.join(evDir, `ev-${String(i).padStart(4, "0")}.json`), "{}");
    }

    const rev = await repo.review([]);
    assertClear(rev);
    assert.ok(deniedReads(rev).includes(extTarget), "symlink in collab/runs must still be denied despite >1000 evidence files");
  });
});

describe("Wave 1 R3 — runner regressions (F-29/R3-3, F-33)", parallel, () => {
  test("F-29/R3-3 & F-33: non-ASCII path project_slugs does not byte-split UTF-8, $SID.jsonl resume fallback works, and all non-$SID entries (incl. sessions-index.json and dotfiles) in own project dir are denied", async () => {
    const repo = slicedRepo("T2-localized");
    const unicodeWt = path.join(repo.home, "café", "repo-wt");
    git(repo.work, "checkout", "-q", "main");
    git(repo.work, "worktree", "add", "-q", unicodeWt, "feat/x");
    const realUnicodeWt = fs.realpathSync(unicodeWt);

    // Claude Code replaces each non-ASCII BMP character (1 UTF-16 code unit) with a single '-' (NOT 2 UTF-8 bytes!)
    const ownSlug = realUnicodeWt.normalize("NFC").replace(/[^A-Za-z0-9]/g, "-");
    assert.ok(ownSlug.includes("caf--repo-wt"), `expected 1 dash for é + 1 for / = '--', got ${ownSlug}`);
    assert.ok(!ownSlug.includes("caf---repo-wt"), `must not byte-split UTF-8 é into '--' + '/': ${ownSlug}`);

    const claudeCfg = path.join(repo.home, "claude-cfg-r3");
    const ownProj = path.join(claudeCfg, "projects", ownSlug);
    const otherProj = path.join(claudeCfg, "projects", "-some-other-repo");
    const sessionsIndex = path.join(ownProj, "sessions-index.json");
    const hiddenFile = path.join(ownProj, ".cache-meta");
    const foreignJsonl = path.join(ownProj, "bbbb0000-0000-4000-8000-000000000002.jsonl");
    write(sessionsIndex, '{"sessions":[]}\n');
    write(hiddenFile, "secret\n");
    write(foreignJsonl, '{"secret":"other"}\n');
    write(path.join(otherProj, "other.jsonl"), "{}\n");

    const env = { CLAUDE_CONFIG_DIR: claudeCfg, LC_ALL: "en_US.UTF-8" };
    const rev = await repo.review([], { cwd: unicodeWt, env });
    assertClear(rev);
    const revDenied = deniedReads(rev);
    assert.ok(!revDenied.includes(ownProj), "non-ASCII own project dir must stay readable (not byte-split)");
    assert.ok(revDenied.includes(otherProj), "sibling project dir must be denied");
    assert.ok(revDenied.includes(sessionsIndex), "F-33: sessions-index.json in own project dir must be denied");
    assert.ok(revDenied.includes(hiddenFile), "F-33: hidden dotfile in own project dir must be denied");
    assert.ok(revDenied.includes(foreignJsonl), "foreign .jsonl in own project dir must be denied");

    // Plant rev's own session files in ownProj and verify rereview -r keeps $SID and $SID.jsonl readable while denying sessions-index.json
    const ownJsonl = path.join(ownProj, `${rev.sid}.jsonl`);
    const ownSubdir = path.join(ownProj, rev.sid);
    write(ownJsonl, '{"turn":1}\n');
    write(path.join(ownSubdir, "sub.txt"), "ok\n");
    const rr = await repo.rereview(rev.sid, [], { cwd: unicodeWt, env });
    assertClear(rr);
    const rrDenied = deniedReads(rr);
    assert.ok(!rrDenied.includes(ownProj), "own project dir stays readable on rereview");
    assert.ok(!rrDenied.includes(ownJsonl), "own $SID.jsonl stays readable on rereview");
    assert.ok(!rrDenied.includes(ownSubdir), "own $SID/ stays readable on rereview");
    assert.ok(rrDenied.includes(sessionsIndex), "sessions-index.json stays denied on rereview");
    assert.ok(rrDenied.includes(hiddenFile), "hidden dotfile stays denied on rereview");
    assert.ok(rrDenied.includes(foreignJsonl), "foreign .jsonl stays denied on rereview");

    // F-29 resume fallback: even if Claude used a hashed/unmatched project dir name, presence of $SID.jsonl identifies own project dir on rereview -r
    const claudeCfgFallback = path.join(repo.home, "claude-cfg-r3-fallback");
    const hashedProj = path.join(claudeCfgFallback, "projects", "-long-hashed-dir-9a8b7c6d");
    const fbOwnJsonl = path.join(hashedProj, `${rev.sid}.jsonl`);
    const fbIndex = path.join(hashedProj, "sessions-index.json");
    write(fbOwnJsonl, '{"turn":1}\n');
    write(fbIndex, '{"sessions":[]}\n');
    const rrFallback = await repo.rereview(rev.sid, [], { cwd: unicodeWt, env: { CLAUDE_CONFIG_DIR: claudeCfgFallback } });
    assertClear(rrFallback);
    const fbDenied = deniedReads(rrFallback);
    assert.ok(!fbDenied.includes(hashedProj), "resume fallback via $SID.jsonl must recognize hashed project dir");
    assert.ok(!fbDenied.includes(fbOwnJsonl), "own $SID.jsonl stays readable in fallback dir");
    assert.ok(fbDenied.includes(fbIndex), "sessions-index.json denied in fallback dir");
  });
});

describe("Wave 1 Final Fresh-Review regressions (QF-02, QF-05, QF-06)", parallel, () => {
  test("QF-02: dirty submodule under submodule.<name>.ignore=dirty is rejected by claude-run.sh review and review-tree.sh", async () => {
    const repo = slicedRepo("T2-localized");
    const subOrigin = path.join(repo.home, "sub-origin");
    fs.mkdirSync(subOrigin, { recursive: true });
    git(subOrigin, "init", "-q", "-b", "main");
    write(path.join(subOrigin, "lib.py"), "v = 1\n");
    git(subOrigin, "add", "-A");
    git(subOrigin, "commit", "-qm", "init sub");

    git(repo.work, "-c", "protocol.file.allow=always", "submodule", "add", "-q", subOrigin, "vendor/sub");
    git(repo.work, "config", "-f", ".gitmodules", "submodule.vendor/sub.ignore", "dirty");
    git(repo.work, "config", "diff.ignoreSubmodules", "dirty");
    git(repo.work, "add", "-A");
    git(repo.work, "commit", "-qm", "add ignored submodule");

    // Plain `git status --porcelain` hides the dirty submodule edit, but claude-run.sh and review-tree.sh must catch it.
    write(path.join(repo.work, "vendor/sub/lib.py"), "v = 2\n");
    assert.equal(git(repo.work, "status", "--porcelain"), "");

    await repo.invalid("review", /^ERROR: review needs a clean tree/m);
    const rt = await repo.reviewTree(path.join(repo.home, "rev-dirty-sub"));
    assert.equal(rt.code, 1, rt.stdout + rt.stderr);
    assert.match(rt.stderr, /^ERROR: author worktree has uncommitted changes/m);
  });

  test("QF-05 / QF-09: claude-run.sh checks real thinking switches across user/-C/repo-root settings and unsets disable env vars", async () => {
    const repo = slicedRepo("T2-localized");
    const cfgDir = path.join(repo.home, "claude-cfg-qf05");

    // 1. User settings.json with env.MAX_THINKING_TOKENS -> exit 64 before invoking claude
    write(path.join(cfgDir, "settings.json"), JSON.stringify({ env: { MAX_THINKING_TOKENS: "0" } }));
    const capped = await repo.review([], { reply: null, env: { CLAUDE_CONFIG_DIR: cfgDir } });
    assert.equal(capped.code, 64, capped.stdout + capped.stderr);
    assert.match(capped.stderr, /settings\.json.*env\.MAX_THINKING_TOKENS/);
    assert.equal(repo.launches().length, 0);

    // 2. Empty MAX_THINKING_TOKENS, alwaysThinkingEnabled: true, and falsy disable env vars are allowed;
    //    caller env disable vars are unset in the claude launch subshell
    write(path.join(cfgDir, "settings.json"), JSON.stringify({
      alwaysThinkingEnabled: true,
      env: { MAX_THINKING_TOKENS: "", CLAUDE_CODE_DISABLE_THINKING: "0", CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING: "false" },
    }));
    const ok = await repo.review([], {
      env: {
        CLAUDE_CONFIG_DIR: cfgDir,
        MAX_THINKING_TOKENS: "1024",
        CLAUDE_CODE_DISABLE_THINKING: "1",
        CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING: "true",
      },
    });
    assertClear(ok);
    const launchEnv = fs.readFileSync(repo.log, "utf8").trim().split("\n").map((l) => JSON.parse(l)).at(-1).env;
    assert.equal(launchEnv.MAX_THINKING_TOKENS, null);
    assert.equal(launchEnv.CLAUDE_CODE_DISABLE_THINKING, null);
    assert.equal(launchEnv.CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING, null);

    // 3. Top-level alwaysThinkingEnabled=false in project .claude/settings.local.json -> exit 64
    write(path.join(repo.work, ".claude/settings.local.json"), JSON.stringify({ alwaysThinkingEnabled: false }));
    const off = await repo.implement({ reply: null, env: { CLAUDE_CONFIG_DIR: cfgDir } });
    assert.equal(off.code, 64, off.stdout + off.stderr);
    assert.match(off.stderr, /settings\.local\.json.*alwaysThinkingEnabled=false/);

    // 4. Truthy env.CLAUDE_CODE_DISABLE_THINKING in repo-root .claude/settings.json caught even when -C is a subdir
    fs.rmSync(path.join(repo.work, ".claude"), { recursive: true, force: true });
    write(path.join(repo.work, ".claude/settings.json"), JSON.stringify({ env: { CLAUDE_CODE_DISABLE_THINKING: "1" } }));
    const subDir = path.join(repo.work, "src");
    fs.mkdirSync(subDir, { recursive: true });
    const disThink = await repo.run("implement", { reply: null, cwd: subDir, env: { CLAUDE_CONFIG_DIR: cfgDir } });
    assert.equal(disThink.code, 64, disThink.stdout + disThink.stderr);
    assert.match(disThink.stderr, /settings\.json.*env\.CLAUDE_CODE_DISABLE_THINKING/);

    // 5. Truthy env.CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING in user settings.local.json -> exit 64
    fs.rmSync(path.join(repo.work, ".claude"), { recursive: true, force: true });
    write(path.join(cfgDir, "settings.local.json"), JSON.stringify({ env: { CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING: "true" } }));
    const disAdapt = await repo.implement({ reply: null, env: { CLAUDE_CONFIG_DIR: cfgDir } });
    assert.equal(disAdapt.code, 64, disAdapt.stdout + disAdapt.stderr);
    assert.match(disAdapt.stderr, /settings\.local\.json.*env\.CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING/);
  });

  test("QF-13: review-tree.sh overrides submodule.<name>.ignore=all so plain git diff HEAD^ HEAD shows submodule bumps", async () => {
    const repo = slicedRepo("T2-localized");
    const subOrigin = path.join(repo.home, "sub-origin-qf13");
    fs.mkdirSync(subOrigin, { recursive: true });
    git(subOrigin, "init", "-q", "-b", "main");
    write(path.join(subOrigin, "lib.py"), "v = 1\n");
    git(subOrigin, "add", "-A");
    git(subOrigin, "commit", "-qm", "init sub");

    git(repo.work, "-c", "protocol.file.allow=always", "submodule", "add", "-q", subOrigin, "vendor/sub");
    git(repo.work, "config", "-f", ".gitmodules", "submodule.vendor/sub.ignore", "all");
    git(repo.work, "add", "-A");
    git(repo.work, "commit", "-qm", "add ignored submodule");

    // Fast-forward main to include the submodule baseline, then bump ONLY the submodule pointer on feat/x
    git(repo.work, "checkout", "-q", "main");
    git(repo.work, "merge", "-q", "--ff-only", "feat/x");
    git(repo.work, "checkout", "-q", "feat/x");
    write(path.join(subOrigin, "lib.py"), "v = 2\n");
    git(subOrigin, "add", "-A");
    git(subOrigin, "commit", "-qm", "bump sub");
    const newSubSha = git(subOrigin, "rev-parse", "HEAD");
    git(path.join(repo.work, "vendor/sub"), "-c", "protocol.file.allow=always", "fetch", "-q", "origin", "main");
    git(path.join(repo.work, "vendor/sub"), "checkout", "-q", newSubSha);
    git(repo.work, "update-index", "--cacheinfo", `160000,${newSubSha},vendor/sub`);
    git(repo.work, "commit", "-qm", "bump submodule pointer");

    const revWt = path.join(repo.home, "rev-qf13");
    const rt = await repo.reviewTree(revWt);
    assert.equal(rt.code, 0, rt.stdout + rt.stderr);

    // Plain `git diff HEAD^ HEAD` in $REVIEW_WT MUST show the submodule pointer bump
    const diff = git(revWt, "diff", "HEAD^", "HEAD");
    assert.match(diff, /Subproject commit/);
    assert.ok(diff.includes(newSubSha), `expected submodule SHA ${newSubSha} in diff:\n${diff}`);
  });

  test("QF-06: blind roles deny history.jsonl, file-history, plans, todos, and tasks under CLAUDE_CONFIG_DIR", async () => {
    const repo = slicedRepo("T2-localized");
    const cfgDir = path.join(repo.home, "claude-cfg-qf06");
    for (const store of CLAUDE_SESSION_STORES) {
      if (store.endsWith(".jsonl")) write(path.join(cfgDir, store), '{"prompt":"secret"}\n');
      else write(path.join(cfgDir, store, "item.txt"), "secret\n");
    }
    const env = { CLAUDE_CONFIG_DIR: cfgDir };

    const rev = await repo.review([], { env });
    assertClear(rev);
    const rr = await repo.rereview(rev.sid, [], { env });
    assertClear(rr);
    for (const run of [rev, rr]) {
      const denied = deniedReads(run);
      for (const store of CLAUDE_SESSION_STORES) {
        assert.ok(denied.includes(path.join(cfgDir, store)), `${run.receipt.role} must deny ${store}`);
      }
    }

    const impl = await repo.implement({ env });
    assertClear(impl);
    const implDenied = deniedReads(impl);
    for (const store of CLAUDE_SESSION_STORES) {
      assert.ok(!implDenied.includes(path.join(cfgDir, store)), `implement should not deny blind-only ${store}`);
    }
  });
});

describe("Wave 2 S1 — model/effort lock", () => {
  test("P-05: rejects non-Opus models and non-xhigh effort with exit 64", async () => {
    const repo = slicedRepo("T2-localized");
    for (const flags of [["-e", "max"], ["-m", "claude-sonnet-5-6"]]) {
      const run = await repo.invalid("review", /^Usage: claude-run\.sh ROLE /m, { flags });
      assert.ok(!fs.existsSync(run.out), flags.join(" "));
    }
    assert.equal(repo.launches().length, 0);
  });
});

describe("Wave 3 R11, R14 and R19 — budgets, what a receipt says of a review, and a touched tree", parallel, () => {
  /** What the last launch was allowed to spend. */
  const budget = (place) => {
    const args = place.launches().at(-1);
    return args[args.indexOf("--max-budget-usd") + 1];
  };

  test("W3-R11-03: each role has its budget, and a resumed session gets it on top of what it has cost", async () => {
    const repo = new Repo();
    const spends = (run, expected, what) => {
      assertClear(run);
      assert.equal(budget(repo), expected, what ?? run.receipt.role);
      return run;
    };
    const resume = (run, ...more) => ({ flags: ["-r", run.sid, ...more] });
    const verify = async () => assert.equal((await repo.gate("true")).code, 0);

    // Every run of the stub costs 1.5, unless its reply says otherwise.
    const architect = spends(await repo.run("architect"), "40");
    const review = spends(await repo.review([]), "30");
    const dearer = { raw: { ...reviewed([]).raw, total_cost_usd: 4.25 } };
    spends(await repo.rereview(review.sid, [], { reply: dearer }), "26.5");
    spends(await repo.rereview(review.sid, []), "29.25", "the highest sum of the session");
    spends(await repo.rereview(review.sid, []), "29.25", "and neither the last one nor all of them together");
    spends(await repo.run("architect", resume(architect)), "41.5");
    const built = spends(await repo.implement(), "40");
    await verify();
    spends(await repo.implement(resume(built)), "41.5");
    await verify();
    spends(await repo.implement(resume(built, "-b", "5")), "6.5", "what was asked for is for this run");
    spends(await repo.review([], { flags: ["-b", "12.50"] }), "12.50", "as it was given");
    spends(await repo.run("rereview", { flags: ["-r", "sid-nobody"], env: SYNTHETIC }), "25", "nothing is known of that session");
  });

  test("W3-R11-03: a budget or a variable that cannot be used is refused before anything is written", async () => {
    const repo = new Repo();
    const refused = async (message, o) => {
      const run = await repo.invalid("review", message, o);
      assert.ok(!fs.existsSync(run.out));
    };
    for (const cap of ["0", "0.00", "-1", "abc", "1e3", ".5"]) await refused(/^ERROR: -b BUDGET must be a positive number of USD/m, { flags: ["-b", cap] });
    await refused(/^ERROR: --pass-env cannot name GH_TOKEN/m, { env: { AHOO_SWARM_PASS_ENV: "STUB_QUEUE_DIR,GH_TOKEN" } });
  });

  test("W3-R14-04: a receipt says how much was read and left undecided, and names no file", async () => {
    const files = { "src/app.py": "x = 1\n", "src/extra.py": "y = 1\n" };
    const repo = slicedRepo("T2-localized", files);
    const reason = "Only a name, and the next change of this module replaces it.";
    const findings = [
      minor("M1", "src/app.py"),
      minor("M2", "src/app.py", { minor_disposition: "accept", disposition_rationale: "fine" }),
      minor("M3", "src/app.py", { minor_disposition: "follow_up", disposition_rationale: `  too short${" ".repeat(20)}` }),
      minor("M4", "src/app.py", { minor_disposition: "fix_before_ship", disposition_rationale: reason }),
      minor("M5", "src/app.py", { minor_disposition: "accept", disposition_rationale: reason }),
      minor("M6", "src/app.py", { minor_disposition: "follow_up", disposition_rationale: reason, evidence: "suspected" }),
      minor("M7", "src/app.py", { status: "withdrawn", evidence: "suspected" }),
    ];
    const reviewed_files = ["src/app.py", " src/app.py\n", "docs/read-by-the-reviewer.md", "", "  ", 7];
    const run = await repo.review(null, { reply: reviewed(findings, "approved", { reviewed_files }) });
    assertClear(run);
    assertFields(run.receipt, { reviewed_files_count: 2, minor_undisposed: 4, open_suspected: 1, open_minor: 6, cli_version: "0.0.0" });
    assert.match(run.stderr, /^REVIEW_COVERAGE: 1 changed production file\(s\) not listed$/m);
    for (const file of [run.file, path.join(repo.git, "collab/telemetry/runs.jsonl"), path.join(repo.global, "runs.jsonl")]) {
      const text = fs.readFileSync(file, "utf8");
      assert.ok(text.includes(run.sid), file);
      for (const name of ["src/app.py", "src/extra.py", "read-by-the-reviewer"]) assert.ok(!text.includes(name), `${file} names ${name}`);
    }

    const whole = await repo.review(null, { reply: reviewed([], "approved", { reviewed_files: Object.keys(files) }) });
    assertClear(whole);
    assertFields(whole.receipt, { reviewed_files_count: 2, minor_undisposed: 0, open_suspected: 0 });
    assert.doesNotMatch(whole.stderr, /REVIEW_COVERAGE/);

    // What nobody has said is no zero.
    const unknown = { reviewed_files_count: null, minor_undisposed: null, open_suspected: null, cli_version: "0.0.0" };
    const odd = reviewed([], "approved", { findings: "none", reviewed_files: "src/app.py" });
    for (const reply of [odd, DONE]) {
      const loose = await repo.review(null, { reply, schema: false });
      assertClear(loose);
      assertFields(loose.receipt, unknown);
    }
  });

  test("W3-R19-01: an untracked file that is written anew with as many bytes is noticed", async () => {
    const draft = { "notes/draft.txt": "first\n" };
    const design = async (edit) => {
      const repo = new Repo();
      repo.edit(draft);
      return repo.run("architect", { reply: { ...DONE, edit } });
    };
    assertClear(await design(draft));
    const other = { "notes/draft.txt": "other\n" };
    assert.equal(other["notes/draft.txt"].length, draft["notes/draft.txt"].length);
    assertTripped(await design(other), "cli_integrity", "doctor", "tree_modified");
  });

  test("a tree_modified run names what has changed, on stderr and in its receipt, but in no ledger", async () => {
    const named = async (role, before, edit, paths) => {
      const repo = new Repo();
      repo.edit(before);
      const reply = role === "review" ? { ...reviewed([]), edit: edit(repo) } : { ...DONE, edit: edit(repo) };
      const run = await repo.run(role, { reply });
      assertTripped(run, "cli_integrity", "doctor", "tree_modified");
      assert.ok(run.stderr.startsWith(`TREE_MODIFIED_PATHS: ${JSON.stringify(paths).replaceAll('","', '", "')}\n`), run.stderr);
      assert.deepEqual(run.receipt.tree_modified_paths, paths);
      const { tree_modified_paths, ...rest } = run.receipt;
      for (const ledger of repo.ledgers()) assert.deepEqual(ledger, [rest]);
    };
    const many = Array.from({ length: 25 }, (_, i) => `out/${i + 10}.txt`);
    await Promise.all([
      named("review", {}, () => ({ "src/app.py": "x = 9\n" }), ["src/app.py"]),
      // What was there before is not what the run has done, unless it has changed since.
      named(
        "architect", { "src/app.py": "x = 1\n", "notes/draft.txt": "first\n", "notes/mine.txt": "mine\n" },
        () => ({ "notes/draft.txt": "other\n", "notes/mine.txt": "mine\n", 'dir/größe "1".txt': "" }), ['dir/größe "1".txt', "notes/draft.txt"],
      ),
      named("architect", {}, () => Object.fromEntries(many.map((name) => [name, ""])), many.slice(0, 20)),
      // A commit that somebody makes meanwhile leaves the files as they are.
      named("architect", {}, (repo) => {
        const tree = git(repo.work, "rev-parse", "HEAD^{tree}");
        const blob = git(repo.work, "rev-parse", "HEAD:src/app.py");
        const other = execFileSync("git", ["-C", repo.work, "mktree"], { input: `100644 blob ${blob}\tmoved.py\n`, encoding: "utf8" }).trim();
        assert.notEqual(other, tree);
        return { ".git/refs/heads/feat/x": `${git(repo.work, "commit-tree", other, "-p", "HEAD", "-m", "meanwhile")}\n` };
      }, ["moved.py", "src/app.py"]),
    ]);
    const clean = await new Repo().run("architect");
    assertClear(clean);
    assert.ok(!("tree_modified_paths" in clean.receipt) && !clean.stderr.includes("TREE_MODIFIED_PATHS"));
  });

  test("architect does not start on a branch where an implement run is at work, and anywhere else it does", async () => {
    const repo = slicedRepo("T2-localized");
    const at = (name) => path.join(repo.home, name);
    git(repo.work, "worktree", "add", "-q", "--detach", at("detached"));
    git(repo.work, "worktree", "add", "-q", "-b", "feat/y", at("other"), "main");
    const building = repo.implement({ reply: { ...DONE, edit: { "src/app.py": "x = 2\n" }, touch: at("started"), waitFor: at("go") } });
    await appears(at("started"));
    const collab = () => fs.readdirSync(path.join(repo.git, "collab"), { recursive: true }).sort();
    const before = collab();
    const refusal = /^ERROR: an implement run is at work in \S+ on feat\/x; give architect a worktree of its own: git worktree add --detach DIR HEAD, then -C DIR -B feat\/x -S SLICE_ID$/m;
    for (const cwd of [repo.work, path.join(repo.work, "src")]) await repo.invalid("architect", refusal, { cwd });
    assert.deepEqual(collab(), before, "no lock is left in the directory of the swarm");
    assertClear(await repo.run("architect", { cwd: at("detached"), flags: ["-B", "feat/x", "-S", "s-t3"] }));
    assertClear(await repo.run("architect", { cwd: at("other") }));
    write(at("go"), "");
    assertClear(await building);

    // Nobody is at work any more, also when the tree is dirty.
    repo.edit({ "src/app.py": "x = 3\n" });
    assertClear(await repo.run("architect"));
  });
});

test("no run leaves bytecode in the plugin", () => {
  assert.deepEqual(fs.readdirSync(PLUGIN, { recursive: true }).filter((n) => /__pycache__|\.pyc$/.test(n)), []);
});
