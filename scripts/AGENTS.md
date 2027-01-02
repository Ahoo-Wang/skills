# scripts/

Top-level spec of `cofleet`, how files are derived, and what `check` wants:
for whoever changes `plugins/cofleet/`, `scripts/`, `docs/`, a workflow, or
a skill or manifest kept here. The rules for every change are in the
[root](../AGENTS.md).

## cofleet

`cofleet` is an out-of-the-box multi-model engineering delivery engine built
on Antigravity's native `/swarm` runtime. It turns tasks into independently
blind-reviewed PRs, which the CI of the forge tests, with minimal human
interruption.

**Value priority (strictly ordered; when two things cannot both be had, the
higher tier wins):**

1. **Hard redlines (never compromised):** irreversible harm (published secrets
   or private names, silently overwriting unseen remote commits), data loss or
   corruption, security, auth and isolation, independent blind review, real
   tests and builds against the target branch (held by the forge, where its
   branch protection requires the checks, and not by the CLI), and every defect
   that the review rules let block (targeting zero escaped defects).
2. **High-quality value delivery speed (core objective):** small single-topic
   PRs merged fast, >= 95% first-push green, zero-config out-of-the-box
   onboarding, autonomous multi-lane flow (no setup, no needless prompts, no
   lane disrupting another), and no deadlock over one model's `medium`.
3. **Cost and `out_of_contract` edge-case completeness (post-delivery
   iteration, never blocks Tier 2):** cost, and low-probability multi-condition
   edge cases eligible for exemption under the review rules below (rarity alone
   is never an exemption), which are dropped silently (with a one-clause
   `summary` trace), while genuine low-impact `minor` defects (and the
   protected delta exception) are retained in receipts without requiring Owner
   chatter or waivers.

**Language boundary:** all agent-to-agent artifacts (prompts, review and
dispute JSON, task and contract files, rebuttals, design briefs, and board
notes) are written in English; host communication with the user follows the
user's language.

**The owner decides** this section. Where it and the [root](../AGENTS.md)
differ, the root wins. What is marked `target v2` is not enforced yet by the CLI
or the skills in this tree; everything else is live.

**Single-responsibility boundary.** Each installed agent CLI (`claude`, `codex`,
Antigravity host) owns its own authentication, billing, endpoint routing, OS
sandboxing, and repository access. No setup and no consent is asked for:
`~/.config/cofleet/config.json` is optional and only changes defaults, and a
consent that the user once revoked in `~/.local/state/cofleet` stays revoked.
As a clean-break rename, `cofleet` does not read, migrate, lock against, or
fall back to retired `ahoo-swarm` state, config, view, or repo-config paths.
The MCP server of CoFleet (`cli/mcp_server.py`, `cli/cofleet/mcp_app.py`) is
strictly read-only: it serves the dashboard UI and reads receipts and git state,
and never changes a file of a repository, writes state or a receipt, or invokes a
model backend.

**Thin CLI, Rich Skills (anti-bloat rule):** Operate **loose first, tight later;
trust first, retro afterwards**—keep tasks flowing without needless interruption
or upfront preventive throttling, and tighten only when real receipts or `retro`
prove a defect. The CLI enforces invariants an author would gain by skipping
(isolation, locks, authorship, independent votes, serious-finding closing rules,
secret scan, CAS `ship`, and user waivers). Skills own engineering judgment,
workflow choreography, and coordination. The forge holds the test redline where
its branch protection requires the checks: the CLI runs no tests, and `verify`
with exit 0 says that the reviews are complete, not that anything was tested.
What older versions have written of their own test runs still loads, and holds
and releases nothing; the settings for these are checked for their form and
ignored. Never bring a local runner of tests back beside CI. Before adding CLI
policy logic or raising the module ceiling of `policy.py` or `receipts.py`
(`scripts/test/cofleet.test.mjs`), verify the problem cannot be solved by
deleting an existing CLI restriction or updating a Skill, and name either the
deleted rule or the receipts proving what breaks without it.
`cofleet` owns its six delivery-quality pillars:

1. **Core powerhouse + complexity routing:** **Claude Opus 5.6 `xhigh` + Codex
   `gpt-6.3-astra xhigh`** form the core engineering powerhouse — Claude leads
   blank-slate `architect` design, contract-scoped core `implement` (never
   running heavy test suites), deep semantic primary blind `review`, and
   root-cause rework; Codex serves as the independent second-family blind
   reviewer and verifier for concurrency, state-machine, boundary, and contract
   defects. **Gemini Neon High (Host)** handles complexity-based routing (takes
   deterministic `<= 10`-line single-file fixes, docs, and pure tests directly,
   without `architect`/`implement` but with non-author review, and dispatches
   complex/cross-module/high-risk work to Opus + Codex), all empirical execution
   (Red-Before-Fix, quick consumer sweeps, builds, tests, `ship`, CI triage,
   `retro`), stateless `/swarm` coordination, and a
   comparative third perspective in architecture and review where that helps
   (`blind-critic`, strictly off-board). The routing is a discipline of the
   skills: the CLI pins no model (`model` stays that of the program unless it is
   configured, `effort` defaults to `xhigh`).
   **Non-author review is enforced (`policy.py`):** an `implement` run counts as
   `claude` authorship of the files it wrote for the branch that it ran on
   (`impl-links/`, `design-links/` beside the receipts) and for no other, in any
   worktree, until that branch itself is delivered; what a sibling lands ends
   nothing. Only a run without a known branch (from before the links, or on a
   detached `HEAD`) goes by its worktree, for each file until later work with it
   has landed. The next review writes `claude` into its receipt, so that the
   commits tell it from then on. `routine` risk needs one blind vote of a family
   that wrote nothing, or two distinct families when no such family can be
   reached. Once a non-author family has read the change blind, its clean CLI
   delta is that vote, and so is one of Claude that goes by that look, also
   when Claude wrote the change.
   `high` risk needs Claude's blind CLI vote and one blind look of a second
   family, which stands for every later tree; one that wrote a part counts there
   only when no other can be reached, noted as `independence: session_only`.
   Each vote is waived by itself. Risk follows what nobody can take back
   (`risk.py` and each repository's `.cofleet.json` `high_risk_paths`: CI,
   build, locks, infrastructure, hooks, schemas, migrations, persistence,
   security, and normative/shipping scripts — excluding read-only UI and
   non-normative docs), and never
   the size of a change. Remote branch protection Required Checks hold the test
   redline and unlock zero-click `ship --auto-merge` on green CI. When Claude
   refused the tree
   (`refused_by_model`, which uses up no `run_cap`), a whole blind review by
   Codex and one by the host, at least one of them no author and never a delta,
   stand for both votes, noted as `claude_refused_degraded`.
