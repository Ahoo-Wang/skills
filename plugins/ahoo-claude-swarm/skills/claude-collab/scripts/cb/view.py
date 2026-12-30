"""One view of all state that concerns a run."""

from __future__ import annotations

import json
import os

from cb.core import ACTION_RANK, LEVEL_RANK, UsageError, _clone, _is_full_sha, _is_real, _read_text, sanitize_message_token
from cb.gitctx import _author_dir, _git, _git_line, _is_base_branch, _is_reftable, _resolve_ref, norm_branch
from cb.gitctx import resolve_git_context
from cb.commits import _branches_of, _commit_patch_ids, _described, _first_seen, _head_patch_id, _head_sha, _head_tree
from cb.commits import _history_dir, _origin_branches_with, _origin_default_branch, _trunks
from cb.state import _entry_at, _load_repo, _load_scopes, _new_scope_state, scope_path
from cb.messages import _resolve_commands
from cb.slices import _base_tip, _change_base, _claimable, _entry_rank, _in_force, _is_closed, _live_slice, _pick_slice
from cb.slices import _settled_slice, _slice_info, _stage, _stored_slice, _sync_contract, _touch_slice, load_slices
from cb.slices import load_slices_detailed
from cb.rounds import _is_blocking


def _own_base(run: dict) -> tuple[str, str]:
    """(where the history is, the commit that this change starts from) of the checkout of a run; "" for what is unknown.

    The base is never the one that a slice names: a contract could retire itself with it. What git says is kept in
    `run`, so that asking again while the lock is held starts no git.
    """
    cache = run.setdefault("_merged_cache", {})
    if "base" not in cache:
        ctx = resolve_git_context(run["cwd"])
        cache["base"] = (_history_dir(ctx), _change_base(ctx, run["base"], "")) if ctx else ("", "")
    return cache["base"]


def _own_base_tip(run: dict) -> tuple[str, str]:
    """(where the history is, _base_tip()) of the checkout of a run; "" for what is unknown. Asked once per run too."""
    cache = run.setdefault("_merged_cache", {})
    if "base_tip" not in cache:
        ctx = resolve_git_context(run["cwd"])
        cache["base_tip"] = (_history_dir(ctx), _base_tip(ctx, run["base"])) if ctx else ("", "")
    return cache["base_tip"]


def _has_commit(run: dict, history_dir: str, tip: str, sha: str) -> bool:
    """Whether `tip` is or descends from `sha`, asked once per run as well."""
    cache, key = run.setdefault("_merged_cache", {}), (history_dir, tip, sha)
    if key not in cache:
        cache[key] = _git(history_dir, "merge-base", "--is-ancestor", sha, tip) is not None
    return cache[key]


def _tree_in_base(run: dict, history_dir: str, base_tip: str, sha: str) -> bool:
    """Whether merging `sha` into `base_tip` changes nothing there, as after a squash merge. Asked once per run as well.

    A conflict, unrelated histories, a commit that is gone and a git without `merge-tree --write-tree` all mean no.
    """
    cache, key = run.setdefault("_merged_cache", {}), ("tree", history_dir, base_tip, sha)
    if key not in cache:
        merged = _git_line(history_dir, "merge-tree", "--write-tree", base_tip, sha).partition("\n")[0].strip()
        tree = _git_line(history_dir, "rev-parse", "--verify", "--quiet", base_tip + "^{tree}")
        cache[key] = _is_full_sha(merged) and merged == tree
    return cache[key]


def _checkout(run: dict) -> dict | None:
    """The checkout that a run looks at, if it is one of this repository and has the branch of the run, or none."""
    ctx = resolve_git_context(run["cwd"]) if run.get("cwd") else None
    if ctx is None or ctx["git_common_dir"] != run["gitdir"]:
        return None
    return ctx if not ctx["branch"] or not run["branch"] or ctx["branch"] == run["branch"] else None


