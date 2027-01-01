from __future__ import annotations
# The receipts of a repository: files written once, in order, and how they hang together. They stop mistakes, and no one who is the same user.

import contextlib
import fcntl
import os
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Callable

from cofleet import base, schema
from cofleet.base import SwarmError, canonical, parse_json, private_dir, sha256

VERSION = 1
PREFIXES = {"started": "s", "review": "r", "gate": "g", "waiver": "w", "consent": "c", "main_broken": "m", "architect": "a", "implement": "i"}
LOCK_SECONDS, BUSY_SECONDS = 30.0, 0.5
CLI_SLACK_NS = 120 * 10**9
FAILED = frozenset(("invalid", "backend_failed", "timeout", "interrupted"))
WORD_RANK = {"open": 0, "withdrawn": 1, "fixed": 2}  # which word of several families on one tree wins; an unknown one is taken for "open"
CLOSING, SERIOUS = ("fixed", "withdrawn"), ("critical", "high")
CLOSING_RULES = "policy/closing-v2"  # in input_sha256 of a delta run since not every family may close every finding. One without it counts as before
DISPUTE_PROMPT = "prompt/dispute.md"  # in input_sha256 of a delta run that was asked whether a finding is one at all, on code that nobody has changed
MIN_RATIONALE = 20  # characters by which somebody has to say why a finding is none
FILE_NAME = re.compile(r"(\d{20})-([a-z_]+)-([a-z]-[0-9a-f]{16})\.json\Z")
SINGLE_USE = re.compile(r"[sagi]-[0-9a-f]{16}\.lock\Z")  # the lock of a run. That of a worktree is used again, and never deleted
# What in the name of a model says of which family it is, and then what a gateway may put in the place of all of these.
MODEL_NAMES = {
    "claude": re.compile(r"claude|opus|sonnet|haiku|fable"), "gemini": re.compile(r"gemini"),
    "openai": re.compile(r"openai|gpt|codex|(?<![a-z0-9])o[1-9](?![a-z0-9])"),
}
OTHER_NAMES = re.compile(r"glm|deepseek|qwen|kimi|moonshot|minimax|grok|llama|[sx]tral|gemma|doubao|cohere|command-a|ernie|baichuan|internlm|hunyuan")


@dataclass
class Ledger:
    receipts: list = field(default_factory=list)  # in the order of their writing
    corrupt: list = field(default_factory=list)  # what is wrong, by file name
    states: dict = field(default_factory=dict)  # run id: "finished", "running" or "abandoned"

    def of(self, kind: str) -> list:
        return [receipt for receipt in self.receipts if receipt["kind"] == kind]


@dataclass
class Run:
    """A run that was let in. It is alive for as long as this holds the lock, whose file goes with it."""

    receipt: str
    descriptor: int | None
    lock: str = ""

    def release(self) -> None:
        if self.descriptor is not None:
            with contextlib.suppress(OSError):
                os.unlink(self.lock)  # while it is held, so that nobody else can have it. What stays is swept by a later run
            os.close(self.descriptor)
            self.descriptor = None


def _of(rows: list, key: str) -> set:
    return {row[key] for row in rows} - {None}


def _has_merged_key(then: dict, now: dict, merged) -> bool:
    """Whether `then` shares a commit identity with a commit that reached `now` through a merge (e.g. an amended sub-lane)."""
    keys = {c["key"] for c in now["commits"] if c["sha"] in merged} if merged else set()
    return bool(keys and _of(then["commits"], "key") & keys)


def relates(then: dict, now: dict, delivered: bool = False, merged=frozenset()) -> bool:
    """Whether a receipt is about an earlier or another state of the same work. What was `delivered` is so only when this change
    holds the very same code once more: a branch that lives on takes neither the findings nor the runs of its last change along."""
    def share(rows: str, key: str) -> bool:
        return bool(_of(then[rows], key) & _of(now[rows], key))

    is_same_code = (then["head_tree"] == now["head_tree"] or then["head_sha"] in _of(now["commits"], "sha")
                    or then["patch_id"] == now["patch_id"] != "unbound" or share("commits", "patch_id"))
    if is_same_code or delivered:
        return is_same_code
    # An amend with a rebase leaves none of these, and a branch may get a new name. The author and date of a commit stay.
    same_line = (then["branch"] is not None and then["branch"] == now["branch"]) or share("commits", "key")
    same_work = _has_merged_key(then, now, merged) or (same_line and then["target_ref"] == now["target_ref"])
    return same_work and share("changed", "path")


