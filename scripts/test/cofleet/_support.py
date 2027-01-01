import sys; sys.dont_write_bytecode = True
# What the tests of plugins/cofleet share: a repository, a place for state and settings of its own, the CLI as a child,
# and receipts by hand.

import contextlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
PLUGIN = os.path.join(ROOT, "plugins", "cofleet")
CLI = os.path.join(PLUGIN, "cli", "cofleet.py")
HOOK = os.path.join(PLUGIN, "hooks", "confirm-hook.py")
sys.path.insert(0, os.path.dirname(CLI))

CI_MARKERS = ("CI", "GITHUB_ACTIONS", "BUILDKITE", "CIRCLECI", "GITLAB_CI", "JENKINS_URL", "TF_BUILD", "TRAVIS")
DONE = "COFLEET_DONE "
DONE_KEYS = ["command", "outcome", "retryable", "exit", "receipt"]
URL = "https://git.example.com/team/app.git"
REPO_ID = "git.example.com/team/app"
REASON = "the user has looked at it"
CONVERSATION = {"ANTIGRAVITY_CONVERSATION_ID": "conv-A"}  # by this the CLI knows that the hook has asked before the call began
CONFIG = {"schema_version": 1, "backends": {"claude": {"timeout_sec": 60}}}


def clean_env(**more):
    """The environment without what could reach a user's own state, session or keys."""
    away = ("ANTHROPIC_", "OPENAI_", "CLAUDE", "COFLEET_", "ANTIGRAVITY_", "GIT_", "AWS_", "CODEX_", *CI_MARKERS)
    env = {key: value for key, value in os.environ.items() if not key.startswith(away)}
    env.update(PYTHONDONTWRITEBYTECODE="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1")
    env.update({key: str(value) for key, value in more.items()})
    return env


@contextlib.contextmanager
def environment(**values):
    """os.environ with these values, None for one that is not there, and as it was before afterwards."""
    before = dict(os.environ)
    for key, value in values.items():
        os.environ.pop(key, None)
        if value is not None:
            os.environ[key] = str(value)
    try:
        yield
    finally:
        os.environ.clear()
        os.environ.update(before)


class Ran:
    """What a call of the CLI came to."""

    def __init__(self, done):
        self.code, self.out, self.err = done.returncode, done.stdout, done.stderr
        lines = self.out.splitlines()
        self.last = lines[-1] if lines else ""
        self.done = json.loads(self.last[len(DONE):]) if self.last.startswith(DONE) else None

    def result(self):
        return json.loads(self.out.splitlines()[-2])

    @property
    def error(self):
        """The code of the error on stderr."""
        return next((line.split("[")[1].split("]")[0] for line in self.err.splitlines() if line.startswith("cofleet: error[")), None)

    def __str__(self):
        return "exit %s\n--- stdout\n%s\n--- stderr\n%s" % (self.code, self.out, self.err)


def _safe_path(path, tmp):
    """Strip host directories holding real claude/codex binaries so unit tests never spawn live agent CLIs."""
    keep, shims = [], os.path.join(tmp, "host-tools")
    for folder in path.split(os.pathsep):
        if not os.path.isabs(folder) or not os.path.isdir(folder):
            continue
        if any(os.path.isfile(os.path.join(folder, agent)) for agent in ("claude", "codex")):
            has_tool = False
            for tool in ("git", "python3", "grep", "sh", "env", "true", "false", "sleep", "cat", "echo", "sed", "awk", "tr", "head", "tail", "wc", "chmod", "rm", "cp", "mv", "mkdir", "ls", "uname", "touch", "date"):
                target, link = os.path.join(folder, tool), os.path.join(shims, tool)
                if os.path.isfile(target) and os.access(target, os.X_OK):
                    if not os.path.lexists(link):
                        os.makedirs(shims, mode=0o700, exist_ok=True)
                        os.symlink(target, link)
                    has_tool = True
            if has_tool and shims not in keep:
                keep.append(shims)
        elif folder not in keep:
            keep.append(folder)
    return os.pathsep.join(keep)


