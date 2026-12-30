import sys; sys.dont_write_bytecode = True
import io
import os
import subprocess
import types
import unittest
from unittest import mock

import _support as sup
from ahoo_swarm import gitio, leak, ship_scan

SHIP_CLI = sup.CLI
FAKE_GH_TOKEN = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
FAKE_ATTRIB = "Co-Authored-" + "By: Clau" + "de <noreply@anthro" + "pic.com>"


class ShipScanTests(sup.RepoCase):
    def _run_ship_cli(self, *args, data=None):
        given = {"stdin": subprocess.DEVNULL} if data is None else {"input": data}
        env = sup.clean_env(
            AHOO_SWARM_STATE_DIR=self.state, AHOO_SWARM_CONFIG_DIR=self.config,
            HOME=self.home, TMPDIR=os.path.join(self.tmp, "tmp"), PATH=os.environ["PATH"],
        )
        done = subprocess.run(
            ["python3", "-B", "-I", SHIP_CLI, *args], cwd=self.repo, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True, **given,
        )
        return sup.Ran(done)

    def test_clean_range_passes_and_cli_done_contract(self):
        ran = self._run_ship_cli("scan", "--base", "main", "--title", "Add feature", "--json")
        self.assertEqual(ran.code, 0, str(ran))
        self.assertDone(ran)
        self.assertTrue(ran.result()["ok"])

    def test_detects_secret_in_earlier_commit_even_after_removal_and_redacts_value(self):
        self.commit("add secret", {"src/app.py": "TOKEN = '%s'\n" % FAKE_GH_TOKEN})
        self.commit("remove secret", {"src/app.py": "TOKEN = 'clean'\n"})
        repo = gitio.open_repo(self.repo)
        subject = gitio.load_subject(repo, "main")
        report = ship_scan.scan_range(repo, subject.base, subject.head, branch="feat/x")
        self.assertFalse(report.ok)
        joined = "\n".join(report.findings)
        self.assertIn("github_token", joined)
        self.assertNotIn(FAKE_GH_TOKEN, joined)

    def test_allowlist_fingerprint_compatibility(self):
        self.commit("add secret", {"src/app.py": "TOKEN = '%s'\n" % FAKE_GH_TOKEN})
        fp = leak.Hit("github_token", "src/app.py", 1, FAKE_GH_TOKEN).fingerprint
        self.put(os.path.join(self.config, "leak-allowlist.txt"), "# reviewed\n%s\n" % fp)
        repo = gitio.open_repo(self.repo)
        subject = gitio.load_subject(repo, "main")
        report = ship_scan.scan_range(repo, subject.base, subject.head, branch="feat/x")
        self.assertTrue(report.ok, str(report.findings))
        self.assertTrue(any(fp in note for note in report.notes))

    def test_private_denylist_posix_ere_and_invalid_regex_fail_closed(self):
        self.put(os.path.join(self.config, "private-denylist.txt"), "corp-secret-[[:digit:]]+\n")
        self.commit("leak private", {"src/secret_corp-secret-42.txt": "corp-secret-42\n"})
        repo = gitio.open_repo(self.repo)
        subject = gitio.load_subject(repo, "main")
        report = ship_scan.scan_range(repo, subject.base, subject.head, branch="feat/x")
        self.assertFalse(report.ok)
        self.assertTrue(report.denylist_matched)
        joined = "\n".join(report.findings)
        self.assertIn("entry #1", joined)
        self.assertNotIn("corp-secret", joined)

        self.put(os.path.join(self.config, "private-denylist.txt"), "([unclosed\n")
        bad = ship_scan.scan_range(repo, subject.base, subject.head, branch="feat/x")
        self.assertFalse(bad.ok)
        self.assertIn("invalid regex in private-denylist entry #1", "\n".join(bad.findings))
        self.assertNotIn("([unclosed", "\n".join(bad.findings))

    def test_attribution_in_commit_message_title_and_body(self):
        repo = gitio.open_repo(self.repo)
        subject = gitio.load_subject(repo, "main")
        body_path = self.put("pr.md", "Summary\n\n%s\n" % FAKE_ATTRIB)
        report = ship_scan.scan_range(repo, subject.base, subject.head, branch="feat/x", body_file=body_path)
        self.assertFalse(report.ok)
        self.assertTrue(any("attribution" in f.lower() for f in report.findings))

        self.commit("fix bug\n\n" + FAKE_ATTRIB, {"src/app.py": "def one():\n    return 3\n"})
        subject2 = gitio.load_subject(repo, "main")
        report2 = ship_scan.scan_range(repo, subject2.base, subject2.head, branch="feat/x")
        self.assertFalse(report2.ok)

    def test_merge_commit_cc_scanning_and_sensitive_filenames(self):
        base_sha = self.git("rev-parse", "refs/remotes/origin/main")
        self.git("checkout", "-q", "-b", "side", base_sha)
        self.commit("side edit", {"src/app.py": "def one():\n    return 9\n"})
        self.git("checkout", "-q", "feat/x")
        self.git("merge", "--no-commit", "--no-ff", "side", check=False)
        self.put(os.path.join(self.repo, "src/app.py"), "def one():\n    return '%s'\n" % FAKE_GH_TOKEN)
        self.put(os.path.join(self.repo, ".env.prod"), "DEBUG=1\n")
        self.put(os.path.join(self.repo, "tests/id_rsa"), "dummy\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "merge side")
        repo = gitio.open_repo(self.repo)
        subject = gitio.load_subject(repo, "main")
        report = ship_scan.scan_range(repo, subject.base, subject.head, branch="feat/x")
        self.assertFalse(report.ok)
        joined = "\n".join(report.findings)
        self.assertIn("github_token", joined)
        self.assertIn("sensitive_filename", joined)
        self.assertTrue(any("tests/id_rsa" in w for w in report.warnings))

    def test_rejects_shallow_boundary_in_scanned_range(self):
        repo = gitio.open_repo(self.repo)
        subject = gitio.load_subject(repo, "main")
        self.put(os.path.join(repo.common_dir, "shallow"), subject.head + "\n")
        self.assertRaisesCode("repo_shallow", ship_scan.scan_range, repo, subject.base, subject.head, branch="feat/x")

    def test_bare_cr_does_not_bypass_scan_and_binary_with_cr_does_not_crash(self):
        # F2: bare CR followed by space must not corrupt hunk counting or hide the next line's secret.
        self.commit("cr payload", {
            "src/cr.txt": b"progress\r next\nTOKEN = '" + FAKE_GH_TOKEN.encode("ascii") + b"'\n",
            "assets/img.bin": b"\x89PNG\r\n\x1a\n\x00\x0dXYZ\x0dABC\n",
        })
        repo = gitio.open_repo(self.repo)
        subject = gitio.load_subject(repo, "main")
        report = ship_scan.scan_range(repo, subject.base, subject.head, branch="feat/x")
        self.assertFalse(report.ok)
        self.assertIn("github_token", "\n".join(report.findings))

        # Clean binary file with bare CR bytes scans cleanly without crashing.
        self.commit("clean binary", {
            "src/cr.txt": b"clean\n",
            "assets/img.bin": b"\x89PNG\r\n\x1a\n\x00\x0dXYZ\x0dABC\n",
        })
        subject2 = gitio.load_subject(repo, "main")
        # Scan only the last commit (clean binary only).
        clean = ship_scan.scan_range(repo, subject.head, subject2.head, branch="feat/x")
        self.assertTrue(clean.ok, str(clean.findings))

    def test_the_body_is_scanned_wherever_it_comes_from(self):
        text = "it is " + FAKE_GH_TOKEN
        for given, data in ((("--body", text), None), (("--body-file", "-"), text), (("--body-file", self.put("pr.md", text)), None)):
            with self.subTest(given[0], data=data is not None):
                ran = self._run_ship_cli("scan", "--base", "main", *given, data=data)
                self.assertEqual(ran.error, "pre_disclosure_secret", str(ran))
                self.assertIn("<pr-body>", ran.out)
                self.assertNotIn(FAKE_GH_TOKEN, ran.out + ran.err)
        self.assertEqual(self._run_ship_cli("scan", "--base", "main", "--body", "All is well").code, 0)
        for given in (("--body-file", "-"), ("--body", "a", "--body-file", "b"), ("--body-file", "")):
            with self.subTest(given):
                ran = self._run_ship_cli("scan", "--base", "main", *given)
                self.assertEqual((ran.error, ran.code), ("usage", 64), str(ran))


class ReadBodyTests(sup.TempCase):
    def stdin(self, data, terminal=False):
        return mock.patch("sys.stdin", types.SimpleNamespace(isatty=lambda: terminal, buffer=io.BytesIO(data)))

    def test_it_takes_text_a_file_or_stdin_as_they_are(self):
        raw = "Caf\u00e9\r\n\n    x\n".encode("utf-8")
        self.assertIsNone(ship_scan.read_body(None, None))
        self.assertEqual(ship_scan.read_body("", None), b"", "that is a body, and an empty one")
        self.assertEqual(ship_scan.read_body(raw.decode("utf-8"), None), raw)
        self.assertEqual(ship_scan.read_body(None, self.put("body.md", raw)), raw)
        with self.stdin(raw):
            self.assertEqual(ship_scan.read_body(None, "-"), raw)

    def test_it_refuses_what_is_no_body(self):
        for body, name in (("a", "b"), (None, os.path.join(self.tmp, "missing.md")), (None, self.tmp), (None, "")):
            with self.subTest(body=body, name=name):
                self.assertRaisesCode("usage", ship_scan.read_body, body, name)
        for stdin in (self.stdin(b""), self.stdin(b" \n"), self.stdin(b"typed", terminal=True), mock.patch("sys.stdin", None)):
            with stdin:
                self.assertRaisesCode("usage", ship_scan.read_body, None, "-")

    def test_a_body_has_at_most_one_megabyte(self):
        most = b"x" * ship_scan.MAX_BODY
        for data, fits in ((most, True), (most + b"x", False)):
            for source, given in (("text", (data.decode("ascii"), None)), ("file", (None, self.put("body.md", data))), ("stdin", (None, "-"))):
                with self.subTest(source, fits=fits), self.stdin(data):
                    if fits:
                        self.assertEqual(ship_scan.read_body(*given), data)
                    else:
                        self.assertRaisesCode("usage", ship_scan.read_body, *given)


if __name__ == "__main__":
    unittest.main()
