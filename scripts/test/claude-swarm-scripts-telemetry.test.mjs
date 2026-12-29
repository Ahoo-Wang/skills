import assert from "node:assert/strict";
import { execFileSync, spawn, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { describe, test } from "node:test";
import { setTimeout as sleep } from "node:timers/promises";

import {
  PLUGIN, CB, FINDINGS_SCHEMA, SCRIPTS, TMP, git, makeRepoWithOrigin, installPushHook, recordCritic, seedImplement, approve,
} from "./lib/claude-swarm-scripts-helpers.mjs";

describe("ahoo-claude-swarm scripts", () => {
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
    r = spawnSync(SCRIPTS.claudeRun, ["review", "-C", work, "-p", prompt, "-o", outPyOk], {
      cwd: TMP,
      env: { ...process.env, PATH: binNoTimeout, AHOO_SWARM_NO_TELEMETRY: "1", AHOO_SWARM_TEST_LIMIT: "10s" },
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    assert.equal(fs.readFileSync(stdinCapture, "utf8"), "review\n");

    fs.writeFileSync(path.join(binNoTimeout, "claude"), "#!/usr/bin/env bash\nsleep 10\n", { mode: 0o755 });
    const outTo = path.join(TMP, "out-py-timeout");
    r = spawnSync(SCRIPTS.claudeRun, ["review", "-C", work, "-p", prompt, "-o", outTo], {
      cwd: TMP,
      env: { ...process.env, PATH: binNoTimeout, AHOO_SWARM_NO_TELEMETRY: "1", AHOO_SWARM_TEST_LIMIT: "1s" },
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
env["AHOO_SWARM_TEST_LIMIT"] = "60s"
p = subprocess.Popen([runner, "review", "-C", work, "-p", prompt, "-o", out_dir], env=env, start_new_session=True)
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
    installPushHook(work);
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

  test("W4: forge.sh answers detect, repo-slug and list-merged-prs when it is executed, and says nothing when it is sourced", () => {
    const { work } = makeRepoWithOrigin("forge-cli");
    const forge = path.join(PLUGIN, "skills/pr-delivery/scripts/forge.sh");
    const bin = path.join(TMP, "bin-forge-cli");
    const asked = path.join(TMP, "forge-cli-asked");
    const PRS = [{ number: 5, headRefName: "feat/a", headRefOid: "abc", mergedAt: "2026-12-26T05:00:00Z" }];
    fs.mkdirSync(bin, { recursive: true });
    fs.writeFileSync(
      path.join(bin, "gh"),
      `#!/usr/bin/env bash
      case "$1 $2" in
        "repo view") echo org/repo ;;
        "pr list") echo "$*" > "${asked}"; echo '${JSON.stringify(PRS)}' ;;
        *) exit 1 ;;
      esac
      `,
      { mode: 0o755 },
    );
    fs.writeFileSync(
      path.join(bin, "gt"),
      `#!/usr/bin/env bash
      shift # --no-input
      case "$1 $2" in
        "repo view") echo org/gitea-repo ;;
        "pr list") echo '[{"number":9,"head":"feat/b","head_sha":"def","merged_at":"2026-12-26T06:00:00Z"}]' ;;
        *) exit 1 ;;
      esac
      `,
      { mode: 0o755 },
    );
    const env = { ...process.env, PATH: `${bin}:${process.env.PATH}` };
    for (const key of ["AHOO_SWARM_FORGE", "AHOO_SWARM_GH_BIN", "AHOO_SWARM_GT_BIN"]) delete env[key];
    const run = (args, more = {}) => spawnSync(forge, args, { cwd: work, env: { ...env, ...more }, encoding: "utf8" });
    const says = (args, more) => {
      const r = run(args, more);
      assert.equal(r.status, 0, `${args}: ${r.stderr}`);
      return r.stdout.trim();
    };

    assert.equal(says(["detect"]), "github", "the origin is a directory");
    assert.equal(says(["detect"], { AHOO_SWARM_FORGE: "gitea" }), "gitea");
    assert.equal(run(["detect"], { AHOO_SWARM_FORGE: "other" }).status, 64);
    assert.equal(says(["repo-slug", "github"]), "org/repo");
    assert.equal(says(["repo-slug", "gitea"]), "org/gitea-repo");
    assert.deepEqual(JSON.parse(says(["list-merged-prs", "github", "main", "7"])), PRS);
    assert.match(fs.readFileSync(asked, "utf8"), /^pr list --state merged --base main --limit 7 --json /);
    assert.deepEqual(JSON.parse(says(["list-merged-prs", "gitea", "main", "7"])), [{
      number: 9, headRefName: "feat/b", headRefOid: "def", mergedAt: "2026-12-26T06:00:00Z", commits: null, statusCheckRollup: null, files: null,
    }]);

    for (const args of [[], ["bogus"], ["forge_detect"], ["detect", "more"], ["repo-slug"], ["list-merged-prs", "github", "main"]]) {
      const r = run(args);
      assert.deepEqual([r.status, r.stdout], [64, ""], `${args}`);
      assert.match(r.stderr, /^Usage: forge\.sh detect \| repo-slug <forge> \| list-merged-prs <forge> <base> <limit>$/m, `${args}`);
    }

    // Whoever sources it keeps its own arguments and shell options.
    const script = `before=$(set +o); . "${forge}"; [ "$before" = "$(set +o)" ] || echo changed; echo "$1 $(forge_detect)"`;
    const sourced = spawnSync("/bin/bash", ["-c", script, "bash", "bogus"], { cwd: work, env, encoding: "utf8" });
    assert.deepEqual([sourced.status, sourced.stdout, sourced.stderr], [0, "bogus github\n", ""]);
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
