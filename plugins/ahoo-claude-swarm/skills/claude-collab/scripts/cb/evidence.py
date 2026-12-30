"""Slice contracts, their gates, and the evidence that these have passed."""

from __future__ import annotations

import json
import os
import re
import sys
import time

from cb.core import CLI_LOCK_TIMEOUT, EX_ERROR, StateUnavailable, TIERS, UsageError, _Lock, _collab, _is_full_sha, _is_int
from cb.core import _is_synthetic, _list_names, _now, _read_text, _sanitize_text, _warn, atomic_write, atomic_write_json
from cb.core import sanitize_message_token, tier_rank
from cb.gitctx import _git, _git_env, _git_line, _has_replace_or_grafts, _has_shadowed_origin_ref, _head, _is_clean
from cb.gitctx import _replace_text, _resolve_ref, _shadow_text, norm_branch, resolve_git_context
from cb.commits import _add_head, _branches_of, _remote_name, _trunks, _work_commit
from cb.paths import _change_evidence, _slice_check
from cb.state import _event, _fresh_tests, _load_scopes, _log_event, _save_state
from cb.messages import format_breaker_directive
from cb.slices import NAME_FLAGS, _change_lines, _entry_rank, _forget_closing, _grade, _holding_slice, _in_force, _is_closed
from cb.slices import _live_slice, _needs_routing, _rank_of, load_slices
from cb.rounds import _close_breaker, _is_blocking
from cb.view import _breaker_info, _carry_base, _has_commit, _missing_contracts, _resolve_run, _run, _tree_in_base, _view
from cb.preflight import _cli_gitdir, _need_gitdir
from cb.hook_api import _count_red
from cb.approval import _scope_entry

# Exit codes of a gate that was killed, timed out or never began: red, but no word on the code.
NOT_RED_CODES = (124, 126, 127, 130, 137, 143)


def _contracts():
    """slice-check.py, which knows what a contract may hold."""
    module = _slice_check()
    if module is None:
        raise StateUnavailable("slice-check.py cannot be loaded")
    return module


def ship_slices(gitdir: str, run: dict) -> tuple[dict | None, list[dict], list[str], list[dict]]:
    """(the slice that a branch ships under, all slices of the branch, the names of the slice files nobody can read,
    the T3/T4 slices whose contract is gone).

    The first one is what still needs a run, else what is open before what is closed, and then the highest tier. A
    file that cannot be read may be a contract of this branch, so whoever ships has to stop at it, and at a contract
    that is gone. A closed slice whose reviewed commit the base has already is left out: nothing of it is shipped any
    more.
    """
    view = _view(gitdir, run, alias_fallback=True)
    st, branches, in_force, invalid_files = view["state"], view["branches"], view["in_force"], view["invalid_files"]
    missing_contracts = view["missing_contracts"]
    if st is None:
        return None, [], invalid_files, missing_contracts

    def order(s: dict) -> tuple:
        return _is_closed(st, s), -_rank_of(st, s), s["slice_id"] != st["current_slice"], -s["mtime_ns"], s["slice_id"]

    ordered = sorted(in_force, key=order)
    entries = [dict({k: s[k] for k in ("slice_id", "tier", "file")}, closed=_is_closed(st, s)) for s in ordered]
    holder = _holding_slice(st, in_force, branches)
    if holder is not None and holder["file"]:
        return holder, entries, invalid_files, missing_contracts
    return ordered[0] if ordered else None, entries, invalid_files, missing_contracts


def _gate_of_flag(module, text: str) -> dict:
    """--gate <id>=<command>, for a command that needs no shell."""
    gid, eq, command = text.partition("=")
    argv = module.split_command(command) if eq else None
    if argv is None:
        raise UsageError(
            "--gate takes <id>=<plain command>, without shell syntax or an open quote. Anything else goes into "
            '--gate-json \'{"id": "<id>", "argv": ["bash", "-c", "<script>"]}\''
        )
    return {"id": gid, "argv": argv}


def _gate_of_json(text: str) -> dict:
    try:
        gate = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise UsageError("--gate-json is no JSON: %s" % exc)
    if not isinstance(gate, dict):
        raise UsageError('--gate-json must be an object: {"id": "<id>", "argv": ["<program>", "<argument>"]}')
    return gate


