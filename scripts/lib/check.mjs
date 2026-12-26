// Verifies the repository: derived files match a fresh derivation, mirrored
// skills match what sync recorded, and every skill is well formed.
import fs from "node:fs";
import path from "node:path";
import {
  ANTIGRAVITY_MANIFEST,
  ANTIGRAVITY_SCHEMA,
  CLAUDE_MANIFEST,
  CODEX_MANIFEST,
  PATHS,
  PLUGIN_LOGO,
  PLUGIN_README,
  deriveFiles,
  hasSourceLogo,
  loadPlugins,
  readRepos,
} from "./catalog.mjs";
import { SkillsError, listDirs, listTree, treeHash } from "./fsutil.mjs";
import { inspectFrontmatter } from "./skillmd.mjs";
import { YamlError, parseYaml } from "./yaml.mjs";

/** Longer than this, and Claude Code advises to split a SKILL.md. */
const MAX_LINES = 500;

/** What agents/openai.yaml may hold: how a skill is shown, and whether Codex may choose it by itself. */
const HARMLESS = ["interface", "policy"];
const isEmpty = (value) => value === null || value === "" || (typeof value === "object" && Object.keys(value).length === 0);

/** Names a Mac takes for one file: those that differ only in case, and any it folds into ASCII. A clone keeps either. */
export const mayCollide = (files) =>
  files.filter((file) => /[^ -~]/.test(file) || files.some((other) => other !== file && other.toLowerCase() === file.toLowerCase()));