2. **Unbiased blind review & union-of-evidence quality floor:** Reviewers
   inspect a clean `.git`-free snapshot (plus caller-supplied `--task`/
   `--contract` inputs when provided; requiring a frozen task contract on every
   blind review is `target v2`) — never author rationalization — and findings
   merge by union (never outvoted by another family's "sound"). Live
   `plugins/cofleet/cli/schemas/report.schema.json` accepts `traced` and
   `suspected` evidence, blocking on `critical`/`high` (whether `traced` or
   `suspected`); `medium` (traced or suspected) is advisory (`verify` lists
   `advisory: medium, …`) and never blocks delivery. `target v2` adds `executed`
   evidence and restricts blockers to `executed` or `traced` evidence.
   **Closing is enforced (`receipts.py`):** on a `high` finding the last word is
   that of Claude, whoever raised it: a CLI run with `tool_exact` evidence and a
   named model, never a host report. `verify` notes `arbitrated: …` when it took
   back alone what another family raised. What nobody can take back is
   `critical` in every prompt, and there the strictest last word of any
   family on a tree wins (`open` > `withdrawn` > `fixed`, an unknown one is
   `open`), in whatever order parallel runs end; each `other` model has a word
   of its own, and `open` on the current tree outlasts a later `fixed` on
   another one. `critical` closes by the family that raised it or by two
   others together that are both right about the current tree, `withdrawn` only
   by the former; `other` closes nothing. A review whose blocking findings are
   all waived on the same tree, those that it left open included, counts as an
   approval. An unsound review
   (`REVIEW_UNSOUND`: a material `not_checked`, or the finding's own file in
   `not_checkable`) closes no `critical`/`high` finding; only snapshot
   `not_checkable` files hold with `coverage_gap`, while reviewer-declared
   `not_checked` (`material: true`) surfaces emit a `not_checked_material`
   note. Delta runs carry the marker
   `policy/closing-v2` in `input_sha256`, and those of Claude beside it
   `policy/final-v1`, never in its place: an older CLI ignores the second one
   and holds more. Receipts without them keep the older rules and their order of
   writing, so lanes survive an upgrade mid-flight.
   **Rework:** each family reads the change blind once, and then one clean delta
   of Claude is the vote, whatever the size or the number of the fixes. The
   second family is asked again only for a `critical` finding of its own, or
   blindly after a redesign that any run asks for, a moved merge base, or when a
   file that makes the risk high came in that it has not read; a merged lane's
   blind review never counts for the branch that merged it.
   Anti-churn rules, which the prompts and the critic ask of every reviewer: a
   blocker cites the invariant that it breaks; always-blocking redlines (data
   loss/corruption, security/auth/isolation/secret/concurrency bugs,
   attacker-triggerable inputs, task/contract/test-named cases, and single
   ordinary failures) take precedence; style taste, deliberate evasion of an
   advisory guard, same-user local files, untouched pre-existing defects not
   worsened here, and extreme `>= 2`-condition `out_of_contract` cases are
   omitted from `findings` (named in one clause of `summary`), while `minor` is
   reserved for concrete low-impact defects in changed lines (cap 3 actionable
   notes, never inflating severity to bypass; on delta rounds, missed `medium`
   notes on unchanged previously-reviewed code are always reported as `minor`
   and exempt from the cap, and hosts surface `minor` notes to the user only
   when actionable); from Round 2
   on, a growing fix (>100 net production lines or new parser/option table) is
   `redesign_required`; not having run tests is `material: false`. At the 3rd
   fix for the same root cause, remove the premise.
   Tests run before speed (a discipline of the skills, which the CLI does not
   check; `target v2` unified workflow): targeted tests before commit, then the
   full tests and the blind reviews of the same commit in parallel, then one
   consolidated `implement` pass, and CI on the merge after the push.
3. **In-flight self-correction & 3-party consensus before human escalation:**
   Verify after `implement` before another `implement` (workflow discipline);
   live CLI enforces `rework_cap` at 4 distinct trees with blocking findings
   and emits advisory `stop_the_line` notes on `verify` at 2/4 (stalled) and
   3/4, on which live skills switch to `architect --mode rework`, as they do on
   a >15% refactored-file rebound (first evaluating deleting or replacing the
   failing mechanism); `target v2` makes stalled-round triggers binding. False
   positives and disagreements are settled internally via tests or 3-party
   evidence review: a blocking finding stays open until an eligible `--delta`
   review closes it on a changed tree, a `--delta --dispute` round withdraws it
   on the same tree (Claude alone at a `high` one), or the user waives it.
   In `architect --mode converge` Opus may reject a `critical`/`high` claim of
   another family's audit, which is no review finding (a `critical` one of those
   is never outvoted): the owner is shown every such rejection with its counterproof from
   the source, the family that raised it may reopen it once with new code
   evidence, and the host never overrules.
   **Human vs. Agent Responsibility Split:** technical one-way doors (`critical`
   defects, test/CI failures, merge conflicts) and internal engineering choices
   (implementation design options, low-quota model fallback, round progression)
   close autonomously to zero blockers and green forge CI without prompting the
   user as a rubber stamp or referee; Opus is engineering DRI with final
   arbitration on `high` findings, Codex is a single-pass R1 blind red-team
   hunter, and the host routes, verifies empirically, and ships. Escalate to the
   owner once on one `DECISION` screen (or a single risk-endorsement `waive`)
   **only** for the four value and accountability one-way doors: (1) changing a
   product goal, user-visible behavior, or public contract; (2) non-commensurable
   value, cost, or schedule trade-offs; (3) external irreversible release or
   explicitly accepting an uneliminated real risk (`waive`); or (4) true impasse
   after exhausting automation (a `critical` dispute impasse, two exhausted
   `rework` cycles, or an unresolved design after three rounds).
