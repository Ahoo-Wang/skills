# A change of high risk

`verify` prints why the risk is high. The reasons come from the paths and the size of the diff, from `high_risk_paths` in
`.cofleet.json` of the target branch, and from every `--risk high` that was ever said about this work.

## What it needs

| | Who | What counts |
|---|---|---|
| First approval | the CLI | a blind run, no `--delta` and no `--prompt`; its events show that every changed file was read whole, and which model it was. After findings a delta run [can be enough](#when-a-delta-run-is-enough) |
| Second approval | `--backend codex`, or the critic of the host, of another family of models that wrote no part of the change | a blind run that covers every changed file; after findings a Codex delta run [can be enough](#when-a-delta-run-is-enough) |
| Gates | the target branch declares them, or [its files speak for them](./workflow.md#gates-that-nobody-declares) | every gate that is for this change by its [`paths`](./workflow.md#declare-the-gates) passed on this tree; when the target has moved, on the merge with it, but for a gate with `paths` that has passed on a tree where all of these are as on that merge |

Both approvals are for exactly the tree of `HEAD`, and for the whole change since it left the target.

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
- **`routine`:** one blind approval of a family that wrote nothing, or after a small fix
  [its delta run](#on-routine-risk-one-after-a-small-fix). When nobody can be asked but authors, two different families have to
  approve, both blindly.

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
4. Now, on the new tree and side by side: one `--delta` run for the old findings, by the family that
   [may close them](#findings-that-stay-open), and one fresh blind review by the second family. When you know already that the
   delta run [will not be enough](#when-a-delta-run-is-enough), start the fresh blind run of the CLI beside it as well.
5. Run `gate`, which takes every gate that is missing.
6. `verify`. When it says `review_missing`, run the blind review by the CLI after all.

All of this goes with `doctor`, `review`, `architect`, `implement`, `gate`, `verify`, `waive` and `main-broken`, using
Claude Code as the first reviewer and either Antigravity's blind critic or optional `--backend codex` (`openai` family,
`read_boundary: machine`) as the second family. Once `verify` exits 0, deliver the branch with `ship` (see the `ship-pr`
skill).

Before the CLI spends anything, it looks whether a second approval is possible at all. When the settings switch both the host
(or set it to the family `claude`) and Codex off (and no second-family vote or waiver exists yet), it exits 22 with
`independent_reviewer_unavailable`. Tell the user; do not lower the risk. When the user waives `second_family_missing` for
this tree, or lets one of the two review again, the CLI reviews it all the same.

## When a delta run is enough

A delta run was told what to look for. Still it reads the whole change, so on `high` risk a clean CLI delta run can stand in
for a blind review by its own family, Claude for the first approval or Codex (`--backend codex --delta`) for the second. That
spares a full blind review after every mended finding. All of this has to hold for each delta vote:

- The delta run is one of the CLI (Claude Code with `tool_exact` for the first vote; Codex with `shell_heuristic` for the
  second vote—Codex never fills the first slot). It approves exactly the tree of `HEAD`: every open finding is settled, nothing
  new blocks, every changed file was read whole, and it names no material gap.
- The other approval is also present on this very tree (whole blind approval, or the other CLI family's eligible delta vote).
  A waiver of `second_family_missing` or `partial_review` does not complete a delta pair.
- That family already has an eligible blind review of this work that read every changed file, began from the same merge base
  as the change does now, left nothing material unchecked, did not say `redesign_required`, and finished before the delta run
  began. Its latest one counts, and no older one takes its place.
- Since that family's latest blind review at most 400 lines of production or risk-ruled files (such as CI, manifests,
  `SKILL.md`, and whatever `high_risk_paths` of the target branch names) have changed, with no binary file among those counted
  paths and no submodule change. Ordinary docs and tests that neither a risk rule nor `high_risk_paths` names are not counted.

**Two delta runs, and no blind one of the final tree,** do only after a small rework: at most 10 of these lines since the blind
review of each of the two. With more, one of the votes has to be a fresh blind review of the whole change. When a blind review
has said `redesign_required` since the older of those two, or two states of the work had findings that block, that has to be
one by the CLI, of Claude or of Codex, and the critic of the host does not do for it.

`verify` then notes `first_vote: delta run …, N production lines after the blind review …` and/or `second_vote: delta run …`,
and `ship` records both receipts. Once one family's delta has closed open findings, the second CLI family may still run
`--delta` to recheck those findings when it has an eligible span and no settling vote on this tree yet. When any condition is
missing, `verify` keeps holding with `review_missing` or `second_family_missing`, and a fresh blind review is required. When a
blind run of a family has approved the tree too, that ordinary blind vote counts ahead of a delta.

A delta run and a blind one may go on at the same time for one tree. A second one of the same kind is refused with
`active_review_in_flight`.

### On routine risk: one, after a small fix

On `routine` risk one clean CLI delta run, of Claude Code or of Codex, is the whole vote when all of this holds:

- Its family wrote no part of the change. An author's delta run approves nothing, also when nobody else can be asked.
- It meets the conditions above for a delta vote: the same tree, every changed file read, nothing open, no material gap, and an
  eligible blind review of its own family to build on.
- At most 10 of the lines that are counted above have changed since that blind review, with no binary file or submodule change
  anywhere in the diff since that review. What is binary shows in the file itself, whatever `.gitattributes` says of it.
- No review of any mode has ever said `redesign_required` of this work. A later look at the same tree does not take that back.
- Only one state of the work was held: by findings that block, or by a delta run that left an old one `open`.

Otherwise, and for every delta run of the host, a fresh blind review is needed. `next_actions` asks for the run with
`mode: "delta"` where it can be the vote, and for a blind one where it cannot, also after a delta run that left a gap.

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
| `withdrawn` | when the file of the finding was changed since, and still is. The family that raised it may also take it back when only something else was changed, such as a test that shows them better. On the same code it takes a [dispute](#when-a-finding-is-disputed) |
| `open` | not at all |

Whose word it is counts as well:

| Severity | Who closes it |
|---|---|
| `critical`, `high` | the family that raised it, or two other families that both say `fixed`. `withdrawn` only the family that raised it |
| `medium` | the family that raised it, or any other that wrote no part of the change |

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
  `REVIEW_UNSOUND`, and the run gives no approval to build on either. When a file is listed as not readable, that keeps only
  the `critical` and `high` findings in this very file open, and no others. What such a run finds itself counts.
- A model that speaks for no named family (`other`) closes nothing, not even what such a one has found: two of them need not
  be the same model.
- These rules are for delta runs since they came in. What an older run has closed stays closed, and the older ones go on
  counting in the order in which their reports came, so a branch that was at work during an update of the plugin goes on as it was.

A file that goes back to the code in which something was found opens the finding again, also when the rest of the change
stays as it is now.

What a run with `token_mismatch` found is kept in its receipt, and holds nothing: nobody knows which code it is about.

### When a finding is disputed

`review --delta --dispute --attach rebuttal.md` asks a reviewer on code that nobody has changed whether a finding is one at all.
[When a finding is wrong](../SKILL.md#when-a-finding-is-wrong) says when to take it. Its words have rules of their own:

- **Only `withdrawn` settles anything,** with a rationale of at least 20 characters. `fixed` and a withdrawal without a reason are
  taken for `open`, and a run with a material gap (`REVIEW_UNSOUND`) withdraws nothing serious.
- **`critical` and `high`** take the family that raised the finding and one more named family that wrote no part of the change. When
  the first cannot be asked on this computer, two such families do. One `open` keeps the finding, whoever said it and however
  many others think otherwise.
- **`medium`** takes the family that raised it, one other named family that wrote no part of the change, or (when no other
  non-author can be asked on this computer) an author family in a fresh session, noted by `verify` as `dispute_session_only`.
- **One round for a finding on a tree.** A reviewer that has answered is refused with `nothing_to_recheck`. A run that failed was
  no answer, and may be repeated.
- **It holds for as long as the code that the finding is about is the same.** When that file is changed later, somebody has to
  look again. An `open` that is said later counts, too.
- A blind review that asked for changes, and whose findings were all withdrawn on its own tree, counts as an approval of that
  tree, and `verify` notes `disputed: …`. A `redesign_required` does not, and a waiver of the user makes none of it either.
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
- A waiver of `gates_missing` (including `--gate '*'`) is for the target and the gates as they are now. It survives
  target-branch movement only when `merge_base` and the gates (`config_oid`: `.cofleet.json`, or what was found) are unchanged and
  the new target commits touch none of this change's files; overlapping drift, rewritten history, or a gate-config change ends
  it. One exception: a `'*'` waiver given because no gate's `paths` matched covers no gate by its name. Once the target has moved into the
  [`paths`](./workflow.md#declare-the-gates) of one, or every gate is wanted because the target is marked as broken, such a gate has to
  pass on the merge, or be waived by its name.
- A waiver of `coverage_gap` is for the gaps of the approvals that are there, and its receipt names each gap with the id of its
  approval. When another approval counts later, as after the risk has risen, its gaps hold, also the same ones. The call names these
  approvals, `waive --hold coverage_gap --review r-ID` with one `--review` for each that `verify` lists: the hook asks before
  the call begins, and nothing else tells which gaps the user has seen. An approval with a gap that came while they were asked
  is not among them, and stops the waiver. At a terminal the gaps stand above the question, so `--review` may be left out, and
  a gap that comes up meanwhile stops it just as well. An approval that comes later, and has a gap itself, holds again.
- `corrupt_receipt` and `active_review_in_flight` cannot be waived, and neither can a secret that would leave with the
  snapshot. A false alarm goes into the allowlist, see [backends.md](./backends.md#secrets).
