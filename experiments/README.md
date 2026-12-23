# Experiments

A skill kept in this repository changes what it teaches only with a result that
holds, or, when the change is small, after two others have read it. `npm test`
refuses a skill for whose present state no entry in
`experiments/<skill>/results.json` stands, and CI fails on a pull request that
changes or removes an earlier entry, or adds one that does not fit its day. A
push to `main` it does not look at for that. None of this is part of a plugin.

| `change` | When | What the entry needs besides `date`, `skill`, `why` |
|---|---|---|
| `first` | The first entry of a skill, and only that | `shown`: the link to where the owner took the skill in |
| `fact` | A wrong name, number, link or limit is corrected, and nothing else | `shown`: the link to the code at a commit, or to the documentation of the tool's maker |
| `addition` | Sentences are added or reworded; nothing that the skill says is taken out, merged or moved, and its steps keep their order | `readers`: what the two readers found, and what became of it |
| `method` | Anything else that tells the reader to do something else, or to do it otherwise | `against`, `cases` and `kept`: two takes of the changed skill and at least four of the present one, on every case |
| `owner` | The owner wants a change without a comparison, for example of the `description`, which these cases cannot measure | `shown`: the link to where the owner said so |

`skill` is what `node scripts/experiment.mjs state <skill>` prints; `against` is
the `skill` of the last entry that stands. An entry is dated the day it is added.

**What a session may merge itself** (AGENTS.md, "When Something Is Reported",
step 6) is less than a `fact`. On a branch that has the present `main` in it,
`node scripts/experiment.mjs facts origin/main` refuses the change when

- anything but Markdown of a skill kept here, its `results.json` and derived
  files changed, or a new entry is no `fact`;
- `shown` is neither GitHub at a full commit hash (`blob` or `commit`) nor a page
  of the documentation of an agent tool's maker;
- frontmatter, a code block, a command in inline code or a link is not the same
  as before. What cannot be told from a command counts as one.

That the source is right, and that neither a step nor a warning changed in the
prose, a reader has to tell.
Every other `fact`, such as a corrected script or link, is merged by the owner.

**An addition is read and not measured**, decided by the owner on 2026-12-23. Two who
took no part read the skill whole and then the new sentences, each alone: one as
somebody who uses it on a repository, the other against what was asked for. What is
medium or worse is mended (somebody who follows the text does something wrong), each
mended sentence is read once more, and that is all. The first one read so cost 0.35
million tokens and showed over a dozen sentences that would have led astray. No
comparison would have, because no question asks for them, and it costs thirty times as
much. What reading cannot show is that a longer text distracts. So the takes from
before an addition go on counting as those of the present text, and the next
comparison measures it along. When in doubt it is a `method`.

**The line**, decided by the owner on 2026-12-23 for every change after that day.
A *take* is one time that somebody does the task of every case with the skill. By
the means of their takes, a changed skill may be worse than the present one by

- one question answered in full, over the cases whose repository has rules,
- one and a half, over the cases without rules (`bare`),
- 0.75 serious findings, over all cases.

It has to hold in all three. One question at a time would lead down as well, so all
changes that stand by this line may together lose two questions, in all cases and in
those with rules alone, and add 1.5 serious findings a take; after a return to an
earlier state they are counted from there. The line does not move for a result, and
a line that moves holds for later changes only: an entry without `kept` was measured
by the one before, one take of each and all cases together, and what it won is no
credit.

**Nobody chooses the takes.** An entry holds the first two runs of the changed text
on every case beside the text that stands, on one model, and every take of that text
there was by the second of them, each as it was read last. All other runs of the
changed text stand under `others`, whatever keeps them from counting: a third one, an
earlier text beside it, another model, a case that has ended. With one of them a
change stands only when the owner takes it all the same (`shown`): whoever may go on
until it suits gets anything through. `entry` writes all this, and `added` writes it
once more and compares. A text that was tried and recorded has an entry, taken back
or not. A run beside no skill is no try.

