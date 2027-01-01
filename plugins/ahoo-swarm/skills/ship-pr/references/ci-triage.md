# CI failure triage and safe PR updates

When CI fails on an open PR, inspect the actual failure logs before pushing another commit or re-running jobs.

## 1. Classify the failure

| Class | Signal | Action |
|---|---|---|
| Transient flake | Network timeout, runner crash, or unrelated infra error | Re-run failed jobs on the forge (`gh run rerun <run-id> --failed`); do not push a dummy commit |
| `main` regression | Same test fails on the target branch itself | Stop retrying; mark target broken with `main-broken arm`, land a surgical repair PR once its `gate --merged` passes, then `main-broken clear` |
| PR `gate_escape` | Failure is caused by this branch's diff | Reproduce locally, add a regression test, re-run gates and review, then update the PR via `ship --update` |

While `main-broken` is armed on a target branch, `verify` and `ship` hold every PR targeting that base with `main_broken`,
but for one that mends it. What shows that are the gates on the merge of both, run after the target was marked:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py gate --merged
```

When every gate that the change needs has passed there, `verify` notes `main_broken_repair`, and the repair PR goes out like any
other, reviews included. Nobody has to waive anything. A gate that passed on `HEAD` alone proves nothing here. Where the
repository has no gate at all, or the broken check is none of the gates, show the fix to the user. For the first case the
tree-scoped waiver is left; Antigravity asks them, and that one answer counts:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py waive --hold main_broken --reason "surgical unblock PR for main"
```

Once the repair PR has merged and target CI is green, clear the hold with `swarm.py main-broken clear --reason "…"`.

Cancelled runs (`CANCELLED`, such as superseded workflow runs after a push) are not counted as real CI failures by
`outcome sync`.

## 2. Updating an open PR safely

1. Fetch the target branch and inspect the remote branch head:

```bash
git fetch origin
```

2. Apply the fix (or rebase onto `origin/main`), commit locally, and re-run required review and gates on the new tree.
3. Push the update with one command:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py ship --base main --update 42 --json
```

   Add `--force-rewrite` only after a rebase or an amend, and never for a commit on top of the existing PR head. `--update`
   takes no title, body or label: these stay as they are in the PR.
4. When a rewrite ends with `non_fast_forward` and lists commits that it would drop, show them to the user. Only when they
   want them gone, make a plan and ship exactly that within 5 minutes:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py ship --plan --base main --update 42 --force-rewrite --json
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py ship --base main --update 42 --force-rewrite --expect-plan <DIGEST> --json
```

On GitHub, `ship` disables active auto-merge before pushing so a race cannot merge a superseded commit, pushes with
compare-and-swap `--force-with-lease=refs/heads/<branch>:<old_sha>`, verifies the remote ref matches `HEAD`, posts a
clean update comment without AI attribution, and re-enables auto-merge only if `--auto-merge` was passed and required
status checks are confirmed.

## 3. Recording post-merge defects

If a defect escapes past CI and review and is found after merge, record an enrichment receipt without duplicating PR
metrics:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm.py outcome record --pr 42 --escaped-defect --root-cause "edge case in timeout handling"
```
