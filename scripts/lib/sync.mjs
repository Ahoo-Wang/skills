// Mirrors upstream skills into plugins/ and records what was mirrored in
// skills.lock.json. Either every source syncs or nothing on disk changes.
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { INPUTS, PATHS, deriveFiles, nobodyNames, readLock, readRepos, resolveSkills, writeDerivedFiles } from "./catalog.mjs";
import { assertName, compareBytes, copySkill, fail, formatJson, listDirs, listTree, treeHash } from "./fsutil.mjs";
import { readValid } from "./schema.mjs";

const isWorkspace = (name) => name.endsWith("-workspace");

function git(args, options = {}) {
  return execFileSync("git", args, { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], ...options }).trim();
}

/** A link in a skill has to lead to a file of that skill; nothing else is installed with it. */
function refuseLinksOut(dir, label) {
  const root = fs.realpathSync(dir);
  for (const rel of listTree(dir)) {
    const abs = path.join(dir, rel);
    if (!fs.lstatSync(abs).isSymbolicLink()) continue;
    const target = fs.readlinkSync(abs);
    const link = `${label}${rel.slice(1)} is a symbolic link to ${target}`;
    if (path.isAbsolute(target)) fail(`${link}, which is an absolute path; a link must stay within its skill`);
    if (!fs.existsSync(abs)) fail(`${link}, which does not exist`);
    if (!`${fs.realpathSync(abs)}${path.sep}`.startsWith(`${root}${path.sep}`)) fail(`${link}; a link must stay within its skill`);
  }
}

/** Clones one source and reads its plugin metadata and skill directories. */
function fetchSource(source, workDir, log) {
  const { name, url, branch, skills_path: skillsPath, plugins_path: pluginsPath } = source;
  const checkout = path.join(workDir, name);

  log(`Fetching ${name} (${branch})`);
  try {
    git(["clone", "--quiet", "--no-checkout", "--depth", "1", "--branch", branch, url, checkout]);
    // The bytes of the commit, whatever this machine or upstream says of line endings.
    fs.mkdirSync(path.join(checkout, ".git", "info"), { recursive: true });
    fs.writeFileSync(path.join(checkout, ".git", "info", "attributes"), "* -text\n");
    git(["-C", checkout, "checkout", "--quiet", "HEAD"]);
  } catch (error) {
    fail(`${name}: cannot clone ${url} (${branch}): ${(error.stderr || error.message).trim()}`);
  }

  const skillsDir = path.join(checkout, skillsPath);
  const pluginsFile = path.join(checkout, pluginsPath);
  if (!fs.existsSync(skillsDir)) fail(`${name}: ${skillsPath}/ not found`);
  if (!fs.existsSync(pluginsFile)) fail(`${name}: ${pluginsPath} not found`);
  const { plugins } = readValid(pluginsFile, "plugins", `${name}: ${pluginsPath}`);

  // A linked folder would be left out without a word. A link to a file is no more a skill than the file.
  const leadsToFile = (entry) => {
    try {
      return fs.statSync(path.join(skillsDir, entry.name)).isFile();
    } catch {
      return false; // to nothing, or in a circle
    }
  };
  const link = fs.readdirSync(skillsDir, { withFileTypes: true }).find((entry) => entry.isSymbolicLink() && !isWorkspace(entry.name) && !leadsToFile(entry));
  if (link) fail(`${name}: ${skillsPath}/${link.name} is a symbolic link; a skill must be a folder there`);
  const skills = listDirs(skillsDir).filter((skill) => !isWorkspace(skill));
  for (const skill of skills) {
    if (!fs.existsSync(path.join(skillsDir, skill, "SKILL.md"))) fail(`${name}: ${skillsPath}/${skill} has no SKILL.md`);
    refuseLinksOut(path.join(skillsDir, skill), `${name}: ${skillsPath}/${skill}`);
  }

  return {
    name,
    url,
    branch,
    commit: git(["-C", checkout, "rev-parse", "HEAD"]),
    skills_path: skillsPath,
    plugins_path: pluginsPath,
    plugins,
    skillDirs: Object.fromEntries(skills.map((skill) => [assertName(skill, "skill"), path.join(skillsDir, skill)])),
  };
}

const withoutCommits = (lock) => JSON.stringify({ ...lock, sources: lock.sources.map(({ commit, ...rest }) => rest) });

/**
 * Fetches every source in repos.json, builds the whole result in a work folder,
 * and only then replaces the generated plugins, the lock and the derived files
 * on disk. Returns what changed.
 */
