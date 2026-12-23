import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, test } from "node:test";
import { fileURLToPath } from "node:url";
import { loadPlugins } from "../lib/catalog.mjs";
import { EXPERIMENTS, missingResults, stateOf } from "../lib/experiments.mjs";

const root = fileURLToPath(new URL("../..", import.meta.url));
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "experiments-"));
after(() => fs.rmSync(tmp, { recursive: true, force: true }));
const SKILL = "plugins/ahoo-agent-skills/skills/project-spec";
const RESULTS = `${EXPERIMENTS}/project-spec/results.json`;

function git(cwd, ...args) {
  return execFileSync("git", ["-c", "user.name=t", "-c", "user.email=t@example.invalid", ...args], { cwd, encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] }).trim();
}
let copies = 0;
const local = loadPlugins(root).plugins.filter((p) => p.kind === "local");
const day = (days) => new Date(Date.now() + days * 86_400_000).toJSON().slice(0, 10);
/**
 * A copy of what the experiments need, with the skill changed when `text` is
 * given. Its cases and results are its own: the real ones end and grow.
 */
function hub(text) {
  const copy = path.join(tmp, `hub${copies++}`);
  const parts = ["scripts", EXPERIMENTS, "package.json", "repos.json", ...local.map((p) => `plugins/${p.name}`)];
  for (const part of parts.filter((p) => fs.existsSync(path.join(root, p)))) fs.cpSync(path.join(root, part), path.join(copy, part), { recursive: true });
  fs.writeFileSync(path.join(copy, "skills.lock.json"), JSON.stringify({ ...JSON.parse(fs.readFileSync(path.join(root, "skills.lock.json"), "utf8")), sources: [] }));
  const own = path.join(copy, EXPERIMENTS, "project-spec");
  fs.rmSync(own, { recursive: true });
  fs.mkdirSync(own);
  const put = (name, value) => fs.writeFileSync(path.join(own, name), JSON.stringify(value));
  const exam = Array.from({ length: 20 }, (_, n) => ({ id: `C${n + 1}`, question: `question ${n + 1}`, right: "yes", wrong: "no", where: "AGENTS.md:1" }));
  for (const name of ["cosec", "simba"]) put(`${name}.json`, exam);
  put("cases.json", ["cosec", "simba"].map((name) => ({ case: name, since: "2026-12-23", repository: `https://example.com/${name}.git`, commit: "0123456789", task: "T" })));
  put("results.json", [{ date: "2026-12-23", skill: stateOf(path.join(copy, SKILL)), change: "first", why: "x", shown: "https://example.com/first" }]);
  if (text) fs.appendFileSync(path.join(copy, SKILL, "SKILL.md"), text);
  return copy;
}
const entries = (dir) => JSON.parse(fs.readFileSync(path.join(dir, RESULTS), "utf8"));
const save = (dir, all) => fs.writeFileSync(path.join(dir, RESULTS), JSON.stringify(all));

test("every skill kept here has a result that stands for its present state", () => {
  assert.deepEqual(missingResults(root, loadPlugins(root)), []);
});

