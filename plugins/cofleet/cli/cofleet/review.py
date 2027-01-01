from __future__ import annotations
# One review from the first check to its receipt: by a backend that is started here, or by the host, which takes a snapshot
# with it and brings back a report. Everything before the admission costs nothing and leaves nothing behind.

import functools
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field

from cofleet import backends, base, config, gitio, leak, policy, proc, repos, risk, schema, view, work_ops
from cofleet.backends import claude as _claude, codex_app_server as _codex  # noqa: F401  (enter themselves as backends)
from cofleet.base import CLI_DIR, PLUGIN_DIR, SwarmError, parse_json, say, sha256
from cofleet.receipts import (  # noqa: F401  (MODEL_NAMES is for whoever looks for it here)
    CLI_SLACK_NS, CLOSING_RULES, DISPUTE_PROMPT, MODEL_NAMES, OTHER_NAMES, Store, family_of, is_unsound, named_families, with_earlier_states,
)

HOST_SECONDS = 30 * 60
MAX_INPUT = 1024 * 1024
MAX_REPORT = 4 * 1024 * 1024
FENCED = re.compile(r"\A[^`]*```(?:json)?[ \t]*\n(.*?)\n```[^`]*\Z", re.DOTALL)
PROMPTS = os.path.join(PLUGIN_DIR, "skills", "cross-review", "prompts")


@dataclass
class Place:
    """Where a review happens, and what is known there."""

    repo: gitio.Repo
    store: Store
    config: dict
    subject: gitio.Subject | None = None
    situation: policy.Situation | None = None

    def learn(self, ledger) -> policy.Situation:
        """What is known about the change by these receipts."""
        now = self.situation
        now.receipts, now.states, now.corrupt = ledger.receipts, ledger.states, list(ledger.corrupt)  # a copy, as links are added to it
        about = [r for r in now.receipts if r["subject"] and policy.relates(r["subject"], now.subject, False, now.merged_commits)]
        now.delivered_ids = with_earlier_states(about, gitio.delivered(self.repo.root, now.subject, about), now.subject)
        now.design_links, now.design_cutoff = work_ops.load_designs(self.store, self.repo.root, now.receipts, now.subject)
        now.impl_links = work_ops.load_impl_links(self.store, now.corrupt)
        now.landed_ns = _landed_ns(self.repo, now)
        _compare(self.repo, now)  # another run may have become the one that counts since the first look
        return now


def _new_modules(repo: gitio.Repo, subject: gitio.Subject) -> frozenset:
    added = [c.path for c in subject.raw if c.status == "A" and risk.is_production(c.path)]
    if not added:
        return frozenset()
    base_units = {risk.unit_of(e.path) for e in gitio.list_tree(repo.root, subject.base) if risk.is_production(e.path)}
    return frozenset({risk.unit_of(p) for p in added} - base_units)


def _landed_ns(repo: gitio.Repo, situation: policy.Situation) -> dict:
    """{path: when the last receipt was written about work with it that the target has by now}, on whatever branch that was. Git is asked only
    for the files of `implement` runs of this checkout from before there were links: of any other one the branch is known."""
    wrote = {path for _, paths, is_linked in policy.Lineage(situation).runs_here() if not is_linked for path in paths}
    about = [(r, wrote.intersection(change["path"] for change in r["subject"]["changed"])) for r in situation.receipts if wrote and r["subject"]]
    landed = gitio.delivered(repo.root, situation.subject, [r for r, shared in about if shared])
    return {path: r["created_ns"] for r, shared in about if r["id"] in landed for path in shared}  # they stand in the order of their writing


def _delta_spans(repo: gitio.Repo, situation: policy.Situation) -> tuple:
    """({family: (id of the blind review that its delta run may build on, lines changed since)}, the families since whose review a binary file or a
    submodule has changed, wherever that lies). Production counts, and whatever a rule of risk.py or of the repository names. A family
    without such a review is in neither, and not in the first when what counts cannot be counted in lines: a submodule is one line wherever
    it lies. The two trees are compared: an amend may have left nothing else of the old state."""
    line, found, binaries = policy.Lineage(situation), {}, set()
    for family in policy.DELTA_EVIDENCE:
        anchor = line.blind_anchor(family)
        since = gitio.changes_between(repo.root, anchor["subject"]["head_tree"], situation.subject["head_tree"]) if anchor else None
        changes = since or ()
        modules = {c.path for c in changes if gitio.SUBMODULE in (c.old_mode, c.new_mode)}
        unlined = modules.union(c.path for c in changes if c.binary)
        counted = {c.path: c.added + c.deleted for c in changes if c.path in modules or risk.is_production(c.path)
                   or risk.is_ruled(c.path, situation.high_risk_paths)}
        if since is not None and unlined.isdisjoint(counted):
            found[family] = anchor["id"], sum(counted.values())
        binaries |= {family} if unlined else set()
    return found, frozenset(binaries)


def _target_moves(repo: gitio.Repo, situation: policy.Situation) -> dict:
    """{tip of the target at which the user let a gate of this tree go: the paths that have changed there since, None when nobody can tell}"""
    tips = {waiver["subject"]["target_tip"] for waiver in policy.Lineage(situation).waived("gates_missing")}
    return {tip: gitio.advanced(repo.root, tip, situation.subject["target_tip"]) for tip in tips}


