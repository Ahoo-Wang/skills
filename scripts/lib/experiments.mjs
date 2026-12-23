// The results by which a skill kept here may change what it teaches
// (experiments/README.md): their shape, the line they have to reach, and the
// state of the skill they speak about. At the end, what of a changed text a
// session may merge itself.
import fs from "node:fs";
import path from "node:path";
import { isDeepStrictEqual } from "node:util";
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

/** The nth entry is measured with the cases there were: from a day on, or from an entry on. */
const casesOf = (cases, n, date) => cases.filter((c) => (c.from ? c.from <= n : c.since <= date) && !(c.until <= date));

/** Whether what the workflow returned has all marks of both graders, and the findings. */
export const isWhole = (returned) =>
  Array.isArray(returned?.findings) &&
  returned.marks?.length === 2 &&
  returned.marks.every((rows) => Array.isArray(rows) && rows.length === returned.questions && new Set(rows.map((r) => r.id)).size === rows.length);

/** The numbers of side `a` or `b` in what the workflow returned. */
export const countOf = ({ marks, findings, result }, side) => ({
  full: marks[0].filter(({ id }) => marks.every((rows) => rows.find((r) => r.id === id)?.[side] === 2)).length,
  serious: findings.filter((f) => f.copy === side && f.severity !== "low").length,
  bytes: result?.[side]?.bytes,
});

/** Why a row is not what its run returned; null when it is. */
function unlike(row, entry, run) {
  if (!run) return `${row.case}: there is no ${row.run}`;
  if (!isWhole(run.returned)) return `${row.case}: ${row.run} holds no whole result`;
  if (run.returned.case !== row.case || run.returned.questions !== row.questions) return `${row.case}: ${row.run} is about ${run.returned.questions} questions on ${run.returned.case}`;
  // `record` writes the day in UTC, which may have begun already.
  if (!(Date.parse(run.date) - Date.parse(entry.date) <= 86_400_000)) return `${row.case}: ${row.run} is of ${run.date}, after the day of the entry`;
  if (run.skill !== entry.skill || run.against !== entry.against) return `${row.case}: ${row.run} compares ${run.skill} with ${run.against}`;
  for (const side of ["skill", "against"]) {
    for (const [key, n] of Object.entries(countOf(run.returned, run.sides?.[side]))) {
      if (row[side][key] !== n) return `${row.case}: \`${side}.${key}\` is ${n} in ${row.run}, not ${row[side][key]}`;
    }
  }
  return null;
}

/** Whether the marks of a comparison are whole: every case, all questions, both sides, as its runs returned them. */
function incomplete(entry, exams, runOf) {
  const { cases } = entry;
  const names = Object.keys(exams).sort();
  if (names.length === 0) return "has no case on its day";
  const pairs = (cases?.length ?? 0) / names.length;
  if (pairs !== 1 && pairs !== 2) return `needs every case (${names.join(", ")}) once, or every case twice`;
  for (const name of names) if (cases.filter((c) => c.case === name).length !== pairs) return `needs every case (${names.join(", ")}) once, or every case twice`;
  const runs = cases.map((c) => c.run).filter(Boolean);
  if (new Set(runs).size !== runs.length) return "names one run twice";
  for (const c of cases) {
    // No numbers, because the way a side works left nothing to look at.
    if (c.lost) {
      if (entry.takenBack) continue;
      return `${c.case} was lost, so the change does not stand`;
    }
    if (c.questions !== exams[c.case]) return `${c.case} has ${exams[c.case]} questions, not ${c.questions}`;
    for (const side of ["skill", "against"]) {
      if (!natural(c[side]?.full) || c[side].full > c.questions) return `${c.case}: \`${side}.full\` is no number of its questions`;
      if (!natural(c[side].serious)) return `${c.case}: \`${side}.serious\` is no number`;
    }
    const reason = c.run && unlike(c, entry, runOf(c.run));
    if (reason) return reason;
  }
  return null;
}

