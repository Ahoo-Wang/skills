---
name: cross-review
description: >-
  Have a committed change reviewed blind by a fresh Claude Code session and by Antigravity's own critic, and see what still
  holds it before it is pushed. Use for "review my branch", "is this ready to push", "cross-model review", "check whether
  the findings are fixed", "run the gate", and before any push of a branch that others will rely on. Not for reviewing a
  change that is not committed, for style alone, or for pushing and opening pull requests.
---

# Cross-model blind review

`swarm.py` exports the committed change as a snapshot without a repository, gives it to a reviewer who knows nothing of
its author, and writes down what came of it. `verify` then says from these receipts whether the change may go out.
A receipt speaks for exactly one tree: after any further commit the change needs its approval anew.

## The command

The CLI lies in this plugin, two directories above this file: `../../cli/swarm.py`. Resolve that to an absolute path once,
and write the **literal path** into every command:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py doctor
```

No variable, no alias and no wrapper script: `waive` and `consent` are confirmed by a hook that compares the text of the
command with what runs. The subcommand comes right after `swarm.py`. Python 3.9 and git 2.39 are enough. Run it from
within the repository.

The last line on stdout is always `AHOO_SWARM_DONE {"command":…,"outcome":…,"retryable":…,"exit":…,"receipt":…}`. Go by
its `exit` and `outcome`, not by the prose above it. Why something was refused stands on stderr as
`ahoo-swarm: error[CODE]: …`.

This plugin has the unified CLI commands `doctor`, `review`, `architect`, `implement`, `gate`, `verify`, `waive`,
`consent`, `main-broken`, `scan`, `ship`, `outcome`, `migrate`, and `retro`, with Claude Code as the primary backend and
an optional review-only Codex (`--backend codex`) second-family backend. Use the `ship-pr` skill for `scan`, `ship`,
`outcome`, `migrate`, and `retro`.

## Pick the mode

| The situation | What to do |
|---|---|
| Any change, low risk | [Routine review](#routine-review) |
| `verify` says `risk: high`, or you know it is | [High-risk review](#high-risk-review) |
| A review found something, and it was mended | [After findings](#after-findings) |
| "May I push this?" | `verify`, then [Reading holds](#reading-holds) |
| `redesign_required`, or `rework_cap` holds | Stop mending, and see [When mending does not end](#when-mending-does-not-end) |

The risk is `routine` or `high`. The CLI takes it from the paths and the size of the diff: CI, build files, lock files,
infrastructure, plugins and skills, security, migrations, locks, more than 400 changed lines, and more. `--risk high`
raises it; nothing but a waiver of the user lowers it.

## Before the first run

1. `doctor` says what is missing. It writes nothing and sends no code. `doctor --live` also asks for the quota.
2. Without `~/.config/ahoo-swarm/config.json` a review exits 78. Ask the user which way Claude Code is paid for on this
   computer, and write the file with that `mode`. Never guess it: it decides where the code goes.
   [backends.md](./references/backends.md) has the four modes.
3. The first review of a repository exits 78 with `consent_required`: the whole tree of the commit goes to the provider,
   not only the diff. Tell the user so, and run this only when they agree. Antigravity then asks them once more:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py consent grant
```

The yes of the user is good for this one command, in this repository, and for one minute. Whatever command is run next
ends it. So run `consent` and `waive` by themselves, and nothing beside them.

## Routine review

