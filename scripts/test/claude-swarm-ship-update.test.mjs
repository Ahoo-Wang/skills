import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const PLUGIN = fs.realpathSync(path.join(ROOT, "plugins", "ahoo-claude-swarm"));
const CB = path.join(PLUGIN, "skills/claude-collab/scripts/circuit-breaker.py");
const SCRIPTS = {
  forge: path.join(PLUGIN, "skills/pr-delivery/scripts/forge.sh"),
  shipGate: path.join(PLUGIN, "skills/pr-delivery/scripts/ship-gate.sh"),
  ship: path.join(PLUGIN, "skills/pr-delivery/scripts/ship.sh"),
  recordOutcome: path.join(PLUGIN, "skills/swarm-coordination/scripts/record-outcome.sh"),
  syncOutcomes: path.join(PLUGIN, "skills/swarm-coordination/scripts/sync-outcomes.sh"),
};
const SCHEMA_SHA256 = createHash("sha256")
  .update(fs.readFileSync(path.join(PLUGIN, "skills/claude-collab/schemas/findings.json")))
  .digest("hex");

const TMP = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "claude-swarm-ship-update-")));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

const write = (file, text, mode) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text, mode ? { mode } : undefined);
};
const readJson = (file) => JSON.parse(fs.readFileSync(file, "utf8"));
const readLines = (file) =>
  fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : [];
const writeLines = (file, rows) => write(file, rows.map((r) => `${JSON.stringify(r)}\n`).join(""));

const ENV = Object.fromEntries(Object.entries(process.env).filter(([k]) => !k.startsWith("AHOO_SWARM_")));
ENV.HOME = path.join(TMP, "home");
fs.mkdirSync(ENV.HOME, { recursive: true });

const git = (cwd, ...args) =>
  execFileSync("git", ["-C", cwd, "-c", "user.name=t", "-c", "user.email=t@t", ...args], {
    encoding: "utf8",
    env: ENV,
    stdio: ["ignore", "pipe", "pipe"],
  }).trim();

let repoCount = 0;

/**
 * Isolated git repository with bare origin, feature branch `feat/x`, and helpers for
 * recording reviews/critics and running S3 delivery scripts with stateful forge stubs.
 */
class Repo {
  constructor({ base = "main", sliceId = "s-default", tier = "T2-localized" } = {}) {
    const dir = path.join(TMP, `repo-${++repoCount}`);
    this.dir = dir;
    this.base = base;
    this.defaultSliceId = sliceId;
    this.defaultTier = tier;
    this.sidCount = 0;
    this.work = path.join(dir, "work");
    this.origin = path.join(dir, "origin.git");
    this.git = path.join(this.work, ".git");
    this.collab = path.join(this.git, "collab");
    this.slices = path.join(this.collab, "slices");
    this.critics = path.join(this.collab, "critics");
    this.tokens = path.join(this.collab, "push-tokens");
    this.telemetry = path.join(this.collab, "telemetry");
    this.stateDir = path.join(dir, "state");
    this.out = path.join(dir, "out");
    this.receipt = path.join(this.out, "receipt.json");
    this.body = path.join(this.out, "body.md");
    fs.mkdirSync(this.work, { recursive: true });
    fs.mkdirSync(this.out, { recursive: true });
    write(this.body, "PR body summary.\n");

    git(this.work, "init", "-q", "-b", base);
    git(this.work, "config", "user.name", "t");
    git(this.work, "config", "user.email", "t@t");
    write(path.join(this.work, "src/app.py"), "x = 0\n");
    this.commit("init");

    git(dir, "init", "-q", "--bare", "-b", base, "origin.git");
    git(this.work, "remote", "add", "origin", this.origin);
    git(this.work, "push", "-qu", "origin", base);
    git(this.work, "remote", "set-head", "origin", base);

    git(this.work, "checkout", "-qb", "feat/x");
    write(path.join(this.work, "src/app.py"), "x = 1\n");
    this.commit("first change");
  }

  commit(msg = "change") {
    git(this.work, "add", "-A");
    git(this.work, "commit", "-qm", msg);
    return this.head();
  }

  head() {
    return git(this.work, "rev-parse", "HEAD");
  }

