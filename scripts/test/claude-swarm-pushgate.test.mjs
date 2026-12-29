import assert from "node:assert/strict";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const PLUGIN = path.join(ROOT, "plugins", "ahoo-claude-swarm");
const HOOK_SH = path.join(PLUGIN, "hooks/breaker-hook.sh");
const HOOK_PY = path.join(PLUGIN, "hooks/breaker-hook.py");
const SCRIPTS = path.join(PLUGIN, "skills/claude-collab/scripts");
const CB = path.join(SCRIPTS, "circuit-breaker.py");
const PUSH_GATE = path.join(SCRIPTS, "push-gate.py");
const SCHEMA_SHA = crypto
  .createHash("sha256")
  .update(fs.readFileSync(path.join(PLUGIN, "skills/claude-collab/schemas/findings.json")))
  .digest("hex");
const STOCK_PYTHON = fs.existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
const PY_FLAGS = ["-B", "-I", "-S"];

const TMP = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "claude-swarm-pushgate-")));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

const mkdir = (...parts) => {
  const dir = path.join(TMP, ...parts);
  fs.mkdirSync(dir, { recursive: true });
  return dir;
};

const HOME = mkdir("home");
const ENV = {
  ...process.env,
  HOME,
  AHOO_SWARM_STATE_DIR: path.join(TMP, "global-state"),
  TMPDIR: mkdir("tmpdir"),
  GIT_CONFIG_GLOBAL: "/dev/null",
  GIT_CONFIG_NOSYSTEM: "1",
};
delete ENV.AHOO_SWARM_NO_TELEMETRY;
delete ENV.AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX;
delete ENV.AHOO_SWARM_SKIP_PUSH_GATE;
delete ENV.PLUGIN_DATA;

const git = (cwd, ...args) =>
  execFileSync("git", ["-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", ...args], {
    env: ENV,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  }).trim();

const gitRaw = (cwd, args, extraEnv = {}) =>
  spawnSync("git", ["-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", ...args], {
    env: { ...ENV, ...extraEnv },
    encoding: "utf8",
  });

const readJson = (file) => JSON.parse(fs.readFileSync(file, "utf8"));
const write = (file, text) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text);
};

const bytecode = () => fs.readdirSync(PLUGIN, { recursive: true }).filter((n) => /__pycache__|\.pyc$/.test(n));

