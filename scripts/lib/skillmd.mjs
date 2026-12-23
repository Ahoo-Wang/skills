// Reads the YAML frontmatter of a SKILL.md, which is where Claude Code and
// Codex find the name and the description of a skill.
import fs from "node:fs";
import { YamlError, parseYaml } from "./yaml.mjs";

/**
 * The fields of the frontmatter in `text`, or null when it has none. `errors`
 * says why a tool would drop them, `notes` what the tools have to repair.
 */
export function inspectFrontmatter(text) {
  const match = /^---\r?\n([\s\S]*?)\r?\n---(\r?\n|$)/.exec(text);
  if (!match) return null;
  try {
    return { ...parseYaml(match[1], 2), errors: [] };
  } catch (error) {
    if (!(error instanceof YamlError)) throw error;
    return { fields: {}, notes: [], errors: [error.message] };
  }
}

/** Only the fields: { field: value }, or null when absent. */
export const parseFrontmatter = (text) => inspectFrontmatter(text)?.fields ?? null;

export const readFrontmatter = (file) => parseFrontmatter(fs.readFileSync(file, "utf8"));

/** One line for a catalog: the first sentence, cut at a word near `max`. */
export function summarize(text, max = 220) {
  const flat = String(text ?? "").replace(/\s+/g, " ").trim();
  let sentence = flat;
  for (const end of flat.matchAll(/[.!?](?=\s+[A-Z`"'(@])/g)) {
    const before = flat.slice(0, end.index);
    const open = (before.match(/[([]/g) ?? []).length - (before.match(/[)\]]/g) ?? []).length;
    if (open > 0 || /\b(incl|e\.g|i\.e|etc|vs|cf|approx)$/i.test(before)) continue;
    sentence = flat.slice(0, end.index + 1);
    break;
  }
  if (sentence.length <= max) return sentence;
  let cut = sentence.slice(0, max);
  cut = cut.slice(0, Math.max(cut.lastIndexOf(" "), max - 20));
  // Never end inside a `code` span.
  if ((cut.match(/`/g) ?? []).length % 2) cut = cut.slice(0, cut.lastIndexOf("`"));
  return `${cut.replace(/[\s,;:–—-]+$/, "")}…`;
}