def _past_merges(runs: list, now: dict) -> dict:
    """{id: (tip of the target, HEAD, tested tree)} of the runs on a merge, but for those on that of this very tree with the target as it is."""
    keys = ("head_tree", "merge_base", "target_tip")
    return {r["id"]: (r["subject"]["target_tip"], r["subject"]["head_sha"], r["body"]["tested_tree"]) for r in runs
            if r["body"]["scope"] == "merged" and any(r["subject"][key] != now[key] for key in keys)}


def _merge_diffs(repo: gitio.Repo, situation: policy.Situation) -> tuple:
    """({commit or tree: the paths in which the merge with the target as it is differs from it}, the ids of the runs on a merge that git does not
    come to any more). The first is for the target, for where this change began, for HEAD, and for what else a gate with `paths` has tested, whatever
    came of it. Only such a gate goes by these, and only once the target has moved or the gate ran on another tree of this work, which counts when
    the target declares it. A run of the second kind tells nothing, also when HEAD has the very tree that it tested."""
    line, now, scoped = policy.Lineage(situation), situation.subject, {name for name, gate in situation.gates.items() if "paths" in gate}
    tip, base = now["target_tip"], now["merge_base"]
    runs = [r for r in line.all if r["kind"] == "gate" and r["body"]["gate_id"] in scoped and r["body"]["tested_tree"]
            and (line.same_tree(r) or policy.gate_authority(situation, r["body"]["gate_id"]) == "base_config")]
    if not scoped or (tip == base and all(map(line.same_tree, runs))):
        return {}, frozenset()
    states = {tip, base, now["head_tree"], *(r["body"]["tested_tree"] for r in runs if r["body"]["scope"] == "head")}
    past, verified = _past_merges(runs, now), set()
    made = {then for then in set(past.values()) if gitio.attempt(repo.root, "merge-base", "--is-ancestor", then[0], tip)[0] == 0}
    diffs = gitio.merge_diffs(repo, tip, now["head_sha"], states, made, verified)
    return diffs, frozenset(name for name, then in past.items() if then not in verified)


def _outside_paths(reviews: list, now_paths: set) -> set:
    outside: set = set()
    for r in reviews:
        paths = {c["path"] for c in r["subject"]["changed"]}
        for _, finding in policy.blocking(r):
            if finding["file"] and (finding["file"] not in paths or finding["file"] not in now_paths):
                outside.add(finding["file"])
    return outside


def _tree_blobs(root: str, tree: str, paths: list) -> dict:
    """One `git ls-tree -z` lookup for `paths` in `tree`; empty when `tree` is gone."""
    code, out, _ = gitio.attempt(root, "ls-tree", "-z", tree, "--", *paths)
    if code != 0:
        return {}
    seen = {}
    for row in out.split(b"\0")[:-1]:
        head, _, rel = row.partition(b"\t")
        parts = head.decode("ascii", "replace").split()
        if len(parts) >= 3:
            seen[gitio.text(rel)] = (parts[2], parts[0])
    return {(tree, path): seen.get(path) for path in paths}


def _file_blobs(repo: gitio.Repo, situation: policy.Situation) -> dict:
    """{(head_tree, path): (oid, mode) | None} for disputed findings of this change on files outside a state; reuses prior lookups."""
    line = policy.Lineage(situation)
    if not any(policy.DISPUTE_PROMPT in (r["body"].get("input_sha256") or ()) for r in line.started):
        return situation.file_blobs
    now = situation.subject
    outside = _outside_paths(line.reviews, {c["path"] for c in now["changed"]})
    if not outside:
        return situation.file_blobs
    found = dict(situation.file_blobs)
    for tree in {now["head_tree"], *(r["subject"]["head_tree"] for r in line.reviews)}:
        need = sorted(path for path in outside if (tree, path) not in found)
        if need:
            found.update(_tree_blobs(repo.root, tree, need))
    return found


def _compare(repo: gitio.Repo, situation: policy.Situation) -> None:
    """Add what only git can tell of the states that the receipts are about. It holds for the receipts that are known now."""
    situation.delta_spans, situation.delta_binaries = _delta_spans(repo, situation)
    situation.target_moves = _target_moves(repo, situation)
    situation.merge_diffs, situation.excluded_runs = _merge_diffs(repo, situation)
    situation.file_blobs = _file_blobs(repo, situation)


def usual_target(repo: gitio.Repo) -> str | None:
    """The branch that a change goes to when nobody names another one."""
    try:
        return gitio.resolve_target(repo, None)[0]
    except SwarmError:
        return None


