#!/usr/bin/env node
// Prepares the runs of an experiment on a skill kept here, and holds its results.
//
//   node scripts/experiment.mjs state <skill>
//   node scripts/experiment.mjs prepare <skill> <case> <new folder> [kept | itself | <git revision to compare with>]
//   node scripts/experiment.mjs view <repository> <new folder>
//   node scripts/experiment.mjs record <skill> <file with the result> <sides.json> <model> <tokens> <seconds> [new-model]
//   node scripts/experiment.mjs takes <skill>
//   node scripts/experiment.mjs entry <skill> [<state>]
//   node scripts/experiment.mjs added <git revision>
//   node scripts/experiment.mjs facts <git revision>
//
// `prepare` clones the repository of the case at its commit once for each
// side, puts the skill beside it as it is in this checkout, and on the other side
// `kept`, what a take of the present text made, which is only read once more;
// `itself`, the same skill, for two takes of the present text; the skill as it was
// at the revision; or nothing, for no skill at all. It prints the arguments for
// the workflow .claude/workflows/skill-experiment.js. The answers go into
// `<new folder>.key` and which side is which into `<new folder>.sides`: away
// from where the sides work, and apart, because the graders open the answers.
// `view` makes what readers get to see. `record` keeps what the workflow
// returned, what each doer made, and what it cost. `takes` shows how much the
// takes of the present text differ, and which questions tell anything. `entry`
// writes the entry for the skill as it is here, or as it was in a state, and names
// in it the runs that do not count. `added` refuses results that were changed or
// removed since the revision, and new ones that do not fit it.
// `facts` refuses what a session may not merge itself (AGENTS.md, step 6), as
// far as a machine can tell.
import { execFileSync } from "node:child_process";
import { randomInt, randomUUID } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { isDeepStrictEqual } from "node:util";
import { gunzipSync, gzipSync } from "node:zlib";
import { PATHS, deriveFiles, loadPlugins } from "./lib/catalog.mjs";
import { EXPERIMENTS, WITHOUT, casesOf, changedParts, countOf, gains, enough, isSource, isWhole, judge, keepsCases, measured, nextTake, onlyAdds, rowOf, runsOf, sameText, skillDir, standing, stateOf, takesOf, tries, unaddable } from "./lib/experiments.mjs";
import { SkillsError, fail, formatJson, listDirs, listTree, readJson } from "./lib/fsutil.mjs";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const git = (cwd, ...args) => execFileSync("git", args, { cwd, stdio: ["ignore", "pipe", "inherit"], maxBuffer: 1 << 28 });

/** The first bytes of a rule file that every agent tool reads (project-spec's diagnose.py names the tools). */
export const READ = 24_000;

function fresh(dir) {
  if (fs.existsSync(dir)) fail(`${dir} exists already`);
  fs.mkdirSync(dir, { recursive: true });
  return path.resolve(dir);
}

/** Leaves the case's commit and what came before it: a later commit may hold the task's solution. */
function forgetTheRest(repo, commit) {
  git(repo, "checkout", "-q", "--detach", commit);
  if (String(git(repo, "remote"))) git(repo, "remote", "remove", "origin");
  const refs = String(git(repo, "for-each-ref", "--format=%(refname)")).split("\n").filter(Boolean);
  for (const ref of refs) git(repo, "update-ref", "-d", ref);
  git(repo, "checkout", "-q", "-b", "work");
  git(repo, "tag", "before");
  git(repo, "reflog", "expire", "--expire=now", "--all");
  git(repo, "gc", "-q", "--prune=now");
}

/** Makes it a repository that never had rules: the files go, and the history that shows them. */
function withoutRules(repo) {
  const rules = String(git(repo, "ls-files", "-z")).split("\0").filter((f) => /(^|\/)((AGENTS|CLAUDE|CONTRIBUTING|GEMINI)\.md$|copilot-instructions\.md$|pull_request_template\.md$|skills\/)/i.test(f));
  git(repo, "rm", "-q", "--", ...rules);
  const tree = String(git(repo, "write-tree")).trim();
  forgetTheRest(repo, String(git(repo, "-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit-tree", tree, "-m", "initial")).trim());
}