def changed(a: dict, b: dict) -> bool:
    """Whether the work itself differs, and not only what it stands on."""
    by = "diff_digest" if "unbound" in (a["patch_id"], b["patch_id"]) else "patch_id"
    return a["head_tree"] != b["head_tree"] and a[by] != b[by]


def _differ(a: dict, b: dict, key: str = "new_oid", gone: str | None = "deleted") -> set:
    """The paths of which two states of a change differ in blob content, or in another `key` when both subjects record that."""
    if not all(key in c for subject in (a, b) for c in subject["changed"]):
        return set()
    one, other = ({c["path"]: c[key] or gone for c in subject["changed"]} for subject in (a, b))
    return {path for path in {*one, *other} if one.get(path) != other.get(path)}


def _marks(subject: dict) -> set:
    """What two states have in common when the very same code is in both."""
    own = {commit[key] for commit in subject["commits"] for key in ("sha", "patch_id")}
    return (own | {subject["head_tree"], subject["patch_id"]}) - {None, "unbound"}


def blocking(receipt: dict) -> list:
    """[(uid, finding)] of what blocks in a review (critical/high only, including legacy receipts); nothing for any other receipt."""
    if receipt["kind"] != "review":
        return []
    named = {finding["id"]: finding for finding in (receipt["body"]["report"] or {}).get("findings", ())}
    return [(entry["uid"], finding)
            for entry in receipt["body"]["finding_index"]
            for finding in (named.get(entry["id"], {"file": "", "title": entry["id"], "line": 0, "severity": "high"}),)
            if entry["blocking"] and finding.get("severity") in SERIOUS]


def is_legacy_medium_only(receipt: dict) -> bool:
    """Whether a legacy changes_requested review had indexed blocking entries that were all medium (now advisory)."""
    if receipt["kind"] != "review" or receipt["body"]["outcome"] != "changes_requested":
        return False
    return any(entry["blocking"] for entry in receipt["body"]["finding_index"]) and not blocking(receipt)


def _plain(path: str) -> str:
    """The usual spelling of a path, without what a snapshot puts before it. Two files that share one are taken for the same here, so that
    what is said of either closes less, and never more."""
    path = path[2:] if path.startswith("./") else path
    return unicodedata.normalize("NFC", path.partition("/")[2] if path.startswith(("files/", "base/")) else path)


def is_unsound(body: dict, *files: str) -> bool:
    """REVIEW_UNSOUND: a review says that it left out what matters, or could not read one of these files. It closes nothing serious there."""
    missed, meant = (body["report"] or {}).get("not_checked", ()), set(map(_plain, files))
    return any(gap["material"] for gap in missed) or any(_plain(gap["path"]) in meant for gap in body["coverage"]["not_checkable"])


@dataclass(frozen=True)
class Word:
    """What a run has said of a finding."""

    at: int  # when the run began, and for one from before CLOSING_RULES when it was written, as it always was
    said: str
    receipt: dict
    is_strict: bool  # by CLOSING_RULES
    is_dispute: bool
    is_own: bool  # of the family that has raised the finding, when that has a name

    @property
    def subject(self) -> dict:
        return self.receipt["subject"]

    @property
    def speaker(self) -> tuple:
        """Its family. Of "other" nobody knows whether two are one, so each model there speaks for itself, but not before CLOSING_RULES."""
        family, model = (self.receipt["body"].get(name) or self.receipt["id"] for name in ("family", "observed_model"))
        return family, model if family == "other" and self.is_strict else ""


