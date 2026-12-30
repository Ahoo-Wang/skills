# Gates, and reviews side by side

## Declare the gates

`.ahoo-swarm.json` in the root of the repository:

```json
{
  "schema_version": 1,
  "gates": {
    "unit": { "argv": ["npm", "test"], "merged_argv": ["sh", "scripts/test-merged.sh"], "timeout_sec": 900 },
    "integration": { "argv": ["./gradlew", "integrationTest"], "required_for": "high" }
  },
  "high_risk_paths": ["src/billing/**", "AGENTS.md"]
}
```

- `argv` is a command and its arguments, and no line for a shell. For several steps write a script, and name that.
- `merged_argv` is the command for `gate --merged`, where it needs another one, see
  [On the merge](#on-the-merge). Without it `argv` runs there too. Each counts only on the tree that it is declared for.
- `required_for` is `all`, the default, or `high`. `timeout_sec` is 1800 when it is not there.
- In `high_risk_paths` `**` goes through directories; `*` and `?` stay within one.
- The CLI reads the file from the **tip of the target branch**, never from the change. So the file has to be merged before
  it holds anything, and a change cannot weaken the gate that judges it. The script that a gate calls does come from the
  change, which is why changes of build files count as high risk.

A target that declares no gate holds every change of high risk with `no_base_gates`. Propose the file to the user in a
change of its own.

## What a gate run does

1. It wants a clean worktree, with untracked files counted, and exits 20 with `worktree_dirty` otherwise. It looks once more
   right before the command starts. What the build writes has to be ignored by git.
2. It runs the command from the root of the repository, without a terminal and with an empty stdin. Its output goes to
   stderr, each line behind a `| `, and to the log that the receipt names.
3. Afterwards the worktree and `HEAD` have to be as they were. Otherwise the result is `gate_mutated_tree`, whatever the
   command said.

| Exit | Code | What it means |
|---|---|---|
| 0 | | it passed |
| 20 | `gate_failed` | the command failed; the log says why |
| 20 | `merge_conflict` | with `--merged`: the change does not merge. Merge or rebase first |
| 20 | `gate_spawn_failed` | the command is not there |
| 70 | `gate_mutated_tree` | it changed files, or `HEAD` moved: do not commit while a gate runs |
| 124 | `timeout` | it did not end in time |

The last run decides. A run with `--merged` against the present tip of the target counts more than one on `HEAD`.

## On the merge

`gate --merged` runs in a temporary clone. What git ignores is not there: no `node_modules`, no virtual environment, no
cache of a build. When a gate fails there for that reason alone, propose a `merged_argv` to the user, in a change of its own.
It either installs what is missing, or takes it from the worktree, whose absolute path stands in `AHOO_SWARM_SOURCE_ROOT`:

```sh
# scripts/test-merged.sh
set -e
ln -s "$AHOO_SWARM_SOURCE_ROOT/node_modules" node_modules
npm test
```

- The variable is there only with `--merged`, so a script can also tell by it where it runs.
- git has to ignore the link as well, or the gate ends with `gate_mutated_tree`. The pattern `node_modules/` is for
  directories and does not match a link: write it without the slash.
- What is installed in the worktree belongs to `HEAD`. When the target has moved its lock file, install anew instead.
- Only read there. Whatever a gate writes through the link changes the worktree of the user, and nothing notices it when git
  ignores it.

## Side by side

These do not see one another, and may run at the same time on one commit:

- one `review` by the CLI, in the background;
- one export for the critic, and the critic on it;
- a gate with `--merged`, which works in a clone.

A gate without `--merged` runs in your worktree. Leave the files alone until it ends.

Join the results as a **union**: a finding counts when either reviewer has it, and an approval of one takes nothing away
from the finding of the other. `verify` does the same.

With `run_workflow` of Antigravity, or with whatever starts things side by side: start the two reviews, wait for both DONE
lines, read the findings of both, and only then begin to mend. Whoever mends after the first answer has the second one
about a tree that is gone.

Several worktrees of one repository share their receipts, because these go by the address of `origin`. A lock keeps their
runs apart. They lie in `~/.local/state/ahoo-swarm/`, and removing a worktree does not remove them.

`doctor` says in `active_runs_all_repos` how many reviews of the CLI go on at this moment on this computer, in every
repository. They share the quota of one account: when several do, wait before you start another.
