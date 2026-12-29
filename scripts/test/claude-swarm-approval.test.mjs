import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const PLUGIN = fs.realpathSync(path.join(ROOT, "plugins", "ahoo-claude-swarm"));
const SCRIPTS = {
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

const write = (file, text, mode) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text, mode ? { mode } : undefined);
};
const readJson = (file) => JSON.parse(fs.readFileSync(file, "utf8"));
const readLines = (file) =>
  fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : [];

const git = (cwd, ...args) =>
  execFileSync("git", ["-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", ...args], {
    encoding: "utf8",
    env: BASE_ENV,
    stdio: ["ignore", "pipe", "pipe"],
  }).trim();

const makeFinding = (overrides = {}) => ({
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

class Harness {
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

describe("Wave 1 R1 — receipt authenticity, base ancestry, verdict shopping, and findings ledger", () => {
  test("R1-01: partial diff review (-M HEAD^) is rejected with partial_diff", () => {
    const h = new Harness("feat/r1-01");
    h.slice();
    write(path.join(h.work, "src/second.py"), "y = 2\n");
    h.commit("second commit");

    const rev = h.review({ args: ["-M", "HEAD^"] });
    assert.equal(rev.status, 0, rev.stderr);

    const gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /partial_diff/);
    assert.equal(h.lastShipEvent().detail, "partial_diff");
  });

  test("R1-02: verdict shopping on the same tree holds with review_disagreement", () => {
    const h = new Harness("feat/r1-02");
    h.slice();

    const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding()] });
    assert.equal(r1.status, 0, r1.stderr);

    const r2 = h.review({ verdict: "approved", findings: [] });
    assert.equal(r2.status, 0, r2.stderr);

    const gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /review_disagreement/);
    assert.equal(h.lastShipEvent().detail, "review_disagreement");
  });

  test("R1-03: verdict shopping after renaming the branch still holds with review_disagreement", () => {
    const h = new Harness("feat/r1-03-old");
    h.slice();

    const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding()] });
    assert.equal(r1.status, 0, r1.stderr);

    git(h.work, "branch", "-m", "feat/r1-03-new");
    h.slice({ slice_id: "s-2" });

    const r2 = h.review({ verdict: "approved", findings: [] });
    assert.equal(r2.status, 0, r2.stderr);

    const gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /review_disagreement/);
    assert.equal(h.lastShipEvent().detail, "review_disagreement");
  });

  test("R1-04: omitting a prior blocker in round 2 holds with open_findings", () => {
    const h = new Harness("feat/r1-04");
    h.slice();

    const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
    assert.equal(r1.status, 0, r1.stderr);

    write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 81\n");
    h.commit("attempt fix");

    const r2 = h.rereview(r1.sid, { verdict: "approved", findings: [] });
    assert.equal(r2.status, 0, r2.stderr);
    assert.match(r2.stderr, /REVIEW_NOT_SETTLED/);

    const gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /open_findings/);
    assert.equal(h.lastShipEvent().detail, "open_findings");
  });

  test("R1-05: downgrading high to minor without rationale holds with open_findings", () => {
    const h = new Harness("feat/r1-05");
    h.slice();

    const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1", severity: "high" })] });
    assert.equal(r1.status, 0, r1.stderr);

    const r2 = h.rereview(r1.sid, {
      verdict: "approved",
      findings: [makeFinding({ id: "B1", severity: "minor", status: "open", disposition_rationale: "" })],
    });
    assert.equal(r2.status, 0, r2.stderr);
    assert.match(r2.stderr, /REVIEW_NOT_SETTLED/);

    const gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /open_findings/);
    assert.equal(h.lastShipEvent().detail, "open_findings");
  });

  test("R1-06: marking a finding fixed on unchanged code holds with open_findings", () => {
    const h = new Harness("feat/r1-06");
    h.slice();

    const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
    assert.equal(r1.status, 0, r1.stderr);

    const r2 = h.rereview(r1.sid, {
      verdict: "approved",
      findings: [
        makeFinding({
          id: "B1",
          status: "fixed",
          evidence: "executed",
          disposition_rationale: "Claimed fixed without any commit changing the reviewed tree.",
        }),
      ],
    });
    assert.equal(r2.status, 0, r2.stderr);
    assert.match(r2.stderr, /REVIEW_NOT_SETTLED/);

    const gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /open_findings/);
    assert.equal(h.lastShipEvent().detail, "open_findings");
  });

  test("R1-07: a foreign session withdrawing another session's finding holds (review_disagreement on same tree, open_findings on new tree)", () => {
    const h = new Harness("feat/r1-07");
    h.slice();

    const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
    assert.equal(r1.status, 0, r1.stderr);

    // Same tree: fresh reviewer tries to withdraw session 1's blocker -> review_disagreement
    const r2 = h.review({
      verdict: "approved",
      findings: [
        makeFinding({
          id: "B1",
          status: "withdrawn",
          evidence: "traced",
          disposition_rationale: "Second reviewer claims the first reviewer's blocker was not applicable.",
        }),
      ],
    });
    assert.equal(r2.status, 0, r2.stderr);
    let gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /review_disagreement/);
    assert.equal(h.lastShipEvent().detail, "review_disagreement");

    // New tree: fresh reviewer still cannot withdraw session 1's finding -> open_findings
    write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 82\n");
    h.commit("unrelated tweak");
    const r3 = h.review({
      verdict: "approved",
      findings: [
        makeFinding({
          id: "B1",
          status: "withdrawn",
          evidence: "traced",
          disposition_rationale: "Foreign session tries to withdraw original finding on a new commit.",
        }),
      ],
    });
    assert.equal(r3.status, 0, r3.stderr);
    gate = h.shipGate(r3.receiptPath);
    assert.equal(gate.status, 75, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /open_findings/);
  });

  test("R1-08: material=true in not_checked is rejected with material_unchecked", () => {
    const h = new Harness("feat/r1-08");
    h.slice();

    const rev = h.review({
      verdict: "approved",
      findings: [],
      not_checked: [{ surface: "authz boundary", material: true, reason: "Ran out of time" }],
    });
    assert.equal(rev.status, 0, rev.stderr);
    assert.equal(rev.receipt.not_checked_material, 1);

    const gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /material_unchecked/);
    assert.equal(h.lastShipEvent().detail, "material_unchecked");
  });

  test("R1-09: forged six-field receipt and edited real receipt are both rejected", () => {
    const h = new Harness("feat/r1-09");
    h.slice();

    // 1. Forged six-field v1 receipt
    const tree = git(h.work, "rev-parse", "HEAD^{tree}");
    const forged = path.join(h.dir, "forged.json");
    write(forged, JSON.stringify({ role: "review", status: "ok", verdict: "approved", open_blocking: 0, tree, patch_id: "fake" }));
    let gate = h.shipGate(forged);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /receipt_version/);

    // 2. Real recorded receipt tampered after recording
    const real = h.review();
    assert.equal(real.status, 0, real.stderr);
    const tampered = path.join(h.dir, "tampered.json");
    const edited = { ...real.receipt, open_minor: 99 };
    write(tampered, JSON.stringify(edited));
    gate = h.shipGate(tampered);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /unrecorded_receipt/);
    assert.equal(h.lastShipEvent().detail, "unrecorded_receipt");
  });

  test("R1-13: legitimate controls all ship (clean approval, fixed on new code, withdrawn by own reviewer, immaterial unchecked, pure rebase)", () => {
    // 1. Clean approval + immaterial not_checked
    {
      const h = new Harness("feat/r1-13-clean");
      h.slice();
      const rev = h.review({
        verdict: "approved",
        findings: [],
        not_checked: [{ surface: "code formatting", material: false, reason: "Checked separately by formatter." }],
      });
      assert.equal(rev.status, 0, rev.stderr);
      assert.equal(rev.receipt.not_checked_count, 1);
      assert.equal(rev.receipt.not_checked_material, 0);
      const gate = h.shipGate(rev.receiptPath);
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }

    // 2. Blocker fixed on new code by rereview with executed evidence and rationale
    {
      const h = new Harness("feat/r1-13-fixed");
      h.slice();
      const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
      assert.equal(r1.status, 0, r1.stderr);

      write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 88\n");
      h.commit("fix B1");

      const r2 = h.rereview(r1.sid, {
        verdict: "approved",
        findings: [
          makeFinding({
            id: "B1",
            status: "fixed",
            evidence: "executed",
            disposition_rationale: "Verified guard handles None and executed unit probe cleanly.",
          }),
        ],
      });
      assert.equal(r2.status, 0, r2.stderr);
      // Wave 2 R4: resumed approval after a block holds until a fresh review approves the same tree
      const held = h.shipGate(r2.receiptPath);
      assert.equal(held.status, 75, held.stdout + held.stderr);
      assert.match(held.stdout, /fresh_review_required/);

      const r3 = h.review({ verdict: "approved", findings: [] });
      assert.equal(r3.status, 0, r3.stderr);
      const gate = h.shipGate(r3.receiptPath);
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }

    // 3. Blocker withdrawn by its own reviewer on the same tree with traced evidence and rationale
    {
      const h = new Harness("feat/r1-13-withdrawn");
      h.slice();
      const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
      assert.equal(r1.status, 0, r1.stderr);

      const r2 = h.rereview(r1.sid, {
        verdict: "approved",
        findings: [
          makeFinding({
            id: "B1",
            status: "withdrawn",
            evidence: "traced",
            disposition_rationale: "Traced all callers; input is validated non-null at entry point.",
          }),
        ],
      });
      assert.equal(r2.status, 0, r2.stderr);
      // Wave 2 R4: resumed approval after a block holds until a fresh review approves the same tree
      const held = h.shipGate(r2.receiptPath);
      assert.equal(held.status, 75, held.stdout + held.stderr);
      assert.match(held.stdout, /fresh_review_required/);

      const r3 = h.review({ verdict: "approved", findings: [] });
      assert.equal(r3.status, 0, r3.stderr);
      const gate = h.shipGate(r3.receiptPath);
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }

    // 4. Pure rebase onto moved origin/main changes tree while preserving verbatim patch_id
    {
      const h = new Harness("feat/r1-13-rebase");
      h.slice();
      const rev = h.review();
      assert.equal(rev.status, 0, rev.stderr);

      git(h.work, "checkout", "-q", "main");
      write(path.join(h.work, "README.md"), "upstream docs\n");
      h.commit("move main");
      git(h.work, "push", "-q", "origin", "main");

      git(h.work, "checkout", "-q", "feat/r1-13-rebase");
      git(h.work, "rebase", "-q", "origin/main");

      assert.notEqual(git(h.work, "rev-parse", "HEAD^{tree}"), rev.receipt.tree);
      const gate = h.shipGate(rev.receiptPath);
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }
  });
});