  tree() {
    return git(this.work, "rev-parse", "HEAD^{tree}");
  }

  branch() {
    return git(this.work, "branch", "--show-current");
  }

  remoteHead(branch = this.branch()) {
    const out = git(this.work, "ls-remote", "origin", `refs/heads/${branch}`);
    return out ? out.split(/\s+/)[0] : "";
  }

  /** Push initial branch directly to bare origin (before any swarm state exists). */
  seedRemote(branch = this.branch()) {
    git(this.work, "push", "-qu", "origin", `${branch}:refs/heads/${branch}`);
    return this.head();
  }

  /** Writes a contract. That of a T2 slice counts as implemented already, unless `routed` is false. */
  slice({ slice_id = this.defaultSliceId, tier = this.defaultTier, routed = true, ...more } = {}) {
    const file = path.join(this.slices, `${slice_id}.json`);
    write(file, JSON.stringify({ slice_id, tier, branch: this.branch(), allowed_paths: ["**"], ...more }));
    if (tier === "T2-localized" && routed) {
      fs.mkdirSync(this.telemetry, { recursive: true });
      fs.appendFileSync(
        path.join(this.telemetry, "runs.jsonl"),
        `${JSON.stringify({ role: "implement", status: "ok", slice_id, branch: "" })}\n`,
      );
    }
    return file;
  }

  cb(...args) {
    return spawnSync("python3", ["-B", "-I", "-S", CB, ...args], {
      cwd: this.work,
      env: { ...ENV, AHOO_SWARM_STATE_DIR: this.stateDir },
      encoding: "utf8",
    });
  }

  mustCb(...args) {
    const r = this.cb(...args);
    assert.equal(r.status, 0, r.stdout + r.stderr);
    return r;
  }

  hasCriticForHead() {
    if (!fs.existsSync(this.critics)) return false;
    const headTree = this.tree();
    for (const name of fs.readdirSync(this.critics)) {
      if (!name.endsWith(".json")) continue;
      try {
        if (readJson(path.join(this.critics, name)).tree === headTree) return true;
      } catch {
        // ignore
      }
    }
    return false;
  }

  recordCritic({ model = "gemini-4-neon-high", verdict = "approved", openBlocking = 0, base = `origin/${this.base}` } = {}) {
    const seq = ++this.sidCount;
    const report = path.join(this.out, `critic-${seq}.md`);
    write(report, `Critic review #${seq}: diff verified.\n`);
    return this.mustCb(
      "record-critic",
      "--model", model,
      "--verdict", verdict,
      "--open-blocking", String(openBlocking),
      "--report", report,
      "--base", base,
    );
  }

  approve(more = {}, { defaultSlice = true, critic = true, base = `origin/${this.base}` } = {}) {
    if (defaultSlice && (!fs.existsSync(this.slices) || !fs.readdirSync(this.slices).some((n) => n.endsWith(".json")))) {
      this.slice();
    }
    const branch = this.branch();
    const bind = JSON.parse(this.mustCb("binding", "--base", base, "--branch", branch).stdout);
    const sid = more.session_id || `sid-${++this.sidCount}`;
    const receipt = {
      receipt_version: 2,
      role: "review",
      session_origin_role: "review",
      status: "ok",
      cli_exit_code: 0,
      verdict: "approved",
      open_blocking: 0,
      open_minor: 0,
      not_checked_count: 0,
      not_checked_material: 0,
      reviewed_files_count: 1,
      minor_undisposed: 0,
      open_suspected: 0,
      independence: "fresh",
      model: "claude-opus-5-6",
      actual_models: ["claude-opus-5-6"],
      effort: "xhigh",
      schema_sha256: SCHEMA_SHA256,
      session_id: sid,
      ...bind,
      ...more,
    };
    const ticket = path.join(this.out, `ticket-${sid}.json`);
    const raw = path.join(this.out, `raw-${sid}.json`);
    this.mustCb(
      "preflight", "--role", receipt.role, "--branch", branch, "--base", base, "--session-id", sid,
      "--ticket", ticket, "--receipt", this.receipt,
    );
    write(raw, JSON.stringify({ subtype: "success", structured_output: { verdict: receipt.verdict, findings: [], not_checked: [] } }));
    write(this.receipt, JSON.stringify(receipt));
    this.mustCb("record", "--ticket", ticket, "--subject", bind.tree, "--receipt", this.receipt, "--raw", raw);
    if (critic && receipt.verdict === "approved" && (receipt.open_blocking ?? 0) === 0 && bind.patch_id !== "empty" && !this.hasCriticForHead()) {
      this.recordCritic({ base });
    }
  }

