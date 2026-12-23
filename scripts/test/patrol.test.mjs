import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, test } from "node:test";
import { fileURLToPath } from "node:url";
import { FAILING, TITLE, failing, isReport, report, repositoryOf } from "../patrol.mjs";

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "patrol-"));
after(() => fs.rmSync(tmp, { recursive: true, force: true }));
// A copy with sources of its own: a source that has to go in a hurry must not turn these tests red.
const scripts = fileURLToPath(new URL("..", import.meta.url));
fs.cpSync(scripts, path.join(tmp, "hub/scripts"), { recursive: true, filter: (file) => file !== path.join(scripts, "test") });
fs.writeFileSync(path.join(tmp, "hub/repos.json"), JSON.stringify({ repos: ["Wow", "CoSec", "CoSky"].map((name) => ({ name, url: `https://github.com/Ahoo-Wang/${name}.git` })) }));
const SCRIPT = path.join(tmp, "hub/scripts/patrol.mjs");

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
  assert.equal(repositoryOf("https://github.com/Ahoo-Wang/skills"), "Ahoo-Wang/skills");
  for (const url of ["git@github.com:Ahoo-Wang/Wow.git", "https://github.com/Ahoo-Wang/Wow/", "https://gitlab.com/Ahoo-Wang/Wow.git", undefined]) {
    assert.throws(() => repositoryOf(url), /is not https:\/\/github\.com/, String(url));
  }
});

test("a title is recognized however its writer spelled the prefix", () => {
  for (const title of ["[Skill] x: y", "[skill] x", "[SKILL] x", "[Skill]x", "[Skill]: x", " [Skill] x", "[Skill]\u3000x", "【Skill】x", "[ skill ] x"]) {
    assert.ok(isReport(title), title);
  }
  for (const title of ["My skills list", "Skill: x", "[Skills] x", "Fix [Skill] x"]) assert.ok(!isReport(title), title);
});

const NOW = Date.parse("2026-12-22T03:47:00Z");
const ran = (conclusion, started = "2026-12-22T02:20:00Z", number = 1) => ({ conclusion, started, url: `https://runs/${number}` });

test("workflows that succeeded are no issue", () => {
  assert.equal(failing({ "sync-skills.yml": [ran("success")], "pages.yml": [ran("success", "2026-10-01T00:00:00Z")] }, NOW), null);
  assert.equal(failing({ "sync-skills.yml": [ran(null), ran("success")], "pages.yml": [] }, NOW), null, "a run that is not finished says nothing");
  assert.equal(failing({ "pages.yml": [ran(null), ran("cancelled"), ran("success")] }, NOW), null, "a newer run took the place of a waiting one");
});

test("a workflow whose last finished run failed is named with that run", () => {
  const body = failing({ "sync-skills.yml": [ran("success")], "pages.yml": [ran(null), ran("failure", undefined, 7), ran("success")] }, NOW);
  assert.match(body, /^- `pages\.yml`: its last run ended with failure, https:\/\/runs\/7$/m);
  assert.doesNotMatch(body, /sync-skills/);
  assert.match(failing({ "pages.yml": [ran("cancelled"), ran("success")] }, NOW), /ended with cancelled/);
});

test("a sync that has not succeeded for more than a day is named, whatever its last run was", () => {
  const late = failing({ "sync-skills.yml": [ran("failure"), ran("success", "2026-12-21T02:20:00Z")] }, NOW);
  assert.match(late, /^- `sync-skills\.yml`: its last run ended with failure, https:\/\/runs\/1; it has not succeeded since 2026-12-21$/m);
  assert.match(failing({ "sync-skills.yml": [ran("success", "2026-12-20T02:20:00Z")] }, NOW), /^- `sync-skills\.yml`: it has not succeeded since 2026-12-20$/m);
  assert.match(failing({ "sync-skills.yml": [ran("failure"), ran("failure")] }, NOW), /none of its last 2 runs succeeded/);
});

