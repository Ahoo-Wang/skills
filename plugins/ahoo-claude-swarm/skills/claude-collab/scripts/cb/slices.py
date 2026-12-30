"""Slices and complexity routing: where a change begins, what it changes, and what its contract waits for."""

from __future__ import annotations

import json
import os

from cb.core import ROUTED_MIN_TIER, _collab, _is_full_sha, _is_real, _list_names, _read_text, _warn, sanitize_message_token
from cb.core import tier_rank
from cb.gitctx import _git, _git_line, norm_branch, resolve_git_context
from cb.commits import _described, _history_dir, _is_whole_change, _remote_name, _trunks
from cb.paths import _change_evidence, classify_path, sensitive_kind


def has_slices(git_common_dir: str) -> bool:
    """Whether a slice contract exists."""
    return bool(_list_names(os.path.join(git_common_dir, "collab", "slices"), ".json"))


def _slice_info(path: str) -> dict:
    """What the guard needs of a slice file; raises OSError or ValueError."""
    import hashlib
    with open(path, "rb") as f:
        raw = f.read()
        mtime_ns = os.fstat(f.fileno()).st_mtime_ns
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("root must be a JSON object")
    sid = data.get("slice_id")
    tests, allowed = data.get("test_paths"), data.get("allowed_paths")
    base_sha = data.get("base_sha")
    return {
        "slice_id": sid if isinstance(sid, str) and sid else os.path.basename(path)[: -len(".json")],
        "branch": norm_branch(data.get("branch")), "tier": data.get("tier") if isinstance(data.get("tier"), str) else "",
        "test_paths": [p for p in tests if isinstance(p, str)] if isinstance(tests, list) else [],
        "requires_architect": data.get("requires_architect") is True,
        "allowed_paths": allowed if isinstance(allowed, list) else [],
        "base_sha": base_sha.strip() if isinstance(base_sha, str) else "", "file": path, "mtime_ns": mtime_ns,
        "contract_sha256": hashlib.sha256(raw).hexdigest(),
    }


def load_slices_detailed(gitdir: str) -> tuple[list[dict], list[str], list[str]]:
    """The readable slice files of $GITDIR/collab/slices, and of each of the others a warning and its name."""
    directory = _collab(gitdir, "slices")
    found, warnings, invalid_files = [], [], []
    for name in _list_names(directory, ".json"):
        try:
            found.append(_slice_info(os.path.join(directory, name)))
        except (OSError, ValueError, RecursionError) as exc:
            warnings.append("WARNING: slice file %s ignored: %s" % (sanitize_message_token(name), exc))
            invalid_files.append(name)
    return found, warnings, invalid_files


def load_slices(gitdir: str) -> tuple[list[dict], list[str]]:
    """load_slices_detailed() without the names."""
    return load_slices_detailed(gitdir)[:2]


def _claimable(info: dict, branches: set) -> bool:
    """An explicit claim counts unless the slice says that it belongs to another branch."""
    return not info["branch"] or not branches or info["branch"] in branches


def _on_branch(info: dict, branches: set) -> bool:
    return bool(info["branch"]) and info["branch"] in branches


def _in_force(st: dict, info: dict, branches: set) -> bool:
    """Whether a slice file is a contract of this branch: it names it, or it names none and holds the scope."""
    return _on_branch(info, branches) or (info["slice_id"] == st["current_slice"] and _claimable(info, branches))


def _declared(info: dict) -> list[str]:
    """Why a slice needs a design by what its file says; looked up once for each time that the file is read."""
    if "declared" not in info:
        says_something = info.get("requires_architect") is True or bool(info.get("allowed_paths"))
        look = _change_evidence().declared_evidence
        info["declared"] = look(info, sensitive_kind, lambda path: classify_path(path)[0]) if says_something else []
    return info["declared"]


def _arch_required(entry: dict, info: dict) -> list[str]:
    """What asks for a design of a slice: all that its snapshot knows of already, and what its file says now."""
    return list(dict.fromkeys([*(entry.get("arch_required") or []), *(info.get("arch_required") or []), *_declared(info)]))


