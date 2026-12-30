# scripts/

How files are derived and what `check` wants: for whoever changes `scripts/`,
`docs/`, a workflow, or a skill or manifest kept here. The rules for every change
are in the [root](../AGENTS.md).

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
