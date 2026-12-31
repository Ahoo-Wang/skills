from __future__ import annotations
# What holds for a repository: what its target branch declares, and besides what the user has set for it on this computer, in
# repos.json. The target comes first, and whoever changes either of the two ends what was proved under the old rules. When neither
# names a gate, the usual way to test the repository is looked for in the files of the target.

import os
import re
from typing import NamedTuple

from ahoo_swarm import config, gitio
from ahoo_swarm.base import canonical, parse_json, sha256

PLAIN = ("100644", "100755")
MAKEFILES = ("GNUmakefile", "makefile", "Makefile")  # in the order in which GNU make looks for them
# What a lock file says about who runs the scripts of a package.json. Without one it is npm.
RUNNERS = (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lock", "bun"), ("bun.lockb", "bun"))
NODE = {"npm": ["npm", "test"], "pnpm": ["pnpm", "test"], "yarn": ["yarn", "test"], "bun": ["bun", "run", "test"]}
PYTEST = ["python3", "-B", "-m", "pytest", "-p", "no:cacheprovider"]  # it must leave nothing in the tree that it tests
PYTEST_INI = ("pytest.ini", ".pytest.ini")
# A table or a section by which a file that has other uses too says that pytest is run here.
PYTEST_TABLES = (("pyproject.toml", rb"(?m)^\[tool\.pytest\b"), ("tox.ini", rb"(?m)^\[pytest\]"), ("setup.cfg", rb"(?m)^\[tool:pytest\]"))


class Effective(NamedTuple):
    oid: str | None  # the blob of the target, "user:<sha256>" when repos.json has a say in the gates, or "auto:<sha256>" when they were found
    gates: dict  # id: gate, with every default filled in
    local: frozenset  # the ids that come from repos.json, or were found, and that the target does not declare itself
    shadowed: tuple  # the ids of repos.json that the target declares too: there its own gate counts
    high_risk_paths: list
    policy: str | None  # "ci_only" when the gates of CI are to do, or None
    require_architect_for: dict | None


def place() -> str:
    return os.path.join(config.config_dir(), "repos.json")


def merge(declared: config.RepoConfig, own: dict) -> Effective:
    """What the target declares, with what the user adds to it: `own` is the entry of the repository in repos.json."""
    given = {name: dict(config.GATE, **gate) for name, gate in own.get("gates", {}).items()}
    local = {name: gate for name, gate in given.items() if name not in declared.gates}
    policy, oid = own.get("gates_policy"), declared.oid
    if local or policy:
        oid = "user:" + sha256(canonical([declared.oid, local, policy]))
    return Effective(
        oid, {**declared.gates, **local}, frozenset(local), tuple(sorted(set(given) - set(local))),
        list(dict.fromkeys([*declared.high_risk_paths, *own.get("high_risk_paths", [])])), policy, declared.require_architect_for,
    )


def _makes_test(text: bytes) -> bool:
    """Whether a Makefile has a target `test`. A recipe begins with a tab, `#` begins a comment, and `:=` sets a variable."""
    for row in text.decode("utf-8", "replace").splitlines():
        clean = row.partition("#")[0]
        head, colon, rest = clean.partition(":")
        if colon and not row.startswith("\t") and not rest.lstrip(":").startswith("=") and "=" not in head and "test" in head.split():
            return True
    return False


def _node(names: set, text: bytes) -> list | None:
    """The call of the script `test` of a package.json, unless there is none, or only the one that `npm init` puts there."""
    try:
        value = parse_json(text)
    except ValueError:
        return None
    scripts = value.get("scripts") if isinstance(value, dict) else None
    script = scripts.get("test") if isinstance(scripts, dict) else None
    if not isinstance(script, str) or not script.strip() or "no test specified" in script:
        return None
    named = re.match(r"(npm|pnpm|yarn|bun)@", str(value.get("packageManager") or ""))
    return NODE[named.group(1) if named else next((runner for lock, runner in RUNNERS if lock in names), "npm")]


def discover(names: set, read) -> dict:
    """{id: argv}: how a repository is tested by the usual signs, from the names of the files at its root and what `read` gives for one.
    A Makefile with a target `test` is what its own people have put together from the rest, so it stands alone."""
    makefile = next((name for name in MAKEFILES if name in names), None)
    if makefile and _makes_test(read(makefile)):
        return {"make-test": ["make", "test"]}
    found = {"node-test": _node(names, read("package.json")) if "package.json" in names else None}
    has_pytest = not names.isdisjoint(PYTEST_INI) or any(name in names and re.search(table, read(name)) for name, table in PYTEST_TABLES)
    found["pytest"] = PYTEST if has_pytest else None
    found["go-test"] = ["go", "test", "./..."] if "go.mod" in names else None
    found["cargo-test"] = ["cargo", "test", *(["--locked"] if "Cargo.lock" in names else [])] if "Cargo.toml" in names else None
    return {name: argv for name, argv in found.items() if argv}


def _discovered(root: str, target_tip: str, known: Effective) -> Effective:
    """The same with the gates that the files of the target speak for. Never those of HEAD: a change must not say how it is tested."""
    rows = [row.split(b"\t", 1) for row in gitio.git(root, "ls-tree", "-z", "--full-tree", target_tip).split(b"\0")[:-1]]
    names = {gitio.text(path) for about, path in rows if about.decode("ascii").split()[0] in PLAIN}
    gates = {name: dict(config.GATE, argv=argv) for name, argv in discover(names, lambda name: gitio.base_file(root, target_tip, name)[1]).items()}
    return known._replace(oid="auto:" + sha256(canonical(gates)), gates=gates, local=frozenset(gates)) if gates else known


def load(root: str, target_tip: str, repo_id: str) -> Effective:
    """What holds for a change onto this commit of the target. Without a repos.json that is what the target declares."""
    declared = config.load_repo_config(gitio.base_file(root, target_tip, config.REPO_CONFIG))
    path = place()
    data = config._own_file(path)
    known = config._checked(data, "repos.schema.json", "config_invalid", path)["repos"] if data is not None else {}
    found = merge(declared, known.get(repo_id, {}))
    return found if found.gates or found.policy else _discovered(root, target_tip, found)
