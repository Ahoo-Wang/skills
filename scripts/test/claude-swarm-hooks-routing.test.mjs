import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import {
  ROOT, PLUGIN, HOOKS_JSON, HOOK_SH, HOOK_PY, SCRIPTS, CB, STOCK_PYTHON, PY_FLAGS, TMP, mkdir, ENV, git, readJson,
  write, hook, payload, toolCall, edit, run, assertAllowed, assertDecision, assertDenied, assertPushGate,
  nextCount, Repo, slicedRepo, isolatedTree, somewhere, Session, LATENCY_BUDGET_MS,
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
      fs.chmodSync(locked.collab, 0o755);
      assert.ok(!fs.existsSync(locked.breakers));
    }
  });

  test("23: breaker-hook.sh finds its Python from anywhere, and does without one that is missing or fails", () => {
    const repo = new Repo().arm();
    const none = mkdir("no repo at all");
    const call = toolCall(repo.work, "edit_file", { Path: repo.app });
    const spaced = mkdir("a plugin");
    fs.cpSync(PLUGIN, spaced, { recursive: true });
    for (const options of [
      { cwd: none, script: HOOK_SH }, { cwd: path.dirname(HOOK_SH), script: "breaker-hook.sh" }, { env: { CDPATH: TMP } },
      { cwd: none, script: path.join(spaced, "hooks/breaker-hook.sh") }, { cwd: path.join(spaced, "hooks"), script: "./breaker-hook.sh" },
      { cwd: spaced, env: { CDPATH: `${spaced}:${TMP}` } },
    ]) {
      assertDenied(hook("pre-tool-use", call, options), /scope=branch:feat\/sample/, JSON.stringify(options));
    }

    const bin = mkdir("bin");
    for (const tool of ["sh", "dirname"]) {
      const found = ["/bin", "/usr/bin"].map((d) => path.join(d, tool)).find((p) => fs.existsSync(p));
      fs.symlinkSync(found, path.join(bin, tool));
    }
    const env = { PATH: bin };
    assertAllowed(hook("pre-tool-use", call, { env }), "no python3");
    const denial = '{"decision": "deny", "reason": "x"}';
    for (const body of [
      "exit 3", `echo '${denial}'; exit 3`, "exit 0", "echo", "echo '{\"decision\":'", "echo '{\"decision\":'; exit 3", "echo 'Traceback: }'", "echo '[]'",
    ]) {
      fs.writeFileSync(path.join(bin, "python3"), `#!/bin/sh\n${body}\n`, { mode: 0o755 });
      assertAllowed(hook("pre-tool-use", call, { env }), `a python3 with ${body}`);
    }
    fs.writeFileSync(path.join(bin, "python3"), `#!/bin/sh\necho '${denial}'\n`, { mode: 0o755 });
    assertDenied(hook("pre-tool-use", call, { env }), /^x$/, "the control: its answer is passed on");
  });

  test("a command names another repository in many ways, from a directory outside of any", () => {
    const repo = new Repo().arm();
    const none = mkdir("no repo at all");
    const lines = [
      `git -C ${repo.work} push`, `git -C '${repo.work}' push`, `git -C "${repo.work}" push`, `cd ${repo.work}&&git push`, `cd ${repo.work}\ngit push`, `(cd ${repo.work};git push)`,
      `/usr/bin/git -C ${repo.work} push`, `/bin/sh -c "cd ${repo.work} && git push"`,
    ];
    for (const line of lines) assertDenied(run(none, line), undefined, line);
    const home = { env: { HOME: TMP } };
    assertDenied(run(none, `cd ~/${path.basename(repo.work)} && git push`, {}, home));
    const escaped = JSON.stringify(toolCall(repo.work, "run_command", { CommandLine: "git push" })).replaceAll("/", "\\/");
    assertDenied(hook("pre-tool-use", escaped));
  });

  test("A5: circuit-breaker.py is only loaded where a swarm works, so every other call stays fast", () => {
    // A copy of the hook next to a circuit-breaker.py that does nothing but leave a trace.
    const plugin = mkdir("spied plugin");
    const trace = path.join(TMP, "loaded.log");
    fs.cpSync(path.dirname(HOOK_SH), path.join(plugin, "hooks"), { recursive: true });
    write(path.join(plugin, "skills/claude-collab/scripts/circuit-breaker.py"), `open(${JSON.stringify(trace)}, "a").write("loaded\\n")\n`);
    const loads = (event, input) => {
      fs.rmSync(trace, { force: true });
      hook(event, input, { cwd: plugin });
      return fs.existsSync(trace);
    };
    const command = (cwd, line) => ["pre-tool-use", toolCall(cwd, "run_command", { CommandLine: line })];
    /** What is a question for circuit-breaker.py, but only where a swarm works. */
    const asking = (cwd) => [
      ["pre-tool-use", toolCall(cwd, "edit_file", { Path: path.join(cwd, "src/app.py") })],
      ["pre-tool-use", toolCall(cwd, "swarm", { model: "another-model" })],
      command(cwd, `git -C ${cwd} push && ls --x=${cwd}/a`), command(cwd, "claude -p hi"), command(cwd, "ship.sh main r t b"),
      command(cwd, "claude-run.sh review -p p -o o"), ["pre-invocation", payload(cwd)],
    ];
    /** And what is judged by its text alone, wherever it is. */
    const others = (cwd) => ["npm test", "git status && git diff | cat", "circuit-breaker.py status", "rm -rf build", "echo 'unclosed"].map((line) => command(cwd, line));

    const none = mkdir("no repo at all");
    const plain = new Repo();
    const linked = path.join(TMP, "linked-plain");
    git(plain.work, "worktree", "add", "-q", linked, "main");
    for (const cwd of [none, plain.work, path.join(plain.work, "src"), linked]) {
      for (const [event, input] of [...asking(cwd), ...others(cwd)]) assert.equal(loads(event, input), false, `${cwd}: ${JSON.stringify(input.toolCall)}`);
      assert.equal(loads(...command(cwd, "circuit-breaker.py record")), false, "nor for a denial that nobody puts on record");
      for (const line of ["rm -rf .git", "echo x | xargs git push", "uv run git push"]) assert.equal(loads(...command(cwd, line)), false, `${cwd}: ${line}`);
    }
    for (const input of ["", "{}", "no\nnewline", '{"a": "*"}']) assert.equal(loads("pre-invocation", input), false);
    fs.mkdirSync(plain.collab, { recursive: true });
    assert.equal(loads("pre-invocation", payload(plain.work)), false, "an empty collab directory");

    const [[event, input]] = others(plain.work);
    const times = [1, 2, 3].map(() => {
      const start = performance.now();
      hook(event, input);
      return performance.now() - start;
    });
    assert.ok(Math.min(...times) < LATENCY_BUDGET_MS, `${times.map(Math.round)} ms (budget ${LATENCY_BUDGET_MS} ms)`);

    for (const name of ["slices", "breakers", "claims", "runs", "telemetry", "evidence", "sessions", "critics", "push-tokens", "main-broken.json"]) {
      const repo = new Repo();
      if (name.endsWith(".json")) write(path.join(repo.collab, name), "{}");
      else fs.mkdirSync(path.join(repo.collab, name), { recursive: true });
      const calls = name === "slices" ? asking(repo.work) : asking(repo.work).filter(([event]) => event === "pre-invocation");
      for (const [event, input] of calls) assert.equal(loads(event, input), true, `${name}: ${JSON.stringify(input.toolCall)}`);
      for (const [event, input] of others(repo.work)) assert.equal(loads(event, input), false, `${name}: ${JSON.stringify(input.toolCall)}`);
    }
    if (process.getuid() !== 0) {
      const sealed = new Repo();
      fs.mkdirSync(sealed.collab, { mode: 0o000 });
      assert.equal(loads("pre-invocation", payload(sealed.work)), true, "what nobody can read is not known to be empty");
      fs.chmodSync(sealed.collab, 0o755);
    }

    // An isolated review tree has no state of its own, only a note that says where it is.
    const isolated = isolatedTree(plain);
    for (const cwd of [isolated, path.join(isolated, "src")]) assert.equal(loads("pre-invocation", payload(cwd)), true, cwd);
    fs.rmSync(path.join(isolated, ".git/collab-gitdir"));
    assert.equal(loads("pre-invocation", payload(isolated)), false, "without the note");
  });

  test("F-11: a large file is judged within the latency budget (1500 ms, 2000 ms in CI), and so is a long command", () => {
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
      assert.ok(Math.min(...times) < LATENCY_BUDGET_MS, `${call.toolCall.name} ${input.length}: ${times.map(Math.round)} ms (budget ${LATENCY_BUDGET_MS} ms)`);
    }
  });

  test("23: hooks.json runs the script for the events and tools that it handles", () => {
    const { "ahoo-circuit-breaker": hooks, ...rest } = readJson(HOOKS_JSON);
    assert.deepEqual(rest, {});
    const command = (event, timeout) => ({ type: "command", command: `sh ./hooks/breaker-hook.sh ${event}`, timeout });
    assert.deepEqual(hooks, {
      enabled: true,
      PreToolUse: [{ matcher: "^(run_command|edit_file|write_file|swarm)$", hooks: [command("pre-tool-use", 5)] }],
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
      repo.arm();
      assertDenied(command("git push"), /rule=manual/);
      assertDenied(file("checks/a.py"), /rule=manual/);
      assert.match(session.invoke(2, 3, way), /rule=manual/);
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

  test("Neon R2 minor 3: a repository with nothing but collab/sessions is one in which a swarm works", () => {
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

  test("Wave 2 R3 hardening: FRESH-F-01/05, W2-F-N1, R3-F-08/22/27", () => {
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

    // W2-F-N1 & R3-F-22: what moves the hooks of git, and the variables that the scripts rest on
    for (const cmd of [
      `GIT_CONFIG_PARAMETERS="'core.hooksPath=/tmp/x'" git status`,
      `GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/tmp/x ${shipDir}/ship.sh main r.json t b.md`,
      `export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hookspath GIT_CONFIG_VALUE_0=/tmp/x`,
      `git -c core.hooksPath=/tmp/x commit -m x`,
      `GIT_SHALLOW_FILE=/tmp/s ${shipDir}/leak-scan.sh main`,
      `XDG_CONFIG_HOME=/tmp/xdg ${shipDir}/ship.sh main r.json t b.md`,
      `GH_REPO=evil/repo ${shipDir}/ship-gate.sh main r.json`,
    ]) {
      assertDenied(run(repo.work, cmd), undefined, `W2-F-N1/R3-F-22 must deny: ${cmd}`);
    }
    // Benign controls: GIT_CONFIG_GLOBAL=/dev/null, GIT_CONFIG_NOSYSTEM=1, user.useConfigOnly=true
    assertAllowed(run(repo.work, `GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_PARAMETERS="'user.useConfigOnly=true'" git status`));

    // R3-F-27: swarm-coordination scripts with free-text "git push" notes are NOT false-positive blocked
    assertAllowed(run(repo.work, `${coordDir}/record-outcome.sh -N "first git push rejected"`));
    assertAllowed(run(repo.work, `${coordDir}/claim.sh claim w1 "git push notes"`));
  });

  test("Wave 2 final micro-fixes (F1, F2, F3): direct calls of push-gate.py, the options of a shell, and globs", () => {
    const repo = new Repo();
    repo.slice("s-micro", "T3-cross-file");
    const cb = path.join(SCRIPTS, "circuit-breaker.py");
    const pg = path.join(SCRIPTS, "push-gate.py");

    for (const { work } of [repo, new Repo()]) {
      for (const cmd of [`${pg} issue --sha a`, `python3 ${pg} issue --sha a`, "push-gate.py verify"]) assertDenied(run(work, cmd), /^push-gate\.py is no command/, cmd);
      for (const cmd of [`grep -n token ${pg}`, `cat ${pg}`, `python3 -B -m py_compile ${pg}`]) assertAllowed(run(work, cmd), cmd);
    }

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

    assertAllowed(run(repo.work, `rm -rf "$TMPDIR"/*`));
    assertAllowed(run(repo.work, `rm -rf "$TMPDIR"/conf*`));
  });
});

describe("Wave 3 S2 — the lowest tier of a change, what is for the user to say, and denials on record", () => {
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

  const LAUNCH = "run --limit 60 -- claude -p x";
  const LAUNCHER = /^claude-exec\.py is no command: [^]*\nNext: .*claude-run\.sh /;

  test("W3-R16-06: nobody but claude-run.sh starts claude-exec.py, and what is passed on to claude is for the user to say", () => {
    const VARIABLE = /^AHOO_SWARM_PASS_ENV is a decision of the user/;
    const rows = [
      [`claude-exec.py ${LAUNCH}`, LAUNCHER],
      [`python3 ${SCRIPTS}/claude-exec.py ${LAUNCH}`, LAUNCHER],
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
      [`env -u ${CHECKS} bash -c '${SHIP}'`, CHECKS],
      [`env -S '-u ${CHECKS} ${SHIP}'`, CHECKS],
      [`env -S "-u '${CHECKS}' ${SHIP}"`, CHECKS],
      [`env --ignore-environment ${CLEAN} ${SHIP}`, CHECKS],
      [`env --ignore-e ${CLEAN} ${SHIP}`, CHECKS],
      [`env -S '-i ${CLEAN} ${SHIP}'`, CHECKS],
      [`env -iS '${SHIP}'`, CHECKS],
      [`env -i ${CLEAN} bash -c '${SHIP}'`, CHECKS],
      [`env - ${CLEAN} bash -c 'cd . && eval "${SHIP}"'`, CHECKS],
      [`env -i ${CLEAN} nohup bash ${PLUGIN}/skills/pr-delivery/scripts/${SHIP}`, CHECKS],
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
    for (const [what, repo] of Object.entries({ swarm: slicedRepo("T2-localized"), plain: new Repo() })) {
      for (const [line, name] of denied) {
        assertDenied(run(repo.work, line), refused(name), `${what}: ${line}`);
        assertDenied(run(repo.work, line, {}, { direct: ["python3"] }), refused(name), `${what}, without breaker-hook.sh: ${line}`);
      }
      for (const line of allowed) assertAllowed(run(repo.work, line), `${what}: ${line}`);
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

  test("W4-1: the limit for tests is for the user to say, and a refused variable names the script that is about it", () => {
    const LIMIT = "AHOO_SWARM_TEST_LIMIT";
    const RUN = "claude-run.sh implement -p p -o o";
    for (const { work } of [slicedRepo("T2-localized"), new Repo()]) {
      for (const line of [
        `${LIMIT}=1m ${RUN}`, `${LIMIT}= ${SCRIPTS}/${RUN}`, `export ${LIMIT}=1m; ${RUN}`, `${LIMIT}=1m; export ${LIMIT}; ${RUN}`, `unset ${LIMIT}; ${RUN}`,
        `env ${LIMIT}=1m ${RUN}`, `env -u ${LIMIT} ${RUN}`, `env --unset=${LIMIT} ${RUN}`, `bash -c '${LIMIT}=1m ${RUN}'`,
      ]) {
        const refused = run(work, line);
        assertDenied(refused, /^AHOO_SWARM_TEST_LIMIT is a decision of the user[^]*\nNext: claude-run\.sh /, line);
        assert.doesNotMatch(refused.reason, /ship\.sh/, line);
      }
      for (const line of [`echo "$${LIMIT}"`, `grep -rn ${LIMIT} docs`, `env | grep ${LIMIT}`]) assertAllowed(run(work, line), line);

      const passed = run(work, `AHOO_SWARM_PASS_ENV=FOO ${RUN}`);
      assertDenied(passed, /^AHOO_SWARM_PASS_ENV is a decision of the user[^]*\nNext: claude-run\.sh /);
      assert.doesNotMatch(passed.reason, /ship\.sh/);
      assertDenied(run(work, "AHOO_SWARM_SKIP_PUSH_GATE=1 git push"), /^AHOO_SWARM_SKIP_PUSH_GATE is a decision of the user[^]*\nNext: ship\.sh /);
    }
  });

  test("whatever this plugin asks an agent to run is allowed where a swarm works, and so is everyday work", () => {
    const repo = slicedRepo("T2-localized");
    write(path.join(repo.collab, "runs/r-1/prompt.md"), "do it\n");
    const SHIP = `${PLUGIN}/skills/pr-delivery/scripts`;
    const COORDINATE = `${PLUGIN}/skills/swarm-coordination/scripts`;
    const SLICE = ".git/collab/slices/s-1.json";
    const OUT = ".git/collab/runs/r-1";
    const SHA = "a".repeat(40);
    const table = {
      "shipping": [
        `ship.sh --slice ${SLICE} main ${OUT}/receipt.json 'feat: x' body.md`, `${SHIP}/ship.sh --slice ${repo.work}/${SLICE} main r.json t b.md`,
        `bash ${SHIP}/ship.sh main r.json t b.md 2>&1 | tee ${OUT}/ship.log`, `${SHIP}/ship.sh --update 12 --slice ${SLICE} --force-with-lease main r.json`,
        `SHIP=${SHIP}/ship.sh; "$SHIP" --slice "$(git rev-parse --git-common-dir)/collab/slices/s-1.json" main r.json t b.md`,
        `AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1 ${SHIP}/ship.sh main r.json t b.md`, `ship-gate.sh --slice ${SLICE} main r.json`,
        `${SHIP}/ship-gate.sh --local-only --slice ${SLICE} main r.json`, `${SHIP}/leak-scan.sh main`,
      ],
      "runs": [
        `claude-run.sh implement -B feat/sample -S s-1 -l ${SLICE} -C . -p ${OUT}/prompt.md -o ${OUT}`,
        `${SCRIPTS}/claude-run.sh review -l ${repo.work}/${SLICE} -M main -p ${OUT}/prompt.md -o ${OUT}`,
        `bash ${SCRIPTS}/claude-run.sh architect -l "$(git rev-parse --git-common-dir)/collab/slices/s-1.json" -p p.md -o ${OUT}`,
        `${SCRIPTS}/doctor.sh`, `${SCRIPTS}/review-tree.sh create main ${OUT}/tree`, `${SCRIPTS}/eval-replay.sh list`, "claude --version",
      ],
      "circuit-breaker.py": [
        "status --open", `slice-init --file ${SLICE} --slice-id s-1 --tier T2-localized`, "slice-init --force --requires-architect", "active-slice --branch feat/sample",
        `record-critic --model gemini-4-neon-high --verdict approved --open-blocking 0 --report ${OUT}/critic.md --base main`,
        "main-broken arm --base main --sha abc1234 --symptom 'git push fails' --owner lane-1", "main-broken clear --reason 'mended it'",
        "test --gate unit --slice s-1", "test -- npm test", "test --merged --base origin/main --gate unit", `push-token verify --sha ${SHA}`, "push-token prune",
        "install-hooks", "install-hooks --cwd .", "binding --base main", `gate --slice-file ${SLICE}`, `approval --receipt ${OUT}/receipt.json --slice-file ${SLICE}`,
        "evidence --base main", 'pre-push --remote "$1" --url "$2"', "arm --scope branch:feat/x --action implement --reason x",
      ].flatMap((args) => [`${CB} ${args}`, `python3 -B -I -S ${CB} ${args}`, `CB=${CB}; python3 "$CB" ${args}`]),
      "coordination": [
        "reconcile.sh main", "kpi.sh --global", "retro.sh --strict", "sync-outcomes.sh --refresh main", 'record-outcome.sh -N "first git push rejected"',
        "claim.sh claim core lane-1",
      ].flatMap((line) => [line, `${COORDINATE}/${line}`, `bash ${COORDINATE}/${line}`]),
      "tests and checks": [
        `GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_PARAMETERS="'user.useConfigOnly=true'" npm test`, "node --test scripts/test", "npm run build && npm run check",
        "GIT_CONFIG_GLOBAL=/dev/null npm test", `python3 -B -m py_compile ${HOOK_PY}`, `python3 -m py_compile ${SCRIPTS}/push-gate.py ${SCRIPTS}/claude-exec.py`,
        `bash -n ${SHIP}/ship.sh && sh -n ${HOOK_SH}`, "HOME=/tmp/h pytest -q", `python3 -c 'print("collab/slices")'`, "echo $HOME; env | sort",
      ],
      "reading the state": [
        `cat ${SLICE} | jq .`, `jq -r .tier < ${SLICE}`, "ls -la .git/collab/breakers", "grep -rn trip .git/collab/telemetry", `python3 -m json.tool ${SLICE}`,
        "tail -n 5 .git/collab/telemetry/runs.jsonl", "find .git/collab -name '*.json'", "sed -n 1,5p .git/config", "cat .git/hooks/pre-push ~/.gitconfig",
        'cat "$(git rev-parse --git-common-dir)/collab/slices/s-1.json"', `diff ${SLICE} copy.json`, `[ -f ${SLICE} ] && echo there`,
        `for f in .git/collab/slices/*.json; do jq .tier "$f"; done`, `grep -n token ${SCRIPTS}/push-gate.py`, "wc -l .git/collab/evidence/*",
      ],
      "writing what is ours": [
        `echo hi >${OUT}/notes.md`, "mkdir -p .git/collab/runs/r-2", `cat ${SLICE} >${OUT}/slice.json`, `rm -rf ${OUT}`, `tee ${OUT}/log <a.txt`, `cp a.md ${OUT}/a.md`,
        `cat <<'EOF' >${OUT}/prompt.md\ngit push; it's rm -rf .git/collab/breakers\nEOF`,
      ],
      "git": [
        "git status", "git diff --stat main...HEAD", "git log --oneline -5", "git fetch origin main", "git stash push -m 'before git push'", 'git commit -m "git push"',
        `git commit -m "$(cat <<'EOF'\nfix: don't git push\nEOF\n)"`, "git remote set-head origin -a", "git remote set-head origin --auto", "git push --help", "git push -h",
        "git config --get core.hooksPath", "git config --list", "git config user.name x", "git rev-parse --git-path hooks/pre-push", "git add -A && git commit -qm x",
        "git worktree add ../w feat/w", "git symbolic-ref refs/remotes/origin/HEAD", "git replace -l", "git ls-remote origin refs/heads/main", "git merge-tree main HEAD",
        "git branch -D old", "git checkout -b feat/push", "git rebase origin/main",
      ],
    };
    for (const [what, lines] of Object.entries(table)) for (const line of lines) assertAllowed(run(repo.work, line), `${what}: ${line}`);
    // The control: an own script may write that state, but nobody may send its output there.
    for (const line of [`ship.sh main r t b >${SLICE}`, `${CB} status >>.git/collab/breakers/x.json`, `cat a.json >|${SLICE}`, `npm test &>${SLICE}`]) {
      assertDenied(run(repo.work, line), /^PROTECTED_STATE target=collab\/(?:slices|breakers)\n/, line);
    }
  });
});

describe("Wave 4 PR 4: what stands in front of a command (F-03)", () => {
  const FLAGS = "override --scope repo --reason x";

  test("F-03: a launcher hides neither an override nor install-hooks --force from the user", () => {
    const { work } = slicedRepo("T2-localized");
    const none = mkdir("no repo at all");
    const lines = [
      `uv run circuit-breaker.py ${FLAGS}`, `uv run --no-project --with rich -p 3.12 -- python3 circuit-breaker.py ${FLAGS}`, `uv --directory src run ${CB} ${FLAGS}`,
      `echo x | xargs circuit-breaker.py ${FLAGS}`, `echo x | xargs -0 -n 1 -I {} circuit-breaker.py ${FLAGS}`, `echo x | xargs -0n1 python3 ${CB} ${FLAGS}`,
      `poetry run circuit-breaker.py ${FLAGS}`, `poetry -C . run python3 ${CB} ${FLAGS}`,
      "npx circuit-breaker.py install-hooks --force", "npx --yes -p tool -- circuit-breaker.py install-hooks -f",
      `stdbuf -oL -e 0 circuit-breaker.py ${FLAGS}`, `caffeinate -i -t 5 -w 123 circuit-breaker.py ${FLAGS}`, `setsid -w circuit-breaker.py ${FLAGS}`,
      `nohup caffeinate -dims uv run circuit-breaker.py ${FLAGS} &`,
      // Launchers that the hook does not know: the script and what it is to do stand there all the same.
      `pipx run circuit-breaker.py ${FLAGS}`, `find . -name x -exec ${CB} ${FLAGS} \\;`, `CB=${CB}; pnpm exec "$CB" ${FLAGS}`,
      "doas /p/Circuit-Breaker.py install-hooks --cwd . --force", `find . -name pytest -exec ${CB} ${FLAGS} \\;`,
    ];
    for (const line of lines) for (const cwd of [work, none]) assertDecision(run(cwd, line), "force_ask", /explicit confirmation/, `${cwd}: ${line}`);

    const PRIVATE = /for the scripts alone|^Only ship-gate\.sh issues push tokens/;
    for (const line of [
      `uv run ${CB} preflight --role review --ticket t --receipt r`, `echo x | xargs ${CB} record --ticket t --subject s --receipt r`,
      "pipx run circuit-breaker.py doctor-passed --trip-seq 1", "pnpm exec circuit-breaker.py push-token issue --sha a",
      `find . -name x -exec ${CB} preflight --role review \\;`,
    ]) {
      assertDenied(run(work, line), PRIVATE, line);
    }
  });

  test("F-03: nor a raw push or a write to the state, and what only names the script stays allowed", () => {
    const { work } = slicedRepo("T2-localized");
    const none = mkdir("no repo at all");
    const pushes = [
      "echo x | xargs git push", "xargs -a refs -n 1 git push origin", "xargs --max-args 1 git push origin", "uv run git push", "uv run --env-file .env git push", "poetry run git push",
      "npx git push", "stdbuf -oL git push", "stdbuf --output L git push", "caffeinate -i git push", "caffeinate -w 123 git push", "setsid git push", "setsid -w git push",
    ];
    for (const line of pushes) assertPushGate(run(work, line), line);
    for (const line of [`uv run --directory ${work} git push`, `poetry -C ${work} run git push`]) assertPushGate(run(none, line), line);
    assertDenied(run(new Repo().arm().work, "echo x | xargs git push"), /^CIRCUIT_BREAKER_OPEN scope=branch:feat\/sample /);

    for (const line of [
      "ls x | xargs rm -rf .git/collab/breakers", "echo x | xargs sh -c 'rm -rf .git/collab/breakers'", "caffeinate -i rm -rf .git/collab/breakers",
    ]) {
      assertDenied(run(work, line), /^PROTECTED_STATE target=collab\/breakers\n/, line);
    }

    for (const line of [
      "grep override circuit-breaker.py", `echo circuit-breaker.py ${FLAGS}`, "git ls-files | xargs grep -n override circuit-breaker.py", "echo x | xargs cat .git/collab/slices/s-1.json",
      "ls src | xargs -n 1 echo git push", "echo git push | xargs -0", "caffeinate -t 5", "stdbuf -oL npm test", "uv sync", "uv pip install run", "uv run pytest -q", "poetry install",
      "poetry run pytest -q tests/circuit-breaker.py", "npx prettier --write src", "python3 -m unittest tests/circuit-breaker.py", "git add scripts/circuit-breaker.py docs/override.md",
      `uv run ${CB} status --open`, "npx circuit-breaker.py install-hooks",
      // A script that is tested is not started, whatever the tests are called.
      "pytest tests/circuit-breaker.py -k override", "python3 -m pytest tests/circuit-breaker.py -k override", "uv run pytest tests/circuit-breaker.py -k override",
      "python3 -m unittest tests/circuit-breaker.py -k override", "node --test tests/circuit-breaker.py override", "npx jest tests/circuit-breaker.py -t override",
      "pnpm exec vitest run tests/circuit-breaker.py -t override",
    ]) {
      assertAllowed(run(work, line), line);
    }
  });
});