def _in_dispute(entry: dict) -> str:
    """The word of a dispute run. Nothing can be fixed in code that nobody has changed, and whoever takes a finding back has to say why."""
    is_reasoned = entry["status"] == "withdrawn" and len(entry["rationale"].strip()) >= MIN_RATIONALE
    return "withdrawn" if is_reasoned else "open"


def _word_on(uid: str, finding: dict, raised: dict, receipt: dict, is_strict: bool, is_dispute: bool) -> str | None:
    """What a receipt says about a finding, when it has a say: a delta run that did not fail. Only since CLOSING_RULES has the host one over
    the CLI, and does an unsound run close nothing serious. A word that nobody knows is taken for "open"."""
    body = receipt["body"]
    counts = receipt["kind"] == "review" and body["mode"] == "delta" and body["outcome"] not in FAILED and body["report"]
    if not counts or (not is_strict and (raised["body"]["source"], body["source"]) == ("cli", "host")):
        return None
    entry = next((entry for entry in body["report"]["prior_dispositions"] if entry["uid"] == uid), None)
    if entry is None or (is_strict and entry["status"] in CLOSING and finding["severity"] in SERIOUS and is_unsound(body, finding["file"])):
        return None
    if is_dispute:
        return _in_dispute(entry)
    return entry["status"] if entry["status"] in WORD_RANK else "open"


def _words(uid: str, raised: dict, receipts: list) -> list:
    """Every word on a finding since it was raised, that of the run that began last first."""
    finding, later, found = dict(blocking(raised))[uid], [r for r in receipts if r["created_ns"] > raised["created_ns"]], []
    runs = {r["id"]: r for r in later if r["kind"] == "started"}
    for receipt in reversed(later):
        run = runs.get(receipt["body"].get("run_id"), receipt)
        asked = run["body"].get("input_sha256", ())
        is_dispute = DISPUTE_PROMPT in asked
        is_strict = is_dispute or CLOSING_RULES in asked
        said = _word_on(uid, finding, raised, receipt, is_strict, is_dispute)
        if said:
            is_own = is_strict and receipt["body"]["family"] == raised["body"]["family"] != "other"
            found.append(Word((run if is_strict else receipt)["created_ns"], said, receipt, is_strict, is_dispute, is_own))
    return sorted(found, key=lambda word: word.at, reverse=True)


def _may_close(finding: dict, raised: dict, words: list, now: dict, authors) -> bool:
    """Whether they who closed a finding may: its own family, or one that did not write the change; for a serious one two others that call it
    fixed. What each of them said has to close it for the state `now`. What was said before an older state was found wanting is over. A run from
    before CLOSING_RULES is worth as much as its own family, unless somebody has left the finding open since: then it speaks for its real one
    alone. Of "other" a word that speaks for its real family closes nothing: nobody knows whether two are one. What was said in a dispute has
    rules of its own."""
    own, closers, is_serious, is_reopened = raised["body"]["family"], {}, finding["severity"] in SERIOUS, False
    for word in words:
        if word.said == "open" and word.subject["head_tree"] != words[0].subject["head_tree"]:
            break
        is_reopened |= word.said == "open"
        is_named = word.is_strict or is_reopened
        family = word.receipt["body"]["family"] if is_named else own
        is_nobody = word.is_dispute or (is_named and family == "other")
        if not is_nobody and closes(word.said, finding["file"], raised["subject"], word.subject, now, word.is_own):
            closers.setdefault(family, word.said)
    others = {family for family, said in closers.items() if said == "fixed" or not is_serious}
    return own in closers or (len(others) > 1 if is_serious else bool(others - set(authors)))


def _spot(file: str, state: dict, blobs: dict | None):
    """(path, oid, mode) of `file` in `state` from `changed` or `blobs`, or None if unavailable, or if several changed files may be meant."""
    alike = {c["path"]: (c["path"], c["new_oid"], c.get("new_mode")) for c in state["changed"] if _plain(c["path"]) == _plain(file)}
    if alike:
        return alike.get(file) or (alike.popitem()[1] if len(alike) == 1 else None)
    blob = (blobs or {}).get((state["head_tree"], file))
    return (file, *blob) if blob else None


