import sys; sys.dont_write_bytecode = True
import json
import os
import shutil
import unittest

import _support as sup
from ahoo_swarm import forge, outcome


def install_fake_forge(case, rules, tools=("gh", "gt")):
    folder = os.path.join(case.tmp, "forge-bin")
    os.makedirs(folder, exist_ok=True)
    src = os.path.join(sup.HERE, "fake_forge.py")
    for tool in tools:
        dst = os.path.join(folder, tool)
        shutil.copy(src, dst)
        os.chmod(dst, 0o755)
    case.put(os.path.join(folder, "scenario.json"), json.dumps({"rules": rules}))
    state = os.path.join(folder, "state.json")
    if os.path.exists(state):
        os.unlink(state)
    calls = os.path.join(folder, "calls.jsonl")
    if os.path.exists(calls):
        os.unlink(calls)
    return folder


def read_calls(folder):
    path = os.path.join(folder, "calls.jsonl")
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle]


class ForgeDetectTests(sup.RepoCase):
    def test_detect_known_hosts_and_override(self):
        self.assertEqual(forge.detect_forge_name(self.repo, "https://github.com/org/repo.git"), "github")
        self.assertEqual(forge.detect_forge_name(self.repo, "git@ssh.github.com:org/repo.git"), "github")
        self.assertEqual(forge.detect_forge_name(self.repo, "https://gitea.com/org/repo.git"), "gitea")
        with sup.environment(AHOO_SWARM_FORGE="gitea"):
            self.assertEqual(forge.detect_forge_name(self.repo, "https://github.com/org/repo.git"), "gitea")
        with sup.environment(AHOO_SWARM_FORGE="gitlab"):
            self.assertRaisesCode("usage", forge.detect_forge_name, self.repo, "https://github.com/org/repo.git")
        # Host alias mapping (F15).
        self.assertEqual(
            forge.detect_forge_name(self.repo, "git@gh-work:org/repo.git", host_aliases={"gh-work": "github.com"}),
            "github",
        )

    def test_detect_custom_host_via_cli_auth_and_ambiguous(self):
        folder = install_fake_forge(self, [
            {"tool": "gh", "prefix": ["auth", "status"], "exit": 1},
            {"tool": "gt", "prefix": ["--no-input", "auth", "status"], "stdout": [{"host": "https://git.internal.corp"}]},
        ])
        with sup.environment(PATH=folder + os.pathsep + os.environ["PATH"]):
            self.assertEqual(forge.detect_forge_name(self.repo, "https://git.internal.corp/team/app.git"), "gitea")
            self.assertRaisesCode("forge_ambiguous", forge.detect_forge_name, self.repo, "https://unknown.corp/team/app.git")


