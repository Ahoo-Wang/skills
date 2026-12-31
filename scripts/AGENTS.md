# scripts/

Top-level spec of `ahoo-swarm`, how files are derived, and what `check` wants:
for whoever changes `plugins/ahoo-swarm/`, `scripts/`, `docs/`, a workflow, or
a skill or manifest kept here. The rules for every change are in the
[root](../AGENTS.md).

## ahoo-swarm

*(Status: this section states `ahoo-swarm`'s target v2 specification; items
marked `target v2` are not yet enforced by the CLI/skills in this tree, and
where the shipped code or skills under `plugins/ahoo-swarm/` differ, they
describe today's live behavior. The section stays on trial until the v2 series
— including PR 1 zero-config/hook isolation and PR 2 non-author review &
receipt enforcement — lands.)*

`ahoo-swarm` is an out-of-the-box multi-model engineering delivery engine built
on Antigravity's native `/swarm` runtime. It turns tasks into tested,
independently blind-reviewed, merge-ready PRs with **absolute high-quality
delivery first** (targeting zero escaped defects and >= 95% first-push green)
and minimal human interruption.

**The owner decides** this section. Where it and the [root](../AGENTS.md)
differ, the root wins.

**Single-responsibility boundary.** Each installed agent CLI (`claude`, `codex`,
Antigravity host) owns its own authentication, billing, endpoint routing, OS
sandboxing, and repository access — `target v2` removes mandatory
`~/.config/ahoo-swarm/config.json` and per-repository consent ceremonies (live
CLI still reads user/repo config, checks configured provider/base_url routing,
and enforces consent). `ahoo-swarm` owns its six delivery-quality pillars:

1. **Core powerhouse + complexity routing (`target v2` strategy; live CLI
   defaults `model` and `effort` to unset/configured values, defaults review to
   Claude, treats Codex as an optional second backend with host-vote fallback,
   and accepts fresh-session CLI votes even from an author's own model family
   with only an `independence: session_only` note on high risk — enforced
   non-author review is `target v2`):** **Claude Opus 5.6 `xhigh` + Codex
   `gpt-6.3-astra xhigh`** form the target core engineering powerhouse — Claude
   leads blank-slate `architect` design, contract-scoped core `implement` (never
   running heavy test suites), deep semantic blind `review`, and root-cause
   rework; Codex serves as the primary non-author second-family reviewer for
   concurrency, state-machine, boundary, and contract defects. **Gemini Neon
   High (Host)** handles complexity-based routing (deterministic `<= 10`-line
   single-file fixes, docs, and pure tests skip `architect`/`implement` while
   keeping non-author review; complex/cross-module/high-risk work routes to Opus
   + Codex), all empirical execution (Red-Before-Fix, quick consumer sweeps,
   local/merged gates, `ship`, CI triage, `retro`), stateless `/swarm`
   coordination, and comparative third-family blind review (`blind-critic`,
   strictly off-board).
