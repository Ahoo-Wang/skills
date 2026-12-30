import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import {
  CB, SLICE_CHECK, STOCK_PYTHON, PY_FLAGS, TMP, SYNTHETIC, git, digest, mode, readJson, write, cb, py, finding,
  blockers, minor, fixed, nextRepoCount, Repo, PASS, RED, assertGuard, slicedRepo, bindingOf, approving, recordCritic,
  gatedRepo, gate, runGate, evidenceFile, headTree,
} from "./lib/claude-swarm-breaker-helpers.mjs";

describe("acceptance gates", () => {
  test("R2-05: a gate that leaves a daemon behind returns at once, and leaves evidence", () => {
    const argv = ["sh", "-c", "echo begun; sleep 25 & echo done; echo err >&2"];
    const repo = gatedRepo(gate("unit", ...argv));
    const start = Date.now();
    const r = runGate(repo, "unit");
    assert.ok(Date.now() - start < 20_000, "it did not wait for the daemon, which still has its output open");
    assert.equal(r.status, 0, r.stderr);
    assert.deepEqual([r.stdout, r.stderr], ["begun\ndone\nerr\n", ""]);

    const tree = headTree(repo);
    const [json, log] = ["json", "log"].map((suffix) => evidenceFile(repo, tree, "unit", suffix));
    assert.deepEqual([mode(json), mode(log)], ["600", "600"]);
    assert.equal(fs.readFileSync(log, "utf8"), r.stdout);
    const { ts, ...row } = readJson(json);
    assert.match(ts, /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/);
    assert.deepEqual(row, {
      schema: 1, tree, merge_tree: tree, gate_id: "unit", cmd_sha256: digest("sha256", JSON.stringify(argv)), exit_code: 0,
      log_sha256: digest("sha256", r.stdout), branch: "feat/sample", slice_id: "s-1",
    });
    assert.deepEqual(repo.state().tests, { last: "pass", reds: 0, head: git(repo.work, "rev-parse", "HEAD"), tree, fp: null });
    assert.deepEqual(repo.events().map((e) => e.event), ["test"]);
  });

  test("a gate runs at the root of the worktree, without a shell, on the code that is committed", () => {
    const repo = gatedRepo(gate("where", "pwd"), gate("words", "echo", "a  b", "$HOME", "*"));
    assert.equal(cb(["test", "--gate", "where"], { cwd: path.join(repo.work, "src") }).stdout, `${repo.work}\n`);
    assert.equal(runGate(repo, "words").stdout, "a  b $HOME *\n");
    assert.ok(fs.existsSync(evidenceFile(repo, headTree(repo), "words")));
  });

  test("what did not run, was dirty, changed the code or was synthetic leaves no evidence", () => {
    const none = (repo, id) => assert.ok(!fs.existsSync(evidenceFile(repo, headTree(repo), id)), id);
    const repo = gatedRepo(gate("missing", "no-such-program"), gate("unit", "sh", "-c", "exit 0"), gate("edit", "sh", "-c", "echo 1 >>src/app.py"));
    const missing = runGate(repo, "missing");
    assert.equal(missing.status, 127);
    assert.match(missing.stderr, /^ERROR: cannot run no-such-program/);
    none(repo, "missing");
    assert.equal(repo.state(), undefined, "it says nothing about the code");

    assert.equal(runGate(repo, "unit", "--cwd", repo.work).status, 0);
    fs.rmSync(path.join(repo.git, "collab/evidence"), { recursive: true });
    assert.equal(repo.cb(["test", "--gate", "unit"], { env: SYNTHETIC }).status, 0);
    none(repo, "unit");

    repo.edit({ "notes.md": "untracked\n" });
    const dirty = runGate(repo, "unit");
    assert.equal(dirty.status, 0);
    assert.match(dirty.stderr, /^GATE_EVIDENCE_SKIPPED gate=unit reason=dirty_tree$/m);
    none(repo, "unit");
    assert.deepEqual([repo.state().tests.last, repo.state().tests.tree], ["pass", null]);
    fs.rmSync(path.join(repo.work, "notes.md"));

    assert.match(runGate(repo, "edit").stderr, /^GATE_EVIDENCE_SKIPPED gate=edit reason=dirty_tree$/m);
    none(repo, "edit");
  });

  test("R2-06: a plain string is no gate, and nobody guesses what it would run", () => {
    const plain = gatedRepo(gate("unit", "true"), "npm test");
    const refused = runGate(plain, "unit");
    assert.equal(refused.status, 64);
    assert.match(refused.stderr, /acceptance_gates\[1\] must be an object with exactly the keys id and argv/);

    const repo = gatedRepo(gate("unit", "true"), gate("lint", "true"));
    const unknown = runGate(repo, "nope");
    assert.equal(unknown.status, 64);
    assert.match(unknown.stderr, /it has: unit, lint$/m);
    assert.equal(runGate(repo, "unit", "--", "true").status, 64);
    assert.equal(runGate(repo, "unit", "--slice", "s-unknown").status, 64);
    assert.equal(runGate(new Repo(), "unit").status, 64, "without a contract there is no gate");
  });

  test("R2-07: a pass is kept with its commit and tree until something fails", () => {
    const repo = slicedRepo("T2-localized");
    const [head, tree] = [git(repo.work, "rev-parse", "HEAD"), headTree(repo)];
    const passed = { last: "pass", reds: 0, head, tree, fp: null };
    assert.equal(repo.test(...PASS).status, 0);
    assert.deepEqual(repo.state().tests, passed);

    repo.edit({ "notes.md": "untracked\n" });
    assert.equal(repo.test(...PASS).status, 0);
    assert.deepEqual(repo.state().tests, { ...passed, tree: null }, "what lies around may have helped");
    fs.rmSync(path.join(repo.work, "notes.md"));
    assert.equal(repo.test(...PASS).status, 0);
    assert.equal(repo.test(...RED).status, 3);
    assert.deepEqual([repo.state().tests.last, repo.state().tests.tree], ["red", null]);
  });

  test("evidence wants every gate of every slice, as it is written now", () => {
    const repo = gatedRepo(gate("unit", "true"), gate("lint", "sh", "-c", "exit 3"));
    const file = path.join(repo.git, "collab/slices/s-1.json");
    const ask = (...files) => {
      const r = repo.cb(["evidence", "--base", "main", ...(files.length ? files : [file]).flatMap((f) => ["--slice-file", f])]);
      return [r.status, ...r.stdout.trim().split("\n")];
    };
    const tree = headTree(repo);
    const missing = (id, why, slice = "s-1") => `MISSING_GATE_EVIDENCE gate=${id} reason=${why} tree=${tree} slice=${slice}`;
    assert.deepEqual(ask(), [1, missing("unit", "missing"), missing("lint", "missing")]);
    assert.equal(runGate(repo, "unit").status, 0);
    assert.equal(runGate(repo, "lint").status, 3);
    assert.deepEqual(ask(), [1, missing("lint", "failed")]);
    repo.slice("s-1", "T2-localized", { acceptance_gates: [gate("unit", "true"), gate("lint", "true")] });
    assert.deepEqual(ask(), [1, missing("lint", "stale_command")]);
    assert.equal(runGate(repo, "lint").status, 0);
    assert.deepEqual(ask(), [0, `GATE_EVIDENCE_OK tree=${tree}`]);

    const plain = repo.slice("s-2", "T2-localized", { acceptance_gates: ["npm test"] });
    const broken = path.join(TMP, "broken-slice.json");
    write(broken, "[]");
    assert.deepEqual(ask(file, plain, broken), [1, missing("-", "invalid_slice", "s-2.json"), missing("-", "invalid_slice", "broken-slice.json")]);

    // Evidence is about a tree: with the next commit it is gone.
    repo.commit({ "src/app.py": "x = 2\n" });
    assert.equal(ask()[0], 1);
  });

  test("when both sides have changed a file, only a gate on the merged tree is evidence", () => {
    const lines = (first, last) => [first, ...Array(20).fill("pass"), last, ""].join("\n");
    const repo = new Repo("main");
    repo.commit({ "src/app.py": lines("a = 0", "b = 0") });
    git(repo.work, "checkout", "-qb", "feat/sample");
    repo.branch = "feat/sample";
    repo.commit({ "src/app.py": lines("a = 1", "b = 0") });
    const file = repo.slice("s-1", "T2-localized", { acceptance_gates: [gate("unit", "grep", "-c", "= 1", "src/app.py")] });
    const onMain = (files) => {
      git(repo.work, "checkout", "-q", "main");
      repo.commit(files);
      git(repo.work, "checkout", "-q", "feat/sample");
    };
    const ask = () => {
      const r = repo.cb(["evidence", "--base", "main", "--slice-file", file]);
      return [r.status, r.stdout.trim()];
    };
    const [head, tree] = [git(repo.work, "rev-parse", "HEAD"), headTree(repo)];
    assert.equal(runGate(repo, "unit").stdout, "1\n");
    onMain({ "docs/a.md": "a\n" });
    assert.deepEqual(ask(), [0, `GATE_EVIDENCE_OK tree=${tree}`], "main has moved, but not here");

    onMain({ "src/app.py": lines("a = 0", "b = 1") });
    const merged = git(repo.work, "merge-tree", "--write-tree", "main", "HEAD");
    assert.deepEqual(ask(), [1, `MISSING_GATE_EVIDENCE gate=unit reason=needs_merged_tree tree=${merged} slice=s-1`]);
    assert.equal(runGate(repo, "unit").status, 0);
    assert.equal(ask()[0], 1, "HEAD alone does not say how the two get along");

    assert.equal(runGate(repo, "unit", "--merged").status, 64);
    const worktrees = git(repo.work, "worktree", "list");
    const r = runGate(repo, "unit", "--merged", "--base", "main");
    assert.deepEqual([r.status, r.stdout], [0, "2\n"], r.stderr);
    const row = readJson(evidenceFile(repo, merged, "unit"));
    assert.deepEqual([row.tree, row.merge_tree, row.exit_code], [merged, merged, 0]);
    assert.deepEqual(ask(), [0, `GATE_EVIDENCE_OK tree=${tree}`]);
    assert.equal(git(repo.work, "worktree", "list"), worktrees, "nothing is left behind");
    assert.equal(git(repo.work, "rev-parse", "HEAD"), head);
    assert.equal(git(repo.work, "status", "--porcelain"), "");

    onMain({ "src/app.py": lines("a = 2", "b = 1") });
    const conflict = runGate(repo, "unit", "--merged", "--base", "main");
    assert.equal(conflict.status, 64);
    assert.match(conflict.stderr, /does not merge cleanly into main/);
  });
});

