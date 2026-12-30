import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import { git, write, blockers, Repo, PASS, assertGuard, slicedRepo } from "./lib/claude-swarm-breaker-helpers.mjs";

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
      assert.deepEqual(shas(repo.state().heads), [head], name);

      assert.equal(repo.cb(["arm", "--scope", "branch:feat/sample", "--action", "architect", "--reason", "stop"]).status, 0);
      switchTo(repo, "feat/evade", "-b");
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
  /** The commits that the branch was seen on. */
  const seenOn = (repo) => shas(repo.state().heads);
  const assertPasses = (repo, args, what) => {
    const { status, stdout, stderr } = repo.cb(args);
    assert.equal(status, 0, `${what}: ${stdout}${stderr}`);
  };
  const assertReviewed = (repo, what) => {
    const run = repo.preflight("review");
    assert.equal(run.code, 0, `${what}: ${run.stderr}`);
  };
  /** The gate holds this branch because of the open breaker of another one. */
  const assertStoppedBy = (repo, branch, what) => {
    const held = repo.cb(["gate"]);
    assert.equal(held.status, 75, `${what}: ${held.stdout}${held.stderr}`);
    assert.ok(held.stdout.startsWith(`HOLD: circuit breaker is OPEN\nCIRCUIT_BREAKER_OPEN scope=branch:${branch} `), `${what}: ${held.stdout}`);
  };
  const assertStoppedByB = (repo, what) => assertStoppedBy(repo, "feat/b", what);
  const arm = (repo, branch) =>
    assertPasses(repo, ["arm", "--scope", `branch:${branch}`, "--action", "architect", "--reason", "stop"], `arm ${branch}`);

  test("what has stopped a branch goes along with its commit, whatever git makes of the branch", () => {
    const mainMoves = (repo) => {
      switchTo(repo, "main");
      repo.commit({ "docs/main.md": "main has moved\n" });
    };
    // [what makes feat/evade of feat/b, whether its commit is still the same one]
    const moves = {
      "a new name": [(repo) => {
        git(repo.work, "branch", "-m", "feat/evade");
        repo.branch = "feat/evade";
      }, true],
      "a copy": [(repo) => {
        git(repo.work, "branch", "-c", "feat/evade");
        switchTo(repo, "feat/evade");
      }, true],
      "a cherry-pick": [(repo, c) => {
        mainMoves(repo);
        switchTo(repo, "feat/evade", "-b");
        git(repo.work, "cherry-pick", c);
      }, false],
      "an amended message": [(repo) => {
        switchTo(repo, "feat/evade", "-b");
        git(repo.work, "commit", "-q", "--amend", "-m", "in other words");
      }, false],
      "a rebase": [(repo) => {
        mainMoves(repo);
        switchTo(repo, "feat/b");
        switchTo(repo, "feat/evade", "-b");
        git(repo.work, "rebase", "-q", "main");
      }, false],
    };
    for (const [what, [move, isSame]] of Object.entries(moves)) {
      const repo = new Repo("feat/b");
      repo.slice("s-b", "T2-localized");
      repo.commit({ "src/app.py": "x = 1\n" });
      const c = headOf(repo);
      repo.tripRound3();
      move(repo, c);
      assert.deepEqual([git(repo.work, "branch", "--show-current"), headOf(repo) === c], ["feat/evade", isSame], what);
      assertStoppedByB(repo, what);
      const refused = repo.preflight("review");
      assert.deepEqual([refused.code, refused.cb?.rule], [76, "round3_non_convergence"], `${what}: ${refused.stderr}`);
    }
  });

  test("F6: what a review has stopped in the commit that a branch was cut from goes on with that branch, and not back to a parent that has recorded it first", () => {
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
        assert.deepEqual(seenOn(repo), [c], what);

        switchTo(repo, "feat/c", "-b");
        repo.slice("s-c", "T2-localized");
        repo.commit({ "src/c.py": "c = 1\n" });

        const assertSplit = (now) => {
          switchTo(repo, "feat/c");
          const refused = repo.preflight("review");
          assert.deepEqual([refused.code, refused.cb.rule], [76, now], `${what}, now ${now}`);
          assertStoppedByB(repo, `${what}, now ${now}`);
          switchTo(repo, "feat/a");
          if (!recorded) return assertStoppedByB(repo, `${what}, now ${now}: nobody can tell whose commit it is`);
          assertPasses(repo, ["gate"], `${what}, now ${now}`);
          assertPasses(repo, ["test", "--", ...PASS], `${what}, now ${now}`);
          assert.deepEqual(seenOn(repo), [c], `${what}, now ${now}`);
          assertPasses(repo, ["gate"], `${what}, now ${now}, tested`);
          assertReviewed(repo, `${what}, now ${now}`);
        };
        assertSplit(rule);
        arm(repo, "feat/b");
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
    assert.deepEqual(seenOn(repo), [c]);
    repo.tripRound3();
    assert.equal(repo.state().breaker.head_sha, c);

    switchTo(repo, "feat/c", "-b");
    repo.slice("s-c", "T2-localized");
    assert.equal(repo.implement().code, 0);
    assert.deepEqual(seenOn(repo), [c]);
    assertStoppedByB(repo, "feat/c has only recorded it");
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

  test("F6: a stacked branch and its parent keep their contracts to themselves, and share only what was stopped", () => {
    // feat/parent has made a commit and recorded nothing, and feat/child was cut there and has an implement run.
    const repo = new Repo("feat/parent");
    repo.slice("s-parent", "T2-localized");
    repo.commit({ "src/app.py": "x = 1\n" });
    const c = headOf(repo);
    switchTo(repo, "feat/child", "-b");
    repo.slice("s-child", "T3-cross-file");
    assert.equal(repo.implement().code, 0);
    assert.deepEqual(seenOn(repo), [c]);

    switchTo(repo, "feat/parent");
    assert.equal(repo.state(), undefined, "nobody has recorded anything of the parent");
    assertPasses(repo, ["gate"], "before the parent has recorded anything");
    assertReviewed(repo, "before the parent has recorded anything");
    assertPasses(repo, ["test", "--", ...PASS], "the parent");
    assert.deepEqual(seenOn(repo), [c]);
    assertPasses(repo, ["gate"], "the parent has recorded it as well");
    assertReviewed(repo, "the parent has recorded it as well");

    // Not even a commit that the child has made itself brings its contract along, but what stops it comes along.
    switchTo(repo, "feat/child");
    repo.commit({ "src/child.py": "1\n" });
    const c2 = headOf(repo);
    assertPasses(repo, ["test", "--", ...PASS], "the child");
    assert.deepEqual(seenOn(repo), [c, c2]);
    switchTo(repo, "feat/parent");
    git(repo.work, "cherry-pick", c2);
    assertPasses(repo, ["gate"], "a commit of the child was taken back");
    assertReviewed(repo, "a commit of the child was taken back");
    arm(repo, "feat/child");
    assertStoppedBy(repo, "feat/child", "the commit that was taken back is stopped");

    // The other way round it is the same.
    const forward = new Repo("feat/parent");
    forward.commit({ "src/app.py": "x = 1\n" });
    forward.slice("s-parent", "T3-cross-file");
    assert.equal(forward.run("architect").code, 0);
    switchTo(forward, "feat/child", "-b");
    forward.slice("s-child", "T2-localized");
    forward.commit({ "src/child.py": "1\n" });
    assertPasses(forward, ["gate"], "a child on top of its parent");
    assertReviewed(forward, "a child on top of its parent");
    arm(forward, "feat/parent");
    assertStoppedBy(forward, "feat/parent", "a child on top of a parent that is stopped");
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
