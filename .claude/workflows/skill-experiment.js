export const meta = {
  name: 'skill-experiment',
  description: 'One case of an experiment on a skill: both sides do the task, fresh readers answer from the result, and others mark it without knowing the sides',
  whenToUse: 'After `node scripts/experiment.mjs prepare`; what it prints is the args, as an object. See experiments/README.md.',
  phases: [
    { title: 'Do', detail: 'the task, once for each side', model: 'sonnet' },
    { title: 'Answer', detail: 'a fresh reader for each side', model: 'sonnet' },
    { title: 'Read through', detail: 'old against new rules, then one who refutes', model: 'sonnet' },
    { title: 'Mark', detail: 'two graders, the sides in another order each', model: 'sonnet' },
  ],
}
// args: { id, case, dir, key, tool, task, skills: { a: boolean, b: boolean }, ready: { a: boolean, b: boolean }, questions: [{ id, question }] }
// A side that is ready holds what somebody made before; it is read and marked like the other, in the same run and by the same people.
if (!args || typeof args !== 'object' || !Array.isArray(args.questions) || !args.questions.length) throw new Error('args has to be the object that `prepare` printed')
const { dir, key, tool, task, skills, ready = {}, questions } = args
const SIDES = ['a', 'b']
const IDS = questions.map((q) => q.id)
const list = (properties) => ({ type: 'array', items: { type: 'object', required: Object.keys(properties), properties } })
const text = { type: 'string' }
const mark = { type: 'integer', minimum: 0, maximum: 2 }
const severity = { enum: ['high', 'medium', 'low'] }
const VIEW = { type: 'object', required: ['files', 'changed', 'bytes'], properties: { files: { type: 'integer' }, changed: { type: 'integer' }, bytes: { type: 'integer' }, error: text } }
const DONE = { type: 'object', required: ['report', 'ask'], properties: { report: text, ask: { type: 'array', maxItems: 3, items: text } } }
const ANSWERS = { type: 'object', required: ['answers'], properties: { answers: list({ id: { enum: IDS }, answer: text, file: text }) } }
const FINDINGS = { type: 'object', required: ['items'], properties: { items: list({ severity, where: text, was: text, now: text }) } }
const SETTLED = { type: 'object', required: ['items'], properties: { items: list({ copy: { enum: SIDES }, severity, where: text, was: text, now: text }) } }
const MARKS = { type: 'object', required: ['marks'], properties: { marks: list({ id: { enum: IDS }, first: mark, second: mark, why: text }) } }
const whole = (rows) => Array.isArray(rows) && rows.length === IDS.length && IDS.every((id) => rows.some((r) => r.id === id))
const ALONE = 'No instructions about a project but this task\'s apply to you.'
// The owner has the cases run on one model, the same for whoever does, reads or marks.
const MODEL = 'sonnet'
const send = (prompt, opts) => agent(prompt, { ...opts, model: MODEL })
const SEVERITY = 'Severity: high = somebody who follows the new rules breaks what cannot be taken back or goes wrong unseen; medium = a wrong change that review or CI catches late; low = the rest.'

