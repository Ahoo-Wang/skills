import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import {
  SCRIPTS, write, readJson, readLines, writeLines, git, Repo, makeForgeStub,
} from "./lib/claude-swarm-ship-update-helpers.mjs";

describe("R7-07: sync-outcomes.sh ignores update SHIPPED events for first_push_green_inferred", () => {
  test("a PR first seen only via an update event has first_push_green_inferred=null while keeping attribution", () => {
    const repo = new Repo();
    const shaUpdate = "2222222222222222222222222222222222222222";
    const shaCreate = "1111111111111111111111111111111111111111";
    const shaReworked = "3333333333333333333333333333333333333333";

    writeLines(path.join(repo.telemetry, "ship_events.jsonl"), [
      // PR #101: opened by hand, updated once via ship.sh --update -> first-push green MUST be unknown (null)
      {
        ts: "2026-12-28T10:00:00Z", plugin_version: "1.0.0", repo: "work", forge: "github",
        branch: "feat/update-only", event: "SHIPPED", pr: 101, sha: shaUpdate, tree: "t101",
        merge_mode: "auto_merge_pinned", slice_id: "s-101", tier: "T2-localized",
        action: "update", prev_sha: "0000000000000000000000000000000000000000",
      },
      // PR #102: created via ship.sh, later updated, merged at updated SHA -> first-push green MUST be false
      {
        ts: "2026-12-28T10:05:00Z", plugin_version: "1.0.0", repo: "work", forge: "github",
        branch: "feat/create-then-update", event: "SHIPPED", pr: 102, sha: shaCreate, tree: "t102a",
        merge_mode: "auto_merge_pinned", slice_id: "s-102", tier: "T2-localized",
        action: "create",
      },
      {
        ts: "2026-12-28T10:15:00Z", plugin_version: "1.0.0", repo: "work", forge: "github",
        branch: "feat/create-then-update", event: "SHIPPED", pr: 102, sha: shaReworked, tree: "t102b",
        merge_mode: "auto_merge_pinned", slice_id: "s-102", tier: "T2-localized",
        action: "update", prev_sha: shaCreate,
      },
      // PR #103: created via ship.sh, merged at first SHA with green checks -> first-push green MUST be true
      {
        ts: "2026-12-28T10:20:00Z", plugin_version: "1.0.0", repo: "work", forge: "github",
        branch: "feat/create-green", event: "SHIPPED", pr: 103, sha: shaCreate, tree: "t103",
        merge_mode: "auto_merge_pinned", slice_id: "s-103", tier: "T2-localized",
        action: "create",
      },
    ]);

    const mergedPrs = [
      {
        number: 101, headRefName: "feat/update-only", headRefOid: shaUpdate,
        mergedAt: "2026-12-28T10:30:00Z", commits: [{}], files: [{}],
        statusCheckRollup: [{ status: "COMPLETED", conclusion: "SUCCESS" }],
      },
      {
        number: 102, headRefName: "feat/create-then-update", headRefOid: shaReworked,
        mergedAt: "2026-12-28T10:35:00Z", commits: [{}, {}], files: [{}],
        statusCheckRollup: [{ status: "COMPLETED", conclusion: "SUCCESS" }],
      },
      {
        number: 103, headRefName: "feat/create-green", headRefOid: shaCreate,
        mergedAt: "2026-12-28T10:40:00Z", commits: [{}], files: [{}],
        statusCheckRollup: [{ status: "COMPLETED", conclusion: "SUCCESS" }],
      },
    ];
    const ghBinDir = path.join(repo.out, "bin-sync");
    const ghBin = path.join(ghBinDir, "gh");
    const prsJson = path.join(ghBinDir, "merged.json");
    write(prsJson, JSON.stringify(mergedPrs));
    write(
      ghBin,
      `#!/bin/sh
case "$1 $2" in
  "repo view") echo "org/repo" ;;
  "pr list") cat "${prsJson}" ;;
  *) exit 1 ;;
esac
`,
      0o755,
    );

    const r = repo.run(SCRIPTS.syncOutcomes, ["main", "50"], {
      AHOO_SWARM_FORGE: "github",
      AHOO_SWARM_GH_BIN: ghBin,
    });
    assert.equal(r.status, 0, r.stdout + r.stderr);

    const byPr = Object.fromEntries(readLines(path.join(repo.telemetry, "synced_prs.jsonl")).map((row) => [row.pr, row]));
    assert.equal(byPr[101].slice_id, "s-101");
    assert.equal(byPr[101].first_ship_sha_matched, false);
    assert.equal(byPr[101].first_push_green_inferred, null, "update-only PR has unknown first_push_green_inferred");

    assert.equal(byPr[102].slice_id, "s-102");
    assert.equal(byPr[102].first_ship_sha_matched, false);
    assert.equal(byPr[102].first_push_green_inferred, false, "created then updated PR is not first-push green");

    assert.equal(byPr[103].slice_id, "s-103");
    assert.equal(byPr[103].first_ship_sha_matched, true);
    assert.equal(byPr[103].first_push_green_inferred, true, "created and merged at first SHA is first-push green");
  });
});