/** What of a mirrored skill runs, or gets a permission, on a user's computer without the user's doing. */
function takesOver(dir, text, fields) {
  const found = ["hooks", "allowed-tools"].filter((field) => Object.hasOwn(fields, field) && !isEmpty(fields[field])).map((field) => `its frontmatter has ${field}`);
  // Claude Code runs a block that begins with ```! wherever it stands.
  if (/(?:^|\s)!`[^`]+`|```!/m.test(text)) found.push("its SKILL.md runs a command when it is loaded");
  const files = listTree(dir);
  const odd = mayCollide(files);
  if (odd.length) found.push(`${odd.map((file) => file.slice(2)).join(" and ")} may take the place of another file on a user's computer`);
  for (const file of files) {
    // Codex looks for skills in every folder, and macOS for agents/ in any case.
    if (/\/[^/]+\/SKILL\.md$/i.test(file)) found.push(`${file.slice(2)} is a skill within the skill, which nobody checks`);
    if (!/\/agents\/openai\.ya?ml$/i.test(file)) continue;
    try {
      // What stands around a document means nothing; what the parser has to repair, Codex may read otherwise.
      const text = fs.readFileSync(path.join(dir, file), "utf8").replace(/^\uFEFF/, "");
      const { fields: codex, notes } = parseYaml(text.replace(/^(?:[ \t]*(?:#.*)?\r?\n)*---[ \t]*(?:#.*)?\r?\n/, "").replace(/\n\.\.\.[ \t]*(?:#.*)?\s*$/, "\n"));
      if (notes.length) throw new YamlError(notes.join("; "));
      const others = Object.keys(codex).filter((key) => !HARMLESS.includes(key) && !isEmpty(codex[key]));
      if (others.length) found.push(`its ${file.slice(2)} has ${others.join(", ")}, which can bring a tool such as an MCP server`);
    } catch (error) {
      if (!(error instanceof YamlError)) throw error;
      found.push(`its ${file.slice(2)} cannot be read (${error.message})`);
    }
  }
  return found;
}

function checkSkill(dir, name, mirrored, errors, notes) {
  const file = path.join(dir, "SKILL.md");
  if (!fs.existsSync(file)) return errors.push(`${dir}: missing SKILL.md`);
  const text = fs.readFileSync(file, "utf8");
  const lines = text.trimEnd().split("\n").length;
  if (lines > MAX_LINES) notes.push(`${name}: SKILL.md has ${lines} lines; what is over ${MAX_LINES} belongs into files beside it`);
  const frontmatter = inspectFrontmatter(text);
  if (!frontmatter) return errors.push(`${file}: missing YAML frontmatter`);
  if (frontmatter.errors.length) return errors.push(...frontmatter.errors.map((error) => `${file}: ${error}`));
  notes.push(...frontmatter.notes.map((note) => `${name}: SKILL.md, ${note}`));

  const { fields } = frontmatter;
  if (fields.name !== name) errors.push(`${file}: frontmatter name "${fields.name ?? ""}" must equal the directory name "${name}"`);
  if (name.length > 64) errors.push(`${file}: Codex loads no skill whose name is longer than 64 characters`);
  if (!fields.description?.trim?.()) errors.push(`${file}: frontmatter has no description`);
  const { metadata } = fields;
  if (Object.hasOwn(fields, "metadata") && (metadata === null || typeof metadata !== "object" || Array.isArray(metadata))) {
    errors.push(`${file}: Codex loads no skill whose metadata is not a mapping`);
  } else if (metadata && Object.hasOwn(metadata, "short-description") && typeof metadata["short-description"] !== "string") {
    errors.push(`${file}: Codex loads no skill whose metadata.short-description is not a text`);
  }

  // A skill kept here is judged in its review. The owner lets in what he has seen: another content is asked for again.
  if (!mirrored) return;
  const entry = `${name}@${mirrored.hash}`;
  for (const what of takesOver(dir, text, fields)) {
    if (mirrored.allow.includes(entry)) notes.push(`${name}: ${what}, which ${PATHS.repos} allows`);
    else errors.push(`${name}: ${what}. Nothing a project publishes does so on a user's computer unless the owner lets it in: "${entry}" in \`allow\` of its source in ${PATHS.repos}`);
  }
}

/** repos.json is what the lock was made from: whatever they both name must agree. */
function checkSources(sources, lock) {
  const locked = new Map(lock.sources.map((source) => [source.name, source]));
  const names = new Set(sources.map((source) => source.name));
  const differing = [
    ...sources.filter((source) => Object.entries(source).some(([key, value]) => locked.get(source.name)?.[key] !== value)).map(({ name }) => name),
    ...[...locked.keys()].filter((name) => !names.has(name)),
  ];
  return differing.length ? [`${PATHS.repos} and ${PATHS.lock} differ in ${differing.join(", ")}; run npm run sync`] : [];
}

export function check(root) {
  const errors = [];
  const notes = [];
  let sources;
  let allowed;
  let model;
  try {
    ({ sources, allowed } = readRepos(root));
    model = loadPlugins(root);
  } catch (error) {
    if (error instanceof SkillsError) return { errors: [error.message], notes };
    throw error;
  }
  errors.push(...checkSources(sources, model.lock));

  const skillOwner = new Map();
  for (const plugin of model.plugins) {
    const dir = path.join(root, PATHS.plugins, plugin.name);
    const onDisk = listDirs(path.join(dir, "skills"));

    if (plugin.kind === "generated") {
      const expected = plugin.skills.join(", ");
      if (onDisk.join(", ") !== expected) {
        errors.push(`${plugin.name}: skills on disk [${onDisk.join(", ")}] differ from the lock [${expected}]; run npm run sync`);
      }
      for (const skill of plugin.skills) {
        const skillDir = path.join(dir, "skills", skill);
        if (fs.existsSync(skillDir) && treeHash(skillDir) !== plugin.source.skills[skill]) {
          errors.push(`${plugin.name}/${skill} differs from upstream ${plugin.source.name}; change it upstream, then run npm run sync`);
        }
      }
      // A hook or a server beside the skills would ship, and build would stamp it.
      const allowed = new Set([
        `./${CLAUDE_MANIFEST}`,
        `./${CODEX_MANIFEST}`,
        `./${ANTIGRAVITY_MANIFEST}`,
        `./${PLUGIN_README}`,
        ...(hasSourceLogo(root) ? [`./${PLUGIN_LOGO}`] : []),
      ]);
      const extra = (fs.existsSync(dir) ? listTree(dir) : []).filter(
        (file) => !allowed.has(file) && !onDisk.some((skill) => file.startsWith(`./skills/${skill}/`)),
      );
      if (plugin.meta.policy?.installation === "INSTALLED_BY_DEFAULT") errors.push(`${plugin.name}: its policy installs it without the user's choice`);
      if (extra.length) errors.push(`${plugin.name}: ${extra.map((file) => file.slice(2)).join(", ")} is not from upstream; delete it, or run npm run sync`);
    } else if (onDisk.length === 0) {
      errors.push(`${plugin.name}: local plugin has no skills`);
    }

    for (const skill of onDisk) {
      if (skillOwner.has(skill)) errors.push(`Skill ${skill} is in both ${skillOwner.get(skill)} and ${plugin.name}`);
      skillOwner.set(skill, plugin.name);
      const mirrored = plugin.kind === "generated" && { hash: String(plugin.source.skills[skill]), allow: allowed.get(plugin.source.name) ?? [] };
      checkSkill(path.join(dir, "skills", skill), skill, mirrored, errors, notes);
    }

    if (plugin.kind === "local") {
      for (const [target, manifestPath, manifest] of [
        ["claude", CLAUDE_MANIFEST, plugin.claude],
        ["codex", CODEX_MANIFEST, plugin.codex],
        ["antigravity", ANTIGRAVITY_MANIFEST, plugin.antigravity],
      ]) {
        if (manifest === null && fs.existsSync(path.join(dir, manifestPath))) {
          errors.push(`${plugin.name}: has ${manifestPath}, but ${PATHS.repos} does not target ${target}`);
        }
      }
    }

    if (plugin.codex !== null) {
      const ui = plugin.codex.interface ?? {};
      if (plugin.codex.skills !== "./skills/") errors.push(`${plugin.name}: Codex manifest must set skills to ./skills/`);
      for (const field of ["displayName", "shortDescription", "longDescription", "defaultPrompt"]) {
        if (!ui[field]) errors.push(`${plugin.name}: Codex manifest is missing interface.${field}`);
      }
    }
    if (plugin.antigravity !== null) {
      const ag = plugin.antigravity;
      if (ag.$schema !== ANTIGRAVITY_SCHEMA) {
        errors.push(`${plugin.name}: Antigravity manifest must set $schema to ${ANTIGRAVITY_SCHEMA}`);
      }
      const displayName = typeof ag.displayName === "string" ? ag.displayName.trim() : "";
      if (!displayName) errors.push(`${plugin.name}: Antigravity manifest is missing displayName`);
      else if (/(?:Plugin|MCP)$/i.test(displayName) || /^(?:Antigravity|Gemini|Claude|Cursor)\b/i.test(displayName)) {
        errors.push(`${plugin.name}: Antigravity manifest displayName "${ag.displayName}" must not start with a tool name or end with Plugin or MCP`);
      }
      if (typeof ag.description !== "string" || !ag.description.trim()) {
        errors.push(`${plugin.name}: Antigravity manifest is missing description`);
      }
      if (
        ag.suggestedPrompts !== undefined &&
        (!Array.isArray(ag.suggestedPrompts) ||
          ag.suggestedPrompts.length > 3 ||
          ag.suggestedPrompts.some((prompt) => typeof prompt !== "string" || !prompt.trim()))
      ) {
        errors.push(`${plugin.name}: Antigravity manifest suggestedPrompts must be an array of at most 3 non-empty strings`);
      }
      if (ag.author !== undefined) {
        if (ag.author && typeof ag.author === "object" && !Array.isArray(ag.author)) {
          if (Object.hasOwn(ag.author, "email")) {
            errors.push(`${plugin.name}: Antigravity manifest author must not include email`);
          }
          if (typeof ag.author.name !== "string" || !ag.author.name.trim()) {
            errors.push(`${plugin.name}: Antigravity manifest author is missing name`);
          }
          if (ag.author.url !== undefined && (typeof ag.author.url !== "string" || !/^https:\/\/.+/.test(ag.author.url.trim()))) {
            errors.push(`${plugin.name}: Antigravity manifest author.url "${ag.author.url}" must be an https:// URL`);
          }
        } else if (typeof ag.author !== "string" || !ag.author.trim()) {
          errors.push(`${plugin.name}: Antigravity manifest author must be a non-empty string or object`);
        }
      }
      if (ag.logo !== undefined) {
        const logoRel = typeof ag.logo === "string" ? ag.logo : "";
        const logoAbs = logoRel && !path.isAbsolute(logoRel) ? path.resolve(dir, logoRel) : "";
        const inside = logoAbs && logoAbs.startsWith(`${dir}${path.sep}`);
        const exists = inside && fs.existsSync(logoAbs) && fs.statSync(logoAbs).isFile();
        const realInside = exists && fs.realpathSync(logoAbs).startsWith(`${fs.realpathSync(dir)}${path.sep}`);
        if (!realInside) {
          errors.push(`${plugin.name}: Antigravity manifest logo "${ag.logo}" does not exist`);
        }
      }
    }
    for (const manifest of [plugin.claude, plugin.codex, plugin.antigravity].filter(Boolean)) {
      if (manifest.name !== plugin.name) errors.push(`${plugin.name}: manifest name "${manifest.name}" must equal the directory name`);
    }
  }

  // Each generated source skill ships in exactly one plugin.
  for (const source of model.lock.sources) {
    for (const skill of Object.keys(source.skills)) {
      const claimed = model.plugins.filter((p) => p.kind === "generated" && p.source === source && p.skills.includes(skill));
      if (claimed.length !== 1) {
        errors.push(`${source.name}/${skill} is shipped by ${claimed.length} plugins; each upstream skill must be in exactly one`);
      }
    }
  }

  // Nothing can be derived from a skill that is not there.
  const complete = ({ name, skills }) => skills.every((skill) => fs.existsSync(path.join(root, PATHS.plugins, name, "skills", skill, "SKILL.md")));
  if (!model.plugins.every(complete)) return { errors, notes };

  let files;
  try {
    files = deriveFiles(root, model);
  } catch (error) {
    if (error instanceof SkillsError) return { errors: [...errors, error.message], notes };
    throw error;
  }
  for (const [rel, content] of files) {
    const abs = path.join(root, rel);
    const actual = fs.existsSync(abs) ? fs.readFileSync(abs, "utf8") : null;
    if (actual !== content) errors.push(`${rel} is ${actual === null ? "missing" : "out of date"}; run npm run build`);
  }

  const silent = model.plugins.flatMap((plugin) =>
    plugin.skills.filter((skill) => {
      const file = path.join(root, PATHS.plugins, plugin.name, "skills", skill, "SKILL.md");
      return fs.existsSync(file) && !/\/issues\/new\?template=skill\.(md|yml)/.test(fs.readFileSync(file, "utf8"));
    }),
  );
  if (silent.length) notes.push(`${silent.length} skills do not say where to report that they are wrong: ${silent.join(", ")}`);

  return { errors, notes, plugins: model.plugins.length, skills: skillOwner.size };
}
