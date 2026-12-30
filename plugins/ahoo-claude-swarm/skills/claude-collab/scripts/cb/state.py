"""The state files of the scopes and of the repository, and the events of every transition."""

from __future__ import annotations

import json
import os
import re

from cb.core import ACTION_RANK, LEVEL_RANK, PLUGIN_ROOT, SCHEMA, StateUnavailable, _breakers_dir, _collab, _is_int
from cb.core import _is_synthetic, _list_names, _now, _read_text, _warn, atomic_write_json


def _activity_names(git_common_dir: str) -> list[str]:
    """What lies in `collab/`.

    A directory that is there and that nobody can read is no empty one: it stands for activity itself.
    """
    try:
        names = os.listdir(os.path.join(git_common_dir, "collab"))
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError:
        return ["<unreadable>"]
    return sorted(name for name in names if not name.startswith("."))


def has_swarm_state(git_common_dir: str) -> bool:
    """Whether this repository takes part in the collaboration at all (cheap first question of a hook)."""
    return bool(_activity_names(git_common_dir))


def swarm_active(git_common_dir: str, own_run: str = "") -> bool:
    """has_swarm_state(), but for the output directory of the run that asks: it alone is no collaboration yet."""
    collab = os.path.join(git_common_dir, "collab")
    for name in _activity_names(git_common_dir):
        if name != "runs" or not own_run:
            return True
        runs = os.path.join(collab, name)
        if any(os.path.realpath(os.path.join(runs, n)) != os.path.realpath(own_run) for n in _list_names(runs)):
            return True
    return False


def _repo_path(gitdir: str) -> str:
    return os.path.join(_breakers_dir(gitdir), "_repo.json")


def _scope_file_name(scope_key: str) -> str:
    import hashlib
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", scope_key).strip("-.")[:60]
    return "%s-%s.json" % (slug, hashlib.sha256(scope_key.encode("utf-8", "surrogateescape")).hexdigest()[:12])


def scope_path(gitdir: str, scope_key: str) -> str:
    return os.path.join(_breakers_dir(gitdir), _scope_file_name(scope_key))


def _fresh_implement() -> dict:
    return {"pending": None, "fix_ok": False, "stalls": 0}


def _fresh_fixes() -> dict:
    """Fix runs in a row whose review was blocked again. A gate that passes says nothing against these."""
    return {"unreviewed": False, "blocked": 0}


def _fresh_tests() -> dict:
    """`head` and `tree`: the commit that passed, and the tree that did when nothing uncommitted was there to help.

    While reds are counted (`fp` is set), `head` is the commit of the last one that counted.
    """
    return {"last": None, "reds": 0, "head": None, "tree": None, "fp": None}


def _new_scope_state(scope_key: str) -> dict:
    return {
        "schema": SCHEMA,
        "scope_key": scope_key,
        "aliases": [scope_key],
        "seq": 0,
        "cycle_id": 1,
        "reset_seq": 0,  # how many of the cycles an implement or architect run has begun, and no review
        "implement": _fresh_implement(),
        "continuation": None,  # {count, session_id, status, ts}: implement runs in a row that were only cut short
        "implemented": None,  # {head, files: {path: changed lines}}: the change when an implement run last finished
        "fixes": _fresh_fixes(),
        "rounds": [],
        "tests": _fresh_tests(),
        "slices": {},
        "current_slice": None,
        "findings_ledger": {},  # every blocking finding of this change, until a reviewer has accounted for it
        "review_log": [],  # the newest reviews, whatever cycle they belong to: `approval` reads it
        "session_roles": {},  # the role that each session began with
        # The newest commits that this work was seen on, the last one last: {sha, tree, patch_id, first_seen_ns} or its sha.
        "heads": [],
        "lineage": _fresh_lineage(),
        "waivers": [],  # what the user has decided about one tree or patch: override --fresh and --critic
        "breaker": None,
        "updated_at": None,
    }


def _fresh_lineage() -> dict:
    """How many subjects were reviewed, and what the code was reworked for first, since a fresh review approved it.

    Such a review leaves `reset_base_sha`, where the change began that it has seen, and what it has ended in
    `prev_rounds` and `prev_rework`: they count again for whoever ships more than that, see _lineage_for().
    """
    return {"rounds": 0, "rework": None}


