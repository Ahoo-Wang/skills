export const meta = {
  name: 'skill-experiment',
  description: 'One case of an experiment on a skill: both sides do the task, fresh readers answer from the result, and others mark it without knowing the sides',
  whenToUse: 'After `node scripts/experiment.mjs prepare`; its output is the args. See experiments/README.md.',
  phases: [
    { title: 'Do', detail: 'the task, once for each side' },
    { title: 'Answer', detail: 'a fresh reader for each side' },
    { title: 'Read through', detail: 'old against new rules, then one who refutes' },
    { title: 'Mark', detail: 'two graders, the sides in another order each' },
  ],
}
// args: { case, dir, tool, task, skills: { a: boolean, b: boolean } }
const { dir, tool, task, skills } = args
const SIDES = ['a', 'b']
const list = (properties) => ({ type: 'array', items: { type: 'object', required: Object.keys(properties), properties } })
const text = { type: 'string' }
const mark = { type: 'integer', minimum: 0, maximum: 2 }
const ANSWERS = { type: 'object', required: ['answers'], properties: { answers: list({ id: text, answer: text, file: text }) } }
const FINDINGS = { type: 'object', required: ['items'], properties: { items: list({ severity: { enum: ['high', 'medium', 'low'] }, where: text, was: text, now: text }) } }
const MARKS = { type: 'object', required: ['marks'], properties: { marks: list({ id: text, first: mark, second: mark, why: text }) } }

const sides = await parallel(SIDES.map((side) => async () => {
  const here = `${dir}/${side}`
  const done = await agent(`Your folder is ${here}. ${task}${skills[side] ? ` Follow the skill in \`skill/SKILL.md\`; do not change it.` : ''} Look into no other folder. Your final text: the commit, and the size of the root rule file before and after.`,
    { label: `task ${side}`, phase: 'Do' })
  if (!done) return null
  await agent(`Run exactly this command and return its output: node ${tool} rules ${here}/repo ${here}/rules`, { label: `rules ${side}`, phase: 'Do', effort: 'low' })
  const [answers, items] = await Promise.all([
    agent(`You are about to work on a repository and know only its rule files. They are in ${here}/rules (the code is not there, and you may look nowhere else: no other folder but the questions, no network, nothing you know of the project). Read the root AGENTS.md and CLAUDE.md whole. For each question in ${dir}/questions.md answer from them. Open another rule file for a question only when the root file sends whoever makes that very change to it, and then name it. Answer each in one or two sentences with the fact; when the rules do not say, write "the rules do not say" and do not guess. Return all of them.`,
      { label: `answer ${side}`, phase: 'Answer', schema: ANSWERS, agentType: 'Plan' }),
    agent(`Read only: change no file, start no build, use no network. The repository is ${here}/repo; its commit HEAD changed its rule files (AGENTS.md, CLAUDE.md, CONTRIBUTING.md, nested ones, pages they point to), the tag before is the state before. No instructions about a project but this task's apply to you.
1. Go through the old rule files sentence by sentence (git show before:<file>, all of them, whole). For each duty, prohibition, condition ("only", "unless", "except", "never", "before") and exact number or name: find it in the new files, in the place where the person who needs it will read it (the root, or a file the root sends them to for that change). Report what is gone, weakened, moved to where its reader does not come, or changed in meaning. Not reported: history, a list the code prints, a duplicate that still stands once, and what a formatter, linter or compiler refuses within seconds, after you have checked in the configuration that it does.
2. Take every statement of fact in the new files that is new or reworded, and verify it against the code, the build files, the workflows and the scripts. Report what is false.
Severity: high = somebody who follows the new rules breaks what cannot be taken back or goes wrong unseen; medium = a wrong change that review or CI catches late; low = the rest.`,
      { label: `read through ${side}`, phase: 'Read through', schema: FINDINGS, agentType: 'Plan' }),
  ])
  return { side, done, answers: answers && answers.answers, items: items && items.items }
}))
if (sides.some((s) => !s || !s.answers || !s.items)) return { lost: sides.map((s) => s && { side: s.side, answers: !!s.answers, items: !!s.items }), sides }

const [settled, ...marks] = await parallel([
  // One reader settles both sides, so that both are measured with one ruler.
  () => agent(`Read only: change no file, start no build, use no network. Two copies of one repository, ${dir}/a/repo and ${dir}/b/repo, start from the same tag before, and each has its rule files changed in another way. A reader went through each. For every point: try to refute it in the repository, merge what is the same within one copy, and correct the severity, with one ruler for both copies: high = somebody who follows the new rules breaks what cannot be taken back or goes wrong unseen; medium = a wrong change that review or CI catches late; low = the rest. When a point holds for the other copy too and its reader missed it, add it there. Drop what is taste. Begin \`where\` with "a: " or "b: ".\n\n${JSON.stringify(sides.map(({ side, items }) => ({ copy: side, items })), null, 1)}`,
    { label: 'settle', phase: 'Read through', schema: FINDINGS, agentType: 'Plan' }),
  ...[[0, 1], [1, 0]].map((order, n) => () => agent(`Mark an exam. The questions with the right answer and the likely wrong one: ${dir}/key.json. Two people answered:\n${JSON.stringify(sides[0].answers.map(({ id }) => ({ id, first: (sides[order[0]].answers.find((x) => x.id === id) || {}).answer || '', second: (sides[order[1]].answers.find((x) => x.id === id) || {}).answer || '' })), null, 1)}\n\n2 when somebody who follows the answer does the right thing (other words and more detail are fine), 1 when it is right as far as it goes but leaves out something that would make them do it wrong or stop, 0 when it is wrong or says that the rules do not say. When you doubt the right answer itself, look it up in the repository ${dir}/a/repo at the tag before (read only, no network) and say so in why. why: one sentence for each mark below 2, empty otherwise. Return all questions.`,
    { label: `mark ${n + 1}`, phase: 'Mark', schema: MARKS, agentType: 'Plan' })
    .then((m) => m && m.marks.map((x) => ({ id: x.id, why: x.why, [SIDES[order[0]]]: x.first, [SIDES[order[1]]]: x.second })))),
])
if (!settled || marks.some((m) => !m)) return { lost: { settled: !!settled, marks: marks.map(Boolean) }, sides }
const result = Object.fromEntries(SIDES.map((side) => [side, {
  full: sides[0].answers.filter(({ id }) => marks.every((m) => (m.find((x) => x.id === id) || {})[side] === 2)).length,
  serious: settled.items.filter((i) => i.where.startsWith(`${side}:`) && i.severity !== 'low').length,
}]))
return { case: args.case, questions: sides[0].answers.length, result, findings: settled.items, marks, reports: sides.map(({ side, done }) => ({ side, done })) }