describe("Wave 1 R2 — tree-bound acceptance gate evidence and base movement", () => {
  test("R2-01: missing gate, untyped test -- true, and red gate all reject with missing_gate_evidence", () => {
    const h = new Harness("feat/r2-01");
    h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "import sys; sys.exit(0)"] }] });

    const rev = h.review();
    assert.equal(rev.status, 0, rev.stderr);

    // 1. Gate never ran
    let gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /missing_gate_evidence/);
    assert.match(gate.stderr, /reason=missing/);

    // 2. Only `test -- true` ran (never writes gate evidence)
    assert.equal(h.cb("test", "--", "true").status, 0);
    gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /reason=missing/);

    // 3. Red gate overwrites / records failed evidence
    h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "import sys; sys.exit(1)"] }] });
    assert.equal(h.cb("test", "--gate", "unit").status, 1);
    gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /reason=failed/);
  });

  test("R2-02: dirty tree, stale tree, and redefined gate are all rejected", () => {
    const h = new Harness("feat/r2-02");
    h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('ok')"] }] });

    // 1. Gate ran on dirty tree -> skipped, no evidence
    write(path.join(h.work, "untracked.tmp"), "dirty\n");
    const dirtyRun = h.cb("test", "--gate", "unit");
    assert.equal(dirtyRun.status, 0);
    assert.match(dirtyRun.stderr, /GATE_EVIDENCE_SKIPPED.*dirty_tree/);
    fs.rmSync(path.join(h.work, "untracked.tmp"));

    const r1 = h.review();
    assert.equal(r1.status, 0, r1.stderr);
    let gate = h.shipGate(r1.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /reason=missing/);

    // 2. Gate passes on clean tree, then a new commit advances tree -> stale tree rejected
    assert.equal(h.cb("test", "--gate", "unit").status, 0);
    assert.equal(h.shipGate(r1.receiptPath).status, 0);

    write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 90\n");
    h.commit("new tree after gate");
    const r2 = h.rereview(r1.sid);
    assert.equal(r2.status, 0, r2.stderr);
    gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /reason=missing/);

    // 3. Gate passes on new tree, then slice.json redefines the gate command -> stale_command
    assert.equal(h.cb("test", "--gate", "unit").status, 0);
    h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('redefined')"] }] });
    gate = h.shipGate(r2.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /reason=stale_command/);
    assert.equal(h.lastShipEvent().detail, "stale_command");
  });

  test("R2-03: base moved in a disjoint file still ships with existing tree evidence", () => {
    const h = new Harness("feat/r2-03");
    h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('ok')"] }] });

    assert.equal(h.cb("test", "--gate", "unit").status, 0);
    const rev = h.review();
    assert.equal(rev.status, 0, rev.stderr);

    // Move main on an unrelated file
    git(h.work, "checkout", "-q", "main");
    write(path.join(h.work, "docs/notes.md"), "disjoint change\n");
    h.commit("disjoint main commit");
    git(h.work, "push", "-q", "origin", "main");
    git(h.work, "checkout", "-q", "feat/r2-03");

    const gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 0, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /SHIP_GATE_OK/);
  });

  test("R2-04: base moved in the same file requires merged-tree evidence (via --merged with HEAD unmoved, or via rebase and rerun)", () => {
    // Path A: --merged with HEAD unmoved
    {
      const h = new Harness("feat/r2-04-merged");
      h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('ok')"] }] });

      assert.equal(h.cb("test", "--gate", "unit").status, 0);
      const rev = h.review();
      assert.equal(rev.status, 0, rev.stderr);
      const headBefore = git(h.work, "rev-parse", "HEAD");

      // Move main at line 1 of src/app.py (branch modified line 8 -> clean merge-tree, same file touched)
      git(h.work, "checkout", "-q", "main");
      write(
        path.join(h.work, "src/app.py"),
        "line1 = 100\nline2 = 2\nline3 = 3\nline4 = 4\nline5 = 5\nline6 = 6\nline7 = 7\nline8 = 8\n",
      );
      h.commit("main touches line1 of app.py");
      git(h.work, "push", "-q", "origin", "main");
      git(h.work, "checkout", "-q", "feat/r2-04-merged");

      let gate = h.shipGate(rev.receiptPath);
      assert.equal(gate.status, 1, gate.stdout + gate.stderr);
      assert.match(gate.stderr, /needs_merged_tree/);
      assert.equal(h.lastShipEvent().detail, "needs_merged_tree");

      // Satisfy merged-tree evidence without moving HEAD
      const mergedRun = h.cb("test", "--gate", "unit", "--merged", "--base", "origin/main");
      assert.equal(mergedRun.status, 0, mergedRun.stdout + mergedRun.stderr);
      assert.equal(git(h.work, "rev-parse", "HEAD"), headBefore);

      gate = h.shipGate(rev.receiptPath);
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }

    // Path B: rebase onto moved base and rerun gate on the new tree
    {
      const h = new Harness("feat/r2-04-rebase");
      h.slice({ acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('ok')"] }] });

      assert.equal(h.cb("test", "--gate", "unit").status, 0);
      const rev = h.review();
      assert.equal(rev.status, 0, rev.stderr);

      git(h.work, "checkout", "-q", "main");
      write(
        path.join(h.work, "src/app.py"),
        "line1 = 200\nline2 = 2\nline3 = 3\nline4 = 4\nline5 = 5\nline6 = 6\nline7 = 7\nline8 = 8\n",
      );
      h.commit("main touches line1 of app.py");
      git(h.work, "push", "-q", "origin", "main");
      git(h.work, "checkout", "-q", "feat/r2-04-rebase");

      let gate = h.shipGate(rev.receiptPath);
      assert.equal(gate.status, 1, gate.stdout + gate.stderr);
      assert.match(gate.stderr, /needs_merged_tree/);

      git(h.work, "rebase", "-q", "origin/main");
      assert.equal(h.cb("test", "--gate", "unit").status, 0);

      gate = h.shipGate(rev.receiptPath);
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }
  });
});