describe("slice contracts", () => {
  const init = (repo, ...args) => repo.cb(["slice-init", ...args]);
  const validate = (...args) => spawnSync(STOCK_PYTHON, [...PY_FLAGS, SLICE_CHECK, "validate", ...args], { cwd: TMP, encoding: "utf8" });

  test("slice-init writes a contract that validate --strict accepts", () => {
    const repo = slicedRepo();
    const file = path.join(repo.git, "collab/slices/s-9.json");
    const base = git(repo.work, "rev-parse", "main");
    const args = [
      "--id", "s-9", "--tier", "T3-cross-file", "--allowed", "src/**", "tests/**", "--allowed", "docs", "--forbidden", "secrets/**",
      "--test-path", "checks", "--base-sha", base, "--gate", "unit=FOO=1 npm test", "--gate", "lint=npm run 'lint all'",
      "--gate-json", '{"id": "all", "argv": ["bash", "-c", "make a && make b"]}',
    ];
    const r = init(repo, ...args);
    assert.deepEqual([r.status, r.stdout], [0, `SLICE_CREATED ${file}\n`], r.stderr);
    const expected = {
      slice_id: "s-9", tier: "T3-cross-file", branch: "feat/sample", base_sha: base,
      allowed_paths: ["src/**", "tests/**", "docs"], forbidden_paths: ["secrets/**"], test_paths: ["checks"],
      acceptance_gates: [gate("unit", "env", "FOO=1", "npm", "test"), gate("lint", "npm", "run", "lint all"), gate("all", "bash", "-c", "make a && make b")],
    };
    assert.deepEqual(readJson(file), expected);
    const checked = validate("--strict", file);
    assert.deepEqual([checked.status, checked.stderr], [0, ""]);

    const again = init(repo, "--id", "s-9", "--tier", "T1-trivial", "--allowed", "docs");
    assert.equal(again.status, 1);
    assert.match(again.stderr, /^ERROR: slice exists: .*--force/);
    assert.deepEqual(readJson(file), expected, "it is left alone");
    assert.equal(init(repo, "--id", "s-9", "--tier", "T1-trivial", "--allowed", "docs", "--branch", "refs/heads/feat/x", "--force").status, 0);
    assert.deepEqual(readJson(file), {
      slice_id: "s-9", tier: "T1-trivial", branch: "feat/x", allowed_paths: ["docs"], forbidden_paths: [], test_paths: [], acceptance_gates: [],
    });
  });

  test("slice-init refuses what no contract may hold, and writes nothing", () => {
    const repo = new Repo();
    const cases = [
      [/at least one acceptance gate/, { tier: "T3-cross-file", gates: [] }],
      [/at least one acceptance gate/, { tier: "T4-high-risk", gates: [] }],
      [/tier must be one of/, { tier: "T3" }],
      [/slice_id must match/, { id: "../s" }],
      [/slice_id must match/, { id: "-s" }],
      [/parent traversal/, { allowed: "../src" }],
      [/--gate-json/, { gates: ["--gate", "unit=npm test && npm run lint"] }],
      [/--gate-json/, { gates: ["--gate", "unit=echo $HOME"] }],
      [/--gate-json/, { gates: ["--gate", "unit=echo 'open"] }],
      [/--gate-json/, { gates: ["--gate", "unit="] }],
      [/--gate-json/, { gates: ["--gate", "unit=FOO=1"] }],
      [/--gate-json/, { gates: ["--gate", "npm test"] }],
      [/id must match/, { gates: ["--gate", "Unit=npm test"] }],
      [/unique: unit/, { gates: ["--gate", "unit=a", "--gate", "unit=b"] }],
      [/--gate-json is no JSON/, { gates: ["--gate-json", "["] }],
      [/--gate-json must be an object/, { gates: ["--gate-json", "[]"] }],
      [/exactly the keys id and argv/, { gates: ["--gate-json", '{"id": "unit"}'] }],
      [/\.argv must be/, { gates: ["--gate-json", '{"id": "unit", "argv": []}'] }],
    ];
    for (const [message, { id = "s-1", tier = "T2-localized", allowed = "src", gates = ["--gate", "unit=npm test"] }] of cases) {
      const r = init(repo, `--id=${id}`, "--tier", tier, "--allowed", allowed, ...gates);
      assert.equal(r.status, 64, `${message}: ${r.stdout}${r.stderr}`);
      assert.match(r.stderr, message);
    }
    git(repo.work, "checkout", "-q", "--detach");
    assert.match(init(repo, "--id", "s-1", "--tier", "T1-trivial", "--allowed", "src").stderr, /branch must not be empty/);
    assert.ok(!fs.existsSync(path.join(repo.git, "collab/slices")));
    assert.equal(init(repo, "--id", "s-1", "--tier", "T1-trivial", "--allowed", "src", "--branch", "feat/sample").status, 0);
  });

  test("validate wants a tier and well-formed gates, and with --strict everything that identifies a slice", () => {
    for (const args of [["--help"], ["-h"], ["validate", "--help"]]) {
      const help = spawnSync(STOCK_PYTHON, [...PY_FLAGS, SLICE_CHECK, ...args], { encoding: "utf8" });
      assert.deepEqual([help.status, help.stderr], [0, ""]);
      assert.match(help.stdout, /^Usage: slice-check\.py /);
    }
    for (const args of [[], ["--strict"], ["a", "b"], ["--nope", "a"]]) assert.equal(validate(...args).status, 64, args.join(" "));

    const file = path.join(TMP, "contract.json");
    const full = { slice_id: "s-1", tier: "T2-localized", branch: "feat/x", allowed_paths: ["src"] };
    const check = (change, ...flags) => {
      write(file, JSON.stringify({ ...full, ...change }));
      const r = validate(...flags, file);
      return [r.status, r.stderr];
    };
    assert.deepEqual(check({}), [0, ""]);
    assert.deepEqual(check({}, "--strict"), [0, ""]);
    assert.equal(validate(file, "--strict").status, 0, "the flag may come last");

    // Fine as long as nobody asks for more.
    for (const change of [{ tier: undefined }, { slice_id: undefined }, { branch: undefined }, { branch: "" }, { slice_id: "a b" }]) {
      const what = JSON.stringify(Object.keys(change));
      const [status, stderr] = check(change);
      assert.equal(status, 0, what);
      const expectedWarn = "tier" in change
        ? `WARNING: slice file ${file}: tier is missing: the slice is treated as T4-high-risk\nWARNING: slice file ${file}: acceptance_gates is empty; T3/T4 slices require at least one acceptance gate to ship\n`
        : "";
      assert.equal(stderr, expectedWarn, what);
      const strict = check(change, "--strict");
      assert.equal(strict[0], 64, what);
      assert.match(strict[1], /^ERROR: invalid slice file \(.*contract\.json\): /, what);
    }
    const malformed = [
      { tier: null }, { tier: "T3" }, { tier: "t2-localized" }, { tier: 2 }, { slice_id: null }, { slice_id: " " }, { slice_id: 5 },
      { branch: null }, { branch: 5 }, { allowed_paths: [] }, { allowed_paths: ["../x"] }, { forbidden_paths: "x" }, { test_paths: "x" }, { test_paths: ["../x"] },
      { test_paths: [""] }, { acceptance_gates: "npm test" }, { acceptance_gates: [" "] }, { acceptance_gates: [5] },
      { acceptance_gates: [{ id: "unit" }] }, { acceptance_gates: [{ ...gate("unit", "a"), cwd: "." }] }, { acceptance_gates: [gate("Unit", "a")] },
      { acceptance_gates: [gate("unit")] }, { acceptance_gates: [gate("unit", "a", "")] },
      { acceptance_gates: [gate("unit", " ")] }, { acceptance_gates: [gate("unit", "a", 5)] }, { acceptance_gates: [gate("unit", "a\0")] },
      { acceptance_gates: [gate("unit", "a"), gate("unit", "b")] }, { acceptance_gates: ["npm test"] }, { acceptance_gates: [gate("unit", "a"), "npm test"] },
    ];
    for (const change of malformed) {
      const [status, stderr] = check(change);
      assert.equal(status, 64, JSON.stringify(change));
      assert.match(stderr, /^ERROR: invalid slice file /, JSON.stringify(change));
    }
    for (const change of [{ acceptance_gates: null }, { test_paths: null }, { acceptance_gates: [gate("unit", "no-such-program")] }]) {
      assert.deepEqual(check(change, "--strict"), [0, ""], JSON.stringify(change));
    }
  });

  test("slice-init warns of each slice of another branch that may change the same paths, and writes the contract all the same", () => {
    const repo = slicedRepo("T2-localized", { "src/app.py": "x = 1\n" }, { allowed_paths: ["src/api", "docs/**"] });
    const file = path.join(repo.git, "collab/slices/s-9.json");
    const warned = (...allowed) => {
      const r = init(repo, "--force", "--id", "s-9", "--tier", "T1-trivial", "--branch", "feat/next", "--allowed", ...allowed);
      assert.deepEqual([r.status, r.stdout], [0, `SLICE_CREATED ${file}\n`], r.stderr);
      return r.stderr;
    };
    const about = (pairs, slice = "s-1", branch = "feat/sample") => `WARNING: slice s-9 overlaps slice ${slice} of branch ${branch}: ${pairs}\n`;
    for (const [allowed, pairs] of [
      [["src/api"], "src/api and src/api"], [["src/api/x.py"], "src/api/x.py and src/api"], [["src"], "src and src/api"],
      [["src/**"], "src/** and src/api"], [["src/api/*.py"], "src/api/*.py and src/api"], [["docs/a.md"], "docs/a.md and docs/**"],
      [["docs/*/b.md"], "docs/*/b.md and docs/**"], [["**"], "** and src/api, ** and docs/**"],
    ]) {
      assert.equal(warned(...allowed), about(pairs), allowed.join());
    }
    assert.equal(warned("src/apis", "src/*.py", "doc", "tests/**"), "");
    const many = Array.from({ length: 7 }, (_, i) => `src/api/${i}.py`);
    assert.equal(warned(...many), about(many.slice(0, 5).map((name) => `${name} and src/api`).join(", ")), "five of them are enough");

    // The slices of one branch may well share their paths.
    const beside = init(repo, "--id", "s-8", "--tier", "T1-trivial", "--allowed", "src/**");
    assert.deepEqual([beside.status, beside.stderr], [0, ""]);
    fs.rmSync(path.join(repo.git, "collab/slices/s-8.json"));

    // Nobody works on a branch that is not there, and what cannot be read overlaps with nothing.
    repo.slice("s-2", "T1-trivial", { branch: "feat/other", allowed_paths: ["../lib", 5, "lib/*"] });
    assert.equal(warned("lib"), "");
    git(repo.work, "branch", "feat/other", "main");
    assert.equal(warned("lib"), about("lib and lib/*", "s-2", "feat/other"), "a branch without a commit is not merged");
    write(path.join(repo.git, "collab/slices/s-3.json"), "{");
    assert.equal(warned("tests"), "");
  });

  test("slice-init does not warn of a slice whose reviewed commit the base has already", () => {
    for (const how of ["--ff-only", "--squash"]) {
      const repo = slicedRepo("T2-localized");
      assert.equal(repo.review([], { receipt: approving(repo) }).code, 0);
      assert.equal(repo.state().slices["s-1"].closed, true);
      git(repo.work, "checkout", "-qb", "feat/next", "main");
      const warned = () => {
        const r = init(repo, "--force", "--id", "s-9", "--tier", "T1-trivial", "--allowed", "src");
        assert.equal(r.status, 0, r.stderr);
        return r.stderr;
      };
      assert.equal(warned(), "WARNING: slice s-9 overlaps slice s-1 of branch feat/sample: src and **\n", "closed, but not merged");
      git(repo.work, "checkout", "-q", "main");
      git(repo.work, "merge", "-q", how, "feat/sample");
      if (how === "--squash") git(repo.work, "commit", "-qm", "squashed");
      git(repo.work, "checkout", "-q", "feat/next");
      assert.equal(warned(), "", how);
    }
  });

  test("active-slice names what a branch ships under: open over closed, highest tier first, with all slices and invalid files", () => {
    const repo = new Repo();
    const active = (...args) => JSON.parse(repo.cb(["active-slice", ...args]).stdout);
    assert.deepEqual(active(), {});
    repo.slice("s-0", "T4-high-risk", { branch: "feat/other" });
    assert.deepEqual(active(), {});
    const low = repo.slice("s-1", "T1-trivial");
    assert.deepEqual(active(), {
      slice_id: "s-1", tier: "T1-trivial", file: low,
      slices: [{ slice_id: "s-1", tier: "T1-trivial", file: low, closed: false }],
      invalid_files: [],
    });
    const high = repo.slice("s-2", "T3-cross-file");
    assert.deepEqual(active(), {
      slice_id: "s-2", tier: "T3-cross-file", file: high,
      slices: [
        { slice_id: "s-2", tier: "T3-cross-file", file: high, closed: false },
        { slice_id: "s-1", tier: "T1-trivial", file: low, closed: false },
      ],
      invalid_files: [],
    });
    assert.equal(repo.implement({ slice: "s-2" }).code, 0);
    assert.equal(repo.review([], { slice: "s-2" }).code, 0);
    assert.equal(repo.state().slices["s-2"].closed, true);
    assert.equal("s-1" in repo.state().slices, false);
    assert.equal(repo.preflight("review", { slice: "s-1" }).code, 0);
    assert.equal(repo.state().current_slice, "s-1");
    // Open/current slice s-1 is preferred over closed s-2, and both appear in slices[].
    assert.deepEqual(active(), {
      slice_id: "s-1", tier: "T1-trivial", file: low,
      slices: [
        { slice_id: "s-1", tier: "T1-trivial", file: low, closed: false },
        { slice_id: "s-2", tier: "T3-cross-file", file: high, closed: true },
      ],
      invalid_files: [],
    });
    assert.equal(active("--branch", "feat/sample").slice_id, "s-1");
    assert.deepEqual(JSON.parse(cb(["active-slice", "--gitdir", repo.git, "--branch", "feat/other"]).stdout).slice_id, "s-0");

    // Corrupt slice JSON causes non-zero exit and reports invalid_files.
    write(path.join(repo.git, "collab/slices/corrupt.json"), "{");
    const bad = repo.cb(["active-slice"]);
    assert.equal(bad.status, 1);
    assert.deepEqual(JSON.parse(bad.stdout).invalid_files, ["corrupt.json"]);
  });
});

