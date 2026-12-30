# Ahoo Swarm

Cross-model blind review, contract-scoped implementation, safe PR delivery, and receipt-backed retro observability for Antigravity. Exports immutable snapshots for fresh Claude Code sessions, Antigravity's blind critic, and an optional review-only Codex app-server backend, enforces target-branch gates and safe plan-and-execute PR shipping, and evaluates delivery quality and safety anomalies via immutable receipts.

## Skills

- [`cross-review`](./skills/cross-review/SKILL.md) — Have a committed change reviewed blind by a fresh Claude Code session and by Antigravity's own critic, and see what still holds it before it is pushed.
- [`ship-pr`](./skills/ship-pr/SKILL.md) — Deliver a reviewed branch cleanly to GitHub or Gitea without mutating git hooks: run a full per-commit leak scan, build a deterministic delivery plan bound to exact commit, remote state and receipts, push once with…

## Suggested Prompts

- Run a blind cross-model review of my current branch
- Show what still holds this change before I push it
- Check whether the review backends are set up correctly

## Source

- Maintained in [Ahoo-Wang/skills](https://github.com/Ahoo-Wang/skills)
- License: Apache-2.0
