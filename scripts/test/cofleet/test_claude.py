import sys; sys.dont_write_bytecode = True
import json
import os
import shutil
import subprocess
import unittest
from unittest import mock

from _support import TempCase, environment, finding, report

from cofleet import backends, config, proc, schema
from cofleet.backends import RunRequest, ViewChange, ViewIndex, claude
from cofleet.backends.claude import ClaudeBackend, is_same_model, merge, normalize

TOKEN = "0" * 32
MODEL = "claude-opus-5-6"
# From a run of Claude Code 2.1.358 with --no-session-persistence. Every event names the first of these ids, and the results that were
# too long lay below the second, which nothing else names. The path here is a made-up one; the words around it are as they came.
NAMED, LAID = "4593fe4a-e61f-4af8-a052-2d40d5b2648b", "53e6c321-a576-45d1-b041-87500c8388d6"
PERSISTED = "<persisted-output>\nOutput too large (20.6KB). Full output saved to: %s\n\nPreview (first 2KB):\n%s\n...\n</persisted-output>"


def change(path="src/a.py", status="M", patch="diffs/0001.patch", patch_lines=10, head=30, base=20, reason=None, mode=False):
    return ViewChange(path, status, patch, patch_lines, head if status != "D" else None, base if status != "A" else None, reason, mode)


class Stream(TempCase):
    """Events as Claude Code writes them, and what they come to."""

    session = "s"

    def setUp(self):
        super().setUp()
        self.view = os.path.join(self.tmp, "view")
        self.events, self.count = [], 0

    def add(self, kind, message=None, **more):
        self.events.append(dict({"type": kind, "session_id": self.session},**({"message": message} if message else {}), **more))

    def start(self, **more):
        self.add("system", subtype="init", **dict({"tools": ["Read", "Grep", "Glob", "StructuredOutput"], "mcp_servers": [], "model": MODEL}, **more))

    def use(self, name, model=MODEL, parent=None, **given):
        self.count += 1
        self.add("assistant", {"role": "assistant", "model": model, "content": [
            {"type": "text", "text": "I look."}, {"type": "tool_use", "id": "t%d" % self.count, "name": name, "input": given}]}, parent_tool_use_id=parent)
        return "t%d" % self.count

    def give(self, use, content, detail=None, error=False):
        block = {"type": "tool_result", "tool_use_id": use, "content": content}
        self.add("user", {"role": "user", "content": [dict(block, is_error=True) if error else block]}, **({"tool_use_result": detail} if detail else {}))

    def read(self, path, first=1, last=10, how="detail", error=False):
        """One Read, with its range in the detail of the event, in the numbers of the text, or nowhere."""
        use = self.use("Read", file_path=path)
        lines = range(first, last + 1)
        text = "\n".join("%6d%s%s" % (n, "\t" if how != "arrow" else "\u2192", "x") for n in lines) + "\n\n<system-reminder>\n7\tx\n</system-reminder>"
        detail = {"type": "text", "file": {"filePath": path, "content": "x\n" * (len(lines) - 1) + "x", "numLines": len(lines), "startLine": first, "totalLines": 99}}
        content = [{"type": "text", "text": text}] if how == "blocks" else text
        self.give(use, "no numbers" if how in ("detail", "nothing") else content, detail if how == "detail" else None, error)

    def end(self, value=None, **more):
        self.add("result", **dict({"subtype": "success", "is_error": False, "structured_output": value or report(), "total_cost_usd": 0.5}, **more))

    def result(self, *changes, asked=None, effort=None, chosen=True):
        view = ViewIndex(self.view, TOKEN, tuple(changes) or (change(),))
        request = RunRequest("p", self.view, {}, asked, effort, None, chosen)
        lines = [json.dumps(event).encode() + b"\n" for event in self.events]
        return ClaudeBackend().read(lines, view, request)

    def codes(self, *changes, **options):
        return [code for code, _ in self.result(*changes, **options).problems]


class Reads(Stream):
    def unread(self, *changes):
        self.end()
        found = self.result(*changes)
        self.assertEqual([code for code, _ in found.problems], ["unread_files"] if found.coverage["unread"] else [])
        return found.coverage["unread"]

    def setUp(self):
        super().setUp()
        self.start()

    def test_a_patch_read_whole_in_each_form(self):
        for how in ("detail", "text", "arrow", "blocks"):
            for path in ("diffs/0001.patch", "./diffs/../diffs/0001.patch", os.path.join(self.view, "diffs/0001.patch")):
                del self.events[1:]
                self.read(path, how=how)
                self.assertEqual(self.unread(), [], (how, path))
        self.assertEqual(self.result().reads, [{"path": "diffs/0001.patch", "ranges": [[1, 10]]}])

    def test_a_mac_has_two_names_for_its_temporary_directory(self):
        self.view = "/private/tmp/v"
        self.read("/tmp/v/diffs/0001.patch")
        self.assertEqual(self.unread(), [])

    def test_a_part_and_parts_that_join(self):
        self.read("diffs/0001.patch", 1, 6)
        self.assertEqual(self.unread(), ["src/a.py"])
        self.events.pop()
        self.read("diffs/0001.patch", 7, 10, how="text")
        self.assertEqual(self.unread(), [])
        del self.events[1:]
        self.read("diffs/0001.patch", 1, 5)
        self.read("diffs/0001.patch", 7, 10)
        self.assertEqual(self.unread(), ["src/a.py"])

    def test_what_counts_as_nothing(self):
        def nothing(act):
            del self.events[1:]
            act()
            self.assertEqual(self.unread(), ["src/a.py"])

        nothing(lambda: self.read("diffs/0001.patch", error=True))
        nothing(lambda: self.read("diffs/0001.patch", how="nothing"))
        nothing(lambda: self.use("Read", file_path="diffs/0001.patch"))
        nothing(lambda: self.read("diffs/0002.patch"))
        nothing(lambda: self.give(self.use("Grep", path="diffs/0001.patch"), "1\tx"))
        nothing(lambda: (self.use("Glob"), self.give("t99", "1\tx")))

    def test_the_detail_cannot_say_more_than_came_back(self):
        use = self.use("Read", file_path="diffs/0001.patch")
        self.give(use, "x", {"file": {"startLine": 1, "numLines": 10, "content": "one\ntwo"}})
        self.assertEqual(self.unread(), ["src/a.py"])
        self.assertEqual(self.result().reads[0]["ranges"], [[1, 2]])

    def test_a_line_end_at_the_end_begins_no_line(self):
        for content, last in (("one\ntwo", 2), ("one\ntwo\n", 2), ("one\n\n", 2), ("\n", 1), ("", None)):
            del self.events[1:]
            self.give(self.use("Read", file_path="diffs/0001.patch"), "x", {"file": {"startLine": 1, "numLines": 10, "content": content}})
            self.end()
            self.assertEqual(self.result().reads[0]["ranges"], [[1, last]] if last else [], repr(content))
            self.assertEqual(self.result(change(patch_lines=3)).coverage["unread"], ["src/a.py"], repr(content))

    def test_two_results_in_one_event(self):
        uses = [self.use("Read", file_path="diffs/000%d.patch" % n) for n in (1, 2)]
        blocks = [{"type": "tool_result", "tool_use_id": use, "content": "\n".join("%d\tx" % n for n in range(1, 11))} for use in uses]
        self.add("user", {"role": "user", "content": blocks}, tool_use_result={"file": {"startLine": 1, "numLines": 99}})
        self.assertEqual(self.unread(change(), change("src/b.py", patch="diffs/0002.patch", patch_lines=11)), ["src/b.py"])

    def test_the_file_itself_will_do_too_by_what_became_of_it(self):
        added, deleted, modified = change(status="A"), change(status="D"), change()
        self.read("files/src/a.py", 1, 30)
        self.assertEqual([self.unread(one) for one in (added,)], [[]])
        self.events.pop()
        self.assertEqual(self.unread(modified), ["src/a.py"])
        self.events.pop()
        self.assertEqual(self.unread(deleted), ["src/a.py"])
        self.events.pop()
        self.read("base/src/a.py", 1, 20)
        self.assertEqual(self.unread(modified), [])
        self.events.pop()
        self.assertEqual(self.unread(deleted), [])

    def read_empty(self, path, error=False):
        """What Claude Code says of a file without a line: there is no range in it."""
        self.give(self.use("Read", file_path=path), "<system-reminder>Warning: the file exists but the contents are empty.</system-reminder>", error=error)

    def after(self, one, *acts):
        """The files that are unread when only these were done."""
        del self.events[1:]
        self.use("Glob", pattern="**")
        for act in acts:
            act()
        return self.unread(one)

    def test_a_file_without_a_line_has_to_be_opened_too(self):
        added, deleted = change(status="A", patch_lines=3, head=0), change(status="D", patch_lines=3, base=0)
        for one, side in ((added, "files/src/a.py"), (deleted, "base/src/a.py")):
            self.assertEqual(self.after(one), ["src/a.py"], "nobody looked at anything")
            self.assertEqual(self.after(one, lambda: self.read_empty(side, error=True)), ["src/a.py"])
            self.assertEqual(self.after(one, lambda: self.read_empty("files/src/b.py")), ["src/a.py"])
            self.assertEqual(self.after(one, lambda: self.read_empty(side)), [])
            self.assertEqual(self.result().reads, [{"path": side, "ranges": []}])
            self.assertEqual(self.after(one, lambda: self.read("diffs/0001.patch", 1, 3)), [])
        self.assertEqual(self.after(added, lambda: self.read_empty("base/src/a.py")), ["src/a.py"])

    def test_a_file_that_was_emptied(self):
        """What is gone stands in base/ alone, and that it is gone shows only in files/."""
        emptied, filled = change(head=0), change(base=0)
        old, new = (lambda: self.read("base/src/a.py", 1, 20)), (lambda: self.read_empty("files/src/a.py"))
        self.assertEqual(self.after(emptied), ["src/a.py"])
        self.assertEqual(self.after(emptied, new), ["src/a.py"])
        self.assertEqual(self.after(emptied, old), ["src/a.py"])
        self.assertEqual(self.after(emptied, old, new), [])
        self.assertEqual(self.after(emptied, lambda: self.read("diffs/0001.patch")), [])
        self.assertEqual(self.after(filled, lambda: self.read("files/src/a.py", 1, 30)), ["src/a.py"])
        self.assertEqual(self.after(filled, lambda: self.read("files/src/a.py", 1, 30), lambda: self.read_empty("base/src/a.py")), [])

    def test_a_mode_shows_in_the_patch_alone(self):
        """Nothing in the snapshot is executable: who has read both sides has not seen 100644 become 100755."""
        def sides():
            self.read("files/run.sh", 1, 5)
            self.read("base/run.sh", 1, 5)

        for lines in (3, 12):  # nothing but the mode, or the content as well
            one = change("run.sh", patch_lines=lines, head=5, base=5, mode=True)
            self.assertEqual(self.after(one, sides), ["run.sh"])
            self.assertEqual(self.after(one, sides, lambda: self.read("diffs/0001.patch", 1, lines - 1)), ["run.sh"])
            self.assertEqual(self.after(one, lambda: self.read("diffs/0001.patch", 1, lines)), [])
        self.assertEqual(self.after(change("run.sh", patch_lines=12, head=5, base=5), sides), [])

    def test_the_mode_of_a_file_that_came_or_went_too(self):
        for status, side in (("A", "files/run.sh"), ("D", "base/run.sh")):
            for mode, expected in ((True, ["run.sh"]), (False, [])):
                one = change("run.sh", status=status, patch_lines=12, head=5, base=5, mode=mode)
                self.assertEqual(self.after(one, lambda: self.read(side, 1, 5)), expected, (status, mode))
                self.assertEqual(self.after(one, lambda: self.read("diffs/0001.patch", 1, 12)), [])

    def test_a_deleted_file_through_its_patch(self):
        self.read("diffs/0001.patch")
        self.assertEqual(self.unread(change(status="D")), [])

    def test_what_nobody_can_read_is_not_unread(self):
        self.read("diffs/0001.patch")
        self.end()
        found = self.result(change(), change("logo.png", patch=None, reason="binary"))
        self.assertEqual(found.problems, [])
        self.assertEqual(found.coverage, {"changed": 2, "covered": 1, "unread": [], "not_checkable": [{"path": "logo.png", "reason": "binary"}]})

    def test_ranges(self):
        self.assertEqual(merge([(5, 9), (1, 4), (20, 30), (22, 25)]), [[1, 9], [20, 30]])
        self.assertEqual(merge([]), [])