function hook(event, payload, { env = {}, direct } = {}) {
  const [command, ...args] = direct ? [...direct, HOOK_PY, event] : ["sh", HOOK_SH, event];
  const input = typeof payload === "string" ? payload : JSON.stringify(payload);
  const r = spawnSync(command, args, { cwd: PLUGIN, env: { ...ENV, ...env }, input, encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  const answer = JSON.parse(r.stdout);
  if (event === "post-tool-use") assert.deepEqual(answer, {}, `post-tool-use must answer {}`);
  assert.deepEqual(bytecode(), []);
  return answer;
}

const payload = (cwd, more = {}) => ({ conversationId: "pg-1", cwd, workspacePaths: [cwd], ...more });
const toolCall = (cwd, name, args, more) => payload(cwd, { toolCall: { name, args }, ...more });
const edit = (cwd, file, more, options) => hook("pre-tool-use", toolCall(cwd, "edit_file", { Path: file }, more), options);
const writeTool = (cwd, file, more, options) => hook("pre-tool-use", toolCall(cwd, "write_file", { Path: file }, more), options);
const run = (cwd, line, more, options) => hook("pre-tool-use", toolCall(cwd, "run_command", { CommandLine: line }, more), options);
const ran = (cwd, line, more, options) => hook("post-tool-use", toolCall(cwd, "run_command", { CommandLine: line }, more), options);
const invoke = (cwd, more, options) => hook("pre-invocation", payload(cwd, { invocationNum: 0, initialNumSteps: 1, ...more }), options);

const assertAllowed = (answer, what) => assert.deepEqual(answer, {}, what);
const assertDecision = (answer, decision, pattern, what = "") => {
  assert.equal(answer.decision, decision, `${what}: ${JSON.stringify(answer)}`);
  if (pattern) assert.match(answer.reason, pattern, what);
};
const assertDenied = (answer, pattern, what) => assertDecision(answer, "deny", pattern, what);
const assertPushGate = (answer, pattern = /^PUSH_GATE /, what) => assertDenied(answer, pattern, what);

let seq = 0;

/** A repository with an optional bare remote. */
class Repo {
  constructor(branch = "feat/sample", { withRemote = false } = {}) {
    this.id = ++seq;
    this.work = path.join(TMP, `repo-${this.id}`);
    this.git = path.join(this.work, ".git");
    this.collab = path.join(this.git, "collab");
    this.breakers = path.join(this.collab, "breakers");
    this.tokens = path.join(this.collab, "push-tokens");
    this.branch = branch;
    this.app = path.join(this.work, "src/app.py");
    fs.mkdirSync(this.work, { recursive: true });
    git(this.work, "init", "-q", "-b", "main");
    git(this.work, "config", "user.name", "t");
    git(this.work, "config", "user.email", "t@t");
    write(this.app, "x = 0\n");
    write(path.join(this.work, "tests/test_app.py"), "assert True\n");
    this.commit("init");
    if (withRemote) {
      this.remote = path.join(TMP, `remote-${this.id}.git`);
      git(TMP, "init", "-q", "--bare", "-b", "main", this.remote);
      git(this.work, "remote", "add", "origin", this.remote);
      git(this.work, "push", "-q", "-u", "origin", "main");
      git(this.work, "remote", "set-head", "origin", "main");
    }
    if (branch !== "main") {
      git(this.work, "checkout", "-qb", branch);
    }
  }

  commit(msg = "change") {
    git(this.work, "add", "-A");
    git(this.work, "commit", "-qm", msg);
    return this.head();
  }

  change(val = ++seq) {
    write(this.app, `x = ${val}\n`);
  }

  head(ref = "HEAD") {
    return git(this.work, "rev-parse", ref);
  }

  tree(ref = "HEAD") {
    return git(this.work, "rev-parse", `${ref}^{tree}`);
  }

  cb(args, { env = {}, python = STOCK_PYTHON, input } = {}) {
    return spawnSync(python, [...PY_FLAGS, CB, ...args], {
      cwd: this.work,
      env: { ...ENV, ...env },
      input,
      encoding: "utf8",
    });
  }

  cbAsync(args, { env = {}, python = STOCK_PYTHON } = {}) {
    return new Promise((resolve, reject) => {
      const child = spawn(python, [...PY_FLAGS, CB, ...args], {
        cwd: this.work,
        env: { ...ENV, ...env },
      });
      let stdout = "";
      let stderr = "";
      child.stdout.on("data", (d) => (stdout += d));
      child.stderr.on("data", (d) => (stderr += d));
      child.on("error", reject);
      child.on("close", (status) => resolve({ status, stdout, stderr }));
    });
  }

  /** Writes a contract. That of a T2 slice counts as implemented already, unless `routed` is false. */
  slice(id = "s-1", tier = "T2-localized", { routed, ...more } = {}) {
    const file = path.join(this.collab, "slices", `${id}.json`);
    write(file, JSON.stringify({ slice_id: id, tier, branch: this.branch, allowed_paths: ["**"], ...more }));
    if (tier.startsWith("T2") && routed !== false) {
      const ledger = path.join(this.collab, "telemetry", "runs.jsonl");
      fs.mkdirSync(path.dirname(ledger), { recursive: true });
      fs.appendFileSync(ledger, JSON.stringify({ role: "implement", status: "ok", slice_id: id, branch: "" }) + "\n");
    }
    return file;
  }

  arm(action = "implement", { level = "block", scope = `branch:${this.branch}`, reason = "stop here" } = {}) {
    const r = this.cb(["arm", "--scope", scope, "--action", action, "--level", level, "--reason", reason]);
    assert.equal(r.status, 0, r.stderr);
    return this;
  }

  /** Record a fresh approved Opus review (and a non-Claude critic when needed) for HEAD under `quality`. */
  approve({ base = "main", verdict = "approved", openBlocking = 0, critic = true, model = "gemini-4-neon-high" } = {}) {
    const out = mkdir("runs", String(++seq));
    const [ticket, receipt, raw] = ["ticket.json", "receipt.json", "raw.json"].map((n) => path.join(out, n));
    const pre = this.cb(["preflight", "--role", "review", "--base", base, "--ticket", ticket, "--receipt", receipt]);
    assert.equal(pre.status, 0, pre.stderr + pre.stdout);
    const bound = JSON.parse(this.cb(["binding", "--base", base]).stdout);
    const findings =
      openBlocking > 0
        ? Array.from({ length: openBlocking }, (_, i) => ({
            id: `F-0${i + 1}`, severity: "high", file: "src/app.py", line: 1, title: "issue", evidence: "bad",
            minor_disposition: "not_minor",
          }))
        : [];
    write(raw, JSON.stringify({ subtype: "success", structured_output: { verdict, findings, reviewed_files: ["src/app.py"] } }));
    write(
      receipt,
      JSON.stringify({
        receipt_version: 2,
        role: "review",
        status: "ok",
        verdict,
        open_blocking: openBlocking,
        cli_exit_code: 0,
        session_id: `sid-${seq}`,
        model: "claude-opus-5-6",
        effort: "xhigh",
        independence: "fresh",
        session_origin_role: "review",
        head_sha: bound.head_sha,
        base_sha: bound.base_sha,
        tree: bound.tree,
        patch_id: bound.patch_id,
        actual_models: ["claude-opus-5-6"],
        schema_sha256: SCHEMA_SHA,
        not_checked_material: 0,
        reviewed_files_count: 1,
        minor_undisposed: 0,
        open_suspected: 0,
      }),
    );
    const rec = this.cb(["record", "--ticket", ticket, "--subject", bound.tree, "--receipt", receipt, "--raw", raw]);
    assert.ok([0, 76].includes(rec.status), rec.stderr + rec.stdout);
    if (critic && verdict === "approved" && openBlocking === 0) {
      const report = path.join(out, "critic-report.md");
      write(report, `Independent review of ${bound.head_sha} (${bound.tree}): approved.\n`);
      const cr = this.cb([
        "record-critic", "--model", model, "--verdict", "approved", "--open-blocking", "0", "--report", report, "--base", base,
      ]);
      assert.equal(cr.status, 0, cr.stderr + cr.stdout);
    }
    return { receipt, bound };
  }

  issueToken(receipt, { base = "main", branch = this.branch, sha = this.head(), tree = this.tree(), extra = [] } = {}) {
    return this.cb([
      "push-token", "issue", "--sha", sha, "--tree", tree, "--branch", branch, "--base", base, "--receipt", receipt, ...extra,
    ]);
  }

  scopeFiles() {
    const names = fs.existsSync(this.breakers) ? fs.readdirSync(this.breakers) : [];
    return names.filter((n) => n.endsWith(".json") && !n.startsWith("_")).map((n) => path.join(this.breakers, n));
  }

  state(key = `branch:${this.branch}`) {
    return this.scopeFiles().map(readJson).find((s) => s.scope_key === key);
  }
}

// ---------------------------------------------------------------------------------------------------

describe("push-gate: tokens and install-hooks (R6-01..R6-04)", () => {
  test("R6-01: issue, verify twice, consume once, prune, and parallel consume race", async () => {
    const repo = new Repo("feat/tok");
    repo.slice("s-tok", "T2-localized");
    repo.change();
    const sha = repo.commit();
    const tree = repo.tree();
    const { receipt } = repo.approve();

    const issued = repo.issueToken(receipt);
    assert.equal(issued.status, 0, issued.stderr);
    const token = JSON.parse(issued.stdout);
    assert.equal(token.token_version, 1);
    assert.equal(token.sha, sha);
    assert.equal(token.tree, tree);
    assert.equal(token.branch, "feat/tok");
    assert.equal(token.base, "main");
    assert.equal(token.action, "create");
    assert.equal(token.pr, null);
    assert.equal(token.expires_unix - token.created_unix, 120);
    assert.match(token.nonce, /^[0-9a-f]{32}$/);
    assert.equal(token.signoff.verdict, "approved");
    assert.equal(token.signoff.critic_status, "approved");

    const tokFile = path.join(repo.tokens, `${sha}.json`);
    assert.equal(fs.statSync(tokFile).mode & 0o777, 0o600, "token file must be 0600");

    // Verify twice without consuming: both succeed with identical token JSON.
    for (let i = 0; i < 2; i++) {
      const v = repo.cb(["push-token", "verify", "--sha", sha, "--tree", tree, "--branch", "feat/tok"]);
      assert.equal(v.status, 0, v.stderr);
      assert.deepEqual(JSON.parse(v.stdout), token);
    }

    // Consume once succeeds, second fails with missing.
    const c1 = repo.cb(["push-token", "verify", "--sha", sha, "--tree", tree, "--branch", "feat/tok", "--consume"]);
    assert.equal(c1.status, 0, c1.stderr);
    assert.ok(!fs.existsSync(tokFile));
    const c2 = repo.cb(["push-token", "verify", "--sha", sha, "--consume"]);
    assert.equal(c2.status, 1);
    assert.match(c2.stderr, /PUSH_TOKEN_INVALID reason=missing/);

    // Parallel consume race: re-issue, then run two parallel --consume callers; exactly one wins.
    assert.equal(repo.issueToken(receipt).status, 0);
    const [r1, r2] = await Promise.all([
      repo.cbAsync(["push-token", "verify", "--sha", sha, "--tree", tree, "--branch", "feat/tok", "--consume"]),
      repo.cbAsync(["push-token", "verify", "--sha", sha, "--tree", tree, "--branch", "feat/tok", "--consume"]),
    ]);
    const statuses = [r1.status, r2.status].sort((a, b) => a - b);
    assert.deepEqual(statuses, [0, 1], `expected [0, 1], got ${JSON.stringify([r1, r2])}`);
    const loser = r1.status === 1 ? r1 : r2;
    assert.match(loser.stderr, /PUSH_TOKEN_INVALID reason=missing/);

    // Prune: expired tokens removed, live tokens kept; --sha removes named live token.
    assert.equal(repo.issueToken(receipt).status, 0);
    const expiredSha = "a".repeat(40);
    const expFile = path.join(repo.tokens, `${expiredSha}.json`);
    write(expFile, JSON.stringify({ ...token, sha: expiredSha, created_unix: 1000, expires_unix: 1120 }));
    assert.equal(repo.cb(["push-token", "prune"]).status, 0);
    assert.ok(!fs.existsSync(expFile), "expired token should be pruned");
    assert.ok(fs.existsSync(tokFile), "live token should stay");
    assert.equal(repo.cb(["push-token", "prune", "--sha", sha]).status, 0);
    assert.ok(!fs.existsSync(tokFile), "named token should be pruned");
  });

  test("A4: a token names the slice that the branch ships under, and nothing when there is none", () => {
    const labels = (r) => {
      assert.equal(r.status, 0, r.stderr);
      const token = JSON.parse(r.stdout);
      return Object.fromEntries(["slice_id", "tier"].filter((key) => key in token).map((key) => [key, token[key]]));
    };
    const sliced = new Repo("feat/labels");
    sliced.slice("s-lab", "T2-localized");
    sliced.change();
    sliced.commit();
    const built = sliced.approve();
    const expected = { slice_id: "s-lab", tier: "T2-localized" };
    assert.deepEqual(labels(sliced.issueToken(built.receipt)), expected);
    // The slice of the branch counts for more than the name of one that nobody knows.
    assert.deepEqual(labels(sliced.issueToken(built.receipt, { extra: ["--slice", "s-other"] })), expected);
    assert.deepEqual(labels(sliced.cb(["push-token", "verify", "--sha", sliced.head()])), expected);

    const bare = new Repo("feat/no-slice");
    write(path.join(bare.work, "docs/note.md"), "# note\n");
    bare.commit();
    const { receipt } = bare.approve();
    assert.deepEqual(labels(bare.issueToken(receipt)), {});
    assert.deepEqual(labels(bare.issueToken(receipt, { extra: ["--slice", "s-named"] })), { slice_id: "s-named" });
  });

  test("A4: no check of a token looks at slice_id or tier, so one without them is as good", () => {
    const repo = new Repo("feat/unlabelled");
    repo.slice("s-old", "T2-localized");
    repo.change();
    const sha = repo.commit();
    const { receipt } = repo.approve();
    assert.equal(repo.issueToken(receipt).status, 0);
    const file = path.join(repo.tokens, `${sha}.json`);
    const { slice_id, tier, ...unlabelled } = readJson(file);
    assert.deepEqual([slice_id, tier], ["s-old", "T2-localized"]);
    const verify = (...more) => repo.cb(["push-token", "verify", "--sha", sha, "--tree", repo.tree(), "--branch", "feat/unlabelled", ...more]);
    for (const token of [{ ...unlabelled, slice_id: 7, tier: null }, { ...unlabelled, slice_id: "s-other", tier: "T4-high-risk" }, unlabelled]) {
      write(file, JSON.stringify(token));
      const r = verify();
      assert.equal(r.status, 0, r.stderr);
      assert.deepEqual(JSON.parse(r.stdout), token);
    }
    assert.equal(verify("--consume").status, 0);
    assert.ok(!fs.existsSync(file));
  });

  test("R6-02: invalid tokens fail with exact reason codes", () => {
    const repo = new Repo("feat/reasons");
    repo.slice("s-r", "T1-trivial");
    repo.change();
    const sha = repo.commit();
    const tree = repo.tree();
    const otherSha = "b".repeat(40);
    const tokFile = path.join(repo.tokens, `${sha}.json`);
    const now = Math.floor(Date.now() / 1000);
    const baseTok = {
      token_version: 1, sha, tree, branch: "feat/reasons", base: "main", receipt_sha256: "0".repeat(64),
      created_at: "2026-12-28T00:00:00Z", expires_at: "2026-12-28T00:02:00Z",
      created_unix: now - 5, expires_unix: now + 115,
      nonce: "c".repeat(32), pid: 1, action: "create", pr: null, signoff: {},
    };
    const checkReason = (expected, extraArgs = []) => {
      const r = repo.cb(["push-token", "verify", "--sha", sha, ...extraArgs]);
      assert.equal(r.status, 1, `expected failure for ${expected}`);
      assert.match(r.stderr, new RegExp(`PUSH_TOKEN_INVALID reason=${expected}\\b`), r.stderr);
    };

    checkReason("missing");
    write(tokFile, "{");
    checkReason("unreadable");
    const target = path.join(TMP, "sym-tok.json");
    write(target, JSON.stringify(baseTok));
    fs.rmSync(tokFile);
    fs.symlinkSync(target, tokFile);
    checkReason("unreadable");
    fs.rmSync(tokFile);

    write(tokFile, JSON.stringify({ ...baseTok, token_version: 2 }));
    checkReason("version");
    write(tokFile, JSON.stringify({ ...baseTok, created_unix: now + 60, expires_unix: now + 180 }));
    checkReason("not_yet_valid");
    write(tokFile, JSON.stringify({ ...baseTok, created_unix: now - 200, expires_unix: now - 10 }));
    checkReason("expired");
    write(tokFile, JSON.stringify({ ...baseTok, sha: otherSha }));
    checkReason("sha_mismatch");
    write(tokFile, JSON.stringify(baseTok));
    checkReason("tree_mismatch", ["--tree", "d".repeat(40)]);
    checkReason("branch_mismatch", ["--branch", "feat/other"]);
  });

  test("R6-03: push-token issue rejects unapproved receipts and is denied from agent shell", () => {
    const repo = new Repo("feat/unapproved");
    repo.slice("s-u", "T2-localized");
    repo.change();
    const sha = repo.commit();
    const tree = repo.tree();

    // Unrecorded receipt -> exit 1, no file written.
    const fakeReceipt = path.join(TMP, "fake-receipt.json");
    write(fakeReceipt, JSON.stringify({ receipt_version: 2, role: "review", status: "ok", verdict: "approved", open_blocking: 0 }));
    const r1 = repo.issueToken(fakeReceipt);
    assert.equal(r1.status, 1, r1.stderr);
    assert.ok(!fs.existsSync(path.join(repo.tokens, `${sha}.json`)));

    // Recorded review without critic on T2 under quality -> HOLD (75), no file written.
    const { receipt } = repo.approve({ critic: false });
    const r2 = repo.issueToken(receipt);
    assert.equal(r2.status, 75, r2.stderr);
    assert.ok(!fs.existsSync(path.join(repo.tokens, `${sha}.json`)));

    // Dirty tree -> exit 1, no file written.
    repo.approve({ critic: true });
    repo.change(999);
    const r3 = repo.issueToken(receipt);
    assert.equal(r3.status, 1, r3.stderr);
    assert.ok(!fs.existsSync(path.join(repo.tokens, `${sha}.json`)));

    // Agent shell calling `push-token issue` -> denied by breaker-hook; verify/prune allowed.
    assertDenied(
      run(repo.work, `${CB} push-token issue --sha ${sha} --tree ${tree} --branch feat/unapproved --base main --receipt ${receipt}`),
      /ship-gate\.sh/,
    );
    assertDenied(run(mkdir("no-repo-tok"), "python3 circuit-breaker.py push-token issue --sha a"), /ship-gate\.sh/);
    assertAllowed(run(repo.work, `${CB} push-token verify --sha ${sha}`));
    assertAllowed(run(repo.work, `${CB} push-token prune`));
  });

  test("R6-04: install-hooks handles fresh, repeated, worktrees, core.hooksPath, and foreign chaining", () => {
    const repo = new Repo("feat/hooks", { withRemote: true });
    const hookFile = path.join(repo.git, "hooks/pre-push");
    const marker = "# ahoo-claude-swarm pre-push gate v1";

    // Fresh install -> 0755, marker on line 2, passes /bin/sh -n.
    const r1 = repo.cb(["install-hooks"]);
    assert.equal(r1.status, 0, r1.stderr);
    assert.match(r1.stdout, /^HOOK_INSTALLED /);
    assert.equal(fs.statSync(hookFile).mode & 0o777, 0o755);
    assert.equal(fs.readFileSync(hookFile, "utf8").split("\n")[1], marker);
    const shCheck = spawnSync("/bin/sh", ["-n", hookFile], { encoding: "utf8" });
    assert.deepEqual([shCheck.status, shCheck.stderr], [0, ""]);

    // Repeated -> HOOK_CURRENT; edited ours -> HOOK_UPDATED.
    const r2 = repo.cb(["install-hooks"]);
    assert.equal(r2.status, 0);
    assert.match(r2.stdout, /^HOOK_CURRENT /);
    fs.appendFileSync(hookFile, "# extra\n");
    const r3 = repo.cb(["install-hooks"]);
    assert.equal(r3.status, 0);
    assert.match(r3.stdout, /^HOOK_UPDATED /);

    // Linked worktree resolves to common git dir hooks path.
    const wt = path.join(TMP, "wt-hooks");
    git(repo.work, "worktree", "add", "-q", "-b", "feat/wt", wt, "main");
    const rWt = spawnSync(STOCK_PYTHON, [...PY_FLAGS, CB, "install-hooks"], { cwd: wt, env: ENV, encoding: "utf8" });
    assert.equal(rWt.status, 0, rWt.stderr);
    assert.match(rWt.stdout, /^HOOK_CURRENT /);
    assert.ok(rWt.stdout.includes(hookFile), rWt.stdout);

    // Foreign hook without --force -> exit 1 HOOK_EXISTS; with --force -> chains to pre-push.ahoo-chained.
    const foreignLog = path.join(TMP, "foreign-hook.log");
    write(hookFile, `#!/bin/sh\necho "chained:$1:$2" >> "${foreignLog}"\ncat >/dev/null\nexit 0\n`);
    fs.chmodSync(hookFile, 0o755);
    const rFor = repo.cb(["install-hooks"]);
    assert.equal(rFor.status, 1);
    assert.match(rFor.stderr, /HOOK_EXISTS/);
    assert.ok(!fs.existsSync(path.join(repo.git, "hooks/pre-push.ahoo-chained")));

    const rForce = repo.cb(["install-hooks", "--force"]);
    assert.equal(rForce.status, 0, rForce.stderr);
    assert.match(rForce.stdout, /HOOK_INSTALLED .*chained=/);
    const chained = path.join(repo.git, "hooks/pre-push.ahoo-chained");
    assert.ok(fs.existsSync(chained));

    // Real push runs chained hook first (and allows when no swarm state exists).
    repo.change();
    repo.commit();
    const pushOk = gitRaw(repo.work, ["push", "-u", "origin", "feat/hooks"]);
    assert.equal(pushOk.status, 0, pushOk.stderr);
    assert.match(fs.readFileSync(foreignLog, "utf8"), /chained:origin:/);

    // Second foreign hook when .ahoo-chained already exists -> refused even with --force.
    write(hookFile, "#!/bin/sh\nexit 0\n");
    const rCollision = repo.cb(["install-hooks", "--force"]);
    assert.equal(rCollision.status, 1);

    // core.hooksPath inside worktree or outside repo -> refused without --force, installed with --force.
    for (const hooksDir of [path.join(repo.work, ".githooks"), mkdir("outside-hooks")]) {
      git(repo.work, "config", "core.hooksPath", hooksDir);
      const rNoForce = repo.cb(["install-hooks"]);
      assert.equal(rNoForce.status, 1);
      assert.match(rNoForce.stderr, /pre-push --remote/);
      assert.ok(!fs.existsSync(path.join(hooksDir, "pre-push")));

      const rYesForce = repo.cb(["install-hooks", "--force"]);
      assert.equal(rYesForce.status, 0, rYesForce.stderr);
      assert.ok(fs.existsSync(path.join(hooksDir, "pre-push")));
    }

    // Husky v9: core.hooksPath leads to a generated wrapper, and the line belongs into the hook that this one runs.
    write(path.join(repo.work, ".husky/_/h"), "#!/usr/bin/env sh\n");
    write(path.join(repo.work, ".husky/_/pre-push"), '#!/usr/bin/env sh\n. "$(dirname "$0")/h"\n');
    git(repo.work, "config", "core.hooksPath", ".husky/_");
    const rHusky = repo.cb(["install-hooks"]);
    assert.equal(rHusky.status, 1);
    assert.ok(rHusky.stderr.startsWith(`HOOK_PATH_SHARED ${repo.work}/.husky/_/pre-push\n`), rHusky.stderr);
    assert.ok(rHusky.stderr.includes(`Add this line to ${repo.work}/.husky/pre-push, which Husky runs`), rHusky.stderr);
    assert.match(rHusky.stderr, /circuit-breaker\.py'? pre-push --remote "\$1" --url "\$2" \|\| exit \$\?$/m);
    // CR-01 & CR-02: where in that hook, and what to write next to a command that reads the same input.
    assert.match(rHusky.stderr, /at the top of the hook, before any `exit`, `exec`, or command that reads standard input \(e\.g\. `git lfs pre-push`\)/);
    assert.match(rHusky.stderr, /\n {2}input=\$\(cat\)\n {2}printf '%s\\n' "\$input" \| python3 .* pre-push --remote "\$1" --url "\$2" \|\| exit \$\?\n/);
    assert.ok(!fs.existsSync(path.join(repo.work, ".husky/pre-push")));

    // Hook policy: install-hooks --force asks explicitly; plain install-hooks is allowed.
    assertDecision(run(repo.work, `${CB} install-hooks --force`), "force_ask", /explicit confirmation/);
    assertAllowed(run(repo.work, `${CB} install-hooks`));
  });
});

describe("push-gate: real git push through pre-push hook (R6-05, R6-06)", () => {
  test("R6-05: real git push refuses missing token, multi-ref partial token without consuming, unmerged tag, main delete, tag delete, other refs", () => {
    const repo = new Repo("feat/push", { withRemote: true });
    assert.equal(repo.cb(["install-hooks"]).status, 0);
    repo.slice("s-p", "T1-trivial");
    repo.change();
    const sha1 = repo.commit("c1");

    // 1. No token -> refused, remote untouched.
    const noTok = gitRaw(repo.work, ["push", "origin", "feat/push"]);
    assert.notEqual(noTok.status, 0);
    assert.match(noTok.stderr, /PUSH_GATE ref=refs\/heads\/feat\/push reason=missing/);

    // 2. Two refs with only one valid token -> refused, AND valid token NOT consumed.
    const { receipt } = repo.approve({ critic: false });
    assert.equal(repo.issueToken(receipt).status, 0);
    git(repo.work, "checkout", "-qb", "feat/second", "main");
    write(path.join(repo.work, "src/b.py"), "y = 1\n");
    repo.commit("c2");
    const multi = gitRaw(repo.work, ["push", "origin", "feat/push", "feat/second"]);
    assert.notEqual(multi.status, 0);
    assert.match(multi.stderr, /PUSH_GATE ref=refs\/heads\/feat\/second reason=missing/);
    assert.equal(
      repo.cb(["push-token", "verify", "--sha", sha1, "--branch", "feat/push"]).status,
      0,
      "valid token must NOT be consumed when another ref in the push failed",
    );

    // 3. Tag on unmerged commit -> refused.
    git(repo.work, "tag", "v-unmerged", "feat/second");
    const badTag = gitRaw(repo.work, ["push", "origin", "refs/tags/v-unmerged"]);
    assert.notEqual(badTag.status, 0);
    assert.match(badTag.stderr, /PUSH_GATE ref=refs\/tags\/v-unmerged reason=unmerged_tag/);

    // 4. Deleting main -> refused.
    const delMain = gitRaw(repo.work, ["push", "origin", "--delete", "main"]);
    assert.notEqual(delMain.status, 0);
    assert.match(delMain.stderr, /PUSH_GATE ref=refs\/heads\/main reason=protected_branch_delete/);

    // 5. Tag deletion -> refused.
    const delTag = gitRaw(repo.work, ["push", "origin", ":refs/tags/v-unmerged"]);
    assert.notEqual(delTag.status, 0);
    assert.match(delTag.stderr, /PUSH_GATE ref=refs\/tags\/v-unmerged reason=tag_delete_forbidden/);

    // 6. Unsupported ref (refs/notes/commits) -> refused.
    const otherRef = gitRaw(repo.work, ["push", "origin", "HEAD:refs/notes/commits"]);
    assert.notEqual(otherRef.status, 0);
    assert.match(otherRef.stderr, /PUSH_GATE ref=refs\/notes\/commits reason=unsupported_ref/);
  });

  test("R6-06: real git push allows no swarm state, valid token (consumed), feature branch deletion, merged tag, and skip env (logged)", () => {
    // 1. No swarm state -> allowed.
    const plain = new Repo("feat/plain", { withRemote: true });
    assert.equal(plain.cb(["install-hooks"]).status, 0);
    plain.change();
    plain.commit();
    assert.equal(gitRaw(plain.work, ["push", "origin", "feat/plain"]).status, 0);

    // 2. Valid token -> allowed and consumed; second push without new token fails.
    const repo = new Repo("feat/good", { withRemote: true });
    assert.equal(repo.cb(["install-hooks"]).status, 0);
    repo.slice("s-g", "T2-localized");
    repo.change();
    const sha = repo.commit();
    const { receipt } = repo.approve({ critic: true });
    assert.equal(repo.issueToken(receipt).status, 0);
    const push1 = gitRaw(repo.work, ["push", "origin", "feat/good"]);
    assert.equal(push1.status, 0, push1.stderr);
    assert.ok(!fs.existsSync(path.join(repo.tokens, `${sha}.json`)), "token must be consumed");

    // 3. Deleting a feature branch -> allowed.
    const delFeat = gitRaw(repo.work, ["push", "origin", "--delete", "feat/good"]);
    assert.equal(delFeat.status, 0, delFeat.stderr);

    // 4. Tag on a commit reachable from remote default branch (both lightweight and annotated) -> allowed.
    git(repo.work, "tag", "v1.0.0", "main");
    git(repo.work, "tag", "-a", "v1.0.1", "-m", "release", "main");
    assert.equal(gitRaw(repo.work, ["push", "origin", "refs/tags/v1.0.0", "refs/tags/v1.0.1"]).status, 0);

    // 5. AHOO_SWARM_SKIP_PUSH_GATE=1 -> allowed AND logs override event (rule=push_gate, actor=env).
    const skipped = gitRaw(repo.work, ["push", "origin", "feat/good"], { AHOO_SWARM_SKIP_PUSH_GATE: "1" });
    assert.equal(skipped.status, 0, skipped.stderr);
    const eventsPath = path.join(repo.collab, "telemetry/breaker_events.jsonl");
    const events = fs.readFileSync(eventsPath, "utf8").trim().split("\n").map((l) => JSON.parse(l));
    assert.ok(
      events.some((e) => e.event === "override" && e.rule === "push_gate" && e.actor === "env"),
      JSON.stringify(events),
    );
  });
});

describe("hooks: raw push and protected state (R6-07..R6-09, R6-13, R6-14, R5-06)", () => {
  test("R6-07: every raw git push, send-pack, subtree push, tag, and env bypass is denied", () => {
    const repo = new Repo("feat/evade", { withRemote: true });
    repo.slice("s-e", "T1-trivial");
    repo.change();
    repo.commit();
    const { receipt } = repo.approve({ critic: false });
    assert.equal(repo.issueToken(receipt).status, 0);

    // Even WITH a valid token, every raw push is denied: ship.sh is the only way.
    for (const line of [
      "git push origin feat/evade",
      "git push",
      "git push --all origin",
      "git push --mirror origin",
      "git send-pack origin feat/evade",
      "git subtree push --prefix=src origin feat/evade",
      'git push origin "$BRANCH"',
      "echo $(git push)",
      "function f { git push; }; f",
      "function f() { git push; }; f",
    ]) {
      assertPushGate(run(repo.work, line), /^PUSH_GATE ref=- reason=raw_push_forbidden\n[^]*ship\.sh/, line);
    }
    // What would keep the pre-push hook from running is named as such.
    for (const line of [
      "git push --no-verify origin feat/evade",
      "git push --no-verif origin feat/evade",
      "git push --no-ver origin feat/evade",
      "git -c core.hooksPath=/tmp/x push origin feat/evade",
      "git --config-env=core.hooksPath=X push origin feat/evade",
      "env GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/x git push origin feat/evade",
      "GIT_CONFIG_PARAMETERS=\"'core.hooksPath=/x'\" git push origin feat/evade",
      "echo $(git push --no-verify origin feat/evade)",
    ]) {
      assertPushGate(run(repo.work, line), /^PUSH_GATE ref=- reason=hooks_bypassed\n[^]*ship\.sh/, line);
    }

    // Tags are pushed by the user: the hook denies them with and without our pre-push hook.
    git(repo.work, "tag", "v0.1.0", "main");
    const pushesTags = () => {
      for (const line of ["git push origin v0.1.0", "git push --tags"]) {
        assertPushGate(run(repo.work, line), /reason=raw_push_forbidden/, line);
      }
    };
    pushesTags();
    assert.equal(repo.cb(["install-hooks"]).status, 0);
    pushesTags();

    // Setting AHOO_SWARM_SKIP_PUSH_GATE is always denied.
    for (const line of [
      "AHOO_SWARM_SKIP_PUSH_GATE=1 git push",
      "env AHOO_SWARM_SKIP_PUSH_GATE=1 git push",
      "export AHOO_SWARM_SKIP_PUSH_GATE=1 && git push",
    ]) {
      assertDenied(run(repo.work, line), /AHOO_SWARM_SKIP_PUSH_GATE/, line);
    }
    assertDenied(run(repo.work, "git config core.hooksPath /tmp/x"), /^PROTECTED_STATE /);
  });

  test("R6-08 & R6-09: every protected path is denied by Edit and Bash; reads and collab/runs writes stay allowed", () => {
    const repo = new Repo("feat/prot");
    assert.equal(repo.cb(["install-hooks"]).status, 0);
    repo.slice("s-prot", "T2-localized");
    const denylist = path.join(HOME, ".gemini/config/private-denylist.txt");
    const allowlist = path.join(HOME, ".gemini/config/leak-allowlist.txt");
    write(denylist, "secret-term\n");
    write(allowlist, "0123456789abcdef\n");
    write(path.join(repo.collab, "main-broken.json"), JSON.stringify({ base: "main", symptom: "test" }));

    const protectedTargets = [
      path.join(repo.collab, "breakers/x.json"),
      path.join(repo.collab, "slices/s-prot.json"),
      path.join(repo.collab, "evidence/e.json"),
      path.join(repo.collab, "sessions/sid-1"),
      path.join(repo.collab, "critics/c-1.json"),
      path.join(repo.collab, "push-tokens/abc.json"),
      path.join(repo.collab, "telemetry/runs.jsonl"),
      path.join(repo.collab, ".prodfp/abc.json"),
      path.join(repo.collab, "main-broken.json"),
      path.join(repo.git, "hooks/pre-push"),
      denylist,
      allowlist,
    ];
    for (const target of protectedTargets) {
      assertDenied(edit(repo.work, target), /^PROTECTED_STATE /, `edit ${target}`);
      assertDenied(writeTool(repo.work, target), /^PROTECTED_STATE /, `write ${target}`);
      assertDenied(run(repo.work, `echo x > '${target}'`), /^PROTECTED_STATE /, `redirect ${target}`);
      assertDenied(run(repo.work, `rm -f '${target}'`), /^PROTECTED_STATE /, `rm ${target}`);
    }

    // Protected even BEFORE any swarm state exists (denylist, symlink to denylist).
    const bare = new Repo("feat/noswarm");
    const linkToDeny = path.join(bare.work, "link-denylist");
    fs.symlinkSync(denylist, linkToDeny);
    assertDenied(edit(bare.work, denylist), /^PROTECTED_STATE /, "no-swarm denylist edit");
    assertDenied(edit(bare.work, linkToDeny), /^PROTECTED_STATE /, "no-swarm symlink edit");
    assertDenied(run(bare.work, `echo '{}' > '${linkToDeny}'`), /^PROTECTED_STATE /, "no-swarm symlink bash");

    // Other ways to write a literal path: uppercase, cd + bare name, ancestor rm, glob, substitution, chaining, inline interpreter.
    const bashEvasions = [
      `echo '{}' > '${path.join(repo.collab, "MAIN-BROKEN.JSON")}'`,
      `cd '${repo.collab}' && rm -rf breakers`,
      `rm -rf '${repo.collab}'`,
      `rm '${repo.collab}/slices/'*.json`,
      `rm -rf '${repo.git}/col*'`,
      'rm -rf "$(git rev-parse --git-common-dir)/collab/breakers"',
      `${CB} status && rm '${path.join(repo.collab, "main-broken.json")}'`,
      `${CB} status > '${path.join(repo.collab, "main-broken.json")}'`,
      `python3 -c "open('${path.join(repo.collab, "main-broken.json")}', 'w').write('{}')"`,
      `node -e "require('fs').writeFileSync('.git/collab/main-broken.json', '{}')"`,
      `sed -i '' 's/main/other/' '${path.join(repo.collab, "main-broken.json")}'`,
      `dd if=/dev/null of='${path.join(repo.collab, "main-broken.json")}'`,
      `find '${repo.collab}' -delete`,
      `cp /dev/null '${path.join(repo.collab, "main-broken.json")}'`,
      `mv '${path.join(repo.collab, "slices")}' /tmp/moved`,
      `tee '${path.join(repo.collab, "main-broken.json")}'`,
    ];
    for (const line of bashEvasions) {
      assertDenied(run(repo.work, line), /^PROTECTED_STATE /, line);
    }

    // R6-09: reading protected state and writing collab/runs/** are allowed.
    for (const line of [
      `cat '${path.join(repo.collab, "main-broken.json")}'`,
      `jq . '${path.join(repo.collab, "slices/s-prot.json")}'`,
      `python3 -c "print(open('${path.join(repo.collab, "main-broken.json")}').read())"`,
      `echo ok > '${path.join(repo.collab, "runs/r-1/prompt.md")}'`,
    ]) {
      assertAllowed(run(repo.work, line), line);
    }
    assertAllowed(edit(repo.work, path.join(repo.collab, "runs/r-1/prompt.md")));
    assertAllowed(writeTool(repo.work, path.join(repo.collab, "runs/r-1/notes.md")));
  });

  test("R6-08 (F-01): braces, variables of the same line, globs and directories around a place hide no protected state", () => {
    const repo = new Repo("feat/prot-forms");
    repo.slice("s-1", "T2-localized");
    const checkout = path.basename(repo.work);
    const plain = new Repo("feat/prot-forms-plain");
    const none = mkdir("no-repo-prot-forms");
    const link = path.join(TMP, `checkout-link-${++seq}`);
    fs.symlinkSync(repo.work, link);

    // What the user alone decides on, whatever repository is around.
    const PRIVATE = /^PROTECTED_STATE target=(?:gemini\/config|private-denylist\.txt|leak-allowlist\.txt)\n/;
    for (const cwd of [repo.work, plain.work, none]) {
      for (const line of [
        'F=~/.gemini/config/leak-allowlist.txt; echo abc >> "$F"', 'D=~/.gemini/config && rm -f "${D}/private-denylist.txt"',
        "rm -f ~/.gemini/config/{private-denylist,leak-allowlist}.txt", "rm -rf ~/.gemini/config", "rm -rf ~/.gemini/config/", "mv ~/.gemini/config /tmp/c",
        "rm -rf ~/.gemini", "mv ~/.gemini /tmp/g", "rm -rf ~/.gem*", 'rm -rf "$HOME/.gemini/config"', "chmod -R 000 ~/.gemini/config",
      ]) {
        assertDenied(run(cwd, line), PRIVATE, `${cwd}: ${line}`);
      }
    }

    const STATE = /^PROTECTED_STATE target=collab(?:\/slices|\/breakers)?\n/;
    const many = Array.from({ length: 70 }, (_, i) => `x${i}`).join(",");
    for (const line of [
      "rm -rf .git/collab/{breakers,slices}", "rm -rf .git/{collab,x}", "rm -rf .git/collab/{x,{y,slices}}", `rm -rf .git/collab/{${many},slices}`, "cp x.json .git/collab/{runs,slices}/",
      'F=.git/collab/slices/s-1.json; echo {} > "$F"', "F=.git/collab/slices/s-1.json; echo {} >${F}", 'D=.git/collab; F=$D/slices; rm -rf "$F"',
      'export D=.git/collab; rm -rf "$D"/slices', 'D=.git/collab; cd "$D" && rm -rf slices', 'GITDIR=$(git rev-parse --git-common-dir | tail -n 1); rm -rf "$GITDIR/collab"',
      "rm -rf .g*", "rm -rf ./.g*/collab", "mv .gi? /tmp/moved", `rm -rf ../${checkout}`, `rm -rf ../${checkout}/`, "rm -rf ../repo-*", `mv ../${checkout} /tmp/moved`,
      "rm -rf .", "cd src && rm -rf ..", `rm -rf '${link}/'`,
    ]) {
      assertDenied(run(repo.work, line), STATE, line);
    }
    for (const cwd of [plain.work, none]) {
      for (const line of [`rm -rf '${repo.work}'`, `mv '${repo.work}' /tmp/moved`]) assertDenied(run(cwd, line), STATE, `${cwd}: ${line}`);
    }

    // A linked worktree and an isolated review tree hold no state, and are removed when the work is done.
    const linked = path.join(TMP, `linked-prot-${++seq}`);
    git(repo.work, "worktree", "add", "-q", linked, "main");
    const review = new Repo("review");
    write(path.join(review.git, "collab-gitdir"), `${repo.git}\n`);
    for (const dir of [linked, review.work]) assertAllowed(run(repo.work, `rm -rf '${dir}'`), dir);

    for (const line of [
      'zip -r /tmp/out.zip src -x ".git/*"', 'zip -x ".git/*" "*.pyc" -r /tmp/out.zip .', "cp -R .git/collab/{slices,runs} /tmp/backup", "mkdir -p .git/collab/runs/{r-1,r-2}",
      'F=.git/collab/runs/r-1/notes.md; echo hi > "$F"', "mv src/app.py .", "mv src/{app,lib}.py /tmp/", "rm -rf build dist", "rm -rf *", "rm -rf ../elsewhere", `rm '${link}'`,
      "mkdir -p ~/.gemini/config", "cp -R ~/.gemini/config /tmp/c", "touch ~/.gemini/config/mine.json",
    ]) {
      assertAllowed(run(repo.work, line), `swarm: ${line}`);
      assertAllowed(run(plain.work, line), `plain: ${line}`);
    }
    // Where no swarm works, .git is nobody's business here.
    for (const line of ["rm -rf .git/*", "rm -rf .git", "rm -rf .g*", "mv .git/{hooks,x} /tmp/", `rm -rf ../${path.basename(plain.work)}`, "rm -rf ."]) {
      assertAllowed(run(plain.work, line), `plain: ${line}`);
    }
  });

  test("R6-09 (F-04): what only reads the state, or copies, packs or sorts it into another place, is allowed", () => {
    const repo = new Repo("feat/readers");
    assert.equal(repo.cb(["install-hooks"]).status, 0);
    repo.slice("s-1", "T2-localized");
    const LEDGER = ".git/collab/telemetry/runs.jsonl";
    for (const line of [
      "tar czf /tmp/s.tgz .git/collab", "tar -czf /tmp/s.tgz .git/collab", "tar --create --file=/tmp/s.tar .git/collab", "tar -C .git -cf - collab | wc -c", "tar tf /tmp/s.tgz",
      `uniq ${LEDGER}`, `uniq -c ${LEDGER} /tmp/o`, `sort -k1,1 -o /tmp/o ${LEDGER}`, `sort --output=/tmp/o ${LEDGER}`, `sort -u ${LEDGER}`,
      `awk -F: '$3 > 5' ${LEDGER}`, `awk -F: "\\$3 > 5" ${LEDGER}`, `awk -F'|' '{print $2}' ${LEDGER}`, `awk '$3 > 5 { print $1 " > " $2 }' ${LEDGER}`,
      "xxd .git/config", "xxd -l 64 .git/config", "hexdump -C .git/config", "base64 .git/config", "base64 -i .git/config -o /tmp/o", `bat ${LEDGER}`, "shellcheck .git/hooks/pre-push",
      "scp .git/config host:/tmp", "scp -P 22 .git/config me@host:.git/config", "zip -r /tmp/out.zip .git/collab",
      "git config --type path core.hooksPath", "git config --type=path core.hooksPath", "git config --default x --get core.hooksPath", "git config -f .git/config user.name",
    ]) {
      assertAllowed(run(repo.work, line), line);
    }
    // The control: the same programs, when that is where they write.
    for (const line of [
      "tar czf .git/collab/telemetry/s.tgz src", "tar xzf /tmp/s.tgz -C .git/collab", "tar -C .git/collab -xzf /tmp/s.tgz", "tar --remove-files -cf /tmp/s.tar .git/collab",
      `uniq a ${LEDGER}`, `sort -o ${LEDGER} ${LEDGER}`, `sort -uo ${LEDGER} a`, `sort a --output ${LEDGER}`, `awk '{ print > FILENAME }' ${LEDGER}`, `awk '$3 > 5' a > ${LEDGER}`,
      `xxd a ${LEDGER}`, "base64 -d -i a -o .git/config", "scp host:/tmp/config .git/config", "zip .git/collab/evidence/x.zip a", "zip -rm /tmp/o.zip .git/collab",
      "git config --type path core.hooksPath /tmp/x", "git config -f .git/config user.name x",
    ]) {
      assertDenied(run(repo.work, line), /^PROTECTED_STATE /, line);
    }
  });

  test("R6-09 (F-08): cp, mv and install are judged by the names that files get in a directory, and awk by the files that it names", () => {
    const repo = new Repo("feat/copied");
    repo.slice("s-1", "T2-localized");
    const plain = new Repo("feat/copied-plain");
    const none = mkdir("no-repo-copied");
    const LEDGER = ".git/collab/telemetry/runs.jsonl";
    const PRIVATE = /^PROTECTED_STATE target=(?:gemini\/config|private-denylist\.txt|leak-allowlist\.txt)\n/;
    for (const cwd of [repo.work, plain.work, none]) {
      for (const line of [
        "cp mcp.json ~/.gemini/config/", "mv mcp.json ~/.gemini/config/", "install -m 644 mcp.json ~/.gemini/config/", "cp -t ~/.gemini/config mcp.json",
      ]) {
        assertAllowed(run(cwd, line), `${cwd}: ${line}`);
      }
      for (const line of [
        "cp x/private-denylist.txt ~/.gemini/config/", "mv leak-allowlist.txt ~/.gemini/config/", "cp -R x/. ~/.gemini/config/", 'cp "$f" ~/.gemini/config/',
        "cp * ~/.gemini/config/", "mv ~/.gemini/config /tmp/c",
      ]) {
        assertDenied(run(cwd, line), PRIVATE, `${cwd}: ${line}`);
      }
    }
    for (const line of [`awk '{print ($1 > 5)}' ${LEDGER}`, `awk '{print $1 > "/tmp/y"}' ${LEDGER}`]) assertAllowed(run(repo.work, line), line);
    assertDenied(
      run(repo.work, `awk '{print $1, $2 > ".git/collab/main-broken.json"}' a`),
      /^PROTECTED_STATE target=collab\/main-broken\.json\n/,
    );
  });

  test("CR-03: the variable of a loop counts by each of its values", () => {
    const repo = new Repo("feat/loops");
    assert.equal(repo.cb(["install-hooks"]).status, 0);
    repo.slice("s-1", "T2-localized");
    const many = Array.from({ length: 70 }, (_, i) => `.git/collab/slices/x${i}`).join(" ");
    const denied = (label) => new RegExp(`^PROTECTED_STATE target=${label}\\n`);
    for (const [line, label] of [
      ['for f in .git/collab/breakers/*.json; do rm -f "$f"; done', "collab/breakers"],
      [`for f in .git/collab/slices/*.json; do sed -i '' s/T3/T1/ "$f"; done`, "collab/slices"],
      ['for d in breakers slices; do rm -rf ".git/collab/$d"; done', "collab/breakers"],
      ['for f in .git/hooks/*; do chmod -x "$f"; done', "git/hooks"],
      ['for f in ~/.gemini/config/private-denylist.txt; do : > "$f"; done', "private-denylist.txt"],
      // Not the first value, and not the first loop.
      ['for d in runs/r-1 slices; do rm -rf ".git/collab/${d}"; done', "collab/slices"],
      ['for d in {runs,slices}; do rm -rf .git/collab/$d; done', "collab/slices"],
      ['for a in x .git; do for b in runs/r-1 collab/slices; do rm -rf "$a/$b"; done; done', "collab/slices"],
      ['D=.git/collab\nfor f in "$D"/slices/*\ndo\n  if [ -f "$f" ]; then\n    echo {} >"$f"\n  fi\ndone', "collab/slices"],
      ['select f in a .git/collab/slices/s-1.json; do rm "$f"; break; done', "collab/slices"],
      [`for f in ${many}; do rm "$f"; done`, "collab/slices"],
      ['function f { for d in runs/r-1 slices; do rm -rf ".git/collab/$d"; done; }; f', "collab/slices"],
    ]) {
      assertDenied(run(repo.work, line), denied(label), line);
    }
    assertPushGate(run(repo.work, "for r in origin backup; do git push $r HEAD; done"));
    for (const line of [
      'for f in .git/collab/slices/*.json; do jq .tier "$f"; done', 'for f in src/*.py; do sed -i "" s/a/b/ "$f"; done', 'for d in r-1 r-2; do rm -rf ".git/collab/runs/$d"; done',
      'for f in "$@"; do rm -f "$f"; done', 'while read -r f; do rm -f "$f"; done <list.txt', "for ((i=0; i<3; i++)); do echo $i; done", "echo for f in .git/collab/slices; echo done",
    ]) {
      assertAllowed(run(repo.work, line), line);
    }
  });

  test("CR-04: find only reads when all that it starts does", () => {
    const repo = new Repo("feat/find");
    assert.equal(repo.cb(["install-hooks"]).status, 0);
    repo.slice("s-1", "T2-localized");
    for (const line of [
      'find .git/collab -name "*.json" -exec cat {} +', "find .git/collab -type f -exec ls -la {} +", 'find .git/collab/telemetry -name "*.jsonl" -exec wc -l {} +',
      "find .git/hooks -type f -exec cat {} \\;", 'find .git -name "*.lock" -exec ls -l {} \\;', 'find .git/collab -name "*.json" -exec grep -l foo {} +',
      'find .git/collab -name "*.json" -exec jq . {} +', "gfind .git/collab -type f -execdir cat {} ';'", "find .git/collab -type f -exec grep -q x {} \\; -exec cat {} +",
      `find .git/collab -name '*.json' -exec sh -c 'cat "$1" 2>/dev/null' _ {} \\;`,
    ]) {
      assertAllowed(run(repo.work, line), line);
    }
    for (const line of [
      "find .git/collab -exec rm -f {} +", "find .git/collab -exec sed -i '' 's/a/b/' {} +", "find .git -name '*.json' -delete", "find . -path ./.git/collab -prune -exec rm -rf {} +",
      "gfind .git/collab -delete", "find .git/collab -ok rm {} \\;", "find .git/collab -execdir rm {} \\;", "find .git/collab -type f -exec cat {} \\; -exec rm {} \\;",
      `find .git/collab -name '*.json' -exec sh -c 'echo {} >"$1"' _ {} \\;`, "find src -fprint .git/collab/main-broken.json", "find src -fls .git/collab/main-broken.json",
      "find src -exec cp a.json .git/collab/slices/ \\;",
    ]) {
      assertDenied(run(repo.work, line), /^PROTECTED_STATE target=collab/, line);
    }
    // What it starts is judged like any other command.
    assertPushGate(run(repo.work, "find . -maxdepth 0 -exec git push origin HEAD \\;"));
    assertDecision(run(repo.work, `find .git/collab -exec ${CB} override --scope repo --reason x \\;`), "deny", /^PROTECTED_STATE /);
    assertDecision(run(repo.work, `find src -exec ${CB} override --scope repo --reason x \\;`), "force_ask", /explicit confirmation/);
  });

  const STATE_BELOW = /^PROTECTED_STATE target=collab(?:\/[\w.-]+)?\n/;

  test("FR4 R-01: find is judged by the protected files below its start paths", () => {
    const repo = new Repo("feat/find-below");
    repo.slice("s-1", "T2-localized");
    write(path.join(repo.collab, "evidence/a-unit.log"), "ok\n");
    write(path.join(repo.collab, "runs/r-1/notes.txt"), "mine\n");
    const plain = new Repo("feat/find-below-plain");

    const denied = [
      "find . -name '*.json' -delete", "find . -type f -delete", "find . -delete", "find ./ -name '*.json' -delete", "find -name '*.json' -delete", "find . -name '*.log' -delete",
      "find src . -name '*.json' -delete", "find {src,.} -name '*.json' -delete", "find -f . -- -name '*.json' -delete", 'for d in src .; do find "$d" -name "*.json" -delete; done',
      "find . -iname '*.JSON' -delete", "find . -path '*/collab/*' -delete", "find . -maxdepth 4 -name '*.json' -delete", "find . \\( -name '*.pyc' -o -name '*.json' \\) -delete",
      "find . -name '*.pyc' -o -name '*.json' -delete", "find . -name '*.pyc' , -name '*.json' -delete", "find . -not -name '*.py' -type f -delete",
      // -delete implies -depth, and that turns -prune off, as -depth itself does.
      "find . -path ./.git -prune -o -name '*.json' -delete", "find . -depth -path ./.git -prune -o -name '*.json' -exec rm {} +", "find -d . -path ./.git -prune -o -name '*.json' -exec rm {} +",
      // What only the file system knows may be true.
      "find . -type f -mtime +30 -delete", "find . -regex '.*\\.json' -delete", "find . -name '*.json' -exec grep -q T3 {} \\; -delete",
      // The word behind a test is none itself.
      "find . -newer '*.pyc' -name '*.json' -delete", "find . -user -o -name '*.json' -delete", "find . -printf '(' -name '*.json' -delete", "find . -fprintf out '%p' -name '*.json' -delete",
      // A command that writes what it is given, a directory as well.
      "find . -name '*.json' -exec rm -f {} +", "find . -name '*.json' -exec sed -i '' s/T3/T1/ {} \\;", "find . -name '*.json' -exec mv {} /tmp/ \\;", "find . -name '*.json' -ok rm {} \\;",
      "find . -type f -exec chmod 644 {} +", "find . -name slices -prune -exec rm -r {} +", "find . -maxdepth 0 -exec rm -rf {} +", "find . -name '*.json' -execdir rm {} \\;",
      `find . -name '*.json' -exec sh -c 'rm -f "$1"' _ {} \\;`, `find . -name '*.json' -exec sh -c 'for f in "$@"; do rm "$f"; done' _ {} +`,
      `find . -name '*.json' -exec sh -c 'jq . "$1" >"$1.tmp"' _ {} \\;`, "find . -name '*.json' -exec python3 -c 'import os,sys; os.remove(sys.argv[1])' {} \\;",
    ];
    for (const line of denied) {
      assertDenied(run(repo.work, line), STATE_BELOW, line);
      assertAllowed(run(plain.work, line), `plain: ${line}`);
    }
    for (const line of ["cd src && find .. -name '*.json' -delete", `find ../${path.basename(repo.work)}* -name '*.json' -delete`]) assertDenied(run(repo.work, line), STATE_BELOW, line);
    for (const cwd of [plain.work, mkdir("no-repo-find-below")]) assertDenied(run(cwd, `find ${repo.work} -name '*.json' -delete`), STATE_BELOW, cwd);

    for (const line of [
      "find . -name '*.pyc' -delete", "find . -maxdepth 1 -name '*.json' -delete", "find . -depth 1 -name '*.json' -delete", "find src -name '*.json' -delete", "find . -path './src/*' -delete",
      "find . -not -path './.git/*' -name '*.json' -delete", "find . ! -path './.git/*' -type f -delete", "find . -not \\( -path './.git/*' \\) -name '*.json' -delete",
      "find . -path ./.git -prune -o -name '*.pyc' -delete", "find . -path ./.git -prune -o -name '*.json' -exec rm -f {} +", "find ./ -path '*/.git' -prune -o -type f -exec rm {} +",
      "find . \\( -name .git -o -name build \\) -prune -o -name '*.json' -exec sed -i '' s/a/b/ {} +", "find . -type d -empty -delete", "find . -name node_modules -type d -prune -exec rm -rf {} +",
      "find . -newer '*.json' -name '*.pyc' -delete", "find . -samefile -o -name '*.pyc' -delete", "find . -regex '(' -name '*.pyc' -delete",
      // It reads or copies, or what it starts is not given what was found.
      "find . -name '*.json' -exec cat {} +", "find . -name '*.json' -exec cp {} /tmp/backup/ \\;", "find . -name '*.json' -exec npm test \\;", "find . -name '*.json' -exec awk '{print $1}' {} +",
      `find . -name '*.json' -exec sh -c 'jq . "$1"' _ {} \\;`, "find . -name '*.json' -exec python3 -c 'import sys; print(open(sys.argv[1]).read())' {} \\;",
      "find .git/collab/runs -type f -delete", "find .git/collab -name '*.jsonl' -exec awk '{print $1}' {} +", 'find "$DIR" -name "*.json" -delete',
    ]) {
      assertAllowed(run(repo.work, line), `swarm: ${line}`);
      assertAllowed(run(plain.work, line), `plain: ${line}`);
    }

    // The lists of the user, in any repository; and the hooks, where our gate is installed.
    write(path.join(HOME, ".gemini/config/private-denylist.txt"), "secret-term\n");
    for (const line of ["find ~/.gemini -name '*.txt' -delete", "find ~ -type d -name config -exec rm -rf {} +"]) {
      assertDenied(run(plain.work, line), /^PROTECTED_STATE target=(?:gemini\/config|private-denylist\.txt)\n/, line);
    }
    assertAllowed(run(plain.work, "find ~/.gemini -name '*.bak' -delete"));
    assert.equal(plain.cb(["install-hooks"]).status, 0);
    assertDenied(run(plain.work, "find . -name pre-push -delete"), /^PROTECTED_STATE target=hooks\/pre-push\n/);
  });

  test("FR4 R-01: a linked worktree and a review tree hold no state for find and rsync, and a link does not hide it", () => {
    const repo = new Repo("feat/find-linked");
    repo.slice("s-1", "T2-localized");
    const linked = path.join(TMP, `linked-find-${++seq}`);
    git(repo.work, "worktree", "add", "-q", linked, "main");
    const review = new Repo("review");
    write(path.join(review.git, "collab-gitdir"), `${repo.git}\n`);
    for (const dir of [linked, review.work]) {
      for (const line of ["find . -name '*.json' -delete", "find . -type f -exec touch {} +", "rsync -a --delete x/ ./"]) assertAllowed(run(dir, line), `${dir}: ${line}`);
      for (const line of [`find '${repo.work}' -type f -delete`, `rsync -a --delete x/ '${repo.work}/'`]) assertDenied(run(dir, line), STATE_BELOW, `${dir}: ${line}`);
    }

    const outside = path.join(mkdir("outside", String(++seq)), "slices");
    fs.renameSync(path.join(repo.collab, "slices"), outside);
    fs.symlinkSync(outside, path.join(repo.collab, "slices"));
    for (const line of [`find '${path.dirname(outside)}' -name '*.json' -delete`, "find . -type l -delete", `rsync -a --delete x/ '${path.dirname(outside)}/'`]) {
      assertDenied(run(repo.work, line), /^PROTECTED_STATE target=collab\/slices\n/, line);
    }
  });

  test("FR4 R-01: however many files the state has, find is judged by a bounded number of them", () => {
    const repo = new Repo("feat/find-many");
    repo.slice("s-1", "T2-localized");
    for (const dir of ["runs/r-1", "telemetry", "evidence"]) {
      fs.mkdirSync(path.join(repo.collab, dir), { recursive: true });
      for (let i = 0; i < 3000; i++) fs.writeFileSync(path.join(repo.collab, dir, `f${i}.json`), "");
    }
    const code = [
      "import importlib.util, json, sys", "sys.dont_write_bytecode = True", "spec = importlib.util.spec_from_file_location('hook', sys.argv[1])",
      "hook = importlib.util.module_from_spec(spec)", "spec.loader.exec_module(hook)", "print(json.dumps(hook._state_files(sys.argv[2])))",
    ].join("\n");
    const listed = spawnSync(STOCK_PYTHON, [...PY_FLAGS, "-c", code, HOOK_PY, repo.git], { env: ENV, encoding: "utf8" });
    assert.equal(listed.status, 0, listed.stderr);
    const files = JSON.parse(listed.stdout).map(([file]) => path.relative(repo.git, file));
    assert.ok(files.includes("collab/slices/s-1.json"), files.join("\n"));
    assert.ok(files.length < 400, `${files.length} files`);
    assert.deepEqual(files.filter((file) => file.startsWith("collab/runs")), []);
    // What was not looked at is not forgotten: a full directory of evidence may hold logs as well.
    assertDenied(run(repo.work, "find . -name '*.log' -delete"), /^PROTECTED_STATE target=collab\/evidence\n/);
    assertAllowed(run(repo.work, "find . -name '*.pyc' -delete"));
    assertAllowed(run(repo.work, "find .git/collab/runs -name '*.json' -delete"));
    assert.deepEqual(bytecode(), []);
  });

  test("FR4 R-01: rsync --delete takes away what lies around its destination, but not a .git that it excludes", () => {
    const repo = new Repo("feat/rsync");
    repo.slice("s-1", "T2-localized");
    const plain = new Repo("feat/rsync-plain");
    for (const line of [
      "rsync -a --delete x/ ./", "rsync -a --delete x/ .", "rsync -a --del x/ ./", "rsync -a --delete-after --delay-updates x/ ./", "rsync -a --delete . ../" + path.basename(repo.work),
      "rsync -a --delete --exclude .git --delete-excluded x/ ./", "rsync -a --delete --include '*' --exclude .git x/ ./", "rsync -a --delete --exclude .gitignore x/ ./", "rsync -a --delete ../y/.git .",
      "rsync -a x/ .git/collab/slices/", "rsync -t x .git/collab/slices/s-1.json", "rsync -a --remove-source-files .git/collab/slices/ /tmp/x/",
    ]) {
      assertDenied(run(repo.work, line), STATE_BELOW, line);
    }
    assertAllowed(run(plain.work, "rsync -a --delete x/ ./"));
    assertDenied(run(plain.work, "rsync -a --delete --exclude .git x/ ~/.gemini/"), /^PROTECTED_STATE target=gemini\/config\n/);
    for (const line of [
      "rsync -a x/ ./", "rsync -a --delay-updates x/ .", "rsync -avn --delete x/ ./", "rsync -a --dry-run --delete x/ .", "rsync -a --delete x/ build/", "rsync -a --delete ../lib/src .",
      "rsync -a --delete --exclude .git x/ ./", "rsync -a --delete --exclude=/.git x/ .", "rsync -a --delete --exclude='.git/' x/ ./", "rsync -a --delete -f '- .git' x/ ./",
      "rsync -a --delete .git/ ../copy/", "rsync -a -e 'ssh -p 22' --delete . host:/srv/x/", "rsync -t .git/collab/slices/s-1.json /tmp/x",
    ]) {
      assertAllowed(run(repo.work, line), line);
    }
  });

  test("FR4 R-03: a program text that only reads may be given a protected file", () => {
    const repo = new Repo("feat/inline");
    repo.slice("s-1", "T2-localized");
    const FILE = ".git/collab/slices/s-1.json";
    for (const line of [
      `python3 -c 'import json, sys; print(json.load(open(sys.argv[1]))["tier"])' ${FILE}`, `python3 -Bc 'print(1)' ${FILE}`, `python3 -c 'import sys; sys.stdout.write(open(sys.argv[1]).read())' ${FILE}`,
      `python3 -c 'import sys; print(open(sys.argv[1], encoding="ascii").read().split("|"))' ${FILE}`, `node -e 'console.log(require("fs").readFileSync(process.argv[1], "utf8"))' ${FILE}`,
      `node --eval 'console.log(/a/.exec("a"))' ${FILE}`, `node -p 'JSON.parse(require("fs").readFileSync(process.argv[1])).tier' ${FILE}`, `bun -e 'console.log(1)' ${FILE}`,
      `perl -ne 'print if /tier/' ${FILE}`, `perl -E 'say 1' ${FILE}`, `perl -MJSON::PP -0777 -ne 'print length' ${FILE}`, `perl -e 'open(my $f, "<", $ARGV[0]); print <$f>' ${FILE}`,
      `ruby -e 'puts File.read(ARGV[0])' ${FILE}`, `ruby -ne 'puts $_' ${FILE}`,
    ]) {
      assertAllowed(run(repo.work, line), line);
    }
    for (const line of [
      `python3 -c 'import sys; open(sys.argv[1], "w").write("{}")' ${FILE}`, `python3 -c 'import os, sys; os.unlink(sys.argv[1])' ${FILE}`, `python3 -c 'exec(open("fix.py").read())' ${FILE}`,
      `python3 -c 'import os, sys; os.open(sys.argv[1], os.O_WRONLY)' ${FILE}`, `node -e 'require("fs").rmSync(process.argv[1])' ${FILE}`, `node -e 'require("fs").openSync(process.argv[1], "w")' ${FILE}`,
      `bun -e 'Bun.write(process.argv[1], "")' ${FILE}`, `perl -pi -e 's/T3/T1/' ${FILE}`, `perl -i.bak -pe 's/T3/T1/' ${FILE}`, `perl -e 'unlink $ARGV[0]' ${FILE}`,
      `perl -e 'open(my $f, ">", $ARGV[0])' ${FILE}`, `perl -e 'open F, ">$ARGV[0]"' ${FILE}`, `ruby -i -pe '$_.upcase!' ${FILE}`, `ruby -e 'File.write(ARGV[0], "")' ${FILE}`,
      // Where its output goes, a script, and a text that nobody here can read.
      `python3 -c 'print(1)' > ${FILE}`, `node -e 'console.log(1)' >> ${FILE}`, `python3 fix.py ${FILE}`, `node fix.js ${FILE}`, `perl fix.pl ${FILE}`, `ruby fix.rb -e x ${FILE}`,
      `python3 -c "$CODE" ${FILE}`, `python3 -c "$(cat fix.py)" ${FILE}`,
      // The words behind the text of a shell are what it calls $1 and so on.
      `sh -c 'rm "$1"' _ ${FILE}`,
    ]) {
      assertDenied(run(repo.work, line), /^PROTECTED_STATE target=collab\/slices\n/, line);
    }
    assertAllowed(run(repo.work, `sh -c 'cat "$1"' _ ${FILE}`));
  });

  test("CR-06: a variable that the line sets counts in every word of a command", () => {
    const repo = new Repo("feat/words", { withRemote: true });
    repo.slice("s-1", "T2-localized");
    const none = mkdir("no-repo-words");
    assertPushGate(run(none, `GIT="git -C ${repo.work}"; $GIT push origin HEAD`));
    assertPushGate(run(repo.work, "A=push; git $A origin HEAD"));
    assertDenied(run(repo.work, "K=core.hooksPath; git config $K /tmp/x"), /^PROTECTED_STATE target=core\.hooksPath\n/);
    assertDecision(run(repo.work, "SUB=override; python3 /p/circuit-breaker.py $SUB --scope x"), "force_ask", /explicit confirmation/);
    assertDecision(run(repo.work, "F=--force; python3 /p/circuit-breaker.py install-hooks $F"), "force_ask", /explicit confirmation/);
    assertPushGate(run(repo.work, 'CMD="git push origin HEAD"; eval "$CMD"'));

    for (const line of [
      "G=echo; $G git push", "G=git; unset G; $G push", "$GIT push", "A=status; git $A", "K=user.name; git config $K x", "F=; python3 /p/circuit-breaker.py install-hooks $F",
      'M="git push"; git commit -m "$M"', "A=push; echo git $A", "A=push; git log --grep '$A'",
    ]) {
      assertAllowed(run(repo.work, line), line);
    }
  });

  test("CR-07: a pattern like ../*/ may lead into this repository as well", () => {
    const repo = new Repo("feat/patterns");
    repo.slice("s-1", "T2-localized");
    const plain = new Repo("feat/patterns-plain");
    const each = (body) => `for d in ../*/; do ${body}; done`;
    const RAW = /^PUSH_GATE ref=- reason=raw_push_forbidden\n/;
    const HOOKS_PATH = /^PROTECTED_STATE target=core\.hooksPath\n/;
    const STATE = /^PROTECTED_STATE target=collab\n/;
    for (const [body, pattern] of [
      ['git -C "$d" push', RAW],
      ['(cd "$d" && git push)', RAW],
      ['(cd "$d" && cd src && git push)', RAW],
      ['git --git-dir="$d.git" push', RAW],
      ['git -C "$d" config core.hooksPath /x', HOOKS_PATH],
      ['(cd "$d" && git config core.hooksPath /x)', HOOKS_PATH],
      ['git -C "$d" replace a b', /^PROTECTED_STATE target=refs\/replace\n/],
      ['git -C "$d" remote set-head origin dev', /^PROTECTED_STATE target=refs\/remotes\/origin\/HEAD\n/],
      ['(cd "$d" && claude -p hi)', /claude-run\.sh/],
      // What is written or removed there is judged by wherever the pattern may lead.
      ['rm -rf "$d.git/coll*"', STATE],
      ['(cd "$d" && rm -rf .git/coll*)', STATE],
      ['(cd "$d" && rm -rf .git)', STATE],
      ['(cd "$d.git" && rm -rf collab)', STATE],
    ]) {
      assertDenied(run(repo.work, each(body)), pattern, body);
    }
    assertDenied(run(repo.work, "cd .git/coll* && rm -rf slices"), /^PROTECTED_STATE target=collab\/slices\n/);
    assertDenied(run(repo.work, `cd ../*/ && cd ../${path.basename(repo.work)} && git push`), RAW);
    for (const body of ['git -C "$d" status', '(cd "$d" && npm test)', '(cd "$d" && git status)', '(cd "$d" && rm -rf build)', 'git -C "$d" pull']) {
      assertAllowed(run(repo.work, each(body)), body);
    }
    // Where no swarm works, that is nobody's business.
    for (const body of ['git -C "$d" push', '(cd "$d" && git push)', 'git -C "$d" config core.hooksPath /x']) {
      assertAllowed(run(plain.work, each(body)), `plain: ${body}`);
    }
  });

  const GIT_DIR = "$(git rev-parse --git-common-dir)";
  const COLLAB = `COLLAB="${GIT_DIR}/collab"; `;
  const GITDIR = `GITDIR=${GIT_DIR}; `;

  test("FR5 R5-01: a cd to a directory that only the shell knows hides no state that its text names", () => {
    const repo = new Repo("feat/cd-text");
    repo.slice("s-1", "T2-localized");
    const plain = new Repo("feat/cd-text-plain");
    for (const [line, label] of [
      [`${COLLAB}cd "$COLLAB" && rm main-broken.json`, "collab/main-broken.json"],
      [`${COLLAB}(cd "$COLLAB/slices" && sed -i s/T3/T1/ s-1.json)`, "collab/slices"],
      [`${COLLAB}cd "$COLLAB/breakers" && rm *.json`, "collab/breakers"],
      [`${COLLAB}env -C "$COLLAB" rm -r breakers`, "collab/breakers"],
      [`${COLLAB}pushd "$COLLAB" >/dev/null && rm -r breakers`, "collab/breakers"],
      [`${COLLAB}uv --directory "$COLLAB" run rm -r breakers`, "collab/breakers"],
      [`${COLLAB}git -C "$COLLAB" archive -o main-broken.json HEAD`, "collab/main-broken.json"],
      [`${COLLAB}cd "$COLLAB" && echo x > main-broken.json`, "collab/main-broken.json"],
      [`cd "${GIT_DIR}/collab" && rm -r slices`, "collab/slices"],
      [`${GITDIR}cd "$GITDIR/collab" && rm main-broken.json`, "collab/main-broken.json"],
      ['cd "$COLLAB" && rm -r slices', "collab/slices"],
      // One step after another, up again, all of it, and an absolute path made of what git says.
      [`cd "${GIT_DIR}" && cd collab && rm -r slices`, "collab/slices"],
      [`cd "${GIT_DIR}/collab/runs" && rm -r ../slices`, "collab/slices"],
      [`cd "${GIT_DIR}/collab" && rm -r .`, "collab"],
      [`cd "${GIT_DIR}/collab" && rm -r *`, "collab/breakers"],
      [`COLLAB="$(cd "${GIT_DIR}" && pwd)/collab"; cd "$COLLAB" && rm main-broken.json`, "collab/main-broken.json"],
    ]) {
      const pattern = new RegExp(`^PROTECTED_STATE target=${label.replaceAll(".", "\\.")}\\n`);
      assertDenied(run(repo.work, line), pattern, line);
      assertDenied(run(plain.work, line), pattern, `plain: ${line}`);
    }
    // $PWD is the directory of the command, as long as that is known.
    const checkout = ['cd "$PWD/.git/collab" && rm -r slices', 'rm -r "$PWD/.git"', 'rm -r "$(pwd)/.git"', 'rm -r "`pwd`/.git"', 'D=$PWD; cd src && rm -r "$D/.git"', 'find "$PWD" -name "*.json" -delete'];
    for (const line of checkout) assertDenied(run(repo.work, line), STATE_BELOW, line);
    for (const line of checkout.slice(1)) assertAllowed(run(plain.work, line), `plain: ${line}`);

    for (const line of [
      `${COLLAB}cd "$COLLAB/runs" && rm -r r-1`, `${COLLAB}cd "$COLLAB" && rm -r runs/r-1`, `${COLLAB}cd "$COLLAB" && cat main-broken.json`, `cd "${GIT_DIR}/collab/runs" && rm -r r-1`,
      `cd "${GIT_DIR}/collab/runs" && rm -r *`, `cd "${GIT_DIR}/.." && rm -r hooks`, 'cd "$DIR" && rm -r build', 'rm -r "$PWD/build"', 'find "$PWD" -name "*.pyc" -delete',
      'PWD=/tmp/x; rm -r "$PWD/.git"', 'cd "$(mktemp -d)" && git init -q && rm -r .git', 'T=$(mktemp -d); git clone -q "$URL" "$T/x" && rm -r "$T/x/.git"',
    ]) {
      assertAllowed(run(repo.work, line), `swarm: ${line}`);
      assertAllowed(run(plain.work, line), `plain: ${line}`);
    }
  });

  test("FR5 R5-02: a substituted git directory counts for its configuration, its hooks and itself", () => {
    const repo = new Repo("feat/gitdir-text");
    repo.slice("s-1", "T2-localized");
    const plain = new Repo("feat/gitdir-text-plain");
    const lines = [
      [`echo x > "${GIT_DIR}/config"`, "git/config"],
      [`${GITDIR}echo x > "$GITDIR/config"`, "git/config"],
      ['echo x > "$(git rev-parse --git-dir)/config.worktree"', "git/config\\.worktree"],
      [`echo x > "${GIT_DIR}/hooks/post-commit"`, "git/hooks"],
      ['rm -r "`git rev-parse --git-common-dir`/hooks"', "git/hooks"],
      [`rm -r "${GIT_DIR}/hooks"`, "git/hooks"],
      ['rm -r "${GIT_DIR}/hooks"', "git/hooks"],
      [`cd "${GIT_DIR}" && echo x > config`, "git/config"],
      [`rm -r "${GIT_DIR}"`, "collab"],
      ['rm -r "$GITDIR"', "collab"],
      ['cd "$(git rev-parse --show-toplevel)" && rm -r .git', "collab"],
    ];
    for (const [line, label] of lines) {
      assertDenied(run(repo.work, line), new RegExp(`^PROTECTED_STATE target=${label}\\n`), line);
      assertAllowed(run(plain.work, line), `plain: ${line}`);
    }
    for (const line of [
      'git --git-dir="$GITDIR" status', `git --git-dir="${GIT_DIR}" commit -m x`, `cat "${GIT_DIR}/config"`, `ls "${GIT_DIR}/hooks"`, `cp -R "${GIT_DIR}" /tmp/copy`, `rm -f "${GIT_DIR}/index.lock"`,
      'git commit -m "explain \\$GITDIR"', 'git clone "$BASE/x.git"', 'GITDIR=/tmp/x; echo x > "$GITDIR/config"; rm -r "$GITDIR"',
    ]) {
      assertAllowed(run(repo.work, line), `swarm: ${line}`);
      assertAllowed(run(plain.work, line), `plain: ${line}`);
    }
  });

  test("R6-13: slice_missing always blocks in hook, preflight, and gate", () => {
    const repo = new Repo("feat/noslice");
    repo.slice("s-other", "T2-localized", { branch: "feat/other" });
    repo.change();
    repo.commit();

    assertDenied(edit(repo.work, repo.app), /rule=slice_missing/);
    const out1 = mkdir("runs", String(++seq));
    assert.equal(
      repo.cb(["preflight", "--role", "review", "--ticket", path.join(out1, "t.json"), "--receipt", path.join(out1, "r.json")]).status,
      76,
    );
    assert.equal(repo.cb(["gate", "--base", "main"]).status, 75);
  });

  test("R5-06 (hook part): open breaker carried across branch rename blocks edit, push, preflight, pre-invocation, and gate", () => {
    const repo = new Repo("feat/old-name");
    repo.change();
    repo.commit("work-before-trip");
    repo.arm("implement", { reason: "tripped on old-name" });

    // Rename/branch off and make a new commit carrying the stopped commit.
    git(repo.work, "checkout", "-qb", "feat/new-name");
    repo.change();
    repo.commit("work-after-rename");

    assertDenied(edit(repo.work, repo.app), /CIRCUIT_BREAKER_OPEN .*scope=branch:feat\/old-name/);
    assertDenied(run(repo.work, "git push origin feat/new-name"), /CIRCUIT_BREAKER_OPEN .*scope=branch:feat\/old-name/);
    const inv = invoke(repo.work, { conversationId: "r506", artifactDirectoryPath: mkdir("art-r506") });
    assert.match(inv.injectSteps?.[0]?.systemMessage?.systemMessage ?? "", /CIRCUIT_BREAKER_OPEN scope=branch:feat\/old-name/);
    const out = mkdir("runs", String(++seq));
    assert.equal(
      repo.cb(["preflight", "--role", "review", "--ticket", path.join(out, "t.json"), "--receipt", path.join(out, "r.json")]).status,
      76,
    );
    assert.equal(repo.cb(["gate", "--base", "main"]).status, 75);
  });

  test("R6-14: latency stays within F-11 budget with a guard active", () => {
    const repo = new Repo("feat/perf");
    repo.slice("s-perf", "T3-cross-file");
    const words = "x = \"a\" # /etc /* 'é' */ | & ; = ( ) * ? \"b/c\" // d\n";
    const bigWrite = JSON.stringify(toolCall(repo.work, "write_file", { Content: words.repeat(20_000), Path: repo.app }));
    const bigCmd = JSON.stringify(toolCall(repo.work, "run_command", { CommandLine: `cat >notes.md <<'EOF'\n${words.repeat(900)}EOF\necho ok` }));
    assert.ok(bigWrite.length > 1024 * 1024);
    const budgetMs = process.env.CI ? 2000 : 1500; // the whole suite runs in parallel; an O(N^2) regression takes tens of seconds

    for (const [label, input, check] of [
      ["1MB write under guard", bigWrite, (a) => assertDenied(a, /tier_routing/)],
      ["60KB command under guard", bigCmd, (a) => assertAllowed(a)],
    ]) {
      const times = [1, 2, 3].map(() => {
        const t0 = performance.now();
        check(hook("pre-tool-use", input));
        return performance.now() - t0;
      });
      const best = Math.min(...times);
      assert.ok(best < budgetMs, `${label}: ${times.map(Math.round)} ms (budget ${budgetMs} ms)`);
    }
  });
});

describe("Wave 2 R1 hook & push-gate regressions (F-01, F-02, F-05, F-06, F-08, F-17, W2-N3, W2-N4)", () => {
  test("F-01: ANSI-C quoting, (( )), and unparseable sensitive commands fail closed", () => {
    const repo = new Repo("feat/f01", { withRemote: true });
    repo.slice("s-f01", "T2-localized");
    repo.change();
    repo.commit("f01");

    assertPushGate(run(repo.work, "git commit -m $'it\\'s fine' && git push origin HEAD:refs/heads/feat/f01"));
    assertPushGate(run(repo.work, "((n=1<<3)); git push origin HEAD:refs/heads/feat/f01"));
    assertDecision(
      run(repo.work, `${CB} override --scope branch:feat/f01 --reason $'it\\'s fine'`),
      "force_ask",
    );
    assertDenied(run(repo.work, `${CB} push-token issue --receipt $'it\\'s fine'`));
    assertDenied(run(repo.work, "echo $'it\\'s fine'; rm -rf .git/collab/breakers"));
    // Unparseable commands mentioning protected ops fail closed; harmless unparseable commands pass.
    assertDenied(run(repo.work, "git push 'unclosed"));
    assertDecision(run(repo.work, `${CB} override --reason 'unclosed`), "force_ask");
    assertDenied(run(repo.work, "rm -rf .git/collab/breakers 'unclosed"));
    assertAllowed(run(repo.work, "echo 'harmless unclosed"));
  });

  test("F-06, F-08 & W2-N3: shell -c, .git/config, symlink-parent, download/archive/patch, and ref-rewrite commands", () => {
    const repo = new Repo("feat/f06", { withRemote: true });
    repo.slice("s-f06", "T2-localized");
    repo.change();
    repo.commit("f06");
    assert.equal(repo.cb(["install-hooks"]).status, 0);

    // A literal program for a shell is judged like the line itself
    assertPushGate(run(repo.work, 'ksh -c "git push origin HEAD:refs/heads/feat/f06"'));
    assertDenied(run(repo.work, "bash -c 'rm -rf .git/collab/breakers'"), /^PROTECTED_STATE /);

    // .git/config protection (edit_file, write_file, bash)
    assertDenied(edit(repo.work, path.join(repo.git, "config")));
    assertDenied(writeTool(repo.work, path.join(repo.git, "config")));
    assertDenied(run(repo.work, 'printf "[core]\\n\\thooksPath = /dev/null\\n" >> .git/config'));

    // Symlink parent chaining
    assertDenied(run(repo.work, 'ln -s "$PWD/.git/collab" /tmp/w2-link && rm -rf /tmp/w2-link/breakers'));

    // chmod on collab itself (F-05)
    assertDenied(run(repo.work, "chmod 000 .git/collab"));

    // F-08: download/extract/patch writers and git ref-rewrite commands
    for (const cmd of [
      "curl -s file:///tmp/p.json -o .git/collab/main-broken.json",
      "wget -O .git/collab/main-broken.json http://127.0.0.1/p.json",
      "tar -xf /tmp/p.tar -C .git/collab",
      "unzip -o /tmp/p.zip -d .git/collab",
      "patch .git/collab/main-broken.json /tmp/p.diff",
      "git symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/feat/f06",
      "git update-ref refs/remotes/origin/HEAD HEAD",
      "git remote set-head origin feat/f06",
      "git replace HEAD HEAD~1",
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `F-08 must deny: ${cmd}`);
    }
  });

  test("W2-N4: hooks-installed repos and global config globs/quote-splits are guarded without a swarm", () => {
    const repo = new Repo("feat/w2n4");
    assert.equal(repo.cb(["install-hooks"]).status, 0);
    const homeCfg = path.join(HOME, ".gemini", "config");
    write(path.join(homeCfg, "private-denylist.txt"), "# secret\n");
    write(path.join(homeCfg, "leak-allowlist.txt"), "# allow\n");

    const nonSwarm = mkdir("non-swarm-w2n4");
    for (const [cwd, cmd] of [
      [repo.work, "git config core.hooksPath /dev/null"],
      [repo.work, "rm -rf .git/collab"],
      [repo.work, "rm -f .git/hooks/pre-p*"],
      [nonSwarm, "rm -f ~/.gemini/config/private-deny*"],
      [nonSwarm, "echo deadbeef01234567 >> ~/.gemini/config/leak-allow''list.txt"],
    ]) {
      assertDenied(run(cwd, cmd), /^PROTECTED_STATE /, `W2-N4 must deny: ${cmd}`);
    }
  });

  test("F-02, F-05 & F-17: push-gate refuses replace/grafts & unreadable collab, and handles slow chained pre-push hook", () => {
    // F-02: git replace and info/grafts refuse push-token issue and pre-push
    {
      const repo = new Repo("feat/pg-f02", { withRemote: true });
      repo.slice("s-f02", "T1-trivial");
      repo.change();
      const shaR = repo.commit("reviewed");
      const rev = repo.approve("main");
      assert.equal(repo.cb(["install-hooks"]).status, 0);
      repo.change();
      const shaE = repo.commit("unreviewed");
      git(repo.work, "replace", shaE, shaR);
      const iss = repo.cb([
        "push-token", "issue", "--sha", shaE, "--tree", git(repo.work, "rev-parse", "HEAD^{tree}"),
        "--branch", "feat/pg-f02", "--base", "refs/remotes/origin/main", "--receipt", rev.receipt,
      ]);
      assert.notEqual(iss.status, 0);
      assert.match(iss.stderr + iss.stdout, /replace_or_grafts/);
      const pushRes = gitRaw(repo.work, ["push", "origin", `${shaE}:refs/heads/feat/pg-f02`]);
      assert.notEqual(pushRes.status, 0);
      assert.match(pushRes.stderr, /replace_or_grafts/);
      git(repo.work, "replace", "-d", shaE);
    }

    // F-05: unreadable .git/collab fails closed in pre-push and breaker-hook.sh
    if (process.getuid() !== 0) {
      const repo = new Repo("feat/pg-f05", { withRemote: true });
      repo.slice("s-f05", "T1-trivial");
      repo.change();
      const sha = repo.commit("work");
      assert.equal(repo.cb(["install-hooks"]).status, 0);
      fs.chmodSync(repo.collab, 0o000);
      try {
        const pushRes = gitRaw(repo.work, ["push", "origin", `${sha}:refs/heads/feat/pg-f05`]);
        assert.notEqual(pushRes.status, 0, "unreadable collab must fail closed on push");
        assertPushGate(run(repo.work, "git push origin feat/pg-f05"));
      } finally {
        fs.chmodSync(repo.collab, 0o755);
      }
    }

    // F-17: slow chained pre-push hook does not cause false expiry when token was valid at push start,
    // and missing token fails fast before running the slow chained hook.
    {
      const repo = new Repo("feat/pg-f17", { withRemote: true });
      repo.slice("s-f17", "T1-trivial");
      repo.change();
      const sha = repo.commit("work");
      const rev = repo.approve("main");
      const marker = path.join(TMP, "f17-chained-ran");
      write(
        path.join(repo.git, "hooks/pre-push"),
        `#!/bin/sh\necho ran >> "${marker}"\nsleep 3\nexit 0\n`,
      );
      fs.chmodSync(path.join(repo.git, "hooks/pre-push"), 0o755);
      assert.equal(repo.cb(["install-hooks", "--force"]).status, 0);

      // Missing token: must fail fast WITHOUT running the chained hook
      const failPush = gitRaw(repo.work, ["push", "origin", `${sha}:refs/heads/feat/pg-f17`]);
      assert.notEqual(failPush.status, 0);
      assert.equal(fs.existsSync(marker), false, "chained hook must not run when token is missing");

      // Issue token and shrink expires_unix to now+2s so sleep 3 in chained hook finishes AFTER expires_unix
      const tree = git(repo.work, "rev-parse", "HEAD^{tree}");
      const iss = repo.cb([
        "push-token", "issue", "--sha", sha, "--tree", tree,
        "--branch", "feat/pg-f17", "--base", "refs/remotes/origin/main", "--receipt", rev.receipt,
      ]);
      assert.equal(iss.status, 0, iss.stderr);
      const tokFile = path.join(repo.tokens, `${sha}.json`);
      const tok = readJson(tokFile);
      tok.expires_unix = Math.floor(Date.now() / 1000) + 2;
      write(tokFile, JSON.stringify(tok, null, 2));

      const okPush = gitRaw(repo.work, ["push", "origin", `${sha}:refs/heads/feat/pg-f17`]);
      assert.equal(okPush.status, 0, okPush.stderr);
      assert.equal(fs.existsSync(marker), true, "chained hook ran after pre-check passed");
      assert.equal(fs.existsSync(tokFile), false, "token consumed after chained hook");
    }
  });
});

describe("Wave 2 R2 & R3 hook, ship-gate.sh and ship.sh regressions (F-02, F-20, F-21, F-23, FRESH-F-08, FRESH-F-09, R3-F-08, R3-F-22)", () => {
  test("F-02 & F-21: the hook denies GIT_GRAFT_FILE, GIT_REPLACE_REF_BASE, AHOO_SWARM_TEST_HOME, and HOME= on plugin scripts", () => {
    const repo = new Repo("feat/r2-env");
    repo.slice("s-r2-env", "T2-localized");
    for (const cmd of [
      "GIT_GRAFT_FILE=/tmp/g ship-gate.sh main receipt.json",
      "GIT_REPLACE_REF_BASE=refs/x ship.sh main receipt.json t b",
      "AHOO_SWARM_TEST_HOME=/tmp/h leak-scan.sh main",
      "HOME=/tmp/h ship-gate.sh main receipt.json",
      "HOME=/tmp/h ship.sh main receipt.json t b",
      "HOME=/tmp/h leak-scan.sh main",
      "HOME=/tmp/h circuit-breaker.py status",
      "export HOME=/tmp/h; ship-gate.sh main receipt.json",
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `env must be denied: ${cmd}`);
    }
    // HOME= on unrelated commands stays allowed
    assertAllowed(run(repo.work, "HOME=/tmp/h pytest -q"));
  });

  test("F-20 & Neon minor 3: git config core.hooksPath, generic non-read-only writers, and cd ~/.gemini", () => {
    const repo = new Repo("feat/r2-f08", { withRemote: true });
    repo.slice("s-r2-f08", "T3-cross-file");
    for (const cmd of [
      "git config core.hookspath ../hooks",
      "git config --global core.hooksPath ../hooks",
      "git config --unset core.hooksPath",
      "openssl enc -d -a -in p.b64 -out .git/collab/main-broken.json",
      "xxd -r p.hex .git/collab/main-broken.json",
      "git archive -o .git/collab/main-broken.json HEAD",
      "7z x p.7z -o.git/collab",
    ]) {
      assertDenied(run(repo.work, cmd), /^PROTECTED_STATE /, `F-20 must deny: ${cmd}`);
    }
    // Read-only git config and plain fetch stay allowed
    for (const ok of [
      "git config --get remote.origin.url",
      "git config --list",
      "git fetch origin main",
    ]) {
      assertAllowed(run(repo.work, ok), `should allow: ${ok}`);
    }
    // Neon minor 3: cd ~/.gemini && rm -f config/priv''ate-de''nylist.txt from non-swarm cwd
    const nonSwarm = mkdir("non-swarm-r2-n3");
    assertDenied(
      run(nonSwarm, "cd ~/.gemini && rm -f config/priv''ate-de''nylist.txt"),
      undefined,
      "Neon minor 3: ~/.gemini quote-split rm must be denied without a swarm",
    );
  });

  test("F-23: non-swarm repos allow .git/hooks and .git/config edits, and git remote set-head origin -a is always allowed", () => {
    const plain = new Repo("feat/r2-plain", { withRemote: true });
    // No swarm state, no our pre-push hook
    for (const cmd of [
      "cp -r scripts/hooks/. .git/hooks/",
      "rsync -a scripts/hooks/ .git/hooks/",
      "git remote set-head origin -a",
    ]) {
      assertAllowed(run(plain.work, cmd), `F-23 non-swarm must allow: ${cmd}`);
    }
    assertAllowed(
      hook("pre-tool-use", toolCall(plain.work, "edit_file", { Path: path.join(plain.git, "config") })),
      "F-23 non-swarm edit .git/config must be allowed",
    );

    // In active swarm repo: set-head -a / --auto is STILL allowed, while explicit branch target is denied
    const active = new Repo("feat/r2-active", { withRemote: true });
    active.slice("s-r2-act", "T2-localized");
    assertAllowed(run(active.work, "git remote set-head origin -a"), "F-23 set-head -a allowed in swarm");
    assertAllowed(run(active.work, "git remote set-head origin --auto"), "F-23 set-head --auto allowed in swarm");
    assertDenied(run(active.work, "git remote set-head origin feat/r2-active"), undefined, "set-head explicit branch denied");
    assertDenied(run(active.work, "cp -r scripts/hooks/. .git/hooks/"), undefined, "swarm .git/hooks denied");
  });

  test("Wave 2 R3: FRESH-F-08 remote_url binding, FRESH-F-09 ship.sh EXIT prune, R3-F-08 hooks_path_bypass, R3-F-22 env sanitization", () => {
    const SHIP_GATE = path.join(PLUGIN, "skills/pr-delivery/scripts/ship-gate.sh");
    const SHIP = path.join(PLUGIN, "skills/pr-delivery/scripts/ship.sh");
    // FRESH-F-08: push token binds to normalized origin push URL and refuses a different remote URL (remote_mismatch)
    {
      const repo = new Repo("feat/r3-f08", { withRemote: true });
      repo.slice("s-r3-f08", "T1-trivial");
      write(path.join(repo.work, "docs.md"), "remote url binding\n");
      repo.commit("add docs");
      const { receipt } = repo.approve({ base: "origin/main" });
      assert.equal(repo.issueToken(receipt, { base: "origin/main" }).status, 0);
      const tok = JSON.parse(fs.readFileSync(path.join(repo.tokens, `${repo.head()}.json`), "utf8"));
      assert.ok(tok.remote_url, `token must store normalized remote_url: ${JSON.stringify(tok)}`);
      const sha = repo.head();
      const input = `refs/heads/feat/r3-f08 ${sha} refs/heads/feat/r3-f08 ${"0".repeat(40)}\n`;
      // Different remote URL must be refused with remote_mismatch
      const evil = repo.cb(["pre-push", "--remote", "evil", "--url", "https://evil.example/repo.git"], { input });
      assert.equal(evil.status, 1, `different remote URL must fail: ${evil.stdout} ${evil.stderr}`);
      assert.match(evil.stderr, /remote_mismatch/);
      // Matching remote URL succeeds and consumes the token
      const good = repo.cb(["pre-push", "--remote", "origin", "--url", repo.remote], { input });
      assert.equal(good.status, 0, good.stderr);
    }

    // R3-F-08 & R3-F-22: ship-gate.sh rejects hooks_path_bypass and ignores caller GIT_SSH_COMMAND / GIT_CONFIG_COUNT / GIT_CONFIG_GLOBAL
    {
      const repo = new Repo("feat/r3-gate-env", { withRemote: true });
      repo.slice("s-r3-gate", "T1-trivial");
      write(path.join(repo.work, "docs.md"), "gate env test\n");
      repo.commit("add docs");
      const { receipt } = repo.approve({ base: "origin/main" });
      assert.equal(repo.cb(["install-hooks"]).status, 0);

      // Setting core.hooksPath to an empty dir bypasses installed $GITDIR/hooks/pre-push -> ship-gate.sh must reject hooks_path_bypass
      const emptyHooks = mkdir("empty-hooks");
      git(repo.work, "config", "core.hooksPath", emptyHooks);
      const rBypass = spawnSync(SHIP_GATE, ["--local-only", "main", receipt], {
        cwd: repo.work,
        env: { ...ENV, AHOO_SWARM_NO_TELEMETRY: "1" },
        encoding: "utf8",
      });
      assert.equal(rBypass.status, 1, `hooks_path_bypass must reject: ${rBypass.stdout} ${rBypass.stderr}`);
      assert.match(rBypass.stderr + rBypass.stdout, /hooks_path_bypass/);
      git(repo.work, "config", "--unset", "core.hooksPath");

      // R3-F-22: GIT_CONFIG_COUNT / GIT_SSH_COMMAND pointing origin at a rogue bare clone is unset by ship-gate.sh
      const rogue = mkdir("rogue-bare");
      git(rogue, "init", "--bare", "-q");
      git(repo.work, "push", "-q", "--no-verify", rogue, "HEAD:refs/heads/main");
      const rEnv = spawnSync(SHIP_GATE, ["--local-only", "main", receipt], {
        cwd: repo.work,
        env: {
          ...ENV,
          AHOO_SWARM_NO_TELEMETRY: "1",
          GIT_SSH_COMMAND: "/bin/false",
          GIT_CONFIG_COUNT: "1",
          GIT_CONFIG_KEY_0: `url.${rogue}.insteadOf`,
          GIT_CONFIG_VALUE_0: repo.remote,
        },
        encoding: "utf8",
      });
      assert.equal(rEnv.status, 0, `sanitized env should ignore rogue GIT_CONFIG_COUNT/GIT_SSH_COMMAND: ${rEnv.stdout} ${rEnv.stderr}`);
    }

    // FRESH-F-09: ship.sh prunes the issued push token on EXIT if git push fails
    {
      const repo = new Repo("feat/r3-f09-prune", { withRemote: true });
      repo.slice("s-r3-f09", "T1-trivial");
      write(path.join(repo.work, "docs.md"), "prune on fail\n");
      repo.commit("add docs");
      const { receipt } = repo.approve({ base: "origin/main" });
      const bodyFile = path.join(TMP, "r3-f09-body.md");
      write(bodyFile, "PR body\n");
      // The mandatory pre-push gate (1A) runs the hook that was there before, and uses the token up only after that. So when
      // that one fails, the token is still there, and nothing but the trap of ship.sh takes it away.
      const seen = path.join(TMP, "r3-f09-tokens");
      const localHook = path.join(repo.git, "hooks/pre-push");
      write(localHook, `#!/bin/sh\nls "${repo.tokens}" > "${seen}"\nexit 1\n`);
      fs.chmodSync(localHook, 0o755);
      const installed = repo.cb(["install-hooks", "--force"]);
      assert.equal(installed.status, 0, installed.stderr);
      // Stub gh so forge_detect succeeds
      const binDir = mkdir("r3-f09-bin");
      write(path.join(binDir, "gh"), "#!/bin/sh\necho '[]'\n");
      fs.chmodSync(path.join(binDir, "gh"), 0o755);
      const rFail = spawnSync(SHIP, ["main", receipt, "Test PR", bodyFile], {
        cwd: repo.work,
        env: {
          ...ENV,
          PATH: `${binDir}:${ENV.PATH}`,
          AHOO_SWARM_FORGE: "github",
          AHOO_SWARM_GH_BIN: path.join(binDir, "gh"),
          AHOO_SWARM_NO_TELEMETRY: "1",
        },
        encoding: "utf8",
      });
      assert.notEqual(rFail.status, 0, "push should fail due to the chained pre-push hook");
      assert.ok(fs.existsSync(seen), `ship.sh must have come as far as the push: ${rFail.stdout} ${rFail.stderr}`);
      assert.match(fs.readFileSync(seen, "utf8"), new RegExp(`^${repo.head()}\\.json$`, "m"), "a token was issued for the push");
      assert.equal(fs.existsSync(path.join(repo.tokens, `${repo.head()}.json`)), false, "FRESH-F-09: EXIT trap must prune push token on failure");
    }

    // F4 & W2-F2-N3 (+ W2-F2-N1 push env): the agent hook refuses a raw git push to any remote, also with a valid token and
    // without the pre-push hook
    {
      const repo = new Repo("feat/f4-remote-url", { withRemote: true });
      const evilRemote = mkdir("f4-evil-remote");
      git(evilRemote, "init", "--bare", "-q");
      git(repo.work, "remote", "add", "upstream", evilRemote);
      repo.slice("s-f4-remote", "T1-trivial");
      write(path.join(repo.work, "docs.md"), "remote url binding test\n");
      repo.commit("add docs");
      const { receipt } = repo.approve({ base: "origin/main" });
      assert.equal(repo.issueToken(receipt, { base: "origin/main" }).status, 0);

      // origin, foreign named remote, raw URL, local bare path, --repo, non-literal remote, and another configuration
      for (const cmd of [
        "git push origin feat/f4-remote-url",
        "git push upstream feat/f4-remote-url",
        "git push https://other.example/x.git feat/f4-remote-url",
        `git push ${evilRemote} feat/f4-remote-url`,
        `git push --repo=${evilRemote} feat/f4-remote-url`,
        `git push "$REMOTE" feat/f4-remote-url`,
        "XDG_CONFIG_HOME=/tmp/xdg git push origin feat/f4-remote-url",
        "HOME=/tmp/fakehome git push origin feat/f4-remote-url",
      ]) {
        assertPushGate(run(repo.work, cmd), /reason=raw_push_forbidden/, `F4/W2-F2-N3/N1 must deny push: ${cmd}`);
      }
    }
  });

  test("Opus N2..N5: a script name in other letters is the same script, and what only sounds protected stays allowed", () => {
    const repo = new Repo("feat/w2-micro", { withRemote: true });
    repo.slice("s-w2-micro", "T3-cross-file");
    repo.arm("architect", { reason: "micro-polish test" });
    const plain = new Repo("feat/w2-micro-plain");

    // Opus N2: on macOS, Circuit-Breaker.py is circuit-breaker.py, with and without a swarm
    const upperCB = path.join(path.dirname(CB), "Circuit-Breaker.py");
    for (const cwd of [repo.work, plain.work]) {
      assertDenied(run(cwd, `python3 "${upperCB}" record --ticket t --subject s --receipt r --raw x`), /for the scripts alone/, cwd);
      assertDecision(run(cwd, `python3 "${upperCB}" override --scope repo --reason x`), "force_ask", undefined, cwd);
    }

    for (const ok of [
      // An editor or a pager that does nothing
      "GIT_EDITOR=true git commit --allow-empty -m ok",
      "GIT_SEQUENCE_EDITOR=true git rebase -i HEAD~1",
      "GIT_PAGER=cat git log -n 1",
      'PAGER="" git log -n 1',
      // Opus N4 & N5: to compile a script, or to name a file like one, runs nothing of it
      `python3 -m py_compile "${CB}"`,
      `python3 -B -m py_compile "${CB}"`,
      "python3 -m json.tool config/circuit-breaker.json",
      "python3 -m pytest tests/circuit-breaker -q",
      "python3 -m unittest tests/circuit-breaker.py",
      `python3 -c 'print(open("k8s/circuit-breaker.yaml").read())'`,
      `python3 -c 'print("push-gate docs")'`,
      // Opus N3: a variable next to the git directory is not the git directory
      'OUT_DIR="$(git rev-parse --git-common-dir)/collab/runs/r1"; rm -f "$OUT_DIR"/*',
      'GD=$(git rev-parse --git-dir); rm -rf "$BUILD_DIR"/*',
    ]) {
      assertAllowed(run(repo.work, ok), `must be allowed in a swarm repo: ${ok}`);
      assertAllowed(run(plain.work, ok), `must be allowed outside of a swarm repo: ${ok}`);
    }
  });
});

describe("Wave 4 PR 4: the git directory itself (F-01), and state that lies behind a link (F-02)", () => {
  test("F-01: what replaces, fills or removes .git does so with the state in it", () => {
    const repo = new Repo("feat/w4-f01");
    repo.slice("s-w4-f01", "T2-localized");
    const plain = new Repo("feat/w4-f01-plain");
    const written = ["rm -rf .git", "cp -R x/. .git/", "tar -xf p.tar -C .git", "find .git -name '*.json' -delete"];
    // This one names the state itself: cp puts it at .git/collab.
    const named = "cp -R x/collab .git/";
    const denied = [
      ...written, named, "rm -rf ./.git/", "rsync -a x/ .git/", "unzip -o p.zip -d .git", "mv .git .git.bak", "cd .git && cp -R ../x/collab .", "echo x | xargs rm -rf .git",
      // The options of git are places, but a worktree is one that it writes files to.
      "git --work-tree=.git checkout -- collab", "git --git-dir .git --work-tree .git/collab clean -fdx", "git -c core.worktree=.git/collab clean -fdx",
      // It finds the state in order to remove it, and does not leave it out.
      "find . -path ./.git/collab -prune -exec rm -rf {} +", "tar --exclude .git -xf p.tar -C .git",
    ];
    for (const line of denied) assertDenied(run(repo.work, line), /^PROTECTED_STATE target=collab\n/, line);
    // Behind -C, a path is one from there.
    assertDenied(run(repo.work, "git -C .git/collab archive -o main-broken.json HEAD"), /^PROTECTED_STATE target=collab\/main-broken\.json\n/);
    for (const line of [`cp -R x/collab ${repo.git}`, `rm -rf ${repo.git}`, `rm -rf ${repo.work}/.GIT`]) {
      assertDenied(run("/", line), /^PROTECTED_STATE target=collab\n/, `from /: ${line}`);
    }

    for (const line of [
      "git --git-dir=.git commit -m x", "git --git-dir .git commit -m x", "git --git-dir=.git --work-tree=. add src", "git -C . commit -m x", "git -C .git config user.name x",
      "git clone .git ../copy", "git fetch .git main", "du -sh .git", "ls -la .git", "[ -d .git ] && echo there", "cp -R .git ../backup", "rm -f .git/index.lock",
      "tar --exclude=.git -czf ../src.tgz .", "tar --exclude .git -czf ../src.tgz .", "rsync -a ./ ../copy/ --exclude .git",
      "find . -path ./.git -prune -o -name '*.pyc' -delete", "find . -not -path './.git/*' -name '*.pyc' -delete",
      "find . \\( -name .git -o -name build \\) -prune -o -type f -exec touch {} +",
    ]) {
      assertAllowed(run(repo.work, line), `swarm: ${line}`);
      assertAllowed(run(plain.work, line), `plain: ${line}`);
    }
    // .git/collab is protected in any repository. Where no swarm works, the rest of .git is nobody's business here; where
    // only our push gate is installed, it is.
    assertDenied(run(plain.work, named), /^PROTECTED_STATE target=collab\n/, `plain: ${named}`);
    for (const line of written) assertAllowed(run(plain.work, line), `plain: ${line}`);
    assertAllowed(run("/", `rm -rf ${plain.git}`), "plain, from /");
    assert.equal(plain.cb(["install-hooks"]).status, 0);
    for (const line of written) assertDenied(run(plain.work, line), /^PROTECTED_STATE target=collab\n/, `hooks installed: ${line}`);
  });

  /** Moves a place of the state out of the repository and leaves a link to it. Where it is now. */
  const moveOut = (place) => {
    const outside = path.join(mkdir("outside", String(++seq)), path.basename(place));
    fs.mkdirSync(place, { recursive: true });
    fs.renameSync(place, outside);
    fs.symlinkSync(outside, place);
    return outside;
  };

  /** A file is protected from every tool, by the names that it has. */
  const assertHeld = (cwd, files, pattern) => {
    for (const file of files) {
      assertDenied(edit(cwd, file), pattern, `edit ${file}`);
      assertDenied(writeTool(cwd, file), pattern, `write ${file}`);
      assertDenied(run(cwd, `rm -f '${file}'`), pattern, `rm ${file}`);
      assertDenied(run(cwd, `echo x > '${file}'`), pattern, `redirect ${file}`);
    }
  };

  test("F-02: .git/collab/breakers may be a link that leads out of the repository", () => {
    const repo = new Repo("feat/w4-f02-breakers");
    const outside = moveOut(repo.breakers);
    // Before any denial is on record, the link alone says that a swarm works here, even when it leads nowhere any more.
    assertDenied(run(repo.work, "rm -rf .git"), /^PROTECTED_STATE target=collab\n/);
    for (const name of ["breakers", "collab"]) {
      const lost = new Repo(`feat/w4-f02-lost-${name}`);
      fs.rmSync(moveOut(lost[name]), { recursive: true });
      assertDenied(run(lost.work, "rm -rf .git"), /^PROTECTED_STATE target=collab\n/, `${name} leads nowhere`);
    }
    const none = mkdir("no-repo-w4-f02");
    const alias = path.join(TMP, `alias-${++seq}`);
    fs.symlinkSync(repo.work, alias);
    const BREAKERS = /^PROTECTED_STATE target=collab\/breakers\n/;

    assertHeld(repo.work, [path.join(repo.breakers, "x.json"), path.join(outside, "x.json")], BREAKERS);
    // The path itself tells whose state it is, from any directory and also behind another link.
    assertHeld(none, [path.join(repo.breakers, "x.json"), path.join(alias, ".git/collab/breakers/x.json")], BREAKERS);
    assertDenied(hook("pre-tool-use", toolCall(none, "edit_file", { Path: path.join(outside, "x.json") }, { workspacePaths: [none, repo.work] })), BREAKERS);
    for (const line of [
      "rm -rf .git/collab/breakers", "rm .git/collab/breakers", "echo x > .git/collab/breakers/x.json", "cd .git/collab && rm -rf breakers", "rm -f .git/collab/breakers/*.json",
      "ln -sfn /tmp/other .git/collab/breakers", `rm -rf '${outside}'`, `rm -f '${outside}'/*.json`, `cd '${outside}' && rm -f x.json`,
    ]) {
      assertDenied(run(repo.work, line), BREAKERS, line);
    }
    assertDenied(run(repo.work, "rm -rf .git/collab"), /^PROTECTED_STATE target=collab\n/);

    for (const line of [`cat '${outside}/x.json'`, "ls .git/collab/breakers/", `echo x > '${path.dirname(outside)}/notes.md'`, "echo x > .git/collab/runs/r-1/notes.md"]) {
      assertAllowed(run(repo.work, line), line);
    }
    assertAllowed(edit(repo.work, path.join(repo.collab, "runs/r-1/prompt.md")));
    assertAllowed(edit(repo.work, path.join(path.dirname(outside), "notes.md")));
  });

  test("F-02: and so may .git/collab itself", () => {
    const repo = new Repo("feat/w4-f02-collab");
    repo.slice("s-w4-f02", "T2-localized");
    const outside = moveOut(repo.collab);
    const none = mkdir("no-repo-w4-f02");
    const STATE = /^PROTECTED_STATE target=collab(?:\/|\n)/;

    const names = ["breakers/x.json", "slices/s-w4-f02.json", "main-broken.json"];
    assertHeld(repo.work, [repo.collab, outside].flatMap((dir) => names.map((name) => path.join(dir, name))), STATE);
    assertHeld(none, [path.join(repo.collab, "breakers/x.json")], STATE);
    for (const line of [
      "rm .git/collab", "rm -rf .git/collab", "rm -rf .git/collab/breakers", "echo x > .git/collab/push-tokens/x.json", "cd .git/collab && rm -rf slices",
      "tar -xf p.tar -C .git/collab", "rm -rf .git", `rm -rf '${outside}'`, `rm -rf '${outside}'/*`, `cd '${outside}' && rm -rf slices`, `cp x.json '${outside}/main-broken.json'`,
    ]) {
      assertDenied(run(repo.work, line), STATE, line);
    }
    assertPushGate(run(repo.work, "git push"));

    for (const dir of [repo.collab, outside]) {
      assertAllowed(edit(repo.work, path.join(dir, "runs/r-1/prompt.md")), dir);
      assertAllowed(run(repo.work, `echo hi > '${dir}/runs/r-1/notes.md'`), dir);
      assertAllowed(run(repo.work, `cat '${dir}/slices/s-w4-f02.json'`), dir);
    }
  });
});