/** What was made in a repository since the tag `before`, and only when it can be put back. Unlike `git diff`, `diff-tree` takes no notice of the settings of this computer. */
function patchOf(repo) {
  const patch = git(repo, "diff-tree", "-p", "--binary", "--full-index", "before", "HEAD");
  const index = { cwd: repo, env: { ...process.env, GIT_INDEX_FILE: path.join(repo, ".git", "put-back") } };
  const put = (args, input) => String(execFileSync("git", args, { ...index, input })).trim();
  put(["read-tree", "before"]);
  if (patch.length) put(["apply", "--cached", "--binary", "--whitespace=nowarn", "-"], patch);
  if (put(["write-tree"]) !== String(git(repo, "rev-parse", "HEAD^{tree}")).trim()) fail(`What was made in ${repo} cannot be put back from its patch`);
  return patch;
}

/** Rule files, and every page of the repository that one of them names, however it does. */
function ruleFiles(repository) {
  const seen = new Set(listTree(repository).filter((p) => /(^|\/)(AGENTS|CLAUDE|CONTRIBUTING)\.md$/.test(p) && !/\/(\.git|node_modules)\//.test(p)));
  for (const file of seen) {
    const text = fs.readFileSync(path.join(repository, file), "utf8");
    for (const [name] of text.matchAll(/[\w./-]+\.md\b/g)) {
      for (const from of [path.posix.dirname(file), "."]) {
        const rel = `./${path.posix.normalize(path.posix.join(from, name))}`;
        const abs = path.join(repository, rel);
        if (!rel.startsWith("./..") && fs.existsSync(abs) && fs.lstatSync(abs).isFile()) seen.add(rel);
      }
    }
  }
  return [...seen];
}

const lines = (output) => String(output).split("\n").filter(Boolean);
const show = (revision, rel) => String(git(root, "show", `${revision}:${rel}`));

/** The entries of every skill, with how many of them stood at the revision, and the cases of that time. */
function sinceThen(revision) {
  const then = {};
  for (const rel of lines(git(root, "ls-tree", "-r", "--name-only", revision, "--", EXPERIMENTS))) {
    const [, skill, ...name] = rel.split("/");
    if (rel.endsWith(".json")) (then[skill] ??= {})[name.join("/")] = JSON.parse(show(revision, rel));
    else if (rel.endsWith(".gz")) (then[skill] ??= {})[name.join("/")] = git(root, "show", `${revision}:${rel}`);
  }
  const now = (skill, name) => {
    const file = path.join(root, EXPERIMENTS, skill, name);
    if (!fs.existsSync(file)) return null;
    return name.endsWith(".gz") ? fs.readFileSync(file) : readJson(file);
  };
  const skills = listDirs(path.join(root, EXPERIMENTS));
  const all = Object.fromEntries(skills.map((skill) => [skill, { entries: now(skill, "results.json") ?? [], stood: 0, cases: [], runs: [] }]));
  for (const [skill, files] of Object.entries(then)) {
    const { "results.json": was = [], ...others } = files;
    // A skill that got another name takes its folder along.
    const moved = files["results.json"] && !now(skill, "results.json");
    const here = moved ? skills.find((s) => !then[s] && onlyAdds(was, all[s].entries)) : skill;
    if (!all[here] || !onlyAdds(was, all[here].entries)) fail(`${EXPERIMENTS}/${skill}/results.json: entries are only added, never changed or removed`);
    for (const [name, old] of Object.entries(others)) {
      const is = now(here, name);
      if (is && (name === "cases.json" ? keepsCases(old, is) : isDeepStrictEqual(old, is))) continue;
      fail(`${EXPERIMENTS}/${here}/${name}: ${/^(runs|takes)\//.test(name) ? "runs are only added, never changed or removed" : "earlier results were measured with it; end the case with `until` and add another"}`);
    }
    all[here] = { entries: all[here].entries, stood: was.length, cases: others["cases.json"] ?? [], runs: Object.keys(others) };
  }
  return all;
}

const entriesOf = (skill) => readJson(path.join(root, EXPERIMENTS, skill, "results.json"));
/** The states that teach what the last standing entry stands for. */
const present = (entries) => sameText(entries, standing(entries));
const round = (n) => Math.round(n * 100) / 100;
const today = () => new Date().toJSON().slice(0, 10);

/** A folder with a skill as it was at a revision. */
function skillAt(revision, source) {
  const rel = path.relative(root, source).split(path.sep).join("/");
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "skill-"));
  process.on("exit", () => fs.rmSync(dir, { recursive: true, force: true }));
  execFileSync("tar", ["-x", "-C", dir, `--strip-components=${rel.split("/").length}`], { input: git(root, "archive", revision, rel) });
  return dir;
}

