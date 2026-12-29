import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import {
  git, write, py, blockers, Repo, PASS, RED, assertGuard, slicedRepo, recordCritic,
} from "./lib/claude-swarm-breaker-helpers.mjs";

describe("Wave 3 round 1: whose work a commit is, and when a design is asked for", () => {
  const shas = (heads) => heads.map((head) => head.sha);
  const switchTo = (repo, branch, ...more) => {
    git(repo.work, "checkout", "-q", ...more, branch);
    repo.branch = branch;
  };

  test("F1: neither the base of a contract nor a raw or made-up -M lets a new branch go", () => {
    const evasions = {
      "--base-sha of HEAD": (repo, head) => ({ init: ["--base-sha", head] }),
      "-M <sha of HEAD>": (repo, head) => ({ base: head }),
      "-M HEAD": () => ({ base: "HEAD" }),
      "-M tmp": (repo) => (git(repo.work, "branch", "tmp"), { base: "tmp" }),
      "-M tmp, beside an origin": (repo) => {
        git(repo.work, "update-ref", "refs/remotes/origin/main", "main");
        git(repo.work, "branch", "tmp");
        return { base: "tmp" };
      },
      "-M release/tmp, which sounds like a base": (repo) => (git(repo.work, "branch", "release/tmp"), { base: "release/tmp" }),
      "-M tmp, which follows this very branch": (repo) => {
        git(repo.work, "update-ref", "refs/remotes/origin/main", "main");
        git(repo.work, "update-ref", "refs/remotes/origin/feat/sample", "HEAD");
        git(repo.work, "config", "remote.origin.url", "nowhere");
        git(repo.work, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*");
        git(repo.work, "branch", "tmp");
        git(repo.work, "branch", "-q", "--set-upstream-to=origin/feat/sample", "tmp");
        return { base: "tmp" };
      },
    };
    for (const [name, evade] of Object.entries(evasions)) {
      const repo = new Repo();
      repo.commit({ "src/app.py": "x = 1\n" });
      const head = git(repo.work, "rev-parse", "HEAD");
      const { init = [], base } = evade(repo, head);
      const made = repo.cb(["slice-init", "--id", "s-1", "--tier", "T4-high-risk", "--allowed", "src/**", "--gate", "unit=true", ...init]);
      assert.equal(made.status, 0, `${name}: ${made.stderr}`);
      assert.equal(repo.run("architect", { base }).code, 0, name);
      assert.deepEqual([shas(repo.state().heads), repo.state().fork_heads], [[head], []], name);

      switchTo(repo, "feat/evade", "-b");
      const unbuilt = repo.cb(["gate"]);
      assert.equal(unbuilt.status, 75, `${name}: ${unbuilt.stdout}${unbuilt.stderr}`);
      assert.match(unbuilt.stdout, /rule=missing_contract .*slice=s-1 /, name);

      switchTo(repo, "feat/sample");
      assert.equal(repo.cb(["arm", "--scope", "branch:feat/sample", "--action", "architect", "--reason", "stop"]).status, 0);
      switchTo(repo, "feat/evade");
      const stopped = repo.cb(["gate"]);
      assert.equal(stopped.status, 75, `${name}: ${stopped.stdout}${stopped.stderr}`);
      assert.match(stopped.stdout, /^HOLD: circuit breaker is OPEN\nCIRCUIT_BREAKER_OPEN scope=branch:feat\/sample /, name);
    }

    // A base that is named only behind the first commit is not noted down, and one that is no object id is refused.
    const repo = new Repo();
    repo.commit({ "src/app.py": "x = 1\n" });
    const init = (sha) => repo.cb(["slice-init", "--force", "--id", "s-1", "--tier", "T4-high-risk", "--allowed", "src/**", "--gate", "unit=true", ...sha]);
    assert.equal(init([]).status, 0);
    assert.equal(repo.run("architect").code, 0);
    assert.equal(init(["--base-sha", git(repo.work, "rev-parse", "HEAD")]).status, 0);
    assert.equal(repo.preflight("implement").code, 0);
    assert.equal("base_sha" in repo.state().slices["s-1"], false);
    for (const wrong of ["HEAD", "main", "abc123"]) {
      const refused = init(["--base-sha", wrong]);
      assert.deepEqual([refused.status, refused.stderr], [64, "ERROR: --base-sha must be a full object id\n"], wrong);
    }
  });

  test("F1: a base that a remote-tracking branch confirms is still one that work was only cut from", () => {
    for (const [base, remote, isFork] of [
      ["origin/feat/sample", true, true],
      ["feat/sample", true, true],
      ["feat/sample", false, false],
    ]) {
      const repo = new Repo();
      repo.commit({ "src/app.py": "x = 1\n" });
      const head = git(repo.work, "rev-parse", "HEAD");
      git(repo.work, "update-ref", "refs/remotes/origin/main", "main");
      if (remote) git(repo.work, "update-ref", "refs/remotes/origin/feat/sample", "HEAD");
      switchTo(repo, "feat/child", "-b");
      repo.slice("s-child", "T3-cross-file");
      assert.equal(repo.implement({ base }).code, 0);
      const { heads, fork_heads } = repo.state();
      assert.deepEqual([shas(heads), shas(fork_heads)], isFork ? [[], [head]] : [[head], []], `${base}, remote: ${remote}`);
    }
  });

  test("W3-N4: a commit without a time is older than one that has a time, and not its copy", () => {
    const repo = new Repo("feat/old");
    repo.slice("s-old", "T2-localized");
    const start = git(repo.work, "rev-parse", "HEAD");
    repo.commit({ "src/app.py": "x = 1\n" });
    repo.tripRound3();
    const old = repo.state();
    const [head] = old.heads;
    assert.equal(head.sha, git(repo.work, "rev-parse", "HEAD"));
    // As an earlier version has noted it down, beside a commit that this branch was cut from.
    const { first_seen_ns, ...untimed } = head;
    write(repo.scopeFile(), JSON.stringify({ ...old, heads: [untimed], fork_heads: [{ sha: start, tree: "", patch_id: "" }] }));

    switchTo(repo, "feat/new", "-b");
    assert.equal(repo.test(...PASS).status, 0);
    write(repo.scopeFile(), JSON.stringify({ ...repo.state(), heads: [{ ...untimed, first_seen_ns: 1 }], fork_heads: [] }));
    const held = repo.cb(["gate"]);
    assert.equal(held.status, 75, held.stdout + held.stderr);
    assert.match(held.stdout, /^HOLD: circuit breaker is OPEN\nCIRCUIT_BREAKER_OPEN scope=branch:feat\/old /);
  });

  test("W3-N4: whoever sees a stacked branch first, the commit that it was cut from stays the work of its parent", () => {
    const GUARD = { rule: "tier_routing", required_action: "implement" };
    const observers = {
      "an edit that a hook denies": (repo) => {
        repo.slice("s-3", "T3-cross-file");
        py("out(cb.record_guard_touch(sys.argv[1], sys.argv[2], {'slice_id': 's-3', 'tier': 'T3-cross-file'}))", [repo.git, repo.branch]);
      },
      "a test that a hook sees": (repo) => py("out(cb.record_hook_test_result(sys.argv[1], sys.argv[2], sys.argv[3], True))", [repo.git, repo.branch, repo.work]),
      "a test of the breaker itself": (repo) => assert.equal(repo.test(...RED).status, 3),
      "a shell that writes past the guard": (repo) =>
        py("out(cb.record_shell_write_bypass(sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4]), None, None, ['src/app.py']))", [
          repo.git, repo.branch, repo.work, JSON.stringify(GUARD),
        ]),
      "a critic that objects": (repo) => {
        const r = recordCritic(repo, { verdict: "changes_requested", openBlocking: 1 });
        assert.equal(r.status, 0, r.stderr);
      },
    };
    const arm = (repo) => assert.equal(repo.cb(["arm", "--scope", `branch:${repo.branch}`, "--action", "architect", "--reason", "stop"]).status, 0);
    for (const [name, see] of Object.entries(observers)) {
      // The child has no commit of its own yet, and the parent has no state: only the reflogs know whose commit this is.
      const stacked = new Repo("feat/parent");
      stacked.commit({ "src/app.py": "x = 1\n" });
      const head = git(stacked.work, "rev-parse", "HEAD");
      switchTo(stacked, "feat/child", "-b");
      see(stacked);
      assert.deepEqual([shas(stacked.state().heads), shas(stacked.state().fork_heads)], [[], [head]], name);
      arm(stacked);
      assert.equal(stacked.cb(["gate"]).status, 75, `${name}: the child itself is held`);
      switchTo(stacked, "feat/parent");
      stacked.slice("s-parent", "T2-localized");
      const free = stacked.cb(["gate"]);
      assert.equal(free.status, 0, `${name}: ${free.stdout}${free.stderr}`);

      // What the child has built since goes with it to any other name.
      switchTo(stacked, "feat/child");
      stacked.commit({ "src/child.py": "1\n" });
      assert.equal(stacked.test(...PASS).status, 0);
      switchTo(stacked, "feat/grandchild", "-b");
      assert.match(stacked.cb(["gate"]).stdout, /^HOLD: circuit breaker is OPEN\nCIRCUIT_BREAKER_OPEN scope=branch:feat\/child /, name);

      // The same commit on the branch that has made it, although another one was made of it in time.
      const solo = new Repo("feat/solo");
      solo.commit({ "src/app.py": "x = 1\n" });
      git(solo.work, "branch", "feat/evade");
      see(solo);
      assert.deepEqual(
        [shas(solo.state().heads), solo.state().fork_heads], [[git(solo.work, "rev-parse", "HEAD")], []], `${name}, on the branch that made it`,
      );
      arm(solo);
      switchTo(solo, "feat/evade");
      assert.equal(solo.cb(["gate"]).status, 75, `${name}: a branch that was made in time`);
    }
  });

  test("F2: what a change says asks for a design before the implement run, and not behind it", () => {
    const many = Object.fromEntries(Array.from({ length: 8 }, (_, i) => [`src/m${i}.py`, "1\n"]));
    for (const [tier, more] of [["T3-cross-file", {}], ["T2-localized", many]]) {
      const repo = new Repo();
      repo.slice("s-1", tier, { allowed_paths: ["src/**"], routed: false });
      const run = repo.preflight("implement");
      assert.equal(run.code, 0, run.stderr);
      repo.commit({ "src/auth/token.py": "1\n", "src/app.py": "x = 1\n", ...more });
      assert.equal(repo.record(run).code, 0, run.stderr);
      assert.equal(repo.state().slices["s-1"].routed, "implement");
      assert.equal(repo.test(...PASS).status, 0);
      const reviewed = repo.preflight("review");
      assert.equal(reviewed.code, 0, `${tier}: ${reviewed.stderr}`);
      const held = repo.cb(["gate"]);
      assert.equal(held.status, 0, `${tier}: ${held.stdout}${held.stderr}`);

      // Neither does a contract that names the surface by now, but one that asks for a design by itself does.
      repo.slice("s-1", tier, { allowed_paths: ["src/**", "src/auth/**"], routed: false });
      assert.equal(repo.preflight("review").code, 0, tier);
      repo.slice("s-1", tier, { allowed_paths: ["src/**"], requires_architect: true, routed: false });
      assertGuard(repo.preflight("review"), "architect_routing", "architect");
      assert.equal(repo.cb(["gate"]).status, 75, tier);
    }

    // The same change in front of the implement run.
    const early = slicedRepo("T3-cross-file", { "src/auth/token.py": "1\n", "src/app.py": "x = 1\n" }, { allowed_paths: ["src/**"] });
    for (const role of ["implement", "review"]) assertGuard(early.preflight(role), "architect_routing", "architect");
  });

  const headOf = (repo) => git(repo.work, "rev-parse", "HEAD");
  /** [the commits that are the work of the branch, those that it was only cut from]. */
  const seenOn = (repo) => [shas(repo.state().heads), shas(repo.state().fork_heads)];
  const assertPasses = (repo, args, what) => {
    const { status, stdout, stderr } = repo.cb(args);
    assert.equal(status, 0, `${what}: ${stdout}${stderr}`);
  };
  const assertReviewed = (repo, what) => {
    const run = repo.preflight("review");
    assert.equal(run.code, 0, `${what}: ${run.stderr}`);
  };
  /** The gate holds this branch because of the open breaker of feat/b. */
  const assertStoppedByB = (repo, what) => {
    const held = repo.cb(["gate"]);
    assert.equal(held.status, 75, `${what}: ${held.stdout}${held.stderr}`);
    assert.match(held.stdout, /^HOLD: circuit breaker is OPEN\nCIRCUIT_BREAKER_OPEN scope=branch:feat\/b /, what);
  };
  /** Neither a review nor the gate lets this branch go without the contract of `slice`. */
  const assertMisses = (repo, slice, what) => {
    const refused = repo.preflight("review");
    assert.equal(refused.code, 76, `${what}: ${refused.stderr}`);
    assertGuard(refused, "missing_contract", "restore_slice");
    assert.match(refused.stderr, new RegExp(`rule=missing_contract .*slice=${slice} `), what);
    const held = repo.cb(["gate"]);
    assert.equal(held.status, 75, `${what}: ${held.stdout}${held.stderr}`);
    assert.match(held.stdout, new RegExp(`rule=missing_contract .*slice=${slice} `), what);
  };

  test("F6: what a review has stopped in the commit that a branch was cut from goes on with that branch, and not back to its parent", () => {
    const stops = {
      escalate_architecture: (repo) => repo.review(blockers(1), { verdict: "escalate_architecture" }),
      round2_no_progress: (repo) => [blockers(2), blockers(2, "C")].map((found) => repo.review(found)).at(-1),
      round3_non_convergence: (repo) => [6, 3, 2].map((n) => repo.review(blockers(n))).at(-1),
    };
    for (const recorded of [true, false]) {
      for (const [rule, stop] of Object.entries(stops)) {
        const what = `${rule}, recorded: ${recorded}`;
        const repo = new Repo("feat/a");
        repo.slice("s-a", "T2-localized");
        repo.commit({ "src/app.py": "x = 1\n" });
        const c = headOf(repo);
        if (recorded) assertPasses(repo, ["test", "--", ...PASS], what);

        switchTo(repo, "feat/b", "-b");
        repo.slice("s-b", "T2-localized");
        const tripped = stop(repo);
        assert.deepEqual([tripped.code, tripped.cb.rule], [76, rule], what);
        assert.deepEqual(seenOn(repo), recorded ? [[], [c]] : [[c], []], what);
        const said = () => repo.state("branch:feat/b").breaker.reviewed?.sha;
        assert.equal(said(), recorded ? c : undefined, what);

        switchTo(repo, "feat/c", "-b");
        repo.slice("s-c", "T2-localized");
        repo.commit({ "src/c.py": "c = 1\n" });

        const assertSplit = (now) => {
          switchTo(repo, "feat/c");
          const refused = repo.preflight("review");
          assert.deepEqual([refused.code, refused.cb.rule], [76, now], `${what}, now ${now}`);
          assertStoppedByB(repo, `${what}, now ${now}`);
          switchTo(repo, "feat/a");
          assertPasses(repo, ["gate"], `${what}, now ${now}`);
          assertPasses(repo, ["test", "--", ...PASS], `${what}, now ${now}`);
          assert.deepEqual(seenOn(repo), [[c], []], `${what}, now ${now}`);
          assertPasses(repo, ["gate"], `${what}, now ${now}, tested`);
          assertReviewed(repo, `${what}, now ${now}`);
        };
        assertSplit(rule);
        // Who tightens a breaker does not take back what it was opened for.
        assertPasses(repo, ["arm", "--scope", "branch:feat/b", "--action", "architect", "--reason", "stop"], what);
        assert.equal(said(), recorded ? c : undefined, `${what}, armed`);
        assertSplit("manual");
      }
    }
  });

  test("F6: a branch does not get rid of what a review has stopped by recording that commit as its own", () => {
    const repo = new Repo("feat/a");
    repo.commit({ "src/app.py": "x = 1\n" });
    const c = headOf(repo);
    switchTo(repo, "feat/b", "-b");
    repo.slice("s-b", "T2-localized");
    assert.equal(repo.run("architect").code, 0);
    assert.deepEqual(seenOn(repo), [[], [c]]);
    repo.tripRound3();
    assert.equal(repo.state().breaker.reviewed.sha, c);

    switchTo(repo, "feat/c", "-b");
    repo.slice("s-c", "T2-localized");
    assert.equal(repo.implement().code, 0);
    assert.deepEqual(seenOn(repo), [[c], []]);
    assertStoppedByB(repo, "feat/c has only recorded it");

    // What nobody can read is no reason to let go of it either.
    switchTo(repo, "feat/b");
    const state = repo.state();
    const file = repo.scopeFile();
    for (const reviewed of ["x", {}, { sha: 1 }]) {
      write(file, JSON.stringify({ ...state, breaker: { ...state.breaker, reviewed } }));
      assert.equal(repo.preflight("review").cb.rule, "state_corrupt", JSON.stringify(reviewed));
    }
  });

  test("F6: implement_stall is about the commit when a review has tripped it, and about the run when that has failed", () => {
    const c = "c".repeat(40);
    const body = [
      "def state():",
      "    st = cb._new_scope_state('branch:feat/b')",
      "    st['fork_heads'] = [{'sha': sys.argv[1], 'tree': '', 'patch_id': '', 'first_seen_ns': 1}]",
      "    st['implement']['stalls'] = 2",
      "    return st",
      "log = lambda *_: None",
      "review = {'verdict': 'changes_requested', 'blockers': [{'id': 'B1', 'file': 'src/app.py'}], 'receipt': None}",
      "judged = state()",
      "judged['rounds'] = [{'subject': 't', 'reviews': {'s': review}}]",
      "by_review = cb._judge_round(judged, None, review, log, head_sha=sys.argv[1])",
      "failed = state()",
      "receipt = {'status': 'error', 'session_cost_usd': 1}",
      "by_run = cb._record_implement(failed, None, receipt, 'receipt.json', False, log, head_sha=sys.argv[1])",
      "said = lambda b: [b['rule'], b['head_sha'], (b.get('reviewed') or {}).get('sha')]",
      "out([[by_review, *said(judged['breaker'])], [by_run, *said(failed['breaker'])]])",
    ].join("\n");
    assert.deepEqual(py(body, [c]), [[true, "implement_stall", c, c], [true, "implement_stall", c, null]]);
  });

  test("F6: without reflogs a parent is let go only for a commit that it has recorded first", () => {
    for (const recorded of [true, false]) {
      const repo = new Repo("main");
      git(repo.work, "config", "core.logAllRefUpdates", "false");
      switchTo(repo, "feat/a", "-b");
      repo.slice("s-a", "T2-localized");
      repo.commit({ "src/app.py": "x = 1\n" });
      if (recorded) assertPasses(repo, ["test", "--", ...PASS], "recorded");
      switchTo(repo, "feat/b", "-b");
      assert.equal(fs.existsSync(path.join(repo.git, "logs/refs/heads/feat")), false, "there are no reflogs");
      repo.slice("s-b", "T2-localized");
      assert.equal(repo.review(blockers(1), { verdict: "escalate_architecture" }).code, 76);
      switchTo(repo, "feat/a");
      if (recorded) assertPasses(repo, ["gate"], "recorded first");
      else assertStoppedByB(repo, "nobody can tell whose commit it is");
    }
  });

  test("F6: a commit that a child has recorded first stays the work of the parent that has made it", () => {
    /** feat/parent has made a commit and recorded nothing, and feat/child was cut there and has an implement run. */
    const stacked = () => {
      const repo = new Repo("feat/parent");
      repo.slice("s-parent", "T2-localized");
      repo.commit({ "src/app.py": "x = 1\n" });
      const c = headOf(repo);
      switchTo(repo, "feat/child", "-b");
      repo.slice("s-child", "T3-cross-file");
      assert.equal(repo.implement().code, 0);
      assert.deepEqual(seenOn(repo), [[c], []]);
      return [repo, c];
    };

    const [repo, c] = stacked();
    switchTo(repo, "feat/parent");
    assert.equal(repo.state(), undefined, "nobody has recorded anything of the parent");
    assertPasses(repo, ["gate"], "before the parent has recorded anything");
    assertReviewed(repo, "before the parent has recorded anything");
    assertPasses(repo, ["test", "--", ...PASS], "the parent");
    assert.deepEqual(seenOn(repo), [[c], []]);
    assertPasses(repo, ["gate"], "the parent has recorded it as well");
    assertReviewed(repo, "the parent has recorded it as well");

    // What the child has made itself brings its contract along.
    switchTo(repo, "feat/child");
    repo.commit({ "src/child.py": "1\n" });
    const c2 = headOf(repo);
    assertPasses(repo, ["test", "--", ...PASS], "the child");
    assert.deepEqual(seenOn(repo), [[c, c2], []]);
    switchTo(repo, "feat/parent");
    git(repo.work, "cherry-pick", c2);
    assertMisses(repo, "s-child", "a commit of the child was taken back");

    // A rebase makes another commit of it, and the reflog still tells who has made the first one.
    const [moved] = stacked();
    switchTo(moved, "main");
    moved.commit({ "docs/main.md": "main has moved\n" });
    switchTo(moved, "feat/parent");
    git(moved.work, "rebase", "-q", "main");
    assertPasses(moved, ["gate"], "rebased, before anything was recorded");
    assertPasses(moved, ["test", "--", ...PASS], "rebased");
    assert.deepEqual(seenOn(moved), [[headOf(moved)], []]);
    assertPasses(moved, ["gate"], "rebased and recorded");
    assertReviewed(moved, "rebased and recorded");

    // The other way round nothing has changed: a child carries what its parent has promised.
    const forward = new Repo("feat/parent");
    forward.commit({ "src/app.py": "x = 1\n" });
    forward.slice("s-parent", "T3-cross-file");
    assert.equal(forward.run("architect").code, 0);
    switchTo(forward, "feat/child", "-b");
    forward.slice("s-child", "T2-localized");
    forward.commit({ "src/child.py": "1\n" });
    assertMisses(forward, "s-parent", "a child on top of its parent");
  });

  test("F6: no reflog that was moved, copied or fast-forwarded makes a commit the work of another branch", () => {
    const evasions = {
      "a new name, and the old one made anew": (repo) => {
        git(repo.work, "branch", "-m", "feat/solo", "feat/evade");
        git(repo.work, "branch", "feat/solo");
        repo.branch = "feat/evade";
      },
      "a copy with its reflog": (repo) => {
        git(repo.work, "branch", "-c", "feat/solo", "feat/evade");
        switchTo(repo, "feat/evade");
      },
      "a rebase onto it": (repo) => {
        switchTo(repo, "main");
        switchTo(repo, "feat/evade", "-b");
        git(repo.work, "rebase", "-q", "feat/solo");
      },
      "a cherry-pick that only moves the branch": (repo) => {
        switchTo(repo, "main");
        switchTo(repo, "feat/evade", "-b");
        git(repo.work, "cherry-pick", "--ff", "feat/solo");
      },
    };
    for (const detached of [false, true]) {
      for (const [name, evade] of Object.entries(evasions)) {
        const what = `${name}, made on a detached HEAD: ${detached}`;
        const repo = new Repo("main");
        if (detached) git(repo.work, "checkout", "-q", "--detach");
        else switchTo(repo, "feat/solo", "-b");
        repo.commit({ "src/app.py": "x = 1\n" });
        if (detached) switchTo(repo, "feat/solo", "-b");
        const c = headOf(repo);
        repo.slice("s-solo", "T3-cross-file");
        assert.equal(repo.run("architect").code, 0, what);
        assert.deepEqual(seenOn(repo), [[c], []], what);

        evade(repo);
        assert.deepEqual([git(repo.work, "branch", "--show-current"), headOf(repo)], ["feat/evade", c], what);
        repo.slice("s-evade", "T1-trivial");
        assertMisses(repo, "s-solo", what);
        assert.deepEqual(seenOn(repo), [[], [c]], `${what}: it stays the work of feat/solo`);
      }
    }
  });

  const now = () => Math.floor(Date.now() / 1000);
  /** git with a clock of its own, which it writes into commits and reflogs. What happens in one second does so in every run. */
  const gitAt = (repo, seconds, args, env = {}) =>
    execFileSync("git", ["-C", repo.work, "-c", "user.name=t", "-c", "user.email=t@t", ...args], {
      encoding: "utf8",
      env: { ...process.env, GIT_COMMITTER_DATE: `@${seconds} +0000`, ...env },
      stdio: ["ignore", "pipe", "pipe"],
    });
  /** A rebase onto main that picks nothing but `c`, which is on top of main already: so it only lands there. */
  const rebaseTo = (repo, seconds, c) =>
    gitAt(repo, seconds, ["rebase", "-q", "-i", "main"], { GIT_SEQUENCE_EDITOR: `f() { echo "pick ${c}" >"$1"; }; f` });
  /** What the reflog of a branch says of its last change. */
  const lastChange = (repo, branch) => git(repo.work, "reflog", "show", "-n", "1", "--format=%gs", `refs/heads/${branch}`, "--");
  /** feat/solo, created in one second with its commit, which was made on a detached HEAD: no branch has a reflog of that. */
  const foundling = () => {
    const [repo, second] = [new Repo("main"), now()];
    git(repo.work, "checkout", "-q", "--detach");
    repo.edit({ "src/app.py": "x = 1\n" });
    gitAt(repo, second, ["commit", "-qam", "change"]);
    gitAt(repo, second, ["checkout", "-qb", "feat/solo"]);
    repo.branch = "feat/solo";
    return [repo, second, headOf(repo)];
  };

  test("F-NEON-1: what a line of a reflog says of who has made a commit", () => {
    const [sha, other] = ["a".repeat(40), "b".repeat(40)];
    const rows = [
      ["commit: change", true],
      ["commit (initial): change", true],
      ["commit (amend): change", true],
      ["commit (merge): change", true],
      ['revert: Revert "change"', true],
      ["am: change", true],
      ["merge feat/x: Merge made by the 'ort' strategy.", true],
      [`rebase (finish): refs/heads/feat/x onto ${other}`, true],
      ["cherry-pick: change", false],
      ["cherry-pick: fast-forward", false],
      ["commit (cherry-pick): change", false],
      ["merge feat/x: Fast-forward", false],
      ["pull: Fast-forward", false],
      [`rebase (finish): refs/heads/feat/x onto ${sha}`, false],
      [`pull --rebase (finish): refs/heads/feat/x onto ${sha}`, false],
      ["branch: Created from HEAD", false],
      ["branch: Reset to feat/x", false],
      ["reset: moving to feat/x", false],
      ["", false],
    ];
    const body = "out([[m, cb._is_making(m, sys.argv[2])] for m in json.loads(sys.argv[1])])";
    assert.deepEqual(py(body, [JSON.stringify(rows.map(([message]) => message)), sha]), rows);
  });

  test("F-NEON-1: neither a cherry-pick in the same second nor a rebase that lands there again makes a commit the work of another branch", () => {
    const evasions = {
      "a cherry-pick in the same second": [/^cherry-pick: change$/, (repo, second) => {
        gitAt(repo, second, ["checkout", "-qb", "feat/evade", "main"]);
        gitAt(repo, second, ["cherry-pick", "feat/solo"]);
      }],
      "a rebase that drops what was built on top of it": [/^rebase \(finish\): refs\/heads\/feat\/evade onto /, (repo, second, c) => {
        gitAt(repo, second, ["checkout", "-qb", "feat/evade", "feat/solo"]);
        repo.edit({ "docs/dummy.md": "dummy\n" });
        gitAt(repo, second, ["add", "-A"]);
        gitAt(repo, second, ["commit", "-qm", "dummy"]);
        rebaseTo(repo, second, c);
      }],
    };
    for (const [what, [change, evade]] of Object.entries(evasions)) {
      const [repo, second, c] = foundling();
      repo.slice("s-solo", "T3-cross-file");
      assert.equal(repo.run("architect").code, 0, what);
      assert.deepEqual(seenOn(repo), [[c], []], what);

      evade(repo, second, c);
      repo.branch = "feat/evade";
      assert.equal(headOf(repo), c, what);
      assert.match(lastChange(repo, "feat/evade"), change, what);
      repo.slice("s-evade", "T1-trivial");
      assertMisses(repo, "s-solo", what);
      assert.deepEqual(seenOn(repo), [[], [c]], `${what}: it stays the work of feat/solo`);

      assertPasses(repo, ["arm", "--scope", "branch:feat/solo", "--action", "architect", "--reason", "stop"], what);
      const held = repo.cb(["gate"]);
      assert.equal(held.status, 75, `${what}: ${held.stdout}${held.stderr}`);
      assert.match(held.stdout, /^HOLD: circuit breaker is OPEN\nCIRCUIT_BREAKER_OPEN scope=branch:feat\/solo /, what);
    }
  });

  test("F-NEON-1: no date that somebody sets makes a branch the one that has made a commit", () => {
    const copy = (repo, second, c) => gitAt(repo, second, ["cherry-pick", c]);
    /** The very commit once more: what it changes, its author and its message, in the second of the first one. */
    const again = (repo, second, c) => {
      gitAt(repo, second, ["checkout", "-q", c, "--", "."]);
      gitAt(repo, second, ["commit", "-q", "-C", c]);
    };
    const rows = [
      // [how feat/c comes to the commit of feat/a, how many seconds behind it feat/c is created, whether feat/a may be gone]
      ["a cherry-pick", copy, 50, true],
      ["a commit", again, 50, true],
      ["a rebase", rebaseTo, 50, true],
      ["a cherry-pick on a branch that is backdated as well", copy, 0, true],
      ["a commit on a branch that is backdated as well", again, 0, false],
      ["a rebase on a branch that is backdated as well", rebaseTo, 0, false],
    ];
    for (const [name, land, later, mayBeGone] of rows) {
      for (const isGone of mayBeGone ? [false, true] : [false]) {
        const what = `${name}, feat/a is gone: ${isGone}`;
        const [repo, second] = [new Repo("main"), now()];
        gitAt(repo, second, ["checkout", "-qb", "feat/a"]);
        repo.edit({ "src/app.py": "x = 1\n" });
        gitAt(repo, second, ["commit", "-qam", "change"]);
        const c = headOf(repo);
        gitAt(repo, second + 10, ["checkout", "-qb", "feat/b"]);
        repo.branch = "feat/b";
        repo.slice("s-b", "T3-cross-file");
        assert.equal(repo.implement().code, 0, what);
        assert.deepEqual(seenOn(repo), [[c], []], what);
        if (isGone) git(repo.work, "branch", "-q", "-D", "feat/a");

        gitAt(repo, second + later, ["checkout", "-qb", "feat/c", "main"]);
        repo.branch = "feat/c";
        land(repo, second, c);
        assert.equal(headOf(repo), c, what);
        repo.slice("s-c", "T1-trivial");
        const held = repo.cb(["gate"]);
        assert.equal(held.status, 75, `${what}: ${held.stdout}${held.stderr}`);
        assert.match(held.stdout, /rule=missing_contract .*slice=s-b /, what);

        assertPasses(repo, ["arm", "--scope", "branch:feat/b", "--action", "architect", "--reason", "stop"], what);
        assertStoppedByB(repo, what);
        assert.equal(repo.preflight("review").code, 76, what);
      }
    }
  });

  test("F-NEON-1: a copy of its parent does not let a child go that has recorded their commit first", () => {
    const repo = new Repo("feat/b");
    repo.commit({ "src/app.py": "x = 1\n" });
    const c = headOf(repo);
    switchTo(repo, "feat/c", "-b");
    repo.slice("s-c", "T2-localized");
    assert.equal(repo.implement().code, 0);
    switchTo(repo, "feat/b");
    repo.slice("s-b", "T3-cross-file");
    assert.equal(repo.run("architect").code, 0);
    assert.deepEqual(seenOn(repo), [[c], []]);

    switchTo(repo, "feat/c");
    assertMisses(repo, "s-b", "cut from feat/b");
    git(repo.work, "branch", "-c", "feat/b", "feat/copy");
    assertMisses(repo, "s-b", "beside a copy of feat/b, which claims the commit as well");
  });

  test("F-01: a branch that was only moved to a commit has not made it, not even in the same second", () => {
    const moves = { "a cherry-pick that only moves the branch": ["cherry-pick", "--ff"], "a rebase onto it": ["rebase", "-q"] };
    for (const [what, move] of Object.entries(moves)) {
      // _was_cut_here(): feat/solo was not cut from the branch that came to its commit in the second in which it was created.
      const [repo, second, c] = foundling();
      gitAt(repo, second, ["checkout", "-qb", "feat/evade", "main"]);
      gitAt(repo, second, [...move, "feat/solo"]);
      assert.equal(headOf(repo), c, what);
      switchTo(repo, "feat/solo");
      repo.slice("s-solo", "T3-cross-file");
      assert.equal(repo.run("architect").code, 0, what);
      assert.deepEqual(seenOn(repo), [[c], []], `${what}: it is the work of feat/solo`);
      switchTo(repo, "feat/evade");
      repo.slice("s-evade", "T1-trivial");
      assertMisses(repo, "s-solo", what);

      // _was_made_here(): and whoever has made a commit is not held by a branch that was moved there, and recorded it first.
      const made = new Repo("feat/a");
      made.slice("s-a", "T2-localized");
      made.commit({ "src/app.py": "x = 1\n" });
      const theirs = headOf(made);
      switchTo(made, "main");
      switchTo(made, "feat/b", "-b");
      git(made.work, ...move, "feat/a");
      assert.equal(headOf(made), theirs, what);
      made.slice("s-b", "T3-cross-file");
      assert.equal(made.implement().code, 0, what);
      assert.deepEqual(seenOn(made), [[theirs], []], what);
      switchTo(made, "feat/a");
      assertPasses(made, ["gate"], `${what}, before feat/a has recorded anything`);
      assertReviewed(made, `${what}, before feat/a has recorded anything`);
      assertPasses(made, ["test", "--", ...PASS], what);
      assert.deepEqual(seenOn(made), [[theirs], []], `${what}: it is the work of feat/a`);
      assertPasses(made, ["gate"], what);
    }
  });

  test("F-03: a contract that is written anew does not move the base that its slice was begun from", () => {
    const init = (repo, ...more) => {
      const args = ["slice-init", "--force", "--id", "s-1", "--tier", "T3-cross-file", "--allowed", "src/**", "--gate", "unit=true"];
      const made = repo.cb([...args, ...more]);
      assert.equal(made.status, 0, made.stderr);
    };
    for (const isNamed of [true, false]) {
      // Without a trunk by one of the usual names, only the slice says where this change begins.
      const repo = new Repo();
      git(repo.work, "branch", "-m", "main", "trunk");
      const initial = git(repo.work, "rev-parse", "trunk");
      init(repo, ...(isNamed ? ["--base-sha", initial] : []));
      repo.commit({ "src/app.py": "x = 1\n" });
      const assertHeld = (when) => {
        const what = `${when}, a base was named at first: ${isNamed}`;
        const refused = repo.preflight("review");
        assertGuard(refused, "tier_routing", "implement");
        assert.match(refused.cb.reason, isNamed ? /src\/app\.py/ : /^cannot determine the base of this change; pass -M <base>$/, what);
        const held = repo.cb(["gate"]);
        assert.equal(held.status, 75, `${what}: ${held.stdout}${held.stderr}`);
        assert.match(held.stdout, /rule=tier_routing /, what);
        assert.equal(repo.state().slices["s-1"].base_sha, isNamed ? initial : undefined, what);
      };
      assertHeld("as it was begun");

      repo.commit({ "docs/a.md": "a\n" });
      init(repo, "--base-sha", git(repo.work, "rev-parse", "HEAD^"));
      assertHeld("with a later base");

      // Whoever names the branch itself gets all of the change.
      const named = repo.preflight("review", { base: "trunk" });
      assertGuard(named, "tier_routing", "implement");
      assert.match(named.cb.reason, /src\/app\.py/);
    }
  });

  test("RELOCK-BASELINE-LOST-ON-ADOPT: a slice that goes on under another branch is held to what its implement run has built", () => {
    const moves = {
      "git branch -m": (repo) => {
        git(repo.work, "branch", "-m", "feat/y");
        repo.branch = "feat/y";
      },
      "git checkout -b": (repo) => switchTo(repo, "feat/y", "-b"),
    };
    const lines = (n) => ({ "src/new.py": "x = 1\n".repeat(n) });
    const rows = [
      [lines(20 + 201), /outgrown its implement run, 201 more changed lines/],
      [{ ".github/workflows/ci.yml": "on: push\n" }, /outgrown its implement run, new sensitive_config file \.github\/workflows\/ci\.yml/],
      [{ "src/n1.py": "1\n", "src/n2.py": "2\n", "src/n3.py": "3\n" }, /outgrown its implement run, 3 new production files/],
    ];
    for (const tier of ["T3-cross-file", "T4-high-risk"]) {
      for (const [how, move] of Object.entries(moves)) {
        const what = `${tier}, ${how}`;
        const repo = new Repo();
        const init = ["slice-init", "--force", "--id", "s-1", "--tier", tier, "--allowed", "src/**", "--gate", "unit=true"];
        assertPasses(repo, init, what);
        if (tier === "T4-high-risk") assert.equal(repo.run("architect").code, 0, what);
        const run = repo.preflight("implement");
        assert.equal(run.code, 0, `${what}: ${run.stderr}`);
        repo.edit(lines(20));
        assert.equal(repo.record(run).code, 0, `${what}: ${run.stderr}`);
        repo.commit({});
        assertPasses(repo, ["test", "--", ...PASS], what);
        const { implemented } = repo.state();
        assert.deepEqual(implemented.files, { "src/new.py": 20 }, what);

        move(repo);
        assertPasses(repo, init, what);
        assert.equal(repo.state().slices["s-1"].routed, "implement", what);
        assert.deepEqual(repo.state().implemented, implemented, what);
        repo.edit(lines(30));
        assertReviewed(repo, `${what}: ten more lines are a detail`);
        assertPasses(repo, ["gate"], `${what}: ten more lines are a detail`);
        for (const [files, reason] of rows) {
          repo.edit(files);
          const grown = repo.preflight("review");
          assertGuard(grown, "tier_routing", "implement");
          assert.match(grown.cb.reason, reason, what);
          const held = repo.cb(["gate"]);
          assert.equal(held.status, 75, `${what}: ${held.stdout}${held.stderr}`);
          assert.match(held.stdout, /rule=tier_routing required_action=implement slice=s-1 /, what);
          for (const name of Object.keys(files)) fs.rmSync(path.join(repo.work, name));
          repo.edit(lines(30));
        }
        assertReviewed(repo, `${what}: all of it is taken back`);
      }
    }

    // So is a slice of a lower tier that adopts the runs of a higher one later. A baseline of its own stays what it is.
    const [routed, adopted, own] = py(`
source = cb._new_scope_state("branch:feat/x")
source["implemented"] = {"head": "", "files": {"src/a.py": 20}}
entry = {"tier": "T3-cross-file", "routed": "implement", "closed": False}
contract = {"slice_id": "s-1", "entry": entry, "scope": {"state": source}}
found = []
for mine in (None, {"head": "", "files": {"src/b.py": 5}}):
    st = cb._new_scope_state("branch:feat/y")
    st["implemented"] = mine
    st["slices"]["s-1"] = {"tier": "T2-localized", "routed": None, "closed": False}
    cb._adopt(st, contract)
    found.append(st)
source["implemented"]["files"]["src/a.py"] = 900
out([found[0]["slices"]["s-1"]["routed"]] + [st["implemented"]["files"] for st in found])
`);
    assert.deepEqual([routed, adopted, own], ["implement", { "src/a.py": 20 }, { "src/b.py": 5 }]);
  });

  test("F7: an implement run that was cut short goes on with what it has built, although that asks for a design by now", () => {
    const rows = [
      ["T3-cross-file", "timeout", { "src/auth/token.py": "1\n", "src/app.py": "x = 1\n" }],
      ["T2-localized", "error_max_budget_usd", { "k8s/deploy.yaml": "kind: Deployment\n", "src/app.py": "x = 1\n" }],
    ];
    for (const [tier, status, files] of rows) {
      const cutShort = () => {
        const repo = new Repo();
        repo.slice("s-1", tier, { routed: false });
        const run = repo.preflight("implement");
        assert.equal(run.code, 0, `${tier}: ${run.stderr}`);
        repo.edit(files);
        assert.equal(repo.record(run, { status }).code, 0, `${tier}: ${run.stderr}`);
        assert.equal(repo.state().continuation.session_id, run.sid, tier);
        return [repo, run.sid];
      };
      const [repo, sid] = cutShort();
      const goesOn = repo.preflight("implement", { resume: sid });
      assert.equal(goesOn.code, 0, `${tier}: ${goesOn.stderr}`);
      for (const opts of [{}, { resume: "sid-of-another-run" }]) {
        assertGuard(repo.preflight("implement", opts), "architect_routing", "architect");
      }

      const done = repo.implement({ resume: sid });
      assert.equal(done.code, 0, `${tier}: ${done.stderr}`);
      assert.deepEqual([repo.state().slices["s-1"].routed, repo.state().continuation], ["implement", null], tier);
      assert.equal(repo.test(...PASS).status, 0);
      assertReviewed(repo, tier);

      // What the contract itself asks for holds whoever goes on as well.
      const [asked, first] = cutShort();
      asked.slice("s-1", tier, { requires_architect: true, routed: false });
      assertGuard(asked.preflight("implement", { resume: first }), "architect_routing", "architect");
    }
  });
});