export function sync(root, { log = () => {} } = {}) {
  const { sources: declared, local } = readRepos(root);
  const previous = readLock(root);
  // A plugin that is kept here now is no longer anybody's to replace.
  const previouslyGenerated = new Set(previous.sources.flatMap((s) => s.plugins.map((p) => assertName(p.name, "plugin"))).filter((name) => !local.has(name)));
  const pluginsDir = path.join(root, PATHS.plugins);

  const workDir = fs.mkdtempSync(path.join(os.tmpdir(), "skills-sync-"));
  try {
    const errors = [];
    const sources = [];
    for (const source of declared) {
      try {
        sources.push(fetchSource(source, path.join(workDir, "clones"), log));
      } catch (error) {
        errors.push(error.message);
      }
    }

    // Names are install identities: one owner per skill and per plugin.
    const skillOwner = new Map();
    const pluginOwner = new Map();
    const own = (skill, owner) => {
      if (skillOwner.has(skill)) errors.push(`Skill ${skill} is in both ${skillOwner.get(skill)} and ${owner}`);
      else skillOwner.set(skill, owner);
    };
    for (const name of local) {
      for (const skill of listDirs(path.join(pluginsDir, name, "skills"))) own(skill, `${PATHS.plugins}/${name}`);
    }
    for (const source of sources) {
      for (const skill of Object.keys(source.skillDirs)) own(skill, source.name);
      for (const { name } of source.plugins) {
        if (pluginOwner.has(name)) errors.push(`Plugin ${name} is declared by both ${pluginOwner.get(name)} and ${source.name}`);
        else if (local.has(name)) errors.push(`Plugin ${name} from ${source.name} clashes with the local plugin ${PATHS.plugins}/${name}`);
        else pluginOwner.set(name, source.name);
      }
    }
    // A name that a source declares now is replaced even when the lock does not
    // know it: after a merge the lock may be that of either side.
    if (!errors.length) {
      const unknown = listDirs(pluginsDir).filter((name) => ![previouslyGenerated, pluginOwner, local].some((known) => known.has(name)));
      if (unknown.length) errors.push(nobodyNames(unknown));
    }
    if (errors.length) fail(`Sync failed; nothing was changed:\n- ${errors.join("\n- ")}`);

    // Stage every plugin's skills, then hash what will actually ship.
    const result = path.join(workDir, "result");
    const staging = path.join(result, PATHS.plugins);
    for (const source of sources) {
      const available = Object.keys(source.skillDirs).sort(compareBytes);
      const claimed = new Map();
      for (const meta of source.plugins) {
        for (const skill of resolveSkills(meta.skills, available, meta.name)) {
          if (claimed.has(skill)) fail(`${source.name}/${skill} is in both ${claimed.get(skill)} and ${meta.name}`);
          claimed.set(skill, meta.name);
          copySkill(source.skillDirs[skill], path.join(staging, meta.name, "skills", skill));
        }
      }
      const unclaimed = available.filter((skill) => !claimed.has(skill));
      if (unclaimed.length) fail(`${source.name}: skills not in any plugin: ${unclaimed.join(", ")}`);
      source.skills = Object.fromEntries(
        [...claimed].sort(([a], [b]) => compareBytes(a, b)).map(([skill, plugin]) => [
          skill,
          treeHash(path.join(staging, plugin, "skills", skill)),
        ]),
      );
    }
    const lock = {
      sources: sources
        .map(({ skillDirs, ...source }) => source)
        .sort((a, b) => compareBytes(a.name, b.name)),
    };

    // Derive in the work folder, so that what cannot be derived fails here.
    for (const rel of [...INPUTS, ...[...local].map((name) => path.join(PATHS.plugins, name))]) {
      const from = path.join(root, rel);
      if (fs.existsSync(from)) fs.cpSync(from, path.join(result, rel), { recursive: true, verbatimSymlinks: true });
    }
    fs.writeFileSync(path.join(result, PATHS.lock), formatJson(lock));
    const files = deriveFiles(result);
    const current = (rel) => (fs.existsSync(path.join(root, rel)) ? fs.readFileSync(path.join(root, rel), "utf8") : null);
    const changed = [...files].filter(([rel, content]) => current(rel) !== content).map(([rel]) => rel);

    // Swap: drop every previously generated plugin, move the staged ones in.
    for (const name of new Set([...previouslyGenerated, ...pluginOwner.keys()])) {
      fs.rmSync(path.join(pluginsDir, name), { recursive: true, force: true });
    }
    for (const name of pluginOwner.keys()) {
      fs.cpSync(path.join(staging, name), path.join(pluginsDir, name), { recursive: true, verbatimSymlinks: true });
    }

    // Upstream commits are provenance, not content: when only they moved,
    // keep the previous lock so nothing is committed and no update ships.
    const lockChanged = withoutCommits(lock) !== withoutCommits(previous);
    if (lockChanged) fs.writeFileSync(path.join(root, PATHS.lock), formatJson(lock));
    writeDerivedFiles(root, files);
    return { lockChanged, sources: lock.sources.length, changed };
  } finally {
    fs.rmSync(workDir, { recursive: true, force: true });
  }
}