def cmd_slice_init(args) -> int:
    gitdir, module = _need_gitdir(args), _contracts()
    ctx = resolve_git_context(args.cwd or os.getcwd())
    here = ctx["branch"] if ctx and ctx["git_common_dir"] == gitdir else ""
    row = {"slice_id": args.id, "tier": args.tier, "branch": norm_branch(args.branch) or here}
    if args.base_sha.strip():
        row["base_sha"] = args.base_sha.strip()
        if not _is_full_sha(row["base_sha"]):
            raise UsageError("--base-sha must be a full object id")
    if args.requires_architect:
        row["requires_architect"] = True
    for field, groups in (("allowed_paths", args.allowed), ("forbidden_paths", args.forbidden), ("test_paths", args.test_path)):
        row[field] = [p for group in groups for p in group]
    row["acceptance_gates"] = [_gate_of_flag(module, g) for g in args.gate] + [_gate_of_json(g) for g in args.gate_json]
    if TIERS.get(args.tier, 0) >= 3 and not row["acceptance_gates"]:
        raise UsageError("a %s slice needs at least one acceptance gate: pass --gate or --gate-json" % args.tier)
    try:
        module.check_contract(row, strict=True)
        for raw in row["allowed_paths"] + row["forbidden_paths"] + row["test_paths"]:
            module.norm_pattern(raw)
    except ValueError as exc:
        raise UsageError("invalid slice: %s" % exc)
    if args.tier == "T3-cross-file" and not args.requires_architect:
        if not any(map(_change_evidence().literal_prefix, row["allowed_paths"])):
            _warn(
                "WARNING: allowed_paths names no surface, so architect evidence cannot be read from it; "
                "pass --requires-architect or narrow the paths"
            )
    path = _collab(gitdir, "slices", args.id + ".json")
    with _Lock(gitdir, CLI_LOCK_TIMEOUT):
        if os.path.lexists(path) and not args.force:
            _warn("ERROR: slice exists: %s (pass --force to replace it)" % path)
            return EX_ERROR
        # Whatever a slice of this name was closed for, this contract is a new one. The state comes first: when only
        # that gets written, the old contract is open again, which hides nothing.
        for scope in _load_scopes(gitdir):
            st = scope["state"]
            if st is None or args.id not in st["slices"]:
                continue
            loaded_seq, entry = st["seq"], st["slices"][args.id]
            entry["closed"] = False
            # An earlier version has noted that commit down nowhere else.
            _add_head(st, entry.get("closed_head"), entry.get("closed_tree") or "", entry.get("closed_patch_id") or "", gitdir)
            _forget_closing(entry)
            for field in ("contract_sha256", "contract_waived", "inherited_from"):
                entry.pop(field, None)
            _save_state(scope["path"], st, loaded_seq)
        atomic_write_json(path, row)
    print("SLICE_CREATED %s" % path)
    _warn_overlap(gitdir, row, args.cwd or os.getcwd())
    return 0


def _warn_overlap(gitdir: str, row: dict, cwd: str) -> None:
    """Warn of each slice of another branch that may change what this new one may change as well. It holds nothing."""
    branch, prefix = norm_branch(row["branch"]), _change_evidence().literal_prefix

    def compiled(patterns: list) -> list:
        found = []
        for raw in patterns:
            try:
                found.append((raw, _contracts().CompiledPattern(raw, is_forbidden=False)))
            except ValueError:
                pass  # nobody can say what it means
        return found

    def holds(outer: str, inner: str) -> bool:
        return not outer or inner == outer or inner.startswith(outer + "/")

    def meet(a, b) -> bool:
        if a.has_glob and b.has_glob:
            return holds(prefix(a.pat), prefix(b.pat)) or holds(prefix(b.pat), prefix(a.pat))
        if a.has_glob or b.has_glob:
            wild, plain = (a, b) if a.has_glob else (b, a)
            return wild.matches(plain.pat) or holds(plain.pat, prefix(wild.pat))
        return holds(a.pat, b.pat) or holds(b.pat, a.pat)

    def is_merged(info: dict) -> bool:
        """Only by the commit that has closed it: a branch without any commit of its own looks merged as well."""
        st = _scope_entry(gitdir, "branch:" + info["branch"])["state"]
        sha = st["slices"][info["slice_id"]].get("closed_head") if st and _is_closed(st, info) else None
        where, tip = _carry_base(run) if _is_full_sha(sha) else ("", "")
        return bool(tip) and (_has_commit(run, where, tip, sha) or _tree_in_base(run, where, tip, sha))

    def shown(pattern: str) -> str:
        return re.sub(r"[^A-Za-z0-9_./@+*?\[\]-]+", "_", pattern)[:80]

    run, own = _run_on(gitdir, branch, cwd), compiled(row["allowed_paths"])
    for info in load_slices(gitdir)[0]:
        if info["slice_id"] == row["slice_id"] or info["branch"] in ("", branch):
            continue
        pairs = [(x, y) for x, a in own for y, b in compiled(info["allowed_paths"]) if meet(a, b)]
        if not pairs or not _resolve_ref(gitdir, "refs/heads/" + info["branch"]) or is_merged(info):
            continue
        names = tuple(map(sanitize_message_token, (row["slice_id"], info["slice_id"], info["branch"])))
        paths = ", ".join("%s and %s" % (shown(x), shown(y)) for x, y in pairs[:5])
        _warn("WARNING: slice %s overlaps slice %s of branch %s: %s" % (*names, paths))


