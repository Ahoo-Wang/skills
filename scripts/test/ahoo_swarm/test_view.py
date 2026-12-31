import sys; sys.dont_write_bytecode = True
import contextlib
import fcntl
import io
import json
import os
import stat
import subprocess
import time
import unittest
from unittest import mock

from _support import RepoCase, clean_env

from ahoo_swarm import gitio, leak, view

LIMITS = {"view_max_files": 20000, "view_max_total_mb": 200}
PICTURE = b"\x89PNG\r\n\x1a\n" + b"\0" * 32


class ViewCase(RepoCase):
    def export(self, cwd=None, inputs=None, prior=(), **limits):
        repo = gitio.open_repo(cwd or self.repo)
        subject = gitio.load_subject(repo, None)
        self.root = os.path.join(self.tmp, "view-%d" % time.time_ns())
        os.mkdir(self.root, 0o700)
        found = view.Exporter(repo, subject, self.root).export("s-" + "0" * 16, dict(LIMITS, **limits), inputs or {}, list(prior))
        with open(os.path.join(self.root, "index.json"), encoding="utf-8") as handle:
            self.index = json.load(handle)
        return found

    def files(self, top="files"):
        folder = os.path.join(self.root, top)
        return sorted(os.path.relpath(os.path.join(at, name), folder) for at, _, names in os.walk(folder) for name in names)

    def read(self, name):
        with open(os.path.join(self.root, name), "rb") as handle:
            return handle.read()

    def gaps(self, material=True):
        return {gap["path"]: gap["reason"] for gap in self.index["not_checkable"] if gap["material"] == material}

    def diffs_of_export(self):
        """Export, and give [(paths, output)] of each call of git that writes patches."""
        calls, run = [], gitio.git

        def git(root, *args, **options):
            out = run(root, *args, **options)
            if "--text" in args:
                calls.append((args[args.index("--") + 1:], out))
            return out

        with mock.patch.object(gitio, "git", git):
            self.export()
        return calls

    def tree(self, entries, parent="refs/remotes/origin/main"):
        """HEAD with a tree that no worktree could hold: {path: (mode, bytes or an id)}, on top of what the target has."""
        rows = b""
        for path, (mode, data) in entries.items():
            if isinstance(data, bytes):
                done = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.repo, input=data, stdout=subprocess.PIPE, env=clean_env())
                data = done.stdout.decode().strip()
            kind = {"160000": "commit", "040000": "tree"}.get(mode, "blob")
            rows += ("%s %s %s\t" % (mode, kind, data)).encode() + path.encode("utf-8", "surrogateescape") + b"\0"
        own = self.git("mktree", "-z", "--missing", data=rows)
        self.git("update-ref", "HEAD", self.git("commit-tree", own, "-p", parent, "-m", "tree"))
        return own


