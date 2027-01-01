# Gates, and reviews side by side

## Declare the gates

`.ahoo-swarm.json` in the root of the repository:

```json
{
  "schema_version": 1,
  "gates": {
    "unit": { "argv": ["npm", "test"], "merged_argv": ["sh", "scripts/test-merged.sh"], "timeout_sec": 900 },
    "integration": { "argv": ["./gradlew", "integrationTest"], "required_for": "high" },
    "web": { "argv": ["npm", "run", "test:web"], "paths": ["web/**", "package.json", "package-lock.json"] }
  },
  "high_risk_paths": ["src/billing/**", "AGENTS.md"]
}
```

- `argv` is a command and its arguments, and no line for a shell. For several steps write a script, and name that.
- `merged_argv` is the command for `gate --merged`, where it needs another one, see
  [On the merge](#on-the-merge). Without it `argv` runs there too. Each counts only on the tree that it is declared for.
- `required_for` is `all`, the default, or `high`. `timeout_sec` is 1800 when it is not there.
- `paths` can be left out, and then the gate is for every change. With it the gate is only for a change that touches a file that
  one of these globs names (write `web/**` for a directory; `web/` matches no file). Capitals make no difference, letter for letter (`ß` is not `SS`). A deleted file counts, and of a renamed one both names do. `verify` notes
  the gates that nothing asks for as `gates_out_of_scope: …`. Name all that the gate depends on, also lock files and build files.
- **`paths` count only until the target moves.** Once the target has moved or is marked as broken, `paths` filtering stops and
  every gate for the risk of the change is wanted, whatever its `paths`: gates with `paths`, all gates on high risk, and any gate
  not yet passed run on the merge with `gate` once the target has moved (a routine gate without `paths` that already passed on
  `HEAD` keeps its pass), and every gate for the risk runs on the merge with `gate --merged` while the target is marked as broken.
  The target may have renamed a file of the change into the `paths` of a gate, and only the merge shows that.
- When no gate is for a change of high risk by its `paths`, it is held with `no_base_gates`, as if none were declared. One gate
  without `paths` spares you that.
- In `paths` and `high_risk_paths` `**` goes through directories; `*` and `?` stay within one.
- The CLI reads the file from the **tip of the target branch**, never from the change. So the file has to be merged before
  it holds anything, and a change cannot weaken the gate that judges it. The script that a gate calls does come from the
  change, which is why changes of build files count as high risk.

Where a target declares no gate, propose the file to the user in a change of its own. Until that is merged, or where it never
will be, there are the gates of this computer, and below them what the CLI finds by itself.

## Gates of this computer

The user can declare gates for a repository on this computer alone, in `~/.config/ahoo-swarm/repos.json`:

```json
{
  "schema_version": 1,
  "repos": {
    "github.com/owner/name": {
      "gates": { "unit": { "argv": ["npm", "test"], "timeout_sec": 900 } },
      "high_risk_paths": ["src/billing/**"]
    }
  }
}
```

**Never write or change this file on your own account.** Show the user the exact entry, or the exact command that writes it,
and wait for their yes. It says what counts as tested, and nothing keeps a process of the user from writing `true` there. That
is why `verify` and `doctor` always say whose word a gate is: `repo` or `local`, and `verify` also says `auto`.

- The key is the id of the repository, in small letters. `doctor` shows it, and `verify` names it with `no_base_gates`.
- A gate takes the same keys as in `.ahoo-swarm.json`, and a passed one satisfies the hold in the same way. Where the target
  declares a gate of the same name, that one counts, and `verify` notes `local gate shadowed: unit`.
- The `high_risk_paths` of both files count.
- `"gates_policy": "ci_only"` leaves the tests to CI: a change of high risk is no longer held because no gate is declared at
  all, or none is for it by its `paths`. A gate that is for it has to pass all the same. `verify` notes `gates_policy: ci_only`;
  without a gate that means that nothing was tested here.
- Whoever changes `gates` or `gates_policy` ends what was proved under the old ones. Run `gate` again.
- The file has to belong to the user, and nobody else may write it. With an unknown key, a key in capitals or other mistakes
  the CLI exits 78 with `config_invalid`, and does not go on without the file.

## Gates that nobody declares

When neither the target nor `repos.json` declares a gate, nor says `ci_only`, the CLI looks at the root of the **target branch**
for the usual way to test a repository. The change has no say in it: a test command that only `HEAD` has is not found.

| What the target has | Gate | Command |
|---|---|---|
| a `Makefile` with a target `test` | `make-test`, and none of the others | `make test` |
| `scripts.test` in `package.json` | `node-test` | `npm test`, or that of the package manager that the repository uses |
| `pytest.ini`, or a table for pytest in `pyproject.toml`, `tox.ini` or `setup.cfg` | `pytest` | `python3 -m pytest` |
| `go.mod` | `go-test` | `go test ./...` |
| `Cargo.toml` | `cargo-test` | `cargo test` |

- Such a gate is needed for every change, as a declared one is. `verify` notes `gates_discovered: …` and shows it as `auto`.
- It knows nothing of a `merged_argv`, of a longer limit, or of what has to be installed first. Where that matters, declare the
  gates: one declared gate ends the search, and only the declared ones count then.
- Where nothing is found, a change of high risk is held with `no_base_gates`: only the user can declare a gate or let that go.

## What a gate run does

`gate` alone runs, one after the other, every declared gate that still holds the change. It leaves out what has passed, what
was waived and what is not for the change by its [`paths`](#declare-the-gates), and says `ok` when nothing is left. It tests
`HEAD`, or the merge once the target has moved, and says which on stderr. One that fails or runs out of time keeps no other
from running, and the first of them is what the command ends with. `--id unit` runs one gate, on `HEAD` unless `--merged` is
there. For each of them:

1. It wants a clean worktree, with untracked files counted, and exits 20 with `worktree_dirty` otherwise. It looks once more
   right before the command starts. What the build writes has to be ignored by git.
2. It runs the command from the root of the repository, without a terminal and with an empty stdin. Its output goes to
   stderr, each line behind a `| `, and to the log that the receipt names.
3. Afterwards the worktree and `HEAD` have to be as they were. Otherwise the result is `gate_mutated_tree`, whatever the
   command said.

| Exit | Code | What it means |
|---|---|---|
| 0 | | it passed; without `--id`, each one that was missing did |
| 20 | `gate_failed` | the command failed; the log says why |
| 20 | `merge_conflict` | on the merge: the change does not merge. Merge or rebase first |
| 20 | `gate_spawn_failed` | the command is not there |
| 20 | `gates_missing` | without `--id`: the risk is high and no gate is declared, or none is for this change by its `paths`, so there was nothing to run |
| 70 | `gate_mutated_tree` | it changed files, or `HEAD` moved: do not commit while a gate runs |
| 124 | `timeout` | it did not end in time |

The last run decides. A run on the merge with the present tip of the target counts more than one on `HEAD`.

While the target is marked as broken (`main_broken`), `gate --merged` also runs what has passed on `HEAD` already: only the merge
shows whether this change mends the target. Once every gate that it needs has passed there after the mark was set, `main_broken`
lets it go, and `verify` notes `main_broken_repair`. Without any gate nothing can show that, and the user decides.

## On the merge

With `--merged`, and without `--id` also by itself once the target has moved, a gate runs in a temporary clone. What git
ignores is not there: no `node_modules`, no virtual environment, no cache of a build. When a gate fails there for that reason
alone, propose a `merged_argv` to the user, for the file that declares the gate. It either installs what is missing, or takes
it from the worktree, whose absolute path stands in `AHOO_SWARM_SOURCE_ROOT`:

```sh
# scripts/test-merged.sh
set -e
ln -s "$AHOO_SWARM_SOURCE_ROOT/node_modules" node_modules
npm test
```

- The variable is there only on the merge, so a script can also tell by it where it runs.
- git has to ignore the link as well, or the gate ends with `gate_mutated_tree`. The pattern `node_modules/` is for
  directories and does not match a link: write it without the slash.
- What is installed in the worktree belongs to `HEAD`. When the target has moved its lock file, install anew instead.
- Only read there. Whatever a gate writes through the link changes the worktree of the user, and nothing notices it when git
  ignores it.

## Side by side

These do not see one another, and may run at the same time on one commit:

- one blind `review` by the CLI, in the background, and after findings one `--delta` run beside it;
- one export for the critic, and the critic on it;
- a gate on the merge, which works in a clone.

A gate on `HEAD` runs in your worktree. Leave the files alone until it ends.

Join the results as a **union**: a finding counts when either reviewer has it, and an approval of one takes nothing away
from the finding of the other. `verify` does the same.

With `run_workflow` of Antigravity, or with whatever starts things side by side: start independent CLI runs from
`next_actions` up to `3 - active_runs_all_repos` (and, for **reviews only**, remaining `run_cap`; `gate` uses no `run_cap`)
when quota allows, wait for every DONE line, read all findings, and only then begin to mend. Whoever mends after the first
answer has the second one about a tree that is gone. `next_actions` of `verify --json` does not plan for `run_cap` or host
slots: when `run_cap` cannot fit all reviews, finish any `host` export first (no CLI slot); if `active_runs_all_repos >= 3`
wait and re-check, else start only what fits across lanes and ask again.

Several worktrees of one repository share their receipts, because these go by the address of `origin`. A lock keeps their
runs apart. They lie in `~/.local/state/ahoo-swarm/`, and removing a worktree does not remove them.

`doctor` says in `active_runs_all_repos` how many CLI runs (`review`, `architect`, `implement`, and `gate`) go on at this
moment on this computer, in every repository. They share the host and account quota: launch at most `3 - active_runs_all_repos`
new CLI runs across lanes (at `>= 3`, wait and re-check); on low quota, finish one lane before starting another
([multi-lane-swarm](../../multi-lane-swarm/SKILL.md#8-overrides-over-native-swarm-defaults)).