// A changed skill. A plain block: an error in the body of `describe` does not make `node --test` fail.
{
  const model = { plugins: local };
  const dir = hub("\nOne more step.\n");
  const state = stateOf(path.join(dir, SKILL));
  const was = entries(dir);
  const before = was[0].skill;
  const marks = (full, serious) => ({ full, serious });
  const pair = (cosec, simba) => [
    { case: "cosec", questions: 20, skill: cosec[0], against: cosec[1] },
    { case: "simba", questions: 20, skill: simba[0], against: simba[1] },
  ];
  const good = pair([marks(18, 3), marks(18, 3)], [marks(20, 0), marks(20, 0)]);
  const bad = pair([marks(18, 4), marks(18, 3)], [marks(20, 0), marks(20, 0)]);
  const method = (cases, extra) => ({ date: "2026-12-24", skill: state, change: "method", why: "x", against: before, cases, ...extra });
  const fact = (extra) => ({ date: "2026-12-24", skill: state, change: "fact", why: "x", shown: "https://example.com/a", ...extra });
  const verdict = (...added) => {
    save(dir, [...was, ...added]);
    return missingResults(dir, model).join("\n");
  };
  const fewer = pair([marks(17, 3), marks(18, 3)], [marks(20, 0), marks(20, 0)]);

  const holds = {
    "equal on both": method(good),
    "one question fewer over all cases": method(pair([marks(17, 3), marks(20, 3)], [marks(20, 0), marks(18, 0)])),
    "two pairs of every case": method([...good, ...good]),
    "a second pair that makes up for the first": method([...bad, ...pair([marks(18, 2), marks(18, 3)], [marks(20, 0), marks(20, 0)])]),
    "a fact with its source": fact(),
    "the owner's word": fact({ change: "owner" }),
    "a step that was not measured, and the owner's word for it": method(good, { notMeasured: "x", shown: "https://example.com/a" }),
    "one question fewer after a return, which takes what was lost before along": [
      method(fewer, { skill: "1" }),
      method(fewer, { skill: "2", against: "1" }),
      fact({ change: "owner", skill: before }),
      method(fewer),
    ],
  };
  test("a changed skill: passes when it was taken back and the skill is as before", () => {
    const same = hub();
    // The entries that were measured with these two cases.
    const all = entries(same).slice(0, 2);
    const standing = all.findLast((e) => !e.takenBack).skill;
    save(same, [...all, method(bad, { takenBack: true, against: standing })]);
    // Only what holds for any state of the skill: the entry itself is in order, and the one before it still stands.
    assert.deepEqual(missingResults(same, model).filter((e) => !e.includes(`no entry of ${RESULTS} stands`)), []);
    assert.equal(missingResults(same, model).length, stateOf(path.join(same, SKILL)) === standing ? 0 : 1);
  });
  test("a changed skill: an entry keeps the cases of its day", () => {
    const later = hub("\nOne more step.\n");
    save(later, [...was, method(good)]);
    const file = path.join(later, EXPERIMENTS, "project-spec/cases.json");
    const [cosec, simba] = JSON.parse(fs.readFileSync(file, "utf8"));
    fs.writeFileSync(file, JSON.stringify([{ ...cosec, until: "2027-01-01" }, simba, { ...cosec, since: "2027-01-01" }]));
    assert.deepEqual(missingResults(later, model), []);
    fs.writeFileSync(file, JSON.stringify([{ ...cosec, until: "2026-12-24" }, simba]));
    assert.match(missingResults(later, model).join(), /every case \(simba\)/);
    // The second entry is this one: a case from the third on is not asked of it, one from the second on is.
    fs.writeFileSync(file, JSON.stringify([cosec, simba, { ...cosec, case: "new", since: undefined, from: 3 }]));
    fs.copyFileSync(path.join(later, EXPERIMENTS, "project-spec/cosec.json"), path.join(later, EXPERIMENTS, "project-spec/new.json"));
    assert.deepEqual(missingResults(later, model), []);
    fs.writeFileSync(file, JSON.stringify([cosec, simba, { ...cosec, case: "new", since: undefined, from: 2 }]));
    assert.match(missingResults(later, model).join(), /every case \(cosec, new, simba\)/);
  });
  test("a changed skill: a case that was lost needs no numbers when the change is taken back", () => {
    const same = hub();
    save(same, [...was, method([good[0], { case: "simba", lost: "a: no rule file is left" }], { takenBack: true })]);
    assert.deepEqual(missingResults(same, model), []);
  });
  test("a changed skill: needs no cases before its first comparison", () => {
    const early = hub();
    fs.rmSync(path.join(early, EXPERIMENTS, "project-spec/cases.json"));
    assert.deepEqual(missingResults(early, model), []);
    save(early, [...was, method(good, { skill: "1" })]);
    assert.match(missingResults(early, model).join(), /entry 2: has no case on its day/);
  });
  for (const [name, entry] of Object.entries(holds)) test(`a changed skill: passes with ${name}`, () => assert.equal(verdict(...[entry].flat()), ""));

  const fails = {
    "no entry": [[], /is now [0-9a-f]{12}, and no entry/],
    "two questions fewer": [[method(pair([marks(16, 3), marks(18, 3)], [marks(20, 0), marks(20, 0)]))], /fewer questions/],
    "one more serious finding": [[method(bad)], /serious findings/],
    "a case left out": [[method(good.slice(1))], /every case/],
    "a case twice instead of the other": [[method([good[0], good[0]])], /every case/],
    "no cases at all": [[method([])], /every case/],
    "three pairs": [[method([...good, ...good, ...good])], /every case/],
    "an unknown case": [[method([good[0], { ...good[1], case: "wow" }])], /every case/],
    "another number of questions": [[method([{ ...good[0], questions: 99 }, good[1]])], /has 20 questions/],
    "more answers than questions": [[method(pair([marks(21, 0), marks(18, 3)], [marks(20, 0), marks(20, 0)]))], /no number of its questions/],
    "findings not counted": [[method(pair([{ full: 18 }, marks(18, 3)], [marks(20, 0), marks(20, 0)]))], /`skill\.serious` is no number/],
    "a comparison with nothing": [[method(good, { against: "without" })], /not with what stood before/],
    "a fact without its source": [[fact({ shown: "x" })], /needs the link/],
    "no kind of change": [[fact({ change: "wording" })], /none of the changes/],
    "a second first entry": [[fact({ change: "first" })], /only of it/],
    "no case on its day": [[method([], { date: "2026-12-22" })], /no case on its day/],
    "a text taken back that returns as a fact": [[method(bad, { takenBack: true }), fact()], /not tried again/],
    "one question fewer each time": [[
      method(good, { skill: "1" }),
      method(fewer, { skill: "2", against: "1" }),
      method(fewer, { skill: "3", against: "2" }),
      method(fewer, { against: "3" }),
    ], /with the changes before it/],
    "no reason": [[fact({ why: " " })], /why/],
    "a date that does not exist": [[fact({ date: "2026-02-30" })], /no date/],
    "a change taken back that still stands in the skill": [[method(bad, { takenBack: true })], /no entry/],
    "a second try of the same text": [[method(bad, { takenBack: true }), method(good)], /not tried again/],
    "a text compared with itself": [[method(good), method(good, { against: state })], /with itself/],
    "a step that was not measured and nobody took": [[method(good, { notMeasured: "x" })], /where the owner took it/],
    "a step that was not measured and is not named": [[method(good, { notMeasured: " " })], /does not say what was not measured/],
    "a case that was lost": [[method([good[0], { case: "simba", lost: "a: no rule file is left" }])], /simba was lost/],
  };
  for (const [name, [added, why]] of Object.entries(fails)) test(`a changed skill: fails with ${name}`, () => assert.match(verdict(...added), why));

  // What the workflow returns, as far as it is counted again: `full` and `serious` for each side.
  const returned = (name, a, b) => ({
    case: name,
    questions: 20,
    marks: [1, 2].map(() => Array.from({ length: 20 }, (_, n) => ({ id: `C${n + 1}`, a: n < a[0] ? 2 : 1, b: n < b[0] ? 2 : 1 }))),
    findings: [["a", a[1]], ["b", b[1]]].flatMap(([copy, n]) => [{ copy, severity: "low" }, ...Array.from({ length: n }, () => ({ copy, severity: "high" }))]),
  });
  const kept = (name, value) => {
    fs.mkdirSync(path.join(dir, EXPERIMENTS, "project-spec/runs"), { recursive: true });
    fs.writeFileSync(path.join(dir, EXPERIMENTS, "project-spec", name), JSON.stringify(value));
  };
  const run = { date: "2026-12-25", skill: state, against: before, sides: { skill: "b", against: "a" }, returned: returned("cosec", [18, 3], [17, 2]) };
  kept("runs/1.json", run);
  kept("runs/other.json", { ...run, skill: "0" });
  kept("runs/late.json", { ...run, date: "2026-12-26" });
  kept("runs/undated.json", { ...run, date: undefined });
  kept("runs/sized.json", { ...run, returned: { ...run.returned, result: { a: { bytes: 5 }, b: { bytes: 7 } } } });
  kept("runs/simba.json", { ...run, returned: { ...run.returned, case: "simba" } });
  kept("runs/part.json", { ...run, returned: { ...run.returned, marks: run.returned.marks.slice(1) } });
  kept("outside.json", run);
  const row = (name, skill = marks(17, 2), against = marks(18, 3)) => method([{ case: "cosec", questions: 20, skill, against, run: name }, good[1]]);
  test("a changed skill: passes with the numbers of its runs", () => assert.equal(verdict(row("runs/1.json")), ""));
  const wrong = {
    "another number of questions than in its run": [row("runs/1.json", marks(18, 2)), /`skill\.full` is 17 in runs\/1\.json, not 18/],
    "another number of findings than in its run": [row("runs/1.json", marks(17, 1)), /`skill\.serious` is 2 in runs\/1\.json, not 1/],
    "the sides of its run exchanged": [row("runs/1.json", marks(18, 3), marks(17, 2)), /is 17 in runs\/1\.json, not 18/],
    "a run of another text": [row("runs/other.json"), /compares 0 with/],
    "a run from after its day": [row("runs/late.json"), /is of 2026-12-26, after the day of the entry/],
    "a run without a day": [row("runs/undated.json"), /is of undefined, after/],
    "another size than in its run": [row("runs/sized.json", { ...marks(17, 2), bytes: 6 }, { ...marks(18, 3), bytes: 5 }), /`skill\.bytes` is 7 in runs\/sized\.json, not 6/],
    "a run of another case": [row("runs/simba.json"), /is about 20 questions on simba/],
    "a run without the marks of both graders": [row("runs/part.json"), /no whole result/],
    "a run that is not there": [row("runs/2.json"), /there is no runs\/2\.json/],
    "a run kept elsewhere": [row("outside.json"), /there is no outside\.json/],
    "one run for two pairs": [method([...row("runs/1.json").cases, ...row("runs/1.json").cases]), /one run twice/],
  };
  for (const [name, [entry, why]] of Object.entries(wrong)) test(`a changed skill: fails with ${name}`, () => assert.match(verdict(entry), why));

  test("a changed skill: fails without a file of results", () => {
    fs.rmSync(path.join(dir, RESULTS));
    assert.match(missingResults(dir, model).join(), /^project-spec: no experiments/);
  });
}

