import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";

import {
  SCRIPTS, write, readJson, readLines, git, Repo, makeForgeStub,
} from "./lib/claude-swarm-ship-update-helpers.mjs";

describe("forge.sh: normalized PR view, disable auto-merge, and comment helpers (D8)", () => {
  const callForge = (repo, expr, env) =>
    repo.run("-c", [`set -euo pipefail; . "${SCRIPTS.forge}"; ${expr}`], env);

  test("forge_pr_view normalizes GitHub and Gitea PR states, cross_repo, and Gitea timeline auto_merge", () => {
    const repo = new Repo();
    const sha = repo.seedRemote();

    // GitHub OPEN with auto-merge ON
    const ghOpen = makeForgeStub(repo, { forge: "github", prNumber: 12, state: "open", headSha: sha, autoMerge: true });
    let r = callForge(repo, 'forge_pr_view github 12', ghOpen.env);
    assert.equal(r.status, 0, r.stderr);
    assert.deepEqual(JSON.parse(r.stdout), {
      number: 12, state: "OPEN", head: "feat/x", base: "main", head_sha: sha,
      cross_repo: false, auto_merge: true, url: "https://github.com/org/repo/pull/12",
    });

    // Gitea merged=true overrides state="closed" -> "MERGED", cross_repo detects fork
    const gtFork = makeForgeStub(repo, {
      forge: "gitea", prNumber: 19, state: "CLOSED", merged: true, headSha: sha,
      headRepo: "forkuser/repo", repoSlug: "org/repo", autoMerge: false,
    });
    r = callForge(repo, 'forge_pr_view gitea 19', gtFork.env);
    assert.equal(r.status, 0, r.stderr);
    const parsed = JSON.parse(r.stdout);
    assert.equal(parsed.state, "MERGED");
    assert.equal(parsed.cross_repo, true);
    assert.equal(parsed.auto_merge, false);

    // Gitea timeline: last of pull_scheduled_merge / pull_cancel_scheduled_merge wins
    const gtTimeline = makeForgeStub(repo, { forge: "gitea", prNumber: 20, headSha: sha, headRepo: "org/repo", autoMerge: true });
    const st = gtTimeline.state();
    st.timeline = [
      { type: "comment" },
      { type: "pull_scheduled_merge" },
      { type: "pull_cancel_scheduled_merge" },
      { type: "pull_scheduled_merge" },
    ];
    write(gtTimeline.stateFile, JSON.stringify(st));
    r = callForge(repo, 'forge_pr_view gitea 20', gtTimeline.env);
    assert.equal(r.status, 0, r.stderr);
    assert.equal(JSON.parse(r.stdout).auto_merge, true);
    assert.equal(JSON.parse(r.stdout).cross_repo, false);

    st.timeline.push({ type: "pull_cancel_scheduled_merge" });
    write(gtTimeline.stateFile, JSON.stringify(st));
    r = callForge(repo, 'forge_pr_view gitea 20', gtTimeline.env);
    assert.equal(r.status, 0, r.stderr);
    assert.equal(JSON.parse(r.stdout).auto_merge, false);

    // Malformed JSON fails closed
    const ghBad = makeForgeStub(repo, { forge: "github", prNumber: 13, viewMalformed: true });
    r = callForge(repo, 'forge_pr_view github 13', ghBad.env);
    assert.notEqual(r.status, 0);
  });

  test("forge_disable_auto_merge and forge_pr_comment work on both forges and propagate failures", () => {
    const repo = new Repo();
    const note = path.join(repo.out, "note.md");
    write(note, "Updated cleanly.\n");

    for (const forge of ["github", "gitea"]) {
      const stub = makeForgeStub(repo, { forge, prNumber: 25, autoMerge: true });
      let r = callForge(repo, `forge_disable_auto_merge ${forge} 25`, stub.env);
      assert.equal(r.status, 0, r.stderr);
      assert.equal(stub.state().autoMerge, false);

      r = callForge(repo, `forge_pr_comment ${forge} 25 "${note}"`, stub.env);
      assert.equal(r.status, 0, r.stderr);
      assert.equal(stub.comment(), "Updated cleanly.\n");

      r = callForge(repo, `forge_pr_comment ${forge} 25 "${path.join(repo.out, "missing.md")}"`, stub.env);
      assert.notEqual(r.status, 0);
    }
  });
});

