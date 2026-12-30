from __future__ import annotations
# One review from the first check to its receipt: by a backend that is started here, or by the host, which takes a snapshot
# with it and brings back a report. Everything before the admission costs nothing and leaves nothing behind.

import os
import re
import shutil
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field

from ahoo_swarm import backends, base, config, gitio, leak, policy, proc, schema, view
from ahoo_swarm.backends import claude as _claude, codex_app_server as _codex  # noqa: F401  (enter themselves as backends)
from ahoo_swarm.base import PLUGIN_DIR, SwarmError, parse_json, say, sha256
from ahoo_swarm.receipts import CLI_SLACK_NS, Store, with_earlier_states

HOST_SECONDS = 30 * 60
MAX_INPUT = 1024 * 1024
MAX_REPORT = 4 * 1024 * 1024
FENCED = re.compile(r"\A[^`]*```(?:json)?[ \t]*\n(.*?)\n```[^`]*\Z", re.DOTALL)
PROMPTS = os.path.join(PLUGIN_DIR, "skills", "cross-review", "prompts")
SHOWN_HITS = 50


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
        now.receipts, now.states, now.corrupt = ledger.receipts, ledger.states, ledger.corrupt
        about = [r for r in now.receipts if r["subject"] and policy.relates(r["subject"], now.subject)]
        now.delivered_ids = with_earlier_states(about, gitio.delivered(self.repo.root, now.subject, about), now.subject)
        return now

    def check_consent(self, backend: str, destination: str) -> None:
        given = policy.has_consent(self.situation.receipts, backend, destination)
        config.check_consent(self.config, self.repo.trust_roots(), given, destination, backend=backend)


@dataclass
class Order:
    """What was asked for."""

    authors: list
    mode: str = "blind"
    backend: str = "claude"
    model: str | None = None
    effort: str | None = None
    max_usd: float | None = None
    limits: tuple = (2700, config.IDLE_SECONDS)  # seconds in all, and without a word
    inputs: dict = field(default_factory=dict)  # name below inputs/: bytes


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