// What is added to what stands at `main`. A plain block, as above.
{
  const start = (cases) => {
    const dir = hub();
    if (cases) fs.writeFileSync(path.join(dir, EXPERIMENTS, "project-spec/cases.json"), JSON.stringify(cases));
    fs.mkdirSync(path.join(dir, EXPERIMENTS, "project-spec/runs"));
    fs.writeFileSync(path.join(dir, EXPERIMENTS, "project-spec/runs/1.json"), "{}");
    git(dir, "init", "-q", "-b", "main");
    git(dir, "add", "-A");
    git(dir, "commit", "-qm", "x");
    return dir;
  };
  const added = (dir) => spawnSync("node", [path.join(dir, "scripts/experiment.mjs"), "added", "main"], { encoding: "utf8" });
  const newer = { date: day(0), change: "owner" };

  test("results are only added", () => {
    const dir = start();
    const was = entries(dir);
    const withEntries = (all) => {
      if (all) save(dir, all);
      else fs.rmSync(path.join(dir, RESULTS));
      return added(dir).status;
    };
    assert.equal(withEntries([...was, newer]), 0);
    for (const all of [[], [{ ...was[0], skill: "0" }], [newer, ...was], null]) assert.notEqual(withEntries(all), 0, JSON.stringify(all));
  });

  test("results are only added: cases and questions stay as they were, also under another name of the skill", () => {
    const dir = start();
    const folder = path.join(dir, EXPERIMENTS);
    for (const name of ["project-spec", "renamed"]) {
      if (name === "renamed") fs.renameSync(path.join(folder, "project-spec"), path.join(folder, name));
      assert.equal(added(dir).status, 0);
      const change = (rel, edit) => {
        const file = path.join(folder, name, rel);
        const text = fs.readFileSync(file, "utf8");
        const now = edit(JSON.parse(text));
        if (now) fs.writeFileSync(file, JSON.stringify(now));
        else fs.rmSync(file);
        const { status } = added(dir);
        fs.writeFileSync(file, text);
        return status;
      };
      assert.equal(change("cases.json", ([c, ...rest]) => [{ ...c, until: "2027-01-01" }, ...rest, { ...c, case: "new" }]), 0);
      assert.notEqual(change("results.json", () => []), 0);
      assert.notEqual(change("cases.json", ([c, ...rest]) => [{ ...c, task: "easier" }, ...rest]), 0);
      assert.notEqual(change("cases.json", ([, ...rest]) => rest), 0);
      assert.notEqual(change("simba.json", ([q, ...rest]) => [{ ...q, right: "anything" }, ...rest]), 0);
      assert.notEqual(change("simba.json", () => null), 0);
      assert.notEqual(change("runs/1.json", () => ({ model: "x" })), 0);
      assert.notEqual(change("runs/1.json", () => null), 0);
    }
  });

  test("results are only added: a case that has ended stays as it is, wherever its `until` stands", () => {
    const dir = start();
    const file = path.join(dir, EXPERIMENTS, "project-spec/cases.json");
    const [{ case: name, since, ...rest }, simba] = JSON.parse(fs.readFileSync(file, "utf8"));
    const put = (until) => fs.writeFileSync(file, JSON.stringify([{ case: name, since, until, ...rest }, simba, { case: name, since: until, ...rest }]));
    put("2027-01-01");
    assert.equal(added(dir).status, 0);
    git(dir, "commit", "-qam", "ended");
    assert.equal(added(dir).status, 0);
    put("2027-02-01");
    assert.notEqual(added(dir).status, 0);
  });

  test("results are only added: a new entry fits its day and the cases from before the change", () => {
    const dir = start();
    const was = entries(dir);
    const file = path.join(dir, EXPERIMENTS, "project-spec/cases.json");
    const [cosec, simba] = JSON.parse(fs.readFileSync(file, "utf8"));
    const reason = (...all) => {
      save(dir, [...was, ...all]);
      const { status, stderr } = added(dir);
      return status ? stderr : "";
    };
    assert.equal(reason({ ...newer, date: day(1) }), "");
    assert.match(reason({ ...newer, date: day(2) }), /entry 2: is dated .*still to come/);
    assert.match(reason({ ...newer, date: "2026-12-22" }), /entry 2: is dated 2026-12-22, before the entry above it \(2026-12-23\)/);
    assert.match(reason(newer, { ...newer, date: day(-1) }), /entry 3: is dated/);
    assert.match(reason({ ...newer, date: "x" }), /entry 2: has no date/);
    const cases = [{ case: "cosec", run: "runs/1.json" }, { case: "simba", run: "runs/2.json" }];
    const method = { date: day(0), change: "method", cases };
    assert.equal(reason(method), "");
    assert.match(reason({ ...method, cases: [cases[0], { case: "simba" }] }), /needs the `run` of every case/);
    assert.equal(reason({ ...method, cases: [cases[0], { case: "simba", lost: "x" }] }), "");
    fs.writeFileSync(file, JSON.stringify([cosec, { ...simba, until: day(0) }]));
    assert.match(reason({ ...method, cases: cases.slice(0, 1) }), /needs simba too/);
    // A case from an entry on is asked of that entry and of those behind it, and of none before.
    for (const [from, why] of [[2, /needs simba too/], [3, /^$/]]) {
      const later = start([cosec, { ...simba, since: undefined, from }]);
      save(later, [...entries(later), { ...method, cases: cases.slice(0, 1) }]);
      assert.match(added(later).stderr, why);
    }
  });
}

