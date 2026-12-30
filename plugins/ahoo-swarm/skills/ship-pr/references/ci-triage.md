# CI failure triage and safe PR updates

When CI fails on an open PR, inspect the actual failure logs before pushing another commit or re-running jobs.

## 1. Classify the failure

| Class | Signal | Action |
|---|---|---|
| Transient flake | Network timeout, runner crash, or unrelated infra error | Re-run failed jobs on the forge (`gh run rerun <run-id> --failed`); do not push a dummy commit |
| `main` regression | Same test fails on the target branch itself | Stop retrying; mark target broken with `main-broken arm`, land a surgical unblock PR, then `main-broken clear` |
| PR `gate_escape` | Failure is caused by this branch's diff | Reproduce locally, add a regression test, re-run gates and review, then update the PR via `ship --update` |

Cancelled runs (`CANCELLED`, such as superseded workflow runs after a push) are not counted as real CI failures by
`outcome sync`.

## 2. Updating an open PR safely

1. Fetch the target branch and inspect the remote branch head:

```bash
git fetch origin
```

2. Apply the fix (or rebase onto `origin/main`), commit locally, and re-run required review and gates on the new tree.
3. Plan the PR update:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm_ship.py ship --base main --update 42 --force-rewrite --json
```

   Omit `--force-rewrite` when adding a fast-forward commit on top of the existing PR head.
4. Execute the plan using the printed `head_sha` and `plan_digest`:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm_ship.py ship --base main --update 42 --force-rewrite --expect-head <SHA> --expect-plan <DIGEST> --json
```

On GitHub, `ship` disables active auto-merge before pushing so a race cannot merge a superseded commit, pushes with
compare-and-swap `--force-with-lease=refs/heads/<branch>:<old_sha>`, verifies the remote ref matches `HEAD`, posts a
clean update comment without AI attribution, and re-enables auto-merge only if `--auto-merge` was passed and required
status checks are confirmed.

## 3. Recording post-merge defects

If a defect escapes past CI and review and is found after merge, record an enrichment receipt without duplicating PR
metrics:

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm_ship.py outcome record --pr 42 --escaped-defect --root-cause "edge case in timeout handling"
```
