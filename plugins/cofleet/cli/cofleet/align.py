from __future__ import annotations
# `architect --mode align`: one turn of a short dialogue with Opus, before anything is designed or written. It runs in the repository itself,
# because Claude Code finds a session again only from the directory that it began in, and it has no tool that writes.

import functools
import os
import re
from dataclasses import asdict, dataclass, field

from cofleet import backends, base, config, gitio, policy, proc, receipts, runs, work_ops
from cofleet.backends import claude
from cofleet.base import SwarmError, canonical, private_dir, say, sha256


@dataclass
class AlignOrder:
    prompt_path: str
    attach: list = field(default_factory=list)
    resume_session: str | None = None
    model: str | None = None
    effort: str | None = None
    max_usd: float | None = None
    timeout: int | None = None


@dataclass
class Turn:
    """What came of a turn. Model and effort are those that the events name, and None when they name none."""

    session_id: str | None
    reply: str
    model: str | None
    effort: str | None
    cost_usd: float | None
    tokens: dict | None
    duration_ms: int
    outcome: str
    resumed: bool
    cwd: str
    record_path: str | None = None  # the log of the session, which is no receipt


class _Dialogue(claude._Stream):
    """The events of a session that is kept. Others are kept beside it, so what was spilled into files is open to its own session alone."""

    def __init__(self, root: str):
        super().__init__(backends.ViewIndex(root, "", ()))
        self.spills.told = functools.partial(self.spills.told, any_session=False)

    def _assistant(self, event: dict, blocks: list) -> None:
        super()._assistant(event, blocks)
        for block in (block for block in blocks if block.get("type") == "tool_use"):
            name, given = str(block.get("name")), block["input"] if isinstance(block.get("input"), dict) else {}
            stray = claude._stray(name, given, self.view.root, self.session_id, self.spills.paths, any_session=False)
            self.outside.pop(block.get("id"), None)
            if stray:
                self.outside[block.get("id")] = "%s %s" % (name, stray)

    def told(self, key: str, *kinds):
        """What the one result says under a key, when it is of the right kind."""
        value = self.results[0].get(key) if len(self.results) == 1 else None
        return value if isinstance(value, kinds) and not isinstance(value, bool) else None

    def model(self) -> str | None:
        return (next(iter(self.models)) or None) if len(self.models) == 1 else None

    def effort(self) -> str | None:
        effort = (self.init or {}).get("effort")
        return effort if isinstance(effort, str) else None


def _is_session(name) -> bool:
    """Whether a name can stand for a session, as a word of a command and as that of a file. With a dash in front it would be an option."""
    return isinstance(name, str) and bool(claude.SESSION.match(name)) and not name.startswith("-")


def _read(path: str) -> str:
    try:
        return work_ops.read_text_input(path).decode("utf-8")
    except UnicodeDecodeError:
        raise SwarmError("usage", "%s has to be a text in UTF-8" % path)


def _inputs(order: AlignOrder) -> dict:
    found = {"prompt.md": _read(order.prompt_path)}
    if not found["prompt.md"].strip():
        raise SwarmError("usage", "%s is empty" % order.prompt_path)
    for number, path in enumerate(order.attach, 1):
        found["attach-%d/%s" % (number, base.printable(os.path.basename(path)))] = _read(path)
    return found


def _prompt(inputs: dict, is_first: bool) -> str:
    """The guide goes along with the first turn only: the session remembers it. An attached file stands between fences that are longer than
    any in it, so that nothing in it passes for the words around it."""
    guide = os.path.join(base.PLUGIN_DIR, "skills", "architect-implement", "prompts", "align.md")
    parts = [_read(guide).strip("\n"), "## The question"] if is_first else []
    parts.append(inputs["prompt.md"].strip("\n"))
    for name, text in [*inputs.items()][1:]:
        fence = "`" * max([3] + [len(run) + 1 for run in re.findall("`{3,}", text)])
        parts.append("## Attached: %s\n\n%s\n%s\n%s" % (name, fence, text.rstrip("\n"), fence))
    return "\n\n".join(parts) + "\n"