// What a session may merge itself. A plain block, as above.
{
  const TEXT = `---
name: project-spec
description: x
---

The limit is 24,000 bytes, see [the page](https://example.com/limits). Read \`AGENT.md\` first, then
run \`npm test\`.

\`\`\`bash
npm test
\`\`\`

After that:

    npm run build
`;
  const HASH = "0123456789012345678901234567890123456789";
  const start = () => {
    const dir = hub();
    fs.writeFileSync(path.join(dir, SKILL, "SKILL.md"), TEXT);
    git(dir, "init", "-q", "-b", "main");
    git(dir, "add", "-A");
    git(dir, "commit", "-qm", "x");
    return dir;
  };
  const entry = { date: day(0), change: "fact", why: "x", shown: `https://github.com/a/b/blob/${HASH}/c.md#L1` };
  const facts = (dir) => spawnSync("node", [path.join(dir, "scripts/experiment.mjs"), "facts", "main"], { encoding: "utf8" });
  const edit = (dir, rel, change) => fs.writeFileSync(path.join(dir, rel), change(fs.readFileSync(path.join(dir, rel), "utf8")));
  const correct = (dir, change = (text) => text.replace("24,000", "32,000").replace("AGENT.md", "AGENTS.md")) => {
    edit(dir, `${SKILL}/SKILL.md`, change);
    save(dir, [...entries(dir), entry]);
  };

  test("only facts: a number and a name are corrected", () => {
    const dir = start();
    correct(dir);
    // What `build` writes of it.
    for (const tool of ["claude", "codex", "antigravity"]) edit(dir, `plugins/ahoo-agent-skills/.${tool}-plugin/plugin.json`, (text) => text.replace(/"version": ".*"/, '"version": "1.0.0+0"'));
    // Non-JSON derived files in the plugin folder (e.g. README.md) are not parsed as JSON manifests.
    edit(dir, "plugins/ahoo-agent-skills/README.md", (text) => `${text}\n`);
    assert.deepEqual([facts(dir).stderr, facts(dir).status], ["", 0]);
  });

  test("only facts: the source is code at a commit or a tool maker's page", () => {
    const dir = start();
    const verdict = (shown) => {
      git(dir, "checkout", "-q", "--", ".");
      correct(dir);
      save(dir, [...entries(dir).slice(0, -1), { ...entry, shown }]);
      return facts(dir).status;
    };
    for (const link of [`https://github.com/a/b/commit/${HASH}`, "https://code.claude.com/docs/en/memory"]) assert.equal(verdict(link), 0, link);
    for (const link of ["https://example.com", "https://github.com/a/b/blob/main/c.md", `https://github.com/a/b/tree/${HASH}`, "https://code.claude.com", "https://code.claude.com@example.com/a", "http://code.claude.com/docs"]) assert.equal(verdict(link), 1, link);
  });

  const text = (from, to) => (dir) => correct(dir, (was) => was.replace(from, to));
  const refused = {
    "no entry": [(dir) => edit(dir, `${SKILL}/SKILL.md`, (t) => t.replace("24,000", "32,000")), /no new entry/],
    "a new entry of another change": [(dir) => { correct(dir); save(dir, [...entries(dir), { ...entry, change: "owner" }]); }, /of the change "owner"/],
    "another description": [text("description: x", "description: y"), /SKILL\.md: the frontmatter/],
    "another command in a code block": [text("\nnpm test\n", "\nnpm run all\n"), /SKILL\.md: a code block/],
    "another command in an indented block": [text("run build", "run all"), /SKILL\.md: a code block/],
    "another command in inline code": [text("`npm test`", "`npm run\nall`"), /SKILL\.md: a command in inline code/],
    "a name that becomes a command": [text("`AGENT.md`", "`rm -r .`"), /SKILL\.md: a command in inline code/],
    "another link": [text("com/limits", "com/other"), /SKILL\.md: a link/],
    "a script": [(dir) => { correct(dir); fs.appendFileSync(path.join(dir, SKILL, "scripts/diagnose.py"), "#\n"); }, /diagnose\.py is no Markdown/],
    "a new file": [(dir) => { correct(dir); fs.writeFileSync(path.join(dir, SKILL, "new.md"), "x\n"); }, /new\.md is new/],
    "a file that is gone": [(dir) => { correct(dir); fs.rmSync(path.join(dir, SKILL, "references/top-level-spec.md")); }, /top-level-spec\.md is new, gone/],
    "another description of the plugin": [(dir) => { correct(dir); edit(dir, "plugins/ahoo-agent-skills/.claude-plugin/plugin.json", (t) => t.replace('"description": "', '"description": "x')); }, /plugin\.json: more than the version/],
    "another displayName in the Antigravity manifest": [(dir) => { correct(dir); edit(dir, "plugins/ahoo-agent-skills/.antigravity-plugin/plugin.json", (t) => t.replace('"displayName": "', '"displayName": "x')); }, /plugin\.json: more than the version/],
    "an ended case": [(dir) => { correct(dir); edit(dir, `${EXPERIMENTS}/project-spec/cases.json`, (t) => JSON.stringify(JSON.parse(t).map((c) => ({ ...c, until: "2027-01-01" })))); }, /cases\.json is no Markdown/],
  };
  for (const [name, [change, why]] of Object.entries(refused)) test(`only facts: refuses ${name}`, () => {
    const dir = start();
    change(dir);
    const { status, stderr } = facts(dir);
    assert.equal(status, 1);
    assert.match(stderr, why);
  });
}

