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

/** The text that stands after some entries. */
export const standing = (entries) => entries.findLast((e) => !e.takenBack)?.skill;

/** The states whose takes count for `skill`: those from which only facts were corrected and small things added since. */
export function sameText(entries, skill) {
  const way = wayTo(entries);
  const states = [skill];
  for (let n = way.findLastIndex((e) => e.skill === skill); n > 0 && ["fact", "addition"].includes(way[n].change); n--) states.push(way[n - 1].skill);
  return new Set(states);
}

/** What a side of a run made, and on which model: kept in a file, or known by the run alone. */
const takeOf = (run, name, side) => run.takes?.[side] ?? { file: `${name} ${side}`, model: run.model };

/** The first runs hold no more than their day, and are numbered in their names. */
const byAge = ([a, x], [b, y]) => {
  const [first, second] = [x.at ?? x.date, y.at ?? y.date];
  return first === second ? a.localeCompare(b, "en", { numeric: true }) : first < second ? -1 : 1;
};

const ordered = (runs) => Object.entries(runs).sort(byAge);

/**
 * The takes of a text on a case, each as it was read last, with how often it was
 * read, and the model on which it was made. `runs` are those to look at, by name.
 */
export function takesOf(runs, states, name) {
  const takes = new Map();
  for (const [run, kept] of ordered(runs)) {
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

/** The row of an entry for a run. */
export const rowOf = (run, { sides, returned }) => ({ case: returned.case, questions: returned.questions, skill: countOf(returned, sides.skill), against: countOf(returned, sides.against), run });

/** The side of a run on which there was no skill. */
export const WITHOUT = "without";

/** The runs of a changed skill beside any text, in the order in which they were made. */
export const tries = (runs, skill) => ordered(runs).filter(([, run]) => run.skill === skill && ![skill, WITHOUT].includes(run.against) && isWhole(run.returned));

/** Those beside one text, as its states. */
const besides = (runs, skill, same) => tries(runs, skill).filter(([, run]) => same.has(run.against));

/** Why a changed skill is not measured once more on a case; null when it may be. Whoever could go on until it suits would let anything through. */
export function enough(entries, runs, name, skill, model) {
  const own = besides(runs, skill, sameText(entries, standing(entries))).filter(([, run]) => run.returned.case === name && run.model === model);
  return own.length < TAKES.skill ? null : `${skill} was measured ${own.length} times on ${name}, and that is all: ${own.map(([run]) => run).join(", ")}`;
}

/**
 * What was measured of a changed skill beside the text `against`: its first two
 * runs of each of the cases `names`, on the model of the last one, and all takes
 * of that text there were by then. `others` are all its other runs beside a text,
 * whatever keeps them from counting: nobody chooses, and nothing is passed over.
 */
export function measured(entries, runs, skill, against, names) {
  const same = sameText(entries, against);
  const all = besides(runs, skill, same);
  const model = all.at(-1)?.[1].model;
  const cases = names.flatMap((name) => all.filter(([, run]) => run.model === model && run.returned.case === name).slice(0, TAKES.skill)).map(([name, run]) => rowOf(name, run));
  const kept = names.flatMap((name) => {
    const last = cases.findLast((c) => c.case === name)?.run;
    const until = ordered(runs).slice(0, ordered(runs).findIndex(([run]) => run === last) + 1);
    return takesOf(Object.fromEntries(until), same, name)
      .filter((take) => take.model === model)
      .map(({ run, side, full, serious, bytes }) => ({ case: name, run, side, full, serious, bytes }));
  });
  const others = tries(runs, skill)
    .filter(([name]) => !cases.some((c) => c.run === name))
    .map(([name, run]) => ({ ...rowOf(name, run), beside: run.against, model: run.model }));
  // As it stands in the file, where what is not there has no name.
  return JSON.parse(JSON.stringify({ cases, kept, others }));
}

/** The kept take that stands beside a changed skill next, of those with their work; or why there is none, as a text. */
export function nextTake(entries, runs, name, skill) {
  const all = takesOf(runs, sameText(entries, standing(entries)), name);
  const takes = all.filter((take) => take.model === all.at(-1).model);
  if (takes.length < TAKES.against) return `${name} has ${takes.length} takes of the present text${takes.length ? ` on ${takes[0].model}` : ""}, and needs ${TAKES.against}; make two at a time with \`itself\`, before the skill is changed`;
  const beside = Object.values(runs).filter((run) => run.skill === skill).map((run) => takeOf(run, "", run.sides.against).file);
  const next = takes.filter((take) => take.file.startsWith("takes/") && !beside.includes(take.file)).sort((a, b) => a.reads - b.reads)[0];
  return next ?? `${name}: every take that is kept with its work stands beside this text already`;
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

/** Why the takes of the present text are not in order; null when they are. */
function unkept({ cases, kept, date }, names, same, runOf) {
  if (!Array.isArray(kept)) return "`kept` is no list";
  if (kept.some((k) => !names.includes(k.case))) return `keeps takes of another case than ${names.join(", ")}`;
  const models = new Set(cases.flatMap(({ run: name }) => [runOf(name)?.model, takeOf(runOf(name) ?? {}, name, runOf(name)?.sides?.skill).model]));
  for (const name of names) {
    const own = kept.filter((k) => k.case === name);
    const seen = new Set();
    for (const k of own) {
      const run = runOf(k.run);
      if (!run) return `${name}: there is no ${k.run}`;
      const role = Object.keys(run.sides ?? {}).find((r) => run.sides[r] === k.side && same.has(run[r]));
      if (!role || run.returned?.case !== name || !isWhole(run.returned)) return `${name}: side ${k.side} of ${k.run} is no take of the present text on it`;
      if (!(Date.parse(run.date) - Date.parse(date) <= 86_400_000)) return `${name}: ${k.run} is of ${run.date}, after the day of the entry`;
      for (const [key, n] of Object.entries(countOf(run.returned, k.side))) if (k[key] !== n) return `${name}: \`${key}\` is ${n} on side ${k.side} of ${k.run}, not ${k[key]}`;
      const take = takeOf(run, k.run, k.side);
      if (seen.has(take.file)) return `${name}: a take of the present text counts twice`;
      seen.add(take.file);
      models.add(run.model).add(take.model);
    }
    if (seen.size < TAKES.against) return `${name} has ${seen.size} takes of the present text; it needs ${TAKES.against}`;
  }
  return models.size > 1 ? `compares takes of different models (${[...models].join(", ")})` : null;
}

/** Whether the marks of a comparison are whole: every case, all questions, both sides, as its runs returned them. */
function incomplete(entry, exams, runOf, same) {
  const { cases = [] } = entry;
  const names = Object.keys(exams).sort();
  if (names.length === 0) return "has no case on its day";
  // By the line of today a change needs two takes, and to take it back one is enough.
  const by = Object.hasOwn(entry, "kept");
  const rows = names.map((name) => cases.filter((c) => c.case === name).length);
  const total = rows.reduce((a, b) => a + b, 0);
  const wanted = by ? TAKES.skill : 1;
  // A text may be dropped after any run, also one on a case that has ended since; then there is no more to enter than was run.
  const fits = entry.takenBack && !by ? total + (entry.others?.length ?? 0) > 0 && rows.every((n) => n <= TAKES.skill) : rows.every((n) => n === wanted);
  if (!fits || total !== cases.length) return `needs every case (${names.join(", ")}) ${by ? "twice" : "once"}`;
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
  if (!by || cases.some((c) => c.lost)) return null;
  return unkept(entry, names, same, runOf);
}

/** How much more a take of the changed skill has than one of the present, on the mean, over the cases that `counts` takes. */
function gain({ cases, kept }, key, counts = () => true) {
  const mean = (rows) => {
    const takes = {};
    for (const row of rows.filter((r) => counts(r.case))) (takes[row.case] ??= []).push(row[key]);
    return Object.values(takes).reduce((total, all) => total + all.reduce((a, b) => a + b, 0) / all.length, 0);
  };
  const more = mean(cases.map((c) => ({ case: c.case, ...c.skill }))) - mean(kept ?? cases.map((c) => ({ case: c.case, ...c.against })));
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
  if (!["first", "fact", "addition", "method", "owner"].includes(entry.change)) return 'has none of the changes "first", "fact", "addition", "method", "owner"';
  if ((entry.change === "first") !== !before) return 'the change "first" is that of the first entry, and only of it';
  if (entry.change !== "owner" && !entry.takenBack && earlier.some((e) => e.takenBack && e.skill === entry.skill)) {
    return "was taken back before; the same text is not tried again";
  }
  if (entry.change === "addition") return entry.readers?.trim?.() ? null : "does not say what the two readers found (`readers`)";
  if (entry.change !== "method") return isLink(entry.shown) ? null : "needs the link that shows it (`shown`)";
  if (entry.skill === entry.against) return "compares a text with itself";
  // What missed may be entered when another change has come before it.
  const stood = entry.takenBack && earlier.some((e) => !e.takenBack && e.skill === entry.against);
  if (entry.against !== before.skill && !stood) return `is compared with ${entry.against ?? "nothing"}, not with what stood before it (${before.skill})`;
  const reason = incomplete(entry, exams, runOf, sameText(earlier, entry.against));
  if (reason) return reason;
  if (entry.takenBack) return null;
  if (entry.notMeasured && !isLink(entry.shown)) return "holds something that was not measured, and needs the link to where the owner took it (`shown`)";
  if (entry.others?.length && !isLink(entry.shown)) return `has other runs that do not count (\`others\`: ${entry.others.map((o) => o.run).join(", ")}), and needs the link to where the owner took it all the same (\`shown\`)`;
  const missed = below(entry, bare);
  if (missed) return missed;
  // One question at a time would lead down as well. What is won without rules makes up
  // for none that is lost with them, and what was won by the line before for nothing.
  const all = wayTo([...earlier, entry]).filter((e) => e.change === "method" && Object.hasOwn(e, "kept") === Object.hasOwn(entry, "kept")).map((e) => gains(e, bare));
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
  if (entry.change !== "method") {
    // Under another name nobody would learn that it was measured, and what came out.
    const own = earlier.some((e) => e.skill === entry.skill) ? [] : tries(runs, entry.skill);
    return own.length ? `was measured (${own.map(([run]) => run).join(", ")}), and needs a \`method\` entry before this one (\`experiment.mjs entry\` writes it)` : null;
  }
  const rows = entry.cases ?? [];
  const missing = casesOf(cases, n, entry.date).filter((c) => !entry.takenBack && !rows.some((r) => r.case === c.case));
  if (missing.length) return `needs ${missing.map((c) => c.case).join(", ")} too: a case that this change ends is still measured`;
  if (rows.some((r) => !r.run && !r.lost)) return "needs the `run` of every case (`experiment.mjs record` writes it)";
  if (!Object.hasOwn(entry, "kept") && !entry.takenBack) return "needs `kept`, the takes of the present text (`experiment.mjs entry` writes the entry)";
  // Written once more from all runs: what was left out, or chosen, does not come out the same.
  const all = measured(earlier, runs, entry.skill, entry.against, [...new Set(rows.map((r) => r.case))]);
  const same = (a, b) => isDeepStrictEqual(...[a, b].map((list) => list.map((row) => JSON.stringify(Object.entries(row).sort())).sort()));
  if (!same(rows.filter((r) => !r.lost), all.cases)) return `does not hold the runs of its text as they are recorded: ${all.cases.map((c) => c.run).join(", ") || "none"} (\`experiment.mjs entry\` writes the entry)`;
  if (Object.hasOwn(entry, "kept") && !(Array.isArray(entry.kept) && same(entry.kept, all.kept))) return "does not hold every take of the present text there was when it was measured, as it was read last (`experiment.mjs entry` writes the entry)";
  return same(entry.others ?? [], all.others) ? null : `does not name in \`others\` every other run of its text: ${all.others.map((o) => o.run).join(", ") || "none"} (\`experiment.mjs entry\` writes the entry)`;
}

/** All runs that are kept of a skill, by name. */
export function runsOf(root, skill) {
  const dir = path.join(root, EXPERIMENTS, skill, "runs");
  const names = fs.existsSync(dir) ? fs.readdirSync(dir).filter((name) => name.endsWith(".json")) : [];
  return Object.fromEntries(names.map((name) => [`runs/${name}`, readJson(path.join(dir, name))]));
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
    return shortfall(entry, { exams: examsOf(n + 1, entry.date), bare, before: earlier.findLast((e) => !e.takenBack), earlier, runOf });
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
      // The work itself is kept too, or it could not be read again.
      for (const [name, run] of Object.entries(runsOf(root, skill))) {
        for (const { file } of Object.values(run.takes ?? {})) if (!fs.existsSync(path.join(root, EXPERIMENTS, skill, file))) errors.push(`${EXPERIMENTS}/${skill}/${name}: there is no ${file}`);
      }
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
