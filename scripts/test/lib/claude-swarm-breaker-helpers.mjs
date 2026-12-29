// What the files claude-swarm-breaker-*.test.mjs share. Node runs each of them in a process of its own, so each has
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
export const PLUGIN = path.join(ROOT, "plugins", "ahoo-claude-swarm");
export const CB = path.join(PLUGIN, "skills/claude-collab/scripts/circuit-breaker.py");
const HOOK_PY = path.join(PLUGIN, "hooks/breaker-hook.py");
export const SLICE_CHECK = path.join(PLUGIN, "skills/claude-collab/scripts/slice-check.py");
const FINDINGS_SCHEMA = path.join(PLUGIN, "skills/claude-collab/schemas/findings.json");
// The Python that a Mac comes with (3.9) is older than what is usually first in PATH.
export const STOCK_PYTHON = fs.existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
export const PY_FLAGS = ["-B", "-I", "-S"];

export const TMP = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "claude-swarm-breaker-")));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

export const STATE_DIR = path.join(TMP, "global-state");
export const ENV = { ...process.env, AHOO_SWARM_STATE_DIR: STATE_DIR };
delete ENV.AHOO_SWARM_NO_TELEMETRY;
export const SYNTHETIC = { AHOO_SWARM_NO_TELEMETRY: "1" };

export const git = (cwd, ...args) =>
  execFileSync("git", ["-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", ...args], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  }).trim();

export const digest = (algorithm, data) => createHash(algorithm).update(data).digest("hex");
export const mode = (file) => (fs.statSync(file).mode & 0o777).toString(8);
export const readJson = (file) => JSON.parse(fs.readFileSync(file, "utf8"));
export const readLines = (file) =>
  fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : [];
export const write = (file, text) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text);
};

/** Runs a subcommand of circuit-breaker.py. */
export const cb = (args, { cwd = TMP, env = {}, python = "python3", fullEnv } = {}) =>
  spawnSync(python, [...PY_FLAGS, CB, ...args], { cwd, env: fullEnv ?? { ...ENV, ...env }, encoding: "utf8" });

