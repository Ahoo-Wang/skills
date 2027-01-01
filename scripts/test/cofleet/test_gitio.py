import sys; sys.dont_write_bytecode = True
import os
import subprocess
import unittest
from unittest import mock

from _support import RepoCase, clean_env, environment

from cofleet import gitio


class Identity(RepoCase):
    def id_of(self, url, aliases=None):
        self.git("config", "remote.origin.url", url)
        return gitio.repo_id(gitio.open_repo(self.repo), aliases or {})[0]

    def test_every_way_to_reach_a_repository_gives_one_id(self):
        for url in (
            "https://github.com/Team/App.git", "https://github.com/team/app", "https://github.com:443/team/app.git/", "http://github.com/team/app",
            "git@github.com:Team/App.git", "github.com:team/app", "ssh://git@github.com/team/app.git", "ssh://git@github.com:22/team/app",
            "ssh://git@ssh.github.com:443/team/app.git", "git://github.com/team/app.git", "https://user:pass@github.com/team/app.git",
        ):
            self.assertEqual(self.id_of(url), "github.com/team/app", url)

    def test_a_port_that_is_not_usual_belongs_to_the_id_and_an_alias_stands_for_a_host(self):
        self.assertEqual(self.id_of("https://git.example.com:8443/a/b"), "git.example.com:8443/a/b")
        self.assertEqual(self.id_of("ssh://git@git.example.com:2222/a/b"), "git.example.com/a/b")
        self.assertEqual(self.id_of("work:a/b.git", {"Work": "GitHub.com"}), "github.com/a/b")

    def test_the_users_own_names_for_a_url_count(self):
        config = self.put("gitconfig", '[url "https://github.com/"]\n\tinsteadOf = gh:\n')
        with environment(GIT_CONFIG_GLOBAL=config):
            self.assertEqual(self.id_of("gh:team/app"), "github.com/team/app")

    def test_a_password_is_never_shown(self):
        secret = "hunter" + "2hunter2"
        self.git("config", "remote.origin.url", "https://me:%s@git.example.com/team/app.git" % secret)
        ran = self.swarm("verify", "--json")
        self.assertNotIn(secret, ran.out + ran.err)
        ran = self.swarm("doctor")
        self.assertNotIn(secret, ran.out + ran.err)
        self.assertIn("git.example.com/team/app", ran.out)

    def test_a_remote_on_this_computer_and_none_at_all(self):
        local = self.id_of(os.path.join(self.tmp, "origin.git"))
        self.assertRegex(local, r"\Alocal/[0-9a-f]{16}\Z")
        self.assertEqual(self.id_of("../origin.git"), local)
        self.assertEqual(self.id_of("file://" + os.path.join(self.tmp, "origin.git")), local)
        self.git("config", "--unset", "remote.origin.url")
        name, warning = gitio.repo_id(gitio.open_repo(self.repo), {})
        self.assertRegex(name, r"\Aoriginless/[0-9a-f]{16}\Z")
        self.assertIn("no remote origin", warning)
        self.assertIn("no remote origin", self.swarm("verify").err)

    def test_unborn_originless_repo_raises_empty_change_and_doctor_handles_it(self):
        self.settings()
        unborn = os.path.join(self.tmp, "unborn")
        os.mkdir(unborn)
        self.git("init", "-q", "-b", "main", cwd=unborn)
        self.assertRaisesCode("empty_change", gitio.repo_id, gitio.open_repo(unborn), {})
        ran = self.swarm("doctor", "--json", cwd=unborn)
        self.assertEqual((ran.code, ran.error), (64, "empty_change"))
        self.assertIn("empty_change:", ran.result()["repository"])


