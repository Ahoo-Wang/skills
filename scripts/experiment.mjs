#!/usr/bin/env node
// Prepares the runs of an experiment on a skill kept here, and reads its state.
//
//   node scripts/experiment.mjs state <skill>
//   node scripts/experiment.mjs prepare <skill> <case> <new empty folder> [<git revision to compare with>]
//   node scripts/experiment.mjs rules <repository> <new folder>
//
// `prepare` clones the repository of the case at its commit once for each
// side, puts the skill beside it (as it is in this checkout, and as it was at
// the revision, or no skill at all without one), and prints the arguments for
// the workflow .claude/workflows/skill-experiment.js. Which side is which is
// in sides.json, which no reader or grader is shown. `rules` copies nothing
// but the rule files, for the reader who has to answer from them alone.
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { loadPlugins } from "./lib/catalog.mjs";
import { EXPERIMENTS, skillDir, stateOf } from "./lib/experiments.mjs";
import { SkillsError, fail, listTree, readJson } from "./lib/fsutil.mjs";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const git = (cwd, ...args) => execFileSync("git", args, { cwd, stdio: ["ignore", "pipe", "inherit"], maxBuffer: 1 << 28 });

function fresh(dir) {
  if (fs.existsSync(dir)) fail(`${dir} exists already`);
  fs.mkdirSync(dir, { recursive: true });
  return path.resolve(dir);
}

/** Leaves the case's commit and what came before it: a later commit may hold the task's solution. */
function forgetTheRest(repo, commit) {
  git(repo, "checkout", "-q", "--detach", commit);
  git(repo, "remote", "remove", "origin");
  const refs = String(git(repo, "for-each-ref", "--format=%(refname)")).split("\n").filter(Boolean);
  for (const ref of refs) git(repo, "update-ref", "-d", ref);
  git(repo, "checkout", "-q", "-b", "work");
  git(repo, "tag", "before");
  git(repo, "reflog", "expire", "--expire=now", "--all");
  git(repo, "gc", "-q", "--prune=now");
}

const commands = {
  state: (skill) => console.log(stateOf(skillDir(root, loadPlugins(root), skill))),

  prepare(skill, name, target, revision) {
    const cases = readJson(path.join(root, EXPERIMENTS, skill, "cases.json"));
    const chosen = cases.find((c) => c.case === name) ?? fail(`No case ${name}; there are ${cases.map((c) => c.case).join(", ")}`);
    const source = skillDir(root, loadPlugins(root), skill);
    const out = fresh(target);
    const exam = readJson(path.join(root, EXPERIMENTS, skill, `${name}.json`));
    fs.writeFileSync(path.join(out, "questions.md"), exam.map((q) => `${q.id}. ${q.question}`).join("\n") + "\n");
    fs.writeFileSync(path.join(out, "key.json"), JSON.stringify(exam, null, 1));
    // The side of the changed skill must not be told by its letter.
    const changedFirst = parseInt(stateOf(source).at(-1), 16) % 2 === 0;
    const sides = {};
    for (const [n, side] of ["a", "b"].entries()) {
      const dir = path.join(out, side);
      fs.mkdirSync(dir);
      const repo = path.join(dir, "repo");
      if (n === 0) execFileSync("git", ["clone", "-q", chosen.repository, repo], { stdio: "inherit" });
      else fs.cpSync(path.join(out, "a", "repo"), repo, { recursive: true, verbatimSymlinks: true });
      if (n === 0) forgetTheRest(repo, chosen.commit);
      const changed = (n === 0) === changedFirst;
      sides[side] = changed ? stateOf(source) : (revision ?? "without");
      if (changed) fs.cpSync(source, path.join(dir, "skill"), { recursive: true });
      else if (revision) {
        const rel = path.relative(root, source);
        const tar = git(root, "archive", revision, rel);
        fs.mkdirSync(path.join(dir, "skill"));
        execFileSync("tar", ["-x", "-C", path.join(dir, "skill"), `--strip-components=${rel.split(path.sep).length}`], { input: tar });
      }
    }
    fs.writeFileSync(path.join(out, "sides.json"), JSON.stringify(sides, null, 1));
    const skills = Object.fromEntries(Object.entries(sides).map(([side, what]) => [side, what !== "without"]));
    console.log(JSON.stringify({ case: name, dir: out, tool: fileURLToPath(import.meta.url), task: chosen.task, skills }));
  },

  rules(repository, target) {
    const out = fresh(target);
    const files = listTree(repository).filter((p) => /(^|\/)(AGENTS|CLAUDE|CONTRIBUTING)\.md$/.test(p) && !/\/(\.git|node_modules)\//.test(p));
    // What the root sends a reader to counts as a rule file as well.
    const seen = new Set(files);
    for (const file of files) {
      const text = fs.readFileSync(path.join(repository, file), "utf8");
      for (const [, link] of text.matchAll(/\]\(([^)#\s]+\.md)(?:#[^)]*)?\)/g)) {
        if (/^[a-z]+:/.test(link)) continue;
        const rel = `./${path.posix.normalize(path.posix.join(path.posix.dirname(file), link))}`;
        if (!rel.startsWith("./..") && fs.existsSync(path.join(repository, rel))) seen.add(rel);
      }
    }
    for (const file of seen) {
      fs.mkdirSync(path.dirname(path.join(out, file)), { recursive: true });
      fs.copyFileSync(path.join(repository, file), path.join(out, file));
    }
    console.log(`${seen.size} files`);
  },
};

const [command, ...args] = process.argv.slice(2);
const needed = { state: 1, prepare: 3, rules: 2 };
if (!commands[command] || args.length < needed[command]) {
  console.error("Usage: node scripts/experiment.mjs state <skill> | prepare <skill> <case> <folder> [<revision>] | rules <repository> <folder>");
  process.exit(2);
}
try {
  commands[command](...args);
} catch (error) {
  if (!(error instanceof SkillsError)) throw error;
  console.error(`Error: ${error.message}`);
  process.exitCode = 1;
}