def _reset_lineage(lineage: dict, base_sha: str) -> dict:
    """The lineage behind a fresh review that approves all of a change which begins at `base_sha`."""
    return {
        "rounds": 0, "rework": None, "reset_base_sha": base_sha,
        "prev_rework": lineage.get("rework") or lineage.get("prev_rework"),
        "prev_rounds": lineage.get("rounds", 0) + lineage.get("prev_rounds", 0),
    }


def _lineage_for(lineage: dict, is_whole) -> dict:
    """The lineage as it counts for a change, of which `is_whole` tells whether a review from a commit on has seen it all."""
    if not lineage.get("reset_base_sha") or is_whole(lineage["reset_base_sha"]):
        return lineage
    return {
        "rounds": lineage.get("rounds", 0) + lineage.get("prev_rounds", 0),
        "rework": lineage.get("rework") or lineage.get("prev_rework"),
    }


def _new_repo_state() -> dict:
    return {"schema": SCHEMA, "scope_key": "repo", "seq": 0, "breaker": None, "updated_at": None}


def _need(ok: bool, what: str) -> None:
    if not ok:
        raise ValueError("malformed field: " + what)


def _is_row(row, *fields: str) -> bool:
    """Whether a row is an object that has a text in each of these fields."""
    return isinstance(row, dict) and all(isinstance(row.get(f), str) for f in fields)


def _check_breaker(br) -> None:
    if br is None:
        return
    _need(isinstance(br, dict), "breaker")
    _need(br.get("level") in LEVEL_RANK and br.get("required_action") in ACTION_RANK, "breaker level or action")
    _need(_is_int(br.get("trip_seq")), "breaker trip_seq")


def _check_work(st: dict, template: dict) -> None:
    """The names, counters, slices and runs of a scope."""
    _need(_is_int(st["cycle_id"]) and _is_int(st["reset_seq"]), "cycle_id or reset_seq")
    _need(isinstance(st["aliases"], list) and all(isinstance(a, str) for a in st["aliases"]), "aliases")
    for field in ("implement", "fixes", "tests"):
        _need(isinstance(st[field], dict), field)
        st[field] = dict(template[field], **st[field])
    counters = (st["implement"]["stalls"], st["fixes"]["blocked"], st["tests"]["reds"])
    _need(all(_is_int(n) for n in counters), "counters")
    _need(isinstance(st["slices"], dict) and all(isinstance(s, dict) for s in st["slices"].values()), "slices")
    for asked in (s.get("arch_required") for s in st["slices"].values()):
        _need(asked is None or (isinstance(asked, list) and all(isinstance(r, str) for r in asked)), "arch_required")
    cut, built = st["continuation"], st["implemented"]
    _need(cut is None or (_is_row(cut, "session_id", "status", "ts") and _is_int(cut.get("count"))), "continuation")
    _need(
        built is None
        or (
            _is_row(built, "head") and isinstance(built.get("files"), dict)
            and all(lines is None or _is_int(lines) for lines in built["files"].values())
        ),
        "implemented",
    )