def _wants_architect(rank: int, reasons) -> bool:
    """Whether a slice of this rank begins with a design: T4 always, T3 for a reason, any other when its contract says so."""
    return rank >= 4 or "explicit" in reasons or (rank >= 3 and bool(reasons))


def _stage(rank: int, entry: dict, diff_reasons=()) -> str:
    """What a slice of this rank waits for: a design if it wants one, then an implementation (T2 to T4), then nothing ("").

    `diff_reasons` are what the change itself says for a design. They are never stored. Below T4, they and the paths of the
    contract ask for one only until the implement run: whatever is designed after it does not guide it any more. A contract
    that says so by itself is held to that at any time. A slice that a review has closed is not opened again for what its
    contract has said all along, and neither is a T2 slice that went without an implement run when none was asked of it.
    Whoever changes the contract opens both. That is about a slice which is T2 by itself: a closed T1 slice whose change has
    grown to T2 since was never let go without one.
    """
    reasons = [*([] if entry.get("closed") else entry.get("arch_required") or []), *diff_reasons]
    is_late = rank < 4 and "explicit" not in reasons and bool(entry.get("routed"))
    if _wants_architect(rank, reasons) and not entry.get("arch_routed") and not is_late:
        return "architect_routing"
    if rank < ROUTED_MIN_TIER or entry.get("routed"):
        return ""
    if rank == 2 and _entry_rank(entry) == 2 and entry.get("closed"):
        return ""
    return "tier_routing"


def _entry_rank(entry: dict) -> int:
    return tier_rank(entry.get("tier") or "")


def _needs_routing(st: dict, slice_id: str) -> bool:
    entry = st["slices"].get(slice_id)
    return entry is not None and bool(_stage(_entry_rank(entry), entry))


def _rank_of(st: dict, info: dict) -> int:
    """The tier of a slice file, or that of its snapshot when it is higher."""
    entry = st["slices"].get(info["slice_id"])
    return max(tier_rank(info["tier"]), _entry_rank(entry) if entry is not None else 0)


def _is_pending(st: dict, info: dict) -> bool:
    entry = dict(st["slices"].get(info["slice_id"]) or {})
    if entry and _entry_rank(entry) < 4 <= tier_rank(info["tier"]):
        entry["routed"] = None  # as _touch_slice() will do
    entry["arch_required"] = _arch_required(entry, info)
    return bool(_stage(_rank_of(st, info), entry))


def _is_closed(st: dict, info: dict) -> bool:
    """Whether an approved review has closed this slice, and its file asks for no further run since."""
    return bool(st["slices"].get(info["slice_id"], {}).get("closed")) and not _is_pending(st, info)


def _forget_closing(entry: dict) -> None:
    """Nothing says any more which commit has closed a slice."""
    for field in ("closed_head", "closed_tree", "closed_patch_id"):
        entry.pop(field, None)


def _sync_contract(entry: dict, info: dict) -> None:
    """Note in `entry` which contract it is about. A closed slice whose contract has changed since is open again.

    One that a version without digests has closed stays closed, but nothing proves that its file is still the same.
    """
    digest = info.get("contract_sha256")
    if not digest or entry.get("contract_sha256") == digest:
        return
    if entry.get("closed"):
        if not entry.get("contract_sha256"):
            return
        entry["closed"] = False
        _forget_closing(entry)
    entry["contract_sha256"] = digest


def _locked_slice(st: dict) -> str:
    """The current slice while it holds this scope until it is routed or waived, or ""."""
    current = st["current_slice"]
    return current if current and _needs_routing(st, current) else ""