class Refused(RepoCase):
    def test_a_shallow_clone(self):
        shallow = os.path.join(self.tmp, "shallow")
        self.git("clone", "-q", "--depth", "1", "--branch", "feat/x", "file://" + self.repo, shallow)
        self.assertRaisesCode("repo_shallow", gitio.open_repo, shallow)

    def test_replaced_commits_and_grafts(self):
        self.git("replace", "HEAD", "HEAD^")
        self.assertRaisesCode("repo_replaced", gitio.open_repo, self.repo)
        self.git("replace", "-d", "HEAD")
        gitio.open_repo(self.repo)
        self.put(os.path.join(self.repo, ".git/info/grafts"), self.git("rev-parse", "HEAD") + "\n")
        self.assertRaisesCode("repo_replaced", gitio.open_repo, self.repo)

    def test_two_merge_bases_and_none(self):
        one = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "main")
        two = self.commit("other", {"b.txt": "b\n"})
        self.git("merge", "-q", "--no-edit", one)
        self.publish()
        self.git("checkout", "-q", "feat/x")
        self.git("merge", "-q", "--no-edit", two)
        self.commit("more", {"c.txt": "c\n"})
        repo = gitio.open_repo(self.repo)
        self.assertIn("2 merge bases", str(self.assertRaisesCode("ambiguous_merge_base", gitio.load_subject, repo, None)))
        self.git("checkout", "-q", "--orphan", "alone")
        self.commit("alone")
        self.assertRaisesCode("ambiguous_merge_base", gitio.load_subject, repo, None)

    def test_nothing_changed_and_no_target(self):
        repo = gitio.open_repo(self.repo)
        self.publish()
        self.assertRaisesCode("empty_change", gitio.load_subject, repo, None)
        self.assertRaisesCode("usage", gitio.load_subject, repo, "nowhere")
        self.assertRaisesCode("usage", gitio.open_repo, self.tmp)