def _change_tip(run: dict) -> tuple[str, str]:
    """(where the history is, what names the newest commit of this change); "" for what is unknown.

    In an isolated review tree that is the branch of its author, whose commits the tree does not have. Without a
    checkout it is the branch that the run names.
    """
    ctx = _checkout(run)
    if ctx is not None and not _author_dir(ctx["git_dir"]):
        return ctx["worktree_root"], "HEAD"
    branch = (ctx["branch"] if ctx is not None else "") or run["branch"]
    return (run["gitdir"], "refs/heads/" + branch) if branch else ("", "")


def _carry_base(run: dict) -> tuple[str, str]:
    """_own_base_tip(), or without a checkout (the git directory, the tip of the first trunk that there is)."""
    if _checkout(run) is not None:
        return _own_base_tip(run)
    trunks = (_resolve_ref(run["gitdir"], ref) for ref in _trunks(run["branch"]))
    return run["gitdir"], next((sha for sha in trunks if sha), "")


def _extra_bases(run: dict) -> frozenset[str]:
    """What else is a base branch for a run: what origin/HEAD names, unless some scope works on it, and its own base."""
    default = _origin_default_branch(run["gitdir"])
    if default == run["branch"] or default in run.setdefault("_merged_cache", {}).get("scoped", set()):
        default = ""
    return frozenset((default, norm_branch(run.get("base") or ""))) - {""}


def _other_remote_refs(
    gitdir: str, own_branches: set[str], extra_bases: set[str] | frozenset[str] = frozenset()
) -> list[str]:
    """The tips of all base branches of origin but `own_branches`. origin/HEAD is only another name of one of them.

    The refs are read from their files. Only of a reftable git has to be asked.
    """
    place, tips = "refs/remotes/origin/", {}

    def is_wanted(name: str) -> bool:
        return _is_base_branch(name, extra_bases) and name not in own_branches

    if _is_reftable(gitdir):
        listing = _git_line(gitdir, "for-each-ref", "--format=%(objectname) %(refname)", place.rstrip("/"))
    else:
        listing = _read_text(os.path.join(gitdir, "packed-refs"))
    for line in listing.splitlines():
        sha, _, ref = line.strip().partition(" ")
        if ref.startswith(place) and is_wanted(ref[len(place) :]):
            tips[ref[len(place) :]] = sha
    top = os.path.join(gitdir, place)
    for directory, _, files in os.walk(top):  # what is there by itself is newer than what was packed
        for file in files:
            name = os.path.relpath(os.path.join(directory, file), top).replace(os.sep, "/")
            if is_wanted(name) and not name.endswith(".lock"):
                tips[name] = _resolve_ref(gitdir, place + name)
    return list(dict.fromkeys(sha for sha in tips.values() if _is_full_sha(sha)))


def _is_published(run: dict, sha: str) -> bool:
    """Whether a base branch of origin has a commit already that neither this run nor any scope is about.

    What a release or integration branch has is where a change begins, whoever was seen on it, and no part of it. But to
    push a commit that was stopped, and then to rename its branch, does not make it such a one, and neither does a pull
    request that has it. Asked once per run.
    """
    cache, key = run.setdefault("_merged_cache", {}), ("origin", sha)
    if key not in cache:
        cache[key] = _origin_branches_with(run["gitdir"], sha)
    names, extra = cache[key] - cache.get("scoped", set()) - {run["branch"]}, _extra_bases(run)
    return any(_is_base_branch(name, extra) for name in names)


