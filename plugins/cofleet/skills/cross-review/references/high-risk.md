# A change of high risk

`verify` prints why the risk is high. The reasons come from the paths, from `high_risk_paths` in `.cofleet.json` of the target
branch, and from every `--risk high` that was ever said about this work. A path is a reason when a mistake there is one that nobody
can take back, also when the file is deleted. How large a change is plays no part: for that `verify` has its notes
`oversized_pr_warning` and `design_advised`.

## What it needs

| | Who | What counts |
|---|---|---|
| First vote | Claude Code | a blind run, no `--delta` and no `--prompt`; its events show that every changed file was read whole, and which model it was. After one a delta run [is enough](#when-a-delta-run-is-enough) |
| Second vote | `--backend codex`, or the critic of the host, of another family of models that wrote no part of the change | one blind run that covers every changed file, [at this tree or at one before it](#one-look-of-the-second-family) |

The first vote is for exactly the tree of `HEAD`, and for the whole change since it left the target. Neither says that anything was
tested: that is for the required checks of the target branch.

### Who wrote it, and who may approve it

An author is every family that `--author` ever named for this work, and `claude` as soon as `implement` wrote at a file of
the change on this branch. Such a run counts for the branch that it ran on and for no other, in whatever worktree that branch
is by now, until the branch itself is delivered. What other branches bring to the target changes nothing about it. The next
review puts `claude` into its receipt, so from then on the commits tell it too.

- Name `--author claude` yourself when no review has seen the commits yet, and they are on another branch than the run was: a
  renamed one, one that took them over, or none (a detached `HEAD`).
- Of a run from before its branch was recorded, or on a detached `HEAD`, only the worktree is known. It counts there, until
  later work with that file is in the target.

What follows from that:

- **`high`, first approval:** Claude Code may be of the family of an author. What makes it independent is that its session is
  new and knows nothing.
- **`high`, second approval:** a family that wrote nothing. A critic on Gemini does not count for what Gemini wrote while
  Codex can be asked. When no such family is left, its vote counts all the same, and `verify` notes
  `independence: session_only`: tell the user.
- **`routine`:** one blind approval of a family that wrote nothing. Once such a family has read the change blind,
  [a delta run](#when-a-delta-run-is-enough) does for the states after that: its own, or one of Claude Code, also when Claude
  wrote the change. When nobody can be asked but authors, two different families have to approve, both blindly.

A family can be asked when it is Claude Code, the family of the host unless the settings switch it off, or Codex when it is
installed, switched on, and not [taken back](./backends.md#a-no-from-before) by the user.

### When Claude refuses

`refused_by_model` says that the model did not want to look at this change. That is no verdict, and it uses up no `run_cap`.
Do not word the task anew to get past it. For this very tree two blind approvals of the whole change can stand for both votes
then: one of Codex and one of the critic of the host, and not both of families that wrote it. A delta run stands for neither.
`verify` notes `claude_refused_degraded`: say so when you report that the change is ready.

## The way through

1. Commit, and fetch the target.
2. Run the CLI review and the second family, Codex or the critic of the host. They may run side by side, because neither sees
   the other.
3. [Dispute](#when-a-finding-is-disputed) what is no defect while the tree is still the same. Mend the rest, all at once, and
   commit.
4. Now, on the new tree, one `--delta` run of Claude Code. It settles every `high` finding, whoever raised it, and is the first vote.
   A `critical` one of Codex also takes a `--delta` run of Codex ([who closes what](#findings-that-stay-open)).
5. Run the build and the tests of the repository on that tree yourself. No receipt says that you did, so tell the user what you ran.
6. `verify`. Its `next_actions` name whoever is missing, with the `mode` of the run.

All of this goes with `doctor`, `review`, `architect`, `implement`, `verify` and `waive`, using Claude Code as the first
reviewer and either Antigravity's blind critic or optional `--backend codex` (`openai` family, `read_boundary: machine`) as
the second family. Once `verify` exits 0, deliver the branch with `ship` (see the `ship-pr` skill).

Before the CLI spends anything, it looks whether a second approval is possible at all. When the settings switch both the host
(or set it to the family `claude`) and Codex off (and no second-family vote or waiver exists yet), it exits 22 with
`independent_reviewer_unavailable`. Tell the user; do not lower the risk. When the user waives `second_family_missing` for
this tree, or lets one of the two review again, the CLI reviews it all the same.

## One look of the second family

Codex, or the critic of the host without it, reads the change blind once. That look stands as the second vote for every later tree,
in however many rounds, whether it approved or asked for changes: what it found holds by itself until it is settled. It is asked
once more only when

- it raised a `critical` finding. It settles that by its own `--delta` run, and gives no other vote by it;
- any run has said `redesign_required` since its look began, or ever of the very tree of that: the new approach has to be read blind;
- the merge base has moved, as after a rebase. That the target alone went on changes nothing;
- a file that makes the risk high came in that it has not read. Any other file may come in;
- its look does not count: it failed, left a changed file unread, was one of a merged lane, or asked for changes without naming any.

Once the user has [taken Codex back](./backends.md#a-no-from-before), its look counts no more, and the critic of the host has to look.

`verify` notes `second_vote: the one blind look …, at another tree of this work`, and `ship` records its receipt with the delivery.
What that look could not read is no gap of this tree: the run of Claude Code has to read every changed file of it.

## When a delta run is enough

After its blind review a clean delta run of Claude Code is its vote, however much has changed since and in however many rounds: it
still reads every patch whole. All of this has to hold:

- It approves exactly the tree of `HEAD`: every open finding is settled, nothing new blocks, every changed file was read whole, and
  there is no gap, neither a material one that it names nor a file that the snapshot could not show. What the user has waived, or a
  dispute on this tree has shown to be none, counts as settled, so one waiver for its one finding is enough.
- The latest blind review of Claude Code read every changed file, began from the merge base that the change has now, and ended before
  the delta run began. What it found or left open plays no part, and no older one takes its place. That of a merged lane does not
  count: nobody has read blind what the lanes are together.
- No run of any mode or family has said `redesign_required` since that blind review began, or ever of its very tree. What became
  of that finding changes nothing.
- **`routine`:** the blind review that it goes by may also be that of another family that wrote no part of the change, and has to be
  when Claude wrote one. A delta run of Codex counts here too, after its own blind review of what others wrote.
- **`high`:** it is the first vote. The [look of the second family](#one-look-of-the-second-family) is the other one, and each of
  them may be waived by itself.

`verify` then notes `first_vote: delta run …, after the blind review …`, and `ship` records the receipts. A blind approval of the
same tree counts ahead of a delta run and of a look from before.

`review --delta` also runs when nothing was ever found, as after a fix for a failed check alone, while it can still give a vote that is
missing. Without that, and with nothing open, it is refused (`nothing_to_recheck`). One that left a gap or was refused by the
model is no vote, and a blind one is next; one that timed out may be repeated. `next_actions` names the right `mode`.

A delta run and a blind one may go on at the same time for one tree. A second one of the same kind is refused with
`active_review_in_flight`.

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
  `rate_limited`, `api_error` or `refused_by_model` ended do not count there, and exports for the critic neither. All runs
  together, of every kind, are at most three times as many. `review.run_cap` in the settings changes both.
- Four trees with blocking findings, then `rework_cap` holds. It lets go of a tree that has every approval it needs and no
  open finding. Before that no review starts and no snapshot is exported, but for a [dispute](#when-a-finding-is-disputed):
  switch to [architect-implement](../../architect-implement/SKILL.md) (guided by
  [rework.md](../../architect-implement/prompts/rework.md)) to rethink the approach on a read-only `.git`-free snapshot.
- A design by `architect --mode rework` that succeeded lifts `rework_cap` by two trees, by itself. A second one does so again
  once another tree has been held since, and a third one does not: 4, then 6, then 8 trees, and then the user decides. The open
  findings stay open, and `run_cap` is not lifted by it.
- Not counted for `rework_cap` is a tree whose findings were all withdrawn there in a dispute. On a branch that merges lanes, the
  rounds and the runs of a lane that came in by a merge count for neither cap. A finding of a lane that is still open holds the
  merging branch all the same, as `open_blocking`: close it there with a `--delta` run.
- A new branch or an amended commit does not start anew: the runs are found again by tree, patch, branch, and the authors
  and dates of the commits. What the target has already does: once the work is merged, rebased or squashed into it, the
  next change on the same branch has its own count and its own findings. That holds as well for a finding from before the
  branch itself was squashed, when a delta run on what landed has closed it. The same code once more brings the old ones back.
- A waiver of the user for either cap allows one more. It is taken only when the cap is reached.

## What blocks

| Severity | `traced` | `suspected` |
|---|---|---|
| `critical`, `high` | blocks | blocks |
| `medium` | is advice | is advice |
| `minor` | holds nothing | holds nothing |

The severity follows the impact. What nobody can take back is `critical`, also when it is only suspected: lost or corrupted data, a
way around security, authentication or authorization, a leaked secret, a breach of isolation. Real behavioral defects are `high`;
intentional design trade-offs, harmless transitional UI boundaries, and no-behavior-impact wording nits are at most `medium`. The
word of the reviewer counts: the CLI cannot see whether a `high` one should have been `critical`, so look at each `arbitrated` note
yourself.

`verify` lists advice as `advisory: medium, <evidence>: …`, for as long as the tree or the file is as it was. No delta run is
asked about `medium` findings (including legacy receipts written before `medium` became advisory).
Look at each one yourself, and tell the user which you left, and why.

## Findings that stay open

| The delta run says | When it closes the finding |
|---|---|
| `fixed` | when the code was changed since it was found, in its file or elsewhere, and that change is still there |
| `withdrawn` | when the file of the finding was changed since, and still is. Who may close it alone may also take it back when only something else was changed, such as a test that shows them better. On the same code it takes a [dispute](#when-a-finding-is-disputed) |
| `open` | not at all |

Whose word it is counts as well:

| Severity | Who closes it |
|---|---|
| `high` | Claude Code alone, whoever raised it and whoever wrote the change. When Claude cannot be asked or refused this tree, as `critical` |
| `critical` | the family that raised it, or two other families that both say `fixed`. `withdrawn` only the family that raised it |

- **The word of Claude Code on a `high` finding is the last one.** It silences what others say of the same code, before or after it,
  also when it is `open`. That takes a run of the CLI that shows what it read, names its model and is not unsound. A report of the
  host never has that power, whatever family it names. Somebody who finds it `open` in a later state is heard until Claude has looked
  at that one too. The other rules are for `critical` findings, and for `high` ones that Claude has not settled.
- **Every family has one word for a tree, its last.** When they do not agree, the strictest counts: `open` before `withdrawn`
  before `fixed`. Which run ended first plays no part, so two that go on side by side give the same result in either order. A
  status that the CLI does not know is taken for `open`. Of the models of no named family (`other`) each has a word of its own.
- **The latest tree that has a word decides,** by when its runs began. What was said before a state on which somebody still
  found it `open` does not count towards two families any more.
- **What is `open` on the tree of `HEAD` stays so,** also when another tree was looked at later and found `fixed`. Only a new
  word on this very tree, of the family that said `open`, takes that back. The same goes for the bad code of an earlier tree
  that comes back with other commits around it, as after a revert and a rebase.
- **Two families have to be right about the code of now, each of them.** When a later commit takes back what one of the two
  called `fixed`, the finding is open again, also when the other one has looked since.
- **An unsound run closes nothing serious.** That is one with a `material: true` in `not_checked`: the CLI warns with
  `REVIEW_UNSOUND`. When a file is listed as not readable, that keeps only the `critical` and `high` findings in this very file
  open, and no others. What such a run finds itself counts.
- A model that speaks for no named family (`other`) closes nothing, not even what such a one has found: two of them need not
  be the same model.
- These rules are for delta runs since they came in. What an older run has closed stays closed, and the older ones go on
  counting in the order in which their reports came, so a branch that was at work during an update of the plugin goes on as it was.

A file that goes back to the code in which something was found opens the finding again, also when the rest of the change
stays as it is now.

A run of the CLI ended with `token_mismatch` only in older versions, which had the model copy the token of its snapshot. What
such a run found is kept in its receipt, and still holds nothing: nobody knows which code it is about.

### When a finding is disputed

`review --delta --dispute --attach rebuttal.md` asks a reviewer on code that nobody has changed whether a finding is one at all.
[When a finding is wrong](../SKILL.md#when-a-finding-is-wrong) says when to take it. Its words have rules of their own:

- **Only `withdrawn` settles anything,** with a rationale of at least 20 characters. `fixed` and a withdrawal without a reason are
  taken for `open`, and a run with a material gap (`REVIEW_UNSOUND`) withdraws nothing serious.
- **A `high` finding** takes Claude Code alone, also when whoever raised it says `open`. When that was another family, and it has not
  taken the finding back, `verify` notes `arbitrated: f-… (high, raised by …) withdrawn by claude in r-…`. Tell the user.
- **A `critical` one** takes the family that raised it and one more named family that wrote no part of the change. When
  the first cannot be asked on this computer, two such families do. One `open` keeps the finding, whoever said it and however
  many others think otherwise. (`medium` findings are advisory-only and require no dispute.)
- **One round for a finding on a tree.** A reviewer that has answered is refused with `nothing_to_recheck`. A run that failed was
  no answer, and may be repeated.
- **It holds for as long as the code that the finding is about is the same.** When that file is changed later, somebody has to
  look again. An `open` that is said later counts, too.
- A blind review that asked for changes, and whose blocking findings were all withdrawn or waived by the user on its own tree,
  counts as an approval of that tree (`verify` notes `disputed: …` when withdrawn). A `redesign_required` does not.
- A dispute counts for `run_cap` like any other run, and not as a round of rework. What it finds on the way counts.

## What a waiver is, and what it is not

`waive` asks the user in Antigravity through a hook, or at a terminal, where a `y` is enough. That keeps an agent from waiving
by mistake. It is no protection against somebody who wants to get around it: a process that runs as the same user can
open a terminal, or write a receipt itself. What must not get into a branch without a review has to be held by
the server, with branch protection and required checks.

- The hook asks before the command begins, and Antigravity does not start it after a no. It writes and deletes no file, so
  lanes, agents and conversations never get in the way of one another, and each call is asked about anew. The receipt says
  `method: hook` then, and `method: tty` after a `y` at a terminal.
- The hook knows the command by its words, `cofleet.py waive`. The CLI cannot see whether it has asked, and takes the
  conversation of Antigravity for the sign that it did. So write the path and the subcommand out: behind a variable, an alias
  or a script the user would never be asked, and the receipt would say that they were.
- Without a terminal and outside of Antigravity nobody can be asked. The call ends with `confirmation_required`, and prints the
  command for the user.
- `risk_floor` takes the floor away for this one tree. The next commit has it again.
- A `--risk high` that was said with a waiver stays with the work, also when that waiver was for something that an older version
  held and this one does not.
- A waiver of `coverage_gap` is for the gaps of the approvals that are there, and its receipt names each gap with the id of its
  approval. When another approval counts later, as after the risk has risen, its gaps hold, also the same ones. The call names these
  approvals, `waive --hold coverage_gap --review r-ID` with one `--review` for each that `verify` lists: the hook asks before
  the call begins, and nothing else tells which gaps the user has seen. An approval with a gap that came while they were asked
  is not among them, and stops the waiver. At a terminal the gaps stand above the question, so `--review` may be left out, and
  a gap that comes up meanwhile stops it just as well. An approval that comes later, and has a gap itself, holds again.
- `corrupt_receipt` and `active_review_in_flight` cannot be waived, and neither can a secret that would leave with the
  snapshot. A false alarm goes into the allowlist, see [backends.md](./backends.md#secrets).
