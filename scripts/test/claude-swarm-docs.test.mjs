// W3-R22-01: documentation consistency contract for plugins/ahoo-claude-swarm.
// Ensures no stale thresholds, retired profiles/modes, or role cap/limit drift against claude-run.sh.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const PLUGIN_DIR = path.join(ROOT, "plugins/ahoo-claude-swarm");
const CLAUDE_RUN = path.join(PLUGIN_DIR, "skills/claude-collab/scripts/claude-run.sh");
const CC_SKILL = path.join(PLUGIN_DIR, "skills/claude-collab/SKILL.md");
const PLUGIN_JSON = path.join(PLUGIN_DIR, ".antigravity-plugin/plugin.json");

function listMarkdownFiles(dir) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...listMarkdownFiles(full));
    else if (entry.isFile() && entry.name.endsWith(".md")) out.push(full);
  }
  return out.sort();
}

function parseRunnerRoleLimits(source) {
  const blockMatch = source.match(/case "\$ROLE" in([\s\S]*?)esac/);
  assert.ok(blockMatch, "claude-run.sh must contain a case \"$ROLE\" block");
  const roles = new Map();
  const armRe = /^\s*([a-z|]+)\)\s*([\s\S]*?);;/gm;
  for (const m of blockMatch[1].matchAll(armRe)) {
    const names = m[1].split("|").filter((n) => n !== "*");
    const body = m[2];
    const cap = body.match(/\bCAP=(\d+)\b/)?.[1];
    const limit = body.match(/\bLIMIT=([0-9]+[smhd])\b/)?.[1];
    assert.ok(cap && limit, `role arm ${m[1]} must declare CAP and LIMIT`);
    for (const name of names) roles.set(name, { cap: Number(cap), limit });
  }
  return roles;
}

describe("W3-R22-01: ahoo-claude-swarm docs alignment", () => {
  const mdFiles = listMarkdownFiles(PLUGIN_DIR);

  test("finds all plugin markdown docs and contains no stale terms or thresholds", () => {
    assert.ok(mdFiles.length >= 14, `expected >= 14 markdown docs, found ${mdFiles.length}`);

    const forbidden = [
      { label: "neon-only", re: /\bneon-only\b/i },
      { label: "P95 * 2", re: /P95\s*\*\s*2/i },
      { label: "recommended_cap_usd", re: /\brecommended_cap_usd\b/ },
      { label: "gtimeout", re: /\bgtimeout\b/ },
      { label: "stale red-test threshold (2 consecutive)", re: /\b2 consecutive\b/i },
      { label: "stale red-test threshold (4 raise)", re: /\b4 raise\b/i },
      { label: "stale red-test threshold (at 2 reds)", re: /\bat 2 reds\b/i },
      { label: "stale red-test threshold (at **2** ... direct)", re: /at \*\*2\*\*[^\n]*direct/i },
      { label: "stale red-test threshold (at **4** ... block)", re: /at \*\*4\*\*[^\n]*block/i },
      { label: "stale two timeouts stall", re: /\btwo timeouts\b/i },
      { label: "stale rereview_cache_hit < 65%", re: /rereview_cache_hit(?:_pct)?\s*<\s*65%/i },
      { label: "stale low_cache_hit_alert", re: /\blow_cache_hit_alert\b/ },
      { label: "retired profile name (balanced)", re: /\bbalanced\b/i },
      { label: "retired POLICY_PROFILES", re: /\bPOLICY_PROFILES\b/ },
      { label: "retired AHOO_SWARM_PROFILE", re: /\bAHOO_SWARM_PROFILE\b/ },
      { label: "stale manual plugin.json version bump", re: /bump `plugin\.json` `version`/i },
      { label: "stale T3/T4-only routing summary", re: /T3\/T4 production-source edit\/review routing guards/ },
    ];

    const violations = [];
    for (const file of mdFiles) {
      const rel = path.relative(ROOT, file);
      const text = fs.readFileSync(file, "utf8");
      for (const { label, re } of forbidden) {
        const match = text.match(re);
        if (match) violations.push(`${rel}: matched forbidden ${label} (${JSON.stringify(match[0])})`);
      }
    }
    assert.deepEqual(violations, []);
  });

  test("no document has the fresh final review run in parallel with the rereview", () => {
    const parallel = /in parallel with the `rereview`|`rereview`[^.\n]*`review`[^.\n]*\bin parallel\b/i;
    for (const wrong of [
      "After rework, this fresh `review` may run in parallel with the `rereview` that settles the old findings.",
      "`rereview` and the fresh final `review` go in parallel then, each in a review tree of its own.",
    ]) assert.match(wrong, parallel);
    const found = mdFiles.map((file) => [path.relative(ROOT, file), fs.readFileSync(file, "utf8").match(parallel)?.[0]]);
    assert.deepEqual(found.filter(([, match]) => match), [], "after rework the fresh `review` waits for the `rereview`, the critic, and the gates");
  });

  test("documented role caps and limits match claude-run.sh", () => {
    const runnerRoles = parseRunnerRoleLimits(fs.readFileSync(CLAUDE_RUN, "utf8"));
    assert.deepEqual(Object.fromEntries(runnerRoles), {
      architect: { cap: 40, limit: "60m" },
      implement: { cap: 40, limit: "60m" },
      review: { cap: 30, limit: "45m" },
      rereview: { cap: 25, limit: "45m" },
    });

    const skillText = fs.readFileSync(CC_SKILL, "utf8");
    for (const [role, { cap, limit }] of runnerRoles) {
      const rowRe = new RegExp(`\\|\\s*\`${role}\`[^\\n]*\\|\\s*\`\\$${cap}\`\\s*\\/\\s*\`${limit}\`\\s*\\|`);
      assert.match(
        skillText,
        rowRe,
        `claude-collab/SKILL.md table must document ${role} with $${cap} / ${limit}`,
      );
    }

    const implDoc = fs.readFileSync(path.join(PLUGIN_DIR, "skills/claude-collab/references/implement.md"), "utf8");
    assert.match(implDoc, /`\$40`\s*\/\s*`60m`/);
    const archDoc = fs.readFileSync(path.join(PLUGIN_DIR, "skills/claude-collab/references/architect.md"), "utf8");
    assert.match(archDoc, /`\$40`[^.\n]*`60m`/);
  });

  test("plugin.json description and derived README.md reflect T2-T4 routing", () => {
    const manifest = JSON.parse(fs.readFileSync(PLUGIN_JSON, "utf8"));
    assert.match(manifest.description, /T2[–-]T4 production-source edit\/review routing guards/);
    const readme = fs.readFileSync(path.join(PLUGIN_DIR, "README.md"), "utf8");
    assert.match(readme, /T2[–-]T4 production-source edit\/review routing guards/);
  });
});