def _carried(run: dict) -> tuple[frozenset, frozenset]:
    """(the commits, their trees) that this change brings to its base. Asks git at most once per run.

    Without a known base that is all of the history: what somebody has stopped is not let go for that. But a trunk
    without a remote one is no change of anything. When nobody has named the base, neither is what another base branch of
    origin has: this one may be cut from a release branch. As in _is_published(), those with a scope do not count.
    """
    cache = run.setdefault("_merged_cache", {})
    if "carried" not in cache:
        where, tip = _change_tip(run)
        base = _carry_base(run)[1] if where else ""
        lines: list[str] = []
        if where and (base or run["branch"] not in ("main", "master")):
            log = ("log", "--no-show-signature", "--topo-order", "--format=%H %T", tip)
            own = {run["branch"]} | cache.get("scoped", set())
            others = [] if run.get("base") else _other_remote_refs(run["gitdir"], own, _extra_bases(run))
            out = _git(where, *log, "--not", *([base] if base else []), *others, "--") if others else None
            if out is None:
                out = _git(where, *log, *(("--not", base) if base else ()), "--")
            lines = (out or b"").decode("utf-8", "surrogateescape").splitlines()
        pairs = [line.split() for line in lines]
        pairs = [p for p in pairs if len(p) == 2 and all(map(_is_full_sha, p))]
        cache["carried"] = (frozenset(p[0] for p in pairs), frozenset(p[1] for p in pairs))
        cache["carried_order"] = {p[0]: n for n, p in enumerate(pairs)}  # no commit before what builds on it
        cache["carried_trees"] = {tree: sha for sha, tree in reversed(pairs)}  # the newest commit of each tree
        cache["carried_log"] = (where, tip, base)
    return cache["carried"]


def _carried_patch_ids(run: dict) -> dict[str, str]:
    """{verbatim patch id: commit} of the commits that this change brings. Slower than _carried(), so only on demand."""
    cache, commits = run.setdefault("_merged_cache", {}), _carried(run)[0]
    if "patch_ids" not in cache:
        where, tip, base = cache["carried_log"]
        found = _commit_patch_ids(where, tip, *(("--not", base) if base else ())) if commits else {}
        cache["patch_ids"] = {patch_id: sha for patch_id, sha in found.items() if sha in commits}
    return cache["patch_ids"]


def _first_seen_here(current: dict | None) -> tuple[dict[str, int], dict[str, int]]:
    """When a scope has first seen its commits, and their patches; 0 for what an earlier version has written."""
    own_shas: dict[str, int] = {}
    own_patches: dict[str, int] = {}
    for head in current["heads"] if current else []:
        seen = _first_seen(head) or 0
        for known, key in ((own_shas, _head_sha(head)), (own_patches, _head_patch_id(head))):
            if _is_real(key):
                known[key] = min(seen, known.get(key, seen))
    return own_shas, own_patches


def _held_elsewhere(run: dict, scopes: list[dict], path: str, related) -> list[tuple[dict, bool, list]]:
    """What other scopes hold: (scope, whether this is about its breaker, the commits that it is about).

    The names of the branches of all scopes are left in the cache of the run, as `scoped`.
    """
    scoped = run["_merged_cache"]["scoped"]
    own_shas, own_patches = _first_seen_here((_entry_at(scopes, path) or {}).get("state"))
    found = []

    def is_ours(head) -> bool:
        """Whether this scope has recorded a commit of another one, or its patch, before that one did."""
        asked = ((own_shas, _head_sha(head)), (own_patches, _head_patch_id(head)))
        mine = [known[key] for known, key in asked if key in known]
        return bool(mine) and min(mine) < (_first_seen(head) or 0)

    def add(scope: dict, is_breaker: bool, heads: list) -> None:
        theirs = [head for head in heads if _is_full_sha(_head_sha(head)) and not is_ours(head)]
        if theirs:
            found.append((scope, is_breaker, theirs))

    def named(st: dict, sha: str, tree, patch_id) -> dict:
        """The one commit that a row is about. Of one that is not among the heads nobody knows the time: then it holds."""
        known = next((head for head in st["heads"] if _head_sha(head) == sha), None)
        return dict(_described(st["heads"], sha, "", tree or "", patch_id or ""), first_seen_ns=_first_seen(known) or 0)

    for scope in scopes:
        st = scope["state"]
        if st is None:
            if scope["scope_key"].startswith("branch:"):
                scoped.add(scope["scope_key"][len("branch:") :])
            continue
        scoped |= _branches_of(st)
        if scope["path"] == path:
            continue
        breaker = st["breaker"]
        if _is_blocking(breaker) and scope["path"] not in related:
            sha, stopped = breaker.get("head_sha"), st["heads"]
            if _is_full_sha(sha):
                stopped = [named(st, sha, breaker.get("head_tree"), breaker.get("head_patch_id"))]
            add(scope, True, stopped)
        # Only the commits that critics have judged: any other of that scope may be one of the branch that it was cut from.
        critics = st.get("adverse_critics") or []
        add(scope, False, [named(st, c["head_sha"], c.get("tree"), c.get("commit_patch_id")) for c in critics])
    return found