def _holding_slice(st: dict, live: list[dict], branches: set, claim: dict | None = None) -> dict | None:
    """The slice of this branch that waits for a run, and everything else for it, touched before or not; None without one.

    The highest tier comes first, then the slice that holds the scope already, then the one that a run claims.
    """
    current, found = st["current_slice"], {}
    for info in sorted((s for s in live if _on_branch(s, branches)), key=lambda s: s["mtime_ns"]):
        found[info["slice_id"]] = info
    if current and current not in found:
        # Its file is gone, lies elsewhere or names another branch by now. The snapshot holds: neither to
        # delete a contract nor to move it away lowers a tier.
        stored = _stored_slice(st, current)
        if stored is not None:
            found[current] = stored
    if claim is not None:
        found[claim["slice_id"]] = claim
    claimed = claim["slice_id"] if claim is not None else None

    def order(s: dict) -> tuple:
        sid = s["slice_id"]
        return -_rank_of(st, s), sid != current, sid != claimed, -s["mtime_ns"], sid

    return min((s for s in found.values() if _is_pending(st, s)), key=order, default=None)


def _live_slice(live: list[dict], branches: set, slice_id: str) -> dict | None:
    """The slice file that a claim by id means: one of this branch before any other, then the newest."""
    named = [s for s in live if s["slice_id"] == slice_id and _claimable(s, branches)]
    return max(named, key=lambda s: (_on_branch(s, branches), s["mtime_ns"])) if named else None


def _stored_slice(st: dict, slice_id: str) -> dict | None:
    """A slice whose file cannot be used, for _touch_slice() to fill in from its snapshot; None without one."""
    if slice_id not in st["slices"]:
        return None
    return {
        "slice_id": slice_id, "branch": "", "tier": None, "test_paths": [], "base_sha": "", "file": None, "mtime_ns": 0,
        "requires_architect": False, "allowed_paths": [], "contract_sha256": "",
    }


def select_active_slice(
    st: dict, live: list[dict], branches: set, slice_file: dict | None = None, slice_id: str = ""
) -> dict | None:
    """The slice that the guard looks at, as its live description, or None."""

    def is_open(info: dict) -> bool:
        return not _is_closed(st, info)

    matching = [s for s in live if _on_branch(s, branches) and is_open(s)]
    current = st["current_slice"]

    def current_info() -> dict | None:
        if not current:
            return None
        for info in matching:
            if info["slice_id"] == current:
                return info
        stored = _stored_slice(st, current)
        return stored if stored is not None and is_open(stored) else None

    named = slice_file if slice_file is not None and _claimable(slice_file, branches) else None
    if named is None and slice_id:
        named = _live_slice(live, branches, slice_id)
    # While a T3/T4 slice of this branch is unrouted, claiming another slice cannot release the branch from it.
    holder = _holding_slice(st, live, branches, named)
    if holder is not None:
        return holder
    if named is not None:
        return named

    found = current_info()
    if found is not None:
        return found
    if not matching:
        return None
    return min(matching, key=lambda s: (-_rank_of(st, s), -s["mtime_ns"], s["slice_id"]))


def _settled_slice(st: dict, live: list[dict], branches: set) -> dict | None:
    """The closed slice that still stands for a branch on which select_active_slice() finds none, or None.

    A review has approved what there was. Until that is merged the change may go on growing, and what it is by then is held
    against this slice as against an open one. `live` has to be without the slices that are merged. The current one comes
    first, then the highest tier.
    """
    closed = [s for s in live if _in_force(st, s, branches) and _is_closed(st, s)]

    def order(s: dict) -> tuple:
        return s["slice_id"] != st["current_slice"], -_rank_of(st, s), -s["mtime_ns"], s["slice_id"]

    return min(closed, key=order, default=None)


def _pick_slice(
    st: dict, live: list[dict], gitdir: str, branches: set, slice_file: dict | None = None, slice_id: str = ""
) -> tuple[dict | None, str]:
    """(select_active_slice(), its id when it holds the scope, else ""). What holds the scope is snapshotted.

    A slice that nobody has touched yet may be routed already, by a run in the ledger. Then the next one is asked.
    """
    while True:
        info = select_active_slice(st, live, branches, slice_file, slice_id)
        if info is None or not _is_pending(st, info):
            return info, ""
        if _touch_slice(st, info, gitdir, branches)["stage"]:
            return info, info["slice_id"]


