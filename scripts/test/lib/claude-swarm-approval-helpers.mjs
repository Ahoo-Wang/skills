// What the files claude-swarm-approval-*.test.mjs share. Node runs each of them in a process of its own, so each has
// its own TMP, its own counters and its own cleanup.

import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after } from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const PLUGIN = fs.realpathSync(path.join(ROOT, "plugins", "ahoo-claude-swarm"));
export const SCRIPTS = {
  claudeRun: path.join(PLUGIN, "skills/claude-collab/scripts/claude-run.sh"),
  reviewTree: path.join(PLUGIN, "skills/claude-collab/scripts/review-tree.sh"),
  cb: path.join(PLUGIN, "skills/claude-collab/scripts/circuit-breaker.py"),
  shipGate: path.join(PLUGIN, "skills/pr-delivery/scripts/ship-gate.sh"),
  hookSh: path.join(PLUGIN, "hooks/breaker-hook.sh"),
};
const SCHEMA = path.join(PLUGIN, "skills/claude-collab/schemas/findings.json");
const PY_FLAGS = ["-B", "-I", "-S"];

const TMP = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "claude-swarm-approval-")));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

const BASE_ENV = Object.fromEntries(Object.entries(process.env).filter(([k]) => !k.startsWith("AHOO_SWARM_")));
BASE_ENV.HOME = path.join(TMP, "home");
fs.mkdirSync(BASE_ENV.HOME, { recursive: true });

export const write = (file, text, mode) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text, mode ? { mode } : undefined);
};
const readJson = (file) => JSON.parse(fs.readFileSync(file, "utf8"));
export const readLines = (file) =>
  fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : [];

export const git = (cwd, ...args) =>
  execFileSync("git", ["-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", ...args], {
    encoding: "utf8",
    env: BASE_ENV,
    stdio: ["ignore", "pipe", "pipe"],
  }).trim();

export const makeFinding = (overrides = {}) => ({
  id: "B1",
  severity: "high",
  status: "open",
  evidence: "executed",
  file: "src/app.py",
  line: 1,
  title: "Null dereference",
  counterexample: "Calling f(None) raises TypeError",
  fix_guidance: "Guard against None before dereferencing",
  disposition_rationale: "",
  minor_disposition: "not_minor",
  ...overrides,
});

const CLAUDE_BIN = path.join(TMP, "bin-claude");
write(
  path.join(CLAUDE_BIN, "claude"),
  `#!/usr/bin/env bash
set -euo pipefail
cat >/dev/null || true
if [ -n "\${STUB_CLAUDE_SCRIPT:-}" ] && [ -x "\$STUB_CLAUDE_SCRIPT" ]; then
  "\$STUB_CLAUDE_SCRIPT"
fi
cat "\$STUB_CLAUDE_OUTPUT"
`,
  0o755,
);

let repoSeq = 0;
let runSeq = 0;

export class Harness {
  constructor(branch = "feat/work") {
    this.id = ++repoSeq;
    this.dir = path.join(TMP, `repo-${this.id}`);
    this.origin = path.join(this.dir, "origin.git");
    this.work = path.join(this.dir, "work");
    this.git = path.join(this.work, ".git");
    this.collab = path.join(this.git, "collab");
    this.slices = path.join(this.collab, "slices");
    this.stateDir = path.join(this.dir, "global-state");
    this.prompt = path.join(this.dir, "prompt.md");
    write(this.prompt, "Review or implement the change.\n");

    fs.mkdirSync(this.origin, { recursive: true });
    git(this.origin, "init", "--bare", "-q", "-b", "main");
    fs.mkdirSync(this.work, { recursive: true });
    git(this.work, "init", "-q", "-b", "main");
    git(this.work, "remote", "add", "origin", this.origin);
    write(
      path.join(this.work, "src/app.py"),
      "line1 = 1\nline2 = 2\nline3 = 3\nline4 = 4\nline5 = 5\nline6 = 6\nline7 = 7\nline8 = 8\n",
    );
    this.commit("init");
    git(this.work, "push", "-qu", "origin", "main");
    git(this.work, "remote", "set-head", "origin", "main");

    git(this.work, "checkout", "-qb", branch);
    write(
      path.join(this.work, "src/app.py"),
      "line1 = 1\nline2 = 2\nline3 = 3\nline4 = 4\nline5 = 5\nline6 = 6\nline7 = 7\nline8 = 80\n",
    );
    this.commit("feature change");
  }

