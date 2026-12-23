import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, test } from "node:test";
import { fileURLToPath } from "node:url";
import { loadPlugins } from "../lib/catalog.mjs";
import { EXPERIMENTS, enough, measured, missingResults, nextTake, runsOf, stateOf, unaddable } from "../lib/experiments.mjs";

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
  test("a changed skill: a small addition is read and not measured", () => {
    const addition = { date: "2026-12-24", skill: state, change: "addition", why: "x", readers: "one medium, mended" };
    assert.equal(verdict(addition), "");
    for (const readers of [undefined, "", " ", 1]) assert.match(verdict({ ...addition, readers }), /does not say what the two readers found/);
    assert.match(verdict({ ...addition, takenBack: true }, addition), /was taken back before; the same text is not tried again/);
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
    "two pairs by the line of before": [[method([...good, ...good])], /every case \(cosec, simba\) once/],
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
    "one run for two cases": [method([row("runs/1.json").cases[0], { ...good[1], run: "runs/1.json" }]), /one run twice/],
  };
  for (const [name, [entry, why]] of Object.entries(wrong)) test(`a changed skill: fails with ${name}`, () => assert.match(verdict(entry), why));

  test("a changed skill: fails without a file of results", () => {
    fs.rmSync(path.join(dir, RESULTS));
    assert.match(missingResults(dir, model).join(), /^project-spec: no experiments/);
  });
}

