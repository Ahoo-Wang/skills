# Antigravity + Claude Code CLI Collaboration Rules

## Scope
- Applies to PR-gated engineering repositories where this collaboration workflow is active.
- Supports both GitHub (`gh`) and Gitea ([`gt`](https://about.gitea.com/products/gitea-cli/)) automatically from `origin` (override via `AHOO_SWARM_FORGE=github|gitea`); pass `--local-only` to `ship-gate.sh` when no remote forge is configured.
- Lightweight docs, scratchpads, or single-commit local utilities follow the target repository's own rules or explicit user instructions without requiring the full PR-gate ceremony.

## Locked 2-Model Stack (Quality-First)
- **Antigravity Host (Coordinator, all `/swarm` workers, heterogeneous critic, security-refusal fallback):** strictly `Gemini Neon (High)` (`gemini-4-neon-high`). Never use Antigravity's built-in Claude models, never switch to Carbon, and do not switch models on low-quota warnings without explicit user approval.
- **Local Claude Code CLI (All Claude Roles — Architecture, Core Implementation, Blind Review, Re-Review, Cross-Repo Audit):** strictly `claude-opus-5-6` locked to `--effort xhigh` by default (use `-e max` only via `--resume` to resolve one narrow unresolved invariant). `claude-sonnet-5-6` is retired by owner decision ([FrontierCode 2.0](https://cognition.com/frontiercode): `Opus 5.6 [low]` 56.2% / `$1.28` and `[xhigh]` 57.6% / `$3.12` vs `Sonnet 5.6 [xhigh]` 52.1% / `$1.61`) and refused by `claude-run.sh`.
- Never burn Claude CLI waiting on local builds, tests, formatters, or Docker containers; Antigravity (`Neon High`) runs all verification gates outside `claude`.

## Language Boundary
- **Main Coordinator ↔ User:** always respond in the user's language (Chinese unless the user writes in another language).
- **All Model-to-Model Collaboration:** strictly **English** — swarm board posts, worker briefs, subagent prompts, cross-coordinator signals, `slice.json`, `receipt.json`, all `claude-run.sh` prompts/outputs, and review reports.

## Skill Routing (Load Only What Your Role Owns)
- **Multi-agent `/swarm` slicing, hotspot-bucket claims, cross-session handoffs, crash/network recovery, or KPIs** → load `swarm-coordination` (Coordinator only).
- **Architectural design, backlog root-cause clustering, `T3`/`T4` core logic implementation, independent blind review, `--resume` delta re-review, or cross-repo audit** → load `claude-collab` automatically (routes to `Opus 5.6 xhigh` via `claude-run.sh` without requiring the user to name a model).
- **Pre-push ship gate, leak scan, single-push ready PR, SHA-pinned auto-merge, safe PR updates, Clear-the-Runway, or CI failure triage** → load `pr-delivery` (Shipper only).

## Delivery & Review Invariants
- Never push unreviewed iterations or open draft PRs to burn CI; complete local independent review and bind it to a machine-readable `receipt.json` before pushing (unless the target repository's own policy explicitly mandates reviewing a specific high-risk class while open). `ship.sh` enforces `ship-gate.sh` internally before `git push`; `ship-gate.sh` also rejects synthetic receipts (`circuit_breaker.synthetic == true`) and holds (`HOLD`, exit `75`) on any OPEN blocking scope or repo-wide (`_repo.json`) circuit breaker, including under `--local-only` or `AHOO_SWARM_ALLOW_MAIN_BROKEN_FIX=1`.
- Single-push ready PR → verify remote SHA via `git ls-remote` → enable squash auto-merge only when required status checks are verified (GitHub: `gh pr merge <pr> --squash --auto --match-head-commit <sha>`; Gitea: verify `gt pr view <pr> --json head_sha` then `gt pr merge <pr> --squash --auto --yes`).
- Never push commits while auto-merge is enabled: disable auto-merge first, update/re-review locally, push once, update the PR review SHA, then re-enable auto-merge.
- Never use `Fixes #N` for a partial fix; use `Addresses #N`.
- `claude-run.sh` denies `claude` reading `$RUNNER_STATE` and the standard user credential stores by default, under `$HOME` or where a variable like `KUBECONFIG` has moved them (plus the colon-separated paths in the optional `AHOO_SWARM_DENY_READ`; full list and limits: section 5 of the `claude-collab` `SKILL.md`), via both the OS sandbox (`sandbox.filesystem.denyRead`, for Bash and child processes) and `permissions.deny` (for `Read`/`Grep`/`Glob`). It writes `settings.json`, `raw.json`, `receipt.json`, `stderr.log`, and `session_id` in `-o OUTDIR` owner-only (`0600`). Never work around a denied read by copying a secret into the worktree or a prompt.

## Self-Correction & Empirical Self-Iteration
- **Automatic machine-enforced circuit breakers (`circuit-breaker.py` + `$COLLAB/breakers/` + Antigravity `hooks.json` `PreToolUse`/`PostToolUse`/`PreInvocation`):**
  - **Review-loop escalation (`implement` first, then `architect`):** Round 2 regression (`round2_no_progress`, `round2_same_file`) or Round 3 non-convergence (`round3_non_convergence`) exits `76`, blocks further edits/reviews/pushes, and requires one Opus 5.6 `xhigh` `implement` run. If the scope trips again after an `implement` fix, `implement` stalls twice (`implement_stall`), or a review returns `escalate_architecture`, it escalates to Opus 5.6 `xhigh` `architect`. `wrong_model` and `tree_modified` open the repo-wide `_repo.json` breaker (`doctor.sh` to clear).
  - **Verified `implement` retries & red-test stall:** after a successful `implement`, record gate verification via `circuit-breaker.py test -- <cmd>` (or run a review) before another `implement` (`implement_unverified` refuses unverified retries). On slice-tracked branches, 2 consecutive failed non-test edit attempts open a `directive` and 4 raise a `block` (`neon_test_stall` → Opus 5.6 `xhigh` `implement`).
  - **Automatic `T3-cross-file` / `T4-high-risk` complexity routing guard (`tier_routing`):** when `$COLLAB/slices/*.json` declares a T3/T4 slice for the branch, production-source edits and reviews containing production changes are blocked until a real Opus 5.6 `xhigh` `implement` succeeds, while preserving Red-Before-Fix test, doc, config, and `test_paths` edits.
  - **Audited escape hatch & `main` regressions:** never edit or delete `$COLLAB/breakers/` files; `circuit-breaker.py override --scope <scope> --reason "<why>"` requires human approval (`force_ask`), waives one item per call, and preserves round/stall counters. On CI non-flake failures, record `gate_escape` and manage `main-broken.json` via `circuit-breaker.py main-broken arm|clear`.
- Tag every slice with a pre-execution difficulty tier (`T1-trivial` / `T2-localized` / `T3-cross-file` / `T4-high-risk`). `claude-run.sh`, `circuit-breaker.py`, and `ship-gate.sh`/`ship.sh` auto-log telemetry to `~/.gemini/config/state/ahoo-claude-swarm/` and repo `$COLLAB/telemetry/`.
- Run `sync-outcomes.sh` + `retro.sh` (or `retro.sh --strict`) every campaign milestone (20 merged PRs / 50 sessions) or immediately on anomaly (`escaped_defect > 0`, recurring `gate_escape >= 2`, last-10 `first_push_green < 90%`, or `rereview_cache_hit < 65%`).
- Validate any proposed prompt/routing iteration via `eval-replay.sh` on golden historical bug trees + `doctor.sh`, apply lexicographic quality-first optimization (zero escaped high defects first, efficiency second), get explicit user approval before mutating the plugin, and evaluate a 10-slice canary via `retro.sh --compare-versions`.