/** The entries that led to the last text: a return to an earlier one leaves out what came between. */
function wayTo(entries) {
  let way = [];
  for (const entry of entries.filter((e) => !e.takenBack)) {
    const back = way.findIndex((e) => e.skill === entry.skill);
    way = back < 0 ? [...way, entry] : way.slice(0, back + 1);
  }
  return way;
}

/**
 * Why an entry does not carry its change; null when it does. `before` is the
 * entry that stood before it, `exams` the number of questions of each case, and
 * `runOf` gives what is kept of a run.
 */
export function shortfall(entry, { exams, before, earlier = [], runOf = () => null }) {
  if (!isDate(entry.date)) return "has no date";
  if (!entry.why?.trim()) return "does not say why";
  if (Object.hasOwn(entry, "notMeasured") && !entry.notMeasured?.trim?.()) return "does not say what was not measured (`notMeasured`)";
  if (!["first", "fact", "method", "owner"].includes(entry.change)) return 'has none of the changes "first", "fact", "method", "owner"';
  if ((entry.change === "first") !== !before) return 'the change "first" is that of the first entry, and only of it';
  if (entry.change !== "owner" && !entry.takenBack && earlier.some((e) => e.takenBack && e.skill === entry.skill)) {
    return "was taken back before; the same text is not tried again";
  }
  if (entry.change !== "method") return isLink(entry.shown) ? null : "needs the link that shows it (`shown`)";
  if (entry.skill === entry.against) return "compares a text with itself";
  if (entry.against !== before.skill) return `is compared with ${entry.against ?? "nothing"}, not with what stood before it (${before.skill})`;
  const reason = incomplete(entry, exams, runOf);
  if (reason) return reason;
  if (entry.takenBack) return null;
  if (entry.notMeasured && !isLink(entry.shown)) return "holds something that was not measured, and needs the link to where the owner took it (`shown`)";
  if (sum(entry.cases, "skill", "full") < sum(entry.cases, "against", "full") - 1) return "answers fewer questions in full than what it is compared with";
  // One question at a time would lead down as well.
  const all = wayTo([...earlier, entry]).flatMap((e) => (e.change === "method" ? e.cases : []));
  if (sum(all, "skill", "full") < sum(all, "against", "full") - DRIFT) return `with the changes before it, answers more than ${DRIFT} questions fewer`;
  if (sum(entry.cases, "skill", "serious") > sum(entry.cases, "against", "serious")) return "leaves more serious findings than what it is compared with";
  return null;
}

/**
 * Why the nth entry may not be added now; null when it may. `previous` is the
 * entry above it, `cases` are those from before this change: whoever has seen a
 * result cannot end the case that gave it. Entries that are there already are
 * not asked, or they would fail as time goes by.
 */