class Snapshot(ViewCase):
    base_files = dict(RepoCase.base_files, **{"old.txt": "gone\n", "run.sh": "#!/bin/sh\n"})
    change = {"src/app.py": "def one():\n    return 2\n", "old.txt": None, "src/new.py": "x = 1\n"}

    def test_holds_the_whole_tree_the_old_files_and_a_patch_for_each_change(self):
        found = self.export(cwd=os.path.join(self.repo, "docs"), inputs={"task.md": b"do it\n", "attach-1/a.txt": b"a"})
        self.assertEqual(self.files(), ["README.md", "docs/a.md", "run.sh", "src/app.py", "src/new.py"])
        self.assertEqual(self.files("base"), ["old.txt", "src/app.py"])
        self.assertEqual(self.files("inputs"), ["attach-1/a.txt", "task.md"])
        self.assertEqual(self.index["inputs"], ["inputs/attach-1/a.txt", "inputs/task.md"], "who cannot list a directory finds them here")
        self.assertEqual(self.files("diffs"), ["0001.patch", "0002.patch", "0003.patch"])
        self.assertEqual(self.read("base/old.txt"), b"gone\n")
        rows = {row["path"]: row for row in self.index["changed"]}
        self.assertEqual({path: row["status"] for path, row in rows.items()}, {"old.txt": "D", "src/app.py": "M", "src/new.py": "A"})
        self.assertEqual((rows["src/app.py"]["head_lines"], rows["src/app.py"]["base_lines"]), (2, 2))
        self.assertEqual((rows["old.txt"]["head_lines"], rows["old.txt"]["base_lines"]), (None, 1))
        patch = self.read(rows["src/app.py"]["patch"])
        self.assertIn(b"-    return 1\n+    return 2\n", patch)
        self.assertEqual(rows["src/app.py"]["patch_lines"], patch.count(b"\n"))
        self.assertEqual(self.index["view_token"], found.token)
        self.assertRegex(found.token, r"\A[0-9a-f]{32}\Z")
        self.assertFalse(os.path.exists(os.path.join(self.root, "prior.json")))
        self.assertEqual(view.load_index(self.root), view.ViewIndex(self.root, found.token, found.changed))

    def test_nothing_in_it_is_a_link_runs_or_belongs_to_others(self):
        self.export()
        for top, folders, names in os.walk(self.root):
            for name in folders + names:
                info = os.lstat(os.path.join(top, name))
                self.assertFalse(stat.S_ISLNK(info.st_mode))
                if stat.S_ISREG(info.st_mode):
                    self.assertEqual(stat.S_IMODE(info.st_mode), 0o600, name)
        self.assertEqual(stat.S_IMODE(os.stat(self.root).st_mode), 0o700)

    def test_an_attribute_of_the_change_hides_nothing(self):
        self.commit("hide", {".gitattributes": "*.py -diff\n"})
        self.export()
        patches = {row["path"]: row["patch"] for row in self.index["changed"]}
        self.assertIn(b"+    return 2\n", self.read(patches["src/app.py"]))
        self.assertEqual(self.gaps(), {})

    def test_prior_findings_go_along(self):
        found = self.export(prior=[{"uid": "f-" + "a" * 12, "title": "t"}])
        self.assertEqual(json.loads(self.read("prior.json"))[0]["title"], "t")
        self.assertEqual(found.prior_uids, ("f-" + "a" * 12,))

    def test_what_is_scanned_is_all_that_leaves_besides_the_patches(self):
        self.export(inputs={"task.md": b"t"})
        found = sorted(path for path, _ in view.scannable(self.root))
        self.assertEqual(found, sorted(["README.md", "docs/a.md", "run.sh", "src/app.py", "src/new.py", "old.txt", "src/app.py", "inputs/task.md"]))

    def test_the_diff_lines_of_a_file_are_never_a_header(self):
        self.commit("trap", {"trap.txt": "diff --git a/x b/x\nindex 1..2\n@@ -1 +1 @@\n", "z.txt": "z\n"})
        self.export()
        self.assertEqual(len(self.files("diffs")), 5)

    def test_a_mode_alone_and_an_empty_file(self):
        os.chmod(os.path.join(self.repo, "run.sh"), 0o755)
        self.commit("mode", {"empty": ""})
        self.export()
        rows = {row["path"]: row for row in self.index["changed"]}
        self.assertEqual(rows["empty"]["head_lines"], 0)
        self.assertIn(b"new mode 100755", self.read(rows["run.sh"]["patch"]))

    def test_the_caps(self):
        for limits in ({"view_max_files": 4}, {"view_max_total_mb": 0}):
            self.assertRaisesCode("snapshot_too_large", self.export, **limits)
        with mock.patch.object(view, "MAX_CHANGED", 2):
            self.assertRaisesCode("snapshot_too_large", self.export)
        with mock.patch.object(view, "SPARE", 1 << 62):
            self.assertRaisesCode("snapshot_too_large", self.export)

    def refused(self, **options):
        """Too large by what is known beforehand, so that nothing at all was written."""
        self.assertRaisesCode("snapshot_too_large", self.export, view_max_total_mb=1, **options)
        self.assertEqual(os.listdir(self.root), [])

    def test_the_files_that_a_change_deletes_count(self):
        """Of the tree as it is now next to nothing is left, but all that was there goes along in base/."""
        self.on_target({"gone/%d.txt" % number: "%d\n" % number * 200_000 for number in range(4)})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.git("rm", "-q", "-r", "gone")
        self.commit("delete them")
        self.assertRaisesCode("snapshot_too_large", self.export, view_max_total_mb=1)
        self.export(view_max_total_mb=5)
        self.assertEqual(len(self.files("base")), 4)

    def test_what_is_not_written_does_not_count(self):
        """A repository full of pictures: next to nothing of it goes into a snapshot, whether somebody changed them or not."""
        self.commit("pictures", {"assets/%d.png" % number: b"\0" * (600 * 1024) for number in range(4)})
        room = mock.Mock(free=view.SPARE + 2 * 1024 * 1024)  # as much as a snapshot of 1 MB can take, whatever lies in the tree
        for material in (True, False):
            with mock.patch.object(view.shutil, "disk_usage", return_value=room):
                self.export(view_max_total_mb=1)
            self.assertEqual(self.gaps(material), {"assets/%d.png" % number: "binary" for number in range(4)})
            self.assertEqual([name for name in self.files() if name.startswith("assets")], [])
            self.publish()
            self.commit("text", {"b.txt": "after %s\n" % material})
        room.free -= 1
        with mock.patch.object(view.shutil, "disk_usage", return_value=room):
            self.refused()

    def test_what_is_written_counts_to_the_byte(self):
        repo = gitio.open_repo(self.repo)
        root = os.path.join(self.tmp, "view")
        os.mkdir(root)
        exporter = view.Exporter(repo, gitio.load_subject(repo, None), root)
        exporter.export("s-" + "0" * 16, LIMITS, {"task.md": b"do it\n"}, [])
        size = sum(os.path.getsize(os.path.join(at, name)) for at, _, names in os.walk(root) for name in names)
        self.assertEqual(LIMITS["view_max_total_mb"] * 1024 * 1024 - exporter.left, size)

    def test_what_goes_along_counts(self):
        half = b"x\n" * (300 * 1024)
        self.export(inputs={"attach-1/a.txt": half}, view_max_total_mb=1)
        self.refused(inputs={"attach-1/a.txt": half, "attach-2/a.txt": half})
        self.refused(prior=[{"uid": "f-" + "a" * 12, "title": "t" * 1024 * 1024}])

    def test_the_patches_count_when_they_are_written(self):
        self.commit("large", {"large.txt": "".join("%06d\n" % number for number in range(100_000))})
        self.export(view_max_total_mb=2)
        error = self.assertRaisesCode("snapshot_too_large", self.export, view_max_total_mb=1)
        self.assertIn("with its patches", str(error))

    def test_what_is_too_large_to_be_shown_does_not_count(self):
        self.commit("asset", {"video.bin": b"\0" * (6 * 1024 * 1024)})
        self.export(view_max_total_mb=1)
        self.assertEqual(self.gaps(), {"video.bin": "too_large"})

    def test_git_writes_no_patch_that_nobody_will_see(self):
        """With --text a binary file of 6 MB comes out as text, only to be thrown away."""
        os.symlink("x", os.path.join(self.repo, "link"))
        self.commit("assets", {"video.bin": b"\0\1\2\n" * (2 * 1024 * 1024), "logo.png": b"\0\n" * 4, "model.dat": "version https://git-lfs.github.com/spec/v1\n"})
        [(paths, patch)] = self.diffs_of_export()
        self.assertEqual(sorted(paths), ["model.dat", "old.txt", "src/app.py", "src/new.py"])
        self.assertLess(len(patch), 4096)
        self.assertEqual(self.gaps(), {"link": "symlink", "logo.png": "binary", "model.dat": "lfs", "video.bin": "too_large"})

    def test_many_paths_go_to_git_in_parts(self):
        self.commit("many", {"many/%s-%03d.txt" % ("n" * 40, number): "%d\n" % number for number in range(60)})
        whole = [(change.path, change.patch_lines) for change in self.export().changed]
        with mock.patch.object(view, "MAX_NAMED", 500):
            self.assertEqual([(change.path, change.patch_lines) for change in self.export().changed], whole)
        for row in self.index["changed"]:
            self.assertIn(row["path"].encode(), self.read(row["patch"]).split(b"\n")[0])

    def test_the_mode_of_a_file_is_told(self):
        os.chmod(os.path.join(self.repo, "run.sh"), 0o755)
        self.commit("mode")
        found = {change.path: change.mode_changed for change in self.export().changed}
        self.assertEqual(found, {"old.txt": False, "run.sh": True, "src/app.py": False, "src/new.py": False})
        self.assertEqual({change.path: change.mode_changed for change in view.load_index(self.root).changed}, found)
        patch = next(row["patch"] for row in self.index["changed"] if row["path"] == "run.sh")
        self.assertIn(b"old mode 100644\nnew mode 100755\n", self.read(patch))

    def test_the_mode_of_a_file_that_comes_or_goes_is_told(self):
        self.put(os.path.join(self.repo, "gone.sh"), "#!/bin/sh\n", 0o755)
        self.commit("tool")
        self.publish()
        os.unlink(os.path.join(self.repo, "gone.sh"))
        self.put(os.path.join(self.repo, "new.sh"), "#!/bin/sh\n", 0o755)
        self.commit("tools", {"plain.txt": "x\n", "run.sh": None})
        self.assertEqual({change.path: change.mode_changed for change in self.export().changed},
                         {"gone.sh": True, "new.sh": True, "plain.txt": False, "run.sh": False})
        patches = {row["path"]: self.read(row["patch"]) for row in self.index["changed"]}
        self.assertIn(b"\ndeleted file mode 100755\n", patches["gone.sh"])
        self.assertIn(b"\nnew file mode 100755\n", patches["new.sh"])