def _run_on(gitdir: str, branch: str, cwd: str) -> dict:
    """A question about `branch`, which is looked at in `cwd` when it is checked out there."""
    ctx = resolve_git_context(cwd)
    here = ctx is not None and ctx["git_common_dir"] == os.path.realpath(gitdir) and ctx["branch"] == branch
    run = _run(branch, cwd=cwd if here else "")
    run["gitdir"] = os.path.realpath(gitdir)
    return run


def _slice_data_and_gates(path: str) -> tuple[dict, list[dict]]:
    """(content, gates) of a slice file; raises OSError or ValueError."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("root must be a JSON object")
    return data, _contracts().parse_gates(data)


def _evidence_path(gitdir: str, tree: str, gate_id: str, cmd_sha256: str, suffix: str = ".json") -> str:
    """Where the evidence of a gate is. Two slices may use one id for two commands, so the command is in the name."""
    return _collab(gitdir, "evidence", "%s-%s-%s%s" % (tree, gate_id, cmd_sha256[:12], suffix))


def _merged_tree(cwd: str, base: str) -> str:
    """The tree that HEAD gives when it is merged into `base`, or "" when that does not go without a conflict."""
    if not base or base.startswith("-"):
        return ""
    return _git_line(cwd, "merge-tree", "--write-tree", _remote_name(base), "HEAD").split("\n")[0]


def _touches_same_files(cwd: str, base: str) -> bool:
    """Whether HEAD and `base` have both changed some file since they parted. True as well when git cannot tell."""
    base = _remote_name(base)
    fork = _git_line(cwd, "merge-base", base, "HEAD")
    names = [_git(cwd, "diff", *NAME_FLAGS, fork, tip) if fork else None for tip in (base, "HEAD")]
    if None in names:
        return True
    theirs, ours = (set(n.split(b"\0")) - {b""} for n in names)
    return bool(theirs & ours)


def _inspect_tree_evidence(gitdir: str, tree: str, gate_id: str, digest: str, slice_id: str) -> str:
    """What is known of a gate command on a tree: pass, failed, stale_command (only of another command) or missing."""

    def read(path: str) -> dict:
        try:
            row = json.loads(_read_text(path) or "null")
        except (ValueError, RecursionError):
            row = None
        return row if isinstance(row, dict) and row.get("tree") == tree and row.get("gate_id") == gate_id else {}

    exact = _evidence_path(gitdir, tree, gate_id, digest)
    names = [n for n in _list_names(_collab(gitdir, "evidence"), ".json") if n.startswith("%s-%s-" % (tree, gate_id))]
    is_stale = False
    for path in [exact] + [_collab(gitdir, "evidence", n) for n in names]:
        row = read(path)
        if row and row.get("cmd_sha256") == digest:
            return "pass" if _is_int(row.get("exit_code")) and row["exit_code"] == 0 else "failed"
        # The gate of another slice may have the same id. That says nothing about this one.
        if row and (not slice_id or not row.get("slice_id") or row["slice_id"] == slice_id):
            is_stale = True
    return "stale_command" if is_stale else "missing"


def _why_no_evidence(gitdir: str, gate: dict, tree: str, merged: str, overlap: bool, slice_id: str = "") -> tuple[str, bool]:
    """(why a gate is not proven on `tree`, or on what its merge gives, or ""; whether the merge is what proves it).

    The merged tree has the first word: it is what the base branch will be, so what fails there does not ship. With
    `overlap` it has the only one.
    """
    digest, on_merged = _contracts().gate_digest(gate["argv"]), "missing"
    if merged and merged != tree:
        on_merged = _inspect_tree_evidence(gitdir, merged, gate["id"], digest, slice_id)
        if on_merged in ("pass", "failed"):
            return ("", True) if on_merged == "pass" else ("failed", False)
        if overlap:
            return "stale_command" if on_merged == "stale_command" else "needs_merged_tree", False
    on_head = _inspect_tree_evidence(gitdir, tree, gate["id"], digest, slice_id)
    if on_head in ("pass", "failed"):
        return "" if on_head == "pass" else "failed", False
    return "stale_command" if "stale_command" in (on_head, on_merged) else "missing", False


def _gates_to_prove(path: str, known: list[dict], missing: list, gateless: list) -> tuple[str, list[dict]]:
    """(slice id, gates) of a slice file. `known` are the slices of every scope.

    What is wrong with the file goes to `missing`, and a slice that may be one without gates to `gateless`.
    """
    name = os.path.basename(path)
    try:
        data, gates = _slice_data_and_gates(path)
    except (OSError, ValueError, RecursionError) as exc:
        _warn("ERROR: invalid slice file (%s): %s" % (path, exc))
        missing.append(("-", "invalid_slice", name))
        return name, []
    slice_id = data.get("slice_id")
    if not isinstance(slice_id, str) or not slice_id:
        slice_id = name[: -len(".json")] if name.endswith(".json") else name
    # A slice that names no tier is as strict as the highest one, and so is one that says null. What any scope has
    # locked it at counts as well.
    locked = max((_entry_rank(slices[slice_id]) for slices in known if slice_id in slices), default=0)
    if max(tier_rank(data.get("tier") or ""), locked) >= 3 and not gates:
        missing.append(("-", "missing_gates", slice_id))
    elif not gates:
        tests = next((s[slice_id]["test_paths"] for s in known if isinstance(s.get(slice_id, {}).get("test_paths"), list)), None)
        tests = data.get("test_paths") if tests is None else tests
        gateless.append((slice_id, tests if isinstance(tests, list) else None))
    return slice_id, gates


def cmd_evidence(args) -> int:
    """All gates of these slices have to have passed on the tree of HEAD, or on what its merge gives.

    When both sides have changed the same file, only the merged tree says how they get along. A T3/T4 slice without
    any gate is proven by nothing, and it stays one when its file names a lower tier by now. A change that is one across
    files by what it changes needs at least one gate as well, of whichever slice.
    """
    gitdir, cwd = _need_gitdir(args), args.cwd or os.getcwd()
    tree = _git_line(cwd, "rev-parse", "--verify", "--quiet", "HEAD^{tree}")
    if not tree:
        raise UsageError("no commit in %s" % cwd)
    disguise, shadow = _has_replace_or_grafts(gitdir), _has_shadowed_origin_ref(gitdir, args.base)
    if disguise or shadow:
        word, text = ("replace_or_grafts", _replace_text(disguise)) if disguise else ("shadowed_base_ref", _shadow_text(shadow))
        print("MISSING_GATE_EVIDENCE gate=- reason=%s tree=%s slice=-" % (word, tree))
        _warn("ERROR: %s: %s" % (word, _sanitize_text(text, 600)))
        return EX_ERROR
    if not args.base or args.base.startswith("-") or not _head(cwd, _remote_name(args.base) + "^{commit}"):
        raise UsageError("base %s does not resolve to a commit" % sanitize_message_token(args.base))
    merged = _merged_tree(cwd, args.base)
    if not merged:
        print("MISSING_GATE_EVIDENCE gate=- reason=merge_conflict tree=%s slice=-" % tree)
        return EX_ERROR
    overlap = merged != tree and _touches_same_files(cwd, args.base)
    known = [e["state"]["slices"] for e in _load_scopes(gitdir) if e["state"]]
    missing, gate_count, used_merged, gateless = [], 0, False, []
    for path in [p for group in args.slice_file for p in group]:
        slice_id, gates = _gates_to_prove(path, known, missing, gateless)
        for gate in gates:
            why, on_merged = _why_no_evidence(gitdir, gate, tree, merged, overlap, slice_id)
            gate_count, used_merged = gate_count + 1, used_merged or on_merged
            if why:
                missing.append((gate["id"], why, slice_id))
    if gateless and not gate_count:
        root, lines = _change_lines(cwd, args.base)
        for slice_id, tests in gateless if lines else []:
            files = _grade(lines, root, gitdir, tests)
            if files and _change_evidence().tier_floor(files, root)[0] >= 3:
                missing.append(("-", "missing_gates", slice_id))
    for gate_id, why, label in missing:
        about = (gate_id, why, merged if overlap else tree, sanitize_message_token(label))
        print("MISSING_GATE_EVIDENCE gate=%s reason=%s tree=%s slice=%s" % about)
    if missing:
        return EX_ERROR
    print("GATE_EVIDENCE_OK tree=%s" % tree)
    if args.report_status:
        print("GATES_STATUS %s" % ("none_declared" if not gate_count else "passed_merged" if used_merged else "passed_head"))
    return 0


def _cannot_run(command: list[str], exc: OSError) -> int:
    """The gate did not run, so it says nothing about the code."""
    _warn("ERROR: cannot run %s: %s" % (command[0], exc))
    return 127 if isinstance(exc, FileNotFoundError) else 126


def _show(data: bytes) -> bool:
    """Pass output on at once; False when nobody reads it any more."""
    try:
        while data:
            try:
                data = data[os.write(1, data) :]
            except BlockingIOError:
                time.sleep(0.01)
    except OSError:
        return False
    return True


class _GateSignal(BaseException):
    """A signal that ends this process came while a gate was prepared or ran."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class _GateSignals:
    """Turns the first SIGTERM, SIGHUP or SIGINT into a _GateSignal, so that what a gate has made is cleaned up.

    Every later one is only swallowed, and so is the first one once `cleaning` is set (`caught` tells): nothing may
    interrupt the cleanup. What is ignored already, as SIGHUP is under nohup, stays ignored.
    """

    def __init__(self) -> None:
        self.caught, self.cleaning, self.previous = 0, False, {}

    def _handle(self, signum: int, _frame) -> None:
        if self.caught:
            return
        self.caught = signum
        if not self.cleaning:
            raise _GateSignal(signum)

    def __enter__(self) -> "_GateSignals":
        import signal
        for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            if signal.getsignal(signum) != signal.SIG_IGN:
                self.previous[signum] = signal.signal(signum, self._handle)
        return self

    def __exit__(self, *_exc) -> None:
        import signal
        for signum, handler in self.previous.items():
            signal.signal(signum, signal.SIG_DFL if handler is None else handler)