/** Runs Python with the script loaded as `cb` (as breaker-hook.py does) and returns what `out(...)` printed. */
export function py(body, args = [], { env = {}, python = "python3" } = {}) {
  const code = [
    "import importlib.util, json, os, sys",
    "sys.dont_write_bytecode = True",
    `spec = importlib.util.spec_from_file_location("circuit_breaker", ${JSON.stringify(CB)})`,
    "cb = importlib.util.module_from_spec(spec)",
    "spec.loader.exec_module(cb)",
    "out = lambda value: print(json.dumps(value))",
    body,
  ].join("\n");
  const r = spawnSync(python, [...PY_FLAGS, "-c", code, ...args], { cwd: TMP, env: { ...ENV, ...env }, encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  return JSON.parse(r.stdout);
}

export const finding = (id, file = "src/app.py", overrides = {}) => ({
  id,
  severity: "high",
  status: "open",
  evidence: "traced",
  file,
  line: 1,
  title: "wrong result",
  counterexample: "f(1)",
  fix_guidance: "return early",
  ...overrides,
});
/** `n` open blockers, `<prefix>1`..`<prefix>n`, each in a file of its own. */
export const blockers = (n, prefix = "B") => Array.from({ length: n }, (_, i) => finding(`${prefix}${i + 1}`, `src/m${prefix}${i + 1}.py`));
export const minor = (id, file) => finding(id, file, { severity: "minor" });
export const RATIONALE = "the counterexample gives the right result now";
/** A finding that the reviewer accounts for, in a way that closes it. */
export const fixed = (id, overrides = {}) =>
  finding(id, "src/app.py", { status: "fixed", evidence: "executed", disposition_rationale: RATIONALE, ...overrides });

let repoCount = 0;
/** The next number, for a test that needs one too: it cannot assign to what it imports. */
export const nextRepoCount = () => ++repoCount;

/** A repository with one production file on main, checked out on `branch`, and a driver for runs in it. */
export class Repo {
  constructor(branch = "feat/sample") {
    this.work = path.join(TMP, `repo-${++repoCount}`);
    this.git = path.join(this.work, ".git");
    this.breakers = path.join(this.git, "collab/breakers");
    this.branch = branch;
    this.count = 0;
    fs.mkdirSync(this.work);
    git(this.work, "init", "-q", "-b", "main");
    this.commit({ "src/app.py": "x = 0\n" });
    if (branch !== "main") git(this.work, "checkout", "-qb", branch);
  }

  commit(files) {
    this.edit(files);
    git(this.work, "add", "-A");
    git(this.work, "commit", "-qm", "change");
  }

  edit(files) {
    for (const [name, text] of Object.entries(files)) write(path.join(this.work, name), text);
  }

  cb(args, options = {}) {
    return cb(args, { cwd: this.work, ...options });
  }

  /** First half of a run: what claude-run.sh asks before it launches anything. */
  preflight(role, o = {}) {
    const out = path.join(TMP, "runs", `${path.basename(this.work)}-${++this.count}`);
    fs.mkdirSync(out, { recursive: true });
    const run = { role, out, ticket: path.join(out, "ticket.json"), receipt: path.join(out, "receipt.json"), raw: path.join(out, "raw.json") };
    run.sid = o.resume ?? o.sid ?? `sid-${path.basename(out)}`;
    const flag = (name, value) => (value ? [name, value] : []);
    const args = [
      "preflight", "--gitdir", this.git, "--role", role, "--cwd", o.cwd ?? this.work,
      ...flag("--branch", o.branch ?? this.branch), ...flag("--slice", o.slice), ...flag("--slice-file", o.sliceFile),
      ...flag("--tier", o.tier), ...flag("--base", o.base), ...flag("--resume", o.resume),
      ...(o.resume ? [] : ["--session-id", run.sid]),
      "--model", "claude-opus-5-6", "--effort", "xhigh", "--ticket", run.ticket, "--receipt", run.receipt,
    ];
    run.pre = this.cb(args, o);
    run.code = run.pre.status;
    run.stderr = run.pre.stderr;
    if (run.code === 76) run.cb = readJson(run.receipt).circuit_breaker;
    return run;
  }

  /**
   * Second half: the receipt and raw output that claude-run.sh would write, fed to `record`.
   * Every subject is a tree and a patch of its own, unless `receipt` says otherwise.
   */
  writeResult(run, o = {}) {
    const subject = o.subject ?? `tree-${run.sid}`;
    const schema = o.findings !== undefined || o.verdict !== undefined;
    const findings = o.findings ?? [];
    const open = findings.filter((f) => f.status === "open" && f.severity !== "minor").length;
    const verdict = schema ? (o.verdict ?? (open ? "changes_requested" : "approved")) : null;
    const output = schema ? { verdict, summary: "s", findings, checked_sound: [], not_checked: [] } : null;
    write(run.raw, o.raw ?? JSON.stringify({ subtype: "success", structured_output: output, total_cost_usd: o.cost ?? 1.5 }));
    write(
      run.receipt,
      JSON.stringify({
        ts: "2026-12-27T00:00:00Z", plugin_version: "1.0.0", repo: "sample", branch: this.branch, slice_id: o.slice ?? "",
        tier: "unspecified", role: run.role, status: o.status ?? "ok", scope_violated: o.scopeViolated ?? null, scope_check: null,
        verdict, session_id: run.sid, model: "claude-opus-5-6", effort: "xhigh",
        tree: digest("sha1", `tree ${subject}`), patch_id: digest("sha1", `patch ${subject}`),
        session_cost_usd: o.cost ?? 1.5, open_blocking: schema ? open : null, findings_total: schema ? findings.length : null,
        ...o.receipt,
      }),
    );
    run.recordArgs = ["record", "--ticket", run.ticket, "--subject", subject, "--receipt", run.receipt, "--raw", run.raw];
  }

  record(run, o = {}) {
    this.writeResult(run, o);
    run.rec = this.cb(run.recordArgs, o);
    run.code = run.rec.status;
    run.stderr = run.rec.stderr;
    run.after = readJson(run.receipt);
    run.cb = run.after.circuit_breaker;
    return run;
  }

  run(role, o = {}) {
    const run = this.preflight(role, o);
    return run.code === 0 ? this.record(run, o) : run;
  }

  implement(o) {
    return this.run("implement", o);
  }

  review(findings, o = {}) {
    return this.run("review", { findings, ...o });
  }

  /** The keys of all findings that nobody has accounted for. */
  openFindings(key) {
    return Object.entries(this.state(key)?.findings_ledger ?? {}).filter(([, e]) => e.status === "open").map(([k]) => k);
  }

  /** A fresh reviewer approves new code and accounts for everything that was found before. */
  settle(o = {}) {
    const r = this.review(this.openFindings().map((key) => fixed(key)), o);
    assert.equal(r.code, 0, r.stderr);
    assert.deepEqual(this.openFindings(), []);
    return r;
  }

  /** Three rounds that do not converge: the scope is OPEN and asks for an implement run. */
  tripRound3(o = {}) {
    for (const [n, code] of [[6, 0], [3, 0], [2, 76]]) assert.equal(this.review(blockers(n), o).code, code);
  }

  /** The files of all scopes, by scope key. */
  scopes() {
    const names = fs.existsSync(this.breakers) ? fs.readdirSync(this.breakers) : [];
    const states = names.filter((n) => n.endsWith(".json") && !n.startsWith("_")).map((n) => readJson(path.join(this.breakers, n)));
    return Object.fromEntries(states.map((s) => [s.scope_key, s]));
  }

  state(key = `branch:${this.branch}`) {
    return this.scopes()[key];
  }

  scopeFile(key = `branch:${this.branch}`) {
    const file = fs.readdirSync(this.breakers).find((n) => n.endsWith(".json") && !n.startsWith("_") && readJson(path.join(this.breakers, n)).scope_key === key);
    return path.join(this.breakers, file);
  }

  repoState() {
    return readJson(path.join(this.breakers, "_repo.json"));
  }

  events(kind) {
    const rows = readLines(path.join(this.git, "collab/telemetry/breaker_events.jsonl"));
    return kind ? rows.filter((e) => e.event === kind) : rows;
  }

  /** Writes a contract. That of a T2 slice counts as implemented already, unless `routed` is false. */
  slice(id, tier, { routed = true, ...o } = {}) {
    const file = path.join(this.git, "collab/slices", `${id}.json`);
    write(file, JSON.stringify({ slice_id: id, ...(tier ? { tier } : {}), branch: this.branch, allowed_paths: ["**"], ...o }));
    if (tier === "T2-localized" && routed) this.seedImplement(id);
    return file;
  }

  /** What the run ledger has of a slice that an implement run has built, whatever its branch was called then. */
  seedImplement(id) {
    const ledger = path.join(this.git, "collab/telemetry/runs.jsonl");
    fs.mkdirSync(path.dirname(ledger), { recursive: true });
    fs.appendFileSync(ledger, `${JSON.stringify({ role: "implement", status: "ok", slice_id: id, branch: "" })}\n`);
  }

  test(...command) {
    return this.cb(["test", "--", ...command]);
  }

  override(reason = "accepted by the owner", o = {}) {
    return this.cb(["override", "--scope", o.scope ?? `branch:${this.branch}`, "--reason", reason, ...(o.slice ? ["--slice", o.slice] : [])], o);
  }
}

export const PASS = ["sh", "-c", "exit 0"];
export const RED = ["sh", "-c", "exit 3"];

export const assertGuard = (run, rule, action) => {
  assert.equal(run.code, 76, run.stderr);
  assert.equal(readJson(run.receipt).status, "breaker_refused");
  assert.equal(run.cb.phase, "preflight");
  assert.equal(run.cb.state, "GUARD");
  assert.equal(run.cb.rule, rule);
  assert.equal(run.cb.required_action, action);
  assert.match(run.stderr, /^CIRCUIT_BREAKER_GUARD /m);
};

/** A branch with a T3 slice (unless told otherwise) that changes production code. */
export function slicedRepo(tier = "T3-cross-file", files = { "src/app.py": "x = 1\n" }, o = {}) {
  const repo = new Repo();
  repo.commit(files);
  repo.slice("s-1", tier, o);
  return repo;
}

/** What breaker-hook.py answers when an agent wants to edit `file`. */
export function hookEdit(repo, file) {
  const toolCall = { name: "edit_file", args: { Path: path.join(repo.work, file) } };
  const input = JSON.stringify({ conversationId: "c-1", cwd: repo.work, workspacePaths: [repo.work], toolCall });
  const r = spawnSync(STOCK_PYTHON, [...PY_FLAGS, HOOK_PY, "pre-tool-use"], { cwd: repo.work, env: ENV, input, encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  return JSON.parse(r.stdout);
}

/** What `binding` says of a checkout. */
export function bindingOf(cwd, ...args) {
  const r = cb(["binding", "--cwd", cwd, ...args]);
  assert.equal(r.status, 0, r.stderr);
  return JSON.parse(r.stdout);
}

/** A copy of HEAD as review-tree.sh makes it: a repository that holds the reviewed commit, its base and three notes. */
export function isolatedTree(repo) {
  const dir = path.join(TMP, `isolated-${path.basename(repo.work)}`);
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

/** The fields of a receipt that let it approve what HEAD is now. */
export const approving = (repo, overrides = {}) => ({
  receipt_version: 2,
  ...bindingOf(repo.work, "--base", "main"),
  independence: "fresh",
  session_origin_role: "review",
  cli_exit_code: 0,
  schema_sha256: digest("sha256", fs.readFileSync(FINDINGS_SCHEMA)),
  actual_models: ["claude-haiku-5-5", "claude-opus-5-6-20261101"],
  not_checked_count: 0,
  not_checked_material: 0,
  reviewed_files_count: 1,
  minor_undisposed: 0,
  open_suspected: 0,
  ...overrides,
});

let criticSeq = 0;

export function recordCritic(repo, { model = "gemini-4-neon-high", verdict = "approved", openBlocking = 0, reportText, base = "main", extra = [], env = {} } = {}) {
  const id = ++criticSeq;
  const report = path.join(TMP, `critic-${id}.md`);
  write(report, reportText ?? `Critic verdict #${id} on ${git(repo.work, "rev-parse", "HEAD")}.\n`);
  return repo.cb(
    ["record-critic", "--model", model, "--verdict", verdict, "--open-blocking", String(openBlocking), "--report", report, ...(base ? ["--base", base] : []), ...extra],
    { env },
  );
}

function hasCriticForHead(repo) {
  const dir = path.join(repo.git, "collab/critics");
  if (!fs.existsSync(dir)) return false;
  const tree = git(repo.work, "rev-parse", "HEAD^{tree}");
  for (const name of fs.readdirSync(dir)) {
    if (!name.endsWith(".json")) continue;
    try {
      if (readJson(path.join(dir, name)).tree === tree) return true;
    } catch {
      // ignore corrupt files
    }
  }
  return false;
}

/** [exit code, "WORD: code"] of `approval` for HEAD as it is now. */
export function approve(repo, receipt, { critic = true, base = "main", extra = [], env = {} } = {}) {
  const now = bindingOf(repo.work, "--base", base);
  if (critic && !hasCriticForHead(repo) && !git(repo.work, "status", "--porcelain", "-uall")) {
    recordCritic(repo, { base, env });
  }
  const r = repo.cb(["approval", "--tree", now.tree, "--patch-id", now.patch_id, "--base", base, "--receipt", receipt, ...extra], { env });
  return [r.status, r.stdout.match(/^\w+: \w+/)?.[0] ?? r.stdout + r.stderr];
}

export const APPROVED = [0, "APPROVED: approved"];

/** A T2 branch whose slice has these acceptance gates. */
export function gatedRepo(...acceptance_gates) {
  const repo = slicedRepo("T2-localized");
  repo.slice("s-1", "T2-localized", { acceptance_gates });
  return repo;
}
export const gate = (id, ...argv) => ({ id, argv });
export const runGate = (repo, id, ...more) => repo.cb(["test", "--gate", id, ...more]);
export const evidenceFile = (repo, tree, id, suffix = "json", argv = null) => {
  const dir = path.join(repo.git, "collab/evidence");
  if (argv) return path.join(dir, `${tree}-${id}-${digest("sha256", JSON.stringify(argv)).slice(0, 12)}.${suffix}`);
  const prefix = `${tree}-${id}-`;
  const hit = fs.existsSync(dir) ? fs.readdirSync(dir).find((n) => n.startsWith(prefix) && n.endsWith(`.${suffix}`)) : null;
  return hit ? path.join(dir, hit) : path.join(dir, `${tree}-${id}.${suffix}`);
};
export const headTree = (repo) => git(repo.work, "rev-parse", "HEAD^{tree}");
export const seenByHook = (repo, red) =>
  py("out(cb.record_hook_test_result(sys.argv[1], 'feat/sample', sys.argv[2], sys.argv[3] == 'red'))", [repo.git, repo.work, red ? "red" : "ok"]);