def _newest_unmerged(run: dict, matches: list[tuple[str, str]]) -> str:
    """The newest commit of this change among (commit of the scope, commit of this change), or "".

    Only that one tells whether all of it was merged: squashed, the older ones conflict with what followed.
    """
    order = run["_merged_cache"]["carried_order"]
    fresh = [m for m in matches if not any(_is_published(run, sha) for sha in dict.fromkeys(m))]
    sha = min((mine for _, mine in fresh), key=order.__getitem__, default="")
    where, base = _carry_base(run) if sha else ("", "")
    return "" if base and _tree_in_base(run, where, base, sha) else sha


def _inherited(run: dict, scopes: list[dict], path: str, related=frozenset()) -> list[dict]:
    """The blocking breakers of other scopes that apply to what this change carries, as {scope, head_sha}.

    `path` is the file of the scope of this run, and the breakers of `related` files apply anyway. A new branch, or one on
    top of another, takes over what was stopped in the commits that it is made of. So does one whose commit has the tree of
    such a commit, as after an amended message, or its patch, as after a rebase. But a commit that this scope has recorded
    before the other one did is its own: a branch takes nothing over from those that are cut from it. Contracts stay with
    the branch that they were written for.

    The scopes in whose commits a critic has found something are left in the cache of the run, as `critic_scopes`. Hooks
    ask this on every call, so git runs only when something is open in a commit that is not simply the tip of a trunk.
    """
    cache = run.setdefault("_merged_cache", {})
    cache["critic_scopes"], cache["scoped"] = [], set()
    found = _held_elsewhere(run, scopes, path, related)
    if found and not _is_reftable(run["gitdir"]):
        trunks = {_resolve_ref(run["gitdir"], ref) for ref in _trunks(run["branch"])} - {""}
        if run["branch"] in ("main", "master") and not trunks and not run["base"]:
            return []  # as _carried() would find out, no commit there is a change
        found = [f for f in found if not set(map(_head_sha, f[2])) <= trunks]
    commits = _carried(run)[0] if found else frozenset()
    if not commits:
        return []
    trees, breakers = cache["carried_trees"], []
    for scope, is_breaker, heads in found:
        same = [(_head_sha(h), _head_sha(h)) for h in heads if _head_sha(h) in commits]
        same += [(_head_sha(h), trees[_head_tree(h)]) for h in heads if _is_real(_head_tree(h)) and _head_tree(h) in trees]
        sha = _newest_unmerged(run, same)
        patches = [(_head_sha(h), _head_patch_id(h)) for h in heads if _is_real(_head_patch_id(h))]
        if not sha and patches:
            carried = _carried_patch_ids(run)
            sha = _newest_unmerged(run, [(theirs, carried[patch]) for theirs, patch in patches if patch in carried])
        if sha and is_breaker:
            breakers.append({"scope": scope, "head_sha": sha})
        elif sha:
            cache["critic_scopes"].append(scope)
    return breakers


def _merged_slices(st: dict, infos: list[dict], run: dict) -> set[str]:
    """The ids of the closed slices among `infos` whose reviewed commit the base of this checkout has already.

    Nothing of such a slice is left to ship, so it stands for no further change.
    """
    for info in infos:
        if info["slice_id"] in st["slices"]:
            _sync_contract(st["slices"][info["slice_id"]], info)
    heads = {}
    for info in infos:
        entry = st["slices"].get(info["slice_id"]) or {}
        digest = entry.get("contract_sha256")
        same = bool(digest) and digest == info.get("contract_sha256")
        if same and _is_closed(st, info) and _is_full_sha(entry.get("closed_head")):
            heads[info["slice_id"]] = entry["closed_head"]
    if not heads or not run.get("cwd"):
        return set()

    history_dir, base = _own_base(run)
    if not base:
        return set()
    return {sid for sid, sha in heads.items() if _has_commit(run, history_dir, base, sha)}