describe("Wave 1 R3 — full T4 lifecycle (architect_routing -> tier_routing -> implement -> review -> ship)", () => {
  test("R3-04: T4 enforces architect_routing, then tier_routing, then unlocks edits, review, and ship", () => {
    const h = new Harness("feat/r3-04-t4");
    // Reset feat/r3-04-t4 back to main so we trace from the very first edit
    git(h.work, "reset", "--hard", "origin/main");

    const sliceFile = h.slice({
      slice_id: "s-t4",
      tier: "T4-high-risk",
      allowed_paths: ["src/**"],
      acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('t4-ok')"] }],
    });

    // 1. Production edit before architect -> denied with architect_routing
    let ans = h.hookEdit("src/app.py");
    assert.equal(ans.decision, "deny");
    assert.match(ans.reason, /architect_routing/);
    assert.match(ans.reason, /required_action=architect/);

    // Also implement before architect is refused (76)
    const implBlocked = h.runClaude("implement", { args: ["-l", sliceFile] });
    assert.equal(implBlocked.status, 76, implBlocked.stdout + implBlocked.stderr);
    assert.match(implBlocked.stderr, /architect_routing/);

    // 2. Run architect -> succeeds
    const arch = h.runClaude("architect", { args: ["-S", "s-t4"] });
    assert.equal(arch.status, 0, arch.stdout + arch.stderr);

    // 3. Production edit after architect but before implement -> denied with tier_routing
    ans = h.hookEdit("src/app.py");
    assert.equal(ans.decision, "deny");
    assert.match(ans.reason, /tier_routing/);
    assert.match(ans.reason, /required_action=implement/);

    // Test-file edit is allowed (Red-Before-Fix)
    assert.deepEqual(h.hookEdit("tests/test_app.py"), {});

    // 4. Run implement -> modifies src/app.py in scope and succeeds
    const impl = h.runClaude("implement", {
      args: ["-l", sliceFile],
      scriptBody: `printf 'line1 = 1\\nline8 = 42\\n' > src/app.py`,
    });
    assert.equal(impl.status, 0, impl.stdout + impl.stderr);

    // 5. Production edit after implement -> free
    assert.deepEqual(h.hookEdit("src/app.py"), {});
    h.commit("t4 implementation");

    // 6. Gate evidence -> review -> ship
    assert.equal(h.cb("test", "--gate", "unit").status, 0);
    const rev = h.review();
    assert.equal(rev.status, 0, rev.stderr);

    const gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 0, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /SHIP_GATE_OK/);
  });
});

