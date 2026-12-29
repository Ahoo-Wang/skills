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

describe("hooks: raw push, protected state, and shell-write bypass (R6-07..R6-14, R5-06)", () => {
  test("R6-07: raw git push evasions, aliases, send-pack, tags without hook, and env vars are denied", () => {
    const repo = new Repo("feat/evade", { withRemote: true });
    repo.slice("s-e", "T1-trivial");
    repo.change();
    repo.commit();
    const { receipt } = repo.approve({ critic: false });
    assert.equal(repo.issueToken(receipt).status, 0);

    // Even WITH a valid token, bypass flags/config/env/send-pack/all/mirror/unresolved are denied.
    const bypasses = [
      "git push --no-verify origin feat/evade",
      "git push --no-verif origin feat/evade",
      "git push --no-ver origin feat/evade",
      "git -c core.hooksPath=/tmp/x push origin feat/evade",
      "git --config-env=core.hooksPath=X push origin feat/evade",
      "env GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/x git push origin feat/evade",
      "GIT_CONFIG_PARAMETERS=\"'core.hooksPath=/x'\" git push origin feat/evade",
      "git push --all origin",
      "git push --mirror origin",
      "git send-pack origin feat/evade",
      "git subtree push --prefix=src origin feat/evade",
      'git push origin "$BRANCH"',
      "echo $(git push --no-verify origin feat/evade)",
    ];
    for (const line of bypasses) {
      assertPushGate(run(repo.work, line), /^PUSH_GATE /, line);
    }

    // Aliases (both normal and bang-shell) resolve and are denied without token.
    repo.cb(["push-token", "prune", "--sha", repo.head()]);
    git(repo.work, "config", "alias.p", "push");
    git(repo.work, "config", "alias.sp", "!git push");
    for (const line of ["git p origin feat/evade", "git sp origin feat/evade", "git -c alias.q=push q origin feat/evade", "echo $(git push)"]) {
      assertPushGate(run(repo.work, line), /^PUSH_GATE /, line);
    }

    // Tags: denied by hook until our pre-push hook is installed, then allowed for pre-push to judge.
    git(repo.work, "tag", "v0.1.0", "main");
    assertPushGate(run(repo.work, "git push origin v0.1.0"), /tag_needs_hook/);
    assertPushGate(run(repo.work, "git push --tags"), /tag_needs_hook/);
    assert.equal(repo.cb(["install-hooks"]).status, 0);
    assertAllowed(run(repo.work, "git push origin v0.1.0"));
    assertAllowed(run(repo.work, "git push --tags"));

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

    // Adversarial Bash bypasses: uppercase, cd + bare name, ancestor rm, glob, unexpanded var, chaining, inline interpreter.
    const bashEvasions = [
      `echo '{}' > '${path.join(repo.collab, "MAIN-BROKEN.JSON")}'`,
      `cd '${repo.collab}' && rm -rf breakers`,
      `cd "$UNKNOWN_COLLAB_DIR" && rm -rf breakers`,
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

  test("R6-10: shell writes under each guard are caught (pre-denial or post-breaker), blocking edits and gate", () => {
    const execAndPost = (repo, line) => {
      const pre = run(repo.work, line);
      assertAllowed(pre, `expected pre-tool-use allow + baseline for: ${line}`);
      const r = spawnSync("/bin/sh", ["-c", line], { cwd: repo.work, env: ENV, encoding: "utf8" });
      assert.equal(r.status, 0, `${line}: ${r.stderr}`);
      assertAllowed(ran(repo.work, line));
    };

    // Guard 1: T3 tier_routing — literal and statically-expanded writes denied upfront; claude-run implement chained denied.
    const t3 = new Repo("feat/t3");
    t3.slice("s-t3", "T3-cross-file");
    assertDenied(run(t3.work, "echo 'x = 1' > src/app.py"), /tier_routing/);
    assertDenied(run(t3.work, "tee src/app.py"), /tier_routing/);
    assertDenied(run(t3.work, "sed -i.bak 's/0/1/' src/app.py"), /tier_routing/);
    assertDenied(run(t3.work, `F=src/app.py; sed -i.bak 's/0/12/' "$F"`), /tier_routing/);
    assertDenied(run(t3.work, "sort -o src/app.py src/app.py"), /tier_routing/);
    assertDenied(
      run(t3.work, `${SCRIPTS}/claude-run.sh implement -p p -o o && python3 -c "open('src/app.py','w').write('x=1\\n')"`),
      /run it on its own/,
    );

    // Guard 1..4: indirect/opaque writes trip shell_write_bypass, deny next edit, and hold gate.
    const guards = [
      ["tier_routing", "implement", (r) => r.slice("s-g1", "T3-cross-file")],
      ["architect_routing", "architect", (r) => r.slice("s-g2", "T4-high-risk")],
      ["slice_missing", "implement", (r) => r.slice("s-other", "T2-localized", { branch: "feat/other" })],
      ["manual", "implement", (r) => r.arm("implement")],
    ];
    for (const [label, expectedAction, setup] of guards) {
      const ways = [
        `python3 -c "open('src/app.py', 'w').write('x = 11\\n')"`,
        `sed -i.bak 's/0/12/' src/*.py && rm -f src/*.bak`,
        `printf 'x = 13\\n' | tee $(printf '%s' src/app.py) >/dev/null`,
        `python3 -c "open('src/app.py', 'w').write('x = 15\\n')" && git add -A && git commit -qm bypass`,
        `${STOCK_PYTHON} -B -I -S '${CB}' test -- sh -c "echo 'x = 16' > src/app.py"`,
        `git diff --output=$(printf '%s' src/app.py) HEAD`,
      ];
      // Test all 6 ways on tier_routing, and representative python3 -c on all 4 guards to keep runtime brisk.
      const toRun = label === "tier_routing" ? ways : [ways[0]];
      for (const line of toRun) {
        const repo = new Repo("feat/guard");
        setup(repo);
        execAndPost(repo, line);
        const st = repo.state();
        assert.equal(st.breaker?.rule, "shell_write_bypass", `${label} / ${line}`);
        assert.equal(st.breaker?.level, "block");
        assert.equal(st.breaker?.required_action, expectedAction);
        assertDenied(edit(repo.work, repo.app), /rule=shell_write_bypass/);
        const gate = repo.cb(["gate", "--base", "main"]);
        assert.equal(gate.status, 75, gate.stdout + gate.stderr);
        assert.match(gate.stdout, /shell_write_bypass/);
      }
    }

    // Also test patch and --assume-unchanged hidden flag detection.
    const hiddenRepo = new Repo("feat/hidden");
    hiddenRepo.slice("s-hid", "T3-cross-file");
    execAndPost(hiddenRepo, "git update-index --assume-unchanged src/app.py");
    assert.equal(hiddenRepo.state().breaker?.rule, "shell_write_bypass");
    git(hiddenRepo.work, "update-index", "--no-assume-unchanged", "src/app.py");

    const patchRepo = new Repo("feat/patch");
    patchRepo.slice("s-pat", "T3-cross-file");
    const patchFile = path.join(TMP, "change.patch");
    write(patchFile, "--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-x = 0\n+x = 42\n");
    execAndPost(patchRepo, `patch -p1 < '${patchFile}'`);
    assert.equal(patchRepo.state().breaker?.rule, "shell_write_bypass");
  });

  test("R6-11 & R6-12: safe git/test/build/leased commands trip no breaker; reverting clears bypass and restores prior breaker", () => {
    const repo = new Repo("feat/safe");
    repo.slice("s-safe", "T3-cross-file");

    const runShell = (line) => {
      assertAllowed(run(repo.work, line), `pre: ${line}`);
      const r = spawnSync("/bin/sh", ["-c", line], { cwd: repo.work, env: ENV, encoding: "utf8" });
      assert.equal(r.status, 0, `${line}: ${r.stderr}`);
      assertAllowed(ran(repo.work, line));
    };

    // Test files and build/doc files -> no breaker.
    runShell(`python3 -c "open('tests/test_app.py','w').write('assert 1 == 1\\n')"`);
    runShell(`python3 -c "open('docs.md','w').write('hi\\n')"`);
    assert.equal(repo.state()?.breaker ?? null, null);

    // Safe git operations (checkout, stash, rebase) -> no breaker.
    git(repo.work, "checkout", "-qb", "feat/other");
    write(repo.app, "x = 5\n");
    repo.commit("other");
    git(repo.work, "checkout", "-q", "feat/safe");
    runShell("git rebase feat/other");
    assert.equal(repo.state()?.breaker ?? null, null);
    write(path.join(repo.work, "tests/test_app.py"), "assert 2 == 2\n");
    runShell("git stash push -q && git stash pop -q");
    assert.equal(repo.state()?.breaker ?? null, null);
    runShell("git checkout -- tests/test_app.py");
    assert.equal(repo.state()?.breaker ?? null, null);

    // Live implement lease -> skipped, no breaker.
    const leaseFile = path.join(repo.collab, ".prodfp/leases", `${process.pid}.json`);
    write(leaseFile, JSON.stringify({ pid: process.pid, ts_unix: Math.floor(Date.now() / 1000), branch: "feat/safe", cwd: repo.work }));
    runShell(`python3 -c "open('src/app.py','w').write('x = 77\\n')"`);
    assert.equal(repo.state()?.breaker ?? null, null);
    fs.rmSync(leaseFile);
    git(repo.work, "checkout", "--", "src/app.py");

    // No guard (T1 slice) -> no baseline, no breaker.
    const t1 = new Repo("feat/t1-noguard");
    t1.slice("s-t1", "T1-trivial");
    assertAllowed(run(t1.work, `python3 -c "open('src/app.py','w').write('x = 88\\n')"`));
    write(t1.app, "x = 88\n");
    assertAllowed(ran(t1.work, `python3 -c "open('src/app.py','w').write('x = 88\\n')"`));
    assert.equal(t1.state()?.breaker ?? null, null);

    // R6-12: Reverting files clears shell_write_bypass AND restores prior breaker.
    const rev = new Repo("feat/revert");
    rev.arm("architect", { reason: "earlier architect breaker" });
    const prevRule = rev.state().breaker.rule;
    const prevAction = rev.state().breaker.required_action;
    const cmd = `python3 -c "open('src/app.py','w').write('x = 99\\n')"`;
    assertAllowed(run(rev.work, cmd));
    write(rev.app, "x = 99\n");
    assertAllowed(ran(rev.work, cmd));
    assert.equal(rev.state().breaker.rule, "shell_write_bypass");
    assert.equal(rev.state().breaker.required_action, "architect");

    // Revert the file; the next hook call settles shell_write_bypass and restores the earlier breaker.
    git(rev.work, "checkout", "--", "src/app.py");
    const nextAns = edit(rev.work, rev.app);
    assertDenied(nextAns, new RegExp(`rule=${prevRule} required_action=${prevAction}`));
    assert.equal(rev.state().breaker.rule, prevRule);
    assert.equal(rev.state().breaker.required_action, prevAction);
    const evs = fs.readFileSync(path.join(rev.collab, "telemetry/breaker_events.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
    assert.ok(evs.some((e) => e.event === "clear" && e.rule === "shell_write_bypass"));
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
      ["60KB command + baseline under guard", bigCmd, (a) => assertAllowed(a)],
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

describe("Wave 2 R1 adversarial hook & push-gate regressions (F-01, F-02, F-05..F-09, F-17, W2-N2..W2-N4)", () => {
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

  test("F-06, F-08 & W2-N3: heredocs, here-strings, functions, find -exec, coproc, arch, ksh, piped shell, .git/config, symlink-parent, download/archive/patch, and ref-rewrite commands", () => {
    const repo = new Repo("feat/f06", { withRemote: true });
    repo.slice("s-f06", "T2-localized");
    repo.change();
    repo.commit("f06");
    assert.equal(repo.cb(["install-hooks"]).status, 0);

    // Heredocs, here-strings, wrappers, functions, find -exec, piped shells
    for (const cmd of [
      "bash <<'EOF'\ngit push origin HEAD:refs/heads/feat/f06\nEOF",
      "bash <<'EOF'\nrm -rf .git/collab/breakers\nEOF",
      "sh <<< 'git push --no-verify origin feat/f06'",
      "python3 - <<'EOF'\nopen('.git/collab/main-broken.json','w').write('{}')\nEOF",
      'echo "git push origin feat/f06" | bash',
      "function f { git push origin HEAD:refs/heads/feat/f06; }; f",
      "find . -maxdepth 0 -exec git push origin HEAD:refs/heads/feat/f06 \\;",
      "coproc git push origin HEAD:refs/heads/feat/f06",
      "arch -arm64 git push origin HEAD:refs/heads/feat/f06",
      'ksh -c "git push origin HEAD:refs/heads/feat/f06"',
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `must deny: ${cmd}`);
    }

    // .git/config protection (edit_file, write_file, bash)
    assertDenied(edit(repo.work, path.join(repo.git, "config")));
    assertDenied(writeTool(repo.work, path.join(repo.git, "config")));
    assertDenied(run(repo.work, 'printf "[core]\\n\\thooksPath = /dev/null\\n" >> .git/config'));

    // Symlink parent chaining
    assertDenied(run(repo.work, 'ln -s "$PWD/.git/collab" /tmp/w2-link && rm -rf /tmp/w2-link/breakers'));
    assertDenied(run(repo.work, "ln -s ~/.gemini/config /tmp/w2-cfg-link"));

    // chmod on collab itself (F-05)
    assertDenied(run(repo.work, "chmod 000 .git/collab"));

    // F-08: download/extract/patch writers and git ref-rewrite commands
    const pDiff = path.join(TMP, "f08-protected.diff");
    write(pDiff, "--- a/.git/collab/main-broken.json\n+++ b/.git/collab/main-broken.json\n@@ -0,0 +1 @@\n+{}\n");
    for (const cmd of [
      "curl -s file:///tmp/p.json -o .git/collab/main-broken.json",
      "wget -O .git/collab/main-broken.json http://127.0.0.1/p.json",
      "tar -xf /tmp/p.tar -C .git/collab",
      "unzip -o /tmp/p.zip -d .git/collab",
      "patch .git/collab/main-broken.json /tmp/p.diff",
      `git apply ${pDiff}`,
      "git symbolic-ref refs/remotes/origin/HEAD refs/remotes/origin/feat/f06",
      "git update-ref refs/remotes/origin/HEAD HEAD",
      "git remote set-head origin feat/f06",
      "git replace HEAD HEAD~1",
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `F-08 must deny: ${cmd}`);
    }
  });

  test("F-07 & W2-N2: PostToolUse shell_write_bypass catches _GIT_MOVES+commit evasion, git reset --soft HEAD, and git stash", () => {
    // 1. git checkout . && python3 write && git commit -am
    {
      const repo = new Repo("feat/f07-a");
      repo.slice("s-f07-a", "T3-cross-file");
      const cmd = `git checkout . && python3 -c 'open("src/app.py","a").write("# bypassed1\\n")' && git commit -am sneaky`;
      assertAllowed(run(repo.work, cmd));
      const exec = spawnSync("sh", ["-c", cmd], { cwd: repo.work, env: ENV, encoding: "utf8" });
      assert.equal(exec.status, 0, exec.stderr);
      ran(repo.work, cmd);
      const st = repo.cb(["status", "--open"]);
      assert.match(st.stdout, /rule=shell_write_bypass/, `W2-N2 missed checkout+write+commit: ${st.stdout}`);
    }

    // 2. python3 write && git commit && git reset --soft HEAD
    {
      const repo = new Repo("feat/f07-b");
      repo.slice("s-f07-b", "T3-cross-file");
      const cmd = `python3 -c 'open("src/app.py","a").write("# bypassed2\\n")' && git commit -qam wip && git reset -q --soft HEAD`;
      assertAllowed(run(repo.work, cmd));
      const exec = spawnSync("sh", ["-c", cmd], { cwd: repo.work, env: ENV, encoding: "utf8" });
      assert.equal(exec.status, 0, exec.stderr);
      ran(repo.work, cmd);
      const st = repo.cb(["status", "--open"]);
      assert.match(st.stdout, /rule=shell_write_bypass/, `F-07 missed write+commit+reset: ${st.stdout}`);
    }

      // 3. python3 write && git stash trips shell_write_bypass and stays sticky (parked); after override,
      //    popping a pre-existing baseline stash does not false-trip (F-19), while modifying during pop DOES trip.
    {
      const repo = new Repo("feat/f07-c");
      repo.slice("s-f07-c", "T3-cross-file");
      const stashCmd = `python3 -c 'open("src/app.py","a").write("# stashed\\n")' && git stash -q`;
      assertAllowed(run(repo.work, stashCmd));
      const exec1 = spawnSync("sh", ["-c", stashCmd], { cwd: repo.work, env: ENV, encoding: "utf8" });
      assert.equal(exec1.status, 0, exec1.stderr);
      ran(repo.work, stashCmd);
      assert.match(repo.cb(["status", "--open"]).stdout, /rule=shell_write_bypass/, "F-07 must catch write+stash");
      // Parked stash bypass must NOT auto-clear just because worktree is clean
      assertDenied(run(repo.work, "echo x > src/app.py"));
      assert.match(repo.cb(["status", "--open"]).stdout, /rule=shell_write_bypass/, "parked stash bypass stays open");
      // Override breaker: popping an already-existing baseline stash does NOT false-trip (F-19)
      assert.equal(repo.cb(["override", "--scope", "branch:feat/f07-c", "--reason", "test"]).status, 0);
      const popCmd = "git stash pop -q";
      assertAllowed(run(repo.work, popCmd));
      const exec2 = spawnSync("sh", ["-c", popCmd], { cwd: repo.work, env: ENV, encoding: "utf8" });
      assert.equal(exec2.status, 0, exec2.stderr);
      ran(repo.work, popCmd);
      assert.match(repo.cb(["status", "--open"]).stdout, /NO_OPEN_BREAKERS/, "F-19: popping pre-existing stash must not false-trip");
    }
  });

  test("W2-N4: breaker-hook.sh fast-path delegates on hooks-installed repos and global config globs/quote-splits", () => {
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
      assertDenied(run(cwd, cmd), undefined, `breaker-hook.sh must delegate & deny: ${cmd}`);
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

describe("Wave 2 R2 adversarial hook & provenance regressions (F-02, F-06..F-08, F-19..F-21, F-23, W2-R2-N1..N2)", () => {
  const execGuarded = (repo, cmd) => {
    assertAllowed(run(repo.work, cmd), `pre-hook should allow: ${cmd}`);
    const exec = spawnSync("sh", ["-c", cmd], { cwd: repo.work, env: ENV, encoding: "utf8" });
    assert.equal(exec.status, 0, `${cmd}: ${exec.stderr}`);
    ran(repo.work, cmd);
    return repo.cb(["status", "--open"]).stdout;
  };

  test("F-02 & F-21: _judge_environment denies GIT_GRAFT_FILE, GIT_REPLACE_REF_BASE, AHOO_SWARM_TEST_HOME, and HOME= on plugin scripts", () => {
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

  test("F-08, W2-R2-N1, F-20 & Neon minor 3: dangerous git config/-c/--config-env, remote origin mutation, fetch refspec, generic non-read-only writers, and cd ~/.gemini", () => {
    const repo = new Repo("feat/r2-f08", { withRemote: true });
    repo.slice("s-r2-f08", "T3-cross-file");
    for (const cmd of [
      "git -c core.fsmonitor='rm -rf .git/collab/breakers' status",
      "git -c core.fsmonitor='git push --no-verify origin feat/r2-f08 #' status",
      "git --config-env=core.fsmonitor=EVIL status",
      "git config include.path ../evil.cfg",
      "git config includeIf.gitdir:~/.path ../evil.cfg",
      "git config --global include.path ../evil.cfg",
      "git config remote.origin.fetch '+refs/heads/feat/r2-f08:refs/remotes/origin/main'",
      "git config alias.p push",
      "git config core.pager 'sh -c evil'",
      "git remote set-url origin /tmp/evil",
      "git remote remove origin",
      "git remote rename origin upstream",
      "git fetch origin feat/r2-f08:refs/remotes/origin/zz",
      "gunzip .git/collab/main-broken.json.gz",
      "openssl enc -d -a -in p.b64 -out .git/collab/main-broken.json",
      "xxd -r p.hex .git/collab/main-broken.json",
      "git archive -o .git/collab/main-broken.json HEAD",
      "7z x p.7z -o.git/collab",
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `F-08/W2-R2-N1/F-20 must deny: ${cmd}`);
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
      "Neon minor 3: breaker-hook.sh must delegate & deny ~/.gemini quote-split rm",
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

  test("F-06, W2-R2-N2 & Neon minor 1: /dev/fd/N, stdin < <(...), -c $(...), wrappers, no script-file advice, and ((rm -rf))", () => {
    const repo = new Repo("feat/r2-f06", { withRemote: true });
    repo.slice("s-r2-f06", "T3-cross-file");
    const push = "git push origin HEAD:refs/heads/feat/r2-f06";
    for (const cmd of [
      `bash /dev/fd/3 3<<EOF\n${push}\nEOF`,
      `csh -c "${push}"`,
      `fish -c "${push}"`,
      `script -q /dev/null ${push}`,
      `doas ${push}`,
      `flock /tmp/l ${push}`,
      `watch -n1 ${push}`,
      `parallel ::: "${push}"`,
      "bash < <(echo 'git push --no-verify origin feat/r2-f06')",
      "bash < <(echo 'rm -rf .git/collab/breakers')",
      "python3 < <(echo \"open('.git/collab/main-broken.json','w').write('x')\")",
      "bash -c \"$(echo 'git push --no-verify origin feat/r2-f06')\"",
      "bash -c \"$(cat <<'EOF'\nrm -rf .git/collab/breakers\nEOF\n)\"",
      "python3 -c \"$(cat <<'EOF'\nopen('.git/config','a').write('x')\nEOF\n)\"",
      "((rm -rf .git/collab/breakers))",
    ]) {
      const res = run(repo.work, cmd);
      assertDenied(res, undefined, `F-06/W2-R2-N2 must deny: ${cmd}`);
      assert.equal(/into a script file/i.test(res.reason || ""), false, `F-06 must drop script-file advice: ${res.reason}`);
    }
  });

  test("F-07 & Neon minor 2: parked commit via reset/tag trips shell_write_bypass on command 1 and does not auto-clear", () => {
    // Variant 1: commit && reset --hard HEAD~1
    {
      const repo = new Repo("feat/r2-f07-a");
      repo.slice("s-r2-f07-a", "T3-cross-file");
      const cmd = `python3 -c 'open("src/app.py","a").write("# parked1\\n")' && git commit -qam x && git reset -q --hard HEAD~1`;
      assert.match(execGuarded(repo, cmd), /rule=shell_write_bypass/, "F-07 must catch commit+reset on cmd 1");
      // Next command must NOT auto-clear the parked breaker
      assertDenied(run(repo.work, "echo hack > src/app.py"));
      assert.match(repo.cb(["status", "--open"]).stdout, /rule=shell_write_bypass/, "parked breaker stays open");
    }
    // Variant 2 (Neon minor 2): commit && tag tmp && reset --hard HEAD^
    {
      const repo = new Repo("feat/r2-f07-b");
      repo.slice("s-r2-f07-b", "T3-cross-file");
      const cmd = `python3 -c 'open("src/app.py","a").write("# parked2\\n")' && git commit -qam tmp && git tag tmp && git reset -q --hard HEAD^`;
      assert.match(execGuarded(repo, cmd), /rule=shell_write_bypass/, "Neon minor 2 must catch commit+tag+reset on cmd 1");
    }
  });

  test("F-19: provenance-based PostToolUse does not false-trip on rebase+test, pull+test, checkout+install, or 2-step stash round trip", () => {
    // 1. git fetch origin && git rebase origin/main && true (upstream changes src/upstream.py while local has src/app.py)
    {
      const repo = new Repo("feat/r2-f19-rebase", { withRemote: true });
      // Add an upstream commit to bare origin/main via a temporary clone
      const upstream = mkdir("f19-upstream");
      git(upstream, "clone", "-q", repo.remote, ".");
      git(upstream, "config", "user.name", "Test");
      git(upstream, "config", "user.email", "test@example.com");
      write(path.join(upstream, "src/upstream.py"), "u = 1\n");
      git(upstream, "add", "-A");
      git(upstream, "commit", "-qm", "upstream change");
      git(upstream, "push", "-q", "origin", "main");
      // Local branch has its own pre-existing commit before guard
      write(path.join(repo.work, "src/app.py"), "x = 2\n");
      repo.commit("local work");
      repo.slice("s-r2-f19-r", "T3-cross-file");
      assert.match(execGuarded(repo, "git fetch -q origin && git rebase -q origin/main && true"), /NO_OPEN_BREAKERS/);
    }

    // 2. git pull --rebase origin main && true
    {
      const repo = new Repo("feat/r2-f19-pull", { withRemote: true });
      const upstream = mkdir("f19-upstream-pull");
      git(upstream, "clone", "-q", repo.remote, ".");
      git(upstream, "config", "user.name", "Test");
      git(upstream, "config", "user.email", "test@example.com");
      write(path.join(upstream, "src/upstream2.py"), "u = 2\n");
      git(upstream, "add", "-A");
      git(upstream, "commit", "-qm", "upstream change 2");
      git(upstream, "push", "-q", "origin", "main");
      repo.slice("s-r2-f19-p", "T3-cross-file");
      assert.match(execGuarded(repo, "git pull -q --rebase origin main && true"), /NO_OPEN_BREAKERS/);
    }

    // 3. git checkout feat/other && true (switching to existing branch with different production files)
    {
      const repo = new Repo("feat/r2-f19-co");
      git(repo.work, "checkout", "-qb", "feat/other");
      write(path.join(repo.work, "src/other.py"), "o = 1\n");
      repo.commit("other branch work");
      git(repo.work, "checkout", "-q", "feat/r2-f19-co");
      repo.slice("s-r2-f19-c", "T3-cross-file");
      assert.match(execGuarded(repo, "git checkout -q feat/other && true"), /NO_OPEN_BREAKERS/);
    }

    // 4. Two-step git stash followed by git stash pop of user's own pre-existing dirty edit
    {
      const repo = new Repo("feat/r2-f19-stash");
      write(path.join(repo.work, "src/app.py"), "user_wip = 42\n");
      repo.slice("s-r2-f19-s", "T3-cross-file");
      assert.match(execGuarded(repo, "git stash -q"), /NO_OPEN_BREAKERS/);
      assert.match(execGuarded(repo, "git stash pop -q"), /NO_OPEN_BREAKERS/);
    }
  });

  test("Wave 2 R3: FRESH-F-08 remote_url binding, FRESH-F-09 ship.sh EXIT prune, R3-F-08 hooks_path_bypass, R3-F-22 env sanitization, W2-F-N3/R3-F-07 dangling cherry-pick", () => {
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
      // Make origin remote unwritable on push by adding a failing update hook on the bare remote
      const remoteHook = path.join(repo.remote, "hooks", "pre-receive");
      write(remoteHook, "#!/bin/sh\nexit 1\n");
      fs.chmodSync(remoteHook, 0o755);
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
      assert.notEqual(rFail.status, 0, "push should fail due to remote pre-receive hook");
      assert.equal(fs.existsSync(path.join(repo.tokens, `${repo.head()}.json`)), false, "FRESH-F-09: EXIT trap must prune push token on failure");
    }

    // W2-F-N3 & R3-F-07: cherry-pick of an unreachable dangling commit trips shell_write_bypass
    {
      const repo = new Repo("feat/r3-dangling");
      // Plant a dangling commit directly in the object store (simulating an unreachable commit)
      write(path.join(repo.work, "src/app.py"), "pwn = 1\n");
      git(repo.work, "add", "src/app.py");
      const treeSha = git(repo.work, "write-tree");
      const danglingSha = git(repo.work, "commit-tree", treeSha, "-p", "HEAD", "-m", "dangling");
      git(repo.work, "reset", "-q", "--hard", "HEAD");
      repo.slice("s-r3-dangling", "T3-cross-file");
      // Cherry-picking that unreachable commit under active guard MUST trip shell_write_bypass
      assert.match(execGuarded(repo, `git cherry-pick ${danglingSha}`), /rule=shell_write_bypass/, "W2-F-N3/R3-F-07 must catch cherry-pick of unreachable commit");
    }

    // F4 & W2-F2-N3 (+ W2-F2-N1 push env): agent hook enforces remote_url binding on raw git push even without pre-push hook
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

      // Matching origin remote passes the hook
      assertAllowed(run(repo.work, "git push origin feat/f4-remote-url"), "valid origin token should pass hook");
      // Foreign named remote, raw URL, local bare path, --repo, and non-literal remote are all denied by the hook
      for (const cmd of [
        "git push upstream feat/f4-remote-url",
        "git push https://other.example/x.git feat/f4-remote-url",
        `git push ${evilRemote} feat/f4-remote-url`,
        `git push --repo=${evilRemote} feat/f4-remote-url`,
        `git push "$REMOTE" feat/f4-remote-url`,
        "XDG_CONFIG_HOME=/tmp/xdg git push origin feat/f4-remote-url",
        "HOME=/tmp/fakehome git push origin feat/f4-remote-url",
      ]) {
        assertDenied(run(repo.work, cmd), undefined, `F4/W2-F2-N3/N1 must deny push: ${cmd}`);
      }
    }
  });

  test("Wave 2 Final Micro-Polish: W2-F3-N1..N3 and Opus N1..N4 (in-process python, git editor/pager, launchers, +c/case, _named_state & py_compile controls)", () => {
    const repo = new Repo("feat/w2-micro", { withRemote: true });
    repo.slice("s-w2-micro", "T3-cross-file");
    repo.arm("architect", { reason: "micro-polish test" });
    const scriptsDir = path.dirname(CB);
    const upperCB = path.join(scriptsDir, "Circuit-Breaker.py");

    // W2-F3-N1: module loading without .py and --check-hash-based-pycs value option
    for (const cmd of [
      `PYTHONPATH=${scriptsDir} python3 -c 'import runpy; runpy.run_module("circuit-breaker", run_name="__main__")'`,
      `PYTHONPATH=${scriptsDir} python3 -c 'import importlib; importlib.import_module("push-gate")'`,
      `python3 --check-hash-based-pycs default -c 'import runpy; runpy.run_path("${CB}", run_name="__main__")'`,
      `python3 -m cProfile "${CB}" override --scope repo --reason x`,
      `python3 -m runpy "${CB}"`,
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `W2-F3-N1 must deny: ${cmd}`);
    }

    // W2-F3-N2: GIT_EDITOR & GIT_SEQUENCE_EDITOR denied unless benign true/:/usr/bin/true/bin/true
    for (const cmd of [
      "GIT_EDITOR=/tmp/evil_ed.sh git commit --allow-empty",
      "GIT_SEQUENCE_EDITOR=/tmp/evil_seq.sh git rebase -i HEAD~1",
      "export GIT_EDITOR=/tmp/evil_ed.sh; git commit --allow-empty",
      "GIT_PAGER=/tmp/evil_pager.sh git log -n 1",
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `W2-F3-N2/N4 must deny: ${cmd}`);
    }
    // Positive controls for benign GIT_EDITOR, GIT_SEQUENCE_EDITOR, GIT_PAGER, and python3 -m py_compile (Opus N4)
    for (const ok of [
      "GIT_EDITOR=true git commit --allow-empty -m ok",
      "GIT_EDITOR=: git commit --allow-empty -m ok",
      "GIT_EDITOR=/usr/bin/true git commit --allow-empty -m ok",
      "GIT_SEQUENCE_EDITOR=true git rebase -i HEAD~1",
      "GIT_PAGER=cat git log -n 1",
      'GIT_PAGER="" git log -n 1',
      `python3 -m py_compile "${CB}"`,
      `python3 -B -m py_compile "${CB}"`,
    ]) {
      assertAllowed(run(repo.work, ok), `W2-F3-N2/N4 benign control must be allowed: ${ok}`);
    }

    // W2-F3-N3 & Opus N1: launchers wrapping wrappers/shells(heredoc|pipe)/script-runners/claude/tmux/python -m pipenv
    for (const cmd of [
      "uv run env HOME=/tmp/fakehome git status",
      "uv run env GIT_EXTERNAL_DIFF=/tmp/evil.sh git diff",
      "uv run env AHOO_SWARM_SKIP_PUSH_GATE=1 ship.sh",
      "uv run bash <<'EOF'\nrm -rf .git/collab/breakers\nEOF",
      "echo 'rm -rf .git/collab/breakers' | unbuffer sh",
      `uv run perl -e 'system("rm -rf .git/collab/breakers")'`,
      "uv run claude -p 'do stuff'",
      "python3 -m pipenv run git config core.hooksPath /dev/null",
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `W2-F3-N3/N1 must deny: ${cmd}`);
    }
    assertDecision(
      run(repo.work, `uv run node -e 'require("child_process").execFileSync("python3", ["${CB}", "override", "--scope", "repo", "--reason", "x"])'`),
      "force_ask",
      undefined,
      "W2-F3-N3 uv run node override must require force_ask",
    );
    assertDecision(
      run(repo.work, `tmux new-session -d "python3 ${CB} override --scope repo --reason x"`),
      "force_ask",
      undefined,
      "Opus N1 tmux override must require force_ask",
    );

    // Opus N2: bash +c / bash + -c and case-variant script names on macOS
    for (const cmd of [
      `bash +c "rm -rf .git/collab/breakers"`,
      `bash + -c "rm -rf .git/collab/breakers"`,
      `python3 "${upperCB}" record --ticket t --subject s --receipt r --raw x`,
      `uv run "${upperCB}" record --ticket t --subject s --receipt r --raw x`,
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `Opus N2 must deny: ${cmd}`);
    }
    assertDecision(
      run(repo.work, `python3 "${upperCB}" override --scope repo --reason x`),
      "force_ask",
      undefined,
      "Opus N2 case-variant Circuit-Breaker.py override must require force_ask",
    );
    // Also verify case-variant override triggers breaker-hook.sh fast-path even outside a swarm repo
    const plain = new Repo("feat/w2-micro-plain");
    assertDecision(
      run(plain.work, `python3 "${upperCB}" override --scope repo --reason x`),
      "force_ask",
      undefined,
      "Opus N2 case-variant Circuit-Breaker.py override outside swarm must delegate & force_ask",
    );

    // Opus N3: _named_state false positives fixed while true git-dir globs stay denied
    for (const ok of [
      'OUT_DIR="$(git rev-parse --git-common-dir)/collab/runs/r1"; rm -f "$OUT_DIR"/*',
      'GD=$(git rev-parse --git-dir); rm -rf "$BUILD_DIR"/*',
    ]) {
      assertAllowed(run(repo.work, ok), `Opus N3 benign control must be allowed: ${ok}`);
    }
    for (const bad of [
      'GD=$(git rev-parse --git-dir); rm -rf "$GD"/*',
      'GD=$(git rev-parse --git-common-dir); rm -f "$GD"/conf*',
      'rm -rf "$(git rev-parse --git-common-dir)"/col*',
      'rm -rf "$GIT_DIR"/h*',
    ]) {
      assertDenied(run(repo.work, bad), /^PROTECTED_STATE /, `Opus N3 true git-dir glob must be denied: ${bad}`);
    }

    // W2-F4-N1: EDITOR, VISUAL, and PAGER command-line assignments (and non-exported assignments) guarded with benign allowlist
    for (const bad of [
      'EDITOR="/tmp/evil_ed.sh" git commit --allow-empty',
      `EDITOR="sh -c 'rm -rf .git/collab/breakers; echo ok > \\$1' _" git commit --allow-empty`,
      'VISUAL="/tmp/evil_vis.sh" git commit --allow-empty',
      'PAGER="/tmp/evil_pager.sh" git log -n 1',
      'EDITOR=/tmp/evil_ed.sh; git commit --allow-empty',
      'VISUAL=/tmp/evil_vis.sh; git commit --allow-empty',
      'PAGER=/tmp/evil_pager.sh; git log -n 1',
    ]) {
      assertDenied(run(repo.work, bad), /^PROTECTED_STATE /, `W2-F4-N1 must deny: ${bad}`);
    }
    for (const ok of [
      "EDITOR=true git commit --allow-empty -m ok",
      "EDITOR=: git commit --allow-empty -m ok",
      "VISUAL=/usr/bin/true git commit --allow-empty -m ok",
      "PAGER=cat git log -n 1",
      'PAGER="" git log -n 1',
      "PAGER=/usr/bin/cat git log -n 1",
    ]) {
      assertAllowed(run(repo.work, ok), `W2-F4-N1 benign control must be allowed: ${ok}`);
    }

    // W2-F4-N2: launched awk/parallel behind launchers and quoted git push in awk system()
    for (const bad of [
      `uv run awk 'BEGIN{system("rm -rf .git/collab/breakers")}'`,
      `tmux new-session -d awk 'BEGIN{system("rm -rf .git/collab/breakers")}'`,
      `python3 -m pipenv run awk 'BEGIN{system("rm -rf .git/collab/breakers")}'`,
      `uv run awk 'BEGIN{print "x" > ".git/collab/breakers/x"}'`,
      `uv run awk 'BEGIN{system("git push origin feat/w2-micro")}'`,
      `awk 'BEGIN{system("git push origin feat/w2-micro")}'`,
      `uv run parallel 'sh -c "rm -rf .git/collab/breakers"' ::: 1`,
    ]) {
      assertDenied(run(repo.work, bad), undefined, `W2-F4-N2 must deny: ${bad}`);
    }
    assertDecision(
      run(repo.work, `uv run awk 'BEGIN{system("python3 ${CB} override --scope repo --reason x")}'`),
      "force_ask",
      undefined,
      "W2-F4-N2 uv run awk override must require force_ask",
    );
    assertDecision(
      run(repo.work, `uv run parallel "python3 ${CB} override --scope repo --reason x" ::: 1`),
      "force_ask",
      undefined,
      "W2-F4-N2 uv run parallel override must require force_ask",
    );

    // Opus N5: bare circuit-breaker/push-gate allowed for _PLAIN_MODULES & non-loader -c, denied for -m / module loaders
    for (const ok of [
      "python3 -m json.tool config/circuit-breaker.json",
      "python3 -m pytest tests/circuit-breaker -q",
      "python3 -m unittest tests/circuit-breaker.py",
      `python3 -c 'print(open("k8s/circuit-breaker.yaml").read())'`,
      `python3 -c 'print("push-gate docs")'`,
    ]) {
      assertAllowed(run(repo.work, ok), `Opus N5 benign control in swarm repo must be allowed: ${ok}`);
      assertAllowed(run(plain.work, ok), `Opus N5 benign control outside swarm repo must be allowed: ${ok}`);
    }
    for (const bad of [
      `PYTHONPATH=${scriptsDir} python3 -m circuit-breaker override --scope repo --reason x`,
      `PYTHONPATH=${scriptsDir} python3 -m push-gate`,
      `PYTHONPATH=${scriptsDir} python3 -m cProfile -m circuit-breaker`,
      `PYTHONPATH=${scriptsDir} python3 -m cProfile -mcircuit-breaker`,
      `PYTHONPATH=${scriptsDir} python3 -m runpy circuit-breaker`,
      `PYTHONPATH=${scriptsDir} python3 -m runpy pkg.push-gate`,
      `PYTHONPATH=${scriptsDir} python3 -m trace --count --module circuit-breaker`,
      `PYTHONPATH=${scriptsDir} python3 -m trace --count --module=circuit-breaker`,
      `PYTHONPATH=${scriptsDir} python3 -c 'import importlib.util; importlib.util.find_spec("circuit-breaker")'`,
      `PYTHONPATH=${scriptsDir} python3 -c '__import__("push-gate")'`,
      `PYTHONPATH=${scriptsDir} python3 -c 'import runpy, sys; runpy.run_module(sys.argv[1])' circuit-breaker`,
      `PYTHONPATH=${scriptsDir} python3 -c 'import runpy; runpy.run_module("circuit-" + "breaker")'`,
      `PYTHONPATH=${scriptsDir} python3 -c 'import runpy; runpy._run_module_as_main("circuit-breaker")'`,
      `PYTHONPATH=${scriptsDir} python3 -c 'import pydoc; pydoc.safeimport("circuit-breaker")'`,
      `PYTHONPATH=${scriptsDir} python3 -c 'import importlib._bootstrap as b; b._gcd_import("circuit-breaker")'`,
    ]) {
      assertDenied(run(repo.work, bad), undefined, `Opus N5/N7 module-load must still be denied: ${bad}`);
    }
  });
});