def _launch(repo: gitio.Repo, own: dict, order: AlignOrder, prompt: str) -> tuple:
    """(request, argv), as for a review, but the session is kept: else no later turn could go on with it."""
    request = backends.RunRequest(
        prompt, repo.root, {}, order.model or own["model"], order.effort or own["effort"],
        order.max_usd if order.max_usd is not None else own["max_budget_usd"], effort_chosen=bool(order.effort or own["effort_chosen"]))
    binary = backends.get("claude")._binary()
    argv = [
        binary, "-p", "--output-format", "stream-json", "--verbose", "--restricted", "--safe-mode",
        "--strict-mcp-config", "--tools", ",".join(claude.TOOLS), "--permission-mode", "dontAsk", "--permission-prompts", "none",
        *claude.autocompact_argv(binary),
    ]
    for flag, value in (("--resume", order.resume_session), ("--model", request.model), ("--effort", request.effort)):
        argv += [flag, value] if value else []
    return request, argv + (["--max-budget-usd", "%g" % request.max_usd] if request.max_usd is not None else [])


def _talk(store: receipts.Store, run_id: str, argv: list, env: dict, request: backends.RunRequest, limits: tuple) -> tuple:
    """(how the process ended, what its events say), unless the user has said no. For as long as it goes on, active_runs() counts it."""
    with store.locked():
        ledger = store._load_unlocked()
        if ledger.corrupt:  # one of them may be that no
            raise SwarmError("corrupt_receipt", "; ".join(ledger.corrupt))
        policy.check_not_revoked(ledger.receipts, "claude")
        run = store.begin(run_id)
        runs.note(run, root=request.view, kind="align")
    try:
        log = proc.Log(store.log_path(run_id))
        done = proc.stream(argv, request.view, env, log, limits[0], data=request.prompt.encode("utf-8"), idle_sec=limits[1])
    finally:
        run.release()
    seen = _Dialogue(request.view)
    with open(log.path, "rb") as lines:
        for line in lines:
            seen.add(line)
    return done, seen


def _compare(seen: _Dialogue, request: backends.RunRequest) -> list:
    """Whether this is an answer, from the model that was asked, in a session that can go on."""
    found, model, effort = [], seen.model(), seen.effort()
    if model is None:
        found.append(("model_unconfirmed", "the stream does not name one model: %s" % sorted(seen.models)))
    elif request.model and not claude.is_same_model(request.model, model):
        found.append(("model_mismatch", "asked for %s, but %s answered" % (request.model, model)))
    if request.effort_chosen and effort not in (None, request.effort):  # a default may be lowered by a model that has no such
        found.append(("effort_mismatch", "asked for %s, but it ran with %s" % (request.effort, effort)))
    if not (seen.told("result", str) or "").strip() or not _is_session(seen.session_id):
        found.append(("no_result", "the stream holds no answer, or names no session to go on with"))
    return found


def _judge(seen: _Dialogue, done: proc.Result, limits: tuple, request: backends.RunRequest, moved: list) -> list:
    """[(code, text)] of all that keeps a turn from counting. What was not allowed decides, and then what may still be running."""
    result = seen.results[0] if len(seen.results) == 1 else None
    failure = claude._failure(result) if result else None
    is_begun = seen.init or seen.tools or (result and not failure)  # one that failed before that has done nothing
    texts = ["the worktree changed during the turn, through Claude or somebody else: " + ", ".join(moved[:10])] if moved else []
    texts += [text.replace("of the snapshot", "of the repository") for text in seen.isolation()] if is_begun else []
    problems = [("isolation_violation", text) for text in texts]
    if done.cleanup != "confirmed":
        problems.append(("cleanup_unconfirmed", "something that the turn started may still be running"))
    if done.ended != "exit":
        problems.append({"timeout": ("timeout", "the turn did not end within %d seconds" % limits[0]),
                         "idle": ("idle_timeout", "nothing came for %d seconds" % limits[1])}.get(done.ended, ("interrupted", "the turn was interrupted")))
    elif failure:
        problems.append(failure)
    elif result is None:
        problems.append(("no_result", "claude exited with %s and gave %d results instead of one" % (done.exit, len(seen.results))))
    else:
        problems += [("api_error", "claude exited with %d" % done.exit)] if done.exit else _compare(seen, request)
    return problems


def _record(store: receipts.Store, name: str, entry: dict) -> str | None:
    """Add a turn to the log of its session. It lies beside the receipts and never among them, for it has no schema and approves nothing.
    When it cannot be written, the answer that was paid for is given all the same."""
    try:
        path = os.path.join(private_dir(os.path.join(store.folder, "align")), name + ".jsonl")
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600), "ab") as handle:
            handle.write(canonical(entry) + b"\n")
        return path
    except (OSError, SwarmError) as error:
        say("cofleet: warning: could not log the turn (%s)" % error)
        return None


