# Experiments

A skill kept in this repository changes what it teaches only with a result that
holds. `npm test` refuses a skill for whose present state no entry in
`experiments/<skill>/results.json` stands, and CI fails on a pull request that
changes or removes an earlier entry, or adds one that does not fit its day. A
push to `main` it does not look at for that. None of this is part of a plugin.

| `change` | When | What the entry needs besides `date`, `skill`, `why` |
|---|---|---|
| `first` | The first entry of a skill, and only that | `shown`: the link to where the owner took the skill in |
| `fact` | A wrong name, number, link or limit is corrected, and nothing else | `shown`: the link to the code at a commit, or to the documentation of the tool's maker |
| `method` | Anything that tells the reader to do something else, or to do it otherwise | `against`, `cases` and `kept`: two takes of the changed skill and at least four of the present one, on every case |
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

**The line**, decided by the owner on 2026-12-23 for every change after that day.
A *take* is one time that somebody does the task of every case with the skill. By
the means of their takes, a changed skill may be worse than the present one by

- one question answered in full, over the cases whose repository has rules,
- one and a half, over the cases without rules (`bare`),
- 0.75 serious findings, over all cases.

It has to hold in all three. All standing changes together may lose two questions,
or one at a time would lead down as well; after a return to an earlier state they
are counted from there. The line does not move for a result, and a line that moves
holds for later changes only: an entry without `kept` was measured by the one
before, one take of each and all cases together.

**Why it is so.** With nothing changed, two takes of the present text differed in
3 of 60 questions, all of them in the case without rules; the same work read twice
differed in 1 of 60, and two graders in 2 of 240 marks. So chance sits in the
doing, and in one case. With one line over everything it drowned what the other
cases show without doubt. More takes help more than more readers, and those of the
present text can be kept, so they serve every change.

**How far to trust it.** Computed from those numbers under four assumptions, by
two who did not know each other's programs:

| What a change does | Passes now | Passed before |
|---|---|---|
| nothing | 61-71% | 43-48% |
| halves the serious findings | 76-82% | 59-64% |
| loses two questions where there are rules | 7-15% | 26-29% |
| loses two questions where there are none | 29-34% | 26-29% |
| leaves one more serious finding | 38-40% | 28-30% |
| leaves two more | 16-21% | 16-20% |

So the line is good at what matters most, rules that get lost, and soft on small
harm: a single question lost passes about every second time. The base is thin, two
takes on Sonnet and three fixed repositories, so compute it again when there are
more. A result advises the owner, who may take a refused change with an `owner`
entry. After some changes, compare the present text with that of an entry far back.

**What tells nothing.** `node scripts/experiment.mjs takes project-spec` shows how
much the takes of the present text differ, and sorts the questions. One that is
answered in full every time can only show a loss. On 2026-12-23 that was 50 of 60:
all of `cosec` and `simba`. The next case should have questions that the present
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

1. Prepare every case, with the changed skill on one side and a kept take of the
   present one on the other, and a second time once the first run is recorded,
   which then gets another of the kept takes:
   `node scripts/experiment.mjs prepare project-spec cosec <new folder> kept`
   What a doer made is kept in `takes/`. It is not made again, but read and marked
   beside the new one, in the same run and by the same people: judged weeks apart,
   the two would be measured with different rulers. The answers go into
   `<new folder>.key`, and which side is which into `<new folder>.sides`. Leave
   both closed.
   `takes` says how many takes of the present text there are. When there are fewer
   than four on a case, make two more first, with `itself` in place of `kept`. That
   is so after every change that stands, because its own two are the first of the
   new text. A `fact` changes no step, so the takes from before it still count.
2. Start a session in an empty folder outside of this checkout, whose
   `experiments/` holds the answers. The skill that is installed must not help
   either side, so put `{ "enabledPlugins": { "ahoo-agent-skills@ahoo-skills": false } }`
   into `.claude/settings.json` of that folder. `/add-dir` lets the session into
   the folder of the script, `<this checkout>/.claude/workflows`, into each new
   folder, and into its `.key`, which the graders read; never into its `.sides`
   or into the whole checkout.
3. In it, start the Workflow tool with the absolute path of the script,
   `<this checkout>/.claude/workflows/skill-experiment.js`, as `scriptPath`, and
   as `args` the object that the command printed (not as a string). Both
   sides do the task; fresh readers answer the questions from the first 24,000
   bytes of each rule file, as much as every tool reads of one that it loads; two
   graders mark the answers; readers go through old and new rules sentence by
   sentence.
4. When it returns `lost`, which names the side and the reason, that case did not
   happen: prepare it again into another new folder and start over. This is no
   second try, because there was no result; write it into `why` all the same.
   But when the way a side works causes it, because no rule file is left or
   nothing was committed, and does so twice, that is its result; `sides.json` of
   a lost run says which skill it was. For the changed skill the row is then
   `{ "case": "cosec", "lost": "<the reason>" }`, and the change is taken back.
   When it is the other one, no row can say so: the owner decides, with an `owner`
   entry that names the runs.
   A side that changed nothing is a result.
5. Keep what it returned, from this checkout:
   `node scripts/experiment.mjs record project-spec <file> <new folder>.sides/sides.json <model> <tokens> <seconds>`
   Tokens and duration stand in the message with which the Workflow tool reports
   the end, and nowhere else.
   The file is the output file of the Workflow tool, or holds the returned
   object alone. The script runs every agent on `sonnet`, as the owner decided on
   2026-12-22; `<model>` is the full name that their transcripts show. This writes
   `experiments/project-spec/runs/<date>-<case>-<n>.json` and the work itself into
   `takes/`, which are never changed again. `npm test` counts the numbers of an
   entry again from them.
6. Look at the work, not only at the numbers: open what a doer made beside the
   kept one, and show the owner where they differ. A person sees at once what no
   question asks.
7. Write the entry with
   `node scripts/experiment.mjs entry project-spec runs/<...>.json ...`, which takes
   the six runs, adds every other take of the present text as `kept`, and says how
   far the change is from the line. Say in `why` what changed, and which report or
   experience asked for it. Commit it with its runs and takes.

After the first take of every case a change may be taken back already, when it is
clear enough: such an entry needs one take and no `kept`. To stand, it needs both.
Whatever is compared, every take of it was made on one model.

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