describe("Wave 1 R13 — isolated blind review tree across two rounds and ship from author worktree", () => {
  test("R13-05: two review rounds in an isolated review tree keep state in author repo and ship cleanly", () => {
    const h = new Harness("feat/r13-05");
    h.slice({
      slice_id: "s-iso",
      tier: "T2-localized",
      acceptance_gates: [{ id: "unit", argv: ["python3", "-c", "print('iso-ok')"] }],
    });

    const reviewWt = path.join(h.dir, "review-wt");

    // Round 1: build isolated review tree and return a blocking finding
    let rt = spawnSync("/bin/bash", [SCRIPTS.reviewTree, h.work, "origin/main", reviewWt], {
      env: h.env(),
      encoding: "utf8",
    });
    assert.equal(rt.status, 0, rt.stdout + rt.stderr);
    assert.ok(fs.existsSync(path.join(reviewWt, ".git/collab-gitdir")));

    const r1 = h.review({
      cwd: reviewWt,
      verdict: "changes_requested",
      findings: [makeFinding({ id: "B1" })],
      outDir: path.join(h.collab, "runs/iso-r1"),
    });
    assert.equal(r1.status, 0, r1.stderr);
    assert.equal(r1.receipt.receipt_version, 2);
    assert.equal(r1.receipt.independence, "fresh");
    assert.equal(r1.receipt.session_origin_role, "review");
    assert.equal(r1.receipt.branch, "feat/r13-05");

    // State was written into the AUTHOR repository, not inside the isolated review tree
    assert.ok(!fs.existsSync(path.join(reviewWt, ".git/collab")));
    const breakerFiles = fs.readdirSync(path.join(h.collab, "breakers")).filter((n) => n.endsWith(".json"));
    assert.ok(breakerFiles.length > 0);

    // Author fixes code in author worktree, commits, and runs acceptance gate
    write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 999\n");
    h.commit("author fixes B1");
    assert.equal(h.cb("test", "--gate", "unit").status, 0);

    // Rebuild isolated review tree at the exact same path for Round 2
    rt = spawnSync("/bin/bash", [SCRIPTS.reviewTree, h.work, "origin/main", reviewWt], {
      env: h.env(),
      encoding: "utf8",
    });
    assert.equal(rt.status, 0, rt.stdout + rt.stderr);

    const r2 = h.rereview(r1.sid, {
      cwd: reviewWt,
      verdict: "approved",
      findings: [
        makeFinding({
          id: "B1",
          status: "fixed",
          evidence: "executed",
          disposition_rationale: "Re-ran probe on updated commit; None input is now safely guarded.",
        }),
      ],
      outDir: path.join(h.collab, "runs/iso-r2"),
    });
    assert.equal(r2.status, 0, r2.stderr);
    assert.equal(r2.receipt.receipt_version, 2);
    assert.equal(r2.receipt.independence, "resumed");
    assert.equal(r2.receipt.session_origin_role, "review");

    // Wave 2 R4: resumed approval after a block holds until a fresh review approves the same tree
    const held = h.shipGate(r2.receiptPath);
    assert.equal(held.status, 75, held.stdout + held.stderr);
    assert.match(held.stdout, /fresh_review_required/);

    const r3 = h.review({
      cwd: reviewWt,
      verdict: "approved",
      findings: [],
      outDir: path.join(h.collab, "runs/iso-r3"),
    });
    assert.equal(r3.status, 0, r3.stderr);
    assert.equal(r3.receipt.independence, "fresh");

    // Ship from the author worktree using the fresh review receipt
    const gate = h.shipGate(r3.receiptPath);
    assert.equal(gate.status, 0, gate.stdout + gate.stderr);
    assert.match(gate.stdout, /SHIP_GATE_OK/);

    // Verify telemetry runs live in the author repo, behind the implement run that slice() has put there
    const runs = readLines(path.join(h.collab, "telemetry/runs.jsonl")).filter((x) => x.role !== "implement");
    assert.equal(runs.length, 3);
    assert.deepEqual(
      runs.map((x) => x.role),
      ["review", "rereview", "review"],
    );
  });
});