def is_same_spot(file: str, a: dict, b: dict, blobs: dict | None = None) -> bool:
    """Whether what a finding is about is the same code in two states. Uses `changed` or `blobs` per side, falling back to `merge_base`."""
    if not file or not changed(a, b):
        return not changed(a, b)
    in_a, in_b = (any(_plain(c["path"]) == _plain(file) for c in s["changed"]) for s in (a, b))
    if not in_a and not in_b and a["merge_base"] == b["merge_base"]:
        return True
    one, other = _spot(file, a, blobs), _spot(file, b, blobs)
    return one is not None and one == other


_is_same_spot = is_same_spot


def _is_none(finding: dict, said: list, own: str, authors, reachable) -> bool:
    """Whether a dispute has shown that a finding is none. A serious one takes the family that raised it and one more that did not write the
    change, or two of these when the first cannot be asked here, and it stays for as long as anybody leaves it open: no majority may overrule
    who still sees a defect. For one of medium weight its own family or one non-author does, or an author in a fresh session when no other
    non-author can be asked here."""
    closers = {word.speaker[0] for word in said if word.is_dispute and word.said == "withdrawn"} - {"other"}
    others = closers - {own, *authors}
    if finding["severity"] not in SERIOUS:
        if own in closers or bool(others):
            return True
        no_other = reachable is not None and not (set(reachable) - {own, *authors})
        return no_other and bool(closers - {own})
    is_away = reachable is not None and own not in reachable
    return all(word.said != "open" for word in said) and len(others) > (1 if is_away and own not in closers else 0) and (is_away or own in closers)


def _dispute_words(file: str, words: list, now: dict, blobs: dict | None) -> dict:
    """Latest dispute or standing-open word per speaker for the same code (plus any later open)."""
    near = [(word, _is_same_spot(file, word.subject, now, blobs)) for word in words]
    since = next((word.at for word, is_near in near if is_near and word.is_dispute), None)
    said: dict = {}
    for word, is_near in near if since is not None else ():
        if (is_near and (word.is_dispute or word.said == "open")) or (word.said == "open" and word.at > since):
            said.setdefault(word.speaker, word)
    return said


def _taken_back(uid: str, raised: dict, words: list, now: dict, authors, reachable, blobs: dict | None = None) -> Word | None:
    """The latest word by which a finding is none in the very code that it is about, or None. Once that code is another one, somebody has to
    look again. A serious "open" on the current tree or any "open" after the dispute counts; a later plain delta confirmation never takes a
    dispute vote away."""
    finding = dict(blocking(raised))[uid]
    if finding["severity"] in SERIOUS and any(word.said == "open" for word in _on_tree(words, now["head_tree"])):
        return None
    said = _dispute_words(finding["file"], words, now, blobs)
    if not _is_none(finding, list(said.values()), raised["body"]["family"], authors, reachable):
        return None
    return next(word for word in said.values() if word.is_dispute and word.said == "withdrawn")


def _on_tree(words: list, tree: str) -> list:
    """The last word of each family on a tree."""
    return list({word.speaker: word for word in reversed(words) if word.subject["head_tree"] == tree}.values())


def _left_open(finding: dict, words: list, by: Word, now: dict) -> Word | None:
    """An "open" on an earlier state that what was said later does not answer for the state `now`: the bad code of then came back, with other work
    around it. Whoever has said something else of the same code since has changed their mind."""
    later: list = []
    for word in words:
        is_over = any(one.speaker == word.speaker and not changed(one.subject, word.subject) for one in later)
        if word.said == "open" and word.is_strict and not is_over and not closes(by.said, finding["file"], word.subject, by.subject, now, by.is_own):
            return word
        later.append(word)
    return None