def _missing_contracts(st: dict | None, in_force: list[dict], retired: set[str], run: dict, branches: set) -> list[dict]:
    """The T3/T4 slices that this scope has worked on and whose contract is gone, as {slice_id, tier}.

    Without the file nobody enforces the gates and forbidden paths of a slice, so neither deleting it nor moving it to
    another branch may release what it stands for. Only a closed slice whose reviewed commit, or all that it changes, is
    in the tip of the base branch already is not missed: to clean up after a merge, squashed or not, is no loss. What
    HEAD holds does not matter, because a rebase or an amended commit merges nothing. Whatever git cannot tell counts
    as not merged; the user can waive that.
    """
    if st is None:
        return []
    known = {s["slice_id"] for s in in_force} | set(retired)
    claimed = run.get("slice_file")
    if claimed is not None and _claimable(claimed, branches):
        known.add(claimed["slice_id"])

    def is_merged(sha) -> bool:
        if not _is_full_sha(sha) or not run.get("cwd"):
            return False
        history_dir, tip = _own_base_tip(run)
        if not _is_full_sha(tip):
            return False
        return _has_commit(run, history_dir, tip, sha) or _tree_in_base(run, history_dir, tip, sha)

    missing = []
    for sid, entry in sorted(st["slices"].items()):
        if sid in known or _entry_rank(entry) < 3 or entry.get("contract_waived"):
            continue
        if not entry.get("closed") or not is_merged(entry.get("closed_head")):
            missing.append({"slice_id": sid, "tier": entry.get("tier") or ""})
    return missing


def _breaker_info(path: str, scope_key: str, breaker: dict | None, corrupt: str | None = None) -> dict:
    """The flat description of an open breaker, or of a corrupt file, that every reader here works with."""
    if corrupt is not None:
        breaker = {"rule": "state_corrupt", "level": "block", "reason": corrupt}
    info = {"scope_key": scope_key, "breaker_file": path, "corrupt": corrupt is not None}
    for field in ("rule", "required_action", "level", "round", "open_blocking", "trip_seq", "opened_at", "receipt", "reason"):
        info[field] = breaker.get(field)
    info["round"] = info["round"] or 0
    info["open_blocking"] = info["open_blocking"] or 0
    return info


def _entry_info(entry: dict | None) -> dict | None:
    if entry is None:
        return None
    if entry["corrupt"] is not None:
        return _breaker_info(entry["path"], entry["scope_key"], None, entry["corrupt"])
    breaker = entry["state"]["breaker"] if entry["state"] else None
    return _breaker_info(entry["path"], entry["scope_key"], breaker) if breaker else None


def _strictest(infos: list[dict]) -> dict | None:
    """state_corrupt and doctor before architect before implement; what blocks before what only directs."""
    if not infos:
        return None
    return max(
        infos,
        key=lambda i: (LEVEL_RANK[i["level"]], 3 if i["corrupt"] else ACTION_RANK[i["required_action"]], i["corrupt"]),
    )


def _run(
    branch: str = "", slice_id: str = "", slice_file: dict | None = None, resume: str = "", session_id: str = "",
    role: str = "", tier: str = "", cwd: str = "", base: str = "", synthetic: bool = False, claimed_branch: str = "",
    own_run: str = "",
) -> dict:
    """The identity of a run (or of a question about one), with the branch and slice already resolved.

    `own_run` is the directory that the run writes to. _view() fills in `gitdir`.
    """
    return {
        "role": role, "branch": norm_branch(branch), "claimed_branch": claimed_branch, "slice_id": slice_id,
        "slice_file": slice_file, "resume": resume, "session_id": session_id, "tier": tier, "cwd": cwd, "base": base,
        "synthetic": synthetic, "own_run": own_run, "gitdir": "",
    }


