from __future__ import annotations
# Contract scope enforcement, worktree state snapshotting, pre-disclosure secret scanning, and atomic data-only
# requested_operations (delete, rename, chmod — strictly no shell/derive execution) for `implement` and `architect`.

import contextlib
import os
import re
import stat
import unicodedata
from dataclasses import dataclass

from cofleet import base, gitio, leak, proc, receipts, schema
from cofleet.base import SwarmError, canonical, parse_json, private_dir, say, sha256

MAX_INPUT = 1024 * 1024
SHOWN_HITS = 50
RED_SECONDS, RED_LINES = 1800, 20  # how long the red_test of a contract may take, and how much of the end of its output is shown
ALLOWED_OPS = frozenset(("delete", "rename", "chmod"))
ALLOWED_MODES = frozenset(("0644", "0755"))
OP_KEYS = {"delete": frozenset(("op", "path")), "rename": frozenset(("op", "src", "dst")), "chmod": frozenset(("op", "path", "mode"))}
OPS_BLOCK = re.compile(r"```cofleet-ops[ \t]*\n(.*?)\n```", re.DOTALL)


@dataclass(frozen=True)
class Contract:
    allowed_paths: tuple
    forbidden_paths: tuple
    requested_operations: tuple
    digest: str
    red_test: tuple = ()  # a command that has to fail before the change, and is run once more after it

    def allows(self, rel_path: str) -> bool:
        if not is_safe_relpath(rel_path):
            return False
        norm = _norm_key(rel_path)
        allowed = any(_rule_matches(rel_path, rule) for rule in self.allowed_paths)
        forbidden = any(_rule_matches(norm, _norm_key(rule)) for rule in self.forbidden_paths)
        return allowed and not forbidden


def _norm_key(path: str) -> str:
    return unicodedata.normalize("NFD", path).casefold()


def _rule_matches(rel_path: str, rule: str) -> bool:
    return rel_path.startswith(rule) if rule.endswith("/") else rel_path == rule


def _passed(tokens: list, at: int) -> set:
    """Where one can be in a glob on coming to a token: there, or behind it when it may stand for nothing."""
    found = {at}
    while at < len(tokens) and tokens[at] in ("**/", "**", "*"):
        at += 1
        found.add(at)
    return found


def _step(tokens: list, places: set, char: str) -> set:
    """Where one can be in a glob after one more character, by the rules of risk.glob_regex."""
    found: set = set()
    for at in places - {len(tokens)}:
        token = tokens[at]
        if token == "**/":
            found |= {at} | (_passed(tokens, at + 1) if char == "/" else set())
        elif token == "**" or (token == "*" and char != "/"):
            found |= _passed(tokens, at)
        elif token == char or (token == "?" and char != "/"):
            found |= _passed(tokens, at + 1)
    return found


def rule_meets_glob(rule: str, pattern: str, contract: Contract) -> bool:
    """Whether a rule of a contract lets in any path that a glob matches, also one that is not there yet. Below a directory the paths
    are followed character by character for as long as something forbidden lies ahead: past all of that nothing holds one back."""
    low, glob, *walls = (unicodedata.normalize("NFC", _norm_key(one)) for one in (rule, pattern, *contract.forbidden_paths))
    tokens, closed = re.findall(r"\*\*/|\*\*|.", glob, re.DOTALL), tuple(wall for wall in walls if wall.endswith("/"))
    places = _passed(tokens, 0)
    for char in low:
        places = _step(tokens, places, char)
    todo = [(low, places)]
    while todo:
        path, places = todo.pop()
        if not places or path.startswith(closed):
            continue
        if len(tokens) in places and not path.endswith("/") and path not in walls:
            return True
        if low.endswith("/"):
            if not any(wall.startswith(path) for wall in walls):
                return True
            # NUL is in no path and in no rule, so it stands for every character that is not named here.
            todo += [(path + char, _step(tokens, places, char)) for char in {"\0", *glob} - set("*?") if (path + char)[-2:] != "//"]
    return False


