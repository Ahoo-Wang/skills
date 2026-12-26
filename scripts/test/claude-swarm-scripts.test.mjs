import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const PLUGIN = path.join(ROOT, "plugins", "ahoo-claude-swarm");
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

describe("ahoo-claude-swarm scripts", () => {
  test("all 13 plugin scripts pass bash -n syntax check", () => {
    const scripts = [];
    const walk = (d) => {
      for (const e of fs.readdirSync(d, { withFileTypes: true })) {
        const p = path.join(d, e.name);
        if (e.isDirectory()) walk(p);
        else if (e.name.endsWith(".sh")) scripts.push(p);
      }
    };
    walk(PLUGIN);
    assert.equal(scripts.length, 13);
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
    const tree = git(work, "rev-parse", "HEAD^{tree}");
    const pid = execFileSync("bash", ["-c", `git -C "${work}" diff origin/main HEAD | git patch-id --verbatim | awk '{print $1}'`], { encoding: "utf8" }).trim();

    const writeReceipt = (overrides = {}) =>
      fs.writeFileSync(
        receiptPath,
        JSON.stringify({ role: "review", status: "ok", verdict: "approved", open_blocking: 0, tree, patch_id: pid, ...overrides }),
      );

    writeReceipt({ role: "review" });
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], { cwd: work, env: envClean, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);

    writeReceipt({ role: "rereview" });
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], { cwd: work, env: envClean, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);

    // F15: reject escalate_architecture even with open_blocking=0
    writeReceipt({ verdict: "escalate_architecture" });
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], { cwd: work, env: envClean, encoding: "utf8" });
    assert.equal(r.status, 1);

    // F4: dedenting c() outside `if` must NOT match previous verbatim patch-id
    writeReceipt({ role: "review" });
    fs.writeFileSync(path.join(work, "app.py"), "def f(x):\n    if x:\n        a()\n    c()\n");
    git(work, "commit", "-qam", "dedent c");
    r = spawnSync(SCRIPTS.shipGate, ["main", receiptPath], { cwd: work, env: envClean, encoding: "utf8" });
    assert.equal(r.status, 1);

    // F9: rename old.txt -> new.txt and edit UTF-8 filename 中文.md must trigger HOLD (exit 75)
    git(work, "mv", "old.txt", "new.txt");
    fs.writeFileSync(path.join(work, "中文.md"), "hello\n");
    git(work, "add", "-A");
    git(work, "commit", "-qm", "rename and utf8");
    const tree2 = git(work, "rev-parse", "HEAD^{tree}");
    writeReceipt({ tree: tree2, patch_id: "other" });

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
    const env = { ...process.env, HOME: home };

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
    assert.match(r.stdout, /GH_UNAVAILABLE/);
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
    assert.match(r.stdout, /GITHUB SYNCED PR TRUTH/);
    assert.match(r.stdout, /"synced_prs": 1/);

    r = spawnSync(SCRIPTS.retro, [], { cwd: work, env, encoding: "utf8" });
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /GITHUB SYNCED PR TRUTH/);
  });
});
