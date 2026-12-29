import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import {
  ROOT, PLUGIN, HOOKS_JSON, HOOK_SH, HOOK_PY, SCRIPTS, CB, STOCK_PYTHON, PY_FLAGS, TMP, mkdir, ENV, git, readJson,
  write, hook, payload, toolCall, edit, run, ran, assertAllowed, assertDecision, assertDenied, assertPushGate,
  nextCount, Repo, slicedRepo, isolatedTree, somewhere, Session,
} from "./lib/claude-swarm-hooks-helpers.mjs";

describe("hooks: T2-T4 routing", () => {
  test("17: only the production code of an unrouted slice is refused", () => {
    const repo = slicedRepo();
    const refused = edit(repo.work, repo.app);
    assertDenied(refused, /^CIRCUIT_BREAKER_GUARD scope=branch:feat\/sample rule=tier_routing required_action=implement slice=s-1 tier=T3-cross-file/);
    assert.match(refused.reason, /claude-run\.sh implement/);
    assertDenied(edit(repo.work, path.join(repo.work, "src/new.py")));
    assertDenied(edit(repo.work, path.join(repo.work, "build.gradle.kts")), /tier_routing/, "a build manifest is changed as code is");
    for (const file of ["tests/test_app.py", "docs/guide.md"]) assertAllowed(edit(repo.work, path.join(repo.work, file)), file);
    assertDenied(edit(repo.work, path.join(repo.collab, "slices/s-1.json")), /^PROTECTED_STATE /, "slices/s-1.json");
    assertAllowed(edit(repo.work, path.join(repo.collab, "runs/r-1/prompt.md")), "runs/r-1/prompt.md");
  });

  test("18: a slice that was implemented or waived, or is of a lower tier, is free", () => {
    const allowed = (repo) => assertAllowed(edit(repo.work, repo.app));
    const implemented = slicedRepo();
    assertDenied(edit(implemented.work, implemented.app));
    allowed(implemented.implement());
    const waived = slicedRepo();
    assertDenied(edit(waived.work, waived.app));
    allowed(waived.override());
    const unrouted = new Repo().slice("s-1", "T2-localized", { routed: false });
    assertDenied(edit(unrouted.work, unrouted.app), /^CIRCUIT_BREAKER_GUARD .*rule=tier_routing .*tier=T2-localized/);
    allowed(slicedRepo("T2-localized"));
    allowed(slicedRepo("T1-trivial"));
  });

  test("19: lowering the tier after a refusal does not help", () => {
    const repo = slicedRepo();
    assertDenied(edit(repo.work, repo.app));
    const { contract_sha256: shaHook19, ...s1Hook19 } = repo.state().slices["s-1"];
    assert.match(shaHook19, /^[0-9a-f]{64}$/);
    assert.deepEqual(s1Hook19, { tier: "T3-cross-file", routed: null, closed: false, test_paths: [] });
    repo.slice("s-1", "T2-localized", { routed: false });
    assertDenied(edit(repo.work, repo.app), /tier=T3-cross-file/);
  });

  test("F-10: nor does moving the slice to another branch, or declaring the code a test", () => {
    for (const more of [{ branch: "feat/other" }, { test_paths: ["src"] }]) {
      const repo = slicedRepo();
      assertDenied(edit(repo.work, repo.app));
      repo.slice("s-1", "T3-cross-file", more);
      assertDenied(edit(repo.work, repo.app), /tier_routing/, JSON.stringify(more));
      repo.change();
      repo.commit();
      assertDenied(run(repo.work, "claude-run.sh review -p p -o o"), /tier_routing/, JSON.stringify(more));
    }
  });

  test("20: test_paths name more tests, but not everything", () => {
    const declare = (test_paths) => {
      const repo = new Repo().slice("s-1", "T3-cross-file", { test_paths });
      return [repo, path.join(repo.work, "tck/src/main/App.kt")];
    };
    for (const paths of [undefined, ["**"]]) {
      const [repo, file] = declare(paths);
      assertDenied(edit(repo.work, file), undefined, `${paths}`);
    }
    const [repo, file] = declare(["tck/src/main"]);
    assertAllowed(edit(repo.work, file));
    assertDenied(edit(repo.work, repo.app));
  });

  test("F-08: a worktree below the git directory is guarded like any other", () => {
    const repo = slicedRepo();
    const tree = path.join(repo.collab, "wt/x");
    git(repo.work, "checkout", "-q", "main");
    git(repo.work, "worktree", "add", "-q", tree, "feat/sample");
    assertDenied(edit(repo.work, path.join(tree, "src/app.py")), /tier_routing/);
    assertAllowed(edit(repo.work, path.join(tree, "tests/test_app.py")));
    assertDenied(edit(tree, path.join(repo.collab, "slices/s-1.json")), /^PROTECTED_STATE /, "slices/s-1.json");
    assertAllowed(edit(tree, path.join(repo.collab, "runs/r-1/probe.py")), "runs/r-1/probe.py");
    repo.arm();
    assertDenied(edit(repo.work, path.join(tree, "tests/test_app.py")), /scope=branch:feat\/sample/);
    const mainEdit = edit(repo.work, repo.app);
    assertDenied(mainEdit, /rule=slice_missing/, "main has no slice while a swarm works");
    assert.ok(!mainEdit.reason.includes("CIRCUIT_BREAKER_OPEN"), mainEdit.reason);
  });

  test("F-16 & F-21: approved test-only review and lower-tier slice files do not unlock production edits", () => {
    const repo = slicedRepo();
    write(path.join(repo.work, "tests/test_a.py"), "assert True\n");
    repo.commit();
    // Run an approved review of the test-only commit.
    const out = mkdir("runs", String(nextCount()));
    const [ticket, receipt, raw] = ["ticket.json", "receipt.json", "raw.json"].map((n) => path.join(out, n));
    assert.equal(repo.cb("preflight", "--role", "review", "--ticket", ticket, "--receipt", receipt).status, 0);
    write(raw, JSON.stringify({ subtype: "success", structured_output: { verdict: "approved", findings: [] } }));
    write(receipt, JSON.stringify({ role: "review", status: "ok", verdict: "approved", open_blocking: 0, session_id: "sid-f16" }));
    assert.equal(repo.cb("record", "--ticket", ticket, "--subject", "tree-test", "--receipt", receipt, "--raw", raw).status, 0);

    // Production edit is still denied, even if a legacy state file has closed=true or a lower-tier slice is added.
    assertDenied(edit(repo.work, path.join(repo.work, "src/a.py")), /tier_routing.*slice=s-1/);
    const st = repo.state();
    st.slices["s-1"].closed = true;
    write(repo.scopeFiles()[0], JSON.stringify(st));
    assertDenied(edit(repo.work, path.join(repo.work, "src/a.py")), /tier_routing.*slice=s-1/);

    repo.slice("s-9", "T1-trivial");
    assertDenied(edit(repo.work, path.join(repo.work, "src/a.py")), /tier_routing.*slice=s-1/);
  });

  const DESIGN = /^CIRCUIT_BREAKER_GUARD scope=branch:feat\/sample rule=architect_routing required_action=architect slice=s-1 tier=T4-high-risk\n/;
  const CODE = /^CIRCUIT_BREAKER_GUARD scope=branch:feat\/sample rule=tier_routing required_action=implement slice=s-1 tier=T4-high-risk\n/;

  test("a T4 slice waits for the architect, then for an implement run, and is free after that", () => {
    const repo = slicedRepo("T4-high-risk");
    const session = new Session(repo);
    const claude = (role) => run(repo.work, `claude-run.sh ${role} -p p -o o`);
    const touch = (name, file) => hook("pre-tool-use", toolCall(repo.work, name, { Path: path.join(repo.work, file) }));

    for (const name of ["edit_file", "write_file"]) {
      const refused = touch(name, "src/app.py");
      assertDenied(refused, DESIGN, name);
      assert.match(refused.reason, /claude-run\.sh architect -B feat\/sample /);
      for (const file of ["tests/test_app.py", "docs/guide.md"]) assertAllowed(touch(name, file), `${name} ${file}`);
    }
    // No production code has changed yet: that holds up no review, but an implement run all the same.
    assertDenied(claude("implement"), DESIGN);
    for (const role of ["architect", "review", "rereview"]) assertAllowed(claude(role), role);

    const lines = session.invoke(0, 1).split("\n");
    assert.match(`${lines[0]}\n`, DESIGN);
    assert.match(lines[1], /^Now: this T4 slice has no design yet\. /);
    assert.match(lines[2], /^Next: .*claude-run\.sh architect -B feat\/sample -S s-1 -C <worktree> -p <prompt\.md> -o <outdir>$/);
    assert.deepEqual(lines.slice(3), ["Only the user can waive this."]);
    assert.equal(session.invoke(1, 2), null);

    repo.change();
    repo.commit();
    for (const role of ["implement", "review", "rereview"]) {
      assertDenied(claude(role), DESIGN, role);
      for (const line of somewhere(role)) assertAllowed(run(repo.work, line), line);
    }
    assertAllowed(claude("architect"));

    assert.equal(repo.go("architect"), 0);
    const next = session.invoke(2, 3);
    assert.match(next, CODE);
    assert.match(next, /claude-run\.sh implement -B feat\/sample -S s-1 /);
    assert.equal(session.invoke(3, 4), null);
    assertDenied(touch("edit_file", "src/app.py"), CODE);
    assertDenied(claude("review"), CODE);
    assertAllowed(claude("implement"));

    repo.implement();
    assertAllowed(touch("edit_file", "src/app.py"));
    assertAllowed(claude("review"));
    assert.match(session.invoke(4, 5), /^T2-T4 ROUTING SATISFIED scope=branch:feat\/sample: /);
    assert.equal(session.invoke(5, 6), null);
  });

  test("where a swarm works, no production code is reviewed on a branch without a slice", () => {
    const MISSING = /^CIRCUIT_BREAKER_GUARD scope=branch:feat\/sample rule=slice_missing required_action=slice_init\nReason: .*src\/app\.py.*\nNext: .*circuit-breaker\.py slice-init /;
    const away = mkdir("away");
    const swarms = {
      "a slice of another branch": (repo) => repo.slice("s-9", "T2-localized", { branch: "feat/other" }),
      "a claim": (repo) => fs.mkdirSync(path.join(repo.collab, "claims/core"), { recursive: true }),
    };
    for (const [what, make] of Object.entries(swarms)) {
      const repo = new Repo();
      make(repo);
      const claude = (role) => run(repo.work, `claude-run.sh ${role} -p p -o o`);
      const reviews = ["review", "rereview"];
      for (const role of reviews) assertAllowed(claude(role), `${what}: nothing has changed yet`);
      repo.change();
      repo.commit();
      for (const role of reviews) {
        assertDenied(claude(role), MISSING, `${what}: ${role}`);
        assertDenied(run(away, `claude-run.sh ${role} -C ${repo.work} -p p -o o`), MISSING, `${what}: ${role} -C`);
        for (const line of somewhere(role)) assertAllowed(run(repo.work, line), `${what}: ${line}`);
      }
      for (const role of ["implement", "architect"]) assertAllowed(claude(role), `${what}: ${role}`);
      repo.slice("s-1", "T2-localized");
      for (const role of reviews) assertAllowed(claude(role), `${what}: ${role} with a slice`);
    }
  });

  test("an isolated review tree is held by what its author's repository says of the branch", () => {
    const repo = new Repo();
    repo.change();
    repo.commit();
    const tree = isolatedTree(repo);
    const places = [tree, path.join(tree, "src")];
    const app = path.join(tree, "src/app.py");
    const claude = (cwd, role) => run(cwd, `claude-run.sh ${role} -p p -o o`);
    const said = (work) => new Session({ work }).invoke(0, 1);
    const assertFree = (what, hasSwarm = false) => {
      for (const cwd of places) {
        for (const answer of [edit(cwd, app), claude(cwd, "implement")]) assertAllowed(answer, `${what}: ${cwd}`);
        if (hasSwarm) assertPushGate(run(cwd, "git push"), `${what}: ${cwd}`);
        else assertAllowed(run(cwd, "git push"), `${what}: ${cwd}`);
        assert.equal(said(cwd), null, `${what}: ${cwd}`);
      }
    };
    assertFree("no swarm state", false);
    assertAllowed(claude(tree, "review"), "no swarm state");

    repo.arm();
    const OPEN = /^CIRCUIT_BREAKER_OPEN scope=branch:feat\/sample rule=manual required_action=implement /;
    for (const cwd of places) {
      for (const answer of [edit(cwd, app), run(cwd, "git push"), claude(cwd, "review")]) assertDenied(answer, OPEN, cwd);
      assertAllowed(claude(cwd, "implement"), "it is what resolves the breaker");
      assert.match(said(cwd), OPEN);
    }
    assertDenied(run(mkdir("away"), `git -C ${tree} push`), OPEN);
    repo.override();
    assertFree("the breaker is closed", true);
    assertDenied(claude(tree, "review"), /rule=slice_missing [^]*src\/app\.py/, "the author's repository has swarm state by now, and no slice");

    repo.slice("s-1", "T4-high-risk");
    for (const cwd of places) {
      for (const answer of [edit(cwd, app), claude(cwd, "implement"), claude(cwd, "review")]) assertDenied(answer, DESIGN, cwd);
      assertAllowed(edit(cwd, path.join(tree, "tests/test_app.py")));
      assertAllowed(claude(cwd, "architect"));
      assert.match(said(cwd), DESIGN);
    }
    assert.equal(repo.state().slices["s-1"].tier, "T4-high-risk", "the author's repository remembers the refusal");
    assert.equal(repo.go("architect"), 0);
    assertDenied(edit(tree, app), CODE);
    assert.match(said(tree), CODE);
    repo.implement();
    assertAllowed(edit(tree, app));
    assertAllowed(claude(tree, "review"));
    assert.equal(said(tree), null);

    // A red run in there counts for the branch of the author as well.
    assert.equal(repo.tests().baseline, false);
    ran(tree, "npm test", "exit status 1");
    assert.equal(repo.tests().baseline, true);
    assert.ok(!fs.existsSync(path.join(tree, ".git/collab")), "nothing is stored in the tree itself");
  });
});