// A `gh` that keeps issues in a file and applies the filters it is given.
const store = path.join(tmp, "issues.json");
const runs = path.join(tmp, "runs.json");
fs.writeFileSync(
  path.join(tmp, "gh"),
  `#!/usr/bin/env node
const fs = require("fs");
const { execFileSync } = require("child_process");
const file = ${JSON.stringify(store)};
const db = JSON.parse(fs.readFileSync(file, "utf8"));
const a = process.argv.slice(2);
const after = (name) => a[a.indexOf(name) + 1];
// From a file: on macOS a child now and then waits forever for the end of its input.
const filter = (value) => {
  if (value.length === 0) return;
  const input = file + "." + process.pid;
  fs.writeFileSync(input, JSON.stringify(value));
  process.stdout.write(execFileSync("jq", ["-r", after("--jq"), input]));
  fs.rmSync(input);
};
const workflow = /^repos\\/Ahoo-Wang\\/skills\\/actions\\/workflows\\/([^/]+)\\/runs\\?branch=main&/.exec(a[1]);
if (a[0] === "api" && workflow) {
  filter({ workflow_runs: JSON.parse(fs.readFileSync(${JSON.stringify(runs)}, "utf8"))[workflow[1]] });
} else if (a[0] === "api") {
  if (!a.includes("--paginate")) throw new Error("the first page is not all");
  const [, repository, query] = /^repos\\/([^/]+\\/[^/]+)\\/issues\\?(.*)$/.exec(a.find((x) => x.startsWith("repos/")));
  if (repository === process.env.UNREADABLE) {
    console.error("gh: Not Found (HTTP 404)");
    process.exit(1);
  }
  const creator = new URLSearchParams(query).get("creator");
  const rows = db.filter((i) => i.repository === repository && i.state === "open" && (!creator || i.user.login === creator));
  filter(rows);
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
const conclude = (sync, pages) => {
  const rows = (conclusion, workflow) => [{ conclusion, status: "completed", run_started_at: new Date().toISOString(), html_url: `https://runs/${workflow}` }];
  fs.writeFileSync(runs, JSON.stringify({ "sync-skills.yml": rows(sync, "sync"), "pages.yml": rows(pages, "pages") }));
};
conclude("success", "success");
const patrol = (issues, env = { GITHUB_ACTIONS: "true" }) => {
  if (issues) fs.writeFileSync(store, JSON.stringify(issues));
  const { GITHUB_ACTIONS, ...rest } = process.env;
  const { stdout: out, stderr, status } = spawnSync("node", [SCRIPT], { encoding: "utf8", env: { ...rest, ...env, PATH: `${tmp}${path.delimiter}${process.env.PATH}` } });
  assert.equal(status, env.UNREADABLE ? 1 : 0, stderr);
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

test("a source that cannot be read is one line, the others are reported, and the issue stays open", () => {
  const env = { GITHUB_ACTIONS: "true", UNREADABLE: "Ahoo-Wang/CoSky" };
  const { own, all } = patrol([issue("Ahoo-Wang/Wow", 3, "[skill]wow-develop: x"), issue("Ahoo-Wang/CoSky", 4, "[Skill] y")], env);
  assert.deepEqual(own.map((i) => [i.title, i.state]), [[TITLE, "open"]]);
  assert.match(own[0].body, /^- Ahoo-Wang\/Wow#3, since 2026-12-03\n- CoSky could not be read, so its reports are missing here$/m);

  const left = patrol(all.filter((i) => i.repository !== "Ahoo-Wang/Wow"), env);
  assert.deepEqual(left.own.map((i) => [i.state, /Wow#3/.test(i.body), /CoSky could not be read/.test(i.body)]), [["open", false, true]]);
});

test("workflows that fail have an issue of their own", () => {
  conclude("success", "failure");
  const first = patrol([]);
  assert.deepEqual(first.own.map((i) => [i.title, i.state]), [[FAILING, "open"]]);
  assert.match(first.own[0].body, /^- `pages\.yml`: its last run ended with failure, https:\/\/runs\/pages$/m);
  assert.match(patrol().out, /up to date/);

  conclude("success", "success");
  const healed = patrol([...first.all, issue("Ahoo-Wang/Wow", 3, "[Skill] x")]);
  assert.deepEqual(healed.own.map((i) => [i.title, i.state]).sort(), [[FAILING, "closed"], [TITLE, "open"]]);
});