describe("tiers that fail closed", () => {
  const ledger = (repo, ...rows) =>
    write(path.join(repo.git, "collab/telemetry/runs.jsonl"), rows.map((r) => JSON.stringify({ status: "ok", branch: "feat/sample", slice_id: "", ...r })).join("\n") + "\n");

  test("R3-01: a T1 slice does not get around a T4 slice of the same branch that nobody has touched", () => {
    const repo = slicedRepo("T4-high-risk");
    const low = repo.slice("s-2", "T1-trivial");
    for (const opts of [{ slice: "s-2" }, { sliceFile: low }, {}]) {
      const r = repo.preflight("review", opts);
      assertGuard(r, "architect_routing", "architect");
      assert.equal(r.cb.routing.slice_id, "s-1", JSON.stringify(opts));
    }
    for (const args of [[], ["--slice", "s-2"], ["--slice-file", low]]) {
      const held = repo.cb(["gate", ...args]);
      assert.equal(held.status, 75, args.join(" "));
      assert.match(held.stdout, /^HOLD: T3\/T4 slice without an architect run\nCIRCUIT_BREAKER_GUARD .*rule=architect_routing required_action=architect slice=s-1 /);
    }
    write(path.join(TMP, "bad-slice.json"), "{");
    assert.equal(repo.cb(["gate", "--slice-file", path.join(TMP, "bad-slice.json")]).status, 64);
  });

  test("R3-02: a tier that is missing or malformed counts as T4", () => {
    for (const tier of ["", "T3", "T2", "t1-trivial", "T1-trivial ", 1, null]) {
      const what = JSON.stringify(tier);
      const repo = slicedRepo();
      repo.slice("s-1", tier === null ? "" : tier, tier === null ? { tier } : {});
      assertGuard(repo.preflight("review"), "architect_routing", "architect");
      assertGuard(repo.preflight("implement"), "architect_routing", "architect");
      assert.equal(repo.cb(["gate"]).status, 75, what);
      // Once it was touched, nobody lowers it by adding what was missing.
      repo.slice("s-1", "T1-trivial");
      assert.equal(repo.preflight("review").code, 76, what);
    }
    assert.deepEqual(py("out([cb.core.tier_rank(t) for t in (None, 'T1-trivial', 'T2-localized', 'T3-cross-file', 'T4-high-risk', '', 3, [])])"), [0, 1, 2, 3, 4, 4, 4, 4]);
    const module = py("out([cb.core.TIERS, cb.paths._slice_check().TIERS])");
    assert.deepEqual(module[0], module[1], "both scripts know the same tiers");
  });

  test("R3-03: where a swarm works, production code needs a contract before it is reviewed or shipped", () => {
    const repo = new Repo();
    repo.commit({ "src/app.py": "x = 1\n" });
    assert.equal(repo.preflight("review").code, 0, "nobody else works here");
    assert.equal(repo.cb(["gate"]).status, 0);

    // The directory that this very run writes to is no swarm. That of another run is.
    const own = path.join(repo.git, "collab/runs/r-1");
    fs.mkdirSync(own, { recursive: true });
    const inside = () => repo.cb(["preflight", "--role", "review", "--session-id", "x", "--ticket", path.join(own, "ticket.json"), "--receipt", path.join(own, "receipt.json")]);
    assert.equal(inside().status, 0);
    fs.mkdirSync(path.join(repo.git, "collab/runs/r-2"));
    assert.equal(inside().status, 76);

    for (const [role, more] of [["review", {}], ["rereview", { resume: "sid-x" }]]) {
      const r = repo.preflight(role, more);
      assertGuard(r, "slice_missing", "slice_init");
      assert.equal(r.cb.routing, null);
      assert.match(r.cb.reason, /src\/app\.py/);
      assert.match(r.stderr, /circuit-breaker\.py slice-init --id <id> --tier <tier>/);
    }
    for (const role of ["architect", "implement"]) assert.equal(repo.preflight(role).code, 0, role);
    const held = repo.cb(["gate"]);
    assert.equal(held.status, 75);
    assert.match(held.stdout, /^HOLD: .*\nCIRCUIT_BREAKER_GUARD .*rule=slice_missing required_action=slice_init$/m);
    const [allow, rule] = py("d = cb.preflight.check_preflight_decision(sys.argv[1], 'review', cwd=sys.argv[2])\nout([d['allow'], d['rule']])", [repo.git, repo.work]);
    assert.deepEqual([allow, rule], [false, "slice_missing"]);

    // Another repository is another matter, and so are documents.
    assert.equal(repo.preflight("review", { cwd: new Repo().work }).code, 0);
    const docs = new Repo();
    docs.commit({ "docs/a.md": "a\n", "tests/test_a.py": "" });
    docs.slice("s-9", "T1-trivial", { branch: "feat/other" });
    assert.deepEqual([docs.preflight("review").code, docs.cb(["gate"]).status], [0, 0]);

    // A base that nobody knows holds only what is to be shipped.
    git(repo.work, "branch", "-m", "main", "develop");
    assert.equal(repo.preflight("review").code, 0);
    assert.match(repo.cb(["gate"]).stdout, /cannot determine the base of this change/);
    assert.equal(repo.preflight("review", { base: "develop" }).code, 76);

    assert.equal(repo.cb(["slice-init", "--id", "s-1", "--tier", "T2-localized", "--allowed", "src"]).status, 0);
    repo.seedImplement("s-1");
    assert.equal(repo.preflight("review", { base: "develop" }).code, 0);
    assert.equal(repo.cb(["gate", "--base", "develop"]).status, 0);
  });

  test("a T4 slice goes from the architect to an implement run to the review", () => {
    const repo = slicedRepo("T4-high-risk", { "docs/a.md": "a\n" });
    assert.equal(repo.preflight("review").code, 0, "documents need neither");
    const early = repo.preflight("implement");
    assertGuard(early, "architect_routing", "architect");
    assert.match(early.stderr, /claude-run\.sh architect -B feat\/sample /);
    assert.equal(repo.run("architect", { env: SYNTHETIC }).code, 0);
    assert.equal(repo.run("architect", { status: "timeout" }).code, 0);
    assertGuard(repo.preflight("implement"), "architect_routing", "architect");

    const designed = repo.run("architect");
    assert.equal(designed.code, 0);
    assert.deepEqual(designed.cb.routing, { slice_id: "s-1", tier: "T4-high-risk", routed: null, arch_routed: "architect" });
    repo.commit({ "src/app.py": "x = 1\n" });
    assertGuard(repo.preflight("review"), "tier_routing", "implement");
    assert.equal(repo.cb(["gate"]).status, 75);
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.review([]).code, 0);
    assert.equal(repo.state().slices["s-1"].closed, true);
    assert.equal(repo.cb(["gate"]).status, 0);
  });

  test("an architect run from before the first touch counts for its slice on the same branch, or without a name for the first one", () => {
    for (const row of [{ slice_id: "s-1", branch: "feat/sample" }, { slice_id: "s-1", branch: "" }, {}, { circuit_breaker: { routing: { slice_id: "s-1" } } }]) {
      const repo = slicedRepo("T4-high-risk");
      ledger(repo, { role: "architect", ...row });
      assertGuard(repo.preflight("review"), "tier_routing", "implement");
      assert.equal(repo.state().slices["s-1"].arch_routed, "architect");
    }
    for (const row of [{ slice_id: "s-1", branch: "feat/old" }, { slice_id: "s-2" }, { branch: "feat/other" }, { status: "timeout" }, { circuit_breaker: { synthetic: true } }]) {
      const repo = slicedRepo("T4-high-risk");
      ledger(repo, { role: "architect", ...row });
      assertGuard(repo.preflight("review"), "architect_routing", "architect");
    }

    const two = slicedRepo("T4-high-risk");
    ledger(two, { role: "architect" });
    assertGuard(two.preflight("review"), "tier_routing", "implement");
    assert.equal(two.override().status, 0);
    two.slice("s-2", "T4-high-risk");
    const next = two.preflight("review");
    assertGuard(next, "architect_routing", "architect");
    assert.equal(next.cb.routing.slice_id, "s-2", "that design was not one for this slice");
  });

  test("what the ledger has settled already does not hide the slice that still waits", () => {
    for (const order of [["s-1", "s-2"], ["s-2", "s-1"]]) {
      const repo = new Repo();
      repo.commit({ "src/app.py": "x = 1\n" });
      for (const [n, id] of order.entries()) {
        const when = new Date(Date.UTC(2026, 0, 1 + n));
        fs.utimesSync(repo.slice(id, "T3-cross-file"), when, when);
      }
      ledger(repo, { role: "implement", slice_id: "s-1" });
      const held = repo.cb(["gate"]);
      assert.equal(held.status, 75, order.join());
      assert.match(held.stdout, /rule=tier_routing .*slice=s-2 /);
      assert.equal(repo.preflight("review").cb.routing.slice_id, "s-2");
    }
  });

  test("R3-05: a T4 slice takes two waivers, one for each run that it goes without", () => {
    const repo = slicedRepo("T4-high-risk");
    const waived = [repo.override("first"), repo.override("second", { scope: "slice:s-1" })];
    assert.deepEqual(waived.map((r) => r.status), [0, 0], waived.map((r) => r.stderr).join());
    assert.deepEqual(waived.map((r) => r.stdout.trim()), ["architect", "implement"].map((role) => `OVERRIDDEN branch:feat/sample: slice s-1 may go without ${role}`));
    assert.deepEqual(repo.events("override").map((e) => [e.rule, e.required_action, e.reason]), [["architect_routing", "architect", "first"], ["tier_routing", "implement", "second"]]);
    const { arch_routed, routed } = repo.state().slices["s-1"];
    assert.deepEqual([arch_routed, routed], ["waived", "waived"]);
    assert.equal(repo.preflight("review").code, 0);
    assert.equal(repo.override("third").status, 1);

    const once = slicedRepo("T4-high-risk");
    assert.equal(once.override().status, 0);
    assertGuard(once.preflight("review"), "tier_routing", "implement");
    assert.equal(once.preflight("implement").code, 0);
  });
});