def _resolve_run(gitdir: str, branch: str, slice_id: str, slice_path: str, cwd: str, **more) -> dict:
    """Fill in the branch from the checkout, else from `branch` or the slice file, and the slice id from its file.

    A run works on what is checked out in `cwd`. Another `branch` (-B) does not move it to another scope: it
    is kept as `claimed_branch`, whose open breakers apply as well. Without `cwd` only `branch` counts.
    """
    slice_file, claimed, branch = None, "", norm_branch(branch)
    if slice_path:
        try:
            slice_file = _slice_info(os.path.abspath(slice_path))
        except (OSError, ValueError, RecursionError) as exc:
            raise UsageError("invalid slice file (%s): %s" % (slice_path, exc))
        slice_id = slice_id or slice_file["slice_id"]
    ctx = resolve_git_context(cwd or ".") if cwd or not branch else None
    # A checkout of another repository says nothing about this one, and a detached HEAD has no branch.
    if ctx and ctx["branch"] and ctx["git_common_dir"] == os.path.realpath(gitdir):
        claimed, branch = branch if branch != ctx["branch"] else "", ctx["branch"]
    if not branch and slice_file is not None:
        branch = slice_file["branch"]
    if not branch and slice_id:
        named = [s for s in load_slices(gitdir)[0] if s["slice_id"] == slice_id and s["branch"]]
        branch = max(named, key=lambda s: s["mtime_ns"])["branch"] if named else ""
    return _run(branch, slice_id, slice_file, cwd=cwd, claimed_branch=claimed, **more)


def _scope_of_run(gitdir: str, run: dict, scopes: list[dict], alias_fallback: bool) -> tuple[str, str, list, list, list]:
    """(scope key, its file, the aliases of the run without its session, all of them, the scopes of a resumed session)."""
    own = ["%s:%s" % (kind, value) for kind, value in (("branch", run["branch"]), ("slice", run["slice_id"])) if value]
    sid = run["resume"] or run["session_id"]
    aliases = own + (["session:" + sid] if sid else [])

    def having(alias: str) -> list[dict]:
        hits = [e for e in scopes if e["state"] and alias in e["state"]["aliases"]]
        return sorted(hits, key=lambda e: e["state"]["updated_at"] or "")

    resumed = having("session:" + run["resume"]) if run["resume"] else []
    scope_key = own[0] if own else (aliases[0] if aliases else "")
    path = scope_path(gitdir, scope_key) if scope_key else ""
    if resumed:
        scope_key, path = resumed[-1]["scope_key"], resumed[-1]["path"]
    elif alias_fallback and own and _entry_at(scopes, path) is None and having(own[0]):
        hit = having(own[0])[-1]
        scope_key, path = hit["scope_key"], hit["path"]
    return scope_key, path, own, aliases, resumed


def _open_infos(gitdir: str, run: dict, repo: dict, scopes: list[dict], path: str, aliases: list, warnings: list) -> tuple:
    """(the infos that apply to a run, the files among them that only -B claims, the breakers that it inherits)."""
    infos, claimed, related = [_entry_info(repo)], set(), set()
    claimed_key = "branch:" + run["claimed_branch"] if run["claimed_branch"] else ""
    if claimed_key:
        names = (sanitize_message_token(run["claimed_branch"]), sanitize_message_token(run["branch"]))
        warnings.append("WARNING: branch %s is not the one checked out: this counts for %s" % names)
    for e in scopes:
        info = _entry_info(e)
        known = e["state"]["aliases"] if e["state"] else []
        if e["path"] == path or set(aliases) & set(known):
            infos.append(info)
            related.add(e["path"])
        elif claimed_key and (claimed_key in known or e["path"] == scope_path(gitdir, claimed_key)):
            infos.append(info)
            claimed.add(e["path"])
        elif e["corrupt"] is not None:
            text = "WARNING: breaker state of another scope is corrupt: %s (see `circuit-breaker.py status`)"
            warnings.append(text % sanitize_message_token(os.path.basename(e["path"])))
    infos = [i for i in infos if i]
    # Before anything that needs a scope of this run: a detached HEAD has none, but it carries commits all the same.
    breakers = _inherited(run, scopes, path, related)
    for b in breakers:
        e = b["scope"]
        info = next((i for i in infos if i["breaker_file"] == e["path"]), None)  # there because -B claims its branch
        if info is None:
            info = _entry_info(e)
            infos.append(info)
        gone = not any(_resolve_ref(run["gitdir"], "refs/heads/" + name) for name in _branches_of(e["state"]))
        info.update(inherited=True, branch_gone=gone)
        text = "WARNING: the breaker of %s applies here as well: this change carries its commit %s"
        warnings.append(text % (sanitize_message_token(e["scope_key"]), b["head_sha"][:12]))
    return infos, claimed, breakers