class Change(RepoCase):
    change = {"src/app.py": "def one():\n    return 2\n", "new.txt": "n\n", "README.md": None}

    def subject(self, base=None, cwd=None):
        return gitio.load_subject(gitio.open_repo(cwd or self.repo), base).data

    def test_what_it_is(self):
        found = self.subject()
        self.assertEqual(found["target_ref"], "refs/remotes/origin/main")
        self.assertEqual((found["branch"], found["merge_base"]), ("feat/x", self.git("rev-parse", "main")))
        self.assertEqual([(c["path"], c["status"]) for c in found["changed"]], [("README.md", "D"), ("new.txt", "A"), ("src/app.py", "M")])
        self.assertIsNone(found["changed"][0]["new_oid"])
        self.assertIsNone(found["changed"][1]["old_oid"])
        self.assertRegex(found["patch_id"], r"\A[0-9a-f]{40}\Z")
        self.assertEqual([c["patch_id"] for c in found["commits"]], [found["patch_id"]])

    def test_the_same_from_a_directory_below(self):
        self.assertEqual(self.subject(cwd=os.path.join(self.repo, "docs")), self.subject())

    def test_the_target_by_its_names(self):
        self.git("branch", "develop", "main")
        for name, ref in {"main": "refs/remotes/origin/main", "origin/main": "refs/remotes/origin/main", "develop": "refs/heads/develop",
                          "refs/heads/main": "refs/heads/main"}.items():
            self.assertEqual(self.subject(name)["target_ref"], ref)
        self.git("symbolic-ref", "-d", "refs/remotes/origin/HEAD")
        self.assertEqual(self.subject()["target_ref"], "refs/remotes/origin/main")
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.assertRaisesCode("usage", self.subject)

    def test_a_rebase_and_an_amend_keep_what_ties_them_together(self):
        before = self.subject()
        self.on_target({"other.txt": "o\n"})
        self.git("rebase", "-q", "origin/main")
        rebased = self.subject()
        self.assertNotEqual(rebased["head_tree"], before["head_tree"])
        self.assertEqual(rebased["patch_id"], before["patch_id"])
        self.commit("changed", {"src/app.py": "def one():\n    return 3\n"}, amend=True, GIT_COMMITTER_DATE="2026-02-02T00:00:00Z")
        amended = self.subject()
        self.assertNotEqual(amended["patch_id"], before["patch_id"])
        self.assertEqual([c["key"] for c in amended["commits"]], [c["key"] for c in before["commits"]])

    def test_the_environment_and_the_settings_change_nothing(self):
        right = self.subject()
        other = os.path.join(self.tmp, "other")
        os.mkdir(other)
        self.git("init", "-q", cwd=other)
        config = self.put("gitconfig", "[diff]\n\tnoprefix = true\n\talgorithm = patience\n\tcontext = 9\n\torderFile = %s\n" % self.put("order", "src/*\n"))
        for key, value in {"diff.renames": "true", "diff.mnemonicPrefix": "true", "diff.external": "false", "core.quotePath": "false", "log.showSignature": "true"}.items():
            self.git("config", key, value)
        with environment(GIT_DIR=os.path.join(other, ".git"), GIT_WORK_TREE=other, GIT_INDEX_FILE="/nowhere", GIT_CONFIG_GLOBAL=config,
                         GIT_EXTERNAL_DIFF="false", GIT_DIFF_OPTS="-u0", GIT_OBJECT_DIRECTORY="/nowhere", GIT_CONFIG_COUNT="1",
                         GIT_CONFIG_KEY_0="diff.context", GIT_CONFIG_VALUE_0="1"):
            self.assertEqual(self.subject(), right)

    def test_what_lies_between_two_states(self):
        """The same as for the whole change, and also between trees: after an amend nothing else may be left of a state."""
        repo = gitio.open_repo(self.repo)
        found = gitio.load_subject(repo, None)
        whole, tree = gitio.risk_changes(repo, found), found.data["head_tree"]
        self.assertEqual([(c.path, c.status, c.added, c.deleted, c.binary) for c in whole], [
            ("README.md", "D", 0, 1, False), ("new.txt", "A", 1, 0, False), ("src/app.py", "M", 1, 1, False)])
        for head in (found.head, tree):
            self.assertEqual(gitio.changes_between(self.repo, found.base, head), whole)
        self.assertEqual(gitio.changes_between(self.repo, tree, tree), [])
        later = self.commit("binary", {"a.bin": b"\0"})
        self.assertEqual([(c.path, c.added, c.binary) for c in gitio.changes_between(self.repo, tree, later)], [("a.bin", 0, True)])
        gone = "0" * 39 + "1"
        for pair in ((gone, tree), (tree, gone)):
            self.assertIsNone(gitio.changes_between(self.repo, *pair), "nobody can tell without the objects")

    def test_what_a_branch_changed_while_it_went_on(self):
        start, own = self.git("rev-parse", "main"), self.git("rev-parse", "feat/x")
        self.on_target({"other.txt": "o\n", "docs/a.md": None})
        first = self.git("rev-parse", "origin/main")
        self.on_target({"other.txt": None, "src/app.py": "def one():\n    return 4\n"})
        second = self.git("rev-parse", "origin/main")
        self.assertEqual(gitio.advanced(self.repo, start, first), {"other.txt", "docs/a.md"})
        self.assertEqual(gitio.advanced(self.repo, start, second), {"docs/a.md", "src/app.py"}, "the two states count, and not the way between them")
        self.assertEqual(gitio.advanced(self.repo, first, second), {"other.txt", "src/app.py"})
        nothing = gitio.advanced(self.repo, first, first)
        self.assertEqual((nothing, type(nothing)), (frozenset(), frozenset), "that nothing has changed is known, unlike None")
        self.git("checkout", "-q", "--detach", start)
        self.git("mv", "README.md", "ABOUT.md")
        self.assertEqual(gitio.advanced(self.repo, start, self.commit("rename")), {"README.md", "ABOUT.md"}, "a rename is of interest under both names")
        gone = "0" * 39 + "1"
        for name, old, new in (("a target that was set back", second, first), ("one that was rewritten", first, own),
                               ("an old tip that is gone", gone, second), ("a new one that is not here", first, gone)):
            self.assertIsNone(gitio.advanced(self.repo, old, new), name)
        with mock.patch.object(gitio, "differing", lambda *_: None):
            self.assertIsNone(gitio.advanced(self.repo, first, second), "an ancestor whose files nobody can read")

    def test_an_attribute_does_not_make_a_text_of_what_is_binary(self):
        """Nor the other way round: what git itself takes for binary stays so, as it has no lines to count."""
        base = self.git("rev-parse", "HEAD")
        files = {".gitattributes": "*.png diff\n*.py -diff\n", "a.png": b"a\0b\n", "b.png": b"a\n" * 4001 + b"\0", "src/c.py": "c = 1\n"}
        found = gitio.changes_between(self.repo, base, self.commit("attributes", files))
        self.assertEqual([(c.path, c.added, c.binary) for c in found], [
            (".gitattributes", 2, False), ("a.png", 0, True), ("b.png", 4002, False), ("src/c.py", 0, True)], "only how it begins counts, as for git")
        before, after = self.git("rev-parse", "HEAD"), self.commit("gone", {"a.png": None})
        self.assertEqual([(c.path, c.deleted, c.binary) for c in gitio.changes_between(self.repo, before, after)], [("a.png", 0, True)])
        # A submodule is a commit of another repository, which nobody can read here.
        self.git("update-index", "--add", "--cacheinfo", "160000,%s,lib" % ("0" * 39 + "1"))
        self.git("commit", "-q", "-m", "module")
        self.assertEqual([(c.path, c.added, c.binary) for c in gitio.changes_between(self.repo, after, "HEAD")], [("lib", 1, False)])

    def test_what_a_merge_differs_in(self):
        repo, start, head = gitio.open_repo(self.repo), self.git("rev-parse", "main"), self.git("rev-parse", "HEAD")
        self.on_target({"other.txt": "o\n"})
        first = self.git("rev-parse", "origin/main")
        self.on_target({"docs/a.md": "b\n"})
        second = self.git("rev-parse", "origin/main")
        then, other = self.git("merge-tree", "--write-tree", first, head), self.git("rev-parse", "HEAD^{tree}")
        own, gone = {"src/app.py", "new.txt", "README.md"}, "0" * 39 + "1"
        self.assertEqual(gitio.merge_diffs(repo, second, head, {second, start, gone}, {(first, head, then), (first, head, other), (gone, head, then)}), {
            second: own, start: own | {"other.txt", "docs/a.md"}, then: {"docs/a.md"}}, "a tree that this merge does not come to is left out")
        self.assertEqual(gitio.merge_diffs(repo, gone, head, {start}, {(first, head, then)}), {}, "nobody can tell what the merge is")
        # An earlier commit's merge can be recreated against a newer HEAD too.
        self.commit("unrelated", {"docs/note.md": "n\n"})
        head2 = self.git("rev-parse", "HEAD")
        self.assertEqual(gitio.merge_diffs(repo, second, head2, {second, start}, {(first, head, then)})[then], {"docs/a.md", "docs/note.md"})
        self.git("reset", "--hard", "-q", head)
        self.on_target({"src/app.py": "def one():\n    return 3\n"})
        self.assertEqual(gitio.merge_diffs(repo, self.git("rev-parse", "origin/main"), head, {start}, {(first, head, then)}), {}, "a conflict")

    def test_no_patch_id_stands_for_a_diff_with_a_nul(self):
        self.commit("nul", {".gitattributes": "*.dat diff\n", "a.dat": b"a\0b\n"})
        found = self.subject()
        self.assertEqual(found["patch_id"], "unbound")
        self.assertEqual({c["patch_id"] for c in found["commits"]}, {None})
        self.assertRegex(found["diff_digest"], r"\A[0-9a-f]{64}\Z")

    def test_a_name_that_is_no_utf8_goes_through_a_receipt(self):
        from cofleet.base import canonical, parse_json
        raw = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=self.repo, input=b"x\n", stdout=subprocess.PIPE, env=clean_env()).stdout.strip()
        subprocess.run(["git", "update-index", "--index-info"], cwd=self.repo, input=b"100644 " + raw + b"\tb\xff.txt\n", check=True, env=clean_env())
        self.git("commit", "-q", "-m", "odd")
        found = self.subject()
        self.assertIn("b\udcff.txt", [c["path"] for c in found["changed"]])
        self.assertEqual(parse_json(canonical(found)), found)