class Outside(Stream):
    """Where a tool looked. The snapshot is all that a reviewer may see."""

    TOOLS = {"Read": "file_path", "Grep": "path", "Glob": "path"}

    def look(self, name, place, error=False):
        return self.call(name, {self.TOOLS[name]: place} if place is not None else {"pattern": "x"}, error)

    def call(self, name, given, error=False):
        """The problems of a run that has read everything, and has used one tool besides."""
        self.events = []
        self.start()
        self.read("diffs/0001.patch")
        use = self.use(name, **given)
        if error is not None:
            self.give(use, "1\tx", error=error)
        self.end()
        return self.codes()

    def test_what_came_back_from_elsewhere_is_a_violation_and_what_was_refused_is_none(self):
        for name in self.TOOLS:
            for place in ("/etc/passwd", "..", "../view2/files", "files/../../x", self.view + "2/files", "~", "~/.ssh/config", os.path.dirname(self.view)):
                self.assertEqual(self.look(name, place), ["isolation_violation"], (name, place))
                self.assertEqual(self.result().problems[0][1], "it looked outside of the snapshot: %s %s" % (name, place))
                self.assertEqual(self.look(name, place, error=True), [], (name, place))
                self.assertEqual(self.look(name, place, error=None), [], "nothing came back")

    def test_the_snapshot_itself_and_what_is_in_it(self):
        for name in self.TOOLS:
            for place in (".", "./", "files", "files/../base", "files/~", self.view, self.view + "/", os.path.join(self.view, "files"), "", None):
                self.assertEqual(self.look(name, place), [], (name, place))
        self.view = "/private/tmp/v"
        for place in ("/tmp/v", "/tmp/v/files", "/private/tmp/v"):
            self.assertEqual(self.look("Grep", place), [], place)
        self.assertEqual(self.look("Grep", "/tmp/v2"), ["isolation_violation"])

    def test_a_pattern_that_leads_elsewhere(self):
        """The place is the snapshot, or is not named at all, and the pattern still brings back what lies outside."""
        patterns = ("/Users/somebody/**", "/etc/*", "../**", "../*.py", "..", "files/../../*", "files/**/..", "~/**", "~/.ssh/*", "~",
                    "{..,files}/*", "files/{a,../../..}/*", "{/etc,files}/*", "{files,~}/*", "\\../*")
        for name, key in (("Glob", "pattern"), ("Grep", "glob")):
            for pattern in patterns:
                for place in ({}, {"path": self.view}, {"path": "files"}):
                    given = dict(dict({"pattern": "x"}, **place), **{key: pattern})
                    self.assertEqual(self.call(name, given), ["isolation_violation"], (name, given))
                    self.assertEqual(self.result().problems[0][1], "it looked outside of the snapshot: %s %s" % (name, pattern))
                self.assertEqual(self.call(name, given, error=True), [], (name, given))
                self.assertEqual(self.call(name, given, error=None), [], "nothing came back")
        self.assertEqual(self.call("Glob", {"pattern": self.view + "/files/**"}), ["isolation_violation"], "one from the root counts wherever it leads")
        self.assertEqual(self.call("Glob", {"pattern": "*.py", "path": "/etc"}), ["isolation_violation"])

    def test_a_pattern_that_stays(self):
        for pattern in ("**/*.py", "*", "files/**", "*.{ts,tsx}", "{files,base}/**/*.md", "a..b/*", "files/.../x", "x..", "back~", "[a-z]*", ".*", 7, None):
            self.assertEqual(self.call("Glob", {"pattern": pattern}), [], pattern)
            self.assertEqual(self.call("Grep", {"pattern": "x", "glob": pattern}), [], pattern)
        for text in ("/etc/passwd", "../x", "~/.ssh"):
            self.assertEqual(self.call("Grep", {"pattern": text}), [], "that is what it looks for, and not where")

    def test_a_patch_from_elsewhere_is_not_read(self):
        for place in ("/elsewhere/diffs/0001.patch", "../view2/diffs/0001.patch"):
            self.events = []
            self.start()
            self.read(place)
            self.end()
            self.assertEqual(self.codes(), ["isolation_violation", "unread_files"])