def recorded_target(repo: gitio.Repo, branch: str | None, receipts: list, head_sha: str | None = None) -> str | None:
    """Where a branch goes by its last receipt, when that is not the usual target and is still there. A lane that stands on another branch is so
    told by what was done for it, and nobody has to set anything. Once the target has that work, what comes next may go elsewhere, but a
    branch that has nothing beyond it is done there, and is no change for the usual target. Its tip is `head_sha`, or else HEAD. While a tag had
    the same name, its receipts have heads/ before it."""
    names = (branch, "heads/" + branch) if branch else ()
    last = next((r for r in reversed(receipts) if r["subject"] and r["subject"]["branch"] in names), None)
    ref = last["subject"]["target_ref"] if last else None
    if ref in (None, usual_target(repo)):
        return None
    tip = gitio.line(repo.root, "rev-parse", "--verify", "--quiet", "--end-of-options", ref + "^{commit}")
    is_open = bool(tip) and not gitio.delivered(repo.root, {"target_tip": tip}, [last])
    return ref if is_open or (tip and gitio.attempt(repo.root, "merge-base", "--is-ancestor", head_sha or "HEAD", tip)[0] == 0) else None


def _designs_of(root: str, links, known: list, now: dict) -> tuple:
    """What `work_ops.load_designs` gives, by links that were read together with the receipts. An error that came of reading them is raised here."""
    if isinstance(links, SwarmError):
        raise SwarmError(links.code, str(links))
    own = [r for r in known if r["subject"] and r["subject"]["branch"] == now["branch"]] if links and now["branch"] else []
    landed = gitio.delivered(root, now, own)
    return links, max((r["created_ns"] for r in own if r["id"] in landed), default=0)


def load_situation(repo: gitio.Repo, store: Store, settings: dict, subject: gitio.Subject, declared_risk: str | None = None, *, ledger=None,
                   links: tuple | None = None, design_links=None, worktree_id: str | None = None) -> policy.Situation:
    """Build a complete policy.Situation from target config, receipts, design links, and diff stats. Whoever has read the links with the `ledger`
    passes them on, and then the disk is not asked again: `links` are (those of `implement` runs, what is wrong with others), and `design_links`
    a list, or the SwarmError that came instead. An empty `worktree_id` is for a branch that no worktree has."""
    data = subject.data
    declared = repos.load(repo.root, data["target_tip"])
    loaded = ledger if ledger is not None else store.load()
    corrupt = list(loaded.corrupt)  # a copy, as the ledger may be that of other worktrees too
    if links is None:
        links = work_ops.load_impl_links(store, corrupt), []
    corrupt += links[1]
    merged = gitio.merged_in(repo.root, data["merge_base"], data["head_sha"])
    related = [r for r in loaded.receipts if r["subject"] is not None and policy.relates(r["subject"], data, False, merged)]
    landed = with_earlier_states(related, gitio.delivered(repo.root, data, related), data)
    designs, cutoff = (work_ops.load_designs(store, repo.root, loaded.receipts, data) if design_links is None
                       else _designs_of(repo.root, design_links, loaded.receipts, data))
    stats = gitio.risk_changes(repo, subject)
    host = settings["host"]
    req_arch = declared.require_architect_for
    new_mods = _new_modules(repo, subject) if req_arch and req_arch.get("new_module") else frozenset()
    default_ref = usual_target(repo)
    now = policy.Situation(
        subject=data, receipts=loaded.receipts, states=loaded.states, corrupt=corrupt,
        floor=risk.diff_risk_floor(stats, declared.high_risk_paths),
        declared=declared_risk, gates=declared.gates, config_oid=declared.oid,
        run_cap=settings["review"]["run_cap"], host_family=host["family"] if host["enabled"] else None,
        codex_enabled=settings["codex"]["enabled"] and proc.find_binary("codex") is not None,
        worktree_id=sha256(os.path.realpath(repo.root).encode("utf-8", "surrogateescape"))[:16] if worktree_id is None else worktree_id,
        delivered_ids=landed, high_risk_paths=tuple(declared.high_risk_paths), require_architect_for=req_arch, design_links=designs, design_cutoff=cutoff,
        impl_links=links[0], change_stats=stats, new_modules=new_mods,
        non_default_target=(default_ref or "") if default_ref != data["target_ref"] else None,
        recorded_target=recorded_target(repo, data["branch"], loaded.receipts, data["head_sha"]) if data["target_ref"] == usual_target(repo) else None,
        merged_commits=merged,
    )
    now.landed_ns = _landed_ns(repo, now)
    _compare(repo, now)
    return now


@dataclass
class Order:
    """What was asked for."""

    authors: list
    mode: str = "blind"
    backend: str = "claude"
    model: str | None = None
    effort: str | None = None
    effort_chosen: bool = True  # by the caller or in the settings; a default may be lowered by a model that has no such effort
    max_usd: float | None = None
    limits: tuple = (2700, config.IDLE_SECONDS)  # seconds in all, and without a word
    inputs: dict = field(default_factory=dict)  # name below inputs/: bytes
    is_dispute: bool = False  # a delta run that is asked whether the open findings are findings at all

    @property
    def template(self) -> str:
        """The prompt of the skill for this run, by its file."""
        return "dispute.md" if self.is_dispute else "delta.md" if self.mode == "delta" else "review.md"


@dataclass
class Done:
    outcome: str
    receipt: str
    body: dict
    coverage_gaps: int | None = None  # None as long as there is no report