**Why it is so.** Four takes of the present text, with nothing changed, answered
20, 20, 20 and 18 questions on `cosec`, 20 each time on `simba`, and 12, 11, 11 and
15 on `coapi-bare`. The two graders differed in 2 of 360 marks. So chance sits in
the doing, and most of it in one case. With one line over everything it drowned
what the other cases show. More takes help more than more readers, and those of the
present text can be kept, so they serve every change.

**How far to trust it.** Computed from the runs on Sonnet that are kept, by two who
did not know each other's programs:

| What a change does | Passes now | Passed before |
|---|---|---|
| nothing | 60-69% | 43-46% |
| halves the serious findings | 75-81% | 58-60% |
| loses two questions where there are rules | 7-15% | 26-28% |
| loses two questions where there are none | 28-33% | 26-28% |
| leaves one more serious finding | 37-40% | 29-30% |
| leaves two more | 17-20% | 17-20% |

It assumes that questions and findings come independently of each other; that a
question of the cases with rules is answered in full with a chance of 98.4% (from
158 of 160 for the present text) or 96.9% (from 233 of 240 with the changed ones),
half a question added; that one of the bare case has the chance that its takes show;
and that the serious findings of a take are a Poisson number with a mean of 1.25 or
2. When losses come together, as they do in a bad take, most numbers get smaller,
and a change that loses rules passes more often, up to about 20%. The order of the
two columns stays.

So the line is good at what matters most, rules that get lost, and soft on small
harm: a single question lost passes about every second time. The base is thin, so
compute it again when there are more takes. A result advises the owner, who may take
a refused change with an `owner` entry, after the one that says what was measured. After some changes, compare the present text
with that of an entry far back (`prepare` with its revision in place of `kept`, which
takes only a text that once stood).

**What tells nothing.** `node scripts/experiment.mjs takes project-spec` shows how
much the takes of the present text differ, and sorts the questions. One that is
answered in full every time can only show a loss. On 2026-12-23 that was 46 of 60,
among them all of `simba`. The next case should have questions that the present
text gets wrong.

**Below the line** the change is taken back, and its entry says
`"takenBack": true`. The same text is not tried again: repeating until it passes
would let anything through. With other blanks, or other words that say the same,
it is the same text. Every run is reported, also the one below the line. No
machine knows either. A change that is merged already is taken back with an
`owner` entry for the earlier state.

**A case** in `cases.json` is never edited, nor are its questions, because
earlier results were measured with it. It ends with `until`, and another one
begins with `since`, a day, or `from`, the number of the first entry that needs
it; an entry needs the cases there are then, and also one that ends in the same
change. `until` is the first day without the case, so at the earliest the day
after the last entry that has it.

**The cases `cosec` and `simba` favour `project-spec`**: they are repositories
from which its own lessons come. The next case has to be a repository on which
the skill was never used.

**Do not test what nobody gets wrong.** A task that comes out as well without
the skill tells nothing. Try a new case without the skill first, and keep it
only when something goes wrong.

## Running one

The workflow fits skills whose work shows in the rule files of a repository,
which today is `project-spec`. A Claude Code session runs it, because each step
is a session of its own:

1. See with `node scripts/experiment.mjs takes project-spec` that every case has four
   takes of the present text on the model of today. Where some are missing, make two
   at a time, on `main` and before the skill is changed, with `itself` in place of
   `kept` below, and commit `runs/` and `takes/`. That is so after every change that
   stands, because its own two are the first of the new text; only after an `addition`
   or a `fact` the takes from before still count.
2. Prepare every case, with the changed skill on one side and a kept take of the
   present one on the other, and a second time once the first run is recorded:
   `node scripts/experiment.mjs prepare project-spec cosec <new folder> kept`
   What a doer made is kept in `takes/`. It is not made again, but read and marked
   beside the new one, in the same run and by the same people: judged weeks apart,
   the two would be measured with different rulers. The answers go into
   `<new folder>.key`, and which side is which into `<new folder>.sides`. Leave
   both closed.