describe("Wave 1 R1 — end-to-end regressions (F-04/N1 branch rename + edit, F-07/N2 disjoint merged failure)", () => {
  test("F-04 & N1: open findings still hold after branch rename + 1-byte edit (both same slice and new slice on ancestor commit)", () => {
    const h = new Harness("feat/r1-n1-old");
    h.slice({
      slice_id: "s-n1",
      tier: "T2-localized",
      acceptance_gates: [{ id: "unit", argv: ["true"] }],
    });

    // Round 1 on feat/r1-n1-old blocks with F-01
    const r1 = h.review({
      verdict: "changes_requested",
      findings: [makeFinding({ id: "F-01" })],
    });
    assert.equal(r1.status, 0, r1.stderr);

    // Rename branch, re-point slice, make 1-byte comment edit, pass gate, fresh approval omitting F-01
    git(h.work, "branch", "-m", "feat/r1-n1-new");
    h.slice({
      slice_id: "s-n1",
      tier: "T2-localized",
      acceptance_gates: [{ id: "unit", argv: ["true"] }],
    });
    write(path.join(h.work, "src/app.py"), "line1 = 1\n# 1-byte edit\nline8 = 8\n");
    h.commit("trivial edit after rename");
    assert.equal(h.cb("test", "--gate", "unit").status, 0);

    const r2 = h.review({ verdict: "approved", findings: [] });
    assert.equal(r2.status, 0, r2.stderr);

    const g1 = h.shipGate(r2.receiptPath);
    assert.equal(g1.status, 75, g1.stdout + g1.stderr);
    assert.match(g1.stdout, /HOLD: open_findings/);

    // Even switching to a brand-new branch and brand-new slice ID on top of the ancestor commit still holds via head_sha ancestry!
    git(h.work, "checkout", "-qb", "feat/r1-n1-brand-new");
    fs.rmSync(path.join(h.collab, "slices/s-n1.json"));
    h.slice({
      slice_id: "s-brand-new",
      tier: "T2-localized",
      acceptance_gates: [{ id: "unit", argv: ["true"] }],
    });
    write(path.join(h.work, "src/app.py"), "line1 = 1\n# another 1-byte edit\nline8 = 8\n");
    h.commit("second trivial edit");
    assert.equal(h.cb("test", "--gate", "unit").status, 0);

    const r3 = h.review({ verdict: "approved", findings: [] });
    assert.equal(r3.status, 0, r3.stderr);

    const g2 = h.shipGate(r3.receiptPath);
    assert.equal(g2.status, 75, g2.stdout + g2.stderr);
    assert.match(g2.stdout, /HOLD: open_findings/);
  });

  test("F-07 & N2: disjoint base movement rejects when --merged gate failed even though HEAD passed", () => {
    const h = new Harness("feat/r1-n2");
    write(path.join(h.work, "src/compat.txt"), "1\n");
    h.commit("add compat file on branch");
    // Ensure main has compat.txt=1 initially
    git(h.work, "checkout", "-q", "main");
    write(path.join(h.work, "src/other.txt"), "1\n");
    h.commit("add other.txt=1 on main");
    git(h.work, "push", "-q", "origin", "main");
    git(h.work, "checkout", "-q", "feat/r1-n2");
    git(h.work, "rebase", "-q", "origin/main");

    h.slice({
      slice_id: "s-n2",
      tier: "T2-localized",
      acceptance_gates: [{ id: "compat", argv: ["python3", "-c", "assert open('src/other.txt').read().strip() == '1'"] }],
    });
    assert.equal(h.cb("test", "--gate", "compat").status, 0);
    const rev = h.review();
    assert.equal(rev.status, 0, rev.stderr);

    // Advance main in disjoint file src/other.txt -> "2"
    git(h.work, "checkout", "-q", "main");
    write(path.join(h.work, "src/other.txt"), "2\n");
    h.commit("advance disjoint other.txt=2 on main");
    git(h.work, "push", "-q", "origin", "main");
    git(h.work, "checkout", "-q", "feat/r1-n2");

    // Run --merged gate -> fails with exit 1
    const mergedRun = h.cb("test", "--gate", "compat", "--merged", "--base", "origin/main");
    assert.equal(mergedRun.status, 1);

    // ship-gate.sh must reject with reason=failed despite HEAD passing earlier
    const gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stderr, /MISSING_GATE_EVIDENCE gate=compat reason=failed/);
    assert.equal(h.lastShipEvent().detail, "failed");
  });
});