class Consistent(RepoCase):
    def test_the_tree_is_that_of_the_commit_also_when_head_moves_in_between(self):
        repo, first = gitio.open_repo(self.repo), self.git("rev-parse", "HEAD")
        tree, attempt = self.git("rev-parse", "HEAD^{tree}"), gitio.attempt
        moved = []

        def race(root, *args, **options):
            found = attempt(root, *args, **options)
            if not moved and found[1].strip() == first.encode():
                moved.append(self.commit("later", {"later.txt": "x\n"}))  # right after HEAD was read
            return found

        with mock.patch.object(gitio, "attempt", race):
            found = gitio.load_subject(repo, None).data
        self.assertEqual(len(moved), 1)
        self.assertNotEqual(self.git("rev-parse", "HEAD^{tree}"), tree)
        self.assertEqual((found["head_sha"], found["head_tree"]), (first, tree))
        self.assertEqual([change["path"] for change in found["changed"]], ["src/app.py"])


class OtherOwner(RepoCase):
    """A repository that belongs to another user, as in a container."""

    def setUp(self):
        super().setUp()
        plain = gitio.environment
        scope = mock.patch.object(gitio, "environment", lambda user_config=False: dict(plain(user_config), GIT_TEST_ASSUME_DIFFERENT_OWNER="1"))
        scope.start()
        self.addCleanup(scope.stop)

    def test_it_is_named_as_what_it_is(self):
        self.git("config", "safe.directory", "*")  # what a repository says about itself does not count
        error = self.assertRaisesCode("usage", gitio.open_repo, self.repo)
        self.assertIn("belongs to another user", str(error))
        self.assertIn("safe.directory", str(error))

    def test_the_users_own_word_counts_and_none_of_their_other_settings(self):
        for number, value in enumerate((self.repo, "*")):
            config = self.put("gitconfig-%d" % number, "[safe]\n\tdirectory = %s\n[diff]\n\tnoprefix = true\n[core]\n\tabbrev = 5\n" % value)
            with environment(GIT_CONFIG_GLOBAL=config):
                repo = gitio.open_repo(self.repo)
                found = gitio.load_subject(repo, None)
                self.assertEqual(found.data["head_sha"], self.git("rev-parse", "HEAD"))
                self.assertIn(b"diff --git a/src/app.py b/src/app.py", gitio.git(self.repo, "diff", found.base, found.head))
                with gitio.Blobs(self.repo) as blobs:
                    self.assertEqual(blobs.read(self.git("rev-parse", "main:README.md")), b"# App\n")
        config = self.put("other", "[safe]\n\tdirectory = %s\n" % self.home)
        with environment(GIT_CONFIG_GLOBAL=config):
            self.assertRaisesCode("usage", gitio.open_repo, self.repo)