describe("Wave 1 R1 adversarial regressions (F-01..F-18, N1..N12)", () => {
  test("F-01 & F-13: _patch_id resists diff.suppressBlankEmpty=true and fails closed on NUL bytes", () => {
    const repo = new Repo();
    repo.commit({
      "a.txt": "line1\n\nline3\n",
      "z.txt": "tail1\n\ntail3\n",
    });
    const base = git(repo.work, "rev-parse", "main");
    git(repo.work, "config", "diff.suppressBlankEmpty", "true");
    const b1 = JSON.parse(repo.cb(["binding", "--base", "main"]).stdout);
    assert.match(b1.patch_id, /^[0-9a-f]{40}$/);
    repo.commit({ "z.txt": "tail1\n\ntail3-changed\n" });
    const b2 = JSON.parse(repo.cb(["binding", "--base", "main"]).stdout);
    assert.match(b2.patch_id, /^[0-9a-f]{40}$/);
    assert.notEqual(b1.patch_id, b2.patch_id, "edit in last file must change patch_id even with suppressBlankEmpty=true");

    // F-13: NUL byte in text diff (via .gitattributes diff) -> unbound
    repo.commit({ ".gitattributes": "*.nul diff\n", "data.nul": "safe\0reviewed\n" });
    const bNul = JSON.parse(repo.cb(["binding", "--base", base]).stdout);
    assert.equal(bNul.patch_id, "unbound");
  });

  test("F-02: reviewer B closing its own minor F-01 never closes reviewer A's blocking F-01", () => {
    const repo = slicedRepo("T2-localized");
    const revA = repo.review([finding("F-01", "src/a.py")], { subject: "tree-1" });
    assert.equal(revA.code, 0);
    const revB = repo.run("review", { subject: "tree-1", findings: [minor("F-01", { file: "README.md" })] });
    assert.equal(revB.code, 0);
    const rrB = repo.run("rereview", {
      resume: revB.sid,
      subject: "tree-2",
      findings: [fixed("F-01", { severity: "minor", file: "README.md", disposition_rationale: "The README typo I reported is corrected now." })],
    });
    assert.equal(rrB.code, 0);
    assert.deepEqual(repo.openFindings(), [`F-01@${revA.sid.slice(0, 8)}`]);

    // Closing by full ledger key (both short and full sid) succeeds on changed code.
    const revC = repo.review([fixed(`F-01@${revA.sid}`)], { subject: "tree-3" });
    assert.equal(revC.code, 0);
    assert.deepEqual(repo.openFindings(), []);
  });

  test("F-03: late (stale) review stays out of rounds but still opens its blocking findings in findings_ledger", () => {
    const repo = slicedRepo("T2-localized");
    const revA = repo.preflight("review");
    const revB = repo.preflight("review");
    assert.equal(repo.record(revA, { findings: [finding("F-01", "src/a.py")], subject: "tree-1" }).code, 0);
    assert.equal(repo.implement().code, 0);
    const late = repo.record(revB, { findings: [finding("F-07", "src/b.py")], subject: "tree-1" });
    assert.equal(late.code, 0);
    assert.equal(repo.state().rounds.length, 0, "stale review stays out of rounds");
    assert.match(late.stderr, /REVIEW_NOT_SETTLED:/);
    assert.ok(repo.openFindings().some((k) => k.startsWith("F-07@")), "F-07 must enter findings_ledger");
  });

  test("F-05: implement -S <unknown> and foreign -l slice do not bypass T4 architect_routing", () => {
    const repo = slicedRepo("T4-high-risk");
    assertGuard(repo.preflight("implement", { slice: "unknown-id" }), "architect_routing", "architect");
    const foreign = path.join(TMP, "foreign-f05.json");
    write(foreign, JSON.stringify({ slice_id: "s-foreign", tier: "T1-trivial", branch: "feat/other", allowed_paths: ["**"] }));
    assertGuard(repo.preflight("implement", { sliceFile: foreign }), "architect_routing", "architect");
  });

  test("F-06, F-07, F-08, N2, N9, N10: gateless T3/T4, merged failure on disjoint base, shared gate ids, --slice-file, invalid/conflicting --base", () => {
    const repo = new Repo("main");
    repo.commit({ "src/app.py": "a = 1\n", "src/other.py": "b = 1\n" });
    git(repo.work, "checkout", "-qb", "feat/ev");
    repo.branch = "feat/ev";
    repo.commit({ "src/app.py": "a = 2\n" });

    // F-06 & N10: gateless T3/T4 fails validate --strict and cmd_evidence with missing_gates
    const gateless = repo.slice("s-gateless", "T3-cross-file", { acceptance_gates: [] });
    const val = spawnSync(STOCK_PYTHON, [...PY_FLAGS, SLICE_CHECK, "validate", "--strict", gateless], { encoding: "utf8" });
    assert.equal(val.status, 64);
    assert.match(val.stderr, /acceptance_gates must be non-empty/);
    const evMiss = repo.cb(["evidence", "--base", "main", "--slice-file", gateless]);
    assert.equal(evMiss.status, 1);
    assert.match(evMiss.stdout, /MISSING_GATE_EVIDENCE gate=- reason=missing_gates/);

    // F-08 & N10: two slices sharing gate id `unit` with different commands + external --slice-file
    const s1 = repo.slice("s-1", "T2-localized", { acceptance_gates: [gate("unit", "python3", "-c", "import sys; sys.exit(0)")] });
    const ext = path.join(TMP, "ext-s2.json");
    write(ext, JSON.stringify({
      slice_id: "s-ext", tier: "T2-localized", branch: "feat/ev", allowed_paths: ["**"],
      acceptance_gates: [gate("unit", "python3", "-c", "assert open('src/other.py').read().strip() == 'b = 1'")],
    }));
    assert.equal(runGate(repo, "unit", "--slice", "s-1").status, 0);
    assert.equal(runGate(repo, "unit", "--slice-file", ext).status, 0);
    assert.equal(repo.cb(["evidence", "--base", "main", "--slice-file", s1, "--slice-file", ext]).status, 0);

    // F-07 & N2: disjoint base movement breaks ext's gate on --merged; evidence must fail immediately even though HEAD passed
    git(repo.work, "checkout", "-q", "main");
    repo.commit({ "src/other.py": "b = 2\n" });
    git(repo.work, "checkout", "-q", "feat/ev");
    assert.equal(repo.cb(["evidence", "--base", "main", "--slice-file", ext]).status, 0, "disjoint without merged run still passes");
    assert.equal(runGate(repo, "unit", "--slice-file", ext, "--merged", "--base", "main").status, 1);
    const failedMerged = repo.cb(["evidence", "--base", "main", "--slice-file", ext]);
    assert.equal(failedMerged.status, 1);
    assert.match(failedMerged.stdout, /MISSING_GATE_EVIDENCE gate=unit reason=failed/);

    // N9: nonexistent --base exits 64; conflicting --base fails closed with reason=merge_conflict
    assert.equal(repo.cb(["evidence", "--base", "no-such-ref", "--slice-file", s1]).status, 64);
    git(repo.work, "checkout", "-q", "main");
    repo.commit({ "src/app.py": "a = 999\n" });
    git(repo.work, "checkout", "-q", "feat/ev");
    const conf = repo.cb(["evidence", "--base", "main", "--slice-file", s1]);
    assert.equal(conf.status, 1);
    assert.match(conf.stdout, /MISSING_GATE_EVIDENCE gate=- reason=merge_conflict/);
  });

  test("F-15: test --gate cleans up merged worktree on SIGTERM and enforces --timeout", async () => {
    const repo = gatedRepo(gate("hang", "python3", "-c", "import time; time.sleep(30)"));
    const beforeWts = git(repo.work, "worktree", "list");

    // --timeout kills hanging gate with 124 and leaves no worktree or evidence
    const timed = runGate(repo, "hang", "--merged", "--base", "main", "--timeout", "0.5");
    assert.equal(timed.status, 124, timed.stderr);
    assert.equal(git(repo.work, "worktree", "list"), beforeWts);

    // SIGTERM cleans up gate-merged-* worktree
    const child = spawn(STOCK_PYTHON, [...PY_FLAGS, CB, "test", "--cwd", repo.work, "--gate", "hang", "--merged", "--base", "main"], {
      stdio: ["ignore", "pipe", "pipe"],
    });
    await new Promise((r) => setTimeout(r, 700));
    child.kill("SIGTERM");
    const code = await new Promise((resolve) => child.on("close", (c) => resolve(c)));
    assert.notEqual(code, 0);
    assert.equal(git(repo.work, "worktree", "list"), beforeWts, "gate-merged worktree must be cleaned up on SIGTERM");
  });

  test("F-16 & N12.5: session-origin reads pre-launch sessions marker and detects cross-repo cross-role via --role", () => {
    const repoA = new Repo();
    const repoB = new Repo();
    const sid = "11111111-2222-4333-8444-555555555555";
    write(path.join(repoA.git, "collab/sessions", sid), "review\n");
    assert.equal(repoA.cb(["session-origin", "--session", sid]).stdout.trim(), "review");

    const ledgerPath = path.join(TMP, "global-n12-runs.jsonl");
    write(ledgerPath, JSON.stringify({ session_id: sid, role: "review", status: "ok", session_origin_role: "review" }) + "\n");
    // Without --role or with --role rereview: stays repo-local ("unknown" in repoB)
    assert.equal(repoB.cb(["session-origin", "--session", sid, "--ledger", ledgerPath]).stdout.trim(), "unknown");
    assert.equal(repoB.cb(["session-origin", "--session", sid, "--role", "rereview", "--ledger", ledgerPath]).stdout.trim(), "unknown");
    // With --role implement / architect: detects cross-repo review session
    assert.equal(repoB.cb(["session-origin", "--session", sid, "--role", "implement", "--ledger", ledgerPath]).stdout.trim(), "review");
  });

  test("F-17: a state without findings_ledger or lineage is corrupt, and nobody guesses what was open in it", () => {
    for (const field of ["findings_ledger", "lineage"]) {
      const repo = new Repo();
      repo.review([finding("V1-1", "src/a.py")], { subject: "tree-1" });
      const { [field]: _dropped, ...rest } = repo.state();
      write(repo.scopeFile(), JSON.stringify(rest, null, 2));
      const refused = repo.preflight("review");
      assert.deepEqual([refused.code, refused.cb.rule], [76, "state_corrupt"], field);
      assert.match(refused.cb.reason, /findings_ledger or lineage/);
      const [row] = JSON.parse(repo.cb(["status", "--json"]).stdout);
      assert.deepEqual([row.corrupt, row.ledger_open], [true, undefined], field);
    }
  });

  test("F-18: duplicate blocking finding IDs in one review get distinct ledger keys", () => {
    const repo = slicedRepo("T2-localized");
    const rev = repo.review([finding("F-01", "src/a.py"), finding("F-01", "src/b.py")], { subject: "tree-1" });
    assert.equal(rev.code, 0);
    const open = repo.openFindings();
    assert.equal(open.length, 2, `expected 2 distinct keys, got ${JSON.stringify(open)}`);
    assert.ok(open.some((k) => k.startsWith("F-01@")));
    assert.ok(open.some((k) => k.startsWith("F-01#2@")));
    // Closing only F-01 leaves F-01#2 open
    repo.run("rereview", { resume: rev.sid, subject: "tree-2", findings: [fixed("F-01")] });
    assert.equal(repo.openFindings().length, 1);
    assert.ok(repo.openFindings()[0].startsWith("F-01#2@"));
  });

  test("N6 & N12.4: T3->T4 upgrade requires post-design implement; 2nd T4 slice does not inherit sliceless implement; directive architect preserves findings", () => {
    // N6a: T3 -> implement -> upgrade to T4 -> architect -> must require post-design implement
    const up = slicedRepo("T3-cross-file");
    assert.equal(up.implement().code, 0);
    up.slice("s-1", "T4-high-risk");
    assertGuard(up.preflight("review"), "architect_routing", "architect");
    assert.equal(up.run("architect").code, 0);
    assertGuard(up.preflight("review"), "tier_routing", "implement");
    assert.equal(up.implement().code, 0);
    assert.equal(up.preflight("review").code, 0);

    // N6b: 2nd T4 slice after earlier sliceless implement must not inherit routed="implement"
    const two = slicedRepo("T3-cross-file");
    write(
      path.join(two.git, "collab/telemetry/runs.jsonl"),
      JSON.stringify({ role: "implement", status: "ok", slice_id: "", branch: "feat/sample" }) + "\n",
    );
    assert.equal(two.review([]).code, 0);
    two.slice("s-2", "T4-high-risk");
    assert.equal(two.run("architect", { slice: "s-2" }).code, 0);
    assertGuard(two.preflight("review", { slice: "s-2" }), "tier_routing", "implement");

    // N12.4: architect clearing a non-blocking directive does not wipe open findings_ledger
    const dir = slicedRepo("T2-localized");
    dir.review([finding("F-1", "src/a.py")], { subject: "tree-1" });
    assert.equal(dir.cb(["arm", "--scope", "branch:feat/sample", "--action", "architect", "--level", "directive", "--reason", "advisory"]).status, 0);
    assert.equal(dir.run("architect").code, 0);
    assert.equal(dir.openFindings().length, 1, "directive clear must not settle open findings");
  });
});

