# Antigravity + Claude Code CLI Collaboration Rules

What no script enforces stands here. How tiers, breakers, receipts, and gates work is written once, in the skills linked below.

## Scope

- Applies to PR-gated engineering repositories where this workflow is active, on GitHub or Gitea. Without a forge, run `ship-gate.sh --local-only`.
- Lightweight docs, scratchpads, and single-commit local utilities follow the target repository's own rules or the user's word, without the PR-gate ceremony.

## Locked 2-Model Stack

- **Host (coordinator, every `/swarm` worker, critic):** strictly `Gemini Neon (High)` (`gemini-4-neon-high`). Never Antigravity's built-in Claude models, never Carbon.
- **Claude CLI (`architect`, `implement`, `review`, `rereview`):** strictly `claude-opus-5-6` at `--effort xhigh`, only through `claude-run.sh`.
- **Zero model fallback:** no quota warning, error, or timeout changes a model without the user's explicit approval. One hand-over is defined: when Opus answers `status=refused` on a security review, Neon (High) does that review. Never reword a prompt to get past a classifier.
- Never spend Claude on builds, tests, formatters, or containers: Neon runs every gate outside `claude`.

## Language

- **With the user:** their language (Chinese unless they write in another one).
- **Between models:** strictly English: board posts, briefs, prompts, signals, `slice.json`, receipts, reports.

## Skill Routing (Load Only What Your Role Owns)

| Work | Skill |
| :--- | :--- |
| `/swarm` slicing, topology, critic dispatch, handoffs, recovery, KPIs (coordinator only) | [swarm-coordination](../skills/swarm-coordination/SKILL.md) |
| Design, backlog root-cause clustering, `T2`–`T4` implementation, blind review, delta re-review; the user need not name a model | [claude-collab](../skills/claude-collab/SKILL.md) |
| Ship gate, leak scan, push, auto-merge, PR updates, Clear-the-Runway, CI triage (shipper only) | [pr-delivery](../skills/pr-delivery/SKILL.md) |

## Topology

- **One lane per PR, from its first commit to `merged`.** A lane owns its branch, worktree, slices, and PR, and hands none of them to a "test", "review", or "fix" lane.
- Lanes run in `workspace: "share"`. Never deliver from `workspace: "branch"`: its separate `$GITDIR` has neither the slices nor the `pre-push` gate.
- Never `git stash`: all linked worktrees share one stash. Commit on your own branch instead.
- Nobody touches a worktree while `implement` or a verification runs in it.
- Assign every slice its tier **before** work starts, with `circuit-breaker.py slice-init`.

## Blind Review

- Review locally before anything is pushed, in a tree of `review-tree.sh`, and never in a session that designed or wrote the change. No draft PR and no unreviewed push to burn CI, unless the target repository itself demands review while open.
- **The Neon critic is air-gapped.** Never spawn it on the public `/swarm` board and never tell it who wrote what, what Opus found, or what was fixed: [protocol](../skills/claude-collab/references/review.md#air-gapped-blind-neon-critic-protocol).
- Merge findings by union, never by vote: one "sound" cancels nobody's counterexample.
- Gates before speed: never defer a full, Docker, or cross-module gate to save time or a warm prompt cache.

## Delivery

- Push only with `ship.sh`, and update an open PR only with `ship.sh --update <pr>`. No raw push, no `--no-verify`, no commit pushed while auto-merge is on.
- `Addresses #N` for a partial fix, never `Fixes #N`.
- **Confidentiality:** no commit, branch name, PR, issue, or comment names a private repository, a customer, an internal path, or a secret. A denied read stays denied: never copy a secret into a worktree or a prompt.
- **Zero AI attribution** in commits, PRs, issues, and comments: no trailers, no model or tool credits.
- Read the log of a red CI run before you rerun it. Record a failure that is no flake as `gate_escape`; a regression on `main` is announced (`MAIN-BROKEN`) and unblocked first.

## Stops & Escape Hatch

- Exit `76` and `HOLD` (`75`) are answers: do the printed `required_action`. Never retry, reword, or rename a branch to get past one.
- Only the plugin's scripts change protected state in `$GITDIR/collab/`. The hook is a guard against mistakes and no fence, so getting around it by a shell command or a script is a violation even where it works.
- **Audited escape hatch:** `circuit-breaker.py override --scope <scope> --reason "<why>"` is the user's decision, one item per call. So are `install-hooks --force`, `AHOO_SWARM_SKIP_PUSH_GATE`, and the leak allowlist.
- **Stop the Line:** after 4 reviewed rounds on one change without an approval, or when fixes after the first review let a refactored file grow by more than 15% again, stop patching. The next run is an `architect` run that first evaluates deleting or replacing the mechanism ([self-iteration](../skills/swarm-coordination/references/self-iteration.md#stop-the-line)).

## Learning

- Judge in this order: no unresolved escaped defect, first-push green, efficiency. Never trade an escaped defect for cost; cost and cache figures are informational.
- Run `sync-outcomes.sh` and `retro.sh` every 20 merged PRs or 50 sessions, and at once on an anomaly.
- Change a prompt, a route, or this plugin only when `doctor.sh` passes and the user has approved it; then watch a 10-slice canary.