3. Start a session in an empty folder outside of this checkout, whose
   `experiments/` holds the answers. The skill that is installed must not help
   either side, so put `{ "enabledPlugins": { "ahoo-agent-skills@ahoo-skills": false } }`
   into `.claude/settings.json` of that folder. `/add-dir` lets the session into
   the folder of the script, `<this checkout>/.claude/workflows`, into each new
   folder, and into its `.key`, which the graders read; never into its `.sides`
   or into the whole checkout.
   What you write in it last goes to every agent of the workflow, word for word. So
   write nothing there of the change, of old and new, or of what you hope for:
   "Run the workflow with these arguments" is enough.
4. In it, start the Workflow tool with the absolute path of the script,
   `<this checkout>/.claude/workflows/skill-experiment.js`, as `scriptPath`, and
   as `args` the object that the command printed (not as a string). Both
   sides do the task; fresh readers answer the questions from the first 24,000
   bytes of each rule file, as much as every tool reads of one that it loads; two
   graders mark the answers; readers go through old and new rules sentence by
   sentence.
5. When it returns `lost`, which names the side and the reason, that case did not
   happen: prepare it again into another new folder and start over. This is no
   second try, because there was no result; write it into `why` all the same.
   But when the way a side works causes it, because no rule file is left or
   nothing was committed, and does so twice, that is its result; `sides.json` of
   a lost run says which skill it was. For the changed skill the row is then
   `{ "case": "cosec", "lost": "<the reason>" }`, and the change is taken back.
   When it is the other one, no row can say so: the owner decides, with an `owner`
   entry that names the runs.
   A side that changed nothing is a result.
6. Keep what it returned, from this checkout:
   `node scripts/experiment.mjs record project-spec <file> <new folder>.sides/sides.json <model> <tokens> <seconds>`
   Tokens and duration stand in the message with which the Workflow tool reports
   the end, and nowhere else.
   The file is the output file of the Workflow tool, or holds the returned
   object alone. The script runs every agent on `sonnet`, as the owner decided on
   2026-12-22; `<model>` is the full name that their transcripts show. This writes
   `experiments/project-spec/runs/<date>-<case>-<id>.json` and the work itself into
   `takes/`, which are never changed again. `npm test` counts the numbers of an
   entry again from them. A model that no run has yet is refused, because a name
   written wrongly would part the run from all others: add `new-model` when it is one.
7. Look at the work, not only at the numbers: open what a doer made beside the
   kept one, and show the owner where they differ. A person sees at once what no
   question asks.
8. Write the entry with `node scripts/experiment.mjs entry project-spec`, which says
   too whether the change reaches the line, and which other texts were run and have no
   entry yet. For such a text, which is no longer in the checkout, add its state. Say
   in `why` what changed, and which report or experience asked for it. Commit it with
   its runs and takes, and ask `node scripts/experiment.mjs added origin/main`, as CI
   does.

A change may be taken back after any run, when it is clear enough; its entry then
holds what was run. To stand, it needs two of each case. When another change reaches
`main` first, what was measured beside the text before it can only be entered as taken
back, and the change is measured anew, beside the text that stands then. Only an
`addition` or a `fact` leaves the runs as they are: enter the change for the text that
was measured, and the other one once more, as what it was, for the merged text. When
another model stands behind `sonnet`, `record` refuses a run beside a take of the old
one, and step 1 begins anew.

Two takes of the present text cost about 8 million tokens on Sonnet, and a change
about 10, which is estimated until one was measured (2026-12-23; `takes` shows the
mean of a run). Whoever runs the workflow can see which side was made before.
Readers and graders cannot.

The doer cannot start other agents. What it would ask somebody else it hands in,
and a fresh reader answers, up to three rounds. `bare` in a case takes the rules
out of the repository, and the history that shows them.

`bytes`, the size of every `AGENTS.md`, `CLAUDE.md` and `CONTRIBUTING.md`
together, stands beside `serious`; the line does not look at it, and what moved
to another page is not in it. A question counts as answered in full when both graders give
it 2. A finding is serious when it is medium or high. Say in the pull request what the readers
found on the side of the changed skill, not only how much, and read what both
sides reported.

A step that the workflow cannot carry out was not measured. The entry names it in
`notMeasured`, and stands only with the owner's word: `shown`, the link to where
the owner took it.