def _ran_before(gitdir: str, role: str, slice_id: str, branches: set, alone: bool) -> bool:
    """Whether the run ledger has a finished `role` run of this slice, on one of `branches` as far as both are known.

    A run that names no slice, and whose receipt does not say either which one it was routed to, was one for the
    first slice of its branch, and for no later one: it counts only for a slice that is `alone`.
    """
    for line in _read_text(_collab(gitdir, "telemetry", "runs.jsonl")).splitlines():
        if '"%s"' % role not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("role") != role or row.get("status") != "ok":
            continue
        cb = row.get("circuit_breaker") if isinstance(row.get("circuit_breaker"), dict) else {}
        if cb.get("synthetic") is True:
            continue
        routing = cb.get("routing") if isinstance(cb.get("routing"), dict) else {}
        label = row.get("slice_id") or routing.get("slice_id")
        row_branch = norm_branch(row.get("branch"))
        if label == slice_id and (not branches or not row_branch or row_branch in branches):
            return True
        if not label and alone and row_branch in branches - {""}:
            return True
    return False


def _touch_slice(st: dict, info: dict, gitdir: str, branches: set, set_current: bool = True) -> dict:
    """Snapshot the slice in `st` (which the caller may or may not save), and describe it.

    From the first touch on, the tier can only be raised, and `test_paths` and `base_sha` stay what they were. A base that
    is named only when this work was seen on some commit already is not noted down any more, and counts for nothing: it
    could hide what was committed before it. A slice that waits for a run is open, whatever has closed it before.
    Without `set_current`, the slice that holds the scope goes on holding it.
    """
    sid = info["slice_id"]
    entry = st["slices"].get(sid)
    alone = set(st["slices"]) <= {sid}
    if entry is None:
        rank = tier_rank(info["tier"] or "")
        is_wanted = _wants_architect(rank, _arch_required({}, info))
        designed = is_wanted and _ran_before(gitdir, "architect", sid, branches, alone)
        # An implementation without a design is not the one that a T4 slice waits for.
        built = (rank < 4 or designed) and _ran_before(gitdir, "implement", sid, branches, alone)
        entry = {"tier": info["tier"], "routed": "implement" if built else None, "closed": False}
        if designed:
            entry["arch_routed"] = "architect"
        if info.get("contract_sha256"):
            entry["contract_sha256"] = info["contract_sha256"]
        st["slices"][sid] = entry
    else:
        _sync_contract(entry, info)
        old_rank = _entry_rank(entry)
        new_rank = tier_rank(info["tier"])
        if new_rank > old_rank:
            entry["tier"] = info["tier"]
            if old_rank < 4 <= new_rank:
                entry["routed"] = None  # what was built while it was no T4 slice does not implement its design
                st["implement"]["pending"] = None
        if _wants_architect(_entry_rank(entry), _arch_required(entry, info)) and not entry.get("arch_routed"):
            if _ran_before(gitdir, "architect", sid, branches, alone):
                entry["arch_routed"] = "architect"
    required = _arch_required(entry, info)
    if required:
        entry["arch_required"] = required  # it only ever grows, as the tier does
    if not isinstance(entry.get("test_paths"), list):  # a new entry, or one that an older version has written
        entry["test_paths"] = list(info.get("test_paths") or [])
    if _is_full_sha(info.get("base_sha")) and not entry.get("base_sha") and not st.get("heads"):
        entry["base_sha"] = info["base_sha"]
    if set_current:
        st["current_slice"] = sid
    stage = _stage(_entry_rank(entry), entry)
    if stage:
        entry["closed"] = False
        _forget_closing(entry)
    return {
        "slice_id": sid,
        "tier": entry.get("tier") or "",
        "routed": entry.get("routed"),
        "arch_routed": entry.get("arch_routed"),
        **({"arch_required": list(entry["arch_required"])} if entry.get("arch_required") else {}),
        "stage": stage,
        "closed": bool(entry.get("closed")),
        "live_tier": info["tier"],
        "test_paths": entry["test_paths"],
        "base_sha": entry.get("base_sha") or "",  # never that of the file, which may be a later one by now
        "file": info.get("file"),
        "contract_sha256": info.get("contract_sha256") or "",
    }


