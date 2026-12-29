import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import {
  PLUGIN, SCRIPTS, TMP, git, makeRepoWithOrigin, installPushHook, makeStubBin, seedImplement, approve,
} from "./lib/claude-swarm-scripts-helpers.mjs";

describe("ahoo-claude-swarm scripts", () => {
  test("all plugin shell scripts are executable and pass syntax checks", () => {
    const scripts = [];
    const walk = (d) => {
      for (const e of fs.readdirSync(d, { withFileTypes: true })) {
        const p = path.join(d, e.name);
        if (e.isDirectory()) walk(p);
        else if (e.name.endsWith(".sh")) scripts.push(p);
      }
    };
    walk(PLUGIN);
    assert.ok(scripts.length >= 1, "expected at least one .sh script in plugin");
    for (const s of scripts) {
      assert.ok((fs.statSync(s).mode & 0o111) !== 0, `${s} is not executable`);
      // The hook is run by sh, and every other script by bash.
      const shell = path.basename(s) === "breaker-hook.sh" ? "/bin/sh" : "/bin/bash";
      const r = spawnSync(shell, ["-n", s], { encoding: "utf8" });
      assert.equal(r.status, 0, `${s}: ${r.stderr}`);
    }
  });

  test("ship-gate.sh accepts review and rereview receipts, rejects escalate_architecture, whitespace drift, base branch, and catches rename/UTF-8 overlap", () => {
    const { work } = makeRepoWithOrigin("gate");
    installPushHook(work);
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

    // F16: scanning leak-scan.sh and leak-scan.py themselves as added files passes cleanly
    fs.rmSync(denylist);
    fs.copyFileSync(SCRIPTS.leakScan, path.join(work, "leak-scan-copy.sh"));
    fs.copyFileSync(path.join(path.dirname(SCRIPTS.leakScan), "leak-scan.py"), path.join(work, "leak-scan-copy.py"));
    git(work, "add", "leak-scan-copy.sh", "leak-scan-copy.py");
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
    installPushHook(work);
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

    // Strict 2-model stack (R2-03, W4-1): no option names a model, an effort or a limit, not even the one that is used
    for (const [option, value] of [
      ["-m", "claude-sonnet-5-6"], ["-m", "sonnet"], ["-m", "claude-fable-5-2"], ["-m", "claude-opus-4-8"], ["-m", "claude-opus-5-6"],
      ["-e", "max"], ["-e", "xhigh"], ["-t", "5m"],
    ]) {
      const outBad = path.join(TMP, `out-bad${option}-${value}`);
      r = spawnSync(SCRIPTS.claudeRun, ["review", option, value, "-C", revWt, "-p", prompt, "-o", outBad], {
        cwd: TMP,
        env: { ...process.env, PATH: `${binClaude}:${process.env.PATH}`, AHOO_SWARM_NO_TELEMETRY: "1" },
        encoding: "utf8",
      });
      assert.equal(r.status, 64, `${option} ${value}: ${r.stderr}`);
      assert.match(r.stderr, /^Usage: claude-run\.sh ROLE /m);
      assert.ok(!fs.existsSync(outBad), `${option} ${value}`);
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
    installPushHook(work);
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
    assert.doesNotMatch(r.stderr, /push_gate_not_run/, "origin had the commit already, so no hook was asked for the token");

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
});
