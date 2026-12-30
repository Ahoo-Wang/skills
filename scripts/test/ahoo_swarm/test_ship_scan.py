import sys; sys.dont_write_bytecode = True
import os
import subprocess
import unittest

import _support as sup
from ahoo_swarm import gitio, leak, ship_scan

SHIP_CLI = os.path.join(sup.PLUGIN, "cli", "swarm_ship.py")
FAKE_GH_TOKEN = "gh" + "p_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
FAKE_ATTRIB = "Co-Authored-" + "By: Clau" + "de <noreply@anthro" + "pic.com>"


class ShipScanTests(sup.RepoCase):
    def _run_ship_cli(self, *args):
        env = sup.clean_env(
            AHOO_SWARM_STATE_DIR=self.state, AHOO_SWARM_CONFIG_DIR=self.config,
            HOME=self.home, TMPDIR=os.path.join(self.tmp, "tmp"), PATH=os.environ["PATH"],
        )
        done = subprocess.run(
            ["python3", "-B", "-I", SHIP_CLI, *args], cwd=self.repo, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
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


if __name__ == "__main__":
    unittest.main()