describe("Wave 1 R2 adversarial regressions (F-20, F-22..F-25)", () => {
  test("F-20: closed_head excludes already-merged closed slices from active-slice while keeping unmerged closed slices", () => {
    const repo = slicedRepo("T2-localized", { "src/a.py": "a = 1\n" });
    const closedCommit = git(repo.work, "rev-parse", "HEAD");
    const rev1 = repo.review([], { receipt: approving(repo) });
    assert.equal(rev1.code, 0);
    assert.equal(repo.state().slices["s-1"].closed, true);
    assert.equal(repo.state().slices["s-1"].closed_head, closedCommit);

    // Unmerged branch: closed s-1 is STILL returned by active-slice alongside a new s-2
    repo.slice("s-2", "T2-localized");
    const unmerged = JSON.parse(repo.cb(["active-slice", "--base", "main"]).stdout);
    assert.deepEqual(unmerged.slices.map((s) => s.slice_id).sort(), ["s-1", "s-2"]);

    // Merge closedCommit into main and reuse branch name for s-2: s-1 is excluded, only s-2 stays
    git(repo.work, "checkout", "-q", "main");
    git(repo.work, "merge", "-q", "--ff-only", "feat/sample");
    git(repo.work, "checkout", "-q", "feat/sample");
    repo.commit({ "src/b.py": "b = 1\n" });
    const merged = JSON.parse(repo.cb(["active-slice", "--base", "main"]).stdout);
    assert.deepEqual(merged.slices.map((s) => s.slice_id), ["s-2"]);
  });

  test("F-22 & F-23: branch rename + amend without -S preserves open findings via slice IDs and names foreign owner/session", () => {
    const repo = slicedRepo("T2-localized");
    const revA = repo.review([finding("F-22", "src/app.py")], { receipt: approving(repo, { verdict: "changes_requested", open_blocking: 1 }) });
    assert.equal(revA.code, 0);
    assert.ok(!repo.state().aliases.includes("slice:s-1"), "without -S, s-1 is in st.slices rather than aliases");

    // Rename branch, amend commit (rewriting SHA & tree), point s-1 at new branch, fresh reviewer approves
    git(repo.work, "branch", "-m", "feat/renamed");
    repo.branch = "feat/renamed";
    repo.slice("s-1", "T2-localized");
    write(path.join(repo.work, "src/app.py"), "x = 999\n");
    git(repo.work, "add", "src/app.py");
    git(repo.work, "commit", "--amend", "-qm", "rewritten commit after rename");

    const revB = repo.review([], { receipt: approving(repo) });
    assert.equal(revB.code, 0);
    const bound = bindingOf(repo.work, "--base", "main");
    const res = repo.cb(["approval", "--branch", "feat/renamed", "--tree", bound.tree, "--patch-id", bound.patch_id, "--base", "main", "--receipt", revB.receipt]);
    assert.equal(res.status, 75, res.stdout + res.stderr);
    assert.match(res.stdout, /^HOLD: open_findings 1: F-22@/m);
    assert.match(res.stdout, new RegExp(`from branch:feat/sample session ${revA.sid}`));
    assert.match(res.stdout, new RegExp(`rereview -r ${revA.sid} or override --review ${revA.sid}`));
  });

  test("F-24: editing a locked T3 slice down to gateless T2 still fails cmd_evidence with missing_gates", () => {
    const repo = slicedRepo("T3-cross-file");
    assert.equal(repo.implement().code, 0);
    // Downgrade slice file on disk to gateless T2-localized
    const downgraded = repo.slice("s-1", "T2-localized", { acceptance_gates: [] });
    const ev = repo.cb(["evidence", "--base", "main", "--slice-file", downgraded]);
    assert.equal(ev.status, 1, ev.stdout + ev.stderr);
    assert.match(ev.stdout, /MISSING_GATE_EVIDENCE gate=- reason=missing_gates tree=[0-9a-f]+ slice=s-1/);
  });

  test("F-25: raising T3 to T4 after implement -> architect clears pre-T4 routed and requires post-design implement", () => {
    const repo = slicedRepo("T3-cross-file");
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.run("architect").code, 0);
    assert.equal(repo.state().slices["s-1"].routed, "implement");
    assert.equal(repo.state().slices["s-1"].arch_routed, "architect");

    // Raise tier to T4-high-risk: routed must be cleared so post-design implement is required
    repo.slice("s-1", "T4-high-risk");
    assertGuard(repo.preflight("review"), "tier_routing", "implement");
    assert.equal(repo.state().slices["s-1"].routed, null);
    assert.equal(repo.implement().code, 0);
    assert.equal(repo.preflight("review").code, 0);
  });
});

