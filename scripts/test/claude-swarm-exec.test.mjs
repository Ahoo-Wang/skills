// claude-exec.py by itself: the limit, signals, what a child gets of the environment, and the version of claude.
// claude-swarm-runner.test.mjs has it behind claude-run.sh and doctor.sh.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const EXEC = path.join(ROOT, "plugins/ahoo-claude-swarm/skills/claude-collab/scripts/claude-exec.py");
// What a Mac comes with is Python 3.9, and older than what is usually first in PATH.
const PYTHON = fs.existsSync("/usr/bin/python3") ? "/usr/bin/python3" : "python3";
const PY_FLAGS = ["-B", "-I", "-S"];

const TMP = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "claude-swarm-exec-")));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

const write = (file, text, mode = 0o644) => {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, text, { mode });
  return file;
};

/** Starts a command; `done` has {code, signal, stdout, stderr, ms} once it has ended and nobody writes any more. */
function start(command, args, { env = process.env, cwd = TMP, input = "" } = {}) {
  const began = Date.now();
  const child = spawn(command, args, { cwd, env, stdio: ["pipe", "pipe", "pipe"] });
  const r = { stdout: "", stderr: "" };
  for (const name of ["stdout", "stderr"]) child[name].setEncoding("utf8").on("data", (text) => (r[name] += text));
  child.stdin.on("error", () => {}); // it need not read what it is given
  child.stdin.end(input);
  const done = new Promise((resolve, reject) => {
    child.on("error", reject).on("close", (code, signal) => resolve({ code, signal, ...r, ms: Date.now() - began }));
  });
  return { child, done };
}

const claudeExec = (args, o) => start(PYTHON, [...PY_FLAGS, EXEC, ...args], o).done;

/** Exit code 64, one line on stderr that says why, and nothing on stdout. */
async function assertUsage(args, message = /^ERROR: /) {
  const r = await claudeExec(args);
  assert.deepEqual([r.code, r.stdout], [64, ""], `${JSON.stringify(args)}: ${r.stderr}`);
  assert.match(r.stderr, /^ERROR: .+\n$/);
  assert.match(r.stderr, message);
  return r;
}

const isAlive = (pid) => {
  try {
    process.kill(pid, 0);
    return true;
  } catch {
    return false;
  }
};

async function assertGone(...pids) {
  for (const end = Date.now() + 5_000; pids.some(isAlive) && Date.now() < end; ) await sleep(20);
  assert.deepEqual(pids.filter(isAlive), [], "still running");
}

// A child with a child of its own. Once both are there it notes down who they are and whether SIGINT was ignored from the
// start. `ends` ends at a signal and notes down which, `stays` ignores them, and so does its child.
const FAMILY = write(
  path.join(TMP, "family.py"),
  `
import json, os, signal, subprocess, sys, time

mode, note = sys.argv[1:3]
ignored = signal.getsignal(signal.SIGINT) == signal.SIG_IGN


def put(name, value):
    with open(name + ".new", "w") as f:
        json.dump(value, f)
    os.replace(name + ".new", name)


def end(signum, _frame):
    put(note + ".signal", signum)
    sys.exit(0)


for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(signum, end if mode == "ends" else signal.SIG_IGN)
other = subprocess.Popen(
    [sys.executable, "-B", "-I", "-S", "-c", "import time; print('there', flush=True); time.sleep(300)"],
    stdout=subprocess.PIPE,
)
other.stdout.readline()
put(note, {"pids": [os.getpid(), other.pid], "ignored": ignored})
time.sleep(300)
`,
);

let count = 0;

/** The arguments of a family under the watchdog, and where it leaves its notes. */
function family(mode, ...options) {
  const note = path.join(TMP, `family-${++count}.json`);
  return { note, args: [...PY_FLAGS, EXEC, "run", ...options, "--", PYTHON, ...PY_FLAGS, FAMILY, mode, note] };
}

