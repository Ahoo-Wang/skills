// The results by which a skill kept here may change what it teaches
// (experiments/README.md): their shape, the line they have to reach, and the
// state of the skill they speak about.
import fs from "node:fs";
import path from "node:path";
import { PATHS } from "./catalog.mjs";
import { SkillsError, readJson, treeHash } from "./fsutil.mjs";

export const EXPERIMENTS = "experiments";

/** Questions that all standing changes of method together may lose. */
const DRIFT = 2;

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
const isDate = (s) => /^\d{4}-\d{2}-\d{2}$/.test(s ?? "") && new Date(`${s}T00:00:00Z`).toJSON()?.startsWith(s);
const isLink = (s) => /^https:\/\/\S+$/.test(s ?? "");

/** Whether the marks of a comparison are whole: every case, all questions, both sides. */
function incomplete(cases, exams) {
  const names = Object.keys(exams).sort();
  if (names.length === 0) return "has no case on its day";
  const pairs = (cases?.length ?? 0) / names.length;
  if (pairs !== 1 && pairs !== 2) return `needs every case (${names.join(", ")}) once, or every case twice`;
  for (const name of names) if (cases.filter((c) => c.case === name).length !== pairs) return `needs every case (${names.join(", ")}) once, or every case twice`;
  for (const c of cases) {
    if (c.questions !== exams[c.case]) return `${c.case} has ${exams[c.case]} questions, not ${c.questions}`;
    for (const side of ["skill", "against"]) {
      if (!natural(c[side]?.full) || c[side].full > c.questions) return `${c.case}: \`${side}.full\` is no number of its questions`;
      if (!natural(c[side].serious)) return `${c.case}: \`${side}.serious\` is no number`;
    }
  }
  return null;
}

/**
 * Why an entry does not carry its change; null when it does. `before` is the
 * entry that stood before it, `exams` the number of questions of each case.
 */
export function shortfall(entry, { exams, before, earlier = [] }) {
  if (!isDate(entry.date)) return "has no date";
  if (!entry.why?.trim()) return "does not say why";
  if (!["first", "fact", "method", "owner"].includes(entry.change)) return 'has none of the changes "first", "fact", "method", "owner"';
  if ((entry.change === "first") !== !before) return 'the change "first" is that of the first entry, and only of it';
  if (entry.change !== "owner" && !entry.takenBack && earlier.some((e) => e.takenBack && e.skill === entry.skill)) {
    return "was taken back before; the same text is not tried again";
  }
  if (entry.change !== "method") return isLink(entry.shown) ? null : "needs the link that shows it (`shown`)";
  if (entry.against !== before.skill) return `is compared with ${entry.against ?? "nothing"}, not with what stood before it (${before.skill})`;
  const reason = incomplete(entry.cases, exams);
  if (reason) return reason;
  if (entry.takenBack) return null;
  if (sum(entry.cases, "skill", "full") < sum(entry.cases, "against", "full") - 1) return "answers fewer questions in full than what it is compared with";
  // One question at a time would lead down as well.
  const all = [...earlier.filter((e) => e.change === "method" && !e.takenBack), entry].flatMap((e) => e.cases);
  if (sum(all, "skill", "full") < sum(all, "against", "full") - DRIFT) return `with the changes before it, answers more than ${DRIFT} questions fewer`;
  if (sum(entry.cases, "skill", "serious") > sum(entry.cases, "against", "serious")) return "leaves more serious findings than what it is compared with";
  return null;
}

/** Everything that is missing for the skills kept here, as sentences. */
export function missingResults(root, model) {
  const errors = [];
  for (const plugin of model.plugins.filter((p) => p.kind === "local")) {
    for (const skill of plugin.skills) {
      const dir = path.join(root, EXPERIMENTS, skill);
      const rel = `${EXPERIMENTS}/${skill}/results.json`;
      if (!fs.existsSync(path.join(root, rel))) {
        errors.push(`${skill}: no ${rel}`);
        continue;
      }
      const cases = readJson(path.join(dir, "cases.json")).map((c) => ({ ...c, questions: readJson(path.join(dir, `${c.case}.json`)).length }));
      // An entry is measured with the cases there were: from a day on, or from an entry on.
      const examsOf = (n, date) => Object.fromEntries(cases.filter((c) => (c.from ? c.from <= n : c.since <= date) && !(c.until <= date)).map((c) => [c.case, c.questions]));
      const entries = readJson(path.join(root, rel));
      let before;
      entries.forEach((entry, n) => {
        const reason = shortfall(entry, { exams: examsOf(n + 1, entry.date), before, earlier: entries.slice(0, n) });
        if (reason) errors.push(`${rel}, entry ${n + 1}: ${reason}`);
        if (!entry.takenBack) before = entry;
      });
      const state = stateOf(skillDir(root, model, skill));
      if (before?.skill !== state) {
        errors.push(`${skill} is now ${state}, and no entry of ${rel} stands for that; add one (${EXPERIMENTS}/README.md), and leave the earlier ones as they are`);
      }
    }
  }
  return errors;
}

/** Whether `now` only adds entries to `was`. */
export const onlyAdds = (was, now) => JSON.stringify(now.slice(0, was.length)) === JSON.stringify(was);

/** Whether `now` keeps every case of `was`; one may only be ended. */
export const keepsCases = (was, now) =>
  was.every((c) => {
    const { until, ...kept } = now.find((n) => n.case === c.case) ?? {};
    return JSON.stringify(c.until ? { ...kept, until } : kept) === JSON.stringify(c);
  });