def is_safe_relpath(path: str, allow_dir_prefix: bool = False) -> bool:
    """Whether `path` is a clean repo-relative path without traversal, backslashes, NULs, or .git."""
    if not isinstance(path, str) or not path or "\0" in path or "\\" in path or path.startswith("/"):
        return False
    clean = path[:-1] if allow_dir_prefix and path.endswith("/") else path
    if not clean or clean.endswith("/") or "//" in clean:
        return False
    for part in clean.split("/"):
        if part in ("", ".", "..") or part.casefold() == ".git":
            return False
    return True


def read_text_input(path: str) -> bytes:
    """Read a UTF-8 text file of at most 1 MB without NUL bytes."""
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_INPUT + 1)
    except OSError as error:
        raise SwarmError("usage", "cannot read %s (%s)" % (path, error.strerror))
    if len(data) > MAX_INPUT or b"\0" in data:
        raise SwarmError("usage", "%s has to be a text file of at most 1 MB" % path)
    return data


def _check_raw_ops(ops) -> None:
    if not isinstance(ops, list):
        raise SwarmError("unsupported_operation", "requested_operations must be a JSON list")
    for idx, item in enumerate(ops):
        if not isinstance(item, dict) or item.get("op") not in ALLOWED_OPS:
            op_name = item.get("op") if isinstance(item, dict) else type(item).__name__
            raise SwarmError("unsupported_operation", "requested_operations[%d]: unsupported op %r (only delete, rename, chmod allowed)" % (idx, op_name))
        if set(item) != OP_KEYS[item["op"]]:
            raise SwarmError("unsupported_operation", "requested_operations[%d]: unexpected keys for %s" % (idx, item["op"]))
        if item["op"] == "chmod" and item.get("mode") not in ALLOWED_MODES:
            raise SwarmError("unsupported_operation", "requested_operations[%d]: chmod mode must be 0644 or 0755" % idx)


def load_contract(path: str) -> tuple:
    """Return (Contract, raw_bytes) after strict schema, path-rule, and op validation."""
    raw = read_text_input(path)
    try:
        data = parse_json(raw)
    except ValueError as error:
        raise SwarmError("usage", "contract %s is not valid JSON: %s" % (path, error))
    if isinstance(data, dict) and "requested_operations" in data:
        _check_raw_ops(data["requested_operations"])
    wrong = schema.check(data, "contract.schema.json")
    if wrong:
        raise SwarmError("usage", "contract %s invalid: %s" % (path, "; ".join(wrong[:5])))
    for label in ("allowed_paths", "forbidden_paths"):
        for rule in data.get(label, ()):
            if "*" in rule or "?" in rule:
                raise SwarmError("usage", "contract %s rule %r cannot use '*' or '?'; use a `dir/` prefix" % (label, rule))
            if not is_safe_relpath(rule, allow_dir_prefix=True):
                raise SwarmError("usage", "contract %s has invalid path rule %r" % (label, rule))
    contract = Contract(
        allowed_paths=tuple(data["allowed_paths"]),
        forbidden_paths=tuple(data.get("forbidden_paths", ())),
        requested_operations=tuple(data.get("requested_operations", ())),
        digest=sha256(canonical(data)),
        red_test=tuple(data.get("red_test", ())),
    )
    return contract, raw


def resolve_program(argv: list, root: str) -> list:
    """The command with the program that it means: a path goes from the root of the repository, a name by PATH."""
    if os.sep in argv[0]:
        return [os.path.normpath(os.path.join(root, argv[0])), *argv[1:]]
    found = proc.find_binary(argv[0])
    if not found:
        raise SwarmError("backend_missing", "there is no %s in an absolute entry of PATH" % argv[0])
    return [found, *argv[1:]]


def run_red_test(argv: tuple, root: str) -> tuple:
    """(outcome, exit code or None) of the red_test of a contract in a worktree: "passed", "failed", "timeout", "interrupted" or "spawn_failed".
    It is run as it stands there, without a shell. The end of what it says is shown with a sign before each line, so that it says nothing in
    our name."""
    said = proc.Tail()
    env = {key: value for key, value in proc.scrub(os.environ).items() if not key.startswith("GIT_")}  # those of a hook name another repository
    try:
        done = proc.stream(resolve_program(list(argv), root), root, env, said, RED_SECONDS, merged=True)
    except SwarmError as error:
        say("cofleet: red_test: %s" % error)
        return "spawn_failed", None
    for line in said.kept.decode("utf-8", "replace").splitlines()[-RED_LINES:]:
        say("| " + line)
    if done.cleanup == "unconfirmed":
        return "cleanup_unconfirmed", done.exit
    return (done.ended if done.ended != "exit" else "passed" if done.exit == 0 else "failed"), done.exit