  run(script, args = [], env = {}) {
    const merged = { ...ENV, AHOO_SWARM_STATE_DIR: this.stateDir, AHOO_SWARM_SKIP_POST_SHIP_SYNC: "1", ...env };
    for (const key of Object.keys(merged)) if (merged[key] === undefined) delete merged[key];
    const r = spawnSync("/bin/bash", [script, ...args], { cwd: this.work, env: merged, encoding: "utf8" });
    assert.doesNotMatch(r.stderr, /unbound variable/);
    return r;
  }

  lastShipEvent(dir = this.telemetry) {
    return readLines(path.join(dir, "ship_events.jsonl")).at(-1);
  }
}

/**
 * Builds a stateful mock `gh` or `gt` CLI stub backed by JSON state in `stateFile`,
 * recording every forge call in `logFile` and capturing posted comments in `commentFile`.
 * Also updates the PR's `head_sha` dynamically from the bare origin ref when `trackOrigin` is set,
 * or keeps an explicit `head_sha` when testing mismatches/races.
 * `requiredChecks` are the names of the required status checks: true for one, false for none. With `checksAnswer` the
 * forge says something else instead: "error" for an API error, or any text. `advanceBaseOnList` moves the base branch on
 * origin while ship-gate.sh runs, and with "fetched" the ref of this repository as well. `retargetOnComment` is the base
 * that somebody gives the PR once it was updated, just before auto-merge would go on again.
 */
