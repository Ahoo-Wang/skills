# Gates, and reviews side by side

## Declare the gates

`.cofleet.json` in the root of the repository:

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
- **When the target moves, `paths` go by the merge with it.** Such a gate is wanted when that merge differs in one of its `paths` from
  where the change began, or from the target as it is now. While the target works elsewhere, a gate that is not for the change stays
  out of scope.
- **A pass is kept as long as the gate would see the same files:** the tree that it has tested, of `HEAD` or of an earlier merge from
  the same merge base, and the merge as it is now are the same in all of its `paths`. Nothing has to run again then. Which commits
  the target has made in between, and what git has carried along with a rename, needs no rule of its own.
- **A pass also carries across follow-up commits** when the target declares the gate (`repo`), it has `paths`, and nothing in these
  differs from the tree that it has tested, also when the target has moved since. `verify` notes `gate_carried: …` with that tree and
  the run. The tested tree is compared with the present one, never one commit with the next, so small steps do not add up. The gate
  runs again when
  - a file in its `paths` was edited, added, deleted or renamed, or has another mode;
  - its last run was on a commit that differs there, also when a later one goes back to what has passed before;
  - its last run on a tree that is the same there, or that git cannot compare any more, did not pass;
  - it ran on this very tree already: then only that counts, and no older pass makes up for a failure.

  `auto` gates and gates without `paths` carry to no other commit, and nothing does while the target is marked as broken. A gate that
  reads files outside of its `paths` can keep a stale pass, so name them all.
- **Once the target has moved, a gate that keeps no pass is wanted on the merge,** and `gate` runs it there. So it is as well when
  - its last run on any earlier merge did not pass, also when one on another merge has passed since: which of two merges was tested
    later tells nothing. Until a commit changes its `paths`, or it passes on that same merge, it runs again after each move of the target;
  - only `HEAD` has passed, and the gate ran on an earlier merge after all: from then on `HEAD` does not speak for it any more;
  - its last run on `HEAD` did not pass.
- **Every gate for the risk of the change is wanted,** whatever its `paths`, when git cannot tell what the merge is, as for a conflict
  or when objects are not here, and while the target is marked as broken: then each has to pass on the merge with its present tip.
  Of a conflict `gate` says `merge_conflict`, and that has to be resolved first. Gates with `paths` alone do not show then that
  one of them tests a change of high risk.
- A gate without `paths` keeps a pass on `HEAD` on routine risk, wherever the target moves. On high risk it has to pass on the merge
  anew after every move. What it said on an earlier merge never counts.
- When no gate is for a change of high risk by its `paths`, `verify` notes `no_base_gates` without holding delivery.
- In `paths` and `high_risk_paths` `**` goes through directories; `*` and `?` stay within one.
- The CLI reads the file from the **tip of the target branch**, never from the change. So the file has to be merged before
  it holds anything, and a change cannot weaken the gate that judges it. The script that a gate calls does come from the
  change, which is why changes of build files count as high risk.
- Whoever changes the file ends what was proved under the old one. Run `gate` again.
- With an unknown key or another mistake in the file of the target the CLI exits 78 with `repo_config_invalid`, and does not go
  on without it.

Nothing that is set on a computer adds a gate or takes one away: `verify` and `doctor` say of each whether the target declares it
(`repo`) or its files speak for it (`auto`).