async function readNote(file) {
  for (const end = Date.now() + 30_000; !fs.existsSync(file); await sleep(20)) assert.ok(Date.now() < end, `${file} did not appear`);
  return JSON.parse(fs.readFileSync(file, "utf8"));
}

const parallel = { concurrency: true };

describe("claude-exec.py run: the end of a process group", parallel, () => {
  test("W3-R16-01: at the limit the whole group ends, and the exit code is 124 however it does", async () => {
    await Promise.all(
      [["ends"], ["stays", "--kill-after", "0.5s"]].map(async ([mode, ...options]) => {
        const { note, args } = family(mode, "--limit", "3s", ...options);
        // Started with SIGINT ignored, as in the background of a script. Whatever inherits that never gets a SIGINT.
        const r = await start("bash", ["-c", 'trap "" INT; exec "$@"', "_", PYTHON, ...args]).done;
        assert.deepEqual([r.code, r.signal], [124, null], r.stderr);
        const { pids, ignored } = await readNote(note);
        assert.equal(ignored, false, "a child begins with the default for SIGINT");
        await assertGone(...pids);
        assert.ok(r.ms >= 3_000, `ended after ${r.ms} ms`);
        // Without --kill-after there are 60 seconds for that, and nobody has needed them.
        assert.ok(r.ms < 40_000, `ended after ${r.ms} ms`);
        if (mode === "ends") assert.equal(await readNote(`${note}.signal`), os.constants.signals.SIGINT);
      }),
    );
  });

  test("W3-R16-02: a signal is passed on to the whole group, and shows in the exit code", async () => {
    const cases = [
      ["SIGTERM", 143, "ends"],
      ["SIGTERM", 143, "stays", "--forward-grace", "0.5s"],
      ["SIGINT", 130, "ends"],
      ["SIGHUP", 129, "ends"],
    ];
    await Promise.all(
      cases.map(async ([signal, code, mode, ...options]) => {
        const { note, args } = family(mode, "--limit", "2m", ...options);
        const { child, done } = start(PYTHON, args);
        const { pids } = await readNote(note);
        child.kill(signal);
        const r = await done;
        assert.deepEqual([r.code, r.signal], [code, null], `${signal} ${mode}: ${r.stderr}`);
        await assertGone(...pids);
        if (mode === "ends") assert.equal(await readNote(`${note}.signal`), os.constants.signals[signal]);
      }),
    );
  });
});