class Spilled(Stream):
    """A result that was too long for the model lies in a file of Claude Code. The session may open its own with Read or Grep, and nothing else."""

    def setUp(self):
        super().setUp()
        self.folder = os.environ["CLAUDE_CONFIG_DIR"]
        self.projects = os.path.join(self.folder, "projects")
        self.slug = claude._slug(self.view)
        self.own = os.path.join(self.projects, self.slug, "s", "tool-results")
        self.place = self.spill(self.own, "toolu_abc123.txt")

    def spill(self, *parts):
        return self.put(os.path.join(*parts), "1\tx\n")

    def laid(self, name="toolu_big.txt"):
        """Where a session without persistence puts a result: below an id that no event names."""
        return os.path.join(self.projects, self.slug, LAID, "tool-results", name)

    def steps(self, place):
        """Every directory from that of Claude Code down to a place, and the place."""
        found = [self.folder]
        for part in os.path.relpath(place, self.folder).split("/"):
            found.append(os.path.join(found[-1], part))
        return found

    def says(self, text, use=None, error=False, **event):
        """Something to do before a look: a call gives this back, in an event that has these keys."""
        def act():
            self.give(use or self.use("Grep", pattern="x", path="files"), text, error=error)
            self.events[-1].update(event)
        return act

    def announced(self, place, **more):
        return self.says(PERSISTED % (place, "x"), **more)

    def look(self, place, name="Read", key="file_path", before=()):
        """The problems of a run that has read everything, and has used one tool besides, after what was done `before`."""
        self.events = []
        self.start()
        self.read("diffs/0001.patch")
        for act in before:
            act()
        self.give(self.use(name, **{key: place}), "1\tx")
        self.end()
        return self.codes()

    def seen(self):
        stream = claude._Stream(ViewIndex(self.view, TOKEN, (change(),)))
        for event in self.events:
            stream.add(json.dumps(event).encode())
        return stream

    def test_its_own_may_be_read_and_is_no_evidence(self):
        for name in ("toolu_abc123.txt", "b07y2j12.txt", "out_1.json"):
            place = self.spill(self.own, name)
            self.assertEqual(self.look(place), [], name)
            self.assertEqual(self.result().reads, [{"path": "diffs/0001.patch", "ranges": [[1, 10]]}], name)
            self.use("Read", file_path=place)  # without a result, so that it would still be waited for
            seen = self.seen()
            self.assertEqual((seen.asked, seen.outside, seen.escaped), ({}, {}, []), name)
            self.assertEqual((seen.read, list(seen.ranges)), ({"diffs/0001.patch"}, ["diffs/0001.patch"]), name)

    def test_the_name_that_a_directory_gets(self):
        for root, name in (("/private/var/folders/1x/T/cofleet-view-a_b.c", "-private-var-folders-1x-T-cofleet-view-a-b-c"),
                           ("/none/\u00fc x/", "-none---x")):
            self.assertEqual(claude._slug(root), name)
        os.symlink(self.view, os.path.join(self.tmp, "link"))
        self.assertEqual(claude._slug(os.path.join(self.tmp, "link")), self.slug, "Claude Code sees where it really is")

    def test_a_run_without_persistence(self):
        """The events name one id and the directory another, and what was laid aside is gone by the time that anybody looks."""
        self.session, place = NAMED, self.spill(self.laid())
        said = [self.announced(place)]
        self.assertEqual(self.look(place, before=said), [], "it is still there")
        self.assertEqual(self.look(place), ["isolation_violation"], "it is there, and nobody has said whose it is")
        for step in reversed(self.steps(place)[1:]):
            (os.unlink if os.path.isfile(step) else shutil.rmtree)(step)
            self.assertEqual(self.look(place, before=said), [], step)
            self.assertEqual(self.result().reads, [{"path": "diffs/0001.patch", "ranges": [[1, 10]]}], "it is no evidence")
            self.assertEqual(self.look(place), ["isolation_violation"], step)
        shutil.rmtree(self.folder)
        self.assertEqual(self.look(place, before=said), ["isolation_violation"], "there is no Claude Code here")

    def test_one_below_its_own_id_that_is_gone(self):
        gone = os.path.join(self.own, "toolu_gone.txt")
        self.assertEqual(self.look(gone), ["isolation_violation"])
        self.assertEqual(self.look(gone, before=[self.announced(self.place)]), ["isolation_violation"], "that was another one")
        self.assertEqual(self.look(gone, before=[self.announced(gone)]), [])

    def test_an_announcement_in_other_words(self):
        place = self.laid()
        names = (place, claude._plain(place), place.replace("/tool-results/", "//tool-results/./"))
        for said in names:
            for asked in (*names, "~/.claude/projects/%s/%s/tool-results/toolu_big.txt" % (self.slug, LAID)):
                self.assertEqual(self.look(asked, before=[self.announced(said)]), [], (said, asked))
        blocks = [{"type": "text", "text": PERSISTED % (place, "x")}]
        self.assertEqual(self.look(place, before=[self.says(blocks)]), [])
        said = PERSISTED % (place, "x")
        for text in (said, said.replace("\n", "\r\n"), said.replace("20.6KB", "1.2MB"), said.replace("20.6KB", "51200 bytes")):
            self.assertEqual(self.look(place, before=[self.says(text)]), [], repr(text))
        self.assertEqual(self.look(place, before=[self.announced(place), self.announced(self.laid("toolu_next.txt"))]), [], "both count")

    def test_an_id_with_a_blank_around_it_is_that_of_another_session(self):
        place = self.laid()
        for padded in (" s ", " s", "s ", "s\n", "\ts"):
            self.assertEqual(self.look(place, before=[self.announced(place, session_id=padded)]), ["isolation_violation"], repr(padded))
            self.assertEqual(self.seen().spills.paths, set(), repr(padded))
        self.assertEqual(self.look(place, before=[self.announced(place, session_id="s")]), [])
        self.assertEqual(self.seen().spills.paths, {place})

    def test_nor_is_one_without_it_that_of_a_session_whose_id_has_a_blank(self):
        place = self.laid()
        for padded in (" s ", " s", "s ", "s\n", "\ts"):
            self.session = padded
            self.assertEqual(self.look(place, before=[self.announced(place, session_id="s")]), ["isolation_violation"], repr(padded))
            seen = self.seen()
            self.assertEqual((seen.session_id, seen.spills.paths), (padded, set()))
            self.assertEqual(self.look(self.place), ["isolation_violation"], "that is there, and lies below the id without it")
            self.assertEqual(self.look(place, before=[self.announced(place)]), [], "the same to the letter")

    def test_where_sessions_are_kept_no_other_id_counts(self):
        """A file of the worktree can say the very words of an announcement, and what another session was given is still there."""
        for folder, is_own in (("s", True), (LAID, False)):
            place = self.spill(self.projects, self.slug, folder, "tool-results", "toolu_big.txt")
            block = {"type": "tool_result", "tool_use_id": "t1", "content": PERSISTED % (place, "x")}
            for any_session in (True, False):
                is_open, spills = is_own or any_session, claude._Spills()
                spills.asked("t1")
                spills.told("s", {"session_id": "s"}, block, self.view, any_session=any_session)
                self.assertEqual(spills.paths, {place} if is_open else set(), (folder, any_session))
                self.assertEqual(claude._own_output(place, "s", self.view, {place}, any_session=any_session), is_open, (folder, any_session))
                self.assertEqual(claude._stray("Read", {"file_path": place}, self.view, "s", {place}, any_session=any_session),
                                 None if is_open else place, (folder, any_session))

    def test_persisted_implement_may_read_or_grep_its_own_transcript_only(self):
        """Auto-compaction in long persisted implement runs reads or greps its own <session_id>.jsonl; foreign/review runs stay isolated."""
        own = self.spill(self.projects, self.slug, "s.jsonl")
        foreign_session = self.spill(self.projects, self.slug, "other.jsonl")
        foreign_project = self.spill(self.projects, "-other-project", "s.jsonl")
        missing = os.path.join(self.projects, self.slug, "missing.jsonl")
        tilde = "~/.claude/projects/%s/s.jsonl" % self.slug
        for path in (own, tilde):
            self.assertIsNone(claude._stray("Read", {"file_path": path}, self.view, "s", any_session=False), path)
            self.assertIsNone(claude._stray("Grep", {"path": path, "pattern": "x"}, self.view, "s", any_session=False), path)
            self.assertIsNone(claude._stray("Grep", {"path": path, "pattern": "x", "glob": "*.jsonl"}, self.view, "s", any_session=False), path)
            self.assertEqual(claude._stray("Glob", {"path": path, "pattern": "*"}, self.view, "s", any_session=False), path)
            self.assertEqual(claude._stray("Read", {"file_path": path}, self.view, "s", any_session=True), path, "review/architect stay strict")
            self.assertEqual(claude._stray("Grep", {"path": path, "pattern": "x"}, self.view, "s", any_session=True), path)
        self.assertEqual(claude._stray("Grep", {"path": own, "pattern": "x", "glob": "../*.jsonl"}, self.view, "s", any_session=False), own)
        for bad in (foreign_session, foreign_project, missing, os.path.join(self.projects, self.slug, "..", self.slug, "s.jsonl")):
            for tool, key in (("Read", "file_path"), ("Grep", "path")):
                self.assertEqual(claude._stray(tool, {key: bad}, self.view, "s", any_session=False), bad, (tool, bad))
        for sid in (None, "", " s ", "../s"):
            self.assertEqual(claude._stray("Read", {"file_path": own}, self.view, sid, any_session=False), own, repr(sid))
        link = os.path.join(self.projects, self.slug, "link.jsonl")
        os.symlink(own, link)
        self.assertEqual(claude._stray("Read", {"file_path": link}, self.view, "link", any_session=False), link)
        self.assertEqual(self.look(own), ["isolation_violation"], "review stream still rejects s.jsonl")

    def settle(self, folder):
        """Let the settings lie in a directory of the snapshot from now on, with a result of this session in them."""
        self.folder = os.path.join(self.view, folder)
        self.projects = os.path.join(self.folder, "projects")
        scope = environment(CLAUDE_CONFIG_DIR=self.folder)
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)
        return self.spill(self.projects, self.slug, "s", "tool-results", "toolu_abc123.txt")

    def test_its_own_is_no_evidence_either_when_the_settings_lie_in_the_snapshot(self):
        own, laid = self.settle("cfg"), self.laid()
        for place, before in ((own, ()), (laid, (self.announced(laid),))):
            self.assertEqual(self.look(place, before=before), [], place)
            self.assertEqual(self.result().reads, [{"path": "diffs/0001.patch", "ranges": [[1, 10]]}], place)
            self.use("Read", file_path=place)
            seen = self.seen()
            self.assertEqual((seen.asked, seen.outside, seen.escaped), ({}, {}, []), place)
        self.assertEqual(self.look(laid), ["isolation_violation"], "nobody has said whose it is")

    def test_what_else_lies_there_stays_outside_when_the_settings_lie_in_the_snapshot(self):
        own, name = self.settle("cfg"), "toolu_abc123.txt"
        foreign = self.spill(self.projects, "-other-project", "s", "tool-results", name)
        other = self.spill(self.projects, self.slug, "other", "tool-results", name)
        log = self.spill(self.projects, self.slug, "s.jsonl")
        for place in (foreign, other, log, self.projects, os.path.relpath(foreign, self.view), foreign.replace("/cfg/projects/", "/CFG/Projects/"),
                      os.path.join(self.view, "files/../cfg/projects/x.txt")):
            self.assertEqual(self.look(place), ["isolation_violation"], place)
        self.assertEqual(self.look(foreign, before=[self.announced(foreign)]), ["isolation_violation"], "of another project it opens nothing")
        for place in ("cfg/settings.json", "cfg/projects2/x.txt", "projects/x.txt", "files/a\0b", "files/\ud800"):
            self.assertEqual(self.look(place), [], repr(place))
        self.assertEqual(self.look(own, "Grep", "path"), [], "own spilled file may be grepped")
        self.assertEqual(self.look(foreign, "Grep", "path"), ["isolation_violation"], "foreign spilled file may not be grepped")
        for file in (own, foreign):
            folder = os.path.dirname(file)
            below = os.path.relpath(folder, self.view)
            for tool, key, place in (("Grep", "path", folder), ("Grep", "path", below), ("Grep", "glob", below + "/*.txt"),
                                     ("Glob", "path", folder), ("Glob", "path", self.projects), ("Glob", "pattern", below + "/*"),
                                     ("Glob", "pattern", "cfg/projects/**"), ("Glob", "pattern", "cfg/pro\\jects/*/s/tool-results/*")):
                self.assertEqual(self.look(place, tool, key), ["isolation_violation"], (tool, key, place))
        self.assertEqual(self.search("Glob", pattern="projects/**", path="cfg"), ["isolation_violation"])
        self.assertEqual(self.search("Glob", pattern="projects/**", path="files"), [])

    def search(self, name, **given):
        """The problems of a run that has read everything, and has searched once besides."""
        self.events = []
        self.start()
        self.read("diffs/0001.patch")
        self.give(self.use(name, **given), "1\tx")
        self.end()
        return self.codes()

    def test_a_search_that_has_what_sessions_were_given_below_it(self):
        """Where it begins decides, and not its pattern: what {a,b} or p* brings back is not worked out here."""
        self.settle("cfg")
        searches = (
            ("Grep", {"path": "cfg", "pattern": "."}, "cfg"), ("Grep", {"path": "CFG/", "pattern": "."}, "CFG/"),
            ("Grep", {"path": "src/../cfg", "pattern": "."}, "src/../cfg"), ("Grep", {"path": self.folder, "pattern": "."}, self.folder),
            ("Grep", {"path": ".", "pattern": "."}, "."), ("Grep", {"path": self.view, "pattern": "."}, self.view),
            ("Grep", {"pattern": "."}, self.view), ("Grep", {"path": "", "pattern": "."}, self.view),
            ("Grep", {"pattern": ".", "glob": "src/**"}, "src/**"), ("Glob", {"pattern": "**/*.py"}, "**/*.py"),
            ("Glob", {"pattern": "{cfg/projects,src}/**"}, "{cfg/projects,src}/**"), ("Glob", {"pattern": "cfg/p*/**"}, "cfg/p*/**"),
            ("Glob", {"path": "cfg", "pattern": "p*/**"}, "cfg"),
        )
        for folder in (self.folder, self.folder + "/", os.path.join(self.view, "src", "..", "cfg")):
            with environment(CLAUDE_CONFIG_DIR=folder):
                for name, given, shown in searches:
                    self.assertEqual(claude._stray(name, given, self.view), shown, (folder, name, given))
                    self.assertEqual(self.search(name, **given), ["isolation_violation"], (folder, name, given))
                    self.assertEqual(self.result().problems[0][1], "it looked outside of the snapshot: %s %s" % (name, shown))
                for name, given in (("Grep", {"path": "src", "pattern": "."}), ("Grep", {"path": "cfg/projects2", "pattern": "."}),
                                    ("Grep", {"path": "projects", "pattern": "."}), ("Glob", {"path": "src", "pattern": "{a,b}/p*/**"})):
                    self.assertIsNone(claude._stray(name, given, self.view), (folder, name, given))
                    self.assertEqual(self.search(name, **given), [], (folder, name, given))
        with environment(CLAUDE_CONFIG_DIR=os.path.join(self.tmp, "else")):
            for name, given, _ in searches:
                self.assertEqual(self.search(name, **given), [], (name, given))

    def test_a_search_behind_a_link_that_leads_above_what_sessions_were_given(self):
        os.makedirs(os.path.join(self.view, "files"))
        for link, target, codes in (("settings", self.folder, ["isolation_violation"]), ("home", self.home, ["isolation_violation"]),
                                    ("top", "/", ["isolation_violation"]), ("near", os.path.join(self.view, "files"), [])):
            os.symlink(target, os.path.join(self.view, link))
            for name, given in (("Grep", {"pattern": "x", "path": link}), ("Grep", {"pattern": "x", "glob": link + "/p*"}),
                                ("Glob", {"pattern": "*", "path": link}), ("Glob", {"pattern": link + "/**"})):
                self.assertEqual(self.search(name, **given), codes, (link, name, given))

    def test_a_link_in_the_snapshot_that_leads_to_what_sessions_were_given(self):
        os.makedirs(self.view)
        os.symlink(self.projects, os.path.join(self.view, "away"))
        for place in ("away", "away/%s/s/tool-results/toolu_abc123.txt" % self.slug):
            for name, key in (("Read", "file_path"), ("Grep", "path"), ("Glob", "path")):
                self.assertEqual(self.look(os.path.join(self.view, place), name, key), ["isolation_violation"], (name, place))
        own = self.settle("cfg")
        os.symlink(self.folder, os.path.join(self.view, "link"))
        with environment(CLAUDE_CONFIG_DIR=os.path.join(self.view, "link")):
            for place in (own, own.replace("/cfg/", "/link/")):
                self.assertEqual(self.look(place), ["isolation_violation"], place)

    def test_a_path_that_is_not_absolute_does_not_say_where_the_settings_lie(self):
        """Claude Code would find others in each directory that it runs in, so no place can be held against them. It takes ~ for a name."""
        own = self.settle("cfg")
        for env, name in (({"CLAUDE_CONFIG_DIR": "cfg"}, "CLAUDE_CONFIG_DIR"), ({"CLAUDE_CONFIG_DIR": "./cfg/"}, "CLAUDE_CONFIG_DIR"),
                          ({"CLAUDE_CONFIG_DIR": "~/cfg"}, "CLAUDE_CONFIG_DIR"), ({"HOME": "home"}, "HOME"), ({"CLAUDE_CONFIG_DIR": None, "HOME": "home"}, "HOME")):
            with environment(**env):
                for call, *given in ((claude._settings_dir,), (claude.check_settings_root, self.view), (claude._in_settings_projects, own, self.view),
                                     (self.look, own), (self.search, "Grep")):
                    error = self.assertRaisesCode("config_invalid", call, *given)
                    self.assertIn(name + " has to be an absolute path", str(error), env)

    def test_what_is_no_announcement(self):
        place, other, head = self.laid(), self.laid("toolu_other.txt"), "<persisted-output>\nOutput too large (20.6KB)."
        acts = {
            "an error": self.announced(place, error=True),
            "a call that nobody made": self.announced(place, use="toolu_nobody"),
            "another session": self.announced(place, session_id="other"),
            "the id of the directory": self.announced(place, session_id=LAID),
            "no session": self.announced(place, session_id=None),
            "another file": self.announced(other),
            "one within the preview of another file": self.says(PERSISTED % (other, PERSISTED % (place, "x"))),
            "words in the preview": self.says(head + "\n\nPreview (first 2KB):\nFull output saved to: %s\n" % place),
            "words behind an empty line": self.says("<persisted-output>\n\nOutput too large (20.6KB). Full output saved to: %s\n" % place),
            "a preview in the second line": self.says("<persisted-output>\nPreview: Full output saved to: %s\n" % place),
            "a preview behind the size": self.says(head + " Preview: Full output saved to: %s\n" % place),
            "words before the size": self.says("<persisted-output>\nx Output too large (20.6KB). Full output saved to: %s\n" % place),
            "no size": self.says("<persisted-output>\nOutput too large. Full output saved to: %s\n" % place),
            "in place of the size": self.says("<persisted-output>\nOutput too large (Full output saved to: %s\n" % place),
            "the same words twice": self.says(head + " Full output saved to: Full output saved to: %s\n" % place),
            "a second path in the same line": self.says(head + " Full output saved to: %s Full output saved to: %s\n" % (other, place)),
            "a second head in the same line": self.says(head + " Full output saved to: %s Output too large (1KB). Full output saved to: %s\n" % (other, place)),
            "a path with a blank before it": self.announced(" " + place),
            "a path with a blank behind it": self.announced(place + " "),
            "a line of a file": self.says("     1\t" + PERSISTED % (place, "x")),
            "behind other text": self.says("x\n" + PERSISTED % (place, "x")),
            "without the mark": self.says("Output too large (20.6KB). Full output saved to: %s\n" % place),
            "a path with more behind it": self.announced(place + " or so"),
            "a path from here": self.announced(os.path.relpath(place, self.view)),
            "a path that goes up": self.announced(self.laid("../tool-results/toolu_big.txt")),
            "nothing": self.says(""),
        }
        for is_there in (False, True):
            if is_there:
                self.spill(place)
            for why, act in acts.items():
                self.assertEqual(self.look(place, before=[act]), ["isolation_violation"], (why, is_there))
            self.look(place)
            self.events.pop()
            self.announced(place)()
            self.end()
            self.assertEqual(self.codes(), ["isolation_violation"], "it was said only after the look")
            self.assertEqual(self.look(place, before=[self.announced(place)]), [], is_there)

    def test_a_link_on_what_is_left_of_the_way_is_refused(self):
        place, away = self.spill(self.laid()), os.path.join(self.tmp, "away")
        said, steps = [self.announced(place)], self.steps(place)
        for is_there in (True, False):
            if not is_there:
                os.unlink(place)
            for step in steps[:-1]:
                os.rename(step, away)
                os.symlink(away, step)
                self.assertEqual(self.look(place, before=said), ["isolation_violation"], (step, is_there))
                os.unlink(step)
                os.rename(away, step)
            self.assertEqual(self.look(place, before=said), [], is_there)
        os.symlink(os.path.join(self.tmp, "nowhere"), place)
        self.assertEqual(self.look(place, before=said), ["isolation_violation"], "a link that leads nowhere is one too")
        os.unlink(place)
        os.mkdir(place)
        self.assertEqual(self.look(place, before=said), ["isolation_violation"], "a directory")
        os.rmdir(place)
        os.rmdir(steps[-2])
        self.put(steps[-2], "x")
        self.assertEqual(self.look(place, before=said), ["isolation_violation"], "a file on the way")

    def test_what_cannot_be_looked_at_does_not_count_as_gone(self):
        place, real = self.spill(self.laid()), os.lstat

        def refuse(path, **more):
            if path == place:
                raise PermissionError(13, "Permission denied", path)
            return real(path, **more)

        with mock.patch.object(os, "lstat", refuse):
            self.assertEqual(self.look(place, before=[self.announced(place)]), ["isolation_violation"])
        self.assertEqual(self.look(place, before=[self.announced(place)]), [])

    def test_the_same_place_in_other_words(self):
        self.assertEqual(self.look("~/.claude/projects/%s/s/tool-results/toolu_abc123.txt" % self.slug), [])
        for folder in (self.folder, self.folder + "/", claude._plain(self.folder)):  # a Mac has two names for a temporary directory
            with environment(CLAUDE_CONFIG_DIR=folder):
                for place in (self.place, claude._plain(self.place)):
                    self.assertEqual(self.look(place), [], (folder, place))

    def test_the_settings_say_where_it_is(self):
        with environment(CLAUDE_CONFIG_DIR=None, HOME=None), mock.patch.object(config, "account_home", return_value=self.home):
            self.assertEqual(self.look(self.place), [])
        for folder in (os.path.join(self.tmp, "else"), "/"):
            with environment(CLAUDE_CONFIG_DIR=folder):
                self.assertEqual(self.look(self.place), ["isolation_violation"], folder)

    def test_without_a_setting_home_says_where_it_is(self):
        """Claude Code goes by the HOME that it is given, and by the home of the account only when there is none."""
        account, laid = os.path.join(self.tmp, "account"), self.laid()
        there = self.spill(account, ".claude", "projects", self.slug, "s", "tool-results", "toolu_abc123.txt")
        with mock.patch.object(config, "account_home", return_value=account):
            for home, own, other in ((self.home, self.place, there), (self.home + "/", self.place, there), (None, there, self.place), ("", there, self.place)):
                with environment(CLAUDE_CONFIG_DIR=None, HOME=home):
                    claude.check_settings_root(self.view)
                    self.assertEqual(self.look(own), [], home)
                    for before in ((), (self.announced(other),)):
                        self.assertEqual(self.look(other, before=before), ["isolation_violation"], (home, len(before)))
            with environment(CLAUDE_CONFIG_DIR=None):
                self.assertEqual(self.look(laid, before=[self.announced(laid)]), [])
                self.assertEqual(self.look(laid), ["isolation_violation"], "nobody has said whose it is")

    def test_a_home_in_the_snapshot_has_the_settings_in_it(self):
        projects = os.path.join(self.view, "home", ".claude", "projects")
        own, foreign = (self.spill(projects, slug, "s", "tool-results", "toolu_abc123.txt") for slug in (self.slug, "-other-project"))
        for home in (os.path.join(self.view, "home"), os.path.join(self.view, "home") + "/", os.path.join(self.view, "src", "..", "home")):
            with environment(CLAUDE_CONFIG_DIR=None, HOME=home):
                self.assertRaisesCode("config_invalid", claude.check_settings_root, self.view)
                for place in (foreign, os.path.relpath(foreign, self.view), projects):
                    self.assertTrue(claude._in_settings_projects(place, self.view), (home, place))
                    self.assertEqual(claude._stray("Read", {"file_path": place}, self.view, "s"), place, home)
                    self.assertEqual(self.look(place), ["isolation_violation"], (home, place))
                for place in (None, self.view, "home", "home/.claude"):
                    self.assertTrue(claude._holds_settings_projects(place, self.view), (home, place))
                self.assertEqual(claude._stray("Grep", {"pattern": "."}, self.view), self.view, home)
                self.assertEqual(self.search("Grep", pattern="."), ["isolation_violation"], home)
                self.assertEqual(self.search("Grep", pattern=".", path="src"), [], home)
                self.assertEqual(self.look(own), [], home)

    def test_the_session_is_the_first_that_is_named(self):
        other = self.spill(self.projects, self.slug, "other", "tool-results", "toolu_abc123.txt")
        for later in (None, "other"):
            for place, codes in ((self.place, []), (other, ["isolation_violation"])):
                self.look(place)
                for event in self.events[1:]:
                    event["session_id"] = later
                self.assertEqual(self.codes(), codes, (later, place))
        for blank in (None, "", " ", 7):
            self.look(self.place)
            self.events[0]["session_id"] = blank
            self.assertEqual(self.codes(), [], "the next event names it")
            for event in self.events:
                event["session_id"] = blank
            self.assertEqual(self.codes(), ["isolation_violation"], repr(blank))
        for event in self.events:
            del event["session_id"]
        self.assertEqual(self.codes(), ["isolation_violation"])
        for name in (None, "", ".", "..", "s/", "../s", "s\n", "[s]"):
            self.assertFalse(claude._own_output(self.place, name, self.view), repr(name))
        self.assertTrue(claude._own_output(self.place, "s", self.view))

    def test_what_else_lies_there_stays_outside(self):
        """Nor does it help to announce it."""
        name, slug = "toolu_abc123.txt", self.slug
        for parts in (
            ("projects", "-other-project", "s", "tool-results", name), ("projects", slug + "-", "s", "tool-results", name),
            ("projects", slug[1:], "s", "tool-results", name), ("projects", "-other-project", LAID, "tool-results", name),
            ("projects", slug, "s.jsonl"), ("settings.json",),
            ("projects", "s", "tool-results", name), ("projects", slug, "s", name), ("projects", slug, "tool-results", name),
            ("projects", slug, "s", "tool-results", "more", name), ("projects", "a", slug, "s", "tool-results", name),
            ("projects", slug, "s", "tool-results2", name), ("projects2", slug, "s", "tool-results", name),
            ("projects", slug, "s", "tool-results", "s.jsonl"), ("projects", slug, "s", "tool-results", "toolu_abc123"),
            ("projects", slug, "s", "tool-results", ".txt"), ("projects", slug, "s", "tool-results", "a.b.txt"),
            ("projects", slug, "s", "tool-results", "a.txt.sh"), ("projects", slug, "s", "tool-results", "a b.txt"),
            ("projects", slug, "a b", "tool-results", name),
        ):
            place = self.spill(self.folder, *parts)
            for before in ((), (self.announced(place),)):
                self.assertEqual(self.look(place, before=before), ["isolation_violation"], (parts, len(before)))

    def test_what_is_no_file(self):
        os.mkdir(os.path.join(self.own, "toolu_folder.txt"))
        for place in (os.path.join(self.own, "toolu_folder.txt"), os.path.join(self.own, "toolu_gone.txt"), self.own, self.own + "/"):
            self.assertEqual(self.look(place), ["isolation_violation"], place)

    def test_a_way_that_goes_up_is_refused_wherever_it_ends(self):
        self.spill(self.folder, "settings.json")
        for place in (self.own + "/../../settings.json", self.own + "/../../../../settings.json", self.own + "/../tool-results/toolu_abc123.txt",
                      "~/.claude/projects/../projects/%s/s/tool-results/toolu_abc123.txt" % self.slug, os.path.relpath(self.place, self.view)):
            for before in ((), (self.announced(place), self.announced(self.place))):
                self.assertEqual(self.look(place, before=before), ["isolation_violation"], (place, len(before)))

    def test_a_link_at_any_step_is_refused(self):
        steps = self.steps(self.place)
        self.assertEqual((len(steps), steps[-1]), (6, self.place))
        away = os.path.join(self.tmp, "away")
        for step in steps:
            os.rename(step, away)
            os.symlink(away, step)
            for folder in (self.folder, self.folder + "/", self.folder + "//", self.folder + "/."):
                with environment(CLAUDE_CONFIG_DIR=folder):
                    self.assertTrue(os.path.isfile(self.place), "the link leads to it")
                    self.assertEqual(self.look(self.place), ["isolation_violation"], (step, folder))
            os.unlink(step)
            os.rename(away, step)
        self.assertEqual(self.look(self.place), [])
        for target in (self.spill(self.folder, "settings.json"), self.place):
            evil = os.path.join(self.own, "toolu_evil.txt")
            os.symlink(target, evil)
            self.assertEqual(self.look(evil), ["isolation_violation"], target)
            os.unlink(evil)

    def test_no_other_tool_may_look_there(self):
        for file, before in ((self.place, ()), (self.place, (self.announced(self.place),)), (self.laid(), (self.announced(self.laid()),))):
            folder = os.path.dirname(file)
            self.assertEqual(self.look(file, "Grep", "path", before), [], (file, len(before)))
            self.assertIsNone(claude._stray("Grep", {"path": file, "pattern": "x", "glob": "*.txt"}, self.view, "s", {file}, any_session=True))
            self.assertEqual(claude._stray("Grep", {"path": file, "pattern": "x", "glob": "../*.txt"}, self.view, "s", {file}, any_session=True), file)
            for name, key, place in (("Grep", "path", folder), ("Grep", "glob", file),
                                     ("Glob", "path", folder), ("Glob", "path", file), ("Glob", "pattern", folder + "/*"),
                                     ("Edit", "file_path", file), ("Write", "file_path", file)):
                self.assertEqual(self.look(place, name, key, before), ["isolation_violation"], (name, key, file, len(before)))
        self.assertEqual(self.look(self.laid(), "Grep", "path"), ["isolation_violation"], "unannounced ephemeral spill may not be grepped")


