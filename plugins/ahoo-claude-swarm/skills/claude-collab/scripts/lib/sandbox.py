#!/usr/bin/env python3
"""What claude may read and write in a run of claude-run.sh, which calls this file and nobody else does.

  sandbox.py check-thinking --effort E --cwd DIR [--claude-home DIR] [--repo-root DIR]
      Refuse settings files of claude that cap its thinking or turn it off.
  sandbox.py build-settings --out DIR --role ROLE --effort E --cwd DIR ...
      Write DIR/settings.json, readable for its owner only: the lists of the OS sandbox, and permissions.deny.

The last thing that a command does before it exits 0 is to print SANDBOX_THINKING_OK or SANDBOX_SETTINGS_OK, and nothing
else goes to stdout. claude-run.sh takes no exit code for an answer without that: a file that was cut short exits 0 too.

Values are passed as --name=VALUE, because one of them may begin with a dash. GRADLE_USER_HOME, KUBECONFIG,
AWS_SHARED_CREDENTIALS_FILE, AWS_CONFIG_FILE, DOCKER_CONFIG, GH_CONFIG_DIR and AHOO_SWARM_DENY_READ are read from the
environment.

Exit codes:
  0  - nothing caps the thinking, or the settings are written
  1  - the settings cannot be written
  64 - invalid usage, or a settings file that caps the thinking

Standard library only (Python 3.9+), and runs under `python3 -B -I -S`.
"""

import sys

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin

import argparse
import collections
import json
import os
import re
import unicodedata

EX_ERROR = 1
EX_USAGE = 64

BLIND_ROLES = frozenset(("review", "rereview", "audit"))

# Below $HOME.
CREDENTIAL_STORES = (
    ".gradle/gradle.properties",
    ".m2/settings.xml",
    ".m2/settings-security.xml",
    ".ssh",
    ".aws",
    ".gnupg",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".docker/config.json",
    ".kube",
    ".config/gh",
    ".config/gitea",
    ".git-credentials",
    ".config/git/credentials",
    ".azure",
    ".config/gcloud",
    ".vault-token",
)
DEFAULT_LEDGERS = ".gemini/config/state/ahoo-claude-swarm"

# What all sessions of claude share: the prompts, the files as they were before each edit, the plans and the task lists.
SESSION_STORES = ("history.jsonl", "file-history", "plans", "todos", "tasks")
# What review-tree.sh notes down about the author, in the git directory of the tree that it makes.
AUTHOR_NOTES = ("collab-gitdir", "collab-worktree", "collab-branch", "collab-base")

# The search for symbolic links.
MAX_DEPTH = 3
MAX_ENTRIES = 1000
PRIORITY_DIRS = frozenset(("runs", "slices", "breakers"))
DEFERRED_DIRS = frozenset(("cache", "http-cache", "logs", "__pycache__", "node_modules", "evidence", "sessions"))


class UsageError(Exception):
    """The arguments cannot be used: exit code 64."""


def say(message: str) -> None:
    sys.stderr.buffer.write(os.fsencode(message) + b"\n")
    sys.stderr.buffer.flush()


def text_of(path: str) -> str:
    """A path as JSON can hold it."""
    return os.fsencode(path).decode("utf-8", "replace")


def write_private(path: str, text: str) -> None:
    """Write a new file that only its owner may read.

    What was there is removed and not emptied: an old file would keep its mode, and a symbolic link would be written
    through.
    """
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with open(fd, "w", encoding="utf-8", errors="replace") as f:
        os.fchmod(fd, 0o600)
        f.write(text)


# --------------------------------------------------------------------------------------------------
# Thinking
# --------------------------------------------------------------------------------------------------


