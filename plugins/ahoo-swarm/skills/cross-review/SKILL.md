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

No variable, no alias and no wrapper script: a hook reads `waive` as it is written, and asks the user about that. The
subcommand comes right after `swarm.py`. Python 3.9 and git 2.39 are enough. Run it from within the repository; `verify` and
`waive` also take `-C /abs/worktree` for another one.

The last line on stdout is always `AHOO_SWARM_DONE {"command":…,"outcome":…,"retryable":…,"exit":…,"receipt":…}`. Go by
its `exit` and `outcome`, not by the prose above it. Why something was refused stands on stderr as
`ahoo-swarm: error[CODE]: …`.

This plugin has the unified CLI commands `doctor`, `review`, `architect`, `implement`, `gate`, `verify`, `waive`,
`main-broken`, `status`, `scan`, `ship`, `outcome`, and `retro`, with Claude Code as the primary backend and an
optional review-only Codex (`--backend codex`) second-family backend. Use `architect-implement` for
upfront design and contract-scoped implementation, `multi-lane-swarm` for parallel `/swarm` lanes, and `ship-pr` for
`scan`, `ship`, `outcome`, and `retro`.

## Pick the mode

| The situation | What to do |
|---|---|
| Any change, low risk | [Routine review](#routine-review) |
| `verify` says `risk: high`, or you know it is | [High-risk review](#high-risk-review) |
| A review found something, and it was mended | [After findings](#after-findings) |
| A **blocking** finding is wrong, or out of scope | One [dispute round](#when-a-finding-is-wrong) on the same tree, and no patch for it |
| "May I push this?", or "what is next?" | `verify --json`, then [Reading holds](#reading-holds) |
| `redesign_required`, or `rework_cap` holds | Stop mending, and see [When mending does not end](#when-mending-does-not-end) |

The risk is `routine` or `high`. The CLI takes it from the paths and the size of the diff: CI, build files, lock files,
infrastructure, plugins and skills, security, migrations, locks, more than 400 changed lines, and more. `--risk high`
raises it; nothing but a waiver of the user lowers it.

Who does what, when nothing else is said:

- **Claude Code** (Opus 5.6 at `xhigh`) and **Codex** (`gpt-6.3-astra` at `xhigh`) review whatever is not trivial. Claude is the
  first pair of eyes, and Codex the second family. `xhigh` is the default effort of both.
- **You, the host,** run what has to be run: builds, tests, gates, the failing test before a fix, and a look of half a minute at
  who else uses what was changed. No reviewer does that, for they can only read.
- **`blind-critic`** is the third view to compare with, or the second family where Codex cannot be asked. It works off the
  board, through `invoke_subagent`, on nothing but a snapshot.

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
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py review --author gemini --task task.md
```

- `--author` is `claude`, `gemini`, `openai`, `human` or `other`, once for each. Name a family also when it wrote only the
  tests. When you do not know, ask. What `implement` wrote on a branch counts as `claude` for that branch, in any worktree and
  whether you name it or not, until the branch is delivered. [When you have to name it](./references/high-risk.md#who-wrote-it-and-who-may-approve-it).
- The approval has to come from a family that wrote no part of the change. When Claude did, take `--backend codex` or the
  [critic of the host](#high-risk-review) for it. Only when no other family can be asked on this computer, the blind
  approvals of two different families do.
- `--task` and `--contract` take what the change should do, in the words of whoever wanted it. Leave out your own
  reasoning, your doubts, and what an earlier review found: with it the review is not blind.
- `--base REF` when the change does not go to the default branch of `origin`, as a lane that stands on another branch. Then pass
  the same `REF` to `review`, `gate`, `verify` and `ship` alike. When you forget it, the note `base_ref_mismatch` names the one
  that the last receipt of this branch was for: without it, findings and runs of the branch below count as yours.
- It takes minutes, and may take up to 45 of them. Start it in the background, and wait for the DONE line. Do not start a
  second one for the same tree, and do not end it yourself: one that hangs ends by itself. `--timeout` can only raise the
  limit of the settings, never lower it.

Exit 0 is an approval only after a blind review: the call had no `--delta`, no `--prompt` and no `--export-view`, and the
`outcome` is `approved`. The import of a report counts as the export that it belongs to. After any other call exit 0 says that
the call did its work, and `verify` says what holds the change. Exit 10 means findings, and anything else is no verdict at all.

`critical` and `high` findings always block, and `medium` ones when `traced`. `medium` `suspected` is advice, and `minor`
never blocks: a review with nothing else ends as `approved`. `verify` lists `advisory: medium, suspected: …` and omits
`minor`; read all advisory and `out_of_contract` `minor` items and report them honestly to the user without blocking or
asking for a waiver.

An approval may still have gaps: files that nobody could read, or something that the reviewer could not judge. Then stderr
warns of `material coverage gap(s)`, `coverage_gaps` in the output of `--json` is their number, and `verify` holds the change
with `coverage_gap`. Tell the user at once, before the change is taken for done. A picture or a font that is what its name
says, a file that the change deletes, and a long line in a document are no gap. A snapshot of a test, an SVG, a minified file
and a long line in `AGENTS.md` or a skill still are when nobody could read them. That a reviewer ran no test is none either:
it can only read, and the gates do that.

## High-risk review

It takes two approvals of the same tree, from two families of models, and gates that ran. Both are blind, but for one
exception [after findings](#after-findings). The second one comes from a family that wrote no part of the change, for as long
as such a one can be asked: when Gemini wrote it, take `--backend codex` and not a critic on Gemini. The order is up to you,
and [high-risk.md](./references/high-risk.md) has the whole way:

1. The CLI review, as above.
2. Antigravity's own blind critic, on a snapshot of its own:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py review --author gemini --export-view
```

   This prints the directory of the snapshot, and the whole command for the way back. Start the subagent `blind-critic`
   with that absolute path, and with nothing else: no summary, no hint, no finding. Save its answer unchanged as
   `report.json` in that directory, then:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py review --import-host-report /abs/view/report.json --host-model "NAME"
```

   `NAME` is the model that the critic really ran on, and it runs on yours: write what you run on, and never guess it. When
   that is no Gemini model, add its family, such as `--host-family claude`. Without either of the two flags the import is
   refused. The token in the report says which export it belongs to, so `--run` can be left out. The report has to come
   within 30 minutes.
3. The gates, see [Gates](#gates).

## After findings

A finding is open until something closes it. A new review that does not mention it does not close it.

1. Read each finding, and follow its counterexample before believing it. Already-`minor` `out_of_contract` items are exempt
   (report honestly, never dispute). If a **blocking** finding (`open_blocking`) is wrong or `out_of_contract`, do not patch
   for it: [dispute it](#when-a-finding-is-wrong) on the same tree before committing.
2. Mend the cause of the rest, look for the same defect elsewhere, and commit. One commit for all of them is better than one
   each, because every new tree needs its approval anew.
3. Have the findings checked. This is refused while the code is the same as when they were found:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py review --author gemini --delta
```

   A `critical` or `high` finding is closed by the family that raised it, or by two others together, and only while nobody
   says `open` of the same tree. So have the delta run done by the reviewer that found it, and see
   [who closes what](./references/high-risk.md#findings-that-stay-open).
   When the CLI prints `REVIEW_UNSOUND`, the run left something material unchecked, and closes no such finding.

4. Have the same tree approved. A delta run was told what to look for, so for the most part it settles findings and
   approves nothing. What is needed beside it may run at the same time:
   - **routine**: a blind `review` without `--delta`;
   - **high**: a second family (`blind-critic` or `--backend codex`). A clean CLI `--delta` run can stand in for a blind
     review by its own family, Claude for the first vote or Codex for the second, when at most 400 lines of production, or of
     what a risk rule or `high_risk_paths` names, have changed since that family's last whole blind review. For both votes at
     once that goes only up to 10 lines: [all conditions](./references/high-risk.md#when-a-delta-run-is-enough). Otherwise run the blind `review` as
     well, and always after `redesign_required` or a second round of findings.

`verify` says whether that was enough. When it still says `review_missing` or `second_family_missing`, run a blind `review`
of the family that is missing.

### When a finding is wrong

A finding cites an invariant that the change breaks (task, contract, repository redline, or code/doc promise). Without one it
is `out_of_contract`, `minor` at most, and exempt by default (never blocks, no waiver or user confirmation needed; report
honestly). That covers advisory/no-fence bypass, same-user local files, untouched pre-existing defects not worsened here, and
extreme `>= 2`-condition edge cases outside task/contract/repo promises (see [prompts/review.md](./prompts/review.md) for the
always-blocking non-exemptions).

When a reviewer blocks with something like that, or with a case that does not fail, ask for **one dispute round on the same
tree**. No commit is needed for it, and no `--task` either:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py review --author gemini --delta --dispute --attach rebuttal.md
```

- `rebuttal.md` says for each finding which code, or which documented boundary, shows that it is none. Write what can be
  checked: no word on who wrote the change, on earlier rounds, or on how much is left to do. The reviewer takes it for a claim.
- Ask the reviewer that raised the finding, and beside it a second family: `--backend codex`, or `--export-view` with the same
  flags for the critic. Both may run at the same time.

| Severity | What settles it as `withdrawn` |
|---|---|
| `critical`, `high` | the family that raised it, **and** one other that wrote no part of the change. Two such others when the first cannot be asked here |
| `medium` | the family that raised it, or two others |

- An `open` on a `critical` or `high` finding is never outvoted. Then mend it, or take it to the user as a
  [`DECISION`](../architect-implement/SKILL.md#when-to-ask-the-user).
- `fixed` closes nothing on code that nobody has changed, and neither does a withdrawal without a reason of 20 characters.
- There is one round for a finding on a tree: whoever has answered is not asked again until the code is another one.
- When all that a blind review found is withdrawn on its very tree, that review counts as an approval, and the tree does not
  count for `rework_cap`. No empty commit is needed. A `redesign_required` never becomes an approval in this way.

**Stop early.** Dispute at once when a finding is about something that the change does not touch or that lies out of scope, and
after a single round of patches when the same boundary comes back. `next_actions` then has `run_dispute_round` with `early_stop`,
before `fix_findings`. Three rounds of patches against a finding that is none cost more than the whole change.

### When mending does not end

Three rules keep a change from going in circles:

1. **The third fix for the same cause takes the premise away.** Delete or replace what keeps failing, and guard it no further.
2. **From the second round on,** a fix with more than 100 net lines of production code, or with a new parser, grammar or table
   of options, is `redesign_required`, also when every single finding is `fixed`.
3. **Stop the line** after four states with findings that block (`rework_cap`), or when more than 15% of a file that was just
   reworked is written anew. `verify` warns before that (`stop_the_line: 2/4`, `3/4`). While `rework_cap` holds, the CLI starts
   no review and exports no snapshot, but for a dispute.

One more is a convention for you, the host, and nothing in the CLI holds you to it: **no third patch for a `medium` finding in the
same file.** `next_actions` goes on naming `fix_findings` then. [Dispute](#when-a-finding-is-wrong) the finding when it is wrong, and
otherwise rethink the approach as below.

To rethink the approach:

1. Switch to [architect-implement](../architect-implement/SKILL.md#rework-redesign---mode-rework) and have
   `architect --mode rework` diagnose the causes on a read-only snapshot. Its first question is what can be deleted or replaced.
2. Such a design lifts `rework_cap` by two states by itself, and that twice for one piece of work: 4, then 6, then 8. Nothing has
   to be waived for it. After that only the user can go on, and `next_actions` says `escalate_human`.
3. Commit the redesign, and go on as [after findings](#after-findings): the old findings are still open.

## Gates

A gate is a command that the **target branch** declares in `.ahoo-swarm.json`. What the change itself writes into that file
counts only once it is merged. Besides, the user can declare gates for this computer alone, in
`~/.config/ahoo-swarm/repos.json`: [how, and what you must not do there](./references/workflow.md#gates-of-this-computer).
When neither declares any, the CLI takes the usual test command of the files that the target branch has, such as `npm test`:
[Gates that nobody declares](./references/workflow.md#gates-that-nobody-declares).

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py gate
```

This runs every declared gate that still holds the change, one after the other, and ends with `ok` when there is none. It
wants a clean worktree, and tests the tree of `HEAD` where it lies. Once the target has moved, or the gate ran on the merge
before, it tests the merge with the target instead, in a temporary clone, where ignored files such as `node_modules` are
missing. A gate may have a command of its own for that, [`merged_argv`](./references/workflow.md#on-the-merge).

`--merged` takes the merge at once. `--id unit` runs one gate, also one that has passed, and on `HEAD` unless you add
`--merged`. When a gate ran on both, the merge decides. A command of your own behind `--` needs `--id`, and is recorded, but
satisfies no gate.

**Fast tests while you mend, the full gate at the end.** A gate counts for one tree only, so what it says between two patches is
gone with the next commit. While you mend, run the failing test and the fast ones beside it by hand. Once the tree is the one that
you want to deliver, run `gate`: nothing that you ran by hand stands in for it.

**A gate may be for some files only.** When it declares [`paths`](./references/workflow.md#declare-the-gates) and the change touches
none of them, `gate` leaves it out, and `verify` notes `gates_out_of_scope: …`: say so when you report that the change is ready.
That holds only until the target moves. Once it has moved or is marked as broken, every gate for the risk of the change is wanted.

[workflow.md](./references/workflow.md) shows how to declare gates, and how to run reviews and gates side by side.

## Reading holds

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py verify
```

Exit 0 means that nothing holds the change, and nothing else means that. Exit 20 lists all holds at once.

`verify --json` also has `next_actions`: every step that can be taken now, by the same receipts and rules. Take them from there,
also after a break or when you have lost the thread, and not from memory. Independent steps may run side by side up to both
`run_cap` and `3 - active_runs_all_repos` ([workflow.md](./references/workflow.md#side-by-side)), except `fix_findings`,
`fix_gate` and `resolve_conflict` (each makes another tree). `command` holds the words after `swarm.py`; fill in `<…>`. An
`optional` step can be left out. `ready_to_ship` repeats exit 0: run `verify` once more right before `ship`.

| Hold | What to do |
|---|---|
| `corrupt_receipt` | Show the user the file that it names. Nothing else helps, and nothing waives it |
| `active_review_in_flight` | Wait, or import the report of the critic |
| `main_broken` | The target is marked as broken. A change that mends it needs no waiver: run `gate --merged`, and once every gate passes on the merge it may go. Any other one waits |
| `open_blocking` | [After findings](#after-findings) |
| `partial_review` | The change began elsewhere when it was approved. Review it again |
| `review_missing` | Run a blind review of this very tree, on `routine` risk by a family that wrote none of it. After a delta run this says that the run [was not enough](./references/high-risk.md#when-a-delta-run-is-enough) |
| `second_family_missing` | Run `review --backend codex`, or export a snapshot for the blind critic. One of a family that wrote a part counts only when no other can be asked |
| `coverage_gap` | Something could not be read or judged: look at it yourself, and tell the user what it is. At its end stand the ids of the approvals that leave it open, `r-…` |
| `gates_missing` | Run `gate`, which takes all that it names. With `no_base_gates` none is declared, or none is for this change by its `paths`: show the user an entry for [`repos.json`](./references/workflow.md#gates-of-this-computer), or let them waive it with `--gate '*'` |
| `architect_missing` | Target declares `require_architect_for`: run upfront design via [architect-implement](../architect-implement/SKILL.md) and link it, or ask the user to waive it |
| `rework_cap` | Four states of this work had blocking findings, or more after a redesign. [When mending does not end](#when-mending-does-not-end) |

Behind each gate stands whose it is: `repo`, `local`, or `auto` when nobody declares it. A note holds nothing. But when no gate is listed, and the notes say
`no_gates_declared` or `gates_policy: ci_only`, nothing was tested on this computer: say so when you report that the change
is ready.

`main-broken arm --reason "…"` tells everybody who works in this repository on this computer that the target is broken,
and `main-broken clear --reason "…"` takes it back.

What nobody can mend, the user may let go. Say in the chat which hold it is and what it means, and run the command.
Antigravity then asks the user about it, and that one answer counts: do not ask for a yes in the chat as well.

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py waive --hold coverage_gap --review r-ID --reason "the logo was looked at by hand"
```

Run it alone, with every word written out: no variable, and no `;`, `&&` or pipe around it. A hook of Antigravity knows the
command by its words, and asks before it begins, each time anew. Written in another way it would run without that question,
and the user would have let go what nobody showed them: never do that. Nothing of the question is kept, so other lanes and
conversations go on meanwhile. At a terminal the CLI asks by itself, with `[y/N]`. With `confirmation_required` nobody said
yes: give the user the command that it prints, for a terminal of their own. After a no, leave it, and never run it in any
other way.

A waiver is for this one tree, and only for what holds it now. `open_blocking` takes `--finding f-…`, and `gates_missing`
takes `--gate ID`, or `--gate '*'` for `no_base_gates`: with the quotes, or the shell puts the names of files there. A waiver
of a gate survives target movement only when `merge_base` and gate config are unchanged and the new target commits touch none
of this change's files; overlapping drift or a config change ends it.

`coverage_gap` takes `--review r-ID`, once for each approval that `verify` names behind the gaps. Name only those whose gaps
you have shown to the user: Antigravity asks before the command begins, so these names alone tell what the yes was about.
When an approval with a gap that the call does not name has come in the meantime, nothing is waived: show the user that one
too, and ask again. The waiver is for the gaps of these approvals alone: another one that leaves out the same holds again.

## Never do

- Never run `waive` for a hold that you can mend, and never word the reason so that it hides something.
- Never work around `confirmation_required`, and never type the answer of the user.
- Never edit, delete or write a receipt or the report of a critic.
- Never write or change `~/.config/ahoo-swarm/repos.json` without showing the user the exact entry or command first, and
  having their yes. A gate `true` or `ci_only` in it lets a change through that nothing has tested.
- Never tell a reviewer who wrote the change, what you think of it, or that it "only needs a quick look".
- Never repeat a review of the same tree until one approves. Open findings stay, and the runs are counted. A dispute is one
  round, and never a way to have a real defect voted down.
- Never call an exit other than 0 an approval, nor the exit 0 of anything but a blind review; whether a delta run was enough
  only `verify` says. Say what was not reviewed.

## When this skill is wrong

When a flag of `claude` or a command here does something else than this text says, go by `doctor` and by what the CLI
prints, and say so. If the plugin `ahoo-swarm` is up to date, offer to report it for the user: an issue titled
`[Skill] cross-review: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml,
with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
