// plugins/ahoo-swarm: what its files have to be, and its behavior, which the Python tests in ahoo_swarm/ hold. Each of
// these runs as a test of its own here, so that CI needs to know of nothing but `node --test`.
import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, "..", "..");
const PLUGIN = path.join(ROOT, "plugins/ahoo-swarm");
const CLI = path.join(PLUGIN, "cli");
const SUITE = path.join(HERE, "ahoo_swarm");
const FIRST_LINE = "import sys; sys.dont_write_bytecode = True";

/** A module may import only from a lower layer, and none may outgrow its ceiling. */
const MODULES = {
  "base.py": [0, 172], "risk.py": [0, 220],
  "schema.py": [1, 150], "proc.py": [1, 310],
  "gitio.py": [2, 450], "leak.py": [2, 330], "config.py": [2, 180], "receipts.py": [2, 593], "backends/__init__.py": [2, 135],
  "view.py": [3, 530], "policy.py": [3, 1203], "repos.py": [3, 110], "backends/claude.py": [3, 558], "backends/codex_app_server.py": [3, 700],
  "forge.py": [3, 640], "ship_scan.py": [3, 380], "work_ops.py": [3, 496],
  "align.py": [4, 240], "gate.py": [4, 300], "waive.py": [4, 205], "review.py": [4, 730], "doctor.py": [4, 230], "outcome.py": [4, 278], "work.py": [4, 975],
  "ship.py": [5, 570], "retro.py": [5, 656], "status.py": [5, 320],
  "ship_cli.py": [6, 200],
  "cli.py": [7, 355],
};
const MAX_COMPLEXITY = 15;

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "ahoo-swarm-suite-"));
after(() => fs.rmSync(tmp, { recursive: true, force: true }));
const read = (rel) => fs.readFileSync(path.join(PLUGIN, rel), "utf8");

/** How a CI says that it is one. The plugin does the same there as anywhere, and its tests hold what a person sees. */
const CI_MARKERS = ["CI", "GITHUB_ACTIONS", "BUILDKITE", "CIRCLECI", "GITLAB_CI", "JENKINS_URL", "TF_BUILD", "TRAVIS"];