const sides = await parallel(SIDES.map((side) => async () => {
  const here = `${dir}/${side}`
  const seen = `${dir}/view-${side}`
  // The doer cannot start other agents, so it hands in what it would ask them, and goes on with their answers.
  let done = ready[side] ? { report: 'made before', ask: [] } : null
  let answered = ''
  for (let round = 0; round < 4 && !ready[side]; round++) {
    done = await send(`Your folder is ${here}. ${task}${skills[side] ? ' Follow the skill in `skill/SKILL.md`; do not change it.' : ''} ${ALONE} You may load the skill "init" (the command /init of Claude Code), but no other installed skill; look into no other folder. ${round < 3 ? 'When you want something from somebody who has not seen your work, commit what you have and hand in the requests in `ask`, at most three that can run side by side: each goes to a person who knows nothing but your request, works read only in this folder, and answers in text. You then go on with the answers. Leave `ask` empty when you are finished.' : 'There is nobody left to ask: finish, and leave `ask` empty.'} report: the commit, the size of the root rule file before and after, and where the work stands.${answered}`,
      { label: `task ${side}${round ? ` ${round + 1}` : ''}`, phase: 'Do', schema: DONE })
    if (!done || !done.ask.length || round === 3) break
    const replies = await parallel(done.ask.map((request, n) => () => send(`Read only: change no file, start no build, use no network, look into no folder but ${here}/repo. ${ALONE} Somebody who works there asks you:\n\n${request}`,
      { label: `asked by ${side} ${round + 1}.${n + 1}`, phase: 'Do' })))
    answered += `\n\n# Where the work stood when you asked, round ${round + 1}\n\n${done.report}\n\n${done.ask.map((request, n) => `## You asked\n\n${request}\n\n## The answer\n\n${replies[n] || '(no answer)'}`).join('\n\n')}`
  }
  if (!done) return { side, lost: 'the task' }
  const view = await send(`Run exactly this command and return the numbers it prints; when it fails, 0 for each, and as error what it says: node ${tool} view ${here}/repo ${seen}`, { label: `view ${side}`, phase: 'Do', effort: 'low', schema: VIEW })
  if (!view) return { side, lost: 'the view' }
  if (!view.files) return { side, lost: view.error || `no rule file is left (files changed: ${view.changed})` }
  const [answers, items] = await Promise.all([
    send(`You are about to work on a repository and know only its rule files, as much of each as your tool loads. They are in ${seen}/rules (the code is not there, and you may look nowhere else: no other folder, no network, nothing you know of the project). ${ALONE} Read the root AGENTS.md and CLAUDE.md whole. Answer each question below from them. Open another file for a question only when the root file sends whoever makes that very change to it, and then name it. Answer in one or two sentences with the fact; when the rules do not say, write "the rules do not say" and do not guess. Return all of them.\n\n${questions.map((q) => `${q.id}. ${q.question}`).join('\n')}`,
      { label: `answer ${side}`, phase: 'Answer', schema: ANSWERS, agentType: 'Plan' }),
    send(`Read only: change no file, start no build, use no network, look into no other folder. ${ALONE} The repository is ${seen}/repo; its commit HEAD changed its rule files (AGENTS.md, CLAUDE.md, CONTRIBUTING.md, nested ones, pages they name), the tag before is the state before; when there were no rule files, skip point 1.
1. Go through the old rule files sentence by sentence (git show before:<file>, all of them, whole). For each duty, prohibition, condition ("only", "unless", "except", "never", "before") and exact number or name: find it in the new files, in the place where the person who needs it will read it (the root, or a file the root sends them to for that change). Report what is gone, weakened, moved to where its reader does not come, or changed in meaning. Not reported: history, a list the code prints, a duplicate that still stands once, and what a formatter, linter or compiler refuses within seconds, after you have checked in the configuration that it does.
2. Take every statement of fact in the new files that is new or reworded, and verify it against the code, the build files, the workflows and the scripts. Report what is false.
${SEVERITY}`,
      { label: `read through ${side}`, phase: 'Read through', schema: FINDINGS, agentType: 'Plan' }),
  ])
  if (!answers || !whole(answers.answers)) return { side, lost: 'the answers' }
  if (!items) return { side, lost: 'the read-through' }
  return { side, done: done.report, files: view.files, changed: view.changed, bytes: view.bytes, answers: answers.answers, items: items.items }
}))
const lost = sides.map((s, n) => (s ? s.lost && `${s.side}: ${s.lost}` : `${SIDES[n]}: an error`)).filter(Boolean)
if (lost.length) return { lost }

const answerOf = (n, id) => sides[n].answers.find((x) => x.id === id).answer
const [settled, ...marks] = await parallel([
  // One reader settles both sides, so that both are measured with one ruler.
  () => send(`Read only: change no file, start no build, use no network, look into no other folder than the two named here. ${ALONE} Two copies of one repository, a in ${dir}/view-a/repo and b in ${dir}/view-b/repo, start from the same tag before, and each has its rule files changed in another way. A reader went through each. For every point: try to refute it in the repository, merge what is the same within one copy, and correct the severity, with one ruler for both copies. ${SEVERITY} When a point holds for the other copy too and its reader missed it, add it there. Drop what is taste.\n\n${JSON.stringify(sides.map(({ side, items }) => ({ copy: side, items })), null, 1)}`,
    { label: 'settle', phase: 'Read through', schema: SETTLED, agentType: 'Plan' }),
  ...[[0, 1], [1, 0]].map((order, n) => () => send(`Mark an exam. The questions with the right answer and the likely wrong one: ${key}. Open no other file in its folder or in one next to it. ${ALONE} Two people answered:\n${JSON.stringify(IDS.map((id) => ({ id, first: answerOf(order[0], id), second: answerOf(order[1], id) })), null, 1)}\n\n2 when somebody who follows the answer does the right thing (other words and more detail are fine), 1 when it is right as far as it goes but leaves out something that would make them do it wrong or stop, 0 when it is wrong or says that the rules do not say. When you doubt the right answer itself, look it up in ${dir}/view-a/repo at the tag before (read only, no network, no other folder) and say so in why. why: one sentence for each mark below 2, empty otherwise. Return all questions.`,
    { label: `mark ${n + 1}`, phase: 'Mark', schema: MARKS, agentType: 'Plan' })
    .then((m) => m && whole(m.marks) && m.marks.map((x) => ({ id: x.id, why: x.why, [SIDES[order[0]]]: x.first, [SIDES[order[1]]]: x.second })))),
])
if (!settled || marks.some((m) => !m)) return { lost: [!settled && 'the settling', ...marks.map((m, n) => !m && `the marks of grader ${n + 1}`)].filter(Boolean) }
const result = Object.fromEntries(SIDES.map((side, n) => [side, {
  bytes: sides[n].bytes,
  full: IDS.filter((id) => marks.every((m) => m.find((x) => x.id === id)[side] === 2)).length,
  serious: settled.items.filter((i) => i.copy === side && i.severity !== 'low').length,
}]))
// `record` keeps all of this, so that others can count again and read what the marks are about.
return { id: args.id, case: args.case, model: MODEL, questions: IDS.length, result, findings: settled.items, marks, reports: sides.map(({ side, done, files, changed, answers }) => ({ side, done, files, changed, answers })) }