def extract_model_operations(text: str) -> list:
    """Extract optional structured data-only requested_operations blocks from model prose."""
    ops: list = []
    for match in OPS_BLOCK.finditer(text or ""):
        try:
            parsed = parse_json(match.group(1))
        except ValueError as error:
            raise SwarmError("unsupported_operation", "cofleet-ops block is not valid JSON: %s" % error)
        if isinstance(parsed, dict) and set(parsed) == {"requested_operations"}:
            parsed = parsed["requested_operations"]
        _check_raw_ops(parsed)
        ops.extend(parsed)
    return ops


def _no_symlink_escape(root: str, rel_path: str) -> bool:
    """Ensure no existing parent directory component along rel_path is a symlink or non-directory."""
    cur = root
    for part in rel_path.split("/")[:-1]:
        cur = os.path.join(cur, part)
        if os.path.islink(cur) or (os.path.lexists(cur) and not os.path.isdir(cur)):
            return False
    return True


def _sim_kind(root: str, rel_path: str, sim: dict) -> str:
    if rel_path in sim:
        return sim[rel_path]
    full = os.path.join(root, rel_path)
    if not os.path.lexists(full):
        return "absent"
    info = os.lstat(full)
    if stat.S_ISLNK(info.st_mode):
        return "link"
    return "dir" if stat.S_ISDIR(info.st_mode) else ("file" if stat.S_ISREG(info.st_mode) else "other")


def _parents_valid_sim(root: str, rel_path: str, sim: dict) -> bool:
    """Every parent prefix along rel_path must be absent or a directory in both disk and simulated state."""
    parts = rel_path.split("/")
    return all(_sim_kind(root, "/".join(parts[:idx]), sim) in ("absent", "dir") for idx in range(1, len(parts)))


def _mark_parent_dirs(root: str, rel_path: str, sim: dict) -> None:
    parts = rel_path.split("/")
    for idx in range(1, len(parts)):
        prefix = "/".join(parts[:idx])
        if _sim_kind(root, prefix, sim) == "absent":
            sim[prefix] = "dir"


def _validate_one_op(idx: int, op: dict, contract: Contract, root: str, sim: dict, violations: set, for_chmod: tuple) -> None:
    kind = op["op"]
    paths = (op["src"], op["dst"]) if kind == "rename" else (op["path"],)
    for rel in paths:
        if not is_safe_relpath(rel) or not _no_symlink_escape(root, rel) or not _parents_valid_sim(root, rel, sim):
            raise SwarmError("unsupported_operation", "requested_operations[%d]: unsafe path %r" % (idx, rel))
        if not contract.allows(rel):
            violations.add(rel)
    if violations:
        return
    if kind == "delete":
        if _sim_kind(root, op["path"], sim) not in ("file", "link"):
            raise SwarmError("usage", "requested_operations[%d]: delete target missing or directory: %s" % (idx, op["path"]))
        sim[op["path"]] = "absent"
    elif kind == "rename":
        src_kind, dst_kind = _sim_kind(root, op["src"], sim), _sim_kind(root, op["dst"], sim)
        if src_kind not in ("file", "link") or dst_kind == "dir":
            raise SwarmError("usage", "requested_operations[%d]: invalid rename %s -> %s" % (idx, op["src"], op["dst"]))
        _mark_parent_dirs(root, op["dst"], sim)
        sim[op["src"]], sim[op["dst"]] = "absent", src_kind
    elif kind == "chmod":
        if _sim_kind(root, op["path"], sim) not in for_chmod:
            raise SwarmError("usage", "requested_operations[%d]: chmod requires an existing regular file: %s" % (idx, op["path"]))
        _mark_parent_dirs(root, op["path"], sim)
        sim[op["path"]] = "file"