class GitHubForgeTests(sup.RepoCase):
    def test_github_pr_overlap_pagination_auto_merge_and_outcomes(self):
        sha = "a" * 40
        folder = install_fake_forge(self, [
            {"tool": "gh", "prefix": ["repo", "view"], "stdout": {"nameWithOwner": "org/app"}},
            {"tool": "gh", "prefix": ["pr", "list", "--state", "open", "--base", "main", "--limit", "500"], "stdout": [
                {"number": 10, "headRefName": "feat/other", "headRefOid": "b" * 40, "changedFiles": 3, "files": [{"path": "a.py"}]},
                {"number": 11, "headRefName": "feat/x", "headRefOid": sha, "changedFiles": 1, "files": [{"path": "src/app.py"}]},
            ]},
            {"tool": "gh", "prefix": ["api", "--paginate", "repos/org/app/pulls/10/files"],
             "stdout": '[{"filename":"a.py"},{"filename":"b.py"}]\n[{"filename":"c.py","previous_filename":"src/app.py"}]'},
            {"tool": "gh", "prefix": ["api", "repos/org/app/branches/main/protection/required_status_checks"],
             "stdout": {"checks": [{"context": "ci/test"}]}},
            {"tool": "gh", "prefix": ["api", "--paginate", "repos/org/app/rules/branches/main"],
             "stdout": '[{"type":"required_status_checks","parameters":{"required_status_checks":[{"context":"ci/lint"}]}}]'},
            {"tool": "gh", "prefix": ["pr", "merge", "12", "--auto", "--squash", "--match-head-commit", sha], "stdout": ""},
            {"tool": "gh", "prefix": ["pr", "merge", "12", "--disable-auto"], "stdout": ""},
            {"tool": "gh", "prefix": ["pr", "view", "12"], "contains": ["number,state,headRefOid,mergedAt,commits,statusCheckRollup"], "stdout": {
                "number": 12, "state": "MERGED", "headRefOid": sha, "mergedAt": "2026-12-30T01:00:00Z",
                "commits": [{"oid": sha}],
                "statusCheckRollup": [
                    {"conclusion": "SUCCESS", "status": "COMPLETED"},
                    {"conclusion": "CANCELLED", "status": "COMPLETED"},
                    {"conclusion": "TIMED_OUT", "status": "COMPLETED"},
                ],
            }},
        ], tools=("gh",))
        client = forge.GitHubForge(self.repo, binary=os.path.join(folder, "gh"))
        self.assertTrue(client.capabilities.supports_sha_pinned_auto_merge)
        self.assertEqual(client.repo_slug(), "org/app")
        prs = client.list_open_prs_with_files("main", exclude_branch="feat/x")
        self.assertEqual(len(prs), 1)
        self.assertEqual(prs[0].number, 10)
        self.assertFalse(prs[0].truncated)
        self.assertIn("src/app.py", prs[0].files)
        checks = client.required_status_checks("main", "org/app")
        self.assertTrue(checks.determined)
        self.assertEqual(checks.names, ("ci/lint", "ci/test"))
        self.assertEqual(client.enable_auto_merge(12, sha), "auto_merge_pinned")
        client.disable_auto_merge(12)
        info = client.query_pr_outcome(12, "org/app")
        self.assertEqual(info.state, "MERGED")
        self.assertEqual(info.ci_real_failures, 1)
        self.assertEqual(info.ci_cancelled, 1)
        self.assertEqual(info.ci_pending, 0)
        self.assertEqual(info.ci_passed, 1)
        self.assertTrue(info.checks_known)

    def test_github_query_pr_outcome_tracks_ci_passed_for_cancelled_status_context_and_empty(self):
        sha = "b" * 40
        folder = install_fake_forge(self, [
            {"tool": "gh", "prefix": ["pr", "view", "20"], "stdout": {
                "number": 20, "state": "MERGED", "headRefOid": sha, "mergedAt": "2026-12-30T01:00:00Z",
                "commits": [{"oid": sha}],
                "statusCheckRollup": [
                    {"conclusion": "CANCELLED", "status": "COMPLETED"},
                    {"conclusion": "SKIPPED", "status": "COMPLETED"},
                ],
            }},
            {"tool": "gh", "prefix": ["pr", "view", "21"], "stdout": {
                "number": 21, "state": "MERGED", "headRefOid": sha, "mergedAt": "2026-12-30T01:00:00Z",
                "commits": [{"oid": sha}],
                "statusCheckRollup": [
                    {"state": "SUCCESS"},
                    {"conclusion": "CANCELLED", "status": "COMPLETED"},
                ],
            }},
            {"tool": "gh", "prefix": ["pr", "view", "22"], "stdout": {
                "number": 22, "state": "MERGED", "headRefOid": sha, "mergedAt": "2026-12-30T01:00:00Z",
                "commits": [{"oid": sha}], "statusCheckRollup": [],
            }},
        ], tools=("gh",))
        client = forge.GitHubForge(self.repo, binary=os.path.join(folder, "gh"))
        cancelled_only = client.query_pr_outcome(20, "org/app")
        self.assertEqual((cancelled_only.ci_real_failures, cancelled_only.ci_cancelled, cancelled_only.ci_pending, cancelled_only.ci_passed, cancelled_only.checks_known),
                         (0, 1, 0, 0, True))
        status_ctx = client.query_pr_outcome(21, "org/app")
        self.assertEqual((status_ctx.ci_real_failures, status_ctx.ci_cancelled, status_ctx.ci_pending, status_ctx.ci_passed, status_ctx.checks_known),
                         (0, 1, 0, 1, True))
        empty = client.query_pr_outcome(22, "org/app")
        self.assertEqual((empty.ci_passed, empty.checks_known), (None, False))
        self.assertEqual([info.failed_checks for info in (cancelled_only, status_ctx, empty)], [(), (), ()])

    def test_which_checks_failed(self):
        """By the name that the forge has for each, a run of GitHub Actions or a status by somebody else. Whoever writes a workflow chooses it."""
        sha = "c" * 40
        folder = install_fake_forge(self, [{"tool": "gh", "prefix": ["pr", "view", "30"], "stdout": {
            "number": 30, "state": "MERGED", "headRefOid": sha, "mergedAt": "2026-12-30T01:00:00Z", "commits": [{"oid": sha}],
            "statusCheckRollup": [
                {"name": "unit", "conclusion": "SUCCESS", "status": "COMPLETED"}, {"name": "lint", "conclusion": "CANCELLED", "status": "COMPLETED"},
                {"name": "browsers\n  (all)", "conclusion": "FAILURE", "status": "COMPLETED"}, {"context": "ci/other", "state": "ERROR"},
                {"name": "n" * 300, "conclusion": "TIMED_OUT", "status": "COMPLETED"}, {"conclusion": "FAILURE", "status": "COMPLETED"},
            ],
        }}], tools=("gh",))
        info = forge.GitHubForge(self.repo, binary=os.path.join(folder, "gh")).query_pr_outcome(30, "org/app")
        self.assertEqual(info.failed_checks, ("browsers (all)", "ci/other", "n" * 100, "unnamed"))
        self.assertEqual((info.ci_real_failures, info.ci_cancelled, info.ci_passed), (4, 1, 1))

    def test_a_required_status_that_nobody_has_reported_yet_is_pending(self):
        """GitHub calls it EXPECTED. As long as it is so, that the others have passed does not make a first push green."""
        sha = "d" * 40
        for number, item in ((40, {"context": "ci/deploy", "state": "EXPECTED"}), (41, {"context": "ci/deploy", "state": "PENDING"}),
                             (42, {"name": "ci/build", "conclusion": ""}), (43, {"name": "ci/build", "conclusion": None})):
            folder = install_fake_forge(self, [{"tool": "gh", "prefix": ["pr", "view", str(number)], "stdout": {
                "number": number, "state": "MERGED", "headRefOid": sha, "mergedAt": "2026-12-30T01:00:00Z", "commits": [{"oid": sha}],
                "statusCheckRollup": [{"context": "ci/unit", "state": "SUCCESS"}, item],
            }}], tools=("gh",))
            info = forge.GitHubForge(self.repo, binary=os.path.join(folder, "gh")).query_pr_outcome(number, "org/app")
            self.assertEqual((info.ci_real_failures, info.ci_cancelled, info.ci_pending, info.ci_passed), (0, 0, 1, 1), item)
            self.assertIsNone(outcome._first_push_green("merged", True, 0, 0, info), item)


