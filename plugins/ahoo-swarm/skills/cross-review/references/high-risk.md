# A change of high risk

`verify` prints why the risk is high. The reasons come from the paths and the size of the diff, from `high_risk_paths` of
the target branch and of `repos.json`, and from every `--risk high` that was ever said about this work.

## What it needs

| | Who | What counts |
|---|---|---|
| First approval | the CLI | a blind run, no `--delta` and no `--prompt`; its events show that every changed file was read whole, and which model it was. After findings a delta run [can be enough](#when-a-delta-run-is-enough) |
| Second approval | the critic of the host, or `--backend codex`, of another family of models | a blind run that covers every changed file; after findings a Codex delta run [can be enough](#when-a-delta-run-is-enough) |
| Gates | the target branch declares them, or [the user for this computer](./workflow.md#gates-of-this-computer) | every gate passed on this tree; when the target has moved, on the merge with it |

Both approvals are for exactly the tree of `HEAD`, and for the whole change since it left the target.

The first reviewer may be of the same family as an author: what makes it independent is that its session is new and knows
nothing. `verify` notes `independence: session_only` when both families wrote parts of the change. For a change of
`routine` risk one approval is enough, but the critic of the host counts there only when its family wrote nothing.

## The way through

1. Commit, and fetch the target.
2. Run the CLI review and the critic of the host. They may run side by side, because neither sees the other.
3. Mend what either has found, all at once, and commit.
4. Now, on the new tree and side by side: one `--delta` run for the old findings, and one fresh export for the critic. A
   finding of the CLI can only be closed by a delta run of the CLI; one of the critic by either. When you know already that
   the delta run [will not be enough](#when-a-delta-run-is-enough), start the fresh blind run of the CLI beside it as well.
5. Run `gate`, which takes every gate that is missing.
6. `verify`. When it says `review_missing`, run the blind review by the CLI after all.

All of this goes with `doctor`, `review`, `architect`, `implement`, `gate`, `verify`, `waive`, `consent` and
`main-broken`, using Claude Code as the first reviewer and either Antigravity's blind critic or optional `--backend codex`
(`openai` family, `read_boundary: machine`, requiring explicit `consent grant --backend codex`) as the second family. Once
`verify` exits 0, deliver the branch with `ship` (see the `ship-pr` skill).

Before the CLI spends anything, it looks whether a second approval is possible at all. When the host is switched off (or
set to the family `claude`) and Codex is not enabled in settings (and no second-family vote or waiver exists yet), it exits
22 with `independent_reviewer_unavailable`. Tell the user; do not lower the risk. When the user waives
`second_family_missing` for this tree, or enables Codex, the CLI reviews it all the same.

## When a delta run is enough

A delta run was told what to look for. Still it reads the whole change, so on `high` risk a clean CLI delta run can stand in
for a blind review by its own family—Claude for the first approval, Codex (`--backend codex --delta`) for the second, or both
together—without a full blind re-review after every mended finding. All of this has to hold for each delta vote:

- The delta run is one of the CLI (Claude Code with `tool_exact` for the first vote; Codex with `shell_heuristic` and active
  Codex consent for the second vote—Codex never fills the first slot). It approves exactly the tree of `HEAD`: every open
  finding is settled, nothing new blocks, every changed file was read whole, and it names no material gap.
- The other approval is also present on this very tree (whole blind approval, or the other CLI family's eligible delta vote).
  A waiver of `second_family_missing` or `partial_review` does not complete a delta pair. When both votes are deltas, no blind
  review from any source may have returned `redesign_required` since the older anchor.
- That family already has an eligible blind review of this work that read every changed file, began from the same merge base
  as the change does now, and did not say `redesign_required`.
- Since that family's latest blind review at most 400 lines of production or risk-ruled files (such as CI, manifests, or
  `SKILL.md`) have changed, with no binary file among those counted paths and no submodule change. Ordinary docs and tests
  not matched by risk rules are not counted.

`verify` then notes `first_vote: delta run …, N production lines after the blind review …` and/or `second_vote: delta run …`,
and `ship` records both receipts. Once one family's delta has closed open findings, the second CLI family may still run
`--delta` to recheck those findings when it has an eligible span and no settling vote on this tree yet. When any condition is
missing, `verify` keeps holding with `review_missing` or `second_family_missing`, and a fresh blind review is required. When a
blind run of a family has approved the tree too, that ordinary blind vote counts ahead of a delta.

A delta run and a blind one may go on at the same time for one tree. A second one of the same kind is refused with
`active_review_in_flight`. For a change of `routine` risk a delta run approves nothing, whatever it says.

## The critic of the host

- Every review begins with a new export. `--export-view` alone puts it into a directory of the CLI, and prints that. When the
  critic cannot read there, name a directory behind it, that is not there yet and lies outside of the repository.
- It gets the absolute path and nothing more. What it may read is a matter of Antigravity. The CLI cannot see what it did
  read, so its receipt says `self_report`, and it can never be the first approval.
- `--import-host-report FILE` finds the export by the token in the report. `--run` names it all the same, and is refused when
  the token says otherwise. A report whose token belongs to no export of this repository ends with `token_mismatch`.
- An import needs `--host-model`, `--host-family` or both, and is refused without: nobody but you knows what the critic ran on.
  With the model alone the family is `host.family` of the settings, `gemini` by default. When the name of the model speaks for
  another one, the import is refused until you say which it is. A critic on a Claude model is no second family beside
  Claude Code: say `claude`, and get the second approval elsewhere.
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
  open finding. Before that no review starts and no snapshot is exported: switch to
  [architect-implement](../../architect-implement/SKILL.md) (guided by
  [rework.md](../../architect-implement/prompts/rework.md)) to rethink the approach on a read-only `.git`-free snapshot,
  then show the answer to the user.
- A new branch or an amended commit does not start anew: the runs are found again by tree, patch, branch, and the authors
  and dates of the commits. What the target has already does: once the work is merged, rebased or squashed into it, the
  next change on the same branch has its own count and its own findings. That holds as well for a finding from before the
  branch itself was squashed, when a delta run on what landed has closed it. The same code once more brings the old ones back.
- A waiver of the user for either cap allows one more. It is taken only when the cap is reached.

## What blocks

| Severity | `traced` | `suspected` |
|---|---|---|
| `critical`, `high` | blocks | blocks |
| `medium` | blocks | is advice |
| `minor` | holds nothing | holds nothing |

The severity follows the impact: lost data, holes in authorization, leaked secrets, a way around isolation and corruption by
concurrency are at least `high`, also when they are only suspected.

`verify` lists advice as `advisory: medium, suspected: …`, for as long as the tree or the file is as it was. No delta run is
asked about it. Look at each one yourself, and tell the user which you left, and why.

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
write such a ticket, a terminal, a receipt or `repos.json` itself. What must not get into a branch without a review has to
be held by the server, with branch protection and required checks.

- What the user confirmed through the hook is good for one hour, for the very command that they saw, and in the repository
  that it was to run in. Any other command that Antigravity runs in the meantime ends it, also one of another agent or in
  another conversation or repository. So run the confirmed command alone, with no command beside it, and ask again when it
  ends with `confirmation_required`. A command that takes its words from a variable is never confirmed.
- The hook writes its ticket before the user answers, and does not learn of a no. A prompt that was refused or abandoned
  leaves the ticket until Antigravity runs any other command, or the hour is over. Until then the same command, run in the
  same repository outside of Antigravity, would pass: after a no, run it in no other way.
- `risk_floor` takes the floor away for this one tree. The next commit has it again.
- A waiver of `gates_missing` (including `--gate '*'`) is for the target and the gates as they are now. It survives
  target-branch movement only when `merge_base` and the gate configuration (`config_oid` / `repos.json`) are unchanged and
  the new target commits touch none of this change's files; overlapping drift, rewritten history, or a gate-config change ends
  it.
- A waiver of `coverage_gap` is for the gaps of the approvals that are there, and its receipt names them. A gap that comes up
  while the user is asked stops it, and an approval that comes later, and has a gap itself, holds again.
- `corrupt_receipt` and `active_review_in_flight` cannot be waived, and neither can a secret that would leave with the
  snapshot. A false alarm goes into the allowlist, see [backends.md](./backends.md#secrets).
