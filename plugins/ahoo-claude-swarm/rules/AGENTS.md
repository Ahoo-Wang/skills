# Antigravity + Claude Code CLI Collaboration Rules

## Locked 3-Model Stack (Quality-First)
- **Antigravity Host (Coordinator, all `/swarm` workers, heterogeneous critic, security-refusal fallback):** strictly `Gemini Neon (High)` (`gemini-4-neon-high`). Never use Antigravity's built-in Claude models, and never switch to Carbon.
- **Local Claude Code CLI — Deep Architecture & Review:** `claude-opus-5-6` locked to `--effort xhigh` by default (use `-e max` only via `--resume` to resolve one narrow unresolved invariant).
- **Local Claude Code CLI — Quality-First Core Implementation & Lightweight Review:** `claude-sonnet-5-6` strictly locked to `--effort xhigh` (never drop to `high`, never raise to `max`).
- Never burn Claude CLI waiting on local builds, tests, formatters, or Docker containers; Antigravity (`Neon High`) runs all verification gates outside `claude`.

## Language Boundary
- **Main Coordinator ↔ User:** always respond in the user's language (Chinese unless the user writes in another language).
- **All Model-to-Model Collaboration:** strictly **English** — swarm board posts, worker briefs, subagent prompts, cross-coordinator signals, `slice.json`, `receipt.json`, all `claude-run.sh` prompts/outputs, and review reports.

## Skill Routing (Load Only What Your Role Owns)
- **Multi-agent `/swarm` slicing, hotspot-bucket claims, cross-session handoffs, crash/network recovery, or KPIs** → load `swarm-coordination` (Coordinator only).
- **Architectural design, backlog root-cause clustering, `T3`/`T4` core logic implementation, independent blind review, `--resume` delta re-review, or cross-repo audit** → load `claude-collab` automatically (routes to `Opus 5.6 xhigh` / `Sonnet 5.6 xhigh` via `claude-run.sh` without requiring the user to name a model).
- **Pre-push ship gate, leak scan, single-push ready PR, SHA-pinned auto-merge, safe PR updates, Clear-the-Runway, or CI failure triage** → load `pr-delivery` (Shipper only).

## Delivery & Review Invariants
- Never push unreviewed iterations or open draft PRs to burn CI; complete local independent review and bind it to a machine-readable `receipt.json` before pushing (unless the target repository's own policy explicitly mandates reviewing a specific high-risk class while open).
- Single-push ready PR → verify remote SHA via `git ls-remote` → `gh pr merge <pr> --squash --auto --match-head-commit <sha>`.
- Never push commits while auto-merge is enabled: disable auto-merge first, update/re-review locally, push once, update the PR review SHA, then re-enable auto-merge.
- Never use `Fixes #N` for a partial fix; use `Addresses #N`.

## Self-Correction & Empirical Self-Iteration
- Enforce in-flight escalation & circuit breakers (Neon 2× red-test stall → Sonnet 5.6 `xhigh`; Sonnet 2× stall or Round 3 non-convergence → Opus 5.6 `xhigh` architect; CI non-flake failure → record `gate_escape`).
- Tag every slice with a pre-execution difficulty tier (`T1-trivial` / `T2-localized` / `T3-cross-file` / `T4-high-risk`). `claude-run.sh` and `ship-gate.sh`/`ship.sh` auto-log telemetry to `~/.gemini/config/state/ahoo-claude-swarm/` and repo `$COLLAB/telemetry/`.
- Run `sync-outcomes.sh` + `retro.sh` every campaign milestone (20 merged PRs / 50 runs) or immediately on anomaly (`escaped_defect > 0`, recurring `gate_escape >= 2`, last-10 `first_push_green < 90%`, or `rereview_cache_hit < 65%`).
- Validate any proposed prompt/routing iteration via `eval-replay.sh` on golden historical bug trees + `doctor.sh`, apply lexicographic quality-first optimization (zero escaped high defects first, efficiency second), get explicit user approval before mutating the plugin, and evaluate a 10-slice canary via `retro.sh --compare-versions`.