def _check_reviews(st: dict) -> None:
    """The findings, reviews, commits and waivers of a scope."""
    ledger, log, roles = st["findings_ledger"], st["review_log"], st["session_roles"]
    _need(isinstance(ledger, dict) and all(_is_row(e, "id", "sid", "status") for e in ledger.values()), "findings_ledger")
    _need(isinstance(log, list) and all(_is_row(row, "session_id", "ts") for row in log), "review_log")
    _need(isinstance(roles, dict) and all(isinstance(r, str) for r in roles.values()), "session_roles")
    _need(isinstance(st["rounds"], list), "rounds")
    for rnd in st["rounds"]:
        _need(isinstance(rnd, dict) and isinstance(rnd.get("reviews"), dict) and "subject" in rnd, "round")
        for review in rnd["reviews"].values():
            _need(isinstance(review, dict) and isinstance(review.get("blockers"), list), "review")
            _need(all(isinstance(b, dict) and "id" in b and "file" in b for b in review["blockers"]), "blockers")
            unchecked = review.get("not_checked_material")
            _need(unchecked is None or _is_int(unchecked), "not_checked_material")
    _need(isinstance(st["heads"], list) and all(isinstance(h, str) or _is_row(h, "sha") for h in st["heads"]), "heads")
    critics = st.get("adverse_critics", [])
    _need(isinstance(critics, list) and all(_is_row(c, "id", "head_sha") for c in critics), "adverse_critics")
    _need(isinstance(st["waivers"], list) and all(isinstance(w, dict) for w in st["waivers"]), "waivers")
    _need(isinstance(st["lineage"], dict), "lineage")
    st["lineage"] = dict(_fresh_lineage(), **st["lineage"])
    for rounds, rework in (("rounds", "rework"), ("prev_rounds", "prev_rework")):
        why = st["lineage"].get(rework)
        _need(_is_int(st["lineage"].get(rounds, 0)) and (why is None or isinstance(why, str)), "lineage")


def _checked_state(data, template: dict) -> dict:
    """Fill in what is missing, and raise ValueError on what this version cannot evaluate."""
    if not isinstance(data, dict):
        raise ValueError("root is not an object")
    if not _is_int(data.get("schema")) or data["schema"] != SCHEMA:
        raise ValueError("unsupported schema %r" % (data.get("schema"),))
    st = dict(template)
    st.update(data)
    for field in ("shell_writes", "dirty", "fork_heads"):  # of earlier versions, and gone with the next save
        st.pop(field, None)
    _need(isinstance(st["scope_key"], str) and _is_int(st["seq"]), "scope_key or seq")
    _check_breaker(st["breaker"])
    if "rounds" in template:
        # Without them nobody knows what is still open here, and to guess could let it go.
        _need("findings_ledger" in data and "lineage" in data, "findings_ledger or lineage")
        _check_work(st, template)
        _check_reviews(st)
    return st


def _load_entry(path: str, template: dict) -> dict:
    """{path, state, corrupt, scope_key}: `state` is None when the file is missing or corrupt."""
    entry = {"path": path, "state": None, "corrupt": None, "scope_key": template["scope_key"]}
    raw = b""
    try:
        with open(path, "rb") as f:
            raw = f.read()
        entry["state"] = _checked_state(json.loads(raw.decode("utf-8")), template)
        entry["scope_key"] = entry["state"]["scope_key"]
    except FileNotFoundError:
        pass
    except (OSError, ValueError, RecursionError) as exc:
        entry["corrupt"] = "%s" % (exc or type(exc).__name__)
        if template["scope_key"] != "repo":
            # Name the scope if the file still says which one it is; its name holds the hash to check that.
            m = re.search(r'"scope_key"\s*:\s*("(?:[^"\\]|\\.)*")', raw.decode("utf-8", "replace"))
            try:
                key = json.loads(m.group(1)) if m else ""
            except ValueError:
                key = ""
            name = os.path.basename(path)
            entry["scope_key"] = key if key and _scope_file_name(key) == name else "file:" + name
    return entry


def _load_repo(gitdir: str) -> dict:
    return _load_entry(_repo_path(gitdir), _new_repo_state())


def _load_scopes(gitdir: str) -> list[dict]:
    directory = _breakers_dir(gitdir)
    names = [n for n in _list_names(directory, ".json") if not n.startswith("_")]
    return [_load_entry(os.path.join(directory, n), _new_scope_state("")) for n in names]


def _entry_at(entries: list[dict], path: str) -> dict | None:
    return next((e for e in entries if e["path"] == path), None)


def _save_state(path: str, st: dict, loaded_seq: int) -> None:
    """Write one revision: `seq` grows by exactly one, which trip() may have done already."""
    if st["seq"] == loaded_seq:
        st["seq"] += 1
    st["updated_at"] = _now()
    try:
        atomic_write_json(path, st)
    except OSError as exc:
        raise StateUnavailable("cannot write breaker state: %s" % exc)


