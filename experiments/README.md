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
| `method` | Anything that tells the reader to do something else, or to do it otherwise | `against` and `cases`: the changed skill and the one before it, on every case |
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

**The line.** Over all cases together, no more serious findings than the other
side, and at most one question fewer answered in full. It was set before this
way of comparing was used for the first time, and does not move for a result.
All standing changes together may lose two questions, or one at a time would lead
down as well; after a return to an earlier state they are counted from there.
What is counted are measured differences, so small true losses can still add up,
and nothing adds up the serious findings: after some changes, compare the present
text with that of an entry far back.

**What the line can tell** is little, because both numbers vary by chance. With
numbers like those so far (19 of 20 questions answered in full, four or five
serious findings on a side over both cases), and if each question and each
finding comes independently of the others, one pair refuses a change that has no
effect at all more than half the time, and lets one that truly loses two
questions, or leaves half as many serious findings again, pass about one time in
four. Two pairs of every case let that harm pass about one time in seven, but
refuse as many harmless changes. So a result advises the owner, who may take a
refused change with an `owner` entry, and *better* needs two pairs that both say
so. Whoever wants two pairs decides that before the first run, and the entry
holds both.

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

1. Prepare each case, the changed skill against the one for which the last
   standing entry was written, which is `origin/main` for the first change of a
   branch: `node scripts/experiment.mjs prepare project-spec cosec <new folder> origin/main`
   The answers go into `<new folder>.key`, and which side is which into
   `<new folder>.sides`. Leave both closed.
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
   `node scripts/experiment.mjs record project-spec <file> <new folder>.sides/sides.json <model>`
   The file is the output file of the Workflow tool, or holds the returned
   object alone. The script runs every agent on `sonnet`, as the owner decided on
   2026-12-22; `<model>` is the full name that their transcripts show. This writes
   `experiments/project-spec/runs/<date>-<case>-<n>.json`, which is never changed
   again, and prints the row for `cases`. `npm test` counts the numbers of the
   row again from that file.
6. Add the entry, and commit it with its runs:

```json
{
  "date": "2027-01-15",
  "skill": "0123456789ab",
  "change": "method",
  "why": "What changed, and which report or experience asked for it",
  "against": "ba9876543210",
  "cases": [
    { "case": "cosec", "questions": 20, "skill": { "full": 19, "serious": 2, "bytes": 41200 }, "against": { "full": 18, "serious": 5, "bytes": 43800 }, "run": "runs/2027-01-15-cosec-1.json" },
    { "case": "simba", "questions": 20, "skill": { "full": 19, "serious": 1, "bytes": 20900 }, "against": { "full": 19, "serious": 1, "bytes": 22100 }, "run": "runs/2027-01-15-simba-1.json" }
  ]
}
```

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