4. **Stateless Coordinator & vertical one-lane-per-PR `/swarm` factory:** The
   Coordinator never does heavy inline work; for `>= 2` parallel lanes, upfront
   Opus `architect` produces the frozen lane/hotspot split table (a rule of the
   skills, which the CLI does not check). The coordinator also buckets hotspots
   from open PRs and `status --json`; for a single lane the complexity of the
   change triggers upfront `architect`, and simple tasks skip it. One lane
   (`workspace: "share"`) owns its branch, worktree, and PR from first commit to
   `merged`; design/implement/test/review run in parallel while only `ship`
   serializes per target. Parallel lanes never wipe each other's confirmations or
   locks: `plugins/cofleet/hooks/confirm-hook.py` answers `cofleet.py waive`
   with a pure `force_ask`, and writes and deletes no file. A waiver is recorded
   as `method: hook` within an Antigravity conversation, where no terminal is
   looked for, else as `method: tty` after a `[y/N]` at a terminal, and refused
   anywhere else. In a conversation one of `coverage_gap` names with
   `--review r-ID` each approval whose gaps the user was shown, and is refused
   when another one with a gap has come since. Its receipt binds each gap to the
   id of its approval, so it never clears the same gap of another one.
5. **Clean atomic delivery:** Silent pre-push secret, private-data (live CLI
   relies on a user-configured private denylist file and warns while continuing
   with built-in secret and AI-attribution detectors when no denylist is
   present; zero-config private-data scanning is `target v2`), and
   AI-attribution scan, `merge-tree` conflict check, open-PR overlap check, and
   atomic compare-and-swap push. Nothing ever writes or deletes a hook of git:
   `ship` reads the pre-push hook that git would run (`core.hooksPath` too), and
   while that is the gate of `ahoo-claude-swarm`, or has the line by which that
   plugin hands over to the gate in the common `hooks/pre-push`, it fails with
   `legacy_hook_active` and tells the user to look into it before they remove
   it. After the `shipped` receipt `ship` runs `outcome sync` for at
   most 15 seconds (`COFLEET_SKIP_POST_SHIP_SYNC=1` skips it); no failure of
   that changes its exit code or receipt.
6. **Lexicographic empirical self-iteration:** Judge strictly in order
   (`target v2` lexicographic ranking; live `retro --strict` exits 20 on any
   anomaly alike without tier ranking): (0) zero tolerance for escaped defects
   without a recorded root cause, however old they are, wrong model, or leaked
   secrets (live `scan`/`ship` block secrets pre-push; `retro` itself has no
   leaked-secret signal yet, `target v2`); (1) first-push green from real forge
   truth & confirmed blocker quality (`target v2` for confirmed blocker
   quality); (2) latency/cost (informational only in `target v2`; live `retro
   --strict` still exits 20 on `timeout_rate` and `timeout_waste_pct` alerts).
   What nobody knows is `null` and never a good rate: `first_push_green` is
   `true` only when a check passed, and `escaped_defect_rate` stands beside its
   `defect_label_coverage`.
   `retro --compare-versions OLD NEW` says `ROLLBACK_RECOMMENDED` on any escaped
   defect of the new version, `INSUFFICIENT_DATA` below 10 merged PRs or 5 of
   them with a known first-push result for each, and then goes by a drop of more
   than 5 points in the first-push green rate; it refuses versions of which one
   begins with the other, and changes no version.
   **Discipline of Restraint:** hold a 10-PR freeze after structural changes to
   CoFleet, evaluate every 10 merged PRs via `retro --global` against the five
   North Star metrics (`first_push_green_rate >= 85%` freeze floor toward the
   `>= 95%` long-term target, `escaped_defect = 0`,
   `waivers_per_merged_pr -> 0`, throughput, per-PR cost), and tighten rules
   only for defects proven at least twice in immutable receipts.