class GiteaForgeTests(sup.RepoCase):
    def test_gitea_minimal_no_auto_no_timeline_and_immediate_merge(self):
        sha = "c" * 40
        folder = install_fake_forge(self, [
            {"tool": "gt", "prefix": ["--no-input", "repo", "view"], "stdout": {"full_name": "org/app"}},
            {"tool": "gt", "prefix": ["--no-input", "pr", "view", "7"], "stdout": {
                "number": 7, "state": "open", "merged": False, "head": "feat/x", "base": "main",
                "head_sha": sha, "head_repo": "org/app", "url": "https://gitea.example/org/app/pulls/7", "merged_at": None,
            }},
            {"tool": "gt", "prefix": ["--no-input", "pr", "list", "--state", "open"], "stdout": "null"},
            {"tool": "gt", "prefix": ["--no-input", "pr", "merge", "7", "--squash", "--match-head-commit", sha, "--yes"], "stdout": ""},
            {"tool": "gt", "prefix": ["--no-input", "api", "--paginate", "repos/org/app/pulls/7/commits"], "stdout": [{"sha": sha}]},
            {"tool": "gt", "prefix": ["--no-input", "api", "repos/org/app/commits/%s/status" % sha],
             "stdout": {"statuses": [{"context": "ci/unit", "status": "success"}, {"context": "ci/browsers", "status": "failure"}]}},
        ], tools=("gt",))
        client = forge.GiteaForge(self.repo, binary=os.path.join(folder, "gt"))
        self.assertFalse(client.capabilities.supports_sha_pinned_auto_merge)
        pr = client.view_pr(7)
        self.assertEqual(pr.state, "OPEN")
        self.assertFalse(pr.auto_merge)
        self.assertEqual(client.list_open_prs_with_files("main"), [])
        self.assertRaisesCode("usage", client.enable_auto_merge, 7, sha)
        self.assertEqual(client.merge_pr_now(7, sha), "merged_immediate")
        info = client.query_pr_outcome(7, "org/app")
        self.assertEqual(info.commit_count, 1)
        self.assertEqual(info.ci_real_failures, 1)
        self.assertEqual(info.ci_passed, 1)
        self.assertEqual(info.failed_checks, ("ci/browsers",))
        calls = read_calls(folder)
        self.assertTrue(all(call["argv"][0] == "--no-input" for call in calls))
        self.assertFalse(any("--auto" in call["argv"] for call in calls))
        self.assertFalse(any("timeline" in call["argv"] for call in calls))

    def test_gitea_overlap_does_not_skip_cross_repo_pr_with_same_branch(self):
        # F5: a fork PR with head == exclude_branch must NOT be excluded from open PR file overlap checks.
        sha = "d" * 40
        folder = install_fake_forge(self, [
            {"tool": "gt", "prefix": ["--no-input", "repo", "view"], "stdout": {"full_name": "org/app"}},
            {"tool": "gt", "prefix": ["--no-input", "pr", "list", "--state", "open"], "stdout": [
                {"number": 20, "head": "feat/x", "head_sha": sha, "head_repo": "org/app"},
                {"number": 21, "head": "feat/x", "head_sha": "e" * 40, "head_repo": "fork/app"},
            ]},
            {"tool": "gt", "prefix": ["--no-input", "api", "--paginate", "repos/org/app/pulls/21/files"],
             "stdout": [{"filename": "src/app.py"}]},
        ], tools=("gt",))
        client = forge.GiteaForge(self.repo, binary=os.path.join(folder, "gt"))
        prs = client.list_open_prs_with_files("main", exclude_branch="feat/x")
        self.assertEqual([pr.number for pr in prs], [21])
        self.assertEqual(prs[0].files, ("src/app.py",))


if __name__ == "__main__":
    unittest.main()