  env(extra = {}) {
    return {
      ...BASE_ENV,
      PATH: `${CLAUDE_BIN}:${BASE_ENV.PATH}`,
      AHOO_SWARM_STATE_DIR: this.stateDir,
      AHOO_SWARM_PASS_ENV: "STUB_CLAUDE_SCRIPT,STUB_CLAUDE_OUTPUT", // what the stub of claude needs of this environment
      ...extra,
    };
  }

  commit(msg = "change") {
    git(this.work, "add", "-A");
    git(this.work, "commit", "-qm", msg);
  }

  branch() {
    return git(this.work, "branch", "--show-current");
  }

  /** Writes a contract. That of a T2 slice counts as implemented already, unless `routed` is false. */
  slice({ slice_id = "s-1", tier = "T2-localized", allowed_paths = ["**"], routed = true, ...more } = {}) {
    const file = path.join(this.slices, `${slice_id}.json`);
    write(file, JSON.stringify({ slice_id, tier, branch: this.branch(), allowed_paths, ...more }));
    if (tier === "T2-localized" && routed) {
      const ledger = path.join(this.collab, "telemetry/runs.jsonl");
      fs.mkdirSync(path.dirname(ledger), { recursive: true });
      fs.appendFileSync(ledger, `${JSON.stringify({ role: "implement", status: "ok", slice_id, branch: "" })}\n`);
    }
    return file;
  }

  cb(...args) {
    return spawnSync("python3", [...PY_FLAGS, SCRIPTS.cb, ...args], {
      cwd: this.work,
      env: this.env(),
      encoding: "utf8",
    });
  }

  runClaude(role, { cwd = this.work, args = [], structuredOutput, scriptBody, outDir } = {}) {
    const seq = ++runSeq;
    const out = outDir ?? path.join(this.collab, "runs", `r-${seq}`);
    const outJson = path.join(this.dir, `stub-out-${seq}.json`);
    const payload = {
      subtype: "success",
      is_error: false,
      total_cost_usd: 0.5,
      modelUsage: { "claude-opus-5-6": {} },
    };
    if (structuredOutput !== undefined) payload.structured_output = structuredOutput;
    write(outJson, JSON.stringify(payload));

    const extraEnv = { STUB_CLAUDE_OUTPUT: outJson };
    if (scriptBody) {
      const sh = path.join(this.dir, `stub-act-${seq}.sh`);
      write(sh, `#!/usr/bin/env bash\nset -euo pipefail\n${scriptBody}\n`, 0o755);
      extraEnv.STUB_CLAUDE_SCRIPT = sh;
    }

    const fullArgs = [role, "-C", cwd, "-p", this.prompt, "-o", out, ...args];
    if ((role === "review" || role === "rereview") && !args.includes("-s")) {
      fullArgs.push("-s", SCHEMA);
    }
    const r = spawnSync("/bin/bash", [SCRIPTS.claudeRun, ...fullArgs], {
      cwd: this.dir,
      env: this.env(extraEnv),
      encoding: "utf8",
    });
    const receiptPath = path.join(out, "receipt.json");
    const sidPath = path.join(out, "session_id");
    return {
      ...r,
      out,
      receiptPath,
      receipt: fs.existsSync(receiptPath) ? readJson(receiptPath) : null,
      sid: fs.existsSync(sidPath) ? fs.readFileSync(sidPath, "utf8").trim() : null,
    };
  }