class NotCheckable(ViewCase):
    def test_each_reason_for_a_change_and_for_the_rest(self):
        self.commit("more", {
            "logo.bin": b"\0\1", "big.txt": "x\n" * 3 * 1024 * 1024, "long.js": "y" * 2001 + "\n",
            "model.dat": "version https://git-lfs.github.com/spec/v1\noid sha256:1\nsize 1\n",
        })
        os.symlink("../../etc/passwd", os.path.join(self.repo, "link"))
        self.git("add", "-A")
        self.git("update-index", "--add", "--cacheinfo", "160000,%s,sub" % self.git("rev-parse", "main"))
        self.git("commit", "-q", "-m", "special")
        self.export()
        reasons = {"logo.bin": "binary", "big.txt": "too_large", "long.js": "overlong_line", "model.dat": "lfs", "link": "symlink", "sub": "submodule"}
        self.assertEqual(self.gaps(), reasons)
        self.assertEqual(self.files(), ["README.md", "docs/a.md", "long.js", "model.dat", "src/app.py"])
        self.assertEqual([gap["target"] for gap in self.index["not_checkable"] if gap["path"] == "link"], ["../../etc/passwd"])
        patches = {row["path"]: row["patch"] for row in self.index["changed"]}
        self.assertEqual([path for path, patch in patches.items() if patch], ["long.js", "model.dat", "src/app.py"])
        self.publish()
        self.git("update-index", "--force-remove", "sub")
        self.git("update-index", "--add", "--cacheinfo", "160000,%s,sub" % self.git("rev-parse", "main"))
        self.git("commit", "-q", "--allow-empty", "-m", "x")
        self.put(os.path.join(self.repo, "src/app.py"), "x\n")
        self.git("add", "src/app.py")
        self.git("commit", "-q", "-m", "y")
        self.export()
        self.assertEqual(self.gaps(), {})
        del reasons["long.js"]  # nobody looks for long lines where nothing changed
        self.assertEqual(self.gaps(material=False), reasons)

    def test_a_file_that_becomes_a_link(self):
        os.unlink(os.path.join(self.repo, "docs/a.md"))
        os.symlink("../README.md", os.path.join(self.repo, "docs/a.md"))
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "link")
        self.export()
        self.assertEqual([row["status"] for row in self.index["changed"]], ["T", "M"])
        self.assertEqual(self.gaps(), {"docs/a.md": "symlink"})
        self.assertEqual(self.read("base/docs/a.md"), b"a\n")
        self.assertNotIn("docs/a.md", self.files())

    def test_where_a_link_leads_is_shown_and_scanned_up_to_a_limit(self):
        longest = "a/" * (view.MAX_TARGET // 2)
        self.tree({"short": ("120000", b"../x"), "longest": ("120000", longest.encode()), "longer": ("120000", longest.encode() + b"b"), "odd": ("120000", b"\xff\n")})
        for material in (True, False):
            self.export()
            rows = {gap["path"]: gap for gap in self.index["not_checkable"] if gap["reason"] == "symlink"}
            self.assertEqual({gap["material"] for gap in rows.values()}, {material})
            self.assertEqual({path: gap.get("target") for path, gap in rows.items()}, {"short": "../x", "longest": longest, "longer": None, "odd": "\udcff\n"})
            self.assertEqual({path: gap.get("target_bytes") for path, gap in rows.items()}, {"short": None, "longest": None, "longer": 4097, "odd": None})
            self.assertNotIn(b"a/b\"", self.read("index.json"), "no part of the one that is too long")
            found = dict(view.scannable(self.root))
            self.assertEqual({path: found.get(path) for path in rows}, {"short": b"../x", "longest": longest.encode(), "longer": None, "odd": b"\xff\n"})
            self.publish()
            self.git("read-tree", "HEAD")
            self.git("update-index", "--add", "--cacheinfo", "100644,%s,more.txt" % self.git("rev-parse", "main:README.md"))
            self.git("commit", "-q", "--allow-empty", "-m", "more")

    def test_a_file_that_becomes_a_directory(self):
        os.unlink(os.path.join(self.repo, "docs/a.md"))
        self.commit("directory", {"docs/a.md/index.md": "a\n", "docs/a.md/more.md": "b\n"})
        self.export()
        rows = {row["path"]: row for row in self.index["changed"]}
        self.assertEqual({path: row["status"] for path, row in rows.items()}, {"docs/a.md": "D", "docs/a.md/index.md": "A", "docs/a.md/more.md": "A", "src/app.py": "M"})
        for path, row in rows.items():
            self.assertTrue(self.read(row["patch"]).startswith(b"diff --git a/%s b/" % path.encode()), path)

    def test_the_name_of_a_file_does_not_bring_what_is_below_it(self):
        """A file gives way to a directory with much that nobody can read, and comes back. git takes its name for all of that."""
        def check(status, below, expected):
            calls = self.diffs_of_export()
            self.assertEqual(sorted(path for paths, _ in calls for path in paths), ["assets", "assets.md", "assets/a.txt"])
            self.assertLess(sum(len(out) for _, out in calls), 2048)
            self.assertEqual(self.gaps(material=below == "A"), {"assets/big.txt": "too_large", "assets/logo.png": "binary"}, "what is gone holds nobody up")
            rows = {row["path"]: row for row in self.index["changed"]}
            self.assertEqual({path: row["status"] for path, row in rows.items()}, {
                "assets": status, "assets.md": below, "assets/a.txt": below, "assets/big.txt": below, "assets/logo.png": below})
            self.assertEqual(self.read(rows["assets"]["patch"]).decode(), "diff --git a/assets b/assets\n%s\\ No newline at end of file\n" % expected)
            self.assertEqual(rows["assets"]["patch_lines"], 9)
            self.assertTrue(self.read(rows["assets/a.txt"]["patch"]).startswith(b"diff --git a/assets/a.txt b/assets/a.txt\n"))

        self.commit("file", {"assets": "one\ntwo"})
        self.publish()
        blob, none = self.git("rev-parse", "HEAD:assets"), "0" * 40
        os.unlink(os.path.join(self.repo, "assets"))
        self.commit("directory", {"assets/big.txt": "x\n" * 3 * 1024 * 1024, "assets/logo.png": b"\0\n" * 4, "assets/a.txt": "a\n", "assets.md": "m\n"})
        check("D", "A", "deleted file mode 100644\nindex %s..%s\n--- a/assets\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-one\n-two\n" % (blob, none))
        self.publish()
        self.git("rm", "-q", "-r", "assets", "assets.md")
        self.commit("file again", {"assets": "one\ntwo"})
        check("A", "D", "new file mode 100644\nindex %s..%s\n--- /dev/null\n+++ b/assets\n@@ -0,0 +1,2 @@\n+one\n+two\n" % (none, blob))

    def test_a_submodule_that_moves(self):
        self.git("update-index", "--add", "--cacheinfo", "160000,%s,sub" % self.git("rev-parse", "main"))
        self.git("commit", "-q", "-m", "sub")
        self.publish()
        self.git("update-index", "--cacheinfo", "160000,%s,sub" % self.git("rev-parse", "HEAD"))
        self.git("commit", "-q", "-m", "moved")
        self.export()
        self.assertEqual(self.gaps(), {"sub": "submodule"})

    def test_what_holds_nobody_up(self):
        """What a reader can see after all, and what nobody has to read. Of the second kind the snapshot still says why it is not there."""
        wide = "y" * 3000
        self.on_target({"lib/wide.js": "var a = 1;\n%s\n" % wide, "lib/less.js": "a\n%s\n" % wide, "assets/gone.png": PICTURE, "old.bin": b"\0\1"})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("change", {
            "src/cjk.py": "# %s\n" % ("\u5b57" * 700), "lib/edge.js": "y" * 2000 + "\r\n", "lib/wide.js": "var a = 2;\n%s\n" % wide, "lib/less.js": "a\n",
            "docs/guide.md": "word " * 600 + "\n", "assets/logo.png": PICTURE, "assets/gone.png": None, "old.bin": None,
        })
        found = self.export()
        self.assertEqual(self.gaps(), {})
        self.assertEqual(self.gaps(material=False), {
            "docs/guide.md": "overlong_line", "assets/logo.png": "binary", "assets/gone.png": "binary", "old.bin": "binary"})
        patches = {row["path"]: row["patch"] for row in self.index["changed"]}
        self.assertEqual([path for path, patch in patches.items() if not patch], ["assets/gone.png", "assets/logo.png", "old.bin"])
        self.assertEqual(view.load_index(self.root).changed, found.changed, "an import counts as the export did")

    def test_what_looks_harmless_and_holds_a_change_all_the_same(self):
        """A picture that a test compares with, that could run or is none, and a long line of what a machine or an agent acts on."""
        tool, wide = b"\x7fELF\2\1\1" + b"\0" * 32, "word " * 600 + "\n"
        self.on_target({"assets/was.png": tool})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.put(os.path.join(self.repo, "assets/run.png"), PICTURE, 0o755)
        pictures = {"src/__snapshots__/a.png": PICTURE, "tests/golden.png": PICTURE, "assets/tool.png": tool, "assets/was.png": PICTURE}
        lines = dict.fromkeys(("assets/logo.svg", "dist/app.min.js", "AGENTS.md", "docs/page.mdx"), wide)
        self.commit("change", dict(pictures, **lines))
        self.export()
        self.assertEqual(self.gaps(), dict(dict.fromkeys([*pictures, "assets/run.png"], "binary"), **dict.fromkeys(lines, "overlong_line")))
        self.assertEqual(self.gaps(material=False), {})

    def test_a_large_verified_picture_is_no_material_gap_but_a_fake_or_executable_one_is(self):
        big_png = PICTURE + b"\0" * 128
        big_elf = b"\x7fELF\2\1\1" + b"\0" * 128
        self.put(os.path.join(self.repo, "assets/exec-big.png"), big_png, 0o755)
        self.commit("big media", {
            "assets/banner.png": big_png, "assets/fake-big.png": big_elf, "snapshots/banner.png": big_png,
        })
        with mock.patch.object(view, "MAX_FILE", 64):
            found = self.export()
        self.assertEqual(self.gaps(material=False), {"assets/banner.png": "too_large"})
        self.assertEqual(self.gaps(), {"assets/fake-big.png": "too_large", "assets/exec-big.png": "too_large", "snapshots/banner.png": "too_large"})
        self.assertEqual(view.load_index(self.root).changed, found.changed)

    def test_valid_jpeg_without_early_nul_bytes_is_no_material_gap(self):
        jpeg = b"\xff\xd8\xff\xfe" + b"A" * 9000 + b"\xff\xd9"
        self.commit("jpeg", {"assets/photo.jpg": jpeg})
        found = self.export()
        self.assertEqual(self.gaps(), {})
        self.assertEqual(self.gaps(material=False), {"assets/photo.jpg": "binary"})
        self.assertEqual(view.load_index(self.root).changed, found.changed)

    def test_unchanged_large_media_is_not_read_from_git(self):
        big_png = PICTURE + b"\0" * 128
        self.on_target({"assets/unchanged.png": big_png})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("doc", {"README.md": "# Updated\n"})
        read_oids = []
        orig = gitio.Blobs.read

        def spy(blob_self, oid, limit=None):
            read_oids.append((oid, limit))
            return orig(blob_self, oid, limit)

        with mock.patch.object(view, "MAX_FILE", 64), mock.patch.object(gitio.Blobs, "read", spy):
            self.export()
        self.assertEqual([oid for oid, lim in read_oids if lim is not None], [])


class Screened(ViewCase):
    """What looks like a secret stays here. It stops a run where the change or the caller brings it; what lay there before is left out."""

    TOKEN = "gl" + "pat-" + "aZ3kP9qL2mX7vB5nR8tY"

    def screen(self, inputs=None):
        """What index.json says after the look for secrets, and what the user is told."""
        found, said = self.export(inputs=inputs), io.StringIO()
        names = [entry.path for entry in gitio.list_tree(self.repo, "HEAD")]
        with contextlib.redirect_stderr(said):
            view.screen(self.root, names, {change.path for change in found.changed})
        with open(os.path.join(self.root, "index.json"), encoding="utf-8") as handle:
            self.index = json.load(handle)
        self.assertEqual(view.load_index(self.root).changed, found.changed)
        return said.getvalue()

    def test_a_file_that_did_not_change_is_left_out(self):
        os.symlink("../" + self.TOKEN, os.path.join(self.repo, "link"))
        self.on_target({"ops/token.txt": self.TOKEN + "\n", "ops/.env": "x = 1\n"})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("change", RepoCase.change)
        said = self.screen()
        self.assertEqual(self.gaps(material=False), {"link": "withheld", "ops/.env": "withheld", "ops/token.txt": "withheld"})
        self.assertEqual((self.gaps(), self.files()), ({}, ["README.md", "docs/a.md", "src/app.py"]))
        self.assertIn("note: 3 file(s) that did not change look like a secret and stay out of the snapshot: link, ops/.env, ops/token.txt", said)
        self.assertNotIn(self.TOKEN, said)
        for name in self.files("."):
            self.assertNotIn(self.TOKEN.encode(), self.read(name), name)

    def test_what_the_change_or_the_caller_brings_stops_it(self):
        self.assertEqual(self.screen(inputs={"task.md": b"do it\n"}), "")
        self.assertRaisesCode("pre_disclosure_secret", self.screen, inputs={"task.md": self.TOKEN.encode()})
        for path, data in (("src/token.py", "t = '%s'\n" % self.TOKEN), ("ops/.env", "x = 1\n"), ("src/%s.py" % self.TOKEN, "x\n")):
            with self.subTest(path):
                self.commit("secret", {path: data})
                self.assertRaisesCode("pre_disclosure_secret", self.screen)
                self.commit("away", {path: None})

    def test_a_name_that_is_a_secret_itself_would_still_leave(self):
        self.on_target({"src/%s.py" % self.TOKEN: "x\n"})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("change", RepoCase.change)
        self.assertRaisesCode("pre_disclosure_secret", self.screen)

    def test_unchanged_path_containing_context_detected_secret_blocks_and_redacts(self):
        secret = "s9K2pQ7mX4vR8nW1"
        self.on_target({"legacy/%s.properties" % secret: "db.password=%s\n" % secret})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("change", RepoCase.change)
        said = io.StringIO()
        found = self.export()
        names = [entry.path for entry in gitio.list_tree(self.repo, "HEAD")]
        with contextlib.redirect_stderr(said):
            self.assertRaisesCode("pre_disclosure_secret", view.screen, self.root, names, {c.path for c in found.changed})
        self.assertNotIn(secret, said.getvalue())
        self.assertIn("<redacted>", said.getvalue())

    def test_secret_from_withheld_file_in_other_file_or_filename(self):
        secret = "s9K2pQ7mX4vR8nW1"
        self.on_target({"config/app.properties": "db.password=%s\n" % secret, "docker-compose.yml": "MYSQL_PASSWORD: %s\n" % secret})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("change", RepoCase.change)
        said = self.screen()
        self.assertEqual(self.gaps(material=False), {"config/app.properties": "withheld", "docker-compose.yml": "withheld"})
        self.assertNotIn("docker-compose.yml", self.files())
        self.assertNotIn(secret, said)
        # If the recognized secret also appears in an unchanged filename, screening must block and redact.
        self.on_target({"legacy/%s.txt" % secret: "plain\n"})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("change", RepoCase.change)
        said2, found = io.StringIO(), self.export()
        names = [entry.path for entry in gitio.list_tree(self.repo, "HEAD")]
        with contextlib.redirect_stderr(said2):
            self.assertRaisesCode("pre_disclosure_secret", view.screen, self.root, names, {c.path for c in found.changed})
        self.assertNotIn(secret, said2.getvalue())
        self.assertIn("<redacted>", said2.getvalue())
        self.assertIn("fingerprint=", said2.getvalue())

    def test_specific_secret_in_attachment_name_blocks_with_fingerprint(self):
        secret = "s9K2pQ7mX4vR8nW1"
        self.on_target({"config/app.properties": "db.password=%s\n" % secret})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("change", RepoCase.change)
        said, found = io.StringIO(), self.export(inputs={"attach-1/%s.txt" % secret: b"notes\n"})
        names = [entry.path for entry in gitio.list_tree(self.repo, "HEAD")]
        with contextlib.redirect_stderr(said):
            self.assertRaisesCode("pre_disclosure_secret", view.screen, self.root, names, {c.path for c in found.changed})
        self.assertNotIn(secret, said.getvalue())
        self.assertIn("fingerprint=", said.getvalue())

    def test_weak_password_in_unchanged_compose_does_not_poison_other_files(self):
        self.on_target({
            "docker-compose.yml": "DATABASE_URL: postgres://" + "postgres:" + "postgres@db:5432/app\n",
            "docker/postgres/init.sql": "SELECT 1;\n",
        })
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("db", {"src/db.py": "# connect to postgres\n"})
        said = self.screen(inputs={"task.md": b"update postgres helper\n"})
        self.assertEqual(self.gaps(material=False), {"docker-compose.yml": "withheld"})
        self.assertIn("docker/postgres/init.sql", self.files())
        self.assertIn("docker-compose.yml", said)

    def test_short_password_copied_out_of_a_withheld_file_blocks_with_its_fingerprint(self):
        short, weak = "Ab12" + "Cd34", "postgres"
        self.on_target({"conf/app.properties": "# db\ndb.password=%s\n" % short, "conf/dev.properties": "db.password = %s\n" % weak})
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("change", {"src/db.py": "# connect to postgres\n"})
        said = self.screen(inputs={"prompt.md": b"Which password does postgres have?\n"})
        self.assertEqual(self.gaps(material=False), {"conf/app.properties": "withheld", "conf/dev.properties": "withheld"})
        self.assertNotIn(short, said)

        def check(value, origin, place, inputs=None):
            told, found = io.StringIO(), self.export(inputs=inputs)
            names = [entry.path for entry in gitio.list_tree(self.repo, "HEAD")]
            with contextlib.redirect_stderr(told):
                self.assertRaisesCode("pre_disclosure_secret", view.screen, self.root, names, {c.path for c in found.changed})
            fingerprint = leak.Hit("gradle_credential", origin, 0, value).fingerprint
            self.assertRegex(told.getvalue(), r"gradle_credential %s:\d value=\S+ fingerprint=%s\n" % (origin, fingerprint))
            self.assertIn("recognized_secret %s:0" % place, told.getvalue())
            self.assertNotIn(value, told.getvalue())

        app, dev = "conf/app.properties", "conf/dev.properties"
        check(short, app, "inputs/prompt.md", {"prompt.md": b"It signs in with Ab12Cd34, does it not?\n"})
        check(short, app, "inputs/prompt.md", {"prompt.md": b"The settings:\ndb.password=Ab12Cd34\n"})
        check(short, app, "<redacted>", {"attach-1/%s.txt" % short: b"notes\n"})
        check(weak, dev, "inputs/prompt.md", {"prompt.md": b"It has `db.password = postgres` in it.\n"})
        for path, data, place in (("src/conn.py", "connect('%s')\n" % short, "src/conn.py"), ("src/%s.bin" % short, b"\0\1", "<redacted>")):
            self.commit("copy", {path: data})
            check(short, app, place)
            self.commit("away", {path: None})


class Paths(ViewCase):
    def test_a_path_that_leaves_the_snapshot_stops_everything(self):
        blob = ("100644", b"x\n")
        inner = self.tree({"config": blob})
        for name in ("..", ".git", ".GIT", ".g\u200cit", ".git. ", "git~1", "."):
            self.tree({"a.txt": blob, name: ("040000", inner)})
            self.assertRaisesCode("unsafe_tree", self.export)
            self.assertFalse(os.path.exists(os.path.join(self.root, "files")))
        self.tree({"a.txt": blob, ".github": ("040000", inner), ".gitignore": blob})
        self.export()
        self.assertEqual(self.files(), [".github/config", ".gitignore", "a.txt"])

    def test_names_that_a_mac_takes_for_one_are_left_out_on_every_computer(self):
        blob = ("100644", b"x\n")
        folder = self.tree({"b.txt": blob})
        self.tree({"README": blob, "readme": blob, "caf\u00e9": blob, "cafe\u0301": blob, "Dir": ("040000", folder), "dir": blob, "fine": blob})
        self.export()
        self.assertEqual(self.files(), ["fine"])
        self.assertEqual({path for path, reason in self.gaps().items() if reason == "collision"},
                         {"README", "readme", "caf\u00e9", "cafe\u0301", "Dir/b.txt", "dir"})

    def test_which_names_collide(self):
        self.assertEqual(view.colliding(["a/B/c", "a/b/d", "x"]), {"a/B/c", "a/b/d"})
        self.assertEqual(view.colliding(["stra\u00dfe", "strasse", "\u212b", "\u00e5"]), {"stra\u00dfe", "strasse", "\u212b", "\u00e5"})
        self.assertEqual(view.colliding(["a", "b", "a.b", "c/a"]), set())

    def test_a_name_with_signs_that_git_reads_in_its_own_way(self):
        """A pathspec takes [1] and :(top) for something else, and git on a Mac spells an accent anew."""
        blob = ("100644", b"x\n")
        self.tree({"b [1].txt": blob, "b 1.txt": blob, "cafe\u0301.txt": blob, ":(top)x": blob, "*": blob, "-U0": blob})
        self.export()
        rows = {row["path"]: row for row in self.index["changed"] if row["status"] == "A"}
        self.assertEqual(set(rows), {"b [1].txt", "b 1.txt", "cafe\u0301.txt", ":(top)x", "*", "-U0"})
        for path, row in rows.items():
            self.assertIn(b"+x\n", self.read(row["patch"]), path)

    def test_a_name_that_no_file_can_have(self):
        self.tree({"b\udcff": ("100644", b"x\n"), "n" * 256: ("100644", b"x\n"), "fine": ("100644", b"x\n")})
        self.export()
        self.assertEqual(self.files(), ["fine"])
        self.assertEqual(sorted(reason for path, reason in self.gaps().items() if path not in ("README.md", "docs/a.md", "src/app.py")),
                         ["unrepresentable_path"] * 2)


class Leases(ViewCase):
    def test_a_view_that_somebody_needs_stays_and_one_that_was_left_goes(self):
        alive, left, fresh = (view.Lease("s-%016x" % number) for number in range(3))
        for lease in (left, fresh):
            os.close(lease.descriptor)
        old = time.time() - 2 * view.STALE_SECONDS
        for lease in (alive, left):
            os.utime(lease.path + ".lock", (old, old))
        code = "import sys; sys.path.insert(0, %r); from ahoo_swarm import view; view.sweep()" % os.path.dirname(os.path.dirname(view.__file__))
        subprocess.run(["python3", "-B", "-c", code], check=True, env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
        self.assertEqual([os.path.isdir(lease.path) for lease in (alive, left, fresh)], [True, False, True])
        alive.release()
        self.assertEqual(sorted(os.listdir(view.views_dir())), [os.path.basename(fresh.path), os.path.basename(fresh.path) + ".lock"])

    def test_the_age_is_that_of_the_file_that_is_locked(self):
        """Right after the lock was taken another file has its name: an old one says nothing about the view that is there."""
        lease, flock = view.Lease("s-" + "1" * 16), fcntl.flock
        os.close(lease.descriptor)
        old = time.time() - 2 * view.STALE_SECONDS

        def swap(descriptor, how):
            flock(descriptor, how)
            os.utime(self.put("other", ""), (old, old))
            os.replace(os.path.join(self.tmp, "other"), lease.path + ".lock")

        with mock.patch.object(view.fcntl, "flock", swap):
            view.sweep()
        self.assertTrue(os.path.isdir(lease.path))

    def test_a_lease_ends_also_when_its_lock_cannot_be_deleted(self):
        gone, kept = view.Lease("s-" + "1" * 16), view.Lease("s-" + "2" * 16)
        os.unlink(gone.path + ".lock")
        gone.release()
        with self.assertRaisesRegex(ValueError, "what went wrong before"):
            try:
                raise ValueError("what went wrong before")
            finally:
                with mock.patch.object(view.os, "unlink", side_effect=PermissionError):
                    kept.release()
        for lease in (gone, kept):
            self.assertRaises(OSError, os.fstat, lease.descriptor)
            self.assertFalse(os.path.exists(lease.path))

    def test_the_directory_of_views_has_to_be_our_own(self):
        os.chmod(os.path.dirname(view.views_dir()), 0o755)
        self.assertRaisesCode("state_unwritable", view.views_dir)

    def test_only_the_view_of_the_run_is_deleted(self):
        self.export()
        self.assertFalse(view.discard(self.root, "s-" + "1" * 16))
        self.assertFalse(view.discard(self.repo, "s-" + "0" * 16))
        self.assertTrue(os.path.isdir(self.root) and os.path.isdir(self.repo))
        self.assertTrue(view.discard(self.root, "s-" + "0" * 16))
        self.assertFalse(os.path.exists(self.root))


if __name__ == "__main__":
    unittest.main()