def routing_required(active: dict | None) -> bool:
    """Whether production changes of this slice still need an `architect` or `implement` run (or a waiver)."""
    return active is not None and bool(active["stage"])


def _merge_base(root: str, head: str, ref: str) -> str:
    """The merge base of `ref` and `head`, or ""."""
    if not ref or not head or ref.startswith("-"):
        return ""
    return _git_line(root, "merge-base", head if ref in ("HEAD", "@") else _remote_name(ref), head)


def _names_base(ctx: dict, root: str, head: str, ref: str, given: str) -> bool:
    """Whether `ref`, whose merge base with HEAD is `given`, names a base branch as _change_base() describes it."""

    def full_name(name: str) -> str:
        if not name or name.startswith("-") or name in ("HEAD", "@"):
            return ""
        return _git_line(root, "rev-parse", "--verify", "--quiet", "--symbolic-full-name", _remote_name(name))

    def is_remote_base(full: str) -> bool:
        """Whether this is a remote-tracking branch, and not the one of the current branch."""
        short = "/".join(full.split("/")[3:])  # what follows refs/remotes/<remote>/
        return full.startswith("refs/remotes/") and not (short and short == ctx["branch"])

    full = full_name(ref)
    local = full[len("refs/heads/") :] if full.startswith("refs/heads/") else ""
    if not is_remote_base(full) and (not local or local == ctx["branch"]):
        return False
    if given != head:
        return True
    if not ctx["branch"]:
        return False  # a detached HEAD does not tell whether this is the branch under review itself
    remotes = [full_name(local + "@{upstream}"), "refs/remotes/origin/" + local] if local else [full]
    return any(is_remote_base(remote) and _merge_base(root, head, remote) == given for remote in remotes)


def _base_tip(ctx: dict, base_ref: str) -> str:
    """The commit at the tip of the base branch of this checkout, or "" when that is not certain.

    That is the branch that _change_base() trusts by its name, else the first trunk. What a slice or `collab-base` has
    noted down, or a raw commit, never counts: a contract could retire itself with it.
    """
    root = _history_dir(ctx)
    head = _git_line(ctx["worktree_root"], "rev-parse", "--verify", "--quiet", "HEAD")

    def tip(ref: str) -> str:
        if head and not _merge_base(root, head, ref):
            return ""  # it shares no history with HEAD
        return _git_line(root, "rev-parse", "--verify", "--quiet", _remote_name(ref) + "^{commit}")

    named = [base_ref] if _names_base(ctx, root, head, base_ref, _merge_base(root, head, base_ref)) else []
    return next((found for found in map(tip, named + _trunks(ctx["branch"])) if found), "")


def _change_base(ctx: dict, base_ref: str, slice_base: str, dirty: bool = False) -> str:
    """The commit that this change starts from, or "" when that is not certain.

    A named base branch (-M <branch> or gate --base <branch>) stands on its own, except the current branch
    itself. A local one that holds HEAD needs a remote-tracking branch to confirm it, because `git branch tmp`
    makes one of any commit. Relative revisions and raw commits (HEAD, HEAD^) can only widen the change, never
    hide commits.
    """
    del dirty  # uncommitted files never prove that HEAD has no committed production changes below it
    root = _history_dir(ctx)
    head = _git_line(ctx["worktree_root"], "rev-parse", "--verify", "--quiet", "HEAD")

    def merge_base(ref: str) -> str:
        return _merge_base(root, head, ref)

    given = merge_base(base_ref)
    if base_ref and not given:
        _warn("WARNING: base %s has no merge base with HEAD" % sanitize_message_token(base_ref))
        return ""
    if _names_base(ctx, root, head, base_ref, given):
        return given
    trunk = next((found for found in map(merge_base, _trunks(ctx["branch"])) if found), "")
    # What the trunk holds is no part of this change, however old the base is that somebody has noted down.
    noted = [] if trunk else [slice_base, _read_text(os.path.join(ctx["git_dir"], "collab-base")).strip()]
    known = [found for found in [trunk, given] + [merge_base(ref) for ref in noted] if found]
    if not known:
        return ""
    base = _git_line(root, "merge-base", "--octopus", *known)  # the oldest of them
    if given == head or (base == head and not trunk):
        # HEAD as its own base is valid only when a trunk confirms it or HEAD has no parent.
        if base != head or (not trunk and _git_line(root, "rev-parse", "--verify", "--quiet", head + "^")):
            return ""
    return base