class Answers(Stream):
    def judged(self, value=None, start=None, model=MODEL, asked=None, effort=None, chosen=True, **result):
        self.events = []
        self.start(**(start or {}))
        self.read("diffs/0001.patch")
        self.events[1]["message"]["model"] = model
        self.end(value, **result)
        return self.codes(asked=asked, effort=effort, chosen=chosen)

    def test_one_that_counts(self):
        self.assertEqual(self.judged(), [])
        found = self.result()
        self.assertEqual((found.model, found.effort, found.cost_usd, found.report["verdict"]), (MODEL, None, 0.5, "approved"))

    def test_the_result(self):
        self.assertEqual(self.judged(subtype="error_max_budget_usd"), ["budget_exhausted"])
        self.assertEqual(self.judged(subtype="error_max_structured_output_retries"), ["schema_invalid"])
        self.assertEqual(self.judged(subtype="error_during_execution"), ["api_error"])
        self.assertEqual(self.judged(is_error=True, result="API Error: 500"), ["api_error"])
        self.assertEqual(self.judged(is_error=True, result="You've hit your session limit"), ["rate_limited"])
        self.assertEqual(self.judged(is_error=True, api_error_status=429), ["rate_limited"])
        self.assertEqual(self.judged(stop_reason="refusal"), ["refused_by_model"])
        self.assertEqual(self.judged(structured_output=None), ["no_result"])
        self.assertEqual(self.judged(dict(report(), more=1)), ["schema_invalid"])
        self.assertIsNone(self.result().report)

    def test_one_result_and_no_other(self):
        self.judged()
        self.end()
        self.assertEqual(self.codes(), ["no_result"])
        del self.events[2:]
        self.assertEqual(self.codes(), ["no_result"])
        self.events = []
        self.assertEqual(self.codes(), ["no_result"])

    def test_the_stamped_token_is_that_of_the_snapshot(self):
        base_rep = {k: v for k, v in report("changes_requested", [finding()]).items() if k != "view_token"}
        for extra in ({}, {"view_token": "1" * 32}, {"view_token": "wrong"}, {"view_token": 7}):
            self.assertEqual(self.judged(dict(base_rep, **extra)), [], extra)
            self.assertEqual(self.result().report["view_token"], TOKEN, extra)
            self.assertEqual(self.result().report["findings"][0]["id"], "F1", extra)
        full = schema.load("report.schema.json")
        form = backends.report_form(full)
        self.assertNotIn("view_token", form["properties"])
        self.assertNotIn("view_token", form["required"])
        self.assertIn("view_token", full["properties"])
        self.assertIn("view_token", full["required"])

    def test_a_session_that_could_do_more(self):
        self.assertEqual(self.judged(start={"tools": ["Read", "Bash"]}), ["isolation_violation"])
        self.assertEqual(self.judged(start={"mcp_servers": [{"name": "x"}]}), ["isolation_violation"])
        self.assertEqual(self.judged(start={"tools": None}), ["isolation_violation"])
        self.judged()
        self.use("Write", file_path="x")
        self.assertEqual(self.codes(), ["isolation_violation"])
        self.judged()
        del self.events[0]
        self.assertEqual(self.codes(), ["isolation_violation"])

    def test_the_model(self):
        self.assertEqual(self.judged(asked="opus"), [])
        self.assertEqual(self.judged(asked="sonnet"), ["model_mismatch"])
        self.assertEqual(self.judged(asked="my-name", model="my-name"), [], "a deployment of Foundry is called as the user has called it")
        self.assertEqual(self.judged(model=None), ["model_unconfirmed"])
        self.judged()
        self.use("Glob", model="claude-haiku-5-5", parent="t1")
        self.use("Glob", model="<synthetic>")
        self.assertEqual(self.codes(), [], "a helper of the session and the program itself are not the reviewer")
        self.use("Glob", model="claude-haiku-5-5")
        self.assertEqual(self.codes(), ["model_unconfirmed"])

    def test_a_blank_name_confirms_no_model(self):
        for name in ("", " ", "\t\n"):
            self.assertEqual(self.judged(model=name), ["model_unconfirmed"], repr(name))
            self.assertIsNone(self.result().model)
            self.assertEqual(self.judged(model=name, asked="opus"), ["model_unconfirmed"], repr(name))
            self.judged()
            self.use("Glob", model=name)
            self.assertEqual(self.codes(), ["model_unconfirmed"], "somebody else has answered as well, and nobody knows who")
        self.judged(model=" %s " % MODEL)
        self.assertEqual(self.result().model, MODEL)

    def test_names_of_models(self):
        for name in ("claude-opus-5-6-20261001", "us.anthropic.claude-opus-5-6-20261001-v1:0", "claude-opus-5-6@20261001", "claude-opus-5-6[1m]",
                     "arn:aws:bedrock:us-east-1:1:inference-profile/us.anthropic.claude-opus-5-6-v2:0", "anthropic/claude-opus-5-6",
                     "anthropic/claude-opus-5-6-20261001", "openrouter/anthropic/claude-opus-5-6"):
            self.assertEqual(normalize(name), MODEL, name)
            self.assertTrue(is_same_model(MODEL, name) and is_same_model("opus", name))
        self.assertTrue(is_same_model("opus", "anthropic/claude-opus-4.6"), "a gateway puts a dot into the version")
        self.assertFalse(is_same_model("sonnet", "anthropic/claude-opus-5-6"))
        self.assertFalse(is_same_model("opus", "someone/claude-opus-5-6"), "nobody but anthropic/ says whose model it is")
        self.assertFalse(is_same_model("opus", "anthropic/other-model"))
        self.assertFalse(is_same_model("claude-opus-5", MODEL))
        self.assertFalse(is_same_model("op", MODEL))
        self.assertTrue(is_same_model("opus[1m]", MODEL))
        self.assertTrue(is_same_model("sonnet[1m]", "claude-sonnet-5-6"))
        self.assertTrue(is_same_model("claude-sonnet-4-5", "us-gov.anthropic.claude-sonnet-4-5-20250929-v1:0"))
        self.assertTrue(is_same_model("claude-opus-4-6", "claude-opus-4-6@default"))
        self.assertTrue(is_same_model("critic-v1", "critic-v1"))
        self.assertFalse(is_same_model("critic-v1", "critic-v2"))
        self.assertFalse(is_same_model("critic-20260101", "critic-20260202"))
        self.assertFalse(is_same_model("prod-claude-critic-v1", "prod-claude-critic-v2"))
        self.assertFalse(is_same_model("my-claude-v1", "my-claude-v2"))

    def test_a_provider_before_the_name(self):
        """A gateway says with it from where it has a published model. Before any other name it says nothing."""
        for name in ("bedrock/us.anthropic.claude-opus-4-6-v1:0", "bedrock/converse/anthropic.claude-opus-4-6-v1:0", "vertex_ai/claude-opus-4-6",
                     "bedrock/arn:aws:bedrock:us-east-1:1:inference-profile/us.anthropic.claude-opus-4-6-v1:0", "litellm/vertex_ai/claude-opus-4-6@20260101"):
            self.assertEqual(normalize(name), "claude-opus-4-6", name)
            self.assertTrue(is_same_model("opus", name) and is_same_model("claude-opus-4-6", name) and is_same_model(name, "claude-opus-4-6"), name)
            self.assertFalse(is_same_model("sonnet", name) or is_same_model("claude-opus-4-5", name), name)
        for custom in ("vertex_ai/claude-critic-v1", "bedrock/anthropic.claude-critic-v1", "bedrock/prod-claude-critic-v1", "azure/claude-opus-4-6"):
            self.assertEqual(normalize(custom), custom)

    def test_only_an_alias_stands_for_a_family(self):
        self.assertFalse(is_same_model("critic", "claude-critic-v2"), "a deployment that somebody has named so")
        self.assertFalse(is_same_model("opus-4", "claude-opus-4-6"))
        for alias in ("opus", "sonnet", "haiku", "fable"):
            self.assertTrue(is_same_model(alias, "claude-%s-5-6" % alias), alias)

    def test_a_version_with_a_dot(self):
        """So a gateway writes what Anthropic writes with a hyphen. Whoever has pinned one of them means the other too."""
        for asked, dotted in (("claude-opus-4-6", "claude-opus-4.6"), ("claude-sonnet-4-5", "claude-sonnet-4.5"), ("claude-opus-5-6", "claude-opus-5.6"),
                              ("claude-3-7-sonnet", "claude-3.7-sonnet")):
            for name in (dotted, "anthropic/" + dotted, "openrouter/anthropic/" + dotted, "anthropic/%s-20261001" % dotted):
                self.assertEqual(normalize(name), asked, name)
                self.assertTrue(is_same_model(asked, name) and is_same_model(name, asked), name)
        self.assertFalse(is_same_model("claude-opus-4-6", "anthropic/claude-opus-4.5"))
        self.assertFalse(is_same_model("claude-opus-4-6", "anthropic/claude-sonnet-4.6"))
        for custom in ("claude-opus-4.6-prod", "claude-opus-prod.eu", "claude-opus-4.6.1", "team-claude-opus-4.6", "critic-4.6", "gemini-3.1-pro"):
            self.assertEqual(normalize(custom), custom, "a name that somebody gave to a deployment")
            self.assertFalse(is_same_model(custom.replace(".", "-"), custom), custom)

    def test_a_name_of_bedrock_that_says_nothing(self):
        for name in ("arn:aws:bedrock:us-east-1:123456789012:application-inference-profile/a1b2c3d4e5f6",
                     "arn:aws-us-gov:bedrock:us-gov-west-1:123456789012:provisioned-model/abc"):
            self.assertEqual(self.judged(asked=name), [], name)
            self.assertEqual(self.judged(asked=name, model=name), [], name)
            self.assertEqual(self.result(asked=name).model, name)
            self.assertEqual(self.judged(asked=name, model="us.anthropic.claude-sonnet-5-6-v1:0"), [])
            self.assertEqual(self.judged(asked=name, model="else-7b"), ["model_mismatch"])
            self.assertEqual(self.judged(asked=name, model=None), ["model_unconfirmed"])
        # One that names its model is still held to it.
        named = "arn:aws:bedrock:us-east-1:1:inference-profile/us.anthropic.claude-sonnet-5-6-v1:0"
        self.assertEqual(self.judged(asked=named), ["model_mismatch"])
        self.assertEqual(self.judged(asked="arn:aws:sagemaker:us-east-1:1:endpoint/x"), ["model_mismatch"])

    def test_the_effort_is_compared_when_it_is_told(self):
        self.assertEqual(self.judged(effort="high"), [])
        self.assertEqual(self.judged(effort="high", start={"effort": "high"}), [])
        self.assertEqual(self.judged(effort="high", start={"effort": "low"}), ["effort_mismatch"])
        self.assertEqual(self.judged(effort="xhigh", chosen=False, start={"effort": "high"}), [], "nobody has asked for the default")
        self.assertEqual(self.result().effort, "high", "and the receipt says what it was")

    def test_noise_in_the_stream(self):
        self.judged()
        self.events[1:1] = [[], 7, {"type": "stream_event"}, {"type": "assistant", "message": {"content": "text", "model": MODEL}}, {"type": "user", "message": 3}]
        self.assertEqual(self.codes(), [])
        self.assertEqual(ClaudeBackend().read([b"\xff\n", b'{"type":', b""], ViewIndex(self.view, TOKEN, ()), RunRequest("", "", {}, None, None, None)).problems[0][0],
                         "no_result")