describe("P-05 (S3): CLI guards, ship-gate --slice-file/slice_missing/tokens", () => {
  test("P-05: rejects --profile, --force-with-lease without --update, --update with --local-only, and bad --update values (exit 64)", () => {
    const repo = new Repo();
    repo.approve();
    const stub = makeForgeStub(repo, { forge: "github" });

    assert.equal(repo.run(SCRIPTS.ship, ["--profile", "strict", "main", repo.receipt, "t", repo.body], stub.env).status, 64);
    assert.equal(repo.run(SCRIPTS.shipGate, ["--profile", "strict", "main", repo.receipt], stub.env).status, 64);
    assert.equal(repo.run(SCRIPTS.ship, ["--force-with-lease", "main", repo.receipt, "t", repo.body], stub.env).status, 64);
    assert.equal(repo.run(SCRIPTS.shipGate, ["--update", "12", "--local-only", "main", repo.receipt], stub.env).status, 64);
    assert.equal(repo.run(SCRIPTS.ship, ["--update", "0", "main", repo.receipt], stub.env).status, 64);
    assert.equal(repo.run(SCRIPTS.ship, ["--update", "abc", "main", repo.receipt], stub.env).status, 64);
    assert.deepEqual(stub.calls(), [], "usage errors exit 64 before calling the forge");
  });

  test("ship-gate.sh passes --slice-file to approval, holds slice_missing, and issues push tokens (not under --local-only)", () => {
    // 1. --slice-file passed to approval: branch has T1 slice, external --slice is T2 -> critic_missing
    const r1 = new Repo({ sliceId: "s-t1", tier: "T1-trivial" });
    r1.approve({}, { critic: false });
    const stub1 = makeForgeStub(r1, { forge: "github" });
    assert.equal(r1.run(SCRIPTS.shipGate, ["--local-only", "main", r1.receipt], stub1.env).status, 0);
    const extT2 = path.join(r1.out, "ext-t2.json");
    write(extT2, JSON.stringify({ slice_id: "s-t2", tier: "T2-localized", branch: "feat/x", allowed_paths: ["**"] }));
    const holdCritic = r1.run(SCRIPTS.shipGate, ["--local-only", "--slice", extT2, "main", r1.receipt], stub1.env);
    assert.equal(holdCritic.status, 75, holdCritic.stdout + holdCritic.stderr);
    assert.match(holdCritic.stdout, /HOLD: critic_missing/);

    // 2. ship-gate.sh always holds slice_missing
    const r2 = new Repo();
    r2.approve({}, { defaultSlice: false, critic: false });
    const stub2 = makeForgeStub(r2, { forge: "github" });
    const holdSlice = r2.run(SCRIPTS.shipGate, ["--local-only", "main", r2.receipt], stub2.env);
    assert.equal(holdSlice.status, 75, holdSlice.stdout + holdSlice.stderr);
    assert.match(holdSlice.stdout, /rule=slice_missing/);

    // 3. Token issued only without --local-only, and consumed by real pre-push hook during ship.sh
    const r3 = new Repo();
    r3.approve();
    const stub3 = makeForgeStub(r3, { forge: "github", prNumber: 88, requiredChecks: false });
    assert.equal(r3.run(SCRIPTS.shipGate, ["--local-only", "main", r3.receipt], stub3.env).status, 0);
    assert.equal(fs.existsSync(path.join(r3.tokens, `${r3.head()}.json`)), false, "--local-only issues no token");

    assert.equal(r3.run(SCRIPTS.shipGate, ["--update", "88", "main", r3.receipt], stub3.env).status, 0);
    const tokFile = path.join(r3.tokens, `${r3.head()}.json`);
    assert.equal(fs.existsSync(tokFile), true, "non-local ship-gate issues push token");
    const tok = readJson(tokFile);
    assert.equal(tok.action, "update");
    assert.equal(tok.pr, 88);
    assert.equal(tok.signoff.critic_status, "approved");

    // Install real pre-push hook and verify ship.sh create succeeds end-to-end and consumes the token
    r3.mustCb("install-hooks");
    const rShip = r3.run(SCRIPTS.ship, ["main", r3.receipt, "feat: hook", r3.body], stub3.env);
    assert.equal(rShip.status, 0, rShip.stdout + rShip.stderr);
    assert.match(rShip.stdout, /^SHIPPED pr=#88 /m);
    assert.equal(fs.existsSync(tokFile), false, "pre-push hook consumed the token");
  });
});

describe("R7-01..R7-06: ship.sh --update on GitHub and Gitea", () => {
  test("R7-01: GitHub and Gitea execute disable -> gate -> push -> comment -> enable in exact order with sanitized comment and telemetry", () => {
    for (const forge of ["github", "gitea"]) {
      const repo = new Repo({ sliceId: "s-secret-slice-99" });
      const oldSha = repo.seedRemote();
      repo.mustCb("install-hooks");

      // Add a second commit and approve + critic
      write(path.join(repo.work, "src/app.py"), "x = 2\n");
      const newSha = repo.commit("second change");
      const newTree = repo.tree();
      repo.approve();

      const stub = makeForgeStub(repo, {
        forge,
        prNumber: 55,
        autoMerge: true,
        requiredChecks: true,
        headRepo: forge === "gitea" ? "org/repo" : "",
      });

      const r = repo.run(SCRIPTS.ship, ["--update", "55", "main", repo.receipt], stub.env);
      assert.equal(r.status, 0, `${forge}: ${r.stdout}${r.stderr}`);
      const expectedMode = forge === "github" ? "auto_merge_pinned" : "auto_merge_scheduled";
      assert.match(
        r.stdout,
        new RegExp(`^UPDATED pr=#55 sha=${newSha} prev=${oldSha} mode=${expectedMode} forge=${forge} url=`, "m"),
      );
      assert.equal(repo.remoteHead(), newSha, `${forge}: remote branch updated`);
      assert.equal(fs.existsSync(path.join(repo.tokens, `${newSha}.json`)), false, `${forge}: token consumed/pruned`);

      // Verify exact call ordering: disable_auto_merge < pr_list (gate) < pr_comment < enable_auto_merge
      const calls = stub.calls();
      const idxDisable = calls.indexOf("disable_auto_merge");
      const idxGate = calls.indexOf("pr_list");
      const idxComment = calls.indexOf("pr_comment");
      const idxEnable = calls.findIndex((c) => c.startsWith("enable_auto_merge:"));
      assert.ok(idxDisable >= 0 && idxGate > idxDisable && idxComment > idxGate && idxEnable > idxComment,
        `${forge}: expected disable < gate < comment < enable, got ${JSON.stringify(calls)}`);
      if (forge === "github") {
        assert.equal(calls[idxEnable], `enable_auto_merge:${newSha}`, "GitHub auto-merge pinned to new SHA");
      }

      // Verify sanitized public comment: exact template, zero model/slice/path leaks
      const comment = stub.comment();
      assert.equal(
        comment,
        [
          `Updated to ${newSha} (tree ${newTree}).`,
          "- Independent review: approved (fresh)",
          "- Second-model sign-off: recorded",
          "- Acceptance gates: none declared",
          "",
        ].join("\n"),
      );
      for (const leak of ["claude", "opus", "gemini", "neon", "s-secret-slice-99", "src/app.py"]) {
        assert.equal(comment.toLowerCase().includes(leak), false, `comment must not leak ${leak}`);
      }

      // Verify SHIPPED event in both repo-local and global ledgers
      const ev = repo.lastShipEvent();
      assert.equal(ev.event, "SHIPPED");
      assert.equal(ev.action, "update");
      assert.equal(ev.prev_sha, oldSha);
      assert.equal(ev.sha, newSha);
      assert.equal(ev.pr, 55);
      assert.deepEqual(ev.required_checks, ["ci"], `${forge}: what the merge waits for`);
      assert.deepEqual(repo.lastShipEvent(repo.stateDir), ev);
    }
  });

  test("R7-01 comment variants: T1 says 'not required' and waived critic says 'waived by the owner'", () => {
    // T1 -> not required
    const rT1 = new Repo({ sliceId: "s-t1", tier: "T1-trivial" });
    rT1.seedRemote();
    write(path.join(rT1.work, "src/app.py"), "x = 2\n");
    rT1.commit("t1 change");
    rT1.approve({}, { critic: false });
    const sT1 = makeForgeStub(rT1, { forge: "github", prNumber: 61, autoMerge: false });
    let r = rT1.run(SCRIPTS.ship, ["--update", "61", "main", rT1.receipt], sT1.env);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(sT1.comment(), /- Second-model sign-off: not required/);

    // T2 with --critic missing override -> waived by the owner
    const rWaived = new Repo({ sliceId: "s-t2", tier: "T2-localized" });
    rWaived.seedRemote();
    write(path.join(rWaived.work, "src/app.py"), "x = 2\n");
    rWaived.commit("t2 change");
    rWaived.approve({}, { critic: false });
    rWaived.mustCb("override", "--scope", "branch:feat/x", "--reason", "owner waived", "--critic", "missing", "--base", "origin/main");
    const sWaived = makeForgeStub(rWaived, { forge: "github", prNumber: 62, autoMerge: false });
    r = rWaived.run(SCRIPTS.ship, ["--update", "62", "main", rWaived.receipt], sWaived.env);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(sWaived.comment(), /- Second-model sign-off: waived by the owner/);
  });

  test("R7-02: closed, merged, fork, wrong head, wrong base, or forge error exits 1 without pushing or touching auto-merge", () => {
    const cases = [
      ["github closed", { forge: "github", state: "CLOSED" }, /pr_not_open/],
      ["github merged", { forge: "github", state: "MERGED" }, /pr_not_open/],
      ["gitea merged", { forge: "gitea", state: "CLOSED", merged: true }, /pr_not_open/],
      ["github fork", { forge: "github", crossRepo: true }, /pr_cross_repository/],
      ["gitea fork", { forge: "gitea", headRepo: "other/repo", repoSlug: "org/repo" }, /pr_cross_repository/],
      ["wrong head", { forge: "github", head: "feat/other" }, /pr_head_mismatch/],
      ["wrong base", { forge: "gitea", base: "develop" }, /pr_base_mismatch/],
      ["forge error", { forge: "github", viewFail: true }, /pr_not_found/],
      ["malformed json", { forge: "gitea", viewMalformed: true }, /pr_not_found/],
    ];

    for (const [label, opts, pattern] of cases) {
      const repo = new Repo();
      const oldSha = repo.seedRemote();
      write(path.join(repo.work, "src/app.py"), "x = 2\n");
      repo.commit("update");
      repo.approve();
      const stub = makeForgeStub(repo, { prNumber: 33, headSha: oldSha, autoMerge: true, ...opts });
      const r = repo.run(SCRIPTS.ship, ["--update", "33", "main", repo.receipt], stub.env);
      assert.equal(r.status, 1, `${label}: ${r.stdout}${r.stderr}`);
      assert.match(r.stderr, pattern, label);
      assert.equal(repo.remoteHead(), oldSha, `${label}: remote unchanged`);
      assert.equal(stub.calls().includes("disable_auto_merge"), false, `${label}: auto-merge untouched`);
    }

    // PR merged in flight between push and post-push view -> merged_before_update
    const race = new Repo();
    race.seedRemote();
    write(path.join(race.work, "src/app.py"), "x = 2\n");
    race.commit("update");
    race.approve();
    const raceStub = makeForgeStub(race, { forge: "github", prNumber: 34, autoMerge: true, mergeAfterPush: true });
    const rRace = race.run(SCRIPTS.ship, ["--update", "34", "main", race.receipt], raceStub.env);
    assert.equal(rRace.status, 1, rRace.stdout + rRace.stderr);
    assert.match(rRace.stderr, /merged_before_update/);
    assert.match(rRace.stderr, /auto-merge remains OFF/);
    assert.equal(raceStub.calls().some((c) => c.startsWith("enable_auto_merge:")), false);
  });

  test("R7-03: gate rejection, gate hold, or HEAD moving after disabling leaves auto-merge OFF and prints note; Gitea unscheduled disable failure does not abort", () => {
    // 1. Gate HOLD after disabling auto-merge
    const held = new Repo();
    const oldSha1 = held.seedRemote();
    write(path.join(held.work, "src/app.py"), "x = 2\n");
    held.commit("update");
    held.approve({}, { critic: false }); // missing critic -> ship-gate HOLD 75
    const stubHeld = makeForgeStub(held, { forge: "github", prNumber: 41, autoMerge: true });
    const rHeld = held.run(SCRIPTS.ship, ["--update", "41", "main", held.receipt], stubHeld.env);
    assert.equal(rHeld.status, 75, rHeld.stdout + rHeld.stderr);
    assert.equal(held.remoteHead(), oldSha1, "no push on gate HOLD");
    assert.equal(stubHeld.state().autoMerge, false, "auto-merge stays OFF");
    assert.equal(stubHeld.calls().some((c) => c.startsWith("enable_auto_merge:")), false);
    assert.match(rHeld.stderr, /auto-merge remains OFF/);

    // 2. HEAD moves during ship-gate.sh after disabling auto-merge
    const moved = new Repo();
    const oldSha2 = moved.seedRemote();
    write(path.join(moved.work, "src/app.py"), "x = 2\n");
    moved.commit("update");
    moved.approve();
    const stubMoved = makeForgeStub(moved, { forge: "github", prNumber: 42, autoMerge: true, mutateHeadOnList: true });
    const rMoved = moved.run(SCRIPTS.ship, ["--update", "42", "main", moved.receipt], stubMoved.env);
    assert.equal(rMoved.status, 1, rMoved.stdout + rMoved.stderr);
    assert.equal(moved.remoteHead(), oldSha2, "no push when HEAD moved");
    assert.equal(stubMoved.state().autoMerge, false, "auto-merge stays OFF");
    assert.match(rMoved.stderr, /HEAD moved during ship-gate\.sh/);
    assert.match(rMoved.stderr, /auto-merge remains OFF/);

    // 3. Gitea: disable fails when timeline says nothing is scheduled -> proceeds; fails when scheduled -> aborts
    const gtUnsched = new Repo();
    gtUnsched.seedRemote();
    write(path.join(gtUnsched.work, "src/app.py"), "x = 2\n");
    const newSha = gtUnsched.commit("update");
    gtUnsched.approve();
    const sUnsched = makeForgeStub(gtUnsched, { forge: "gitea", prNumber: 43, autoMerge: false, disableFail: true });
    const rUnsched = gtUnsched.run(SCRIPTS.ship, ["--update", "43", "main", gtUnsched.receipt], sUnsched.env);
    assert.equal(rUnsched.status, 0, rUnsched.stdout + rUnsched.stderr);
    assert.equal(gtUnsched.remoteHead(), newSha);
    assert.ok(sUnsched.calls().includes("disable_auto_merge"), "Gitea still attempts disable");

    const gtSched = new Repo();
    const oldShaSched = gtSched.seedRemote();
    write(path.join(gtSched.work, "src/app.py"), "x = 2\n");
    gtSched.commit("update");
    gtSched.approve();
    const sSched = makeForgeStub(gtSched, { forge: "gitea", prNumber: 44, autoMerge: true, disableFail: true });
    const rSched = gtSched.run(SCRIPTS.ship, ["--update", "44", "main", gtSched.receipt], sSched.env);
    assert.equal(rSched.status, 1, rSched.stdout + rSched.stderr);
    assert.equal(gtSched.remoteHead(), oldShaSched, "Gitea aborts when disabling scheduled merge fails");
  });

  test("R7-04: non-fast-forward without --force-with-lease, unseen remote commit with it, and concurrent remote push all fail without overwriting remote", () => {
    // 1. Rewritten history without --force-with-lease -> non_fast_forward
    const repo = new Repo();
    const oldSha = repo.seedRemote();
    write(path.join(repo.work, "src/app.py"), "x = 99\n");
    git(repo.work, "add", "-A");
    git(repo.work, "commit", "--amend", "-qm", "amended");
    repo.approve();
    const stub1 = makeForgeStub(repo, { forge: "github", prNumber: 50, headSha: oldSha, autoMerge: true });
    const rNoFlag = repo.run(SCRIPTS.ship, ["--update", "50", "main", repo.receipt], stub1.env);
    assert.equal(rNoFlag.status, 1, rNoFlag.stdout + rNoFlag.stderr);
    assert.match(rNoFlag.stderr, /non_fast_forward/);
    assert.equal(repo.remoteHead(), oldSha);
    assert.equal(stub1.calls().includes("disable_auto_merge"), false);

    // 2. With --force-with-lease, but remote has an unseen commit pushed by a colleague -> remote_head_unseen
    const other = path.join(repo.dir, "colleague");
    git(repo.dir, "clone", "-q", "-b", "feat/x", repo.origin, other);
    write(path.join(other, "src/colleague.py"), "c = 1\n");
    git(other, "add", "-A");
    git(other, "commit", "-qm", "colleague commit");
    git(other, "push", "-q", "origin", "feat/x");
    const colleagueSha = git(other, "rev-parse", "HEAD");
    assert.notEqual(colleagueSha, oldSha);
    // Local refs/remotes/origin/feat/x is STILL at oldSha (unfetched!)
    const stub2 = makeForgeStub(repo, { forge: "github", prNumber: 50, headSha: colleagueSha, autoMerge: true });
    const rUnseen = repo.run(SCRIPTS.ship, ["--update", "50", "--force-with-lease", "main", repo.receipt], stub2.env);
    assert.equal(rUnseen.status, 1, rUnseen.stdout + rUnseen.stderr);
    assert.match(rUnseen.stderr, /remote_head_unseen/);
    assert.equal(repo.remoteHead(), colleagueSha, "unseen remote commit preserved");
    assert.equal(stub2.calls().includes("disable_auto_merge"), false);

    // 3. Compare-and-swap race: remote advances during ship-gate.sh -> push lease rejects
    const cas = new Repo();
    cas.seedRemote();
    write(path.join(cas.work, "src/app.py"), "x = 2\n");
    const localNew = cas.commit("local ff");
    cas.approve();
    const casStub = makeForgeStub(cas, { forge: "github", prNumber: 51, autoMerge: true, advanceRemoteOnList: true });
    const rCas = cas.run(SCRIPTS.ship, ["--update", "51", "main", cas.receipt], casStub.env);
    assert.equal(rCas.status, 1, rCas.stdout + rCas.stderr);
    assert.notEqual(cas.remoteHead(), localNew, "CAS lease prevented overwriting concurrent remote push");
    assert.match(rCas.stderr, /auto-merge remains OFF/);
  });

  test("R7-05: rebased and seen with --force-with-lease succeeds; same SHA returns NOTHING_TO_UPDATE; comment failure warns and exits 0", () => {
    // 1. Rebased + seen -> pushed with --force-with-lease
    const repo = new Repo();
    const oldSha = repo.seedRemote();
    write(path.join(repo.work, "src/app.py"), "x = 77\n");
    git(repo.work, "add", "-A");
    git(repo.work, "commit", "--amend", "-qm", "rebased");
    const newSha = repo.head();
    repo.approve();
    const stub = makeForgeStub(repo, { forge: "github", prNumber: 60, autoMerge: true, commentFail: true });
    const r = repo.run(SCRIPTS.ship, ["--update", "60", "--force-with-lease", "main", repo.receipt], stub.env);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stdout, new RegExp(`^UPDATED pr=#60 sha=${newSha} prev=${oldSha} mode=auto_merge_pinned`, "m"));
    assert.match(r.stderr, /WARN: failed to post update comment/);
    assert.equal(repo.remoteHead(), newSha);
    assert.equal(stub.state().autoMerge, true, "auto-merge still re-enabled despite comment failure");

    // 2. Same SHA -> NOTHING_TO_UPDATE, exit 0, touches nothing
    const stubSame = makeForgeStub(repo, { forge: "github", prNumber: 60, autoMerge: true });
    const eventsBefore = readLines(path.join(repo.telemetry, "ship_events.jsonl")).length;
    const rSame = repo.run(SCRIPTS.ship, ["--update", "60", "main", repo.receipt], stubSame.env);
    assert.equal(rSame.status, 0, rSame.stdout + rSame.stderr);
    assert.match(rSame.stdout, new RegExp(`^NOTHING_TO_UPDATE pr=#60 sha=${newSha}$`, "m"));
    assert.deepEqual(stubSame.calls(), ["pr_view"], "no disable, gate, comment, or enable on no-op");
    assert.equal(readLines(path.join(repo.telemetry, "ship_events.jsonl")).length, eventsBefore);
  });

  test("SHIP-01: when origin has the commit already and the forge does not know it yet, no push past the gate is reported", () => {
    const repo = new Repo();
    const oldSha = repo.seedRemote();
    write(path.join(repo.work, "src/app.py"), "x = 2\n");
    const newSha = repo.commit("second change");
    repo.seedRemote();
    repo.approve();
    const stub = makeForgeStub(repo, { forge: "github", prNumber: 65, headSha: oldSha, autoMerge: false });
    const r = repo.run(SCRIPTS.ship, ["--update", "65", "main", repo.receipt], stub.env);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    assert.match(r.stdout, new RegExp(`^UPDATED pr=#65 sha=${newSha} prev=${oldSha} `, "m"));
    assert.doesNotMatch(r.stderr, /push_gate_not_run/);
    const events = readLines(path.join(repo.telemetry, "breaker_events.jsonl"));
    assert.deepEqual(events.filter((row) => row.event === "push_gate_not_run"), []);
    assert.equal(fs.existsSync(path.join(repo.tokens, `${newSha}.json`)), false, "the unused token goes all the same");
  });

  test("R7-06: --no-auto-merge or base without required checks leaves PR open without auto-merge", () => {
    // 1. --update with --no-auto-merge (even when PR originally had auto-merge ON and base has required checks)
    const r1 = new Repo();
    r1.seedRemote();
    write(path.join(r1.work, "src/app.py"), "x = 2\n");
    r1.commit("update");
    r1.approve();
    const s1 = makeForgeStub(r1, { forge: "github", prNumber: 71, autoMerge: true, requiredChecks: true });
    let res = r1.run(SCRIPTS.ship, ["--update", "71", "--no-auto-merge", "main", r1.receipt], s1.env);
    assert.equal(res.status, 0, res.stdout + res.stderr);
    assert.match(res.stdout, /mode=open_manual/);
    assert.equal(s1.state().autoMerge, false);
    assert.equal(s1.calls().some((c) => c.startsWith("enable_auto_merge:")), false);

    // 2. --update when base branch has no required checks -> left open
    const r2 = new Repo();
    r2.seedRemote();
    write(path.join(r2.work, "src/app.py"), "x = 2\n");
    r2.commit("update");
    r2.approve();
    const s2 = makeForgeStub(r2, { forge: "gitea", prNumber: 72, autoMerge: true, requiredChecks: false });
    res = r2.run(SCRIPTS.ship, ["--update", "72", "main", r2.receipt], s2.env);
    assert.equal(res.status, 0, res.stdout + res.stderr);
    assert.match(res.stdout, /mode=open_manual/);
    assert.equal(s2.state().autoMerge, false);

    // 3. Create mode with --no-auto-merge -> left open even when base has required checks
    const r3 = new Repo();
    r3.approve();
    const s3 = makeForgeStub(r3, { forge: "github", prNumber: 73, requiredChecks: true });
    res = r3.run(SCRIPTS.ship, ["--no-auto-merge", "main", r3.receipt, "feat: manual", r3.body], s3.env);
    assert.equal(res.status, 0, res.stdout + res.stderr);
    assert.match(res.stdout, /mode=open_manual/);
    assert.equal(s3.calls().some((c) => c.startsWith("enable_auto_merge:")), false);
  });
});
