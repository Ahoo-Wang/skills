---
name: cross-review
description: >-
  Have a committed change reviewed blind according to risk (one non-author vote on routine, two families on high), and see what still
  holds it before it is pushed. Use for "review my branch", "is this ready to push", "cross-model review", "check whether
  the findings are fixed", and before any push of a branch that others will rely on. Not for reviewing a change that is not
  committed, for style alone, for running tests, or for pushing and opening pull requests.
---

# Cross-model blind review

`cofleet.py` exports the committed change as a snapshot without a repository, gives it to a reviewer who knows nothing of
its author, and writes down what came of it. `verify` then says from these receipts whether the change may go out.
A receipt speaks for exactly one tree: after any further commit the change needs its approval anew.

## The command

The CLI lies in this plugin, two directories above this file: `../../cli/cofleet.py`. Resolve that to an absolute path once,
and write the **literal path** into every command:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py doctor
```

No variable, no alias and no wrapper script: a hook reads `waive` as it is written, and asks the user about that. The
subcommand comes right after `cofleet.py`. Python 3.9 and git 2.39 are enough. Run it from within the repository; `verify` and
`waive` also take `-C /abs/worktree` for another one.

The last line on stdout is always `COFLEET_DONE {"command":…,"outcome":…,"retryable":…,"exit":…,"receipt":…}`. Go by
its `exit` and `outcome`, not by the prose above it. Why something was refused stands on stderr as
`cofleet: error[CODE]: …`.

Unified CLI commands: `doctor`, `review`, `architect`, `implement`, `verify`, `waive`, `status`, `scan`, `ship`, `outcome`,
`retro` (Claude Code primary; optional review-only `--backend codex`). Use `architect-implement` for design/implementation, `multi-lane-swarm` for `/swarm` lanes, and `ship-pr` for `scan`/`ship`/`outcome`/`retro`.

## Pick the mode

| The situation | What to do |
|---|---|
| Any change, low risk | [Routine review](#routine-review) |
| `verify` says `risk: high`, or you know it is | [High-risk review](#high-risk-review) |
| A review found something, and it was mended | [After findings](#after-findings) |
| A **blocking** finding is wrong, or out of scope | One [dispute round](#when-a-finding-is-wrong) on the same tree, and no patch for it |
| "May I push this?", or "what is next?" | `verify --json`, then [Reading holds](#reading-holds) |
| `redesign_required`, or `rework_cap` holds | Stop mending, and see [When mending does not end](#when-mending-does-not-end) |

The risk is `routine` or `high`. The CLI takes it from the paths, by what nobody can take back: CI, build and lock files,
infrastructure, hooks, security, migrations, schemas, locks. Neither size nor a skill or prompt makes a change `high`, unless
`.cofleet.json` names it. `--risk high` raises it; only a waiver of the user lowers it.

Who does what, when nothing else is said:

- **Risk sets the vote count:** `routine` needs one non-author vote, `high` two families. `verify --json`'s `next_actions`
  names who to ask; start no extra reviewer.
- **Claude Code** (Opus 5.6, `xhigh`) is first, and settles all that is not `critical`. **Codex** (`gpt-6.3-astra`, `xhigh`)
  reads a change blind once: as the second family, or for Claude's code.
- **Host (you):** run builds, tests, red-before-fix, and a quick consumer sweep—reviewers only read, and the CLI runs no tests.
- **`blind-critic`:** off-board subagent (`invoke_subagent`) on a snapshot; third view, or second family without Codex.

## Before the first run

Nothing has to be set up. Claude Code and Codex sign in, are paid for and find their server as they do when the user starts
them. That is between the user and these programs: ask nothing about it, and write no settings for it.

- `doctor` says what is missing. It writes nothing and sends no code. `doctor --live` also asks for the quota.
- When a program is not signed in, its own message says so. Hand that on: only the user can sign in.
- A review sends the whole tree of the commit to the model, and not only the diff. Files that look like a secret stay here:
  [Secrets](./references/backends.md#secrets).

[backends.md](./references/backends.md) has the few settings that there are, and none of them is needed.

## Routine review

1. Commit. The snapshot comes from `HEAD`, and what is not committed is not reviewed.
2. Fetch the target branch, so that the change is measured against what is there. The CLI itself never fetches.
3. Run the review, with everybody who wrote a part of the change:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py review --author gemini --task task.md
```