def is_truthy(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return isinstance(value, str) and value.lower() in ("1", "true", "yes", "on")


def thinking_fault(settings, effort: str) -> str:
    """What in a settings file caps the thinking of claude or turns it off, or ""."""
    if not isinstance(settings, dict):
        return ""
    variables = settings.get("env")
    if not isinstance(variables, dict):
        variables = {}
    if settings.get("alwaysThinkingEnabled") is False:
        return "alwaysThinkingEnabled=false, which disables thinking under --effort %s" % effort
    if variables.get("MAX_THINKING_TOKENS") not in (None, ""):
        return "env.MAX_THINKING_TOKENS, which overrides --effort %s" % effort
    if is_truthy(variables.get("CLAUDE_CODE_DISABLE_THINKING")):
        return "env.CLAUDE_CODE_DISABLE_THINKING, which disables thinking under --effort %s" % effort
    if is_truthy(variables.get("CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING")):
        return "env.CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING, which disables adaptive thinking under --effort %s" % effort
    return ""


def cmd_check_thinking(args) -> int:
    """claude sets the `env` of its settings files after it has started, so what claude-run.sh unsets would come back.

    The receipt would still say what --effort was. A file that is no JSON is not applied.
    """
    directories = [args.claude_home, args.cwd + "/.claude", args.repo_root + "/.claude" if args.repo_root else ""]
    for directory in directories:
        for name in ("settings.json", "settings.local.json"):
            path = directory + "/" + name
            if not directory or not os.path.isfile(path):
                continue
            try:
                with open(path, "rb") as f:
                    settings = json.loads(f.read().decode("utf-8-sig", "replace"))
            except (OSError, ValueError, RecursionError):
                continue
            fault = thinking_fault(settings, args.effort)
            if fault:
                say("ERROR: Claude settings file %s sets %s; remove it before running claude-run.sh" % (path, fault))
                return EX_USAGE
    print("SANDBOX_THINKING_OK", flush=True)
    return 0


# --------------------------------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------------------------------


def lexical_path(path: str) -> str:
    """An absolute path without empty, `.` and `..` segments."""
    segments = []
    for segment in path.split("/"):
        if segment == "..":
            del segments[-1:]
        elif segment not in ("", "."):
            segments.append(segment)
    return "/" + "/".join(segments)


def physical_path(path: str) -> str:
    """An absolute path with its symbolic links followed, as far as it exists."""
    return lexical_path(os.path.realpath(path))


def absolute(path: str, directory: str) -> str:
    return path if path.startswith("/") else directory + "/" + path


def is_dev(path: str) -> bool:
    """Device nodes (KUBECONFIG=/dev/null) are never denied: tools like git open /dev/null when they start."""
    return path == "/dev" or path.startswith("/dev/")


def covers(ancestor: str, path: str) -> bool:
    """Whether a directory is this path, or holds it."""
    ancestor = ancestor.rstrip("/") or "/"
    path = path.rstrip("/") or "/"
    return ancestor == "/" or path == ancestor or path.startswith(ancestor + "/")


class ReadDenials:
    """The paths that claude may not read, in the order in which they were added.

    `cwd` is the real path of the worktree and `cwd_logical` the one that it was given by; `scratch` and
    `scratch_logical` are the same of the directory that claude may write to.
    """

    def __init__(self, home: str, cwd: str, cwd_logical: str, scratch: str, scratch_logical: str) -> None:
        self.home, self.cwd, self.cwd_logical = home, cwd, cwd_logical
        self.scratch, self.scratch_logical = scratch, scratch_logical
        self.paths = []

    def add(self, path: str) -> None:
        """Deny an absolute path, and where it leads to, because the OS sandbox sees only that.

        The built-in tools of claude see only the name: on a Mac, /tmp/x and /var/x are names of what is in /private as
        well. Whatever leads to / is skipped, for it would deny the whole filesystem, and so is /dev.
        """
        logical, physical = lexical_path(path), physical_path(path)
        if logical == "/" or physical == "/":
            say("WARNING: skipping denyRead path resolving to /: %s" % path)
            return
        if is_dev(logical) or is_dev(physical):
            return
        self.paths.append(logical)
        if physical != logical:
            self.paths.append(physical)
        if physical.startswith(("/private/tmp/", "/private/var/")):
            alias = physical[len("/private") :]
            if alias != logical and physical_path(alias) == physical:
                self.paths.append(alias)

    def add_user_path(self, entry: str) -> None:
        """The same for a path as a user writes it: `~` is $HOME, and a relative path starts at the worktree.

        Without a home, `~` leads nowhere. `~name` is a file of that name.
        """
        if not entry:
            return
        if entry == "~" or entry.startswith("~/"):
            if not self.home:
                return
            entry = self.home + entry[1:]
        self.add(absolute(entry, self.cwd))

    def add_user_paths(self, entries: str) -> None:
        """The same for each path of a list that is separated by colons."""
        for entry in entries.split(":"):
            self.add_user_path(entry)

    def add_here(self, path: str) -> None:
        """Deny an absolute path that has another name as well when a symbolic link has led to the worktree above it."""
        self.add(path)
        if path.startswith(self.cwd + "/") and self.cwd_logical != self.cwd:
            self.add(self.cwd_logical + path[len(self.cwd) :])

    def add_beside(self, path: str) -> None:
        """Deny an absolute path, unless that would take away the worktree or the scratch directory by any name."""
        kept = (self.cwd, self.cwd_logical, self.scratch, self.scratch_logical)
        if any(covers(name, one) for name in (lexical_path(path), physical_path(path)) for one in kept):
            say("WARNING: skipping denyRead path covering worktree or scratch: %s" % path)
            return
        self.add(path)

    def add_link_targets(self) -> None:
        """Deny as well where the symbolic links in the directories lead that are denied so far."""
        for target in self._link_targets():
            self.add(target)

    def _link_targets(self) -> list:
        """A link in a denied directory may lead out of it, to a file that no rule covers yet.

        This looks at the entries of each directory (runs, slices and breakers first and bulk last, else by name, for
        deterministic coverage), the upper levels first, and follows no link to look further. The breadth-first search
        has two queues: subdirectories that usually hold bulk, such as caches, logs, evidence and sessions, wait with
        everything below them until all others were read. They are not left out, because credentials lie there as well
        (~/.aws/sso/cache). Both queues share one budget, and a warning says when it ran out with something still
        unread. Virtual environments of Python (gcloud keeps one next to its credentials) are left out: their links lead
        to the python3 of this machine, which claude has to be able to run. Targets below /dev, or that cover the
        worktree or the scratch directory, are skipped, so that no link can break these.
        """
        protected = set()
        for path in (self.cwd, self.scratch, self.scratch_logical):
            protected.update((os.path.normpath(path), os.path.realpath(path)))

        def outside_targets(link: str, names: set) -> list:
            """Where the link leads, at once and in the end, as far as that is not below one of `names`."""
            real = os.path.realpath(link)
            direct = os.path.normpath(os.path.join(os.path.dirname(link), os.readlink(link)))
            if real == "/" or direct == "/":
                say("WARNING: skipping denyRead path resolving to /: %s" % link)
                return []
            if is_dev(real) or is_dev(direct):
                return []
            if any(covers(target, path) for target in (real, direct) for path in protected):
                say("WARNING: skipping denyRead symlink target covering worktree or scratch: %s -> %s" % (link, real))
                return []
            return [
                target
                for target in dict.fromkeys((direct, real))
                if not any(target == name or target.startswith(name.rstrip("/") + "/") for name in names)
            ]

        def scan_order(entry) -> tuple:
            return 0 if entry.name in PRIORITY_DIRS else 1, entry.name

        roots = {}  # the real path of each directory, and the names under which it is denied
        for given in self.paths:
            root = os.path.realpath(given)
            if os.path.isdir(root):
                roots.setdefault(root, {root}).add(given)

        targets = []
        for root, names in roots.items():
            left = MAX_ENTRIES
            truncated = False
            primary = collections.deque([(root, 1)])
            deferred = collections.deque()
            while primary or deferred:
                in_deferred = not primary
                directory, depth = (deferred if in_deferred else primary).popleft()
                try:
                    if os.path.lexists(os.path.join(directory, "pyvenv.cfg")):
                        continue
                    with os.scandir(directory) as found:
                        entries = sorted(found, key=scan_order)
                except OSError:
                    continue
                if len(entries) > left:
                    truncated = True
                    entries = entries[:left]
                left -= len(entries)
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            targets.extend(outside_targets(entry.path, names))
                        elif depth < MAX_DEPTH and entry.is_dir(follow_symlinks=False):
                            later = in_deferred or entry.name in DEFERRED_DIRS
                            (deferred if later else primary).append((entry.path, depth + 1))
                    except OSError:
                        continue
                if left == 0 and truncated:  # not at 0 alone: what is still queued may all be empty
                    break
            if truncated:
                say("WARNING: denyRead symlink scan truncated at %d entries in %s" % (MAX_ENTRIES, root))
        return targets


# --------------------------------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------------------------------


def project_slugs(*directories: str) -> set:
    """How claude may name the directory with the sessions of a working directory.

    The name has a dash for every UTF-16 unit of the path that is no ASCII letter or digit.
    """
    slugs = set()
    for directory in directories:
        raw = text_of(directory)
        for text in (unicodedata.normalize("NFC", raw), raw):
            slugs.add(re.sub("[^A-Za-z0-9]", "-", re.sub("[\U00010000-\U0010ffff]", "--", text)))
    return slugs


def is_own_project(directory: str, slugs: set, resumed: str) -> bool:
    """Whether claude keeps the sessions of this working directory there.

    The resumed session lies there, or the name says so, of which a long one is cut after 200 characters and ends with a
    hash.
    """
    if not os.path.isdir(directory):
        return False
    if resumed and "/" not in resumed and os.path.isfile("%s/%s.jsonl" % (directory, resumed)):
        return True
    name = os.path.basename(directory)
    return any(name == slug if len(slug) <= 200 else name.startswith(slug[:200] + "-") for slug in slugs)


def entries_of(directory: str) -> list:
    """The paths of what lies in a directory, or that of the directory itself when nobody may list it."""
    try:
        return [directory + "/" + name for name in sorted(os.listdir(directory))]
    except OSError:
        return [directory]


def deny_sessions(denials: ReadDenials, args) -> None:
    """Deny what other sessions of claude have written down: whoever worked here may be the author, or another reviewer.

    claude keeps a directory for each working directory, named after its path. A review needs only its own session.
    """
    projects = args.claude_home + "/projects"
    if not os.path.isdir(projects):
        pass
    elif args.role == "audit":
        denials.add_beside(projects)  # it runs with --no-session-persistence, so nothing in there is its own
    else:
        slugs = project_slugs(denials.cwd, denials.cwd_logical)
        for project in entries_of(projects):
            if not is_own_project(project, slugs, args.session_id if args.resume else ""):
                denials.add_beside(project)
                continue
            for entry in entries_of(project):
                if os.path.basename(entry) not in (args.session_id, args.session_id + ".jsonl"):  # for `rereview -r`
                    denials.add_beside(entry)
    for store in SESSION_STORES:
        denials.add_beside(args.claude_home + "/" + store)


def deny_to_blind_role(denials: ReadDenials, args) -> None:
    """A review is worth something only when it is blind.

    In an isolated review tree that goes for the history and the worktree of the author, and everywhere for the global
    ledgers, for what other sessions of claude have written down, and for the receipt that an earlier run has left in the
    same output directory. No links are looked for in these, which may be large.
    """
    if args.isolated:
        denials.add(args.gitdir)
        for note in AUTHOR_NOTES:
            denials.add_here(args.wt_gitdir + "/" + note)
        worktree_note = args.wt_gitdir + "/collab-worktree"
        if os.path.isfile(worktree_note):
            with open(worktree_note, "rb") as f:
                author = os.fsdecode(f.read().translate(None, b"\r\n\0"))
            if author:
                denials.add(author)

    ledgers = []
    if args.state_dir:
        ledgers.append(absolute(args.state_dir, args.pwd))
    if args.home:
        # Also when this run writes to another one, or to none: what earlier runs have left there is still the same.
        ledgers.append(args.home + "/" + DEFAULT_LEDGERS)
    for ledger in dict.fromkeys(ledgers):
        denials.add_beside(ledger)

    if args.claude_home:
        deny_sessions(denials, args)

    # Its prompt comes by stdin, and claude itself reads the settings there, which no rule for its tools prevents.
    denials.add_beside(args.out)


def read_denials(args) -> list:
    """The paths that a run may not read, each of them once."""
    denials = ReadDenials(
        args.home, args.cwd, lexical_path(absolute(args.cwd_as_given, args.pwd)),
        args.scratch, lexical_path(absolute(args.scratch_as_given, args.pwd)),
    )
    is_blind = args.role in BLIND_ROLES

    # The first one is the real path. TMPDIR may name it by another one, like /var/folders/... on a Mac.
    denials.add(args.runner_state)
    denials.add(absolute(args.runner_state_as_given, args.pwd))

    if args.home:
        for store in CREDENTIAL_STORES:
            denials.add(args.home + "/" + store)
    else:
        say("WARNING: HOME is unset; default home credential stores are not denied")

    # The same stores where a variable of their tool has moved them.
    moved = os.environ.get
    if moved("GRADLE_USER_HOME"):
        denials.add_user_path(moved("GRADLE_USER_HOME") + "/gradle.properties")
    denials.add_user_paths(moved("KUBECONFIG", ""))
    denials.add_user_path(moved("AWS_SHARED_CREDENTIALS_FILE", ""))
    denials.add_user_path(moved("AWS_CONFIG_FILE", ""))
    if moved("DOCKER_CONFIG"):
        denials.add_user_path(moved("DOCKER_CONFIG") + "/config.json")
    denials.add_user_path(moved("GH_CONFIG_DIR", ""))

    denials.add_user_paths(os.environ.get("AHOO_SWARM_DENY_READ", ""))

    # What other reviewers found, and what the author asked for and answered. This comes before the search, which then
    # finds the runs, slices and breakers that are links as well.
    if is_blind and args.gitdir:
        denials.add_here(args.gitdir + "/collab")
    denials.add_link_targets()
    if is_blind:
        deny_to_blind_role(denials, args)
    return list(dict.fromkeys(text_of(path) for path in denials.paths))


def write_denials(args) -> list:
    """The paths that a run may not write to. The sandbox is the real read-only boundary, not --permission-mode plan."""
    denied = [args.runner_state]
    if args.gitdir:
        denied.append(args.gitdir)
    if args.isolated:
        denied.append(args.wt_gitdir)  # not below the other one, as that of a linked worktree is
    denied.extend(args.add_dir)
    if args.read_only:
        denied.append(args.cwd)
    return [text_of(path) for path in denied]


def cmd_build_settings(args) -> int:
    """denyRead holds for Bash and its child processes, permissions.deny for the built-in tools of claude.

    There, /path is relative to the project and //path is absolute. Read is the only one of them that reads: --tools gives
    claude no Grep and no Glob. The effort is pinned here as well as in the environment of claude.
    """
    if args.isolated and not (args.gitdir and args.wt_gitdir):
        raise UsageError("--isolated=1 needs --gitdir and --wt-gitdir")
    deny_read = read_denials(args)
    settings = {
        "env": {"CLAUDE_CODE_EFFORT_LEVEL": args.effort},
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {
                "allowWrite": [text_of(args.scratch)],
                "denyWrite": write_denials(args),
                "denyRead": deny_read,
            },
        },
        "permissions": {"deny": [rule for path in deny_read for rule in ("Read(/%s)" % path, "Read(/%s/**)" % path)]},
    }
    write_private(args.out + "/settings.json", json.dumps(settings, indent=2, ensure_ascii=False) + "\n")
    print("SANDBOX_SETTINGS_OK", flush=True)
    return 0