def read_inputs(task: str | None, contract: str | None, attached: list, prompt: str | None) -> dict:
    """The files that go along, by the name that the reviewer finds them under."""
    named = [("task.md", task), ("contract.md", contract), ("prompt.md", prompt)]
    named += [("attach-%d/%s" % (number, os.path.basename(path)), path) for number, path in enumerate(attached, 1)]
    found = {}
    for name, path in (pair for pair in named if pair[1] is not None):
        try:
            with open(path, "rb") as handle:
                data = handle.read(MAX_INPUT + 1)
        except OSError as error:
            raise SwarmError("usage", "cannot read %s (%s)" % (path, error.strerror))
        if len(data) > MAX_INPUT or b"\0" in data:
            raise SwarmError("usage", "%s has to be a text of at most 1 MB" % path)
        found[name] = data
    return found


@functools.lru_cache(maxsize=None)  # an update of the plugin during a run must not part the words from what the receipt says of them
def _template(name: str) -> bytes:
    with open(os.path.join(PROMPTS, name), "rb") as handle:
        return handle.read()


def _prompt(order: Order) -> str:
    """The words of the skill, and after them only what the caller has added."""
    text = _template(order.template).decode("utf-8").rstrip("\n") + "\n"
    if order.backend == "codex":
        text += (
            "\n## Reading files with shell commands\n\n"
            "Read each changed patch whole with an unpiped `cat` or `nl` command; piped or redirected commands "
            "(such as `| head` or `| sed`) do not count as whole reads.\n"
        )
    others = [name for name in order.inputs if name != "prompt.md"]
    if others:
        text += "\n## What comes with it\n\n" + "".join("- `inputs/%s`\n" % name for name in others)
    if "prompt.md" in order.inputs:
        text += "\n## What the caller asks for besides\n\n" + order.inputs["prompt.md"].decode("utf-8", "replace") + "\n"
    return text


def _snapshot(place: Place, order: Order, root: str, run_id: str, prior: list) -> backends.ViewIndex:
    """Write the snapshot, and refuse it when a secret would leave with it."""
    exporter = view.Exporter(place.repo, place.subject, root)
    index = exporter.export(run_id, place.config["review"], order.inputs, prior)
    view.screen(root, [entry.path for entry in exporter.entries] + sorted(exporter.changed), exporter.changed)
    return index


def _started(place: Place, order: Order, index: backends.ViewIndex, risk: str, source: str, destination: str, seconds: int) -> dict:
    deadline = base.now_ns() + seconds * 10**9 + (CLI_SLACK_NS if source == "cli" else 0)
    digests = {name: sha256(data) for name, data in order.inputs.items()}
    if order.mode == "delta":  # the name of its prompt tells for good what it was asked, and so what its words are worth
        asked = DISPUTE_PROMPT if order.is_dispute else policy.DELTA_PROMPT
        digests.update({asked: sha256(_template(order.template)), CLOSING_RULES: sha256(CLOSING_RULES.encode("ascii"))})
    return {
        "source": source, "mode": order.mode, "backend": "host" if source == "host" else order.backend,
        "destination": destination, "authors": order.authors, "declared_risk": place.situation.declared or "routine",
        "effective_risk": risk, "requested_model": order.model, "requested_effort": order.effort, "timeout_sec": seconds,
        "deadline_ns": deadline, "view_path": index.root, "view_token_sha256": sha256(index.token.encode("ascii")),
        "input_sha256": digests, "prior_uids": list(index.prior_uids),
    }


def _admission(place: Place, body: dict):
    """The same checks once more below the lock: another run may have raised the risk by now. That Claude wrote at the change by `implement` is
    told by the branch, so the receipt says it too: the commit may be looked at under another name, or without one, next time."""
    def check(ledger):
        backend, is_dispute = body["backend"] if body["source"] == "cli" else None, DISPUTE_PROMPT in body["input_sha256"]
        body["effective_risk"] = policy.prelaunch(place.learn(ledger), body["source"], backend=backend, mode=body["mode"], is_dispute=is_dispute)
        if is_dispute and policy.Lineage(place.situation).disputed(body["backend"]).intersection(body["prior_uids"]):
            raise SwarmError("nothing_to_recheck", "another run has asked this reviewer about these findings on this very tree meanwhile")
        if "claude" in policy.Lineage(place.situation).authors - set(body["authors"]):
            body["authors"] = [*body["authors"], "claude"]
        if body["source"] == "cli":
            policy.check_not_revoked(ledger.receipts, body["backend"])

    return check


def _sweep_exports(known) -> None:
    """Delete the snapshots for which the host brought no report in time. The marker in each says whether it is that one."""
    for run in known.receipts:
        if run["kind"] == "started" and run["body"]["source"] == "host" and known.states[run["id"]] == "abandoned":
            view.discard(run["body"]["view_path"], run["id"])


# The report


def _repository_path(path: str, known: set) -> str:
    """A path as the repository has it, also when the reviewer gave the one in the snapshot."""
    path = path[2:] if path.startswith("./") else path
    inner = path.partition("/")[2] if path.startswith(("files/", "base/")) else path
    return inner if path not in known and inner in known else path


def _by_nfc(known: set) -> dict:
    """{the usual spelling: the changed files that have it in any normalization}"""
    found: dict = {}
    for path in known:
        found.setdefault(unicodedata.normalize("NFC", path), []).append(path)
    return found