def _verdict(uid: str, raised: dict, words: list, now: dict | None, authors) -> tuple:
    """(status, the word that it goes by). On the latest tree that has a word on it, each family's last one counts, and the strictest of these
    wins. One that closes is "open" all the same as long as they who said so may not close it, for the state `now` or else for that tree. And
    what is still "open" on the very tree of `now`, or in the same code, is so whatever was said of another one since."""
    finding, here = dict(blocking(raised))[uid], _on_tree(words, words[0].subject["head_tree"])
    held = [word for word in _on_tree(words, now["head_tree"]) if word.said == "open"] if now else []
    by = min(held or here, key=lambda word: (WORD_RANK[word.said], not word.is_own, -word.receipt["created_ns"]))
    if by.said not in CLOSING:
        return by.said, by
    if not _may_close(finding, raised, words, now or by.subject, authors):
        return "open", by
    left = _left_open(finding, words, by, now) if now else None
    return ("open", left) if left else (by.said, by)


def _decide(uid: str, raised: dict, receipts: list, authors=frozenset(), now: dict | None = None, reachable=None, blobs: dict | None = None) -> tuple:
    """(status, the word that it goes by, whether that closes the finding for the state `now`, or else for that of the word)."""
    words = _words(uid, raised, receipts)
    if not words:
        return None, None, False
    back = _taken_back(uid, raised, words, now or words[0].subject, authors, reachable, blobs)
    if back:
        return "withdrawn", back, True
    said, by = _verdict(uid, raised, words, now, authors)
    file = dict(blocking(raised))[uid]["file"]
    return said, by, closes(said, file, raised["subject"], by.subject, now or by.subject, by.is_own)


def last_word(uid: str, raised: dict, receipts: list, authors=frozenset(), now: dict | None = None, reachable=None, blobs: dict | None = None) -> tuple:
    """(status, the delta run that gave it) of a finding, or (None, None), also of a state that has landed. Which word is the last goes by when
    the runs began, in whatever order they ended."""
    said, by, _ = _decide(uid, raised, receipts, authors, now, reachable, blobs)
    return said, by.receipt if by else None


def is_closed(uid: str, raised: dict, receipts: list, authors, now: dict, reachable=None, blobs: dict | None = None) -> bool:
    """Whether a finding is settled for the state `now`. `reachable` are the families that can be asked here."""
    return _decide(uid, raised, receipts, authors, now, reachable, blobs)[2]


def is_taken_back(uid: str, raised: dict, receipts: list, authors, reachable=None, blobs: dict | None = None) -> bool:
    """Whether a finding turned out to be none by a dispute on the very state in which it was raised. One on a later state may go by what was
    added there, so it says nothing about this one."""
    here = [word for word in _words(uid, raised, receipts) if word.said == "open" or not changed(word.subject, raised["subject"])]
    return _taken_back(uid, raised, here, raised["subject"], authors, reachable, blobs) is not None


def session_only_dispute(uid: str, raised: dict, receipts: list, authors, now: dict, reachable, blobs: dict | None = None) -> str | None:
    """Author family name(s) that withdrew a medium finding when no non-author other than the raiser could be asked, else None."""
    finding, own = dict(blocking(raised))[uid], raised["body"]["family"]
    if finding["severity"] in SERIOUS:
        return None
    words = _words(uid, raised, receipts)
    if _taken_back(uid, raised, words, now, authors, reachable, blobs) is None:
        return None
    said = list(_dispute_words(finding["file"], words, now, blobs).values())
    closers = {word.speaker[0] for word in said if word.is_dispute and word.said == "withdrawn"} - {"other"}
    if own in closers or bool(closers - {own, *authors}):
        return None
    return ", ".join(sorted(closers - {own})) or None


def said_here(uid: str, raised: dict, receipts: list, now: dict) -> dict:
    """{family: (what it has said last of a finding in the code of `now`, whether that was in a dispute)}"""
    found: dict = {}
    for word in _words(uid, raised, receipts):
        if not changed(word.subject, now):
            found.setdefault(word.speaker[0], (word.said, word.is_dispute))
    return found


