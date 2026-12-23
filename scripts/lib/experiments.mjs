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

/**
 * What all standing changes of method together may lose: questions, in all cases
 * and in those with rules alone, and how many serious findings a take they may add.
 */
const DRIFT = { questions: 2, serious: 1.5 };

/**
 * The line since 2026-12-23: how much worse a changed skill may be than the
 * present one, by the means of their takes. A take is one time that somebody did
 * the task of every case. The cases without rules vary by themselves, the others
 * hardly do, so each kind has a line of its own (experiments/README.md).
 */
const LINE = { rules: -1, bare: -1.5, serious: 0.75 };
const TAKES = { skill: 2, against: 4 };

/** Folder of a skill of a local plugin. */
export function skillDir(root, model, skill) {
  const plugin = model.plugins.find((p) => p.kind === "local" && p.skills.includes(skill));
  if (!plugin) throw new SkillsError(`${skill} is not a skill of a plugin kept here`);
  return path.join(root, PATHS.plugins, plugin.name, "skills", skill);
}

/** What a result speaks about: every file of the skill. */
export const stateOf = (dir) => treeHash(dir).slice(0, 12);

const round = (n) => Math.round(n * 1000) / 1000;
const natural = (n) => Number.isInteger(n) && n >= 0;
const isDate = (s) => /^\d{4}-\d{2}-\d{2}$/.test(s ?? "") && new Date(`${s}T00:00:00Z`).toJSON()?.startsWith(s);
const isLink = (s) => /^https:\/\/\S+$/.test(s ?? "");

/** The nth entry is measured with the cases there were: from a day on, or from an entry on. */
export const casesOf = (cases, n, date) => cases.filter((c) => (c.from ? c.from <= n : c.since <= date) && !(c.until <= date));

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

/** The states that teach what `skill` does: those from which only facts were corrected since. */
export function sameText(entries, skill) {
  const way = wayTo(entries);
  const states = [skill];
  for (let n = way.findLastIndex((e) => e.skill === skill); n > 0 && way[n].change === "fact"; n--) states.push(way[n - 1].skill);
  return new Set(states);
}

/** What a side of a run made, and on which model: kept in a file, or known by the run alone. */
const takeOf = (run, name, side) => run.takes?.[side] ?? { file: `${name} ${side}`, model: run.model };

const byAge = ([a, x], [b, y]) => (x.date === y.date ? a.localeCompare(b, "en", { numeric: true }) : x.date < y.date ? -1 : 1);

/** The runs up to the last of those named: what was measured later says nothing about them. */
export function until(runs, names) {
  const all = Object.entries(runs).sort(byAge);
  return Object.fromEntries(all.slice(0, all.findLastIndex(([name]) => names.includes(name)) + 1));
}

/**
 * The takes of a text on a case, each as it was read last, with how often it was
 * read, and the model on which it was made. `runs` are those to look at, by name.
 */
export function takesOf(runs, states, name) {
  const takes = new Map();
  for (const [run, kept] of Object.entries(runs).sort(byAge)) {
    if (kept.returned?.case !== name || !isWhole(kept.returned)) continue;
    for (const role of ["skill", "against"]) {
      if (!states.has(kept[role])) continue;
      const side = kept.sides[role];
      const { file, model } = takeOf(kept, run, side);
      takes.set(file, { file, model, run, side, reads: (takes.get(file)?.reads ?? 0) + 1, ...countOf(kept.returned, side) });
    }
  }
  return [...takes.values()];
}