def _meant(name: str, known: set, by_nfc: dict) -> set:
    """The changed files that a name may stand for: the one that is spelled just so, or else each that differs from it in normalization
    alone. Then nothing says either whether a files/ in front is that of the snapshot, so both readings count."""
    path = _repository_path(name, known)
    if path in known:
        return {path}
    inner = path.partition("/")[2] if path.startswith(("files/", "base/")) else path
    return {match for spelling in (path, inner) for match in by_nfc.get(unicodedata.normalize("NFC", spelling), ())}


def _file_of(name: str, known: set, by_nfc: dict) -> str:
    """The file of a finding as git spells it, or as it was given when it is none of the changed ones, or could be several."""
    meant = _meant(name, known, by_nfc)
    return meant.pop() if len(meant) == 1 else _repository_path(name, known)


def _blocks(finding: dict) -> bool:
    """Whether a finding holds the change. Only critical and high findings block; medium and minor are advisory."""
    return finding["severity"] in ("critical", "high")


def _add_redesign(findings: list, run_id: str, summary: str) -> None:
    """Without a finding nothing would remember it. None of the others blocks, so the last one makes room when no more fit."""
    taken, names = {finding["id"] for finding in findings}, ("redesign-%s-%d" % (run_id[2:10], n) for n in range(1, len(findings) + 2))
    del findings[schema.load("report.schema.json")["properties"]["findings"]["maxItems"] - 1:]
    findings.append({
        "id": next(name for name in names if name not in taken), "severity": "high", "evidence": "suspected", "file": "", "line": 0,
        "title": "The approach has to change", "counterexample": summary, "fix_guidance": "",
    })


def _settle_outcome(verdict: str, findings: list, holds: bool) -> str:
    """What is left to settle decides, and not the word of the reviewer. Without any finding nobody knows what they want, so it stays."""
    if verdict == "approved" and holds:
        return "changes_requested"
    return "approved" if verdict == "changes_requested" and findings and not holds else verdict


def settle(report: dict, run_id: str, prior_uids: tuple, paths: set, is_dispute: bool = False) -> tuple:
    """(outcome, report, finding_index): what a report of the right form comes to. SwarmError when it contradicts itself. In a dispute only a
    finding that was withdrawn is settled: nobody has changed the code, so nothing can be fixed."""
    by_nfc = _by_nfc(paths)
    findings = [dict(finding, file=_file_of(finding["file"], paths, by_nfc)) for finding in report["findings"]]
    if len({finding["id"] for finding in findings}) != len(findings):
        raise SwarmError("schema_invalid", "two findings have the same id")
    said = [entry["uid"] for entry in report["prior_dispositions"]]
    if sorted(said) != sorted(prior_uids):
        raise SwarmError("schema_invalid", "prior_dispositions has to name each finding of prior.json once, and no other")
    outcome, holds = report["verdict"], any(map(_blocks, findings))
    if outcome == "redesign_required" and not holds:
        _add_redesign(findings, run_id, report["summary"])
    unsettled = ("open", "fixed") if is_dispute else ("open",)
    outcome = _settle_outcome(outcome, findings, holds or any(entry["status"] in unsettled for entry in report["prior_dispositions"]))
    index = [{
        "uid": "f-" + sha256((run_id + "\0" + finding["id"]).encode("utf-8", "surrogatepass"))[:12], "id": finding["id"],
        "blocking": _blocks(finding),
    } for finding in findings]
    return outcome, dict(report, findings=findings), index


def _judge(problems: list, report: dict | None, run_id: str, prior_uids: tuple, paths: set, is_dispute: bool) -> tuple:
    """(outcome, report, finding_index) for the receipt. What was found counts, also when the run itself does not. What was
    found in another snapshot is only kept: nobody knows which code it is about."""
    index: list = []
    outcome = "invalid"
    if report is not None:
        try:
            outcome, report, index = settle(report, run_id, prior_uids, paths, is_dispute)
        except SwarmError as error:
            problems.append((error.code, str(error)))
            report = None
    if any(code == "token_mismatch" for code, _ in problems):
        index = []
    if problems:
        ending = base.CODES[problems[0][0]][0]
        outcome = "interrupted" if problems[0][0] == "interrupted" else {base.TIMEOUT: "timeout", base.BACKEND: "backend_failed"}.get(ending, "invalid")
    return outcome, report, index


def _paths(subject: dict) -> set:
    return {change["path"] for change in subject["changed"]}


def _finish(store: Store, subject: dict, body: dict, problems: list, check=None) -> Done:
    path = store.append("review", subject, body, check=check)
    if problems:
        raise SwarmError(problems[0][0], "; ".join("%s (%s)" % (text, code) for code, text in problems), receipt=path)
    # A guided run was told what to look for: it can find something, but its approval counts for nothing.
    recorded = body["mode"] == "guided" and body["outcome"] == "approved"
    done = Done("recorded" if recorded else body["outcome"], path, body, len(policy.gaps_of(body)))
    if done.outcome == "approved" and done.coverage_gaps:
        say("cofleet: warning: approved with %d material coverage gap(s); verify will hold until resolved or waived" % done.coverage_gaps)
    if body["mode"] == "delta" and is_unsound(body):
        say("cofleet: warning: REVIEW_UNSOUND: this run left out something material, so it closes no critical or high finding")
    return done