2. **Unbiased blind review & union-of-evidence quality floor:** Reviewers
   inspect a clean `.git`-free snapshot (plus caller-supplied `--task`/
   `--contract` inputs when provided; requiring a frozen task contract on every
   blind review is `target v2`) — never author rationalization — and findings
   merge by union (never outvoted by another family's "sound"). Live
   `plugins/ahoo-swarm/cli/schemas/report.schema.json` accepts `traced` and
   `suspected` evidence, blocking on `critical`/`high` (whether `traced` or
   `suspected`) and `traced` `medium`; `target v2` adds `executed` evidence and
   restricts blockers to broken invariants with `executed` or `traced`
   evidence. Live delta reviews may close findings without checking
   `not_checked.material`, and two eligible deltas (Claude + Codex) can satisfy
   high-risk rework within delta limits; `target v2` enforces that incomplete
   reviews (`not_checked.material=true`) close no serious findings and that
   rework on high-risk changes requires fresh blind verification. Three
   anti-churn rules (`target v2`): at the 3rd fix for the same root cause,
   remove the premise; from Round 2 on, a growing fix (>100 net production
   lines or new parser/option table) triggers redesign; deliberate evasion of
   an advisory guard is `out_of_contract` (`minor`). Gates run before speed
   (`target v2` unified workflow; live `multi-lane-swarm` runs blind reviews
   and gates in parallel, while other live skills allow different gate/review
   orders and local gates depend on target-branch and repo gate config, with
   `ci_only` allowing high-risk local verification when no gates are declared):
   targeted checks before commit, then parallel blind reviews + full/merged
   gates, then one consolidated `implement` pass.
3. **In-flight self-correction & 3-party consensus before human escalation:**
   Verify after `implement` before another `implement` (workflow discipline);
   live CLI enforces `rework_cap` at 4 distinct trees with blocking findings
   and emits advisory `stop_the_line` notes on `verify` at 2/4 (stalled) and
   3/4 (on which live skills switch to `architect --mode rework`), while
   `target v2` makes stalled-round triggers binding and adds the >15%
   refactored-file rebound trigger for Stop-the-Line `architect --mode rework`
   (first evaluating deleting or replacing the failing mechanism). In
   `target v2`, false positives and disagreements are settled internally via
   tests or 3-party evidence review (live CLI keeps open blocking findings
   until closed by an eligible `--delta` review on a changed tree or waived by
   the user). **Ask the user only when** (`target v2`; live CLI still requires
   confirmation for consent, waivers such as `rework_cap`, and
   confirmation-gated commands, and live skills also ask the user to choose an
   `architect` design, configure billing mode and local gates, and approve
   low-quota model switches) the 3-model team still disagrees after examining
   evidence, when product/goal/contract trade-offs require owner judgment, or
   when an irreversible redline cannot be auto-fixed.
4. **Stateless Coordinator & vertical one-lane-per-PR `/swarm` factory:** The
   Coordinator never does heavy inline work; in `target v2`, for `>= 2`
   parallel lanes, upfront Opus `architect` produces the frozen lane/hotspot
   split table (live skills have the coordinator bucket hotspots from open PRs
   and `status --json`, trigger upfront `architect` by change complexity while
   allowing simple tasks to skip upfront `architect`, and already ask for a
   write-set/parallel-group table in multi-PR upfront designs — `target v2`
   makes that frozen split table mandatory for `>= 2` lanes). One lane
   (`workspace: "share"`) owns its branch, worktree, and PR from first commit to
   `merged`; design/implement/test/review run in parallel while only `ship`
   serializes per target. In `target v2`, parallel lanes never wipe each other's
   confirmations or locks (live `plugins/ahoo-swarm/hooks/confirm-hook.py` drops
   all pending confirmation tickets on any `run_command`, so live multi-lane
   runs pause sibling commands during a confirmation window).
5. **Clean atomic delivery:** Silent pre-push secret, private-data (live CLI
   relies on a user-configured private denylist file and warns while continuing
   with built-in secret and AI-attribution detectors when no denylist is
   present; zero-config private-data scanning is `target v2`), and
   AI-attribution scan, `merge-tree` conflict check, open-PR overlap check,
   atomic compare-and-swap push without mutating `.git/hooks`, and automated
   outcome sync (`target v2`; live CLI runs outcome sync explicitly via
   `outcome sync` or `retro --sync`, not inside `ship`).
6. **Lexicographic empirical self-iteration:** Judge strictly in order
   (`target v2` lexicographic ranking; live `retro --strict` exits 20 on any
   anomaly alike without tier ranking): (0) zero tolerance for unresolved
   escaped defects (unwindowed in `target v2`; live `retro` alerts over its
   safety window), wrong model, or leaked secrets (live `scan`/`ship` block
   secrets pre-push; `retro` itself has no leaked-secret signal yet, `target
   v2`); (1) first-push green from real forge truth & confirmed blocker quality
   (`target v2` for confirmed blocker quality); (2) latency/cost (informational
   only in `target v2`; live `retro --strict` still exits 20 on `timeout_rate`
   and `timeout_waste_pct` alerts). Repeated deterministic `gate_escape`
   promotes a local gate and plugin changes pass 10-slice canary comparison
   (`target v2`; live `retro --compare-versions OLD NEW` reports metric deltas
   without an automated 10-slice canary gate or auto-promotion).

**When two things cannot both be had**, the upper one wins: (1) irreversible
harm (published secrets/private names, silently overwriting unseen remote
commits); (2) sound delivery (independent blind review and real target-branch
verification); (3) autonomous zero-config multi-lane flow (`target v2` for
zero-config and sibling-safe confirmations: no setup, no needless prompts, no
lane disrupting another); (4) speed and cost.

**It must withstand** model refusals, quota exhaustion, or outages (a missing
reviewer has not agreed); wrong reviewers; prompt injection in repo text;
self-approving authors (`target v2` enforces non-author review; today
independence comes from a fresh session and a CLI review by the author's own
family still counts); mixed-version parallel lanes (v1 receipt schemas stay
backward-compatible); and mid-run crashes.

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
  `ahoo-swarm`); build only stamps `version` on each declared manifest (and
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

The CLI of `ahoo-swarm` is Python 3.9 of the standard library only. Its tests are
in `scripts/test/ahoo_swarm/`, and `scripts/test/ahoo-swarm.test.mjs` runs each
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