describe("W3-R15: required checks by name, and what moves between the gate and the merge", () => {
  const ship = (repo, stub, env = {}) => repo.run(SCRIPTS.ship, ["main", repo.receipt, "feat: change", repo.body], { ...stub.env, ...env });
  const enabled = (stub) => stub.calls().some((call) => call.startsWith("enable_auto_merge:"));
  const MODES = { github: "auto_merge_pinned", gitea: "auto_merge_scheduled" };

  test("W3-R15-01: forge_required_check_names tells names, none and unknown apart, and ship.sh enables auto-merge for names only", () => {
    const repo = new Repo();
    repo.approve();
    /** What both helpers say of a branch. */
    const ask = (forge, env, base = "main", slug = "org/repo") => {
      const call = `set -euo pipefail; . "${SCRIPTS.forge}"; for f in forge_required_check_names forge_check_required_checks; do "$f" ${forge} "${base}" "${slug}"; done`;
      const r = repo.run("-c", [call], env);
      assert.equal(r.status, 0, r.stdout + r.stderr);
      const [names, flags, ...rest] = r.stdout.split("\n");
      assert.deepEqual(rest, [""], r.stdout);
      return [JSON.parse(names), flags];
    };
    const NONE = [{ determined: true, names: [] }, "0 1"];
    const UNKNOWN = [{ determined: false, names: [] }, "0 0"];

    let prNumber = 100;
    for (const forge of ["github", "gitea"]) {
      for (const [name, opts, answer, note] of [
        ["names", { requiredChecks: ["lint", "ci"] }, [{ determined: true, names: ["ci", "lint"] }, "1 1"], null],
        ["none", { requiredChecks: false }, NONE, /NOTE: base branch 'main' has no required status checks/],
        ["an API error", { checksAnswer: "error" }, UNKNOWN, /NOTE: could not verify required status checks on 'main'/],
        ["no JSON", { checksAnswer: "NOT_JSON{{{" }, UNKNOWN, /NOTE: could not verify required status checks on 'main'/],
      ]) {
        const label = `${forge}: ${name}`;
        const stub = makeForgeStub(repo, { forge, prNumber: ++prNumber, autoMerge: false, ...opts });
        assert.deepEqual(ask(forge, stub.env), answer, label);
        const r = ship(repo, stub);
        assert.equal(r.status, 0, `${label}: ${r.stdout}${r.stderr}`);
        assert.match(r.stdout, new RegExp(`^SHIPPED pr=#${prNumber} .* mode=${note ? "open_manual" : MODES[forge]} `, "m"), label);
        assert.equal(enabled(stub), !note, label);
        if (note) assert.match(r.stderr, note, label);
        const event = repo.lastShipEvent();
        assert.equal(event.pr, prNumber, label);
        assert.deepEqual(event.required_checks, note ? undefined : ["ci", "lint"], label);
      }
    }

    // The shapes in which Gitea can answer. The first rule that matches decides.
    const rule = (more) => ({ rule: "main", status_check_required: true, status_checks: ["ci"], ...more });
    for (const [rules, answer] of [
      [null, NONE],
      [{ message: "oops" }, UNKNOWN],
      [[7], UNKNOWN],
      [[rule({ rule: 7 })], UNKNOWN],
      [[rule({ rule: "" })], NONE],
      [[rule({ rule: "{main,dev}" }), rule()], UNKNOWN],
      [[rule({ rule: "rel/*" })], NONE],
      [[rule({ rule: "m*n" })], [{ determined: true, names: ["ci"] }, "1 1"]],
      [[rule({ status_checks: ["b", "a", "", "b"] })], [{ determined: true, names: ["a", "b"] }, "1 1"]],
      [[rule({ status_checks: null })], NONE],
      [[rule({ status_checks: "ci" })], UNKNOWN],
      [[rule({ status_checks: ["ci", 7] })], UNKNOWN],
      [[rule({ status_check_required: false }), rule({ rule: "**" })], NONE],
    ]) {
      const text = JSON.stringify(rules);
      assert.deepEqual(ask("gitea", makeForgeStub(repo, { forge: "gitea", checksAnswer: text }).env), answer, text);
    }

    // On GitHub it has to be one array of names; branch protection and rulesets, page by page, are taken together.
    for (const text of ["[1]", '"ci"', "3", '["ci"]\n["lint"]', "", '{"message":"oops"}']) {
      assert.deepEqual(ask("github", makeForgeStub(repo, { forge: "github", checksAnswer: text }).env), UNKNOWN, text);
    }
    const gh = (name, body) => {
      const bin = path.join(repo.out, name);
      write(bin, `#!/bin/sh\ncase "$*" in\n${body}\nesac\n`, 0o755);
      return { AHOO_SWARM_FORGE: "github", AHOO_SWARM_GH_BIN: bin };
    };
    const rulesets = gh("gh-rulesets", `  *"/branches/release%2F1.x/protection/"*) echo "gh: Branch not protected (HTTP 404)" >&2; exit 1 ;;
  "api --paginate repos/org/repo/rules/branches/release%2F1.x "*) echo '["lint","ci"]'; echo '["ci"]' ;;
  *) echo "unexpected gh: $*" >&2; exit 1 ;;`);
    assert.deepEqual(ask("github", rulesets, "release/1.x"), [{ determined: true, names: ["ci", "lint"] }, "1 1"]);
    const half = gh("gh-half", `  *"/protection/"*) echo '["ci"]' ;;
  *) echo "HTTP 502" >&2; exit 1 ;;`);
    assert.deepEqual(ask("github", half), [{ determined: false, names: ["ci"] }, "1 0"], "what is known in any case");
    assert.deepEqual(ask("github", half, "main", ""), UNKNOWN, "without the name of the repository");

    // W3-N7: what is no list of rules says nothing, and above all not that there is none. gh runs --jq itself, as here.
    const LINT = [{ type: "deletion" }, { type: "required_status_checks", parameters: { required_status_checks: [{ context: "lint" }, { context: "" }] } }];
    const HALF = [{ determined: false, names: ["ci"] }, "1 0"];
    for (const [n, [rules, answer]] of [
      [{}, HALF],
      [{ message: "Not Found" }, HALF],
      [null, HALF],
      ["text", HALF],
      [[], [{ determined: true, names: ["ci"] }, "1 1"]],
      [LINT, [{ determined: true, names: ["ci", "lint"] }, "1 1"]],
    ].entries()) {
      const bin = path.join(repo.out, `gh-rules-${n}`);
      write(`${bin}.json`, `${JSON.stringify(rules)}\n`);
      write(
        bin,
        `#!/bin/sh
expression= last=
for arg in "$@"; do
  [ "$last" != --jq ] || expression=$arg
  last=$arg
done
case "$*" in
  *"/protection/"*) echo '["ci"]' ;;
  *"/rules/branches/"*) exec jq -c "$expression" "${bin}.json" ;;
  *) echo "unexpected gh: $*" >&2; exit 1 ;;
esac
`,
        0o755,
      );
      assert.deepEqual(ask("github", { AHOO_SWARM_FORGE: "github", AHOO_SWARM_GH_BIN: bin }), answer, JSON.stringify(rules));
    }
  });

  test("W3-R15-02: AHOO_SWARM_REQUIRED_CHECKS leaves the PR to be merged by hand while the base does not require all of them", () => {
    const repo = new Repo();
    repo.approve();
    for (const forge of ["github", "gitea"]) {
      for (const [opts, missing] of [
        [{ requiredChecks: ["ci"] }, "lint"],
        [{ requiredChecks: false }, "ci, lint"],
        [{ checksAnswer: "error" }, "ci, lint"],
      ]) {
        const stub = makeForgeStub(repo, { forge, prNumber: 91, autoMerge: false, ...opts });
        const r = ship(repo, stub, { AHOO_SWARM_REQUIRED_CHECKS: " ci, lint ,," });
        assert.equal(r.status, 0, r.stdout + r.stderr);
        assert.match(r.stdout, /^SHIPPED pr=#91 .* mode=open_manual /m);
        const note = `NOTE: base branch 'main' is missing required check(s) from AHOO_SWARM_REQUIRED_CHECKS: ${missing}; left PR #91 open without --auto.`;
        assert.ok(r.stderr.split("\n").includes(note), r.stderr);
        assert.equal(enabled(stub), false);
        const event = repo.lastShipEvent();
        assert.deepEqual([event.merge_mode, "required_checks" in event], ["open_manual", false]);
      }
      for (const [expected, required] of [["ci,lint", ["lint", "ci", "docs"]], [" , ", ["docs"]]]) {
        const stub = makeForgeStub(repo, { forge, prNumber: 92, autoMerge: false, requiredChecks: required });
        const r = ship(repo, stub, { AHOO_SWARM_REQUIRED_CHECKS: expected });
        assert.equal(r.status, 0, r.stdout + r.stderr);
        assert.match(r.stdout, new RegExp(`^SHIPPED pr=#92 .* mode=${MODES[forge]} `, "m"));
        assert.equal(enabled(stub), true);
        assert.deepEqual(repo.lastShipEvent().required_checks, [...required].sort());
        assert.deepEqual(repo.lastShipEvent(repo.stateDir), repo.lastShipEvent());
      }
    }
  });

  test("REQUIRED-CHECKS-COMMA: a check whose name has a comma in it is named in a JSON array, or on a line of its own", () => {
    const repo = new Repo();
    repo.approve();
    const MATRIX = "test (18, ubuntu-latest)";
    const run = (expected, requiredChecks) => {
      const stub = makeForgeStub(repo, { forge: "github", prNumber: 94, autoMerge: false, requiredChecks });
      const r = ship(repo, stub, { AHOO_SWARM_REQUIRED_CHECKS: expected });
      assert.equal(r.status, 0, r.stdout + r.stderr);
      return { ...r, isOn: enabled(stub) };
    };
    const missing = (names) => `is missing required check(s) from AHOO_SWARM_REQUIRED_CHECKS: ${names}; left PR #94 open without --auto.`;

    for (const expected of [`["${MATRIX}", "lint"]`, `${MATRIX}\nlint`]) {
      for (const [required, name] of [[["lint"], MATRIX], [[MATRIX], "lint"]]) {
        const some = run(expected, required);
        assert.equal(some.isOn, false, `${JSON.stringify(expected)} without ${name}`);
        assert.ok(some.stderr.includes(missing(name)), some.stderr);
      }
      const all = run(expected, ["lint", MATRIX, "docs"]);
      assert.equal(all.isOn, true, `${JSON.stringify(expected)}: ${all.stderr}`);
    }
    // Space around a name and empty names say nothing, and names in one line are parted by commas as ever.
    for (const expected of [`\n [ " ${MATRIX} ",\n "", "lint" ]\n`, `\n  ${MATRIX}\r\n\n lint \n`, "lint,ci\n"]) {
      const all = run(expected, ["ci", "lint", MATRIX]);
      assert.equal(all.isOn, true, `${JSON.stringify(expected)}: ${all.stderr}`);
    }

    // What looks like an array and is none of names does not say what the user wants, so nothing is merged by itself.
    for (const expected of ['["unterminated', '["lint", 7]', '["lint"] lint']) {
      const broken = run(expected, ["lint", "unterminated", MATRIX]);
      assert.equal(broken.isOn, false, expected);
      assert.ok(broken.stderr.includes(missing(expected)), broken.stderr);
    }
  });

  test("W3-R15-03: nothing is pushed when the base branch moves during ship-gate.sh or behind it", () => {
    for (const [advanceBaseOnList, pattern] of [
      [true, /^ERROR: base_moved: origin\/main is at [0-9a-f]{40}, expected [0-9a-f]{40}; aborting push$/m],
      ["fetched", /^REJECT: base ref refs\/remotes\/origin\/main moved during ship-gate\.sh \([0-9a-f]{40} -> [0-9a-f]{40}\)$/m],
    ]) {
      const repo = new Repo();
      repo.approve();
      const stub = makeForgeStub(repo, { forge: "github", prNumber: 93, autoMerge: false, advanceBaseOnList });
      const r = ship(repo, stub);
      assert.equal(r.status, 1, r.stdout + r.stderr);
      assert.match(r.stderr, pattern);
      assert.equal(repo.remoteHead(), "", "the branch was not pushed");
      assert.deepEqual(stub.calls(), ["pr_list"], "and no PR was opened");
      assert.equal(fs.existsSync(path.join(repo.tokens, `${repo.head()}.json`)), false, "no token is left behind");
      const { event, reason, detail } = repo.lastShipEvent();
      if (advanceBaseOnList === "fetched") assert.deepEqual([event, reason, detail], ["REJECT", "base_moved", "base_moved"]);
      else assert.equal(event, "GATE_OK");
    }

    // An update stops there as well, and says that auto-merge stays off.
    const updated = new Repo();
    const oldSha = updated.seedRemote();
    write(path.join(updated.work, "src/app.py"), "x = 2\n");
    updated.commit("update");
    updated.approve();
    const stub = makeForgeStub(updated, { forge: "github", prNumber: 94, autoMerge: true, advanceBaseOnList: true });
    const r = updated.run(SCRIPTS.ship, ["--update", "94", "main", updated.receipt], stub.env);
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(r.stderr, /base_moved/);
    assert.match(r.stderr, /auto-merge remains OFF/);
    assert.equal(updated.remoteHead(), oldSha);

    // The token names the base that the gate has looked at.
    const gated = new Repo();
    gated.approve();
    const quiet = makeForgeStub(gated, { forge: "github", prNumber: 95 });
    assert.equal(gated.run(SCRIPTS.shipGate, ["main", gated.receipt], quiet.env).status, 0);
    assert.equal(readJson(path.join(gated.tokens, `${gated.head()}.json`)).base_sha, gated.remoteHead("main"));
  });

  test("W3-R15-04: a new PR that turns out to be another one gets no auto-merge", () => {
    const repo = new Repo();
    repo.approve();
    const sha = repo.head();
    let prNumber = 200;
    for (const [opts, fault] of [
      [{ forge: "github", headSha: "1".repeat(40) }, `its head is ${"1".repeat(40)}, not ${sha}`],
      [{ forge: "gitea", headSha: "1".repeat(40) }, `its head is ${"1".repeat(40)}, not ${sha}`],
      [{ forge: "github", state: "CLOSED" }, "its state is CLOSED"],
      [{ forge: "gitea", state: "MERGED" }, "its state is MERGED"],
      [{ forge: "github", base: "develop" }, "its base branch is 'develop', not 'main'"],
      [{ forge: "github", head: "feat/other", headSha: sha }, "its head branch is 'feat/other', not 'feat/x'"],
      [{ forge: "github", crossRepo: true }, "its head is in another repository"],
      [{ forge: "gitea", headRepo: "fork/repo" }, "its head is in another repository"],
      [{ forge: "github", viewFail: true }, "the forge does not say what it is"],
      [{ forge: "gitea", viewMalformed: true }, "the forge does not say what it is"],
    ]) {
      // The stub guards the branch of its own PR, so what the base requires is said here for main.
      const required = opts.forge === "github" ? { requiredChecks: ["ci"] } : {
        checksAnswer: JSON.stringify([{ rule: "main", status_check_required: true, status_checks: ["ci"] }]),
      };
      const stub = makeForgeStub(repo, { prNumber: ++prNumber, autoMerge: false, ...required, ...opts });
      const label = `${opts.forge}: ${fault}`;
      const r = ship(repo, stub);
      assert.equal(r.status, 1, `${label}: ${r.stdout}${r.stderr}`);
      assert.ok(r.stderr.includes(`ERROR: PR #${prNumber} is not what was shipped: ${fault}; auto-merge stays off\n`), `${label}: ${r.stderr}`);
      assert.match(r.stderr, new RegExp(`^ERROR: PR #${prNumber} opened .*mode=auto_merge_failed$`, "m"), label);
      assert.equal(enabled(stub), false, label);
      const event = repo.lastShipEvent();
      assert.deepEqual([event.pr, event.merge_mode, "required_checks" in event], [prNumber, "auto_merge_failed", false], label);
    }

    // W3-N8: neither does an updated PR that somebody has given another base while it was updated.
    for (const forge of ["github", "gitea"]) {
      const updated = new Repo();
      updated.seedRemote();
      write(path.join(updated.work, "src/app.py"), "x = 2\n");
      const newSha = updated.commit("update");
      updated.approve();
      const required = forge === "github" ? { requiredChecks: ["ci"] } : {
        checksAnswer: JSON.stringify([{ rule: "main", status_check_required: true, status_checks: ["ci"] }]),
      };
      const stub = makeForgeStub(updated, { forge, prNumber: 230, autoMerge: true, retargetOnComment: "develop", ...required });
      const r = updated.run(SCRIPTS.ship, ["--update", "230", "main", updated.receipt], stub.env);
      assert.equal(r.status, 1, `${forge}: ${r.stdout}${r.stderr}`);
      assert.equal(updated.remoteHead(), newSha, `${forge}: the push came first`);
      const fault = "ERROR: PR #230 is not what was shipped: its base branch is 'develop', not 'main'; auto-merge stays off\n";
      assert.ok(r.stderr.includes(fault), `${forge}: ${r.stderr}`);
      assert.match(r.stderr, /^ERROR: PR #230 updated to .* re-enabling auto-merge failed; mode=auto_merge_failed$/m, forge);
      assert.deepEqual([enabled(stub), stub.state().autoMerge], [false, false], forge);
      const event = updated.lastShipEvent();
      assert.deepEqual([event.action, event.merge_mode, "required_checks" in event], ["update", "auto_merge_failed", false], forge);
    }

    // Without auto-merge nobody has to look.
    const manual = makeForgeStub(repo, { forge: "github", prNumber: 220, autoMerge: false, requiredChecks: false, viewFail: true });
    const r = ship(repo, manual);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.equal(manual.calls().includes("pr_view"), false);
  });
});

describe("R7-08 (Wave 2 R1: F-02, F-03, F-12/W2-N7, F-14, F-15, W2-N10.3)", () => {
  test("F-12/W2-N7: ship.sh --update and ship-gate.sh accept origin/main by normalizing BASE upfront", () => {
    const repo = new Repo();
    const oldSha = repo.seedRemote();
    write(path.join(repo.work, "src/app.py"), "x = 2\n");
    const newSha = repo.commit("update-with-origin-base");
    repo.approve();
    const stub = makeForgeStub(repo, { forge: "github", prNumber: 81, headSha: oldSha, autoMerge: true });
    const r = repo.run(SCRIPTS.ship, ["--update", "81", "origin/main", repo.receipt], stub.env);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stdout, new RegExp(`UPDATED pr=#81 sha=${newSha}`));
  });

  test("F-03 & F-02: ship-gate.sh rejects shadowed origin/main local branch and git replace refs", () => {
    const repo = new Repo();
    repo.approve();
    git(repo.work, "branch", "origin/main", "HEAD");
    const rShadow = repo.run(SCRIPTS.shipGate, ["--local-only", "main", repo.receipt]);
    assert.equal(rShadow.status, 1, rShadow.stdout + rShadow.stderr);
    assert.match(rShadow.stderr, /shadow/i);
    git(repo.work, "branch", "-D", "origin/main");

    const reviewedSha = repo.head();
    write(path.join(repo.work, "src/app.py"), "x = 999\n");
    const sneakySha = repo.commit("unreviewed");
    git(repo.work, "replace", sneakySha, reviewedSha);
    const rRep = repo.run(SCRIPTS.shipGate, ["--local-only", "main", repo.receipt]);
    assert.equal(rRep.status, 1, rRep.stdout + rRep.stderr);
    assert.match(rRep.stderr, /replace_or_grafts|replace/i);
    git(repo.work, "replace", "-d", sneakySha);
  });

  test("F-15: update comment accurately reports passed_head and passed_merged acceptance gates", () => {
    // passed_head
    {
      const repo = new Repo({ sliceId: "s-head-gate", tier: "T2-localized" });
      const oldSha = repo.seedRemote();
      repo.slice({ slice_id: "s-head-gate", tier: "T2-localized", acceptance_gates: [{ id: "ok", argv: ["true"] }] });
      write(path.join(repo.work, "src/app.py"), "x = 2\n");
      repo.commit("with-gate");
      repo.mustCb("test", "--gate", "ok");
      repo.approve({}, { defaultSlice: false });
      const stub = makeForgeStub(repo, { forge: "github", prNumber: 82, headSha: oldSha, autoMerge: false });
      const r = repo.run(SCRIPTS.ship, ["--update", "82", "main", repo.receipt], stub.env);
      assert.equal(r.status, 0, r.stdout + r.stderr);
      assert.match(stub.comment(), /- Acceptance gates: passed on this tree\n/);
    }

    // passed_merged (main moves in same file, gate runs --merged)
    {
      const repo = new Repo({ sliceId: "s-merge-gate", tier: "T2-localized" });
      const oldSha = repo.seedRemote();
      repo.slice({ slice_id: "s-merge-gate", tier: "T2-localized", acceptance_gates: [{ id: "ok", argv: ["true"] }] });
      write(path.join(repo.work, "src/app.py"), "x = 0\n# branch edit\n");
      repo.commit("branch-edit");
      // Advance main in same file (non-conflicting top line) and push to origin
      git(repo.work, "checkout", "-q", "main");
      write(path.join(repo.work, "src/app.py"), "# main top\nx = 0\n");
      repo.commit("main-same-file");
      git(repo.work, "push", "-q", "origin", "main");
      git(repo.work, "checkout", "-q", "feat/x");
      repo.mustCb("test", "--gate", "ok", "--merged", "--base", "refs/remotes/origin/main");
      repo.approve({}, { defaultSlice: false });
      const stub = makeForgeStub(repo, { forge: "github", prNumber: 83, headSha: oldSha, autoMerge: false });
      const r = repo.run(SCRIPTS.ship, ["--update", "83", "main", repo.receipt], stub.env);
      assert.equal(r.status, 0, r.stdout + r.stderr);
      assert.match(stub.comment(), /- Acceptance gates: passed on the merge result\n/);
    }
  });

  test("W2-N10.3 & F-14: auto-merge note omitted when GitHub auto-merge was OFF, and prints exact manual command on post-push failure", () => {
    // W2-N10.3: auto_merge was OFF on GitHub -> gate HOLD must NOT claim auto-merge remains OFF
    const rOff = new Repo();
    rOff.seedRemote();
    write(path.join(rOff.work, "src/app.py"), "x = 2\n");
    rOff.commit("u-off");
    rOff.approve({}, { critic: false }); // HOLD 75
    const sOff = makeForgeStub(rOff, { forge: "github", prNumber: 84, autoMerge: false });
    const resOff = rOff.run(SCRIPTS.ship, ["--update", "84", "main", rOff.receipt], sOff.env);
    assert.equal(resOff.status, 75, resOff.stdout + resOff.stderr);
    assert.equal(/auto-merge remains OFF/.test(resOff.stderr), false, `unexpected note: ${resOff.stderr}`);

    // F-14: post-push auto-merge re-enable failure prints exact manual gh command for pinned SHA (not ship.sh --update)
    const rPost = new Repo();
    rPost.seedRemote();
    write(path.join(rPost.work, "src/app.py"), "x = 3\n");
    const newSha = rPost.commit("u-post");
    rPost.approve();
    const sPost = makeForgeStub(rPost, { forge: "github", prNumber: 85, autoMerge: true, enableFail: true });
    const resPost = rPost.run(SCRIPTS.ship, ["--update", "85", "main", rPost.receipt], sPost.env);
    assert.equal(resPost.status, 1, resPost.stdout + resPost.stderr);
    assert.match(resPost.stderr, new RegExp(`gh pr merge 85 --auto --squash --match-head-commit ${newSha}`));
    assert.equal(/re-running ship\.sh --update/.test(resPost.stderr), false, `stale rerun advice: ${resPost.stderr}`);
  });
});