// The line of today: two takes of the changed skill against at least four of the present one. A plain block, as above.
{
  const dir = hub("\nOne more step.\n");
  const model = { plugins: local };
  const state = stateOf(path.join(dir, SKILL));
  const [first] = entries(dir);
  const own = path.join(dir, EXPERIMENTS, "project-spec");
  const cases = JSON.parse(fs.readFileSync(path.join(own, "cases.json"), "utf8"));
  fs.writeFileSync(path.join(own, "cases.json"), JSON.stringify([...cases, { ...cases[0], case: "none", bare: true }]));
  fs.copyFileSync(path.join(own, "cosec.json"), path.join(own, "none.json"));
  const NAMES = ["cosec", "simba", "none"];
  const returned = (name, a, b) => ({
    case: name,
    questions: 20,
    marks: [1, 2].map(() => Array.from({ length: 20 }, (_, n) => ({ id: `C${n + 1}`, a: n < a[0] ? 2 : 1, b: n < b[0] ? 2 : 1 }))),
    findings: [["a", a[1]], ["b", b[1]]].flatMap(([copy, n]) => Array.from({ length: n }, () => ({ copy, severity: "medium" }))),
  });
  const count = ([full, serious]) => ({ full, serious });
  const PRESENT = { cosec: [20, 1], simba: [19, 0], none: [12, 0] };
  /**
   * An entry with its runs: `changed` are the two takes of the changed skill,
   * `present` the four of the present one; the last two were made side by side.
   */
  function compare({ changed = [{}, {}], present = [{}, {}, {}, {}], from = first.skill, edit = (runs) => runs } = {}) {
    let runs = {};
    const cases = [];
    const kept = [];
    const next = [];
    const base = { model: "m", date: "2026-12-24", tokens: 1, seconds: 1 };
    const made = (file) => ({ file: `takes/${file}`, model: "m" });
    for (const name of NAMES) {
      const [x, y] = changed.map((take) => take[name] ?? PRESENT[name]);
      const old = present.map((take) => take[name] ?? PRESENT[name]);
      for (const [n, take] of [x, y].entries()) {
        const run = `runs/${name}-${n}.json`;
        runs[run] = { ...base, skill: state, against: from, sides: { skill: "a", against: "b" }, takes: { a: made(`new-${name}-${n}`), b: made(`old-${name}-${n}`) }, returned: returned(name, take, old[n]) };
        cases.push({ case: name, questions: 20, skill: count(take), against: count(old[n]), run });
        next.push({ case: name, run, side: "b", ...count(old[n]) });
      }
      const both = `runs/${name}-9.json`;
      runs[both] = { ...base, date: "2026-12-23", skill: from, against: from, sides: { skill: "a", against: "b" }, takes: { a: made(`old-${name}-2`), b: made(`old-${name}-3`) }, returned: returned(name, old[2], old[3]) };
      // In the order in which they were read.
      kept.push({ case: name, run: both, side: "a", ...count(old[2]) }, { case: name, run: both, side: "b", ...count(old[3]) }, ...next.splice(0));
    }
    runs = edit(runs) ?? runs;
    for (const folder of ["runs", "takes"]) {
      fs.rmSync(path.join(own, folder), { recursive: true, force: true });
      fs.mkdirSync(path.join(own, folder));
    }
    for (const [name, run] of Object.entries(runs)) {
      fs.writeFileSync(path.join(own, name), JSON.stringify(run));
      for (const { file } of Object.values(run.takes)) fs.writeFileSync(path.join(own, file), "x");
    }
    return { date: "2026-12-24", skill: state, change: "method", why: "x", against: first.skill, cases, kept };
  }
  const verdict = (entry, before = []) => {
    save(dir, [first, ...before, entry]);
    return missingResults(dir, model).join("\n");
  };
  const both = (take) => ({ changed: [take, take] });

  const holds = {
    "what is as good": {},
    "one question fewer a take where there are rules": both({ cosec: [19, 1] }),
    "two fewer in one take, and none in the other": { changed: [{ cosec: [19, 1], simba: [18, 0] }, {}] },
    "one and a half fewer a take where there are none": { changed: [{ none: [10, 0] }, { none: [11, 0] }] },
    "half a serious finding more a take": { changed: [{ simba: [19, 1] }, {}] },
    "a serious finding more in both takes, when the present text varies too": { ...both({ cosec: [20, 2] }), present: [{ cosec: [20, 2] }, {}, {}, {}] },
  };
  for (const [name, o] of Object.entries(holds)) test(`the line: passes ${name}`, () => assert.equal(verdict(compare(o)), ""));
  const fails = {
    "one and a half questions fewer a take where there are rules": [{ changed: [{ cosec: [18, 1] }, { simba: [18, 0] }] }, /where there are rules: 1\.5 a take, and 1 is the most/],
    "as much, when the case without rules makes up for it": [{ changed: [{ cosec: [18, 1], none: [20, 0] }, { simba: [18, 0], none: [20, 0] }] }, /where there are rules/],
    "two fewer a take where there are none": [both({ none: [10, 0] }), /where there are none: 2 a take, and 1\.5 is the most/],
    "one serious finding more a take": [both({ simba: [19, 1] }), /more serious findings: 1 a take, and 0\.75 is the most/],
  };
  for (const [name, [o, why]] of Object.entries(fails)) test(`the line: refuses ${name}`, () => assert.match(verdict(compare(o)), why));

  const spoiled = {
    "one take alone": [(e) => ({ ...e, cases: e.cases.filter((_, n) => n % 2) }), /every case \(cosec, none, simba\) twice/],
    "three takes of the present text": [(e) => ({ ...e, kept: e.kept.slice(1) }), /cosec has 3 takes of the present text; it needs 4/],
    "a take that counts twice": [(e) => ({ ...e, kept: [e.kept[0], ...e.kept] }), /cosec: a take of the present text counts twice/],
    "another number than in the run": [(e) => ({ ...e, kept: [{ ...e.kept[0], full: 12 }, ...e.kept.slice(1)] }), /cosec: `full` is 20 on side a of runs\/cosec-9\.json, not 12/],
    "a take of the changed skill as one of the present": [(e) => ({ ...e, kept: [{ ...e.kept[0], run: "runs/cosec-0.json", side: "a" }, ...e.kept.slice(1)] }), /side a of runs\/cosec-0\.json is no take of the present text/],
    "a take of another case": [(e) => ({ ...e, kept: [{ ...e.kept[0], run: "runs/simba-9.json" }, ...e.kept.slice(1)] }), /is no take of the present text on it/],
    "a run that is not there": [(e) => ({ ...e, kept: [{ ...e.kept[0], run: "runs/x.json" }, ...e.kept.slice(1)] }), /there is no runs\/x\.json/],
    "takes of a case that is not measured": [(e) => ({ ...e, kept: [...e.kept, { case: "wow" }] }), /keeps takes of another case/],
    "no list": [(e) => ({ ...e, kept: null }), /is no list/],
  };
  for (const [name, [change, why]] of Object.entries(spoiled)) test(`the takes of the present text: refuses ${name}`, () => assert.match(verdict(change(compare())), why));
  test("the takes of the present text: are all made on one model", () => {
    assert.match(verdict(compare({ edit: (runs) => void (runs["runs/none-9.json"].model = "other") })), /different models \(m, other\)/);
    // Read again on the model of today, and made on the one of before.
    assert.match(verdict(compare({ edit: (runs) => void (runs["runs/none-0.json"].takes.b.model = "older") })), /different models \(m, older\)/);
  });
  test("the takes of the present text: are there, and not only named, also those that no entry speaks of yet", () => {
    const entry = compare();
    assert.equal(verdict(entry), "");
    fs.rmSync(path.join(own, "takes/old-simba-3"));
    assert.match(verdict(entry), /runs\/simba-9\.json: there is no takes\/old-simba-3/);
    save(dir, [first]);
    assert.match(missingResults(dir, model).join("\n"), /there is no takes\/old-simba-3/);
  });
  test("the takes of the present text: count again after a change that was merged and taken back", () => {
    const entry = { ...compare(), against: "2" };
    const step = (change, skill) => ({ date: "2026-12-24", skill, change, why: "x", shown: "https://example.com/a" });
    assert.equal(verdict(entry, [step("fact", "2"), step("owner", "3"), step("owner", "2")]), "");
  });
  test("the takes of the present text: one that stood beside a change does not stand there again, however seldom it was read", () => {
    let runs;
    compare({ edit: (all) => void (runs = all) });
    const next = (state) => nextTake([first], runs, "simba", state);
    // The two that stood beside the change were read twice, and the others once: another reading of those makes them equal.
    const { "runs/simba-9.json": pair } = runs;
    for (const n of [1, 2]) runs[`runs/simba-9${n}.json`] = { ...pair, date: "2026-12-25" };
    assert.match(next("another").file, /^takes\/old-simba-[01]$/);
    assert.match(next(state).file, /^takes\/old-simba-[23]$/);
    for (const n of [1, 2]) runs[`runs/simba-more${n}.json`] = { ...runs["runs/simba-0.json"], takes: { a: { file: `takes/n${n}`, model: "m" }, b: pair.takes[["a", "b"][n - 1]] } };
    assert.match(next(state), /every take that is kept with its work stands beside this text already/);
    assert.match(nextTake([first], { "runs/simba-9.json": pair }, "simba", "another"), /simba has 2 takes of the present text on m, and needs 4/);
  });
  test("a take of the changed skill counts once", () => {
    const twice = (runs) => {
      for (const run of Object.values(runs)) run.returned.id = run.returned.case + run.takes.a.file.slice(0, 9);
    };
    assert.match(verdict(compare({ edit: twice })), /counts one run twice, under two names/);
  });
  test("the takes of the present text: hold when only facts were corrected or small things added since, and not beyond", () => {
    const step = (change, skill) => ({ date: "2026-12-24", skill, change, why: "x", shown: "https://example.com/a", readers: "x" });
    const since = (change) => {
      const entry = { ...compare({ from: first.skill }), against: "2" };
      return verdict(entry, [step(change, "1"), step("fact", "2")]);
    };
    assert.equal(since("fact"), "");
    assert.equal(since("addition"), "");
    assert.match(since("owner"), /compares .* with/);
  });
  test("the line: a little less each time leads down as well", () => {
    // Entries by the line of today, one on top of the other. The runs are those of the last one; what counts is what they say.
    const edit = (runs) => Object.fromEntries(Object.entries(runs).map(([name, run]) => [name, JSON.parse(JSON.stringify(run).replaceAll(`"${first.skill}"`, '"b"'))]));
    const start = [first];
    const after = (now, ...before) => {
      const last = { ...compare({ ...now, edit }), against: "b" };
      const states = [start.at(-1).skill, ...before.map((_, n) => `s${n}`)];
      states[before.length] = "b";
      const free = (rows) => rows.map(({ run, ...row }) => row);
      const entries = before.map((o, n) => {
        const { cases, kept } = compare({ ...o, edit });
        return { ...last, skill: states[n + 1], against: states[n], cases: free(cases), kept: free(kept) };
      });
      compare({ ...now, edit });
      save(dir, [...start, ...entries, last]);
      return missingResults(dir, model).filter((e) => e.includes(`entry ${start.length + before.length + 1}:`)).join("\n");
    };
    const fewer = both({ cosec: [19, 1] });
    assert.equal(after(fewer, fewer), "");
    assert.match(after(fewer, fewer, fewer), /with the changes before it, answers more than 2 questions fewer/);
    // What is won where there are no rules hides no loss where there are some.
    const won = both({ cosec: [19, 1], none: [13, 0] });
    assert.match(after(won, won, won), /more than 2 questions fewer where there are rules/);
    const serious = { changed: [{ simba: [19, 1] }, {}] };
    assert.equal(after(serious, serious, serious), "");
    assert.match(after(serious, serious, serious, serious), /leaves more than 1\.5 serious findings a take more/);
    // What a change won by the line of before is no credit.
    start.push({ date: "2026-12-24", skill: "o", change: "method", why: "x", against: first.skill, cases: NAMES.map((name) => ({ case: name, questions: 20, skill: count(PRESENT[name]), against: count([PRESENT[name][0] - 1, 3]) })) });
    assert.equal(after(fewer, fewer), "");
    assert.match(after(fewer, fewer, fewer), /answers more than 2 questions fewer/);
    assert.match(after(serious, serious, serious, serious), /more than 1\.5 serious findings/);
  });
  test("the line: thirds that add up to it reach it", () => {
    const entry = compare({ changed: [{ none: [11, 0] }, {}] });
    const near = { ...entry, cases: entry.cases.map((c) => ({ ...c })) };
    assert.equal(verdict(near), "");
    const serious = compare({ changed: [{ cosec: [20, 4] }, { cosec: [20, 3] }], present: [{ cosec: [20, 3] }, { cosec: [20, 3] }, { cosec: [20, 2] }, { cosec: [20, 3] }] });
    assert.equal(verdict(serious), "");
  });
  test("a new entry is what comes out of all runs, and nobody chooses among them", () => {
    const entry = { ...compare(), date: day(0) };
    git(dir, "init", "-q", "-b", "main");
    save(dir, [first]);
    git(dir, "add", "-A", "--", ".", ":(exclude)*/runs/*", ":(exclude)*/takes/*");
    git(dir, "commit", "-qm", "x");
    const added = (e, before = []) => {
      save(dir, [first, ...before, e]);
      return spawnSync("node", [path.join(dir, "scripts/experiment.mjs"), "added", "main"], { encoding: "utf8" }).stderr;
    };
    const read = (name) => JSON.parse(fs.readFileSync(path.join(own, `runs/${name}.json`), "utf8"));
    const put = (name, run) => fs.writeFileSync(path.join(own, `runs/${name}.json`), JSON.stringify(run));
    const without = (name) => fs.rmSync(path.join(own, `runs/${name}.json`));
    const TAKES = /does not hold every take of the present text there was when it was measured/;
    assert.equal(added(entry), "");
    assert.match(added({ ...entry, kept: entry.kept.slice(1) }), TAKES);
    // An older reading than the last there was.
    put("cosec-00", { ...read("cosec-9"), date: "2026-12-22" });
    assert.equal(added(entry), "");
    assert.match(added({ ...entry, kept: entry.kept.map((k) => (k.run === "runs/cosec-9.json" ? { ...k, run: "runs/cosec-00.json" } : k)) }), TAKES);
    without("cosec-00");
    // More takes of the present text, made when the result was known, count for nothing, and nobody picks the bad ones.
    const late = (n, side) => ({ file: `takes/late-${n}-${side}`, model: "m" });
    put("cosec-late", { ...read("cosec-9"), date: "2026-12-25", takes: { a: late(1, "a"), b: late(1, "b") } });
    assert.equal(added(entry), "");
    assert.match(added({ ...entry, kept: [...entry.kept, { ...entry.kept[0], run: "runs/cosec-late.json" }] }), TAKES);
    without("cosec-late");
    // Takes of another model are no part of it.
    put("cosec-01", { ...read("cosec-9"), model: "older", date: "2026-12-22", takes: { a: { file: "takes/x", model: "older" }, b: { file: "takes/y", model: "older" } } });
    assert.equal(added(entry), "");
    without("cosec-01");
    // Whatever keeps a run of the text from counting, it is named, and then only the owner lets the change stand.
    const OWN = /does not hold the runs of its text as they are recorded: /;
    const again = { takes: { a: { file: "takes/new-simba-3", model: "m" }, b: read("simba-0").takes.b } };
    const uncounted = {
      "a third time, because it missed": { ...again, date: "2026-12-25" },
      "beside a text that stood before": { against: "0", date: "2026-12-22" },
      "on another model": { model: "older", date: "2026-12-22" },
      "on a case that nobody asks for any more": { returned: { ...read("simba-0").returned, case: "gone" } },
    };
    fs.writeFileSync(path.join(own, "takes/new-simba-3"), "x");
    for (const [name, change] of Object.entries(uncounted)) {
      put("simba-3", { ...read("simba-0"), ...change });
      assert.match(added(entry), /does not name in `others` every other run of its text: runs\/simba-3\.json/, name);
      const { others, cases, kept } = measured([first], runsOf(dir, "project-spec"), state, first.skill, NAMES);
      assert.deepEqual([cases.length, kept.length], [6, 12], name);
      const row = { ...entry.cases.find((c) => c.run === "runs/simba-0.json"), run: "runs/simba-3.json", beside: first.skill, model: "m" };
      if (change.returned) row.case = "gone";
      assert.deepEqual(others, [{ ...row, ...(change.against && { beside: "0" }), ...(change.model && { model: "older" }) }], name);
      assert.equal(added({ ...entry, others }), "", name);
      assert.match(verdict({ ...entry, others }), /has other runs that do not count \(`others`: runs\/simba-3\.json\), and needs the link to where the owner took it/, name);
      assert.equal(verdict({ ...entry, others, shown: "https://example.com/a" }), "", name);
      assert.match(added({ ...entry, others: [{ ...others[0], skill: { full: 20, serious: 0 } }] }), /does not name in `others`/, name);
      without("simba-3");
    }
    assert.match(added({ ...entry, others: [{ run: "runs/x.json" }] }), /every other run of its text: none/);
    // What was recorded later on the same day counts as later, whatever its name.
    const times = { ...runsOf(dir, "project-spec") };
    for (const [name, at] of [["cosec-0", "03"], ["cosec-1", "04"], ["cosec-9", "02"]]) times[`runs/${name}.json`] = { ...times[`runs/${name}.json`], date: "2026-12-24", at: `2026-12-24T${at}:00:00.000Z` };
    const pair = (at) => ({ ...times["runs/cosec-9.json"], at: `2026-12-24T${at}:00:00.000Z`, takes: { a: { file: "takes/p", model: "m" }, b: { file: "takes/q", model: "m" } } });
    const keptWith = (at) => measured([first], { ...times, "runs/cosec-0a.json": pair(at) }, state, first.skill, ["cosec"]).kept.length;
    assert.deepEqual(["01", "05"].map(keptWith), [6, 4]);
    // Beside no skill at all: that is no try.
    put("simba-3", { ...read("simba-0"), against: "without" });
    assert.equal(added(entry), "");
    put("simba-3", { ...read("simba-0"), ...again, date: "2026-12-25" });
    put("simba-late", { ...read("simba-9"), date: "2026-12-25", takes: { a: late(2, "a"), b: late(2, "b") } });
    const third = entry.cases.map((c) => (c.run === "runs/simba-1.json" ? { ...c, run: "runs/simba-3.json" } : c));
    assert.match(added({ ...entry, cases: third }), OWN);
    const runs = runsOf(dir, "project-spec");
    assert.deepEqual(measured([first], runs, state, first.skill, NAMES).kept.length, 12, "takes made meanwhile count for nothing");
    assert.match(enough([first], runs, "simba", state, "m"), /was measured 3 times on simba, and that is all: runs\/simba-0\.json, runs\/simba-1\.json, runs\/simba-3\.json/);
    assert.equal(enough([first], runs, "simba", "another", "m"), null);
    assert.equal(enough([first], runs, "simba", state, "newer"), null, "on a new model it begins anew");
    without("simba-3");
    without("simba-late");
    // A blank more, so that it is another text, and the runs of the one that missed named nowhere.
    put("simba-4", { ...read("simba-0"), skill: "0" });
    assert.match(added(entry), /runs\/simba-4\.json is of 0, a text that no entry speaks of/);
    put("simba-4", { ...read("simba-0"), skill: "0", against: "without" });
    assert.equal(added(entry), "");
    without("simba-4");
    // One take of a case is enough to take a change back, and then too all of them are named.
    const { kept, ...one } = { ...entry, takenBack: true, cases: entry.cases.filter((c) => c.run.endsWith("-0.json")) };
    assert.match(added(one), OWN);
    for (const name of NAMES) without(`${name}-1`);
    assert.equal(added(one), "");
    // Dropped after its first case: that one is entered, and no more was run.
    for (const name of ["simba", "none"]) without(`${name}-0`);
    const dropped = { ...one, cases: one.cases.filter((c) => c.case === "cosec") };
    assert.deepEqual([added(dropped), missingResults(dir, model).filter((x) => !x.includes("no entry")).join()], ["", ""]);
    // Its one case has ended since: then the run stands among the others.
    const { others } = measured([first], runsOf(dir, "project-spec"), state, first.skill, []);
    assert.deepEqual(others.map((o) => o.run), ["runs/cosec-0.json"]);
    for (const cases of [[], undefined]) {
      assert.equal(added({ ...dropped, cases, others }), "");
      assert.doesNotMatch(verdict({ ...dropped, cases, others }), /entry 2/);
      assert.match(added({ ...dropped, cases }), /does not name in `others`/);
      assert.match(verdict({ ...dropped, cases }), /needs every case/);
    }
    assert.match(added({ ...dropped, takenBack: undefined }), /needs simba, none too/);
    // Another change came first: what missed is entered beside the text for which it was measured, and does not stand.
    const other = { date: day(0), skill: "9", change: "owner", why: "x", shown: "https://example.com/a" };
    const checked = (e) => added(e, [other]) + verdict(e, [other]);
    assert.doesNotMatch(checked(dropped), /is compared with|does not hold/);
    assert.match(verdict({ ...dropped, against: "0" }, [other]), /is compared with 0, not with what stood before it \(9\)/);
    assert.match(verdict({ ...entry }, [other]), /is compared with .*, not with what stood before it \(9\)/);
  });
}

