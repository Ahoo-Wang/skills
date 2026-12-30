// M3 standalone test suite for Safe PR Delivery (forge, ship_scan, ship, outcome, migrate, ship_cli, ship-pr skill).
// Keeps strict disjoint file ownership from M2's ahoo-swarm.test.mjs until integration.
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

// Layer DAG covering M1 + M3 modules, and ceilings for M3 modules.
const LAYERS = {
  "base.py": 0, "risk.py": 0,
  "schema.py": 1, "proc.py": 1,
  "gitio.py": 2, "leak.py": 2, "config.py": 2, "receipts.py": 2, "backends/__init__.py": 2,
  "view.py": 3, "policy.py": 3, "backends/claude.py": 3, "forge.py": 3, "ship_scan.py": 3,
  "gate.py": 4, "waive.py": 4, "review.py": 4, "doctor.py": 4, "outcome.py": 4,
  "cli.py": 5, "ship.py": 5, "migrate.py": 5,
  "ship_cli.py": 6,
};
const M3_MODULES = {
  "forge.py": [3, 590],
  "ship_scan.py": [3, 370],
  "outcome.py": [4, 240],
  "ship.py": [5, 480],
  "migrate.py": [5, 360],
  "ship_cli.py": [6, 220],
};
const M3_SCHEMAS = ["outcome.schema.json", "plan.schema.json", "shipped.schema.json"];
const M3_TESTS = ["test_forge.py", "test_ship_scan.py", "test_ship.py", "test_outcome.py", "test_migrate.py"];
const MAX_COMPLEXITY = 15;

const STDLIB = new Set(("__future__ argparse base64 contextlib dataclasses fcntl functools hashlib json math os platform pwd queue re secrets "
  + "select shlex shutil signal stat subprocess sys tempfile threading time typing unicodedata urllib.parse").split(" "));

const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "ahoo-swarm-m3-"));
after(() => fs.rmSync(tmp, { recursive: true, force: true }));
const read = (rel) => fs.readFileSync(path.join(PLUGIN, rel), "utf8");
const walk = (dir) => fs.readdirSync(dir, { recursive: true }).map((name) => name.split(path.sep).join("/"));
const linesOf = (text) => text.split("\n").length - (text.endsWith("\n") ? 1 : 0);

const CI_MARKERS = (/^CI_MARKERS = \(([^)]*)\)/m.exec(read("cli/ahoo_swarm/config.py"))?.[1] ?? "").match(/\w+/g) ?? [];
const cleaned = (from) => {
  const env = { ...from, PYTHONDONTWRITEBYTECODE: "1", GIT_CONFIG_GLOBAL: "/dev/null" };
  for (const name of Object.keys(env)) {
    if (CI_MARKERS.includes(name) || /^(ANTHROPIC_|CLAUDE|AHOO_SWARM_|ANTIGRAVITY_|GIT_(?!CONFIG_GLOBAL))/.test(name)) delete env[name];
  }
  return env;
};
const ENV = cleaned(process.env);
const m3PythonFiles = ["cli/swarm_ship.py", ...Object.keys(M3_MODULES).map((name) => `cli/ahoo_swarm/${name}`)];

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
  const run = spawnSync("python3", ["-B", "-I", "-c", FACTS, ...m3PythonFiles], { cwd: PLUGIN, env: ENV, encoding: "utf8" });
  return () => {
    assert.equal(run.status, 0, run.stderr);
    return JSON.parse(run.stdout);
  };
})();