# --------------------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------------------


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        raise UsageError(message)


def _flag(text: str) -> bool:
    if text not in ("0", "1"):
        raise ValueError(text)
    return text == "1"


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="sandbox.py", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", metavar="check-thinking|build-settings", required=True)

    check = commands.add_parser("check-thinking", allow_abbrev=False)
    check.set_defaults(handler=cmd_check_thinking)
    build = commands.add_parser("build-settings", allow_abbrev=False)
    build.set_defaults(handler=cmd_build_settings)
    for command in (check, build):
        command.add_argument("--effort", required=True)
        command.add_argument("--cwd", required=True, help="real path of the worktree")
        command.add_argument("--claude-home", default="", help="where claude keeps its settings and sessions")
    check.add_argument("--repo-root", default="", help="root of the repository, when that is not --cwd")

    build.add_argument("--out", required=True, help="output directory of the run")
    build.add_argument("--role", required=True)
    build.add_argument("--read-only", type=_flag, required=True, metavar="0|1", help="whether the worktree is write-denied")
    build.add_argument("--pwd", required=True, help="where the relative paths of the caller begin")
    build.add_argument("--cwd-as-given", required=True)
    build.add_argument("--home", default="", help="home directory, or nothing without one")
    build.add_argument("--state-dir", default="", help="global ledgers of this run, or nothing without any")
    build.add_argument("--gitdir", default="", help="common git directory, or nothing outside of a repository")
    build.add_argument("--wt-gitdir", default="", help="git directory of the worktree")
    build.add_argument("--isolated", type=_flag, default=False, metavar="0|1", help="whether review-tree.sh made the tree")
    build.add_argument("--session-id", required=True)
    build.add_argument("--resume", type=_flag, default=False, metavar="0|1", help="whether the session is resumed")
    build.add_argument("--add-dir", action="append", default=[], metavar="DIR", help="another directory, which is write-denied")
    for name in ("scratch", "runner-state"):
        build.add_argument("--" + name, required=True)
        build.add_argument("--%s-as-given" % name, required=True)
    return parser


def main(argv: list) -> int:
    try:
        args = _parser().parse_args(argv)
        return args.handler(args)
    except UsageError as exc:
        say("ERROR: sandbox.py: %s" % exc)
        return EX_USAGE
    except (OSError, ValueError) as exc:
        say("ERROR: cannot write the sandbox settings of this run: %s" % exc)
        return EX_ERROR


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
