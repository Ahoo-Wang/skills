import assert from "node:assert/strict";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const PLUGIN = path.join(ROOT, "plugins", "ahoo-claude-swarm");
const CB = path.join(PLUGIN, "skills/claude-collab/scripts/circuit-breaker.py");
const FINDINGS_SCHEMA = path.join(PLUGIN, "skills/claude-collab/schemas/findings.json");
const SCHEMA_SHA256 = createHash("sha256").update(fs.readFileSync(FINDINGS_SCHEMA)).digest("hex");
const SCRIPTS = {
  claudeRun: path.join(PLUGIN, "skills/claude-collab/scripts/claude-run.sh"),
  reviewTree: path.join(PLUGIN, "skills/claude-collab/scripts/review-tree.sh"),
  leakScan: path.join(PLUGIN, "skills/pr-delivery/scripts/leak-scan.sh"),
  shipGate: path.join(PLUGIN, "skills/pr-delivery/scripts/ship-gate.sh"),
  ship: path.join(PLUGIN, "skills/pr-delivery/scripts/ship.sh"),
  claim: path.join(PLUGIN, "skills/swarm-coordination/scripts/claim.sh"),
  reconcile: path.join(PLUGIN, "skills/swarm-coordination/scripts/reconcile.sh"),
  syncOutcomes: path.join(PLUGIN, "skills/swarm-coordination/scripts/sync-outcomes.sh"),
  kpi: path.join(PLUGIN, "skills/swarm-coordination/scripts/kpi.sh"),
  retro: path.join(PLUGIN, "skills/swarm-coordination/scripts/retro.sh"),
};

const TMP = fs.mkdtempSync(path.join(os.tmpdir(), "claude-swarm-scripts-"));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

const git = (cwd, ...args) =>
  execFileSync("git", ["-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", ...args], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  }).trim();

function makeRepoWithOrigin(name) {
  const origin = path.join(TMP, `${name}-origin.git`);
  const work = path.join(TMP, `${name}-work`);
  fs.mkdirSync(origin, { recursive: true });
  git(origin, "init", "--bare", "-q", "-b", "main");
  fs.mkdirSync(work, { recursive: true });
  git(work, "init", "-q", "-b", "main");
  git(work, "remote", "add", "origin", origin);
  fs.writeFileSync(path.join(work, "app.py"), "def f(x):\n    if x:\n        a()\n");
  fs.writeFileSync(path.join(work, "old.txt"), "one\n");
  git(work, "add", "-A");
  git(work, "commit", "-qm", "initial");
  git(work, "push", "-qu", "origin", "main");
  git(work, "remote", "set-head", "origin", "main");
  return { origin, work };
}

function makeStubBin(name, ghBody) {
  const bin = path.join(TMP, `bin-${name}`);
  fs.mkdirSync(bin, { recursive: true });
  const gh = path.join(bin, "gh");
  fs.writeFileSync(gh, `#!/usr/bin/env bash\n${ghBody}\n`, { mode: 0o755 });
  return bin;
}

let approveSeq = 0;
function hasCriticForTree(work, tree) {
  const criticsDir = path.join(work, ".git/collab/critics");
  if (!fs.existsSync(criticsDir)) return false;
  for (const name of fs.readdirSync(criticsDir)) {
    if (!name.endsWith(".json")) continue;
    try {
      if (JSON.parse(fs.readFileSync(path.join(criticsDir, name), "utf8")).tree === tree) return true;
    } catch {
      // ignore unreadable critic files
    }
  }
  return false;
}

function recordCritic(work, baseRef, reportDir = TMP, { model = "gemini-4-neon-high", verdict = "approved", openBlocking = 0 } = {}) {
  const cbEnv = { ...process.env, AHOO_SWARM_STATE_DIR: path.join(TMP, "cb-global-state") };
  delete cbEnv.AHOO_SWARM_NO_TELEMETRY;
  const seq = ++approveSeq;
  const report = path.join(reportDir, `critic-report-${seq}.md`);
  fs.mkdirSync(path.dirname(report), { recursive: true });
  fs.writeFileSync(report, `Critic review #${seq}: diff verified cleanly.\n`);
  const r = spawnSync(
    "python3",
    ["-B", "-I", "-S", CB, "record-critic", "--model", model, "--verdict", verdict, "--open-blocking", String(openBlocking), "--report", report, "--base", baseRef],
    { cwd: work, env: cbEnv, encoding: "utf8" },
  );
  assert.equal(r.status, 0, `circuit-breaker.py record-critic: ${r.stdout}${r.stderr}`);
  return r;
}

/** What the run ledger has of a slice that an implement run has built, whatever its branch was called then. */
function seedImplement(work, sliceId) {
  const ledger = path.join(work, ".git/collab/telemetry/runs.jsonl");
  fs.mkdirSync(path.dirname(ledger), { recursive: true });
  fs.appendFileSync(ledger, `${JSON.stringify({ role: "implement", status: "ok", slice_id: sliceId, branch: "" })}\n`);
}

/** The default slice counts as implemented already, unless `routed` is false. */
function approve(work, file, more = {}, base = null, { record = true, defaultSlice = true, critic = true, routed = true } = {}) {
  const branch = git(work, "branch", "--show-current");
  const baseRef = base ?? (git(work, "for-each-ref", "refs/remotes/origin/main") ? "origin/main" : "main");
  const cbEnv = { ...process.env, AHOO_SWARM_STATE_DIR: path.join(TMP, "cb-global-state") };
  delete cbEnv.AHOO_SWARM_NO_TELEMETRY;
  const runCb = (...args) => {
    const r = spawnSync("python3", ["-B", "-I", "-S", CB, ...args], { cwd: work, env: cbEnv, encoding: "utf8" });
    assert.equal(r.status, 0, `circuit-breaker.py ${args.join(" ")}: ${r.stdout}${r.stderr}`);
    return r;
  };
  if (record && defaultSlice) {
    const slicesDir = path.join(work, ".git/collab/slices");
    if (!fs.existsSync(slicesDir) || !fs.readdirSync(slicesDir).some((n) => n.endsWith(".json"))) {
      fs.mkdirSync(slicesDir, { recursive: true });
      fs.writeFileSync(
        path.join(slicesDir, "s-default.json"),
        JSON.stringify({ slice_id: "s-default", tier: "T2-localized", branch, allowed_paths: ["**"] }),
      );
      if (routed) seedImplement(work, "s-default");
    }
  }
  const bind = JSON.parse(runCb("binding", "--base", baseRef, "--branch", branch).stdout);
  const sid = more.session_id || `scripts-sid-${++approveSeq}`;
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
    independence: more.role === "rereview" ? "resumed" : "fresh",
    model: "claude-opus-5-6",
    actual_models: ["claude-opus-5-6"],
    effort: "xhigh",
    schema_sha256: SCHEMA_SHA256,
    session_id: sid,
    ...bind,
    ...more,
  };
  fs.mkdirSync(path.dirname(file), { recursive: true });
  if (!record) {
    fs.writeFileSync(file, JSON.stringify(receipt));
    return receipt;
  }
  const runDir = path.join(TMP, `approve-run-${approveSeq}`);
  fs.mkdirSync(runDir, { recursive: true });
  const ticket = path.join(runDir, "ticket.json");
  const raw = path.join(runDir, "raw.json");
  runCb("preflight", "--role", receipt.role, "--branch", branch, "--base", baseRef, "--session-id", sid, "--ticket", ticket, "--receipt", file);
  fs.writeFileSync(raw, JSON.stringify({ subtype: "success", structured_output: { verdict: receipt.verdict, findings: [], not_checked: [] } }));
  fs.writeFileSync(file, JSON.stringify(receipt));
  runCb("record", "--ticket", ticket, "--subject", bind.tree, "--receipt", file, "--raw", raw);
  if (
    critic
    && receipt.verdict === "approved"
    && (receipt.open_blocking ?? 0) === 0
    && bind.patch_id
    && bind.patch_id !== "empty"
    && !hasCriticForTree(work, bind.tree)
  ) {
    recordCritic(work, baseRef, runDir);
  }
  return JSON.parse(fs.readFileSync(file, "utf8"));
}