/** Why a row is not what its run returned; null when it is. */
function unlike(row, entry, run, same) {
  if (!run) return `${row.case}: there is no ${row.run}`;
  if (!isWhole(run.returned)) return `${row.case}: ${row.run} holds no whole result`;
  if (run.returned.case !== row.case || run.returned.questions !== row.questions) return `${row.case}: ${row.run} is about ${run.returned.questions} questions on ${run.returned.case}`;
  // `record` writes the day in UTC, which may have begun already.
  if (!(Date.parse(run.date) - Date.parse(entry.date) <= 86_400_000)) return `${row.case}: ${row.run} is of ${run.date}, after the day of the entry`;
  if (run.skill !== entry.skill || !same.has(run.against)) return `${row.case}: ${row.run} compares ${run.skill} with ${run.against}`;
  for (const side of ["skill", "against"]) {
    for (const [key, n] of Object.entries(countOf(run.returned, run.sides?.[side]))) {
      if (row[side][key] !== n) return `${row.case}: \`${side}.${key}\` is ${n} in ${row.run}, not ${row[side][key]}`;
    }
  }
  return null;
}

/** Why the takes of the present text beside those of the rows are not in order; null when they are. */
function unkept({ cases, kept, date }, names, same, runOf) {
  if (!Array.isArray(kept)) return "`kept` is no list";
  const models = new Set(cases.flatMap(({ run: name }) => [runOf(name)?.model, takeOf(runOf(name) ?? {}, name, runOf(name)?.sides?.skill).model]));
  for (const name of names) {
    const own = kept.filter((k) => k.case === name);
    const seen = new Set();
    for (const { run: file, side } of [...cases.filter((c) => c.case === name).map((c) => ({ run: c.run, side: runOf(c.run)?.sides?.against })), ...own]) {
      const run = runOf(file);
      if (!run) return `${name}: there is no ${file}`;
      const take = takeOf(run, file, side);
      seen.add(take.file);
      models.add(run.model).add(take.model);
    }
    if (seen.size !== own.length + TAKES.skill) return `${name}: a take of the present text counts twice`;
    if (seen.size < TAKES.against) return `${name} has ${seen.size} takes of the present text; it needs ${TAKES.against}`;
    for (const k of own) {
      const run = runOf(k.run);
      const role = Object.keys(run.sides ?? {}).find((r) => run.sides[r] === k.side && same.has(run[r]));
      if (!role || run.returned?.case !== name || !isWhole(run.returned)) return `${name}: side ${k.side} of ${k.run} is no take of the present text on it`;
      if (!(Date.parse(run.date) - Date.parse(date) <= 86_400_000)) return `${name}: ${k.run} is of ${run.date}, after the day of the entry`;
      for (const [key, n] of Object.entries(countOf(run.returned, k.side))) if (k[key] !== n) return `${name}: \`${key}\` is ${n} on side ${k.side} of ${k.run}, not ${k[key]}`;
    }
  }
  if (kept.some((k) => !names.includes(k.case))) return `keeps takes of another case than ${names.join(", ")}`;
  if (models.size > 1) return `compares takes of different models (${[...models].join(", ")})`;
  return null;
}

/** Whether the marks of a comparison are whole: every case, all questions, both sides, as its runs returned them. */
function incomplete(entry, exams, runOf, same) {
  const { cases } = entry;
  const names = Object.keys(exams).sort();
  if (names.length === 0) return "has no case on its day";
  // By the line of today a change needs two takes, and one is enough to take it back.
  const wanted = Object.hasOwn(entry, "kept") ? TAKES.skill : 1;
  const often = wanted === 1 ? "once" : "twice";
  for (const name of names) if (cases?.filter((c) => c.case === name).length !== wanted) return `needs every case (${names.join(", ")}) ${often}`;
  if (cases.length !== names.length * wanted) return `needs every case (${names.join(", ")}) ${often}`;
  const runs = cases.map((c) => c.run).filter(Boolean);
  if (new Set(runs).size !== runs.length) return "names one run twice";
  const ids = runs.map((name) => runOf(name)?.returned?.id).filter(Boolean);
  if (new Set(ids).size !== ids.length) return "counts one run twice, under two names";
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
    const reason = c.run && unlike(c, entry, runOf(c.run), same);
    if (reason) return reason;
  }
  if (!Object.hasOwn(entry, "kept") || cases.some((c) => c.lost)) return null;
  return unkept(entry, names, same, runOf);
}