class Usage(Stream):
    """What a run has used, also one that was ended before it could say so."""

    def setUp(self):
        super().setUp()
        self.start()

    def speak(self, name=None, model=MODEL, **usage):
        message = dict({"role": "assistant", "model": model, "content": []}, **({"id": name} if name else {}))
        self.add("assistant", dict(message, usage=usage) if usage else message)

    def used(self):
        """Tokens in the order of the receipt, the turns, and whether they were added up here."""
        found = self.result().usage
        form = schema.load("receipt.schema.json")
        self.assertEqual(list(schema.errors(found, form["$defs"]["review"]["properties"]["usage"], "$", form)), [])
        names = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "num_turns", "cost_estimated_from_partial")
        return tuple(found[name] for name in names) if found else None

    def test_the_result_says_it(self):
        self.speak("m1", input_tokens=1, output_tokens=1)
        self.end(num_turns=7, usage={"input_tokens": 5, "output_tokens": 6, "cache_read_input_tokens": 70, "cache_creation_input_tokens": 8, "service_tier": "standard"})
        self.assertEqual(self.used(), (5, 6, 70, 8, 7, False))
        self.events[-1].update(usage={"output_tokens": 6}, num_turns=None)
        self.assertEqual(self.used(), (0, 6, 0, 0, 1, False))
        self.events[-1].update(subtype="error_during_execution", is_error=True)
        self.assertEqual((self.codes(), self.used()), (["api_error"], (0, 6, 0, 0, 1, False)), "a run that failed has cost something too")

    def test_a_run_that_was_ended_has_its_messages(self):
        self.speak("m1", input_tokens=10, output_tokens=2, cache_read_input_tokens=100, cache_creation_input_tokens=20)
        self.speak("m1", input_tokens=10, output_tokens=9, cache_read_input_tokens=100, cache_creation_input_tokens=20)
        self.speak("m1", input_tokens=10, output_tokens=4)
        self.speak("m2", input_tokens=1, output_tokens=3, cache_read_input_tokens=120)
        self.assertEqual(self.used(), (11, 12, 220, 20, 2, True), "the blocks of one message count once, with the most that they said")
        self.speak(input_tokens=1)
        self.speak(input_tokens=1)
        self.assertEqual(self.used(), (13, 12, 220, 20, 4, True), "without an id each is one by itself")
        self.speak("m3")
        self.speak("m4", model="<synthetic>", input_tokens=1000)
        self.assertEqual(self.used(), (13, 12, 220, 20, 5, True), "the program itself is no turn of the model")
        self.assertIsNone(self.result().cost_usd, "tokens are counted, and no price is made up")
        self.assertEqual(self.codes(), ["no_result"])

    def test_a_result_without_numbers_hides_nothing(self):
        self.speak("m1", input_tokens=10, output_tokens=2)
        for usage in (None, {}, [], "7", {"input_tokens": 0, "output_tokens": 0}, {"input_tokens": True, "output_tokens": -1, "cache_read_input_tokens": "7"}):
            self.end(usage=usage, num_turns=9)
            self.assertEqual(self.used(), (10, 2, 0, 0, 1, True), usage)
            self.events.pop()
        self.end(usage={"input_tokens": 5}, num_turns=1)
        self.end(usage={"input_tokens": 6}, num_turns=1)
        self.assertEqual(self.used(), (10, 2, 0, 0, 1, True), "of two results nobody knows which one is right")

    def test_nothing_is_known_when_nothing_was_said(self):
        self.assertIsNone(self.used())
        self.speak("m1")
        self.assertIsNone(self.used())
        self.end()
        self.assertIsNone(self.used())
        self.end(usage={"input_tokens": 0}, num_turns=0)
        del self.events[-2]
        self.assertEqual(self.used(), (0, 0, 0, 0, 0, False), "that is what the result says")