describe("claude-exec.py run: what a child gets", parallel, () => {
  /** The variables of `env` that a child gets. Python and macOS may add some of their own, which are not looked at. */
  async function passedOn(env, ...options) {
    const print = "process.stdout.write(JSON.stringify(process.env))";
    const r = await claudeExec(["run", "--limit", "60s", ...options, "--", process.execPath, "-e", print], { env });
    assert.equal(r.code, 0, r.stderr);
    assert.equal(r.stderr, "");
    const got = Object.fromEntries(Object.entries(JSON.parse(r.stdout)).filter(([name]) => name in env));
    assert.ok(got.PATH.endsWith(env.PATH), "the python3 of macOS may put directories of its own in front");
    return { ...got, PATH: env.PATH };
  }
  const usual = { PATH: process.env.PATH, HOME: path.join(TMP, "home"), TMPDIR: TMP, LC_ALL: "C" };
  const named = (...names) => Object.fromEntries(names.map((name) => [name, `value of ${name}`]));
  const THINKING = ["MAX_THINKING_TOKENS", "CLAUDE_CODE_DISABLE_THINKING", "CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING"];
  const FORGE_TOKENS = ["GH_TOKEN", "GITHUB_TOKEN", "GITEA_TOKEN", "GITLAB_TOKEN", "FORGEJO_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"];
  const CLOUD = ["AWS_ACCESS_KEY_ID", "AWS_REGION", "AZURE_CLIENT_SECRET", "OPENAI_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS"];

  test("W3-R16-03: only what claude needs is passed on", async () => {
    const kept = {
      ...usual,
      ...named(
        "HTTP_PROXY", "https_proxy", "NO_PROXY", "LC_MESSAGES", "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_EFFORT_LEVEL", "ANTHROPIC_BASE_URL",
        "XDG_CONFIG_HOME", "GIT_CONFIG_GLOBAL", "JAVA_HOME", "BASH_MAX_TIMEOUT_MS", "DISABLE_TELEMETRY", "TERM",
      ),
    };
    const dropped = {
      ...named(
        ...THINKING, ...FORGE_TOKENS, ...CLOUD, "NPM_TOKEN", "KUBECONFIG", "SSH_AUTH_SOCK", "AHOO_SWARM_PASS_ENV", "SOME_VARIABLE",
        // Only like one of those above.
        "path", "Http_Proxy", "MY_CLAUDE_KEY", "CLAUDE", "GIT_DIR", "HOMEBREW_PREFIX",
      ),
      NODE_OPTIONS: "--no-warnings",
    };
    assert.deepEqual(await passedOn({ ...kept, ...dropped }), kept);
  });

  test("W3-R16-04: --pass-env names more, but no credentials and nothing that changes the thinking", async () => {
    const mine = named("FOO_ONE", "_two3", "NOT_NAMED");
    const { NOT_NAMED, ...asked } = mine;
    assert.deepEqual(await passedOn({ ...usual, ...mine }, "--pass-env", "FOO_ONE,_two3,IS_NOT_SET"), { ...usual, ...asked });
    assert.deepEqual(await passedOn({ ...usual, ...mine }, "--pass-env", ""), usual);

    const marker = path.join(TMP, "was-started");
    const refused = async (names, message) => {
      await assertUsage(["check", "--limit", "1s", "--pass-env", names], message);
      await assertUsage(["run", "--limit", "9s", "--pass-env", names, "--", "touch", marker], message);
    };
    const banned = [...THINKING, ...FORGE_TOKENS, ...CLOUD];
    await Promise.all(banned.map((name) => refused(`FOO_ONE,${name}`, new RegExp(`cannot name ${name}, `))));
    const malformed = ["a b", "1BAD", "A,", ",A", "A,,B", "A=1", "A*", " A", "A\n", ",", "Ä"];
    await Promise.all(malformed.map((names) => refused(names, /--pass-env wants names of variables, separated by commas/)));
    // Whoever writes an assignment may have written a secret.
    assert.doesNotMatch((await assertUsage(["check", "--limit", "1s", "--pass-env", "GH_TOKEN=hunter2"])).stderr, /hunter2/);
    assert.ok(!fs.existsSync(marker));
  });

  /** An empty directory for temporary files, and a worktree with a module in it. */
  function places(name) {
    const [tmp, work] = ["tmp", "work"].map((dir) => path.join(TMP, name, dir));
    fs.mkdirSync(tmp, { recursive: true });
    write(path.join(work, "src/app.py"), "x = 1\n");
    return { tmp, work, env: { ...usual, TMPDIR: tmp } };
  }

  test("python3 is told to leave its bytecode in a directory that goes with the run, whatever the caller has set", async () => {
    const { tmp, work, env } = places("told");
    const print = "import json, os, sys; print(json.dumps([sys.dont_write_bytecode, sys.pycache_prefix, os.path.isdir(sys.pycache_prefix)]))";
    const own = { PYTHONDONTWRITEBYTECODE: "", PYTHONPYCACHEPREFIX: work };
    for (const more of [[], ["--pass-env", "PYTHONDONTWRITEBYTECODE,PYTHONPYCACHEPREFIX"]]) {
      const r = await claudeExec(["run", "--limit", "60s", ...more, "--", PYTHON, "-c", print], { env: { ...env, ...own }, cwd: work });
      assert.equal(r.code, 0, r.stderr);
      const [isOff, prefix, isThere] = JSON.parse(r.stdout);
      assert.deepEqual([isOff, path.dirname(prefix), isThere], [true, tmp, true]);
      assert.deepEqual(fs.readdirSync(tmp), [], "it is gone with the run");
    }
    // Also when the limit ends the run, or there is no such command.
    for (const [command, code] of [[["sleep", "60"], 124], [["no-such-command-anywhere"], 127]]) {
      const r = await claudeExec(["run", "--limit", "0.3s", "--kill-after", "1s", "--", ...command], { env, cwd: work });
      assert.equal(r.code, code, r.stderr);
      assert.deepEqual(fs.readdirSync(tmp), [], command[0]);
    }
    const version = await claudeExec(["version", "--cwd", work], { env });
    assert.equal(version.code, 0);
    assert.deepEqual(fs.readdirSync(tmp), [], "asking for the version makes none");
  });

  test("py_compile, which writes also when it is told not to, writes nothing into the worktree", async () => {
    const { tmp, work, env } = places("compiled");
    const r = await claudeExec(["run", "--limit", "60s", "--", PYTHON, "-m", "py_compile", "src/app.py"], { env, cwd: work });
    assert.deepEqual([r.code, r.stderr], [0, ""]);
    assert.deepEqual(fs.readdirSync(work, { recursive: true }).sort(), ["src", "src/app.py"]);
    assert.deepEqual(fs.readdirSync(tmp), []);
  });

  test("W3-R16-04: durations and commands that cannot be used", async () => {
    const marker = path.join(TMP, "was-started-too");
    const run = ["--", "touch", marker];
    const wrong = ["", "0", "0s", "0.0m", "5x", "-1", "+1", "1e3", "inf", "nan", ".5", "5.", " 5", "5 s", "5s\n", "5S", "1h30m", "9".repeat(400)];
    await Promise.all(wrong.flatMap((limit) => [assertUsage(["check", "--limit", limit]), assertUsage(["run", "--limit", limit, ...run])]));
    const others = ["--kill-after", "--forward-grace"].flatMap((flag) => ["0", "5x"].map((value) => [flag, value]));
    await Promise.all(others.map(([flag, value]) => assertUsage(["run", "--limit", "9s", flag, value, ...run], new RegExp(`${flag} wants `))));
    const calls = [[], ["start"], ["check"], ["run", ...run], ["run", "--limit", "1s"], ["run", "--limit", "1s", "--"], ["run", "--lim", "1s", ...run], ["check", "--limit", "1s", "more"]];
    await Promise.all(calls.map((args) => assertUsage(args)));
    assert.ok(!fs.existsSync(marker));

    for (const limit of ["90", "1.5s", "45m", "2h", "1d", "0.001"]) {
      const r = await claudeExec(["check", "--limit", limit, "--pass-env", "FOO_ONE"]);
      assert.deepEqual([r.code, r.stdout, r.stderr], [0, "", ""], limit);
    }

    const plain = write(path.join(TMP, "plain.txt"), "no program\n");
    const headless = write(path.join(TMP, "no-interpreter"), "no program either\n", 0o755);
    for (const [command, code] of [["no-such-command-anywhere", 127], [path.join(TMP, "nothing"), 127], [plain, 126], [headless, 126], [TMP, 126]]) {
      const r = await claudeExec(["run", "--limit", "9s", "--", command]);
      assert.deepEqual([r.code, r.stdout], [code, ""], `${command}: ${r.stderr}`);
      assert.match(r.stderr, /^ERROR: cannot run .+\n$/);
    }
  });

  test("what a command reads, prints and exits with is its own, also the arguments behind --", async () => {
    const script = 'cat; printf "%s|" "$@"; echo problem >&2; exit 7';
    const r = await claudeExec(["run", "--limit", "60s", "--", "sh", "-c", script, "_", "--limit", "--", "a b"], { input: "prompt\n" });
    assert.deepEqual([r.code, r.stdout, r.stderr], [7, "prompt\n--limit|--|a b|", "problem\n"]);
    const killed = await claudeExec(["run", "--limit", "60s", "--", "sh", "-c", "kill -9 $$"]);
    assert.deepEqual([killed.code, killed.signal], [137, null]);
  });
});

