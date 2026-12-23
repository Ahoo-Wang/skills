import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { PATHS, loadPlugins } from "../lib/catalog.mjs";

const root = fileURLToPath(new URL("../..", import.meta.url));

// An installed skill has no other way back to this repository. Skills of
// generated plugins point to their source repository, which owns the text.
test("every skill kept here ends with where to report that it is wrong", () => {
  const template = "skill.yml";
  assert.ok(fs.existsSync(path.join(root, ".github/ISSUE_TEMPLATE", template)));
  const link = `https://github.com/Ahoo-Wang/skills/issues/new?template=${template}`;
  const plugins = loadPlugins(root).plugins.filter((plugin) => plugin.kind === "local");
  assert.ok(plugins.length > 0);
  for (const plugin of plugins) {
    for (const skill of plugin.skills) {
      const text = fs.readFileSync(path.join(root, PATHS.plugins, plugin.name, "skills", skill, "SKILL.md"), "utf8");
      const last = text.slice(text.lastIndexOf("\n## "));
      for (const part of [link, `[Skill] ${skill}: `]) {
        assert.ok(last.includes(part), `${skill}: the last section of its SKILL.md does not name ${part}`);
      }
    }
  }
});
