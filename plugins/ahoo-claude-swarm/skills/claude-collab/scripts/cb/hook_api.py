"""Helpers for hooks, and what a red test run says about the code."""

from __future__ import annotations

import json
import os
import time

from cb.core import LEVEL_RANK, ROUTED_MIN_TIER, STAGE_ACTION, StateUnavailable, TIER_NAMES, _Lock, _is_synthetic
from cb.core import sanitize_message_token, tier_rank
from cb.gitctx import _git, _git_line, _resolve_ref, norm_branch
from cb.commits import _add_head, _origin_default_branch, _trunks
from cb.paths import _change_evidence, _relative_to, classify_path
from cb.state import _activity_names, _event, _fresh_implement, _fresh_tests, _log_event, _save_state
from cb.messages import _asked_by, _slice_missing_message, format_breaker_directive, format_routing_directive
from cb.slices import NAME_FLAGS, STATUS_FLAGS, _count_change, _grade, _locked_slice, _stage, _touch_slice, has_slices
from cb.slices import routing_required
from cb.rounds import route, trip
from cb.view import _other_remote_refs, _resolve_run, _run, _strictest, _view

RED_DIRECTIVE = 1
RED_BLOCK = 2


def inspect_scope(
    gitdir: str, branch: str = "", slice_id: str = "", cwd: str | None = None, record_touch: bool = False,
    lock_timeout: float = 1.0,
) -> dict:
    """What applies to a branch or slice right now. With `cwd`, the branch that is checked out there comes first.

    Keys: scope_key, breaker_file, state (CLOSED, OPEN), blocking, corrupt, breaker (the strictest one, or
    None), rule, required_action, level, round, open_blocking, reason, cycle_id, implement, tests, slice
    ({slice_id, tier, routed, arch_routed, stage, closed, live_tier, test_paths, file}, and arch_required when something
    asks for a design; or None), settled (the same of a closed slice that is not merged yet, when no other is open; or
    None), routing_required, warnings, inherited, guard. The `stage` of a slice is what it waits for: architect_routing,
    tier_routing or "". `inherited` are the files of the breakers that apply because of a commit that HEAD carries.
    `guard` is why production code may not be written here now, as {rule, required_action, message}, or None. State that
    cannot be read and the breaker of the repository are none: they refuse runs, and no edit.
    With `record_touch` a slice that needs routing is snapshotted, so that its tier cannot be lowered any more.
    """
    run = _resolve_run(gitdir, branch, slice_id, "", cwd or "")
    view = _view(gitdir, run, alias_fallback=True)
    st, info = view["state"], _strictest(view["infos"])
    if record_touch and routing_required(view["active"]):
        record_guard_touch(gitdir, run["branch"], view["active"], lock_timeout, cwd or "")
    result = {
        "scope_key": view["scope_key"], "breaker_file": view["path"], "state": "OPEN" if info else "CLOSED",
        "blocking": bool(info and info["level"] == "block"), "corrupt": bool(info and info["corrupt"]), "breaker": info,
        "round": len(st["rounds"]) if st else 0, "cycle_id": st["cycle_id"] if st else 1,
        "implement": st["implement"] if st else _fresh_implement(), "tests": st["tests"] if st else _fresh_tests(),
        "slice": view["active"], "settled": view["settled"], "routing_required": routing_required(view["active"]),
        "warnings": view["warnings"], "inherited": view["inherited"],
    }
    for field in ("rule", "required_action", "level", "open_blocking", "reason"):
        result[field] = info[field] if info else None
    result["guard"] = _edit_guard(gitdir, run, view, result)
    return result


def _edit_guard(gitdir: str, run: dict, view: dict, result: dict) -> dict | None:
    """The `guard` of inspect_scope(), whose other fields are in `result` already."""

    def because(rule: str, action: str, message: str) -> dict:
        return {"rule": rule, "required_action": action, "message": message}

    open_here = [i for i in view["infos"] if i["level"] == "block" and not i["corrupt"] and i["scope_key"] != "repo"]
    worst = _strictest(open_here)
    if worst is not None:
        return because(worst["rule"], worst["required_action"], format_breaker_directive(worst))
    if result["routing_required"]:
        stage = view["active"]["stage"]
        return because(stage, STAGE_ACTION[stage], format_routing_directive(result))
    if run["branch"] and not view["has_slice"] and has_slices(gitdir):
        info = {"scope_key": view["scope_key"], "reason": "no slice contract names this branch"}
        return because("slice_missing", "slice_init", _slice_missing_message(info))
    return None


