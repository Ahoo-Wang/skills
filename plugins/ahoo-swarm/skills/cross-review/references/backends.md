# Settings, and where code goes

## `~/.config/ahoo-swarm/config.json`

The smallest one names the way that Claude Code is paid for:

```json
{ "schema_version": 1, "backends": { "claude": { "mode": "signed-in", "attended": true } } }
```

| `mode` | Where the code goes | What it needs |
|---|---|---|
| `api` | Anthropic, with a key | `ANTHROPIC_API_KEY` |
| `signed-in` | Anthropic, with the account that `claude` is signed in with | `claude auth login` |
| `gateway` | the server in `gateway_base_url` | that address, and `ANTHROPIC_AUTH_TOKEN` or `ANTHROPIC_API_KEY` |
| `cloud` | Bedrock, Vertex or Foundry, by `cloud_provider` | the variables of that provider |

- There is no default. When the environment or the `settings.json` of Claude Code says something else than the mode, for
  example another `ANTHROPIC_BASE_URL` or an `apiKeyHelper`, the CLI exits 78 with `routing_conflict` and names it. Do not
  unset it on your own: ask the user which of the two is right.
- Consent is for one destination: the server of a gateway, and for Foundry the server in `ANTHROPIC_FOUNDRY_BASE_URL`, or
  the resource in `ANTHROPIC_FOUNDRY_RESOURCE` when no address is set. With another one the CLI asks anew. An address has
  to begin with `https://` and must hold no user and no password. A consent that is taken back while a run is prepared
  stops that run before anything leaves.
- With `cloud` and Bedrock, `model` may be the ARN of an inference profile. When that does not name its model, the CLI can
  only see that a model of the family `claude-` answered; the receipt has both names.
- `signed-in` is for a person who is there. It never runs in CI. Without a terminal, which is how Antigravity runs
  commands, it needs `"attended": true`. Whether the terms of an account allow a use is up to its owner.
