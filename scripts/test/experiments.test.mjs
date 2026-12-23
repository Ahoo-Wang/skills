import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { fileURLToPath } from "node:url";
import { loadPlugins } from "../lib/catalog.mjs";
import { EXPERIMENTS, missingResults, shortfalls } from "../lib/experiments.mjs";

const root = fileURLToPath(new URL("../..", import.meta.url));
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "experiments-"));
after(() => fs.rmSync(tmp, { recursive: true, force: true }));

test("every skill kept here has a result that speaks about its present state", () => {
  assert.deepEqual(missingResults(root, loadPlugins(root)), []);
});

test("a skill that changed without an entry is refused", () => {
  const copy = path.join(tmp, "copy");
  for (const part of ["plugins/ahoo-agent-skills", EXPERIMENTS]) fs.cpSync(path.join(root, part), path.join(copy, part), { recursive: true });
  const model = { plugins: loadPlugins(root).plugins.filter((p) => p.kind === "local") };
  assert.deepEqual(missingResults(copy, model), []);
  fs.appendFileSync(path.join(copy, "plugins/ahoo-agent-skills/skills/project-spec/SKILL.md"), "\nOne more step.\n");
  assert.match(missingResults(copy, model).join(), /^project-spec: changed \(now [0-9a-f]{12}\)/);
  fs.rmSync(path.join(copy, EXPERIMENTS, "project-spec/results.json"));
  assert.match(missingResults(copy, model).join(), /^project-spec: no experiments\/project-spec\/results\.json/);
});

describe("the line a result has to reach", () => {
  const side = (full, serious) => ({ full, ...(serious === undefined ? {} : { serious }) });
  const method = (...cases) => ({
    date: "2026-12-23",
    change: "method",
    why: "x",
    cases: cases.map(([skill, against], n) => ({ case: `c${n}`, questions: 20, skill, against })),
  });
  const holds = {
    "equal on both": method([side(18, 3), side(18, 3)]),
    "one question fewer over all cases": method([side(18, 3), side(20, 3)], [side(20, 0), side(19, 0)]),
    "answers only": method([side(18), side(16)]),
    "a fact with what shows it": { date: "2026-12-23", change: "fact", why: "x", shown: "https://example.com" },
  };
  for (const [name, result] of Object.entries(holds)) test(`holds: ${name}`, () => assert.deepEqual(shortfalls(result), []));
  const fails = {
    "two questions fewer": [method([side(18, 3), side(20, 3)]), /fewer questions/],
    "one more serious finding": [method([side(20, 4), side(18, 3)]), /serious findings/],
    "one case hides behind another": [method([side(20, 0), side(20, 1)], [side(20, 3), side(20, 1)]), /serious findings/],
    "only one side read through": [method([side(20, 0), side(20)]), /only one side/],
    "no cases": [method(), /needs cases/],
    "more answers than questions": [method([side(21), side(20)]), /no number of questions/],
    "a fact that nothing shows": [{ date: "2026-12-23", change: "fact", why: "x" }, /shown/],
    "a change of no kind": [{ date: "2026-12-23", change: "wording", why: "x" }, /neither/],
    "no reason": [{ date: "2026-12-23", change: "fact", shown: "x" }, /why/],
  };
  for (const [name, [result, why]] of Object.entries(fails)) test(`fails: ${name}`, () => assert.match(shortfalls(result).join(), why));
});

test("each case has twenty questions with the right and the likely wrong answer", () => {
  for (const skill of fs.readdirSync(path.join(root, EXPERIMENTS), { withFileTypes: true }).filter((e) => e.isDirectory())) {
    const dir = path.join(root, EXPERIMENTS, skill.name);
    const cases = JSON.parse(fs.readFileSync(path.join(dir, "cases.json"), "utf8"));
    assert.ok(cases.length > 0);
    for (const c of cases) {
      assert.match(c.commit, /^[0-9a-f]{9,40}$/);
      const exam = JSON.parse(fs.readFileSync(path.join(dir, `${c.case}.json`), "utf8"));
      assert.equal(exam.length, 20);
      for (const q of exam) assert.ok(q.id && q.question && q.right && q.wrong, `${c.case} ${q.id}`);
    }
  }
});

test("`rules` copies the rule files and the pages they link, and no code", () => {
  const repo = path.join(tmp, "repo");
  const write = (rel, text) => {
    fs.mkdirSync(path.dirname(path.join(repo, rel)), { recursive: true });
    fs.writeFileSync(path.join(repo, rel), text);
  };
  write("AGENTS.md", "See [rules](docs/rules.md#one), [out](../other.md), [web](https://example.com/x.md), [gone](docs/gone.md).\n");
  write("docs/rules.md", "one\n");
  write("docs/else.md", "two\n");
  write("core/AGENTS.md", "three\n");
  write("core/Main.kt", "code\n");
  write("node_modules/x/AGENTS.md", "four\n");
  execFileSync("node", [path.join(root, "scripts/experiment.mjs"), "rules", repo, path.join(tmp, "rules")]);
  const copied = fs.readdirSync(path.join(tmp, "rules"), { recursive: true }).filter((f) => f.endsWith(".md") || f.endsWith(".kt")).sort();
  assert.deepEqual(copied, ["AGENTS.md", "core/AGENTS.md", "docs/rules.md"]);
});

test("a prepared repository holds nothing later than the commit of the case", () => {
  const origin = path.join(tmp, "origin");
  fs.mkdirSync(origin);
  const git = (...args) => execFileSync("git", ["-c", "user.name=t", "-c", "user.email=t@example.invalid", ...args], { cwd: origin, encoding: "utf8" }).trim();
  git("init", "-q", "-b", "main");
  const commit = (text) => {
    fs.writeFileSync(path.join(origin, "AGENTS.md"), text);
    git("add", "-A");
    git("commit", "-qm", "x");
    return git("rev-parse", "HEAD");
  };
  const before = commit("long\n");
  const solution = commit("short\n");
  git("tag", "v1");

  const copy = path.join(tmp, "hub");
  for (const part of ["scripts", EXPERIMENTS, "plugins/ahoo-agent-skills", "package.json", "skills.lock.json"]) fs.cpSync(path.join(root, part), path.join(copy, part), { recursive: true });
  const lock = path.join(copy, "skills.lock.json");
  fs.writeFileSync(lock, JSON.stringify({ ...JSON.parse(fs.readFileSync(lock, "utf8")), sources: [] }));
  const cases = path.join(copy, EXPERIMENTS, "project-spec/cases.json");
  fs.writeFileSync(cases, JSON.stringify([{ case: "simba", repository: origin, commit: before, task: "x" }]));
  const out = path.join(tmp, "prepared");
  const args = JSON.parse(execFileSync("node", [path.join(copy, "scripts/experiment.mjs"), "prepare", "project-spec", "simba", out], { encoding: "utf8" }));
  assert.deepEqual(Object.values(args.skills).sort(), [false, true]);
  for (const side of ["a", "b"]) {
    const repo = path.join(out, side, "repo");
    const inRepo = (...rest) => execFileSync("git", rest, { cwd: repo, encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] }).trim();
    assert.equal(inRepo("rev-parse", "HEAD"), before);
    assert.equal(inRepo("rev-parse", "before"), before);
    assert.throws(() => inRepo("cat-file", "-e", solution));
    assert.equal(fs.existsSync(path.join(out, side, "skill")), args.skills[side]);
  }
});
