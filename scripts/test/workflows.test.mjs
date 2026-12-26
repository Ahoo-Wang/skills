import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, test } from "node:test";
import { fileURLToPath } from "node:url";

const DIR = fileURLToPath(new URL("../../.github/workflows", import.meta.url));
const read = (name) => fs.readFileSync(path.join(DIR, name), "utf8");

// A tag can be moved to other code. Dependabot keeps commit and comment current.
test("every action is pinned to a commit, with its version behind it", () => {
  for (const name of fs.readdirSync(DIR)) {
    const uses = read(name).match(/^\s*(?:- )?uses:.*$/gm) ?? [];
    assert.ok(uses.length > 0, name);
    for (const line of uses) assert.match(line, /uses: [\w.-]+\/[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+$/, name);
  }
});

test("the site is deployed by a job of its own, after one that ran the tests", () => {
  const [, build, deploy] = /\n {2}build:\n([\s\S]*)\n {2}deploy:\n([\s\S]*)$/.exec(read("pages.yml"));
  assert.ok(build.indexOf("run: npm test") > 0 && build.indexOf("run: npm test") < build.indexOf("actions/upload-pages-artifact@"));
  assert.match(deploy, /^ {4}needs: build$/m);
  assert.match(deploy, /actions\/deploy-pages@/);
});

test("the whitespace check of CI names every plugin kept here", () => {
  const { local } = JSON.parse(fs.readFileSync(new URL("../../repos.json", import.meta.url), "utf8"));
  for (const entry of local) {
    const name = typeof entry === "string" ? entry : entry.name;
    assert.ok(read("ci.yml").includes(`git diff --check HEAD^1 HEAD -- plugins/${name}\n`), name);
  }
});

test("the whitespace check of CI sees what a commit adds, but leaves mirrored plugins alone", () => {
  const repo = fs.mkdtempSync(path.join(os.tmpdir(), "whitespace-"));
  after(() => fs.rmSync(repo, { recursive: true, force: true }));
  const git = (...args) => execFileSync("git", ["-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", ...args]);
  const add = (file, text) => {
    fs.mkdirSync(path.dirname(path.join(repo, file)), { recursive: true });
    fs.writeFileSync(path.join(repo, file), text);
    git("add", "-A");
    git("commit", "-qm", file);
  };
  const script = read("ci.yml").match(/git diff --check.*$/gm).join("\n");
  const check = () => spawnSync("bash", ["-e", "-c", script], { cwd: repo, encoding: "utf8" });

  git("init", "-q", "-b", "main");
  add("plugins/ahoo-agent-skills/a.md", "a\n");
  for (const [file, clean] of [["scripts/a.mjs", false], ["plugins/ahoo-agent-skills/a.md", false], ["plugins/wow-skills/a.md", true]]) {
    add(file, "trailing blank \n");
    const { status, stdout, stderr } = check();
    assert.equal(stderr, "");
    assert.equal(status === 0, clean, `${file}: ${stdout}`);
    if (!clean) assert.ok(stdout.includes(`${file}:1: trailing whitespace.`), stdout);
  }
});