function makeForgeStub(repo, {
  forge,
  prNumber = 42,
  state = "OPEN",
  merged = false,
  head = "feat/x",
  base = "main",
  headSha = null,
  crossRepo = false,
  headRepo = "",
  repoSlug = "org/repo",
  autoMerge = true,
  requiredChecks = true,
  checksAnswer = null,
  disableFail = false,
  commentFail = false,
  enableFail = false,
  viewFail = false,
  viewMalformed = false,
  mergeAfterPush = false,
  mutateHeadOnList = false,
  advanceRemoteOnList = false,
  advanceBaseOnList = false,
  retargetOnComment = null,
}) {
  const binDir = path.join(repo.out, `bin-${forge}-${++repo.sidCount}`);
  const stateFile = path.join(binDir, "state.json");
  const logFile = path.join(binDir, "calls.log");
  const commentFile = path.join(binDir, "comment.txt");
  const helperPy = path.join(binDir, "forge_stub.py");
  fs.mkdirSync(binDir, { recursive: true });

  const initState = {
    forge,
    prNumber,
    state,
    merged,
    head,
    base,
    headSha,
    crossRepo,
    headRepo,
    repoSlug,
    autoMerge,
    timeline: autoMerge ? [{ type: "pull_scheduled_merge" }] : [],
    requiredChecks: Array.isArray(requiredChecks) ? requiredChecks : requiredChecks ? ["ci"] : [],
    checksAnswer,
    disableFail,
    commentFail,
    enableFail,
    viewFail,
    viewMalformed,
    mergeAfterPush,
    mutateHeadOnList,
    advanceRemoteOnList,
    advanceBaseOnList,
    retargetOnComment,
    origin: repo.origin,
    work: repo.work,
    prListCount: 0,
  };
  write(stateFile, JSON.stringify(initState, null, 2));

  write(
    helperPy,
    `#!/usr/bin/env python3
import json, os, subprocess, sys

state_file, log_file, comment_file = sys.argv[1], sys.argv[2], sys.argv[3]
args = sys.argv[4:]
if args and args[0] == "--no-input":
    args = args[1:]

with open(state_file, "r", encoding="utf-8") as f:
    st = json.load(f)

def save():
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(st, f, indent=2)

def log(entry):
    with open(log_file, "a", encoding="utf-8") as f:
        f.write(entry + "\\n")

def origin_head():
    out = subprocess.run(
        ["git", "--git-dir", st["origin"], "rev-parse", "--verify", "--quiet", "refs/heads/" + st["head"]],
        capture_output=True, text=True,
    )
    return out.stdout.strip()

def current_sha():
    return st["headSha"] if st["headSha"] is not None else origin_head()

cmd = " ".join(args[:2])

if cmd == "repo view":
    print(st["repoSlug"])
    sys.exit(0)

if cmd == "pr list":
    st["prListCount"] += 1
    log("pr_list")
    if st.get("mutateHeadOnList") and st["prListCount"] == 1:
        p = os.path.join(st["work"], "src/app.py")
        with open(p, "a", encoding="utf-8") as f:
            f.write("# moved\\n")
        subprocess.run(["git", "-C", st["work"], "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], check=True)
        subprocess.run(["git", "-C", st["work"], "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "moved"], check=True)
    if st.get("advanceRemoteOnList") and st["prListCount"] == 1:
        # Simulate another contributor pushing a commit to the remote PR branch during ship-gate.sh
        other = os.path.join(os.path.dirname(state_file), "other-clone")
        subprocess.run(["git", "clone", "-q", "-b", st["head"], st["origin"], other], check=True)
        with open(os.path.join(other, "src/app.py"), "a", encoding="utf-8") as f:
            f.write("# remote race\\n")
        subprocess.run(["git", "-C", other, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], check=True)
        subprocess.run(["git", "-C", other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "remote race"], check=True)
        subprocess.run(["git", "-C", other, "push", "-q", "origin", st["head"]], check=True)
    if st.get("advanceBaseOnList") and st["prListCount"] == 1:
        # Simulate somebody merging into the base branch during ship-gate.sh, maybe with a fetch in another worktree
        other = os.path.join(os.path.dirname(state_file), "base-clone")
        subprocess.run(["git", "clone", "-q", "-b", st["base"], st["origin"], other], check=True)
        with open(os.path.join(other, "merged.txt"), "w", encoding="utf-8") as f:
            f.write("merged meanwhile\\n")
        subprocess.run(["git", "-C", other, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A"], check=True)
        subprocess.run(["git", "-C", other, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "merged meanwhile"], check=True)
        subprocess.run(["git", "-C", other, "push", "-q", "origin", st["base"]], check=True)
        if st["advanceBaseOnList"] == "fetched":
            subprocess.run(["git", "-C", st["work"], "fetch", "-q", "origin"], check=True)
    save()
    print("[]")
    sys.exit(0)

if cmd == "pr create":
    log("pr_create")
    if st["forge"] == "github":
        print(f"https://github.com/{st['repoSlug']}/pull/{st['prNumber']}")
    else:
        print(json.dumps({"number": st["prNumber"], "url": f"https://gitea.example.com/{st['repoSlug']}/pulls/{st['prNumber']}"}))
    sys.exit(0)

if cmd == "pr view":
    log("pr_view")
    if st["viewFail"]:
        sys.stderr.write("pull request not found\\n")
        sys.exit(1)
    if st["viewMalformed"]:
        print("NOT_JSON{{{")
        sys.exit(0)
    # If mergeAfterPush is armed and origin already moved away from initial headSha (or pr_list already ran), report MERGED
    if st.get("mergeAfterPush") and st["prListCount"] >= 1:
        st["state"] = "MERGED"
        st["merged"] = True
        save()
    sha = current_sha()
    if "--jq" in args:
        idx = args.index("--jq")
        if args[idx + 1] == ".head_sha":
            print(sha)
            sys.exit(0)
    if st["forge"] == "github":
        obj = {
            "number": st["prNumber"],
            "state": st["state"],
            "headRefName": st["head"],
            "baseRefName": st["base"],
            "headRefOid": sha,
            "isCrossRepository": st["crossRepo"],
            "autoMergeRequest": {"mergeMethod": "SQUASH"} if st["autoMerge"] else None,
            "url": f"https://github.com/{st['repoSlug']}/pull/{st['prNumber']}",
        }
    else:
        gstate = "closed" if st["state"] in ("CLOSED", "MERGED") else "open"
        obj = {
            "number": st["prNumber"],
            "state": gstate,
            "merged": st["merged"] or st["state"] == "MERGED",
            "head": st["head"],
            "base": st["base"],
            "head_sha": sha,
            "head_repo": st["headRepo"],
            "url": f"https://gitea.example.com/{st['repoSlug']}/pulls/{st['prNumber']}",
        }
    print(json.dumps(obj))
    sys.exit(0)

if cmd == "pr timeline":
    log("pr_timeline")
    print(json.dumps(st["timeline"]))
    sys.exit(0)

if cmd == "pr merge":
    if "--disable-auto" in args:
        log("disable_auto_merge")
        if st["disableFail"]:
            sys.stderr.write("no scheduled merge\\n")
            sys.exit(1)
        st["autoMerge"] = False
        st["timeline"].append({"type": "pull_cancel_scheduled_merge"})
        save()
        sys.exit(0)
    if "--auto" in args:
        match_sha = ""
        if "--match-head-commit" in args:
            match_sha = args[args.index("--match-head-commit") + 1]
        log(f"enable_auto_merge:{match_sha}")
        if st["enableFail"]:
            sys.stderr.write("failed to enable auto merge\\n")
            sys.exit(1)
        st["autoMerge"] = True
        st["timeline"].append({"type": "pull_scheduled_merge"})
        save()
        sys.exit(0)
    sys.exit(1)

if cmd == "pr comment":
    log("pr_comment")
    if "--body-file" in args:
        bf = args[args.index("--body-file") + 1]
        with open(bf, "r", encoding="utf-8") as f:
            body = f.read()
        with open(comment_file, "w", encoding="utf-8") as f:
            f.write(body)
    if st.get("retargetOnComment"):
        st["base"] = st["retargetOnComment"]
        save()
    if st["commentFail"]:
        sys.stderr.write("comment API error\\n")
        sys.exit(1)
    sys.exit(0)

def answer_instead():
    if st["checksAnswer"] == "error":
        sys.stderr.write("HTTP 403: Resource not accessible\\n")
        sys.exit(1)
    if st["checksAnswer"] is not None:
        print(st["checksAnswer"])
        sys.exit(0)

if args and args[0] == "api":
    endpoint = next((a for a in args[1:] if not a.startswith("-")), "")
    if endpoint.endswith("/protection/required_status_checks"):
        answer_instead()
        print(json.dumps(st["requiredChecks"]))
        sys.exit(0)
    if "/rules/branches/" in endpoint:
        if "--paginate" not in args:
            sys.stderr.write("rulesets come in pages\\n")
            sys.exit(1)
        print("[]")
        sys.exit(0)
    print("[]")
    sys.exit(0)

if args[:3] == ["branch", "protection", "list"]:
    answer_instead()
    if st["requiredChecks"]:
        print(json.dumps([{"rule": st["base"], "status_check_required": True, "status_checks": st["requiredChecks"]}]))
    else:
        print(json.dumps([]))
    sys.exit(0)

sys.stderr.write(f"unexpected stub invocation: {args}\\n")
sys.exit(1)
`,
    0o755,
  );

  const cliName = forge === "github" ? "gh" : "gt";
  const binPath = path.join(binDir, cliName);
  write(
    binPath,
    `#!/bin/sh\nexec python3 -B -I -S "${helperPy}" "${stateFile}" "${logFile}" "${commentFile}" "$@"\n`,
    0o755,
  );

  const env = {
    AHOO_SWARM_FORGE: forge,
    ...(forge === "github" ? { AHOO_SWARM_GH_BIN: binPath } : { AHOO_SWARM_GT_BIN: binPath }),
  };

  return {
    binDir,
    binPath,
    env,
    stateFile,
    logFile,
    commentFile,
    calls: () => (fs.existsSync(logFile) ? fs.readFileSync(logFile, "utf8").trim().split("\n").filter(Boolean) : []),
    comment: () => (fs.existsSync(commentFile) ? fs.readFileSync(commentFile, "utf8") : ""),
    state: () => readJson(stateFile),
  };
}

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