def _nearest_base(ctx: dict) -> str:
    """The commit from which HEAD has left the first trunk or a base branch of origin, whichever is the nearest one.

    A hotfix of a release branch is no change of all that the release has beyond the trunk. "" without any such branch, and
    when one of them has HEAD already: then there is no commit that counts. For hooks: as a rule git runs once.
    """
    root, refs, own = ctx["worktree_root"], ctx["git_common_dir"], ctx["branch"]
    trunk = next((sha for sha in (_resolve_ref(refs, ref) for ref in _trunks(own)) if sha), "")
    default = {_origin_default_branch(refs)} - {"", own}
    bases = list(dict.fromkeys([*([trunk] if trunk else []), *_other_remote_refs(refs, {own}, default)]))
    if len(bases) > 1:
        # What is behind the commits that no base has. Without a merge that is one commit, the nearest that some base has.
        out = _git(root, "rev-list", "--boundary", "HEAD", "--not", *bases, "--", timeout=10)
        lines = (out or b"").decode("ascii", "replace").split()
        edge = [line[1:] for line in lines if line.startswith("-")]
        if out is not None and not lines:
            return ""
        if len(edge) > 1:  # a base was merged since: the newest of these, if it has all the others
            edge = _git_line(root, "merge-base", "--independent", *edge).split()
        if len(edge) == 1:
            return edge[0]
    return _git_line(root, "merge-base", bases[0], "HEAD") if bases else ""


def floor_guard(gitdir: str, ctx: dict, info: dict, target: str) -> dict | None:
    """Why `target` may not be edited although its T1 slice asks for no run: with it, the change is none of T1 any more.

    That a review has closed the slice changes nothing about it, as long as the slice is not merged.
    `ctx` is that of resolve_git_context(), and `info` that of inspect_scope(). For a hook that has found no other guard:
    the refs are read from their files, and git runs at most four times, or six when a base was merged into the branch.
    Without a base branch only what is not committed counts. Returns {rule, required_action, message} and what
    format_routing_directive() takes, or None.
    """
    found = info.get("slice") or info.get("settled")
    if not isinstance(found, dict) or info.get("guard") or found.get("routed"):
        return None
    if tier_rank(found.get("tier") or "") >= ROUTED_MIN_TIER:
        return None  # it has been asked for its implement run already
    root, tests = ctx["worktree_root"], found.get("test_paths")
    rel = _relative_to(os.path.normpath(target if os.path.isabs(target) else os.path.join(root, target)), root)
    if not rel or not classify_path(rel, root, gitdir, None, tests)[0]:
        return None
    status = _git(root, "status", *STATUS_FLAGS, timeout=10)
    lines = _count_change(root, root, _nearest_base(ctx), "HEAD", status, timeout=10) if status is not None else None
    if lines is None:
        return None
    lines.setdefault(rel, 1)
    files, change = _grade(lines, root, gitdir, tests), _change_evidence()
    floor, reasons = change.tier_floor(files, root)
    asked = change.architect_evidence(files, root)
    stage = _stage(floor, found, asked) if floor >= ROUTED_MIN_TIER else ""
    if not stage:
        return None
    reason = "to edit %s makes this change %s by %s" % (rel, TIER_NAMES[floor], ", ".join(reasons[:3]))
    if stage == "architect_routing":
        reason += ", without an architect run" + _asked_by([*(found.get("arch_required") or []), *asked])
    guard = {
        "scope_key": info.get("scope_key"), "breaker_file": info.get("breaker_file"), "round": info.get("round") or 0,
        "rule": stage, "required_action": STAGE_ACTION[stage], "slice_id": found.get("slice_id"),
        "tier": found.get("tier"), "effective_tier": TIER_NAMES[floor], "reason": reason,
    }
    return dict(guard, message=format_routing_directive(guard))


def record_hook_denial(gitdir: str, scope_key: str, rule: str, required_action: str | None, tool: str) -> None:
    """Put on record that a hook has denied a tool call. Of the call only the name of the tool, and never what it was to do.

    Only where somebody works with a swarm, for which the output of a run alone is no sign. Whatever goes wrong here does
    not matter to the hook.
    """
    try:
        if _is_synthetic() or not gitdir or not set(_activity_names(gitdir)) - {"runs"}:
            return
        info = {"rule": rule, "required_action": required_action, "round": 0}
        _log_event(gitdir, _event("deny", scope_key or "repo", "hook", sanitize_message_token(tool, 60), info))
    except Exception:
        pass


def record_guard_touch(gitdir: str, branch: str, slice_info: dict, lock_timeout: float = 1.0, cwd: str = "") -> dict | None:
    """Snapshot a slice (the `slice` of inspect_scope) at its first touch by a hook that denies an edit.

    `cwd` is there for breaker-hook.py, which still passes it: nothing depends on it any more.
    Returns its stored entry {tier, routed, closed, ...}, or None when there is nothing to store or no way to.
    """
    branch = norm_branch(branch)
    if _is_synthetic() or not slice_info or not (branch or slice_info.get("slice_id")):
        return None
    run = _run(branch, slice_info["slice_id"])
    try:
        with _Lock(gitdir, lock_timeout):
            view = _view(gitdir, run, alias_fallback=True)
            st = view["state"]
            if st is None:
                return None
            sid = slice_info["slice_id"]
            if view["active"] is None or view["active"]["slice_id"] != sid:
                live = dict(slice_info, tier=slice_info.get("live_tier") or slice_info.get("tier") or "")
                # _view() has made the slice that holds this scope, if any, the current one.
                _touch_slice(st, live, gitdir, view["branches"], set_current=not _locked_slice(st))
            tip = _resolve_ref(run["gitdir"], "refs/heads/" + branch) if branch else ""
            _add_head(st, tip, cwd=run["gitdir"], own_branches=view["branches"])
            if json.dumps(st) != view["loaded"]:
                _save_state(view["path"], st, json.loads(view["loaded"])["seq"])
            return st["slices"][sid]
    except StateUnavailable:
        return None