def _end_group(child, signum: int) -> None:
    """End a command that leads a process group of its own, with all that it has started there."""
    import signal

    def send(sig: int) -> bool:
        try:
            os.killpg(child.pid, sig)
        except OSError:
            return False  # nobody is left
        return True

    send(signum)
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        child.poll()  # a leader that has ended counts as one of the group until somebody asks for its code
        if not send(0):
            break
        time.sleep(0.05)
    send(signal.SIGKILL)
    child.wait()


def _run_tailed(argv: list[str], cwd: str, timeout: float = 0.0) -> tuple[int, bytes | None]:
    """(exit code, output) of a command that runs without a shell; no output (None) when it did not run to its end.

    It writes to a file, which is shown as it grows. A daemon that it leaves behind would hold a pipe open for as
    long as it lives. A signal (see _GateSignals) or the `timeout` in seconds ends it and all that it has started.
    """
    import signal
    import subprocess
    import tempfile
    fd, log = tempfile.mkstemp(prefix="gate-", suffix=".log")
    child = None
    try:
        with os.fdopen(fd, "wb") as sink, open(log, "rb") as tail:
            try:
                child = subprocess.Popen(
                    argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=sink, stderr=subprocess.STDOUT, start_new_session=True
                )
            except OSError as exc:
                return _cannot_run(argv, exc), None
            deadline = time.monotonic() + timeout if timeout > 0 else None
            output, running, watched = [], True, True
            sys.stdout.flush()
            while running:
                try:
                    child.wait(timeout=0.2)
                    running = False
                except subprocess.TimeoutExpired:
                    pass
                late = running and deadline is not None and time.monotonic() >= deadline
                if late:
                    _end_group(child, signal.SIGTERM)
                output.append(tail.read())
                watched = watched and _show(output[-1])
                if late:
                    _warn("ERROR: %s was killed after %g seconds" % (argv[0], timeout))
                    return 124, None
        code = child.returncode
        return 128 - code if code < 0 else code, b"".join(output)
    except _GateSignal as exc:
        if child is not None:
            _end_group(child, exc.signum)
        return 128 + exc.signum, None
    finally:
        os.unlink(log)