describe("Wave 1 R3 adversarial regressions (F-30/R3-1, F-31, R3-2)", () => {
  test("F-30/R3-1 sub-case A: merge + follow-up prod commit on reused branch without new slice triggers slice_missing", () => {
    const repo = slicedRepo("T2-localized", { "src/a.py": "a = 1\n" });
    assert.equal(repo.review([], { receipt: approving(repo) }).code, 0);
    assert.equal(repo.state().slices["s-1"].closed, true);

    // Fast-forward merge s-1 into main and add new production code on the same branch without a new slice
    git(repo.work, "checkout", "-q", "main");
    git(repo.work, "merge", "-q", "--ff-only", "feat/sample");
    git(repo.work, "checkout", "-q", "feat/sample");
    repo.commit({ "src/b.py": "b = 1\n" });

    assert.deepEqual(JSON.parse(repo.cb(["active-slice", "--base", "main"]).stdout), {});
    assertGuard(repo.preflight("review", { base: "main" }), "slice_missing", "slice_init");
    const held = repo.cb(["gate", "--base", "main"]);
    assert.equal(held.status, 75, held.stdout + held.stderr);
    assert.match(held.stdout, /rule=slice_missing required_action=slice_init/);
  });

  test("F-30/R3-1 sub-case B: approved review on empty branch (HEAD == base) never closes slice or records closed_head", () => {
    const repo = new Repo();
    repo.slice("s-1", "T2-localized", { forbidden_paths: ["secrets/**"] });
    const emptyRev = repo.review([], { receipt: approving(repo) });
    assert.equal(emptyRev.code, 0);
    assert.equal(repo.state().slices["s-1"].closed, false);
    assert.equal(repo.state().slices["s-1"].closed_head, undefined);

    // Subsequent production commit on the branch still sees s-1 in force (never excluded as merged)
    repo.commit({ "secrets/prod.env": "KEY=1\n" });
    const active = JSON.parse(repo.cb(["active-slice", "--base", "main"]).stdout);
    assert.deepEqual(active.slices.map((s) => s.slice_id), ["s-1"]);
    assert.equal(active.slices[0].closed, false);
  });

  test("F-30 Variant A & F-31: slice-init --force and contract edits reopen a closed/merged slice; squash merge keeps old slice until removed or overwritten", () => {
    // Variant A1: direct contract edit changes contract_sha256 -> reopens closed/merged slice
    const edited = slicedRepo("T2-localized", { "src/a.py": "a = 1\n" });
    assert.equal(edited.review([], { receipt: approving(edited) }).code, 0);
    git(edited.work, "checkout", "-q", "main");
    git(edited.work, "merge", "-q", "--ff-only", "feat/sample");
    git(edited.work, "checkout", "-q", "feat/sample");
    edited.commit({ "src/b.py": "b = 1\n" });
    assert.deepEqual(JSON.parse(edited.cb(["active-slice", "--base", "main"]).stdout), {});
    // Rewriting s-1 with a new contract automatically reopens it
    edited.slice("s-1", "T2-localized", { allowed_paths: ["src/b.py"] });
    const reopened = JSON.parse(edited.cb(["active-slice", "--base", "main"]).stdout);
    assert.deepEqual(reopened.slices.map((s) => [s.slice_id, s.closed]), [["s-1", false]]);

    // Variant A2: slice-init --force (even byte-identical!) clears closed/closed_head/contract_sha256 in state
    const forced = slicedRepo("T2-localized", { "src/a.py": "a = 1\n" });
    const initArgs = ["slice-init", "--force", "--id", "s-1", "--tier", "T2-localized", "--allowed", "src/**"];
    assert.equal(forced.cb(initArgs).status, 0);
    assert.equal(forced.review([], { receipt: approving(forced) }).code, 0);
    git(forced.work, "checkout", "-q", "main");
    git(forced.work, "merge", "-q", "--ff-only", "feat/sample");
    git(forced.work, "checkout", "-q", "feat/sample");
    forced.commit({ "src/b.py": "b = 1\n" });
    assert.deepEqual(JSON.parse(forced.cb(["active-slice", "--base", "main"]).stdout), {});
    assert.equal(forced.cb(initArgs).status, 0);
    assert.equal(forced.state().slices["s-1"].closed, false);
    assert.equal(forced.state().slices["s-1"].closed_head, undefined);
    const afterForce = JSON.parse(forced.cb(["active-slice", "--base", "main"]).stdout);
    assert.deepEqual(afterForce.slices.map((s) => [s.slice_id, s.closed]), [["s-1", false]]);

    // F-31: squash merge does NOT auto-retire s-1; deleting s-1.json triggers slice_missing
    const squashed = slicedRepo("T2-localized", { "src/a.py": "a = 1\n" });
    assert.equal(squashed.review([], { receipt: approving(squashed) }).code, 0);
    git(squashed.work, "checkout", "-q", "main");
    git(squashed.work, "merge", "-q", "--squash", "feat/sample");
    git(squashed.work, "commit", "-qm", "squash PR #1");
    git(squashed.work, "checkout", "-q", "feat/sample");
    squashed.commit({ "src/b.py": "b = 1\n" });
    const stillActive = JSON.parse(squashed.cb(["active-slice", "--base", "main"]).stdout);
    assert.deepEqual(stillActive.slices.map((s) => s.slice_id), ["s-1"]);
    fs.rmSync(path.join(squashed.git, "collab/slices/s-1.json"));
    assert.deepEqual(JSON.parse(squashed.cb(["active-slice", "--base", "main"]).stdout), {});
    assert.equal(squashed.cb(["gate", "--base", "main"]).status, 75);
  });

  test("R3-2: T3 slice with prior implement + architect elevated to T4 holds even when a second slice s-2 is claimed (both open and closed)", () => {
    for (const closeBeforeRaise of [false, true]) {
      const repo = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
      assert.equal(repo.implement().code, 0);
      assert.equal(repo.run("architect").code, 0);
      if (closeBeforeRaise) {
        assert.equal(repo.review([], { receipt: approving(repo) }).code, 0);
        assert.equal(repo.state().slices["s-1"].closed, true);
      }

      // Elevate s-1 to T4 and add a second T2 slice s-2 on the same branch
      repo.slice("s-1", "T4-high-risk");
      const s2File = repo.slice("s-2", "T2-localized");

      // Claiming s-2 by id or file MUST NOT bypass s-1's post-design implement requirement
      const pre = repo.preflight("review", { sliceFile: s2File });
      assertGuard(pre, "tier_routing", "implement");
      assert.equal(pre.cb.routing.slice_id, "s-1", `closeBeforeRaise=${closeBeforeRaise}`);

      const held = repo.cb(["gate", "--slice-file", s2File]);
      assert.equal(held.status, 75, `closeBeforeRaise=${closeBeforeRaise}: ${held.stdout + held.stderr}`);
      assert.match(held.stdout, /rule=tier_routing .*slice=s-1/);

      // active-slice also reports s-1 as open (reopened) and primary holder
      const active = JSON.parse(repo.cb(["active-slice", "--base", "main"]).stdout);
      assert.equal(active.slice_id, "s-1");
      assert.equal(active.slices.find((s) => s.slice_id === "s-1").closed, false);
    }
  });
});