def closes(said: str | None, file: str, then: dict, by: dict, now: dict, is_own: bool = False) -> bool:
    """Whether what was `said` about the state `by` closes for the state `now` a finding in a file of the state `then`. `is_own` when they who
    raised it have said so."""
    if said not in CLOSING or not changed(then, by) or not changed(then, now):
        return False
    # Whatever else is different by now: code or mode that went back to what it was brings back what was found in it.
    mended, modes = _differ(then, by), _differ(then, by, "new_mode", None)
    kept, kept_modes = mended & _differ(then, now), modes & _differ(then, now, "new_mode", None)
    if file in mended or file in modes:
        return file in (kept if file in mended else kept_modes)
    # It was settled elsewhere, or by a legacy mode-only change. Only they who raised it take it back there, as when a test has shown them better.
    is_as_mended = (kept, kept_modes) == (mended, modes) if mended or modes else not changed(by, now)
    return is_as_mended and (said == "fixed" or is_own)


def _is_settled(raised: dict, receipts: list, gone: set) -> bool:
    """Whether something blocked in a review, and runs that are `gone` with their work have the last word on it and closed it. What a dispute
    has shown to be none needs no such run, as long as there is one for the rest."""
    found = [_decide(uid, raised, receipts) for uid, _ in blocking(raised)]
    by_gone = [is_over and by.receipt["id"] in gone for _, by, is_over in found]
    return any(by_gone) and all(is_gone or (is_over and by.is_dispute) for is_gone, (_, by, is_over) in zip(by_gone, found))


def _stands_here(raised: dict, receipts: list, now: dict) -> bool:
    """Whether somebody's last word on what blocks in a review is "open" in the very code of `now`. That other code has landed is no answer."""
    last = ({word.speaker: word.said for word in reversed(_words(uid, raised, receipts)) if not changed(word.subject, now)}
            for uid, _ in blocking(raised))
    return any("open" in said.values() for said in last)


def with_earlier_states(receipts: list, landed: frozenset, now: dict) -> frozenset:
    """The ids in `landed`, and those of the receipts about the states before. A squash shows only the last state of a work; the others are
    told by their commits, whose authors and dates stay, and by the order of the receipts. A squash on the branch itself leaves no such commit:
    there a landed run's closed findings tell it. When this change holds the landed code once more, what was found on the way still counts, and
    so does a review with its start as long as something of it is open in the code of `now`."""
    found, into, gone, marks = set(landed), set(), set(), _marks(now)
    held = {name for r in receipts if _stands_here(r, receipts, now) for name in (r["id"], r["body"].get("run_id"))}
    for receipt in reversed(receipts):
        name, keys = receipt["id"], {commit["key"] for commit in receipt["subject"]["commits"]}
        is_back = bool(_marks(receipt["subject"]) & marks)
        if name in landed:
            into |= set() if is_back else keys
        elif name not in held and ((keys and keys <= into) or _is_settled(receipt, receipts, gone)):
            found.update((name, receipt["body"].get("run_id", name)))  # and the start of that run
        if name in found and not is_back:
            gone.add(name)
    return frozenset(found)


def named_families(name: str) -> set:
    tail = name.rsplit("/", 1)[-1]
    named = {family for family, names in MODEL_NAMES.items() if names.search(tail)}
    if not named and "/" in name:
        named = {family for family, names in MODEL_NAMES.items() if names.search(name.rsplit("/", 1)[0])}
    return named


def family_of(usual: str, model: str | None) -> str:
    """The family that a run counts for: that of its backend, unless the name of the model that answered clearly speaks for another. What
    that one has found counts, but it must not pass as the vote of a family that has not looked."""
    name = (model or "").lower()
    return "other" if OTHER_NAMES.search(name) or (named_families(name) - {usual}) else usual


def _attributed(receipt: dict) -> dict:
    """A receipt as it counts today: who wrote it may have known fewer names of models. Its file, and so its digest, stays as it is."""
    body = receipt["body"]
    if receipt["kind"] != "review" or body["source"] != "cli":
        return receipt
    return dict(receipt, body=dict(body, family=family_of(body["family"], body["observed_model"])))


def digest_of(receipt: dict) -> str:
    return sha256(canonical({key: value for key, value in receipt.items() if key != "digest"}))


def _file_name(receipt: dict) -> str:
    return "%020d-%s-%s.json" % (receipt["created_ns"], receipt["kind"], receipt["id"])