/** The environment for the Python tests: nothing of a user's session, keys or settings, and not that the suite runs in CI. */
const cleaned = (from) => {
  const env = { ...from, PYTHONDONTWRITEBYTECODE: "1", GIT_CONFIG_GLOBAL: "/dev/null" };
  for (const name of Object.keys(env)) {
    if (CI_MARKERS.includes(name) || /^(ANTHROPIC_|OPENAI_|CODEX_|CLAUDE|AHOO_SWARM_|ANTIGRAVITY_|GIT_(?!CONFIG_GLOBAL))/.test(name)) delete env[name];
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
            facts["imports"] += [node.module + "." + alias.name for alias in node.names if node.module.startswith("ahoo_swarm")]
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

describe("ahoo-swarm: its files", () => {
  test("no bytecode is written: the first line of the entry and of the package says so", () => {
    for (const rel of ["cli/swarm.py", "cli/ahoo_swarm/__init__.py"]) assert.equal(read(rel).split("\n")[0], FIRST_LINE, rel);
    for (const rel of Object.keys(MODULES)) {
      assert.equal(read(`cli/ahoo_swarm/${rel}`).split("\n")[0], "from __future__ import annotations", rel);
    }
  });

  test("every module has a layer and a ceiling, and keeps them", () => {
    const names = pythonFiles.filter((rel) => rel.startsWith("cli/ahoo_swarm/")).map((rel) => rel.slice("cli/ahoo_swarm/".length));
    assert.deepEqual(names.filter((name) => name !== "__init__.py"), Object.keys(MODULES).sort());
    assert.deepEqual(Object.entries(MODULES).map(([name, [, ceiling]]) => [name, linesOf(read(`cli/ahoo_swarm/${name}`)), ceiling])
      .filter(([, lines, ceiling]) => lines > ceiling), [], "[file, lines, ceiling]");
    assert.ok(linesOf(read("cli/swarm.py")) <= 12);
    assert.ok(linesOf(read("cli/ahoo_swarm/__init__.py")) <= 3);
    assert.ok(linesOf(read("hooks/confirm-hook.py")) <= 25);
  });

  test("nothing of it writes or deletes a hook of git, and the hook of the plugin touches no file", () => {
    for (const rel of pythonFiles.filter((name) => /pre-push|["']hooks["']/.test(read(name)))) {
      assert.ok(["cli/ahoo_swarm/ship.py", "cli/ahoo_swarm/doctor.py"].includes(rel), `${rel} names a hook`);
    }
    const ship = read("cli/ahoo_swarm/ship.py");
    assert.match(ship, /def _hook_text\(hook: str\) -> bytes:\n[^]{0,250}open\(hook, "rb"\)/);
    assert.match(ship, /hook = os\.path\.join\(repo\.root, gitio\.line\(repo\.root, "rev-parse", "--git-path", "hooks\/pre-push", user_config=True\)\)\n[^]{0,40}_hook_text\(hook\)/);
    assert.match(ship, /LEGACY_HOOK in _hook_text\(shared\)/, "the one of the repository is read in the same way");
    assert.doesNotMatch(ship, /open\((?:hook|shared|gate|chained)\b(?!, "rb"\))/);
    assert.doesNotMatch(ship, /["' ](?:rm|mv) -f /, "somebody may have checks of their own in it");
    assert.doesNotMatch(read("hooks/confirm-hook.py"), /\bopen\(|\bos\b|unlink|mkdir|rename/);
  });

  test("a module imports only from lower layers, and else only the standard library", () => {
    const layerOf = (name) => {
      const rel = name.replace(/^ahoo_swarm\.?/, "").replaceAll(".", "/");
      return MODULES[`${rel}.py`]?.[0] ?? MODULES[`${rel}/__init__.py`]?.[0];
    };
    for (const [file, { imports }] of Object.entries(facts())) {
      const own = MODULES[file.replace("cli/ahoo_swarm/", "")]?.[0] ?? Infinity;
      for (const name of imports) {
        if (!name.startsWith("ahoo_swarm")) assert.ok(STDLIB.has(name), `${file} imports ${name}`);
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
    assert.equal(manifest.name, "ahoo-swarm");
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
    assert.deepEqual(Object.keys(hooks), ["ahoo-swarm-confirm"]);
    const { enabled, ...events } = hooks["ahoo-swarm-confirm"];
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
      ["config", "contract", "outcome", "plan", "receipt", "repo-config", "report", "repos", "shipped"].map((name) => `${name}.schema.json`));
    for (const name of fs.readdirSync(path.join(CLI, "schemas"))) closed(JSON.parse(read(`cli/schemas/${name}`)), name);

    const { properties } = JSON.parse(read("cli/schemas/report.schema.json"));
    for (const rel of ["agents/blind-critic.md", "skills/cross-review/prompts/review.md"]) {
      const text = read(rel);
      const form = JSON.parse(text.slice(text.indexOf('{"view_token"'), text.lastIndexOf('"reason":""}]}') + '"reason":""}]}'.length));
      assert.deepEqual(Object.keys(form).sort(), Object.keys(properties).sort(), rel);
      for (const list of ["findings", "prior_dispositions", "not_checked"]) {
        assert.deepEqual(Object.keys(form[list][0]).sort(), Object.keys(properties[list].items.properties).sort(), `${rel}: ${list}`);
      }
    }
  });

  test("the critic and the skills are short, and the skills lead to files that are there", () => {
    assert.ok(linesOf(read("agents/blind-critic.md")) <= 60);
    assert.match(read("agents/blind-critic.md"), /\nmodel: inherit\ntools:\n {2}- read_file\nsubagent: true\nmainAgent: false\n---\n/);
    // It cannot list a directory, so index.json has to name what goes along, and the critic has to be told to read it first.
    assert.match(read("cli/ahoo_swarm/view.py"), /"inputs": inputs/);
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
    const [{ gates }, { scripts }] = [".ahoo-swarm.json", "package.json"].map((name) => JSON.parse(fs.readFileSync(path.join(ROOT, name), "utf8")));
    assert.match(scripts.test, /^node --test 'scripts\/test\/\*\.test\.mjs' && node scripts\/skills\.mjs check$/);
    assert.deepEqual(Object.keys(gates).sort(), ["ahoo-claude-swarm", "ahoo-swarm", "core"]);
    assert.equal(gates.core.paths, undefined, "core runs on every change so high-risk diffs never lack a matching gate");

    // Trace the real commands declared in .ahoo-swarm.json with stub node/python3 binaries to verify exact coverage.
    const stubDir = fs.mkdtempSync(path.join(tmp, "gate-trace-"));
    const traceLog = path.join(stubDir, "calls.log");
    for (const bin of ["node", "python3"]) {
      const stub = path.join(stubDir, bin);
      fs.writeFileSync(stub, `#!/bin/sh\nprintf '%s' "${bin}" >> "$GATE_TRACE_LOG"\nfor a in "$@"; do printf '\\t%s' "$a" >> "$GATE_TRACE_LOG"; done\nprintf '\\n' >> "$GATE_TRACE_LOG"\n`, { mode: 0o755 });
    }
    const traceGate = (argv) => {
      fs.writeFileSync(traceLog, "");
      const res = spawnSync(argv[0], argv.slice(1), { cwd: ROOT, encoding: "utf8", env: { ...process.env, PATH: `${stubDir}:${process.env.PATH}`, GATE_TRACE_LOG: traceLog } });
      assert.equal(res.status, 0, res.stderr || res.stdout);
      return fs.readFileSync(traceLog, "utf8").trim().split("\n").filter(Boolean).map((line) => line.split("\t"));
    };

    const coreCalls = traceGate(gates.core.argv);
    const ahooCalls = traceGate(gates["ahoo-swarm"].argv);
    const claudeCalls = traceGate(gates["ahoo-claude-swarm"].argv);
    const allTests = fs.readdirSync(HERE).filter((name) => name.endsWith(".test.mjs")).map((name) => `scripts/test/${name}`).sort();

    assert.equal(coreCalls.length, 3, "core runs non-swarm node tests, skills check, and repo-wide test_leak");
    assert.deepEqual(coreCalls[0].slice(0, 3), ["node", "--test", "--test-concurrency=4"]);
    assert.deepEqual(coreCalls[1], ["node", "scripts/skills.mjs", "check"]);
    assert.deepEqual(coreCalls[2], ["python3", "-B", "-m", "unittest", "test_leak"]);
    assert.deepEqual(ahooCalls, [["node", "--test", "scripts/test/ahoo-swarm.test.mjs"]]);
    assert.deepEqual(claudeCalls, [["node", "--test", "--test-concurrency=4", "scripts/test/claude-swarm*.test.mjs"]]);

    const coreSelected = coreCalls[0].slice(3).sort();
    const ahooSelected = ["scripts/test/ahoo-swarm.test.mjs"];
    const claudeSelected = allTests.filter((p) => p.startsWith("scripts/test/claude-swarm"));
    assert.equal(new Set([...coreSelected, ...ahooSelected, ...claudeSelected]).size, coreSelected.length + ahooSelected.length + claudeSelected.length, "gate suites must be pairwise disjoint");
    assert.deepEqual([...coreSelected, ...ahooSelected, ...claudeSelected].sort(), allTests, "gate suites must cover every scripts/test/*.test.mjs");

    // Verify paths cover required inputs (including non-.test.mjs fixtures like claude-swarm-budgets.json) and stay disjoint across plugins.
    const matchesAny = (globs, rel) => globs.some((g) => new RegExp("^" + g.replace(/\*\*\/|\*\*|\*|\?|[.+^${}()|[\]\\]/g, (m) => ({ "**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]" }[m] ?? "\\" + m)) + "$", "i").test(rel));
    assert.ok(matchesAny(gates["ahoo-swarm"].paths, "plugins/ahoo-swarm/cli/swarm.py"));
    assert.ok(!matchesAny(gates["ahoo-swarm"].paths, "plugins/ahoo-claude-swarm/hooks/pre-tool.sh"));
    assert.ok(matchesAny(gates["ahoo-claude-swarm"].paths, "plugins/ahoo-claude-swarm/hooks/pre-tool.sh"));
    assert.ok(matchesAny(gates["ahoo-claude-swarm"].paths, "scripts/test/claude-swarm-budgets.json"));
    assert.ok(!matchesAny(gates["ahoo-claude-swarm"].paths, "plugins/ahoo-swarm/cli/swarm.py"));
  });

  test("the skill for many lanes stays small, and names nothing of the plugin before this one", () => {
    const lanes = read("skills/multi-lane-swarm/SKILL.md");
    assert.ok(linesOf(lanes) <= 200, `${linesOf(lanes)} lines`);
    for (const legacy of ["slice-init", "circuit-breaker", "install-hooks", "collab/"]) assert.ok(!lanes.includes(legacy), legacy);
  });

  test("every command, hold and flag that the skills name is one of the CLI", () => {
    const cli = read("cli/ahoo_swarm/cli.py") + "\n" + read("cli/ahoo_swarm/ship_cli.py");
    const policy = read("cli/ahoo_swarm/policy.py");
    const commands = [...cli.matchAll(/^COMMANDS = \((.*)\)$/gm)].flatMap(([, list]) => list.match(/"[a-z-]+"/g)).map((name) => name.slice(1, -1));
    const check = (where, words, foreign) => {
      for (const flag of words.split(" -- ")[0].match(/--[a-z][a-z-]*/g) ?? []) {
        assert.ok(cli.includes(`"${flag}"`) || foreign?.has(flag), `${where}: ${flag}`);
      }
      for (const [, hold] of words.matchAll(/--hold ([a-z_]+)/g)) assert.ok(policy.includes(`"${hold}"`), `${where}: ${hold}`);
    };
    for (const rel of skillFiles) {
      const text = read(rel);
      for (const [, command, rest] of text.matchAll(/swarm\.py ([a-z][a-z-]*)((?: [^\n`]*)?)/g)) {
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

const run = (file, env, ...options) => new Promise((resolve) => {
  const child = spawn("python3", ["-B", "-m", "unittest", ...options, file], { cwd: SUITE, env, stdio: ["ignore", "pipe", "pipe"] });
  let output = "";
  for (const stream of [child.stdout, child.stderr]) stream.on("data", (chunk) => { output += chunk; });
  child.on("close", (status) => resolve({ status, output }));
});

describe("ahoo-swarm: its behavior", { concurrency: 4 }, () => {
  const files = fs.readdirSync(SUITE).filter((name) => /^test_.*\.py$/.test(name)).sort();
  for (const file of files) {
    test(file, async () => {
      const own = fs.mkdtempSync(path.join(tmp, `${path.basename(file, ".py")}-`));
      const env = { ...ENV, TMPDIR: own, AHOO_SWARM_STATE_DIR: path.join(own, "state"), AHOO_SWARM_CONFIG_DIR: path.join(own, "config"), HOME: own };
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
