---
name: architect-implement
description: >-
  Design cross-module or high-risk changes read-only before editing, then implement within a verified path contract.
  Use for settling the boundaries of a change with Opus before any design, upfront architecture design, comparing
  design options, converging several audit reports into one source-verified plan, contract-scoped implementation, and
  root-cause redesign after review findings stall (redesign_required, rework_cap, or continuation_cap). Not for blind code review (use cross-review), pushing or
  opening pull requests (use ship-pr), multi-PR /swarm orchestration (use multi-lane-swarm), or auditing repository
  rule files (use project-spec).
---

# Architecture design and contract-scoped implementation

Run `architect` on a read-only `.git`-free snapshot before touching complex boundaries, settle the design, and execute edits
through `implement` under a strict path contract. Every run writes an immutable receipt; neither command approves a change
for shipping. Only [`--mode align`](#stage-a-settle-the-boundaries-with-opus) is a talk in the repository itself, and writes none.

**Who does what.** Claude Opus 5.6 at `xhigh` designs and writes what is complex, on a blank slate and without a shell. Codex
`gpt-6.3-astra` at `xhigh` reads a change blind once, where `next_actions` names it: as the second family on `high` risk, or for
Claude's code. After that Claude settles what is not `critical`. The host (Gemini) routes by complexity: it edits by itself what is a deterministic change of up to 10 lines in one
file, a document or a pure test, hands on everything else, and runs all that has to be run: the failing test before the fix,
builds, tests, and the delivery.

## The command

The CLI lies two directories above this file: `../../cli/cofleet.py`. Resolve it to an absolute path once and write the
**literal path** with `-B -I` into every command:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py architect --mode upfront --prompt design-question.md --base main --json
```

The last line on stdout is always `COFLEET_DONE {"command":…,"outcome":…,"retryable":…,"exit":…,"receipt":…}`.
Judge every run by `exit` and `outcome`, not prose above it. Refusal details appear on stderr as
`cofleet: error[CODE]: …`.

## Stage A: settle the boundaries with Opus

While the goal, the scope or the cuts are open, talk before you design. Opus is the brain that decides, and the host (Gemini
Neon) is its translator and not a second author:

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py architect --mode align --prompt turn.md --json
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py architect --mode align --resume SESSION_ID --prompt next-turn.md --json
```

- **Each turn gives `reply` and `session_id`,** or without `--json` the reply and `Session: <session_id>`. Take the id of the last
  turn for the next one, and call from the same worktree, or Claude Code does not find the session. `receipt` in the last line is
  here only the log of the session. `--base` is refused.
- **It reads the repository itself,** no snapshot, with `Read`, `Grep` and `Glob` and without Bash. The secret scan covers the prompt
  and what is attached, and not what Claude opens. Change nothing in the worktree until the turn ends, or it is an
  `isolation_violation`.
- **It has no `git`.** When Opus needs history as evidence, run the read-only command yourself (`git log`, `git blame`) and pass
  what it printed with `--attach`.
- **External benchmarks.** When there are >= 2 viable approaches with meaningful trade-offs, search mature open-source projects
  on GitHub with generic terms (never private names, domains, or code—the secret scan does not cover search queries) and pass
  neutral findings with `--attach` (a link at a commit, what the project does, and where its constraints differ). If nothing is
  found or search is unavailable, say so and go on.
- **Translate, and do nothing else.** Never send Opus Chinese or any other text that is not English. Put what the user said into
  English with every negation and every hard constraint, and as short as it was: add, soften and draft nothing. Put the answer
  back into the language of the user in the same way, with its sharp judgments, what it takes back, its citations and its one or two
  questions, and do not blow it up into a table.
- **Keep noise out of the session:** no `[run]` leases, no polling of CI, no routine `ship` slots.

## Stage B: build it, and have it reviewed blind

Only when the boundaries are frozen, go on with the formal `architect --mode upfront`, or with `contract.json` when the design is
obvious, and with `/swarm` for more than one lane. From there on the work is mechanical, and it is reviewed blind by as many as its
risk asks for: one family that wrote no part of it on `routine`, two on `high`. `next_actions` of `verify --json` names them
([whose vote counts](../cross-review/SKILL.md)).

### At most three rounds for one design

A design goes through `v1`, `v2` and `v3`. Never open a `v4`. A `--mode converge` run is `v1`.

- **From the second round on** a review asks only whether the last fixes closed what was open, and whether they brought in a new
  contradiction in the architecture. What could have been said in the first round is not brought up one by one.
- **After two rounds in a row that patched fields or special cases of one mechanism** there is no third such patch: state one
  invariant for the whole set, or leave the question to a spike.
- **What is still disputed after the third round is shelved at once.** Give the user the exact points to decide and the raw arguments
  of all three (Opus, Codex, Gemini), translated but neither summed up nor softened by the host:
  - *It blocks:* stop only the part that depends on it, and ask. What the user gets, a goal or a public contract always blocks.
  - *It does not block:* begin to implement at once, and tell the user at the same time. Their word, a spike or a test settles it.

## When to run upfront design

| Run `architect --mode upfront` first | Skip upfront design |
|---|---|
| Spans >= 2–3 modules or introduces a new module | Small local fix with one obvious approach |
| Public contract, SPI, wire protocol, schema, or storage change | Pure documentation or comment edit |
| Concurrency, locks, state machines, security, or auth | Pure test addition with settled behavior |
| >= 2 viable approaches with meaningful trade-offs | Single-file edit `<= 10` lines |
| Target branch `.cofleet.json` declares `require_architect_for` matching the change | |
| >= 2 parallel lanes: have the design emit the table of lanes, hotspots and stacking order | |

When a broad or high-risk diff has no linked design, `verify` emits a non-blocking `design_advised` note. If the target
branch opts into `require_architect_for`, `implement` and `verify` hold with `architect_missing` until an `architect`
receipt is linked via `--design` (or the user explicitly runs `waive --hold architect_missing`).

## Upfront design to implementation

1. **Write a neutral `design-question.md`.** Follow [upfront.md](./prompts/upfront.md). State the goal, constraints,
   and decision tension neutrally; do not steer toward a preferred answer or leak private data. When there are >= 2 viable
   approaches with meaningful trade-offs, search mature open-source projects on GitHub with generic terms (never private
   names, domains, or code) and attach neutral findings (commit link, what the project does, and where its constraints
   differ); if nothing is found or search is unavailable, say so and go on.
2. **Run read-only `architect --mode upfront`:**

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py architect --mode upfront --prompt design-question.md --base main --json
```

   - Runs Claude Code strictly read-only (`Read`, `Grep`, `Glob`, `--restricted`, `--safe-mode`,
     `--no-session-persistence`) inside a `.git`-free snapshot after a pre-disclosure secret scan.
   - Pass `--attach FILE` for extra context files. Records an immutable `architect` receipt (`a-…`) and a design link
     in state storage. Never mutates the worktree and never approves a change.
   - Every mode but `align` warns on stderr about each attached file that was not read whole, and lists it in
     `unread_attachments` of `--json`. That decides nothing, but the answer may miss what the file says.
3. **Settle the design.** Check the recommendation against the code and the task. When the options differ only in how the same
   thing is built, take it, and tell the user in two sentences what was chosen and what would flip it. When they differ in what
   the user gets, [ask the user](#when-to-ask-the-user), and edit no production code before they have answered.
4. **Write and refine `contract.json`.** Refine any draft contract into exact scope:

```json
{
  "allowed_paths": ["src/core/", "tests/core_test.py"],
  "forbidden_paths": ["src/core/generated/"],
  "requested_operations": [],
  "red_test": ["python3", "-m", "pytest", "tests/core_test.py", "-k", "keeps_the_last_token"]
}
```

   - `allowed_paths` (non-empty) and optional `forbidden_paths` accept **only** exact repo-relative file paths or
     directory prefixes ending in `/` (`src/core/`). **Wildcards `*` and `?` (such as `src/**`) are refused with exit
     64 (`usage`).** Literal bracket filenames such as `[id].tsx` are valid.
   - `requested_operations` is strictly data-only: `delete`, `rename`, or `chmod` (`"0644"` or `"0755"`). Never shell
     commands. They are checked before Claude begins: a file to delete or rename has to be there (else exit 64, and nothing
     was spent), while one for `chmod` may be a script that Claude is still to write. Claude is told what is listed here, and an
     operation that it lists once more is done once. All are validated atomically again before any file mutates.
   - `red_test` is optional: one command and its arguments, without a shell, that fails as long as the change is missing.
     `implement` runs it first from the root of the worktree, and stops with `usage` before anything is spent when it passes
     already. When Claude is done it is run once more, and the output says whether it `passes` now. That is a report and
     holds nothing, and exit 0 does not depend on it. With `--continue-run`, or when `--recover-crashed` takes over from a run, the
     change may be half made already, so it runs only afterwards.
5. **Red-Before-Fix and consumer sweep.** Have `task.md` name the broken or new invariant, write the failing test for the
   class of input (not only the reported case) so it proves the bug or new contract first, see it fail for the right reason,
   and name it as `red_test`. Then take half a minute to grep callers and consumers across the repository, so that
   `contract.json` covers every required boundary before editing.
6. **Run contract-scoped `implement`:**

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py implement --contract contract.json --design a-0123456789abcdef --prompt task.md -C /abs/repo --json
```

   - `--design <a-id>` links the approved `architect` receipt (satisfying `require_architect_for` when configured).
   - Runs Claude Code with `--restricted`, `--safe-mode`, `--permission-mode acceptEdits` and
     `--tools Read,Grep,Glob,Edit,Write` (no Bash), 3600s default timeout, and a 15m idle watchdog. It signs in as the
     user's own Claude Code does and needs no settings. The secret scan covers the prompt and the contract, so a gitignored
     `.env` in the worktree does not stop it. The CLI automatically prepends contract bounds and the fenced
     ```` ```cofleet-ops ```` JSON format so the model can request deletions, renames, or mode changes safely.
   - **What it cannot edit:** Claude Code refuses its file tools (`Edit`, `Write`) every path outside of the worktree, and
     every edit below `.git/` and `.claude/`, also when the contract allows the path. Make such an edit yourself, directly in
     the worktree, and leave it out of `task.md`. That refusal does not cover `cofleet-ops` (`delete`, `rename`, `chmod`): the
     CLI carries them out itself, never below `.git/`, but below `.claude/` when the contract opens it. So when only you may
     change `.claude/`, keep it out of `allowed_paths`, or name it in `forbidden_paths` when it lies in an allowed directory.
   - **One writer per worktree:** acquires an exclusive worktree lock and fails fast with exit 69 (`state_locked`) if
     another `implement` runs in the same worktree. Keep the worktree frozen until `implement` exits.
   - **Post-run scope verification:** always runs, even on timeout or interruption. Any out-of-scope edit records
     `scope_violated: true`, forces `retryable: false`, and blocks subsequent runs until violating dirty paths are
     cleaned.
   - **Bounded continuation:** if a legitimate 60m+ run times out cleanly within scope, continue up to 3 times with
     `--continue-run <i-id>` (never for blind `review`):

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py implement --contract contract.json --prompt task.md --continue-run i-0123456789abcdef -C /abs/repo --json
```

   - **Crash & unconfirmed-cleanup recovery:** `implement` writes a start record before launching Claude and removes it only
     when child cleanup is confirmed. If a prior process did not end cleanly (crashed or left `cleanup_unconfirmed`), the
     next run refuses until you inspect or clean the worktree and pass `--recover-crashed` explicitly. An unreadable or
     corrupt `work-runs/` record fails closed with exit 20 (`corrupt_receipt`) across all worktrees until inspected and
     removed. A record without `"restricted": true` is of an older version, and nothing confined what its run read: once its
     process group has stopped (until then exit 69, `state_locked`), that is exit 70 (`isolation_violation`), also with
     `--recover-crashed`. Confirm that no process started by that run is still alive before inspecting the worktree, deleting
     the record, and beginning anew.
   - **Runs of an older version are not continued:** `--continue-run` takes only a run with the same contract and the same
     confinement flags. For the receipt of an older, unconfined run it is exit 64 (`usage`) in every worktree, also once the
     record is deleted. Begin anew without `--continue-run`; the edits of that run are still in its worktree.
7. **Commit, test, and hand off.** Commit cleanly on your branch, then run the build and the tests of the repository on that
   commit yourself. The CLI runs none of them, and only the required checks of the CI say whether the merge passes. Continue with
   [cross-review](../cross-review/SKILL.md). What `implement` wrote counts there as written by `claude`, also when `--author`
   does not say so: a `routine` change needs one blind look of another family, such as `review --backend codex`, and after a
   fix a `--delta` run of Claude Code.

## Rework redesign (`--mode rework`)

Stop the line, and patch no further, as soon as one of these is so:

- A review returns `redesign_required`, or `rework_cap` or `continuation_cap` hits.
- It would be the **third fix for the same cause**. That one takes the premise away: the mechanism that keeps failing is
  deleted or replaced, and not guarded once more.
- From the second round on a fix needs more than 100 net lines of production code, or a new parser, grammar or option table.
- More than 15% of a file that was just reworked is written anew, or `verify` warns with `stop_the_line: 2/4` or `3/4`.

A finding that is no defect is no reason for a rework: [dispute it](../cross-review/SKILL.md#when-a-finding-is-wrong) on the same
tree first.

1. Write a neutral `rework-question.md` guided by [rework.md](./prompts/rework.md). Omit who wrote the code, which
   reviewer complained, or which answer you hope for. Its first question is whether the mechanism can be deleted or replaced.
2. Run `architect --mode rework` against the committed branch (`--mode rework` exits 64 with `empty_change` if `HEAD`
   has no committed diff against `--base`):

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py architect --mode rework --prompt rework-question.md --base main --json
```

3. Settle the redesign as in step 3 of the upfront design, and implement it with
   `cofleet.py implement --contract contract.json --design <a-id> --prompt task.md -C /abs/repo --json`. Then commit.
4. Return to [cross-review](../cross-review/SKILL.md#after-findings) — earlier findings stay open until closed.

A rework design that succeeded lifts `rework_cap` by two states by itself, so nothing has to be waived. That happens at most
twice for one piece of work (4, then 6, then 8), and a second design helps only after another state was held. After that the user
decides: whether to go on, to cut the change down, or to drop it.

## Converge several reports (`--mode converge`)

When audits or research reports say what to change, settle them in one run before any of it becomes a contract:

1. Write `converge-question.md` by [converge.md](./prompts/converge.md). **Never put the path of a report into it:** the snapshot
   holds only what is attached.
2. **Attach every report raw and whole,** each with its own `--attach` and a neutral name (`report-a.md`), for Opus sees the
   names. Pretty-print one-line JSON and wrap lines over 2,000 characters first. Never merge, shorten, filter, rank or vote on
   claims.

```bash
python3 -B -I /abs/path/to/cofleet/cli/cofleet.py architect --mode converge --prompt converge-question.md --attach report-a.md --attach report-b.md --json
```

3. **`unread_attachments` has to be `[]`.** What a named file claims is not settled: run again before a lane rests on it.
4. **Opus may reject a `critical` or `high` claim of another family,** under three safeguards: show the user every such
   rejection with its counterproof from the source; the family that raised it may reopen it once, with new evidence from the
   code; and you never overrule either side. A finding of a `review` is no such claim: a `critical` one is never outvoted, and
   every one is [disputed](../cross-review/SKILL.md#when-a-finding-is-wrong) on its own tree.
5. Implement settled lanes with `--design <a-id>`. A lane marked as open gets `architect --mode upfront` first.

## When to ask the user

Technical one-way doors (`critical` defects, test/CI failures, merge conflicts) and internal engineering choices (how to build
the same thing, low-quota model fallback, round progression) close autonomously to zero blockers and green forge CI without
prompting the user as a rubber stamp or referee. Escalate to the user **only** for the four value and accountability one-way
doors:

- a choice of what the product does, user-visible behavior, a goal, or a public contract;
- non-commensurable value, cost, or schedule trade-offs;
- external irreversible release, or explicitly accepting an uneliminated real risk (`waive`) when a redline cannot be kept;
- true impasse after exhausting automation (`critical` dispute impasse, both `rework` redesigns used up, or a design still
  disputed [after three rounds](#at-most-three-rounds-for-one-design), where the raw arguments stand below the screen).

Ask once, on one screen, in the language of the user, and go on with everything that does not depend on it:

```text
DECISION: <the question, in one sentence>
Why now:  <what is stuck, and what waits for it>
Options:  A) <what the user gets, what it costs, what can go wrong>
          B) <the same>
I would:  <A or B, and the one fact that would change that>
Default:  <what stays as it is until you answer>
```

What needs `waive` is asked by Antigravity itself when the command begins. That one answer counts: do not ask in the chat as well.

## Exit-code quick table

| Exit | Codes | Action |
|---|---|---|
| `20` | `scope_violation`, `architect_missing`, `pre_disclosure_secret`, `rework_cap`, `corrupt_receipt` | Clean violating paths; run upfront `architect` (or user `waive --hold architect_missing`); remove secret; switch to `--mode rework`; or inspect/remove corrupt `work-runs/` record |
| `21` | `continuation_cap`, `run_cap` | Stop continuing; run `architect --mode rework` or split the task |
| `64` | `usage`, `empty_change`, `unsupported_operation` | Fix invalid path rules (replace `*`/`?` with `dir/`), write a `red_test` that fails, commit before `--mode rework`, attach the reports before `--mode converge`, or fix ops JSON |
| `69` | `state_locked`, `rate_limited`, `api_error` | Wait for the active writer in this worktree, or retry after backoff |
| `70` | `isolation_violation`, `cleanup_unconfirmed`, `model_mismatch`, `model_unconfirmed`, `budget_exhausted`, `no_result` | Check settings/budget or stray child processes (`--recover-crashed` after verifying); never blindly repeat `isolation_violation` |
| `78` | `config_invalid`, `consent_revoked` | Fix what the message names (a settings file, or an absolute `CLAUDE_CONFIG_DIR`/`HOME`). After `consent_revoked` stop: the user once forbade this repository, and only they can take that back |
| `124` | `timeout`, `idle_timeout` | If `implement` exited within scope, resume with `--continue-run <i-id>` (max 3) or split the task |

## When this skill is wrong

When `architect` or `implement` flags, contract rules, or exit codes differ from what this text says, follow the CLI
output and say so. If the plugin `cofleet` is up to date, offer to report it for the user: an issue titled
`[Skill] architect-implement: <the sentence, shortened>` at
https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of
their repository unless it is public. File it only when they agree.