class Launch(TempCase):
    def spec(self, env=None, own=None, model=None, effort=None, max_usd=None):
        """What is launched with an environment, and with `own` as the variables that the user's settings of Claude Code set."""
        binary = self.put("bin/claude", "#!/bin/sh\n", 0o755)
        if own is not None:
            self.put("home/.claude/settings.json", json.dumps({"env": own}))
        extra = {key: None for key in os.environ if key.startswith(claude.PREFIXES)}  # what whoever runs the tests has set for themselves
        extra.update(PATH=os.path.dirname(binary), GITHUB_TOKEN="forge", GH_TOKEN="forge", GITLAB_TOKEN="forge", SSH_AUTH_SOCK="s", LC_ALL="C",
                     CLAUDECODE="1", MAX_THINKING_TOKENS="9", CLAUDE_CODE_EFFORT_LEVEL="low", HTTPS_PROXY="http://proxy")
        with environment(**dict(extra, **(env or {}))):
            request = RunRequest("the prompt", "/view", schema.load("report.schema.json"), model, effort, max_usd)
            return binary, ClaudeBackend().launch(request)

    def test_the_command_is_the_same_however_it_signs_in(self):
        for env in ({}, {"ANTHROPIC_API_KEY": "k"}, {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "r"}, {"ANTHROPIC_AUTH_TOKEN": "t", "ANTHROPIC_BASE_URL": "https://g.example"}):
            binary, spec = self.spec(env)
            form = spec.argv[spec.argv.index("--json-schema") + 1]
            self.assertEqual(spec.argv, [
                binary, "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence", "--json-schema", form,
                "--restricted", "--safe-mode", "--strict-mcp-config", "--tools", "Read,Grep,Glob", "--permission-mode", "dontAsk",
                "--permission-prompts", "none"])
            self.assertEqual(json.loads(form)["additionalProperties"], False)
            self.assertEqual((spec.cwd, spec.stdin), ("/view", b"the prompt"))

    def test_the_form_asks_for_everything_but_the_token(self):
        """The CLI knows which snapshot it is. The form is a copy: the loaded schema judges the report once the token is in."""
        _, spec = self.spec()
        form, full = json.loads(spec.argv[spec.argv.index("--json-schema") + 1]), schema.load("report.schema.json")
        self.assertEqual(set(full) - set(form), {"$schema"})
        self.assertEqual(set(full["properties"]) - set(form["properties"]), {"view_token"})
        self.assertEqual(sorted(form["required"]), sorted(form["properties"]))
        self.assertEqual(sorted(full["required"]), sorted(full["properties"]))
        self.assertIn("view_token", full["required"])

    def test_what_was_asked_for(self):
        _, spec = self.spec(model="opus", effort="high", max_usd=2.5)
        self.assertEqual(spec.argv[-6:], ["--model", "opus", "--effort", "high", "--max-budget-usd", "2.5"])

    def test_autocompact_flag_added_only_when_supported(self):
        """Claude Code builds that advertise --autocompact receive a built-in threshold; older builds omit it."""
        _, spec_old = self.spec()
        self.assertNotIn("--autocompact", spec_old.argv)
        binary = self.put("bin/claude", "#!/bin/sh\necho '  --autocompact <auto|tokens>'\n", 0o755)
        with environment(PATH=os.path.dirname(binary)):
            request = RunRequest("the prompt", "/view", schema.load("report.schema.json"), None, None, None)
            spec_new = ClaudeBackend().launch(request)
        idx = spec_new.argv.index("--autocompact")
        self.assertEqual(spec_new.argv[idx + 1], "900k")

    def helpful(self, said, code=0):
        """A claude whose --help says this and ends with `code`. Another call changes the answer and not the program, which stays the same build."""
        self.put("bin/help", "echo '%s'\nexit %d\n" % (said, code))
        binary = os.path.join(self.tmp, "bin", "claude")
        return binary if os.path.exists(binary) else self.put(binary, '#!/bin/sh\necho "$*" >> "${0%/*}/asked"\n. "${0%/*}/help"\n', 0o755)

    def asked(self):
        """What that claude was called with, each time."""
        with open(os.path.join(self.tmp, "bin", "asked"), encoding="utf-8") as handle:
            return handle.read().splitlines()

    def test_a_build_is_asked_for_its_help_only_once(self):
        binary = self.helpful("  --autocompact <auto|tokens>")
        request = RunRequest("the prompt", "/view", schema.load("report.schema.json"), None, None, None)
        with environment(PATH=os.path.dirname(binary)):
            first, second = (ClaudeBackend().launch(request).argv for _ in range(2))
        for argv in (first, second):
            self.assertEqual(argv[argv.index("--autocompact"):][:2], ["--autocompact", "900k"])
        self.assertEqual(self.asked(), ["--help"], "the second launch goes by what the first one was told")

    def test_a_help_that_fails_says_nothing_and_is_asked_for_again(self):
        """Whatever it has printed until then. What made it fail may be gone by the next run, so it is not kept of the build."""
        for count in (1, 2):
            binary = self.helpful("  --autocompact <auto|tokens>", code=1)
            self.assertEqual(claude.autocompact_argv(binary), [])
            self.assertEqual(self.asked(), ["--help"] * count)
        with mock.patch.object(proc, "capture", return_value=(None, b"  --autocompact <auto|tokens>\n", b"")):
            self.assertEqual(claude.autocompact_argv(binary), [], "it did not end in time")
        self.assertNotIn(binary, [key[0] for key in claude._AUTOCOMPACT])
        self.helpful("  --autocompact <auto|tokens>")
        self.assertEqual(claude.autocompact_argv(binary), ["--autocompact", "900k"], "the same build, once it answers")

    def test_only_an_option_of_its_own_counts_as_support(self):
        for said, is_known in (
            ("  --autocompact <auto|tokens>  When to compact", True), ("Options:\n  --verbose\n\t--autocompact", True), ("--autocompact=<tokens>", True),
            ("  -a, --autocompact [tokens]", True), ("  --autocompact[=tokens]", True),
            ("  --autocompact  Enable", True), ("  --autocompact", True), ("  --autocompact, -a <tokens>\n", True),
            ("Error: --autocompact is not supported", False), ("  --compact  Once, unlike --autocompact", False), ("  --autocompact-window <tokens>", False),
            ("  --no-autocompact", False), ("", False),
            ("Notes:\n  --autocompact is not supported in this build\n", False),  # a sentence that begins with it
            ("Notes:\n  --autocompact, for example, is not supported in this build.\n", False),  # and one that goes on after a comma
            ("Options:\n  --compact <limit>  Replaces the obsolete\n                     --autocompact option.\n", False),  # a description that goes on
        ):
            with mock.patch.dict(claude._AUTOCOMPACT, clear=True):  # the program is the same one each time
                self.assertEqual(claude.autocompact_argv(self.helpful(said)), ["--autocompact", "900k"] if is_known else [], said)

    def test_settings_that_lie_where_it_would_run(self):
        """Every search of the whole would be a violation there, so nothing is begun that would only be thrown away."""
        binary, view, link = self.put("bin/claude", "#!/bin/sh\n", 0o755), os.path.join(self.tmp, "view"), os.path.join(self.tmp, "link")
        os.mkdir(view)
        os.symlink(view, link)
        request = RunRequest("the prompt", view, schema.load("report.schema.json"), None, None, None)
        for folder in (os.path.join(view, "cfg"), os.path.join(view, "a/b/"), view, os.path.join(link, "cfg")):
            with environment(PATH=os.path.dirname(binary), CLAUDE_CONFIG_DIR=folder):
                error = self.assertRaisesCode("config_invalid", ClaudeBackend().launch, request)
                self.assertIn("move CLAUDE_CONFIG_DIR outside the repository", str(error), folder)
        for folder in ("cfg", "./cfg/", ".", "../cfg", "~/cfg"):  # also one that would lead out of there
            with environment(PATH=os.path.dirname(binary), CLAUDE_CONFIG_DIR=folder):
                error = self.assertRaisesCode("config_invalid", ClaudeBackend().launch, request)
                self.assertIn("CLAUDE_CONFIG_DIR has to be an absolute path", str(error), folder)
        for folder in (os.path.join(self.tmp, "cfg"), view + "2"):
            with environment(PATH=os.path.dirname(binary), CLAUDE_CONFIG_DIR=folder):
                self.assertEqual(ClaudeBackend().launch(request).cwd, view, folder)

    def test_a_home_that_lies_where_it_would_run(self):
        """Without CLAUDE_CONFIG_DIR the settings lie below HOME, wherever the account has its own."""
        binary, view, link = self.put("bin/claude", "#!/bin/sh\n", 0o755), os.path.join(self.tmp, "view"), os.path.join(self.tmp, "link")
        os.mkdir(view)
        os.symlink(view, link)
        request = RunRequest("the prompt", view, schema.load("report.schema.json"), None, None, None)
        outside, inside = os.path.join(self.tmp, "account"), os.path.join(view, "home")
        for account, homes, is_refused in (
            (outside, (inside, view, os.path.join(link, "home"), "home", "./home/", ".", "../home", "~"), True), (inside, (None, ""), True),
            (outside, (self.home, view + "2", None, ""), False), (inside, (self.home,), False),
        ):
            for home in homes:
                with environment(PATH=os.path.dirname(binary), CLAUDE_CONFIG_DIR=None, HOME=home), \
                        mock.patch.object(config, "account_home", return_value=account):
                    if is_refused:
                        self.assertRaisesCode("config_invalid", ClaudeBackend().launch, request)
                    else:
                        self.assertEqual(ClaudeBackend().launch(request).cwd, view, (account, home))

    def test_a_place_to_run_that_lies_in_what_sessions_were_given(self):
        """Whatever it looked at there would be a violation."""
        binary, home, link = self.put("bin/claude", "#!/bin/sh\n", 0o755), os.path.join(self.tmp, "else"), os.path.join(self.tmp, "link")
        folder = os.path.join(home, ".claude")
        projects = os.path.join(folder, "projects")
        inside = os.path.join(projects, "-a", "view")
        os.makedirs(inside)
        os.symlink(inside, link)
        for env in ({"CLAUDE_CONFIG_DIR": folder}, {"CLAUDE_CONFIG_DIR": None, "HOME": home}):
            with environment(PATH=os.path.dirname(binary), **env):
                for view, is_refused in ((projects, True), (os.path.join(projects, "new"), True), (inside, True), (link, True),
                                         (projects + "2", False), (os.path.join(folder, "view"), False)):
                    request = RunRequest("the prompt", view, schema.load("report.schema.json"), None, None, None)
                    if is_refused:
                        self.assertRaisesCode("config_invalid", claude.check_settings_root, view)
                        self.assertRaisesCode("config_invalid", ClaudeBackend().launch, request)
                    else:
                        self.assertEqual(ClaudeBackend().launch(request).cwd, view, env)

    def seen(self, env=None, own=None):
        """The variables that it gets, but for those that every program may have."""
        given = self.spec(env, own or {})[1].env
        self.assertNotIn("forge", json.dumps(given))
        usual = {"USER", "LOGNAME", "SHELL", "TERM", "TZ", "LANG", "LANGUAGE", "LC_CTYPE", "NO_PROXY", "ALL_PROXY", "HTTP_PROXY", "http_proxy",
                 "https_proxy", "no_proxy", "all_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"}
        always = {"PATH", "HOME", "TMPDIR", "CLAUDE_CONFIG_DIR", "LC_ALL", "HTTPS_PROXY", *claude.FIXED}
        self.assertLessEqual(always, set(given))
        self.assertEqual({given[name] for name in claude.FIXED}, {"1"})
        return {name: value for name, value in given.items() if name not in usual | always}

    def test_how_it_signs_in_goes_along(self):
        """Whose key that is, and over which gateway or cloud it goes, is between the user and Claude Code."""
        for env in (
            {}, {"ANTHROPIC_API_KEY": "k"}, {"ANTHROPIC_AUTH_TOKEN": "t", "ANTHROPIC_BASE_URL": "https://gate.example.com", "ANTHROPIC_CUSTOM_HEADERS": "x: y"},
            {"CLAUDE_CODE_OAUTH_TOKEN": "t"}, {"CLAUDE_CODE_USE_BEDROCK": "1", "AWS_REGION": "r", "AWS_PROFILE": "p"},
            {"CLAUDE_CODE_USE_VERTEX": "1", "CLOUD_ML_REGION": "r", "GOOGLE_APPLICATION_CREDENTIALS": "/f"},
            {"CLAUDE_CODE_USE_FOUNDRY": "1", "ANTHROPIC_FOUNDRY_RESOURCE": "f", "AZURE_CLIENT_ID": "c"},
        ):
            self.assertEqual(self.seen(env), env)
            self.assertEqual(self.seen(None, own=env), env, "the same out of its settings, which the run itself does not load")
        self.assertEqual(self.seen({"ANTHROPIC_BASE_URL": "https://shell.example"}, own={"ANTHROPIC_BASE_URL": "https://set.example"}),
                         {"ANTHROPIC_BASE_URL": "https://set.example"}, "they count for more, as in Claude Code itself")

    def test_what_never_gets_there(self):
        """The tokens of a forge, the marks of the session that started it, and what makes a reviewer think less, wherever they come from."""
        kept_away = dict.fromkeys(("GITHUB_TOKEN", "GH_TOKEN", "GITLAB_TOKEN", "GITEA_TOKEN", "FORGEJO_TOKEN"), "forge")
        kept_away.update(MAX_THINKING_TOKENS="9", CLAUDE_CODE_DISABLE_THINKING="1", CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING="1", CLAUDE_CODE_EFFORT_LEVEL="low")
        self.assertEqual(self.seen(kept_away), {})
        self.assertEqual(self.seen(None, own=kept_away), {})
        fallback = dict.fromkeys(claude.FIXED, "0")
        self.assertEqual(self.seen(fallback, own=fallback), {}, "and nobody can let another model step in: seen() looks at the values")

    def test_its_settings_do_not_say_where_the_program_and_they_themselves_are(self):
        _, spec = self.spec(own={"PATH": "/else", "HOME": "/else", "CLAUDE_CONFIG_DIR": "/else"})
        self.assertNotIn("/else", (spec.env["PATH"], spec.env["HOME"], spec.env["CLAUDE_CONFIG_DIR"]))

    def test_settings_that_nobody_can_read_stop_it(self):
        self.put("home/.claude/settings.json", "{")
        self.assertRaisesCode("config_invalid", self.spec)


