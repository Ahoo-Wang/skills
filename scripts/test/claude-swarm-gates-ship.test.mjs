import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import {
  CB, PLUGIN, SCRIPTS, TMP, write, writeLines, GH_BROKEN, GH_SHIPS, PYTHON_BROKEN, ENV, git, nextRepoCount, Repo, docsRepo, section, NO_HOME,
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
    const r = repo.shipGate([], { PATH: `${PYTHON_BROKEN}:${ENV.PATH}` });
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
    // Without moving feat/x's scope aside, preflight itself blocks the elsewhere review (QF-15).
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
    const preRefused = qf15.cb(
      "preflight", "--role", "review", "--branch", "feat/other", "--base", "origin/main",
      "--session-id", "sid-evade", "--ticket", path.join(qf15.out, "t-evade.json"), "--receipt", path.join(qf15.out, "r-evade.json"),
    );
    assert.equal(preRefused.status, 76, preRefused.stdout + preRefused.stderr);
    assert.match(preRefused.stderr, /rule=missing_contract/);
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

  test("W4-4: ship.sh logs to the repository only when AHOO_SWARM_STATE_DIR is set to nothing, also with a HOME", () => {
    const PATH = `${GH_SHIPS}:${ENV.PATH}`;
    /** The shipped events in the ledger below HOME, where other scripts may log as well. */
    const shippedBelow = (home) => {
      const file = path.join(home, ".gemini/config/state/ahoo-claude-swarm/ship_events.jsonl");
      return fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").filter((line) => line.includes('"SHIPPED"')) : [];
    };
    for (const [AHOO_SWARM_STATE_DIR, count] of [["", 0], [undefined, 1]]) {
      const repo = new Repo();
      const HOME = path.join(repo.out, "home");
      fs.mkdirSync(HOME);
      const r = repo.ship([], { HOME, AHOO_SWARM_STATE_DIR, PATH });
      assert.equal(r.status, 0, r.stdout + r.stderr);
      assert.equal(repo.lastShipEvent().event, "SHIPPED");
      assert.equal(shippedBelow(HOME).length, count);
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

describe("ship-gate.sh: the pre-push hook is mandatory (1A), the global ledger is not (W4-4)", () => {
  const MANUAL = `python3 -B -I -S '${CB}' pre-push --remote "$1" --url "$2"`;
  /** Has git run this pre-push hook, which belongs to a manager that several repositories share. */
  const shareHook = (repo, text, mode = 0o755) => {
    const hook = path.join(repo.out, "shared-hooks/pre-push");
    write(hook, text);
    fs.chmodSync(hook, mode);
    git(repo.work, "config", "core.hooksPath", path.dirname(hook));
  };
  const assertMissing = (repo, r) => {
    repo.assertHold(r, "push_hook_missing", { detail: "push_hook_missing" });
    assert.match(r.stdout, /^HOLD: push_hook_missing: mandatory pre-push gate hook is not installed \(/m);
    assert.ok(r.stdout.includes(`python3 -B -I -S "${CB}" install-hooks --cwd "${repo.work}"`), r.stdout);
  };

  test("without the hook nothing ships, and nobody installs it silently; --local-only needs none", () => {
    const repo = new Repo({ installHook: false });
    const hook = path.join(repo.git, "hooks/pre-push");
    assertMissing(repo, repo.shipGate());
    const shipped = repo.ship([], { PATH: `${GH_SHIPS}:${ENV.PATH}` });
    assert.equal(shipped.status, 75, shipped.stdout + shipped.stderr);
    assert.equal(git(repo.work, "ls-remote", "origin", "refs/heads/feat/x"), "");
    assert.equal(fs.existsSync(hook), false);

    repo.assertOk(repo.shipGate(["--local-only"]));
    assert.equal(fs.existsSync(hook), false);

    repo.mustCb("install-hooks");
    repo.assertOk(repo.shipGate());
  });

  test("a hook of somebody else is no gate, and neither is one that git does not run", () => {
    const repo = new Repo({ installHook: false });
    const hook = path.join(repo.git, "hooks/pre-push");
    write(hook, "#!/bin/sh\nexit 0\n", 0o755);
    assertMissing(repo, repo.shipGate());
    assert.equal(fs.readFileSync(hook, "utf8"), "#!/bin/sh\nexit 0\n");
    fs.rmSync(hook);

    for (const [text, mode] of [
      [`#!/bin/sh\n${MANUAL}\n`, 0o644],
      [`#!/bin/sh\n# ${MANUAL}\nexit 0\n`],
      [`#!/bin/sh\nexit 0 # ${MANUAL}\n`],
      [`#!/bin/sh\n${MANUAL.replace("circuit-breaker.py", "circuit-breaker.py.old")}\n`],
      ["#!/bin/sh\npython3 circuit-breaker.py status\n"],
    ]) {
      shareHook(repo, text, mode);
      assertMissing(repo, repo.shipGate());
      repo.assertOk(repo.shipGate(["--local-only"]));
    }
  });

  test("the line in a shared hook of core.hooksPath counts, with and without the hook of install-hooks", () => {
    for (const installHook of [false, true]) {
      const repo = new Repo({ installHook });
      shareHook(repo, `#!/bin/sh\nset -e\n${MANUAL}\n`);
      repo.assertOk(repo.shipGate());
      assert.equal(fs.existsSync(path.join(repo.git, "hooks/pre-push")), installHook);
    }
  });

  test("F-03: the line counts as a command of its own, however it is written", () => {
    const repo = new Repo({ installHook: false });
    const ARGS = 'pre-push --remote "$1" --url "$2"';
    const DIR = path.dirname(CB);
    for (const text of [
      `python3 -B -I -S \\\n  '${CB}' \\\n  pre-push \\\n  --remote "$1" --url "$2"`,
      `CB='${CB}'\npython3 -B -I -S "$CB" ${ARGS}`,
      `DIR="${DIR}"; CB="\${DIR}/circuit-breaker.py"\nexport CB\nexec /usr/bin/python3 -BIS "$CB" ${ARGS}`,
      `CB="$(cd "$(dirname "$0")" && pwd)/circuit-breaker.py"\npython3.12 -u "$CB" ${ARGS}`,
      `exec '${CB}' ${ARGS}`,
      `env LC_ALL=C PYTHONUTF8=1 python3 '${CB}' ${ARGS} # || true`,
      `input=$(cat)\nprintf '%s\\n' "$input" | ${MANUAL} 2>&1 || exit $?\necho pushed`,
      `if command -v python3 >/dev/null 2>&1; then\n  ${MANUAL} || { echo 'refused' >&2; exit 1; }\nfi`,
      `cat <<'EOF' >/dev/null\nit's a note\nEOF\n${MANUAL}`,
      `set -o pipefail\n${MANUAL} | tee /dev/null`,
    ]) {
      shareHook(repo, `#!/bin/sh\n${text}\n`);
      const r = repo.shipGate();
      assert.equal(r.status, 0, `${text}\n${r.stdout}${r.stderr}`);
    }
  });

  test("F-03: a hint about the line is no gate, and neither is a call whose exit code is thrown away", () => {
    const repo = new Repo({ installHook: false });
    for (const text of [
      'echo "hint: run circuit-breaker.py install-hooks for the pre-push gate"',
      `echo ${MANUAL}`,
      `echo '${MANUAL.replaceAll("'", "")}'`,
      `cat <<EOF\n${MANUAL}\nEOF`,
      "python3 circuit-breaker.py status pre-push",
      `python3 -m py_compile '${CB}' pre-push`,
      "grep pre-push circuit-breaker.py",
      `CB='${CB}'; echo "$CB" pre-push`,
      `CB='${CB}.old'; python3 "$CB" pre-push`,
      `${MANUAL} || true`,
      `${MANUAL} || :`,
      `${MANUAL} \\\n  || true`,
      `${MANUAL} ||\n  /usr/bin/true`,
      `${MANUAL} 2>/dev/null && echo ok || :`,
      `{ ${MANUAL}; } || true`,
      `(\n${MANUAL}\n) || :`,
      `${MANUAL} || { true; }`,
      `${MANUAL} || exit 0`,
      `${MANUAL} || echo 'not reviewed' >&2`,
      `${MANUAL} | tee /dev/null`,
      `${MANUAL} &`,
      `echo "unclosed\n${MANUAL}`,
    ]) {
      shareHook(repo, `#!/bin/sh\n${text}\n`);
      const r = repo.shipGate();
      assert.equal(r.status, 75, `${text}\n${r.stdout}${r.stderr}`);
      assertMissing(repo, r);
    }
  });

  test("F-06: the line counts with other commands behind it when its failure ends the hook", () => {
    const repo = new Repo({ installHook: false });
    for (const text of [
      `#!/bin/sh\nset -e\n${MANUAL}\necho x`,
      `#!/bin/sh\nset -o errexit\n${MANUAL}\necho x`,
      `#!/bin/sh -e\n${MANUAL}\necho x`,
      `#!/bin/sh\n${MANUAL} || exit $?\ngit lfs pre-push "$@"`,
      `#!/bin/sh\n${MANUAL} || { rc=$?; echo no; exit $rc; }\necho x`,
      `#!/bin/sh\nif ! ${MANUAL}; then echo no; exit 1; fi\necho x`,
      `#!/bin/sh\n${MANUAL}\nrc=$?\necho x\nexit $rc`,
      `#!/bin/sh\n${MANUAL}\nif [ $? -ne 0 ]; then exit 1; fi\necho x`,
    ]) {
      shareHook(repo, `${text}\n`);
      const r = repo.shipGate();
      assert.equal(r.status, 0, `${text}\n${r.stdout}${r.stderr}`);
    }
  });

  test("F-06: it is no gate when the hook goes on after a refusal, or ends well", () => {
    const repo = new Repo({ installHook: false });
    for (const text of [
      `${MANUAL}\necho lint ok`,
      `${MANUAL}; git lfs pre-push "$@"`,
      `set -e\nset +e\n${MANUAL}\necho x`,
      `set -e\n${MANUAL} && echo ok\necho x`,
      `set -e\n{ ${MANUAL}; echo x; } || true`,
      `${MANUAL} || { echo no; }\necho x`,
      `${MANUAL} || { echo no; exit $?; }\necho x`, // the exit code of `echo`
      `if ! ${MANUAL}; then exit $?; fi`, // 0, because of the `!`
      `if ! ${MANUAL}; then echo no; fi`,
      `${MANUAL}\nrc=$?\necho x`,
      `(${MANUAL} || exit 1)\necho x`,
    ]) {
      shareHook(repo, `#!/bin/sh\n${text}\n`);
      const r = repo.shipGate();
      assert.equal(r.status, 75, `${text}\n${r.stdout}${r.stderr}`);
      assertMissing(repo, r);
    }
  });

  /** Whether the shared hooks with these texts count as the gate, or hold what is shipped. */
  const assertGates = (repo, texts, isGate) => {
    for (const text of texts) {
      shareHook(repo, text.startsWith("#!") ? text : `#!/bin/sh\n${text}\n`);
      const r = repo.shipGate();
      assert.equal(r.status, isGate ? 0 : 75, `${text}\n${r.stdout}${r.stderr}`);
      if (!isGate) assertMissing(repo, r);
    }
  };

  /** The shape of the pre-push.sample of git: a loop that reads what is pushed, and `exit 0` at the end. */
  const SAMPLE = [
    "#!/bin/sh", 'remote="$1"', 'url="$2"', "", "zero=$(git hash-object --stdin </dev/null | tr '[0-9a-f]' '0')", "",
    "while read local_ref local_oid remote_ref remote_oid", "do", '\tif test "$local_oid" = "$zero"', "\tthen", "\t\t# Handle delete", "\t\t:", "\telse",
    '\t\tif test "$remote_oid" = "$zero"', "\t\tthen", '\t\t\trange="$local_oid"', "\t\telse", '\t\t\trange="$remote_oid..$local_oid"', "\t\tfi", "",
    "\t\tcommit=$(git rev-list -n 1 --grep '^WIP' \"$range\")", '\t\tif test -n "$commit"', "\t\tthen",
    '\t\t\techo >&2 "Found WIP commit in $local_ref, not pushing"', "\t\t\texit 1", "\t\tfi", "\tfi", "done", "", "exit 0", "",
  ].join("\n");

  test("CR-01: a line that the hook never reaches is no gate", () => {
    const repo = new Repo({ installHook: false });
    const shipped = path.join(repo.git, "hooks/pre-push.sample"); // only where git has its templates
    const samples = [SAMPLE, ...(fs.existsSync(shipped) ? [fs.readFileSync(shipped, "utf8")] : [])];
    assertGates(repo, [
      ...samples.map((text) => `${text}${MANUAL} || exit $?\n`),
      `exit 0\n${MANUAL} || exit $?`,
      `return 0\n${MANUAL} || exit $?`,
      `exec git-lfs pre-push "$@"\n${MANUAL} || exit $?`,
      `if command -v a >/dev/null; then exec a; else exit 1; fi\n${MANUAL} || exit $?`,
      `if false; then ${MANUAL} || exit $?; fi`,
      `if :; then npm test; else ${MANUAL} || exit $?; fi`,
      `false && ${MANUAL}`,
      `pre() { ${MANUAL} || exit $?; }\nnpm test`,
      `function pre { ${MANUAL} || exit $?; }\nnpm test`,
      `pre() { ${MANUAL} || exit $?; }\nexit 0\npre || exit $?`,
      `pre() { ${MANUAL} || exit $?; }\nif false; then pre || exit $?; fi`,
    ], false);
    // The control: it is reached, or at least nothing says that it is not.
    assertGates(repo, [
      `pre() { ${MANUAL} || exit $?; }\npre || exit $?`,
      `function pre { ${MANUAL} || exit $?; }\npre\nnpm test`,
      `pre() { ${MANUAL} || return 1; }\npre || exit $?\nnpm test`,
      `exec 2>&1\n${MANUAL} || exit $?`,
      `if [ -t 1 ]; then echo hi; else exit 1; fi\n${MANUAL} || exit $?`,
      `[ -n "$NOTHING" ] && exit 0\n${MANUAL} || exit $?`,
    ], true);
  });

  test("CR-09: helper functions that call each other many times are read quickly", () => {
    const repo = new Repo({ installHook: false });
    /** Six levels of functions, each of which calls the next one six times. */
    const nested = (last) => [
      ...Array.from({ length: 6 }, (_, i) => `step${i}() { ${`step${i + 1}; `.repeat(6)}}`), `step6() { ${last}; }`, "step0 || exit $?",
    ].join("\n");
    const start = Date.now();
    assertGates(repo, [nested("npm test"), nested("step0")], false); // the second one goes round in a circle
    const took = Date.now() - start;
    assert.ok(took < 10_000, `${took} ms`);
    assertGates(repo, [
      nested(`${MANUAL} || exit $?`),
      `a() { [ -n "$AGAIN" ] && b; ${MANUAL} || exit $?; }\nb() { a; }\nb`,
    ], true);
  });

  test("CR-05: what is made of its exit code has to end the hook after a refusal, and not after a success", () => {
    const repo = new Repo({ installHook: false });
    assertGates(repo, [
      `${MANUAL}; rc=$?; [ $rc -ne 0 ] || exit $rc; npm test`,
      `${MANUAL}; rc=$?; [ $rc -eq 0 ] && exit $rc; npm test`,
      `${MANUAL}; if [ $? -gt 1 ]; then exit 1; fi; npm test`,
      `${MANUAL}; if [ $? -ne 0 ] && [ -t 0 ]; then exit 1; fi; npm test`,
      `${MANUAL}; if [ $? = 0 ]; then exit 1; fi; npm test`,
      `${MANUAL}; if [ $? -ne 0 ]; then exit 0; fi; npm test`,
      `${MANUAL} || return 1; npm test`,
    ], false);
    assertGates(repo, [
      `${MANUAL}; rc=$?; [ $rc -eq 0 ] || exit $rc; npm test`,
      `${MANUAL}; rc=$?; [ "$rc" != "0" ] && exit $rc; npm test`,
      `${MANUAL}; if [ $? -ne 0 ]; then exit 1; fi; npm test`,
    ], true);
  });

  test("CR-02: it is no gate without what git writes to the hook", () => {
    const repo = new Repo({ installHook: false });
    assertGates(repo, [
      `git lfs pre-push "$@"\n${MANUAL} || exit $?`,
      `while read -r a b c d; do echo "$a"; done\n${MANUAL} || exit $?`,
      `cat >/dev/null\n${MANUAL} || exit $?`,
      `input=$(cat)\n${MANUAL} || exit $?`,
      `exec </dev/null\n${MANUAL} || exit $?`,
      `exec 0</dev/null\n${MANUAL} || exit $?`,
      `${MANUAL} < /dev/null || exit $?`,
      `${MANUAL} <<< "" || exit $?`,
      `${MANUAL} <<EOF || exit $?\nEOF`,
      `input=$(cat)\nprintf '%s\\n' "$input" | ${MANUAL} </dev/null || exit $?`,
    ], false);
    assertGates(repo, [
      `input=$(cat)\nprintf '%s\\n' "$input" | ${MANUAL} || exit $?\nprintf '%s\\n' "$input" | git lfs pre-push "$@"`,
      `cat README.md\n${MANUAL} || exit $?`,
      `cat </dev/null\n${MANUAL} || exit $?`,
      `while read -r a; do echo "$a"; done </dev/null\n${MANUAL} || exit $?`,
      `exec 3</dev/null\n${MANUAL} || exit $?`,
    ], true);
  });

  test("FR4 R-02: a filter that names no file uses up what git writes to the hook", () => {
    const repo = new Repo({ installHook: false });
    const behind = (text) => `${text}\n${MANUAL} || exit $?`;
    assertGates(repo, [
      "grep -q refs/heads/main", "grep -qe x", "grep -m 1 x", "grep --max-count 1 x", "grep --regexp=x", "grep -qF -- -x", "grep -q x -", "if grep -q refs/heads/main; then echo main; fi",
      "refs=$(awk '{print $3}')", "awk -F: '{print $1}'", "awk -v a=b '{print a}' x=1", "ref=$(cut -d' ' -f3)", 'ref="$(cut -d \' \' -f 3)"', "cut --delimiter ' ' --fields 3",
      "sed -n '1p'", "sed -n -e 1p", "sed --expression 1p", "head -n 1", "head -n1", "tail -n 1", "wc -l", "wc --lines", "sort", "sort -k 1,1", "uniq -c", "uniq -f 1", "tr a b",
      "jq .", "jq --arg a b .x", "jq --slurpfile a f .x", "jq -n '[inputs]'", "cat /dev/stdin", "command cat", "command -p cat", "command -- cat", "command grep -q x",
    ].map(behind), false);
    // The control: each of these leaves it alone, so all of them together do.
    assertGates(repo, [[
      "grep -q x README.md", "grep -qe x README.md", "grep -m 1 x README.md", "grep --max-count 1 x README.md", "grep --regexp x -- README.md", "grep -rq x", "grep --recursive x",
      "echo x | grep -q x", "awk '{print $3}' README.md", "awk -F: -f prog.awk README.md", "awk 'BEGIN { print 1 }'", "ref=$(git rev-parse HEAD | cut -d' ' -f3)", "cut -d' ' -f3 README.md",
      "sed -n '1p' README.md", "sed -ne 1p README.md", "sed -i '' s/a/b/ README.md", "head -n 1 README.md", "head -n1 README.md", "tail -n 1 README.md", "wc -l README.md", "wc --lines README.md",
      "wc -l < README.md", "sort -k 1,1 README.md", "uniq -f 1 README.md", "echo a | tr a b", "tr a b </dev/null", "jq . package.json", "jq --arg a b .x package.json",
      "jq -n '{a: 1}'", "jq -rn --arg a b '$a'", "command -v cat", "command -pv grep", "command cat README.md", "command cat </dev/null", "echo grep -q x",
    ].join("\n")].map(behind), true);
  });

  test("CR-01 & CR-02: the hold says where the line belongs, and its form for a hook with another reader is a gate", () => {
    const repo = new Repo({ installHook: false });
    const said = repo.shipGate();
    assertMissing(repo, said);
    assert.match(said.stdout, /at the top of the hook, before any exit, exec, or command that reads standard input \(e\.g\. git lfs pre-push\)/);
    const [, form] = /\n( {2}input=\$\(cat\)\n(?: {2}printf .*\n)+)/.exec(said.stdout) ?? [];
    assert.ok(form, said.stdout);
    assertGates(repo, [form.trimEnd()], true);
  });

  /**
   * What `husky` (v9) leaves: git runs the wrapper that it has generated in .husky/_, and that runs .husky/pre-push of the
   * user with `sh`, executable or not.
   */
  const useHusky = (repo, text, { mode = 0o644, wrapper = '. "$(dirname "$0")/h"', wrapperMode = 0o755 } = {}) => {
    const dir = path.join(repo.work, ".husky");
    write(path.join(dir, "_/h"), [
      "#!/usr/bin/env sh", 'n=$(basename "$0")', 's=$(dirname "$(dirname "$0")")/$n', '[ ! -f "$s" ] && exit 0', 'sh -e "$s" "$@"', "",
    ].join("\n"));
    write(path.join(dir, "_/pre-push"), `#!/usr/bin/env sh\n${wrapper}\n`);
    fs.chmodSync(path.join(dir, "_/pre-push"), wrapperMode);
    fs.rmSync(path.join(dir, "pre-push"), { force: true });
    if (text !== null) {
      write(path.join(dir, "pre-push"), text);
      fs.chmodSync(path.join(dir, "pre-push"), mode);
    }
    write(path.join(repo.git, "info/exclude"), ".husky/\n"); // committed in reality, and nothing that this test is about
    git(repo.work, "config", "core.hooksPath", ".husky/_");
  };

  test("F-02: behind the wrapper of Husky v9, the line in .husky/pre-push counts, and ship.sh pushes through it", () => {
    for (const installHook of [false, true]) {
      const repo = new Repo({ installHook });
      for (const [mode, text] of [
        [0o644, `${MANUAL}\n`],
        [0o644, `${MANUAL}\nnpm test\n`], // F-06: Husky runs it with `sh -e`
        [0o755, `#!/bin/sh\nnpm test --if-present\nCB='${CB}'\npython3 -B -I -S "$CB" pre-push --remote "$1" --url "$2"\n`],
      ]) {
        useHusky(repo, text, { mode });
        repo.assertOk(repo.shipGate());
      }
      useHusky(repo, `${MANUAL}\n`);
      const shipped = repo.ship([], { PATH: `${GH_SHIPS}:${ENV.PATH}` });
      assert.equal(shipped.status, 0, shipped.stdout + shipped.stderr);
      assert.equal(git(repo.work, "ls-remote", "origin", "refs/heads/feat/x").split("\t")[0], git(repo.work, "rev-parse", "HEAD"));
    }
  });

  test("F-02: without it, the hold names .husky/pre-push and not the generated wrapper", () => {
    const repo = new Repo({ installHook: false });
    const durable = path.join(repo.work, ".husky/pre-push");
    for (const [text, options] of [
      [null], ["npm test\n"], [`${MANUAL} || true\n`], ['echo "run circuit-breaker.py pre-push"\n'],
      [`${MANUAL}\n`, { wrapper: "exit 0" }], // git runs it, but it does not run .husky/pre-push
    ]) {
      useHusky(repo, text, options);
      const r = repo.shipGate();
      repo.assertHold(r, "push_hook_missing", { detail: "push_hook_missing" });
      assert.ok(r.stdout.startsWith(`HOLD: push_hook_missing: mandatory pre-push gate hook is not installed (${durable})\n`), r.stdout);
      assert.ok(r.stdout.includes(`\n  python3 -B -I -S "${CB}" pre-push --remote "$1" --url "$2" || exit $?\n`), r.stdout);
      assert.ok(!r.stdout.includes(".husky/_"), r.stdout);
      repo.assertOk(repo.shipGate(["--local-only"]));
    }

    // With the hook of install-hooks beside it, that is a bypass.
    git(repo.work, "config", "--unset", "core.hooksPath");
    repo.mustCb("install-hooks");
    useHusky(repo, "npm test\n");
    const r = repo.shipGate();
    repo.assertReject(r, "hooks_path_bypass");
    assert.ok(r.stderr.includes(`git runs ${durable} before a push`), r.stderr);
  });

  test("F-09: with the line in .husky/pre-push, a wrapper that is missing or not executable is what has to be mended", () => {
    const repo = new Repo({ installHook: false });
    const durable = path.join(repo.work, ".husky/pre-push");
    const wrapper = path.join(repo.work, ".husky/_/pre-push");
    const removeWrappers = () => fs.rmSync(path.dirname(wrapper), { recursive: true });
    const assertMissingWrapper = (said) => {
      assert.ok(said.includes(`The gate line is already in ${durable}, but the Husky wrapper ${wrapper} is missing`), said);
      assert.ok(said.includes(`\n  (cd "${repo.work}" && npm install)\n`), said);
    };
    const holds = () => {
      const r = repo.shipGate();
      repo.assertHold(r, "push_hook_missing", { detail: "push_hook_missing" });
      assert.ok(r.stdout.startsWith(`HOLD: push_hook_missing: mandatory pre-push gate hook is not installed (${durable})\n`), r.stdout);
      return r.stdout;
    };

    // A fresh worktree has what is committed, and `.husky/_` is not.
    for (const text of [`${MANUAL}\n`, `${MANUAL} || exit $?\nnpm test\n`, `${MANUAL}\nnpm test\n`]) {
      useHusky(repo, text);
      removeWrappers();
      const said = holds();
      assertMissingWrapper(said);
      assert.ok(!said.includes("Add this line"), said);
    }
    // Without the line, that is still what comes first.
    useHusky(repo, "npm test\n");
    removeWrappers();
    const unwired = holds();
    assert.ok(unwired.includes("Add this line to that file"), unwired);
    assert.ok(!unwired.includes("is missing"), unwired);

    useHusky(repo, `${MANUAL}\n`, { wrapperMode: 0o644 });
    const said = holds();
    assert.ok(said.includes(`the Husky wrapper ${wrapper} is not executable`), said);
    assert.ok(said.includes(`\n  chmod +x "${wrapper}"\n`), said);
    assert.ok(!said.includes("Add this line"), said);
    fs.chmodSync(wrapper, 0o755);
    repo.assertOk(repo.shipGate());

    // The same behind the bypass of an installed hook.
    git(repo.work, "config", "--unset", "core.hooksPath");
    repo.mustCb("install-hooks");
    useHusky(repo, `${MANUAL}\n`);
    removeWrappers();
    const r = repo.shipGate();
    repo.assertReject(r, "hooks_path_bypass");
    assertMissingWrapper(r.stderr);
  });

  test("W4-4: an empty AHOO_SWARM_STATE_DIR turns the global ledger off, and without one it is below HOME", () => {
    const repo = new Repo();
    const HOME = path.join(repo.out, "home");
    const ledger = path.join(HOME, ".gemini/config/state/ahoo-claude-swarm");
    fs.mkdirSync(HOME);
    repo.approve();

    let r = repo.shipGate([], { HOME, AHOO_SWARM_STATE_DIR: "" });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    const event = repo.lastShipEvent();
    assert.equal(event.event, "GATE_OK");
    assert.equal(fs.existsSync(path.join(ledger, "ship_events.jsonl")), false);
    assert.equal(fs.existsSync(path.join(repo.stateDir, "ship_events.jsonl")), false);

    r = repo.shipGate([], { HOME, AHOO_SWARM_STATE_DIR: undefined });
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.deepEqual(repo.lastShipEvent(ledger), repo.lastShipEvent());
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
  const CLAIM_CHECK = "skills/swarm-coordination/scripts/claim-check.py";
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

  test("F-01: a claim-check.py that was cut short holds what may be claimed", () => {
    const repo = new Repo();
    repo.approve();
    const now = Math.floor(Date.now() / 1000);
    write(path.join(repo.git, "collab/claims/core/claim.json"), JSON.stringify({
      bucket: "core", owner: "lane-2", branch: "feat/y", acquired_at: now - 60, expires_at: now + 3600, paths: ["src/**"],
    }));
    repo.assertHold(gateWith()(repo), "claim_conflict", { detail: "claim_conflict" });

    const r = gateWith(CLAIM_CHECK, withoutCall(CLAIM_CHECK))(repo);
    repo.assertHold(r, "claim_unreadable", { detail: "claim_unreadable" });
    assert.match(r.stderr, /^ERROR: \S+\/claim-check\.py is missing or was cut short/m);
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
    const at = ["2. ACTIVE HOTSPOT CLAIMS", "2C. OPEN CIRCUIT BREAKERS", "3. RECENT REVIEW RECEIPTS", "4. OPEN PRS", "5. LIVE LOCAL"].map(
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
});
