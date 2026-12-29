// What the files claude-swarm-ship-update-*.test.mjs share. Node runs each of them in a process of its own, so each has
// its own TMP, its own counters and its own cleanup.

import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after } from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "..");
const PLUGIN = fs.realpathSync(path.join(ROOT, "plugins", "ahoo-claude-swarm"));
const CB = path.join(PLUGIN, "skills/claude-collab/scripts/circuit-breaker.py");
export const SCRIPTS = {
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

export const write = (file, text, mode) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text, mode ? { mode } : undefined);
};
export const readJson = (file) => JSON.parse(fs.readFileSync(file, "utf8"));
export const readLines = (file) =>
  fs.existsSync(file) ? fs.readFileSync(file, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l)) : [];
export const writeLines = (file, rows) => write(file, rows.map((r) => `${JSON.stringify(r)}\n`).join(""));

const ENV = Object.fromEntries(Object.entries(process.env).filter(([k]) => !k.startsWith("AHOO_SWARM_")));
ENV.HOME = path.join(TMP, "home");
fs.mkdirSync(ENV.HOME, { recursive: true });

export const git = (cwd, ...args) =>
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
export class Repo {
  constructor({ base = "main", sliceId = "s-default", tier = "T2-localized", installHook = true } = {}) {
    const dir = path.join(TMP, `repo-${++repoCount}`);
    this.dir = dir;
    this.autoInstallHook = installHook;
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
    // ship-gate.sh holds without it. Not before now: some tests push by hand while they build the branch.
    if (this.autoInstallHook && !fs.existsSync(path.join(this.git, "hooks/pre-push"))) this.mustCb("install-hooks");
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
export function makeForgeStub(repo, {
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
