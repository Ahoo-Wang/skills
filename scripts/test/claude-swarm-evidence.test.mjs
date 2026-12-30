import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import { loadCb } from "./lib/claude-swarm-cb.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const COLLAB = path.join(ROOT, "plugins/ahoo-claude-swarm/skills/claude-collab");
const CB = path.join(COLLAB, "scripts/circuit-breaker.py");
const EVIDENCE = path.join(COLLAB, "scripts/change-evidence.py");
const SLICE_CHECK = path.join(COLLAB, "scripts/slice-check.py");
const FINDINGS_SCHEMA = path.join(COLLAB, "schemas/findings.json");
// The Python that a Mac comes with (3.9) is older than what is usually first in PATH.
const STOCK_PYTHON = fs.existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
const PY_FLAGS = ["-B", "-I", "-S"];
const BRANCH = "feat/sample";

const TMP = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "claude-swarm-evidence-")));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

const ENV = { ...process.env, AHOO_SWARM_STATE_DIR: path.join(TMP, "global-state") };
delete ENV.AHOO_SWARM_NO_TELEMETRY;

const git = (cwd, ...args) =>
  execFileSync("git", ["-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", ...args], {
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
  }).trim();
const write = (file, data) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, data);
};
const readLines = (file) =>
  fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : [];

