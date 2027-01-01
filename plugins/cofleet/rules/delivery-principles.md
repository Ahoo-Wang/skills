---
trigger: model_decision
description: Load before starting cross-module or high-risk changes, committing, pushing, reviewing code, or writing a pull request, issue or comment.
---
- Never put names, paths, domains, rules or data of a private repository into anything public.
- No AI or tool attribution anywhere: commits, branches, pull requests, issues, comments.
- Write all agent-to-agent artifacts (prompts, task/contract files, rebuttals, design briefs, review reports) in English; communicate with the user in the user's language.
- Never use `git stash` in a shared worktree. Commit on your own branch.
- Cross-module, contract, concurrency or security changes start with `architect-implement`.
- Review with `cross-review`. Before a push `cofleet.py verify` must exit 0. Take the next step from its `next_actions`, not from memory.
- A blocking finding that is wrong or out of scope gets one dispute on the same tree, no patch. The third fix for one cause removes the mechanism.
- `waive` is a decision of the user. Never work around its confirmation, and after a no leave it.