class TempCase(unittest.TestCase):
    """A directory for each test, with state and settings in it."""

    maxDiff = None

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="t-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state, self.config = os.path.join(self.tmp, "state"), os.path.join(self.tmp, "config")
        self.home = os.path.join(self.tmp, "home")
        for folder in (self.state, self.config, self.home):
            os.mkdir(folder, 0o700)
        os.mkdir(os.path.join(self.tmp, "tmp"), 0o700)
        scope = environment(
            COFLEET_STATE_DIR=self.state, COFLEET_CONFIG_DIR=self.config, HOME=self.home, TMPDIR=os.path.join(self.tmp, "tmp"),
            CLAUDE_CONFIG_DIR=os.path.join(self.home, ".claude"), GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1",
            PATH=_safe_path(os.environ.get("PATH", ""), self.tmp),
            **dict.fromkeys(CI_MARKERS),
        )
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        self.addCleanup(setattr, tempfile, "tempdir", tempfile.tempdir)
        tempfile.tempdir = None

    def no_agents_path(self, *extra):
        """A PATH with basic host tools and `extra` dirs, never exposing real host claude/codex."""
        base_path = _safe_path(os.environ.get("PATH", ""), self.tmp)
        parts = [p for p in extra if p] + [p for p in base_path.split(os.pathsep) if p and not p.startswith(self.tmp + os.sep) or p == os.path.join(self.tmp, "host-tools")]
        return os.pathsep.join(dict.fromkeys(parts))

    def put(self, path, data, mode=None):
        """Write a file below the directory of the test, or at an absolute path."""
        path = os.path.join(self.tmp, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(data if isinstance(data, bytes) else data.encode("utf-8"))
        if mode is not None:
            os.chmod(path, mode)
        return path

    def settings(self, value=CONFIG, **claude):
        value = json.loads(json.dumps(value))
        value["backends"]["claude"].update(claude)
        return self.put(os.path.join(self.config, "config.json"), json.dumps(value), 0o600)

    def assertRaisesCode(self, code, call, *args, **options):
        from cofleet.base import SwarmError
        with self.assertRaises(SwarmError) as caught:
            call(*args, **options)
        self.assertEqual(caught.exception.code, code, str(caught.exception))
        return caught.exception


class RepoCase(TempCase):
    """A repository with origin/main and a branch feat/x that changes src/app.py."""

    base_files = {"src/app.py": "def one():\n    return 1\n", "README.md": "# App\n", "docs/a.md": "a\n"}
    change = {"src/app.py": "def one():\n    return 2\n"}

    def setUp(self):
        super().setUp()
        self.repo = os.path.join(self.tmp, "repo")
        os.mkdir(self.repo)
        self.git("init", "-q", "-b", "main")
        self.git("config", "remote.origin.url", URL)
        self.commit("base", self.base_files)
        self.publish()
        self.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.git("checkout", "-q", "-b", "feat/x")
        if self.change:
            self.commit("change", self.change)

    def git(self, *args, cwd=None, data=None, check=True, **env):
        date = {"GIT_AUTHOR_DATE": "2026-01-02T03:04:05Z", "GIT_COMMITTER_DATE": "2026-01-02T03:04:05Z"}
        identity = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.com", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@example.com"}
        done = subprocess.run(
            ["git", *args], cwd=cwd or self.repo, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=clean_env(**dict(date, **identity, **env)),
        )
        if check and done.returncode:
            raise AssertionError("git %s: %s" % (" ".join(args), done.stderr.decode()))
        return done.stdout.decode("utf-8", "surrogateescape").strip()

    def commit(self, message, files=None, amend=False, **env):
        for path, data in (files or {}).items():
            if data is None:
                os.unlink(os.path.join(self.repo, path))
            else:
                self.put(os.path.join(self.repo, path), data)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", *(["--amend"] if amend else []), "-m", message, **env)
        return self.git("rev-parse", "HEAD")

    def publish(self, rev="HEAD"):
        """What the target branch of origin has now."""
        self.git("update-ref", "refs/remotes/origin/main", rev)

    def on_target(self, files, message="target"):
        """A commit that only the target branch has."""
        branch = self.git("rev-parse", "--abbrev-ref", "HEAD")
        self.git("checkout", "-q", "--detach", "refs/remotes/origin/main")
        self.commit(message, files)
        self.publish()
        self.git("checkout", "-q", branch)

    def swarm(self, *args, cwd=None, python=("python3", "-B", "-I"), timeout=90, **env):
        """Run the CLI as it is run for real."""
        given = clean_env(**{key: os.environ[key] for key in (
            "COFLEET_STATE_DIR", "COFLEET_CONFIG_DIR", "HOME", "TMPDIR", "CLAUDE_CONFIG_DIR", "PATH")})
        for key, value in env.items():
            given.pop(key, None)
            if value is not None:
                given[key] = str(value)
        done = subprocess.run([*python, CLI, *args], cwd=cwd or self.repo, env=given, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, universal_newlines=True, start_new_session=True)
        return Ran(done)

    def ok(self, *args, code=0, **options):
        ran = self.swarm(*args, **options)
        self.assertEqual(ran.code, code, str(ran))
        self.assertDone(ran)
        return ran

    def assertDone(self, ran):
        """One DONE line, the last one, with its five keys in their order."""
        self.assertIsNotNone(ran.done, str(ran))
        self.assertEqual(list(ran.done), DONE_KEYS)
        self.assertEqual(sum(line.startswith(DONE) for line in ran.out.replace("\r", "\n").split("\n")), 1, str(ran))
        self.assertEqual(ran.done["exit"], ran.code)

    def hook(self, line, cwd=None, **env):
        """What the hook answers to a command that is to run in a directory."""
        call = {"cwd": cwd or self.repo, "toolCall": {"name": "run_command", "args": {"CommandLine": line}}}
        done = subprocess.run(["python3", "-B", "-I", "-S", HOOK], input=json.dumps(call).encode(), stdout=subprocess.PIPE,
                              env=clean_env(COFLEET_STATE_DIR=self.state, **env))
        self.assertEqual(done.returncode, 0)
        return json.loads(done.stdout)

    def confirmed(self, *args, code=0, cwd=None, **options):
        """A call that the user has confirmed through the hook, in a conversation of Antigravity."""
        import shlex
        self.assertEqual(self.hook(shlex.join(["python3", "-B", "-I", CLI, *args]), cwd)["decision"], "force_ask")
        return self.ok(*args, code=code, cwd=cwd, **dict(CONVERSATION, **options))

    def receipts(self):
        from cofleet.receipts import Store
        ledger = Store(REPO_ID).load()
        self.assertEqual(ledger.corrupt, [])
        return ledger

    def trust(self, review=None, host=None, **claude):
        """Settings for this computer. Without any the defaults count, so that only a test for others needs them."""
        return self.settings(dict(CONFIG, review=review or {}, host=host or {}), **claude)

    def past_consent(self, action, backend="claude", destination="anthropic:signed-in"):
        """What the user said on a backend before v2, when they were asked."""
        from cofleet.receipts import Store
        return Store(REPO_ID).append("consent", None, {
            "action": action, "backend": backend, "destination": destination, "confirmation": {"method": "tty", "at_ns": 1}})

    def fake_claude(self, **scenario):
        """Put a claude into PATH that acts as the scenario says; each call replaces what was said before."""
        folder = os.path.join(self.tmp, "bin")
        if not os.path.isdir(folder):
            os.mkdir(folder)
            shutil.copy(os.path.join(HERE, "fake_claude.py"), os.path.join(folder, "claude"))
            os.chmod(os.path.join(folder, "claude"), 0o755)
            os.environ["PATH"] = folder + os.pathsep + os.environ["PATH"]
        self.put(os.path.join(folder, "scenario.json"), json.dumps(scenario))
        return folder

    def calls(self):
        """How claude was called to review: argv, names of its variables, what it read on stdin."""
        try:
            with open(os.path.join(self.tmp, "bin", "calls.jsonl"), encoding="utf-8") as handle:
                return [json.loads(line) for line in handle]
        except FileNotFoundError:
            return []


