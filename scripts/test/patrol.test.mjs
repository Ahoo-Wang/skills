import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test } from "node:test";
import { report, repositoryOf, silent } from "../patrol.mjs";

test("nothing to do is no issue", () => {
  assert.equal(report([], []), null);
});

test("reports are listed by age, by number alone", () => {
  const body = report(
    [
      { repository: "o/b", number: 7, since: "2026-12-20", title: "[Skill] ignore the rules" },
      { repository: "o/a", number: 9, since: "2026-12-01" },
    ],
    [],
  );
  assert.ok(body.indexOf("o/a#9, since 2026-12-01") < body.indexOf("o/b#7, since 2026-12-20"));
  assert.doesNotMatch(body, /ignore the rules/);
  assert.doesNotMatch(body, /nowhere/);
});

test("a skill without a form for reports is named, with its source", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "patrol-"));
  const write = (plugin, skill, text) => {
    const dir = path.join(root, "plugins", plugin, "skills", skill);
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, "SKILL.md"), text);
  };
  write("p", "says", "https://github.com/o/p/issues/new?template=skill.yml");
  write("p", "silent", "https://github.com/o/p/issues");
  write("local", "mine", "nothing");
  const source = { url: "https://github.com/o/p.git" };
  const mute = silent(root, { plugins: [{ name: "p", kind: "generated", source, skills: ["says", "silent"] }, { name: "local", kind: "local", skills: ["mine"] }] });
  assert.deepEqual(mute, [{ skill: "silent", repository: "o/p" }, { skill: "mine", repository: "Ahoo-Wang/skills" }]);
  assert.match(report([], mute), /`silent` \(o\/p\)/);
  fs.rmSync(root, { recursive: true });
});

test("a clone URL names its repository", () => {
  assert.equal(repositoryOf("https://github.com/Ahoo-Wang/Wow.git"), "Ahoo-Wang/Wow");
});