def _add_worktree(root: str, where: str, commit: str) -> bool:
    """Check out `commit` in a new worktree, without the hooks of the repository; False when that fails.

    git runs in a process group of its own: a signal has to end the checkout that it starts as well, or that would go
    on writing while the worktree is removed.
    """
    import signal
    import subprocess
    command = ["git", "-C", root, "-c", "core.hooksPath=" + os.devnull, "worktree", "add", "-q", "--detach", where, commit]
    child = None
    try:
        child = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=_git_env(),
            start_new_session=True,
        )
        return child.wait(timeout=600) == 0
    except OSError:
        return False
    except subprocess.TimeoutExpired:
        _end_group(child, signal.SIGTERM)
        return False
    except _GateSignal as exc:
        if child is not None:
            _end_group(child, exc.signum)
        raise


def _find_gate(gitdir: str, args, cwd: str) -> tuple[dict, list[str]]:
    """(slice, argv) of --gate: in --slice-file, else in the slice that --slice names or the branch ships under."""
    run = _resolve_run(gitdir, args.branch, args.slice, args.slice_file, cwd)
    if run["slice_file"] is not None:
        found = run["slice_file"]
    elif args.slice:
        found = _live_slice(load_slices(gitdir)[0], {run["branch"]} if run["branch"] else set(), args.slice)
    else:
        found = ship_slices(gitdir, run)[0]
    if found is None:
        raise UsageError("no slice contract to take gate %s from; pass --slice <id>, or write one with slice-init" % args.gate)
    try:
        gates = {g["id"]: g["argv"] for g in _slice_data_and_gates(found["file"])[1]}
    except (OSError, ValueError, RecursionError) as exc:
        raise UsageError("invalid slice file (%s): %s" % (found["file"], exc))
    if args.gate not in gates:
        names = ", ".join(gates) or "none"
        raise UsageError("slice %s has no gate %s; it has: %s" % (found["slice_id"], args.gate, names))
    return found, gates[args.gate]