Where a target declares no gate, the CLI takes [what it finds by itself](#gates-that-nobody-declares). While an `auto` gate
works, use it silently and do not ask the user to add `.cofleet.json`. Propose a minimal `.cofleet.json` once in a PR of its
own only when `verify` notes `no_base_gates`, multiple heavy gates are discovered, a gate times out or is OOM-killed, or the
user asks for custom, split, or stricter gates. That change is of high risk itself, and is judged by the target as it is before
the merge (where nothing is found there either, `verify` notes `no_base_gates` and does not hold).

## Gates that nobody declares

When the target declares no gate, the CLI looks at the root of the **target branch** for the usual way to test a repository. The
change has no say in it: a test command that only `HEAD` has is not found.

| What the target has | Gate | Command |
|---|---|---|
| a `Makefile` with a target `test` | `make-test`, and none of the others | `make test` |
| `scripts.test` in `package.json` | `node-test` | `npm test`, or that of the package manager that the repository uses |
| `pytest.ini`, or a table for pytest in `pyproject.toml`, `tox.ini` or `setup.cfg` | `pytest` | `python3 -m pytest` |
| `go.mod` | `go-test` | `go test ./...` |
| `Cargo.toml` | `cargo-test` | `cargo test` |
| `build.gradle`, `build.gradle.kts`, `settings.gradle` or `settings.gradle.kts` | `gradle-test` | `./gradlew test`, or `gradle test` without a `gradlew` that can be started |
| `pom.xml` | `maven-test` | `./mvnw test`, or `mvn test` without an `mvnw` that can be started |

- Auto-discovered (`auto`) gates are **advisory** (non-blocking in `verify` and `ship`, surfaced as `auto_gate_advisory` notes)
  so zero-config repositories never stall or force waivers on guessed full-repo test commands; run them explicitly with
  `cofleet.py gate` or `gate --id <name>` whenever useful, or declare explicit gates in target-branch `.cofleet.json` (`repo`)
  to make them hard holds.
- Each language-specific discovered gate carries coarse language and build/lockfile `paths` (only `make-test` stays unscoped),
  so pure Kotlin changes skip `node-test`, pure TypeScript changes skip `gradle-test`, and config-only changes skip both. `verify`
  notes `gates_discovered: …` and shows it as `auto`. When more than one line fits, each of them is a gate, but for the `Makefile`,
  which stands alone.
- A wrapper can be started when git has it as executable on the target branch (mode `100755`).
- Of Gradle and Maven it is `test` alone, and never `check` or `verify`. Whoever wants these, or integration tests, declares them.
- On `--merged`, a discovered `node-test` whose runner has its own lock file at the target root installs dependencies first
  (`npm ci`, `pnpm install --frozen-lockfile`, `yarn install`, or `bun install --frozen-lockfile`) before running tests. For
  other runners, build steps, or longer timeouts, declare the gates in `.cofleet.json`: one declared gate ends the search, and
  only the declared ones count then.
- Where nothing is found or no discovered gate matches a high-risk change, `verify` notes `no_base_gates` without holding delivery.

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
| 70 | `gate_mutated_tree` | it changed files, or `HEAD` moved: do not commit while a gate runs |
| 124 | `timeout` | it did not end in time |

The last run on a tree decides for it. One on the merge with the present tip of the target counts more than any other. For a gate with
[`paths`](#declare-the-gates) those on earlier merges come next, and one on `HEAD` only when there are none. Runs on other commits
come last, and only when a gate of the target with `paths` has none on this tree.

While the target is marked as broken (`main_broken`), `gate --merged` also runs what has passed on `HEAD` already: only the merge
shows whether this change mends the target. Once every gate that it needs has passed there after the mark was set, `main_broken`
lets it go, and `verify` notes `main_broken_repair`. Without any gate nothing can show that, and the user decides.

## On the merge

With `--merged`, and without `--id` also by itself once the target has moved, a gate runs in a temporary clone. What git
ignores is not there: no `node_modules`, no virtual environment, no cache of a build. When a gate fails there for that reason
alone, propose a `merged_argv` to the user, for `.cofleet.json` on the target branch. It either installs what is missing, or takes
it from the worktree, whose absolute path stands in `COFLEET_SOURCE_ROOT`:

```sh
# scripts/test-merged.sh
set -e
ln -s "$COFLEET_SOURCE_ROOT/node_modules" node_modules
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

- one `review` of each CLI family, in the background: blind, or `--delta` once it has read the change blind;
- one export for the critic, and the critic on it;
- a gate on the merge, which works in a clone.

A gate on `HEAD` runs in your worktree. Leave the files alone until it ends.

Join the results as a **union**: a finding counts when either reviewer has it, and an approval of one takes nothing away
from the finding of the other. `verify` does the same.

With `run_workflow` of Antigravity, or with whatever starts things side by side: start independent CLI runs from
`next_actions` when quota allows (for **reviews only**, bounded by remaining `run_cap`; `gate` uses no `run_cap` and
serializes automatically via host-wide OS `flock` slots — `gate.max_concurrent`, default `3`, kernel-released on crash),
wait for every DONE line, read all findings, and only then begin to mend. Whoever mends after the first answer has the
second one about a tree that is gone. `next_actions` of `verify --json` does not plan for `run_cap`: when `run_cap` cannot
fit all reviews, finish any `host` export first (no CLI slot), start what fits, and ask again.

Several worktrees of one repository share their receipts, because these go by the address of `origin`. A lock keeps their
runs apart. They lie in `~/.local/state/cofleet/`, and removing a worktree does not remove them.

`doctor` reports `active_runs_all_repos` for visibility across repositories on this computer. On low quota (`>= 80%` used in
any `doctor --live` window, or remaining quota fits only one lane), finish one lane before starting another
([multi-lane-swarm](../../multi-lane-swarm/SKILL.md#8-overrides-over-native-swarm-defaults)).