describe("Wave 2 R4 — end-to-end dual-model critic & tiered fresh review through ship-gate.sh", () => {
  test("R4-01 & R4-02: T1 needs no critic; T2 and T3 require critic", () => {
    // T1: fresh R1 approval with NO critic ships with 1 Opus review
    {
      const h = new Harness("feat/w2-r4-01-t1");
      h.slice({ slice_id: "s-t1", tier: "T1-trivial" });
      const rev = h.review();
      assert.equal(rev.status, 0, rev.stderr);
      const gate = h.shipGate(rev.receiptPath, [], { critic: false });
      assert.equal(gate.status, 0, gate.stdout + gate.stderr);
      assert.match(gate.stdout, /SHIP_GATE_OK/);
    }

    // T2 without critic -> HOLD critic_missing; with critic -> APPROVED
    {
      const h = new Harness("feat/w2-r4-02-t2");
      h.slice({ slice_id: "s-t2", tier: "T2-localized" });
      const rev = h.review();
      assert.equal(rev.status, 0, rev.stderr);

      const held = h.shipGate(rev.receiptPath, [], { critic: false });
      assert.equal(held.status, 75, held.stdout + held.stderr);
      assert.match(held.stdout, /critic_missing/);

      const ok = h.shipGate(rev.receiptPath, [], { critic: true });
      assert.equal(ok.status, 0, ok.stdout + ok.stderr);
      assert.match(ok.stdout, /SHIP_GATE_OK/);
    }

    // T3 without critic -> HOLD critic_missing; with critic -> APPROVED (1 fresh Opus review)
    {
      const h = new Harness("feat/w2-r4-02-t3");
      const sf = h.slice({
        slice_id: "s-t3",
        tier: "T3-cross-file",
        acceptance_gates: [{ id: "unit", argv: ["true"] }],
      });
      assert.equal(h.runClaude("implement", { args: ["-l", sf] }).status, 0);
      assert.equal(h.cb("test", "--gate", "unit").status, 0);
      const rev = h.review();
      assert.equal(rev.status, 0, rev.stderr);

      const held = h.shipGate(rev.receiptPath, [], { critic: false });
      assert.equal(held.status, 75, held.stdout + held.stderr);
      assert.match(held.stdout, /critic_missing/);

      const ok = h.shipGate(rev.receiptPath, [], { critic: true });
      assert.equal(ok.status, 0, ok.stdout + ok.stderr);
      assert.match(ok.stdout, /SHIP_GATE_OK/);
    }
  });

  test("R4-07, R4-08, R4-09: trivial commit after rework still requires fresh review, and fresh review never hides open_findings", () => {
    // R4-09: fresh review omitting an open finding -> HOLD open_findings
    {
      const h = new Harness("feat/w2-r4-09");
      h.slice({ slice_id: "s-1", tier: "T2-localized" });
      const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
      assert.equal(r1.status, 0, r1.stderr);
      write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 88\n");
      h.commit("fix B1");

      const sneakyFresh = h.review({ verdict: "approved", findings: [] });
      assert.equal(sneakyFresh.status, 0, sneakyFresh.stderr);
      const heldOpen = h.shipGate(sneakyFresh.receiptPath);
      assert.equal(heldOpen.status, 75, heldOpen.stdout + heldOpen.stderr);
      assert.match(heldOpen.stdout, /open_findings/);
    }

    // R4-07 & R4-08: blocked -> fixed -> resumed approval -> fresh_review_required; trivial commit + resumed -> still held; fresh -> OK
    {
      const h = new Harness("feat/w2-r4-07");
      h.slice({ slice_id: "s-1", tier: "T2-localized" });

      const r1 = h.review({ verdict: "changes_requested", findings: [makeFinding({ id: "B1" })] });
      assert.equal(r1.status, 0, r1.stderr);

      write(path.join(h.work, "src/app.py"), "line1 = 1\nline8 = 88\n");
      h.commit("fix B1");

      // Original reviewer settles B1 via rereview -> HOLD fresh_review_required
      const r2 = h.rereview(r1.sid, {
        verdict: "approved",
        findings: [
          makeFinding({
            id: "B1",
            status: "fixed",
            evidence: "executed",
            disposition_rationale: "Verified guard handles None and executed unit probe cleanly.",
          }),
        ],
      });
      assert.equal(r2.status, 0, r2.stderr);
      const heldFresh1 = h.shipGate(r2.receiptPath);
      assert.equal(heldFresh1.status, 75, heldFresh1.stdout + heldFresh1.stderr);
      assert.match(heldFresh1.stdout, /fresh_review_required/);

      // R4-08: trivial commit + another resumed approval -> STILL fresh_review_required
      write(path.join(h.work, "src/app.py"), "line1 = 1\n# trivial\nline8 = 88\n");
      h.commit("trivial tweak");
      const r3 = h.rereview(r1.sid, { verdict: "approved", findings: [] });
      assert.equal(r3.status, 0, r3.stderr);
      const heldFresh2 = h.shipGate(r3.receiptPath);
      assert.equal(heldFresh2.status, 75, heldFresh2.stdout + heldFresh2.stderr);
      assert.match(heldFresh2.stdout, /fresh_review_required/);

      // Fresh review on same tree -> APPROVED
      const r4 = h.review({ verdict: "approved", findings: [] });
      assert.equal(r4.status, 0, r4.stderr);
      const ok = h.shipGate(r4.receiptPath);
      assert.equal(ok.status, 0, ok.stdout + ok.stderr);
      assert.match(ok.stdout, /SHIP_GATE_OK/);
    }
  });
});

