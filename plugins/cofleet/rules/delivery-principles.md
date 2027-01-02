---
trigger: model_decision
description: Load before starting cross-module or high-risk changes, committing, pushing, reviewing code, or writing a pull request, issue or comment.
---
- Never put private repository names, paths, domains, rules or data into anything public.
- No AI or tool attribution anywhere: commits, branches, PRs, issues, comments.
- Use English for agent-to-agent artifacts; use the user's language in chat.
- Never use `git stash` in a shared worktree. Commit on your own branch.
- Repair the broken invariant in the module that owns it, never just the reported case.
- Cross-module, contract, concurrency or security changes start with `architect-implement`.
- Review with `cross-review`; `cofleet.py verify` must exit 0 before push. Follow `next_actions`, not memory.
- Wrong or out-of-scope blocker: one same-tree dispute, no patch. Third fix for one cause removes the mechanism.
- `waive` is the user's decision; never bypass its confirmation, and stop after a no.