/** How much more a take of the changed skill has than one of the present, on the mean, over the cases that `counts` takes. */
function gain({ cases, kept = [] }, key, counts = () => true) {
  const mean = (rows) => {
    const takes = {};
    for (const row of rows.filter((r) => counts(r.case))) (takes[row.case] ??= []).push(row[key]);
    return Object.values(takes).reduce((total, all) => total + all.reduce((a, b) => a + b, 0) / all.length, 0);
  };
  const more = mean(cases.map((c) => ({ case: c.case, ...c.skill }))) - mean([...cases.map((c) => ({ case: c.case, ...c.against })), ...kept]);
  // Thirds do not add up to what they are.
  return Math.round(more * 1e9) / 1e9;
}

/** The gains that the line speaks of; `bare` are the cases without rules. */
export const gains = (entry, bare) => ({
  rules: gain(entry, "full", (name) => !bare.includes(name)),
  bare: gain(entry, "full", (name) => bare.includes(name)),
  serious: gain(entry, "serious"),
});

/** Why the numbers do not reach the line; null when they do. */
function below(entry, bare) {
  const by = gains(entry, bare);
  if (!Object.hasOwn(entry, "kept")) {
    // The line before that of today: one take of each, all cases together.
    if (by.rules + by.bare < -1) return "answers fewer questions in full than what it is compared with";
    return by.serious > 0 ? "leaves more serious findings than what it is compared with" : null;
  }
  if (by.rules < LINE.rules) return `answers fewer questions in full where there are rules: ${round(-by.rules)} a take, and ${-LINE.rules} is the most`;
  if (by.bare < LINE.bare) return `answers fewer questions in full where there are none: ${round(-by.bare)} a take, and ${-LINE.bare} is the most`;
  return by.serious > LINE.serious ? `leaves more serious findings: ${round(by.serious)} a take, and ${LINE.serious} is the most` : null;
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
 * entry that stood before it, `exams` the number of questions of each case, `bare`
 * the cases without rules, and `runOf` gives what is kept of a run.
 */
export function shortfall(entry, { exams, bare = [], before, earlier = [], runOf = () => null }) {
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
  const reason = incomplete(entry, exams, runOf, sameText(earlier, entry.against));
  if (reason) return reason;
  if (entry.takenBack) return null;
  if (entry.notMeasured && !isLink(entry.shown)) return "holds something that was not measured, and needs the link to where the owner took it (`shown`)";
  const missed = below(entry, bare);
  if (missed) return missed;
  // One question at a time would lead down as well, and what is won without rules makes up for none that is lost with them.
  const all = wayTo([...earlier, entry]).filter((e) => e.change === "method").map((e) => gains(e, bare));
  const total = (of) => round(all.reduce((sum, by) => sum + of(by), 0));
  if (total((by) => by.rules + by.bare) < -DRIFT.questions) return `with the changes before it, answers more than ${DRIFT.questions} questions fewer`;
  if (total((by) => by.rules) < -DRIFT.questions) return `with the changes before it, answers more than ${DRIFT.questions} questions fewer where there are rules`;
  if (Object.hasOwn(entry, "kept") && total((by) => by.serious) > DRIFT.serious) return `with the changes before it, leaves more than ${DRIFT.serious} serious findings a take more`;
  return null;
}

/**
 * Why the nth entry may not be added now; null when it may. `previous` is the
 * entry above it, `cases` are those from before this change: whoever has seen a
 * result cannot end the case that gave it. `earlier` are the entries above it and
 * `runs` all runs that are kept, by name. Entries that are there already are not
 * asked, or they would fail as time goes by.
 */
export function unaddable(entry, { n, previous, cases, earlier = [], runs = {} }) {
  if (!isDate(entry.date)) return "has no date";
  // Where the day begins earlier, it is tomorrow already.
  if (entry.date > new Date(Date.now() + 86_400_000).toJSON().slice(0, 10)) return `is dated ${entry.date}, which is still to come`;
  if (entry.date < previous?.date) return `is dated ${entry.date}, before the entry above it (${previous.date})`;
  if (entry.change !== "method") return null;
  const rows = entry.cases ?? [];
  const missing = casesOf(cases, n, entry.date).filter((c) => !rows.some((r) => r.case === c.case));
  if (missing.length) return `needs ${missing.map((c) => c.case).join(", ")} too: a case that this change ends is still measured`;
  if (rows.some((r) => !r.run && !r.lost)) return "needs the `run` of every case (`experiment.mjs record` writes it)";
  // Nobody measures until it suits, and enters the best.
  const other = Object.entries(runs).find(([name, run]) => run.skill === entry.skill && !rows.some((r) => r.run === name) && !earlier.some((e) => e.cases?.some((c) => c.run === name)));
  if (other) return `leaves out ${other[0]}, a take of the same text`;
  const made = rows.map((r) => runs[r.run]).filter(Boolean);
  const models = new Set(made.flatMap((run) => Object.keys(run.sides ?? {}).map((role) => takeOf(run, "", run.sides[role]).model).concat(run.model)));
  if (models.size > 1) return `compares takes of different models (${[...models].join(", ")})`;
  if (!Object.hasOwn(entry, "kept")) return entry.takenBack ? null : "needs `kept`, the other takes of the present text (`experiment.mjs entry` writes the entry)";
  // Nobody picks the takes, or the reading of one, that suits the change.
  const same = sameText(earlier, entry.against);
  for (const name of new Set(rows.map((r) => r.case))) {
    const own = [...rows.filter((r) => r.case === name).map((r) => `${r.run} ${runs[r.run]?.sides?.against}`), ...entry.kept.filter((k) => k.case === name).map((k) => `${k.run} ${k.side}`)];
    const before = until(runs, rows.filter((r) => r.case === name).map((r) => r.run));
    const left = takesOf(before, same, name).find((t) => models.has(t.model) && !own.includes(`${t.run} ${t.side}`));
    if (left) return `leaves out a take of the present text on ${name}, or its last reading: side ${left.side} of ${left.run}`;
  }
  return null;
}

/** What it takes to judge the entries of a skill: a function of all entries and the place of one. */
export function judge(root, skill) {
  const dir = path.join(root, EXPERIMENTS, skill);
  const file = path.join(dir, "cases.json");
  const cases = (fs.existsSync(file) ? readJson(file) : []).map((c) => ({ ...c, questions: readJson(path.join(dir, `${c.case}.json`)).length }));
  const bare = cases.filter((c) => c.bare).map((c) => c.case);
  const examsOf = (n, date) => Object.fromEntries(casesOf(cases, n, date).map((c) => [c.case, c.questions]));
  const runOf = (name) => (/^runs\/[\w.-]+\.json$/.test(name) && fs.existsSync(path.join(dir, name)) ? readJson(path.join(dir, name)) : null);
  const reason = (entries, n) => {
    const [entry, earlier] = [entries[n], entries.slice(0, n)];
    const missed = shortfall(entry, { exams: examsOf(n + 1, entry.date), bare, before: earlier.findLast((e) => !e.takenBack), earlier, runOf });
    if (missed) return missed;
    // The work itself is kept too, or it could not be read again.
    const files = [...(entry.cases ?? []), ...(entry.kept ?? [])].flatMap((row) => Object.values((row.run && runOf(row.run)?.takes) ?? {}).map((take) => take.file));
    const gone = files.find((name) => !fs.existsSync(path.join(dir, name)));
    return gone ? `there is no ${gone}` : null;
  };
  return { cases, bare, reason };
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
      const { reason } = judge(root, skill);
      const entries = readJson(path.join(root, rel));
      entries.forEach((entry, n) => {
        const why = reason(entries, n);
        if (why) errors.push(`${rel}, entry ${n + 1}: ${why}`);
      });
      const state = stateOf(skillDir(root, model, skill));
      if (entries.findLast((e) => !e.takenBack)?.skill !== state) {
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