def _open_lock(path: str, flags: int = os.O_RDWR | os.O_CREAT) -> int:
    try:
        return os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    except OSError as error:
        raise SwarmError("state_unwritable", "cannot open the lock (%s)" % error.strerror)


def _is_held(path: str) -> bool:
    """The kernel lets go of a lock when its owner dies, however that was. An id of a process may be another's by then."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)


def _listed(folder: str) -> list:
    """The names in a directory, and none when it is not there."""
    try:
        return sorted(os.listdir(folder))
    except (FileNotFoundError, NotADirectoryError):
        return []
    except OSError as error:
        raise SwarmError("state_unwritable", "cannot read %s (%s)" % (folder, error.strerror))


def active_runs(root: str) -> int:
    """How many runs of the CLI go on in all repositories below a state directory. Writes nothing, and waits for nobody."""
    folders = [os.path.join(root, "repos", name, "runs") for name in _listed(os.path.join(root, "repos"))]
    return sum(_is_held(os.path.join(folder, name)) for folder in folders for name in _listed(folder)
               if name.endswith(".lock") and not name.startswith("wt-"))


class Store:
    """What is known about one repository. Nothing is made on disk before something is written."""

    def __init__(self, repo_id: str, root: str | None = None):
        slug = re.sub(r"[^a-z0-9._-]+", "-", repo_id)[-48:].strip("-.") or "repo"
        self.repo_id = repo_id
        self.root = root or base.state_root()
        self.folder = os.path.join(self.root, "repos", "%s-%s" % (slug, sha256(repo_id.encode("utf-8", "surrogateescape"))[:12]))
        self.receipts, self.runs, self.logs, self.lock = (os.path.join(self.folder, name) for name in ("receipts", "runs", "logs", "lock"))

    def _make(self) -> None:
        private_dir(self.root, readable=True)
        for folder in (os.path.dirname(self.folder), self.folder, self.receipts, self.runs, self.logs):
            private_dir(folder)

    def log_path(self, receipt_id: str) -> str:
        self._make()
        return os.path.join(self.logs, receipt_id + ".log")

    @contextlib.contextmanager
    def locked(self, how: int = fcntl.LOCK_EX, path: str | None = None, busy: str | None = None):
        """One writer at a time, so that what was counted still holds when the receipt is written; readers side by side. Another lock goes
        by its `path`. With `busy`, which is said then, it is given up soon, but not at once: who only looks has it for a moment too."""
        if how == fcntl.LOCK_EX:
            self._make()
        descriptor = _open_lock(path or self.lock, os.O_RDWR | os.O_CREAT if how == fcntl.LOCK_EX else os.O_RDONLY)
        try:
            end = time.monotonic() + (BUSY_SECONDS if busy else LOCK_SECONDS)
            while True:
                try:
                    fcntl.flock(descriptor, how | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        raise SwarmError("state_locked", busy or "another command has held the receipts for %d seconds" % LOCK_SECONDS)
                    time.sleep(0.05)
            yield
        finally:
            os.close(descriptor)

    def _names(self) -> list:
        return [name for name in _listed(self.receipts) if name.endswith(".json") and not name.startswith(".")]

    def _read(self, name: str) -> dict:
        """A receipt; ValueError says what is wrong with it."""
        with open(os.path.join(self.receipts, name), "rb") as handle:
            receipt = parse_json(handle.read())
        if isinstance(receipt, dict) and isinstance(receipt.get("schema_version"), int) and receipt["schema_version"] > VERSION:
            raise ValueError("it was written by a newer version; update the plugin")
        wrong = schema.check(receipt, "receipt.schema.json")
        if wrong:
            raise ValueError(wrong[0])
        if receipt["digest"] != digest_of(receipt):
            raise ValueError("its digest does not fit")
        if _file_name(receipt) != name or not receipt["id"].startswith(PREFIXES[receipt["kind"]] + "-"):
            raise ValueError("it has the name of another receipt")
        if receipt["repo_id"] != self.repo_id:
            raise ValueError("it is about another repository")
        return receipt

    shared_locked = lambda self: self.locked(fcntl.LOCK_SH) if os.path.lexists(self.lock) else contextlib.nullcontext()  # without one nobody has written here yet
    def load(self, is_locked: bool = False) -> Ledger:  # as of one moment, or a run that ends between the look at the files and at who is alive would be lost
        with contextlib.nullcontext() if is_locked else self.shared_locked():
            return self._load_unlocked()

    def _load_unlocked(self) -> Ledger:
        """Only below the lock. A receipt that cannot be read is told apart, because nobody knows what it held."""
        ledger = Ledger()
        if os.path.lexists(self.receipts):
            private_dir(self.receipts)
        for name in self._names():
            try:
                ledger.receipts.append(_attributed(self._read(name)))
            except (OSError, ValueError) as error:
                ledger.corrupt.append("%s: %s" % (os.path.join(self.receipts, name), error))
        finished = {review["body"]["run_id"] for review in ledger.of("review")}
        now = base.now_ns()
        ledger.states = {run["id"]: self._state(run, finished, now) for run in ledger.of("started")}
        return ledger

    def _state(self, run: dict, finished: set, now: int) -> str:
        if run["id"] in finished:
            return "finished"
        # A process that is there is there, whatever the clock says: a computer may have slept. The host has none to look at.
        alive = now < run["body"]["deadline_ns"] if run["body"]["source"] == "host" else _is_held(os.path.join(self.runs, run["id"] + ".lock"))
        return "running" if alive else "abandoned"

    def _write(self, kind: str, subject: dict | None, body: dict, receipt_id: str | None) -> str:
        """Only below the lock. The time goes up even when the clock was set back."""
        times = [int(match.group(1)) for match in map(FILE_NAME.match, self._names()) if match]
        receipt = {
            "schema_version": VERSION, "kind": kind, "id": receipt_id or base.new_id(PREFIXES[kind]),
            "created_ns": max([base.now_ns()] + [last + 1 for last in times[-1:]]),
            "repo_id": self.repo_id, "cli_version": base.cli_version(),
            "state_overridden": "COFLEET_STATE_DIR" in os.environ, "subject": subject, "body": body,
        }
        receipt["digest"] = digest_of(receipt)
        wrong = schema.check(receipt, "receipt.schema.json")
        if wrong:
            raise SwarmError("internal", "the receipt would not be valid: %s" % "; ".join(wrong[:3]))
        try:
            return base.durable_write(self.receipts, _file_name(receipt), canonical(receipt) + b"\n")
        except OSError as error:
            raise SwarmError("state_unwritable", "cannot write the receipt (%s)" % error.strerror)

    def append(self, kind: str, subject: dict | None, body: dict, check: Callable | None = None, receipt_id: str | None = None) -> str:
        """Write a receipt and give its path. `check` looks at the ledger below the same lock, and raises to refuse."""
        with self.locked():
            if check:
                check(self._load_unlocked())
            return self._write(kind, subject, body, receipt_id)

    def begin(self, run_id: str) -> Run:
        """Only below the lock, so no file is made and not held yet. No run's name is used twice: one that nobody holds is of a dead run, and goes."""
        lock, names = os.path.join(self.runs, run_id + ".lock"), _listed(self.runs)
        run = Run("", _open_lock(lock), lock)
        fcntl.flock(run.descriptor, fcntl.LOCK_EX)  # waits at most for the moment in which `_is_held` tries it
        for path in [os.path.join(self.runs, name) for name in names if SINGLE_USE.match(name)]:
            with contextlib.suppress(OSError), open(path, "rb") as handle:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)  # shared, or whoever counts the runs would take this for one
                os.unlink(path)
        return run

    def admit(self, run_id: str, subject: dict, body: dict, check: Callable) -> Run:
        """Let a run in: whatever happens from here on, it was started and counts."""
        with self.locked():
            check(self._load_unlocked())
            run = self.begin(run_id) if body["source"] == "cli" else Run("", None)
            try:
                run.receipt = self._write("started", subject, body, run_id)
            except BaseException:
                run.release()
                raise
            return run