def _head(repo: gitio.Repo) -> str | None:
    """Current HEAD commit OID, or None on an unborn branch."""
    code, out, _ = gitio.attempt(repo.root, "rev-parse", "--verify", "-q", "HEAD")
    return out.decode("ascii", "replace").strip() if code == 0 else None


def _check_state_dir(repo: gitio.Repo, store: receipts.Store) -> None:
    """Stop before a turn whose own lock and log would count as a change of the worktree, which would show only after it was paid for. Git is
    asked as for that change, so without the user's settings, and it never looks into .git."""
    place = os.path.relpath(os.path.realpath(store.folder), os.path.realpath(repo.root))
    if place.split("/")[0] in ("..", ".git"):
        return
    if gitio.attempt(repo.root, "check-ignore", "-q", "--", place)[0] != 0:
        raise SwarmError("config_invalid", "the state directory %s lies in the repository, which does not ignore it, so a turn would change the "
                         "worktree by itself; place COFLEET_STATE_DIR outside the repository" % store.root)


def _is_clean_turn(entry, session_id: str, want: str) -> bool:
    cwd = entry.get("cwd") if isinstance(entry, dict) and entry.get("session_id") == session_id else None
    if not isinstance(cwd, str) or not cwd or os.path.realpath(cwd) != want:
        return False
    reasons = entry.get("reasons")
    return entry.get("outcome") == "ok" or (entry.get("resumed") is False and isinstance(reasons, list) and "isolation_violation" not in reasons)


def _check_resumable(repo: gitio.Repo, store: receipts.Store, session_id: str) -> None:
    """Refuse --resume before spawning Claude unless this worktree has a clean align log for `session_id`."""
    path, want = os.path.join(store.folder, "align", session_id + ".jsonl"), os.path.realpath(repo.root)
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
            lines = handle.read().splitlines()
    except OSError:
        lines = []
    for raw in lines:
        try:
            entry = base.parse_json(raw)
        except ValueError:
            continue
        if _is_clean_turn(entry, session_id, want):
            return
    raise SwarmError("usage", "session %s has no clean align log for %s; start a fresh session without --resume" % (session_id, repo.root))


def run_align(repo: gitio.Repo, store: receipts.Store, settings: dict, order: AlignOrder) -> Turn:
    """Ask Opus one thing, in a new session or in one that goes on. SwarmError when the answer does not count; its log is the `receipt`."""
    resumed, limits = order.resume_session is not None, config.review_limits(settings["claude"], order.timeout, os.environ)
    if resumed and not _is_session(order.resume_session):
        raise SwarmError("usage", "%r is no id of a session; start a fresh session without --resume" % order.resume_session)
    if resumed:
        _check_resumable(repo, store, order.resume_session)
    inputs = _inputs(order)
    raw = {name: text.encode("utf-8") for name, text in inputs.items()}
    work_ops.scan_inputs(raw)
    claude.check_settings_root(repo.root)
    _check_state_dir(repo, store)
    request, argv = _launch(repo, settings["claude"], order, _prompt(inputs, not resumed))
    env, run_id, before, head = claude.child_env(), base.new_id("a"), work_ops.capture_worktree_state(repo), _head(repo)
    done, seen = _talk(store, run_id, argv, env, request, limits)
    moved = (["HEAD"] if _head(repo) != head else []) + work_ops.diff_worktree_state(repo, before)
    problems = _judge(seen, done, limits, request, moved)
    turn = Turn(
        seen.session_id if _is_session(seen.session_id) else order.resume_session, seen.told("result", str) or "", seen.model(), seen.effort(),
        seen.told("total_cost_usd", int, float), seen.usage(), done.duration_ms, base.CODES[problems[0][0]][1] if problems else "ok", resumed, repo.root)
    turn.record_path = _record(store, turn.session_id or run_id, dict(
        asdict(turn), run_id=run_id, created_ns=base.now_ns(), reasons=[code for code, _ in problems], requested_model=request.model,
        requested_effort=request.effort, destination=config.destination_for("claude", env), log_path=store.log_path(run_id),
        input_sha256={name: sha256(data) for name, data in raw.items()}))
    if problems:
        if done.stderr:
            say("cofleet: stderr: " + done.stderr[-2000:].decode("utf-8", "replace").strip())
        raise SwarmError(problems[0][0], "; ".join("%s (%s)" % (text, code) for code, text in problems), receipt=turn.record_path)
    return turn


def describe(turn: Turn) -> str:
    """A turn for people, with what the next one needs."""
    return "%s\n\nSession: %s" % (turn.reply.strip("\n"), turn.session_id)
