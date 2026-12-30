---
trigger: model_decision
description: Load before committing, pushing, reviewing code, or writing a pull request, issue or comment.
---
- Never put names, paths, domains, rules or data of a private repository into anything public.
- No AI or tool attribution anywhere: commits, branches, pull requests, issues, comments.
- Never use `git stash` in a shared worktree. Commit on your own branch instead.
- Review through the `cross-review` skill. Before a push, `swarm.py verify` must exit 0.
- `waive` and `consent` are decisions of the user. Never work around their confirmation.