describe("claude-exec.py version", parallel, () => {
  /** What it says of a `claude` with this body; whatever that is, it is one line and no error. */
  async function version(body, { args = [], env = {} } = {}) {
    const bin = path.join(TMP, `claude-${++count}`);
    fs.mkdirSync(bin);
    if (body !== null) write(path.join(bin, "claude"), `#!/bin/sh\n${body}\n`, 0o755);
    const r = await claudeExec(["version", ...args], { env: { PATH: `${bin}:/usr/bin:/bin`, HOME: TMP, ...env } });
    assert.deepEqual([r.code, r.stderr], [0, ""]);
    assert.match(r.stdout, /^[^\n]+\n$/);
    return { ...r, text: r.stdout.trim() };
  }

  test("W3-R16-05: says the number, or that it is unknown", async () => {
    const cases = [
      ['echo "2.1.113 (Claude Code)"', "2.1.113"],
      ["printf '\\n 2.1.113-beta.1+x7 '", "2.1.113-beta.1+x7"],
      ['[ "$1" = --version ] && [ $# = 1 ] && echo 3.0.0', "3.0.0"],
      ["cat; echo 3.0.1", "3.0.1"], // stdin is empty, and not that of the caller
      [`echo '{"subtype":"success","version":"2.1.113"}'`, "unknown"],
      ["echo v2.1.113", "unknown"],
      ["echo 2.1", "unknown"],
      [":", "unknown"],
      ["echo 2.1.113; exit 3", "unknown"],
      [null, "unknown"], // there is no claude
    ];
    await Promise.all(cases.map(async ([body, expected]) => assert.equal((await version(body)).text, expected, String(body))));
  });

  test("W3-R16-05: waits for 5 seconds at most, and leaves nothing behind", async () => {
    const cases = [
      (pid) => `echo $$ >"${pid}"; exec sleep 60`,
      (pid) => `echo $$ >"${pid}"; echo 2.1.113; exec sleep 60`,
      (pid) => `trap "" INT TERM; echo $$ >"${pid}"; while :; do sleep 1; done`,
      (pid) => `echo $$ >"${pid}"; exec yes 2.1.113`,
    ];
    await Promise.all(
      cases.map(async (body, n) => {
        const pid = path.join(TMP, `version-${n}.pid`);
        const r = await version(body(pid));
        assert.equal(r.text, "unknown", body("PID"));
        assert.ok(r.ms < 9_000, `took ${r.ms} ms`);
        await assertGone(Number(fs.readFileSync(pid, "utf8")));
      }),
    );
  });

  test("W3-R16-05: takes only the usual variables along, and starts where it is told or in /", async () => {
    const leaks = 'if [ -n "$FOO_ONE$AHOO_SWARM_PASS_ENV$GH_TOKEN" ]; then echo 9.9.9; else echo 1.2.3; fi';
    assert.equal((await version(leaks, { env: { FOO_ONE: "x", GH_TOKEN: "x", AHOO_SWARM_PASS_ENV: "FOO_ONE" } })).text, "1.2.3");

    const where = `case "$(pwd -P)" in /) echo 1.0.0 ;; "${TMP}") echo 2.0.0 ;; *) echo 3.0.0 ;; esac`;
    assert.equal((await version(where)).text, "1.0.0");
    assert.equal((await version(where, { args: ["--cwd", TMP] })).text, "2.0.0");
    assert.equal((await version(where, { args: ["--cwd", path.join(TMP, "gone")] })).text, "1.0.0");
  });
});

test("it can be started by its name, and leaves no bytecode", () => {
  assert.equal(fs.statSync(EXEC).mode & 0o111, 0o111);
  assert.match(fs.readFileSync(EXEC, "utf8"), /^#!\/usr\/bin\/env python3\n/);
  assert.ok(!fs.existsSync(path.join(path.dirname(EXEC), "__pycache__")));
});
