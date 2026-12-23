#!/usr/bin/env node
// Prepares the runs of an experiment on a skill kept here, and holds its results.
//
//   node scripts/experiment.mjs state <skill>
//   node scripts/experiment.mjs prepare <skill> <case> <new folder> [<git revision to compare with>]
//   node scripts/experiment.mjs view <repository> <new folder>
//   node scripts/experiment.mjs added <git revision>
//
// `prepare` clones the repository of the case at its commit once for each
// side, puts the skill beside it (as it is in this checkout, and as it was at
// the revision, or no skill at all without one), and prints the arguments for
// the workflow .claude/workflows/skill-experiment.js. The answers and which
// side is which go into `<new folder>.key`, away from where the sides work.
// `view` makes what readers get to see. `added` refuses results that were
// changed or removed since the revision.
import { execFileSync } from "node:child_process";
import { randomInt } from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { loadPlugins } from "./lib/catalog.mjs";
import { EXPERIMENTS, keepsCases, onlyAdds, skillDir, stateOf } from "./lib/experiments.mjs";
import { SkillsError, fail, listDirs, listTree, readJson } from "./lib/fsutil.mjs";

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

const commands = {
  state: (skill) => console.log(stateOf(skillDir(root, loadPlugins(root), skill))),

  prepare(skill, name, target, revision) {
    const cases = readJson(path.join(root, EXPERIMENTS, skill, "cases.json"));
    const chosen = cases.find((c) => c.case === name) ?? fail(`No case ${name}; there are ${cases.map((c) => c.case).join(", ")}`);
    const source = skillDir(root, loadPlugins(root), skill);
    const exam = readJson(path.join(root, EXPERIMENTS, skill, `${name}.json`));
    const out = fresh(target);
    const secret = fresh(`${path.resolve(target)}.key`);
    fs.writeFileSync(path.join(secret, "key.json"), JSON.stringify(exam, null, 1));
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
      if (side === changedSide) {
        sides[side] = stateOf(source);
        fs.cpSync(source, path.join(dir, "skill"), { recursive: true });
      } else if (revision) {
        const rel = path.relative(root, source).split(path.sep).join("/");
        const tar = git(root, "archive", revision, rel);
        fs.mkdirSync(path.join(dir, "skill"));
        execFileSync("tar", ["-x", "-C", path.join(dir, "skill"), `--strip-components=${rel.split("/").length}`], { input: tar });
        sides[side] = stateOf(path.join(dir, "skill"));
      } else sides[side] = "without";
    }
    fs.writeFileSync(path.join(secret, "sides.json"), JSON.stringify(sides, null, 1));
    const skills = Object.fromEntries(Object.entries(sides).map(([side, what]) => [side, what !== "without"]));
    const questions = exam.map(({ id, question }) => ({ id, question }));
    console.log(JSON.stringify({ case: name, dir: out, key: path.join(secret, "key.json"), tool: fileURLToPath(import.meta.url), task: chosen.task, skills, questions }));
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
    for (const file of files) {
      const to = path.join(out, "rules", file);
      fs.mkdirSync(path.dirname(to), { recursive: true });
      fs.writeFileSync(to, fs.readFileSync(path.join(repo, file)).subarray(0, READ));
    }
    const changed = String(git(repo, "diff", "--name-only", "before", "HEAD")).split("\n").filter(Boolean).length;
    const bytes = files.filter((f) => /(^|\/)(AGENTS|CLAUDE|CONTRIBUTING)\.md$/.test(f)).reduce((sum, f) => sum + fs.statSync(path.join(repo, f)).size, 0);
    console.log(JSON.stringify({ files: files.length, changed, bytes }));
  },

  added(revision) {
    const at = (rel) => JSON.parse(git(root, "show", `${revision}:${rel}`));
    const now = (rel) => (fs.existsSync(path.join(root, rel)) ? readJson(path.join(root, rel)) : null);
    const results = listDirs(path.join(root, EXPERIMENTS)).map((skill) => now(`${EXPERIMENTS}/${skill}/results.json`) ?? []);
    for (const rel of String(git(root, "ls-tree", "-r", "--name-only", revision, "--", EXPERIMENTS)).split("\n")) {
      if (!rel.endsWith(".json")) continue;
      const was = at(rel);
      const is = now(rel);
      if (rel.endsWith("/results.json")) {
        // A skill that got another name takes its entries along.
        if (!(is ? onlyAdds(was, is) : results.some((all) => onlyAdds(was, all)))) fail(`${rel}: entries are only added, never changed or removed`);
      } else if (is && !(rel.endsWith("/cases.json") ? keepsCases(was, is) : JSON.stringify(was) === JSON.stringify(is))) {
        fail(`${rel}: earlier results were measured with it; end the case with \`until\` and add another`);
      }
    }
    console.log("Results are only added");
  },
};

const [command, ...args] = process.argv.slice(2);
const needed = { state: 1, prepare: 3, view: 2, added: 1 };
if (!Object.hasOwn(needed, command ?? "") || args.length < needed[command]) {
  console.error("Usage: node scripts/experiment.mjs state <skill> | prepare <skill> <case> <folder> [<revision>] | view <repository> <folder> | added <revision>");
  process.exit(2);
}
try {
  commands[command](...args);
} catch (error) {
  if (!(error instanceof SkillsError)) throw error;
  console.error(`Error: ${error.message}`);
  process.exitCode = 1;
}