class Delivered(RepoCase):
    """What the target has already, however it got there."""

    def now(self):
        return gitio.load_subject(gitio.open_repo(self.repo), None).data

    def check(self, expected, *before):
        """Which of these states count as delivered for the change as it is now."""
        receipts = [{"id": str(number), "subject": subject} for number, subject in enumerate(before)] + [{"id": "none", "subject": None}]
        found = gitio.delivered(self.repo, self.now(), receipts)
        self.assertEqual([str(number) in found for number in range(len(before))], expected)
        self.assertNotIn("none", found)

    def go_on(self):
        """The next change on the same branch, of the same file."""
        self.git("reset", "-q", "--hard", "refs/remotes/origin/main")
        self.commit("next", {"src/app.py": "def one():\n    return 9\n"})

    def land(self, *args):
        """Bring the branch onto the target in one of the ways of a forge."""
        self.git("checkout", "-q", "-B", "landing", "refs/remotes/origin/main")
        self.commit("meanwhile", {"other.txt": "o\n"})
        for call in args:
            self.git(*call)
        self.publish()
        self.git("checkout", "-q", "feat/x")

    def test_a_merge_a_rebase_and_a_squash(self):
        ways = {
            "merge": [("merge", "-q", "--no-ff", "--no-edit", "feat/x")],
            "rebase": [("cherry-pick", "main..feat/x")],
            "squash": [("merge", "-q", "--squash", "feat/x"), ("commit", "-q", "-m", "all of it")],
        }
        self.commit("more", {"src/b [1].py": "b\n"})
        start, first = self.git("rev-parse", "HEAD"), self.now()
        for name, calls in ways.items():
            self.git("reset", "-q", "--hard", start)
            self.publish("main")
            self.land(*calls)
            self.go_on()
            with self.subTest(name):
                self.check([True, False], first, self.now())

    def test_a_squash_that_the_next_change_does_not_stand_on(self):
        """The branch began anew where the first change had begun. What the target has shows only at its tip."""
        self.commit("more", {"src/b.py": "b\n"})
        first = self.now()
        self.land(("merge", "-q", "--squash", "feat/x"), ("commit", "-q", "-m", "all of it"))
        self.git("reset", "-q", "--hard", "main")
        self.commit("next", {"src/app.py": "def one():\n    return 9\n"})
        self.assertEqual(self.now()["merge_base"], first["merge_base"])
        self.assertNotIn(first["patch_id"], ["unbound", *(commit["patch_id"] for commit in first["commits"])], "only the change as a whole landed")
        self.check([True, False], first, self.now())
        self.check([False], dict(first, patch_id="unbound"))

    def test_what_did_not_land(self):
        first = self.now()
        self.commit("more", {"src/app.py": "def one():\n    return 3\n"})
        self.check([False], first)
        self.on_target({"other.txt": "o\n"})
        self.git("rebase", "-q", "origin/main")
        self.check([False], first)
        # The target changed the same file, in another way.
        self.on_target({"src/app.py": "def one():\n    return 4\n"})
        self.go_on()
        self.check([False], first)

    def test_a_part_of_it_is_not_all_of_it(self):
        self.commit("two", {"src/b.py": "b\n"})
        both = self.now()
        self.land(("cherry-pick", "feat/x~1"))
        self.go_on()
        self.check([False], both)

    def test_a_state_whose_commits_are_gone(self):
        first = dict(self.now(), head_sha="0" * 39 + "1", merge_base="0" * 39 + "2")
        self.land()
        self.go_on()
        self.check([False], first)