def _plugin_version() -> str:
    for rel in ("plugin.json", ".antigravity-plugin/plugin.json", ".claude-plugin/plugin.json", ".codex-plugin/plugin.json"):
        text = _read_text(os.path.join(PLUGIN_ROOT, rel))
        if text:
            try:
                return str(json.loads(text).get("version") or "unknown")
            except (ValueError, AttributeError):
                return "unknown"
    return "unknown"


def _repo_name(gitdir: str) -> str:
    return os.path.basename(os.path.dirname(gitdir.rstrip("/")))


def _redact_paths(text: str) -> str:
    text = re.sub(r"\S*[/\\]\S*", "<path>", text)
    return re.sub(r"[\w-]+(?:\.[\w-]+)*\.[A-Za-z][A-Za-z0-9]{0,9}\b", "<path>", text)


def _append_line(path: str, line: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o666)
    try:
        os.write(fd, line.encode("utf-8") + b"\n")
    finally:
        os.close(fd)


def _event(event: str, scope_key: str, actor: str, reason: str = "", info: dict | None = None, seq: int = 0) -> dict:
    info = info or {}
    return {
        "event": event, "scope_key": scope_key, "rule": info.get("rule"), "required_action": info.get("required_action"),
        "round": info.get("round") or 0, "seq": seq, "actor": actor, "reason": reason,
    }


def _is_temp_path(path: str) -> bool:
    """Whether a path lies in a directory for temporary files. The same as is_temp_path in telemetry.py."""
    import tempfile
    bases = ["/tmp", "/private/tmp", "/var/folders", "/private/var/folders", os.environ.get("TMPDIR") or ""]
    try:
        found = tempfile.gettempdir()
        if os.path.realpath(found) != os.path.realpath(os.getcwd()):  # its last resort, which is no such directory
            bases.append(found)
    except OSError:
        pass
    real = os.path.realpath(path)
    for base in (os.path.realpath(base) for base in bases if base):
        if real == base or real.startswith(base + os.sep):
            return True
    return False


def _mirror_dir(gitdir: str) -> str:
    """Where the events of all repositories go, or nothing: AHOO_SWARM_STATE_DIR as it is, also when it is empty, else HOME.

    A repository among temporary files is a test or a scratch copy, and has no business in the HOME of a user.
    """
    if "AHOO_SWARM_STATE_DIR" in os.environ:
        return os.environ["AHOO_SWARM_STATE_DIR"]
    home = os.environ.get("HOME") or ""
    if not home or (_is_temp_path(gitdir) and not _is_temp_path(home)):
        return ""
    return os.path.join(home, ".gemini/config/state/ahoo-claude-swarm")


def _log_event(gitdir: str, ev: dict, must: bool = False) -> None:
    """Append to the ledger of the repository, then mirror it, without paths, to the global one.

    Best effort, except with `must`: then a ledger that cannot be written raises StateUnavailable.
    A synthetic run leaves no event, except with `must`: that one is put on record here, and is mirrored nowhere.
    """
    is_synthetic = _is_synthetic()
    if is_synthetic and not must:
        return
    row = {
        "ts": _now(), "plugin_version": _plugin_version(), "repo": _repo_name(gitdir), "scope_key": ev["scope_key"],
        "event": ev["event"], "rule": ev["rule"], "required_action": ev["required_action"], "round": ev["round"],
        "seq": ev["seq"], "actor": ev["actor"], "reason": ev["reason"],
    }
    try:
        _append_line(_collab(gitdir, "telemetry", "breaker_events.jsonl"), json.dumps(row))
    except OSError as exc:
        if must:
            raise StateUnavailable("cannot write breaker telemetry: %s" % exc)
        _warn("WARNING: breaker event not logged: %s" % exc)
    state_dir = "" if is_synthetic else _mirror_dir(gitdir)
    if not state_dir:
        return
    row["reason"] = _redact_paths(row["reason"])
    if row["scope_key"].startswith("file:"):
        row["scope_key"] = "unknown"
    try:
        _append_line(os.path.join(state_dir, "breaker_events.jsonl"), json.dumps(row))
    except OSError:
        pass