class Fake(TempCase):
    """What a claude says about itself."""

    def fake(self, **scenario):
        folder = os.path.join(self.tmp, "fake")
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "fake_claude.py"), "rb") as handle:
            self.put("fake/claude", handle.read(), 0o755)
        self.put("fake/scenario.json", json.dumps(scenario))
        scope = environment(PATH=folder + os.pathsep + os.environ["PATH"])
        scope.__enter__()
        self.addCleanup(scope.__exit__, None, None, None)

    def test_the_account_stays_unnamed(self):
        self.fake()
        found = ClaudeBackend().probe(self.tmp)
        self.assertEqual((found.version, found.facts), ("2.1.358", {
            "loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "max"}))

    def test_a_spilled_result_that_is_gone_when_its_run_has_ended(self):
        """The events are looked at only then. What was read back is known to be the run's own by what the run was told, or not at all."""
        view = os.path.join(self.tmp, "view")
        self.put("view/index.json", json.dumps({"view_token": TOKEN, "changed": [{"path": "src/a.py", "patch": "diffs/0001.patch"}]}))
        self.put("view/diffs/0001.patch", "x\n" * 10)
        request = RunRequest("the prompt", view, schema.load("report.schema.json"), None, None, None)
        for is_announced, codes in ((True, []), (False, ["isolation_violation"])):
            self.fake(session_id=NAMED, spill={"folder": LAID, "announced": is_announced})
            spec = ClaudeBackend().launch(request)
            done = subprocess.run(spec.argv, cwd=spec.cwd, env=spec.env, input=spec.stdin, stdout=subprocess.PIPE, check=True)
            self.assertEqual(os.listdir(os.path.join(os.environ["CLAUDE_CONFIG_DIR"], "projects", claude._slug(view))), [], "it is gone")
            found = ClaudeBackend().read(done.stdout.splitlines(True), ViewIndex(view, TOKEN, (change(),)), request)
            self.assertEqual([code for code, _ in found.problems], codes, is_announced)
            self.assertEqual(found.reads, [{"path": "diffs/0001.patch", "ranges": [[1, 10]]}])

    def test_how_it_signs_in_stops_nothing(self):
        """A cloud or a gateway needs no login with Anthropic. Whether it may work shows when it does."""
        for auth in ({"loggedIn": False}, {"apiProvider": "bedrock"}, {"loggedIn": "yes"}):
            self.fake(auth=auth)
            found = ClaudeBackend().probe(self.tmp)
            self.assertEqual({key: found.facts[key] for key in auth}, auth)

    def test_no_claude(self):
        with environment(PATH=self.no_agents_path()):
            self.assertRaisesCode("backend_missing", ClaudeBackend().probe, self.tmp)
            self.put("bin/claude", "#!/bin/sh\nexit 1\n", 0o755)
        with environment(PATH=os.path.join(self.tmp, "bin")):
            self.assertRaisesCode("backend_missing", ClaudeBackend().probe, self.tmp)

    def test_the_quota(self):
        self.fake()
        self.assertEqual(ClaudeBackend().usage(self.tmp), {"five_hour": 12, "seven_day": 38})
        self.fake(usage={"pad": "z" * (3 * 2**20), "rate_limits": {"five_hour": {"used_percentage": 7.5}}})
        self.assertEqual(ClaudeBackend().usage(self.tmp), {"five_hour": 7.5})

    def test_a_quota_in_another_form(self):
        for usage in ({}, {"rate_limits": []}, {"five_hour": 12}, {"rate_limits": {"five_hour": {"utilization": "12"}}}, [1]):
            self.fake(usage=usage)
            self.assertRaisesCode("api_error", ClaudeBackend().usage, self.tmp)

    def test_no_answer_at_all(self):
        for name in ("initialize", "get_usage"):
            self.fake(silent=name)
            with mock.patch.object(claude, "USAGE_SECONDS", 1.0), mock.patch.object(proc, "GRACE", [(2, 1.0), (9, 5.0)]):
                self.assertRaisesCode("api_error", ClaudeBackend().usage, self.tmp)


if __name__ == "__main__":
    unittest.main()