/** Runs Python with the modules of circuit-breaker.py as `cb` and change-evidence.py as `ev`, and returns what `out(...)` printed. */
function py(body, args = [], { env = {}, python = "python3" } = {}) {
  const code = [
    ...loadCb(path.dirname(CB)),
    "ev = cb.paths._change_evidence()",
    body,
  ].join("\n");
  const r = spawnSync(python, [...PY_FLAGS, "-c", code, ...args], { cwd: TMP, env: { ...ENV, ...env }, encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  return JSON.parse(r.stdout);
}

let repoCount = 0;

/** A repository with one production file on main, and a branch on top of it. */
class Repo {
  constructor() {
    this.work = path.join(TMP, `repo-${++repoCount}`);
    this.git = path.join(this.work, ".git");
    fs.mkdirSync(this.work);
    git(this.work, "init", "-q", "-b", "main");
    this.commit({ "src/app.py": "x = 0\n" });
    git(this.work, "checkout", "-qb", BRANCH);
  }

  edit(files) {
    for (const [name, data] of Object.entries(files)) write(path.join(this.work, name), data);
  }

  commit(files) {
    this.edit(files);
    git(this.work, "add", "-A");
    git(this.work, "commit", "-qm", "change");
  }

  slice(tier, more = {}) {
    const row = { slice_id: "s-1", tier, branch: BRANCH, allowed_paths: ["**"], ...more };
    write(path.join(this.git, "collab/slices/s-1.json"), JSON.stringify(row));
  }

  cb(...args) {
    return spawnSync("python3", [...PY_FLAGS, CB, ...args], { cwd: this.work, env: ENV, encoding: "utf8" });
  }
}

const prod = (lines) => ({ grade: "prod", lines });
const sensitive = (kind, lines = 1) => ({ grade: `sensitive:${kind}`, lines });
/** `n` production files below src/, with `lines` changed lines each. */
const many = (n, lines = 1) => Object.fromEntries(Array.from({ length: n }, (_, i) => [`src/m${i}.py`, prod(lines)]));

/** [lowest tier, evidence for a design] of each of these changes. */
const judge = (changes, root = TMP, python = "python3") =>
  py("root, changes = json.loads(sys.argv[1])\nout([[ev.tier_floor(c, root)[0], ev.architect_evidence(c, root)] for c in changes])", [
    JSON.stringify([root, changes]),
  ], { python });

describe("what a change says about itself", () => {
  test("W3-R9-07: modules with a manifest and top-level directories tell how far a change is spread", () => {
    const root = path.join(TMP, "modules");
    for (const name of ["a", "b", "c"]) write(path.join(root, `pkgs/${name}/package.json`), "{}");
    write(path.join(root, "pkgs/a/nested/go.mod"), "module x\n");
    write(path.join(root, "Makefile"), "all:\n");
    const change = (...names) => Object.fromEntries(names.map((name) => [name, prod(5)]));
    const cases = [
      [change("pkgs/a/src/x.py", "pkgs/a/src/y.py"), 2, []],
      [change("pkgs/a/src/x.py", "pkgs/b/src/y.py"), 3, []],
      [change("pkgs/a/src/x.py", "pkgs/a/nested/y.py"), 3, []],
      [change("pkgs/a/src/x.py", "pkgs/b/src/y.py", "pkgs/c/z.py"), 3, ["module_spread:3"]],
      // The root is no module beside the others, and neither is a directory without a manifest.
      [change("pkgs/a/src/x.py", "pkgs/plain/y.py", "root.py"), 2, []],
      [change("one/x.py", "two/y.py"), 2, []],
      [change("one/x.py", "two/y.py", "three/z.py"), 3, []],
      [change("one/x.py", "two/y.py", "three/z.py", "four/w.py"), 3, ["module_spread:4"]],
      // Sensitive configuration counts by what it is, and not by where it lies.
      [{ ...change("one/x.py", "two/y.py"), "three/package.json": sensitive("build"), "four/pom.xml": sensitive("build") }, 2, []],
    ];
    for (const python of new Set(["python3", STOCK_PYTHON])) {
      const found = judge(cases.map(([files]) => files), root, python);
      for (const [i, [files, floor, evidence]] of cases.entries()) {
        assert.deepEqual(found[i], [floor, evidence], `${python}: ${Object.keys(files)}`);
      }
    }
    const names = ["pkgs/a/src/deep/x.py", "pkgs/a/nested/y.py", "pkgs/plain/y.py", "root.py"];
    const modules = py("root, names = json.loads(sys.argv[1])\nout([[ev.module_of(n, r) for n in names] for r in (root, '')])", [JSON.stringify([root, names])]);
    assert.deepEqual(modules, [["pkgs/a", "pkgs/a/nested", ".", "."], [".", ".", ".", "."]]);
  });

  test("W3-R10-02: the lowest tier of a change, at every threshold", () => {
    const cases = [
      ["nothing", {}, 1],
      ["10 lines", { "src/a.py": prod(10) }, 1],
      ["11 lines", { "src/a.py": prod(11) }, 2],
      ["a binary file", { "src/a.bin": prod(null) }, 2],
      ["a hook", { "hooks/run.sh": prod(1) }, 2],
      ["a script", { "tools/Scripts/run.sh": prod(1) }, 2],
      ["a file that is only called so", { "src/scripts.py": prod(1) }, 1],
      ["2 files", many(2), 2],
      ["7 files", many(7), 2],
      ["8 files", many(8), 3],
      ["400 lines", { "src/a.py": prod(200), "src/b.py": prod(200) }, 2],
      ["401 lines", { "src/a.py": prod(200), "src/b.py": prod(201) }, 3],
      ["401 lines of one file", { "src/a.py": prod(401) }, 3],
      ["build", { "package.json": sensitive("build") }, 2],
      ...["ci", "infra", "control", "security"].map((kind) => [kind, { "x.json": sensitive(kind) }, 3]),
    ];
    const found = judge(cases.map(([, files]) => files));
    for (const [i, [what, , floor]] of cases.entries()) assert.equal(found[i][0], floor, what);
    const [limits] = py("out([[ev.TINY_LINES, ev.FLOOR_FILES, ev.FLOOR_LINES, ev.RELOCK_FILES, ev.RELOCK_LINES]])");
    assert.deepEqual(limits, [10, 8, 400, 3, 200]);
  });

  test("a design is asked for by what the paths are about, unless the whole change is tiny", () => {
    const tokens = py("out([ev.path_tokens(p) for p in ['AuthService.ts', 'OAuth2Client.kt', 'StateMachine.py', 'src/http-lock_file.go']])");
    assert.deepEqual(tokens, [["auth", "service", "ts"], ["oauth2", "client", "kt"], ["state", "machine", "py"], ["src", "http", "lock", "file", "go"]]);

    const surface = (file) => judge([{ [file]: prod(1), "src/plain.py": prod(1) }])[0][1];
    const cases = {
      "src/AuthService.ts": "auth", "src/OAuth2Client.kt": "oauth2", "src/OIDCProvider.kt": "oidc", "src/StateMachine.py": "statemachine",
      "src/state/machine.py": "statemachine", "db/migrations/001.sql": "migrations", "proto/api.proto": "proto", "src/event.avsc": "avsc",
    };
    for (const [file, token] of Object.entries(cases)) assert.deepEqual(surface(file), [`surface:${token}:${file}`], file);
    for (const file of ["src/author.py", "src/block.py", "src/clock.ts", "src/state.py", "src/unlockable.kt"]) assert.deepEqual(surface(file), [], file);

    const found = judge([
      { "k8s/a.yaml": sensitive("infra"), "x/hooks.json": sensitive("control"), "src/a.py": prod(1) },
      { ".github/workflows/ci.yml": sensitive("ci"), "package.json": sensitive("build") },
      { "src/auth.py": prod(10) },
      { "src/auth.py": prod(11) },
      { "k8s/a.yaml": sensitive("infra", 10) },
    ]);
    assert.deepEqual(found.map(([, evidence]) => evidence), [
      ["sensitive_config:infra:k8s/a.yaml", "sensitive_config:control:x/hooks.json"], [], [], ["surface:auth:src/auth.py"], [],
    ]);
  });

  test("a contract asks for a design by its flag and by where its patterns lead", () => {
    const cases = [
      [{ allowed_paths: ["**"] }, []],
      [{ allowed_paths: ["*.py", "src/**", "", "./", 5] }, []],
      [{ allowed_paths: "src/auth" }, []],
      [{ requires_architect: true }, ["explicit"]],
      [{ requires_architect: "yes" }, []],
      [{ allowed_paths: ["src/auth/**", "src/auth/*.py"] }, ["surface:auth:src/auth"]],
      [{ allowed_paths: ["**/auth/**"] }, []],
      [{ allowed_paths: ["docs/auth/**", "doc/security.md", "tests/auth/**", "e2e/lock/*"] }, []],
      [{ allowed_paths: ["k8s/**", "deploy/helm"] }, ["sensitive_config:infra:k8s", "sensitive_config:infra:deploy/helm"]],
      [{ allowed_paths: ["plugin/hooks.json", "config/cors.yml"] }, ["sensitive_config:control:plugin/hooks.json", "sensitive_config:security:config/cors.yml"]],
      [{ allowed_paths: [".github/workflows/**", "package.json"] }, []],
      [{ allowed_paths: ["api/*.proto"] }, ["surface:proto:api"]],
      // F3: a file that is no production code is no surface, whatever it is called. A directory or a pattern may hold some.
      ...["package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Cargo.lock", "web/poetry.lock", "flake.lock", "SECURITY.md", "src/auth/README.md", "src/i18n/auth.json"]
        .map((file) => [{ allowed_paths: [file] }, []]),
      [{ allowed_paths: ["src/auth", "src/lock/", "src/auth.py", "api/user.proto"] }, ["surface:auth:src/auth", "surface:lock:src/lock", "surface:auth:src/auth.py", "surface:proto:api/user.proto"]],
      [{ allowed_paths: ["src/auth/*.json"] }, ["surface:auth:src/auth"]],
    ];
    const body = [
      "rows = json.loads(sys.argv[1])",
      "ways = [(cb.paths.sensitive_kind,), (), (cb.paths.sensitive_kind, lambda path: cb.paths.classify_path(path)[0])]",
      "out([[ev.declared_evidence(c, *way) for way in ways] for c in rows])",
    ].join("\n");
    const found = py(body, [JSON.stringify(cases.map(([contract]) => contract))]);
    for (const [i, [contract, reasons]] of cases.entries()) {
      assert.deepEqual(found[i], [reasons, reasons, reasons], JSON.stringify(contract));
    }
  });

  test("F3: a T3 slice that names a lockfile or a document begins with the implement run", () => {
    const stage = (allowed_paths) => {
      const repo = new Repo();
      repo.slice("T3-cross-file", { allowed_paths });
      return py("out(cb.hook_api.inspect_scope(sys.argv[1], cwd=sys.argv[2])['slice']['stage'])", [repo.git, repo.work]);
    };
    assert.equal(stage(["src/**", "package-lock.json", "yarn.lock", "SECURITY.md", "src/i18n/auth.json"]), "tier_routing");
    assert.equal(stage(["src/**", "src/auth"]), "architect_routing");
  });

  test("a change outgrows an implement run by files, by lines, or by one sensitive file", () => {
    const implemented = { head: "", files: { "src/m0.py": 50, "logo.bin": null } };
    const cases = [
      [many(1, 50), implemented, ""],
      [many(3, 1), implemented, ""],
      [many(4, 1), implemented, "3 new production files"],
      [many(1, 250), implemented, ""],
      [many(1, 251), implemented, "201 more changed lines"],
      [{ "src/m0.py": prod(10), "src/new.py": prod(200) }, implemented, ""],
      // F6: nobody could count these then, so nobody knows that they are more now.
      [{ "logo.bin": prod(201) }, implemented, ""],
      [{ "logo.bin": prod(9_000), "src/m0.py": prod(251) }, implemented, "201 more changed lines"],
      [{ "src/new.bin": prod(null) }, implemented, ""],
      [{ "package.json": sensitive("build") }, implemented, "new sensitive_config file package.json"],
      [many(9, 100), null, ""],
      [many(9, 100), { files: [] }, ""],
      [many(9, 100), { ...implemented, more: 3 }, ""],
    ];
    const found = py("out([ev.relock_reason(f, i) for f, i in json.loads(sys.argv[1])])", [JSON.stringify(cases.map(([f, i]) => [f, i]))]);
    assert.deepEqual(found, cases.map(([, , reason]) => reason));
  });

  test("F6: a large new file does not outgrow the implement run that wrote it by being committed", () => {
    const repo = new Repo();
    repo.edit({ "src/large.py": "x = 1\n".repeat(200_000) }); // more than what is counted of a file that is not tracked
    const change = "cb.slices._changed_production_files(sys.argv[1], sys.argv[2], 'main')[1]";
    const before = py(`out({rel: info["lines"] for rel, info in ${change}.items()})`, [repo.work, repo.git]);
    assert.deepEqual(before, { "src/large.py": null });
    repo.commit({});
    const [lines, reason] = py(
      `files = ${change}\nout([files["src/large.py"]["lines"], ev.relock_reason(files, {"head": "", "files": json.loads(sys.argv[3])})])`,
      [repo.work, repo.git, JSON.stringify(before)],
    );
    assert.deepEqual([lines, reason], [200_000, ""]);
  });

  test("the lines of a change are those of its commits and of the worktree together", () => {
    const repo = new Repo();
    repo.commit({ "src/app.py": "x = 1\n", "src/gone.py": "1\n", "docs/a.md": "a\n", "tests/test_a.py": "1\n" });
    fs.writeFileSync(path.join(repo.work, "src/blob.dat"), Buffer.from([0, 1, 2]));
    repo.edit({
      "src/app.py": "x = 2\n", "src/new.py": "1\n2\n3", ".github/workflows/ci.yml": "on: push\n", "src/large.py": "x\n".repeat(600_000),
    });
    fs.rmSync(path.join(repo.work, "src/gone.py"));
    const change = (base, tests) =>
      py("out(cb.slices._changed_production_files(sys.argv[1], sys.argv[2], sys.argv[3], '', json.loads(sys.argv[4])))", [repo.work, repo.git, base, JSON.stringify(tests)]);
    assert.deepEqual(change("main", null), [
      repo.work,
      {
        // What was committed and written anew counts once, and what was committed and taken back has no lines left.
        ".github/workflows/ci.yml": sensitive("ci", 1), "src/app.py": prod(2), "src/blob.dat": prod(null),
        "src/gone.py": prod(0), "src/large.py": prod(null), "src/new.py": prod(3),
      },
    ]);
    assert.deepEqual(Object.keys(change("main", ["src"])[1]), [".github/workflows/ci.yml"], "test_paths hide no workflow");
    assert.deepEqual(change("no-such-branch", null), [repo.work, null]);
  });

  test("the module is executable like its siblings, and has no command of its own", () => {
    assert.equal(fs.statSync(EVIDENCE).mode & 0o777, 0o755);
    assert.ok(fs.readFileSync(EVIDENCE, "utf8").startsWith("#!/usr/bin/env python3\n"));
    const r = spawnSync(STOCK_PYTHON, [...PY_FLAGS, EVIDENCE], { encoding: "utf8" });
    assert.deepEqual([r.status, r.stdout], [64, ""]);
    assert.deepEqual(fs.readdirSync(path.dirname(EVIDENCE)).filter((name) => name === "__pycache__"), []);
  });
});

describe("for hooks: the guard of a T1 slice, and what was denied", () => {
  /** What floor_guard() says of an edit, and how often it has asked git. */
  const guard = (repo, target) =>
    py(
      [
        "gitdir, work, target = sys.argv[1:]",
        "ctx = cb.gitctx.resolve_git_context(work)",
        "info = cb.hook_api.inspect_scope(gitdir, cwd=work)",
        "calls, real = [], cb.gitctx._git",
        "def counted(*args, **more):",
        "    calls.append(args)",
        "    return real(*args, **more)",
        "patch('_git', counted)",
        "out([cb.hook_api.floor_guard(gitdir, ctx, info, target), len(calls)])",
      ].join("\n"),
      [repo.git, repo.work, path.join(repo.work, target)],
    );

  test("floor_guard stops the edit with which a T1 slice becomes a larger one", () => {
    const repo = new Repo();
    repo.slice("T1-trivial");
    repo.commit({ "src/app.py": "x = 1\n" });
    for (const free of ["src/app.py", "tests/test_app.py", "docs/a.md", "../elsewhere.py"]) assert.equal(guard(repo, free)[0], null, free);

    const [found, calls] = guard(repo, "src/other.py");
    assert.ok(calls <= 4, `git ran ${calls} times`);
    const { message, reason, ...rest } = found;
    assert.deepEqual(rest, {
      scope_key: `branch:${BRANCH}`, breaker_file: rest.breaker_file, round: 0, rule: "tier_routing", required_action: "implement",
      slice_id: "s-1", tier: "T1-trivial", effective_tier: "T2-localized",
    });
    assert.match(reason, /src\/other\.py .*T2-localized by 2 production files/);
    assert.match(message, /^CIRCUIT_BREAKER_GUARD scope=branch:feat\/sample rule=tier_routing required_action=implement slice=s-1 tier=T1-trivial effective_tier=T2-localized\n/);
    assert.match(message, /claude-run\.sh implement /);

    const [workflow] = guard(repo, ".github/workflows/ci.yml");
    assert.deepEqual([workflow.rule, workflow.required_action, workflow.effective_tier], ["tier_routing", "implement", "T3-cross-file"]);
    const [infra] = guard(repo, "k8s/app.yaml");
    assert.deepEqual([infra.rule, infra.required_action, infra.effective_tier], ["architect_routing", "architect", "T3-cross-file"]);
    assert.match(infra.reason, /sensitive_config:infra:k8s\/app\.yaml/);

    // What was written meanwhile counts, committed or not.
    repo.edit({ "src/app.py": "y = 1\n".repeat(20) });
    assert.equal(guard(repo, "src/app.py")[0].effective_tier, "T2-localized");
  });

  test("F5: floor_guard measures a change from the nearest base branch of origin, whatever was merged since", () => {
    const repo = new Repo();
    const tracked = (name, commit = "HEAD") => git(repo.work, "update-ref", `refs/remotes/origin/${name}`, commit);
    tracked("main", "main");
    git(repo.work, "checkout", "-qb", "release/1.0", "main");
    repo.commit(Object.fromEntries(Array.from({ length: 10 }, (_, i) => [`src/r${i}.py`, "1\n"])));
    tracked("release/1.0");
    git(repo.work, "checkout", "-q", "-B", BRANCH);
    repo.slice("T1-trivial");
    for (const step of ["without a commit", "with one commit", "behind a release that has moved on"]) {
      if (step === "with one commit") repo.commit({ "src/app.py": "x = 1\n" });
      if (step.startsWith("behind")) {
        tracked("release/1.0", git(repo.work, "commit-tree", "-p", "refs/remotes/origin/release/1.0", "-m", "next", "HEAD~1^{tree}"));
      }
      const [found, calls] = guard(repo, "src/app.py");
      assert.equal(found, null, `${step}: ${JSON.stringify(found)}`);
      assert.ok(calls <= 4, `${step}: git ran ${calls} times`);
    }
    // A second file makes it T2, and not what the release has beyond main.
    assert.equal(guard(repo, "src/other.py")[0].effective_tier, "T2-localized");

    // With a trunk that was merged since, the newest base that has all the others counts.
    const merged = new Repo();
    const at = (name, commit) => git(merged.work, "update-ref", `refs/remotes/origin/${name}`, commit);
    at("develop", "main");
    merged.slice("T1-trivial");
    merged.commit({ "src/app.py": "x = 1\n" });
    git(merged.work, "checkout", "-q", "main");
    merged.commit(Object.fromEntries(Array.from({ length: 10 }, (_, i) => [`src/t${i}.py`, "1\n"])));
    at("main", "main");
    git(merged.work, "checkout", "-q", BRANCH);
    git(merged.work, "merge", "-q", "--no-edit", "main");
    assert.equal(guard(merged, "src/app.py")[0], null);

    // A branch that was pushed is no base, and neither is a request to merge: all ten files count.
    const pushed = new Repo();
    git(pushed.work, "update-ref", "refs/remotes/origin/main", "main");
    pushed.commit(Object.fromEntries(Array.from({ length: 10 }, (_, i) => [`src/p${i}.py`, "1\n"])));
    for (const name of ["feat/other", "pr/12", BRANCH]) git(pushed.work, "update-ref", `refs/remotes/origin/${name}`, "HEAD");
    pushed.slice("T1-trivial");
    assert.equal(guard(pushed, "src/app.py")[0].effective_tier, "T3-cross-file");
  });

  test("floor_guard leaves alone what is guarded, routed or of a higher tier already", () => {
    const waived = new Repo();
    waived.slice("T1-trivial");
    waived.commit({ "src/app.py": "x = 1\n", "src/b.py": "1\n" });
    assert.notEqual(guard(waived, "src/c.py")[0], null);
    const r = waived.cb("override", "--scope", `branch:${BRANCH}`, "--slice", "s-1", "--reason", "two one-line files");
    assert.equal(r.status, 0, r.stderr);
    assert.equal(guard(waived, "src/c.py")[0], null);

    const higher = new Repo();
    higher.slice("T2-localized");
    higher.commit({ "src/app.py": "x = 1\n" });
    assert.equal(guard(higher, "src/b.py")[0], null, "inspect_scope has a guard for that one");
    assert.equal(guard(new Repo(), "src/b.py")[0], null, "there is no slice");
  });

  test("record_hook_denial puts the name of the tool on record, where a swarm works", () => {
    const deny = (repo, tool, env) =>
      py("cb.hook_api.record_hook_denial(sys.argv[1], 'branch:feat/sample', 'tier_routing', 'implement', sys.argv[2])\nout(True)", [repo.git, tool], { env });
    const rows = (repo) => readLines(path.join(repo.git, "collab/telemetry/breaker_events.jsonl"));

    const none = new Repo();
    deny(none, "edit_file");
    assert.equal(fs.existsSync(path.join(none.git, "collab")), false);
    fs.mkdirSync(path.join(none.git, "collab/runs/r-1"), { recursive: true });
    deny(none, "edit_file");
    assert.deepEqual(fs.readdirSync(path.join(none.git, "collab")), ["runs"], "the output of a run is no swarm");

    const repo = new Repo();
    repo.slice("T3-cross-file");
    deny(repo, "edit_file", { AHOO_SWARM_NO_TELEMETRY: "1" });
    assert.deepEqual(rows(repo), []);
    deny(repo, "edit_file");
    const [{ ts, plugin_version, repo: name, ...row }] = rows(repo);
    assert.match(ts, /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$/);
    assert.deepEqual([typeof plugin_version, name], ["string", path.basename(repo.work)]);
    assert.deepEqual(row, {
      scope_key: `branch:${BRANCH}`, event: "deny", rule: "tier_routing", required_action: "implement", round: 0, seq: 0,
      actor: "hook", reason: "edit_file",
    });

    // Nothing that goes wrong reaches the hook.
    const broken = new Repo();
    broken.slice("T3-cross-file");
    write(path.join(broken.git, "collab/telemetry"), "");
    deny(broken, "edit_file");
    assert.equal(py("out([cb.hook_api.record_hook_denial(g, None, None, None, None) for g in ('', None, '/no/such/dir')])").length, 3);
  });
});

describe("the bytecode of what `test` runs", () => {
  /** A repository whose gates are these commands, and a directory for temporary files. */
  function gated(gates) {
    const repo = new Repo();
    repo.commit({ "src/app.py": "x = 1\n" });
    repo.slice("T2-localized", { acceptance_gates: Object.entries(gates).map(([id, argv]) => ({ id, argv })) });
    const tmp = path.join(TMP, `tmp-${repoCount}`);
    fs.mkdirSync(tmp);
    const cb = (...args) => spawnSync("python3", [...PY_FLAGS, CB, ...args], { cwd: repo.work, env: { ...ENV, TMPDIR: tmp }, encoding: "utf8" });
    return { repo, tmp, cb };
  }
  const provesClean = ({ repo, tmp, cb }) => {
    assert.deepEqual(fs.readdirSync(path.join(repo.work, "src")), ["app.py"]);
    assert.deepEqual(fs.readdirSync(tmp), []);
    const evidence = cb("evidence", "--base", "main", "--slice-file", path.join(repo.git, "collab/slices/s-1.json"));
    assert.deepEqual([evidence.status, evidence.stdout], [0, `GATE_EVIDENCE_OK tree=${git(repo.work, "rev-parse", "HEAD^{tree}")}\n`], evidence.stderr);
  };

  test("a gate and a command are told to leave it in a directory that is gone afterwards", () => {
    const print = "import app, json, os, sys; print(json.dumps([sys.dont_write_bytecode, sys.pycache_prefix, os.path.isdir(sys.pycache_prefix)]))";
    const argv = ["python3", "-c", `import sys; sys.path.insert(0, 'src'); ${print}`];
    const place = gated({ unit: argv });
    for (const args of [["--gate", "unit"], ["--", ...argv]]) {
      const r = place.cb("test", ...args);
      assert.equal(r.status, 0, r.stderr);
      const [isOff, prefix, isThere] = JSON.parse(r.stdout);
      assert.deepEqual([isOff, path.dirname(prefix), isThere], [true, place.tmp, true], args[0]);
      assert.match(path.basename(prefix), /^ahoo-pycache-/);
      provesClean(place);
    }
    // Also when a gate is ended, or cannot be run at all.
    const ended = gated({ hang: ["sleep", "60"], missing: ["no-such-command-anywhere"] });
    for (const [id, code, ...more] of [["hang", 124, "--timeout", "0.5"], ["missing", 127]]) {
      assert.equal(ended.cb("test", "--gate", id, ...more).status, code, id);
      assert.deepEqual(fs.readdirSync(ended.tmp), [], id);
    }
  });

  test("py_compile leaves nothing in the worktree, and its gate is evidence", () => {
    const argv = ["python3", "-m", "py_compile", "src/app.py"];
    const place = gated({ compile: argv });
    for (const args of [["--gate", "compile"], ["--", ...argv]]) {
      const r = place.cb("test", ...args);
      assert.equal(r.status, 0, r.stderr);
      provesClean(place);
    }
  });
});

describe("which slices overlap", () => {
  test("a glob meets a directory that it can match something in, and no file beside it", () => {
    const root = path.join(TMP, "overlap");
    write(path.join(root, "Makefile"), "");
    write(path.join(root, "src/v1.2/a.py"), "");
    const yes = [
      ["src/**/*.py", "src/sub/"], ["src/**/*.py", "src/sub"], ["**/*.py", "src/"], ["**/*.py", "src"], ["src/**/*.py", "src/v1.2/"],
      ["src/*/x.py", "src/api"], ["src/a**.py", "src/api/v1"], ["**", "src/foo.txt"], ["src/**/*.py", "src/app.py"], ["src/api/*.py", "src/api"],
      ["src/[ab]*/x.py", "src/api"], [".github/**/*.yml", ".github"], ["docs/", "docs/a.md"], ["src/**", "src/**/*.py"],
    ];
    const no = [
      ["src/**/*.py", "src/foo.txt"], ["**/*.py", "README.md"], ["**/*.py", "Makefile"], ["src/*.py", "src/api"], ["src/**/*.py", "lib/"],
      ["src/*/x.py", "src/api/v1/"], ["src/b*/x.py", "src/api"], ["src/apis", "src/api"], ["docs/**", "src/**"],
    ];
    const pattern = "def compiled(raw):\n    return cb.paths._slice_check().CompiledPattern(raw, is_forbidden=False)";
    const body = `${pattern}\nout([[ev.patterns_meet(compiled(a), compiled(b), sys.argv[1]) for a, b in (p, p[::-1])] for p in json.loads(sys.argv[2])])`;
    for (const python of new Set(["python3", STOCK_PYTHON])) {
      const met = py(body, [root, JSON.stringify([...yes, ...no])], { python });
      for (const [i, pair] of [...yes, ...no].entries()) assert.deepEqual(met[i], Array(2).fill(i < yes.length), pair.join(" and "));
    }
  });

  test("slice-init warns of it, in either order", () => {
    for (const [mine, theirs, overlap] of [
      ["src/**/*.py", "src/sub/", true], ["src/sub/", "src/**/*.py", true], ["**/*.py", "src/", true], ["src/**/*.py", "src/foo.txt", false],
    ]) {
      const repo = new Repo();
      repo.slice("T1-trivial", { allowed_paths: [theirs] });
      const r = repo.cb("slice-init", "--id", "s-2", "--tier", "T1-trivial", "--branch", "feat/next", "--allowed", mine);
      assert.equal(r.status, 0, r.stderr);
      const warning = `WARNING: slice s-2 overlaps slice s-1 of branch ${BRANCH}: ${mine} and ${theirs}\n`;
      assert.equal(r.stderr, overlap ? warning : "", `${mine} and ${theirs}`);
    }
  });
});

describe("slice-check.py fingerprint", () => {
  const run = (...args) => spawnSync(STOCK_PYTHON, [...PY_FLAGS, SLICE_CHECK, "fingerprint", ...args], { cwd: TMP, encoding: "utf8" });
  const of = (dir) => {
    const r = run(dir);
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /^[0-9a-f]{64}\n$/);
    return r.stdout.trim();
  };

  test("it stays the same for as long as nothing changes, and tells every change from the others", () => {
    const repo = new Repo();
    const file = (name) => path.join(repo.work, name);
    const clean = of(repo.work);
    assert.equal(of(repo.work), clean);
    assert.equal(of(path.join(repo.work, "src")), clean, "from a subdirectory as well");

    const seen = [clean];
    const isNew = (what) => {
      const now = of(repo.work);
      assert.ok(!seen.includes(now), what);
      assert.equal(of(repo.work), now, what);
      seen.push(now);
    };
    repo.edit({ "src/app.py": "x = 1\n" });
    isNew("a tracked file was changed");
    git(repo.work, "add", "-A");
    isNew("it was staged");
    repo.edit({ "src/app.py": "x = 2\n" });
    isNew("and changed once more");
    repo.edit({ "notes.txt": "one\n" });
    isNew("a file that is not tracked");
    const { atime, mtime } = fs.statSync(file("notes.txt"));
    repo.edit({ "notes.txt": "two\n" });
    fs.utimesSync(file("notes.txt"), atime, mtime);
    isNew("the same size and time, but another content");
    fs.renameSync(file("notes.txt"), file("other.txt"));
    isNew("another name");
    fs.symlinkSync("src/app.py", file("link"));
    isNew("a link");
    git(repo.work, "add", "-A");
    git(repo.work, "commit", "-qm", "all of it");
    isNew("a commit");
    git(repo.work, "mv", "other.txt", "? renamed.txt");
    isNew("a rename whose names look like something else");
  });

  test("a very large file that is not tracked is told by its size and time", () => {
    const repo = new Repo();
    const large = path.join(repo.work, "large.bin");
    write(large, "");
    fs.truncateSync(large, 64 * 1024 * 1024 + 1);
    const first = of(repo.work);
    assert.equal(of(repo.work), first);
    fs.utimesSync(large, new Date(0), new Date(0));
    assert.notEqual(of(repo.work), first);
  });

  test("it works before the first commit, and says when it cannot", () => {
    const unborn = path.join(TMP, "unborn");
    git(TMP, "init", "-q", "-b", "main", unborn);
    const empty = of(unborn);
    write(path.join(unborn, "a.py"), "1\n");
    const untracked = of(unborn);
    git(unborn, "add", "-A");
    const staged = of(unborn);
    write(path.join(unborn, "a.py"), "2\n");
    assert.equal(new Set([empty, untracked, staged, of(unborn)]).size, 4);

    const plain = fs.mkdtempSync(path.join(TMP, "plain-"));
    const failed = run(plain);
    assert.deepEqual([failed.status, failed.stdout], [1, ""]);
    assert.match(failed.stderr, /^ERROR: failed to fingerprint the worktree: /);
    for (const args of [[], [unborn, "more"]]) assert.equal(run(...args).status, 64);
  });
});

describe("push-token issue --base-sha", () => {
  const digest = (data) => createHash("sha256").update(data).digest("hex");

  /** A T1 branch whose HEAD a fresh reviewer has approved, and the arguments that ask for its token. */
  function approvedRepo() {
    const repo = new Repo();
    repo.slice("T1-trivial");
    repo.commit({ "src/app.py": "x = 1\n" });
    const out = path.join(TMP, "runs", path.basename(repo.work));
    const [ticket, receipt, raw] = ["ticket", "receipt", "raw"].map((name) => path.join(out, `${name}.json`));
    fs.mkdirSync(out, { recursive: true });
    const model = ["--model", "claude-opus-5-6", "--effort", "xhigh"];
    const asked = repo.cb("preflight", "--role", "review", "--session-id", "sid-1", ...model, "--ticket", ticket, "--receipt", receipt);
    assert.equal(asked.status, 0, asked.stderr);
    const bound = JSON.parse(repo.cb("binding", "--base", "main").stdout);
    write(raw, JSON.stringify({ structured_output: { verdict: "approved", findings: [], reviewed_files: ["src/app.py"] } }));
    write(
      receipt,
      JSON.stringify({
        receipt_version: 2, role: "review", status: "ok", verdict: "approved", session_id: "sid-1", ...bound,
        model: "claude-opus-5-6", effort: "xhigh", actual_models: ["claude-opus-5-6"], independence: "fresh", session_origin_role: "review",
        cli_exit_code: 0, schema_sha256: digest(fs.readFileSync(FINDINGS_SCHEMA)), session_cost_usd: 1, open_blocking: 0,
        not_checked_material: 0, reviewed_files_count: 1, minor_undisposed: 0, open_suspected: 0,
      }),
    );
    const recorded = repo.cb("record", "--ticket", ticket, "--subject", "tree-1", "--receipt", receipt, "--raw", raw);
    assert.equal(recorded.status, 0, recorded.stderr);
    const issue = ["push-token", "issue", "--sha", bound.head_sha, "--tree", bound.tree, "--branch", BRANCH, "--base", "main", "--receipt", receipt];
    return { repo, issue, base: git(repo.work, "rev-parse", "main") };
  }

  test("the token says which commit the base was at, when the gate has told it", () => {
    const { repo, issue, base } = approvedRepo();
    const plain = repo.cb(...issue);
    assert.equal(plain.status, 0, plain.stdout + plain.stderr);
    assert.equal("base_sha" in JSON.parse(plain.stdout), false);
    const empty = repo.cb(...issue, "--base-sha", "");
    assert.equal(empty.status, 0, empty.stderr);
    assert.equal("base_sha" in JSON.parse(empty.stdout), false);

    const told = repo.cb(...issue, "--base-sha", base);
    assert.equal(told.status, 0, told.stderr);
    const token = JSON.parse(told.stdout);
    assert.deepEqual([token.base, token.base_sha], ["main", base]);
    const stored = JSON.parse(fs.readFileSync(path.join(repo.git, "collab/push-tokens", `${token.sha}.json`), "utf8"));
    assert.deepEqual(stored, token);
    assert.equal(repo.cb("push-token", "verify", "--sha", token.sha).status, 0, "what checks a token takes it as before");

    for (const wrong of ["main", base.slice(0, 12), `${base} `]) {
      const refused = repo.cb(...issue, "--base-sha", wrong);
      assert.equal(refused.status, 64, wrong);
      assert.match(refused.stderr, /--base-sha must be a full object id/);
    }
  });
});