# The names of all files that differ between two commits, whatever diff.relative and submodule.<name>.ignore say.
NAME_FLAGS = ("--no-relative", "--no-renames", "--ignore-submodules=none", "--name-only", "-z")

# The same with the number of added and deleted lines of each, whatever a repository has set for its diffs.
COUNT_FLAGS = (
    "--no-ext-diff", "--no-textconv", "--no-relative", "--no-renames", "--ignore-submodules=none", "--numstat", "-z",
)
STATUS_FLAGS = ("--porcelain=v1", "--no-renames", "-z", "-uall", "--ignore-submodules=none")
MAX_COUNTED_BYTES = 1 << 20  # of an untracked file whose lines are counted


def _counted(out: bytes) -> dict[str, int | None]:
    """{path: added and deleted lines} of what `git diff --numstat -z` prints; None for a binary file."""
    found: dict[str, int | None] = {}
    for row in out.split(b"\0"):
        added, _, rest = row.partition(b"\t")
        deleted, _, name = rest.partition(b"\t")
        if name:
            is_text = added.isdigit() and deleted.isdigit()
            found[name.decode("utf-8", "surrogateescape")] = int(added) + int(deleted) if is_text else None
    return found


def _untracked_lines(path: str) -> int | None:
    """The lines of a file that git does not track yet, as it would count them; None for what is large, binary or none."""
    import stat
    try:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode):
            return 1
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_COUNTED_BYTES:
            return None
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    if b"\0" in data:
        return None
    return data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)


def _count_change(
    root: str, history_dir: str, base: str, head: str, status: bytes, timeout: int = 60
) -> dict[str, int | None] | None:
    """{path: changed lines} between `base` and what lies in the worktree, committed or not.

    That is one comparison: a line that a commit has written and the worktree writes anew counts once, and as much as it
    does behind the next commit. A file that the worktree has taken back is there with no lines. An isolated review tree
    does not have every `base`: there `history_dir` tells what is committed up to `head`, and what is not counts on top
    of it. Without a `base` it is only what is not committed. None when git cannot tell.
    """
    parts = []
    if base and os.path.realpath(history_dir) == os.path.realpath(root):
        parts.append(_git(root, "diff", *COUNT_FLAGS, base, "--", timeout=timeout))
    else:
        if base:
            parts.append(_git(history_dir, "diff", *COUNT_FLAGS, base, head, "--", timeout=timeout))
        if status or not base:
            parts.append(_git(root, "diff", *COUNT_FLAGS, "HEAD", "--", timeout=timeout))
    if None in parts:
        return None
    lines: dict[str, int | None] = {}
    for part in parts:
        for rel, count in _counted(part).items():
            before = lines.get(rel, 0)
            lines[rel] = None if count is None or before is None else before + count
    for item in status.split(b"\0"):
        if len(item) < 4:
            continue
        rel = item[3:].decode("utf-8", "surrogateescape").rstrip("/")
        if item[:2] == b"??":
            lines[rel] = _untracked_lines(os.path.join(root, rel))
        else:
            lines.setdefault(rel, 0)  # it differs from HEAD, and is what `base` has
    return lines