const commands = {
  state: (skill) => console.log(stateOf(skillDir(root, loadPlugins(root), skill))),

  prepare(skill, name, target, revision) {
    const cases = readJson(path.join(root, EXPERIMENTS, skill, "cases.json"));
    const chosen = cases.find((c) => c.case === name) ?? fail(`No case ${name}; there are ${cases.map((c) => c.case).join(", ")}`);
    const source = skillDir(root, loadPlugins(root), skill);
    const exam = readJson(path.join(root, EXPERIMENTS, skill, `${name}.json`));
    // Whether there is anything to compare with is asked before a folder is made.
    const entries = entriesOf(skill);
    const again = revision === "kept" && nextTake(entries, runsOf(root, skill), name, stateOf(source));
    if (typeof again === "string") fail(again);
    const done = again && enough(entries, runsOf(root, skill), name, stateOf(source), again.model);
    if (done) fail(done);
    if (revision === "itself" && !present(entries).has(stateOf(source))) fail(`${skill} is changed here (${stateOf(source)}); make takes of the present text on \`main\``);
    const older = revision && !["kept", "itself"].includes(revision) ? skillAt(revision, source) : null;
    // Whoever turned the sides round would have a run of a change that no entry has to name.
    if (older && !entries.some((e) => !e.takenBack && e.skill === stateOf(older))) fail(`${skill} at ${revision} is ${stateOf(older)}, a text that never stood; change the skill here, and compare it with \`kept\``);
    const out = fresh(target);
    const key = path.join(fresh(`${out}.key`), "key.json");
    fs.writeFileSync(key, JSON.stringify(exam, null, 1));
    const sidesFile = path.join(fresh(`${out}.sides`), "sides.json");
    // Ties a result to its sides: `record` refuses those of another preparation.
    const id = randomUUID();
    const changedSide = ["a", "b"][randomInt(2)];
    const sides = {};
    for (const side of ["a", "b"]) {
      const dir = path.join(out, side);
      fs.mkdirSync(dir);
      const repo = path.join(dir, "repo");
      if (side === "a") {
        execFileSync("git", ["clone", "-q", chosen.repository, repo], { stdio: "inherit" });
        forgetTheRest(repo, chosen.commit);
        if (chosen.bare) withoutRules(repo);
      } else fs.cpSync(path.join(out, "a", "repo"), repo, { recursive: true, verbatimSymlinks: true });
    }
    // Only now is anything put into them: the second is a copy of the first, and both start from the case.
    for (const side of ["a", "b"]) {
      const dir = path.join(out, side);
      const repo = path.join(dir, "repo");
      if (side === changedSide || revision === "itself") {
        sides[side] = stateOf(source);
        fs.cpSync(source, path.join(dir, "skill"), { recursive: true });
      } else if (again) {
        const run = readJson(path.join(root, EXPERIMENTS, skill, again.run));
        sides[side] = run[Object.keys(run.sides).find((role) => run.sides[role] === again.side)];
        // A copied checkout looks changed to git until it has looked at every file.
        git(repo, "update-index", "-q", "--refresh");
        const patch = gunzipSync(fs.readFileSync(path.join(root, EXPERIMENTS, skill, again.file)));
        // A doer may have changed nothing, and git takes no empty patch.
        if (patch.length) execFileSync("git", ["apply", "--index", "--binary", "--whitespace=nowarn", "-"], { cwd: repo, input: patch });
        const tree = String(git(repo, "write-tree")).trim();
        git(repo, "update-ref", "HEAD", String(git(repo, "-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit-tree", tree, "-p", "HEAD", "-m", "x")).trim());
      } else if (older) {
        sides[side] = stateOf(older);
        fs.cpSync(older, path.join(dir, "skill"), { recursive: true });
      } else sides[side] = WITHOUT;
    }
    const other = changedSide === "a" ? "b" : "a";
    fs.writeFileSync(sidesFile, JSON.stringify({ id, dir: out, changed: changedSide, kept: again ? { [other]: { file: again.file, model: again.model } } : {}, ...sides }, null, 1));
    const ready = { a: false, b: false, ...(again && { [other]: true }) };
    const skills = Object.fromEntries(Object.entries(sides).map(([side, what]) => [side, what !== WITHOUT && !ready[side]]));
    const questions = exam.map(({ id, question }) => ({ id, question }));
    console.log(JSON.stringify({ id, case: name, dir: out, key, tool: fileURLToPath(import.meta.url), task: chosen.task, skills, ready, questions }));
  },

  view(repository, target) {
    const out = fresh(target);
    // For who reads old against new: both states, and nothing of who did it or how.
    const repo = path.join(out, "repo");
    execFileSync("git", ["clone", "-q", "--no-hardlinks", repository, repo], { stdio: "inherit" });
    const commit = (tree, message, ...parent) =>
      String(git(repo, "-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit-tree", `${tree}^{tree}`, "-m", message, ...parent)).trim();
    const before = commit("before", "before");
    const after = commit("HEAD", "after", "-p", before);
    forgetTheRest(repo, after);
    git(repo, "tag", "-f", "before", before);
    // For who answers from the rules alone: as much of each as every tool reads.
    const files = ruleFiles(repo);
    // What is not committed would count as not done.
    const rules = new Set([...files, ...ruleFiles(repository)]);
    const open = String(git(repository, "status", "--porcelain", "-z", "--no-renames", "--untracked-files=all")).split("\0").map((line) => line.slice(3));
    const left = open.filter((file) => rules.has(`./${file}`));
    if (left.length) fail(`not committed: ${left.join(", ")}`);
    for (const file of files) {
      const to = path.join(out, "rules", file);
      fs.mkdirSync(path.dirname(to), { recursive: true });
      fs.writeFileSync(to, fs.readFileSync(path.join(repo, file)).subarray(0, READ));
    }
    const changed = String(git(repo, "diff", "--name-only", "before", "HEAD")).split("\n").filter(Boolean).length;
    const bytes = files.filter((f) => /(^|\/)(AGENTS|CLAUDE|CONTRIBUTING)\.md$/.test(f)).reduce((sum, f) => sum + fs.statSync(path.join(repo, f)).size, 0);
    console.log(JSON.stringify({ files: files.length, changed, bytes }));
  },

  record(skill, file, sidesFile, model, tokensUsed, secondsTaken, isNew) {
    const [tokens, seconds] = [Number(tokensUsed), Number(secondsTaken)];
    if (!(tokens > 0 && seconds > 0)) fail("Say what the run cost, in tokens and in seconds, as the Workflow tool reported it");
    const home = path.join(root, EXPERIMENTS, skill);
    if (!fs.existsSync(path.join(home, "cases.json"))) fail(`No cases of ${skill}`);
    const given = readJson(file);
    // The output file of the Workflow tool holds more than what the script returned.
    const returned = given.marks || given.lost ? given : given.result;
    if (returned?.lost) fail(`${file} holds no result, because it was lost: ${returned.lost.join("; ")}`);
    if (!isWhole(returned)) fail(`${file} holds no whole result of the workflow`);
    if (returned.model && !model.includes(returned.model)) fail(`${file} was made with ${returned.model}, not with ${model}`);
    const { id, dir, changed, kept, ...states } = readJson(sidesFile);
    if (!id || id !== returned.id) fail(`${sidesFile} belongs to another preparation than ${file}`);
    // A name written wrongly would part this run from all others for good.
    const known = new Set(Object.values(runsOf(root, skill)).map((run) => run.model));
    if (known.size && !known.has(model) && isNew !== "new-model") fail(`No run is on ${model} yet, only on ${[...known].join(", ")}; when it is the name of a new model, add \`new-model\``);
    const older = Object.values(kept).find((take) => take.model !== model);
    if (older) fail(`${older.file} was made on ${older.model}, and this run on ${model}, so it tells nothing; make four new takes of the present text first, two at a time with \`itself\``);
    const sides = { skill: changed, against: changed === "a" ? "b" : "a" };
    const at = new Date().toJSON();
    const run = { date: at.slice(0, 10), at, model, tokens, seconds, skill: states[sides.skill], against: states[sides.against], sides, takes: { ...kept }, returned };
    const runs = path.join(home, "runs");
    fs.mkdirSync(runs, { recursive: true });
    const same = fs.readdirSync(runs).find((name) => name.endsWith(".json") && readJson(path.join(runs, name)).returned.id === id);
    if (same) fail(`${file} is recorded already, as runs/${same}`);
    // With a part of the id and no number, or two branches would write the same file on one day.
    const name = `${run.date}-${returned.case}-${id.slice(0, 8)}`;
    // What a doer made, so that it can be read once more beside another.
    for (const side of ["a", "b"].filter((s) => !run.takes[s])) {
      const take = `takes/${name}-${side}.patch.gz`;
      fs.mkdirSync(path.join(home, "takes"), { recursive: true });
      fs.writeFileSync(path.join(home, take), gzipSync(patchOf(path.join(dir, side, "repo")), { level: 9 }));
      run.takes[side] = { file: take, model };
    }
    fs.writeFileSync(path.join(runs, `${name}.json`), formatJson(run));
    console.log(JSON.stringify(rowOf(`runs/${name}.json`, run)));
  },

  takes(skill) {
    const entries = entriesOf(skill);
    const runs = runsOf(root, skill);
    for (const { case: name } of casesOf(judge(root, skill).cases, entries.length + 1, today())) {
      const takes = takesOf(runs, present(entries), name);
      const mean = (of) => takes.reduce((total, t) => total + of(t), 0) / takes.length;
      const spread = (of) => Math.sqrt(takes.reduce((total, t) => total + (of(t) - mean(of)) ** 2, 0) / (takes.length - 1));
      const show = (key) => `${round(mean((t) => t[key]))}${takes.length > 1 ? ` ± ${round(spread((t) => t[key]))}` : ""}`;
      console.log(`${name}: ${takes.length} takes of the present text${takes.length ? `, ${show("full")} in full, ${show("serious")} serious` : ""}`);
      const models = [...new Set(takes.map((t) => t.model))].map((model) => `${takes.filter((t) => t.model === model).length} on ${model}`);
      if (models.length) console.log(`  ${models.join(", ")}${models.length > 1 ? "; only those of one model count together" : ""}`);
      if (!takes.length) continue;
      const times = {};
      for (const { run, side } of takes) for (const { id } of runs[run].returned.marks[0]) times[id] = (times[id] ?? 0) + runs[run].returned.marks.every((rows) => rows.find((r) => r.id === id)[side] === 2);
      const those = (test) => Object.keys(times).filter((id) => test(times[id])).join(" ") || "none";
      console.log(`  in full every time, so they can only show a loss: ${those((n) => n === takes.length)}\n  never in full, so they can only show a gain: ${those((n) => n === 0)}\n  now so, now so: ${those((n) => n > 0 && n < takes.length)}`);
    }
    const cost = Object.values(runs).filter((r) => r.tokens);
    if (cost.length) console.log(`A run took ${Math.round(cost.reduce((total, r) => total + r.tokens, 0) / cost.length)} tokens and ${Math.round(cost.reduce((total, r) => total + r.seconds, 0) / cost.length)} seconds on the mean (${cost.length} runs)`);
  },

  entry(skill, state = stateOf(skillDir(root, loadPlugins(root), skill))) {
    const all = entriesOf(skill);
    const runs = runsOf(root, skill);
    // Asked again, it is judged by what stood above it; but beside a text that stood later it was measured anew.
    const last = all.findLastIndex((e) => e.skill === state && e.change === "method");
    const later = all.slice(last + 1).filter((e) => !e.takenBack).map((e) => e.skill);
    const at = tries(runs, state).some(([, run]) => later.includes(run.against)) ? -1 : last;
    const entries = at < 0 ? all : all.slice(0, at);
    const was = all[at] ?? {};
    // Beside the text that stands now, or beside the last one before it for which it was measured.
    const texts = entries.filter((e) => !e.takenBack).map((e) => e.skill).reverse();
    // Where that one was taken back itself, none counts, and all are named beside the present text.
    if (!tries(runs, state).length) fail(`No run of ${state} beside another text is recorded`);
    const against = texts.find((text) => tries(runs, state).some(([, run]) => sameText(entries, text).has(run.against))) ?? texts[0];
    const { cases: exams, bare, reason } = judge(root, skill);
    const date = was.date ?? today();
    const names = casesOf(exams, entries.length + 1, date).map((c) => c.case);
    const { cases, kept, others } = measured(entries, runs, state, against, names);
    const entry = { date, skill: state, change: "method", why: was.why ?? "", against, cases };
    for (const key of ["shown", "notMeasured"]) if (was[key]) entry[key] = was[key];
    // One take of a case, or one beside a text that no longer stands, is enough only to take the change back.
    if (against === texts[0] && names.every((name) => cases.filter((c) => c.case === name).length === 2)) entry.kept = kept;
    if (!entry.kept || was.takenBack) entry.takenBack = true;
    if (others.length) entry.others = others;
    const why = reason([...entries, { ...entry, why: "x", takenBack: !entry.kept }], entries.length);
    console.log(formatJson(entry));
    const open = [...new Set(Object.values(runs).map((run) => run.skill))].filter((text) => text !== state && tries(runs, text).length && !all.some((e) => e.skill === text));
    if (at >= 0) console.error(`This is entry ${at + 1} already`);
    if (open.length) console.error(`Not entered yet, and wanted as well: ${open.join(", ")} (\`entry ${skill} <state>\`)`);
    const by = Object.entries(gains(entry, bare)).map(([key, n]) => `${key} ${n > 0 ? "+" : ""}${round(n)}`);
    console.error(`A take of the changed skill against one of the present, on the mean: ${by.join(", ")}. ${why ? `It does not stand: it ${why}` : !entry.kept ? "It is enough only to take the change back" : "It reaches the line"}`);
  },

  added(revision) {
    for (const [skill, { entries, stood, cases, runs: before }] of Object.entries(sinceThen(revision))) {
      // A text that was tried is entered, or nobody would know of the tries that missed.
      const texts = new Set(entries.map((e) => e.skill));
      for (const [name, run] of Object.entries(runsOf(root, skill))) {
        if (!before.includes(name) && run.against !== WITHOUT && !texts.has(run.skill)) fail(`${EXPERIMENTS}/${skill}/${name} is of ${run.skill}, a text that no entry speaks of; \`experiment.mjs entry ${skill} ${run.skill}\` writes one`);
      }
      for (const [n, entry] of [...entries.entries()].slice(stood)) {
        const reason = unaddable(entry, { n: n + 1, previous: entries[n - 1], cases, earlier: entries.slice(0, n), runs: runsOf(root, skill) });
        if (reason) fail(`${EXPERIMENTS}/${skill}/results.json, entry ${n + 1}: ${reason}`);
      }
    }
    console.log("Results are only added");
  },

  facts(revision) {
    const reasons = [];
    const added = Object.entries(sinceThen(revision)).flatMap(([skill, { entries, stood }]) => entries.slice(stood).map((entry) => [skill, entry]));
    if (!added.length) reasons.push("no new entry says what is corrected");
    for (const [skill, { change, shown }] of added) {
      if (change !== "fact") reasons.push(`${skill}: a new entry is of the change "${change}"`);
      else if (!isSource(shown)) reasons.push(`${skill}: ${shown} is neither GitHub at a full commit hash nor a page of a tool maker's documentation`);
    }
    const model = loadPlugins(root);
    const derived = deriveFiles(root, model);
    const local = model.plugins.filter((p) => p.kind === "local");
    const isText = (rel) => rel.endsWith(".md") && local.some((p) => p.skills.some((skill) => rel.startsWith(`${PATHS.plugins}/${p.name}/skills/${skill}/`)));
    const isManifest = (rel) => rel.endsWith(".json") && derived.has(rel) && local.some((p) => rel.startsWith(`${PATHS.plugins}/${p.name}/`));
    const changes = [
      ...lines(git(root, "diff", "--name-status", "--no-renames", revision)).map((line) => line.split("\t")),
      ...lines(git(root, "ls-files", "--others", "--exclude-standard")).map((rel) => ["A", rel]),
    ];
    for (const [status, rel] of changes) {
      if (/^experiments\/[^/]+\/results\.json$/.test(rel)) continue;
      if (status !== "M") {
        reasons.push(`${rel} is new, gone or of another kind`);
        continue;
      }
      const [was, is] = [show(revision, rel), fs.readFileSync(path.join(root, rel), "utf8")];
      const withoutVersion = (text) => ({ ...JSON.parse(text), version: "" });
      if (isText(rel)) reasons.push(...changedParts(was, is).map((kind) => `${rel}: ${kind} is not the same as before`));
      else if (isManifest(rel)) {
        if (!isDeepStrictEqual(withoutVersion(was), withoutVersion(is))) reasons.push(`${rel}: more than the version changed`);
      } else if (!derived.has(rel) || Object.hasOwn(PATHS.readmes, rel)) reasons.push(`${rel} is no Markdown of a skill kept here`);
    }
    if (reasons.length) fail(`the owner merges this, because\n- ${reasons.join("\n- ")}`);
    console.log("As far as a machine can tell, only facts are corrected. Whether the sources are right, and neither a step nor a warning changed, a reader has to tell");
  },
};

const [command, ...args] = process.argv.slice(2);
const needed = { state: 1, prepare: 3, view: 2, record: 6, takes: 1, entry: 1, added: 1, facts: 1 };
if (!Object.hasOwn(needed, command ?? "") || args.length < needed[command]) {
  console.error("Usage: node scripts/experiment.mjs state <skill> | prepare <skill> <case> <folder> [kept | itself | <revision>] | view <repository> <folder> | record <skill> <file> <sides.json> <model> <tokens> <seconds> [new-model] | takes <skill> | entry <skill> [<state>] | added <revision> | facts <revision>");
  process.exit(2);
}
try {
  commands[command](...args);
} catch (error) {
  if (!(error instanceof SkillsError)) throw error;
  console.error(`Error: ${error.message}`);
  process.exitCode = 1;
}
