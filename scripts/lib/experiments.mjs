// The results by which a skill kept here may change what it teaches
// (experiments/README.md): their shape, the line they have to reach, and the
// state of the skill they speak about.
import fs from "node:fs";
import path from "node:path";
import { PATHS } from "./catalog.mjs";
import { SkillsError, readJson, treeHash } from "./fsutil.mjs";

export const EXPERIMENTS = "experiments";

/** Folder of a skill of a local plugin. */
export function skillDir(root, model, skill) {
  const plugin = model.plugins.find((p) => p.kind === "local" && p.skills.includes(skill));
  if (!plugin) throw new SkillsError(`${skill} is not a skill of a plugin kept here`);
  return path.join(root, PATHS.plugins, plugin.name, "skills", skill);
}

/** What a result speaks about: every file of the skill. */
export const stateOf = (dir) => treeHash(dir).slice(0, 12);

const sum = (cases, side, key) => cases.reduce((total, c) => total + c[side][key], 0);
const natural = (n) => Number.isInteger(n) && n >= 0;

/**
 * Why a result does not carry the change, as sentences; empty when it does.
 * The line was set before the first run: over all cases, no more serious
 * findings than what it is compared with, and at most one question fewer
 * answered in full, which is how far two gradings of the same text lay apart.
 */
export function shortfalls(result) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(result.date ?? "")) return ["no date"];
  if (!result.why?.trim()) return ["does not say why"];
  if (result.change === "fact") return result.shown?.trim() ? [] : ["a fact needs what shows it (`shown`)"];
  if (result.change !== "method") return ['`change` is neither "method" nor "fact"'];
  const { cases } = result;
  if (!Array.isArray(cases) || cases.length === 0) return ["a change of method needs cases"];
  for (const c of cases) {
    for (const side of ["skill", "against"]) {
      if (!natural(c[side]?.full) || c[side].full > c.questions) return [`${c.case}: \`${side}.full\` is no number of questions`];
      if (c[side].serious !== undefined && !natural(c[side].serious)) return [`${c.case}: \`${side}.serious\` is no number`];
    }
    if ((c.skill.serious === undefined) !== (c.against.serious === undefined)) return [`${c.case}: only one side was read through`];
  }
  const out = [];
  if (sum(cases, "skill", "full") < sum(cases, "against", "full") - 1) out.push("answers fewer questions in full than what it was compared with");
  const read = cases.filter((c) => c.skill.serious !== undefined);
  if (sum(read, "skill", "serious") > sum(read, "against", "serious")) out.push("leaves more serious findings than what it was compared with");
  return out;
}

/** Everything that is missing for the skills kept here, as sentences. */
export function missingResults(root, model) {
  const errors = [];
  for (const plugin of model.plugins.filter((p) => p.kind === "local")) {
    for (const skill of plugin.skills) {
      const rel = `${EXPERIMENTS}/${skill}/results.json`;
      if (!fs.existsSync(path.join(root, rel))) {
        errors.push(`${skill}: no ${rel}`);
        continue;
      }
      const results = readJson(path.join(root, rel));
      const state = stateOf(skillDir(root, model, skill));
      if (results.at(-1)?.skill !== state) {
        errors.push(`${skill}: changed (now ${state}), and the last entry of ${rel} speaks about another state; see ${EXPERIMENTS}/README.md`);
      }
      results.forEach((result, n) => {
        for (const reason of shortfalls(result)) errors.push(`${rel}, entry ${n + 1}: ${reason}`);
      });
    }
  }
  return errors;
}