def _run_gate(gitdir: str, args, cwd: str) -> tuple[int, bool, str]:
    """(exit code, whether it ran, the tree that it was proven on or "") of an acceptance gate.

    A gate runs at the root of the worktree. What it says is evidence only when nothing but the commit was there
    to help, and when the commit was still there afterwards. With --merged it runs in a worktree of its own, on what
    a merge into --base gives. That worktree is removed also when a signal ends the gate.
    """
    import hashlib
    import shutil
    import tempfile
    ctx = resolve_git_context(cwd)
    if ctx is None or ctx["git_common_dir"] != gitdir:
        raise UsageError("%s is no worktree of this repository" % cwd)
    found, argv = _find_gate(gitdir, args, cwd)
    root = ctx["worktree_root"]
    head, tree = _head(root), _head(root, "HEAD^{tree}")
    if not head:
        raise UsageError("no commit in %s" % root)
    bases = [args.base] if args.base else _trunks(ctx["branch"])
    merged = next((t for t in (_merged_tree(root, base) for base in bases) if t), "")
    clean, where, commit, place = _is_clean(root), root, head, ""
    signals = _GateSignals()
    try:
        with signals:
            try:
                if args.merged:
                    base = _head(root, _remote_name(args.base) + "^{commit}") if merged else ""
                    if not base:
                        raise UsageError("HEAD does not merge cleanly into %s" % sanitize_message_token(args.base))
                    identity = ("-c", "user.name=gate", "-c", "user.email=gate@local")
                    parents = ("-p", base, "-p", head)
                    commit = _git_line(root, *identity, "commit-tree", merged, *parents, "-m", "merged tree under test")
                    place = os.path.realpath(tempfile.mkdtemp(prefix="gate-merged-"))
                    where, tree = os.path.join(place, "tree"), merged
                    if not commit or not _add_worktree(root, where, commit):
                        raise StateUnavailable("cannot check out the merged tree in %s" % where)
                    clean = clean and _is_clean(where)
                code, output = _run_tailed(argv, where, args.timeout)
                untouched = _is_clean(where, untracked=False) and _head(where) == commit and _head(root) == head
            finally:
                signals.cleaning = True
                if place:
                    # Not `git worktree prune`: that forgets every worktree which is out of reach at the moment. Forced
                    # twice, because git locks a worktree until it is checked out, which a signal may have cut short.
                    remove = ("worktree", "remove", "--force", "--force", os.path.join(place, "tree"))
                    removed = _git(root, *remove)
                    shutil.rmtree(place, ignore_errors=True)
                    if removed is None:
                        _git(root, *remove)
    except _GateSignal as exc:
        return 128 + exc.signum, False, ""
    if signals.caught:
        return 128 + signals.caught, False, ""
    if output is None:
        return code, False, ""
    if _is_synthetic():
        return code, True, ""
    if not clean or not untouched:
        _warn("GATE_EVIDENCE_SKIPPED gate=%s reason=dirty_tree" % args.gate)
        return code, True, ""
    cmd_sha = _contracts().gate_digest(argv)
    row = {
        "schema": 1, "tree": tree, "merge_tree": merged or None, "gate_id": args.gate,
        "cmd_sha256": cmd_sha, "exit_code": code, "log_sha256": hashlib.sha256(output).hexdigest(),
        "ts": _now(), "branch": found["branch"] or ctx["branch"], "slice_id": found["slice_id"],
    }
    try:
        atomic_write(_evidence_path(gitdir, tree, args.gate, cmd_sha, ".log"), output, mode=0o600)
        atomic_write_json(_evidence_path(gitdir, tree, args.gate, cmd_sha), row, mode=0o600)
    except OSError as exc:
        _warn("GATE_EVIDENCE_SKIPPED gate=%s reason=not_writable: %s" % (args.gate, exc))
    return code, True, tree