1. Commit. The snapshot comes from `HEAD`, and what is not committed is not reviewed.
2. Fetch the target branch, so that the change is measured against what is there. The CLI itself never fetches.
3. Run the review, with everybody who wrote a part of the change:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py review --author gemini --task task.md
```

- `--author` is `claude`, `gemini`, `openai`, `human` or `other`, once for each. Name a family also when it wrote only the
  tests. When you do not know, ask.
- `--task` and `--contract` take what the change should do, in the words of whoever wanted it. Leave out your own
  reasoning, your doubts, and what an earlier review found: with it the review is not blind.
- `--base REF` when the change does not go to the default branch of `origin`.
- It takes minutes, and may take up to 45 of them. Start it in the background, and wait for the DONE line. Do not start a
  second one for the same tree, and do not end it yourself: one that hangs ends by itself. `--timeout` can only raise the
  limit of the settings, never lower it.

Exit 0 is an approval only after a blind review: the call had no `--delta`, no `--prompt` and no `--export-view`, and the
`outcome` is `approved`. The import of a report counts as the export that it belongs to. After any other call exit 0 says that
the call did its work, and `verify` says what holds the change. Exit 10 means findings, and anything else is no verdict at all.

An approval may still have gaps: files that nobody could read, or something that the reviewer could not judge. Then stderr
warns of `material coverage gap(s)`, `coverage_gaps` in the output of `--json` is their number, and `verify` holds the change
with `coverage_gap`. Tell the user at once, before the change is taken for done.

## High-risk review

It takes two blind approvals of the same tree, from two families of models, and gates that ran. The order is up to you,
and [high-risk.md](./references/high-risk.md) has the whole way with its exceptions:

1. The CLI review, as above.
2. Antigravity's own blind critic, on a snapshot of its own:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py review --author gemini --export-view /abs/new-directory
```

   Start the subagent `blind-critic` with the absolute path that this prints, and with nothing else: no summary, no hint,
   no finding. Save its answer unchanged, then:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py review --import-host-report report.json --run s-0123456789abcdef --host-family gemini --host-model NAME
```

   `--host-family` is the family of the model that the critic ran on. The report has to come within 30 minutes.
3. The gates of the target branch, see [Gates](#gates).

## After findings

A finding is open until something closes it. A new review that does not mention it does not close it.

1. Read each finding, and follow its counterexample in the code before you believe it. When it is wrong, do not argue it
   away: the delta run or the user decides.
2. Mend the cause, look for the same defect elsewhere, and commit. One commit for all of them is better than one each,
   because every new tree needs its approval anew.
3. Have the findings checked. This is refused while the code is the same as when they were found:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py review --author gemini --delta
```

4. Then have the same tree reviewed blind once more, whatever its risk: `review` without `--delta`, and for a change of
   high risk a fresh critic as well. A delta run was told what to look for. It settles findings, and approves nothing.

`minor` findings hold nothing. Say which of them you left, and why.

### When mending does not end

After `redesign_required`, or when `rework_cap` holds, the next small fix is not the answer. While `rework_cap` holds, the
CLI starts no review and exports no snapshot either.

1. Run `architect` on a read-only `.git`-free snapshot with a prompt file (using [architect.md](./prompts/architect.md) as
   a guide):

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py architect --prompt design-question.md --base main --json
```

   `architect` runs Claude Code strictly read-only (`Read`, `Grep`, `Glob`, `--restricted`, `--safe-mode`,
   `--no-session-persistence`) after a pre-disclosure secret scan, saves the markdown output, and writes an immutable
   `architect` receipt. It never mutates the worktree and approves nothing.
2. Show the user the answer, and let them choose the approach.
3. For contract-scoped implementation or high-risk rework (instead of unassisted hand-patching), run `implement`:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py implement --contract contract.json --prompt task.md -C /abs/repo --json
```

   - `--contract` is JSON declaring `allowed_paths` (and optional `forbidden_paths` as exact paths or `dir/` prefixes, plus
     optional data-only `requested_operations`: `delete`, `rename`, `chmod` `"0644"`/`"0755"` only — never shell commands).
   - The CLI automatically prepends the contract's `allowed_paths`, `forbidden_paths`, and the fenced ```` ```ahoo-swarm-ops ````
     JSON block format to the prompt sent to Claude Code so the model always knows its exact boundaries and how to request
     file deletions, renames, or mode changes without Bash.
   - Claude Code runs with `--permission-mode acceptEdits` and `--tools Read,Grep,Glob,Edit,Write` (no Bash), default
     timeout 3600s with a 15m idle watchdog. Post-run scope verification always runs, even on timeout, recording
     `scope_violated` and `violating_paths` independently; any scope or isolation violation forces `retryable: false` and
     blocks subsequent runs until violating dirty paths are cleaned.
   - For legitimate 60m+ tasks, continue a clean timed-out run up to 3 times with `--continue-run <run_id>` (never for
     blind `review`).