describe("ahoo-swarm M3: files and structure", () => {
  test("no bytecode is written and module headers/ceilings hold", () => {
    assert.equal(read("cli/swarm_ship.py").split("\n")[0], FIRST_LINE);
    assert.ok(linesOf(read("cli/swarm_ship.py")) <= 12);
    for (const [name, [, ceiling]] of Object.entries(M3_MODULES)) {
      const text = read(`cli/ahoo_swarm/${name}`);
      assert.equal(text.split("\n")[0], "from __future__ import annotations", name);
      assert.ok(linesOf(text) <= ceiling, `${name}: ${linesOf(text)} > ${ceiling}`);
    }
  });

  test("M3 modules obey acyclic layers, stdlib-only, Python 3.9 syntax, and complexity <= 15", () => {
    const layerOf = (name) => {
      const rel = name.replace(/^ahoo_swarm\.?/, "").replaceAll(".", "/");
      return LAYERS[`${rel}.py`] ?? LAYERS[`${rel}/__init__.py`];
    };
    const over = [];
    for (const [file, { imports, complexity }] of Object.entries(facts())) {
      const own = LAYERS[file.replace("cli/ahoo_swarm/", "")] ?? Infinity;
      for (const name of imports) {
        if (!name.startsWith("ahoo_swarm")) assert.ok(STDLIB.has(name), `${file} imports ${name}`);
        else if (layerOf(name) !== undefined) assert.ok(layerOf(name) < own, `${file} (L${own}) imports ${name} (L${layerOf(name)})`);
      }
      for (const [fn, value] of Object.entries(complexity)) {
        if (value > MAX_COMPLEXITY) over.push([file, fn, value]);
      }
      assert.doesNotMatch(read(file), /slots=True|strict=True|zip\([^)]*strict=/, file);
      assert.doesNotMatch(read(file), /["'](?:jq|shasum|uuidgen|sha256sum)["']/, file);
    }
    assert.deepEqual(over, [], "[file, function, complexity]");
  });

  test("M3 schemas are closed and valid JSON", () => {
    const closed = (schema, where) => {
      if (schema === null || typeof schema !== "object") return;
      if (Array.isArray(schema)) return schema.forEach((one, idx) => closed(one, `${where}[${idx}]`));
      if (schema.properties && schema.type === "object") {
        assert.ok(schema.additionalProperties !== undefined, `${where} lacks additionalProperties`);
      }
      for (const [key, value] of Object.entries(schema)) closed(value, `${where}.${key}`);
    };
    for (const name of M3_SCHEMAS) closed(JSON.parse(read(`cli/schemas/${name}`)), name);
  });

  test("ship-pr skill stays within 500 lines, links resolve, and commands/flags match ship_cli.py", () => {
    const skill = read("skills/ship-pr/SKILL.md");
    assert.ok(linesOf(skill) <= 500, `SKILL.md has ${linesOf(skill)} lines`);
    assert.match(skill, /## When this skill is wrong\n[\s\S]*\[Skill\] ship-pr: [\s\S]*https:\/\/github\.com\/Ahoo-Wang\/skills\/issues\/new\?template=skill\.yml/);
    for (const ref of ["ci-triage", "migration"]) assert.ok(skill.includes(`./references/${ref}.md`), ref);
    const mdFiles = walk(path.join(PLUGIN, "skills/ship-pr")).filter((n) => n.endsWith(".md")).map((n) => `skills/ship-pr/${n}`);
    const cli = read("cli/ahoo_swarm/ship_cli.py");
    for (const rel of mdFiles) {
      const text = read(rel);
      for (const [, target] of text.matchAll(/\]\((\.[^)#]+)(?:#[^)]*)?\)/g)) {
        assert.ok(fs.existsSync(path.resolve(path.dirname(path.join(PLUGIN, rel)), target)), `${rel} -> ${target}`);
      }
      for (const [, cmd, flags] of text.matchAll(/swarm_ship\.py ([a-z][a-z-]*)((?: [^\n`]*)?)/g)) {
        assert.ok(cli.includes(`"${cmd}"`), `${rel}: ${cmd}`);
        for (const flag of flags.match(/--[a-z][a-z-]*/g) ?? []) {
          assert.ok(new RegExp(`"${flag}"`).test(cli), `${rel}: ${cmd} ${flag}`);
        }
      }
    }
  });
});

const run = (file, env) => new Promise((resolve) => {
  const child = spawn("python3", ["-B", "-m", "unittest", file], { cwd: SUITE, env, stdio: ["ignore", "pipe", "pipe"] });
  let output = "";
  for (const stream of [child.stdout, child.stderr]) stream.on("data", (chunk) => { output += chunk; });
  child.on("close", (status) => resolve({ status, output }));
});

describe("ahoo-swarm M3: behavior", { concurrency: 4 }, () => {
  for (const file of M3_TESTS) {
    test(file, async () => {
      const own = fs.mkdtempSync(path.join(tmp, `${path.basename(file, ".py")}-`));
      const env = { ...ENV, TMPDIR: own, AHOO_SWARM_STATE_DIR: path.join(own, "state"), AHOO_SWARM_CONFIG_DIR: path.join(own, "config"), HOME: own };
      const { status, output } = await run(file, env);
      assert.equal(status, 0, output);
      assert.match(output, /\nRan [1-9]\d* tests? in /);
    });
  }

  test("no bytecode files left behind", () => {
    const pyc = [...walk(PLUGIN), ...walk(SUITE)].filter((name) => /__pycache__|\.pyc$/.test(name));
    assert.deepEqual(pyc, []);
  });
});
