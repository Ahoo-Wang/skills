# A change of high risk

`verify` prints why the risk is high. The reasons come from the paths and the size of the diff, from `high_risk_paths` of
the target branch, and from every `--risk high` that was ever said about this work.

## What it needs

| | Who | What counts |
|---|---|---|
| First approval | the CLI | a blind run, no `--delta` and no `--prompt`; its events show that every changed file was read whole, and which model it was |
| Second approval | the critic of the host, or `--backend codex`, of another family of models | a blind run that covers every changed file |
| Gates | the target branch declares them | every gate passed on this tree; when the target has moved, on the merge with it |

Both approvals are for exactly the tree of `HEAD`, and for the whole change since it left the target.

The first reviewer may be of the same family as an author: what makes it independent is that its session is new and knows
nothing. `verify` notes `independence: session_only` when both families wrote parts of the change. For a change of
`routine` risk one approval is enough, but the critic of the host counts there only when its family wrote nothing.

## The way through

1. Commit, and fetch the target.
2. Run the CLI review and the critic of the host. They may run side by side, because neither sees the other.
3. Mend what either has found, all at once, and commit.
4. Now, on the new tree: one `--delta` run for the old findings, one fresh blind run, one fresh export for the critic. A
   finding of the CLI can only be closed by a delta run of the CLI; one of the critic by either. The delta run approves
   nothing, here as for a change of `routine` risk, which needs the fresh blind run too.
5. Run the gates.
6. `verify`.

All of this goes with `doctor`, `review`, `architect`, `implement`, `gate`, `verify`, `waive`, `consent` and
`main-broken`, using Claude Code as the first reviewer and either Antigravity's blind critic or optional `--backend codex`
(`openai` family, `read_boundary: machine`, requiring explicit `consent grant --backend codex`) as the second family. Once
`verify` exits 0, deliver the branch with `scan` and `ship` (see the `ship-pr` skill).

Before the CLI spends anything, it looks whether a second approval is possible at all. When the host is switched off (or
set to the family `claude`) and Codex is not enabled in settings (and no second-family vote or waiver exists yet), it exits
22 with `independent_reviewer_unavailable`. Tell the user; do not lower the risk. When the user waives
`second_family_missing` for this tree, or enables Codex, the CLI reviews it all the same.

## The critic of the host

- Every review begins with a new `--export-view` into a directory that is not there yet, outside of the repository.
- It gets the absolute path and nothing more. What it may read is a matter of Antigravity. The CLI cannot see what it did
  read, so its receipt says `self_report`, and it can never be the first approval.
- Take its answer as it is. When the import says `schema_invalid` or `token_mismatch`, nothing was recorded: ask the same
  critic for an answer of the right form, or export again. Do not mend the answer yourself.
- An export does not use up `run_cap`, but counts for the ceiling of all runs, whether a report comes back or not.
  `active_review_in_flight` holds until its report is imported, or until its 30 minutes are over. The next export or import
  then deletes what is left of the snapshot.
- The import binds the report to the commit that was exported, wherever `HEAD` is by then.

## How often

- Sixteen runs of the CLI for one piece of work, then `review` exits 21 with `run_cap`, also for an export. Runs that
  `rate_limited` or `api_error` ended do not count there, and exports for the critic neither. All runs together, of every
  kind, are at most three times as many. `review.run_cap` in the settings changes both.
- Four trees with blocking findings, then `rework_cap` holds. It lets go of a tree that has every approval it needs and no
  open finding. Before that no review starts and no snapshot is exported: run `swarm.py architect --prompt ...` (guided by
  [architect.md](../prompts/architect.md)) on a read-only `.git`-free snapshot to rethink the approach, then show the
  answer to the user.
- A new branch or an amended commit does not start anew: the runs are found again by tree, patch, branch, and the authors
  and dates of the commits. What the target has already does: once the work is merged, rebased or squashed into it, the
  next change on the same branch has its own count and its own findings. That holds as well for a finding from before the
  branch itself was squashed, when a delta run on what landed has closed it. The same code once more brings the old ones back.
- A waiver of the user for either cap allows one more. It is taken only when the cap is reached.

## Findings that stay open

| The delta run says | When it closes the finding |
|---|---|
| `fixed` | when the code was changed since it was found, in its file or elsewhere, and that change is still there |
| `withdrawn` | when the file of the finding was changed since, and still is; else the user decides |
| `open` | not at all |

A file that goes back to the code in which something was found opens the finding again, also when the rest of the change
stays as it is now.

What a run with `token_mismatch` found is kept in its receipt, and holds nothing: nobody knows which code it is about.

## What a waiver is, and what it is not

`waive` asks the user in Antigravity through a hook, or at a terminal with a short code. That keeps an agent from waiving
by mistake. It is no protection against somebody who wants to get around it: a process that runs as the same user can
write such a ticket, a terminal or a receipt itself. What must not get into a branch without a review has to be held by
the server, with branch protection and required checks.

- What the user confirmed through the hook is good for one minute, for the very command that they saw, and in the repository
  that it was to run in. Any other command that Antigravity runs in the meantime ends it, also one of another agent: then
  ask again. A command that takes its words from a variable is never confirmed.
- `risk_floor` takes the floor away for this one tree. The next commit has it again.
- A waiver of `gates_missing` is for the target as it is now. When that moves they hold again, whether its
  `.ahoo-swarm.json` has changed or not.
- A waiver of `coverage_gap` is for the gaps of the approvals that are there, and its receipt names them. A gap that comes up
  while the user is asked stops it, and an approval that comes later, and has a gap itself, holds again.
- `corrupt_receipt` and `active_review_in_flight` cannot be waived, and neither can a secret that would leave with the
  snapshot. A false alarm goes into the allowlist, see [backends.md](./backends.md#secrets).