describe("Wave 3 R10 & R14 — the lowest tier of a change, and what a review has to say before it ships", () => {
  test("W3-R10-04: a T2 slice that changes a workflow is shipped as T3, with a critic and a gate", () => {
    const h = new Harness("feat/w3-r10-04");
    const file = h.slice();
    write(path.join(h.work, ".github/workflows/ci.yml"), "on: push\n");
    h.commit("add a workflow");
    const rev = h.review({ reviewed_files: ["src/app.py", ".github/workflows/ci.yml"] });
    assert.equal(rev.status, 0, rev.stderr);

    const held = h.approval(rev.receiptPath);
    assert.equal(held.status, 75, held.stdout + held.stderr);
    assert.match(held.stdout, /^HOLD: critic_missing a T3 change /);

    const evidence = h.cb("evidence", "--base", "main", "--slice-file", file);
    assert.equal(evidence.status, 1, evidence.stdout + evidence.stderr);
    assert.match(evidence.stdout, /^MISSING_GATE_EVIDENCE gate=- reason=missing_gates .*slice=s-1$/m);
    const gate = h.shipGate(rev.receiptPath);
    assert.equal(gate.status, 1, gate.stdout + gate.stderr);
    assert.match(gate.stdout + gate.stderr, /missing_gates/);

    // One gate is enough, of whichever slice.
    h.slice({ acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    const other = h.slice({ slice_id: "s-2", tier: "T1-trivial" });
    assert.equal(h.cb("test", "--gate", "unit", "--slice", "s-1").status, 0);
    const proven = h.cb("evidence", "--base", "main", "--slice-file", file, "--slice-file", other);
    assert.equal(proven.status, 0, proven.stdout + proven.stderr);
  });

  test("W3-R14-01: a reviewer who lists no file has approved nothing, unless there was none", () => {
    const listed = (reviewed_files) => {
      const h = new Harness("feat/w3-r14-01");
      h.slice();
      const rev = h.review({ reviewed_files });
      return [h.approval(rev.receiptPath), h.shipGate(rev.receiptPath)];
    };
    for (const r of listed([])) assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(listed([])[0].stdout, /^REJECT: reviewed_files_missing /);
    for (const r of listed(null)) assert.equal(r.status, 1, r.stdout + r.stderr);

    const empty = new Harness("feat/w3-r14-01-empty");
    git(empty.work, "reset", "-q", "--hard", "origin/main");
    empty.slice();
    const rev = empty.review({ reviewed_files: [] });
    assert.equal(rev.receipt.patch_id, "empty");
    const r = empty.approval(rev.receiptPath);
    assert.doesNotMatch(r.stdout, /reviewed_files_missing/);
  });

  test("W3-R14-02: an open minor finding needs a decision and its reason", () => {
    const minor = (overrides) => makeFinding({ id: "M1", severity: "minor", title: "Unclear name", ...overrides });
    const ship = (branch, findings) => {
      const h = new Harness(branch);
      h.slice();
      const rev = h.review({ findings });
      assert.equal(rev.status, 0, rev.stderr);
      return h.shipGate(rev.receiptPath);
    };
    for (const [n, open] of [minor(), minor({ minor_disposition: "accept", disposition_rationale: "fine" })].entries()) {
      const held = ship(`feat/w3-r14-02-${n}`, [open]);
      assert.equal(held.status, 75, held.stdout + held.stderr);
      assert.match(held.stdout, /minor_undisposed/);
    }
    const reason = "Only a local variable, and the next refactoring of this module renames it.";
    const ok = ship("feat/w3-r14-02-ok", [minor({ minor_disposition: "accept", disposition_rationale: reason })]);
    assert.equal(ok.status, 0, ok.stdout + ok.stderr);
    assert.match(ok.stdout, /SHIP_GATE_OK/);
  });

  test("W3-R14-03: what is only suspected is looked into before it ships", () => {
    const h = new Harness("feat/w3-r14-03");
    h.slice();
    const suspected = makeFinding({
      id: "M1",
      severity: "minor",
      evidence: "suspected",
      minor_disposition: "accept",
      disposition_rationale: "Could not be reproduced with the inputs that are known here.",
    });
    const rev = h.review({ findings: [suspected] });
    assert.equal(rev.status, 0, rev.stderr);
    const held = h.shipGate(rev.receiptPath);
    assert.equal(held.status, 75, held.stdout + held.stderr);
    assert.match(held.stdout, /suspected_open/);
  });
});
