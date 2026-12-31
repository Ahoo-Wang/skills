from __future__ import annotations
# What holds for a repository: what its target branch declares, and besides what the user has set for it on this computer, in
# repos.json. The target comes first, and whoever changes either of the two ends what was proved under the old rules.

import os
from typing import NamedTuple

from ahoo_swarm import config, gitio
from ahoo_swarm.base import canonical, sha256


class Effective(NamedTuple):
    oid: str | None  # the blob of the target, or "user:<sha256>" when repos.json has a say in the gates
    gates: dict  # id: gate, with every default filled in
    local: frozenset  # the ids that come from repos.json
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


def load(root: str, target_tip: str, repo_id: str) -> Effective:
    """What holds for a change onto this commit of the target. Without a repos.json that is what the target declares."""
    declared = config.load_repo_config(gitio.base_file(root, target_tip, config.REPO_CONFIG))
    path = place()
    data = config._own_file(path)
    known = config._checked(data, "repos.schema.json", "config_invalid", path)["repos"] if data is not None else {}
    return merge(declared, known.get(repo_id, {}))