def cmd_test(args) -> int:
    import subprocess
    cwd = args.cwd or os.getcwd()
    if not args.timeout >= 0:  # which no comparison with NaN is either
        raise UsageError("--timeout takes a number of seconds, or 0 for no limit")
    if args.gate:
        if args.command:
            raise UsageError("test --gate runs the command of the slice; leave out what follows --")
        if args.merged and not args.base:
            raise UsageError("--merged needs --base <branch>")
        gitdir = _need_gitdir(args)
        code, ran, tree = _run_gate(gitdir, args, cwd)
        return _count_test(args, gitdir, cwd, code, tree) if ran else code
    if args.merged or args.base or args.timeout:
        raise UsageError("--merged, --base and --timeout go with --gate")
    if not args.command:
        raise UsageError("test needs a command: circuit-breaker.py test -- CMD..., or test --gate ID")
    gitdir = _cli_gitdir(args)
    before = _head(cwd, "HEAD^{tree}") if gitdir and _is_clean(cwd) else ""
    try:
        code = subprocess.run(args.command, cwd=cwd).returncode
    except KeyboardInterrupt:
        return 130
    except OSError as exc:
        return _cannot_run(args.command, exc)
    code = 128 - code if code < 0 else code
    untouched = before and _is_clean(cwd, untracked=False) and _head(cwd, "HEAD^{tree}") == before
    return _count_test(args, gitdir, cwd, code, before if untouched else "")


def _count_test(args, gitdir: str, cwd: str, code: int, tree: str) -> int:
    """Tell the breaker what a gate said, and return its code. `tree` is what it ran on, "" when that was dirty.

    A red behind an implement run counts against that run, once the next one begins. What any other one counts for says
    _count_red().
    """
    if _is_synthetic():
        return code
    tripped = None
    # From here on nothing may change the exit code: the caller asked for that of the command.
    try:
        run = _resolve_run(gitdir, args.branch, args.slice, args.slice_file, cwd) if gitdir else _run()
        if not run["branch"] and not run["slice_id"]:
            _warn("WARNING: test result not recorded: unknown scope, pass --branch <branch>")
            return code
        with _Lock(gitdir, CLI_LOCK_TIMEOUT):
            view = _view(gitdir, run, alias_fallback=True)
            if view["state"] is None:
                raise StateUnavailable("breaker state of this scope is corrupt")
            st = json.loads(view["loaded"])
            events = [("test", "pass" if code == 0 else "red (exit %d)" % code, None)]
            if code == 0:
                st["tests"] = dict(_fresh_tests(), last="pass", head=_head(cwd) or None, tree=tree or None)
                st["implement"]["pending"] = None  # it is verified; st["fixes"] still waits for the review
                if not _is_blocking(st["breaker"]):
                    st["implement"]["stalls"] = 0
                    if st["breaker"] is not None:
                        events.append(("clear", "tests pass", st["breaker"]))
                        _close_breaker(st)
            else:
                if st["implement"]["pending"] is None and code not in NOT_RED_CODES:
                    tests = view["active"]["test_paths"] if view["active"] else None
                    tripped = _count_red(st, gitdir, cwd, tests, _work_commit(gitdir, cwd))["breaker"]
                    if tripped is not None:
                        events.append(("trip", tripped["reason"], tripped))
                st["tests"].update(last="red", tree=None)
            seen = _work_commit(gitdir, cwd)
            _add_head(st, seen, cwd=gitdir, own_branches=view["branches"])
            _save_state(view["path"], st, json.loads(view["loaded"])["seq"])
            for event, reason, breaker in events:
                _log_event(gitdir, _event(event, view["scope_key"], "cli:test", reason, breaker, st["seq"]))
        if tripped is not None:
            _warn(format_breaker_directive(_breaker_info(view["path"], view["scope_key"], tripped)))
    except (StateUnavailable, UsageError) as exc:
        _warn("WARNING: test result not recorded: %s" % exc)
    return code