def validate_operations(ops: list, contract: Contract, repo_root: str, is_before: bool = False) -> tuple:
    """Atomically validate every operation before mutating a single file. Returns (ops, sorted_violating_paths). With `is_before` Claude has not
    begun yet: what is to be deleted or renamed has to be there already, and only the target of a chmod may still come."""
    _check_raw_ops(ops)
    sim: dict = {}
    violations: set = set()
    for idx, op in enumerate(ops):
        may_come = is_before and op.get("path") not in sim  # what an operation before this one deletes does not come back
        _validate_one_op(idx, op, contract, repo_root, sim, violations, ("file", "absent") if may_come else ("file",))
    return list(ops), sorted(violations)


def _check_runtime_target(root: str, rel: str, allowed_kinds: tuple) -> str:
    if not _no_symlink_escape(root, rel):
        raise SwarmError("unsupported_operation", "unsafe symlink parent during operation on %s" % rel)
    kind = _sim_kind(root, rel, {})
    if kind not in allowed_kinds:
        raise SwarmError("unsupported_operation", "unexpected target kind %s for %s" % (kind, rel))
    return os.path.join(root, rel)


def apply_operations(ops: list, repo_root: str) -> list:
    """Execute pre-validated data-only operations with runtime symlink/lstat guards and return receipt records."""
    applied = []
    for op in ops:
        kind = op["op"]
        if kind == "delete":
            os.unlink(_check_runtime_target(repo_root, op["path"], ("file", "link")))
            applied.append({"op": "delete", "paths": [op["path"]]})
        elif kind == "rename":
            src = _check_runtime_target(repo_root, op["src"], ("file", "link"))
            dst = _check_runtime_target(repo_root, op["dst"], ("absent", "file", "link"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            os.replace(src, dst)
            applied.append({"op": "rename", "paths": [op["src"], op["dst"]]})
        elif kind == "chmod":
            target = _check_runtime_target(repo_root, op["path"], ("file",))
            os.chmod(target, int(op["mode"], 8))
            applied.append({"op": "chmod", "paths": [op["path"]]})
    return applied


def _repo_digest(root: str) -> str:
    """What a repository within the worktree is at: its commit, and what lies there beside that. Of all this git shows one dirty path."""
    head = gitio.line(root, "rev-parse", "--verify", "-q", "HEAD")  # "" before the first commit
    return sha256(canonical([head, {rel: _fingerprint(root, rel) for rel in _porcelain_paths(root)}]))


def _fingerprint(root: str, rel_path: str) -> tuple:
    full = os.path.join(root, rel_path)
    if not os.path.lexists(full):
        return ("absent", "", "")
    info = os.lstat(full)
    if stat.S_ISLNK(info.st_mode):
        return ("link", "", os.readlink(full))
    mode = oct(stat.S_IMODE(info.st_mode))
    if stat.S_ISDIR(info.st_mode) and os.path.lexists(os.path.join(full, ".git")):
        return ("other", mode, _repo_digest(full))
    if not stat.S_ISREG(info.st_mode):
        return ("other", mode, "")
    with open(full, "rb") as handle:
        return ("file", mode, sha256(handle.read()))


def _porcelain_paths(repo_root: str) -> list:
    """Every modified, staged, deleted, or untracked path in git status."""
    raw = gitio.git(repo_root, "status", "--porcelain=v1", "-z", "-uall")
    parts, paths, index = raw.split(b"\0"), [], 0
    while index < len(parts) and parts[index]:
        entry = parts[index]
        status, rel = entry[:2].decode("ascii", "replace"), gitio.text(entry[3:])
        paths.append(rel)
        if status[0] in ("R", "C") or status[1] in ("R", "C"):
            index += 1
            if index < len(parts) and parts[index]:
                paths.append(gitio.text(parts[index]))
        index += 1
    return sorted(set(paths))


def capture_worktree_state(repo: gitio.Repo) -> dict:
    """Snapshot every currently dirty/untracked file's fingerprint so post-run deltas are exact."""
    return {rel: _fingerprint(repo.root, rel) for rel in _porcelain_paths(repo.root)}


def diff_worktree_state(repo: gitio.Repo, before: dict) -> list:
    """Sorted list of every repo-relative path modified, created, untracked, deleted, or chmodded since `before`."""
    after = capture_worktree_state(repo)
    return sorted(path for path in set(before) | set(after) if before.get(path) != after.get(path))


def scan_inputs(named_inputs: dict) -> None:
    """Refuse what is sent as the task when it holds a secret. What lies in the worktree is for Claude Code to read or not, as in any
    session of the user, and `ship` scans what comes of it."""
    hits = leak.scan(named_inputs.items())
    if hits:
        secrets_found = {hit.value for hit in hits if hit.rule != "sensitive_filename"}
        for hit in hits[:SHOWN_HITS]:
            say("cofleet: secret: " + hit.shown(secrets_found))
        raise SwarmError("pre_disclosure_secret", "%d secrets detected before sending to model; nothing was sent" % len(hits))


# External sidecar records stored outside receipts/ so v1.0 receipt schemas stay 100% compatible.
def _read_record(path: str, check) -> dict:
    """The one reader of such a record: an OSError says that it could not be read, a ValueError that nobody can go by what is in it."""
    with open(path, "rb") as handle:
        obj = parse_json(handle.read())
    if not isinstance(obj, dict):
        raise ValueError("it holds no JSON object")
    check(os.path.basename(path), obj)
    return obj


def _load_json_dir(folder: str, corrupt: list | None = None, check=lambda name, obj: None) -> list:
    """The records in a folder. One that is there and of no use goes to `corrupt`, but not one that was deleted since the listing. So does
    a folder that nobody can list. Without `corrupt` that is raised: whoever took it for empty could write over what is in it."""
    found, names = [], []
    try:
        names = receipts._listed(folder)
    except SwarmError as error:
        if corrupt is None:
            raise
        corrupt.append("%s: %s" % (folder, error))
    for name in sorted(n for n in names if n.endswith(".json") and not n.startswith(".")):
        path = os.path.join(folder, name)
        try:
            found.append(_read_record(path, check))
        except (OSError, ValueError) as error:
            if corrupt is not None and (os.path.lexists(path) or not isinstance(error, FileNotFoundError)):
                corrupt.append("%s: %s" % (path, error))
    return found


def _write_sidecar(store: receipts.Store, subdir: str, name: str, data: dict) -> str:
    store._make()
    folder = private_dir(os.path.join(store.folder, subdir))
    try:
        return base.durable_write(folder, name, canonical(data) + b"\n", replace=True)
    except OSError as error:
        raise SwarmError("state_unwritable", "cannot write %s (%s)" % (os.path.join(folder, name), error.strerror or error))


def save_design_link(store: receipts.Store, run_id: str, record: dict) -> str:
    return _write_sidecar(store, "design-links", run_id + ".json", record)


def load_design_links(store: receipts.Store) -> list:
    return _load_json_dir(os.path.join(store.folder, "design-links"))


def save_impl_link(store: receipts.Store, run_id: str, branch: str | None, worktree_id: str, created_ns: int, **more) -> str:
    """For which branch an `implement` run writes, which its receipt has no place for. `more` is its target_ref and head_sha, when they are known."""
    return _write_sidecar(store, "impl-links", run_id + ".json", dict(
        more, schema_version=1, run_id=run_id, branch=branch, worktree_id=worktree_id, created_ns=created_ns))


def save_arch_link(store: receipts.Store, run_id: str, branch: str | None, worktree_id: str, created_ns: int, *,
                   target_ref: str | None = None, head_sha: str = "") -> str:
    """Where an `architect` run is, also one that will come to nothing. Never in impl-links/, for whoever is in there counts as an author."""
    return _write_sidecar(store, "arch-links", run_id + ".json", {
        "schema_version": 1, "run_id": run_id, "branch": branch, "worktree_id": worktree_id, "created_ns": created_ns,
        "target_ref": target_ref, "head_sha": head_sha})


def _refuse_unfit(fit: dict) -> None:
    """`fit` says of each field of a record whether anybody can go by it."""
    if not all(fit.values()):
        raise ValueError("it holds no usable " + ", ".join(key for key, fits in fit.items() if not fits))


def _is_name(text) -> bool:
    """Null, or a text that git could have given: its bytes come back by `surrogateescape`, which no other half of a pair does."""
    try:
        return text is None or (isinstance(text, str) and text.encode("utf-8", "surrogateescape") is not None)
    except UnicodeEncodeError:
        return False


def _check_place(name: str, link: dict) -> None:
    _refuse_unfit({
        "run_id": link.get("run_id") == name[:-len(".json")], "branch": _is_name(link.get("branch", 0)),  # null, but there
        "worktree_id": isinstance(link.get("worktree_id"), str) and _is_name(link["worktree_id"]), "created_ns": type(link.get("created_ns")) is int,
        "target_ref": _is_name(link.get("target_ref")), "head_sha": _is_name(link.get("head_sha"))})  # an older record has neither


def _check_design(name: str, link: dict) -> None:
    """What every reader of a design link needs. The places in it are judged one by one."""
    _refuse_unfit({"run_id": link.get("run_id") == name[:-len(".json")], "target_ref": _is_name(link.get("target_ref")),
                   "head_sha": _is_name(link.get("head_sha")), "implement_links": isinstance(link.get("implement_links"), (list, type(None)))})


def load_impl_links(store: receipts.Store, corrupt: list | None = None) -> list:
    """For which branch each `implement` run wrote. `corrupt` gets "path: error" for each record, or folder, that nobody can go by."""
    return _load_json_dir(os.path.join(store.folder, "impl-links"), corrupt, _check_place)


def _places_in(design: dict) -> list:
    """Each place that a design link tells of: its own, and one for every entry of an `implement` run, also for one that is of no use."""
    links = (link if isinstance(link, dict) else {} for link in design.get("implement_links") or ())
    return [design, *(dict(link, run_id=link.get("implement_run_id")) for link in links)]


def load_places(store: receipts.Store, corrupt: list) -> dict:
    """{run id: the record of where it was}, for whoever tells what was spent where. Of an `architect` run from before arch-links/ there is only
    its design link, and that only when it succeeded. An `implement` run from before impl-links/ is only named in the link of its design, which
    was asked after the run. `corrupt` gets "path: error" for each record, or folder, that nobody can go by."""
    places, folder = {}, os.path.join(store.folder, "design-links")
    for design in _load_json_dir(folder, corrupt, _check_design):
        told = _places_in(design)
        sound = [one for one in told if all(_is_name(text) for text in (one["run_id"] or 0, one.get("branch", 0), one.get("worktree_id")))]
        places.update((one["run_id"], one) for one in sound)
        if len(sound) < len(told):
            corrupt.append("%s: it names a place that nobody can go by" % os.path.join(folder, design["run_id"] + ".json"))
    for name in ("arch-links", "impl-links"):  # a later one replaces an earlier one, also when it says that the run was on no branch
        places.update((link["run_id"], link) for link in _load_json_dir(os.path.join(store.folder, name), corrupt, _check_place))
    return places


def is_reconstructed_design(link: dict, arch_rec: dict | None) -> bool:
    """Whether an `implement` run made up this design link after the real one was lost. An older CLI put its own branch and target in there, which
    say nothing of the architect. Such a link names no mode, although the receipt may show the guide of one among its inputs. Without a guide
    it is known by the moment that it took over from the receipt: the architect writes the real one only after that."""
    if not arch_rec or link.get("mode", "") is not None:  # only design links have a mode at all, so a record of another folder is never one
        return False
    has_guide = any(name.startswith("guide/") for name in arch_rec["body"].get("input_sha256") or ())
    return has_guide or (bool(link.get("implement_links")) and link.get("created_ns") == arch_rec["created_ns"])


def load_designs(store: receipts.Store, root: str, known: list, now: dict) -> tuple:
    """(design links, when the last receipt was written about work of this branch that the target has by now): a design from before
    that moment was for that work. Of `now` only branch and target_tip count, so a change that is not made yet is told the same."""
    links = load_design_links(store)
    own = [r for r in known if r["subject"] and r["subject"]["branch"] == now["branch"]] if links and now["branch"] else []
    landed = gitio.delivered(root, now, own)
    return links, max((r["created_ns"] for r in own if r["id"] in landed), default=0)


def read_link(store: receipts.Store, subdir: str, run_id: str) -> dict | None:
    """The record of one run, or None when there is none. One that is there and that nobody can go by is raised, and so is a folder that nobody
    can list: whoever took it for none would go by a guess, or write over the runs that are in it."""
    path = os.path.join(store.folder, subdir, run_id + ".json")
    receipts._listed(os.path.dirname(path))
    try:
        return _read_record(path, _check_design if subdir == "design-links" else _check_place)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise SwarmError("state_unwritable", "cannot read %s (%s)" % (path, getattr(error, "strerror", None) or error))


def link_design_implement(store: receipts.Store, design_id: str, entry: dict, fallback: dict | None = None, *,
                          arch_rec: dict | None = None, target_known: bool = True) -> str:
    """Add a run to the record of its design. Lanes in other worktrees share that, so it is read and written below one lock. Without `target_known`
    the target in `entry` is a guess, and that of the record takes its place there, unless `arch_rec` shows that another run made the record up."""
    with store.locked():
        existing = read_link(store, "design-links", design_id)
        if existing and not target_known and existing.get("target_ref") and not is_reconstructed_design(existing, arch_rec):
            entry["target_ref"] = existing["target_ref"]
        rec = existing or dict(fallback or {
            "schema_version": 1, "run_id": design_id, "branch": None, "target_ref": None, "head_sha": "", "mode": None,
            "output_path": None, "created_ns": base.now_ns()})
        rec["implement_links"] = [*(rec.get("implement_links") or ()), entry]
        return save_design_link(store, design_id, rec)


def work_run_path(store: receipts.Store, run_id: str) -> str:
    return os.path.join(store.folder, "work-runs", run_id + ".json")


def save_work_run(store: receipts.Store, run_id: str, record: dict) -> str:
    return _write_sidecar(store, "work-runs", run_id + ".json", record)


def delete_work_run(store: receipts.Store, run_id: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(work_run_path(store, run_id))


def contract_of_run(record: dict, now: Contract) -> Contract | None:
    """The contract that a run was started under, by its own record. An older record holds no more than the digest: then it is the
    contract of `now` when that has the same, and else one that nobody knows any more."""
    if "contract" not in record:
        return now if record.get("contract_sha256") == now.digest else None
    given = record["contract"] if isinstance(record["contract"], dict) else {}
    allowed, forbidden = given.get("allowed_paths"), given.get("forbidden_paths")
    if not all(isinstance(rules, list) and all(isinstance(rule, str) for rule in rules) for rules in (allowed, forbidden)):
        return None
    return Contract(tuple(allowed), tuple(forbidden), (), str(record.get("contract_sha256")))


def crashed_scope(record: dict, touched: list, now: Contract) -> list:
    """[(code, text)] when a run that crashed went beyond its own contract, or else beyond the one of the run that takes over from
    it: a wider one must not make good afterwards what that run was not allowed."""
    own = contract_of_run(record, now)
    if own is None:
        return [("scope_violation", "it ran under another contract, and its record does not say what that allowed")]
    for whose, rules in (("its own contract", own), ("the contract of this run", now)):
        violating = [path for path in touched if not rules.allows(path)]
        if violating:
            return [("scope_violation", "out-of-scope paths: %s (by %s)" % (", ".join(violating[:10]), whose))]
    return []


def _check_work_run(name: str, run: dict) -> None:
    _refuse_unfit({
        "run_id": run.get("run_id") == name[:-len(".json")], "worktree_id": isinstance(run.get("worktree_id"), str),
        "session_id": isinstance(run.get("session_id"), (str, type(None))), "started_ns": type(run.get("started_ns", 0)) is int,
        "pgid": type(run.get("pgid", 1)) is int and 1 <= run.get("pgid", 1) <= 2**31 - 1,  # not there before the child is, but never empty
        "restricted": type(run.get("restricted", False)) is bool,  # an older record does not have it: nothing confined that run
        "pre_state": isinstance(run.get("pre_state"), dict) and all(isinstance(mark, list) for mark in run["pre_state"].values())})


def load_work_runs(store: receipts.Store, corrupt: list | None = None) -> list:
    """The runs that have not ended cleanly, as far as known. `corrupt` gets "path: error" for each record, or folder, that nobody can go by."""
    return _load_json_dir(os.path.join(store.folder, "work-runs"), corrupt, _check_work_run)
