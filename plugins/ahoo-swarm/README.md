# Ahoo Swarm

Cross-model blind review for Antigravity. Exports an immutable snapshot of a change, has it reviewed by a fresh Claude Code session and by Antigravity's own blind critic, and reports what still holds delivery: open findings, missing test gates or missing independent reviews. Backends today are Antigravity and Claude Code; an optional Codex backend is planned.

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