test("each case has twenty questions with the right and the likely wrong answer", () => {
  const dir = path.join(root, EXPERIMENTS, "project-spec");
  for (const c of JSON.parse(fs.readFileSync(path.join(dir, "cases.json"), "utf8"))) {
    assert.match(c.commit, /^[0-9a-f]{9,40}$/);
    const exam = JSON.parse(fs.readFileSync(path.join(dir, `${c.case}.json`), "utf8"));
    assert.equal(new Set(exam.map((q) => q.id)).size, 20);
    for (const q of exam) assert.ok(q.question && q.right && q.wrong, `${c.case} ${q.id}`);
  }
});

// A prepared case. A plain block: an error in the body of `describe` does not make `node --test` fail.
{
  const origin = path.join(tmp, "origin");
  fs.mkdirSync(origin);
  git(origin, "init", "-q", "-b", "main");
  const write = (dir, rel, text) => {
    fs.mkdirSync(path.dirname(path.join(dir, rel)), { recursive: true });
    fs.writeFileSync(path.join(dir, rel), text);
  };
  const commit = (dir) => {
    git(dir, "add", "-A");
    git(dir, "commit", "-qm", "secret message");
    return git(dir, "rev-parse", "HEAD");
  };
  write(origin, "AGENTS.md", `long\n${"x".repeat(24_000)}THE END\n`);
  write(origin, "Main.kt", "code\n");
  const before = commit(origin);
  write(origin, "AGENTS.md", "short\n");
  const solution = commit(origin);
  git(origin, "tag", "v1");

  const dir = hub();
  fs.writeFileSync(path.join(dir, EXPERIMENTS, "project-spec/cases.json"), JSON.stringify([{ case: "simba", repository: origin, commit: before, task: "x" }]));
  git(dir, "init", "-q", "-b", "main");
  commit(dir);
  const older = stateOf(path.join(dir, SKILL));
  fs.appendFileSync(path.join(dir, SKILL, "SKILL.md"), "\nchanged\n");
  const tool = path.join(dir, "scripts/experiment.mjs");
  const prepare = (out, ...revision) => JSON.parse(execFileSync("node", [tool, "prepare", "project-spec", "simba", out, ...revision], { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] }));
  const out = path.join(tmp, "prepared");
  const args = prepare(out, "main");
  const { id, changed, ...sides } = JSON.parse(fs.readFileSync(`${out}.sides/sides.json`, "utf8"));

  test("a prepared case: holds nothing later than its commit, and no way to it", () => {
    for (const side of ["a", "b"]) {
      const repo = path.join(out, side, "repo");
      assert.equal(git(repo, "rev-parse", "HEAD"), before);
      assert.equal(git(repo, "rev-parse", "before"), before);
      assert.equal(git(repo, "remote"), "");
      assert.throws(() => git(repo, "cat-file", "-e", solution));
    }
  });

  test("a prepared case: keeps the answers and the sides away from the work", () => {
    const work = fs.readdirSync(out, { recursive: true }).filter((f) => !f.includes("skill") && !f.includes(".git"));
    assert.deepEqual(work.filter((f) => /key|sides|question/.test(f)), []);
    assert.deepEqual(fs.readdirSync(out).sort(), ["a", "b"]);
    assert.equal(path.relative(out, args.key).startsWith(".."), true);
    // Graders open the answers, and would find the sides beside them.
    assert.deepEqual(fs.readdirSync(path.dirname(args.key)), ["key.json"]);
    assert.doesNotMatch(JSON.stringify(args), /\.sides/);
    const exam = JSON.parse(fs.readFileSync(args.key, "utf8"));
    assert.equal(args.questions.length, exam.length);
    for (const q of args.questions) assert.deepEqual(Object.keys(q), ["id", "question"]);
    assert.doesNotMatch(JSON.stringify(args), new RegExp(older));
  });

  test("a prepared case: has the changed skill on one side and the older one on the other", () => {
    const states = Object.fromEntries(["a", "b"].map((side) => [side, stateOf(path.join(out, side, "skill"))]));
    assert.deepEqual(sides, states);
    assert.deepEqual(Object.values(sides).sort(), [older, stateOf(path.join(dir, SKILL))].sort());
    assert.equal(sides[changed], stateOf(path.join(dir, SKILL)));
    assert.equal(id, args.id);
  });

  test("a prepared case: never had rules when the case is bare", () => {
    write(origin, "wiki/CLAUDE.md", "x\n");
    write(origin, "skills/a/SKILL.md", "x\n");
    const commitOf = commit(origin);
    const file = path.join(dir, EXPERIMENTS, "project-spec/cases.json");
    const was = fs.readFileSync(file, "utf8");
    fs.writeFileSync(file, JSON.stringify([{ case: "simba", repository: origin, commit: commitOf, bare: true, task: "x" }]));
    prepare(path.join(tmp, "bare"));
    fs.writeFileSync(file, was);
    const repo = path.join(tmp, "bare", "b", "repo");
    assert.equal(git(repo, "ls-files"), "Main.kt");
    assert.equal(git(repo, "log", "--all", "--format=%s"), "initial");
    assert.throws(() => git(repo, "cat-file", "-e", commitOf));
  });

  test("a prepared case: puts the changed skill on either side, and none beside the other without a revision", () => {
    const letters = new Set();
    for (let n = 0; n < 40 && letters.size < 2; n++) {
      const { skills } = prepare(path.join(tmp, `coin${n}`));
      assert.deepEqual(Object.values(skills).sort(), [false, true]);
      for (const side of ["a", "b"]) assert.equal(fs.existsSync(path.join(tmp, `coin${n}`, side, "skill")), skills[side]);
      letters.add(skills.a ? "a" : "b");
    }
    assert.equal(letters.size, 2);
  });

  test("a prepared case: shows readers both states, the rules as far as every tool reads, and nothing of who did it", () => {
    const repo = path.join(out, "a", "repo");
    const long = "y".repeat(24_000);
    write(repo, "AGENTS.md", `Read \`docs/a.md\`, @docs/b.md, [c](docs/c.md "t"), [web](https://example.com/web.md), ../../outside.md and gone.md.\n${long}THE END\n`);
    write(repo, "docs/a.md", "see [d](d.md)\n");
    for (const name of ["b", "c", "d", "else"]) write(repo, `docs/${name}.md`, `${name}\n`);
    write(repo, "core/AGENTS.md", "core\n");
    commit(repo);
    const view = (n) => path.join(tmp, `view${n}`);
    fs.writeFileSync(path.join(tmp, "outside.md"), "not of this repository\n");
    assert.deepEqual(JSON.parse(execFileSync("node", [tool, "view", repo, view(1)], { encoding: "utf8" })), { files: 6, changed: 7, bytes: fs.statSync(path.join(repo, "AGENTS.md")).size + 5 });
    const rules = fs.readdirSync(path.join(view(1), "rules"), { recursive: true }).filter((f) => f.endsWith(".md")).sort();
    assert.deepEqual(rules, ["AGENTS.md", "core/AGENTS.md", "docs/a.md", "docs/b.md", "docs/c.md", "docs/d.md"]);
    assert.equal(fs.statSync(path.join(view(1), "rules/AGENTS.md")).size, 24_000);
    assert.deepEqual(fs.readdirSync(view(1)).sort(), ["repo", "rules"]);
    const seen = path.join(view(1), "repo");
    assert.equal(git(seen, "log", "--format=%an %s", "HEAD"), "x after\nx before");
    assert.match(git(seen, "show", "before:AGENTS.md"), /THE END$/);
    assert.equal(git(seen, "show", "HEAD:Main.kt"), "code");
    const untouched = JSON.parse(execFileSync("node", [tool, "view", path.join(out, "b", "repo"), view(2)], { encoding: "utf8" }));
    assert.equal(untouched.changed, 0);
  });

  test("a prepared case: takes rules that are not committed for no result", () => {
    const repo = path.join(tmp, "open");
    git(tmp, "clone", "-q", origin, repo);
    git(repo, "tag", "before");
    write(repo, "AGENTS.md", "read docs/a.md\n");
    write(repo, "docs/a.md", "a\n");
    commit(repo);
    let n = 0;
    const view = () => spawnSync("node", [tool, "view", repo, path.join(tmp, `open${n++}`)], { encoding: "utf8" });
    write(repo, "REPORT.md", "no rule\n");
    assert.equal(view().status, 0);
    write(repo, "AGENTS.md", "read docs/a.md and docs/b.md\n");
    write(repo, "docs/b.md", "b\n");
    fs.rmSync(path.join(repo, "docs/a.md"));
    const { status, stderr } = view();
    assert.equal(status, 1);
    assert.match(stderr, /not committed: AGENTS\.md, docs\/a\.md, docs\/b\.md\n/);
  });
}