def _claimed_slice(st: dict, live: list[dict], branches: set, claim: str, slice_file: dict | None, foreign: bool, retired: set):
    """The slice that an architect or implement run works on, when it claims another one than what holds the scope."""
    if claim in retired:
        return None
    if slice_file:
        return None if foreign else slice_file
    return _live_slice(live, branches, claim) or _stored_slice(st, claim)


def _superseded_text(st: dict, claim: str, locked: str, aside: bool, retired: set) -> str:
    """What to warn of when a run claims another slice than the one that holds the scope."""
    text = "WARNING: slice %s is superseded by locked unrouted %s slice %s on this branch"
    if aside:
        text = "WARNING: slice %s is not known on this branch: the run counts for no slice, and %s slice %s stays unrouted"
        if claim in retired:
            text = text.replace("not known on this branch", "merged already")
    return text % tuple(map(sanitize_message_token, (claim, st["slices"][locked]["tier"], locked)))


def _add_slices(view: dict, gitdir: str, run: dict, live: list[dict], branches: set) -> None:
    """Fill in what _view() says of the slices of a scope, whose state is there."""
    st, warnings, slice_file, slice_id = view["state"], view["warnings"], run["slice_file"], run["slice_id"]
    claim = slice_file["slice_id"] if slice_file else slice_id
    foreign = slice_file is not None and not _claimable(slice_file, branches)
    if foreign:
        warnings.append("WARNING: slice file ignored, it belongs to another branch than this run")
    # A slice that is merged covers no further change of this branch, not even for a run that claims it.
    candidates = [s for s in live if _claimable(s, branches)]
    if slice_file is not None and not foreign:
        candidates.append(slice_file)
    retired = _merged_slices(st, candidates, run)
    live = [s for s in live if s["slice_id"] not in retired]
    for sid in sorted({claim, slice_id} & retired):
        text = "WARNING: slice %s is merged already and covers no further change (slice-init --force opens it again)"
        warnings.append(text % sanitize_message_token(sid))
    if slice_file is not None and slice_file["slice_id"] in retired:
        slice_file = None
    if slice_id in retired:
        slice_id = ""
    info, locked = _pick_slice(st, live, gitdir, branches, slice_file, slice_id)
    if locked:
        entry = st["slices"][locked]
        view["holder"] = {"slice_id": locked, "tier": entry.get("tier") or "", "stage": _stage(_entry_rank(entry), entry)}
    is_builder = run["role"] in ("architect", "implement")
    settled = _settled_slice(st, live, branches) if info is None else None
    if settled is not None:
        # On a copy: to look at what is closed is no work on it. A review leaves it closed as well, whatever it says of the
        # change. But a run that the change needs by now, and that claims no slice, has to count for this one: there is no
        # other, and the change would wait for that run forever.
        view["settled"] = _touch_slice(_clone(st), settled, gitdir, branches)
        if is_builder and not claim:
            view["active"] = view["settled"]
    # Claiming another slice does not release the scope from the one that holds it. But an architect or implement
    # run works on what it claims: that slice gets the credit, and no other one does when it is not known here.
    superseded = bool(locked and claim and claim != locked)
    aside = superseded and is_builder
    if aside:
        info = _claimed_slice(st, live, branches, claim, slice_file, foreign, retired)
    if info is not None:
        view["active"] = _touch_slice(st, info, gitdir, branches, set_current=not aside)
    if superseded and (info is None or not (aside or foreign)):
        warnings.append(_superseded_text(st, claim, locked, aside, retired))
    view["branches"], view["retired"] = branches, retired
    view["in_force"] = [s for s in live if _in_force(st, s, branches)]
    view["missing_contracts"] = _missing_contracts(st, view["in_force"], retired, run, branches)
    active = view["active"]
    view["has_slice"] = bool(view["in_force"]) or (active is not None and bool(active["file"] or active["stage"]))