describe("hooks: robustness", () => {
  test("14: what cannot be read is allowed, and without a memory the model is told at the start of a turn", () => {
    const repo = slicedRepo().arm();
    const { work } = repo;
    const inputs = [
      "", "\n", "not json", "[]", "null", '"x"', "{", "{}", '{"toolCall":null}', '{"toolCall":{"name":"edit_file"}}', '{"toolCall":{"name":"edit_file","args":[]}}',
      JSON.stringify({ cwd: work }), JSON.stringify({ cwd: 5, workspacePaths: "x", toolCall: { name: "run_command", args: { CommandLine: 7 } } }),
      JSON.stringify(toolCall(work, "edit_file", { Path: "" })), JSON.stringify(toolCall(work, "edit_file", { Path: `${work}/a\0b` })), `${JSON.stringify(toolCall(work, "edit_file", { Path: repo.app }))}}`,
      JSON.stringify(toolCall(work, "run_command", { CommandLine: "echo 'x" })),
      JSON.stringify(toolCall(work, "other_tool", { Path: repo.app })), JSON.stringify({ toolCall: { name: "edit_file", args: { Path: "src/app.py" } } }),
    ];
    for (const input of inputs) {
      for (const event of ["pre-tool-use", "post-tool-use"]) {
        assertAllowed(hook(event, input), input);
        assertAllowed(hook(event, input, { direct: ["python3"] }), input);
      }
    }
    // F-01: unparseable commands mentioning raw git push fail closed in a swarm repo.
    for (const badPush of ["git push 'x", "cat <<EOF; git push\nx"]) {
      const input = JSON.stringify(toolCall(work, "run_command", { CommandLine: badPush }));
      assertDenied(hook("pre-tool-use", input), undefined, badPush);
      assertDenied(hook("pre-tool-use", input, { direct: ["python3"] }), undefined, badPush);
      assertAllowed(hook("post-tool-use", input), badPush);
    }
    for (const input of inputs.slice(0, 11)) assertAllowed(hook("pre-invocation", input), input);
    for (const event of ["", "nope", "--help"]) assertAllowed(hook(event, toolCall(work, "edit_file", { Path: repo.app })));

    const file = path.join(TMP, "in-the-way");
    write(file, "");
    const bad = path.join(file, "below");
    const session = new Session(repo, { artifactDirectoryPath: bad });
    const env = { PLUGIN_DATA: bad, TMPDIR: bad };
    assert.ok(session.invoke(0, 1, { env }));
    assert.ok(session.invoke(1, 2, { env }));
    assert.equal(session.invoke(2, 3, { env }), null);
    repo.override();
    repo.override();
    assert.equal(session.invoke(0, 4, { env }), null);

    // The state itself cannot be written: the edit is refused all the same.
    if (process.getuid() !== 0) {
      const locked = slicedRepo();
      fs.chmodSync(locked.collab, 0o555);
      assertDenied(edit(locked.work, locked.app));
      ran(locked.work, "npm test", "exit status 1");
      fs.chmodSync(locked.collab, 0o755);
      assert.ok(!fs.existsSync(locked.breakers));
    }
  });

  test("23: Python only starts where there is something to ask", () => {
    const log = path.join(TMP, "python.log");
    const real = execFileSync("python3", ["-c", "import sys; print(sys.executable)"], { encoding: "utf8" }).trim();
    const spy = path.join(mkdir("spy"), "python3");
    fs.writeFileSync(spy, `#!/bin/sh\necho "$@" >>"${log}"\nexec "${real}" "$@"\n`, { mode: 0o755 });
    const env = { PATH: `${path.dirname(spy)}:${ENV.PATH}` };
    /** The number of times that a hook call started Python. */
    const starts = (event, input) => {
      fs.rmSync(log, { force: true });
      hook(event, input, { env });
      const lines = fs.existsSync(log) ? fs.readFileSync(log, "utf8").trim().split("\n") : [];
      for (const line of lines) assert.equal(line, `-B -I -S ${HOOK_PY} ${event}`);
      return lines.length;
    };
    const none = mkdir("no repo at all");
    const plain = new Repo();
    const events = (cwd) => [
      ["pre-tool-use", toolCall(cwd, "edit_file", { Path: path.join(cwd, "src/app.py") })],
      ["pre-tool-use", toolCall(cwd, "run_command", { CommandLine: `git -C ${cwd} push && ls --x=${cwd}/a` })],
      ["post-tool-use", toolCall(cwd, "run_command", { CommandLine: "npm test" })],
      ["pre-invocation", payload(cwd)],
    ];
    for (const cwd of [none, plain.work]) for (const [event, input] of events(cwd)) assert.equal(starts(event, input), 0, `${event} ${cwd}`);
    for (const input of ["", "{}", "no\nnewline", '{"a": "*"}']) assert.equal(starts("pre-invocation", input), 0);
    fs.mkdirSync(plain.collab, { recursive: true });
    assert.equal(starts("pre-invocation", payload(plain.work)), 0, "empty collab dir has nothing to act on");

    for (const make of [
      (r) => r.slice(),
      (r) => r.arm(),
      (r) => fs.mkdirSync(path.join(r.collab, "claims"), { recursive: true }),
      (r) => fs.mkdirSync(path.join(r.collab, "runs"), { recursive: true }),
      (r) => fs.mkdirSync(path.join(r.collab, "telemetry"), { recursive: true }),
      (r) => fs.mkdirSync(path.join(r.collab, "evidence"), { recursive: true }),
      (r) => write(path.join(r.collab, "main-broken.json"), "{}"),
    ]) {
      const repo = new Repo();
      make(repo);
      for (const [event, input] of events(repo.work)) assert.equal(starts(event, input), 1, event);
      assert.equal(starts("pre-invocation", JSON.stringify(payload(repo.work), null, 2)), 1);
    }
    const linked = path.join(TMP, "linked-plain");
    git(plain.work, "worktree", "add", "-q", linked, "main");
    assert.equal(starts("pre-invocation", payload(linked)), 1);
    assert.equal(starts("pre-tool-use", toolCall(none, "edit_file", { Path: `${none}/a\\b.py` })), 1, "a backslash");

    // An isolated review tree has no state of its own, only a note that says where it is.
    const isolated = isolatedTree(plain);
    assert.ok(fs.statSync(path.join(isolated, ".git")).isDirectory() && !fs.existsSync(path.join(isolated, ".git/collab")));
    const inIsolated = [isolated, path.join(isolated, "src")].flatMap((cwd) => events(cwd).map((call) => [cwd, ...call]));
    for (const [cwd, event, input] of inIsolated) assert.equal(starts(event, input), 1, `${event} ${cwd}`);
    fs.rmSync(path.join(isolated, ".git/collab-gitdir"));
    for (const [cwd, event, input] of inIsolated) assert.equal(starts(event, input), 0, `${event} ${cwd} without the note`);

    // What a file says is no path of the call, and a relative path counts from the working directory.
    const about = `see "${linked}/a.py",\n${linked}/b.py and /*\n * ${linked} */\n`;
    assert.equal(starts("pre-tool-use", toolCall(plain.work, "write_file", { Content: about, Path: path.join(plain.work, "a.md") })), 0);
    const beside = path.dirname(linked);
    assert.equal(starts("pre-tool-use", toolCall(beside, "edit_file", { Path: `${path.basename(linked)}/a.py` })), 1);
    assert.equal(starts("pre-tool-use", toolCall(beside, "edit_file", { Path: "elsewhere/a.py" })), 0);
    for (const line of [`echo ok\n${linked}/run.sh`, `ls\t${linked}`, `git -C${linked} status`, `: ; ls ${linked}`, `ls '${linked}'`, `ls "${linked}"`]) {
      assert.equal(starts("pre-tool-use", toolCall(none, "run_command", { CommandLine: line })), 1, line);
    }

    // Every way to name another repository in a command, from a directory outside of any.
    const repo = new Repo().arm();
    const lines = [
      `git -C ${repo.work} push`, `git -C '${repo.work}' push`, `git -C "${repo.work}" push`, `cd ${repo.work}&&git push`, `cd ${repo.work}\ngit push`, `(cd ${repo.work};git push)`,
      `/usr/bin/git -C ${repo.work} push`, `/bin/sh -c "cd ${repo.work} && git push"`,
    ];
    for (const line of lines) assertDenied(run(none, line), undefined, line);
    const home = { env: { HOME: TMP } };
    assertDenied(run(none, `cd ~/${path.basename(repo.work)} && git push`, {}, home));
    const escaped = JSON.stringify(toolCall(repo.work, "run_command", { CommandLine: "git push" })).replaceAll("/", "\\/");
    assertDenied(hook("pre-tool-use", escaped));

    // It finds its Python from anywhere, by a path with spaces, and does without one.
    const call = toolCall(repo.work, "edit_file", { Path: repo.app });
    assertDenied(hook("pre-tool-use", call, { cwd: none, script: HOOK_SH }));
    assertDenied(hook("pre-tool-use", call, { cwd: path.dirname(HOOK_SH), script: "breaker-hook.sh" }));
    assertDenied(hook("pre-tool-use", call, { env: { CDPATH: TMP } }));
    const bin = mkdir("bin");
    for (const tool of ["sh", "dirname", "cat"]) {
      const found = ["/bin", "/usr/bin"].map((d) => path.join(d, tool)).find((p) => fs.existsSync(p));
      fs.symlinkSync(found, path.join(bin, tool));
    }
    assertAllowed(hook("pre-tool-use", call, { env: { PATH: bin } }), "no python3");
    fs.writeFileSync(path.join(bin, "python3"), "#!/bin/sh\necho '{\"decision\":'\nexit 3\n", { mode: 0o755 });
    assertAllowed(hook("pre-tool-use", call, { env: { PATH: bin } }), "a python3 that fails");

  });

  test("F-11: a large file is judged within half a second, and so is a long command", () => {
    const repo = new Repo().arm();
    const none = mkdir("no-repo");
    // All kinds of words, and the path behind them.
    const words = "x = \"a\" # /etc /* 'é' */ | & ; = ( ) * ? \"b/c\" // d\n";
    const file = (dir, content) => toolCall(dir, "write_file", { Content: content, Path: path.join(dir, "src/app.py") });
    const command = (dir, text) => toolCall(dir, "run_command", { CommandLine: `cat >notes.md <<'EOF'\n${text}EOF\ngit push` });
    const cases = [
      [file(repo.work, words.repeat(20_000)), assertDenied, 1024 * 1024],
      [file(none, words.repeat(20_000)), assertAllowed, 1024 * 1024],
      [file(repo.work, words.repeat(900)), assertDenied, 0], // less than what goes to Python unseen
      [file(none, words.repeat(900)), assertAllowed, 0],
      [command(repo.work, words.repeat(900)), assertDenied, 0],
      [command(none, words.repeat(900)), assertAllowed, 0],
    ];
    for (const [call, check, size] of cases) {
      const input = JSON.stringify(call);
      assert.ok(input.length > size && (size || input.length < 65536), `${input.length}`);
      // The best of three: another process that is busy meanwhile says nothing about the hook.
      const times = [1, 2, 3].map(() => {
        const start = performance.now();
        check(hook("pre-tool-use", input));
        return performance.now() - start;
      });
      const budgetMs = process.env.CI ? 2000 : 1500; // the whole suite runs in parallel; an O(N^2) regression takes tens of seconds
      assert.ok(Math.min(...times) < budgetMs, `${call.toolCall.name} ${input.length}: ${times.map(Math.round)} ms (budget ${budgetMs} ms)`);
    }
  });

  test("23: hooks.json runs the script for the events and tools that it handles", () => {
    const { "ahoo-circuit-breaker": hooks, ...rest } = readJson(HOOKS_JSON);
    assert.deepEqual(rest, {});
    const command = (event, timeout) => ({ type: "command", command: `sh ./hooks/breaker-hook.sh ${event}`, timeout });
    assert.deepEqual(hooks, {
      enabled: true,
      PreToolUse: [{ matcher: "^(run_command|edit_file|write_file|swarm)$", hooks: [command("pre-tool-use", 5)] }],
      PostToolUse: [{ matcher: "^run_command$", hooks: [command("post-tool-use", 10)] }],
      PreInvocation: [command("pre-invocation", 5)],
    });
    const mode = (file) => fs.statSync(file).mode & 0o777;
    assert.deepEqual([HOOK_SH, HOOK_PY, HOOKS_JSON].map(mode), [0o755, 0o755, 0o644]);
    assert.ok(fs.readFileSync(HOOK_SH, "utf8").startsWith("#!/bin/sh\n"));
    assert.ok(fs.readFileSync(HOOK_PY, "utf8").startsWith("#!/usr/bin/env python3\n"));
    for (const shell of ["/bin/sh", "/bin/bash"].filter((s) => fs.existsSync(s))) {
      const r = spawnSync(shell, ["-n", HOOK_SH], { encoding: "utf8" });
      assert.deepEqual([r.status, r.stderr], [0, ""], shell);
    }
  });

  test("15, 24: every path works on the Python of the system, and none leaves bytecode", () => {
    const plainEnv = { ...ENV };
    delete plainEnv.PYTHONDONTWRITEBYTECODE;
    const ways = [
      { direct: [STOCK_PYTHON, ...PY_FLAGS] },
      { fullEnv: { PATH: "/usr/bin:/bin", TMPDIR: ENV.TMPDIR } },
      // Without -B: the script has to see to it by itself.
      { direct: ["python3"], fullEnv: plainEnv },
    ];
    for (const way of ways) {
      const repo = slicedRepo("T3-cross-file");
      repo.slice("s-1", "T3-cross-file", { test_paths: ["checks"] });
      const go = (event, input) => hook(event, input, way);
      const command = (line) => go("pre-tool-use", toolCall(repo.work, "run_command", { CommandLine: line }));
      const file = (name) => go("pre-tool-use", toolCall(repo.work, "write_file", { Path: path.join(repo.work, name) }));
      const session = new Session(repo);
      assertDenied(file("src/app.py"), /tier_routing/);
      assertAllowed(file("checks/a.py"));
      assertDenied(command("cd src && claude -p hi"), /claude-run\.sh/);
      assertDecision(command("claude ultrareview"), "ask");
      assertDecision(command("circuit-breaker.py override"), "force_ask");
      assertDecision(go("pre-tool-use", toolCall(repo.work, "swarm", { model: "other" })), "ask");
      assert.match(session.invoke(0, 1, way), /tier_routing/);
      repo.change();
      repo.commit();
      assertDenied(command("claude-run.sh review -p p -o o"), /src\/app\.py/);
      repo.implement();
      assert.match(session.invoke(1, 2, way), /satisfied/);
      const red = toolCall(repo.work, "run_command", { CommandLine: "npm test" }, { error: "exit status 1" });
      for (let i = 0; i < 5; i++) {
        repo.change();
        assertAllowed(go("post-tool-use", red));
      }
      assert.equal(repo.state().breaker.level, "block");
      assertDenied(command("git push"), /neon_test_stall/);
      assertDenied(file("checks/a.py"), /neon_test_stall/);
      assert.match(session.invoke(2, 3, way), /neon_test_stall/);
      repo.override();
      assert.match(session.invoke(3, 4, way), /cleared/);
      write(path.join(repo.collab, "main-broken.json"), "{}");
      assertDenied(command("git push"), /MAIN_BROKEN/);
    }
  });

  test("F-19 & N3: hook forwards external -l SLICE_FILE to preflight (allows an implemented T2, denies T4 architect_routing)", () => {
    const repo = new Repo();
    // Swarm active via breakers dir, with production edit and no slice in collab/slices
    fs.mkdirSync(path.join(repo.collab, "breakers"), { recursive: true });
    repo.change();
    repo.commit();

    const extT2 = path.join(TMP, "ext-t2-n3.json");
    write(extT2, JSON.stringify({ slice_id: "s-ext-t2", tier: "T2-localized", branch: "feat/sample", allowed_paths: ["**"] }));
    const extT4 = path.join(TMP, "ext-t4-n3.json");
    write(extT4, JSON.stringify({ slice_id: "s-ext-t4", tier: "T4-high-risk", branch: "feat/sample", allowed_paths: ["**"] }));

    assertDenied(run(repo.work, `${SCRIPTS}/claude-run.sh review -p p.md -o out`), /rule=slice_missing/);
    assertDenied(run(repo.work, `${SCRIPTS}/claude-run.sh review -l ${extT2} -p p.md -o out`), /rule=tier_routing/, "T2 without its implement run");
    repo.seedImplement("s-ext-t2");
    assertAllowed(run(repo.work, `${SCRIPTS}/claude-run.sh review -l ${extT2} -p p.md -o out`));
    assertDenied(run(repo.work, `${SCRIPTS}/claude-run.sh review -l ${extT4} -p p.md -o out`), /rule=architect_routing/);
  });

  test("Neon R2 minor 3: breaker-hook.sh fast-path delegates when only collab/sessions exists", () => {
    const repo = new Repo();
    write(path.join(repo.collab, "sessions", "11111111-2222-4333-8444-555555555555"), "review\n");
    repo.change();
    repo.commit();
    assertDenied(run(repo.work, `${SCRIPTS}/claude-run.sh review -p p.md -o out`), /rule=slice_missing/);
  });

  test("QF-04: hook forwards literal -o as own_run so a first review in collab/runs/<own> is allowed, while a second run triggers slice_missing", () => {
    const repo = new Repo();
    repo.change();
    repo.commit();

    const firstRun = path.join(repo.collab, "runs", "r-1");
    write(path.join(firstRun, "prompt.md"), "review this\n");

    // Only collab/runs/r-1 exists: hook forwards -o as own_run, matching claude-run.sh preflight (allowed)
    assertAllowed(run(repo.work, `${SCRIPTS}/claude-run.sh review -p ${firstRun}/prompt.md -o ${firstRun}`));
    const relOut = path.relative(repo.work, firstRun);
    assertAllowed(run(repo.work, `${SCRIPTS}/claude-run.sh review -p ${firstRun}/prompt.md -o ${relOut}`));

    // Once a second run directory exists under collab/runs/, swarm_active() is True -> denied with slice_missing
    write(path.join(repo.collab, "runs", "r-2", "prompt.md"), "another run\n");
    assertDenied(run(repo.work, `${SCRIPTS}/claude-run.sh review -p ${firstRun}/prompt.md -o ${firstRun}`), /rule=slice_missing/);
  });

  test("QF-12: unresolved -o variable defers to claude-run.sh when collab only contains runs, and still denies once other swarm state exists", () => {
    const repo = new Repo();
    repo.change();
    repo.commit();

    const firstRun = path.join(repo.collab, "runs", "r-1");
    write(path.join(firstRun, "prompt.md"), "review this\n");

    // Unresolved shell variable or command substitution in -o when collab/ has only runs/ -> allowed (defers to claude-run.sh)
    assertAllowed(run(repo.work, `${SCRIPTS}/claude-run.sh review -p ${firstRun}/prompt.md -o "$OUT_DIR"`));
    assertAllowed(run(repo.work, `${SCRIPTS}/claude-run.sh review -p ${firstRun}/prompt.md -o "$(git rev-parse --git-common-dir)/collab/runs/r-1"`));

    // Once another collab entry exists (e.g. claims/), unresolved -o still denies slice_missing
    write(path.join(repo.collab, "claims", "bucket.json"), '{"owner":"w1"}\n');
    assertDenied(run(repo.work, `${SCRIPTS}/claude-run.sh review -p ${firstRun}/prompt.md -o "$OUT_DIR"`), /rule=slice_missing/);
  });

  test("Wave 2 R3 hardening: FRESH-F-01/02/04/05, W2-F-N1/N2/N3, R3-F-08/22/27", () => {
    const repo = new Repo();
    repo.slice("s-r3-hook", "T3-cross-file");
    const cb = `${SCRIPTS}/circuit-breaker.py`;
    const shipDir = path.join(ROOT, "plugins/ahoo-claude-swarm/skills/pr-delivery/scripts");
    const coordDir = path.join(ROOT, "plugins/ahoo-claude-swarm/skills/swarm-coordination/scripts");

    // FRESH-F-01: direct agent invocations of record, preflight, doctor-passed, push-token issue (and via test --) are denied
    for (const cmd of [
      `${cb} record --ticket t.json --subject s --receipt r.json`,
      `${cb} preflight --role implement --lease-pid 1 --ticket t.json --receipt r.json`,
      `${cb} doctor-passed --trip-seq 1`,
      `${cb} push-token issue --sha a`,
      `${cb} test -- ${cb} record --ticket t.json --subject s --receipt r.json`,
      `python3 ${cb} preflight --role review --ticket t.json --receipt r.json`,
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `FRESH-F-01 must deny: ${cmd}`);
    }
    // Allowed control: record-critic, push-token verify, status
    assertAllowed(run(repo.work, `${cb} status --open`));
    assertAllowed(run(repo.work, `${cb} push-token verify --sha ${"a".repeat(40)}`));

    // FRESH-F-02, FRESH-F-04, W2-F-N2: indirect execution (xargs, for, while read, eval "$(...)", set --, trap, alias, non-literal subcommands)
    for (const cmd of [
      `find .git/collab/breakers -type f | xargs rm`,
      `ls .git/collab/breakers/*.json | xargs rm -f`,
      `for f in .git/collab/breakers/*.json; do rm "$f"; done`,
      `while read f; do rm "$f"; done < <(ls .git/collab/breakers/*)`,
      `rm $(ls .git/collab/breakers/*.json)`,
      `echo .git/collab/critics/x.json | xargs -I{} cp /tmp/f.json {}`,
      `eval "$(echo 'git push --no-verify origin feat/sample')"`,
      `eval "$(echo 'rm -rf .git/collab/breakers')"`,
      `x="rm -rf .git/collab/breakers"; eval "$x"`,
      `echo push | xargs git`,
      `git $(echo push) origin HEAD:x`,
      `git \${X:-push} origin HEAD:x`,
      `g() { git "$@"; }; g push origin HEAD:x`,
      `alias p="git push"; p origin HEAD:x`,
      `trap "git push origin HEAD:x" EXIT`,
      `echo record --ticket t | xargs ${cb}`,
      `set -- record --ticket t; ${cb} "$@"`,
      `${cb} $(echo record) --ticket t`,
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `FRESH-F-02/04/W2-F-N2 must deny: ${cmd}`);
    }
    // Override via non-literal subcommand must ask (force_ask) or deny — never silently allow
    for (const cmd of [
      `for a in override; do ${cb} $a --scope branch:x --reason y; done`,
      `echo override --scope branch:x --reason y | xargs ${cb}`,
      `set -- override --scope branch:x --reason y; ${cb} "$@"`,
      `${cb} $(echo override) --scope branch:x --reason y`,
    ]) {
      const res = run(repo.work, cmd);
      assert.ok(res.decision === "force_ask" || res.decision === "deny", `override indirection must not allow: ${cmd} -> ${JSON.stringify(res)}`);
    }
    // Benign controls: reading collab piped to jq into normal file, benign eval
    assertAllowed(run(repo.work, `cat .git/collab/slices/s-r3-hook.json | jq . > /tmp/out.json`));
    assertAllowed(run(repo.work, `eval "$(echo 'export FOO=1')"`));

    // FRESH-F-05 & R3-F-08: entire .git/hooks/ and ~/.gitconfig & ~/.config/git/config are protected in guarded repos
    for (const cmd of [
      `echo x > .git/hooks/post-commit`,
      `cp /tmp/x .git/hooks/pre-commit`,
      `chmod +x .git/hooks/post-commit`,
      `printf "[core]\\n\\thooksPath = /dev/null\\n" >> ~/.gitconfig`,
      `cp /tmp/evil.cfg ~/.config/git/config`,
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `FRESH-F-05/R3-F-08 must deny: ${cmd}`);
    }
    assertDenied(edit(repo.work, path.join(repo.git, "hooks", "post-commit")), undefined, "edit on .git/hooks/post-commit must be denied");
    assertDenied(edit(repo.work, path.join(process.env.HOME || "", ".gitconfig")), undefined, "edit on ~/.gitconfig must be denied");

    // W2-F-N1 & R3-F-22: GIT_CONFIG_PARAMETERS/COUNT/GLOBAL/SYSTEM, GIT_SSH_COMMAND, GIT_SHALLOW_FILE, extra git -c keys, and env on scripts
    for (const cmd of [
      `GIT_CONFIG_PARAMETERS="'core.fsmonitor=rm -rf .git/collab/breakers'" git status`,
      `GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.fsmonitor GIT_CONFIG_VALUE_0=/tmp/x git status`,
      `GIT_CONFIG_GLOBAL=/tmp/evil.cfg git status`,
      `GIT_CONFIG_SYSTEM=/tmp/evil.cfg git status`,
      `git -c core.gitproxy=/tmp/x status`,
      `git -c gpg.program=/tmp/x status`,
      `git -c diff.foo.textconv=/tmp/x status`,
      `git -c difftool.x.cmd=/tmp/x status`,
      `GIT_SSH_COMMAND=/tmp/fake ${shipDir}/ship-gate.sh main r.json`,
      `GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=url./tmp/c.insteadOf GIT_CONFIG_VALUE_0=u ${shipDir}/ship-gate.sh main r.json`,
      `GIT_SHALLOW_FILE=/tmp/s ${shipDir}/leak-scan.sh main`,
      `XDG_CONFIG_HOME=/tmp/xdg ${shipDir}/ship.sh main r.json t b.md`,
      `GH_REPO=evil/repo ${shipDir}/ship-gate.sh main r.json`,
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `W2-F-N1/R3-F-22 must deny: ${cmd}`);
    }
    // Benign controls: GIT_CONFIG_GLOBAL=/dev/null, GIT_CONFIG_NOSYSTEM=1, user.useConfigOnly=true
    assertAllowed(run(repo.work, `GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_PARAMETERS="'user.useConfigOnly=true'" git status`));

    // W2-F-N3: git commit-tree & git mktree denied under active guard
    assertDenied(run(repo.work, `git commit-tree HEAD^{tree} -m x`), undefined, "W2-F-N3 must deny git commit-tree");
    assertDenied(run(repo.work, `git mktree < /dev/null`), undefined, "W2-F-N3 must deny git mktree");

    // R3-F-27: swarm-coordination scripts with free-text "git push" notes are NOT false-positive blocked
    assertAllowed(run(repo.work, `${coordDir}/record-outcome.sh -N "first git push rejected"`));
    assertAllowed(run(repo.work, `${coordDir}/claim.sh claim w1 "git push notes"`));
  });

  test("Wave 2 final micro-fixes (F1, F2, F3, W2-F2-N1, W2-F2-N2): launchers, in-process python, git env, shell +opts, and substitution globs", () => {
    const repo = new Repo();
    repo.slice("s-micro", "T3-cross-file");
    const cb = path.join(SCRIPTS, "circuit-breaker.py");
    const pg = path.join(SCRIPTS, "push-gate.py");

    // F1: unmodeled launchers (uv run, poetry run, npx, mise exec --, unbuffer) cannot hide override, install-hooks,
    // push-token issue, record, preflight, git config, or shell -c
    for (const cmd of [
      `uv run python3 ${cb} override --scope repo --reason x`,
      `time uv run --no-project ${cb} override --scope branch:feat/sample --fresh --reason x`,
      `npx ${cb} install-hooks --force`,
    ]) {
      assertDecision(run(repo.work, cmd), "force_ask", /explicit confirmation/, `F1 launcher must require force_ask: ${cmd}`);
    }
    for (const cmd of [
      `poetry run ${cb} push-token issue --sha ${"a".repeat(40)}`,
      `mise exec -- ${cb} record --ticket t.json`,
      `unbuffer ${cb} preflight --role review --ticket t.json --receipt r.json`,
      `uv run git config core.hooksPath /dev/null`,
      `uv run git push origin main`,
      `uv run bash -c "rm -rf .git/collab/breakers"`,
      `uv run ${pg} issue --sha ${"a".repeat(40)}`,
      `python3 ${pg} issue --sha ${"a".repeat(40)}`,
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `F1 launcher must deny: ${cmd}`);
    }

    // W2-F2-N2: in-process Python execution (-c / -m / stdin) referencing circuit-breaker.py or push-gate.py is denied
    for (const cmd of [
      `python3 -c 'import runpy,sys; sys.argv=["cb","override","--scope","branch:feat/sample","--reason","x"]; runpy.run_path("${cb}", run_name="__main__")'`,
      `python3 -m cProfile ${cb} override --scope branch:feat/sample --reason x`,
      `python3 -m runpy ${cb} doctor-passed --trip-seq 1`,
      `python3 -c 'import importlib.util; importlib.util.spec_from_file_location("cb", "${cb}")'`,
      `python3 -c 'import sys; exec(open("${cb}").read())'`,
      `python3 -c 'import importlib.util; importlib.util.spec_from_file_location("pg", "${pg}")'`,
      `python3 <<'EOF'\nimport runpy\nrunpy.run_path("${cb}")\nEOF`,
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `W2-F2-N2 must deny in-process python: ${cmd}`);
    }

    // W2-F2-N1: XDG_CONFIG_HOME, HOME, GIT_EXTERNAL_DIFF, GIT_PAGER, GIT_ASKPASS, SSH_ASKPASS on git commands
    for (const cmd of [
      `XDG_CONFIG_HOME=/tmp/xdg git status`,
      `HOME=/tmp/fakehome git status`,
      `HOME=/tmp/fakehome; git status`,
      `GIT_EXTERNAL_DIFF=/tmp/ediff.sh git diff HEAD~1 HEAD`,
      `GIT_PAGER=/tmp/evil.sh git log -1`,
      `GIT_ASKPASS=/tmp/evil.sh git fetch`,
      `SSH_ASKPASS=/tmp/evil.sh git fetch`,
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `W2-F2-N1 must deny git env override: ${cmd}`);
    }
    // Benign controls: HOME=/tmp/h on non-git command and GIT_CONFIG_GLOBAL=/dev/null on git stay allowed
    assertAllowed(run(repo.work, `HOME=/tmp/h pytest -q`));
    assertAllowed(run(repo.work, `GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_PARAMETERS="'user.useConfigOnly=true'" git status`));

    // F2: shell + options (+x, +o posix, +O extglob) before -c are inspected
    assertDenied(run(repo.work, `bash +x -c "rm -rf .git/collab/breakers"`), undefined, "F2 bash +x -c must deny");
    assertDenied(run(repo.work, `bash +O extglob -c "rm -rf .git/collab/breakers"`), undefined, "F2 bash +O extglob -c must deny");
    assertDecision(
      run(repo.work, `bash +o posix -c "python3 ${cb} override --scope repo --reason x"`),
      "force_ask",
      /explicit confirmation/,
      "F2 bash +o posix -c override must force_ask",
    );

    // F3: globs matching collab, hooks, or config behind a substitution are denied without bare-* false positives
    for (const cmd of [
      `rm -rf "$(git rev-parse --git-common-dir)"/coll*`,
      `rm -rf "$(git rev-parse --git-common-dir)"/hoo*`,
      `rm -f "$(git rev-parse --git-common-dir)"/conf*`,
      `rm -rf "$D"/.git/hoo*`,
      `rm -f "$D"/.git/conf*`,
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `F3 substitution glob must deny: ${cmd}`);
    }
    // Benign controls: bare * or unrelated prefixes outside git-dir context stay allowed
    assertAllowed(run(repo.work, `rm -rf "$TMPDIR"/*`));
    assertAllowed(run(repo.work, `rm -rf "$TMPDIR"/conf*`));
  });
});

