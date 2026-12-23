# Experiments

A skill kept in this repository changes what it teaches only with a result that
holds. `npm test` refuses a skill for whose present state no entry in
`experiments/<skill>/results.json` stands, and CI refuses a pull request that
changes or removes an earlier entry. None of this is part of a plugin.

| `change` | When | What the entry needs besides `date`, `skill`, `why` |
|---|---|---|
| `first` | The first entry of a skill, and only that | `shown`: the link to where the owner took the skill in |
| `fact` | A wrong name, number, link or limit is corrected, and nothing else | `shown`: the link to the code at a commit, or to the documentation of the tool's maker |
| `method` | Anything that tells the reader to do something else, or to do it otherwise | `against` and `cases`: the changed skill and the one before it, on every case |
| `owner` | The owner wants a change without a comparison, for example of the `description`, which these cases cannot measure | `shown`: the link to where the owner said so |

`skill` is what `node scripts/experiment.mjs state <skill>` prints; `against` is
the `skill` of the last entry that stands.

**The line.** Over all cases together, no more serious findings than the other
side, and at most one question fewer answered in full. It was set before this
way of comparing was used for the first time, and does not move for a result.
All standing changes together may lose two questions, or one at a time would lead
down as well. Both numbers vary by chance. Whoever wants less of that decides before the first
run to do two pairs of every case, and the entry holds both. Above the line means
that a change does no harm; *better* needs two pairs that both say so.

**Below the line** the change is taken back, and its entry says
`"takenBack": true`. The same text is not tried again: repeating until it passes
would let anything through.

**A case** in `cases.json` is never edited, nor are its questions, because
earlier results were measured with it. It ends with `until`, and another one
begins with `since`, a day, or `from`, the number of the first entry that needs
it.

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
2. Start the Workflow tool with the script `.claude/workflows/skill-experiment.js`
   and, as `args`, the object that the command printed (not as a string). Both
   sides do the task; fresh readers answer the questions from the first 24,000
   bytes of each rule file, which is what every tool reads; two graders mark the
   answers; readers go through old and new rules sentence by sentence.
3. When it returns `lost`, that case did not happen: prepare it again into
   another new folder and start over. This is no second try, because there was no
   result. A side that changed nothing is a result.
4. Only now open `<new folder>.key/sides.json`, which says which side is which,
   and add the entry:

```json
{
  "date": "2027-01-15",
  "skill": "0123456789ab",
  "change": "method",
  "why": "What changed, and which report or experience asked for it",
  "against": "ba9876543210",
  "cases": [
    { "case": "cosec", "questions": 20, "skill": { "full": 19, "serious": 2 }, "against": { "full": 18, "serious": 5 } },
    { "case": "simba", "questions": 20, "skill": { "full": 19, "serious": 1 }, "against": { "full": 19, "serious": 1 } }
  ]
}
```

The doer cannot start other agents. What it would ask somebody else it hands in,
and a fresh reader answers, up to three rounds. `bare` in a case takes the rules
out of the repository, and the history that shows them.

`bytes`, the size of all rule files together, may stand beside `serious`; the
line does not look at it. A question counts as answered in full when both graders give it 2. A finding is
serious when it is medium or high. Say in the pull request what the readers
found on the side of the changed skill, not only how much, and read what both
sides reported: a step that the doer could not take was not measured, and the
entry says so.
