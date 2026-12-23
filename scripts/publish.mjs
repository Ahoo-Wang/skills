#!/usr/bin/env node
// Commits what a sync changed, pushes it, and keeps the site up with it.
//
//   node scripts/publish.mjs
//
// .github/workflows/sync-skills.yml runs it after sync and check, which looked
// at the files. The commit can hold something else: git leaves out what a
// .gitignore names, converts what a .gitattributes names, and merges derived
// files as text in a rebase. So a clean clone of the commit has to pass
// `npm test` before it is pushed.
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

// [skip ci] loses nothing: a push made with GITHUB_TOKEN starts no workflow
// anyway, and the commit has passed the tests here.
const MESSAGE = "chore: sync skills from source repos [skip ci]";

const run = (command, args, options) => execFileSync(command, args, { stdio: "inherit", ...options });
const git = (...args) => run("git", args);

/** Stages every change, in plugins also what a .gitignore names, and says whether there is one. */
function stage() {
  git("add", "-A");
  git("add", "-A", "-f", "plugins");
  return execFileSync("git", ["diff", "--cached", "--name-only"], { encoding: "utf8" }) !== "";
}

/** Fails unless a clean clone of the commit passes the tests, which get no token. */
function verify() {
  const clone = fs.mkdtempSync(path.join(os.tmpdir(), "skills-publish-"));
  try {
    git("clone", "--quiet", ".", clone);
    run("npm", ["test"], { cwd: clone, env: { ...process.env, GH_TOKEN: undefined } });
  } catch (error) {
    console.error("A clean clone of the commit does not pass the tests, so it is not pushed.");
    throw error;
  } finally {
    fs.rmSync(clone, { recursive: true, force: true });
  }
}

function push(branch) {
  try {
    git("push");
  } catch {
    // The branch may have moved during the sync, for example by a merged pull
    // request. Rebase once; a conflict, or a branch that moves again, fails the
    // run, and the next sync regenerates from the new main.
    git("pull", "--rebase", "origin", branch);
    run("npm", ["run", "build"]);
    if (stage()) git("commit", "--quiet", "--amend", "--no-edit");
    verify();
    git("push");
  }
}

const deploy = (branch) => run("gh", ["workflow", "run", "pages.yml", "--ref", branch]);

/**
 * Whether the newest deployment of the site ended without success, or was not of
 * this commit, because the one for it was never started. One that is not
 * finished has no conclusion.
 */
function siteIsBehind(branch) {
  let list;
  try {
    list = execFileSync("gh", ["run", "list", "--workflow", "pages.yml", "--branch", branch, "--limit", "1", "--json", "conclusion,headSha"], { encoding: "utf8" });
  } catch {
    // Nothing is wrong with this sync; the next one looks again.
    console.log("The last deployment cannot be looked up");
    return false;
  }
  const [last] = JSON.parse(list);
  const head = execFileSync("git", ["rev-parse", "HEAD"], { encoding: "utf8" }).trim();
  return Boolean(last?.conclusion) && (last.conclusion !== "success" || last.headSha !== head);
}

const branch = process.env.GITHUB_REF_NAME;
if (!process.env.GITHUB_ACTIONS || !branch) {
  console.error("Only .github/workflows/sync-skills.yml runs this: it commits every change and pushes it.");
  process.exit(2);
}
if (stage()) {
  git("commit", "--quiet", "-m", MESSAGE);
  verify();
  push(branch);
  // The push does not start it, and the pages are made from the synced skills.
  deploy(branch);
} else {
  console.log("No changes");
  // Nobody waits for a deployment, so one that is missing is started here.
  if (siteIsBehind(branch)) deploy(branch);
}
