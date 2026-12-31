import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import {
  CB, PLUGIN, SCRIPTS, TMP, write, readJson, readLines, writeLines, stubBin, GH_BROKEN, GH_SHIPS, PYTHON_BROKEN, ENV, git, nextRepoCount, Repo, docsRepo,
  section, NO_HOME,
} from "./lib/claude-swarm-gates-helpers.mjs";

describe("ship-gate.sh: circuit breaker and synthetic receipts (case 21)", () => {
  test("an open scope breaker holds the push until it is resolved", () => {
    const repo = new Repo();
    repo.assertOk(repo.shipGate());
    repo.arm();
    const r = repo.shipGate();
    repo.assertHold(r, "circuit_breaker", { detail: "manual" });
    assert.match(r.stdout, /HOLD: circuit breaker is OPEN/);
    assert.match(r.stdout, /scope=branch:feat\/x rule=manual required_action=implement/);
    const event = repo.lastShipEvent();
    assert.equal(event.branch, "feat/x");
    assert.equal(event.tree, git(repo.work, "rev-parse", "HEAD^{tree}"));
    assert.deepEqual(repo.lastShipEvent(repo.stateDir), event, "the global ledger gets the same event");

    repo.mustCb("override", "--scope", "branch:feat/x", "--reason", "accepted by the owner");
    repo.assertOk(repo.shipGate());
  });

  test("a breaker of another branch does not hold", () => {
    const repo = new Repo();
    repo.arm({ scope: "branch:feat/y" });
    repo.assertOk(repo.shipGate());
  });

  test("a breaker of the slice holds when --slice names it", () => {
    const repo = new Repo();
    repo.approve();
    const slice = path.join(repo.out, "s-1.json");
    write(slice, JSON.stringify({ slice_id: "s-1", tier: "T2-localized", branch: "feat/x", allowed_paths: ["src/app.py"] }));
    repo.arm({ scope: "slice:s-1", action: "architect" });
    repo.assertOk(repo.shipGate());
    const r = repo.shipGate(["--slice", slice]);
    repo.assertHold(r, "circuit_breaker", { detail: "manual", slice_id: "s-1" });
    assert.match(r.stdout, /scope=slice:s-1 .*required_action=architect/);
  });

  test("an open repository breaker holds every branch", () => {
    const repo = new Repo();
    repo.approve(); // the breaker refuses every review from then on
    repo.tripRepo();
    const r = repo.shipGate();
    repo.assertHold(r, "circuit_breaker", { detail: "cli_integrity" });
    assert.match(r.stdout, /scope=repo rule=cli_integrity required_action=doctor/);
  });

  test("corrupt state of this scope or of the repository holds, that of another scope only warns", () => {
    const repo = new Repo();
    repo.approve();
    repo.arm();
    const own = repo.scopeFile();
    fs.writeFileSync(own, "{broken");
    let r = repo.shipGate();
    repo.assertHold(r, "circuit_breaker", { detail: "state_corrupt" });
    assert.match(r.stdout, /rule=state_corrupt/);

    fs.renameSync(own, path.join(repo.breakers, "_repo.json"));
    r = repo.shipGate();
    repo.assertHold(r, "circuit_breaker", { detail: "state_corrupt" });
    assert.match(r.stdout, /scope=repo rule=state_corrupt/);

    fs.renameSync(path.join(repo.breakers, "_repo.json"), path.join(repo.breakers, "feat-y-0123456789ab.json"));
    // What was recorded is lost with the state, and nothing else knows the receipt.
    repo.assertReject(repo.shipGate(), "invalid_or_unbound_receipt", { detail: "unrecorded_receipt" });
    repo.approve();
    r = repo.shipGate();
    repo.assertOk(r);
    assert.match(r.stderr, /WARNING: breaker state of another scope is corrupt/);
  });

  test("a breaker that only directs holds the push too, until it is resolved", () => {
    const repo = new Repo();
    repo.approve(); // a review that approves clears it
    repo.arm({ level: "directive" });
    for (const args of [[], ["--local-only"]]) {
      const r = repo.shipGate(args);
      repo.assertHold(r, "circuit_breaker", { detail: "manual" });
      assert.match(r.stdout, /HOLD: circuit breaker directive is unresolved/);
    }
    repo.mustCb("override", "--scope", "branch:feat/x", "--reason", "accepted by the owner");
    repo.assertOk(repo.shipGate());
  });

  test("W3-R12-04: a directive holds with its rule, and a green gate clears it", () => {
    const repo = new Repo();
    repo.slice({ slice_id: "s-1", acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    repo.mustCb("test", "--gate", "unit");
    repo.approve({}, { defaultSlice: false });
    repo.assertOk(repo.shipGate());

    repo.arm({ level: "directive" });
    const r = repo.shipGate();
    repo.assertHold(r, "circuit_breaker", { detail: "manual", slice_id: "s-1" });
    assert.match(r.stdout, /^HOLD: circuit breaker directive is unresolved\nCIRCUIT_BREAKER_DIRECTIVE scope=branch:feat\/x rule=manual /m);

    repo.mustCb("test", "--gate", "unit");
    repo.assertOk(repo.shipGate());
  });

  test("a check that cannot run holds as well", () => {
    const repo = new Repo();
    repo.approve();
    repo.arm({ level: "directive" });
    const r = repo.shipGate(["--local-only"], { PATH: `${PYTHON_BROKEN}:${ENV.PATH}` });
    repo.assertHold(r, "circuit_breaker", { detail: "invalid_slice" });
    assert.match(r.stdout, /HOLD: cannot determine active slice contracts/);
  });

  test("a synthetic receipt is rejected, however well it is bound, and so is one that nobody recorded", () => {
    const repo = new Repo();
    for (const [circuit_breaker, detail] of [
      [{ synthetic: true, state: "CLOSED" }, "synthetic_receipt"],
      [{}, "synthetic_receipt"],
      [null, "synthetic_receipt"],
      [{ synthetic: false, state: "CLOSED" }, "unrecorded_receipt"],
      [{ synthetic: false, phase: "record", state: "CLOSED" }, "unrecorded_receipt"],
    ]) {
      repo.approve({ circuit_breaker }, { record: false });
      const r = repo.shipGate();
      repo.assertReject(r, "invalid_or_unbound_receipt", { detail });
      assert.match(r.stderr, /REJECT: .*non-synthetic/);
    }
    repo.approve();
    repo.assertOk(repo.shipGate());
  });

  test("--local-only and AHOO_SWARM_NO_TELEMETRY=1 do not get past an open breaker", () => {
    const repo = new Repo();
    const offline = { PATH: `${GH_BROKEN}:${ENV.PATH}` };
    repo.assertOk(repo.shipGate(["--local-only"], offline));
    repo.arm();
    repo.assertHold(repo.shipGate(["--local-only"], offline), "circuit_breaker");
    const r = repo.shipGate(["--local-only"], { ...offline, AHOO_SWARM_NO_TELEMETRY: "1" });
    assert.equal(r.status, 75, r.stdout + r.stderr);
  });

  test("works without HOME, and logs to the repository only", () => {
    const repo = new Repo();
    repo.assertOk(repo.shipGate([], NO_HOME));
    repo.assertOk(repo.shipGate(["--local-only"], NO_HOME));
    repo.arm();
    fs.rmSync(repo.stateDir, { recursive: true });
    repo.assertHold(repo.shipGate([], NO_HOME), "circuit_breaker");
    assert.equal(fs.existsSync(repo.stateDir), false);
  });

  test("production code of a T2/T3/T4 slice without its architect or implement run holds, wherever its review came from", () => {
    /** Approved under a slice that waits for no run, which this one then replaces. */
    const slicedRepo = (tier, runs = []) => {
      const repo = new Repo();
      repo.approve();
      fs.rmSync(path.join(repo.slices, "s-default.json"));
      const gates = tier.startsWith("T3") || tier.startsWith("T4") ? [{ id: "unit", argv: ["true"] }] : [];
      repo.slice({ slice_id: "s-1", tier, routed: false, acceptance_gates: gates });
      if (gates.length) repo.mustCb("test", "--gate", "unit");
      const rows = runs.map((role) => ({ role, status: "ok", slice_id: "s-1", branch: "feat/x" }));
      if (rows.length) writeLines(path.join(repo.telemetry, "runs.jsonl"), rows);
      return repo;
    };
    const repo = slicedRepo("T3-cross-file");
    for (const args of [[], ["--local-only"]]) {
      const r = repo.shipGate(args);
      repo.assertHold(r, "circuit_breaker", { detail: "tier_routing", slice_id: "s-1", tier: "T3-cross-file" });
      assert.match(r.stdout, /rule=tier_routing required_action=implement slice=s-1 tier=T3-cross-file/);
      assert.match(r.stdout, /src\/app\.py/);
    }
    repo.mustCb("override", "--scope", "slice:s-1", "--reason", "accepted by the owner");
    repo.assertOk(repo.shipGate());

    const lower = slicedRepo("T2-localized");
    const unbuilt = lower.shipGate();
    lower.assertHold(unbuilt, "circuit_breaker", { detail: "tier_routing", slice_id: "s-1", tier: "T2-localized" });
    assert.match(unbuilt.stdout, /rule=tier_routing required_action=implement slice=s-1 tier=T2-localized/);
    const built = slicedRepo("T2-localized", ["implement"]);
    built.assertOk(built.shipGate());
    const trivial = slicedRepo("T1-trivial");
    trivial.assertOk(trivial.shipGate());

    const undesigned = slicedRepo("T4-high-risk", ["implement"]);
    const r = undesigned.shipGate();
    undesigned.assertHold(r, "circuit_breaker", { detail: "architect_routing", slice_id: "s-1", tier: "T4-high-risk" });
    assert.match(r.stdout, /rule=architect_routing required_action=architect slice=s-1 tier=T4-high-risk/);
    const implemented = slicedRepo("T4-high-risk", ["architect", "implement"]);
    implemented.assertOk(implemented.shipGate());
  });

  test("F-16: ship-gate.sh still holds production code after an approved test-only review of an unrouted T3 slice", () => {
    const repo = new Repo();
    git(repo.work, "reset", "--hard", "-q", "main");
    repo.slice({ slice_id: "s-1", tier: "T3-cross-file", acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    write(path.join(repo.work, "tests/test_a.py"), "assert True\n");
    repo.commit();
    repo.mustCb("test", "--gate", "unit");
    repo.approve({}, { defaultSlice: false });
    repo.assertOk(repo.shipGate());

    write(path.join(repo.work, "src/a.py"), "x = 1\n");
    repo.commit();
    repo.approveElsewhere();
    const r = repo.shipGate();
    repo.assertHold(r, "circuit_breaker", { detail: "tier_routing" });
    assert.match(r.stdout, /rule=tier_routing required_action=implement slice=s-1/);
    // QF-15: a contract stays with the branch that it was written for, and says nothing of what another one carries.
    const qf15 = new Repo();
    git(qf15.work, "reset", "--hard", "-q", "main");
    qf15.slice({ slice_id: "s-1", tier: "T3-cross-file", acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    write(path.join(qf15.work, "tests/test_a.py"), "assert True\n");
    qf15.commit();
    qf15.mustCb("test", "--gate", "unit");
    qf15.approve({}, { defaultSlice: false });
    write(path.join(qf15.work, "src/a.py"), "x = 1\n");
    qf15.commit();
    git(qf15.work, "checkout", "-qB", "feat/other");
    qf15.slice({ slice_id: "s-other", tier: "T1-trivial" });
    const elsewhere = qf15.cb(
      "preflight", "--role", "review", "--branch", "feat/other", "--base", "origin/main",
      "--session-id", "sid-evade", "--ticket", path.join(qf15.out, "t-evade.json"), "--receipt", path.join(qf15.out, "r-evade.json"),
    );
    assert.equal(elsewhere.status, 0, elsewhere.stdout + elsewhere.stderr);
    assert.doesNotMatch(elsewhere.stderr, /missing_contract/);
  });

  test("F-18: ship-gate.sh passes a docs-only T3 branch targeting a non-default base branch ahead of main", () => {
    const repo = new Repo();
    git(repo.work, "checkout", "-q", "main");
    git(repo.work, "checkout", "-qb", "develop");
    write(path.join(repo.work, "src/lib.py"), "lib = 1\n");
    repo.commit();
    git(repo.work, "push", "-qu", "origin", "develop");
    git(repo.work, "checkout", "-qB", "feat/x", "develop");
    write(path.join(repo.work, "docs/plan.md"), "# plan\n");
    repo.commit();
    repo.slice({ slice_id: "s-1", tier: "T3-cross-file", acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    repo.base = "develop";
    repo.mustCb("test", "--gate", "unit");
    repo.approve({}, { defaultSlice: false });
    repo.assertOk(repo.shipGate());

    // Adding production code on feat/x still holds.
    write(path.join(repo.work, "src/a.py"), "x = 1\n");
    repo.commit();
    repo.approveElsewhere();
    repo.assertHold(repo.shipGate(), "circuit_breaker", { detail: "tier_routing" });
  });

  test("F-14: ship.sh works without HOME, and logs to the repository only", () => {
    const repo = new Repo();
    const PATH = `${GH_SHIPS}:${ENV.PATH}`;
    const r = repo.ship([], { ...NO_HOME, PATH });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stdout, /^SHIPPED pr=#7 /m);
    assert.equal(repo.lastShipEvent().event, "SHIPPED");
    assert.equal(fs.existsSync(repo.stateDir), false);

    // With a directory for it, the global ledger gets the same event.
    const other = new Repo();
    assert.equal(other.ship([], { PATH }).status, 0);
    assert.deepEqual(other.lastShipEvent(other.stateDir), other.lastShipEvent());
  });

  test("W4-4: ship.sh logs to the repository only when AHOO_SWARM_STATE_DIR is set to nothing, and so for a temporary repository when it is not set", () => {
    const PATH = `${GH_SHIPS}:${ENV.PATH}`;
    /** The shipped events in the ledger below HOME, where other scripts may log as well. */
    const shippedBelow = (home) => {
      const file = path.join(home, ".gemini/config/state/ahoo-claude-swarm/ship_events.jsonl");
      return fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").filter((line) => line.includes('"SHIPPED"')) : [];
    };
    for (const AHOO_SWARM_STATE_DIR of ["", undefined]) {
      const repo = new Repo();
      const HOME = path.join(repo.out, "home");
      fs.mkdirSync(HOME);
      const r = repo.ship([], { HOME, AHOO_SWARM_STATE_DIR, PATH });
      assert.equal(r.status, 0, r.stdout + r.stderr);
      assert.equal(repo.lastShipEvent().event, "SHIPPED");
      assert.deepEqual(shippedBelow(HOME), [], `${AHOO_SWARM_STATE_DIR}`);
    }
  });

  test("F-14: the other scripts that know HOME do without it, or say what they need", () => {
    const repo = new Repo();
    const run = (script, args) => repo.run(script, args, NO_HOME); // it refuses any `unbound variable`
    const passes = (script, args) => {
      const r = run(script, args);
      assert.equal(r.status, 0, r.stdout + r.stderr);
      return r;
    };
    assert.match(passes(SCRIPTS.leakScan, ["main"]).stdout, /^LEAK_SCAN_OK$/m);
    assert.match(passes(SCRIPTS.syncOutcomes, ["main"]).stdout, /^SYNCED 0 new PRs/m);
    assert.match(passes(SCRIPTS.kpi, []).stdout, /^NO_RUNS_YET$/m);
    const global = passes(SCRIPTS.kpi, ["--global"]);
    assert.match(global.stdout, /^NO_RUNS_YET$/m);
    assert.match(global.stderr, /no global telemetry/);
    assert.equal(fs.existsSync(repo.stateDir), false);
  });

  test("the private denylist below AHOO_SWARM_TEST_HOME applies while HOME alone is ignored (F-21)", () => {
    const repo = new Repo();
    const home = path.join(repo.out, "home");
    write(path.join(home, ".gemini/config/private-denylist.txt"), "src/app\n");
    const ignored = repo.shipGate([], { HOME: home, AHOO_SWARM_TEST_HOME: undefined });
    assert.equal(ignored.status, 0, "F-21: HOME must not redirect private-denylist.txt");
    const r = repo.shipGate([], { AHOO_SWARM_TEST_HOME: home });
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.equal(repo.lastShipEvent().reason, "leak_scan_failed");
  });
});

describe("ship-gate.sh: a trial push proves that git runs the push gate (1A), and the global ledger is not mandatory (W4-4)", () => {
  /** The line for a shared hook, which names no path of this machine. */
  const DELEGATE = 'h=$(git rev-parse --git-common-dir)/hooks/pre-push; [ ! -x "$h" ] || [ "$h" -ef "$0" ] || "$h" "$@" || exit $?';
  const SHIPS = { PATH: `${GH_SHIPS}:${ENV.PATH}` };
  const privateHook = (repo) => path.join(repo.git, "hooks/pre-push");

  /** Has git run this pre-push hook, which belongs to a manager that several repositories share. */
  const shareHook = (repo, text, mode = 0o755) => {
    const hook = path.join(repo.out, "shared-hooks/pre-push");
    write(hook, text);
    fs.chmodSync(hook, mode);
    git(repo.work, "config", "core.hooksPath", path.dirname(hook));
    return hook;
  };
  /** What Husky v9 leaves behind: a generated wrapper, which runs the committed hook beside its directory. */
  const useHusky = (repo, text) => {
    const dir = path.join(repo.work, ".husky");
    write(path.join(dir, "_/h"), [
      "#!/usr/bin/env sh", '[ "$HUSKY" = 0 ] && exit 0', 'n=$(basename "$0")', 's=$(dirname "$(dirname "$0")")/$n', '[ ! -f "$s" ] && exit 0', 'sh -e "$s" "$@"', "",
    ].join("\n"));
    write(path.join(dir, "_/pre-push"), '#!/usr/bin/env sh\n. "$(dirname "$0")/h"\n', 0o755);
    write(path.join(dir, "pre-push"), text);
    write(path.join(repo.git, "info/exclude"), ".husky/\n"); // committed in reality, and nothing that this test is about
    git(repo.work, "config", "core.hooksPath", ".husky/_");
  };
  /** A push with the hooks that git has, unlike that of git() above. */
  const rawPush = (repo, env = {}) =>
    spawnSync("git", ["push", "origin", "HEAD:refs/heads/feat/raw"], { cwd: repo.work, env: { ...ENV, ...env }, encoding: "utf8" });
  const assertMissing = (repo, r) => {
    repo.assertHold(r, "push_hook_missing");
    assert.match(r.stdout, /^HOLD: push_hook_missing: /m);
    assert.ok(r.stdout.includes(`python3 -B -I -S "${CB}" install-hooks --cwd "${repo.work}"`), r.stdout);
  };

  test("the hook of install-hooks passes, and the trial push leaves nothing at origin", () => {
    const repo = new Repo();
    repo.assertOk(repo.shipGate());
    // The variable that turns the gate off for the user does not turn off its proof.
    repo.assertOk(repo.shipGate([], { AHOO_SWARM_SKIP_PUSH_GATE: "1" }));
    assert.equal(git(repo.work, "for-each-ref", "--format=%(refname)", "refs/remotes/origin/ahoo-gate-probe*"), "");
    assert.equal(git(path.join(path.dirname(repo.work), "origin.git"), "for-each-ref", "--format=%(refname)"), "refs/heads/main");
  });

  test("without the hook nothing ships, and nobody installs it silently; --local-only needs none", () => {
    const repo = new Repo({ installHook: false });
    const r = repo.shipGate();
    assertMissing(repo, r);
    assert.ok(!r.stdout.includes(DELEGATE), "that line is for shared hooks");
    const shipped = repo.ship([], SHIPS);
    assert.equal(shipped.status, 75, shipped.stdout + shipped.stderr);
    assert.equal(git(repo.work, "ls-remote", "origin", "refs/heads/feat/x"), "");
    assert.equal(fs.existsSync(privateHook(repo)), false);

    repo.assertOk(repo.shipGate(["--local-only"]));
    repo.mustCb("install-hooks");
    repo.assertOk(repo.shipGate());

    // One that git does not run is none, and one of somebody else is no gate.
    fs.chmodSync(privateHook(repo), 0o644);
    assertMissing(repo, repo.shipGate());
    write(privateHook(repo), "#!/bin/sh\nexit 0\n", 0o755);
    assertMissing(repo, repo.shipGate());
    assert.equal(fs.readFileSync(privateHook(repo), "utf8"), "#!/bin/sh\nexit 0\n");
  });

  test("a shared hook with the portable line passes, and stops a raw push", () => {
    const lines = {
      "at the top": `${DELEGATE}\necho checked\n`,
      "beside another reader": `input=$(cat)\n${DELEGATE.replace('|| "$h"', `|| printf '%s\\n' "$input" | "$h"`)}\nprintf '%s\\n' "$input" | cat >/dev/null || exit $?\n`,
    };
    for (const [what, text] of Object.entries(lines)) {
      for (const share of [(repo) => shareHook(repo, `#!/bin/sh\n${text}`), (repo) => useHusky(repo, text)]) {
        const repo = new Repo();
        share(repo);
        repo.assertOk(repo.shipGate());
        const pushed = rawPush(repo);
        assert.notEqual(pushed.status, 0, what);
        assert.match(pushed.stderr, /PUSH_GATE ref=refs\/heads\/feat\/raw reason=/, what);
        assert.equal(git(repo.work, "ls-remote", "origin", "refs/heads/feat/raw"), "");
      }
    }
    // In a clone that has no hook of its own, the line does nothing.
    const clone = new Repo({ installHook: false });
    shareHook(clone, `#!/bin/sh\n${DELEGATE}\n`);
    assert.equal(rawPush(clone).status, 0);
  });

  test("a shared hook that does not come to the gate, or drops its answer, holds with the line that it needs", () => {
    const repo = new Repo();
    for (const text of ["echo checked\n", `exit 0\n${DELEGATE}\n`, `${DELEGATE.replace("|| exit $?", "|| true")}\n`, `# ${DELEGATE}\n`, `cat <<'EOF'\n${DELEGATE}\nEOF\n`]) {
      const hook = shareHook(repo, `#!/bin/sh\n${text}`);
      const r = repo.shipGate();
      assertMissing(repo, r);
      assert.ok(r.stdout.includes(`add this line to ${hook}\n`), r.stdout);
      assert.ok(r.stdout.includes(`\n  ${DELEGATE}\n`), r.stdout);
      repo.assertOk(repo.shipGate(["--local-only"]));
    }

    useHusky(repo, "echo checked\n");
    const r = repo.shipGate();
    assertMissing(repo, r);
    assert.ok(r.stdout.includes(`add this line to ${repo.work}/.husky/pre-push, which Husky runs,\n`), r.stdout);
    useHusky(repo, `${DELEGATE}\n`);
    repo.assertOk(repo.shipGate());
    assertMissing(repo, repo.shipGate([], { HUSKY: "0" }));
    fs.rmSync(path.join(repo.work, ".husky/_"), { recursive: true }); // as in a fresh worktree
    assertMissing(repo, repo.shipGate());

    // PG-01: where .git/hooks itself is a link to shared hooks, the line would run the hook that it stands in.
    const linked = new Repo({ installHook: false });
    const hook = shareHook(linked, `#!/bin/sh\n${DELEGATE}\n`);
    git(linked.work, "config", "--unset", "core.hooksPath");
    fs.rmSync(path.dirname(privateHook(linked)), { recursive: true, force: true });
    fs.symlinkSync(path.dirname(hook), path.dirname(privateHook(linked)));
    const held = linked.shipGate();
    assertMissing(linked, held);
    assert.ok(!held.stdout.includes(DELEGATE), held.stdout);
  });

  test("a hook that fails before the gate, and a remote that takes no push, prove nothing", () => {
    const repo = new Repo();
    shareHook(repo, `#!/bin/sh\necho 'lint: no such tool' >&2\nexit 3\n${DELEGATE}\n`);
    const r = repo.shipGate();
    repo.assertHold(r, "push_hook_unproven");
    assert.match(r.stdout, /^HOLD: push_hook_unproven: [^]*^ {2}lint: no such tool$/m);
    assert.ok(r.stdout.includes(`\n  ${DELEGATE}\n`), r.stdout);
    assert.equal(repo.ship([], SHIPS).status, 75);

    const cut = new Repo();
    git(cut.work, "remote", "set-url", "--push", "origin", path.join(cut.out, "gone.git"));
    cut.assertHold(cut.shipGate(), "push_hook_unproven");
  });

  test("install-hooks writes the hook of the repository also when git runs a shared one, and prints the portable line", () => {
    const repo = new Repo({ installHook: false });
    const text = "#!/bin/sh\necho shared\n";
    const hook = shareHook(repo, text);
    const r = repo.cb("install-hooks");
    assert.equal(r.status, 1, "the shared hook still needs its line");
    assert.ok(r.stderr.startsWith(`HOOK_PATH_SHARED ${hook}\n`), r.stderr);
    assert.ok(r.stderr.includes(`\n  ${DELEGATE}\n`), r.stderr);
    for (const line of r.stderr.split("\n").filter((each) => each.startsWith("  "))) {
      assert.ok(!line.includes(path.dirname(CB)) && !line.includes(repo.work), `no path of this machine: ${line}`);
    }
    assert.equal(fs.readFileSync(hook, "utf8"), text);
    assert.equal(fs.statSync(privateHook(repo)).mode & 0o777, 0o755);

    assertMissing(repo, repo.shipGate());
    write(hook, text.replace("\n", `\n${DELEGATE}\n`), 0o755);
    repo.assertOk(repo.shipGate());
  });

  test("PG-02: install-hooks --force keeps a foreign hook of the repository, leaves the committed one alone, and ship.sh needs one token", () => {
    const repo = new Repo({ installHook: false });
    const committed = path.join(repo.work, ".githooks/pre-push");
    const text = `#!/bin/sh\n${DELEGATE}\n`;
    write(committed, text, 0o755);
    repo.commit();
    git(repo.work, "config", "core.hooksPath", ".githooks");
    const foreignLog = path.join(repo.out, "foreign.log");
    const foreign = `#!/bin/sh\ncat >/dev/null\necho "foreign $1" >>"${foreignLog}"\n`;
    write(privateHook(repo), foreign, 0o755);

    const r = repo.cb("install-hooks", "--force");
    assert.equal(r.status, 1, "nobody has looked whether the committed hook has its line");
    assert.ok(r.stderr.startsWith(`HOOK_PATH_SHARED ${committed}\n`), r.stderr);
    assert.equal(fs.readFileSync(committed, "utf8"), text, "no path of this machine gets into it");
    assert.deepEqual(fs.readdirSync(path.dirname(committed)), ["pre-push"]);
    assert.equal(git(repo.work, "status", "--porcelain"), "");
    assert.equal(fs.readFileSync(privateHook(repo), "utf8").split("\n")[1], "# ahoo-claude-swarm pre-push gate v1");
    assert.equal(fs.readFileSync(`${privateHook(repo)}.ahoo-chained`, "utf8"), foreign);

    const shipped = repo.ship([], SHIPS);
    assert.equal(shipped.status, 0, shipped.stdout + shipped.stderr);
    assert.match(shipped.stdout, /^SHIPPED pr=#7 /m);
    assert.doesNotMatch(shipped.stderr, /reason=missing|push_gate_not_run/);
    const events = readLines(path.join(repo.telemetry, "breaker_events.jsonl"));
    assert.deepEqual(events.filter((row) => row.event === "push_gate_not_run"), []);
    assert.equal(fs.readFileSync(foreignLog, "utf8"), "foreign origin\n", "once, for the real push");

    const pushed = rawPush(repo);
    assert.notEqual(pushed.status, 0);
    assert.match(pushed.stderr, /PUSH_GATE ref=refs\/heads\/feat\/raw reason=missing/);
    assert.equal(git(repo.work, "ls-remote", "origin", "refs/heads/feat/raw"), "");
  });

  test("P2-1: a push that used up no token is reported by ship.sh, and one through the hook is not", () => {
    const unused = (dir) => readLines(path.join(dir, "breaker_events.jsonl")).filter((row) => row.event === "push_gate_not_run");
    const usual = new Repo();
    const shipped = usual.ship([], SHIPS);
    assert.equal(shipped.status, 0, shipped.stdout + shipped.stderr);
    assert.doesNotMatch(shipped.stderr, /push_gate_not_run/);
    assert.deepEqual(unused(usual.telemetry), []);

    for (const [AHOO_SWARM_NO_TELEMETRY, count] of [[undefined, 1], ["1", 0]]) {
      const repo = new Repo();
      const r = repo.ship([], { ...SHIPS, AHOO_SWARM_SKIP_PUSH_GATE: "1", AHOO_SWARM_NO_TELEMETRY });
      assert.equal(r.status, 0, r.stdout + r.stderr);
      const sha = git(repo.work, "rev-parse", "HEAD");
      assert.ok(r.stderr.includes(`WARNING: push_gate_not_run: ${sha} was pushed`), r.stderr);
      assert.equal(fs.existsSync(path.join(repo.git, `collab/push-tokens/${sha}.json`)), false, "the token is gone all the same");
      const rows = unused(repo.telemetry);
      assert.equal(rows.length, count);
      assert.deepEqual(unused(repo.stateDir), rows, "the global ledger gets the same event");
      for (const row of rows) assert.deepEqual([row.rule, row.scope_key, row.actor], ["push_gate", "branch:feat/x", "ship.sh"]);
    }
  });

  test("W4-4: an empty AHOO_SWARM_STATE_DIR turns the global ledger off, and so does a temporary repository without one", () => {
    const repo = new Repo();
    const HOME = path.join(repo.out, "home");
    const ledger = path.join(HOME, ".gemini/config/state/ahoo-claude-swarm");
    fs.mkdirSync(HOME);
    repo.approve();

    for (const AHOO_SWARM_STATE_DIR of ["", undefined]) {
      const r = repo.shipGate([], { HOME, AHOO_SWARM_STATE_DIR });
      assert.equal(r.status, 0, r.stdout + r.stderr);
      assert.equal(repo.lastShipEvent().event, "GATE_OK");
      assert.equal(fs.existsSync(path.join(ledger, "ship_events.jsonl")), false);
      assert.equal(fs.existsSync(path.join(repo.stateDir, "ship_events.jsonl")), false);
    }
  });
});

describe("ship-gate.sh: AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1 (case 22)", () => {
  const FIX = { AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX: "1" };

  test("lets the unblock PR past main-broken.json, but not past a scope breaker", () => {
    const repo = new Repo();
    repo.armMainBroken();
    repo.assertHold(repo.shipGate(), "main_broken");
    repo.assertOk(repo.shipGate([], FIX));

    repo.arm();
    // Step 3 (approval) now catches an open scope breaker before step 6 (main-broken.json), with or without FIX.
    repo.assertHold(repo.shipGate(), "circuit_breaker");
    repo.assertHold(repo.shipGate([], FIX), "circuit_breaker");
    repo.assertHold(repo.shipGate(["--local-only"], FIX), "circuit_breaker");

    repo.mustCb("override", "--scope", "branch:feat/x", "--reason", "accepted by the owner");
    repo.assertHold(repo.shipGate(), "main_broken");
    repo.assertOk(repo.shipGate([], FIX));
    repo.mustCb("main-broken", "clear", "--reason", "unblock PR merged");
    repo.assertOk(repo.shipGate());
  });

  test("does not get past the repository breaker", () => {
    const repo = new Repo();
    repo.approve();
    repo.armMainBroken();
    repo.tripRepo();
    repo.assertHold(repo.shipGate([], FIX), "circuit_breaker", { detail: "cli_integrity" });
  });
});

describe("ship-gate.sh and ship.sh: the slice contract that a branch ships under", () => {
  const AUTO = { slice_id: "s-auto", tier: "T2-localized" };
  const UNIT = { id: "unit", argv: ["true"] };
  const SHIPS = { PATH: `${GH_SHIPS}:${ENV.PATH}` };

  test("R3-06: ship without --slice enforces discovered slice scope, gate evidence, and telemetry", () => {
    const repo = new Repo();
    repo.slice({ ...AUTO, allowed_paths: ["src/app.py"], acceptance_gates: [UNIT] });
    write(path.join(repo.work, "extra/bad.txt"), "bad\n");
    repo.commit();
    repo.approve({}, { defaultSlice: false });
    let r = repo.shipGate();
    repo.assertReject(r, "slice_scope_violation", { detail: "slice_scope_violation", ...AUTO });
    assert.match(r.stderr, /OUTSIDE_ALLOWED_PATHS: extra\/bad\.txt/);

    git(repo.work, "reset", "--hard", "-q", "HEAD~1");
    repo.approve({}, { defaultSlice: false });
    r = repo.shipGate();
    repo.assertReject(r, "missing_gate_evidence", { detail: "missing", ...AUTO });
    assert.match(r.stderr, /^REJECT: missing_gate_evidence\nMISSING_GATE_EVIDENCE gate=unit reason=missing /m);

    repo.mustCb("test", "--gate", "unit");
    repo.assertOk(repo.shipGate(), AUTO);

    r = repo.ship([], SHIPS);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    repo.assertEvent({ event: "SHIPPED", ...AUTO });
    assert.deepEqual(repo.lastShipEvent(repo.stateDir), repo.lastShipEvent());
  });

  test("R3-06: --slice adds its contract to that of the branch, and goes first in the telemetry", () => {
    const repo = new Repo();
    const branchSlice = (more) => repo.slice({ ...AUTO, acceptance_gates: [UNIT], ...more });
    const own = branchSlice();
    repo.approve({}, { defaultSlice: false });
    const NAMED = { slice_id: "s-named", tier: "T1-trivial" };
    const file = path.join(repo.out, "s-named.json");
    const gateNamed = (more) => {
      write(file, JSON.stringify({ ...NAMED, branch: "feat/x", allowed_paths: ["**"], ...more }));
      return repo.shipGate(["--slice", file]);
    };

    // The paths of both hold.
    const outside = (r) => {
      repo.assertReject(r, "slice_scope_violation", { detail: "slice_scope_violation", ...NAMED });
      assert.match(r.stderr, /OUTSIDE_ALLOWED_PATHS: src\/app\.py/);
    };
    outside(gateNamed({ allowed_paths: ["docs/**"] }));
    branchSlice({ allowed_paths: ["docs/**"] });
    outside(gateNamed());
    branchSlice();

    // And so do the gates of both.
    const unproven = (r, gate) => {
      repo.assertReject(r, "missing_gate_evidence", { detail: "missing", ...NAMED });
      assert.deepEqual(r.stderr.match(/gate=\S+ reason=\S+/g), [`gate=${gate} reason=missing`]);
    };
    unproven(gateNamed(), "unit");
    repo.mustCb("test", "--gate", "unit");
    unproven(gateNamed({ acceptance_gates: [{ id: "lint", argv: ["true"] }] }), "lint");
    repo.assertOk(gateNamed(), NAMED);
    const r = repo.ship(["--slice", file], SHIPS);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    repo.assertEvent({ event: "SHIPPED", ...NAMED });

    repo.assertOk(repo.shipGate(["--slice", own]), AUTO);
  });

  test("a malformed contract is rejected, whether --slice names it or the branch ships under it", () => {
    const repo = new Repo();
    repo.approve();
    const file = repo.slice({ slice_id: "s-default", acceptance_gates: "make test" });
    for (const args of [[], ["--slice", file]]) {
      const r = repo.shipGate(args);
      repo.assertReject(r, "invalid_slice", { detail: "invalid_slice", slice_id: "s-default" });
      assert.match(r.stderr, /REJECT: invalid slice file .*s-default\.json\n.*acceptance_gates must be an array/);
    }
  });

  test("--slice of another branch is rejected", () => {
    const repo = new Repo();
    const SLICE = { slice_id: "s-1", tier: "T2-localized" };
    repo.approve();
    repo.seedImplement("s-1"); // its contract lies outside of .git/collab/slices
    const file = path.join(repo.out, "s-1.json");
    const gateOn = (branch) => {
      write(file, JSON.stringify({ ...SLICE, branch, allowed_paths: ["**"] }));
      return repo.shipGate(["--slice", file]);
    };
    for (const branch of ["feat/other", "refs/heads/feat/other"]) {
      const r = gateOn(branch);
      repo.assertReject(r, "slice_branch_mismatch", { detail: "slice_branch_mismatch", ...SLICE });
      assert.match(r.stderr, /^REJECT: slice belongs to another branch$/m);
    }
    for (const branch of ["feat/x", "refs/heads/feat/x", undefined]) repo.assertOk(gateOn(branch), SLICE);
  });

  test("production code that no contract covers holds as slice_missing", () => {
    const repo = new Repo();
    repo.approve({}, { defaultSlice: false }); // the very first review: until it is recorded, no swarm works here
    const r = repo.shipGate();
    repo.assertHold(r, "slice_missing", { detail: "slice_missing", slice_id: "", tier: "unspecified" });
    assert.match(r.stdout, /rule=slice_missing required_action=slice_init/);
    repo.defaultSlice();
    repo.assertOk(repo.shipGate(), { slice_id: "s-default", tier: "T2-localized" });
  });
});

describe("ship-gate.sh: what ship_events.jsonl says of a verdict", () => {
  test("`detail` says why a receipt approves nothing", () => {
    const repo = new Repo();
    const RECORDED = { synthetic: false, phase: "record", state: "CLOSED" };
    const ZEROS = "0".repeat(40);
    for (const [detail, more] of [
      ["receipt_version", { receipt_version: 1 }],
      ["synthetic_receipt", { circuit_breaker: { ...RECORDED, synthetic: true } }],
      ["unrecorded_receipt", { circuit_breaker: { ...RECORDED, phase: "preflight" } }],
      ["verdict", { verdict: "changes_requested" }],
      ["material_unchecked", { not_checked_material: 1 }],
      ["unbound_receipt", { tree: ZEROS, patch_id: ZEROS }],
      ["unrecorded_receipt", {}], // it looks well, but no circuit breaker knows it
    ]) {
      repo.approve({ circuit_breaker: RECORDED, ...more }, { record: false });
      const r = repo.shipGate();
      repo.assertReject(r, "invalid_or_unbound_receipt", { detail, slice_id: "", tier: "unspecified" });
      assert.ok(r.stderr.includes(`): ${detail} `), r.stderr);
    }
  });

  test("a receipt that is only the wrong one is told which one has approved HEAD, and no other is", () => {
    const repo = new Repo();
    const old = path.join(repo.out, "old/receipt.json");
    const NEXT = /^Next: .*$/m;
    /** The gate with a copy of the receipt of the first commit, which says nothing of what HEAD is now. */
    const withOld = () => {
      const r = repo.run(SCRIPTS.shipGate, [repo.base, old]);
      repo.assertReject(r, "invalid_or_unbound_receipt", { detail: "unbound_receipt" });
      return r.stderr.match(NEXT)?.[0] ?? null;
    };
    const change = (text) => {
      write(path.join(repo.work, "src/app.py"), text);
      repo.commit();
    };
    repo.approve();
    write(old, fs.readFileSync(repo.receipt));
    change("x = 2\n");
    assert.equal(withOld(), null, "nobody has reviewed HEAD");

    repo.approve({ verdict: "changes_requested", session_id: "rev-a" });
    assert.equal(withOld(), null, "nobody has approved HEAD");

    change("x = 3\n");
    repo.approve();
    const hint = `Next: a recorded review has approved this very tree already: pass ${repo.receipt}, and start no other review`;
    assert.equal(withOld(), hint);

    // A receipt that nobody has recorded, and one of a synthetic run.
    const approved = readJson(repo.receipt);
    for (const [detail, more] of [
      ["unrecorded_receipt", { session_id: "nobody" }],
      ["synthetic_receipt", { circuit_breaker: { ...approved.circuit_breaker, synthetic: true } }],
    ]) {
      const other = path.join(repo.out, detail, "receipt.json");
      write(other, JSON.stringify({ ...approved, ...more }));
      const r = repo.run(SCRIPTS.shipGate, [repo.base, other]);
      repo.assertReject(r, "invalid_or_unbound_receipt", { detail });
      assert.equal(r.stderr.match(NEXT)?.[0], hint, detail);
    }

    // A review that was waived approves nothing any more, one that is not sound never did, and a file can be gone.
    const state = readJson(repo.scopeFile());
    for (const more of [{ waived: true }, { sound: false }]) {
      const review_log = state.review_log.map((row) => (row.tree === approved.tree ? { ...row, ...more } : row));
      write(repo.scopeFile(), JSON.stringify({ ...state, review_log }));
      assert.equal(withOld(), null, JSON.stringify(more));
    }
    write(repo.scopeFile(), JSON.stringify(state));
    assert.equal(withOld(), hint);
    fs.rmSync(repo.receipt);
    assert.equal(withOld(), null, "its file was deleted");
    fs.rmSync(repo.breakers, { recursive: true });
    assert.equal(withOld(), null, "no state at all");
  });

  test("a receipt is not told to pass itself, and a missing gate is not mended by another review", () => {
    const repo = new Repo();
    repo.slice({ slice_id: "s-1", acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    repo.approve({}, { defaultSlice: false });
    let r = repo.shipGate();
    repo.assertReject(r, "missing_gate_evidence", { detail: "missing" });
    assert.match(r.stderr, /^Next: mend what is named above \(circuit-breaker\.py test --gate <id>\); another review of this tree changes nothing$/m);
    assert.deepEqual(r.stderr.match(/gate=\S+ reason=\S+/g), ["gate=unit reason=missing"]);
    assert.equal(r.stderr.match(/gate=|reason=/g).length, 2, "the hint names no gate and no reason");

    // The recorded receipt itself, after somebody has changed it.
    write(repo.receipt, JSON.stringify({ ...readJson(repo.receipt), session_id: "nobody" }));
    r = repo.shipGate();
    repo.assertReject(r, "invalid_or_unbound_receipt", { detail: "unrecorded_receipt" });
    assert.doesNotMatch(r.stderr, /^Next:/m);
  });

  test("a veto and open findings hold, each under its own name", () => {
    const vetoed = new Repo();
    vetoed.approve({ verdict: "changes_requested", session_id: "rev-a" });
    vetoed.approve({ session_id: "rev-b" });
    let r = vetoed.shipGate();
    vetoed.assertHold(r, "review_disagreement", { detail: "review_disagreement" });
    assert.match(r.stdout, /^HOLD: review_disagreement .*rev-a/m);

    const unsettled = new Repo();
    const finding = { id: "F-1", severity: "blocker", status: "open", file: "src/app.py" };
    unsettled.approve({ verdict: "changes_requested", open_blocking: 1, session_id: "rev-a" }, { findings: [finding] });
    write(path.join(unsettled.work, "src/app.py"), "x = 2\n");
    unsettled.commit();
    unsettled.approve({ session_id: "rev-b" }); // it does not say what became of F-1
    r = unsettled.shipGate();
    unsettled.assertHold(r, "open_findings", { detail: "open_findings" });
    assert.match(r.stdout, /^HOLD: open_findings .*F-1/m);

    for (const repo of [vetoed, unsettled]) {
      repo.mustCb("override", "--scope", "branch:feat/x", "--review", "rev-a", "--reason", "accepted by the owner");
      repo.assertOk(repo.shipGate());
    }
  });

  test("slice_id and tier come from --slice, else the slice of the branch, else the receipt, each for itself", () => {
    const REVIEWED = { slice_id: "s-r", tier: "T3-cross-file" };
    const AUTO = { slice_id: "s-auto", tier: "T2-localized" };
    const NAMED = { slice_id: "s-1", tier: "T1-trivial" };
    const NONE = { slice_id: "", tier: "unspecified" };
    const repo = docsRepo();
    const named = (fields) => {
      const file = path.join(repo.out, "s-1.json");
      write(file, JSON.stringify({ allowed_paths: ["**"], ...fields }));
      return ["--slice", file];
    };
    /** An event of the first step, which comes before the slice of the branch is looked up. */
    const rejectDirty = (args, expected) => {
      const dirt = path.join(repo.work, "dirt.txt");
      write(dirt, "dirt\n");
      repo.assertReject(repo.shipGate(args), "dirty_worktree", { detail: "dirty_worktree", ...expected });
      fs.rmSync(dirt);
    };

    const r = repo.run(SCRIPTS.shipGate, [repo.base, path.join(repo.out, "none.json")]);
    repo.assertReject(r, "missing_receipt", { detail: "missing_receipt", ...NONE });
    repo.approve({}, { defaultSlice: false });
    repo.assertOk(repo.shipGate(), NONE);
    assert.deepEqual(Object.keys(repo.lastShipEvent()), [
      "ts", "plugin_version", "repo", "branch", "event", "reason", "detail", "tree", "patch_id", "slice_id", "tier",
    ]);

    repo.approve(REVIEWED, { defaultSlice: false });
    rejectDirty([], REVIEWED);
    rejectDirty(named(NAMED), NAMED);
    repo.assertOk(repo.shipGate(), REVIEWED);

    repo.slice(AUTO);
    repo.assertOk(repo.shipGate(), AUTO);
    repo.assertOk(repo.shipGate(named(NAMED)), NAMED);
    repo.assertOk(repo.shipGate(named({ tier: NAMED.tier })), { slice_id: AUTO.slice_id, tier: NAMED.tier });
    const tierless = named({ slice_id: NAMED.slice_id, acceptance_gates: [{ id: "unit", argv: ["true"] }] });
    repo.mustCb("test", "--gate", "unit", "--slice-file", tierless[1]);
    repo.assertOk(repo.shipGate(tierless), { slice_id: NAMED.slice_id, tier: AUTO.tier });
  });

  test("A4: a shipped event has them from --slice, else from the push token, else from the receipt, each for itself", () => {
    const REVIEWED = { slice_id: "s-r", tier: "T3-cross-file" };
    const AUTO = { slice_id: "s-auto", tier: "T2-localized" };
    const NAMED = { slice_id: "s-1", tier: "T1-trivial" };
    const shipped = (expected, { slice, named, receipt = REVIEWED } = {}) => {
      const repo = docsRepo();
      repo.approve(receipt, { defaultSlice: false });
      if (slice) repo.slice(slice);
      const file = path.join(repo.out, "s-1.json");
      if (named) write(file, JSON.stringify({ allowed_paths: ["**"], ...named }));
      const r = repo.ship(named ? ["--slice", file] : [], { PATH: `${GH_SHIPS}:${ENV.PATH}` });
      assert.equal(r.status, 0, r.stdout + r.stderr);
      repo.assertEvent({ event: "SHIPPED", ...expected });
    };
    shipped({ slice_id: "", tier: "unspecified" }, { receipt: {} });
    shipped(REVIEWED);
    shipped(AUTO, { slice: AUTO });
    shipped(NAMED, { slice: AUTO, named: NAMED });
    shipped({ slice_id: AUTO.slice_id, tier: NAMED.tier }, { slice: AUTO, named: { tier: NAMED.tier } });
  });

  test("a base that cannot be fetched is rejected, and only --local-only goes on with what is there", () => {
    const repo = new Repo();
    repo.approve();
    git(repo.work, "remote", "set-url", "origin", path.join(repo.out, "none.git"));
    repo.assertReject(repo.shipGate(), "missing_base_ref", { detail: "missing_base_ref" });
    repo.assertOk(repo.shipGate(["--local-only"]));
  });
});

describe("ship-gate.sh: a script that exits with 0 and says nothing has checked nothing", () => {
  const LEAK_SCAN = "skills/pr-delivery/scripts/leak-scan.sh";
  const SLICE_CHECK = "skills/claude-collab/scripts/slice-check.py";
  const CIRCUIT_BREAKER = "skills/claude-collab/scripts/circuit-breaker.py";
  const original = (name) => fs.readFileSync(path.join(PLUGIN, name), "utf8");

  /** The ship-gate.sh of a copy of the whole plugin, in which one script holds `text` instead. */
  function gateWith(name, text) {
    const plugin = path.join(TMP, `plugin-${nextRepoCount()}`);
    fs.cpSync(PLUGIN, plugin, { recursive: true });
    if (name) fs.writeFileSync(path.join(plugin, name), text);
    return (repo) => repo.run(path.join(plugin, "skills/pr-delivery/scripts/ship-gate.sh"), [repo.base, repo.receipt]);
  }

  /** What is left of a Python script that was cut short right before it calls main(). */
  function withoutCall(name) {
    const text = original(name);
    const guard = text.search(/^if __name__ == "__main__":$/m);
    assert.ok(guard > 0, name);
    return text.slice(0, guard);
  }

  test("F-02: without the line LEAK_SCAN_OK of leak-scan.sh nothing ships", () => {
    const repo = new Repo();
    repo.approve();
    repo.assertOk(gateWith()(repo));

    const whole = original(LEAK_SCAN);
    const detectors = whole.indexOf("\nrc=0\nscan_out=");
    assert.ok(detectors > 0, "leak-scan.sh calls its detectors last");
    for (const [what, text, says] of [
      ["0 bytes", "", true],
      ["cut before the detectors", whole.slice(0, detectors + 1), true],
      ["another line", '#!/bin/sh\necho "LEAK_SCAN_OK, nearly"\n', true],
      ["the line, but an error", "#!/bin/sh\necho LEAK_SCAN_OK\nexit 3\n", false],
    ]) {
      const r = gateWith(LEAK_SCAN, text)(repo);
      repo.assertReject(r, "leak_scan_failed", { detail: "leak_scan_failed" });
      assert.equal(/^REJECT: leak-scan\.sh did not complete$/m.test(r.stderr), says, `${what}: ${r.stderr}`);
    }
  });

  test("F-01: a slice-check.py that was cut short does not let a change out of its slice", () => {
    const repo = new Repo();
    repo.slice({ slice_id: "s-1", allowed_paths: ["src/app.py"] });
    write(path.join(repo.work, "extra/bad.txt"), "bad\n");
    repo.commit();
    repo.approve({}, { defaultSlice: false });
    repo.assertReject(gateWith()(repo), "slice_scope_violation", { slice_id: "s-1" });

    const r = gateWith(SLICE_CHECK, withoutCall(SLICE_CHECK))(repo);
    repo.assertReject(r, "invalid_slice", { detail: "slice_check_incomplete", slice_id: "s-1" });
    assert.match(r.stderr, /^REJECT: \S+\/slice-check\.py is missing or was cut short/m);
  });

  test("F-01: a circuit-breaker.py that was cut short holds every push", () => {
    const repo = new Repo();
    repo.approve();
    repo.assertHold(gateWith(CIRCUIT_BREAKER, withoutCall(CIRCUIT_BREAKER))(repo), "circuit_breaker");
  });
});

describe("reconcile.sh: section 2C (case 23)", () => {
  const reconcile = (repo, env) => {
    const r = repo.run(SCRIPTS.reconcile, ["main"], env);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    const at = ["2. ACTIVE SLICES", "2C. OPEN CIRCUIT BREAKERS", "3. RECENT REVIEW RECEIPTS", "4. OPEN PRS", "5. LIVE LOCAL"].map(
      (title) => r.stdout.indexOf(`=== ${title}`),
    );
    assert.ok(at.every((pos, i) => pos > (at[i - 1] ?? -1)), r.stdout);
    return section(r.stdout, "2C. OPEN CIRCUIT BREAKERS");
  };

  test("lists open and corrupt breakers with what resolves them", () => {
    const repo = new Repo();
    repo.arm();
    write(path.join(repo.breakers, "feat-y-0123456789ab.json"), "{broken");
    for (const env of [{}, NO_HOME]) {
      const text = reconcile(repo, env);
      assert.match(text, /^OPEN +branch:feat\/x rule=manual required_action=implement level=block/m);
      // A path with a space in it is quoted.
      assert.match(text, /resolve: .*claude-run\.sh'? implement -B feat\/x /);
      assert.match(text, /resolve: .*circuit-breaker\.py'? override --scope branch:feat\/x /);
      assert.match(text, /^CORRUPT file:feat-y-0123456789ab\.json rule=state_corrupt/m);
      assert.match(text, /resolve: .*circuit-breaker\.py'? override --scope file:feat-y-0123456789ab\.json /);
    }
  });

  test("says when nothing is open, and changes nothing", () => {
    const repo = new Repo();
    for (const env of [{}, NO_HOME]) assert.equal(reconcile(repo, env), "NO_OPEN_BREAKERS");
    assert.equal(fs.existsSync(repo.breakers), false);
  });

  test("shows main-broken.json in 2B, before 2C", () => {
    const repo = new Repo();
    repo.armMainBroken();
    const { stdout } = repo.run(SCRIPTS.reconcile, ["main"]);
    assert.match(section(stdout, "2B. ACTIVE MAIN-BROKEN CIRCUIT BREAKER"), /"symptom": "build is red"/);
    assert.ok(stdout.indexOf("=== 2B.") < stdout.indexOf("=== 2C."));
  });

  test("goes on when python3 fails", () => {
    const repo = new Repo();
    repo.arm();
    assert.equal(reconcile(repo, { PATH: `${PYTHON_BROKEN}:${ENV.PATH}` }), "BREAKERS_UNAVAILABLE");
  });

  test("names every scope with three rounds and no fresh approval, for as long as its branch is there", () => {
    const repo = new Repo();
    repo.arm();
    repo.arm({ scope: "slice:s-9" });
    const states = fs.readdirSync(repo.breakers).filter((name) => /^[^._].*\.json$/.test(name)).map((name) => path.join(repo.breakers, name));
    const rounds = (n) => {
      for (const file of states) {
        const state = readJson(file);
        write(file, JSON.stringify({ ...state, lineage: { ...state.lineage, rounds: n } }));
      }
    };
    const stops = () => reconcile(repo).split("\n").filter((line) => line.startsWith("STOP_THE_LINE")).sort();
    const [branch, slice] = ["branch:feat/x", "slice:s-9"].map((scope) => `STOP_THE_LINE ${scope} lineage_rounds=3`);
    rounds(2);
    assert.deepEqual(stops(), []);
    rounds(3);
    assert.deepEqual(stops(), [branch, slice], "beside an open breaker");
    for (const scope of ["branch:feat/x", "slice:s-9"]) repo.mustCb("override", "--scope", scope, "--reason", "accepted by the owner");
    const rows = JSON.parse(repo.mustCb("status", "--json").stdout).filter((row) => row.scope_key !== "repo");
    assert.deepEqual(rows.map((row) => row.lineage_rounds), [3, 3]);
    assert.deepEqual(stops(), [branch, slice], "whatever the breaker says");
    git(repo.work, "checkout", "-q", "main");
    git(repo.work, "branch", "-qD", "feat/x");
    assert.deepEqual(stops(), [slice]);
  });

  test("section 3 has the last ten reviews of the ledger, and the receipts on disk only when that has none", () => {
    const repo = new Repo();
    const receipts = () => section(repo.run(SCRIPTS.reconcile, ["main"]).stdout, "3. RECENT REVIEW RECEIPTS (last 10)");
    assert.equal(receipts(), "NO_RECEIPTS");
    const row = (n, more = {}) => ({
      ts: `2026-12-28T00:${n + 10}:00Z`, role: "review", model: "claude-opus-5-6", status: "ok", verdict: "approved", open_blocking: 0,
      session_cost_usd: 1.25, session_id: `sid-${n}`, ...more,
    });
    const line = (n, role = "review", said = "verdict=approved\tblockers=0\t$1.25") => `2026-12-28T00:${n + 10}:00Z\t${role}\tclaude-opus-5-6\tok\t${said}\tsid-${n}`;
    write(path.join(repo.git, "collab/runs/r-1/receipt.json"), JSON.stringify(row(1)));
    const ledger = path.join(repo.telemetry, "runs.jsonl");
    write(ledger, `${JSON.stringify(row(0, { role: "implement" }))}\n`);
    assert.equal(receipts(), line(1), "the ledger has no review yet");

    const rows = Array.from({ length: 12 }, (_, i) => row(i + 2, i % 2 ? { role: "rereview", verdict: null, open_blocking: null, session_cost_usd: null } : {}));
    write(ledger, ["{broken", "[]", ...rows.flatMap((one) => [one, row(50, { role: "implement" }), row(51, { role: "architect" })]).map((one) => JSON.stringify(one)), ""].join("\n"));
    const expected = rows.map((_, i) => (i % 2 ? line(i + 2, "rereview", "verdict=-\tblockers=-\t$0") : line(i + 2))).reverse().slice(0, 10);
    assert.deepEqual(receipts().split("\n"), expected, "the newest first");
  });

  test("section 5 has a short line for each process, with the OUTDIR of a run", () => {
    const repo = new Repo();
    const processes = (lines) => {
      const ps = stubBin("bin-ps", "ps", `cat <<'EOF'\n${lines.join("\n")}\nEOF`);
      return section(repo.run(SCRIPTS.reconcile, ["main"], { PATH: `${ps}:${ENV.PATH}` }).stdout, "5. LIVE LOCAL CLAUDE / BUILD PROCESSES").split("\n");
    };
    assert.deepEqual(processes(["  1 00:01 /sbin/launchd", "  2 00:01 vim claude.md"]), ["NONE"]);
    const schema = `--json-schema {"type":"${"x".repeat(5000)}"}`;
    const runner = " 11 10:00 /bin/bash ./claude-run.sh implement -p p.md -C /w -o /tmp/out-1 -T T2-localized";
    const claude = ` 12 09:59 claude -p --model claude-opus-5-6 --settings /tmp/out-1/settings.json ${schema}`;
    assert.deepEqual(processes([runner, claude, " 13 01:00 gradle -o build", "  1 00:01 /sbin/launchd"]), [
      `${runner.trim()} -o /tmp/out-1`,
      `${claude.slice(0, 100)} -o /tmp/out-1`,
      " 13 01:00 gradle -o build",
    ]);
    assert.equal(processes(Array.from({ length: 30 }, (_, i) => ` ${i + 10} 00:01 pnpm test`)).length, 20);
  });
});