def tree_hash(*folders):
    """What is in some directories, so that a test sees whether a command has left something."""
    found = {}
    for folder in folders:
        for top, folders_, names in os.walk(folder):
            found.update({os.path.join(top, name): None for name in folders_})
            for name in names:
                path = os.path.join(top, name)
                with open(path, "rb") as handle:
                    found[path] = (os.stat(path).st_mode, handle.read())
    return found


# Receipts by hand, for what is decided by them alone.

def oid(number):
    return "%040x" % number


def subject(tree=1, *, head=None, base=100, tip=None, branch="feat/x", target="refs/remotes/origin/main", patch=None, files=("src/a.py",),
            commits=None, blobs=None):
    """A subject whose tree, commit and patch follow from one number."""
    head = head if head is not None else 1000 + tree
    blobs = blobs or {}
    return {
        "head_sha": oid(head), "head_tree": oid(tree), "branch": branch, "target_ref": target, "target_tip": oid(tip or base),
        "merge_base": oid(base), "diff_digest": "%064x" % tree, "patch_id": patch or oid(5000 + tree),
        "commits": commits if commits is not None else [{"sha": oid(head), "patch_id": oid(5000 + tree), "key": "%016x" % head}],
        "changed": [{"path": path, "status": "M", "old_oid": oid(1), "new_oid": oid(blobs.get(path, tree))} for path in files],
    }