- Everything else may be left out: `model` and `effort` (what Claude Code takes by itself), `max_budget_usd` (30),
  `timeout_sec` (2700); `backends.codex` (optional review-only Codex backend: `enabled`, `mode` of `signed-in` or `api`,
  `attended`, `model`, `effort`, `timeout_sec`); `host.enabled` (true) and `host.family` (`gemini`); `review.run_cap` (16),
  `review.view_max_files` (20000), `review.view_max_total_mb` (200); `trusted_repo_roots`, see
  [below](#repositories-that-are-trusted); `host_aliases`, names of ssh hosts and what they stand for.
- `view_max_total_mb` counts what is written into a snapshot: the files, the changed ones as they were before, the patches,
  and what goes along. A binary file, or one of more than 5 MB, is named and not copied, so it does not count. With more the
  CLI exits 64 with `snapshot_too_large`, before a model has seen anything.
- The file has to belong to the user, and nobody else may write it.

`--model`, `--effort` and `--max-usd` change one run. The receipt says which model answered, and whether it is the one that
was asked for.

`review --timeout` can only raise the limit of one run above `timeout_sec`, up to 14400 seconds. A lower one exits 64, and
nothing is started: a review that is cut short has cost its tokens and says nothing. Leave the option out. A review that
hangs ends by itself, when nothing has come from Claude Code for 15 minutes; one that goes on saying something is left alone
until the limit.

## Repositories that are trusted

`trusted_repo_roots` holds what may go to Claude without `consent grant`:

```json
{ "schema_version": 1, "backends": { "claude": { "mode": "api" } }, "trusted_repo_roots": ["/work/one-repository", "/open-source/**"] }
```

- An absolute path names one repository or one worktree, and nothing below it. A bare repository is named by its own directory.
- A path that ends in `/**` names every repository below that directory, also one that is cloned there later. What counts is
  where the repository itself lies, and not where a linked worktree of it was put.
- `/**`, the home of the user and whatever holds that home are too wide: the CLI exits 78 with `config_invalid`.
- `/**` is for Claude alone. Codex stays exact: it takes only the single paths in `backends.codex.trusted_repo_roots`, and the
  list for Claude never counts for it.
- `consent revoke` counts for more than either list, until the next `consent grant`. So it takes one repository out of
  `/open-source/**`. It is about the destination of the present mode; for Codex add `--backend codex`.
- Whatever is named here leaves the computer without another question, the whole tree of each reviewed commit. So the user
  decides on every entry: show it to them first, and never widen one by yourself.

## What the reviewer can do

Claude Code is started anew for each run, with `Read`, `Grep` and `Glob` and no other tool, without MCP servers, settings,
hooks, memory or `CLAUDE.md`, and in a directory that holds the snapshot and no repository. It gets a short list of
variables: no token of a forge is among them. The CLI takes from its events which lines it has read. A review that did not
read every changed file whole exits 70 with `unread_files`; its findings count all the same. A file without a line has to
be opened too. That a file became executable, or came or went as one, shows only in its patch, so there the patch has to be
read.

A result that is too long Claude Code puts into a file of that session, below `tool-results/` in its own directory. The
reviewer may open this one with `Read`. With `Grep` or `Glob`, or in another session, it is a look outside of the snapshot.

## Optional Codex backend (`--backend codex`, review-only)

Codex (`codex app-server --stdio`) is an optional, **strictly review-only** second-family backend (`family: openai`,
`roles: ["review"]`). It is never used for writing code, and never starts a persistent HTTP daemon: each review spawns a
fresh stdio JSON-RPC v2 session and tears down its process group on exit (`cleanup: confirmed|unconfirmed`).

- **Pre-launch isolation:** Before starting the review thread, the CLI calls `config/read` on the snapshot directory and
  overrides `features.plugins: false`, `features.apps: false`, `web_search: "disabled"`, and
  `mcp_servers.<name>.enabled: false` for every configured MCP server, while preserving the user's configured OpenAI model
  and verifying the provider: `modelProvider == "openai"`, or one that is OpenAI under another name, as the official
  `custom` provider that Codex Desktop sets up. Such a one needs `requires_openai_auth: true`, a `base_url` that is empty or
  OpenAI's own, and no field that sets a proxy, a header, a key or another route. All other providers are refused with
  `routing_conflict`, so consent for `openai:*` never sends code elsewhere. `--forced-login-method` pins `chatgpt` in
  `signed-in` mode and `api` in `api` mode. `thread/start` runs with `sandbox: "read-only"`, `approvalPolicy: "never"`,
  `approvalsReviewer: "user"`, `ephemeral: true`, and `threadSource: "user"`. Any server-initiated approval, elicitation,
  or tool-call request is declined, and any `mcp_tool_call`, `fileChange`, or `webSearch` item fails the run with
  `isolation_violation`.
- **Explicit read boundary (`read_boundary: machine`):** Codex's `read-only` sandbox blocks writes and network access, not
  reads outside the snapshot directory. Its read tracking is `read_evidence: shell_heuristic` (derived from completed
  successful `commandExecution` `commandActions` and read-command snapshot paths). Because of this boundary:
  - Codex is a supplementary / second-family reviewer: on `high` risk it can satisfy the second-family vote alongside
    Claude's `tool_exact` first vote, and never satisfies the first `tool_exact` vote by itself.
  - Explicit per-repo consent (`swarm.py consent grant --backend codex`, or an explicit entry in
    `backends.codex.trusted_repo_roots`) is always required before sending a repository to Codex; top-level
    `trusted_repo_roots` never bypasses Codex consent, and `consent revoke --backend codex` counts for more than the entry.
  - Codex output is scanned for secrets before the receipt is written; if a secret is detected, the report is discarded
    and the run fails with `isolation_violation`.
- **Unsupported budget & rate limits:** `--max-usd` is refused upfront with exit 64 (`usage`) on `--backend codex`.
  `usageLimitExceeded` ends cleanly as `rate_limited` (`retryable: true`) with no automatic fallback.
- **Zero-token diagnostics:** `swarm.py doctor` probes `codex --version`, `codex login status`, and
  `codex sandbox -- /usr/bin/true` (`sandbox: works|fails`) optionally without failing when `codex` is not installed.
  `swarm.py doctor --live` also queries `model/list`, redacted `account/read`, and `account/rateLimits/read` at zero token
  cost.

## What it says when it does not work

| Exit | Code | What to do |
|---|---|---|
| 20 | `pre_disclosure_secret` | see [Secrets](#secrets) |
| 69 | `backend_missing` | install Claude Code, or put it into an absolute entry of `PATH` |
| 69 | `rate_limited`, `api_error` | wait, or look into the log; it may be tried again |
| 69 | `state_unwritable` | the message names the directory. When `AHOO_SWARM_STATE_DIR` is set but empty, unset it |
| 70 | `unread_files`, `no_result`, `schema_invalid`, `token_mismatch` | run it once more. For a large change split it, or give it more budget |
| 70 | `budget_exhausted` | raise `--max-usd` with the user's word, or split the change |
| 70 | `model_mismatch`, `model_unconfirmed` | the answer came from another model; look at the settings |
| 70 | `isolation_violation` | it had a tool that it must not have, or got an answer to a path or a pattern that leads out of the snapshot. Report it, do not repeat it |
| 78 | `auth_required`, `consent_required`, `attended_required` | the user has to do something; the message says what |
| 124 | `timeout` | it was still at work at the limit: raise `--timeout`, or split the change |
| 124 | `idle_timeout` | nothing came from it for 15 minutes: run it once more. A higher `--timeout` does not help |

A run of the CLI that was started counts for `review.run_cap`, also when it failed. Only one that `rate_limited` or
`api_error` ended does not, and neither does an export for the host. All of them together have a ceiling of three times the
cap. `retryable` in the DONE line says whether the same command may be tried again.

## Secrets

Before anything leaves, the CLI looks for keys, tokens, passwords and files that hold them: in the whole tree, in the
files as they were before the change, in the names of files, in the targets of symbolic links, and in everything that
`--task`, `--contract`, `--attach` and `--prompt` take along. With one it exits 20 before a model has seen anything. It
shows where, and never what.

- A real secret has to go: out of the commit, and to be replaced where it was in use, because it stands in the history.
- A false alarm: the user puts its fingerprint into `~/.config/ahoo-swarm/leak-allowlist.txt`, one in a line. That of
  `~/.gemini/config/leak-allowlist.txt` counts as well.

It does not look for names of private projects, because a private repository is full of them. So it does not say
whether a text may be published.

## What is kept

Receipts, and the events of every run, lie in `~/.local/state/ahoo-swarm/`, readable by the user alone. The events hold the
parts of the code that the reviewer has read. `AHOO_SWARM_STATE_DIR` puts them elsewhere; the older plugin
`ahoo-claude-swarm` uses the same variable. Set but empty it is an error, and never the directory in the home. The snapshot
itself is deleted when the run ends. One that was exported for the host is deleted when its report is imported, or by the
next export or import once its 30 minutes are over.

The receipt of a run has its limit in `timeout_sec`, and in `usage` the tokens and turns that Claude Code reported. When a run
was ended before its result, they are added up from its messages, `cost_estimated_from_partial` is true, and what it wrote
itself may be more than that. `usage` is `null` when nothing was reported, and for the host.
