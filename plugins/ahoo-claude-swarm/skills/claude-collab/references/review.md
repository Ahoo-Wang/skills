# Zero-Bias Blind Review & Warm Delta Re-Review (`review` / `rereview`)

## Round 1 — Brand-New Blank Blind Review

1. **Materialize an isolated neutral detached checkout** (`review-tree.sh` creates a standalone shallow repository containing only the base commit and one neutral commit — omitting author commit prose, branch refs, and repo history — while bridging state back to the author repository via `.git/collab-gitdir` and freeing the author's worktree):
   ```bash
   ./scripts/review-tree.sh "$AUTHOR_WT" origin/main "$REVIEW_WT"
   ```
   The author tree and `-C` review tree must be clean (`git status --porcelain -uall` non-empty exits `64`). Never point `-C` inside `$GITDIR/collab` (exit `64`).
   - Its stdout is the neutral commit and nothing else; everything it has to say goes to stderr.
   - It fetches `origin/<base>` first, so that the merge base is that of `ship-gate.sh`. Several calls for one repository take turns, and one that finds no remote goes on with what is here (`NOTE:` on stderr). `--no-fetch` leaves the fetch out: for the second tree of the same commit, or when `origin/<base>` has to stay where it is.
   - `--critic-dir "$CR"` also makes the clone for the critic ([below](#air-gapped-blind-neon-critic-protocol)).
2. **Start a brand-new, zero-history sandboxed session** (`--safe-mode`, auto-memory off, write-denied sandbox, `schemas/findings.json`):
   - Strictly `claude-opus-5-6` · `xhigh` for every role and tier (`claude-run.sh` rejects any other model or effort with exit `64`).
   - **Never `--resume` or `--fork-session` a reviewer from an architect or author session** (`review -r` exits `64`; `rereview` requires `-r` pointing to a session whose origin role is `review`).
   - In `review` and `rereview`, `claude-run.sh` also denies reading `$GITDIR/collab` (including depth-3 BFS symlink targets), both global ledger directories (`$STATE_DIR` as set by `$AHOO_SWARM_STATE_DIR`, and always the default `~/.gemini/config/state/ahoo-claude-swarm` below `$HOME`, whatever that variable says), `$OUT`, and other Claude session transcripts under `$CLAUDE_CONFIG_DIR/projects` (sibling project dirs plus foreign sessions in the own project dir), and in an isolated review tree also the entire author `$GITDIR`, the author worktree, and the four `collab-*` bridge files.
3. **Prompt contents (English only):**
   - Issue/task contract, "read repository `AGENTS.md` / redlines first", and explicit attack surfaces (auth/tenant bypass, payload/secret log leaks, concurrency/cancellation/fatal-error propagation, cross-version parity, modified-assertion audit, sibling call-site sweep).
   - **Omit the author's self-justification and design prose** to eliminate confirmation bias.
   - Require executable probes (`node -e`, `jshell`, truth-table/mutation checks inside the sandbox scratch dir) whenever feasible.
   - Require `reviewed_files` (every file whose content was inspected for the verdict, relative to the repository root): empty `reviewed_files` on a non-empty diff fails with `reviewed_files_missing`, and `record` prints a `REVIEW_COVERAGE` warning if changed production-grade files were omitted (receipts record only `reviewed_files_count` so repository paths never leak to the global ledger).
   - Require `minor_disposition` (`not_minor` | `accept` | `follow_up` | `fix_before_ship`) on every finding, structured `not_checked` entries (`{surface, material, reason}`; any `material: true` item fails approval with `material_unchecked`), and concrete `disposition_rationale` (>= 20 characters whenever a prior finding becomes `fixed`, `withdrawn`, or downgraded to `minor`, or for any open `minor` with `accept`/`follow_up`). Open `minor` findings without `accept`/`follow_up` + >= 20-char rationale hold approval (`minor_undisposed`), and any open finding with `evidence == "suspected"` holds approval (`suspected_open`).
   - Pass the **review guardrails** below word for word, in every round.
4. **Approval is decided by recorded Receipt v2, critic sign-off, fresh-review policy, and the findings ledger — not prose:** `receipt_version == 2`, `status == "ok"`, `cli_exit_code == 0`, `verdict == "approved"`, `open_blocking == 0`, `not_checked_material == 0`, `reviewed_files_count >= 1` (unless `patch_id == "empty"`, else `reviewed_files_missing`), matching `schemas/findings.json` SHA-256, valid base ancestry (partial diffs such as `-M HEAD^` are rejected with `partial_diff`), zero dissenting sessions on the same tree/patch (`review_disagreement`), zero inherited blocking breakers (`circuit_breaker`), zero open ledger findings (`open_findings`), zero undisposed open minors (`minor_undisposed`), zero open suspected findings (`suspected_open`), no unmerged T3/T4 contract of this branch deleted or given away (`missing_contract`), zero unwaived critic objections (`critic_disagreement`), required non-Claude critic sign-off (`critic_missing`), and tiered fresh final review (`fresh_review_required`).

### Review Guardrails (for the Reviewer, the Critic & Whoever Fixes)

- **A blocker cites an invariant.** Every blocking finding names the documented invariant that it breaks (a contract, a redline of `AGENTS.md`, a promise in the docs). A deliberate bypass of a guard that is documented as advisory or as no fence, such as `breaker-hook.py`, is `out_of_contract`: write that word into the finding, record it as `minor` with `accept` and a rationale, and add no parser for it.
- **From Round 2 on, a growing fix is a design question.** When a fix adds a parser, a grammar, or an option table, or more than 100 net lines of production code, the verdict is `escalate_architecture`, not another round.
- **Probes stay small.** Never run the whole `npm test` or the whole `node --test` in the review sandbox. Read the code, and run targeted micro-probes of less than 10 seconds each. The gates run outside, with `circuit-breaker.py test --gate <id>`.
- **Evidence is `executed` or `traced`.** Do not leave a finding open as `suspected`: probe it, trace it through the code, or withdraw it. An open one holds approval (`suspected_open`).
- **No bytecode beside a running gate.** Check Python syntax with `python3 -B -I -S -c 'import ast, sys; [ast.parse(open(p).read(), p) for p in sys.argv[1:]]' <files>`, never with `py_compile`: that writes `__pycache__` into a tree which a gate may be testing at the same moment. Only below `claude-run.sh` and `circuit-breaker.py test` does the bytecode go elsewhere ([how](./policy-and-security.md)); a shell of your own has no such protection.

### Incomplete Reviews (`REVIEW_UNSOUND`)

A review that approves but reports a material surface as unchecked (`not_checked_material > 0` in the receipt) is neither an approval nor a word against the code. `record` prints `REVIEW_UNSOUND: approved review left material surfaces unchecked; nothing settled`, and then:

- **It settles and closes nothing:** no slice, no directive, no `implement.pending`, and **no finding in the ledger**, even when the reviewer calls it `fixed` or `withdrawn` with evidence and a rationale. A review that asks for changes and has unchecked material closes no finding either. What such a review finds itself is opened all the same.
- **One is enough:** as long as one approving review of a tree is incomplete, the round is, and the complete approval of another reviewer settles nothing either.
- **It holds nothing against the code:** it is no stall, it does not reopen a closed slice, and later rounds are not compared with it.
- **Resume the same reviewer for the rest:** `claude-run.sh rereview -r <sid>` on the same tree, whose prompt names the unchecked surfaces. With `not_checked_material: 0` the round counts, and the reviewer has to repeat its word on every finding that is to be closed.
- **Three incomplete rounds in a row**, each about another tree, trip `round3_non_convergence`. A surface that no round gets to is too large for one review: split the slice.
- At ship time its receipt is rejected (`material_unchecked`).

## Air-Gapped Blind Neon Critic Protocol

The critic is worth something only while it knows nothing but the task and the code. A worker on the `/swarm` board reads who wrote what, what Opus found, and which fix is under way, and then confirms it. So:

1. **Never spawn `neon-critic` on the public `/swarm` board.** Only the coordinator runs it, as a separate subagent with `invoke_subagent`, a new one for every commit. Nothing about it is posted but the hash of its prompt and, after it is recorded, its verdict.
2. **Freeze the prompt before `implement` starts.** Write `PROMPT.md` below `$CRITIC_ROOT`, an absolute path outside of every worktree and of `$GITDIR`. It holds the issue or task contract, the repository redlines to read first, the attack surfaces, the [review guardrails](#review-guardrails-for-the-reviewer-the-critic--whoever-fixes), and the form of the verdict (`approved` | `changes_requested` | `escalate_architecture`, the number of open blockers, `executed`/`traced` evidence for each). It says nothing of the design, the author, an earlier round, or Opus. Post its SHA-256 on the board (`shasum -a 256 PROMPT.md`), and use the same file for every round.
3. **Give it an unbridged clone.** The tree of `review-tree.sh` (`$RV`) leads back to the author by its `.git/collab-*` files, so the critic gets a clone of it, in a new directory `$CR` for every commit (`mktemp -d` below the directory of `PROMPT.md`: a name such as `round-2` would tell too much). The same call makes both:
   ```bash
   ./scripts/review-tree.sh --critic-dir "$CR" "$AUTHOR_WT" origin/main "$RV"
   ```
   It puts the clone into `$CR/tree` only when nothing in it leads back: no ref, no `collab*` file, and nothing in `.git` that names the review tree, the author's worktree, or their `$GITDIR`. Otherwise it exits `1` and leaves `$CR` as it was.
   - `$CR` has to be missing, empty, or made by an earlier `--critic-dir` (it holds `.ahoo-critic-root`, beside `tree` and not in it). Anything else exits `64` and is left alone, and so does a `$CR` that overlaps with the review tree or the author's.
   - One that it made before is **replaced whole**, with a `report.md` in it: record the critic first.
4. **Invoke it with a constant prompt that holds paths only:** "Read `$CR/../PROMPT.md` and do what it says. The change is `git diff HEAD^ HEAD` in `$CR/tree`. Write your report to `$CR/report.md`.", with the paths filled in. Not one word more: a summary, a round number, or "please check the fix" is a leak.
5. **Verify before you record.** The SHA-256 of `PROMPT.md` is still the posted one; if not, the verdict is void: run a new critic. Then call `record-critic` (below) from the author's worktree with `--seen-tree "$(git -C "$CR/tree" rev-parse 'HEAD^{tree}')"`: when that is not the tree of the author's clean `HEAD`, it exits `64` and records nothing, and the verdict is void as well. Remove `$CR` afterwards, so that the next critic finds no earlier report: `record-critic` has stored a copy.
6. **Keep it from Opus as well.** Set `AHOO_SWARM_DENY_READ="$CRITIC_ROOT"` for every `claude-run.sh` call (colon-separated with other paths), so that no `review` reads the prompt or a report of the critic. Both reviews start blind to each other, and the coordinator joins their findings by union.

No script enforces this protocol: `record-critic` checks the model name, the report, the commit, and the tree that `--seen-tree` names, and cannot know what the critic has read.

## Dual-Model Heterogeneous Review (`record-critic`) & Tiered Fresh Final Review

- **Record non-Claude critic sign-off (`record-critic`):** run **`Claude Opus 5.6 (xhigh)`** and **`Gemini Neon (High)`** in parallel, blind to each other, and store the critic's verdict on the clean committed tree:
  ```bash
  ./scripts/circuit-breaker.py record-critic \
    --model gemini-4-neon-high --verdict approved --open-blocking 0 --report "$CRITIC_MD" --base origin/main \
    --seen-tree "$(git -C "$CR/tree" rev-parse 'HEAD^{tree}')"
  ```
  - `--seen-tree` is the full SHA of the tree that the critic had before it. When it is malformed, empty, or not `HEAD^{tree}` here, the command exits `64` and records nothing. Without the option nobody checks that the verdict is about this commit.
  - Required when effective tier >= `T2` (effective tier is `max(declared, locked snapshot, live diff floor)` across active/closed unmerged slices of the branch, `--slice-file`, and missing contracts).
  - Model name must be ASCII non-Claude (rejects `claude`, `anthropic`, `opus`, `sonnet`, `haiku`, `fable`, and generic placeholders like `default`, `auto`, `unknown`, `none`, `test`, `human`). Verdict must be `approved`, `changes_requested`, or `escalate_architecture` (`approved` requires `--open-blocking 0`). Report must be a non-empty regular file (1 B–4 MiB); reusing a report digest for a different tree **and** patch is refused (`exit 64`). Records are immutable `0600` files in write-protected `$GITDIR/collab/critics/` and survive pure rebase via `patch_id`.
  - **Merge by union, never by vote:** any unwaived adverse critic record (`verdict != approved` or `open_blocking > 0`) on the shipped tree/patch holds with `critic_disagreement` on **every** tier including T1 — no later critic record on the same subject lifts it (only user `override --critic <record-id>` does). An adverse critic on an earlier carried commit of the same change stays blocking until the **same model** records a later approval on the shipped subject.
- **Tiered fresh final blind review (`fresh_review_required`):**
  - Requires a **fresh** blind `review` (not resumed `rereview`) on the exact shipped `tree`/`patch_id` whenever effective tier >= `T3` **or** any rework occurred (round >= 2, prior blocked/non-approved/material-unchecked review, an earlier adverse critic objection on the change, an `implement` fix, or an `architect` breaker resolution).
  - **After rework, this fresh `review` comes last.** Start it only when the receipt of the `rereview` says `verdict == "approved"`, `open_blocking == 0`, `not_checked_material == 0`, and `circuit_breaker.ledger_open == 0`, the critic has approved, and every gate is green on that commit. It gets another `$REVIEW_WT` and another `-o`. A fresh review of a tree that still has to change is paid for nothing, and each finding that it adds costs another round. Both reviews are one round.
  - An R1 fresh approval with zero blockers passes on every tier with no second run. A trivial or partial-diff commit does not clear rework — only a fresh, sound, whole-change approved, converged review with an empty ledger resets lineage.
  - User-only subject-bound waivers (`force_ask`, bound to `HEAD`'s tree/patch): `circuit-breaker.py override --scope <scope> --reason "<why>" --fresh [--base REF]` and `--critic <record-id>|missing [--base REF]`.

If Opus returns `status=refused` on a security review, do **not** reword the prompt to evade the classifier; route the review cleanly to `Gemini Neon (High)` and document the disposition.

## Round 2+ — Warm `--resume` Delta Re-Review

1. Rebuild `$REVIEW_WT` at the **same path** via `review-tree.sh`, and generate `git range-diff` inside `$AUTHOR_WT` (the rebuilt `$REVIEW_WT` is a fresh 2-commit shallow repo and no longer holds the previous neutral commit) between the previous neutral commit (or previous branch `HEAD`) and the new commit.
2. Invoke `claude-run.sh rereview -r "$(cat "$OUT_R1/session_id")" -C "$REVIEW_WT" -s ./schemas/findings.json -p "$DELTA_MD" -o "$OUT_R2"`.
3. Put the `range-diff` and every prior finding ID's disposition in stdin (`$DELTA_MD`); require Opus to check for secondary "fix A breaks B" regressions and emit updated statuses (`fixed` / `withdrawn` / `open`) with `evidence` (`executed` or `traced`) and concrete `disposition_rationale` for every prior blocking ID.
4. **Findings ledger closure:** `circuit-breaker.py` tracks every blocking finding in `findings_ledger` (keyed by `<id>@<sid8>`). Closing an open finding requires:
   - `fixed`: the originating session (by bare `<id>`) or another reviewer in the same scope addressing the full `<id>@<sid8>` (or `<id>@<sid>`) ledger key, `evidence` in `{"executed", "traced"}`, `disposition_rationale` >= 20 characters, AND changed code (both `tree` and `patch_id` differ from when it was open).
   - `withdrawn` or downgrade to open `minor`: **only the originating session**, `evidence` in `{"executed", "traced"}`, and `disposition_rationale` >= 20 characters (allowed on the same tree).
   - **Cross-scope findings (e.g. after a branch rename):** an open finding recorded in another scope is not settled by a fresh reviewer on the new scope; `open_findings` names the owning scope and session so the caller can resolve it via `rereview -r <sid>` (which resumes in the owning scope) or an explicit user `circuit-breaker.py override --scope <scope> --reason "<why>" --review <sid>`.
   - Omitting a prior blocker, downgrading without rationale, claiming `fixed` on unchanged code, or having another session withdraw it leaves the finding open (`REVIEW_NOT_SETTLED` on stderr; `ship-gate.sh` holds with `open_findings` or `review_disagreement`). A fresh reviewer approving the same tree after a blocker also holds with `review_disagreement`, even across branch renames; only `rereview -r <blocking-sid>` (with valid withdrawal), a real fix + `fixed`, or an explicit user `circuit-breaker.py override --scope <scope> --reason "<why>" --review <sid>` resolves it.
5. **One `rereview` per tree**, also when several sessions have open findings: resume the session with the most severe one, and pass it the findings of the others by their full ledger key (`<id>@<sid8>`). It can close those as `fixed`; only `withdrawn` and a downgrade need the session that found them.
6. **Circuit breaker:** `claude-run.sh` counts the rounds itself through `circuit-breaker.py` and exits `76` when the loop does not converge. Stop patching then, and do what `required_action` in `receipt.json` (and on stderr) says.

**Gates before speed:** every acceptance gate of the slice has to pass on the exact tree that is reviewed and shipped (`circuit-breaker.py test --gate <id>`), including full-repository, Docker and cross-module suites. A warm prompt cache is a saving, never a reason to defer a gate. Resume the reviewer from the same `$REVIEW_WT` path.

## When the Loop Trips (Exit `76`)

A round is one reviewed state of the tree: several reviews of the same tree count as one, and a changed tree makes a new round (`review` and `rereview` require a clean working tree and exit `64` on any uncommitted change, including untracked files). A round converges only when every review in it is `approved` with no open blocker, so a review without `-s ./schemas/findings.json` never does, and one that left material surfaces unchecked does not either ([incomplete reviews](#incomplete-reviews-review_unsound)). `review_rounds` in the telemetry counts distinct trees as well.

A round trips once. A second review of the same tree, which was running already when the first one tripped the breaker, exits `76` too, but with `tripped: false`, unless it asks for a stronger action or returns `escalate_architecture`. Its findings go into the ledger all the same.

| Rule | Trips when | Goes to |
| :--- | :--- | :--- |
| `escalate_architecture` | any review returns that verdict, in any round (highest precedence) | `architect` at once |
| `round3_non_convergence` | Round 3 has not converged (incomplete rounds are not counted), or three incomplete rounds came in a row | `implement` first |
| `round2_no_progress` | Round 2 has at least as many open blockers as Round 1 | `implement` first |
| `round2_same_file` | Round 2 has more than half as many as Round 1, and a new one lies in a file that was blocked before | `implement` first |
| `new_severe_blocker` | Round 2+ opens any new `critical` or `high` blocker not already open at `critical`/`high` in the prior round (a same-ID finding from another reviewer counts as known only if it names the same file **and** was already `critical`/`high`; escalating an open `medium`/`minor` finding to `critical`/`high` or reopening a closed finding counts as new), even when total blockers dropped | `implement` first |

- **`implement` first:** hand **all** open blockers to one bounded `implement` run instead of patching them one by one. A successful run clears the breaker and starts a new cycle of rounds.
- **`architect` second:** if an `implement` fix already ran and the loop trips again, the same rules ask for `architect`. The run that built the slice before its first review is no such fix. Two fixes in a row that each end in a blocked review trip `implement_stall`, which goes there as well.

Tell the two kinds of `76` apart by stdout:

- `ok <receipt>`: the review ran and its findings count, but it tripped the breaker (`circuit_breaker.phase == "record"`). Use its findings for the `implement` run.
- `breaker_refused <receipt>`: refused before launch, so there are no findings (`circuit_breaker.phase == "preflight"`, zero cost). Resolve the breaker instead of calling again.

**`T2`–`T4` slices, live floor & missing contracts (`architect_routing`, `tier_routing`, `slice_missing`, `missing_contract`):**
- Always create or update slice contracts via `circuit-breaker.py slice-init [--requires-architect]` (never hand-edit `$GITDIR/collab/slices/*.json`, which hooks write-protect).
- Once `$GITDIR/collab` has visible swarm state, production-grade changes (including `sensitive_config`: `ci`, `build`, `infra`, `control`, `security`; never exempted by `test_paths`) with no slice contract for the branch are always refused with `76` (`slice_missing`, `required_action=slice_init`).
- A contract is local to the branch that it names, so a renamed or new branch needs its own `slice-init` (`--force` takes over the id of the old one). When the contract of an unmerged T3/T4 slice that this branch has worked on was deleted or given to another branch, `ship-gate.sh` holds with `missing_contract` (`required_action=restore_slice`): restore it via `circuit-breaker.py slice-init --force --id <id> --tier <tier> --branch <this>` (a lower tier takes no effect), or have the user run `override --scope branch:<this> --slice <id>`.
- What a new branch (or a detached `HEAD`) does inherit from the unmerged commits of another scope that it carries, also after a message-only amend or a pure rebase: open blocking breakers and adverse critic objections, and with either the rework that asks for a fresh final review; open findings on them hold the ship too. Note: a content-changing amend under a new branch name is not detected by commit/tree/patch-id matching alone.
- When a `T4-high-risk` slice (or a slice with a missing or malformed tier), a slice with `requires_architect: true`, or an unrouted effective `T3` slice with architect evidence (`control`/`security`/`infra` sensitive config, high-risk surface tokens, or >= 3 manifest modules / >= 4 top-level dirs) matches the branch, `architect_routing` requires a real, non-synthetic `architect` run before `implement` or production reviews.
- When a `T2-localized`, `T3-cross-file`, or `T4-high-risk` slice matches the branch — or when the live diff tier floor raises a declared `T1` slice (`> 1` production-grade file, `> 10` changed lines, `hooks`/`scripts` segment, or any `sensitive_config`), or post-`implement` hand edits re-lock the slice (`>= 3` new production-grade files, any new `sensitive_config`, or `> 200` added lines) — `review` and `rereview` are refused with `76` (`tier_routing`) until a successful `implement` run covers it (legacy T2 slices closed before the upgrade stay satisfied unless their contract is edited). Diffs that only touch docs, non-sensitive configuration, or tests pass. If the guard cannot tell what changed, it refuses as well (T1 passes preflight and holds at `gate` with `UNKNOWN_BASE`): pass `-M origin/<base>`. An explicit, valid base branch replaces the default branch as the comparison base when it is distinct from `HEAD` (e.g. `develop`, `origin/release/1.0`) or remote-backed. Relative revisions, tags, raw commits, the current branch, `-M HEAD`, a `-M` that does not resolve, and a local throwaway branch at `HEAD` that hides committed history never narrow the change: the guard still counts everything since the default branch, or fails closed.
