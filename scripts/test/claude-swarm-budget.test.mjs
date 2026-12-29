// How large the scripts of ahoo-claude-swarm may get. claude-swarm-budgets.json holds the limits. A change that needs more
// than a limit first asks what can go: a higher one is a decision for the pull request, and nothing to be raised in passing.

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";

const HERE = path.dirname(fileURLToPath(import.meta.url));
const ROOT = path.resolve(HERE, "..", "..");
const PLUGIN = "plugins/ahoo-claude-swarm";
const LEGACY = `${PLUGIN}/skills/claude-collab/scripts/circuit-breaker.py`; // the only one that may have functions over the limit
const BUDGETS = JSON.parse(fs.readFileSync(path.join(HERE, "claude-swarm-budgets.json"), "utf8"));

const read = (rel) => fs.readFileSync(path.join(ROOT, rel), "utf8");
const scripts = fs.readdirSync(path.join(ROOT, PLUGIN), { recursive: true })
  .map((name) => `${PLUGIN}/${name.split(path.sep).join("/")}`)
  .filter((rel) => /\.(py|sh)$/.test(rel))
  .sort();

/** As `wc -l` counts them, and one more for a last line without an end. */
const linesOf = (text) => text.split("\n").length - (text.endsWith("\n") || text === "" ? 1 : 0);

const INTERPRETER = /(^|[\s;&|($`/])(python3?|jq|awk|sed|perl|ruby|node|bash|sh)\s/;
const isOdd = (line, quote) => (line.replace(/\\./g, "").split(quote).length - 1) % 2 === 1;

/**
 * The scripts in the text of a shell script that go over several lines: [{ line, length }]. That is every heredoc, and
 * every quoted text that is still open at the end of a line on which an interpreter is called. `length` counts the lines
 * between the one that opens it and the one that closes it. This goes by lines and knows no more of the shell than that.
 */
function embedded(text) {
  const lines = text.split("\n");
  const found = [];
  let command = ""; // what the line continues, when the one before ended in a backslash
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i];
    if (/^\s*#/.test(line)) continue;
    command += line;
    const heredoc = line.match(/(?<!<)<<-?\s*(["']|\\?)([A-Za-z_]\w*)/);
    const quote = INTERPRETER.test(command) ? ["'", '"'].find((mark) => isOdd(line, mark)) : undefined;
    let isEnd = null;
    if (heredoc) isEnd = (next) => next.trim() === heredoc[2];
    else if (quote) isEnd = (next) => isOdd(next, quote);
    if (isEnd) {
      const start = i;
      do i += 1; while (i < lines.length && !isEnd(lines[i]));
      found.push({ line: start + 1, length: i - start - 1 });
    }
    command = /\\$/.test(lines[i] ?? "") ? command : "";
  }
  return found;
}

// 1 for the function, and 1 for each way that the code may take besides. A function within another one counts for both.
const COMPLEXITY = `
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
        tree = ast.parse(source.read(), path)
    functions = found[path] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions[node.name] = max(complexity(node), functions.get(node.name, 0))
print(json.dumps(found))
`;

function complexities(files) {
  const r = spawnSync("python3", ["-B", "-I", "-S", "-c", COMPLEXITY, ...files], { cwd: ROOT, encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  return JSON.parse(r.stdout);
}

describe("ahoo-claude-swarm: the budget of its scripts", () => {
  test("every script has a line ceiling and keeps it, and no ceiling is left over", () => {
    assert.ok(scripts.length > 0);
    assert.deepEqual(Object.keys(BUDGETS.files).sort(), scripts, "claude-swarm-budgets.json lists every .py and .sh of the plugin, and no other");
    const over = scripts.map((rel) => [rel, linesOf(read(rel)), BUDGETS.files[rel]]).filter(([, lines, ceiling]) => !(lines <= ceiling));
    assert.deepEqual(over, [], "[file, lines, ceiling]: take something out before you raise the ceiling");
  });

  test("no shell script holds another script that is longer than the limit", () => {
    const limit = BUDGETS.max_embedded_script_lines;
    const body = (count) => "  x\n".repeat(count);
    for (const [open, close] of [
      ["cat <<'EOF'\n", "EOF\n"], ["cat <<-EOF >&2\n", "\tEOF\n"], ["python3 - <<\\EOF\n", "EOF\n"], ["python3 -B -I -S -c '\n", "' \"$1\"\n"],
      ['python3 -c "\n', '" || exit 1\n'], ["out=$(printf '%s' \"$x\" | jq -r --arg a \"$b\" '\n", "')\n"], ["jq -n \\\n  --arg a b '\n", "'\n"],
    ]) {
      const found = embedded(`#!/bin/sh\n# it's a comment\n${open}${body(limit + 1)}${close}jq -r '.a' <<<"$x"\necho "it's"\n`);
      assert.deepEqual(found.map(({ length }) => length), [limit + 1], open);
    }

    const all = scripts.filter((rel) => rel.endsWith(".sh")).flatMap((rel) => embedded(read(rel)).map((script) => ({ rel, ...script })));
    assert.ok(all.length > 0, "there are some, so they are found");
    assert.deepEqual(all.filter(({ length }) => length > limit), [], "what is longer belongs into a file of its own, which can be tested");
  });

  test("no Python function is more complex than the limit, but for those of circuit-breaker.py that are listed", () => {
    const limit = BUDGETS.max_cyclomatic_complexity;
    const allowed = BUDGETS.cc_allowlist;
    assert.deepEqual(Object.keys(allowed).filter((rel) => rel !== LEGACY), [], "no other file may have an exception");
    const found = complexities(scripts.filter((rel) => rel.endsWith(".py")));
    const over = Object.entries(found).flatMap(([rel, functions]) =>
      Object.entries(functions).filter(([name, value]) => value > (allowed[rel]?.[name] ?? limit)).map(([name, value]) => [rel, name, value]));
    assert.deepEqual(over, [], "[file, function, complexity]");
    const stale = Object.entries(allowed).flatMap(([rel, functions]) => Object.keys(functions).filter((name) => !(found[rel]?.[name] > limit)));
    assert.deepEqual(stale, [], "these need no exception any more");
  });
});