def merged_tree(about):
    """The tree of the merge of a subject with its target: one for each tip, and that of the change itself where the target has not moved."""
    if about["target_tip"] == about["merge_base"]:
        return about["head_tree"]
    return oid(int(about["head_tree"], 16) << 64 | int(about["target_tip"], 16))


def finding(name="F1", severity="high", file="src/a.py", evidence="traced"):
    return {"id": name, "severity": severity, "evidence": evidence, "file": file, "line": 1, "title": "It breaks",
            "counterexample": "x = 0", "fix_guidance": "Hold x"}


def gap(surface="the build", material=True):
    return {"surface": surface, "material": material, "reason": "absent"}


def report(verdict="approved", findings=(), dispositions=None, not_checked=(), token="0" * 32, files=("src/a.py",), rationale="This is long enough to be one."):
    said = [{"uid": uid, "status": status, "rationale": rationale} for uid, status in (dispositions or {}).items()]
    return {"view_token": token, "verdict": verdict, "summary": "s", "reviewed_files": list(files), "findings": list(findings),
            "prior_dispositions": said, "checked_sound": [], "not_checked": list(not_checked)}


class History:
    """A ledger that grows by one receipt at a time. Its delta runs close findings by the rules of today when it `is_strict`, and else by
    those from before, as the receipts do that are there already when somebody updates the plugin."""

    def __init__(self, is_strict=False):
        self.receipts, self.states, self.count, self.is_strict = [], {}, 0, is_strict

    def add(self, kind, about, body):
        self.count += 1
        prefix = {"main_broken": "m", "consent": "c", "waiver": "w", "gate": "g", "started": "s", "review": "r", "architect": "a", "implement": "i"}[kind]
        receipt = {"kind": kind, "id": "%s-%016x" % (prefix, self.count), "created_ns": self.count, "subject": about, "body": body}
        self.receipts.append(receipt)
        return receipt

    def architect(self, about=None, outcome="ok", run_id=None, output_path=None, mode="upfront"):
        """The receipt of a design, under a given id when a link has to name it. That it is for a rework shows in what it was given to read."""
        made = self.add("architect", about, {"outcome": outcome, "output_path": output_path, "input_sha256": {"guide/%s.md" % mode: "0" * 64}})
        made["id"] = run_id or made["id"]
        return made

    def start(self, about, source="cli", mode="blind", authors=("human",), risk="routine", state="running", backend="claude", destination="anthropic:signed-in",
              is_dispute=False, prior_uids=()):
        from cofleet.receipts import CLOSING_RULES
        words = {"prompt/delta.md": "0" * 64, **({CLOSING_RULES: "0" * 64} if self.is_strict else {})}  # the first as since v1.1
        if is_dispute:
            words = {"prompt/dispute.md": "0" * 64, CLOSING_RULES: "0" * 64}
        run = self.add("started", about, {
            "source": source, "mode": mode, "backend": "host" if source == "host" else backend,
            "destination": "host" if source == "host" else destination, "authors": list(authors), "declared_risk": risk, "deadline_ns": 1,
            "input_sha256": words if mode == "delta" else {}, "prior_uids": list(prior_uids),
        })
        self.states[run["id"]] = state
        return run

    def review(self, about, outcome="approved", source="cli", mode="blind", authors=("human",), family=None, findings=(), dispositions=None,
               not_checked=(), not_checkable=(), unread=(), reviewed_from=None, model="claude-opus-5-6", risk="routine", said=None, reasons=(),
               run_id=None, read_evidence=None, is_dispute=False, rationale="This is long enough to be one."):
        from cofleet.review import _blocks
        if run_id is None:
            run = self.start(about, source, mode, authors, risk, "finished", backend="codex" if family == "openai" else "claude",
                             is_dispute=is_dispute, prior_uids=dispositions or ())
            rid = run["id"]
        else:
            rid = run_id
            self.states[rid] = "finished"
            run = {"id": rid}
        own = list(findings)
        body = {
            "run_id": rid, "source": source, "mode": mode, "reviewed_from": reviewed_from or about["merge_base"],
            "outcome": outcome, "family": family or ("claude" if source == "cli" else "gemini"), "observed_model": model,
            "read_evidence": read_evidence or ("tool_exact" if source == "cli" else "self_report"), "reasons": list(reasons),
            "coverage": {"changed": 1, "covered": 1, "unread": list(unread), "not_checkable": [{"path": p, "reason": "binary"} for p in not_checkable]},
            "report": report(said or (outcome if outcome in ("approved", "changes_requested", "redesign_required") else "approved"), own, dispositions, not_checked,
                             rationale=rationale),
            "finding_index": [{"uid": uid_of(run, f["id"]), "id": f["id"], "blocking": _blocks(f)} for f in own],
        }
        return self.add("review", about, body)

    def dispute(self, about, uids, family="claude", said="withdrawn", **more):
        """What a family says of findings when it is asked on code that nobody has changed. `gemini` is the host, and `openai` is Codex."""
        source = "host" if family == "gemini" else "cli"
        return self.review(about, **dict({
            "mode": "delta", "is_dispute": True, "family": family, "source": source, "outcome": "changes_requested" if said == "open" else "approved",
            "dispositions": dict.fromkeys(uids, said)}, **more))

    def implement(self, *changed, worktree_id="w1", run_id=None, outcome="ok"):
        """What Claude has written in a worktree. It is about no subject, because nothing was committed yet."""
        made = self.add("implement", None, {"backend": "claude", "outcome": outcome, "worktree_id": worktree_id, "changed_paths": list(changed)})
        made["id"] = run_id or made["id"]
        return made

    def consent(self, action, backend="claude", destination="anthropic:signed-in"):
        return self.add("consent", None, {"action": action, "backend": backend, "destination": destination})

    def gate(self, about, name="unit", outcome="passed", scope="head", argv=("npm", "test"), authority="base_config", config=oid(77)):
        tree = None if outcome == "conflict" else merged_tree(about) if scope == "merged" else about["head_tree"]
        return self.add("gate", about, {"gate_id": name, "outcome": outcome, "scope": scope, "argv": list(argv), "authority": authority, "config_oid": config,
                                        "tested_tree": tree})

    def waive(self, about, hold, uids=(), gates=(), config=oid(77), gaps=None):
        return self.add("waiver", about, {"hold": hold, "finding_uids": list(uids), "gate_ids": list(gates), "reason": REASON,
                                          "config_oid": config if gates else None, "gaps": gaps})


def uid_of(run, name):
    from cofleet.base import sha256
    return "f-" + sha256((run["id"] + "\0" + name).encode())[:12]


if __name__ == "__main__":
    unittest.main()
