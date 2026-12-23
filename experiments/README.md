# Experiments

A skill kept in this repository changes what it teaches only with a result that
holds. `npm test` refuses a changed skill whose last entry in
`experiments/<skill>/results.json` speaks about another state of it. Nothing
here is distributed.

| Entry | When | What it needs |
|---|---|---|
| `"change": "fact"` | A wrong name, number, link or limit is corrected, or a text is added that changes no step | `why`, and `shown`: the source, the page or the pull request that shows it |
| `"change": "method"` | Anything else | The same task done with the changed skill and with the one before it (or without a skill), on every case |

**The line**, set before the first run: over all cases, no more serious
findings than the other side, and at most one question fewer answered in full.
One question is how far two gradings of the same text lay apart. Below the line
the change is taken back; the line does not move for a result. One pair of runs
only shows a direction: to say that a change is *better*, run a second pair.

**Do not test what nobody gets wrong.** A task that comes out as well without
the skill tells nothing. Try a new case without the skill first, and keep it
only when something goes wrong.

## Running one

An agent session does it, because each step is a session of its own:

```bash
node scripts/experiment.mjs prepare project-spec cosec <new folder> origin/main
```

It clones the repository of the case twice, puts the changed skill beside one
and the skill of `origin/main` beside the other, and prints the arguments for
the workflow `.claude/workflows/skill-experiment.js`. The workflow has both
sides do the task, has fresh readers answer the questions from the rule files
alone, has two graders mark the answers, and has a reader go through old and new
rules sentence by sentence. Nobody but `sides.json` says which side is which;
look into it when the marks are in. Then add the entry; `skill` is what
`node scripts/experiment.mjs state project-spec` prints.

A question counts as answered in full when both graders give it 2. A finding is
serious when it is medium or high.