describe("Wave 1 Final Fresh-Review regressions (QF-01, QF-02, QF-03, QF-07)", () => {
  const addSubmodule = (repo, relPath = "vendor/sub", ignoreMode = "dirty") => {
    const subOrigin = path.join(TMP, `sub-origin-${nextRepoCount()}`);
    fs.mkdirSync(subOrigin, { recursive: true });
    git(subOrigin, "init", "-q", "-b", "main");
    write(path.join(subOrigin, "mod.py"), "v = 1\n");
    git(subOrigin, "add", "-A");
    git(subOrigin, "commit", "-qm", "sub init");

    git(repo.work, "-c", "protocol.file.allow=always", "submodule", "add", "-q", subOrigin, relPath);
    git(repo.work, "config", "-f", ".gitmodules", `submodule.${relPath}.ignore`, ignoreMode);
    git(repo.work, "add", "-A");
    git(repo.work, "commit", "-qm", "add submodule");
    return subOrigin;
  };

  test("QF-01: deleting or moving a T3/T4 contract fails closed across active-slice and gate, override waives it, and squash-merge cleanup works", () => {
    // 1. Delete open routed T3 contract + add T1 slice -> active-slice exits 75 with missing_contracts, gate HOLDs missing_contract
    const deleted = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    assert.equal(deleted.implement().code, 0);
    fs.rmSync(path.join(deleted.git, "collab/slices/s-1.json"));
    deleted.slice("s-2", "T1-trivial");

    const actDel = deleted.cb(["active-slice", "--base", "main"]);
    assert.equal(actDel.status, 75, actDel.stdout + actDel.stderr);
    assert.deepEqual(JSON.parse(actDel.stdout).missing_contracts, [{ slice_id: "s-1", tier: "T3-cross-file" }]);
    const gateDel = deleted.cb(["gate", "--base", "main"]);
    assert.equal(gateDel.status, 75, gateDel.stdout + gateDel.stderr);
    assert.match(gateDel.stdout, /rule=missing_contract required_action=restore_slice slice=s-1/);

    // override --scope slice:s-1 finds the branch scope and waives missing_contract
    const waived = deleted.override("retired old T3 slice", { scope: "slice:s-1" });
    assert.equal(waived.status, 0, waived.stdout + waived.stderr);
    assert.match(waived.stdout, /missing contract for slice s-1 waived/);
    assert.equal(deleted.cb(["active-slice", "--base", "main"]).status, 0);
    assert.equal(deleted.cb(["gate", "--base", "main"]).status, 0);

    // 2. Move open routed T3 contract to another branch + add T1 slice -> also HOLDs missing_contract
    const moved = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    assert.equal(moved.implement().code, 0);
    moved.slice("s-1", "T3-cross-file", { branch: "feat/elsewhere" });
    moved.slice("s-2", "T1-trivial");
    const actMoved = moved.cb(["active-slice", "--base", "main"]);
    assert.equal(actMoved.status, 75, actMoved.stdout + actMoved.stderr);
    assert.deepEqual(JSON.parse(actMoved.stdout).missing_contracts, [{ slice_id: "s-1", tier: "T3-cross-file" }]);
    const gateMoved = moved.cb(["gate", "--base", "main"]);
    assert.equal(gateMoved.status, 75, gateMoved.stdout + gateMoved.stderr);
    assert.match(gateMoved.stdout, /rule=missing_contract .*slice=s-1/);

    // 3. Closed T3 contract: deleting while closed_head is still unmerged HOLDs, but deleting after squash-merge + reset onto main succeeds
    const closed = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    assert.equal(closed.implement().code, 0);
    assert.equal(closed.review([], { receipt: approving(closed) }).code, 0);
    assert.equal(closed.state().slices["s-1"].closed, true);
    fs.rmSync(path.join(closed.git, "collab/slices/s-1.json"));
    assert.equal(closed.cb(["active-slice", "--base", "main"]).status, 75);
    assert.equal(closed.cb(["gate", "--base", "main"]).status, 75);

    // Squash-merge into main and reset feat/sample onto main so closed_head is no longer an ancestor of HEAD
    git(closed.work, "checkout", "-q", "main");
    git(closed.work, "merge", "-q", "--squash", "feat/sample");
    git(closed.work, "commit", "-qm", "squash PR");
    git(closed.work, "checkout", "-q", "feat/sample");
    git(closed.work, "reset", "-q", "--hard", "main");
    const afterSquash = closed.cb(["active-slice", "--base", "main"]);
    assert.equal(afterSquash.status, 0, afterSquash.stdout + afterSquash.stderr);
    assert.deepEqual(JSON.parse(afterSquash.stdout), {});
  });

  test("QF-02: test --gate skips evidence on dirty ignored submodule, --skip-worktree edit, and --assume-unchanged edit", () => {
    // A. Dirty submodule hidden by submodule.<name>.ignore=dirty and diff.ignoreSubmodules=all
    const subRepo = new Repo();
    subRepo.slice("s-sub", "T2-localized", { acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    addSubmodule(subRepo, "vendor/sub", "dirty");
    git(subRepo.work, "config", "diff.ignoreSubmodules", "all");
    write(path.join(subRepo.work, "vendor/sub/mod.py"), "v = 999\n");
    assert.equal(git(subRepo.work, "status", "--porcelain"), "");
    const rSub = subRepo.cb(["test", "--gate", "unit", "--slice", "s-sub"]);
    assert.equal(rSub.status, 0);
    assert.match(rSub.stderr, /^GATE_EVIDENCE_SKIPPED gate=unit reason=dirty_tree$/m);
    assert.equal(fs.existsSync(path.join(subRepo.git, "collab/evidence")), false);

    // B. Tracked file marked --skip-worktree and edited locally
    const skipRepo = new Repo();
    skipRepo.slice("s-skip", "T2-localized", { acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    git(skipRepo.work, "update-index", "--skip-worktree", "src/app.py");
    write(path.join(skipRepo.work, "src/app.py"), "x = 999\n");
    assert.equal(git(skipRepo.work, "status", "--porcelain"), "");
    const rSkip = skipRepo.cb(["test", "--gate", "unit", "--slice", "s-skip"]);
    assert.equal(rSkip.status, 0);
    assert.match(rSkip.stderr, /^GATE_EVIDENCE_SKIPPED gate=unit reason=dirty_tree$/m);
    assert.equal(fs.existsSync(path.join(skipRepo.git, "collab/evidence")), false);

    // C. Tracked file marked --assume-unchanged and edited locally
    const assumeRepo = new Repo();
    assumeRepo.slice("s-assume", "T2-localized", { acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    git(assumeRepo.work, "update-index", "--assume-unchanged", "src/app.py");
    write(path.join(assumeRepo.work, "src/app.py"), "x = 888\n");
    assert.equal(git(assumeRepo.work, "status", "--porcelain"), "");
    const rAssume = assumeRepo.cb(["test", "--gate", "unit", "--slice", "s-assume"]);
    assert.equal(rAssume.status, 0);
    assert.match(rAssume.stderr, /^GATE_EVIDENCE_SKIPPED gate=unit reason=dirty_tree$/m);
    assert.equal(fs.existsSync(path.join(assumeRepo.git, "collab/evidence")), false);
  });

  test("QF-03: submodule pointer bump under ignore=all changes patch_id, invalidates old approval, and is seen by preflight", () => {
    const repo = new Repo();
    const subOrigin = addSubmodule(repo, "vendor/sub", "all");
    git(repo.work, "config", "diff.ignoreSubmodules", "all");
    // Merge submodule baseline into main so the branch change is a pure submodule pointer bump
    git(repo.work, "checkout", "-q", "main");
    git(repo.work, "merge", "-q", "--ff-only", "feat/sample");
    git(repo.work, "checkout", "-q", "feat/sample");
    repo.slice("s-1", "T3-cross-file", { allowed_paths: ["src/**", "vendor/sub"], acceptance_gates: [{ id: "unit", argv: ["true"] }] });

    // Commit a production change, implement + approve it
    repo.commit({ "src/app.py": "x = 1\n" });
    assert.equal(repo.implement().code, 0);
    const bindBefore = JSON.parse(repo.cb(["binding", "--base", "main"]).stdout);
    const rev = repo.review([], { receipt: approving(repo, { base_sha: bindBefore.base_sha, tree: bindBefore.tree, patch_id: bindBefore.patch_id }) });
    assert.equal(rev.code, 0);

    // Now bump ONLY the submodule pointer on top
    write(path.join(subOrigin, "mod.py"), "v = 2\n");
    git(subOrigin, "add", "-A");
    git(subOrigin, "commit", "-qm", "sub bump");
    const newSubSha = git(subOrigin, "rev-parse", "HEAD");
    git(path.join(repo.work, "vendor/sub"), "-c", "protocol.file.allow=always", "fetch", "-q", "origin", "main");
    git(path.join(repo.work, "vendor/sub"), "checkout", "-q", newSubSha);
    git(repo.work, "update-index", "--cacheinfo", `160000,${newSubSha},vendor/sub`);
    git(repo.work, "commit", "-qm", "bump submodule");

    const bindAfter = JSON.parse(repo.cb(["binding", "--base", "main"]).stdout);
    assert.notEqual(bindAfter.tree, bindBefore.tree);
    assert.notEqual(bindAfter.patch_id, bindBefore.patch_id, "submodule bump under ignore=all must change patch_id");

    // Old receipt MUST be rejected by approval
    const ap = repo.cb([
      "approval", "--tree", bindAfter.tree, "--patch-id", bindAfter.patch_id, "--base", "main", "--receipt", rev.receipt,
    ]);
    assert.equal(ap.status, 1, ap.stdout + ap.stderr);
    assert.match(ap.stdout, /^REJECT: unbound_receipt/);

    // And a fresh unrouted T3 branch with ONLY a submodule bump triggers tier_routing in preflight
    const fresh = new Repo();
    const sub2 = addSubmodule(fresh, "vendor/sub", "all");
    git(fresh.work, "config", "diff.ignoreSubmodules", "all");
    git(fresh.work, "checkout", "-q", "main");
    git(fresh.work, "merge", "-q", "--ff-only", "feat/sample");
    git(fresh.work, "checkout", "-q", "feat/sample");
    fresh.slice("s-sub", "T3-cross-file", { allowed_paths: ["vendor/sub"], acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    write(path.join(sub2, "mod.py"), "v = 2\n");
    git(sub2, "add", "-A");
    git(sub2, "commit", "-qm", "sub2 bump");
    const newSub2Sha = git(sub2, "rev-parse", "HEAD");
    git(path.join(fresh.work, "vendor/sub"), "-c", "protocol.file.allow=always", "fetch", "-q", "origin", "main");
    git(path.join(fresh.work, "vendor/sub"), "checkout", "-q", newSub2Sha);
    git(fresh.work, "update-index", "--cacheinfo", `160000,${newSub2Sha},vendor/sub`);
    git(fresh.work, "commit", "-qm", "submodule-only change");
    assertGuard(fresh.preflight("review", { base: "main" }), "tier_routing", "implement");
  });

  test("QF-07: approval holds on corrupt foreign scope mentioning shipped tree/patch_id or unreadable, and warns on unrelated corrupt scope", () => {
    const repo = slicedRepo("T2-localized", { "src/app.py": "x = 1\n" });
    const bound = JSON.parse(repo.cb(["binding", "--base", "main"]).stdout);

    // Session A blocks tree T on feat/sample
    const blocked = repo.review(blockers(1), {
      sid: "sid-veto-a",
      receipt: approving(repo, {
        verdict: "changes_requested", open_blocking: 1,
        base_sha: bound.base_sha, tree: bound.tree, patch_id: bound.patch_id,
      }),
    });
    assert.equal(blocked.code, 0);
    const oldBreaker = path.join(repo.breakers, fs.readdirSync(repo.breakers).find((n) => n.includes("feat-sample")));

    // Rename branch to feat/renamed and have fresh Session B approve tree T
    git(repo.work, "branch", "-m", "feat/renamed");
    repo.branch = "feat/renamed";
    repo.slice("s-1", "T2-localized", { branch: "feat/renamed" });
    const ok = repo.review([], {
      sid: "sid-ok-b",
      receipt: approving(repo, { base_sha: bound.base_sha, tree: bound.tree, patch_id: bound.patch_id }),
    });
    assert.equal(ok.code, 0);

    // 1. Corrupt feat/sample breaker file so JSON is truncated while still containing tree T -> HOLD circuit_breaker + warning
    const savedRaw = fs.readFileSync(oldBreaker, "utf8");
    const treeIdx = savedRaw.indexOf(bound.tree);
    assert.ok(treeIdx > 0, "old scope state must contain tree sha");
    fs.writeFileSync(oldBreaker, savedRaw.slice(0, treeIdx + bound.tree.length));
    const heldTrunc = repo.cb([
      "approval", "--tree", bound.tree, "--patch-id", bound.patch_id, "--base", "main", "--receipt", ok.receipt,
    ]);
    assert.equal(heldTrunc.status, 75, heldTrunc.stdout + heldTrunc.stderr);
    assert.match(heldTrunc.stdout, /^HOLD: circuit_breaker rule=state_corrupt /);
    assert.match(heldTrunc.stderr, /WARNING: breaker state of another scope is corrupt/);

    // 2. Unreadable corrupt foreign scope file (chmod 000, non-root) -> HOLD circuit_breaker + warning
    if (process.getuid() !== 0) {
      fs.writeFileSync(oldBreaker, "{");
      fs.chmodSync(oldBreaker, 0);
      const heldUnreadable = repo.cb([
        "approval", "--tree", bound.tree, "--patch-id", bound.patch_id, "--base", "main", "--receipt", ok.receipt,
      ]);
      fs.chmodSync(oldBreaker, 0o600);
      assert.equal(heldUnreadable.status, 75, heldUnreadable.stdout + heldUnreadable.stderr);
      assert.match(heldUnreadable.stdout, /^HOLD: circuit_breaker rule=state_corrupt /);
      assert.match(heldUnreadable.stderr, /WARNING: breaker state of another scope is corrupt/);
    }

    // 3. Unrelated corrupt foreign scope that is readable and does NOT mention tree/patch_id -> APPROVED with stderr warning
    assert.equal(recordCritic(repo).status, 0);
    fs.writeFileSync(oldBreaker, '{"scope_key":"branch:feat/unrelated","broken":');
    const approvedWarn = repo.cb([
      "approval", "--tree", bound.tree, "--patch-id", bound.patch_id, "--base", "main", "--receipt", ok.receipt,
    ]);
    assert.equal(approvedWarn.status, 0, approvedWarn.stdout + approvedWarn.stderr);
    assert.match(approvedWarn.stdout, /^APPROVED: approved$/m);
    assert.match(approvedWarn.stderr, /WARNING: breaker state of another scope is corrupt/);
  });

  test("QF-08 / R5-N1: deleted closed T3 contract fails closed after rebase or amend without merge, and retires only when base tip contains the commit or squashed tree", () => {
    // A. Approve + rebase onto moved main + delete slice (NOT merged) -> HOLD missing_contract
    const rebased = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    assert.equal(rebased.implement().code, 0);
    assert.equal(rebased.review([], { receipt: approving(rebased) }).code, 0);
    assert.equal(rebased.state().slices["s-1"].closed, true);

    git(rebased.work, "checkout", "-q", "main");
    write(path.join(rebased.work, "docs/other.md"), "unrelated main change\n");
    git(rebased.work, "add", "-A");
    git(rebased.work, "commit", "-qm", "main moves");
    git(rebased.work, "checkout", "-q", "feat/sample");
    git(rebased.work, "rebase", "-q", "main");
    fs.rmSync(path.join(rebased.git, "collab/slices/s-1.json"));

    const actReb = rebased.cb(["active-slice", "--base", "main"]);
    assert.equal(actReb.status, 75, actReb.stdout + actReb.stderr);
    assert.deepEqual(JSON.parse(actReb.stdout).missing_contracts, [{ slice_id: "s-1", tier: "T3-cross-file" }]);
    const gateReb = rebased.cb(["gate", "--base", "main"]);
    assert.equal(gateReb.status, 75, gateReb.stdout + gateReb.stderr);
    assert.match(gateReb.stdout, /rule=missing_contract .*slice=s-1/);

    // B. Approve + amend + delete slice (NOT merged) -> HOLD missing_contract
    const amended = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    assert.equal(amended.implement().code, 0);
    assert.equal(amended.review([], { receipt: approving(amended) }).code, 0);
    write(path.join(amended.work, "src/app.py"), "x = 2\n");
    git(amended.work, "add", "-A");
    git(amended.work, "commit", "-q", "--amend", "--no-edit");
    fs.rmSync(path.join(amended.git, "collab/slices/s-1.json"));

    const gateAmend = amended.cb(["gate", "--base", "main"]);
    assert.equal(gateAmend.status, 75, gateAmend.stdout + gateAmend.stderr);
    assert.match(gateAmend.stdout, /rule=missing_contract .*slice=s-1/);

    // C. Squash-merge into main + delete slice retires cleanly (even before resetting feat/sample onto main, and after)
    const squashed = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    assert.equal(squashed.implement().code, 0);
    assert.equal(squashed.review([], { receipt: approving(squashed) }).code, 0);
    fs.rmSync(path.join(squashed.git, "collab/slices/s-1.json"));
    assert.equal(squashed.cb(["gate", "--base", "main"]).status, 75);

    git(squashed.work, "checkout", "-q", "main");
    git(squashed.work, "merge", "-q", "--squash", "feat/sample");
    git(squashed.work, "commit", "-qm", "squash PR");
    // Main also advances with another unrelated commit; merge-tree with main tip still yields main^{tree}
    write(path.join(squashed.work, "docs/later.md"), "later\n");
    git(squashed.work, "add", "-A");
    git(squashed.work, "commit", "-qm", "later main commit");
    git(squashed.work, "checkout", "-q", "feat/sample");

    const beforeReset = squashed.cb(["active-slice", "--base", "main"]);
    assert.equal(beforeReset.status, 0, beforeReset.stdout + beforeReset.stderr);
    assert.deepEqual(JSON.parse(beforeReset.stdout), {});

    git(squashed.work, "reset", "-q", "--hard", "main");
    const afterReset = squashed.cb(["active-slice", "--base", "main"]);
    assert.equal(afterReset.status, 0, afterReset.stdout + afterReset.stderr);
    assert.deepEqual(JSON.parse(afterReset.stdout), {});
  });

  test("R5-N2: --skip-worktree + rm in non-sparse checkout skips gate evidence, while sparseCheckout=true stays clean", () => {
    // Non-sparse checkout: --skip-worktree + deleting tracked file must count as dirty_tree
    const nonSparse = new Repo();
    nonSparse.slice("s-rm", "T2-localized", { acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    git(nonSparse.work, "update-index", "--skip-worktree", "src/app.py");
    fs.rmSync(path.join(nonSparse.work, "src/app.py"));
    assert.equal(git(nonSparse.work, "status", "--porcelain"), "");
    const rRm = nonSparse.cb(["test", "--gate", "unit", "--slice", "s-rm"]);
    assert.equal(rRm.status, 0);
    assert.match(rRm.stderr, /^GATE_EVIDENCE_SKIPPED gate=unit reason=dirty_tree$/m);
    assert.equal(fs.existsSync(path.join(nonSparse.git, "collab/evidence")), false);

    // Sparse checkout (core.sparseCheckout=true): absent S entry is legitimate and writes evidence cleanly
    const sparse = new Repo();
    sparse.commit({ "docs/keep.md": "keep\n" });
    sparse.slice("s-sp", "T2-localized", { acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    git(sparse.work, "config", "core.sparseCheckout", "true");
    git(sparse.work, "update-index", "--skip-worktree", "src/app.py");
    fs.rmSync(path.join(sparse.work, "src/app.py"));
    const rSp = sparse.cb(["test", "--gate", "unit", "--slice", "s-sp"]);
    assert.equal(rSp.status, 0, rSp.stdout + rSp.stderr);
    assert.doesNotMatch(rSp.stderr, /GATE_EVIDENCE_SKIPPED/);
    assert.equal(fs.existsSync(path.join(sparse.git, "collab/evidence")), true);
  });

  test("QF-10: approved review closes every routed slice in force on the branch so 2-slice T3 merge+cleanup does not leave a permanent HOLD", () => {
    const repo = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    repo.slice("s-2", "T3-cross-file", { allowed_paths: ["src/**"], acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    assert.equal(repo.implement({ slice: "s-1" }).code, 0);
    assert.equal(repo.cb(["test", "--", "true"]).status, 0);
    assert.equal(repo.implement({ slice: "s-2" }).code, 0);

    const rev = repo.review([], { receipt: approving(repo) });
    assert.equal(rev.code, 0);
    const st = repo.state();
    assert.equal(st.slices["s-1"].closed, true);
    assert.equal(st.slices["s-2"].closed, true);
    assert.equal(st.slices["s-1"].closed_head, st.slices["s-2"].closed_head);
    assert.ok(st.slices["s-1"].contract_sha256);
    assert.ok(st.slices["s-2"].contract_sha256);
    assert.notEqual(st.slices["s-1"].contract_sha256, st.slices["s-2"].contract_sha256);

    // Squash-merge into main and clean up both slice files
    git(repo.work, "checkout", "-q", "main");
    git(repo.work, "merge", "-q", "--squash", "feat/sample");
    git(repo.work, "commit", "-qm", "squash 2-slice PR");
    git(repo.work, "checkout", "-q", "feat/sample");
    git(repo.work, "reset", "-q", "--hard", "main");
    fs.rmSync(path.join(repo.git, "collab/slices/s-1.json"));
    fs.rmSync(path.join(repo.git, "collab/slices/s-2.json"));

    const act = repo.cb(["active-slice", "--base", "main"]);
    assert.equal(act.status, 0, act.stdout + act.stderr);
    assert.deepEqual(JSON.parse(act.stdout), {});
    assert.equal(repo.cb(["gate", "--base", "main"]).status, 0);
  });

  test("QF-11: printed override command waives missing_contract on a multi-alias scope when a contract moved to an older alias", () => {
    const repo = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    assert.equal(repo.implement().code, 0);
    // Give the scope two more branch aliases: feat/mid and feat/new (scope_key remains branch:feat/sample)
    const st = repo.state();
    st.aliases.push("branch:feat/mid", "branch:feat/new");
    const breakerFile = path.join(repo.breakers, fs.readdirSync(repo.breakers).find((n) => n.includes("feat-sample")));
    fs.writeFileSync(breakerFile, JSON.stringify(st, null, 2) + "\n");

    // Move s-1.json to the older alias feat/mid while checked out on feat/new
    git(repo.work, "checkout", "-q", "-b", "feat/new");
    repo.branch = "feat/new";
    repo.slice("s-1", "T3-cross-file", { branch: "feat/mid" });
    repo.slice("s-2", "T1-trivial", { branch: "feat/new" });

    const gated = repo.cb(["gate", "--base", "main"]);
    assert.equal(gated.status, 75, gated.stdout + gated.stderr);
    assert.match(gated.stdout, /rule=missing_contract .*slice=s-1/);
    const m = gated.stdout.match(/override --scope (\S+)/);
    assert.ok(m, "gate output must include printed override --scope command");

    // Running the exact printed scope waives s-1 cleanly
    const waived = repo.override("moved to old alias", { scope: m[1] });
    assert.equal(waived.status, 0, waived.stdout + waived.stderr);
    assert.match(waived.stdout, /missing contract for slice s-1 waived/);
    assert.equal(repo.cb(["gate", "--base", "main"]).status, 0);
  });

  test("R6-N1: override --scope branch:<scope_key> on an alias checkout resolves cwd so live T3 slices are never waived and older-alias holders do not block missing_contract", () => {
    const repo = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    repo.slice("s-2", "T3-cross-file", { allowed_paths: ["src/**"], acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    repo.slice("s-3", "T3-cross-file", { allowed_paths: ["src/**"], acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    assert.equal(repo.implement({ slice: "s-1" }).code, 0);
    assert.equal(repo.cb(["test", "--", "true"]).status, 0);
    assert.equal(repo.implement({ slice: "s-2" }).code, 0);
    assert.equal(repo.cb(["test", "--", "true"]).status, 0);
    assert.equal(repo.implement({ slice: "s-3" }).code, 0);

    // Give scope branch:feat/sample two aliases (feat/mid, feat/new) and check out feat/new
    const st0 = repo.state();
    st0.aliases.push("branch:feat/mid", "branch:feat/new");
    const breakerFile = path.join(repo.breakers, fs.readdirSync(repo.breakers).find((n) => n.includes("feat-sample")));
    fs.writeFileSync(breakerFile, JSON.stringify(st0, null, 2) + "\n");

    git(repo.work, "checkout", "-q", "-b", "feat/new");
    repo.branch = "feat/new";
    repo.slice("s-1", "T3-cross-file", { branch: "feat/new" });
    repo.slice("s-2", "T3-cross-file", { branch: "feat/mid" });
    repo.slice("s-3", "T3-cross-file", { branch: "feat/mid" });

    // Gate holds only on s-2 / s-3 (missing on feat/new), never on live s-1
    const gated = repo.cb(["gate", "--base", "main"]);
    assert.equal(gated.status, 75, gated.stdout + gated.stderr);
    assert.match(gated.stdout, /rule=missing_contract .*slice=s-2/);

    // Override with canonical scope_key (no --slice) waives s-2 and NEVER waives live s-1
    const w2 = repo.override("retire s-2", { scope: "branch:feat/sample" });
    assert.equal(w2.status, 0, w2.stdout + w2.stderr);
    assert.match(w2.stdout, /missing contract for slice s-2 waived/);
    assert.equal(readJson(breakerFile).slices["s-2"].contract_waived, true);
    assert.ok(!readJson(breakerFile).slices["s-1"].contract_waived, "live s-1 on feat/new must never be waived");

    // An unrelated unrouted T3 slice on older alias feat/mid must not block waiving s-3's missing_contract
    repo.slice("s-old", "T3-cross-file", { branch: "feat/mid" });
    const w3 = repo.override("retire s-3", { scope: "branch:feat/sample", slice: "s-3" });
    assert.equal(w3.status, 0, w3.stdout + w3.stderr);
    assert.match(w3.stdout, /missing contract for slice s-3 waived/);
    assert.equal(readJson(breakerFile).slices["s-3"].contract_waived, true);
    assert.ok(!readJson(breakerFile).slices["s-1"].contract_waived, "live s-1 must still not be waived");
    assert.equal(repo.cb(["gate", "--base", "main"]).status, 0);

    // Once nothing is missing on feat/new, canonical-scope override must fail with nothing to override and keep s-1 armed
    fs.rmSync(path.join(repo.git, "collab/slices/s-old.json"));
    const noop = repo.override("nothing missing", { scope: "branch:feat/sample" });
    assert.equal(noop.status, 1, noop.stdout + noop.stderr);
    assert.match(noop.stderr, /nothing to override/);
    assert.ok(!readJson(breakerFile).slices["s-1"].contract_waived, "live s-1 must remain protected");
  });

  test("QF-14: approving s-1 does not create or close an untouched planned slice s-9 and respects elevated T3->T4 tiers", () => {
    const repo = slicedRepo("T3-cross-file", { "src/app.py": "x = 1\n" });
    assert.equal(repo.implement({ slice: "s-1" }).code, 0);
    // Add an untouched planned slice s-9 on the same branch before approving s-1. It is T1: from T2 on, a planned slice
    // waits for its own implement run, and the review with it.
    repo.slice("s-9", "T1-trivial", { allowed_paths: ["src/**"] });

    const rev = repo.review([], { receipt: approving(repo) });
    assert.equal(rev.code, 0);
    const st = repo.state();
    assert.equal(st.slices["s-1"].closed, true);
    assert.equal("s-9" in st.slices, false, "approving s-1 must not create a state entry for untouched planned s-9");

    // s-9 remains the active open slice on the branch
    const act = repo.cb(["active-slice", "--base", "main"]);
    assert.equal(act.status, 0, act.stdout + act.stderr);
    assert.equal(JSON.parse(act.stdout).slice_id, "s-9");

    // Direct _judge_round check: non-active T2 (even if tracked) stays unclosed, and elevated T3->T4 without arch_routed stays unclosed
    const judged = py(`
st = cb.state._new_scope_state("branch:feat/sample")
st["rounds"] = [{"reviews": {"r1": {"verdict": "approved", "blockers": []}}}]
st["slices"] = {
    "s-1": {"tier": "T3-cross-file", "routed": "implement", "arch_routed": None, "closed": False},
    "s-4": {"tier": "T3-cross-file", "routed": "implement", "arch_routed": None, "closed": False},
    "s-8": {"tier": "T2-localized", "routed": None, "arch_routed": None, "closed": False},
}
in_force = [
    {"slice_id": "s-1", "tier": "T3-cross-file", "contract_sha256": "h1"},
    {"slice_id": "s-4", "tier": "T4-high-risk", "contract_sha256": "h4"},
    {"slice_id": "s-8", "tier": "T2-localized", "contract_sha256": "h8"},
    {"slice_id": "s-9", "tier": "T2-localized", "contract_sha256": "h9"},
]
cb.rounds._judge_round(st, {"slice_id": "s-1", "tier": "T3-cross-file"}, {"receipt": "r.json"}, lambda *a: None, "deadbeef", "h1", in_force)
out(st["slices"])
`, []);
    assert.equal(judged["s-1"].closed, true);
    assert.equal(judged["s-4"].closed, false, "T3->T4 elevated slice without arch_routed must not be closed");
    assert.equal(judged["s-8"].closed, false, "non-active tracked T2 slice must not be closed by s-1 approval");
    assert.equal("s-9" in judged, false, "untouched planned T2 slice must not be added to st.slices");
  });
});