def _import_call(body: dict) -> str:
    """The command that brings the report back, ready for a shell but for who the critic is: as it stands it is refused, so that no
    family is taken for granted. The file lies in the view, and so goes away with that."""
    return shlex.join([
        os.path.abspath(sys.executable or "python3"), "-B", "-I", os.path.join(CLI_DIR, "cofleet.py"), "review", "--import-host-report",
        os.path.join(body["view_path"], "report.json"), "--run", body["run_id"], "--host-family", "<claude|gemini|openai>", "--host-model", "<model>",
    ])


def describe(done: Done) -> str:
    """A review for people."""
    body = done.body
    if done.outcome == "exported":
        return "run:      %s\nview:     %s\ndeadline: 30 minutes from now\nimport:   %s" % (body["run_id"], body["view_path"], _import_call(body))
    report, uids = body["report"], {entry["id"]: entry["uid"] for entry in body["finding_index"]}
    rows = ["%s by %s (%s, %s)" % (body["outcome"], body["observed_model"] or body["family"], body["mode"], body["source"]), report["summary"]]
    for finding in report["findings"]:
        rows.append("\n%s [%s, %s] %s:%d %s" % (
            uids[finding["id"]], finding["severity"], finding["evidence"], finding["file"] or "-", finding["line"], finding["title"]))
        rows += ["  fails: " + finding["counterexample"]] if finding["counterexample"] else []
        rows += ["  mend:  " + finding["fix_guidance"]] if finding["fix_guidance"] else []
    rows += ["not checked%s: %s (%s)" % (", material" if gap["material"] else "", gap["surface"], gap["reason"]) for gap in report["not_checked"]]
    if done.outcome == "recorded":
        rows.append("A guided run was told what to look for, so it approves nothing.")
    return "\n".join(rows)


# A backend that is started here