  /** What `approval` says of HEAD, which ship-gate.sh asks only behind everything else. */
  approval(receiptPath) {
    const bound = JSON.parse(this.cb("binding", "--base", "main").stdout);
    const code = ["--tree", bound.tree, "--patch-id", bound.patch_id];
    return this.cb("approval", ...code, "--base", "main", "--receipt", receiptPath);
  }

  /** With `reviewed_files: null` the reviewer does not say at all what it has read. */
  review({ verdict = "approved", findings = [], not_checked = [], reviewed_files = ["src/app.py"], ...opts } = {}) {
    return this.runClaude("review", {
      ...opts,
      structuredOutput: {
        verdict,
        summary: verdict === "approved" ? "Looks good." : "Blocking issue found.",
        findings,
        checked_sound: ["src/app.py"],
        ...(reviewed_files === null ? {} : { reviewed_files }),
        not_checked,
      },
    });
  }

  rereview(sid, { verdict = "approved", findings = [], not_checked = [], reviewed_files = ["src/app.py"], args = [], ...opts } = {}) {
    return this.runClaude("rereview", {
      ...opts,
      args: ["-r", sid, ...args],
      structuredOutput: {
        verdict,
        summary: verdict === "approved" ? "Resolved." : "Still open.",
        findings,
        checked_sound: ["src/app.py"],
        reviewed_files,
        not_checked,
      },
    });
  }

  recordCritic({
    model = "gemini-4-neon-high",
    verdict = "approved",
    openBlocking = 0,
    reportText,
    base = "main",
    extraArgs = [],
  } = {}) {
    const seq = ++runSeq;
    const reportPath = path.join(this.dir, `critic-report-${seq}.md`);
    write(reportPath, reportText ?? `Critic review #${seq}: verified diff cleanly.\n`);
    return this.cb(
      "record-critic",
      "--model",
      model,
      "--verdict",
      verdict,
      "--open-blocking",
      String(openBlocking),
      "--report",
      reportPath,
      "--base",
      base,
      ...extraArgs,
    );
  }

  hasCriticForHead() {
    const criticsDir = path.join(this.collab, "critics");
    if (!fs.existsSync(criticsDir)) return false;
    const headTree = git(this.work, "rev-parse", "HEAD^{tree}");
    for (const name of fs.readdirSync(criticsDir)) {
      if (!name.endsWith(".json")) continue;
      try {
        const rec = readJson(path.join(criticsDir, name));
        if (rec.tree === headTree) return true;
      } catch {
        // ignore unreadable files
      }
    }
    return false;
  }

  shipGate(receiptPath, extraArgs = [], { critic = true } = {}) {
    if (critic && !this.hasCriticForHead()) {
      const dirty = git(this.work, "status", "--porcelain", "-uall");
      if (!dirty) {
        this.recordCritic();
      }
    }
    return spawnSync("/bin/bash", [SCRIPTS.shipGate, "--local-only", ...extraArgs, "main", receiptPath], {
      cwd: this.work,
      env: this.env(),
      encoding: "utf8",
    });
  }

  lastShipEvent() {
    const rows = readLines(path.join(this.collab, "telemetry/ship_events.jsonl"));
    return rows.at(-1);
  }

  hookEdit(relPath) {
    const absPath = path.join(this.work, relPath);
    const input = JSON.stringify({
      conversationId: "c-t4",
      cwd: this.work,
      workspacePaths: [this.work],
      toolCall: { name: "edit_file", args: { Path: absPath } },
    });
    const r = spawnSync("sh", [SCRIPTS.hookSh, "pre-tool-use"], {
      cwd: PLUGIN,
      env: this.env(),
      input,
      encoding: "utf8",
    });
    assert.equal(r.status, 0, r.stderr);
    return JSON.parse(r.stdout);
  }
}