- `--author` is `claude`, `gemini`, `openai`, `human` or `other`, once for each. Name a family also when it wrote only the
  tests. When you do not know, ask. What `implement` wrote on a branch counts as `claude` for that branch, in any worktree and
  whether you name it or not, until the branch is delivered. [When you have to name it](./references/high-risk.md#who-wrote-it-and-who-may-approve-it).
- The approval has to come from a family that wrote no part of the change. When Claude did, take `--backend codex` or the
  [critic of the host](#high-risk-review) for it. Only when no other family can be asked on this computer, the blind
  approvals of two different families do.
- `--task` and `--contract` take what the change should do, in the words of whoever wanted it. Write them in English
  (translate for the user only in chat), and leave out your own reasoning, your doubts, and what an earlier review found:
  with it the review is not blind.
- `--base REF` when the change does not go to the default branch of `origin`, as a lane that stands on another branch. Then pass
  the same `REF` on every call of `review`, `verify`, `waive` and `ship`. When you forget it, the note `base_ref_mismatch` names the one
  that the last receipt of this branch was for: without it, findings and runs of the branch below count as yours.
- It takes minutes, and may take up to 45 of them. Start it in the background, and wait for the DONE line. Do not start a
  second one for the same tree, and do not end it yourself: one that hangs ends by itself. `--timeout` can only raise the
  limit of the settings, never lower it.

Exit 0 is by itself an approval only after a blind review: the call had no `--delta`, no `--prompt` and no `--export-view`, and the
`outcome` is `approved`. The import of a report counts as the export that it belongs to. After any other call exit 0 says that
the call did its work, and `verify` says what holds the change. Exit 10 means findings, and anything else is no verdict at all.

`critical` and `high` findings always block. `medium` (traced or suspected) and `minor` are advisory and never block: a review
with nothing heavier ends as `approved`. `verify` lists `advisory: medium, …` and omits `minor`; fix `medium` items in the next
needed commit or a follow-up (never commit on an approved tree solely for a `medium` or `minor`). Keep non-blocking `minor`
notes in receipts, mention them to the user only when actionable or materially affecting a decision or residual risk, and never
ask for a waiver for a `minor`.

An approval may still have unreadable-file gaps (`coverage_gap` hold): files that the snapshot could not show as text. Reviewer-
declared `not_checked` (`material: true`) surfaces are emitted as `not_checked_material` notes rather than holding delivery
(though such a run still closes no serious finding and never counts as a delta vote). A picture or a font that is what its name
says, a file that the change deletes, and a long line in a document are no gap. A snapshot of a test, an SVG, a minified file
and a long line in `AGENTS.md` or a skill still are when nobody could read them. That a reviewer ran no test is none either:
it can only read, and CI does that.

## High-risk review

It takes the vote of Claude Code and one blind look of a second family, which stands from then on. [After a fix](#after-findings)
one clean `--delta` run of Claude Code is enough. The second family wrote no part of the change, for as long as such a one can
be asked: when Gemini wrote it, take `--backend codex` and not a critic on Gemini. The order is up to you, and
[high-risk.md](./references/high-risk.md) has the whole way:

1. The CLI review, as above.
2. Antigravity's own blind critic, on a snapshot of its own:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py review --author gemini --export-view
```

   This prints the directory of the snapshot, and the whole command for the way back. Start the subagent `blind-critic`
   with that absolute path, and with nothing else: no summary, no hint, no finding. Save its answer unchanged as
   `report.json` in that directory, then:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py review --import-host-report /abs/view/report.json --host-model "NAME"
```

   `NAME` is the model that the critic really ran on, and it runs on yours: write what you run on, and never guess it. When
   that is no Gemini model, add its family, such as `--host-family claude`. Without either of the two flags the import is
   refused. The token in the report says which export it belongs to, so `--run` can be left out. The report has to come
   within 30 minutes.

## After findings

A finding is open until something closes it. A new review that does not mention it does not close it.

1. Read each finding, and follow its counterexample before believing it. Already-`minor` notes never block (never dispute
   them, and mention them to the user only if actionable). If a **blocking** finding (`open_blocking`) is wrong or
   `out_of_contract`, do not patch for it: [dispute it](#when-a-finding-is-wrong) on the same tree before committing.
2. Mend the cause of the rest, look for the same defect elsewhere, and commit. One commit for all of them is better than one
   each, because every new tree needs its approval anew.
3. Have the findings checked. This is refused while the code is the same as when they were found. After a fix for a failed check
   alone the same call is for the vote, and needs no finding:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py review --author gemini --delta
```

   Claude Code settles each `high` finding, whoever raised it. A `critical` one is closed by the family that raised it, or by
   two others together, while nobody says `open` of the same tree: [who closes what](./references/high-risk.md#findings-that-stay-open).
   When the CLI prints `REVIEW_UNSOUND`, the run left something material unchecked, and closes neither.

4. That one run is the vote for the new tree as well, however much was mended and in however many rounds
   ([all conditions](./references/high-risk.md#when-a-delta-run-is-enough)). On `routine` it does alone, also for what Claude
   wrote once another family has read that blind. On `high` it stands beside the blind look of the second family. Codex or the
   critic looks again only after `redesign_required` or a rebase, when a file of high risk came in that it has not read, or by
   `--delta` at a `critical` finding of its own.

`verify` says whether that was enough. When it still says `review_missing` or `second_family_missing`, run what its
`next_actions` name.

### When a finding is wrong

A finding cites an invariant that the change breaks (task, contract, repository redline, or code/doc promise). Style taste,
advisory/no-fence bypass, same-user local files, untouched pre-existing defects not worsened here, and extreme `>= 2`-condition
edge cases outside task/contract/repo promises are `out_of_contract` (dropped silently with a one-clause summary trace, never
blocking, no waiver; see [prompts/review.md](./prompts/review.md) for the always-blocking non-exemptions).

When a reviewer blocks with something like that, or with a case that does not fail, ask for **one dispute round on the same
tree**. No commit is needed; pass the same `--task`/`--contract` if the review had one (otherwise omit it):

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py review --author gemini --delta --dispute --attach rebuttal.md
```

- `rebuttal.md` (in English) cites the code or documented boundary that refutes each finding: only checkable facts, never
  author, round, or remaining work. The reviewer takes it as a claim.
- At a `critical` finding ask the raiser and a second family (`--backend codex`, or `--export-view` for the critic) in parallel.

| Severity | What settles it as `withdrawn` |
|---|---|
| `high` | Claude Code alone, also against the raiser. `verify` then notes `arbitrated: …`: tell the user |
| `critical` | the raiser **and** one non-author (two non-authors when the raiser cannot be asked here) |

- An `open` on a `critical` finding, or of Claude Code on a `high` one, is never outvoted. Then mend it, or take it to the
  user as a [`DECISION`](../architect-implement/SKILL.md#when-to-ask-the-user).
- `fixed` closes nothing on code that nobody has changed, and neither does a withdrawal without a reason of 20 characters.
- There is one round for a finding on a tree: whoever has answered is not asked again until the code is another one.
- When all that a blind review found is withdrawn on its very tree, that review counts as an approval, and the tree does not
  count for `rework_cap`. No empty commit is needed. A `redesign_required` never becomes an approval in this way.

**Stop early.** Dispute at once when a **blocking** finding is untouched or out of scope, and after one patch round when the
same boundary recurs (`minor` `out_of_contract` items are exempt; never dispute them): for untouched and repeated cases,
`next_actions` puts `run_dispute_round` (`early_stop`) before `fix_findings`, avoiding three rounds of patches against a
non-finding. Separately, when Claude R1 already approved the tree and Codex R1 raises only a design trade-off, transitional
boundary, or literal task-wording `high`, choose the optional Claude `--delta --dispute` arbitration directly before patching
even when `next_actions` does not mark `early_stop`.

### When mending does not end

Three rules keep a change from going in circles:

1. **The third fix for the same cause takes the premise away.** Delete or replace what keeps failing, and guard it no further.
2. **From the second round on,** a fix with more than 100 net lines of production code, or with a new parser, grammar or table
   of options, is `redesign_required`, also when every single finding is `fixed`.
3. **Stop the line** after four states with findings that block (`rework_cap`), or when more than 15% of a file that was just
   reworked is written anew. `verify` warns before that (`stop_the_line: 2/4`, `3/4`). While `rework_cap` holds, the CLI starts
   no review and exports no snapshot, but for a dispute.

To rethink the approach:

1. Switch to [architect-implement](../architect-implement/SKILL.md#rework-redesign---mode-rework) and have
   `architect --mode rework` diagnose the causes on a read-only snapshot. Its first question is what can be deleted or replaced.
2. Such a design lifts `rework_cap` by two states by itself, and that twice for one piece of work: 4, then 6, then 8. Nothing has
   to be waived for it. After that only the user can go on, and `next_actions` says `escalate_human`.
3. Commit the redesign, and go on as [after findings](#after-findings): the old findings are still open.

## Reading holds

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py verify
```

Exit 0 means that the reviews of this tree are complete and nothing holds it, and nothing else means that. Exit 20 lists all
holds at once.

**Exit 0 does not mean that anything was tested.** The CLI runs no tests. Run the fast ones of what you touch while you mend, and
the build and the tests of the repository once on the final commit. Whether the merge with the target passes, only the
required checks of its CI say. When you report that a change is ready, say what you ran, and when the target requires no
checks, say that nothing holds it to a test.

`verify --json` lists `next_actions` by the same receipts and rules: follow it after a break instead of memory. Independent
steps run [side by side](./references/workflow.md#side-by-side) when quota and `run_cap` allow, except `fix_findings`.
`command` follows `cofleet.py` (fill in `<…>`); `optional` may be skipped. `ready_to_ship` repeats exit 0: re-run `verify`
before `ship`. [workflow.md](./references/workflow.md) also has what a repository can declare in `.cofleet.json`.

| Hold | What to do |
|---|---|
| `corrupt_receipt` | Show the user the file that it names. Nothing else helps, and nothing waives it |
| `active_review_in_flight` | Wait, or import the report of the critic |
| `open_blocking` | [After findings](#after-findings) |
| `partial_review` | The change began elsewhere when it was approved. Review it again |
| `review_missing` | Run a review of this very tree, on `routine` risk by a family that wrote none of it: blind, unless [a delta run is enough](./references/high-risk.md#when-a-delta-run-is-enough) |
| `second_family_missing` | Run a blind `review --backend codex`, or export a snapshot for the critic. A family that wrote a part counts only when no other can be asked |
| `coverage_gap` | Snapshot files could not be read as text: look at them yourself, and tell the user what they are. At its end stand the ids of the approvals that leave it open, `r-…` |
| `architect_missing` | Target declares `require_architect_for`: run upfront design via [architect-implement](../architect-implement/SKILL.md) and link it, or ask the user to waive it |
| `rework_cap` | Four states of this work had blocking findings, or more after a redesign. [When mending does not end](#when-mending-does-not-end) |

A note holds nothing.

What nobody can mend, the user may let go. Say in the chat which hold it is and what it means, and run the command.
Antigravity then asks the user about it, and that one answer counts: do not ask for a yes in the chat as well.

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py waive --hold coverage_gap --review r-ID --reason "the logo was looked at by hand"
```

Run it alone, with every word written out: no variable, and no `;`, `&&` or pipe around it. Combine all holds for the same
commit into one `waive` call (`--hold ... --hold ...`) so the user is asked at most once. The hook knows the command by its
words and asks before it begins, each time anew, keeping no state so other lanes go on meanwhile. Written in another way it
would run without that question: never do that. At a terminal the CLI asks by itself, with `[y/N]`. With `confirmation_required`
nobody said yes: give the user the command that it prints, for a terminal of their own. After a no, leave it, and never run
it in any other way.

A waiver is for this one tree, and only for what holds it now. `open_blocking` takes `--finding f-…`. With
`--expect-head <SHA>` the call refuses with `plan_drift` when `HEAD` is another commit.

`coverage_gap` takes `--review r-ID`, once for each approval that `verify` names behind the gaps. Name only those whose gaps
you have shown to the user: Antigravity asks before the command begins, so these names alone tell what the yes was about.
When an approval with a gap that the call does not name has come in the meantime, nothing is waived: show the user that one
too, and ask again. The waiver is for the gaps of these approvals alone: another one that leaves out the same holds again.

## Never do

- Never run `waive` for a hold that you can mend, and never word the reason so that it hides something.
- Never work around `confirmation_required`, and never type the answer of the user.
- Never edit, delete or write a receipt or the report of a critic.
- Never weaken `.cofleet.json` or a required check to get a change through. Show the user what you propose for that file: it
  says for everybody what is of high risk and what needs a design.
- Never pass off `verify` with exit 0 as tested.
- Never tell a reviewer who wrote the change, what you think of it, or that it "only needs a quick look".
- Never repeat a review of the same tree until one approves. Open findings stay, and the runs are counted. A dispute is one
  round, and never a way to have a real defect voted down.
- Never call an exit other than 0 an approval, nor the exit 0 of anything but a blind review; whether a delta run was enough
  only `verify` says. Say what was not reviewed.

## When this skill is wrong

When a flag of `claude` or a command here does something else than this text says, go by `doctor` and by what the CLI
prints, and say so. If the plugin `cofleet` is up to date, offer to report it for the user: an issue titled
`[Skill] cross-review: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml,
with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