class _Log(proc.Log):
    """The events of a run, for a file. Says now and then that it still goes on."""

    def __init__(self, path: str):
        super().__init__(path)
        self.told = time.monotonic()

    def _add(self, chunk: bytes) -> None:
        super()._add(chunk)
        if time.monotonic() - self.told > 60:
            self.told = time.monotonic()
            say("cofleet: the review goes on (%d KB of events)" % (self.size // 1024))


def _ended(done: proc.Result, limits: tuple) -> list:
    """What the end of the process says about the run, before anything that it printed."""
    return {
        "timeout": [("timeout", "the review did not end within %d seconds" % limits[0])],
        "idle": [("idle_timeout", "nothing came from the reviewer for %d seconds" % limits[1])],
        "interrupted": [("interrupted", "the review was interrupted")],
    }.get(done.ended, [])


def _note_replacements(order: Order, backend, seen: backends.ReadResult, family: str) -> None:
    if family != backend.family:
        say("cofleet: warning: %s answered in place of a %s model, so what it found counts, but it gives no vote" % (seen.model, backend.family))
    if order.effort and seen.effort and seen.effort != order.effort and not order.effort_chosen:
        say("cofleet: note: the reviewer ran with effort %s, not with the default %s" % (seen.effort, order.effort))
    if backend.family == "claude" and any(code == "refused_by_model" for code, _ in seen.problems):
        say("cofleet: note: Claude refused this tree, which uses up no run; on high risk a blind review by Codex and one by the host may stand for it")


def _launch(place: Place, order: Order, backend, request: backends.RunRequest, spec, index: backends.ViewIndex, run_id: str) -> Done:
    log = _Log(place.store.log_path(run_id))
    if hasattr(backend, "stream_run"):
        done = backend.stream_run(spec, request, index, log, order.limits)
    else:
        done = proc.stream(spec.argv, spec.cwd, spec.env, log, order.limits[0], data=spec.stdin, idle_sec=order.limits[1])
    with open(log.path, "rb") as lines:
        seen = backend.read(lines, index, request)
    problems = _ended(done, order.limits) + seen.problems
    if done.exit not in (0, None) and not problems:
        problems.append(("api_error", "it exited with %d" % done.exit))
    if order.backend == "codex" and any(code == "isolation_violation" and "secret" in text for code, text in problems):
        with open(log.path, "wb") as handle:
            handle.write(b"[redacted: codex output contained a secret]\n")
    if problems and done.stderr:
        err_text = done.stderr[-2000:].decode("utf-8", "replace").strip()
        if order.backend == "codex" and leak.scan([("codex-stderr.txt", err_text.encode("utf-8", "replace"))]):
            err_text = "<redacted: stderr contained a secret>"
        say("cofleet: stderr: " + err_text)
    family = family_of(backend.family, seen.model)
    _note_replacements(order, backend, seen, family)
    outcome, report, findings = _judge(problems, seen.report, run_id, index.prior_uids, _paths(place.subject.data), order.is_dispute)
    return _finish(place.store, place.subject.data, {
        "run_id": run_id, "source": "cli", "mode": order.mode, "reviewed_from": place.subject.base, "outcome": outcome,
        "reasons": list(dict.fromkeys(code for code, _ in problems)), "family": family, "observed_model": seen.model,
        "observed_effort": seen.effort, "read_evidence": backend.read_evidence, "read_boundary": backend.read_boundary,
        "observed_reads": seen.reads, "coverage": seen.coverage, "report": report, "finding_index": findings, "cost_usd": seen.cost_usd,
        "usage": seen.usage, "duration_ms": done.duration_ms, "cleanup": done.cleanup, "log_path": log.path,
    }, problems)


def _advise(situation: policy.Situation) -> None:
    """What the caller should hear before a run begins, although it refuses none."""
    for note in filter(None, [*policy.oversized_notes(situation), policy.base_warning(situation)]):
        say("cofleet: warning: " + note)


def run(place: Place, order: Order) -> Done:
    """Have a backend review the change."""
    backend = backends.get(order.backend)
    if not place.config[order.backend].get("enabled", True):
        raise SwarmError("independent_reviewer_unavailable", "the settings say that %s does not review" % order.backend)
    _advise(place.situation)
    risk = policy.prelaunch(place.situation, "cli", backend=order.backend, mode=order.mode, is_dispute=order.is_dispute)
    policy.check_not_revoked(place.situation.receipts, order.backend)
    prior = policy.to_recheck(place.situation, "cli", order.backend, order.is_dispute) if order.mode == "delta" else []
    with tempfile.TemporaryDirectory(prefix="cofleet-probe-") as folder:
        backend.probe(folder)
    if gitio.dirt(place.repo.root):
        say("cofleet: note: the worktree is not clean; the review sees only what is committed")
    view.sweep()
    run_id = base.new_id("s")
    lease = view.Lease(run_id)
    try:
        index = _snapshot(place, order, lease.path, run_id, prior)
        request = backends.RunRequest(
            _prompt(order), index.root, schema.load("report.schema.json"), order.model, order.effort, order.max_usd,
            effort_chosen=order.effort_chosen,
        )
        spec = backend.launch(request)
        body = _started(place, order, index, risk, "cli", config.destination_for(order.backend, spec.env), order.limits[0])
        admitted = place.store.admit(run_id, place.subject.data, body, _admission(place, body))
        say("cofleet: run %s reviews %d files, risk %s" % (run_id, len(index.changed), body["effective_risk"]))
        try:
            return _launch(place, order, backend, request, spec, index, run_id)
        finally:
            admitted.release()
    finally:
        lease.release()


# The host as a reviewer


def _new_folder(path: str, repo: gitio.Repo) -> str:
    """A directory for an exported view, that is not there yet and lies outside of the repository."""
    parent, name = os.path.split(os.path.abspath(path))
    full = os.path.join(os.path.realpath(parent), name)
    if not os.path.isdir(parent) or os.path.lexists(full):
        raise SwarmError("usage", "%s has to be a new directory below one that is there" % path)
    if any(os.path.commonpath((full, place)) == place for place in repo):
        raise SwarmError("usage", "%s has to lie outside of the repository" % path)
    os.mkdir(full, 0o700)
    return full


def export(place: Place, order: Order, folder: str | None) -> Done:
    """Write a snapshot for the blind critic of the host, and begin its run. Without a folder it goes to where the views are."""
    if not place.config["host"]["enabled"]:
        raise SwarmError("independent_reviewer_unavailable", "the settings say that the host does not review")
    _sweep_exports(place.situation)
    _advise(place.situation)
    risk = policy.prelaunch(place.situation, "host", mode=order.mode, is_dispute=order.is_dispute)
    prior = policy.to_recheck(place.situation, "host", is_dispute=order.is_dispute) if order.mode == "delta" else []
    if order.is_dispute:  # the critic knows only its own file, so what a dispute asks has to lie in the snapshot
        order.inputs = {**order.inputs, order.template: _template(order.template)}
    run_id = base.new_id("s")
    root = _new_folder(os.path.join(view.views_dir(), "host-" + run_id) if folder is None else folder, place.repo)
    try:
        index = _snapshot(place, order, root, run_id, prior)
        body = _started(place, order, index, risk, "host", "host", HOST_SECONDS)
        admitted = place.store.admit(run_id, place.subject.data, body, _admission(place, body))
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return Done("exported", admitted.receipt, dict(body, run_id=run_id))


def _parse_report(path: str) -> dict:
    """The answer of the host: JSON, or one fenced block of it."""
    try:
        with open(path, "rb") as handle:
            text = handle.read(MAX_REPORT).decode("utf-8")
    except (OSError, ValueError) as error:
        raise SwarmError("usage", "cannot read %s (%s)" % (path, type(error).__name__))
    fenced = FENCED.match(text)
    try:
        report = parse_json(fenced.group(1) if fenced else text)
    except ValueError as error:
        raise SwarmError("schema_invalid", "%s holds no JSON: %s" % (path, error))
    wrong = schema.check(report, "report.schema.json")
    if wrong:
        raise SwarmError("schema_invalid", "; ".join(wrong[:5]))
    return report


def _host_run(ledger, run_id: str) -> dict:
    """The exported run that a report belongs to, unless it is over."""
    found = next((run for run in ledger.of("started") if run["id"] == run_id and run["body"]["source"] == "host"), None)
    if not found:
        raise SwarmError("usage", "there is no exported run %s in this repository" % run_id)
    state = ledger.states[run_id]
    if state != "running":
        raise SwarmError("usage", "run %s has a report already" % run_id if state == "finished" else "the time of run %s is over; export again" % run_id)
    return found


def _run_of(ledger, token_sha256: str) -> str:
    """The exported run whose snapshot has this token, also one that is over."""
    found = next((run["id"] for run in ledger.of("started") if run["body"]["source"] == "host" and run["body"]["view_token_sha256"] == token_sha256), None)
    if found is None:
        raise SwarmError("token_mismatch", "the report is about no snapshot that was exported from this repository")
    return found


def host_family(given: str | None, usual: str, model: str | None) -> str:
    """The family of the models of the host: as it was given, unless the name of the model speaks for another, or the usual one when that
    name speaks for it and no other. A critic of the family that has reviewed already must not pass as a second one, so a name that
    nobody knows stands for none by itself; a clearly foreign third-party model records `other` (findings count, no family vote)."""
    if not given and not model:
        raise SwarmError("usage", "pass --host-family or --host-model when importing a host report")
    low = (model or "").lower()
    if OTHER_NAMES.search(low):
        return "other"
    named = named_families(low)
    others = sorted(named - {given})
    if given and others:
        raise SwarmError("usage", "--host-family %s contradicts --host-model %s (%s)" % (given, model, ", ".join(others)))
    if given is None and named != {usual}:
        raise SwarmError("usage", "cannot tell from %s that it is of family %s; pass --host-family" % (model, usual))
    return given or usual


def _named_files(report: dict, known: set) -> set:
    """The changed files that a report names, as git spells them: two that only look the same are two. A name that fits none of them, or
    more than one, is refused before anything is recorded, so that a slip does not use up the run. Only such names are told: whoever hears
    what else is missing could add it without having read it."""
    by_nfc, resolved, unknown, ambiguous, wrong = _by_nfc(known), set(), set(), set(), []
    for name in report["reviewed_files"]:
        meant = _meant(name, known, by_nfc)
        if len(meant) == 1:
            resolved |= meant
        else:
            (ambiguous if meant else unknown).add(name)
    if unknown:
        wrong.append("names what the change does not have: " + ", ".join(map(repr, sorted(unknown))))
    if ambiguous:  # in ASCII, because on a screen it looks like each of them
        wrong.append("leaves open which of several changed files is meant by: " + ", ".join(map(ascii, sorted(ambiguous))))
    if wrong:
        raise SwarmError("usage", "reviewed_files %s; nothing was recorded, so correct the report and import it again" % " and ".join(wrong))
    return resolved


def import_report(place: Place, path: str, run_id: str | None, family: str, model: str | None) -> Done:
    """Take the report of the host for the change that was exported, wherever HEAD is by now. Without a run its token names that."""
    report, ledger = _parse_report(path), place.store.load()  # in this order: the file may lie in a view that is swept now
    _sweep_exports(ledger)
    token = sha256(report["view_token"].encode("ascii"))
    started = _host_run(ledger, _run_of(ledger, token) if run_id is None else run_id)
    run_id, subject, body = started["id"], started["subject"], started["body"]
    if token != body["view_token_sha256"]:
        raise SwarmError("token_mismatch", "the report is not about the snapshot of run %s" % run_id)
    index, known = view.load_index(body["view_path"]), _paths(subject)
    if index.token != report["view_token"] or {change.path for change in index.changed} != known:
        raise SwarmError("usage", "the snapshot in %s is not the one of run %s any more" % (index.root, run_id))
    named = _named_files(report, known)
    coverage = backends.coverage_of(index.changed, lambda change: change.path in named)
    unread = coverage["unread"]
    problems = [("unread_files", "the report does not name: %s" % ", ".join(unread))] if unread else []
    outcome, report, findings = _judge(problems, report, run_id, tuple(body["prior_uids"]), known, DISPUTE_PROMPT in body["input_sha256"])
    if report is None:
        raise SwarmError(problems[-1][0], problems[-1][1])  # it can be asked for again
    try:
        done = _finish(place.store, subject, {
            "run_id": run_id, "source": "host", "mode": body["mode"], "reviewed_from": subject["merge_base"], "outcome": outcome,
            "reasons": [code for code, _ in problems], "family": family, "observed_model": model, "observed_effort": None,
            "read_evidence": "self_report", "observed_reads": [], "coverage": coverage, "report": report,
            "finding_index": findings, "cost_usd": None, "usage": None, "cleanup": "not_applicable", "log_path": None,
            "duration_ms": max(1, (base.now_ns() - started["created_ns"]) // 1_000_000),  # since the export; a clock may be set back
        }, problems, check=lambda ledger: _host_run(ledger, run_id))
    except SwarmError as error:
        if error.receipt:
            view.discard(body["view_path"], run_id)
        raise
    view.discard(body["view_path"], run_id)
    return done