def _prompt(order: Order) -> str:
    """The words of the skill, and after them only what the caller has added."""
    with open(os.path.join(PROMPTS, "delta.md" if order.mode == "delta" else "review.md"), encoding="utf-8") as handle:
        text = handle.read().rstrip("\n") + "\n"
    if order.backend == "codex":
        text += (
            "\n## Reading files with shell commands\n\n"
            "Read each changed patch whole with an unpiped `cat`, `nl`, or `bat` command; piped or redirected commands "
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
    hits = leak.scan(view.scannable(root), [entry.path for entry in exporter.entries] + sorted(exporter.changed))
    if hits:
        secrets = {hit.value for hit in hits if hit.rule != "sensitive_filename"}
        for hit in hits[:SHOWN_HITS]:
            say("ahoo-swarm: secret: " + hit.shown(secrets))
        raise SwarmError("pre_disclosure_secret", "%d secrets are in the snapshot, so nothing was sent. Take them out, or put the "
                         "fingerprint of a false alarm into %s" % (len(hits), os.path.join(base.config_dir(), "leak-allowlist.txt")))
    return index


def _started(place: Place, order: Order, index: backends.ViewIndex, risk: str, source: str, destination: str, seconds: int) -> dict:
    deadline = base.now_ns() + seconds * 10**9 + (CLI_SLACK_NS if source == "cli" else 0)
    return {
        "source": source, "mode": order.mode, "backend": "host" if source == "host" else order.backend,
        "destination": destination, "authors": order.authors, "declared_risk": place.situation.declared or "routine",
        "effective_risk": risk, "requested_model": order.model, "requested_effort": order.effort, "timeout_sec": seconds,
        "deadline_ns": deadline, "view_path": index.root, "view_token_sha256": sha256(index.token.encode("ascii")),
        "input_sha256": {name: sha256(data) for name, data in order.inputs.items()}, "prior_uids": list(index.prior_uids),
    }


def _admission(place: Place, body: dict):
    """The same checks once more below the lock: another run may have raised the risk by now, or the user taken back the consent."""
    def check(ledger):
        body["effective_risk"] = policy.prelaunch(place.learn(ledger), body["source"], backend=body["backend"] if body["source"] == "cli" else None)
        if body["source"] == "cli":
            place.check_consent(body["backend"], body["destination"])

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


def _add_redesign(findings: list, run_id: str, summary: str) -> None:
    """Without a finding nothing would remember it. All others are minor here, so the last one makes room when no more fit."""
    taken, names = {finding["id"] for finding in findings}, ("redesign-%s-%d" % (run_id[2:10], n) for n in range(1, len(findings) + 2))
    del findings[schema.load("report.schema.json")["properties"]["findings"]["maxItems"] - 1:]
    findings.append({
        "id": next(name for name in names if name not in taken), "severity": "high", "evidence": "suspected", "file": "", "line": 0,
        "title": "The approach has to change", "counterexample": summary, "fix_guidance": "",
    })


def settle(report: dict, run_id: str, prior_uids: tuple, paths: set) -> tuple:
    """(outcome, report, finding_index): what a report of the right form comes to. SwarmError when it contradicts itself."""
    findings = [dict(finding, file=_repository_path(finding["file"], paths)) for finding in report["findings"]]
    if len({finding["id"] for finding in findings}) != len(findings):
        raise SwarmError("schema_invalid", "two findings have the same id")
    said = [entry["uid"] for entry in report["prior_dispositions"]]
    if sorted(said) != sorted(prior_uids):
        raise SwarmError("schema_invalid", "prior_dispositions has to name each finding of prior.json once, and no other")
    outcome = report["verdict"]
    blocking = [finding for finding in findings if finding["severity"] != "minor"]
    if outcome == "redesign_required" and not blocking:
        _add_redesign(findings, run_id, report["summary"])
    if outcome == "approved" and (blocking or any(entry["status"] == "open" for entry in report["prior_dispositions"])):
        outcome = "changes_requested"
    index = [{
        "uid": "f-" + sha256((run_id + "\0" + finding["id"]).encode("utf-8", "surrogatepass"))[:12], "id": finding["id"],
        "blocking": finding["severity"] != "minor",
    } for finding in findings]
    return outcome, dict(report, findings=findings), index


def _judge(problems: list, report: dict | None, run_id: str, prior_uids: tuple, paths: set) -> tuple:
    """(outcome, report, finding_index) for the receipt. What was found counts, also when the run itself does not. What was
    found in another snapshot is only kept: nobody knows which code it is about."""
    index: list = []
    outcome = "invalid"
    if report is not None:
        try:
            outcome, report, index = settle(report, run_id, prior_uids, paths)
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
        say("ahoo-swarm: warning: approved with %d material coverage gap(s); verify will hold until resolved or waived" % done.coverage_gaps)
    return done


def describe(done: Done) -> str:
    """A review for people."""
    body = done.body
    if done.outcome == "exported":
        return "run:      %s\nview:     %s\ndeadline: 30 minutes from now" % (body["run_id"], body["view_path"])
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
            say("ahoo-swarm: the review goes on (%d KB of events)" % (self.size // 1024))


def _ended(done: proc.Result, limits: tuple) -> list:
    """What the end of the process says about the run, before anything that it printed."""
    return {
        "timeout": [("timeout", "the review did not end within %d seconds" % limits[0])],
        "idle": [("idle_timeout", "nothing came from the reviewer for %d seconds" % limits[1])],
        "interrupted": [("interrupted", "the review was interrupted")],
    }.get(done.ended, [])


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
        say("ahoo-swarm: stderr: " + err_text)
    outcome, report, findings = _judge(problems, seen.report, run_id, index.prior_uids, _paths(place.subject.data))
    return _finish(place.store, place.subject.data, {
        "run_id": run_id, "source": "cli", "mode": order.mode, "reviewed_from": place.subject.base, "outcome": outcome,
        "reasons": list(dict.fromkeys(code for code, _ in problems)), "family": backend.family, "observed_model": seen.model,
        "observed_effort": seen.effort, "read_evidence": backend.read_evidence, "read_boundary": backend.read_boundary,
        "observed_reads": seen.reads, "coverage": seen.coverage, "report": report, "finding_index": findings, "cost_usd": seen.cost_usd,
        "usage": seen.usage, "duration_ms": done.duration_ms, "cleanup": done.cleanup, "log_path": log.path,
    }, problems)


def run(place: Place, order: Order, routing: config.Routing) -> Done:
    """Have a backend review the change."""
    backend = backends.get(order.backend)
    backend_cfg = place.config[order.backend]
    risk = policy.prelaunch(place.situation, "cli", backend=order.backend)
    prior = policy.to_recheck(place.situation, "cli") if order.mode == "delta" else []
    place.check_consent(order.backend, routing.destination)
    with tempfile.TemporaryDirectory(prefix="ahoo-swarm-probe-") as folder:
        backend.probe(backend_cfg, routing, folder)
    if gitio.dirt(place.repo.root):
        say("ahoo-swarm: note: the worktree is not clean; the review sees only what is committed")
    view.sweep()
    run_id = base.new_id("s")
    lease = view.Lease(run_id)
    try:
        index = _snapshot(place, order, lease.path, run_id, prior)
        request = backends.RunRequest(
            _prompt(order), index.root, schema.load("report.schema.json"), order.model, order.effort, order.max_usd,
            exact_model=order.backend == "claude" and backend_cfg["cloud_provider"] == "foundry",
        )
        spec = backend.launch(request, backend_cfg, routing)
        body = _started(place, order, index, risk, "cli", routing.destination, order.limits[0])
        admitted = place.store.admit(run_id, place.subject.data, body, _admission(place, body))
        say("ahoo-swarm: run %s reviews %d files, risk %s" % (run_id, len(index.changed), body["effective_risk"]))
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


def export(place: Place, order: Order, folder: str) -> Done:
    """Write a snapshot for the blind critic of the host, and begin its run."""
    if not place.config["host"]["enabled"]:
        raise SwarmError("independent_reviewer_unavailable", "the settings say that the host does not review")
    _sweep_exports(place.situation)
    risk = policy.prelaunch(place.situation, "host")
    prior = policy.to_recheck(place.situation, "host") if order.mode == "delta" else []
    root, run_id = _new_folder(folder, place.repo), base.new_id("s")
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


def import_report(place: Place, path: str, run_id: str, family: str, model: str | None) -> Done:
    """Take the report of the host for the change that was exported, wherever HEAD is by now."""
    ledger = place.store.load()
    _sweep_exports(ledger)
    started = _host_run(ledger, run_id)
    subject, body = started["subject"], started["body"]
    report = _parse_report(path)
    if sha256(report["view_token"].encode("ascii")) != body["view_token_sha256"]:
        raise SwarmError("token_mismatch", "the report is not about the snapshot of run %s" % run_id)
    index, known = view.load_index(body["view_path"]), _paths(subject)
    if index.token != report["view_token"] or {change.path for change in index.changed} != known:
        raise SwarmError("usage", "the snapshot in %s is not the one of run %s any more" % (index.root, run_id))
    named = {unicodedata.normalize("NFC", _repository_path(name, known)) for name in report["reviewed_files"]}
    coverage = backends.coverage_of(index.changed, lambda change: unicodedata.normalize("NFC", change.path) in named)
    unread = coverage["unread"]
    problems = [("unread_files", "the report does not name: %s" % ", ".join(unread))] if unread else []
    outcome, report, findings = _judge(problems, report, run_id, tuple(body["prior_uids"]), known)
    if report is None:
        raise SwarmError(problems[-1][0], problems[-1][1])  # it can be asked for again
    try:
        done = _finish(place.store, subject, {
            "run_id": run_id, "source": "host", "mode": body["mode"], "reviewed_from": subject["merge_base"], "outcome": outcome,
            "reasons": [code for code, _ in problems], "family": family, "observed_model": model, "observed_effort": None,
            "read_evidence": "self_report", "observed_reads": [], "coverage": coverage, "report": report,
            "finding_index": findings, "cost_usd": None, "usage": None, "duration_ms": 0, "cleanup": "not_applicable", "log_path": None,
        }, problems, check=lambda ledger: _host_run(ledger, run_id))
    except SwarmError as error:
        if error.receipt:
            view.discard(body["view_path"], run_id)
        raise
    view.discard(body["view_path"], run_id)
    return done
