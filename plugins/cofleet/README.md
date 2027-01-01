# CoFleet

Upfront architecture design, contract-scoped implementation, cross-model blind review, multi-lane /swarm coordination, safe PR delivery, and receipt-backed retro observability for Antigravity. Exports immutable snapshots for fresh Claude Code sessions, Antigravity's blind critic, and an optional review-only Codex app-server backend, enforces target-branch gates and safe plan-and-execute PR shipping, and evaluates delivery quality and safety anomalies via immutable receipts.

## Skills

- [`architect-implement`](./skills/architect-implement/SKILL.md) — Design cross-module or high-risk changes read-only before editing, then implement within a verified path contract.
- [`cross-review`](./skills/cross-review/SKILL.md) — Have a committed change reviewed blind according to risk (one non-author vote on routine, two families on high), and see what still holds it before it is pushed.
- [`multi-lane-swarm`](./skills/multi-lane-swarm/SKILL.md) — Coordinate multiple parallel PR lanes in Antigravity /swarm with native cofleet gates, air-gapped blind critics, and ground-truth status recovery.
- [`ship-pr`](./skills/ship-pr/SKILL.md) — Deliver a reviewed branch cleanly to GitHub or Gitea without mutating git hooks: run a full per-commit leak scan, build a deterministic delivery plan bound to exact commit, remote state and receipts, push once with…

## Suggested Prompts

- Run a blind cross-model review of my current branch
- Show what still holds this change before I push it
- Design this change first, then implement it within a contract

## Source

- Maintained in [Ahoo-Wang/skills](https://github.com/Ahoo-Wang/skills)
- License: Apache-2.0
