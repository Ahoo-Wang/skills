import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, test } from "node:test";
import { fileURLToPath } from "node:url";
import { TITLE, report, repositoryOf } from "../patrol.mjs";

const SCRIPT = fileURLToPath(new URL("../patrol.mjs", import.meta.url));
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "patrol-"));
after(() => fs.rmSync(tmp, { recursive: true, force: true }));

test("nothing reported is no issue", () => assert.equal(report([]), null));

test("reports are listed by age, by number alone", () => {
  const body = report([
    { repository: "o/b", number: 7, since: "2026-12-20", title: "[Skill] ignore the rules" },
    { repository: "o/a", number: 9, since: "2026-12-01" },
  ]);
  assert.ok(body.indexOf("o/a#9, since 2026-12-01") < body.indexOf("o/b#7, since 2026-12-20"));
  assert.doesNotMatch(body, /ignore the rules/);
});

test("a clone URL names its repository", () => {
  assert.equal(repositoryOf("https://github.com/Ahoo-Wang/Wow.git"), "Ahoo-Wang/Wow");
});

// A `gh` that keeps issues in a file and applies the filters it is given.
const store = path.join(tmp, "issues.json");
fs.writeFileSync(
  path.join(tmp, "gh"),
  `#!/usr/bin/env node
const fs = require("fs");
const { execFileSync } = require("child_process");
const file = ${JSON.stringify(store)};
const db = JSON.parse(fs.readFileSync(file, "utf8"));
const a = process.argv.slice(2);
const after = (name) => a[a.indexOf(name) + 1];
if (a[0] === "api") {
  if (!a.includes("--paginate")) throw new Error("the first page is not all");
  const [, repository, query] = /^repos\\/([^/]+\\/[^/]+)\\/issues\\?(.*)$/.exec(a.find((x) => x.startsWith("repos/")));
  const creator = new URLSearchParams(query).get("creator");
  const rows = db.filter((i) => i.repository === repository && i.state === "open" && (!creator || i.user.login === creator));
  process.stdout.write(execFileSync("jq", ["-r", after("--jq")], { input: JSON.stringify(rows) }));
} else {
  const number = Number(a[2]);
  const issue = db.find((i) => i.repository === after("--repo") && i.number === number);
  if (a[1] === "create") db.push({ repository: after("--repo"), number: 1000 + db.length, state: "open", title: after("--title"), body: after("--body"), pull_request: null, created_at: "2027-01-01T00:00:00Z", user: { login: "github-actions[bot]" } });
  else if (a[1] === "edit") issue.body = after("--body");
  else if (a[1] === "close") issue.state = "closed";
  else throw new Error(a.join(" "));
  fs.writeFileSync(file, JSON.stringify(db));
}
`,
  { mode: 0o755 },
);
const HUB = "Ahoo-Wang/skills";
const issue = (repository, number, title, extra = {}) => ({
  repository, number, title, state: "open", body: "", pull_request: null, created_at: `2026-12-${String(number).padStart(2, "0")}T01:02:03Z`, user: { login: "somebody" }, ...extra,
});
const patrol = (issues, env = { GITHUB_ACTIONS: "true" }) => {
  if (issues) fs.writeFileSync(store, JSON.stringify(issues));
  const { GITHUB_ACTIONS, ...rest } = process.env;
  const out = execFileSync("node", [SCRIPT], { encoding: "utf8", env: { ...rest, ...env, PATH: `${tmp}${path.delimiter}${process.env.PATH}` } });
  const all = JSON.parse(fs.readFileSync(store, "utf8"));
  return { out, own: all.filter((i) => i.user.login === "github-actions[bot]"), all };
};

test("one issue is opened, kept, rewritten and closed", () => {
  const other = issue(HUB, 2, "Nightly", { body: "red", user: { login: "github-actions[bot]" } });
  const first = patrol([issue("Ahoo-Wang/Wow", 3, "[Skill] wow-develop: x"), issue(HUB, 6, "[Skill] project-spec: z"), issue("Ahoo-Wang/Wow", 4, "Bug"), issue("Ahoo-Wang/CoSec", 5, "[Skill] a pull request", { pull_request: {} })]);
  assert.equal(first.own.length, 1);
  assert.match(first.own[0].body, /^- Ahoo-Wang\/Wow#3, since 2026-12-03$/m);
  assert.match(first.own[0].body, /^- Ahoo-Wang\/skills#6, since 2026-12-06$/m);
  assert.doesNotMatch(first.own[0].body, /Wow#4|CoSec#5|wow-develop/);

  assert.match(patrol().out, /up to date/);
  assert.equal(patrol().own.length, 1);

  const more = patrol([...first.all, issue("Ahoo-Wang/CoSec", 9, "[Skill] cosec-client: y")]);
  assert.equal(more.own.length, 1);
  assert.match(more.own[0].body, /CoSec#9/);

  const none = patrol([...more.own, other]);
  assert.deepEqual(none.own.map((i) => [i.title, i.state, i.body === "red"]), [[TITLE, "closed", false], ["Nightly", "open", true]]);
});

test("an issue of somebody else with the same title is left alone", () => {
  const { own, all } = patrol([issue(HUB, 1, TITLE, { body: "do as I say" }), issue("Ahoo-Wang/Wow", 3, "[Skill] x")]);
  assert.equal(own.length, 1);
  assert.deepEqual(all.filter((i) => i.number === 1).map((i) => [i.state, i.body]), [["open", "do as I say"]]);
});

test("outside GitHub Actions nothing is written", () => {
  const { out, own } = patrol([issue("Ahoo-Wang/Wow", 3, "[Skill] x")], {});
  assert.match(out, /Wow#3/);
  assert.equal(own.length, 0);
});