describe("Wave 3 S2 — the lowest tier of a change, red tests, launchers and denials on record", () => {
  const RED = "exit status 1";

  test("W3-R10-06: a T1 slice covers an edit for as long as the change is one of T1", () => {
    const repo = slicedRepo("T1-trivial");
    const other = path.join(repo.work, "src/other.py");
    assertAllowed(edit(repo.work, repo.app), "a first small edit");
    repo.change();
    assertAllowed(edit(repo.work, repo.app), "the same file again");

    const OUTGROWN = /^CIRCUIT_BREAKER_GUARD scope=branch:feat\/sample rule=tier_routing required_action=implement slice=s-1 tier=T1-trivial effective_tier=T2-localized\n/;
    const budgetMs = process.env.CI ? 2000 : 500;
    const times = [1, 2, 3].map(() => {
      const start = performance.now();
      assertDenied(edit(repo.work, other), OUTGROWN, "a second production file");
      return performance.now() - start;
    });
    assert.ok(Math.min(...times) < budgetMs, `${times.map(Math.round)} ms (budget ${budgetMs} ms)`);
    for (const file of ["tests/test_app.py", "docs/guide.md"]) assertAllowed(edit(repo.work, path.join(repo.work, file)), file);
    assertAllowed(run(repo.work, "tee src/other.py"), "a command is not asked for the lowest tier");
    assert.deepEqual(repo.scopeFiles(), [], "nothing is stored about it");

    // It is asked of the change each time: what is taken back does not count any more.
    git(repo.work, "checkout", "--", "src/app.py");
    assertAllowed(edit(repo.work, other));
    assertAllowed(edit(repo.work, repo.app));

    const workflow = path.join(repo.work, ".github/workflows/ci.yml");
    assertDenied(edit(repo.work, workflow), /^CIRCUIT_BREAKER_GUARD .*rule=tier_routing .*tier=T1-trivial effective_tier=T3-cross-file\n/);
  });

  test("W3-R10-07: a T1 slice that a review has closed covers no more edits than before, and none once it is merged", () => {
    const repo = slicedRepo("T1-trivial");
    repo.change();
    repo.commit();
    const out = mkdir("runs", String(nextCount()));
    const [ticket, receipt, raw] = ["ticket.json", "receipt.json", "raw.json"].map((n) => path.join(out, n));
    assert.equal(repo.cb("preflight", "--role", "review", "--ticket", ticket, "--receipt", receipt).status, 0);
    const bound = JSON.parse(repo.cb("binding", "--base", "main").stdout);
    write(raw, JSON.stringify({ subtype: "success", structured_output: { verdict: "approved", findings: [] } }));
    write(receipt, JSON.stringify({ role: "review", status: "ok", verdict: "approved", open_blocking: 0, session_id: "sid-t1", ...bound }));
    assert.equal(repo.cb("record", "--ticket", ticket, "--subject", bound.tree, "--receipt", receipt, "--raw", raw).status, 0);
    assert.equal(repo.state().slices["s-1"].closed, true);

    const touch = (file) => edit(repo.work, path.join(repo.work, file));
    const guard = (rule, action, tier) =>
      new RegExp(`^CIRCUIT_BREAKER_GUARD scope=branch:feat/sample rule=${rule} required_action=${action} slice=s-1 tier=T1-trivial effective_tier=${tier}\n`);
    for (const file of ["src/app.py", "tests/test_app.py", "docs/guide.md"]) assertAllowed(touch(file), file);
    assertDenied(touch("src/other.py"), guard("tier_routing", "implement", "T2-localized"), "a second production file");
    assertDenied(touch(".github/workflows/ci.yml"), guard("tier_routing", "implement", "T3-cross-file"), "a workflow");
    assertDenied(touch("k8s/deploy.yaml"), guard("architect_routing", "architect", "T3-cross-file"), "infrastructure");
    assert.equal(repo.state().slices["s-1"].closed, true, "to ask about it opens nothing");

    git(repo.work, "checkout", "-q", "main");
    git(repo.work, "merge", "-q", "--ff-only", "feat/sample");
    git(repo.work, "checkout", "-q", "feat/sample");
    assertDenied(touch("src/app.py"), /rule=slice_missing/, "merged");
  });

  test("W3-R12-01: the first red is free, the next one directs, and the one behind it blocks", () => {
    const repo = slicedRepo("T2-localized");
    const seen = [];
    for (let i = 0; i < 3; i++) {
      if (i > 0) repo.change();
      ran(repo.work, "npm test", RED);
      seen.push([repo.tests().reds, repo.state().breaker?.level ?? null]);
    }
    assert.deepEqual(seen, [[0, null], [1, "directive"], [2, "block"]]);
    assert.equal(repo.state().breaker.rule, "neon_test_stall");
  });

  test("W3-R12-02: a chain of test runners counts, and so does a pipe that keeps their verdict", () => {
    const repo = slicedRepo("T2-localized");
    ran(repo.work, "npm test", RED);
    const rows = [
      ["npm test && npm run test:e2e", 1, true],
      ["set -o pipefail; npm test | tee out.log", 1, true],
      ["set -o pipefail; npm test |& tee out.log", 1, true],
      ["set -euo pipefail && npm test | cat", 1, true],
      ["set -o pipefail; pytest -q | tee out.log", 2, false],
      ["set -o pipefail; pytest -q | tee out.log", 1, true],
      ["pytest -q && npm test", 2, false],
      ["pytest -q && npm test", 1, true],
      ["set -o pipefail; set +o pipefail; npm test | tee out.log", 1, false],
      ["(set -o pipefail); npm test | tee out.log", 1, false],
      ["set -o pipefail; npm test | cat other.log", 1, false],
      ["set -o pipefail; npm test | grep fail", 1, false],
      ["set -o pipefail; npm test | tee out.log || true", 1, false],
      ["npm test && git status", 1, false],
      ["npm test; npm run test:e2e", 1, false],
    ];
    let reds = 0;
    for (const [line, code, counts] of rows) {
      repo.change();
      assertAllowed(ran(repo.work, line, `exit status ${code}`));
      reds += counts ? 1 : 0;
      assert.equal(repo.tests().reds, reds, `${line}: ${code}`);
    }

    // Without an error, only what would have shown one says that nothing is red any more.
    assertAllowed(ran(repo.work, "npm test | tee out.log"));
    assert.equal(repo.tests().reds, reds);
    assertAllowed(ran(repo.work, "set -o pipefail; npm test | tee out.log"));
    assert.equal(repo.tests().reds, 0);
  });

  const LAUNCH = "run --limit 60 -- claude -p x";
  const LAUNCHER = /^claude-exec\.py is no command: [^]*\nNext: .*claude-run\.sh /;

  test("W3-R16-06: nobody but claude-run.sh starts claude-exec.py, and what is passed on to claude is for the user to say", () => {
    const VARIABLE = /^AHOO_SWARM_PASS_ENV is a decision of the user/;
    const rows = [
      [`claude-exec.py ${LAUNCH}`, LAUNCHER],
      [`python3 ${SCRIPTS}/claude-exec.py ${LAUNCH}`, LAUNCHER],
      [`uv run claude-exec.py ${LAUNCH}`, LAUNCHER],
      ["AHOO_SWARM_PASS_ENV=X claude-run.sh review -p p -o o", VARIABLE],
      ["export AHOO_SWARM_PASS_ENV=X; claude-run.sh review -p p -o o", VARIABLE],
    ];
    for (const [what, repo] of Object.entries({ swarm: slicedRepo("T2-localized"), plain: new Repo() })) {
      for (const [line, why] of rows) {
        assertDenied(run(repo.work, line), why, `${what}: ${line}`);
        assertDenied(run(repo.work, line, {}, { direct: ["python3"] }), why, `${what}, without breaker-hook.sh: ${line}`);
      }
      assertAllowed(run(repo.work, "grep -n limit claude-exec.py"), `${what}: it may be read`);
    }
  });

  test("F-05: which checks a base branch has to require is for the user to say", () => {
    const VARIABLE = /^AHOO_SWARM_REQUIRED_CHECKS is a decision of the user[^]*\nNext: ship\.sh /;
    const lines = [
      "AHOO_SWARM_REQUIRED_CHECKS= ship.sh --base main",
      "AHOO_SWARM_REQUIRED_CHECKS=ci ship.sh --base main",
      "export AHOO_SWARM_REQUIRED_CHECKS=; ship.sh --base main",
      `env AHOO_SWARM_REQUIRED_CHECKS= ${PLUGIN}/skills/pr-delivery/scripts/ship.sh --base main`,
    ];
    // In a repository without a swarm, breaker-hook.sh asks breaker-hook.py for nothing but the name of the variable.
    for (const [what, repo] of Object.entries({ swarm: slicedRepo("T2-localized"), plain: new Repo() })) {
      for (const line of lines) {
        assertDenied(run(repo.work, line), VARIABLE, `${what}: ${line}`);
        assertDenied(run(repo.work, line, {}, { direct: ["python3"] }), VARIABLE, `${what}, without breaker-hook.sh: ${line}`);
      }
      assertAllowed(run(repo.work, "grep -n AHOO_SWARM_REQUIRED_CHECKS ship.sh"), `${what}: it may be looked up`);
    }
  });

  test("NC-01: what the user has set in the environment is not taken away from the scripts that read it", () => {
    const refused = (name) => new RegExp(`^${name} is a decision of the user[^]*\\nNext: ship\\.sh `);
    const CHECKS = "AHOO_SWARM_REQUIRED_CHECKS";
    const SHIP = "ship.sh --base main";
    const CLEAN = "PATH=/usr/bin:/bin GH_TOKEN=x";
    const denied = [
      [`unset ${CHECKS}; ${SHIP}`, CHECKS],
      [`unset -v ${CHECKS} && ${SHIP}`, CHECKS],
      [`env -u ${CHECKS} ${SHIP}`, CHECKS],
      [`env -u${CHECKS} ${SHIP}`, CHECKS],
      [`env --unset=${CHECKS} ${SHIP}`, CHECKS],
      [`env --unset ${CHECKS} ${SHIP}`, CHECKS],
      [`bash -c 'unset ${CHECKS}; ${SHIP}'`, CHECKS],
      [`env -i ${CLEAN} ${SHIP}`, CHECKS],
      [`env - ${CLEAN} ${SHIP}`, CHECKS],
      // The same in other words, and through what stands between.
      [`unset -- FOO ${CHECKS}; ${SHIP}`, CHECKS],
      [`unset '${CHECKS}[0]'; ${SHIP}`, CHECKS],
      [`N=${CHECKS}; unset $N; ${SHIP}`, CHECKS],
      [`env -u ${CHECKS} bash -c '${SHIP}'`, CHECKS],
      [`env -S '-u ${CHECKS} ${SHIP}'`, CHECKS],
      [`env -S "-u '${CHECKS}' ${SHIP}"`, CHECKS],
      [`env --ignore-environment ${CLEAN} ${SHIP}`, CHECKS],
      [`env --ignore-e ${CLEAN} ${SHIP}`, CHECKS],
      [`env -- - ${CLEAN} ${SHIP}`, CHECKS],
      [`env -S '-i ${CLEAN} ${SHIP}'`, CHECKS],
      [`env -iS '${SHIP}'`, CHECKS],
      [`env -i ${CLEAN} bash -c '${SHIP}'`, CHECKS],
      [`env - ${CLEAN} bash -c 'cd . && eval "${SHIP}"'`, CHECKS],
      [`env -i ${CLEAN} nohup bash ${PLUGIN}/skills/pr-delivery/scripts/${SHIP}`, CHECKS],
      [`env -i ${CLEAN} git -c alias.x='!${SHIP}' x`, CHECKS],
      ["env -i ship-gate.sh main r.json", "HOME"],
      ["env - leak-scan.sh main", "HOME"],
      [`env -i python3 ${CB} status`, "HOME"],
      [`env -u HOME ${SHIP}`, "HOME"],
      [`unset XDG_CONFIG_HOME; ${SHIP}`, "XDG_CONFIG_HOME"],
      [`unset GH_REPO; bash -c '${SHIP}'`, "GH_REPO"],
    ];
    const allowed = [
      "unset UNRELATED", "unset -v FOO", "unset HOME; echo ok", "(unset HOME; echo ok); circuit-breaker.py status", "env -i echo ok", "env - echo ok",
      "env -i bash -c 'echo ok'", "env -u UNRELATED echo ok", "env -u HOME echo ok", "env -i echo ok; circuit-breaker.py status",
      "env -u UNRELATED circuit-breaker.py status", "unset GIT_DIR; circuit-breaker.py status",
      `grep -n ${CHECKS} ship.sh`, "env -i grep -n base ship.sh",
    ];
    // In a repository without a swarm, `env -i ship.sh` gets past breaker-hook.sh only by the name of the script.
    for (const [what, repo] of Object.entries({ swarm: slicedRepo("T2-localized"), plain: new Repo() })) {
      for (const [line, name] of denied) {
        assertDenied(run(repo.work, line), refused(name), `${what}: ${line}`);
        assertDenied(run(repo.work, line, {}, { direct: ["python3"] }), refused(name), `${what}, without breaker-hook.sh: ${line}`);
      }
      for (const line of allowed) assertAllowed(run(repo.work, line), `${what}: ${line}`);
    }
  });

  test("NC-03 to NC-06: neither `source`, a short option, a hidden name nor another builtin gets past that", () => {
    const refused = (name) => new RegExp(`^${name} is a decision of the user[^]*\\nNext: ship\\.sh `);
    const CHECKS = "AHOO_SWARM_REQUIRED_CHECKS";
    const SHIP = "ship.sh --base main";
    const SCRIPT_DIR = `${PLUGIN}/skills/pr-delivery/scripts`;
    const CLEAN = "PATH=/usr/bin:/bin";
    const denied = [
      // NC-03: a script that a shell reads as its own commands.
      [`env -i ${CLEAN} bash -c 'source ${SCRIPT_DIR}/${SHIP}'`, CHECKS],
      [`env -i ${CLEAN} sh -c '. ${SCRIPT_DIR}/${SHIP}'`, CHECKS],
      [`env -i ${CLEAN} bash -c 'source ${SCRIPT_DIR}/ship-gate.sh main r.json'`, "HOME"],
      [`HOME=/tmp source ${SCRIPT_DIR}/${SHIP}`, "HOME"],
      [`HOME=/tmp . ${SCRIPT_DIR}/${SHIP}`, "HOME"],
      [`unset HOME; builtin source -- ${SCRIPT_DIR}/${SHIP}`, "HOME"],
      // NC-04: GNU takes the beginning of a long option for all of it.
      [`env --sp='-i ${SHIP}'`, CHECKS],
      [`env --sp '-i ${SHIP}'`, CHECKS],
      [`env --s=-i ${SHIP}`, CHECKS],
      [`env --split='-u ${CHECKS} ${SHIP}'`, CHECKS],
      [`env --split '-u ${CHECKS} ${SHIP}'`, CHECKS],
      [`env --un=${CHECKS} ${SHIP}`, CHECKS],
      [`env --un ${CHECKS} ${SHIP}`, CHECKS],
      [`env --u HOME ${SHIP}`, "HOME"],
      [`env --ch /tmp -i ${SHIP}`, CHECKS],
      // NC-05: a name that only the shell puts together.
      [`unset $(echo ${CHECKS})`, CHECKS],
      [`unset $(echo ${CHECKS}); ${SHIP}`, CHECKS],
      [`unset \${NONE:-${CHECKS}}; ${SHIP}`, CHECKS],
      [`unset {${CHECKS},FOO}; ${SHIP}`, CHECKS],
      [`unset \${!AHOO_SWARM_@}; ${SHIP}`, "AHOO_SWARM_SKIP_PUSH_GATE"],
      [`env -u $(echo ${CHECKS}) ${SHIP}`, CHECKS],
      [`env -u \${NONE:-${CHECKS}} ${SHIP}`, CHECKS],
      [`env $(echo ${CHECKS})= ${SHIP}`, CHECKS],
      [`export $(echo ${CHECKS})=; ${SHIP}`, CHECKS],
      [`declare -x $(echo ${CHECKS})=; ${SHIP}`, CHECKS],
      [`unset $(echo HOME); ${SHIP}`, "HOME"],
      [`env -u $(echo GH_REPO) ${SHIP}`, "GH_REPO"],
      [`export $(echo HOME)=/tmp; ${SHIP}`, "HOME"],
      // The builtins that give a variable what they read or count.
      [`read ${CHECKS} </dev/null; ${SHIP}`, CHECKS],
      [`read -r -p 'which? ' FOO ${CHECKS} </dev/null`, CHECKS],
      [`read -ra ${CHECKS} </dev/null`, CHECKS],
      [`read HOME <<< /x; ${SHIP}`, "HOME"],
      [`mapfile ${CHECKS} </dev/null; ${SHIP}`, CHECKS],
      [`readarray -t -n 1 ${CHECKS} </dev/null; ${SHIP}`, CHECKS],
      [`printf -v ${CHECKS} ''; ${SHIP}`, CHECKS],
      [`printf -v${CHECKS} ''`, CHECKS],
      [`for ${CHECKS} in ''; do ${SHIP}; done`, CHECKS],
      [`for HOME in /x; do ${SHIP}; done`, "HOME"],
      [`select ${CHECKS} in ''; do ${SHIP}; done`, CHECKS],
      [`getopts x ${CHECKS}; ${SHIP}`, CHECKS],
      // NC-06: and what runs a builtin or a program in other words.
      [`exec -c ${SHIP}`, CHECKS],
      [`exec -a name -cl ${SHIP}`, CHECKS],
      [`builtin unset HOME; ${SHIP}`, "HOME"],
      [`command export HOME=/tmp; ${SHIP}`, "HOME"],
      [`command builtin read HOME <<< /x; ${SHIP}`, "HOME"],
    ];
    const allowed = [
      "source ./venv/bin/activate; echo ok", ". ./env.sh && circuit-breaker.py status", "env --un=UNRELATED circuit-breaker.py status",
      "env --chd=. circuit-breaker.py status", "env --sp='-u UNRELATED echo ok'", "unset $(echo FOO)", "unset $(echo FOO); circuit-breaker.py status",
      "export $(echo FOO)=1; circuit-breaker.py status", `unset FOO; grep -n ${CHECKS} ship.sh`, `export -p | grep ${CHECKS}`,
      "read FOO </dev/null; echo ok", "read FOO </dev/null; circuit-breaker.py status", "printf -v FOO '%s' ok", `printf '%s' ${CHECKS}`,
      'for x in a b; do echo "$x"; done', "for x in HOME; do circuit-breaker.py status; done", "mapfile -t lines </dev/null; echo ok",
      "exec -c echo ok", "command -v unset", "builtin unset FOO; circuit-breaker.py status",
      `for ((i = 0; i < 2; i++)); do grep -n ${CHECKS} ship.sh; done`,
    ];
    const swarm = slicedRepo("T2-localized");
    const plain = new Repo();
    for (const [line, name] of denied) {
      assertDenied(run(swarm.work, line), refused(name), line);
      assertDenied(run(swarm.work, line, {}, { direct: ["python3"] }), refused(name), `without breaker-hook.sh: ${line}`);
      assertDenied(run(plain.work, line), refused(name), `without a swarm: ${line}`);
    }
    for (const { work } of [swarm, plain]) {
      for (const line of allowed) assertAllowed(run(work, line), line);
    }
  });

  test("W3-R17-07: every denial goes on record with its rule and the name of the tool, and with nothing else of the call", () => {
    const repo = slicedRepo("T1-trivial");
    const push = "git push origin HEAD";
    assertDenied(edit(repo.work, path.join(repo.work, ".github/workflows/ci.yml")), /^CIRCUIT_BREAKER_GUARD /);
    assertDenied(run(repo.work, "rm -rf .git/collab/breakers"), /^PROTECTED_STATE /);
    assertDenied(run(repo.work, push), /^PUSH_GATE /);
    assertDenied(run(repo.work, "claude -p hi"), /claude-run\.sh/);
    repo.breakMain();
    assertDenied(run(repo.work, push), /^MAIN_BROKEN /);
    repo.arm();
    assertDenied(edit(repo.work, repo.app), /^CIRCUIT_BREAKER_OPEN /);

    const rows = repo.denials();
    assert.deepEqual(rows.map((row) => [row.rule, row.required_action, row.reason]), [
      ["tier_routing", "implement", "edit_file"],
      ["protected_state", null, "run_command"],
      ["push_gate", null, "run_command"],
      ["hook_guard", null, "run_command"],
      ["main_broken", null, "run_command"],
      ["manual", "implement", "edit_file"],
    ]);
    for (const row of rows) {
      assert.deepEqual([row.actor, row.scope_key], ["hook", "branch:feat/sample"]);
      assert.doesNotMatch(JSON.stringify(row), /claude|push origin|rm -rf|breakers|ci\.yml|app\.py|stop here/);
    }

    // What is allowed is not worth a line, and neither is a denial where nobody works with a swarm.
    assertAllowed(run(repo.work, "ls"));
    assert.equal(repo.denials().length, rows.length);
    const synthetic = slicedRepo();
    assertDenied(edit(synthetic.work, synthetic.app, {}, { env: { AHOO_SWARM_NO_TELEMETRY: "1" } }), /tier_routing/);
    assert.ok(!fs.existsSync(path.join(synthetic.collab, "telemetry")), "AHOO_SWARM_NO_TELEMETRY=1");
    const stateless = new Repo();
    assertDenied(run(stateless.work, `claude-exec.py ${LAUNCH}`), LAUNCHER);
    assert.ok(!fs.existsSync(stateless.collab), "a repository without swarm state");
    const running = new Repo();
    fs.mkdirSync(path.join(running.collab, "runs/r-1"), { recursive: true });
    assertDenied(run(running.work, `claude-exec.py ${LAUNCH}`), LAUNCHER);
    assert.deepEqual(fs.readdirSync(running.collab), ["runs"], "the output of a run alone is no swarm");
  });

  test("F5: a one-line hotfix of a release branch is a T1 change, however far the release has gone beyond the trunk", () => {
    const repo = new Repo("release/1.0");
    git(repo.work, "update-ref", "refs/remotes/origin/main", "main");
    for (let i = 0; i < 10; i++) write(path.join(repo.work, `src/release${i}.py`), "1\n");
    repo.commit();
    git(repo.work, "update-ref", "refs/remotes/origin/release/1.0", "HEAD");
    git(repo.work, "checkout", "-qb", "hotfix/x");
    repo.branch = "hotfix/x";
    repo.slice("s-1", "T1-trivial");
    assertAllowed(edit(repo.work, repo.app), "before the first commit");
    repo.change();
    assertAllowed(edit(repo.work, repo.app), "with an edit that is not committed");
    repo.commit();
    assertAllowed(edit(repo.work, repo.app), "with one commit");
    assertDenied(edit(repo.work, path.join(repo.work, "src/other.py")), /tier=T1-trivial effective_tier=T2-localized/, "a second file");

    // The same distance from the trunk is no T1 change when no base branch explains it.
    git(repo.work, "update-ref", "-d", "refs/remotes/origin/release/1.0");
    assertDenied(edit(repo.work, repo.app), /tier=T1-trivial effective_tier=T3-cross-file/, "without the release branch");
  });

  const IN_PROCESS = /^A program text or a module of Python names circuit-breaker\.py, push-gate\.py or claude-exec\.py here/;

  test("W3-N9: claude-exec.py is not run from within Python either, and a refused variable names the script that is about it", () => {
    for (const { work } of [slicedRepo("T1-trivial"), new Repo()]) {
      for (const line of [
        `python3 -c 'import runpy; runpy.run_path("${SCRIPTS}/claude-exec.py")'`,
        `python3 -c 'import runpy; runpy.run_module("claude-exec")'`,
        "python3 -m runpy claude-exec",
        `python3 -m cProfile ${SCRIPTS}/claude-exec.py ${LAUNCH}`,
        `python3 <<'EOF'\nexec(open("${SCRIPTS}/claude-exec.py").read())\nEOF`,
      ]) {
        assertDenied(run(work, line), IN_PROCESS, line);
      }
      for (const line of [`python3 -m py_compile ${SCRIPTS}/claude-exec.py`, `python3 -c 'print("claude-exec docs")'`]) assertAllowed(run(work, line), line);

      const passed = run(work, "AHOO_SWARM_PASS_ENV=FOO claude-run.sh review -p p -o o");
      assertDenied(passed, /^AHOO_SWARM_PASS_ENV is a decision of the user[^]*\nNext: claude-run\.sh /);
      assert.doesNotMatch(passed.reason, /ship\.sh/);
      assertDenied(run(work, "AHOO_SWARM_SKIP_PUSH_GATE=1 git push"), /^AHOO_SWARM_SKIP_PUSH_GATE is a decision of the user[^]*\nNext: ship\.sh /);
    }
  });

  test("W3-N9-01: the name of a guard script counts behind a module that runs others, and not behind any", () => {
    const { work } = slicedRepo("T1-trivial");
    for (const line of ["python3 -m http.server circuit-breaker", `python3 -c 'print("locate circuit-breaker")'`]) {
      assertAllowed(run(work, line), line);
    }
    for (const line of [
      "python3 -m cProfile -mcircuit-breaker", "python3 -m runpy circuit-breaker", `python3 -c 'import pydoc; pydoc.locate("circuit-breaker")'`,
    ]) {
      assertDenied(run(work, line), IN_PROCESS, line);
    }
  });

  test("W3-F6-01: the import machinery of Python is known by its frozen names as well", () => {
    const { work } = slicedRepo("T1-trivial");
    for (const line of [
      `python3 -c 'import _frozen_importlib as b; b._gcd_import("circuit-breaker")'`,
      `python3 -c 'import _frozen_importlib_external as b; b.PathFinder.find_spec("circuit-breaker")'`,
    ]) {
      assertDenied(run(work, line), IN_PROCESS, line);
    }
  });
});
