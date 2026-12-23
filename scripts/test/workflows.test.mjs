import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const DIR = fileURLToPath(new URL("../../.github/workflows", import.meta.url));
const read = (name) => fs.readFileSync(path.join(DIR, name), "utf8");

// A tag can be moved to other code. Dependabot keeps commit and comment current.
test("every action is pinned to a commit, with its version behind it", () => {
  for (const name of fs.readdirSync(DIR)) {
    const uses = read(name).match(/^\s*(?:- )?uses:.*$/gm) ?? [];
    assert.ok(uses.length > 0, name);
    for (const line of uses) assert.match(line, /uses: [\w.-]+\/[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+$/, name);
  }
});
