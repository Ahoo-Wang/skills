---
trigger: model_decision
description: Load before starting cross-module or high-risk changes, committing, pushing, reviewing code, or writing a pull request, issue or comment.
---
- Never put names, paths, domains, rules or data of a private repository into anything public.
- No AI or tool attribution anywhere: commits, branches, pull requests, issues, comments.
- Never use `git stash` in a shared worktree. Commit on your own branch instead.
- For cross-module, contract, concurrency, security, or multi-option changes, start with `architect-implement`.
- Review through the `cross-review` skill. Before a push, `swarm.py verify` must exit 0.
- `waive` is a decision of the user. Never work around its confirmation, and after a no leave it.