def _scope_branches(st: dict, branch: str = "") -> set[str]:
    """The branches whose contracts `gate` looks at on `branch`: as in _view(), itself and the one that names the scope.

    An older name of the scope is none of them, so a contract that was moved there is missing.
    """
    name = norm_branch(branch)
    branches = {name} if name else set()
    if st["scope_key"].startswith("branch:"):
        branches.add(st["scope_key"][len("branch:") :])
    return branches


def _override_branches(gitdir: str, st: dict, scope_branch: str, cwd: str) -> set[str]:
    """_scope_branches() of the branch that --scope names, else of the one checked out in `cwd` if this scope is its.

    A --scope that names the scope itself says no more than none does: as in _view(), the checked-out alias counts too.
    """
    branch = norm_branch(scope_branch)
    scope_own = st["scope_key"][len("branch:") :] if st["scope_key"].startswith("branch:") else ""
    if not branch or branch == scope_own:
        ctx = resolve_git_context(cwd)
        if ctx and ctx["git_common_dir"] == os.path.realpath(gitdir) and ctx["branch"]:
            if ctx["branch"] in _branches_of(st) or not st["scope_key"].startswith("branch:"):
                branch = ctx["branch"]
    return _scope_branches(st, branch)


def _lacks_contract(st: dict, live: list[dict], slice_id: str, branches: set | None = None) -> bool:
    """Whether a T3/T4 slice of this scope has no slice file for `branches` any more, which nobody has waived yet."""
    entry, branches = st["slices"].get(slice_id), _scope_branches(st) if branches is None else branches
    if entry is None or _entry_rank(entry) < 3 or entry.get("contract_waived"):
        return False
    return not any(s["slice_id"] == slice_id and _in_force(st, s, branches) for s in live)


def _contract_to_waive(gitdir: str, st: dict, live: list[dict], slice_id: str, cwd: str, branches: set | None = None) -> str:
    """The slice whose missing contract an override means: the one that it names, else the first one; "" for none.

    Where a branch of this scope is checked out, git tells which contracts were only cleaned up after a merge.
    """
    branches = _scope_branches(st) if branches is None else branches
    wanted = [slice_id] if slice_id else sorted(st["slices"])
    lacking = [sid for sid in wanted if _lacks_contract(st, live, sid, branches)]
    ctx = resolve_git_context(cwd) if lacking and not slice_id else None
    if ctx and ctx["git_common_dir"] == os.path.realpath(gitdir) and ctx["branch"] in branches | _branches_of(st):
        in_force = [s for s in live if _in_force(st, s, branches)]
        missing = _missing_contracts(st, in_force, set(), _run(ctx["branch"], cwd=cwd), branches)
        lacking = [m["slice_id"] for m in missing]
    return lacking[0] if lacking else ""


def _scope_of_slice(gitdir: str, slice_id: str, entry: dict, cwd: str) -> dict:
    """Where the routing of a slice is checked, and so has to be waived: in the scope of the branch it is worked on.

    `entry` is that of `slice:<id>`, which holds breakers of the slice, but seldom the slice itself. When no scope waits
    for a run of it, it is the scope that misses its contract, as `gate` in `cwd` sees it.
    """

    def lacking(e: dict) -> bool:
        st = e["state"]
        return st is not None and _lacks_contract(st, slices, slice_id, _override_branches(gitdir, st, "", cwd))

    def unrouted(e: dict) -> bool:
        return e["state"] is not None and _needs_routing(e["state"], slice_id)

    if unrouted(entry):
        return entry
    slices, scopes = load_slices(gitdir)[0], _load_scopes(gitdir)
    live = [s for s in slices if s["slice_id"] == slice_id and s["branch"]]
    named = _scope_entry(gitdir, "branch:" + max(live, key=lambda s: s["mtime_ns"])["branch"]) if live else entry
    if unrouted(named):
        return named
    # Before its file was deleted or moved to `named`.
    touched = [e for e in scopes if unrouted(e)]
    if not touched:
        touched = [e for e in scopes if lacking(e)]
    return max(touched, key=lambda e: e["state"]["updated_at"] or "") if touched else named
