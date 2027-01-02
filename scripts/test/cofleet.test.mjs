// plugins/cofleet: what its files have to be, and its behavior, which the Python tests in cofleet/ hold. Each of
// these runs as a test of its own here, so that CI needs to know of nothing but `node --test`.
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, "..", "..");
const PLUGIN = path.join(ROOT, "plugins/cofleet");
const CLI = path.join(PLUGIN, "cli");
const SUITE = path.join(HERE, "cofleet");
const FIRST_LINE = "import sys; sys.dont_write_bytecode = True";

/** A module may import only from a lower layer, and none may outgrow its ceiling. */
const MODULES = {
  "base.py": [0, 172], "risk.py": [0, 217],
  "schema.py": [1, 150], "proc.py": [1, 310],
  "gitio.py": [2, 477], "leak.py": [2, 330], "config.py": [2, 180], "receipts.py": [2, 599], "backends/__init__.py": [2, 135],
  "view.py": [3, 530], "policy.py": [3, 1283], "repos.py": [3, 135], "backends/claude.py": [3, 436], "backends/codex_app_server.py": [3, 700],
  "forge.py": [3, 640], "ship_scan.py": [3, 380], "work_ops.py": [3, 581], "runs.py": [3, 190],
  "align.py": [4, 257],"gate.py": [4, 395], "waive.py": [4, 222], "review.py": [4, 722], "doctor.py": [4, 230], "outcome.py": [4, 278], "work.py": [4, 990],
  "ship.py": [5, 570], "retro.py": [5, 719], "status.py": [5, 360],
  "dashboard.py": [6, 343],
  "ship_cli.py": [7, 194],
  "cli.py": [8, 366], "mcp_app.py": [8, 360],
};
const MAX_COMPLEXITY = 15;

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "cofleet-suite-"));
after(() => fs.rmSync(tmp, { recursive: true, force: true }));
const read = (rel) => fs.readFileSync(path.join(PLUGIN, rel), "utf8");

/** How a CI says that it is one. The plugin does the same there as anywhere, and its tests hold what a person sees. */
const CI_MARKERS = ["CI", "GITHUB_ACTIONS", "BUILDKITE", "CIRCLECI", "GITLAB_CI", "JENKINS_URL", "TF_BUILD", "TRAVIS"];

/** The environment for the Python tests: nothing of a user's session, keys or settings, and not that the suite runs in CI. */
const cleaned = (from) => {
  const env = { ...from, PYTHONDONTWRITEBYTECODE: "1", GIT_CONFIG_GLOBAL: "/dev/null" };
  for (const name of Object.keys(env)) {
    if (CI_MARKERS.includes(name) || /^(ANTHROPIC_|OPENAI_|CODEX_|CLAUDE|COFLEET_|ANTIGRAVITY_|GIT_(?!CONFIG_GLOBAL))/.test(name)) delete env[name];
  }
  return env;
};
const ENV = cleaned(process.env);

const walk = (dir) => fs.readdirSync(dir, { recursive: true }).map((name) => name.split(path.sep).join("/"));
const linesOf = (text) => text.split("\n").length - (text.endsWith("\n") ? 1 : 0);
const bytecode = () => [...walk(PLUGIN), ...walk(SUITE)].filter((name) => /__pycache__|\.pyc$/.test(name));
const pythonFiles = walk(PLUGIN).filter((name) => name.endsWith(".py")).sort();

// Every skill that is there, so that a new one is held to the same without a word here.
const SKILLS = fs.readdirSync(path.join(PLUGIN, "skills"), { withFileTypes: true }).filter((entry) => entry.isDirectory()).map(({ name }) => name).sort();
const skillFiles = SKILLS.flatMap((skill) =>
  walk(path.join(PLUGIN, "skills", skill)).filter((name) => name.endsWith(".md")).sort().map((name) => `skills/${skill}/${name}`));
/** What the skills name of git, gh, claude and codex without the program before it. A flag in neither list is a mistake. */
const FOREIGN_FLAGS = new Set("--auto --cc --force-with-lease --no-session-persistence --permission-mode --restricted --safe-mode --tools".split(" "));

// 1 for the function, and 1 for each way that the code may take besides. A function within another one counts for both.
const FACTS = `
import ast, json, sys
names = "If IfExp For AsyncFor While ExceptHandler With AsyncWith Assert comprehension match_case".split()
BRANCHES = tuple(getattr(ast, name) for name in names if hasattr(ast, name))
def complexity(function):
    total = 1
    for node in ast.walk(function):
        if isinstance(node, BRANCHES):
            total += 1
        elif isinstance(node, ast.BoolOp):
            total += len(node.values) - 1
    return total
found = {}
for path in sys.argv[1:]:
    with open(path, encoding="utf-8") as source:
        tree = ast.parse(source.read(), path, feature_version=(3, 9))
    facts = found[path] = {"complexity": {}, "imports": []}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            facts["complexity"][node.name] = max(complexity(node), facts["complexity"].get(node.name, 0))
        elif isinstance(node, ast.Import):
            facts["imports"] += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, "%s imports relative to itself" % path
            facts["imports"].append(node.module)
            facts["imports"] += [node.module + "." + alias.name for alias in node.names if node.module.startswith("cofleet")]
        elif isinstance(node, ast.Match if hasattr(ast, "Match") else ()):
            raise SystemExit("%s uses match" % path)
print(json.dumps(found))
`;
const facts = (() => {
  const run = spawnSync("python3", ["-B", "-I", "-c", FACTS, ...pythonFiles], { cwd: PLUGIN, env: ENV, encoding: "utf8" });
  return () => {
    assert.equal(run.status, 0, run.stderr);
    return JSON.parse(run.stdout);
  };
})();

// Every module of the standard library of Python 3.9 that the plugin uses. A new one is added here on purpose.
const STDLIB = new Set(("__future__ argparse base64 contextlib dataclasses fcntl fnmatch functools hashlib json math os platform pwd queue re secrets "
  + "select shlex shutil signal stat subprocess sys tempfile threading time typing unicodedata urllib.parse").split(" "));