describe("ahoo-claude-swarm scripts", () => {
  test("all 15 plugin scripts pass bash -n syntax check", () => {
    const scripts = [];
    const walk = (d) => {
      for (const e of fs.readdirSync(d, { withFileTypes: true })) {
        const p = path.join(d, e.name);
        if (e.isDirectory()) walk(p);
        else if (e.name.endsWith(".sh")) scripts.push(p);
      }
    };
    walk(PLUGIN);
    assert.equal(scripts.length, 15);
    for (const s of scripts) {
      const r = spawnSync("/bin/bash", ["-n", s], { encoding: "utf8" });
      assert.equal(r.status, 0, `${s}: ${r.stderr}`);
    }
  });

  test("ship-gate.sh accepts review and rereview receipts, rejects escalate_architecture, whitespace drift, base branch, and catches rename/UTF-8 overlap", () => {
    const { work } = makeRepoWithOrigin("gate");
    const binClean = makeStubBin("clean", 'echo "[]"');
    const envClean = { ...process.env, PATH: `${binClean}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" };

    // F5: refuse shipping directly from main
    const receiptPath = path.join(TMP, "receipt.json");
    fs.writeFileSync(receiptPath, "{}");
    let r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], { cwd: work, env: envClean, encoding: "utf8" });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /base\/default branch/);

    // Feature branch with approved Round 1 `review` receipt (F1)
    git(work, "checkout", "-qb", "feat/test-gate");
    fs.writeFileSync(path.join(work, "app.py"), "def f(x):\n    if x:\n        a()\n        c()\n");
    git(work, "commit", "-qam", "call c inside if");

    approve(work, receiptPath, { role: "review" });
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], { cwd: work, env: envClean, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);

    approve(work, receiptPath, { role: "rereview" });
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], { cwd: work, env: envClean, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);

    // F15: reject escalate_architecture even with open_blocking=0 (unrecorded copy so it does not trip the real breaker)
    approve(work, receiptPath, { verdict: "escalate_architecture" }, null, { record: false });
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], { cwd: work, env: envClean, encoding: "utf8" });
    assert.equal(r.status, 1);

    // F4: dedenting c() outside `if` must NOT match previous verbatim patch-id
    approve(work, receiptPath, { role: "review" });
    fs.writeFileSync(path.join(work, "app.py"), "def f(x):\n    if x:\n        a()\n    c()\n");
    git(work, "commit", "-qam", "dedent c");
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], { cwd: work, env: envClean, encoding: "utf8" });
    assert.equal(r.status, 1);

    // F9: rename old.txt -> new.txt and edit UTF-8 filename 中文.md must trigger HOLD (exit 75)
    git(work, "mv", "old.txt", "new.txt");
    fs.writeFileSync(path.join(work, "中文.md"), "hello\n");
    git(work, "add", "-A");
    git(work, "commit", "-qm", "rename and utf8");
    approve(work, receiptPath);

    const binOverlapRename = makeStubBin(
      "overlap-rename",
      'echo \'[{"number":7,"headRefName":"other","changedFiles":1,"files":[{"path":"old.txt"}]}]\'',
    );
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], {
      cwd: work,
      env: { ...envClean, PATH: `${binOverlapRename}:${process.env.PATH}` },
      encoding: "utf8",
    });
    assert.equal(r.status, 75, r.stdout + r.stderr);
    assert.match(r.stdout, /#7 OVERLAP: old\.txt/);

    const binOverlapUtf8 = makeStubBin(
      "overlap-utf8",
      'echo \'[{"number":8,"headRefName":"other2","changedFiles":1,"files":[{"path":"中文.md"}]}]\'',
    );
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], {
      cwd: work,
      env: { ...envClean, PATH: `${binOverlapUtf8}:${process.env.PATH}` },
      encoding: "utf8",
    });
    assert.equal(r.status, 75, r.stdout + r.stderr);
    assert.match(r.stdout, /#8 OVERLAP: 中文\.md/);
  });

  test("leak-scan.sh catches intermediate commit leaks, fails closed on bad regex or missing body, and ignores own source", () => {
    const { work } = makeRepoWithOrigin("leak");
    const home = path.join(TMP, "leak-home");
    fs.mkdirSync(path.join(home, ".gemini/config"), { recursive: true });
    const denylist = path.join(home, ".gemini/config/private-denylist.txt");
    fs.writeFileSync(denylist, "SecretProjectX\n");
    const env = { ...process.env, HOME: home, AHOO_SWARM_TEST_HOME: home };

    git(work, "checkout", "-qb", "feat/leak-test");
    // F2: secret added in commit 1, deleted in commit 2 must still fail
    fs.writeFileSync(path.join(work, "note.txt"), "mentions SecretProjectX\n");
    git(work, "add", "note.txt");
    git(work, "commit", "-qm", "add note");
    fs.writeFileSync(path.join(work, "note.txt"), "clean now\n");
    git(work, "commit", "-qam", "remove note");

    let r = spawnSync(SCRIPTS.leakScan, ["main"], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /entry #1/);
    assert.ok(!r.stderr.includes("SecretProjectX"));

    // F3: missing PR body fails closed; invalid regex fails closed
    git(work, "checkout", "-qb", "feat/clean-branch", "main");
    fs.writeFileSync(path.join(work, "ok.txt"), "clean\n");
    git(work, "add", "ok.txt");
    git(work, "commit", "-qm", "clean");
    r = spawnSync(SCRIPTS.leakScan, ["main", path.join(TMP, "nonexistent.md")], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 1);

    fs.writeFileSync(denylist, "Broken (Regex\n");
    r = spawnSync(SCRIPTS.leakScan, ["main"], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /invalid regex in private-denylist entry #1/);

    // F16: scanning leak-scan.sh itself as an added file passes cleanly
    fs.rmSync(denylist);
    fs.copyFileSync(SCRIPTS.leakScan, path.join(work, "leak-scan-copy.sh"));
    git(work, "add", "leak-scan-copy.sh");
    git(work, "commit", "-qm", "add scanner copy");
    r = spawnSync(SCRIPTS.leakScan, ["main"], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);

    // F2 + F21: merged sub-branch secret, secret filename, ++i; line, and color.ui=always
    fs.writeFileSync(denylist, "SecretProjectX\n");
    git(work, "checkout", "-qb", "feat/merge-base", "main");
    git(work, "checkout", "-qb", "sub-secret");
    fs.writeFileSync(path.join(work, "sub.txt"), "++i; // SecretProjectX\n");
    git(work, "add", "sub.txt");
    git(work, "commit", "-qm", "sub add");
    fs.writeFileSync(path.join(work, "sub.txt"), "clean\n");
    git(work, "commit", "-qam", "sub clean");
    git(work, "checkout", "-q", "feat/merge-base");
    git(work, "merge", "--no-ff", "-q", "sub-secret", "-m", "merge sub");
    r = spawnSync(SCRIPTS.leakScan, ["main"], {
      cwd: work,
      env: { ...env, GIT_CONFIG_PARAMETERS: "'color.ui=always'" },
      encoding: "utf8",
    });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /entry #1/);

    // Secret only in a new filename with neutral content must also be caught (F21)
    git(work, "checkout", "-qb", "feat/secret-filename", "main");
    fs.writeFileSync(path.join(work, "SecretProjectX-notes.md"), "neutral content\n");
    git(work, "add", "SecretProjectX-notes.md");
    git(work, "commit", "-qm", "add doc");
    r = spawnSync(SCRIPTS.leakScan, ["main"], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /entry #1/);

    // F30: GBK non-UTF-8 bytes with secret must fail; binary PNG without secret must pass
    git(work, "checkout", "-qb", "feat/gbk-secret", "main");
    fs.writeFileSync(path.join(work, "gbk.txt"), Buffer.concat([Buffer.from([0xb0, 0xa1, 0x20]), Buffer.from("SecretProjectX\n")]));
    git(work, "add", "gbk.txt");
    git(work, "commit", "-qm", "add gbk");
    r = spawnSync(SCRIPTS.leakScan, ["main"], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /entry #1/);

    git(work, "checkout", "-qb", "feat/binary-png", "main");
    fs.writeFileSync(path.join(work, "tiny.png"), Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a, 0x00, 0xff, 0xb0, 0xa1]));
    git(work, "add", "tiny.png");
    git(work, "commit", "-qm", "add binary png");
    r = spawnSync(SCRIPTS.leakScan, ["main"], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
  });

  test("claim.sh validates bucket names and TTLs (including octal 08) and flags orphaned locks (F8, F25)", () => {
    const { work } = makeRepoWithOrigin("claim");
    for (const bad of ["", ".", "..", "../slices", "a/b"]) {
      const r = spawnSync(SCRIPTS.claim, ["release", bad, "me"], { cwd: work, encoding: "utf8" });
      assert.equal(r.status, 64, `bucket=${bad}`);
    }
    for (const badTtl of ["0", "08", "010", "src/a.kt"]) {
      const r = spawnSync(SCRIPTS.claim, ["acquire", "core", "me", "feat/a", badTtl], { cwd: work, encoding: "utf8" });
      assert.equal(r.status, 64, `ttl=${badTtl}`);
    }

    // Orphaned lock dir (missing claim.json) is surfaced by list
    const orphan = path.join(work, ".git/collab/claims/orphan-bucket");
    fs.mkdirSync(orphan, { recursive: true });
    const listed = spawnSync(SCRIPTS.claim, ["list"], { cwd: work, encoding: "utf8" });
    assert.equal(listed.status, 0);
    assert.match(listed.stdout, /ORPHANED_NO_CLAIM_JSON/);
  });

  test("W3-R20-02: claim.sh backs off from paths that another branch has claimed, and releases a live claim to its owner only", () => {
    const { work } = makeRepoWithOrigin("claim-overlap");
    const claims = path.join(work, ".git/collab/claims");
    const claim = (...args) => spawnSync(SCRIPTS.claim, args, { cwd: work, encoding: "utf8" });
    const claimFile = (bucket) => path.join(claims, bucket, "claim.json");
    const must = (...args) => {
      const r = claim(...args);
      assert.equal(r.status, 0, `${args}: ${r.stdout}${r.stderr}`);
      return r;
    };
    /** Gives a claim another end, as if that much time had gone by. */
    const expire = (bucket) => {
      const data = JSON.parse(fs.readFileSync(claimFile(bucket), "utf8"));
      fs.writeFileSync(claimFile(bucket), JSON.stringify({ ...data, expires_at: 1 }));
    };

    // 1. Overlapping paths in another bucket.
    must("acquire", "api", "lane-1", "feat/a", "60", "src/api/**", "docs/api.md");
    assert.deepEqual(JSON.parse(fs.readFileSync(claimFile("api"), "utf8")).paths, ["src/api/**", "docs/api.md"]);
    assert.deepEqual(fs.readdirSync(path.join(claims, "api")), ["claim.json"], "nothing else is left in the lock");
    for (const pattern of ["src/api/routes.py", "src/api", "src/**", "src/*", "**", "docs", "docs/*.md", "*/api.md"]) {
      const r = claim("acquire", "other", "lane-2", "feat/b", "60", "lib/x.py", pattern);
      assert.equal(r.status, 75, `${pattern}: ${r.stdout}${r.stderr}`);
      assert.equal(r.stdout, "", pattern);
      assert.match(r.stderr, /^CLAIM_OVERLAP bucket=api owner=lane-1 branch=feat\/a existing=\S+ requested=/m, pattern);
      assert.equal(fs.existsSync(path.join(claims, "other")), false, `${pattern}: it takes its own claim back`);
      assert.equal(fs.existsSync(claimFile("api")), true, pattern);
    }
    for (const pattern of ["src/apix/a.py", "src/web/**", "docs/api.md.bak", "*.json", "README.md"]) {
      must("acquire", "other", "lane-2", "feat/b", "60", pattern);
      must("release", "other", "lane-2");
    }
    // One of the same branch, by whatever name, is no conflict; neither is one that names no paths, or has expired.
    must("acquire", "same", "lane-3", "refs/heads/feat/a", "60", "src/api/routes.py");
    must("release", "same", "lane-3");
    must("acquire", "pathless", "lane-2", "feat/b");
    expire("api");
    must("acquire", "late", "lane-2", "feat/b", "60", "src/api/routes.py");
    must("release", "late", "lane-2");

    // What cannot be compared claims nothing.
    let r = claim("acquire", "bad", "lane-2", "feat/b", "60", "../etc");
    assert.equal(r.status, 64, r.stdout + r.stderr);
    fs.writeFileSync(claimFile("api"), "{torn");
    r = claim("acquire", "bad", "lane-2", "feat/b", "60", "lib/x.py");
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(r.stderr, /unreadable claim file: .*api\/claim\.json/);
    assert.equal(fs.existsSync(path.join(claims, "bad")), false);

    // 2. A live claim belongs to its owner.
    must("acquire", "mine", "lane-1", "feat/a", "60");
    for (const owner of [[], [""], ["lane-2"]]) {
      r = claim("release", "mine", ...owner);
      assert.equal(r.status, 1, `${owner}: ${r.stdout}${r.stderr}`);
      assert.equal(fs.existsSync(claimFile("mine")), true);
    }
    must("release", "mine", "lane-1");
    assert.equal(fs.existsSync(path.join(claims, "mine")), false);

    // 3. One that has expired, has no claim.json or cannot be read goes without its owner.
    must("acquire", "old", "lane-1", "feat/a", "60");
    expire("old");
    must("release", "old");
    must("acquire", "old", "lane-1", "feat/a", "60");
    expire("old");
    must("release", "old", "lane-2");
    fs.mkdirSync(path.join(claims, "orphan"));
    must("release", "orphan");
    must("release", "api"); // torn above
    for (const bucket of ["old", "orphan", "api"]) assert.equal(fs.existsSync(path.join(claims, bucket)), false, bucket);

    // 4. Owners and branches are plain names.
    for (const bad of ["", "-lane", "lane 1", "lane\n1", "lane;rm", "$(id)", "a".repeat(129)]) {
      const label = JSON.stringify(bad);
      assert.equal(claim("acquire", "b-1", bad, "feat/a").status, 64, `owner ${label}`);
      assert.equal(claim("acquire", "b-1", "lane-1", bad).status, 64, `branch ${label}`);
      assert.equal(claim("renew", "b-1", bad).status, 64, `renewed by ${label}`);
      if (bad) assert.equal(claim("release", "b-1", bad).status, 64, `released by ${label}`);
    }
    assert.equal(fs.existsSync(path.join(claims, "b-1")), false);
    must("acquire", "b-1", "agent@host:1/x+y", "a".repeat(128));
  });

  test("CLAIM-ABSOLUTE-PATH: claim.sh takes only paths that are relative to the repository", () => {
    const { work } = makeRepoWithOrigin("claim-absolute");
    const lock = path.join(work, ".git/collab/claims/core");
    const acquire = (...paths) => spawnSync(SCRIPTS.claim, ["acquire", "core", "alice", "feat/a", "60", ...paths], { cwd: work, encoding: "utf8" });
    for (const bad of [path.join(work, "src/app.py"), `${work}/src/**`, "/etc/hosts", "/", "C:\\src\\app.py", "C:/src/app.py"]) {
      for (const paths of [[bad], ["src/app.py", bad]]) {
        const r = acquire(...paths);
        assert.equal(r.status, 64, `${paths}: ${r.stdout}${r.stderr}`);
        assert.equal(r.stdout, "", bad);
        assert.equal(r.stderr, `ERROR: claim path must be repository-relative (got absolute path '${bad}')\n`);
        assert.equal(fs.existsSync(lock), false, `${bad}: nothing is claimed`);
      }
    }
    for (const bad of ["..", "../other/app.py", "src/../../other", "src/.."]) {
      const r = acquire(bad);
      assert.equal(r.status, 64, `${bad}: ${r.stdout}${r.stderr}`);
      assert.equal(r.stderr, `ERROR: claim path must be repository-relative, without '..' (got '${bad}')\n`);
      assert.equal(fs.existsSync(lock), false, `${bad}: nothing is claimed`);
    }
    const usage = spawnSync(SCRIPTS.claim, [], { cwd: work, encoding: "utf8" });
    assert.equal(usage.status, 64);
    assert.match(usage.stderr, /relative to the root of the repository/);

    const r = acquire("src/app.py", "docs/a..b.md");
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.deepEqual(JSON.parse(fs.readFileSync(path.join(lock, "claim.json"), "utf8")).paths, ["src/app.py", "docs/a..b.md"]);
  });

  test("reconcile.sh survives spaces in path, missing worktrees, empty runs/, offline gh, and sorts 11 receipts newest-first (F7, F23)", () => {
    const { work } = makeRepoWithOrigin("rec");
    const wtWithSpace = path.join(TMP, "wt with space");
    const wtGone = path.join(TMP, "wt-gone");
    git(work, "worktree", "add", "-q", "--detach", wtWithSpace, "HEAD");
    git(work, "worktree", "add", "-q", "--detach", wtGone, "HEAD");
    fs.rmSync(wtGone, { recursive: true, force: true });
    fs.mkdirSync(path.join(work, ".git/collab/runs/interrupted"), { recursive: true });

    const binOffline = makeStubBin("offline", "exit 1");
    let r = spawnSync(SCRIPTS.reconcile, ["main"], {
      cwd: work,
      env: { ...process.env, PATH: `${binOffline}:${process.env.PATH}` },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /status=MISSING/);
    assert.match(r.stdout, /NO_RECEIPTS/);
    assert.match(r.stdout, /FORGE_UNAVAILABLE/);
    assert.match(r.stdout, /LIVE LOCAL CLAUDE/);

    // F23: 11 receipts with explicit mtimes — newest must appear first, oldest omitted
    for (let i = 1; i <= 11; i++) {
      const d = path.join(work, `.git/collab/runs/run-${String(i).padStart(2, "0")}`);
      fs.mkdirSync(d, { recursive: true });
      const rf = path.join(d, "receipt.json");
      fs.writeFileSync(rf, JSON.stringify({ ts: `2026-12-26T00:${String(i).padStart(2, "0")}:00Z`, role: "review", model: "claude-opus-5-6", status: "ok", verdict: "approved", open_blocking: 0, session_cost_usd: 1, session_id: `sid-${i}` }));
      const t = 1_700_000_000 + i * 60;
      fs.utimesSync(rf, t, t);
    }
    r = spawnSync(SCRIPTS.reconcile, ["main"], {
      cwd: work,
      env: { ...process.env, PATH: `${binOffline}:${process.env.PATH}` },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    assert.ok(r.stdout.includes("sid-11"));
    assert.ok(!r.stdout.includes("sid-1\n"));
  });

  test("claude-run.sh refuses OUTDIR inside tracked worktree (F10, F31), allows .git/collab/runs/ in main checkout (F22), and never deletes cwd if mktemp fails (F29)", () => {
    const { work } = makeRepoWithOrigin("outdir");
    const prompt = path.join(TMP, "p.md");
    fs.writeFileSync(prompt, "hi\n");
    let r = spawnSync(SCRIPTS.claudeRun, ["review", "-C", work, "-p", prompt, "-o", path.join(work, "out")], {
      cwd: TMP,
      encoding: "utf8",
    });
    assert.equal(r.status, 64);
    assert.match(r.stderr, /must be outside -C CWD/);

    // F31: if CWD itself is under .git/collab/review-wt, OUTDIR inside CWD must still be refused
    const revWt = path.join(work, ".git/collab/review-wt");
    git(work, "worktree", "add", "-q", "--detach", revWt, "HEAD");
    r = spawnSync(SCRIPTS.claudeRun, ["review", "-C", revWt, "-p", prompt, "-o", path.join(revWt, "out")], {
      cwd: TMP,
      encoding: "utf8",
    });
    assert.equal(r.status, 64);

    // F29: failing mktemp must exit non-zero and NEVER delete the caller's cwd
    const keepCwd = path.join(TMP, "must-survive");
    fs.mkdirSync(keepCwd, { recursive: true });
    const sentinel = path.join(keepCwd, "precious.txt");
    fs.writeFileSync(sentinel, "keep me\n");
    const binFailMktemp = path.join(TMP, "bin-fail-mktemp");
    fs.mkdirSync(binFailMktemp, { recursive: true });
    fs.writeFileSync(path.join(binFailMktemp, "mktemp"), "#!/usr/bin/env bash\nexit 1\n", { mode: 0o755 });
    r = spawnSync(SCRIPTS.claudeRun, ["review", "-C", work, "-p", prompt, "-o", path.join(TMP, "out-fail")], {
      cwd: keepCwd,
      env: { ...process.env, PATH: `${binFailMktemp}:${process.env.PATH}` },
      encoding: "utf8",
    });
    assert.notEqual(r.status, 0);
    assert.ok(fs.existsSync(sentinel), "caller cwd file must survive mktemp failure!");

    // F22: OUTDIR under .git/collab/runs in a main checkout must pass the guard and run stubbed claude
    const binClaude = path.join(TMP, "bin-stub-claude");
    fs.mkdirSync(binClaude, { recursive: true });
    fs.writeFileSync(
      path.join(binClaude, "claude"),
      '#!/usr/bin/env bash\necho \'{"subtype":"success","is_error":false,"total_cost_usd":0.1,"modelUsage":{"claude-opus-5-6":{}},"structured_output":{"verdict":"approved","summary":"ok","findings":[],"checked_sound":[],"not_checked":[]}}\'\n',
      { mode: 0o755 },
    );
    const gitOut = path.join(work, ".git/collab/runs/main-checkout-ok");
    r = spawnSync(SCRIPTS.claudeRun, ["review", "-C", work, "-p", prompt, "-o", gitOut], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binClaude}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    const rec = JSON.parse(fs.readFileSync(path.join(gitOut, "receipt.json"), "utf8"));
    assert.equal(rec.status, "ok");
    assert.equal(rec.verdict, "approved");
  });

  test("sync-outcomes.sh joins detached review receipts by tree via slurpfile, checks first-ship SHA (F27), and feeds kpi.sh + retro.sh (F11, F12)", () => {
    const { work } = makeRepoWithOrigin("sync");
    const stateDir = path.join(TMP, "sync-state");
    const telDir = path.join(work, ".git/collab/telemetry");
    fs.mkdirSync(telDir, { recursive: true });
    fs.writeFileSync(
      path.join(telDir, "runs.jsonl"),
      `${JSON.stringify({ ts: "2026-12-26T00:00:00Z", plugin_version: "1.1.0", branch: "", tier: "T3-cross-file", role: "review", status: "ok", tree: "abc123", session_cost_usd: 2.5 })}\n`,
    );
    fs.writeFileSync(
      path.join(telDir, "ship_events.jsonl"),
      `${JSON.stringify({ ts: "2026-12-26T00:05:00Z", plugin_version: "1.1.0", branch: "feat/x", event: "SHIPPED", pr: 42, sha: "deadbeef", tree: "abc123" })}\n`,
    );
    const binGh = makeStubBin(
      "sync-gh",
      'echo \'[{"number":42,"headRefName":"feat/x","headRefOid":"deadbeef","mergedAt":"2026-12-26T00:10:00Z","commits":[{"oid":"c1"},{"oid":"deadbeef"}],"statusCheckRollup":[{"conclusion":"SUCCESS"}],"files":[{"path":"a.txt"}]}]\'',
    );
    const env = { ...process.env, PATH: `${binGh}:${process.env.PATH}`, AHOO_SWARM_STATE_DIR: stateDir };

    let r = spawnSync(SCRIPTS.syncOutcomes, ["main"], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /SYNCED 1 merged PR/);
    const synced = JSON.parse(fs.readFileSync(path.join(telDir, "synced_prs.jsonl"), "utf8").trim());
    assert.equal(synced.review_rounds, 1);
    assert.equal(synced.total_claude_usd, 2.5);
    assert.equal(synced.first_ship_sha_matched, true);
    assert.equal(synced.first_push_green_inferred, true);

    r = spawnSync(SCRIPTS.kpi, [], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /FORGE SYNCED PR TRUTH/);
    assert.match(r.stdout, /"synced_prs": 1/);

    r = spawnSync(SCRIPTS.retro, [], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /FORGE SYNCED PR TRUTH/);
  });

  test("v1.2.0: ship-gate.sh resolves truncated >100-file PRs via REST API pagination and enforces base-scoped main-broken.json", () => {
    const { work } = makeRepoWithOrigin("gate-v12");
    git(work, "checkout", "-qb", "feat/disjoint-ts");
    fs.writeFileSync(path.join(work, "app.py"), "def f(x):\n    return 1\n");
    git(work, "commit", "-qam", "edit app.py");
    const receiptPath = path.join(TMP, "receipt-v12.json");
    approve(work, receiptPath);

    // 1. Disjoint truncated PR -> stub requires exact --paginate and repos/Ahoo-Wang/Wow/pulls/99/files (R1-07)
    const binDisjoint = makeStubBin(
      "trunc-disjoint",
      `case "$1" in
        pr) echo '[{"number":99,"headRefName":"big-pr","changedFiles":3,"files":[{"path":"a.kt"}]}]' ;;
        repo) echo 'Ahoo-Wang/Wow' ;;
        api)
          [ "$2" = "--paginate" ] && [ "$3" = "repos/Ahoo-Wang/Wow/pulls/99/files" ] || exit 1
          printf '[{"filename":"a.kt"},{"filename":"b.kt"}]\\n[{"filename":"c.kt"}]\\n' ;;
      esac`,
    );
    let r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], {
      cwd: work,
      env: { ...process.env, PATH: `${binDisjoint}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stdout, /SHIP_GATE_OK/);

    // 2. Truncated PR overlapping on page 2 via previous_filename (rename) -> HOLD (exit 75)
    const binRenameOverlap = makeStubBin(
      "trunc-rename",
      `case "$1" in
        pr) echo '[{"number":99,"headRefName":"big-pr","changedFiles":3,"files":[{"path":"a.kt"}]}]' ;;
        repo) echo 'Ahoo-Wang/Wow' ;;
        api)
          [ "$2" = "--paginate" ] && [ "$3" = "repos/Ahoo-Wang/Wow/pulls/99/files" ] || exit 1
          printf '[{"filename":"a.kt"},{"filename":"b.kt"}]\\n[{"filename":"moved.py","previous_filename":"app.py"}]\\n' ;;
      esac`,
    );
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], {
      cwd: work,
      env: { ...process.env, PATH: `${binRenameOverlap}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 75, r.stdout + r.stderr);
    assert.match(r.stdout, /#99 OVERLAP: app\.py/);

    // 3. Truncated PR where REST returns fewer files than changedFiles (e.g. >3000 cap) -> fail-closed HOLD (exit 75)
    const binStillTrunc = makeStubBin(
      "trunc-cap",
      `case "$1" in
        pr) echo '[{"number":99,"headRefName":"mega-pr","changedFiles":5,"files":[{"path":"a.kt"}]}]' ;;
        repo) echo 'Ahoo-Wang/Wow' ;;
        api) printf '[{"filename":"a.kt"},{"filename":"b.kt"}]\\n' ;;
      esac`,
    );
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], {
      cwd: work,
      env: { ...process.env, PATH: `${binStillTrunc}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 75, r.stdout + r.stderr);
    assert.match(r.stdout, /#99 TRUNCATED_FILE_LIST/);

    // 4. Truncated PR where REST API fails -> fail-closed HOLD (exit 75)
    const binApiFail = makeStubBin(
      "trunc-fail",
      `case "$1" in
        pr) echo '[{"number":99,"headRefName":"big-pr","changedFiles":3,"files":[{"path":"a.kt"}]}]' ;;
        repo) echo 'Ahoo-Wang/Wow' ;;
        api) exit 1 ;;
      esac`,
    );
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], {
      cwd: work,
      env: { ...process.env, PATH: `${binApiFail}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 75, r.stdout + r.stderr);
    assert.match(r.stdout, /#99 TRUNCATED_FILE_LIST.*api_unavailable/);

    // 5. main-broken.json scoped by normalized .base (R1-04, R2-04): unrelated base passes with stderr note,
    // origin/main & refs/heads/main & main hold (exit 75), reconcile.sh displays it (R1-02)
    const mbPath = path.join(work, ".git/collab/main-broken.json");
    fs.mkdirSync(path.dirname(mbPath), { recursive: true });
    fs.writeFileSync(mbPath, JSON.stringify({ base: "release/1.0", sha: "deadbeef", symptom: "other base", owner: "p0" }));
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], {
      cwd: work,
      env: { ...process.env, PATH: `${binDisjoint}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stderr, /skipping hold for base 'main'/);

    for (const baseVariant of ["origin/main", "refs/heads/main", "main"]) {
      fs.writeFileSync(mbPath, JSON.stringify({ base: baseVariant, sha: "deadbeef", symptom: "runtime flake", owner: "p0" }));
      r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], {
        cwd: work,
        env: { ...process.env, PATH: `${binDisjoint}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
        encoding: "utf8",
      });
      assert.equal(r.status, 75, `base=${baseVariant}: ${r.stdout}${r.stderr}`);
      assert.match(r.stdout, /marked broken/);
    }

    const recOut = spawnSync(SCRIPTS.reconcile, ["main"], {
      cwd: work,
      env: { ...process.env, PATH: `${binDisjoint}:${process.env.PATH}` },
      encoding: "utf8",
    });
    assert.equal(recOut.status, 0, recOut.stderr);
    assert.match(recOut.stdout, /ACTIVE MAIN-BROKEN CIRCUIT BREAKER/);

    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], {
      cwd: work,
      env: {
        ...process.env,
        PATH: `${binDisjoint}:${process.env.PATH}`,
        AHOO_SWARM_NO_TELEMETRY: "1",
        AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX: "1",
      },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    fs.rmSync(mbPath);
  });

  test("v1.2.0: review-tree.sh handles relative REVIEW_WT, propagates author branch, and claude-run.sh locks 2-model stack (rejects Sonnet, defaults implement to Opus)", () => {
    const { work } = makeRepoWithOrigin("rev-branch");
    git(work, "checkout", "-qb", "feat/auto-branch");
    fs.writeFileSync(path.join(work, "app.py"), "def f(x):\n    return 2\n");
    git(work, "commit", "-qam", "change");

    // R1-09 + CI zero-identity: relative REVIEW_WT resolves cleanly even with no global git user.name/user.email
    const relParent = path.join(TMP, "rel-caller");
    fs.mkdirSync(relParent, { recursive: true });
    const noIdentEnv = { ...process.env, GIT_CONFIG_GLOBAL: "/dev/null", GIT_CONFIG_SYSTEM: "/dev/null" };
    let r = spawnSync(SCRIPTS.reviewTree, [work, "origin/main", "rev-rel-wt"], { cwd: relParent, env: noIdentEnv, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    const revWt = path.join(relParent, "rev-rel-wt");
    assert.equal(git(revWt, "status", "--porcelain"), "");

    const prompt = path.join(TMP, "p-branch.md");
    fs.writeFileSync(prompt, "review\n");
    const binClaude = path.join(TMP, "bin-stub-claude-branch");
    fs.mkdirSync(binClaude, { recursive: true });
    fs.writeFileSync(
      path.join(binClaude, "claude"),
      '#!/usr/bin/env bash\necho \'{"subtype":"success","is_error":false,"total_cost_usd":0.5,"modelUsage":{"claude-opus-5-6":{}},"structured_output":{"verdict":"approved","summary":"ok","findings":[],"checked_sound":[],"not_checked":[]}}\'\n',
      { mode: 0o755 },
    );

    // Strict 2-model allowlist (R2-03): reject sonnet alias, claude-sonnet-5-6, claude-fable-5-2, and claude-opus-4-8
    for (const badModel of ["claude-sonnet-5-6", "sonnet", "claude-fable-5-2", "claude-opus-4-8"]) {
      r = spawnSync(SCRIPTS.claudeRun, ["review", "-m", badModel, "-C", revWt, "-p", prompt, "-o", path.join(TMP, `out-bad-${badModel}`)], {
        cwd: TMP,
        env: { ...process.env, PATH: `${binClaude}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
        encoding: "utf8",
      });
      assert.equal(r.status, 64, `model=${badModel}`);
      assert.match(r.stderr, /not allowed/);
    }

    // implement defaults to claude-opus-5-6 xhigh
    const outImpl = path.join(TMP, "out-impl-opus");
    r = spawnSync(SCRIPTS.claudeRun, ["implement", "-C", work, "-p", prompt, "-o", outImpl], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binClaude}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    assert.equal(JSON.parse(fs.readFileSync(path.join(outImpl, "receipt.json"), "utf8")).model, "claude-opus-5-6");

    const outAuto = path.join(TMP, "out-auto-branch");
    r = spawnSync(SCRIPTS.claudeRun, ["review", "-C", revWt, "-p", prompt, "-o", outAuto], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binClaude}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    assert.equal(JSON.parse(fs.readFileSync(path.join(outAuto, "receipt.json"), "utf8")).branch, "feat/auto-branch");

    // Explicit -B overrides auto-propagated branch
    const outOvr = path.join(TMP, "out-ovr-branch");
    r = spawnSync(SCRIPTS.claudeRun, ["review", "-B", "feat/explicit", "-C", revWt, "-p", prompt, "-o", outOvr], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binClaude}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    assert.equal(JSON.parse(fs.readFileSync(path.join(outOvr, "receipt.json"), "utf8")).branch, "feat/explicit");

    // Detached author worktree clears stale collab-branch
    git(work, "checkout", "-q", "--detach", "HEAD");
    r = spawnSync(SCRIPTS.reviewTree, [work, "origin/main", revWt], { encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    const outDetached = path.join(TMP, "out-detached-branch");
    r = spawnSync(SCRIPTS.claudeRun, ["review", "-C", revWt, "-p", prompt, "-o", outDetached], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binClaude}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    assert.equal(JSON.parse(fs.readFileSync(path.join(outDetached, "receipt.json"), "utf8")).branch, "");
  });

  test("v1.2.0: kpi.sh, retro.sh, and sync-outcomes.sh deduplicate session costs, handle 0-cost timeouts (R1-01), support --sync/--refresh, and reject unknown flags", () => {
    const { work } = makeRepoWithOrigin("cost-dedup");
    const stateDir = path.join(TMP, "cost-state");
    const telDir = path.join(work, ".git/collab/telemetry");
    fs.mkdirSync(telDir, { recursive: true });
    // Include a timed-out 0-cost row in the middle of sid-1 (R1-01): 2.8 -> 0 (timeout) -> 4.3 -> 5.37
    // Running-max deltas for rereview must be [0, 1.5, 1.07] (sorted: 0, 1.07, 1.5 -> p50=1.07, p95=1.5), NOT [0, 4.3, 1.07]!
    const rows = [
      { ts: "2026-12-26T03:00:00Z", plugin_version: "1.2.0", branch: "feat/r", tier: "T3-cross-file", role: "review", model: "claude-opus-5-6", status: "ok", session_id: "sid-1", tree: "t1", session_cost_usd: 2.8, duration_ms: 200000, thinking_tokens: 10000, findings_total: 4, findings_confirmed: 4 },
      { ts: "2026-12-26T03:05:00Z", plugin_version: "1.2.0", branch: "feat/r", tier: "T3-cross-file", role: "rereview", model: "claude-opus-5-6", status: "timeout", session_id: "sid-1", tree: "t2", session_cost_usd: 0, duration_ms: 0, thinking_tokens: 0 },
      { ts: "2026-12-26T03:10:00Z", plugin_version: "1.2.0", branch: "feat/r", tier: "T3-cross-file", role: "rereview", model: "claude-opus-5-6", status: "ok", session_id: "sid-1", tree: "t2", session_cost_usd: 4.3, duration_ms: 100000, thinking_tokens: 5000, cache_read_tokens: 950, cache_creation_tokens: 50, input_tokens: 0, cache_hit_pct: 95.0, findings_total: 4, findings_confirmed: 4 },
      { ts: "2026-12-26T03:20:00Z", plugin_version: "1.2.0", branch: "feat/r", tier: "T3-cross-file", role: "rereview", model: "claude-opus-5-6", status: "ok", session_id: "sid-1", tree: "t3", session_cost_usd: 5.37, duration_ms: 80000, thinking_tokens: 4000, cache_read_tokens: 960, cache_creation_tokens: 40, input_tokens: 0, cache_hit_pct: 96.0, findings_total: 4, findings_confirmed: 4 },
      { ts: "2026-12-26T03:40:00Z", plugin_version: "1.2.0", branch: "feat/s", tier: "T2-localized", role: "review", model: "claude-opus-5-6", status: "ok", session_id: "sid-2", tree: "t5", session_cost_usd: 2.0, duration_ms: 180000, thinking_tokens: 9000, findings_total: 2, findings_confirmed: 2 },
    ];
    fs.writeFileSync(path.join(telDir, "runs.jsonl"), `${rows.map((x) => JSON.stringify(x)).join("\n")}\n`);
    fs.writeFileSync(
      path.join(telDir, "ship_events.jsonl"),
      `${JSON.stringify({ ts: "2026-12-26T03:35:00Z", plugin_version: "1.2.0", branch: "feat/r", event: "SHIPPED", pr: 77, sha: "abc", tree: "t3" })}\n`,
    );
    // Pre-seed repo & global synced_prs.jsonl with: (a) stale PR #77 (99.99), (b) older PR #10 not returned by gh (R2-01),
    // and (c) global PR #77 from a different org sharing the same directory name (R2-02)
    fs.mkdirSync(stateDir, { recursive: true });
    const olderRow = { ts: "2026-12-20T00:00:00Z", repo: "cost-dedup-work", repo_slug: "orgA/cost-dedup-work", pr: 10, branch: "feat/old", tier: "T2-localized", commits_count: 1, review_rounds: 1, ship_holds: 0, total_claude_usd: 1.25, first_push_green_inferred: true };
    const staleRow = { ts: "2026-12-26T03:36:00Z", repo: "cost-dedup-work", repo_slug: "orgA/cost-dedup-work", pr: 77, branch: "feat/r", tier: "T3-cross-file", commits_count: 1, review_rounds: 4, ship_holds: 0, total_claude_usd: 99.99, first_push_green_inferred: true };
    const otherOrgRow = { ts: "2026-12-25T00:00:00Z", repo: "cost-dedup-work", repo_slug: "orgB/cost-dedup-work", pr: 77, branch: "feat/other", tier: "T2-localized", commits_count: 1, review_rounds: 1, ship_holds: 0, total_claude_usd: 3.33, first_push_green_inferred: true };
    fs.writeFileSync(path.join(telDir, "synced_prs.jsonl"), `${JSON.stringify(olderRow)}\n${JSON.stringify(staleRow)}\n`);
    fs.writeFileSync(path.join(stateDir, "synced_prs.jsonl"), `${JSON.stringify(olderRow)}\n${JSON.stringify(staleRow)}\n${JSON.stringify(otherOrgRow)}\n`);

    const binGh = makeStubBin(
      "cost-gh",
      `case "$1" in
        repo) echo 'orgA/cost-dedup-work' ;;
        pr) echo '[{"number":77,"headRefName":"feat/r","headRefOid":"abc","mergedAt":"2026-12-26T03:36:00Z","commits":[{"oid":"abc"}],"statusCheckRollup":[{"conclusion":"SUCCESS"}],"files":[{"path":"a.txt"}]}]' ;;
      esac`,
    );
    const env = { ...process.env, PATH: `${binGh}:${process.env.PATH}`, AHOO_SWARM_STATE_DIR: stateDir };

    // R1-08: all three scripts must reject unknown flags with exit 64
    assert.equal(spawnSync(SCRIPTS.kpi, ["/bogus/dir"], { cwd: work, env, encoding: "utf8" }).status, 64);
    assert.equal(spawnSync(SCRIPTS.retro, ["--bogus"], { cwd: work, env, encoding: "utf8" }).status, 64);
    assert.equal(spawnSync(SCRIPTS.syncOutcomes, ["--global"], { cwd: work, env, encoding: "utf8" }).status, 64);
    assert.equal(spawnSync(SCRIPTS.syncOutcomes, ["main", "50", "extra"], { cwd: work, env, encoding: "utf8" }).status, 64);

    // R1-06 + R2-01 + R2-02: --refresh recomputes PR #77 (99.99 -> 5.37) while keeping older PR #10 and orgB's PR #77 intact
    let r = spawnSync(SCRIPTS.syncOutcomes, ["--refresh", "main"], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    const repoRows = fs.readFileSync(path.join(telDir, "synced_prs.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
    assert.equal(repoRows.length, 2);
    assert.equal(repoRows.find((x) => x.pr === 10).total_claude_usd, 1.25);
    assert.equal(repoRows.find((x) => x.pr === 77).total_claude_usd, 5.37);

    const globalRows = fs.readFileSync(path.join(stateDir, "synced_prs.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
    assert.equal(globalRows.length, 3);
    assert.equal(globalRows.find((x) => x.repo_slug === "orgB/cost-dedup-work").total_claude_usd, 3.33);
    assert.equal(globalRows.find((x) => x.repo_slug === "orgA/cost-dedup-work" && x.pr === 77).total_claude_usd, 5.37);

    // R2-02: malformed global ledger must fail closed and leave global synced_prs.jsonl untouched
    const corruptContent = `${JSON.stringify(otherOrgRow)}\n{broken json\n`;
    fs.writeFileSync(path.join(stateDir, "synced_prs.jsonl"), corruptContent);
    r = spawnSync(SCRIPTS.syncOutcomes, ["--refresh", "main"], { cwd: work, env, encoding: "utf8" });
    assert.notEqual(r.status, 0);
    assert.equal(fs.readFileSync(path.join(stateDir, "synced_prs.jsonl"), "utf8"), corruptContent);
    fs.writeFileSync(path.join(stateDir, "synced_prs.jsonl"), globalRows.map((x) => JSON.stringify(x)).join("\n") + "\n");

    // kpi.sh --sync reports deduplicated total_cost_usd (5.37 + 2.00 = 7.37) and synced truth (PR #10 + PR #77 = 6.62)
    r = spawnSync(SCRIPTS.kpi, ["--sync"], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /"unique_sessions": 2/);
    assert.match(r.stdout, /"total_cost_usd": 7\.37/);
    assert.match(r.stdout, /"synced_prs": 2/);
    assert.match(r.stdout, /"total_claude_usd": 6\.62/);
    assert.match(r.stdout, /"informational": \{\s*"rereview_cache_hit_pct": 95\.5\s*\}/);

    // retro.sh reports running-max delta_p50_usd=1.07, delta_p95_usd=1.5 (NOT 4.3!), session_p95_usd=5.37
    r = spawnSync(SCRIPTS.retro, ["--sync"], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /"delta_p50_usd": 1\.07/);
    assert.match(r.stdout, /"delta_p95_usd": 1\.5/);
    assert.match(r.stdout, /"session_p95_usd": 5\.37/);
    assert.doesNotMatch(r.stdout, /recommended_cap_usd|RECOMMENDED CAP/);
    assert.match(r.stdout, /"low_cache_hit_info": false/);
    assert.match(r.stdout, /PER-MODEL x ROLE BREAKDOWN/);
  });

  test("v1.3.0: ship.sh enforces ship-gate.sh internally (zero bypass) and handles GitHub + Gitea auto-merge/open_manual", () => {
    const { origin, work } = makeRepoWithOrigin("ship-v13");
    git(work, "checkout", "-qb", "feat/ship-test");
    fs.writeFileSync(path.join(work, "app.py"), "def f(x):\n    return 42\n");
    git(work, "commit", "-qam", "answer 42");
    const tree = git(work, "rev-parse", "HEAD^{tree}");
    const headSha = git(work, "rev-parse", "HEAD");
    const receipt = path.join(TMP, "ship-v13-receipt.json");
    const body = path.join(TMP, "ship-v13-body.md");
    fs.writeFileSync(body, "Clean PR summary.\n");

    // What the forges say of the PR that was just opened, which has to be this one before auto-merge goes on.
    const ghView = (number) => JSON.stringify({
      number, state: "OPEN", headRefName: "feat/ship-test", baseRefName: "main", headRefOid: headSha,
      isCrossRepository: false, autoMergeRequest: null, url: `https://github.com/org/repo/pull/${number}`,
    });
    const gtView = (number) => JSON.stringify({
      number, state: "open", merged: false, head: "feat/ship-test", base: "main", head_sha: headSha, head_repo: "org/repo",
      url: `https://gitea.example.com/org/repo/pulls/${number}`,
    });

    // 1. Unbound receipt -> ship.sh rejects (exit 1) and does NOT push branch to origin
    fs.writeFileSync(receipt, JSON.stringify({ role: "review", status: "ok", verdict: "approved", open_blocking: 0, tree: "wrong", patch_id: "wrong" }));
    const binGhProt = makeStubBin(
      "ship-gh-prot",
      `case "$1 $2" in
        "pr list") echo '[]' ;;
        "pr create") echo 'https://github.com/org/repo/pull/101' ;;
        "pr view") echo '${ghView(101)}' ;;
        "repo view") echo 'org/repo' ;;
        "api repos/org/repo/branches/main/protection/required_status_checks") echo '["ci"]' ;;
        "api --paginate") [ "$3" = "repos/org/repo/rules/branches/main" ] && echo '[]' ;;
        "pr merge")
          echo "$*" > "${TMP}/gh-merge-args.txt"
          echo "merged" ;;
        *) echo "unexpected gh: $*" >&2; exit 1 ;;
      esac`,
    );
    let r = spawnSync(SCRIPTS.ship, ["main", receipt, "feat: ship test", body], {
      cwd: work,
      env: { ...process.env, PATH: `${binGhProt}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 1);
    assert.equal(git(origin, "branch", "--list", "feat/ship-test"), "");

    // 1B (BR-01): failing gh pr list and non-JSON gh pr list must fail closed (exit 1) and NOT push
    approve(work, receipt);
    const binGhFailList = makeStubBin("ship-gh-faillist", 'echo "HTTP 401 Bad credentials" >&2; exit 1');
    r = spawnSync(SCRIPTS.ship, ["main", receipt, "feat: fail list", body], {
      cwd: work,
      env: { ...process.env, PATH: `${binGhFailList}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 1);
    assert.equal(git(origin, "branch", "--list", "feat/ship-test"), "");

    const binGhBadJson = makeStubBin("ship-gh-badjson", 'echo "not-json"');
    r = spawnSync(SCRIPTS.shipGate, ["main", receipt], {
      cwd: work,
      env: { ...process.env, PATH: `${binGhBadJson}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 1);

    // 2. Overlap HOLD -> ship.sh exits 75 and does NOT push
    const binGhHold = makeStubBin(
      "ship-gh-hold",
      'echo \'[{"number":55,"headRefName":"other","changedFiles":1,"files":[{"path":"app.py"}]}]\'',
    );
    r = spawnSync(SCRIPTS.ship, ["main", receipt, "feat: ship test", body], {
      cwd: work,
      env: { ...process.env, PATH: `${binGhHold}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 75);
    assert.equal(git(origin, "branch", "--list", "feat/ship-test"), "");

    // 3. GitHub protected branch -> pushes once, opens PR, enables SHA-pinned auto-merge
    r = spawnSync(SCRIPTS.ship, ["main", receipt, "feat: ship test", body], {
      cwd: work,
      env: { ...process.env, PATH: `${binGhProt}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stdout, /SHIPPED pr=#101 .* mode=auto_merge_pinned forge=github/);
    assert.match(fs.readFileSync(path.join(TMP, "gh-merge-args.txt"), "utf8"), new RegExp(`--match-head-commit ${headSha}`));

    // 4. GitHub unprotected branch -> leaves PR open (open_manual)
    const binGhUnprot = makeStubBin(
      "ship-gh-unprot",
      `case "$1 $2" in
        "pr list") echo '[]' ;;
        "pr create") echo 'https://github.com/org/repo/pull/102' ;;
        "repo view") echo 'org/repo' ;;
        "api repos/org/repo/branches/main/protection/required_status_checks") echo 'Branch not protected' >&2; exit 1 ;;
        "api --paginate") [ "$3" = "repos/org/repo/rules/branches/main" ] && echo '[]' ;;
        *) echo "unexpected gh: $*" >&2; exit 1 ;;
      esac`,
    );
    r = spawnSync(SCRIPTS.ship, ["main", receipt, "feat: ship test", body], {
      cwd: work,
      env: { ...process.env, PATH: `${binGhUnprot}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stdout, /SHIPPED pr=#102 .* mode=open_manual forge=github/);
    assert.match(r.stderr, /NOTE: base branch 'main' has no required status checks/);

    // 5. Gitea (`gt`) protected branch -> verifies --no-input, head_sha, then schedules --auto --yes (no --match-head-commit)
    const binGt = path.join(TMP, "bin-ship-gt");
    fs.mkdirSync(binGt, { recursive: true });
    fs.writeFileSync(
      path.join(binGt, "gt"),
      `#!/usr/bin/env bash
      [ "$1" = "--no-input" ] || { echo "missing --no-input: $*" >&2; exit 2; }
      shift
      case "$1 $2" in
        "pr list") echo '[]' ;;
        "pr create") echo '{"number":13,"url":"https://gitea.example.com/org/repo/pulls/13"}' ;;
        "repo view") echo 'org/repo' ;;
        "branch protection") echo '[{"rule":"main","status_check_required":true,"status_checks":["ci"]}]' ;;
        "pr view") case "$*" in *--jq*) echo '${headSha}' ;; *) echo '${gtView(13)}' ;; esac ;;
        "pr timeline") echo 'null' ;;
        "pr merge")
          echo "$*" > "${TMP}/gt-merge-args.txt"
          echo "scheduled" ;;
        *) echo "unexpected gt: $*" >&2; exit 1 ;;
      esac
      `,
      { mode: 0o755 },
    );
    r = spawnSync(SCRIPTS.ship, ["main", receipt, "feat: gitea ship", body], {
      cwd: work,
      env: { ...process.env, PATH: `${binGt}:${process.env.PATH}`, AHOO_SWARM_FORGE: "gitea", AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stdout, /SHIPPED pr=#13 .* mode=auto_merge_scheduled forge=gitea/);
    const gtMergeArgs = fs.readFileSync(path.join(TMP, "gt-merge-args.txt"), "utf8");
    assert.match(gtMergeArgs, /--squash --auto --yes/);
    assert.ok(!gtMergeArgs.includes("--match-head-commit"));

    // 6 (BR-02): refused auto-merge on both GitHub and Gitea must exit non-zero with mode=auto_merge_failed
    const binGhRefuseMerge = makeStubBin(
      "ship-gh-refuse-merge",
      `case "$1 $2" in
        "pr list") echo '[]' ;;
        "pr create") echo 'https://github.com/org/repo/pull/103' ;;
        "pr view") echo '${ghView(103)}' ;;
        "repo view") echo 'org/repo' ;;
        "api repos/org/repo/branches/main/protection/required_status_checks") echo '[]' ;;
        "api --paginate") [ "$3" = "repos/org/repo/rules/branches/main" ] && printf '["ci"]\\n["lint"]\\n' ;;
        "pr merge") echo "auto-merge disabled" >&2; exit 1 ;;
      esac`,
    );
    r = spawnSync(SCRIPTS.ship, ["main", receipt, "feat: refuse merge", body], {
      cwd: work,
      env: { ...process.env, PATH: `${binGhRefuseMerge}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /mode=auto_merge_failed/);

    const binGtRefuseMerge = path.join(TMP, "bin-ship-gt-refuse");
    fs.mkdirSync(binGtRefuseMerge, { recursive: true });
    fs.writeFileSync(
      path.join(binGtRefuseMerge, "gt"),
      `#!/usr/bin/env bash
      [ "$1" = "--no-input" ] || { echo "missing --no-input: $*" >&2; exit 2; }
      shift
      case "$1 $2" in
        "pr list") echo '[]' ;;
        "pr create") echo '{"number":14,"url":"https://gitea.example.com/org/repo/pulls/14"}' ;;
        "repo view") echo 'org/repo' ;;
        "branch protection") echo '[{"rule":"main","status_check_required":true,"status_checks":["ci"]}]' ;;
        "pr view") case "$*" in *--jq*) echo '${headSha}' ;; *) echo '${gtView(14)}' ;; esac ;;
        "pr timeline") echo 'null' ;;
        "pr merge") echo "forbidden" >&2; exit 1 ;;
      esac
      `,
      { mode: 0o755 },
    );
    r = spawnSync(SCRIPTS.ship, ["main", receipt, "feat: gt refuse", body], {
      cwd: work,
      env: { ...process.env, PATH: `${binGtRefuseMerge}:${process.env.PATH}`, AHOO_SWARM_FORGE: "gitea", AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /mode=auto_merge_failed/);
  });

  test("v1.3.0: slice.json path scoping (BR-03..06, BR-10, BR-11) enforced across ship-gate.sh and claude-run.sh", () => {
    const { work } = makeRepoWithOrigin("slice-v13");
    git(work, "checkout", "-qb", "feat/slice-scope");
    fs.mkdirSync(path.join(work, "src/core/internal"), { recursive: true });
    fs.mkdirSync(path.join(work, "app/[slug]"), { recursive: true });
    fs.mkdirSync(path.join(work, "svc/secrets"), { recursive: true });
    fs.writeFileSync(path.join(work, ".gitignore"), ".env\n");
    fs.writeFileSync(path.join(work, "src/core/a.kt"), "val a = 1\n");
    fs.writeFileSync(path.join(work, "src/core/internal/x.kt"), "val x = 1\n");
    fs.writeFileSync(path.join(work, "app/[slug]/page.tsx"), "export default 1\n");
    fs.writeFileSync(path.join(work, "svc/secrets/key.txt"), "k\n");
    git(work, "add", "-A");
    git(work, "commit", "-qm", "edit multiple paths");
    const receipt = path.join(TMP, "slice-receipt.json");
    approve(work, receipt);
    // A slice file without an id goes by its name. These two are to pass the gate, and lie outside of .git/collab/slices.
    seedImplement(work, "slice-ok");
    seedImplement(work, "slice-hyphen-bracket");

    const sliceOk = path.join(TMP, "slice-ok.json");
    fs.writeFileSync(sliceOk, JSON.stringify({ tier: "T2-localized", allowed_paths: [".gitignore", "src/core", "app/[slug]", "svc/secrets"], forbidden_paths: ["src/core/secret.kt"] }));

    // --local-only + --slice succeeds without needing gh AND works even when origin remote is removed (BR-10)
    const binNoGh = makeStubBin("slice-nogh", "exit 99");
    let r = spawnSync(SCRIPTS.shipGate, ["--local-only", "--slice", sliceOk, "main", receipt], {
      cwd: work,
      env: { ...process.env, PATH: `${binNoGh}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);

    // BR-03 + BR-19 + BR-20 + BR-21:
    // - literal bracket forbidden (including reversed range [post-id]), trailing-slash glob '**/secrets/',
    //   directory glob 'src/*/internal', leading/double/dot-slash normalized forbidden paths
    // - parent traversal '..' and bare '/' rejected (exit 64 -> REJECT)
    // - allowed_paths 'src/*' does NOT allow nested 'src/core/a.kt'
    for (const [label, forb] of [
      ["bracket", ["app/[slug]/page.tsx"]],
      ["bracket-glob", ["app/[slug]/**"]],
      ["trailing-slash", ["**/secrets/"]],
      ["dir-glob", ["src/*/internal"]],
      ["leading-slash", ["/src/core/a.kt"]],
      ["double-slash", ["src//core/a.kt"]],
      ["dot-slash", ["src/./core/a.kt"]],
    ]) {
      const sf = path.join(TMP, `slice-forb-${label}.json`);
      fs.writeFileSync(sf, JSON.stringify({ tier: "T2-localized", allowed_paths: ["**"], forbidden_paths: forb }));
      r = spawnSync(SCRIPTS.shipGate, ["--local-only", "--slice", sf, "main", receipt], {
        cwd: work,
        env: { ...process.env, PATH: `${binNoGh}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
        encoding: "utf8",
      });
      assert.equal(r.status, 1, `expected reject for ${label}: ${r.stdout}${r.stderr}`);
      assert.match(r.stderr, /FORBIDDEN_PATH/);
    }

    // BR-19 + BR-24: hyphenated bracket path 'app/[post-id]/page.tsx' does not crash regex compilation,
    // and allowed 'app/[slug]/**' accepts app/[slug]/page.tsx
    const sliceHyphenBracket = path.join(TMP, "slice-hyphen-bracket.json");
    fs.writeFileSync(sliceHyphenBracket, JSON.stringify({ tier: "T2-localized", allowed_paths: ["app/[post-id]/page.tsx", "app/[slug]/**", ".gitignore", "src/core", "svc/secrets"], forbidden_paths: ["app/[post-id]/secret.tsx"] }));
    r = spawnSync(SCRIPTS.shipGate, ["--local-only", "--slice", sliceHyphenBracket, "main", receipt], {
      cwd: work,
      env: { ...process.env, PATH: `${binNoGh}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);

    // BR-21: allowed_paths ['src/*'] must NOT widen to nested src/core/a.kt
    const sliceShallow = path.join(TMP, "slice-shallow.json");
    fs.writeFileSync(sliceShallow, JSON.stringify({ tier: "T2-localized", allowed_paths: ["src/*", ".gitignore", "app/[slug]", "svc/secrets"] }));
    r = spawnSync(SCRIPTS.shipGate, ["--local-only", "--slice", sliceShallow, "main", receipt], {
      cwd: work,
      env: { ...process.env, PATH: `${binNoGh}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /OUTSIDE_ALLOWED_PATHS: src\/core\/a\.kt/);

    // BR-04 + BR-20 + BR-26: empty, missing, misspelled allowed_paths, '/', '//', '/.', and '..' traversal must fail closed
    for (const [label, obj] of [
      ["empty", { allowed_paths: [] }],
      ["typo", { allowedPaths: ["src"] }],
      ["string", { allowed_paths: "" }],
      ["bare-slash", { allowed_paths: ["/"] }],
      ["double-root-slash", { allowed_paths: ["//"] }],
      ["slash-dot", { allowed_paths: ["/."] }],
      ["dotdot", { allowed_paths: ["src/../etc"] }],
    ]) {
      const sf = path.join(TMP, `slice-bad-${label}.json`);
      fs.writeFileSync(sf, JSON.stringify(obj));
      r = spawnSync(SCRIPTS.shipGate, ["--local-only", "--slice", sf, "main", receipt], {
        cwd: work,
        env: { ...process.env, PATH: `${binNoGh}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
        encoding: "utf8",
      });
      assert.equal(r.status, 1, `expected reject for ${label}`);
    }

    // BR-10: --local-only succeeds after removing origin remote
    git(work, "remote", "remove", "origin");
    r = spawnSync(SCRIPTS.shipGate, ["--local-only", "--slice", sliceOk, "main", receipt], {
      cwd: work,
      env: { ...process.env, PATH: `${binNoGh}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);

    // BR-11: malformed slice.json fails BEFORE launching claude (exit 64, stub never executed)
    const prompt = path.join(TMP, "p-slice.md");
    fs.writeFileSync(prompt, "implement\n");
    const marker = path.join(TMP, "claude-should-not-run.flag");
    const badSlice = path.join(TMP, "bad-slice.json");
    fs.writeFileSync(badSlice, "{bad");
    const binDetect = path.join(TMP, "bin-detect-run");
    fs.mkdirSync(binDetect, { recursive: true });
    fs.writeFileSync(path.join(binDetect, "claude"), `#!/usr/bin/env bash\ntouch "${marker}"\necho '{}'\n`, { mode: 0o755 });
    r = spawnSync(SCRIPTS.claudeRun, ["implement", "-l", badSlice, "-C", work, "-p", prompt, "-o", path.join(TMP, "out-bad-slice")], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binDetect}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 64);
    assert.ok(!fs.existsSync(marker), "claude must not run on invalid slice.json");

    // BR-06: non-git CWD with -l must exit 64
    const nonGitDir = path.join(TMP, "non-git-dir");
    fs.mkdirSync(nonGitDir, { recursive: true });
    r = spawnSync(SCRIPTS.claudeRun, ["implement", "-l", sliceOk, "-C", nonGitDir, "-p", prompt, "-o", path.join(TMP, "out-nongit")], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binDetect}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 64);

    // BR-05 + BR-06: agent wiping $TMPDIR/* cannot break runner baseline; agent editing gitignored forbidden .env
    // or editing a dirty file from a subdirectory -C <repo>/src/core is caught as scope_violation!
    const sliceEnv = path.join(TMP, "slice-env.json");
    fs.writeFileSync(sliceEnv, JSON.stringify({ tier: "T2-localized", allowed_paths: ["src/core"], forbidden_paths: [".env", "src/core/dirty.txt"] }));

    // (a) In-scope edit + rm -rf $TMPDIR/* -> status=ok (baseline lives in runner-private dir, BR-05)
    const binWipeTmp = path.join(TMP, "bin-wipe-tmp");
    fs.mkdirSync(binWipeTmp, { recursive: true });
    fs.writeFileSync(
      path.join(binWipeTmp, "claude"),
      `#!/usr/bin/env bash
      rm -rf "$TMPDIR"/* 2>/dev/null || true
      echo "ok" > src/core/new.kt
      echo '{"subtype":"success","is_error":false,"total_cost_usd":0.1,"modelUsage":{"claude-opus-5-6":{}}}'
      `,
      { mode: 0o755 },
    );
    const outTmpWipe = path.join(TMP, "out-tmp-wipe");
    r = spawnSync(SCRIPTS.claudeRun, ["implement", "-l", sliceEnv, "-C", work, "-p", prompt, "-o", outTmpWipe], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binWipeTmp}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    fs.rmSync(path.join(work, "src/core/new.kt"));

    // (b) Gitignored forbidden .env rewrite -> scope_violation (BR-06)
    fs.writeFileSync(path.join(work, ".env"), "OLD=1\n");
    const binEditEnv = path.join(TMP, "bin-edit-env");
    fs.mkdirSync(binEditEnv, { recursive: true });
    fs.writeFileSync(
      path.join(binEditEnv, "claude"),
      `#!/usr/bin/env bash
      echo "NEW=2" > .env
      echo '{"subtype":"success","is_error":false,"total_cost_usd":0.1,"modelUsage":{"claude-opus-5-6":{}}}'
      `,
      { mode: 0o755 },
    );
    const outEnv = path.join(TMP, "out-env-violation");
    r = spawnSync(SCRIPTS.claudeRun, ["implement", "-l", sliceEnv, "-C", work, "-p", prompt, "-o", outEnv], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binEditEnv}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.notEqual(r.status, 0);
    assert.equal(JSON.parse(fs.readFileSync(path.join(outEnv, "receipt.json"), "utf8")).status, "scope_violation");
    assert.match(r.stderr, /FORBIDDEN_PATH: \.env/);
    fs.rmSync(path.join(work, ".env"));

    // (b2) BR-06: forbidden file inside a gitignored directory ('secrets/' in .gitignore) must also trigger scope_violation
    fs.appendFileSync(path.join(work, ".gitignore"), "secrets/\n");
    fs.mkdirSync(path.join(work, "secrets"), { recursive: true });
    fs.writeFileSync(path.join(work, "secrets/prod.env"), "A=1\n");
    const sliceIgnoredDir = path.join(TMP, "slice-ignored-dir.json");
    fs.writeFileSync(sliceIgnoredDir, JSON.stringify({ tier: "T2-localized", allowed_paths: ["src/core"], forbidden_paths: ["**/*.env"] }));
    const binEditIgnoredDir = path.join(TMP, "bin-edit-ignored-dir");
    fs.mkdirSync(binEditIgnoredDir, { recursive: true });
    fs.writeFileSync(
      path.join(binEditIgnoredDir, "claude"),
      `#!/usr/bin/env bash
      echo "A=2" > secrets/prod.env
      echo '{"subtype":"success","is_error":false,"total_cost_usd":0.1,"modelUsage":{"claude-opus-5-6":{}}}'
      `,
      { mode: 0o755 },
    );
    const outIgnDir = path.join(TMP, "out-igndir-violation");
    r = spawnSync(SCRIPTS.claudeRun, ["implement", "-l", sliceIgnoredDir, "-C", work, "-p", prompt, "-o", outIgnDir], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binEditIgnoredDir}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.notEqual(r.status, 0);
    assert.equal(JSON.parse(fs.readFileSync(path.join(outIgnDir, "receipt.json"), "utf8")).status, "scope_violation");
    assert.match(r.stderr, /FORBIDDEN_PATH: secrets\/prod\.env/);
    fs.rmSync(path.join(work, "secrets"), { recursive: true, force: true });
    git(work, "checkout", "--", ".gitignore");

    // (c) Subdirectory -C <repo>/src/core editing already-dirty forbidden src/core/dirty.txt -> scope_violation (BR-06)
    fs.writeFileSync(path.join(work, "src/core/dirty.txt"), "before\n");
    const binSubDirty = path.join(TMP, "bin-sub-dirty");
    fs.mkdirSync(binSubDirty, { recursive: true });
    fs.writeFileSync(
      path.join(binSubDirty, "claude"),
      `#!/usr/bin/env bash
      echo "after" > dirty.txt
      echo '{"subtype":"success","is_error":false,"total_cost_usd":0.1,"modelUsage":{"claude-opus-5-6":{}}}'
      `,
      { mode: 0o755 },
    );
    const outSub = path.join(TMP, "out-sub-violation");
    r = spawnSync(SCRIPTS.claudeRun, ["implement", "-l", sliceEnv, "-C", path.join(work, "src/core"), "-p", prompt, "-o", outSub], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binSubDirty}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.notEqual(r.status, 0);
    assert.equal(JSON.parse(fs.readFileSync(path.join(outSub, "receipt.json"), "utf8")).status, "scope_violation");
    assert.match(r.stderr, /FORBIDDEN_PATH: src\/core\/dirty\.txt/);
    fs.rmSync(path.join(work, "src/core/dirty.txt"));
  });

  test("v1.3.0: unified patch_id survives rebase on multi-commit branch (-M), python3 timeout fallback works, and resume_gap_sec separates >1h TTL expiry", () => {
    const { work } = makeRepoWithOrigin("patchid-v13");
    git(work, "checkout", "-qb", "feat/multi");
    fs.writeFileSync(path.join(work, "app.py"), "def f(x):\n    return 10\n");
    git(work, "commit", "-qam", "c1");
    fs.writeFileSync(path.join(work, "extra.txt"), "second commit\n");
    git(work, "add", "extra.txt");
    git(work, "commit", "-qm", "c2");

    const prompt = path.join(TMP, "p-multi.md");
    fs.writeFileSync(prompt, "review\n");
    const binClaude = path.join(TMP, "bin-claude-v13");
    fs.mkdirSync(binClaude, { recursive: true });
    fs.writeFileSync(
      path.join(binClaude, "claude"),
      '#!/usr/bin/env bash\necho \'{"subtype":"success","is_error":false,"total_cost_usd":1.0,"usage":{"input_tokens":10,"cache_read_input_tokens":90,"cache_creation_input_tokens":0},"modelUsage":{"claude-opus-5-6":{}},"structured_output":{"verdict":"approved","summary":"ok","findings":[],"checked_sound":[],"reviewed_files":["app.py","extra.txt"],"not_checked":[]}}\'\n',
      { mode: 0o755 },
    );
    seedImplement(work, "s-multi");
    fs.mkdirSync(path.join(work, ".git/collab/slices"), { recursive: true });
    fs.writeFileSync(
      path.join(work, ".git/collab/slices/s-multi.json"),
      JSON.stringify({ slice_id: "s-multi", tier: "T2-localized", branch: "feat/multi", allowed_paths: ["**"] }),
    );
    const stateDir = path.join(TMP, "gap-state");
    const outR1 = path.join(TMP, "out-multi-r1");
    let r = spawnSync(SCRIPTS.claudeRun, ["review", "-M", "origin/main", "-s", FINDINGS_SCHEMA, "-C", work, "-p", prompt, "-o", outR1], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binClaude}:${process.env.PATH}`, AHOO_SWARM_STATE_DIR: stateDir },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    const r1Receipt = path.join(outR1, "receipt.json");
    const sid = fs.readFileSync(path.join(outR1, "session_id"), "utf8").trim();
    recordCritic(work, "origin/main", outR1);

    // Pure rebase onto moved origin/main changes HEAD^{tree}, yet ship-gate.sh accepts receipt and critic via unified patch_id!
    git(work, "checkout", "-q", "main");
    fs.writeFileSync(path.join(work, "unrelated.txt"), "main moved\n");
    git(work, "add", "unrelated.txt");
    git(work, "commit", "-qm", "move main");
    git(work, "push", "-q", "origin", "main");
    git(work, "checkout", "-q", "feat/multi");
    git(work, "rebase", "-q", "origin/main");

    r = spawnSync(SCRIPTS.shipGate, ["--local-only", "main", r1Receipt], {
      cwd: work,
      env: { ...process.env, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);

    // Resume records integer resume_gap_sec; retro.sh separates expired (>3600s) TTL from low_cache_hit_info
    const outR2 = path.join(TMP, "out-multi-r2");
    r = spawnSync(SCRIPTS.claudeRun, ["rereview", "-r", sid, "-M", "origin/main", "-s", FINDINGS_SCHEMA, "-C", work, "-p", prompt, "-o", outR2], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binClaude}:${process.env.PATH}`, AHOO_SWARM_STATE_DIR: stateDir },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    const r2Rec = JSON.parse(fs.readFileSync(path.join(outR2, "receipt.json"), "utf8"));
    assert.equal(typeof r2Rec.resume_gap_sec, "number");
    assert.ok(r2Rec.resume_gap_sec >= 0 && r2Rec.resume_gap_sec < 60);

    // Append an expired-TTL (>3600s) low-cache rereview row -> must NOT flip low_cache_hit_info to true
    fs.appendFileSync(
      path.join(stateDir, "runs.jsonl"),
      `${JSON.stringify({ ts: "2026-12-26T06:00:00Z", role: "rereview", status: "ok", session_id: sid, resume_gap_sec: 4000, cache_hit_pct: 10.0, session_cost_usd: 2.0 })}\n`,
    );
    r = spawnSync(SCRIPTS.retro, ["--global"], { cwd: work, env: { ...process.env, AHOO_SWARM_STATE_DIR: stateDir }, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /"rereview_expired_ttl_runs": 1/);
    assert.match(r.stdout, /"low_cache_hit_info": false/);
    assert.doesNotMatch(r.stdout, /low_cache_hit_alert/);

    // Python3 timeout fallback when neither timeout nor gtimeout is on PATH:
    // (a) stdin prompt is forwarded verbatim to claude on success, and (b) slow claude exits status=timeout
    const binNoTimeout = path.join(TMP, "bin-no-timeout");
    fs.mkdirSync(binNoTimeout, { recursive: true });
    for (const tool of ["bash", "git", "jq", "shasum", "uuidgen", "python3", "mktemp", "tr", "awk", "date", "basename", "dirname", "mkdir", "rm", "cat", "sleep"]) {
      const p = execFileSync("bash", ["-c", `command -v ${tool}`], { encoding: "utf8" }).trim();
      fs.symlinkSync(p, path.join(binNoTimeout, tool));
    }
    const stdinCapture = path.join(TMP, "py-timeout-stdin.txt");
    fs.writeFileSync(
      path.join(binNoTimeout, "claude"),
      `#!/usr/bin/env bash
      if [ "\${1:-}" = "--version" ]; then
        echo "2.1.358 (Claude Code)"
        exit 0
      fi
      cat > "${stdinCapture}"
      echo '{"subtype":"success","is_error":false,"total_cost_usd":0.1,"modelUsage":{"claude-opus-5-6":{}},"structured_output":{"verdict":"approved","summary":"ok","findings":[],"checked_sound":[],"not_checked":[]}}'
      `,
      { mode: 0o755 },
    );
    const outPyOk = path.join(TMP, "out-py-ok");
    r = spawnSync(SCRIPTS.claudeRun, ["review", "-t", "10s", "-C", work, "-p", prompt, "-o", outPyOk], {
      cwd: TMP,
      env: { ...process.env, PATH: binNoTimeout, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    assert.equal(fs.readFileSync(stdinCapture, "utf8"), "review\n");

    fs.writeFileSync(path.join(binNoTimeout, "claude"), "#!/usr/bin/env bash\nsleep 10\n", { mode: 0o755 });
    const outTo = path.join(TMP, "out-py-timeout");
    r = spawnSync(SCRIPTS.claudeRun, ["review", "-t", "1s", "-C", work, "-p", prompt, "-o", outTo], {
      cwd: TMP,
      env: { ...process.env, PATH: binNoTimeout, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.notEqual(r.status, 0);
    assert.equal(JSON.parse(fs.readFileSync(path.join(outTo, "receipt.json"), "utf8")).status, "timeout");

    // BR-07: terminating the Python3 watchdog via SIGTERM must also kill its child process group
    const childPidFile = path.join(TMP, "watchdog-child.pid");
    fs.writeFileSync(
      path.join(binNoTimeout, "claude"),
      `#!/usr/bin/env bash\necho $$ > "${childPidFile}"\nexec sleep 60\n`,
      { mode: 0o755 },
    );
    const outTerm = path.join(TMP, "out-py-sigterm");
    execFileSync(
      "python3",
      [
        "-c",
        `
import os, signal, subprocess, sys, time
runner, work, prompt, out_dir, bin_dir, pid_file = sys.argv[1:7]
env = os.environ.copy()
env["PATH"] = bin_dir
env["AHOO_SWARM_NO_TELEMETRY"] = "1"
p = subprocess.Popen([runner, "review", "-t", "60s", "-C", work, "-p", prompt, "-o", out_dir], env=env, start_new_session=True)
deadline = time.time() + 30
while not os.path.exists(pid_file) and time.time() < deadline:
    time.sleep(0.05)
assert os.path.exists(pid_file), "child did not start"
child_pid = int(open(pid_file).read().strip())
os.killpg(p.pid, signal.SIGTERM)
p.wait(timeout=10)
time.sleep(0.3)
try:
    os.kill(child_pid, 0)
    sys.stderr.write(f"ERROR: child {child_pid} still alive after watchdog SIGTERM\\n")
    os.kill(child_pid, signal.SIGKILL)
    sys.exit(1)
except ProcessLookupError:
    pass
`,
        SCRIPTS.claudeRun,
        work,
        prompt,
        outTerm,
        binNoTimeout,
        childPidFile,
      ],
      { encoding: "utf8" },
    );
  });

  test("v1.3.0: Gitea (gt) forge adapter works in ship-gate.sh, reconcile.sh, and sync-outcomes.sh", () => {
    const { work } = makeRepoWithOrigin("gitea-v13");
    git(work, "checkout", "-qb", "feat/gt-work");
    fs.writeFileSync(path.join(work, "app.py"), "def f(x):\n    return 7\n");
    git(work, "commit", "-qam", "gitea edit");
    const tree = git(work, "rev-parse", "HEAD^{tree}");
    const headSha = git(work, "rev-parse", "HEAD");
    const receipt = path.join(TMP, "gt-receipt.json");
    approve(work, receipt);

    const binGt = path.join(TMP, "bin-gt-forge");
    fs.mkdirSync(binGt, { recursive: true });
    fs.writeFileSync(
      path.join(binGt, "gt"),
      `#!/usr/bin/env bash
      [ "$1" = "--no-input" ] || { echo "missing --no-input: $*" >&2; exit 2; }
      shift
      case "$1 $2" in
        "repo view") echo 'org/gitea-repo' ;;
        "pr list")
          if echo "$*" | grep -q "merged"; then
            echo '[{"number":9,"head":"feat/gt-work","head_sha":"${headSha}","merged_at":"2026-12-26T05:00:00Z"}]'
          else
            echo '[{"number":8,"head":"other-br","mergeable":true,"draft":false}]'
          fi ;;
        "api --paginate")
          echo '[{"filename":"moved.py","previous_filename":"app.py"}]' ;;
        *) echo "unexpected gt: $*" >&2; exit 1 ;;
      esac
      `,
      { mode: 0o755 },
    );
    const stateDir = path.join(TMP, "gt-state");
    const envGt = { ...process.env, PATH: `${binGt}:${process.env.PATH}`, AHOO_SWARM_FORGE: "gitea", AHOO_SWARM_STATE_DIR: stateDir };

    // ship-gate.sh catches rename overlap via gt api --paginate
    let r = spawnSync(SCRIPTS.shipGate, ["main", receipt], { cwd: work, env: { ...envGt, AHOO_SWARM_NO_TELEMETRY: "1" }, encoding: "utf8" });
    assert.equal(r.status, 75, r.stdout + r.stderr);
    assert.match(r.stdout, /#8 OVERLAP: app\.py/);

    // reconcile.sh lists open Gitea PRs
    r = spawnSync(SCRIPTS.reconcile, ["main"], { cwd: work, env: envGt, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /#8\tother-br\tmergeable=true\tdraft=false/);

    // sync-outcomes.sh syncs merged Gitea PRs (null commits_count & null first_push_green_inferred -> unknown, BR-08)
    const telDir = path.join(work, ".git/collab/telemetry");
    fs.mkdirSync(telDir, { recursive: true });
    fs.writeFileSync(
      path.join(telDir, "ship_events.jsonl"),
      `${JSON.stringify({ ts: "2026-12-26T04:55:00Z", plugin_version: "1.3.0", branch: "feat/gt-work", event: "SHIPPED", pr: 9, sha: headSha, tree })}\n`,
    );
    // Pre-seed a GitHub row with the same PR #9 to verify Gitea --refresh does NOT delete GitHub rows (BR-15)
    fs.mkdirSync(stateDir, { recursive: true });
    const ghSamePr = { ts: "2026-12-26T04:00:00Z", repo: "gitea-v13-work", repo_slug: "org/gitea-repo", forge: "github", pr: 9, branch: "feat/gh-9", tier: "T2-localized", commits_count: 1, review_rounds: 1, ship_holds: 0, total_claude_usd: 2.2, first_push_green_inferred: true };
    fs.writeFileSync(path.join(telDir, "synced_prs.jsonl"), `${JSON.stringify(ghSamePr)}\n`);
    fs.writeFileSync(path.join(stateDir, "synced_prs.jsonl"), `${JSON.stringify(ghSamePr)}\n`);

    r = spawnSync(SCRIPTS.syncOutcomes, ["--refresh", "main"], { cwd: work, env: envGt, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /SYNCED 1 merged PR/);
    const syncedRows = fs.readFileSync(path.join(telDir, "synced_prs.jsonl"), "utf8").trim().split("\n").map((l) => JSON.parse(l));
    assert.equal(syncedRows.length, 2);
    const gtRow = syncedRows.find((x) => x.forge === "gitea");
    assert.equal(gtRow.commits_count, null);
    assert.equal(gtRow.ci_failed_checks, null);
    assert.equal(gtRow.first_push_green_inferred, null);

    r = spawnSync(SCRIPTS.kpi, [], { cwd: work, env: envGt, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /"unknown_first_push_prs": 1/);
    assert.match(r.stdout, /"first_push_green_inferred_pct": 100/);

    // BR-09: forge_detect resolves SSH alias to github, parses userless SCP gitea host, and fails closed on ambiguous host
    const forgeScript = path.join(PLUGIN, "skills/pr-delivery/scripts/forge.sh");
    const binForgeDetect = path.join(TMP, "bin-forge-detect");
    fs.mkdirSync(binForgeDetect, { recursive: true });
    fs.writeFileSync(
      path.join(binForgeDetect, "ssh"),
      `#!/usr/bin/env bash
      if [ "$2" = "github.com-work" ]; then echo "hostname github.com"; else echo "hostname $2"; fi
      `,
      { mode: 0o755 },
    );
    fs.writeFileSync(
      path.join(binForgeDetect, "gt"),
      `#!/usr/bin/env bash
      [ "$1" = "--no-input" ] || { echo "missing --no-input: $*" >&2; exit 2; }
      shift
      if [ "$1" = "auth" ] && [ "$2" = "status" ]; then echo '[{"host":"gitea.internal.local"}]'; fi
      `,
      { mode: 0o755 },
    );
    fs.writeFileSync(path.join(binForgeDetect, "gh"), "#!/usr/bin/env bash\nexit 1\n", { mode: 0o755 });
    const detectEnv = { ...process.env, PATH: `${binForgeDetect}:${process.env.PATH}` };
    delete detectEnv.AHOO_SWARM_FORGE;

    git(work, "remote", "set-url", "origin", "git@github.com-work:o/r.git");
    r = spawnSync("bash", ["-c", `. "${forgeScript}" && forge_detect`], { cwd: work, env: detectEnv, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.equal(r.stdout.trim(), "github");

    git(work, "remote", "set-url", "origin", "gitea.internal.local:o/r.git");
    r = spawnSync("bash", ["-c", `. "${forgeScript}" && forge_detect`], { cwd: work, env: detectEnv, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.equal(r.stdout.trim(), "gitea");

    git(work, "remote", "set-url", "origin", "unknown.forge.invalid:o/r.git");
    r = spawnSync("bash", ["-c", `. "${forgeScript}" && forge_detect`], { cwd: work, env: detectEnv, encoding: "utf8" });
    assert.equal(r.status, 64);
    assert.match(r.stderr, /AHOO_SWARM_FORGE/);
  });

  test("v1.3.1: forge.sh resolves GT_BIN outside PATH and handles Gitea null API lists; claude-run.sh checks slice on failed runs; slice-check.py catches unborn-repo commits and avoids [[...]] FutureWarning", () => {
    const { work } = makeRepoWithOrigin("v131");
    git(work, "checkout", "-qb", "feat/v131");
    fs.writeFileSync(path.join(work, "app.py"), "def f(x):\n    return 99\n");
    git(work, "commit", "-qam", "v131 edit");
    const receipt = path.join(TMP, "v131-receipt.json");
    approve(work, receipt);

    // 1. GT_BIN fallback to $HOME/.local/bin/gt when gt is NOT on PATH (non-login subshell) + AHOO_SWARM_GT_BIN override
    const fakeHome = path.join(TMP, "v131-home");
    const localBin = path.join(fakeHome, ".local/bin");
    fs.mkdirSync(localBin, { recursive: true });
    fs.writeFileSync(
      path.join(localBin, "gt"),
      `#!/usr/bin/env bash
      [ "$1" = "--no-input" ] || { echo "missing --no-input: $*" >&2; exit 2; }
      shift
      case "$1 $2" in
        "auth status") echo '[{"host":"gitea.nonlogin.local"}]' ;;
        "repo view") echo 'org/nonlogin-repo' ;;
        "pr list")
          if echo "$*" | grep -q "merged"; then
            echo 'null'
          else
            echo '[{"number":21,"head":"empty-pr","mergeable":true,"draft":false}]'
          fi ;;
        "api --paginate") echo 'null' ;;
        "branch protection") echo 'null' ;;
        *) echo "unexpected gt: $*" >&2; exit 1 ;;
      esac
      `,
      { mode: 0o755 },
    );
    const minPathBin = path.join(TMP, "v131-min-path");
    fs.mkdirSync(minPathBin, { recursive: true });
    for (const tool of ["bash", "git", "jq", "awk", "tr", "sed", "grep", "python3", "mktemp", "rm", "cat", "date", "basename", "dirname", "mkdir", "ps", "head", "ls", "wc"]) {
      const p = spawnSync("bash", ["-c", `command -v ${tool}`], { encoding: "utf8" }).stdout.trim();
      if (p) fs.symlinkSync(p, path.join(minPathBin, tool));
    }
    fs.writeFileSync(
      path.join(minPathBin, "ssh"),
      '#!/usr/bin/env bash\nif [ "$1" = "-G" ]; then echo "hostname $2"; exit 0; fi\nexit 1\n',
      { mode: 0o755 },
    );
    git(work, "remote", "set-url", "origin", "git@gitea.nonlogin.local:org/nonlogin-repo.git");
    const forgeScript = path.join(PLUGIN, "skills/pr-delivery/scripts/forge.sh");
    const nonLoginEnv = { ...process.env, HOME: fakeHome, PATH: minPathBin, AHOO_SWARM_NO_TELEMETRY: "1" };
    delete nonLoginEnv.AHOO_SWARM_FORGE;
    delete nonLoginEnv.AHOO_SWARM_GT_BIN;

    // forge_detect finds $HOME/.local/bin/gt even when PATH lacks ~/.local/bin
    let r = spawnSync("bash", ["-c", `. "${forgeScript}" && forge_detect && forge_cli gitea`], {
      cwd: work,
      env: nonLoginEnv,
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    const [detectedForge, detectedBin] = r.stdout.trim().split("\n");
    assert.equal(detectedForge, "gitea");
    assert.equal(detectedBin, path.join(localBin, "gt"));

    // Gitea null response on /pulls/<n>/files passes cleanly (not HOLD invalid_api_response),
    // null branch protection returns determined 0 1, and reconcile.sh uses resolved $HOME/.local/bin/gt
    r = spawnSync(
      "bash",
      ["-c", `. "${forgeScript}" && forge_open_pr_overlaps gitea main feat/v131 '["app.py"]' && echo "OVERLAPS_OK" && forge_check_required_checks gitea main org/nonlogin-repo && forge_list_merged_prs_json gitea main 10`],
      { cwd: work, env: nonLoginEnv, encoding: "utf8" },
    );
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stdout, /OVERLAPS_OK\n0 1\n\[\]/);

    r = spawnSync(SCRIPTS.reconcile, ["main"], { cwd: work, env: nonLoginEnv, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /#21\tempty-pr\tmergeable=true\tdraft=false/);

    // Gitea error object on /pulls/<n>/files must still fail closed (HOLD FILE_LIST_UNAVAILABLE)
    const errGt = path.join(TMP, "v131-err-gt");
    fs.writeFileSync(
      errGt,
      `#!/usr/bin/env bash
      [ "$1" = "--no-input" ] || exit 2
      shift
      case "$1 $2" in
        "repo view") echo 'org/nonlogin-repo' ;;
        "pr list") echo '[{"number":22,"head":"bad-pr"}]' ;;
        "api --paginate") echo '{"message":"Internal Server Error"}' ;;
      esac
      `,
      { mode: 0o755 },
    );
    r = spawnSync(
      "bash",
      ["-c", `. "${forgeScript}" && forge_open_pr_overlaps gitea main feat/v131 '["app.py"]'`],
      { cwd: work, env: { ...nonLoginEnv, AHOO_SWARM_GT_BIN: errGt }, encoding: "utf8" },
    );
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /#22 FILE_LIST_UNAVAILABLE \(invalid_api_response/);

    // 2. claude-run.sh runs slice-check.py even when Claude fails (api_error / budget cap),
    // preserving primary status while setting scope_violated=true, scope_check="violation", emitting SCOPE_VIOLATION,
    // and retro.sh flags scope_violation_alert=true for failed-run violations (R1-04, R1-05)
    const sliceFile = path.join(TMP, "v131-slice.json");
    fs.writeFileSync(sliceFile, JSON.stringify({ tier: "T2-localized", allowed_paths: ["src/**"], forbidden_paths: ["forbidden.txt"] }));
    const prompt = path.join(TMP, "v131-prompt.md");
    fs.writeFileSync(prompt, "implement\n");
    const binApiErrDirty = path.join(TMP, "bin-v131-apierr");
    fs.mkdirSync(binApiErrDirty, { recursive: true });
    fs.writeFileSync(
      path.join(binApiErrDirty, "claude"),
      `#!/usr/bin/env bash
      echo "secret-edit" > forbidden.txt
      echo '{"subtype":"error_max_budget_usd","is_error":true,"total_cost_usd":25.0,"modelUsage":{"claude-opus-5-6":{}}}'
      `,
      { mode: 0o755 },
    );
    const outErrDirty = path.join(TMP, "out-v131-err-dirty");
    const v131State = path.join(TMP, "v131-state");
    r = spawnSync(SCRIPTS.claudeRun, ["implement", "-l", sliceFile, "-C", work, "-p", prompt, "-o", outErrDirty], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binApiErrDirty}:${process.env.PATH}`, AHOO_SWARM_STATE_DIR: v131State },
      encoding: "utf8",
    });
    assert.notEqual(r.status, 0);
    assert.match(r.stderr, /SCOPE_VIOLATION:\nFORBIDDEN_PATH: forbidden\.txt/);
    const errRec = JSON.parse(fs.readFileSync(path.join(outErrDirty, "receipt.json"), "utf8"));
    assert.equal(errRec.status, "error_max_budget_usd");
    assert.equal(errRec.scope_violated, true);
    assert.equal(errRec.scope_check, "violation");
    fs.rmSync(path.join(work, "forbidden.txt"));

    r = spawnSync(SCRIPTS.retro, ["--global"], { cwd: work, env: { ...process.env, AHOO_SWARM_STATE_DIR: v131State }, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /"scope_violation_alert": true/);

    // 3. Unborn git repository (no initial commit):
    // (a) R1-03: uncommitted in-scope edit succeeds and writes receipt.json (status=ok, scope_violated=false, scope_check="ok")
    const unbornUncommitted = path.join(TMP, "v131-unborn-uncommitted");
    fs.mkdirSync(path.join(unbornUncommitted, "src"), { recursive: true });
    git(unbornUncommitted, "init", "-q", "-b", "main");
    const binUnbornOk = path.join(TMP, "bin-v131-unborn-ok");
    fs.mkdirSync(binUnbornOk, { recursive: true });
    fs.writeFileSync(
      path.join(binUnbornOk, "claude"),
      `#!/usr/bin/env bash
      echo "ok" > src/a.kt
      echo '{"subtype":"success","is_error":false,"total_cost_usd":0.1,"modelUsage":{"claude-opus-5-6":{}}}'
      `,
      { mode: 0o755 },
    );
    const outUnbornOk = path.join(TMP, "out-v131-unborn-ok");
    r = spawnSync(SCRIPTS.claudeRun, ["implement", "-l", sliceFile, "-C", unbornUncommitted, "-p", prompt, "-o", outUnbornOk], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binUnbornOk}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    const unbornOkRec = JSON.parse(fs.readFileSync(path.join(outUnbornOk, "receipt.json"), "utf8"));
    assert.equal(unbornOkRec.status, "ok");
    assert.equal(unbornOkRec.scope_violated, false);
    assert.equal(unbornOkRec.scope_check, "ok");
    assert.equal(unbornOkRec.tree, "no-head");
    assert.equal(unbornOkRec.patch_id, "empty");

    // (b) R1-03: uncommitted forbidden edit on unborn repo writes receipt.json with scope_violation
    const binUnbornBadUncommitted = path.join(TMP, "bin-v131-unborn-bad-uncommitted");
    fs.mkdirSync(binUnbornBadUncommitted, { recursive: true });
    fs.writeFileSync(
      path.join(binUnbornBadUncommitted, "claude"),
      `#!/usr/bin/env bash
      echo "bad" > forbidden.txt
      echo '{"subtype":"success","is_error":false,"total_cost_usd":0.1,"modelUsage":{"claude-opus-5-6":{}}}'
      `,
      { mode: 0o755 },
    );
    const outUnbornBad = path.join(TMP, "out-v131-unborn-bad");
    r = spawnSync(SCRIPTS.claudeRun, ["implement", "-l", sliceFile, "-C", unbornUncommitted, "-p", prompt, "-o", outUnbornBad], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binUnbornBadUncommitted}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.notEqual(r.status, 0);
    const unbornBadRec = JSON.parse(fs.readFileSync(path.join(outUnbornBad, "receipt.json"), "utf8"));
    assert.equal(unbornBadRec.status, "scope_violation");
    assert.equal(unbornBadRec.scope_violated, true);
    assert.equal(unbornBadRec.scope_check, "violation");
    assert.equal(unbornBadRec.tree, "no-head");
    fs.rmSync(path.join(unbornUncommitted, "forbidden.txt"));

    // (c) Unborn repo where implement creates and commits a forbidden file -> caught via ls-tree!
    const unborn = path.join(TMP, "v131-unborn");
    fs.mkdirSync(unborn, { recursive: true });
    git(unborn, "init", "-q", "-b", "main");
    const binUnbornCommit = path.join(TMP, "bin-v131-unborn");
    fs.mkdirSync(binUnbornCommit, { recursive: true });
    fs.writeFileSync(
      path.join(binUnbornCommit, "claude"),
      `#!/usr/bin/env bash
      echo "bad" > forbidden.txt
      git -c user.name=t -c user.email=t@t add forbidden.txt
      git -c user.name=t -c user.email=t@t commit -qm "initial forbidden commit"
      echo '{"subtype":"success","is_error":false,"total_cost_usd":0.1,"modelUsage":{"claude-opus-5-6":{}}}'
      `,
      { mode: 0o755 },
    );
    const outUnborn = path.join(TMP, "out-v131-unborn");
    r = spawnSync(SCRIPTS.claudeRun, ["implement", "-l", sliceFile, "-C", unborn, "-p", prompt, "-o", outUnborn], {
      cwd: TMP,
      env: { ...process.env, PATH: `${binUnbornCommit}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
      encoding: "utf8",
    });
    assert.notEqual(r.status, 0);
    assert.match(r.stderr, /FORBIDDEN_PATH: forbidden\.txt/);
    const unbornRec = JSON.parse(fs.readFileSync(path.join(outUnborn, "receipt.json"), "utf8"));
    assert.equal(unbornRec.status, "scope_violation");
    assert.equal(unbornRec.scope_violated, true);

    // 4. R1-01: if before_head was valid and HEAD becomes unresolvable (orphan branch), check-run fails closed (exit 1 -> scope_check_error)
    const sliceCheckPy = path.join(PLUGIN, "skills/claude-collab/scripts/slice-check.py");
    const orphanRepo = path.join(TMP, "v131-orphan");
    fs.mkdirSync(orphanRepo, { recursive: true });
    git(orphanRepo, "init", "-q", "-b", "main");
    fs.writeFileSync(path.join(orphanRepo, "keep.txt"), "1\n");
    git(orphanRepo, "add", "keep.txt");
    git(orphanRepo, "commit", "-qm", "init");
    const beforeHead = git(orphanRepo, "rev-parse", "HEAD");
    const orphanSnap = path.join(TMP, "v131-orphan-snap.json");
    r = spawnSync("python3", [sliceCheckPy, "snapshot", orphanRepo, sliceFile, orphanSnap], { encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    git(orphanRepo, "checkout", "--orphan", "tmp-orphan");
    git(orphanRepo, "rm", "-rfq", ".");
    r = spawnSync("python3", [sliceCheckPy, "check-run", orphanRepo, orphanSnap, beforeHead, sliceFile], { encoding: "utf8" });
    assert.equal(r.status, 1, `expected fail-closed exit 1, got ${r.status}: ${r.stderr}`);
    assert.match(r.stderr, /HEAD is no longer resolvable/);

    // 5. R1-02 + BR-28: POSIX ranges [--0], [--9], [+--], [!--0] work accurately, [a---b] does NOT over-match,
    // and double-bracket Next.js routes produce ZERO Python FutureWarning
    const sliceRanges = path.join(TMP, "v131-ranges.json");
    fs.writeFileSync(
      sliceRanges,
      JSON.stringify({
        tier: "T2-localized",
        allowed_paths: ["app/[[...slug]]/**", "app/[a---b]/**", "ok/[!--0]/**"],
        forbidden_paths: ["config[--9]json", "plus[+--]txt"],
      }),
    );
    r = spawnSync("python3", ["-W", "error", sliceCheckPy, "check-stdin", sliceRanges], {
      input: "app/[[...slug]]/page.tsx\0app/[a---b]/page.tsx\0ok/a/x.txt\0",
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    assert.equal(r.stderr, "");

    // R2-01: verify slice-check.py also loads cleanly on stock /usr/bin/python3 (e.g. macOS Python 3.9)
    if (fs.existsSync("/usr/bin/python3")) {
      r = spawnSync("/usr/bin/python3", ["-W", "error", sliceCheckPy, "check-stdin", sliceRanges], {
        input: "app/[[...slug]]/page.tsx\0ok/a/x.txt\0",
        encoding: "utf8",
      });
      assert.equal(r.status, 0, r.stderr);
      assert.equal(r.stderr, "");
    }

    // Forbidden [--9] must catch '.' and '5'; [+--] must catch ','; [!--0] must reject '/'; [a---b] must NOT match 'Z'
    for (const [badPath, expectedErr] of [
      ["config.json", /FORBIDDEN_PATH: config\.json/],
      ["config5json", /FORBIDDEN_PATH: config5json/],
      ["plus,txt", /FORBIDDEN_PATH: plus,txt/],
      ["ok/./x.txt", /OUTSIDE_ALLOWED_PATHS/],
      ["app/Z/page.tsx", /OUTSIDE_ALLOWED_PATHS: app\/Z\/page\.tsx/],
    ]) {
      r = spawnSync("python3", ["-W", "error", sliceCheckPy, "check-stdin", sliceRanges], {
        input: `${badPath}\0`,
        encoding: "utf8",
      });
      assert.equal(r.status, 2, `expected violation for ${badPath}, got ${r.status}: ${r.stderr}`);
      assert.match(r.stderr, expectedErr);
    }

    // 6. R1-06: forge.sh resolves $HOME/.local/bin/gh when PATH omits it, handles unset HOME under set -u, and ignores directories
    fs.writeFileSync(path.join(localBin, "gh"), "#!/usr/bin/env bash\nexit 0\n", { mode: 0o755 });
    const dirNamedGt = path.join(TMP, "v131-dir-gt");
    fs.mkdirSync(path.join(dirNamedGt, "gt"), { recursive: true });
    r = spawnSync(
      "bash",
      ["-u", "-c", `. "${forgeScript}" && forge_cli github && forge_cli gitea`],
      { cwd: work, env: { ...nonLoginEnv, PATH: `${dirNamedGt}:${minPathBin}` }, encoding: "utf8" },
    );
    assert.equal(r.status, 0, r.stderr);
    const [ghPath, gtPath] = r.stdout.trim().split("\n");
    assert.equal(ghPath, path.join(localBin, "gh"));
    assert.equal(gtPath, path.join(localBin, "gt"));

    const envNoHome = { ...nonLoginEnv };
    delete envNoHome.HOME;
    r = spawnSync("bash", ["-u", "-c", `. "${forgeScript}" && echo OK`], { cwd: work, env: envNoHome, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.equal(r.stdout.trim(), "OK");
  });

  test("Bug 1 regression: claude-run.sh snapshots runtime assets against mid-run plugin upgrade skew and _checked_ticket reports version skew", () => {
    const { work } = makeRepoWithOrigin("bug1-skew");
    git(work, "checkout", "-qb", "feat/parent");
    fs.mkdirSync(path.join(work, "src"), { recursive: true });
    fs.writeFileSync(path.join(work, "src/app.py"), "def work():\n    return 1\n");
    git(work, "add", "src/app.py");
    git(work, "commit", "-qm", "parent work");

    // Copy plugin runtime layout into an isolated temp directory so the mock claude can corrupt it mid-run.
    const tmpPlugin = path.join(TMP, "bug1-plugin-copy");
    fs.cpSync(path.join(PLUGIN, "skills/claude-collab"), path.join(tmpPlugin, "skills/claude-collab"), { recursive: true });
    fs.mkdirSync(path.join(tmpPlugin, ".antigravity-plugin"), { recursive: true });
    fs.copyFileSync(
      path.join(PLUGIN, ".antigravity-plugin/plugin.json"),
      path.join(tmpPlugin, ".antigravity-plugin/plugin.json"),
    );
    const expectedPluginVer = JSON.parse(
      fs.readFileSync(path.join(tmpPlugin, ".antigravity-plugin/plugin.json"), "utf8"),
    ).version;
    const tmpRunner = path.join(tmpPlugin, "skills/claude-collab/scripts/claude-run.sh");
    const tmpCb = path.join(tmpPlugin, "skills/claude-collab/scripts/circuit-breaker.py");
    const tmpSchema = path.join(tmpPlugin, "skills/claude-collab/schemas/findings.json");
    const stateDir = path.join(TMP, "bug1-state");

    const baseEnv = { ...process.env, AHOO_SWARM_STATE_DIR: stateDir };
    delete baseEnv.AHOO_SWARM_NO_TELEMETRY;

    const si = spawnSync(
      "python3",
      ["-B", "-I", "-S", tmpCb, "slice-init", "--id", "slice-a", "--tier", "T3-cross-file", "--branch", "feat/parent", "--allowed", "src/**", "--gate", "ok=true"],
      { cwd: work, env: baseEnv, encoding: "utf8" },
    );
    assert.equal(si.status, 0, si.stdout + si.stderr);

    const prompt = path.join(TMP, "bug1-prompt.md");
    fs.writeFileSync(prompt, "implement slice-a\n");

    const binMutate = path.join(TMP, "bin-bug1-mutate");
    fs.mkdirSync(binMutate, { recursive: true });
    fs.writeFileSync(
      path.join(binMutate, "claude"),
      `#!/usr/bin/env bash
      if [ "\${1:-}" = "--version" ]; then
        echo "claude 2.0.0-test"
        exit 0
      fi
      # Simulate an in-place plugin upgrade overwriting/corrupting scripts and schema mid-run.
      printf 'SYNTAX ERROR <<< mid-run in-place upgrade >>>\\n' > ${JSON.stringify(tmpCb)}
      printf 'CORRUPT SCHEMA\\n' > ${JSON.stringify(tmpSchema)}
      echo '{"subtype":"success","is_error":false,"total_cost_usd":0.42,"modelUsage":{"claude-opus-5-6":{}}}'
      `,
      { mode: 0o755 },
    );

    const outImpl = path.join(TMP, "out-bug1-impl");
    const runRes = spawnSync(
      tmpRunner,
      ["implement", "-C", work, "-B", "feat/parent", "-S", "slice-a", "-T", "T3-cross-file", "-p", prompt, "-o", outImpl],
      { cwd: TMP, env: { ...baseEnv, PATH: `${binMutate}:${process.env.PATH}` }, encoding: "utf8" },
    );
    // Confirm the mock claude actually mutated the live plugin files on disk during execution.
    assert.match(fs.readFileSync(tmpCb, "utf8"), /SYNTAX ERROR/, "mock claude must mutate on-disk circuit-breaker.py");
    assert.match(fs.readFileSync(tmpSchema, "utf8"), /CORRUPT SCHEMA/, "mock claude must mutate on-disk findings.json");
    assert.equal(runRes.status, 0, `record must succeed from startup snapshot: ${runRes.stdout}\n${runRes.stderr}`);

    const rec = JSON.parse(fs.readFileSync(path.join(outImpl, "receipt.json"), "utf8"));
    assert.equal(rec.status, "ok");
    assert.equal(rec.circuit_breaker?.phase, "record");
    assert.equal(rec.circuit_breaker?.state, "CLOSED");
    assert.equal(rec.circuit_breaker?.routing?.routed, "implement");

    // Verify breaker state persisted routed="implement" for slice-a.
    assert.ok(rec.circuit_breaker?.breaker_file, "receipt must name breaker_file");
    const stJson = JSON.parse(fs.readFileSync(rec.circuit_breaker.breaker_file, "utf8"));
    assert.equal(stJson.slices?.["slice-a"]?.routed, "implement");

    // Part 2: ticket carries ticket_schema=2 + plugin_version, and _checked_ticket() fails closed with clear version-skew diagnostic.
    const preDir = path.join(TMP, "bug1-ticket-check");
    fs.mkdirSync(preDir, { recursive: true });
    const ticketPath = path.join(preDir, "ticket.json");
    const preReceipt = path.join(preDir, "pre-receipt.json");
    const pre = spawnSync(
      "python3",
      [
        "-B", "-I", "-S", CB, "preflight",
        "--role", "architect", "--branch", "feat/parent", "--slice", "slice-a", "--base", "origin/main",
        "--session-id", "bug1-sid-1", "--model", "claude-opus-5-6", "--effort", "xhigh",
        "--ticket", ticketPath, "--receipt", preReceipt,
      ],
      { cwd: work, env: baseEnv, encoding: "utf8" },
    );
    assert.equal(pre.status, 0, pre.stdout + pre.stderr);
    const mintedTicket = JSON.parse(fs.readFileSync(ticketPath, "utf8"));
    assert.equal(mintedTicket.ticket_schema, 2, "preflight ticket must declare ticket_schema=2");
    assert.equal(mintedTicket.plugin_version, expectedPluginVer, "preflight ticket must record plugin_version");

    // Simulate a legacy pre-nonce ticket from an older plugin_version / ticket_schema.
    const legacyTicketPath = path.join(preDir, "legacy-ticket.json");
    const { nonce: _droppedNonce, ...withoutNonce } = mintedTicket;
    fs.writeFileSync(
      legacyTicketPath,
      JSON.stringify({ ...withoutNonce, ticket_schema: 1, plugin_version: "1.0.0+oldpreflight00" }),
    );
    const recPath = path.join(preDir, "record-receipt.json");
    const rawPath = path.join(preDir, "record-raw.json");
    fs.writeFileSync(recPath, JSON.stringify({ status: "ok", role: "architect", session_id: "bug1-sid-1" }));
    fs.writeFileSync(rawPath, JSON.stringify({ subtype: "success" }));
    const recLegacy = spawnSync(
      "python3",
      ["-B", "-I", "-S", CB, "record", "--ticket", legacyTicketPath, "--subject", "tree-skew", "--receipt", recPath, "--raw", rawPath],
      { cwd: work, env: baseEnv, encoding: "utf8" },
    );
    assert.notEqual(recLegacy.status, 0, "legacy ticket lacking nonce must still fail closed");
    const updatedRec = JSON.parse(fs.readFileSync(recPath, "utf8"));
    assert.equal(updatedRec.circuit_breaker?.state, "UNAVAILABLE");
    const skewReason = updatedRec.circuit_breaker?.reason || "";
    assert.match(skewReason, /this ticket has no nonce of preflight/, `must preserve substring: ${skewReason}`);
    assert.match(skewReason, /1\.0\.0\+oldpreflight00/, `must name preflight plugin_version: ${skewReason}`);
    assert.ok(
      skewReason.includes(expectedPluginVer),
      `must name current plugin_version (${expectedPluginVer}): ${skewReason}`,
    );

    // Ticket with a nonce present but older ticket_schema must also fail closed with version-skew diagnostic.
    const schemaSkewTicket = path.join(preDir, "schema-skew-ticket.json");
    fs.writeFileSync(
      schemaSkewTicket,
      JSON.stringify({ ...mintedTicket, ticket_schema: 1, plugin_version: "1.0.0+oldpreflight00" }),
    );
    const recSchemaSkew = spawnSync(
      "python3",
      ["-B", "-I", "-S", CB, "record", "--ticket", schemaSkewTicket, "--subject", "tree-skew", "--receipt", recPath, "--raw", rawPath],
      { cwd: work, env: baseEnv, encoding: "utf8" },
    );
    assert.notEqual(recSchemaSkew.status, 0, "ticket with older ticket_schema must fail closed");
    const schemaSkewRec = JSON.parse(fs.readFileSync(recPath, "utf8"));
    assert.equal(schemaSkewRec.circuit_breaker?.state, "UNAVAILABLE");
    assert.match(schemaSkewRec.circuit_breaker?.reason || "", /1\.0\.0\+oldpreflight00/);
    assert.ok((schemaSkewRec.circuit_breaker?.reason || "").includes(expectedPluginVer));
  });

  test("Bug 2 regression: stacked child architect before first commit does not block parent (2a, 2a-bis, 2e) while preserving anti-bypass invariants (2b, 2c, 2d)", () => {
    const stateDir = path.join(TMP, "bug2-state");
    const baseEnv = { ...process.env, AHOO_SWARM_STATE_DIR: stateDir };
    delete baseEnv.AHOO_SWARM_NO_TELEMETRY;

    let runSeq = 0;
    const runCb = (cwd, args) =>
      spawnSync("python3", ["-B", "-I", "-S", CB, ...args], { cwd, env: baseEnv, encoding: "utf8" });

    const preflightOnly = (cwd, role, branch, sliceId, base = "origin/main") => {
      const dir = path.join(TMP, `bug2-pre-${++runSeq}`);
      fs.mkdirSync(dir, { recursive: true });
      const ticket = path.join(dir, "ticket.json");
      const receipt = path.join(dir, "receipt.json");
      const res = runCb(cwd, [
        "preflight", "--role", role, "--branch", branch, "--slice", sliceId, "--base", base,
        "--session-id", `bug2-sid-${runSeq}`, "--model", "claude-opus-5-6", "--effort", "xhigh",
        "--ticket", ticket, "--receipt", receipt,
      ]);
      return { res, ticket, receipt, dir };
    };

    const runRole = (cwd, role, branch, sliceId, base = "origin/main") => {
      const { res, ticket, receipt, dir } = preflightOnly(cwd, role, branch, sliceId, base);
      assert.equal(res.status, 0, `preflight ${role} on ${branch}/${sliceId}: ${res.stdout}\n${res.stderr}`);
      const bind = JSON.parse(runCb(cwd, ["binding", "--base", base, "--branch", branch]).stdout);
      const raw = path.join(dir, "raw.json");
      fs.writeFileSync(raw, JSON.stringify({ subtype: "success" }));
      fs.writeFileSync(
        receipt,
        JSON.stringify({
          receipt_version: 2,
          role,
          session_origin_role: role,
          status: "ok",
          cli_exit_code: 0,
          model: "claude-opus-5-6",
          actual_models: ["claude-opus-5-6"],
          effort: "xhigh",
          session_id: `bug2-sid-${runSeq}`,
          ...bind,
        }),
      );
      const rec = runCb(cwd, ["record", "--ticket", ticket, "--subject", bind.tree, "--receipt", receipt, "--raw", raw]);
      assert.equal(rec.status, 0, `record ${role} on ${branch}/${sliceId}: ${rec.stdout}\n${rec.stderr}`);
    };

    // Test 2a: stacked child architect before first commit + parent rebase onto updated main
    {
      const { work } = makeRepoWithOrigin("bug2-2a");
      git(work, "checkout", "-qb", "feat/parent");
      fs.mkdirSync(path.join(work, "src"), { recursive: true });
      fs.writeFileSync(path.join(work, "src/app.py"), "def parent_fn():\n    return 1\n");
      git(work, "add", "src/app.py");
      git(work, "commit", "-qm", "parent C1");

      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-a", "--tier", "T3-cross-file", "--branch", "feat/parent", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      runRole(work, "implement", "feat/parent", "slice-a");

      // Stack child off parent with 0 commits of its own (HEAD == C1)
      git(work, "checkout", "-qb", "feat/child", "feat/parent");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-b", "--tier", "T4-high-risk", "--branch", "feat/child", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      runRole(work, "architect", "feat/child", "slice-b");

      // Switch back to parent: review MUST NOT be refused with missing_contract for slice-b
      git(work, "checkout", "-q", "feat/parent");
      const revBeforeRebase = preflightOnly(work, "review", "feat/parent", "slice-a");
      assert.equal(
        revBeforeRebase.res.status,
        0,
        `2a: parent review before rebase must not be blocked by stacked child: ${revBeforeRebase.res.stdout}\n${revBeforeRebase.res.stderr}`,
      );

      // Advance main and rebase parent onto origin/main (C1 -> C1' with same patch_id)
      git(work, "checkout", "-q", "main");
      fs.writeFileSync(path.join(work, "unrelated.txt"), "main moved\n");
      git(work, "add", "unrelated.txt");
      git(work, "commit", "-qm", "main advance");
      git(work, "push", "-q", "origin", "main");
      git(work, "checkout", "-q", "feat/parent");
      git(work, "rebase", "-q", "origin/main");

      const revAfterRebase = preflightOnly(work, "review", "feat/parent", "slice-a");
      assert.equal(
        revAfterRebase.res.status,
        0,
        `2a: parent review after rebase must not be blocked by stacked child: ${revAfterRebase.res.stdout}\n${revAfterRebase.res.stderr}`,
      );
    }

    // Test 2a-bis: parent has NOT run claude-run.sh yet (parent.heads is empty, parent is an existing local branch at C1)
    {
      const { work } = makeRepoWithOrigin("bug2-2a-bis");
      git(work, "checkout", "-qb", "feat/parent");
      fs.mkdirSync(path.join(work, "src"), { recursive: true });
      fs.writeFileSync(path.join(work, "src/app.py"), "def parent_unrun():\n    return 2\n");
      git(work, "add", "src/app.py");
      git(work, "commit", "-qm", "parent C1 without prior breaker run");

      // Stack child off parent (HEAD == C1), init T4 slice-b, run architect on child
      git(work, "checkout", "-qb", "feat/child", "feat/parent");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-b", "--tier", "T4-high-risk", "--branch", "feat/child", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      runRole(work, "architect", "feat/child", "slice-b");

      // Switch back to parent: slice-init + implement + review on parent MUST NOT be blocked by slice-b
      git(work, "checkout", "-q", "feat/parent");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-a", "--tier", "T3-cross-file", "--branch", "feat/parent", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      runRole(work, "implement", "feat/parent", "slice-a");
      const revParent = preflightOnly(work, "review", "feat/parent", "slice-a");
      assert.equal(
        revParent.res.status,
        0,
        `2a-bis: parent review must not be blocked by stacked child when parent had no prior breaker state: ${revParent.res.stdout}\n${revParent.res.stderr}`,
      );
    }

    // Test 2b: anti-bypass — real cherry-pick of child's new commit C2 onto parent MUST still be refused with missing_contract for slice-b
    {
      const { work } = makeRepoWithOrigin("bug2-2b");
      git(work, "checkout", "-qb", "feat/parent");
      fs.mkdirSync(path.join(work, "src"), { recursive: true });
      fs.writeFileSync(path.join(work, "src/app.py"), "def parent_fn():\n    return 1\n");
      git(work, "add", "src/app.py");
      git(work, "commit", "-qm", "parent C1");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-a", "--tier", "T3-cross-file", "--branch", "feat/parent", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      runRole(work, "implement", "feat/parent", "slice-a");

      git(work, "checkout", "-qb", "feat/child", "feat/parent");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-b", "--tier", "T4-high-risk", "--branch", "feat/child", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      runRole(work, "architect", "feat/child", "slice-b");

      // Child makes a real new commit C2 for slice-b and records work on C2
      fs.writeFileSync(path.join(work, "src/child.py"), "def child_fn():\n    return 42\n");
      git(work, "add", "src/child.py");
      git(work, "commit", "-qm", "child C2");
      const childC2 = git(work, "rev-parse", "HEAD");
      runRole(work, "implement", "feat/child", "slice-b");

      // Parent cherry-picks C2 -> parent review MUST be refused with missing_contract for slice-b
      git(work, "checkout", "-q", "feat/parent");
      git(work, "cherry-pick", childC2);
      const revCherry = preflightOnly(work, "review", "feat/parent", "slice-a");
      assert.equal(revCherry.res.status, 76, `2b: cherry-picking child C2 must refuse parent review: ${revCherry.res.stdout}\n${revCherry.res.stderr}`);
      assert.match(revCherry.res.stderr, /rule=missing_contract/);
      assert.match(revCherry.res.stderr, /slice=slice-b/);
    }

    // Test 2c: anti-bypass — forward parent->child inheritance of unrouted/unclosed T3/T4 commit C1 MUST still refuse child review
    {
      const { work } = makeRepoWithOrigin("bug2-2c");
      git(work, "checkout", "-qb", "feat/parent");
      fs.mkdirSync(path.join(work, "src"), { recursive: true });
      fs.writeFileSync(path.join(work, "src/app.py"), "def parent_unclosed():\n    return 3\n");
      git(work, "add", "src/app.py");
      git(work, "commit", "-qm", "parent C1");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-a", "--tier", "T3-cross-file", "--branch", "feat/parent", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      runRole(work, "architect", "feat/parent", "slice-a");

      // Child stacks off parent, adds C2, routes its own T2 slice-b, and tries to review
      git(work, "checkout", "-qb", "feat/child", "feat/parent");
      fs.writeFileSync(path.join(work, "src/child.py"), "def child_extra():\n    return 4\n");
      git(work, "add", "src/child.py");
      git(work, "commit", "-qm", "child C2");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-b", "--tier", "T2-localized", "--branch", "feat/child", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      runRole(work, "implement", "feat/child", "slice-b");

      const revChild = preflightOnly(work, "review", "feat/child", "slice-b");
      assert.equal(revChild.res.status, 76, `2c: child carrying parent unclosed T3 C1 must be refused: ${revChild.res.stdout}\n${revChild.res.stderr}`);
      assert.match(revChild.res.stderr, /rule=missing_contract/);
      assert.match(revChild.res.stderr, /slice=slice-a/);
    }

    // Test 2d: anti-bypass — single-branch commit-before-slice-init rename/rebranch evasion MUST still be refused
    {
      const { work } = makeRepoWithOrigin("bug2-2d");
      git(work, "checkout", "-qb", "feat/solo");
      fs.mkdirSync(path.join(work, "src"), { recursive: true });
      fs.writeFileSync(path.join(work, "src/solo.py"), "def solo_work():\n    return 9\n");
      git(work, "add", "src/solo.py");
      git(work, "commit", "-qm", "solo C9 before slice-init");

      // No other branch or scope owns C9; now slice-init T4 slice-x and run architect on feat/solo
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-x", "--tier", "T4-high-risk", "--branch", "feat/solo", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      runRole(work, "architect", "feat/solo", "slice-x");

      // Branch off feat/solo -> feat/evade with a T1 slice -> review MUST still be refused with missing_contract for slice-x
      git(work, "checkout", "-qb", "feat/evade", "feat/solo");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-y", "--tier", "T1-trivial", "--branch", "feat/evade", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      const revEvade = preflightOnly(work, "review", "feat/evade", "slice-y");
      assert.equal(revEvade.res.status, 76, `2d: rebranching solo C9 must still inherit slice-x: ${revEvade.res.stdout}\n${revEvade.res.stderr}`);
      assert.match(revEvade.res.stderr, /rule=missing_contract/);
      assert.match(revEvade.res.stderr, /slice=slice-x/);

      // Also verify direct branch rename feat/solo -> feat/renamed refuses review with missing_contract for slice-x
      git(work, "checkout", "-q", "feat/solo");
      git(work, "branch", "-D", "feat/evade");
      git(work, "branch", "-m", "feat/solo", "feat/renamed");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-z", "--tier", "T1-trivial", "--branch", "feat/renamed", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      const revRenamed = preflightOnly(work, "review", "feat/renamed", "slice-z");
      assert.equal(revRenamed.res.status, 76, `2d: renaming solo C9 must still inherit slice-x: ${revRenamed.res.stdout}\n${revRenamed.res.stderr}`);
      assert.match(revRenamed.res.stderr, /rule=missing_contract/);
      assert.match(revRenamed.res.stderr, /slice=slice-x/);
    }

    // Test 2e: as 2a-bis, but the child has a T3 slice and runs implement first, which records C1 as the work of the child
    {
      const { work } = makeRepoWithOrigin("bug2-2e");
      const scopeKeys = () => {
        const dir = path.join(work, ".git/collab/breakers");
        const names = fs.readdirSync(dir).filter((name) => name.endsWith(".json") && !name.startsWith("_"));
        return names.map((name) => JSON.parse(fs.readFileSync(path.join(dir, name), "utf8")).scope_key);
      };
      const initParent = (tier, ...more) => {
        const args = ["slice-init", "--id", "slice-a", "--tier", tier, "--branch", "feat/parent", "--allowed", "src/**", "--gate", "ok=true"];
        const res = runCb(work, [...args, ...more]);
        assert.equal(res.status, 0, `2e: slice-init ${tier}: ${res.stdout}\n${res.stderr}`);
      };
      git(work, "checkout", "-qb", "feat/parent");
      fs.mkdirSync(path.join(work, "src"), { recursive: true });
      fs.writeFileSync(path.join(work, "src/app.py"), "def parent_unrun():\n    return 2\n");
      git(work, "add", "src/app.py");
      git(work, "commit", "-qm", "parent C1 without prior breaker run");

      git(work, "checkout", "-qb", "feat/child", "feat/parent");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-b", "--tier", "T3-cross-file", "--branch", "feat/child", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      runRole(work, "implement", "feat/child", "slice-b");

      // Nothing ships without a contract, so the parent has a T1 one. But no run of it has left any state yet.
      git(work, "checkout", "-q", "feat/parent");
      initParent("T1-trivial");
      assert.deepEqual(scopeKeys(), ["branch:feat/child"], "2e: the parent has no scope file yet");
      const gate = runCb(work, ["gate", "--base", "origin/main"]);
      assert.equal(gate.status, 0, `2e: the parent must not be held by its stacked child: ${gate.stdout}\n${gate.stderr}`);
      assert.deepEqual(scopeKeys(), ["branch:feat/child"], "2e: the gate only looks");

      initParent("T3-cross-file", "--force");
      runRole(work, "implement", "feat/parent", "slice-a");
      const revParent = preflightOnly(work, "review", "feat/parent", "slice-a");
      assert.equal(
        revParent.res.status,
        0,
        `2e: parent review must not be blocked by a child that recorded C1 first: ${revParent.res.stdout}\n${revParent.res.stderr}`,
      );
    }

    // W3-N2: anti-bypass — a sibling that was made of the commit before its contract was does not make that somebody else's work
    {
      const { work } = makeRepoWithOrigin("bug2-w3n2");
      git(work, "checkout", "-qb", "feat/solo");
      fs.mkdirSync(path.join(work, "src"), { recursive: true });
      fs.writeFileSync(path.join(work, "src/solo.py"), "def solo_work():\n    return 9\n");
      git(work, "add", "src/solo.py");
      git(work, "commit", "-qm", "solo C1 before slice-init");
      git(work, "branch", "feat/evade");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-x", "--tier", "T4-high-risk", "--branch", "feat/solo", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      runRole(work, "architect", "feat/solo", "slice-x");

      git(work, "checkout", "-q", "feat/evade");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-y", "--tier", "T1-trivial", "--branch", "feat/evade", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      const revSibling = preflightOnly(work, "review", "feat/evade", "slice-y");
      assert.equal(revSibling.res.status, 76, `W3-N2: a sibling made in time must inherit slice-x: ${revSibling.res.stdout}\n${revSibling.res.stderr}`);
      assert.match(revSibling.res.stderr, /rule=missing_contract/);
      assert.match(revSibling.res.stderr, /slice=slice-x/);
      const gate = runCb(work, ["gate", "--base", "origin/main"]);
      assert.equal(gate.status, 75, `W3-N2: ${gate.stdout}\n${gate.stderr}`);
      assert.match(gate.stdout, /rule=missing_contract .*slice=slice-x /);
    }

    // W3-N2: without reflogs nobody knows whose commit it is, so a stacked child claims it as its own, and the parent is held
    {
      const { work } = makeRepoWithOrigin("bug2-w3n2-no-reflogs");
      git(work, "config", "core.logAllRefUpdates", "false");
      git(work, "checkout", "-qb", "feat/parent");
      fs.mkdirSync(path.join(work, "src"), { recursive: true });
      fs.writeFileSync(path.join(work, "src/app.py"), "def parent_unrun():\n    return 2\n");
      git(work, "add", "src/app.py");
      git(work, "commit", "-qm", "parent C1");
      git(work, "checkout", "-qb", "feat/child", "feat/parent");
      assert.equal(fs.existsSync(path.join(work, ".git/logs/refs/heads/feat")), false, "there are no reflogs");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-b", "--tier", "T4-high-risk", "--branch", "feat/child", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      runRole(work, "architect", "feat/child", "slice-b");
      git(work, "checkout", "-q", "feat/parent");
      assert.equal(
        runCb(work, ["slice-init", "--id", "slice-a", "--tier", "T1-trivial", "--branch", "feat/parent", "--allowed", "src/**", "--gate", "ok=true"]).status,
        0,
      );
      const revParent = preflightOnly(work, "review", "feat/parent", "slice-a");
      assert.equal(revParent.res.status, 76, `W3-N2: it has to fail closed: ${revParent.res.stdout}\n${revParent.res.stderr}`);
      assert.match(revParent.res.stderr, /slice=slice-b/);
    }
  });
});

describe("Wave 3 round 1: what claude-run.sh and claude-exec.py do while something changes around them", () => {
  /** A copy of the plugin that may change while a run is at work, and a directory that is no repository to run it in. */
  function place(name) {
    const home = path.join(TMP, name);
    const at = (...parts) => path.join(home, ...parts);
    const plugin = at("plugin");
    fs.cpSync(path.join(PLUGIN, "skills/claude-collab"), path.join(plugin, "skills/claude-collab"), { recursive: true });
    const put = (file, text, mode = 0o644) => {
      fs.mkdirSync(path.dirname(file), { recursive: true });
      fs.writeFileSync(file, text, { mode });
      return file;
    };
    const manifest = put(path.join(plugin, ".antigravity-plugin/plugin.json"), JSON.stringify({ name: "sample", version: "1.0.0+before" }));
    const schema = put(at("custom-schema.json"), '{"type":"object","title":"before"}\n');
    const prompt = put(at("prompt.md"), "Do it.\n");
    for (const dir of ["work", "home"]) fs.mkdirSync(at(dir));
    /** A command in front of PATH that does something else first. */
    const stub = (command, body) => put(at("bin", command), `#!/usr/bin/env bash\n${body}\n`, 0o755);
    const found = (command) => execFileSync("/bin/bash", ["-c", `command -v ${command}`], { encoding: "utf8" }).trim();
    const answer = {
      subtype: "success", is_error: false, total_cost_usd: 0.1, modelUsage: { "claude-opus-5-6": {} },
      structured_output: { verdict: "approved", findings: [], reviewed_files: [], checked_sound: [], not_checked: [] },
    };
    const claude = (body) => stub("claude", `if [ "$1" = --version ]; then echo 2.0.0; exit 0; fi\n${body}\necho '${JSON.stringify(answer)}'`);
    const runner = path.join(plugin, "skills/claude-collab/scripts/claude-run.sh");
    const run = (args = [], env = {}) => {
      const out = at("out");
      const merged = { ...process.env, HOME: at("home"), AHOO_SWARM_STATE_DIR: at("state"), PATH: `${at("bin")}:${process.env.PATH}`, ...env };
      for (const key of ["AHOO_SWARM_NO_TELEMETRY", "AHOO_SWARM_PASS_ENV", "CLAUDE_CONFIG_DIR"]) delete merged[key];
      const r = spawnSync("/bin/bash", [runner, "review", "-C", at("work"), "-p", prompt, "-o", out, ...args], { cwd: home, env: merged, encoding: "utf8" });
      const receipt = path.join(out, "receipt.json");
      return { ...r, receipt: fs.existsSync(receipt) ? JSON.parse(fs.readFileSync(receipt, "utf8")) : null };
    };
    return { at, put, stub, found, claude, run, runner, manifest, schema };
  }

  test("F9: a runner that is replaced in place goes on as it began", () => {
    const { at, put, claude, run, runner } = place("w3r1-replaced");
    const other = put(at("other.sh"), "echo HIJACKED; exit 99\n".repeat(10_000));
    claude(`cat "${other}" >"${runner}"`);
    const r = run();
    assert.match(fs.readFileSync(runner, "utf8"), /^echo HIJACKED/, "it was replaced while claude was at work");
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stdout, /^ok \S+receipt\.json\n$/);
    assert.equal(r.receipt.status, "ok");
  });

  test("W3-N11: without python3 a run with -l says so, and does not blame the slice", () => {
    const { at, put, found, run } = place("w3r1-no-python");
    const slice = put(at("slice.json"), JSON.stringify({ slice_id: "s-1", tier: "T2-localized", allowed_paths: ["src/**"] }));
    fs.mkdirSync(at("tools"));
    for (const tool of ["dirname", "basename", "jq", "cat"]) fs.symlinkSync(found(tool), at("tools", tool));
    const r = run(["-l", slice], { PATH: at("tools") });
    assert.deepEqual([r.status, r.stdout], [1, ""], r.stderr);
    assert.match(r.stderr, /^ERROR: python3 is required$/m);
    assert.equal(fs.existsSync(at("out")), false);
  });

  test("W3-N11: a receipt names the version and the schema that the run has worked with", () => {
    const { at, stub, found, claude, run, manifest, schema } = place("w3r1-snapshots");
    const before = fs.readFileSync(schema, "utf8");
    // The runner has read the version by the time that it makes its directories, and copied everything when it asks for an id.
    stub("mktemp", `echo '{"name":"sample","version":"1.0.0+after"}' >"${manifest}"\nexec "${found("mktemp")}" "$@"`);
    stub("uuidgen", `echo '{"type":"object","title":"after"}' >"${schema}"\nexec "${found("uuidgen")}"`);
    claude(`while [ $# -gt 0 ]; do
  [ "$1" != --json-schema ] || printf '%s' "$2" >"${at("given-schema.json")}"
  shift
done`);
    const r = run(["-s", schema]);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(fs.readFileSync(schema, "utf8"), /after/, "it was replaced before claude was started");
    assert.equal(r.receipt.plugin_version, "1.0.0+after", "that of the scripts that were copied");
    assert.equal(fs.readFileSync(at("given-schema.json"), "utf8"), before.trim());
    assert.equal(r.receipt.schema_sha256, createHash("sha256").update(before).digest("hex"));
  });

  test("W3-N10: a reason that is mostly blanks is none", () => {
    const { claude, run, schema } = place("w3r1-blanks");
    const minor = (id, disposition_rationale) => ({ id, severity: "minor", status: "open", evidence: "traced", minor_disposition: "accept", disposition_rationale });
    const findings = [
      minor("M1", `ok${" ".repeat(20)}!`),
      minor("M2", `ok${" \t\n".repeat(10)}then`),
      minor("M3", "Only a name, and the next change replaces it."),
    ];
    const output = { verdict: "approved", findings, reviewed_files: [], checked_sound: [], not_checked: [] };
    const answer = { subtype: "success", is_error: false, total_cost_usd: 0.1, modelUsage: { "claude-opus-5-6": {} }, structured_output: output };
    claude(`echo '${JSON.stringify(answer)}'; exit 0`);
    const r = run(["-s", schema]);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.deepEqual([r.receipt.open_minor, r.receipt.minor_undisposed], [3, 2]);
  });

  test("W3-N12: a signal that comes behind the limit leaves --forward-grace, and not the rest of --kill-after", async () => {
    const exec = path.join(PLUGIN, "skills/claude-collab/scripts/claude-exec.py");
    const flags = ["-B", "-I", "-S"];
    const note = path.join(TMP, "w3n12");
    // It takes note of every signal, and ends at none.
    const stubborn = [
      "import signal, sys, time",
      "def note(name): open(sys.argv[1] + '.' + str(name), 'w').close()",
      "for number in (signal.SIGINT, signal.SIGTERM): signal.signal(number, lambda got, _frame: note(int(got)))",
      "note('ready')",
      "while True: time.sleep(0.02)",
    ].join("\n");
    const limits = ["--limit", "1.5s", "--kill-after", "50s", "--forward-grace", "0.3s"];
    const child = spawn("python3", [...flags, exec, "run", ...limits, "--", "python3", ...flags, "-c", stubborn, note], { stdio: "ignore" });
    const ended = new Promise((resolve, reject) => child.on("error", reject).on("close", (code, signal) => resolve([code, signal])));
    const appears = async (file) => {
      for (const end = Date.now() + 30_000; !fs.existsSync(file); await sleep(20)) assert.ok(Date.now() < end, `${file} did not appear`);
    };
    await appears(`${note}.${os.constants.signals.SIGINT}`); // the limit is reached
    const began = Date.now();
    child.kill("SIGTERM");
    assert.deepEqual(await ended, [124, null], "it is still the limit that has ended the run");
    assert.ok(Date.now() - began < 20_000, `ended after ${Date.now() - began} ms`);
    await appears(`${note}.${os.constants.signals.SIGTERM}`); // it was passed on
  });
});
