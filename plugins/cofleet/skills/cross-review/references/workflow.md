# Repository rules, and reviews side by side

## What a repository can declare

Nothing has to be declared. `.cofleet.json` in the root of the repository can raise the risk of some paths, and ask for a design:

```json
{
  "schema_version": 1,
  "high_risk_paths": ["src/billing/**", "AGENTS.md"],
  "require_architect_for": { "paths": ["src/core/**"], "min_modules": 3, "new_module": true }
}
```

- `high_risk_paths` makes every change that touches one of these files `high`. It can only add to what the CLI finds by itself. Skills,
  agents, rules and prompts are `routine` unless they are named here, and so is a file such as `state_machine.py`.
- `require_architect_for` holds a change with `architect_missing` until a design is linked: when it touches one of the `paths`, spans
  `min_modules` modules or more, or adds a module. Documents, tests and a single file of up to 10 changed lines need none.
- In both `**` goes through directories, and `*` and `?` stay within one. Write `web/**` for a directory; `web/` matches no file.
  Capitals make no difference. A deleted file counts, and of a renamed one both names do.
- The CLI reads the file from the **tip of the target branch**, never from the change. So it has to be merged before it holds
  anything, and a change cannot weaken the rule that judges it.
- With an unknown key or another mistake in the file of the target the CLI exits 78 with `repo_config_invalid`, and does not go
  on without it.
- **An older file may have a `gates` block.** It still has to be of the right form, and does nothing: the CLI runs no tests. Its
  commands belong in CI, as checks that the branch protection of the target requires. Propose that to the user, and take the block out
  in the same pull request.

## Side by side

These do not see one another, and may run at the same time on one commit:

- one blind `review` of each CLI family, in the background, or after a fix one `--delta` run of Claude Code;
- one export for the critic, and the critic on it;
- the builds and tests that you run yourself. Those in your worktree see what you edit, so leave the files alone until they end.

Join the results as a **union**: a finding counts when either reviewer has it, and an approval of one takes nothing away
from the finding of the other. `verify` does the same.

With `run_workflow` of Antigravity, or with whatever starts things side by side: start independent CLI runs from
`next_actions` when quota allows, bounded by the remaining `run_cap`, wait for every DONE line, read all findings, and only
then begin to mend. Whoever mends after the first answer has the second one about a tree that is gone. `next_actions` of
`verify --json` does not plan for `run_cap`: when `run_cap` cannot fit all reviews, finish any `host` export first (no CLI slot),
start what fits, and ask again.

Several worktrees of one repository share their receipts, because these go by the address of `origin`. A lock keeps their
runs apart. They lie in `~/.local/state/cofleet/`, and removing a worktree does not remove them.

`doctor` reports `active_runs_all_repos` for visibility across repositories on this computer. On low quota (`>= 80%` used in
any `doctor --live` window, or remaining quota fits only one lane), finish one lane before starting another
([multi-lane-swarm](../../multi-lane-swarm/SKILL.md#8-overrides-over-native-swarm-defaults)).