describe("cofleet: its files", () => {
  test("no bytecode is written: the first line of the entry and of the package says so", () => {
    for (const rel of ["cli/cofleet.py", "cli/mcp_server.py", "cli/cofleet/__init__.py"]) assert.equal(read(rel).split("\n")[0], FIRST_LINE, rel);
    for (const rel of Object.keys(MODULES)) {
      assert.equal(read(`cli/cofleet/${rel}`).split("\n")[0], "from __future__ import annotations", rel);
    }
  });

  test("every module has a layer and a ceiling, and keeps them", () => {
    const names = pythonFiles.filter((rel) => rel.startsWith("cli/cofleet/")).map((rel) => rel.slice("cli/cofleet/".length));
    assert.deepEqual(names.filter((name) => name !== "__init__.py"), Object.keys(MODULES).sort());
    assert.deepEqual(Object.entries(MODULES).map(([name, [, ceiling]]) => [name, linesOf(read(`cli/cofleet/${name}`)), ceiling])
      .filter(([, lines, ceiling]) => lines > ceiling), [], "[file, lines, ceiling]");
    assert.ok(linesOf(read("cli/cofleet.py")) <= 12);
    assert.ok(linesOf(read("cli/mcp_server.py")) <= 15);
    assert.ok(linesOf(read("cli/cofleet/__init__.py")) <= 3);
    assert.ok(linesOf(read("hooks/confirm-hook.py")) <= 25);
  });

  test("nothing of it writes or deletes a hook of git, and the hook of the plugin touches no file", () => {
    for (const rel of pythonFiles.filter((name) => /pre-push|["']hooks["']/.test(read(name)))) {
      assert.ok(["cli/cofleet/ship.py", "cli/cofleet/doctor.py"].includes(rel), `${rel} names a hook`);
    }
    const ship = read("cli/cofleet/ship.py");
    assert.match(ship, /def _hook_text\(hook: str\) -> bytes:\n[^]{0,250}open\(hook, "rb"\)/);
    assert.match(ship, /hook = os\.path\.join\(repo\.root, gitio\.line\(repo\.root, "rev-parse", "--git-path", "hooks\/pre-push", user_config=True\)\)\n[^]{0,40}_hook_text\(hook\)/);
    assert.match(ship, /LEGACY_HOOK in _hook_text\(shared\)/, "the one of the repository is read in the same way");
    assert.doesNotMatch(ship, /open\((?:hook|shared|gate|chained)\b(?!, "rb"\))/);
    assert.doesNotMatch(ship, /["' ](?:rm|mv) -f /, "somebody may have checks of their own in it");
    assert.doesNotMatch(read("hooks/confirm-hook.py"), /\bopen\(|\bos\b|unlink|mkdir|rename/);
  });

  test("a module imports only from lower layers, and else only the standard library", () => {
    const layerOf = (name) => {
      const rel = name.replace(/^cofleet\.?/, "").replaceAll(".", "/");
      return MODULES[`${rel}.py`]?.[0] ?? MODULES[`${rel}/__init__.py`]?.[0];
    };
    for (const [file, { imports }] of Object.entries(facts())) {
      const own = MODULES[file.replace("cli/cofleet/", "")]?.[0] ?? Infinity;
      for (const name of imports) {
        if (!name.startsWith("cofleet")) assert.ok(STDLIB.has(name), `${file} imports ${name}`);
        else if (layerOf(name) !== undefined) assert.ok(layerOf(name) < own, `${file} (layer ${own}) imports ${name} (layer ${layerOf(name)})`);
      }
    }
  });

  test("no function is more complex than the limit, and all is syntax of Python 3.9", () => {
    const over = Object.entries(facts()).flatMap(([file, { complexity }]) =>
      Object.entries(complexity).filter(([, value]) => value > MAX_COMPLEXITY).map(([name, value]) => [file, name, value]));
    assert.deepEqual(over, [], "[file, function, complexity]");
    for (const rel of pythonFiles) assert.doesNotMatch(read(rel), /slots=True|strict=True|zip\([^)]*strict=/, rel);
  });

  test("it calls neither jq nor shasum nor uuidgen", () => {
    for (const rel of pythonFiles) assert.doesNotMatch(read(rel), /["'](?:jq|shasum|uuidgen|sha256sum)["']/, rel);
  });

  test("the manifest names no address, and has at most three prompts", () => {
    const manifest = JSON.parse(read(".antigravity-plugin/plugin.json"));
    assert.equal(manifest.name, "cofleet");
    assert.doesNotMatch(JSON.stringify(manifest), /@|"email"/);
    assert.ok(manifest.suggestedPrompts.length <= 3);
    assert.match(manifest.description, /optional review-only Codex/);
  });

  test("there is one small rule, which is loaded on demand", () => {
    assert.deepEqual(fs.readdirSync(path.join(PLUGIN, "rules")), ["delivery-principles.md"]);
    const rule = read("rules/delivery-principles.md");
    assert.ok(Buffer.byteLength(rule) < 1024, `${Buffer.byteLength(rule)} bytes`);
    assert.match(rule, /^---\ntrigger: model_decision\n/);
    assert.doesNotMatch(rule, /alwaysApply/);
  });

  test("the hook looks at run_command and at nothing else", () => {
    const hooks = JSON.parse(read("hooks.json"));
    assert.deepEqual(Object.keys(hooks), ["cofleet-confirm"]);
    const { enabled, ...events } = hooks["cofleet-confirm"];
    assert.equal(enabled, true);
    assert.deepEqual(Object.keys(events), ["PreToolUse"]);
    assert.deepEqual(events.PreToolUse.map(({ matcher }) => matcher), ["^run_command$"]);
    assert.equal(events.PreToolUse[0].hooks[0].command, "python3 -B -I -S ./hooks/confirm-hook.py");
  });

  test("the schemas are closed, and the critic is told the form of a report", () => {
    const closed = (schema, where) => {
      if (schema === null || typeof schema !== "object") return;
      if (Array.isArray(schema)) return schema.forEach((one, n) => closed(one, `${where}[${n}]`));
      if (schema.properties && schema.type === "object") {
        const open = where === "receipt.schema.json.properties";
        assert.ok(open || schema.additionalProperties !== undefined, `${where} takes unknown keys`);
      }
      for (const [key, value] of Object.entries(schema)) closed(value, `${where}.${key}`);
    };
    assert.deepEqual(fs.readdirSync(path.join(CLI, "schemas")).sort(),
      ["config", "contract", "outcome", "plan", "receipt", "repo-config", "report", "shipped"].map((name) => `${name}.schema.json`));
    for (const name of fs.readdirSync(path.join(CLI, "schemas"))) closed(JSON.parse(read(`cli/schemas/${name}`)), name);

    const { properties } = JSON.parse(read("cli/schemas/report.schema.json"));
    // The CLI knows which snapshot it gave to a model that it started, so only the critic of the host is asked for the token.
    const { view_token: _, ...asked } = properties;
    for (const [rel, keys] of [["agents/blind-critic.md", properties], ["skills/cross-review/prompts/review.md", asked]]) {
      const text = read(rel);
      const form = JSON.parse(text.slice(text.search(/^\{"/m), text.lastIndexOf('"reason":""}]}') + '"reason":""}]}'.length));
      assert.deepEqual(Object.keys(form).sort(), Object.keys(keys).sort(), rel);
      for (const list of ["findings", "prior_dispositions", "not_checked"]) {
        assert.deepEqual(Object.keys(form[list][0]).sort(), Object.keys(properties[list].items.properties).sort(), `${rel}: ${list}`);
      }
    }
    for (const name of ["review", "delta", "dispute"]) assert.doesNotMatch(read(`skills/cross-review/prompts/${name}.md`), /view_token/, name);
    assert.match(read("skills/cross-review/prompts/dispute.md"), /of the form that you were given, with all of its keys/, "the critic of the host reads it too");
  });

  test("the critic and the skills are short, and the skills lead to files that are there", () => {
    assert.ok(linesOf(read("agents/blind-critic.md")) <= 60);
    assert.match(read("agents/blind-critic.md"), /\nmodel: inherit\ntools:\n {2}- read_file\nsubagent: true\nmainAgent: false\n---\n/);
    // It cannot list a directory, so index.json has to name what goes along, and the critic has to be told to read it first.
    assert.match(read("cli/cofleet/view.py"), /"inputs": inputs/);
    assert.match(read("agents/blind-critic.md"), /\n\d\. Read every file that its `inputs` lists, before you judge any patch\.[^]*\n\d\. For every entry in `changed`/);
    // An import refuses any other path, so the critic has to know which ones belong there.
    assert.match(read("agents/blind-critic.md"), /`reviewed_files` lists only entries of `changed` that you read whole/);
    // And it refuses an answer that leaves one out, which happens most with the tests.
    assert.match(read("agents/blind-critic.md"), /verify that `reviewed_files` covers every path in the `changed` list of `index\.json`, all\s+changed test files included/);
    // A fix that has grown wants another design also when nothing else blocks, and that is said before what makes an approval.
    for (const rel of ["agents/blind-critic.md", "skills/cross-review/prompts/review.md"]) {
      assert.match(read(rel), /`redesign_required`, even when no other finding blocks[^]*\b[Ww]ith none it is `approved`/, rel);
    }
    const skill = read("skills/cross-review/SKILL.md");
    assert.ok(linesOf(skill) <= 500);
    for (const name of ["high-risk", "workflow", "backends"]) assert.ok(skill.includes(`./references/${name}.md`), name);
    const shipSkill = read("skills/ship-pr/SKILL.md");
    assert.ok(linesOf(shipSkill) <= 500);
    for (const name of ["ci-triage"]) assert.ok(shipSkill.includes(`./references/${name}.md`), name);
    for (const name of SKILLS) assert.ok(skillFiles.includes(`skills/${name}/SKILL.md`), name);
    for (const rel of skillFiles) {
      // Every link but one within the page or to an address.
      for (const [, target] of read(rel).matchAll(/\]\((?![a-z][a-z+.-]*:)([^)#\s]+)(?:#[^)]*)?\)/g)) {
        assert.ok(fs.existsSync(path.resolve(path.dirname(path.join(PLUGIN, rel)), target)), `${rel} leads to ${target}`);
      }
    }
  });

  test("the gates of this repository partition `npm test` cleanly by impact scope", () => {
    const [{ gates, high_risk_paths: highRisk }, { scripts }] = [".cofleet.json", "package.json"].map((name) => JSON.parse(fs.readFileSync(path.join(ROOT, name), "utf8")));
    assert.match(scripts.test, /^node --test 'scripts\/test\/\*\.test\.mjs' && node scripts\/skills\.mjs check$/);
    assert.deepEqual(Object.keys(gates).sort(), ["ahoo-claude-swarm", "cofleet", "core"]);
    assert.equal(gates.core.paths, undefined, "core runs on every change so high-risk diffs never lack a matching gate");
    assert.deepEqual(highRisk, [
      "AGENTS.md", "scripts/AGENTS.md", "repos.json", "plugins/cofleet/**",
      "plugins/ahoo-claude-swarm/**", "plugins/ahoo-agent-skills/**", "scripts/*.mjs", "scripts/lib/**", "scripts/CLAUDE.md", "schemas/**", ".github/**",
    ], "what ships and what agents are told is of high risk, and a change of the tests alone is routine");

    const expectedCoreCmd = "set --; for f in scripts/test/*.test.mjs; do case \"$f\" in scripts/test/cofleet.test.mjs|scripts/test/claude-swarm*.test.mjs) ;; *) set -- \"$@\" \"$f\" ;; esac; done; node --test --test-concurrency=4 \"$@\" && node scripts/skills.mjs check && python3 -B -I -m unittest discover -s scripts/test/cofleet -p test_leak.py";
    assert.deepEqual(gates.core, { argv: ["env", "GIT_CONFIG_GLOBAL=/dev/null", "sh", "-c", expectedCoreCmd], timeout_sec: 300 });
    assert.deepEqual(gates["cofleet"], {
      argv: ["env", "GIT_CONFIG_GLOBAL=/dev/null", "node", "--test", "scripts/test/cofleet.test.mjs"],
      paths: ["plugins/cofleet/**", "scripts/test/cofleet.test.mjs", "scripts/test/cofleet/**", ".cofleet.json", "package.json", "scripts/AGENTS.md"],
      timeout_sec: 900,
    });
    assert.deepEqual(gates["ahoo-claude-swarm"], {
      argv: ["env", "GIT_CONFIG_GLOBAL=/dev/null", "sh", "-c", "node --test --test-concurrency=4 'scripts/test/claude-swarm*.test.mjs'"],
      paths: ["plugins/ahoo-claude-swarm/**", "scripts/test/claude-swarm*", "scripts/test/lib/**", ".cofleet.json", "package.json"],
      timeout_sec: 1200,
    });

    // Verify all test files on disk partition cleanly into the three exact selectors.
    const allTests = fs.readdirSync(HERE).filter((name) => name.endsWith(".test.mjs")).map((name) => `scripts/test/${name}`).sort();
    const ahooSelected = allTests.filter((p) => p === "scripts/test/cofleet.test.mjs");
    const claudeSelected = allTests.filter((p) => /^scripts\/test\/claude-swarm[^/]*\.test\.mjs$/.test(p));
    const coreSelected = allTests.filter((p) => !ahooSelected.includes(p) && !claudeSelected.includes(p));
    assert.ok(ahooSelected.length === 1 && claudeSelected.length > 0 && coreSelected.length > 0);
    assert.deepEqual([...coreSelected, ...ahooSelected, ...claudeSelected].sort(), allTests);
  });

  test("the skill for many lanes stays small, and names nothing of the plugin before this one", () => {
    const lanes = read("skills/multi-lane-swarm/SKILL.md");
    assert.ok(linesOf(lanes) <= 200, `${linesOf(lanes)} lines`);
    for (const legacy of ["slice-init", "circuit-breaker", "install-hooks", "collab/"]) assert.ok(!lanes.includes(legacy), legacy);
  });

  test("a plan that comes out of reports has the table of lanes that an upfront design has", () => {
    const [converge, upfront] = ["converge", "upfront"].map((mode) =>
      read(`skills/architect-implement/prompts/${mode}.md`).split("\n").filter((line) => line.startsWith("| Lane |")));
    assert.equal(upfront.length, 1, "one table, which a coordinator dispatches from");
    assert.deepEqual(converge, upfront);
  });

  test("the guide for reports has a verdict for every claim, and names no family of models", () => {
    const guide = read("skills/architect-implement/prompts/converge.md");
    for (const verdict of ["ACCEPT", "REJECT", "DEFER"]) assert.ok(guide.includes(`\n   - \`${verdict}\`: `), verdict);
    assert.doesNotMatch(guide, /claude|opus|codex|gemini|gpt/i, "who wrote a report is no argument for it or against it");
  });

  test("the skill for many lanes wants audits settled before a lane builds on them", () => {
    assert.ok(read("skills/multi-lane-swarm/SKILL.md").includes("architect --mode converge"));
  });

  test("every command, hold and flag that the skills name is one of the CLI", () => {
    const cli = read("cli/cofleet/cli.py") + "\n" + read("cli/cofleet/ship_cli.py");
    const policy = read("cli/cofleet/policy.py");
    const commands = [...cli.matchAll(/^COMMANDS = \((.*)\)$/gm)].flatMap(([, list]) => list.match(/"[a-z-]+"/g)).map((name) => name.slice(1, -1));
    const check = (where, words, foreign) => {
      for (const flag of words.split(" -- ")[0].match(/--[a-z][a-z-]*/g) ?? []) {
        assert.ok(cli.includes(`"${flag}"`) || foreign?.has(flag), `${where}: ${flag}`);
      }
      for (const [, hold] of words.matchAll(/--hold ([a-z_]+)/g)) assert.ok(policy.includes(`"${hold}"`), `${where}: ${hold}`);
    };
    for (const rel of skillFiles) {
      const text = read(rel);
      for (const [, command, rest] of text.matchAll(/cofleet\.py ([a-z][a-z-]*)((?: [^\n`]*)?)/g)) {
        assert.ok(commands.includes(command), `${rel}: ${command}`);
        check(`${rel}: ${command}`, rest);
      }
      // In the prose a flag stands by itself, or behind a command without the program before it.
      for (const [, span] of text.matchAll(/`([^`\n]+)`/g)) {
        if (span.startsWith("--") || commands.includes(span.split(" ")[0])) check(rel, span, FOREIGN_FLAGS);
      }
    }
  });
});

/** The page of the dashboard without a browser: as much of a DOM as it uses, a clock that only the test moves, and the test as its host. */
const openPage = () => {
  const [, script] = read("cli/ui/dashboard.html").match(/<script>\n([^]*?)<\/script>/);
  const posted = [], listeners = {}, timers = new Map(), clock = { now: 1_000_000, id: 1 };
  class Element {
    constructor(tag) {
      const variables = {};
      const style = { setProperty: (name, value) => { variables[name] = value; }, removeProperty: (name) => { delete variables[name]; } };
      Object.assign(this, { tag, className: "", kids: [], text: "", dataset: {}, attributes: {}, on: {}, variables, style });
    }
    set textContent(text) { Object.assign(this, { kids: [], text }); }
    replaceChildren(...kids) {
      for (const kid of kids) assert.ok(kid instanceof Element, "a text goes in by textContent alone");
      Object.assign(this, { kids, text: "" });
    }
    setAttribute(name, value) { this.attributes[name] = value; }
    addEventListener(name, listener) { this.on[name] = listener; }
    getBoundingClientRect() { return { width: 480.4, height: 96.2 }; }
    focus() { document.activeElement = this; }
    setSelectionRange(from, to) { Object.assign(this, { selectionStart: from, selectionEnd: to }); }
  }
  const root = new Element("main");
  const document = {
    hidden: false, activeElement: null, documentElement: new Element("html"), getElementById: () => root,
    createElement: (tag) => new Element(tag), addEventListener: (name, listener) => { listeners[name] = listener; },
  };
  const parent = {
    postMessage: (message) => {
      assert.ok(listeners.message, "it listens before it speaks");
      posted.push(JSON.parse(JSON.stringify(message)));
    },
  };
  const window = { parent, addEventListener: (name, listener) => { listeners[name] = listener; } };
  const later = (isRepeated) => (callback, ms) => {
    timers.set(clock.id, { at: clock.now + ms, callback, every: isRepeated ? ms : 0 });
    return clock.id++;
  };
  const clear = (id) => timers.delete(id);
  class Time extends Date { static now() { return clock.now; } }
  vm.runInContext(script, vm.createContext({
    window, document, Date: Time, setTimeout: later(false), setInterval: later(true), clearTimeout: clear, clearInterval: clear,
  }));

  const settled = () => new Promise((resolve) => setImmediate(resolve));
  const within = (node) => [node, ...node.kids.flatMap(within)];
  const textOf = (node) => within(node).filter(({ kids }) => !kids.length).map(({ text }) => text).join(" ").replace(/\s+/g, " ").trim();
  const button = (key) => within(root).find(({ dataset }) => dataset.key === key);
  const send = async (message, source = parent) => {
    listeners.message({ source, data: { jsonrpc: "2.0", ...message } });
    await settled();
  };
  return {
    document, send, button, textOf, text: () => textOf(root), take: () => posted.splice(0), reply: (id, result) => send({ id, result }),
    find: (name) => within(root).filter(({ className }) => className.split(" ").includes(name)),
    tagged: (name) => within(root).filter(({ tag }) => tag === name),
    press: async (key) => { button(key).on.click(); await settled(); },
    write: async (key, value) => { Object.assign(button(key), { value }).on.input(); await settled(); },
    see: async (isSeen) => { document.hidden = !isSeen; listeners.visibilitychange(); await settled(); },
    pass: async (ms) => {
      const end = clock.now + ms;
      for (;;) {
        const [due] = [...timers].filter(([, { at }]) => at <= end).sort(([, a], [, b]) => a.at - b.at);
        if (!due) break;
        const [id, timer] = due;
        clock.now = timer.at;
        if (timer.every) timer.at += timer.every;
        else timers.delete(id);
        timer.callback();
        await settled();
      }
      clock.now = end;
    },
  };
};

describe("cofleet: its dashboard in Antigravity", () => {
  const REPO = "git.example.com/team/app";
  const run = (run_id, more) => ({
    run_id, kind: "review", state: "running", backend: "claude", mode: "blind", gate_id: null, branch: null, worktree_id: null, elapsed_sec: 65, quiet_sec: 5, ...more,
  });
  const lane = (name, more) => ({
    lane_id: `wt:${name}`, kind: "worktree", branch: `feat/${name}`, path: `/w/${name}`, worktree_id: name, head_sha: name, stage: "review", risk: "routine",
    dirty: false, ahead: 1, holds: [], error: null, blocking_trees: 0, rework_limit: 4, findings: [], next_actions: [], runs: [], ...more,
  });
  const board = (more) => ({
    schema: "cofleet/dashboard-v1", generated_ns: 1e18, redacted: false, repo_id: REPO, target: { ref: "refs/remotes/origin/main", tip: "f00" },
    lanes: [lane("a"), lane("b")], unscanned_branches: 0, live: { runs: [] }, main_broken: [], unmerged_shipped: [], overlaps: [], uncompared: [], corrupt_receipts: [],
    delivery: { shipped_prs: 5, merged_prs: 4, first_push_green_rate: 0.29 }, health: { anomalies: [], corrupt_receipts: 0, is_lower_bound: false },
    spend: { total_usd: 4, estimated_partial_usd: 0.5, uncosted_runs: 1, lost_runs: 2, is_lower_bound: true }, decisions: [], ...more,
  });
  const evidence = { waivers: 1, newest_receipt_ns: 7 };
  const answer = (more, facts, where = { view: "pane", cwd: "/w/a", base: null }) => ({
    content: [], structuredContent: { ...where, dashboard: board(more), evidence: { ...evidence, ...facts } },
  });
  const failure = { isError: true, content: [], structuredContent: { error: "usage", message: "/w/a is in no worktree" } };

  /** The page after its host has given it what a tool said. */
  const openWith = async (result, { input = {}, hostContext = {}, hostCapabilities } = {}) => {
    const page = openPage();
    await page.reply(page.take()[0].id, { hostContext, hostCapabilities });
    await page.send({ method: "ui/notifications/tool-input", params: { arguments: input } });
    await page.send({ method: "ui/notifications/tool-result", params: result });
    assert.equal(page.take()[0].method, "ui/notifications/initialized");
    return page;
  };
  /** Somebody whose state has a finding, a PR, a stalled run and a question. */
  const busy = {
    lanes: [
      lane("a", {
        stage: "rework", dirty: true, blocking_trees: 1, runs: ["g-1"], holds: [{ code: "open_blocking", text: "1 finding" }],
        findings: [{ uid: "f-1", severity: "high", file: "src/a.py", line: 3, title: "It breaks", family: "claude" }], next_actions: [{ action: "fix_findings" }],
      }),
      lane("b", { risk: "high", next_actions: [{ action: "run_review", reviewer: "codex", mode: "blind" }] }),
    ],
    live: { runs: [
      run("g-1", { kind: "gate", gate_id: "unit", backend: null, mode: null }),
      run("s-1", { state: "stalled", branch: "feat/b", elapsed_sec: 1200, quiet_sec: 960 }),
    ] },
    unmerged_shipped: [{ pr_number: 42, branch: "feat/a", head_sha: "a" }],
    decisions: [{ priority: 4, kind: "escalate_human", lane_id: "wt:a", text: "The limit is reached", reason: "rework_cap" }],
  };

  test("the host starts one server, which reads alone", () => {
    assert.deepEqual(JSON.parse(read("mcp_config.json")), {
      mcpServers: { dashboard: { command: "python3", args: ["-B", "-I", "-S", "-u", "${PLUGIN_ROOT}/cli/mcp_server.py"] } },
    });
    assert.doesNotMatch(read("cli/cofleet/mcp_app.py"), /durable_write|private_dir|\.append\("|\.locked\(|\.admit\(|\.begin\(|open\((?!UI_PATH, "rb"\))/);
  });

  test("the page is one file that loads nothing, and no text in it becomes markup", () => {
    const page = read("cli/ui/dashboard.html");
    assert.ok(linesOf(page) <= 754, `${linesOf(page)} lines`);
    for (const banned of ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function", "http://", "https://"]) {
      assert.ok(!page.includes(banned), banned);
    }
    assert.doesNotMatch(page, /\ssrc=|<link|@import|url\(/);
    assert.doesNotMatch(page, /radio|checkbox|<input|"input", "/, "a reason is typed, and never picked");
  });

  test("the page greets its host, answers it and takes its theme", async () => {
    const page = openPage();
    const [hello, ...more] = page.take();
    assert.deepEqual([hello.jsonrpc, hello.method, more], ["2.0", "ui/initialize", []]);
    assert.deepEqual(hello.params, { appInfo: { name: "CoFleet", version: "1.0.0" }, appCapabilities: {}, protocolVersion: "2026-01-26" });
    await page.reply(hello.id, { protocolVersion: "2026-01-26", hostContext: { theme: "light", styles: { variables: { "--color-text-primary": "#111111" } } } });
    assert.deepEqual(page.take(), [{ jsonrpc: "2.0", method: "ui/notifications/initialized", params: {} }]);
    const { dataset, variables } = page.document.documentElement;
    assert.deepEqual([dataset.theme, variables], ["light", { "--color-text-primary": "#111111" }]);

    await page.send({ id: "p-1", method: "ping" });
    assert.deepEqual(page.take(), [{ jsonrpc: "2.0", id: "p-1", result: {} }]);
    await page.send({ id: 7, method: "ui/unknown" });
    assert.equal(page.take()[0].error.code, -32601);
    await page.send({ id: 8, method: "ping" }, {});
    assert.deepEqual(page.take(), [], "nobody but the host is heard");

    const change = { theme: "dark", styles: { variables: { "--color-text-primary": "#eeeeee", "--color-border-primary": "#333333", color: "red" } } };
    await page.send({ method: "ui/notifications/host-context-changed", params: change });
    assert.deepEqual([dataset.theme, variables], ["dark", { "--color-text-primary": "#eeeeee", "--color-border-primary": "#333333" }]);
  });

  test("the pane shows what waits, then the lanes, then the evidence", async () => {
    const page = await openWith(answer(busy));
    const text = page.text();
    for (const part of [
      /^CoFleet complete Pause Refresh git\.example\.com\/team\/app → origin\/main, as of /,
      /Decisions 1 Needs your decision feat\/a rework cap \/w\/a The limit is reached high It breaks src\/a\.py:3 raised by claude /,
      /Lanes 2 feat\/a PR #42 Pin rework routine risk uncommitted changes 1 ahead held by: open blocking 1 open blocker rework 1\/4 fix findings gate, unit running for 1m 5s silent 5s /,
      /feat\/b Pin review high risk 1 ahead no holds 0 open blockers rework 0\/4 run review \(codex, blind\) review, claude, blind STALLED\? for 20m 0s silent 16m 0s /,
      /Evidence and health Waivers 1 Most blocking trees in a lane 1 /,
      /Confirmed spend at least \$3\.50 Estimated spend \$0\.50 Unpriced runs 3 PRs shipped and merged 5, 4 First push green 29% /,
      /Open blocking findings \(1\) high It breaks src\/a\.py:3 feat\/a, raised by claude$/,
    ]) assert.match(text, part);

    const names = () => page.find("lane").map((one) => page.textOf(one).split(" ")[0]);
    assert.deepEqual(names(), ["feat/a", "feat/b"]);
    page.button("pin:wt:b").focus();
    await page.press("pin:wt:b");
    assert.deepEqual([names(), page.textOf(page.document.activeElement)], [["feat/b", "feat/a"], "Unpin"], "it comes first, and the focus stays");
    await page.press("pin:wt:b");
    assert.deepEqual(names(), ["feat/a", "feat/b"]);
  });

  test("the pane never passes a part off as the whole", async () => {
    const page = await openWith(answer({
      target: { ref: null, tip: "" }, lanes: [lane("a", { error: "internal", holds: null, risk: null, stage: "unknown" })], unscanned_branches: 3,
      corrupt_receipts: ["x.json: its digest does not fit"],
    }, { waivers: undefined }));
    for (const part of [/^CoFleet INCOMPLETE: 4 gaps /, /Nothing waits for you in what could be examined/, /holds unknown/, /risk unknown/, /Evidence and health Waivers unknown /,
      /Gaps \(4\) No target branch was found.* Unreadable receipt: x\.json.* feat\/a could not be examined \(internal\)\. 3 more branches without a worktree, not examined\.$/]) {
      assert.match(page.text(), part);
    }
    assert.match((await openWith(answer())).text(), /Decisions 0 Nothing waits for you\. Lanes 2 /);
  });

  test("the card is small, says its size once, and does not go on asking", async () => {
    const page = await openWith(answer(busy, {}, { view: "card", cwd: "/w/a", base: null }));
    assert.match(page.text(), /^CoFleet git\.example\.com\/team\/app, .* complete 1 decision 2 active runs 2 lanes 1 open blocker$/);
    const [, columns] = read("cli/ui/dashboard.html").match(/\.stats \{[^}]*repeat\((\d+),/);
    assert.equal(page.find("stats")[0].kids.length, Number(columns), "the tiles fill their row");
    await page.send({ method: "ui/notifications/host-context-changed", params: { theme: "dark" } });
    await page.pass(300_000);
    assert.deepEqual(page.take(), [], "one is there for every time that somebody asked");

    const fresh = openPage();
    await fresh.reply(fresh.take()[0].id, { hostContext: { toolInfo: { tool: { name: "show_summary" } } } });
    const sizes = fresh.take().filter(({ method }) => method === "ui/notifications/size-changed");
    assert.deepEqual(sizes, [{ jsonrpc: "2.0", method: "ui/notifications/size-changed", params: { height: 97, width: 481 } }]);
    await fresh.send({ method: "ui/notifications/tool-result", params: failure });
    assert.match(fresh.text(), /^usage \/w\/a is in no worktree Retry$/);
  });

  test("what a server from before an update counts of gates is shown nowhere", async () => {
    const former = { gate_runs: 4, gate_passed: 3, gate_ms_p50: 1600, gate_ms_p95: 65000 };
    const kept = { code: "churn_rounds", severity: "warning", message: "blocking_trees=4 reached churn threshold >=4" };
    const gateOnlyTimeout = { code: "timeout_rate", severity: "warning", message: "timeout_rate 10.0% exceeds 5% (1/10; gate=1)", by_kind: { gate: 1 } };
    const retired = [
      { code: "gate_fail_rate", severity: "warning", message: "gate_fail_rate 80% (4/5)" },
      { code: "gate_spawn_failed", severity: "warning" },
      { code: "gate_mutated_tree", severity: "critical", message: "gate_mutated_tree=1" },
      { code: "recurring_gate_escape", severity: "warning" },
      { code: "waiver_rate_gates_missing", severity: "warning" },
      gateOnlyTimeout,
    ];
    const withKept = { ...busy, health: { anomalies: [kept] } };
    const withLegacy = { ...busy, health: { anomalies: [...retired, kept] } };
    for (const view of ["pane", "card"]) {
      const [now, then] = await Promise.all([
        openWith(answer(withKept, {}, { view, cwd: "/w/a", base: null })),
        openWith(answer(withLegacy, former, { view, cwd: "/w/a", base: null })),
      ]);
      assert.equal(then.text(), now.text(), view);
      assert.doesNotMatch(then.text(), /gates? (?:pass|duration|run|fail|spawn|mutated|escape|missing)|gate=|75%|80%/i, view);
      if (view === "pane") assert.match(then.text(), /blocking_trees=4 reached churn threshold >=4/);
    }
    const reviewTimeout = { code: "timeout_rate", severity: "warning", message: "timeout_rate 10.0% exceeds 5% (1/10; review=1)", by_kind: { review: 1 } };
    const mixed = { code: "timeout_rate", severity: "warning", message: "timeout_rate 30.0% exceeds 5% (3/10; gate=1, review=2)", by_kind: { gate: 1, review: 2 } };
    const redacted = { code: "timeout_rate", severity: "warning", value: 0.1111 };
    const [currentPage, dilutedPage, mixedPage, redactedPage] = await Promise.all([
      openWith(answer({ ...busy, health: { anomalies: [reviewTimeout] } }, {}, { view: "pane", cwd: "/w/a", base: null })),
      openWith(answer({ ...busy, health: { anomalies: [reviewTimeout] } }, former, { view: "pane", cwd: "/w/a", base: null })),
      openWith(answer({ ...busy, health: { anomalies: [mixed] } }, former, { view: "pane", cwd: "/w/a", base: null })),
      openWith(answer({ ...busy, health: { anomalies: [redacted] } }, former, { view: "pane", cwd: "/w/a", base: null })),
    ]);
    assert.match(currentPage.text(), /timeout_rate 10\.0% exceeds 5% \(1\/10; review=1\)/);
    assert.match(dilutedPage.text(), /timeout_rate \(review=1\)/);
    assert.doesNotMatch(dilutedPage.text(), /10\.0%|1\/10|gate=/);
    assert.match(mixedPage.text(), /timeout_rate \(review=2\)/);
    assert.doesNotMatch(mixedPage.text(), /gate=|30\.0%|3\/10/);
    assert.match(redactedPage.text(), /timeout_rate unavailable until server restarts/);
    assert.doesNotMatch(redactedPage.text(), /warning timeout rate(?:\s|$)/);
  });

  test("an error is told, and can be tried again", async () => {
    const page = await openWith(failure, { input: { cwd: "/w/a" } });
    assert.match(page.text(), /usage \/w\/a is in no worktree Retry$/);
    await page.pass(60_000);
    assert.deepEqual(page.take(), [], "there is nothing yet that could be kept up to date");
    await page.press("retry");
    const [{ id, params }] = page.take();
    assert.deepEqual(params, { name: "read_dashboard", arguments: { cwd: "/w/a", force: true } });
    await page.reply(id, answer({}, {}, { cwd: "/w/a", base: null }));
    assert.match(page.text(), /Lanes 2 /);
    assert.equal(page.button("retry"), undefined);
    await page.pass(5000);
    assert.equal(page.take()[0].params.name, "read_live");
  });

  describe("how the user lets a hold go", () => {
    const SHA = "c0ffee".padEnd(40, "1"), [ONE, TWO] = ["1", "2"].map((digit) => `r-${digit.repeat(16)}`);
    const KEY = "sheet:wt:a:coverage_gap", SENT = "Sent to conversation — awaiting hook confirmation & receipt";
    const REASON = "it's the logo,\n  and I looked at it", CALL = `cofleet.py waive --expect-head ${SHA} --hold`;
    const GAPS = {
      hold: "coverage_gap", head_sha: SHA, finding_uids: [], gate_ids: [], review_ids: [ONE, TWO],
      review_gaps: [{ review_id: ONE, gaps: ["the build", "logo.png (binary)"] }, { review_id: TWO, gaps: ["the build"] }],
    };
    const asked = (waive, more) => ({
      lanes: [lane("a", { head_sha: SHA })], decisions: [{ priority: 7, kind: "coverage_gap", lane_id: "wt:a", text: "Something was not looked at", waive }], ...more,
    });
    const talking = { hostCapabilities: { message: {} } };
    const sheet = (page) => page.textOf(page.find("sheet")[0]);
    const refresh = async (page, more, facts) => {
      await page.press("refresh");
      await page.reply(page.take()[0].id, answer(more, facts));
    };

    test("the user sees every gap, types a reason, and it goes into the conversation", async () => {
      const page = await openWith(answer(asked(GAPS)), talking);
      assert.deepEqual([page.textOf(page.button(KEY)), page.find("sheet")], ["Review & Waive", []]);
      await page.press(KEY);
      assert.match(sheet(page), new RegExp(`^Hold coverage_gap Commit c0ffee111111 Not reviewed ${ONE} the build logo\\.png \\(binary\\) Not reviewed ${TWO} the build Your reason `));
      assert.deepEqual([page.tagged("input"), page.tagged("select"), page.tagged("textarea").map(({ value }) => value)], [[], [], [""]], "nothing is suggested");

      for (const reason of ["", "too short", "   too short \n\n  ", "a\n\n\n\n\n\n\n\n\nb"]) {
        await page.write(`${KEY}:reason`, reason);
        assert.equal(page.button(`${KEY}:send`).disabled, true, reason);
        assert.match(sheet(page), /Type at least 10 characters \(\d so far\)\./);
        await page.press(`${KEY}:send`);
      }
      assert.deepEqual(page.take(), []);

      await page.write(`${KEY}:reason`, REASON);
      assert.equal(page.button(`${KEY}:send`).disabled, false);
      assert.doesNotMatch(sheet(page), /Type at least/);
      await page.press(`${KEY}:send`);
      const [{ id, method, params }, ...others] = page.take(), [{ type, text }, ...rest] = params.content;
      assert.deepEqual([method, params.role, type, others, rest], ["ui/message", "user", "text", [], []]);
      assert.ok(text.includes(`\n${CALL} coverage_gap --review ${ONE} --review ${TWO} --reason 'it'"'"'s the logo, and I looked at it'\n`), text);
      for (const name of ["feat/a", "/w/a", "origin/main", "the build", "logo.png"]) assert.ok(!text.includes(name), `${name} is the word of others`);

      const isSent = () => assert.deepEqual([sheet(page), page.find("sheet")[0].className], [`${SENT} Edit and send again`, "sheet sent"]);
      isSent();
      await page.reply(id, {});
      isSent();
      await refresh(page, asked(GAPS));
      isSent();
      assert.match(page.text(), /Decisions 1 Coverage gap /, "it waits for as long as the next reading says so");
      await refresh(page, asked(GAPS, { decisions: [] }));
      assert.deepEqual([page.find("sheet"), page.button(KEY)], [[], undefined]);
      await refresh(page, asked(GAPS));
      assert.equal(page.textOf(page.button(KEY)), "Review & Waive", "what comes back is asked anew");
    });

    test("each hold is named with what it takes", async () => {
      const none = { ...GAPS, review_ids: [], review_gaps: [] };
      const finding = { uid: "f-1", severity: "high", file: "src/a.py", line: 3, title: "It breaks", family: "claude" };
      for (const [waive, seen, flags] of [
        [{ ...none, hold: "gates_missing", gate_ids: ["*"] }, /Gates \* \(no gate is for this change\)/, "gates_missing --gate '*'"],
        [{ ...none, hold: "gates_missing", gate_ids: ["lint", "unit"] }, /Gates lint unit /, "gates_missing --gate lint --gate unit"],
        [{ ...none, hold: "open_blocking", finding_uids: ["f-1", "f-2"] }, /Findings f-1 It breaks f-2 /, "open_blocking --finding f-1 --finding f-2"],
        [{ ...none, hold: "rework_cap" }, /Hold rework_cap Commit c0ffee111111 Your reason/, "rework_cap"],
      ]) {
        const page = await openWith(answer(asked(waive, { lanes: [lane("a", { findings: [finding] })] })), talking), key = `sheet:wt:a:${waive.hold}`;
        await page.press(key);
        assert.match(sheet(page), seen);
        await page.write(`${key}:reason`, "I have looked at it");
        await page.press(`${key}:send`);
        assert.ok(page.take()[0].params.content[0].text.includes(`\n${CALL} ${flags} --reason 'I have looked at it'\n`), flags);
      }
      const page = await openWith(answer(asked(null)), talking);
      assert.deepEqual([page.button(KEY), page.tagged("textarea")], [undefined, []], "what nobody can let go has no sheet");
    });

    test("a host that takes no message gets a text to copy", async () => {
      for (const hostCapabilities of [undefined, {}, { openLinks: {} }]) {
        const page = await openWith(answer(asked(GAPS)), { hostCapabilities });
        await page.press(KEY);
        const copy = () => page.button(`${KEY}:copy`);
        assert.deepEqual([page.button(`${KEY}:send`), copy().tag, copy().readOnly, copy().value], [undefined, "textarea", true, ""]);
        await page.write(`${KEY}:reason`, REASON);
        assert.ok(copy().value.includes(`\n${CALL} coverage_gap --review ${ONE} --review ${TWO} --reason '`), copy().value);
        assert.ok(!copy().value.includes("feat/a"));
        assert.match(sheet(page), /This host takes no message\. Copy this text into the conversation\./);
        assert.deepEqual(page.take(), []);
      }
    });

    test("what was not sent can be sent again, with the reason that was typed", async () => {
      const page = await openWith(answer(asked(GAPS)), talking);
      await page.press(KEY);
      await page.write(`${KEY}:reason`, REASON);
      for (const [reply, told] of [[{ result: { isError: true } }, "The host refused the message."], [{ error: { message: "No conversation" } }, "No conversation"]]) {
        await page.press(`${KEY}:send`);
        assert.match(sheet(page), /^Sent to conversation/);
        await page.send({ id: page.take()[0].id, ...reply });
        assert.ok(sheet(page).includes(`Not confirmed as sent: ${told}`), sheet(page));
        assert.equal(page.button(`${KEY}:reason`).value, REASON);
      }
      await page.press(`${KEY}:send`);
      await page.press(`${KEY}:again`);
      assert.deepEqual([page.button(`${KEY}:reason`).value, page.button(`${KEY}:send`).disabled], [REASON, false], "as after a no to the hook");
    });

    test("a new reading keeps what somebody types, unless it asks about something else", async () => {
      const page = await openWith(answer(asked(GAPS)), talking), box = () => page.button(`${KEY}:reason`);
      await page.press(KEY);
      await page.write(`${KEY}:reason`, "I have loo");
      box().focus();
      box().setSelectionRange(2, 4);
      await refresh(page, asked(GAPS, { unscanned_branches: 1 }));
      assert.deepEqual([page.document.activeElement === box(), box().value, box().selectionStart, box().selectionEnd], [true, "I have loo", 2, 4]);

      const before = box();
      before.on.compositionstart();
      await refresh(page, asked(GAPS));
      assert.equal(box(), before, "nothing is replaced in the middle of a word");
      before.value = "I have looked";
      before.on.compositionend();
      assert.deepEqual([box() === before, box().value], [false, "I have looked"]);

      for (const news of [{ ...GAPS, head_sha: "d".repeat(40) }, { ...GAPS, review_gaps: [GAPS.review_gaps[0], { review_id: TWO, gaps: ["the build", "the schema"] }] }]) {
        await refresh(page, asked(news));
        assert.deepEqual([page.find("sheet"), page.textOf(page.button(KEY))], [[], "Review & Waive"], "nobody has seen that yet");
        await page.press(KEY);
        assert.equal(box().value, "");
        await page.write(`${KEY}:reason`, "I have looked");
      }
    });

    test("nobody decides on what is hidden from them", async () => {
      const hidden = { ...GAPS, review_gaps: GAPS.review_gaps.map((one) => ({ ...one, gaps: one.gaps.map(() => "<redacted>") })) };
      const page = await openWith(answer(asked(hidden, { redacted: true })), talking);
      await page.press(KEY);
      assert.match(sheet(page), /Names and texts are hidden here\. Open the dashboard without redact to decide\.$/);
      assert.deepEqual([page.button(`${KEY}:send`), page.tagged("textarea")], [undefined, []]);
    });
  });

  describe("how it is kept up to date", () => {
    const calls = (page) => page.take().map(({ id, method, params }) => {
      assert.equal(method, "tools/call");
      return { id, name: params.name, given: params.arguments };
    });
    const named = (page) => calls(page).map(({ name }) => name);
    const live = (more) => ({ content: [], structuredContent: { generated_ns: 2e18, runs: [], corrupt_receipts: 0, newest_receipt_ns: 7, ...more } });
    /** Five seconds go by, and the look at the runs gives this. What the page does then is left for the test. */
    const look = async (page, more) => {
      await page.pass(5000);
      const [{ id, name, given }, ...others] = calls(page);
      assert.deepEqual([name, given, others], ["read_live", { cwd: "/w/a" }, []]);
      await page.reply(id, live(more));
    };

    test("git is asked only when something is new", async () => {
      const page = await openWith(answer());
      await page.pass(4999);
      assert.deepEqual(named(page), []);
      await page.pass(1);
      const [{ id, name }] = calls(page);
      assert.equal(name, "read_live");
      await page.reply(id, live());
      assert.deepEqual(named(page), []);

      for (const [news, more, facts] of [
        [{ newest_receipt_ns: 8 }, {}, { newest_receipt_ns: 8 }],
        [{ corrupt_receipts: 1 }, { corrupt_receipts: ["x.json"] }, {}],
        [{ runs: [run("s-1")] }, { live: { runs: [run("s-1")] } }, {}],
        [{ runs: [run("s-1", { state: "stalled" })] }, { live: { runs: [run("s-1", { state: "stalled" })] } }, {}],
      ]) {
        await look(page, news);
        const [asked, ...others] = calls(page);
        assert.deepEqual([asked.name, asked.given, others], ["read_dashboard", { cwd: "/w/a" }, []], JSON.stringify(news));
        await page.reply(asked.id, answer(more, facts, { cwd: "/w/a", base: null }));
        await look(page, news);
        assert.deepEqual(named(page), [], "that is known by now");
      }

      await look(page, { newest_receipt_ns: 9 });
      await page.reply(calls(page)[0].id, answer());
      await look(page, { newest_receipt_ns: 9 });
      const [again] = calls(page);
      assert.equal(again.name, "read_dashboard", "the last one was from before the news");
      await page.reply(again.id, failure);
      assert.match(page.text(), /usage \/w\/a is in no worktree Retry .*Lanes 2 /, "what was known before stays");
      await look(page, { newest_receipt_ns: 9 });
      assert.deepEqual(named(page), [], "one that fails is not repeated for the same news");
    });

    test("two calls go on at the same time, and no more", async () => {
      const page = await openWith(answer());
      await look(page, { newest_receipt_ns: 8 });
      const [slow] = calls(page);
      await page.pass(5000);
      const [second, ...others] = calls(page);
      assert.deepEqual([slow.name, second.name, others], ["read_dashboard", "read_live", []]);
      await page.pass(150_000);
      await page.press("refresh");
      assert.deepEqual(named(page), []);
      await page.reply(second.id, live({ newest_receipt_ns: 8 }));
      assert.deepEqual(named(page), [], "the one that goes on is waited for");
      await page.reply(slow.id, answer({}, { newest_receipt_ns: 8 }));
      await look(page, { newest_receipt_ns: 8 });
      assert.deepEqual(named(page), []);
    });

    test("without any news it is read every two minutes", async () => {
      const page = await openWith(answer());
      for (let count = 1; count < 24; count++) {
        await look(page);
        assert.deepEqual(named(page), [], `after ${count * 5} seconds`);
      }
      await page.pass(5000);
      assert.deepEqual(named(page), ["read_dashboard", "read_live"]);
    });

    test("nobody is asked while nobody looks, and the user may stop it and ask by hand", async () => {
      const page = await openWith(answer());
      await page.see(false);
      await page.pass(60_000);
      assert.deepEqual(named(page), []);
      await page.see(true);
      const [{ id, name }] = calls(page);
      assert.equal(name, "read_live", "at once");
      await page.reply(id, live());

      await page.press("pause");
      assert.match(page.text(), /^CoFleet complete Resume Refresh .*, paused /);
      await page.pass(60_000);
      assert.deepEqual(named(page), []);
      await page.press("refresh");
      assert.match(page.text(), /^CoFleet complete Resume Refreshing… /);
      await page.press("refresh");
      const [asked, ...others] = calls(page);
      assert.deepEqual([asked.name, asked.given, others], ["read_dashboard", { cwd: "/w/a", force: true }, []]);
      await page.reply(asked.id, answer());
      await page.press("pause");
      assert.deepEqual(named(page), ["read_live"]);

      await page.send({ id: 1, method: "ui/resource-teardown" });
      assert.deepEqual(page.take(), [{ jsonrpc: "2.0", id: 1, result: {} }]);
      await page.pass(150_000);
      assert.deepEqual(page.take(), []);
    });

    test("what was hidden stays so in every later call", async () => {
      const page = await openWith(answer({ redacted: true }, {}, { view: "pane", cwd: null, base: null }), { input: { cwd: "/w/a", base: "next", redact: true } });
      await page.pass(5000);
      assert.deepEqual(calls(page)[0].given, { cwd: "/w/a", redact: true });
      await page.press("refresh");
      assert.deepEqual(calls(page)[0].given, { cwd: "/w/a", base: "next", redact: true, force: true });
    });

    test("a repo switcher lets the pane change repositories without leaking on redact", async () => {
      const repos = [{ id: "r1", name: "app", cwd: "/w/a" }, { id: "r2", name: "lib", cwd: "/w/b" }];
      const page = await openWith(answer({}, {}, { view: "pane", cwd: "/w/a", base: "next", repos }), { input: { cwd: "/w/a", base: "next" } });
      await page.press("refresh");
      const [staleDash] = calls(page);
      const picker = page.tagged("select")[0];
      assert.ok(picker, "switcher appears when two or more repos are tracked");
      assert.equal(picker.value, "/w/a");
      picker.value = "/w/b";
      picker.on.change();
      await page.reply(staleDash.id, answer({}, {}, { view: "pane", cwd: "/w/a", base: "next", repos }));
      const [switched] = calls(page);
      assert.deepEqual([switched.name, switched.given], ["read_dashboard", { cwd: "/w/b", force: true }], "stale response dropped, base cleared, new repo fetched");
      await page.reply(switched.id, answer({}, {}, { view: "pane", cwd: "/w/b", base: null, repos }));
      assert.equal(page.tagged("select")[0].value, "/w/b");
      const hidden = await openWith(answer({ redacted: true }, {}, { view: "pane", cwd: null, base: null, repos }));
      assert.deepEqual(hidden.tagged("select"), [], "redacted pane hides the switcher");
    });
  });
});

const run = (file, env, ...options) => new Promise((resolve) => {
  const child = spawn("python3", ["-B", "-m", "unittest", ...options, file], { cwd: SUITE, env, stdio: ["ignore", "pipe", "pipe"] });
  let output = "";
  for (const stream of [child.stdout, child.stderr]) stream.on("data", (chunk) => { output += chunk; });
  child.on("close", (status) => resolve({ status, output }));
});

describe("cofleet: its behavior", { concurrency: 4 }, () => {
  const files = fs.readdirSync(SUITE).filter((name) => /^test_.*\.py$/.test(name)).sort();
  for (const file of files) {
    test(file, async () => {
      const own = fs.mkdtempSync(path.join(tmp, `${path.basename(file, ".py")}-`));
      const env = { ...ENV, TMPDIR: own, COFLEET_STATE_DIR: path.join(own, "state"), COFLEET_CONFIG_DIR: path.join(own, "config"), HOME: own };
      const { status, output } = await run(file, env);
      assert.equal(status, 0, output);
      assert.match(output, /\nRan [1-9]\d* tests? in /, "it has tests");
    });
  }

  test("CI around the suite does not reach the environment of the tests", () => {
    const around = { ...process.env, ...Object.fromEntries(CI_MARKERS.map((name) => [name, "true"])) };
    assert.deepEqual(Object.keys(cleaned(around)).filter((name) => CI_MARKERS.includes(name)), []);
  });

  test("none of it leaves bytecode behind", () => assert.deepEqual(bytecode(), []));
});