export function unaddable(entry, { n, previous, cases }) {
  if (!isDate(entry.date)) return "has no date";
  // Where the day begins earlier, it is tomorrow already.
  if (entry.date > new Date(Date.now() + 86_400_000).toJSON().slice(0, 10)) return `is dated ${entry.date}, which is still to come`;
  if (entry.date < previous?.date) return `is dated ${entry.date}, before the entry above it (${previous.date})`;
  if (entry.change !== "method") return null;
  const rows = entry.cases ?? [];
  const missing = casesOf(cases, n, entry.date).filter((c) => !rows.some((r) => r.case === c.case));
  if (missing.length) return `needs ${missing.map((c) => c.case).join(", ")} too: a case that this change ends is still measured`;
  if (rows.some((r) => !r.run && !r.lost)) return "needs the `run` of every case (`experiment.mjs record` writes it)";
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
      const file = path.join(dir, "cases.json");
      const cases = (fs.existsSync(file) ? readJson(file) : []).map((c) => ({ ...c, questions: readJson(path.join(dir, `${c.case}.json`)).length }));
      const examsOf = (n, date) => Object.fromEntries(casesOf(cases, n, date).map((c) => [c.case, c.questions]));
      const runOf = (name) => (/^runs\/[\w.-]+\.json$/.test(name) && fs.existsSync(path.join(dir, name)) ? readJson(path.join(dir, name)) : null);
      const entries = readJson(path.join(root, rel));
      let before;
      entries.forEach((entry, n) => {
        const reason = shortfall(entry, { exams: examsOf(n + 1, entry.date), before, earlier: entries.slice(0, n), runOf });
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
  was.every((c) =>
    now.some((n) => {
      const { until, ...kept } = n;
      return isDeepStrictEqual(c.until ? n : kept, c);
    }),
  );

/** Where the makers of the agent tools document them. */
const DOCS = ["code.claude.com", "docs.claude.com", "platform.claude.com", "developers.openai.com", "antigravity.google", "agentskills.io"];

/** Whether a link shows code that nobody can change any more, or a page of a tool maker's documentation. */
export function isSource(link) {
  if (/^https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/(blob\/[0-9a-f]{40}\/|commit\/[0-9a-f]{40}([/?#]|$))\S*$/.test(link ?? "")) return true;
  const url = isLink(link) && URL.canParse(link) && new URL(link);
  return Boolean(url) && DOCS.includes(url.host) && url.pathname !== "/";
}

/**
 * Whether inline code may be a command, a script or a package: it holds a blank
 * or a sign of these, ends like a script, or is one word like `make`. So
 * `AGENTS.md` and `maxDepth` are names. What a machine cannot tell apart, the
 * owner looks at.
 */
const isCommand = (code) => /[\s:@$=|&;<>]|^[-~/]|^\.\.?\/|\.(sh|py|rb|[cm]?[jt]s|kts|ps1|bat|cmd)$|^[a-z][a-z0-9-]*$/.test(code);

/** What of a Markdown text is more than prose, by kind. */
function fixedParts(text) {
  const blocks = [];
  const prose = [];
  let fence = null;
  let indented = false;
  let last = "";
  for (const line of text.split(/\r?\n/)) {
    const [, mark, rest] = /^[\s>]*(?:(?:[-*+]|\d+[.)])\s+)*(`{3,}|~{3,})(.*)$/.exec(line) ?? [];
    indented = !fence && /^( {4}|\t)/.test(line) && (indented || !last.trim());
    if (fence) {
      blocks.push(line);
      if (mark?.startsWith(fence) && !rest.trim()) fence = null;
    } else if (mark && !(mark[0] === "`" && rest.includes("`"))) {
      blocks.push(line);
      fence = mark;
    } else (indented ? blocks : prose).push(line);
    last = line;
  }
  const all = (from, pattern, group) => [...from.matchAll(pattern)].map((m) => m[group].replace(/\s+/g, " "));
  return {
    "the frontmatter": /^---\r?\n[\s\S]*?\n---(?=\r?\n|$)/.exec(text)?.[0],
    "a code block": blocks,
    "a command in inline code": all(prose.join("\n"), /(?<!`)(`+)(?!`)((?:(?!\n\s*\n)[\s\S])+?)(?<!`)\1(?!`)/g, 2).filter((code) => isCommand(code.trim())),
    "a link": [
      ...all(text, /[a-z][a-z0-9+.-]*:\/\/[^\s<>"`]+/gi, 0).map((url) => url.replace(/[.,;:!?)\]*_]+$/, "")),
      ...all(text, /\]\(\s*<?([^)\s>]+)/g, 1),
      ...all(text, /^ {0,3}\[[^\]]+\]:\s*<?([^\s>]+)/gm, 1),
    ],
  };
}

/** The kinds of things, beside prose, that are not the same in two states of a Markdown text. */
export function changedParts(was, now) {
  const before = fixedParts(was);
  return Object.entries(fixedParts(now)).filter(([kind, parts]) => !isDeepStrictEqual(parts, before[kind])).map(([kind]) => kind);
}