class Clean(RepoCase):
    def dirt(self):
        return gitio.dirt(self.repo)

    def test_untracked_changed_and_hidden_files_are_seen(self):
        self.assertEqual(self.dirt(), "")
        path = self.put(os.path.join(self.repo, "docs/new.txt"), "x")
        self.assertIn("1 paths", self.dirt())
        os.unlink(path)
        for flag in ("--assume-unchanged", "--skip-worktree"):
            self.git("update-index", flag, "src/app.py")
            self.put(os.path.join(self.repo, "src/app.py"), "hidden\n")
            self.assertIn("src/app.py", self.dirt())
            self.git("update-index", flag.replace("--", "--no-"), "src/app.py")
            self.git("checkout", "-q", "--", "src/app.py")
        self.git("config", "status.showUntrackedFiles", "no")
        self.put(os.path.join(self.repo, "new.txt"), "x")
        self.assertNotEqual(self.dirt(), "")

    def test_what_the_user_ignores_everywhere_does_not_count(self):
        self.put(os.path.join(self.repo, "a.swp"), "x")
        self.assertNotEqual(self.dirt(), "")
        config = self.put("gitconfig", "[core]\n\texcludesFile = %s\n" % self.put("ignore", "*.swp\n"))
        with environment(GIT_CONFIG_GLOBAL=config):
            self.assertEqual(self.dirt(), "")

    def test_the_paths_that_are_not_committed(self):
        self.assertEqual(gitio.dirty_paths(self.repo), [])
        self.put(os.path.join(self.repo, "src/app.py"), "changed\n")
        for name in ("new/a b.txt", "new/deeper/\u00fc -> x.txt"):
            self.put(os.path.join(self.repo, name), "x")
        new = ["new/a b.txt", "new/deeper/\u00fc -> x.txt", "src/app.py"]
        self.assertEqual(gitio.dirty_paths(self.repo), new)
        # A rename is of interest to who works on the old name, and to who works on the new one.
        self.git("mv", "docs/a.md", "docs/b.md")
        for renames in ("true", "copies", "false"):
            self.git("config", "status.renames", renames)
            self.assertEqual(gitio.dirty_paths(self.repo), ["docs/a.md", "docs/b.md", *new])
        self.assertEqual(gitio.dirty_paths(os.path.join(self.repo, "docs")), ["docs/a.md", "docs/b.md", *new], "from the root, wherever one stands")


class Objects(RepoCase):
    def test_a_file_of_a_commit(self):
        self.assertEqual(gitio.base_file(self.repo, "main", "README.md")[1], b"# App\n")
        self.assertIsNone(gitio.base_file(self.repo, "main", "nothing"))
        self.assertRaisesCode("repo_config_invalid", gitio.base_file, self.repo, "main", "docs")

    def test_an_object_that_is_not_here(self):
        with gitio.Blobs(self.repo) as blobs:
            self.assertEqual(blobs.read(self.git("rev-parse", "main:README.md")), b"# App\n")
            self.assertRaisesCode("object_missing", blobs.read, "0" * 39 + "1")


if __name__ == "__main__":
    unittest.main()