// What is added to what stands at `main`. A plain block, as above.
{
  const start = (cases) => {
    const dir = hub();
    if (cases) fs.writeFileSync(path.join(dir, EXPERIMENTS, "project-spec/cases.json"), JSON.stringify(cases));
    fs.mkdirSync(path.join(dir, EXPERIMENTS, "project-spec/runs"));
    fs.writeFileSync(path.join(dir, EXPERIMENTS, "project-spec/runs/1.json"), "{}");
    fs.mkdirSync(path.join(dir, EXPERIMENTS, "project-spec/takes"));
    fs.writeFileSync(path.join(dir, EXPERIMENTS, "project-spec/takes/1.patch.gz"), Buffer.from([31, 139, 0, 255]));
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
      const take = path.join(folder, name, "takes/1.patch.gz");
      const bytes = fs.readFileSync(take);
      fs.writeFileSync(take, Buffer.from([31, 139, 0, 254]));
      assert.match(added(dir).stderr, /takes\/1\.patch\.gz: runs are only added/);
      fs.writeFileSync(take, bytes);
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
    const cases = [{ case: "cosec", lost: "x" }, { case: "simba", lost: "y" }];
    // One take of one case is enough to take a change back, and not to let it stand.
    const method = { date: day(0), change: "method", takenBack: true, cases };
    assert.equal(reason(method), "");
    assert.match(reason({ ...method, takenBack: undefined }), /needs `kept`/);
    assert.match(reason({ ...method, cases: [cases[0], { case: "simba" }] }), /needs the `run` of every case/);
    fs.writeFileSync(file, JSON.stringify([cosec, { ...simba, until: day(0) }]));
    assert.equal(reason({ ...method, cases: cases.slice(0, 1) }), "");
    assert.match(reason({ ...method, takenBack: undefined, cases: cases.slice(0, 1) }), /needs simba too/);
    // A case from an entry on is asked of that entry and of those behind it, and of none before.
    for (const [from, why] of [[2, /needs simba too/], [3, /needs `kept`/]]) {
      const later = start([cosec, { ...simba, since: undefined, from }]);
      save(later, [...entries(later), { ...method, takenBack: undefined, cases: cases.slice(0, 1) }]);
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
  const edit = (file, change) => fs.writeFileSync(file, change(fs.readFileSync(file, "utf8")));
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
  fs.writeFileSync(path.join(dir, EXPERIMENTS, "project-spec/cases.json"), JSON.stringify([{ case: "simba", since: "2026-12-23", repository: origin, commit: before, task: "x" }]));
  git(dir, "init", "-q", "-b", "main");
  commit(dir);
  const older = stateOf(path.join(dir, SKILL));
  fs.appendFileSync(path.join(dir, SKILL, "SKILL.md"), "\nchanged\n");
  const tool = path.join(dir, "scripts/experiment.mjs");
  const prepare = (out, ...revision) => JSON.parse(execFileSync("node", [tool, "prepare", "project-spec", "simba", out, ...revision], { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] }));
  const out = path.join(tmp, "prepared");
  const args = prepare(out, "main");
  const { id, dir: folder, changed, kept, ...sides } = JSON.parse(fs.readFileSync(`${out}.sides/sides.json`, "utf8"));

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
    assert.deepEqual([id, folder, kept, args.ready], [args.id, args.dir, {}, { a: false, b: false }]);
  });

  test("a prepared case: puts nothing beside the skill that never stood", () => {
    git(dir, "checkout", "-q", "-b", "x");
    commit(dir);
    fs.appendFileSync(path.join(dir, SKILL, "SKILL.md"), "\nmore\n");
    const { stderr } = spawnSync("node", [tool, "prepare", "project-spec", "simba", path.join(tmp, "round"), "x"], { encoding: "utf8" });
    assert.match(stderr, /project-spec at x is [0-9a-f]{12}, a text that never stood/);
    assert.equal(fs.existsSync(path.join(tmp, "round")), false);
    edit(path.join(dir, SKILL, "SKILL.md"), (text) => text.replace("\nmore\n", ""));
    git(dir, "reset", "-q", "main");
    git(dir, "checkout", "-q", "main");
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

  test("a prepared case: what a doer made is kept, and stands beside the next one as if it had just been made", () => {
    const own = path.join(dir, EXPERIMENTS, "project-spec");
    const run = (...args) => spawnSync("node", [tool, ...args], { encoding: "utf8" });
    const put = (name, value) => {
      fs.writeFileSync(path.join(tmp, name), JSON.stringify(value));
      return path.join(tmp, name);
    };
    const ids = Array.from({ length: 20 }, (_, n) => `C${n + 1}`);
    const result = (args, a, b) => ({ id: args.id, case: "simba", questions: 20, findings: [], marks: [1, 2].map(() => ids.map((id, n) => ({ id, a: n < a ? 2 : 0, b: n < b ? 2 : 0 }))) });
    // The skill as it stands now is the present text.
    const was = fs.readFileSync(path.join(own, "results.json"), "utf8");
    save(dir, [{ ...JSON.parse(was)[0], skill: stateOf(path.join(dir, SKILL)) }]);
    const refused = run("prepare", "project-spec", "simba", path.join(tmp, "none"), "kept");
    assert.match(refused.stderr, /simba has 0 takes of the present text, and needs 4; make two at a time with `itself`/);
    assert.equal(fs.existsSync(path.join(tmp, "none")), false, "nothing is made when there is nothing to compare with");
    fs.appendFileSync(path.join(dir, SKILL, "SKILL.md"), "not yet\n");
    assert.match(run("prepare", "project-spec", "simba", path.join(tmp, "changed"), "itself").stderr, /is changed here .* make takes of the present text on `main`/);
    edit(path.join(dir, SKILL, "SKILL.md"), (text) => text.replace("not yet\n", ""));

    const two = prepare(path.join(tmp, "two"), "itself");
    assert.deepEqual([two.skills, two.ready], [{ a: true, b: true }, { a: false, b: false }]);
    for (const side of ["a", "b"]) {
      write(path.join(tmp, "two", side, "repo"), "AGENTS.md", `made by ${side}  \n`);
      write(path.join(tmp, "two", side, "repo"), "logo.bin", `\0${side}`);
      commit(path.join(tmp, "two", side, "repo"));
    }
    const file = put("two.json", result(two, 18, 20));
    assert.match(run("record", "project-spec", file, path.join(tmp, "two.sides/sides.json"), "m").stderr, /Usage/);
    assert.match(run("record", "project-spec", file, path.join(tmp, "two.sides/sides.json"), "m", "0", "x").stderr, /Say what the run cost/);
    assert.equal(run("record", "project-spec", file, path.join(tmp, "two.sides/sides.json"), "m", "900", "60").status, 0);
    assert.match(run("record", "project-spec", file, path.join(tmp, "two.sides/sides.json"), "M", "900", "60").stderr, /No run is on M yet, only on m; when it is the name of a new model, add `new-model`/);
    const runFile = (n) => fs.readdirSync(path.join(own, "runs")).map((name) => path.join(own, "runs", name)).sort((a, b) => (JSON.parse(fs.readFileSync(a, "utf8")).at < JSON.parse(fs.readFileSync(b, "utf8")).at ? -1 : 1))[n - 1];
    const recorded = JSON.parse(fs.readFileSync(runFile(1), "utf8"));
    // Two branches never write the same file, also on one day.
    const of = (side) => ({ file: `takes/${day(0)}-simba-${two.id.slice(0, 8)}-${side}.patch.gz`, model: "m" });
    assert.deepEqual([recorded.tokens, recorded.seconds, recorded.takes], [900, 60, { a: of("a"), b: of("b") }]);

    assert.match(run("prepare", "project-spec", "simba", path.join(tmp, "few"), "kept").stderr, /simba has 2 takes of the present text on m, and needs 4/);
    const more = prepare(path.join(tmp, "more"), "itself");
    for (const side of ["a", "b"]) {
      write(path.join(tmp, "more", side, "repo"), "AGENTS.md", `made by ${side}${side}  \n`);
      write(path.join(tmp, "more", side, "repo"), "logo.bin", `\0${side}${side}`);
      commit(path.join(tmp, "more", side, "repo"));
    }
    assert.equal(run("record", "project-spec", put("more.json", result(more, 19, 19)), path.join(tmp, "more.sides/sides.json"), "m", "900", "60").status, 0);

    fs.appendFileSync(path.join(dir, SKILL, "SKILL.md"), "\nchanged again\n");
    const taken = [];
    for (const n of [1, 2]) {
      const next = path.join(tmp, `next${n}`);
      const args = prepare(next, "kept");
      const { changed, kept, ...states } = JSON.parse(fs.readFileSync(`${next}.sides/sides.json`, "utf8"));
      const other = changed === "a" ? "b" : "a";
      assert.deepEqual([args.skills, args.ready], [{ [changed]: true, [other]: false }, { [changed]: false, [other]: true }]);
      assert.doesNotMatch(JSON.stringify(args), /takes\//);
      const maker = kept[other].file.at(-"-a.patch.gz".length + 1).repeat(kept[other].file.includes(two.id.slice(0, 8)) ? 1 : 2);
      // The new one starts from the case, and not from what the other has made.
      assert.equal(git(path.join(next, changed, "repo"), "rev-parse", "HEAD"), before);
      assert.equal(fs.readFileSync(path.join(next, other, "repo/AGENTS.md"), "utf8"), `made by ${maker}  \n`);
      assert.equal(fs.readFileSync(path.join(next, other, "repo/logo.bin"), "utf8"), `\0${maker}`);
      assert.equal(states[other], recorded.skill);
      assert.equal(fs.existsSync(path.join(next, other, "skill")), false);
      write(path.join(next, changed, "repo"), "AGENTS.md", "new\n");
      commit(path.join(next, changed, "repo"));
      const numbers = { [changed]: 20, [other]: 19 };
      const back = put(`next${n}.json`, result(args, numbers.a, numbers.b));
      assert.match(run("record", "project-spec", back, `${next}.sides/sides.json`, "newer", "500", "30", "new-model").stderr, /was made on m, and this run on newer, so it tells nothing/);
      assert.equal(run("record", "project-spec", back, `${next}.sides/sides.json`, "m", "500", "30").status, 0);
      taken.push(kept[other].file);
      // Its take is the one from before, not another one.
      assert.equal(JSON.parse(fs.readFileSync(runFile(n + 2), "utf8")).takes[other].file, kept[other].file);
    }
    assert.notEqual(taken[0], taken[1], "another take each time");
    assert.match(run("prepare", "project-spec", "simba", path.join(tmp, "third"), "kept").stderr, /was measured 2 times on simba, and that is all: /);
    assert.equal(fs.existsSync(path.join(tmp, "third")), false);
    // The second side is a copy of the first, and either may be the one that is kept.
    const skill = fs.readFileSync(path.join(dir, SKILL, "SKILL.md"), "utf8");
    fs.appendFileSync(path.join(dir, SKILL, "SKILL.md"), "\nand once more\n");
    const ready = new Set();
    for (let n = 0; n < 40 && ready.size < 2; n++) {
      const args = prepare(path.join(tmp, `kept${n}`), "kept");
      ready.add(args.ready.a ? "a" : "b");
      assert.equal(git(path.join(tmp, `kept${n}`, args.ready.a ? "b" : "a", "repo"), "rev-parse", "HEAD"), before);
      assert.match(fs.readFileSync(path.join(tmp, `kept${n}`, args.ready.a ? "a" : "b", "repo/AGENTS.md"), "utf8"), /^made by [ab]/);
    }
    assert.equal(ready.size, 2);
    fs.writeFileSync(path.join(dir, SKILL, "SKILL.md"), skill);

    const shown = run("takes", "project-spec").stdout;
    assert.match(shown, /simba: 4 takes of the present text, .* in full, 0 ± 0 serious\n  4 on m\n/);
    assert.match(shown, /A run took 700 tokens and 45 seconds on the mean \(4 runs\)/);
    const entry = run("entry", "project-spec");
    assert.match(entry.stderr, /rules \+1, bare 0, serious 0\. It reaches the line/);
    assert.doesNotMatch(entry.stderr, /Not entered yet/);
    fs.writeFileSync(path.join(own, "runs/2020-01-01-simba-1.json"), JSON.stringify({ ...recorded, date: "2020-01-01", skill: "7" }));
    assert.match(run("entry", "project-spec").stderr, /Not entered yet, and wanted as well: 7 \(`entry project-spec <state>`\)/);
    fs.rmSync(path.join(own, "runs/2020-01-01-simba-1.json"));
    const { cases, kept, against, takenBack } = JSON.parse(entry.stdout);
    assert.deepEqual([cases.map((c) => [c.skill.full, c.against.full]), kept.length, against, takenBack], [[[20, 19], [20, 19]], 4, recorded.skill, undefined]);
    // Measured and named as something else, it would hide what came out.
    const { cases: _, ...unmeasured } = JSON.parse(entry.stdout);
    const reasonOf = (e, earlier = entries(dir)) => unaddable({ ...unmeasured, why: "x", shown: "https://example.com/a", ...e }, { n: 2, previous: earlier.at(-1), cases: [], earlier, runs: runsOf(dir, "project-spec") });
    for (const change of ["fact", "owner"]) {
      assert.match(reasonOf({ change }), /was measured \(runs\/.*, runs\/.*\), and needs a `method` entry before this one/);
      assert.equal(reasonOf({ change }, [...entries(dir), { ...JSON.parse(entry.stdout), takenBack: true }]), null);
      assert.equal(reasonOf({ change, skill: "8" }), null);
    }
    // It is what `added` and the check want.
    save(dir, [...entries(dir), { ...JSON.parse(entry.stdout), why: "x" }]);
    assert.deepEqual(missingResults(dir, { plugins: local }), []);
    const twice = run("entry", "project-spec");
    assert.match(twice.stderr, /This is entry 2 already\n.*It reaches the line/s);
    assert.deepEqual(JSON.parse(twice.stdout), { ...JSON.parse(entry.stdout), why: "x" });
    // Asked again it is printed as it stands there.
    const [top, mine] = entries(dir);
    const marked = { ...mine, takenBack: true, shown: "https://example.com/a", notMeasured: "y" };
    save(dir, [top, marked]);
    const back = run("entry", "project-spec");
    assert.deepEqual(JSON.parse(back.stdout), marked);
    assert.match(back.stderr, /It reaches the line/);
    const good = fs.readFileSync(runFile(4), "utf8");
    const bad = JSON.parse(good);
    for (const rows of bad.returned.marks) for (const m of rows) m[bad.sides.skill] = 0;
    fs.writeFileSync(runFile(4), JSON.stringify(bad));
    assert.match(run("entry", "project-spec").stderr, /It does not stand: it answers fewer questions in full/, "why it was taken back");
    fs.writeFileSync(runFile(4), good);
    // Another text stood after it, and beside that one it was measured anew.
    save(dir, [top, mine, { date: day(0), skill: "9", change: "owner", why: "x", shown: "https://example.com/a" }]);
    fs.writeFileSync(path.join(own, "runs/9.json"), JSON.stringify({ ...JSON.parse(fs.readFileSync(runFile(3), "utf8")), against: "9", at: "2030-01-01" }));
    const anew = run("entry", "project-spec");
    assert.doesNotMatch(anew.stderr, /already/);
    assert.deepEqual([JSON.parse(anew.stdout).against, JSON.parse(anew.stdout).others.length], ["9", 2]);
    fs.rmSync(path.join(own, "runs/9.json"));
    // It was tried on top of a change that was taken back: nothing counts, and all is named.
    save(dir, [{ ...top, skill: "9" }]);
    const lost = JSON.parse(run("entry", "project-spec").stdout);
    assert.deepEqual([lost.against, lost.takenBack, lost.cases, lost.others.length], ["9", true, [], 2]);
    save(dir, [top, mine]);
    // Another change came first: measured twice, and still beside a text that no longer stands.
    save(dir, [...entries(dir).slice(0, -1), { date: day(0), skill: "9", change: "owner", why: "x", shown: "https://example.com/a" }]);
    const overtaken = run("entry", "project-spec");
    assert.match(overtaken.stderr, /enough only to take the change back/);
    const late = JSON.parse(overtaken.stdout);
    assert.deepEqual([late.takenBack, late.kept, late.against, late.cases.length], [true, undefined, recorded.skill, 2]);
    fs.rmSync(runFile(4));
    save(dir, entries(dir).slice(0, -1));
    const single = run("entry", "project-spec", stateOf(path.join(dir, SKILL)));
    assert.match(single.stderr, /enough only to take the change back/);
    assert.deepEqual([JSON.parse(single.stdout).takenBack, JSON.parse(single.stdout).kept], [true, undefined]);
    assert.match(run("entry", "project-spec", "0").stderr, /No run of 0 beside another text is recorded/);
    fs.writeFileSync(path.join(own, "results.json"), was);
  });

  test("a prepared case: what was made comes back whatever the settings of the computer, also when it is nothing", () => {
    const own = path.join(dir, EXPERIMENTS, "project-spec");
    const [results, SKILLS] = [fs.readFileSync(path.join(own, "results.json"), "utf8"), stateOf(path.join(dir, SKILL))];
    for (const folder of ["runs", "takes"]) fs.rmSync(path.join(own, folder), { recursive: true, force: true });
    save(dir, [{ ...JSON.parse(results)[0], skill: SKILLS }]);
    const config = path.join(tmp, "gitconfig");
    fs.writeFileSync(config, "[diff]\n\tnoprefix = true\n\texternal = /bin/echo\n[color]\n\tui = always\n[commit]\n\tgpgsign = true\n[core]\n\tautocrlf = input\n");
    const run = (...args) => spawnSync("node", [tool, ...args], { encoding: "utf8", env: { ...process.env, GIT_CONFIG_GLOBAL: config } });
    const folder = path.join(tmp, "odd");
    const args = prepare(folder, "itself");
    const repo = path.join(folder, "a/repo");
    write(repo, "AGENTS.md", "one\r\ntwo\n");
    write(repo, "\u00e4 b.sh", "run\n");
    fs.chmodSync(path.join(repo, "\u00e4 b.sh"), 0o755);
    fs.rmSync(path.join(repo, "Main.kt"));
    git(repo, "-c", "core.autocrlf=false", "add", "-A");
    git(repo, "commit", "-qm", "x");
    const tree = git(repo, "rev-parse", "HEAD^{tree}");
    const ids = Array.from({ length: 20 }, (_, n) => `C${n + 1}`);
    const file = path.join(tmp, "odd.json");
    fs.writeFileSync(file, JSON.stringify({ id: args.id, case: "simba", questions: 20, findings: [], marks: [1, 2].map(() => ids.map((id) => ({ id, a: 2, b: 2 }))) }));
    const recorded = run("record", "project-spec", file, `${folder}.sides/sides.json`, "m", "1", "1");
    assert.equal(recorded.stderr, "");
    // Two more that are known by their numbers alone, so that there are four.
    const only = JSON.parse(fs.readFileSync(path.join(own, "runs", fs.readdirSync(path.join(own, "runs"))[0]), "utf8"));
    fs.writeFileSync(path.join(own, "runs/2020-01-01-simba-1.json"), JSON.stringify({ ...only, date: "2020-01-01", takes: undefined }));
    fs.appendFileSync(path.join(dir, SKILL, "SKILL.md"), "\nfor the settings\n");
    const trees = new Set();
    for (let n = 0; n < 2; n++) {
      const out = path.join(tmp, `odd${n}`);
      const again = run("prepare", "project-spec", "simba", out, "kept");
      assert.equal(again.status, 0, again.stderr);
      const { kept } = JSON.parse(fs.readFileSync(`${out}.sides/sides.json`, "utf8"));
      const [side] = Object.keys(kept);
      const is = git(path.join(out, side, "repo"), "rev-parse", "HEAD^{tree}");
      // Side b of that run changed nothing.
      assert.equal(is, kept[side].file.endsWith("-a.patch.gz") ? tree : git(repo, "rev-parse", "before^{tree}"));
      trees.add(is);
      // As if the changed skill had stood beside it, so that the other one comes next.
      const beside = { ...only, date: "2030-01-01", skill: stateOf(path.join(dir, SKILL)), takes: { a: { file: "x", model: "m" }, b: kept[side] }, sides: { skill: "a", against: "b" } };
      fs.writeFileSync(path.join(own, `runs/2030-01-01-simba-${n + 2}.json`), JSON.stringify(beside));
    }
    assert.equal(trees.size, 2);
    fs.writeFileSync(path.join(own, "results.json"), results);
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
    const made = path.join(dir, "made");
    for (const side of ["a", "b"]) {
      fs.mkdirSync(path.join(made, side, "repo"), { recursive: true });
      git(path.join(made, side, "repo"), "init", "-q");
      git(path.join(made, side, "repo"), "commit", "-q", "--allow-empty", "-m", "x");
      git(path.join(made, side, "repo"), "tag", "before");
    }
    const sides = put("sides.json", { id: "1", dir: made, changed: "b", kept: {}, a: "older", b: "newer" });
    const record = (value, from = sides, model = "claude-sonnet-x") => spawnSync("node", [path.join(dir, "scripts/experiment.mjs"), "record", "project-spec", put("out.json", value), from, model, "7", "5"], { encoding: "utf8" });
    // As the Workflow tool writes it.
    const row = JSON.parse(record({ summary: "", result: out, logs: [] }).stdout);
    const name = `runs/${day(0)}-cosec-1.json`;
    assert.deepEqual(row, { case: "cosec", questions: 20, skill: { full: 20, serious: 0, bytes: 200 }, against: { full: 12, serious: 1, bytes: 100 }, run: name });
    const kept = JSON.parse(fs.readFileSync(path.join(dir, EXPERIMENTS, "project-spec", name), "utf8"));
    const take = (side) => `takes/${day(0)}-cosec-1-${side}.patch.gz`;
    assert.equal(kept.at.slice(0, 10), kept.date);
    assert.deepEqual(kept, { date: day(0), at: kept.at, model: "claude-sonnet-x", tokens: 7, seconds: 5, takes: { a: { file: take("a"), model: "claude-sonnet-x" }, b: { file: take("b"), model: "claude-sonnet-x" } }, skill: "newer", against: "older", sides: { skill: "b", against: "a" }, returned: out });
    assert.match(record(out).stderr, /recorded already, as runs\//);
    const second = put("other.json", { id: "2", dir: made, changed: "a", kept: {}, a: "newer", b: "older" });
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

  test("the workflow: a side that was made before is not made again, and read and marked like the other", async () => {
    const { prompts, out } = await run({ args: { ...args, skills: { a: true, b: false }, ready: { a: false, b: true } }, right: { b: ids.slice(0, 15) } });
    assert.deepEqual(Object.keys(prompts).filter((label) => label.startsWith("task")), ["task a"]);
    for (const label of ["view b", "answer b", "read through b"]) assert.ok(prompts[label], label);
    assert.deepEqual([out.result.a.full, out.result.b.full], [20, 15]);
    // Nobody who reads or marks is told which side it is.
    for (const [label, prompt] of Object.entries(prompts)) if (!label.startsWith("task")) assert.doesNotMatch(prompt, /made before|\bready\b|\bkept\b/i, label);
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
