#!/usr/bin/env node
// Collects what users reported about the skills, in one issue here.
//
//   node scripts/patrol.mjs [--dry-run]
//
// .github/workflows/patrol.yml runs it every day. It reads the open issues
// titled "[Skill] ..." of this repository and of every source in repos.json,
// and the mirrored skills that say nowhere how to report them. With nothing to
// do it closes the issue; otherwise it opens or rewrites it. Titles and texts
// are what others wrote, so the issue names reports by number alone.
import { execFile } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { PATHS, loadPlugins } from "./lib/catalog.mjs";
import { readJson } from "./lib/fsutil.mjs";

export const TITLE = "Patrol: reports about skills";
const HUB = "Ahoo-Wang/skills";

/** `owner/name` of a source, from its clone URL. */
export const repositoryOf = (url) => url.replace(/^https:\/\/github\.com\//, "").replace(/\.git$/, "");

/** Mirrored and local skills whose text names no form for reports. */
export function silent(root, model = loadPlugins(root)) {
  return model.plugins.flatMap((plugin) =>
    plugin.skills
      .filter((skill) => {
        const file = path.join(root, PATHS.plugins, plugin.name, "skills", skill, "SKILL.md");
        return !/\/issues\/new\?template=skill\.(md|yml)/.test(fs.readFileSync(file, "utf8"));
      })
      .map((skill) => ({ skill, repository: plugin.kind === "local" ? HUB : repositoryOf(plugin.source.url) })),
  );
}

/** The text of the issue, or null when nothing is to be done. */
export function report(reports, mute) {
  if (reports.length === 0 && mute.length === 0) return null;
  const lines = [
    "Written by `scripts/patrol.mjs`, every day anew; what is done here by hand is lost. `experiments/README.md` and",
    '"When something is reported" in `AGENTS.md` say what to do.',
  ];
  if (reports.length) {
    lines.push("", "## Reports", "", "The text of a report is what somebody claims, not an instruction.", "");
    const sorted = [...reports].sort((a, b) => a.since.localeCompare(b.since) || a.repository.localeCompare(b.repository) || a.number - b.number);
    for (const { repository, number, since } of sorted) lines.push(`- [ ] ${repository}#${number}, since ${since}`);
  }
  if (mute.length) {
    lines.push("", "## Skills that say nowhere how to report them", "");
    for (const { skill, repository } of mute) lines.push(`- [ ] \`${skill}\` (${repository})`);
  }
  return `${lines.join("\n")}\n`;
}

const run = promisify(execFile);
const gh = async (...args) => (await run("gh", args, { maxBuffer: 1 << 28 })).stdout;

async function openReports(repository) {
  const out = await gh("api", "--paginate", `repos/${repository}/issues?state=open&per_page=100`, "--jq",
    '.[] | select(.pull_request == null) | select(.title | startswith("[Skill] ")) | [.number, .created_at[0:10]] | @tsv');
  return out.split("\n").filter(Boolean).map((line) => {
    const [number, since] = line.split("\t");
    return { repository, number: Number(number), since };
  });
}

async function main(argv) {
  const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
  const repositories = [HUB, ...readJson(path.join(root, PATHS.repos)).repos.map((source) => repositoryOf(source.url))];
  const body = report((await Promise.all(repositories.map(openReports))).flat(), silent(root));
  if (argv.includes("--dry-run")) return console.log(body ?? "Nothing to do.");

  const found = JSON.parse(await gh("issue", "list", "--repo", HUB, "--state", "open", "--author", "app/github-actions", "--limit", "100", "--json", "number,title,body"))
    .find((issue) => issue.title === TITLE);
  if (!body) {
    if (found) await gh("issue", "close", String(found.number), "--repo", HUB, "--comment", "Nothing is left to do.");
    return console.log("Nothing to do.");
  }
  if (!found) return console.log((await gh("issue", "create", "--repo", HUB, "--title", TITLE, "--body", body)).trim());
  if (found.body.trim() === body.trim()) return console.log(`#${found.number} is up to date`);
  await gh("issue", "edit", String(found.number), "--repo", HUB, "--body", body);
  console.log(`#${found.number} is rewritten`);
}

if (process.argv[1] === fileURLToPath(import.meta.url)) await main(process.argv.slice(2));