4. Commit the redesign. When `rework_cap` holds it too, the user may allow one more round with this command:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py waive --hold rework_cap --reason "redesigned: one writer instead of two"
```

5. Go on as [after findings](#after-findings): the old findings are still open.

## Gates

A gate is a command that the **target branch** declares in `.ahoo-swarm.json`. What the change itself writes into that file
counts only once it is merged.

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py gate --id unit
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py gate --id unit --merged
```

The first tests the tree of `HEAD` where it lies, and wants a clean worktree. The second tests the merge with the target in
a temporary clone, where ignored files such as `node_modules` are missing. A target may declare a command of its own for that,
[`merged_argv`](./references/workflow.md#on-the-merge). Take `--merged` when the target has moved. When both ran, the merged
one decides. A command of your own behind `--` is recorded, but satisfies no gate.

[workflow.md](./references/workflow.md) shows how to declare gates, and how to run reviews and gates side by side.

## Reading holds

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py verify
```

Exit 0 means that nothing holds the change. Exit 20 lists all holds at once; deal with them from the top.

| Hold | What to do |
|---|---|
| `corrupt_receipt` | Show the user the file that it names. Nothing else helps, and nothing waives it |
| `active_review_in_flight` | Wait, or import the report of the critic |
| `main_broken` | The target is marked as broken. Mend it there first |
| `open_blocking` | [After findings](#after-findings) |
| `partial_review` | The change began elsewhere when it was approved. Review it again |
| `review_missing` | Run a blind review of this very tree, also after a delta run |
| `second_family_missing` | Export a snapshot for the blind critic, or run `review --backend codex` |
| `coverage_gap` | Something could not be read or judged: look at it yourself, and tell the user what it is |
| `gates_missing` | Run the gates that it names. With `no_base_gates` the target declares none: ask the user, who can waive that with `--gate '*'` |
| `rework_cap` | Four states of this work had blocking findings. [When mending does not end](#when-mending-does-not-end) |

`main-broken arm --reason "…"` tells everybody who works in this repository on this computer that the target is broken,
and `main-broken clear --reason "…"` takes it back.

What the user wants to let go all the same, the user waives. Show them the hold and what it means first:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py waive --hold coverage_gap --reason "the logo was looked at by hand"
```

A waiver is for this one tree, and only for what holds it now. `open_blocking` takes `--finding f-…`, and `gates_missing`
takes `--gate ID`, or `--gate '*'` for `no_base_gates`: with the quotes, or the shell puts the names of files there. A waiver
of a gate ends when the target moves. One of `coverage_gap` is for the gaps that `verify` names, and ends with a later
approval that has a gap itself. When another gap comes up while the user is asked, nothing is waived: show it to them, and
ask again.

## Never do

- Never run `waive` or `consent grant` on your own account, and never word the reason so that it hides something.
- Never work around `confirmation_required`. Give the user the command that it prints.
- Never edit, delete or write a receipt, a ticket or the report of a critic.
- Never tell a reviewer who wrote the change, what you think of it, or that it "only needs a quick look".
- Never repeat a review of the same tree until one approves. Open findings stay, and the runs are counted.
- Never call an exit other than 0 an approval, nor the exit 0 of anything but a blind review. Say what was not reviewed.

## When this skill is wrong

When a flag of `claude` or a command here does something else than this text says, go by `doctor` and by what the CLI
prints, and say so. If the plugin `ahoo-swarm` is up to date, offer to report it for the user: an issue titled
`[Skill] cross-review: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml,
with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