def _change_lines(cwd: str, base_ref: str, slice_base: str = "") -> tuple[str, dict[str, int | None] | None]:
    """(worktree root, {path: changed lines} since the merge base, uncommitted ones included).

    The second is None when git cannot tell, which the guard has to treat as a production change.
    """
    ctx = resolve_git_context(cwd)
    if ctx is None:
        return "", None
    root = ctx["worktree_root"]
    status = _git(root, "status", *STATUS_FLAGS)
    base = _change_base(ctx, base_ref, slice_base, bool(status)) if status is not None else ""
    head = _git_line(root, "rev-parse", "--verify", "--quiet", "HEAD")
    if not base or not head:
        return root, None
    return root, _count_change(root, _history_dir(ctx), base, head, status)


def _grade(lines: dict, root: str, gitdir: str, test_paths: list[str] | None) -> dict[str, dict]:
    """{path: {grade, lines}} of the production files among changed ones, as change-evidence.py takes them."""
    files = {}
    for rel in sorted(lines):
        is_production, why = classify_path(rel, root, gitdir, None, test_paths)
        if is_production:
            grade = "sensitive:" + sensitive_kind(rel) if why == "sensitive_config" else "prod"
            files[rel] = {"grade": grade, "lines": lines[rel]}
    return files


def _changed_production_files(
    cwd: str, gitdir: str, base_ref: str, slice_base: str = "", test_paths: list[str] | None = None
) -> tuple[str, dict[str, dict] | None]:
    """(worktree root, {path: {grade, lines}} of the production files that differ from the base of this change).

    The second is None when git cannot tell.
    """
    root, lines = _change_lines(cwd, base_ref, slice_base)
    return root, None if lines is None else _grade(lines, root, gitdir, test_paths)


def _close_converged_slices(st: dict, own: str | None, targets: list, closed_head: str, where: str) -> None:
    """An approved round is the end of the slices that it is about, when they had the runs that their tier asks for.

    `own` is the active slice, and `targets` are all of the branch, as (slice_id, tier, contract_sha256).
    """
    for sid, tier, digest in targets:
        entry = st["slices"].get(sid)
        if entry is None:
            if sid != own or tier_rank(tier) >= 3:
                continue  # only planned so far, or nobody has noted down yet which runs it had
            entry = st["slices"][sid] = {"tier": tier, "routed": None}
        rank = max(_entry_rank(entry), tier_rank(tier))  # its file may have raised the tier since
        if sid != own and rank < 3:
            continue
        is_closed = not _stage(rank, entry)
        entry["closed"] = is_closed
        _forget_closing(entry)
        if is_closed and closed_head:
            entry["closed_head"] = closed_head
            about = _described(st["heads"], closed_head, where)
            entry.update({k: v for k, v in (("closed_tree", about["tree"]), ("closed_patch_id", about["patch_id"])) if v})
        if is_closed and digest:
            entry["contract_sha256"] = digest


def _tests_of(st: dict, active: dict | None) -> list[str] | None:
    """What the slice of a ticket has declared to be tests, as its snapshot knows it."""
    tests = (st["slices"].get(active["slice_id"]) or {}).get("test_paths") if active else None
    return tests if isinstance(tests, list) else None


def _has_seen_whole_change(gitdir: str, ticket: dict, receipt: dict) -> bool:
    """Whether a review was about all that its branch changes, and not only about some of its commits or about nothing.

    Where the branch starts says its checkout, by the base that the run was given, else by the trunk. When nobody can
    tell that, or which commit the review began at, the answer is no.
    """
    if not _is_real(receipt.get("patch_id")) or not _is_full_sha(receipt.get("base_sha")):
        return False
    cwd = ticket.get("cwd") or ""
    ctx = resolve_git_context(cwd) if cwd else None
    if ctx is None or ctx["git_common_dir"] != os.path.realpath(gitdir):
        return False
    base = _change_base(ctx, ticket.get("base") or "", "")
    places = dict.fromkeys((ctx["worktree_root"], _history_dir(ctx)))
    return bool(base) and any(_is_whole_change(place, base, receipt["base_sha"]) for place in places)