_TEST_CLASS_REASONS = frozenset({"test_paths", "jvm_test_source_set", "test_directory", "test_name"})


def _is_non_test_worktree_path(rel: str, root: str, gitdir: str | None, test_paths: list[str] | None) -> bool:
    _, reason = classify_path(rel, root, gitdir, None, test_paths)
    return reason not in _TEST_CLASS_REASONS


def _non_test_worktree_fingerprint(
    cwd: str, gitdir: str | None = None, test_paths: list[str] | None = None
) -> tuple[str, str, str]:
    """(HEAD, repo_root, sha256 of uncommitted non-test files). Never the same twice when git cannot tell."""
    import hashlib
    head = _git_line(cwd, "rev-parse", "--verify", "--quiet", "HEAD")
    root = _git_line(cwd, "rev-parse", "--show-toplevel")
    status = _git(root, "status", *STATUS_FLAGS) if root else None
    if status is None:
        return head, root, "unknown-%d" % time.time_ns()
    digest = hashlib.sha256()
    non_test_dirty: list[tuple[bytes, bytes]] = []
    for item in status.split(b"\0"):
        if len(item) < 4:
            continue
        code = item[:2]
        raw_rel = item[3:]
        rel = raw_rel.decode("utf-8", "surrogateescape")
        if not _is_non_test_worktree_path(rel, root, gitdir, test_paths):
            continue
        non_test_dirty.append((code, raw_rel))
    non_test_dirty.sort()
    for code, raw_rel in non_test_dirty:
        digest.update(code + b"\0" + raw_rel + b"\0")
        full = os.path.join(os.fsencode(root), raw_rel)
        try:
            info = os.lstat(full)
            if os.path.islink(full):
                digest.update(b"L:" + os.readlink(full) + b"\0")
            elif os.path.isfile(full) and info.st_size <= 1 << 20:
                with open(full, "rb") as f:
                    digest.update(b"F:" + hashlib.sha256(f.read()).digest() + b"\0")
            else:
                digest.update(b"M:%d:%d\0" % (info.st_size, info.st_mtime_ns))
        except OSError:
            digest.update(b"X\0")
    return head, root, digest.hexdigest()


def _committed_non_test_changed(
    root: str, old_head: str, new_head: str, gitdir: str | None, test_paths: list[str] | None
) -> bool:
    if not root or not new_head or old_head == new_head:
        return False
    if not old_head:
        out = _git(root, "-c", "core.quotePath=false", "ls-tree", "-r", "-z", "--name-only", new_head)
    else:
        out = _git(root, "-c", "core.quotePath=false", "diff", *NAME_FLAGS, old_head, new_head)
    if out is None:
        return True
    for raw in out.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8", "surrogateescape")
        if _is_non_test_worktree_path(rel, root, gitdir, test_paths):
            return True
    return False


def _count_red(st: dict, gitdir: str, cwd: str, test_paths: list[str] | None, seen: str) -> dict:
    """Count a red test run: {baseline, counted, breaker}, the last when this one tripped it.

    The first red is free: it is the failing test one starts from. After it every red where a file that is no test has
    changed counts. The first of them trips a directive (`neon_test_stall`), and the second one a block. `seen` is the
    commit that this work is on.
    """
    tests, found = st["tests"], {"baseline": False, "counted": False, "breaker": None}
    head, root, fp = _non_test_worktree_fingerprint(cwd, gitdir, test_paths)
    tests["tree"] = None  # something fails, whatever has passed on it before
    if tests["fp"] is None:
        # The failing test that the next step starts from. It says nothing against the last one, so `last` stays what it
        # was.
        found["baseline"] = True
        tests.update(reds=0, head=head, fp=fp)
        return found
    tests["last"] = "red"
    if tests["fp"] == fp and not _committed_non_test_changed(root, tests.get("head") or "", head, gitdir, test_paths):
        return found
    found["counted"] = True
    tests.update(reds=tests["reds"] + 1, head=head, fp=fp)
    reds, old = tests["reds"], st["breaker"]
    level = "block" if reds >= RED_BLOCK else "directive" if reds >= RED_DIRECTIVE else ""
    if level and (old is None or LEVEL_RANK[old["level"]] < LEVEL_RANK[level]):
        rule, reason = "neon_test_stall", "tests still red after %d fixes" % reds
        found["breaker"] = trip(st, rule, route(st, rule), level, reason, head_sha=seen, where=gitdir)
    return found