def _view(gitdir: str, run: dict, alias_fallback: bool = False) -> dict:
    """Read all breaker files once and work out which ones concern this run.

    Keys: scope_key ("" when unknown), path, state (a private copy, or None when that file is corrupt),
    loaded (its JSON before this run touched it), infos (open breakers that apply), claimed (the files of
    those that apply only because of the branch that -B claims), active, settled (_settled_slice() as _touch_slice()
    describes it, or None: there is one only without an open slice), holder ({slice_id, tier, stage} of the slice
    that holds the scope, whatever the run claims, or None), in_force (the slice files of this branch, without those
    that are merged already), retired (the ids of these), missing_contracts (_missing_contracts() of this branch),
    inherited (the breaker files that apply because of a commit that this change carries), inherited_states (the states
    of these scopes, and of those in whose commits a critic has found something), invalid_files (the names of the slice
    files nobody can read), has_slice (whether any contract is about this work), warnings, ambiguous.
    `alias_fallback` lets commands without a session find the scope of a renamed branch.

    What is inherited marks an info with `inherited`, and with `branch_gone` when nobody can work on its branch any more.
    """
    run["gitdir"] = os.path.realpath(gitdir)
    repo, scopes = _load_repo(gitdir), _load_scopes(gitdir)
    scope_key, path, own, aliases, resumed = _scope_of_run(gitdir, run, scopes, alias_fallback)
    warnings: list[str] = []
    infos, claimed, breakers = _open_infos(gitdir, run, repo, scopes, path, aliases, warnings)
    entry = _entry_at(scopes, path)
    st = None
    if scope_key and not (entry and entry["corrupt"] is not None):
        st = _clone(entry["state"]) if entry else _new_scope_state(scope_key)
    live, slice_warnings, invalid_files = load_slices_detailed(gitdir)
    critic_scopes = run["_merged_cache"]["critic_scopes"]
    inherited_from = {e["path"]: e["state"] for e in [b["scope"] for b in breakers] + critic_scopes}
    everything = map(_entry_info, [repo] + scopes)
    view = {
        "scope_key": scope_key, "path": path, "state": st, "loaded": json.dumps(st),
        "infos": infos, "claimed": claimed, "active": None, "settled": None, "branches": set(), "warnings": warnings,
        "ambiguous": not own and not resumed and any(i and i["level"] == "block" for i in everything),
        "aliases": aliases, "holder": None, "has_slice": True, "in_force": [], "invalid_files": invalid_files,
        "missing_contracts": [], "retired": set(),
        "inherited": [b["scope"]["path"] for b in breakers], "inherited_states": list(inherited_from.values()),
    }
    if st is not None:
        branches = {run["branch"]} if run["branch"] else set()
        if (resumed or alias_fallback or not branches) and scope_key.startswith("branch:"):
            branches.add(scope_key[len("branch:") :])
        warnings += slice_warnings
        _add_slices(view, gitdir, run, live, branches)
    return view


def list_open_breakers(gitdir: str) -> list[dict]:
    """Every open breaker and corrupt file, the repository first; each with the commands that resolve it."""
    infos = [_entry_info(e) for e in [_load_repo(gitdir)] + _load_scopes(gitdir)]
    return [dict(i, state="OPEN", resolve=_resolve_commands(i)) for i in infos if i]