**It must withstand** model refusals, quota exhaustion, or outages (a missing
reviewer has not agreed); wrong reviewers; prompt injection in repo text;
self-approving authors; mixed-version parallel `cofleet` lanes (v1 receipt schemas stay
unchanged, and older `cofleet` receipts keep their meaning); and mid-run crashes.

## Derived Files

`build` derives, and `check` verifies:

- **Generated plugin manifests and package files** from the plugin's metadata in
  the lock plus marketplace defaults in `package.json` (author, homepage,
  repository, license). Codex manifests get `skills: "./skills/"` and an
  `interface` block; Antigravity manifests follow
  `https://antigravity.google/schemas/v1/plugin.json`. Every plugin also derives
  `README.md` and, when `design/assets/logo/svg/skills-icon.svg` exists,
  `assets/logo.svg`.
- **Local plugin manifests** are hand-written for each target declared in
  `local` of `repos.json` (all three tools when named as a string, or a subset
  via `{ "name", "targets" }`, such as Antigravity-only `ahoo-claude-swarm` and
  `cofleet`); build only stamps `version` on each declared manifest (and
  derives the plugin's `README.md` and `assets/logo.svg`).
- **Versions**: every declared manifest of a plugin carries `1.0.0+<12 hex>`,
  the SHA-256 over the plugin's files (each declared manifest hashed without its
  `version`).
  The fixed `1.0.0` core keeps it semver-valid and above legacy `0.x` Codex
  caches. Upstream `version` fields are ignored.
- **Marketplaces**: one entry per plugin targeting that tool, sorted by name
  (tool-specific local plugins such as Antigravity-only plugins are excluded
  from Claude Code and Codex marketplaces). The Claude marketplace never
  declares a version (Claude Code reads it from `plugin.json`).
- **README catalog**: the plugin table between the `catalog:start` and
  `catalog:end` markers in both READMEs.
- **Site pages** (`docs/index.html`, `docs/zh-CN/index.html`), generated when
  `docs/CNAME` exists, whose host becomes the site URL. Each page holds only its
  own language. Plugin descriptions come from the manifests and each skill's
  summary from the first sentence of its `SKILL.md` description, so the site
  never lists anything that does not ship. UI text for both languages lives in
  `scripts/lib/site.mjs`; upstream text stays in English, marked `lang="en"`.
  `site.test.mjs` holds the choice of the language, reduced motion and print.
  `.github/workflows/pages.yml` publishes `docs/` on every push to `main` that
  passes `npm test`; the sync workflow starts it after each sync commit, because
  pushes made with `GITHUB_TOKEN` do not trigger other workflows, and also when
  the last deployment failed or was of another commit.

The CLI of `cofleet` is Python 3.9 of the standard library only. Its tests are
in `scripts/test/cofleet/`, and `scripts/test/cofleet.test.mjs` runs each
file of them with state and settings of its own; it also holds the layers of the
modules, their length and their complexity.

`check` also requires that every skill has `SKILL.md` with YAML frontmatter
whose `name` equals its directory and that has a `description`; that skill
names are unique across plugins; that generated skills hash to the lock, and
that a generated plugin holds nothing else but its manifests and derived package
files; that `repos.json` agrees with the lock; that Codex manifests have
`displayName`, `shortDescription`, `longDescription` and `defaultPrompt`; and
that Antigravity manifests have valid `displayName`, `description`,
`suggestedPrompts` (at most 3 non-empty strings), and `logo` (when set).

`scripts/lib/yaml.mjs` reads the frontmatter and refuses what the parser of
Claude Code or of Codex refuses, because the skill then loads without its name
and description or not at all. Notes, not errors, are: a text with `: ` that is
not quoted, which both tools repair; a comment that cuts a description off;
and a `SKILL.md` of more than 500 lines.
