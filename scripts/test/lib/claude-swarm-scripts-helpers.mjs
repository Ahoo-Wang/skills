// What the files claude-swarm-scripts-*.test.mjs share. Node runs each of them in a process of its own, so each has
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
export const FINDINGS_SCHEMA = path.join(PLUGIN, "skills/claude-collab/schemas/findings.json");
const SCHEMA_SHA256 = createHash("sha256").update(fs.readFileSync(FINDINGS_SCHEMA)).digest("hex");
export const SCRIPTS = {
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

export const TMP = fs.mkdtempSync(path.join(os.tmpdir(), "claude-swarm-scripts-"));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

export const git = (cwd, ...args) =>
  execFileSync("git", ["-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", ...args], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  }).trim();

export function makeRepoWithOrigin(name) {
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

/** ship-gate.sh holds without it, but for --local-only. From then on a raw `git push` needs a token where a swarm works. */
export function installPushHook(work) {
  const r = spawnSync("python3", ["-B", "-I", "-S", CB, "install-hooks", "--cwd", work], { cwd: work, encoding: "utf8" });
  assert.equal(r.status, 0, `circuit-breaker.py install-hooks: ${r.stdout}${r.stderr}`);
}

export function makeStubBin(name, ghBody) {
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

export function recordCritic(work, baseRef, reportDir = TMP, { model = "gemini-4-neon-high", verdict = "approved", openBlocking = 0 } = {}) {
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
export function seedImplement(work, sliceId) {
  const ledger = path.join(work, ".git/collab/telemetry/runs.jsonl");
  fs.mkdirSync(path.dirname(ledger), { recursive: true });
  fs.appendFileSync(ledger, `${JSON.stringify({ role: "implement", status: "ok", slice_id: sliceId, branch: "" })}\n`);
}

/** The default slice counts as implemented already, unless `routed` is false. */
export function approve(work, file, more = {}, base = null, { record = true, defaultSlice = true, critic = true, routed = true } = {}) {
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