// The workflow. A plain block: an error in the body of `describe` does not make `node --test` fail.
{
  const source = fs.readFileSync(path.join(root, ".claude/workflows/skill-experiment.js"), "utf8").replace(/^export const meta/, "const meta");
  const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;
  const parallel = (thunks) => Promise.all(thunks.map((f) => f().catch(() => null)));
  const questions = Array.from({ length: 20 }, (_, n) => ({ id: `C${n + 1}`, question: `question ${n + 1}` }));
  const ids = questions.map((q) => q.id);
  const args = { id: "1", case: "cosec", dir: "/exp", key: "/exp.key/key.json", tool: "/t.mjs", task: "T", skills: { a: true, b: false }, questions };
  /** Runs it with agents that answer as `o` says; `right[side]` are the questions a side gets right. */
  async function run(o = {}) {
    const prompts = {};
    const models = new Set();
    const right = { a: ids, b: ids, ...o.right };
    const agent = async (prompt, { label, model }) => {
      prompts[label] = prompt;
      models.add(model);
      const side = label.at(-1);
      if (o.dies === label) return null;
      if (label.startsWith("asked")) return `reply to ${prompt.split("\n\n").at(-1)}`;
      if (label.startsWith("task")) return { report: `state of ${label}`, ask: o.asks?.[label] ?? [] };
      if (label.startsWith("view")) return o.view?.[side] ?? { files: 3, changed: 2, bytes: side === "a" ? 100 : 200 };
      if (label.startsWith("answer")) return { answers: (o.answers?.[side] ?? ids).map((id) => ({ id, answer: right[side].includes(id) ? "right" : "wrong", file: "" })) };
      if (label.startsWith("read")) return { items: o.found ? [{ severity: "low", where: `found by ${side}`, was: "", now: "" }] : [] };
      if (label === "settle") return { items: o.settled ?? [] };
      const given = JSON.parse(prompt.slice(prompt.indexOf("answered:\n") + 10, prompt.indexOf("\n\n2 when")));
      const strict = (id) => o.strict?.[label] === id;
      return { marks: given.map((g) => ({ id: g.id, first: g.first === "right" && !strict(g.id) ? 2 : 1, second: g.second === "right" && !strict(g.id) ? 2 : 1, why: "" })) };
    };
    const out = await new AsyncFunction("args", "agent", "parallel", source)(o.args ?? args, agent, parallel);
    return { out, prompts, models };
  }

  test("the workflow: counts for each side what both graders call full", async () => {
    const { out } = await run({ right: { a: ids.slice(0, 12) }, strict: { "mark 2": "C20" } });
    assert.deepEqual([out.questions, out.result.a.full, out.result.b.full], [20, 12, 19]);
  });

  test("the workflow: counts medium and high findings by copy", async () => {
    const item = (copy, severity) => ({ copy, severity, where: "", was: "", now: "" });
    const { out } = await run({ settled: [item("a", "high"), item("a", "medium"), item("a", "low"), item("b", "medium")] });
    assert.deepEqual([out.result.a.serious, out.result.b.serious], [2, 1]);
  });

  const losses = {
    "answers left out on side a": { answers: { a: ids.slice(0, 12) } },
    "answers left out on side b": { answers: { b: ids.slice(0, 12) } },
    "an answer given twice": { answers: { a: [...ids.slice(1), "C2"] } },
    "no rule files": { view: { a: { files: 0, changed: 1, bytes: 0 } } },
    "a task that died": { dies: "task a" },
    "a reader that died": { dies: "read through b" },
    "a grader that died": { dies: "mark 2" },
    "no settling": { dies: "settle" },
  };
  for (const [name, o] of Object.entries(losses)) test(`the workflow: gives no result with ${name}`, async () => assert.ok((await run(o)).out.lost?.length > 0));

  test("the workflow: says which side was lost, and why", async () => {
    const { out } = await run({ view: { a: { files: 0, changed: 1 }, b: { files: 0, changed: 0, error: "not committed: AGENTS.md" } } });
    assert.deepEqual(out.lost, ["a: no rule file is left (files changed: 1)", "b: not committed: AGENTS.md"]);
  });

  test("the workflow: returns what `record` keeps, with the sides turned into the two skills", async () => {
    const dir = hub();
    const { out } = await run({ right: { a: ids.slice(0, 12) }, settled: [{ copy: "a", severity: "high", where: "", was: "", now: "" }] });
    assert.deepEqual(out.reports[0], { side: "a", done: "state of task a", files: 3, changed: 2, answers: ids.map((id, n) => ({ id, answer: n < 12 ? "right" : "wrong", file: "" })) });
    const put = (name, value) => {
      fs.writeFileSync(path.join(dir, name), JSON.stringify(value));
      return path.join(dir, name);
    };
    const sides = put("sides.json", { id: "1", changed: "b", a: "older", b: "newer" });
    const record = (value, from = sides, model = "claude-sonnet-x") => spawnSync("node", [path.join(dir, "scripts/experiment.mjs"), "record", "project-spec", put("out.json", value), from, model], { encoding: "utf8" });
    // As the Workflow tool writes it.
    const row = JSON.parse(record({ summary: "", result: out, logs: [] }).stdout);
    const name = `runs/${day(0)}-cosec-1.json`;
    assert.deepEqual(row, { case: "cosec", questions: 20, skill: { full: 20, serious: 0, bytes: 200 }, against: { full: 12, serious: 1, bytes: 100 }, run: name });
    const kept = JSON.parse(fs.readFileSync(path.join(dir, EXPERIMENTS, "project-spec", name), "utf8"));
    assert.deepEqual(kept, { date: day(0), model: "claude-sonnet-x", skill: "newer", against: "older", sides: { skill: "b", against: "a" }, returned: out });
    assert.match(record(out).stderr, /recorded already, as runs\//);
    const second = put("other.json", { id: "2", changed: "a", a: "newer", b: "older" });
    assert.match(record(out, second).stderr, /belongs to another preparation/);
    assert.match(record({ ...out, id: "2" }, second).stdout, /cosec-2\.json/);
    assert.match(record({ result: { lost: ["a: the task"] } }).stderr, /lost: a: the task/);
    assert.match(record({ ...out, marks: out.marks.slice(1) }).stderr, /no whole result/);
    assert.match(record(out, sides, "claude-opus-x").stderr, /made with sonnet, not with claude-opus-x/);
  });

  test("the workflow: passes on what a doer asks, and lets it go on with the answers", async () => {
    const { prompts, out } = await run({ asks: { "task a": ["is it true?", "what is missing?"], "task a 2": ["and now?"], "task a 3": ["more?"], "task a 4": ["still?"] } });
    assert.match(prompts["asked by a 1.2"], /look into no folder but \/exp\/a\/repo[\s\S]*what is missing\?$/);
    assert.match(prompts["task a 2"], /state of task a\n[\s\S]*is it true\?[\s\S]*reply to is it true\?[\s\S]*reply to what is missing\?/);
    assert.match(prompts["task a 4"], /nobody left to ask[\s\S]*reply to and now\?/);
    assert.equal(prompts["task a 5"], undefined);
    assert.equal(prompts["asked by a 4.1"], undefined);
    assert.equal(prompts["task b 2"], undefined);
    assert.deepEqual([out.result.a.bytes, out.result.b.bytes], [100, 200]);
    assert.equal(out.reports[0].done, "state of task a 4");
  });

  test("the workflow: takes a side that changed nothing as a result", async () => {
    assert.equal((await run({ view: { b: { files: 3, changed: 0, bytes: 0 } } })).out.questions, 20);
  });

  test("the workflow: sends each one to the folder of its side, with the task and the findings", async () => {
    const { prompts } = await run({ found: true });
    for (const side of ["a", "b"]) {
      const other = side === "a" ? "b" : "a";
      for (const [label, folder] of [[`task ${side}`, `/exp/${side}. T`], [`view ${side}`, `/exp/${side}/repo /exp/view-${side}`], [`answer ${side}`, `/exp/view-${side}/rules`], [`read through ${side}`, `/exp/view-${side}/repo`]]) {
        assert.ok(prompts[label].includes(folder), label);
        assert.ok(!prompts[label].includes(`/exp/${other}`) && !prompts[label].includes(`view-${other}`), label);
      }
      assert.match(prompts.settle, new RegExp(`${side} in /exp/view-${side}/repo`));
      assert.match(prompts.settle, new RegExp(`"copy": "${side}",\\s+"items": \\[\\s+\\{\\s+"severity": "low",\\s+"where": "found by ${side}"`));
    }
  });

  test("the workflow: runs everybody on one model, and says which", async () => {
    const { out, models } = await run();
    assert.deepEqual([...models], ["sonnet"]);
    assert.equal(out.model, "sonnet");
  });

  test("the workflow: refuses arguments given as a string", async () => assert.rejects(run({ args: JSON.stringify(args) }), /has to be the object/));

  test("the workflow: gives the two graders the sides in another order each", async () => {
    const { prompts } = await run({ right: { a: [] } });
    const first = (label) => JSON.parse(prompts[label].slice(prompts[label].indexOf("answered:\n") + 10, prompts[label].indexOf("\n\n2 when")))[0].first;
    assert.deepEqual([first("mark 1"), first("mark 2")], ["wrong", "right"]);
  });

  test("the workflow: tells nobody but the doer about a skill, and nobody but the graders about the key", async () => {
    const { prompts } = await run();
    for (const [label, prompt] of Object.entries(prompts)) {
      assert.equal(prompt.includes("/exp.key"), label.startsWith("mark"), label);
      assert.equal(prompt.includes("Open no other file in its folder"), label.startsWith("mark"), label);
      assert.equal(/skill\/SKILL\.md/.test(prompt), label === "task a", label);
      if (!label.startsWith("task") && !label.startsWith("view")) assert.doesNotMatch(prompt, /\/exp\/[ab]\//, label);
    }
  });
}
