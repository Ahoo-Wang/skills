# Backends, settings, and what leaves this computer

## How the programs are started

Claude Code and Codex run as the user has set them up. How they sign in, who pays, and whether a request goes to the maker,
over a gateway or to a cloud, is between the user and these programs. The CLI does not ask about it, and refuses nothing for it.

- Claude Code gets the variables that are its own (`ANTHROPIC_*`, `CLAUDE_CODE_*`, and those of AWS, Google and Azure), and
  over them the `env` of its `settings.json`. Nothing else of these settings is loaded.
- Codex gets `OPENAI_*` and `CODEX_*`, and reads its own `config.toml`. A provider there that takes its key from a variable of
  another name does not get it.
- Neither gets a token of a forge, nor a variable that would make it think less. Claude Code may not put another model in place
  of the one that was asked for.
- Whether it works shows in the run. When a program is not signed in, its own message stands on stderr: hand that on.
- The receipt says which model answered. When its name speaks for another family than that of the backend, as over a gateway
  that serves other models, what it found counts, but it gives no vote.

## `~/.config/cofleet/config.json`

Nobody needs this file. It changes a default, and may hold as little as this:

```json
{ "schema_version": 1, "review": { "run_cap": 8 } }
```

| Key | Default | What it is |
|---|---|---|
| `backends.claude.model`, `backends.codex.model` | that of the program | the model |
| `backends.claude.effort`, `backends.codex.effort` | `xhigh` | the effort. A model that has no such may lower the default; one that is set here has to be met |
| `backends.claude.timeout_sec`, `backends.codex.timeout_sec` | 2700 | seconds for one run |
| `backends.claude.max_budget_usd` | no limit | the most that one run may cost |
| `backends.codex.enabled` | `true` | `false` when Codex must not review here |
| `host.enabled`, `host.family` | `true`, `gemini` | the critic of the host, and the usual family of its models |
| `review.run_cap` | 16 | runs of the CLI for one piece of work |
| `review.view_max_files`, `review.view_max_total_mb` | 20000, 200 | how large a snapshot may be |
| `gate.max_concurrent` | 3 | host-wide OS `flock` slots for concurrent `gate` runs (1..32) |
| `host_aliases` | | names of ssh hosts, and what they stand for |

- An older file may also hold `mode`, `attended`, `gateway_base_url`, `cloud_provider` and `trusted_repo_roots`. They are let
  be, and say nothing any more.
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

## A no from before

An older version asked the user for each repository, and wrote down what they said. A yes means nothing any more. A no in
`~/.local/state/cofleet` still stands: the run ends with `consent_revoked` and names the receipt, and `doctor` says
`revoked`. Only the user can take it back, by deleting that receipt. Tell them so, and do not do it for them. As a
clean-break rename, `cofleet` uses only its own state, config, view, and `.cofleet.json` paths and does not read or migrate
retired `ahoo-swarm` directories or files.

## What the reviewer can do

Claude Code is started anew for each run, with `Read`, `Grep` and `Glob` and no other tool, without MCP servers, settings,
hooks, memory or `CLAUDE.md`, and in a directory that holds the snapshot and no repository. The CLI takes from its events which
lines it has read. A review that did not read every changed file whole exits 70 with `unread_files`; its findings count all the
same. A file without a line has to be opened too. That a file became executable, or came or went as one, shows only in its
patch, so there the patch has to be read.

Claude Code itself holds these tools to the directory that it runs in (`--restricted`). A path that leads out of there it refuses
on the spot, and the run goes on and counts all the same. The CLI does not look for such a path afterwards.

## Optional Codex backend (`--backend codex`, review-only)

Codex (`codex app-server --stdio`) is an optional, **strictly review-only** second-family backend (`family: openai`,
`roles: ["review"]`). It runs when a review names it, is never used for writing code, and never starts a persistent HTTP
daemon: each review spawns a fresh stdio JSON-RPC v2 session and tears down its process group on exit
(`cleanup: confirmed|unconfirmed`).

- **Pre-launch isolation:** Before starting the review thread, the CLI calls `config/read` on the snapshot directory and
  overrides `features.plugins: false`, `features.apps: false`, `web_search: "disabled"`, and
  `mcp_servers.<name>.enabled: false` for every configured MCP server. The model and the provider stay those of the user.
  `thread/start` runs with `sandbox: "read-only"`, `approvalPolicy: "never"`, `approvalsReviewer: "user"`,
  `ephemeral: true`, and `threadSource: "user"`. Any server-initiated approval, elicitation, or tool-call request is
  declined, and any `mcp_tool_call`, `fileChange`, or `webSearch` item fails the run with `isolation_violation`.
- **Explicit read boundary (`read_boundary: machine`):** Codex's `read-only` sandbox blocks writes and network access, not
  reads outside the snapshot directory. Its read tracking is `read_evidence: shell_heuristic` (derived from completed
  successful `commandExecution` `commandActions` and read-command snapshot paths). Because of this boundary:
  - Codex is a supplementary / second-family reviewer: on `high` risk it can satisfy the second-family vote alongside
    Claude's `tool_exact` first vote, and never satisfies the first `tool_exact` vote by itself.
  - Codex output is scanned for secrets before the receipt is written; if a secret is detected, the report is discarded
    and the run fails with `isolation_violation`.
- **Unsupported budget & rate limits:** `--max-usd` is refused upfront with exit 64 (`usage`) on `--backend codex`.
  `usageLimitExceeded` ends cleanly as `rate_limited` (`retryable: true`) with no automatic fallback.
- **Zero-token diagnostics:** `cofleet.py doctor` asks `codex --version` and `codex login status`, and does not fail when
  `codex` is not installed. `cofleet.py doctor --live` also queries `model/list`, redacted `account/read`, and
  `account/rateLimits/read` at zero token cost. Its `codex.quota` has the percentage used for each window that the account
  has, named by its length: `{"5h": 24, "7d": 15}`, or `{"7d": 3}` for an account with one window alone.

## What it says when it does not work

| Exit | Code | What to do |
|---|---|---|
| 20 | `pre_disclosure_secret` | see [Secrets](#secrets) |
| 69 | `backend_missing` | install the program, or put it into an absolute entry of `PATH` |
| 69 | `rate_limited`, `api_error` | read what the program said: when it is not signed in, the user has to do that. Otherwise wait, and try it again |
| 69 | `state_unwritable` | the message names the directory. When `COFLEET_STATE_DIR` is set but empty, unset it |
| 70 | `unread_files`, `no_result`, `schema_invalid` | run it once more. For a large change split it, or give it more budget |
| 70 | `token_mismatch` | only from `--import-host-report`: nothing was recorded; see [The critic of the host](./high-risk.md#the-critic-of-the-host) |
| 70 | `budget_exhausted` | raise `--max-usd` with the user's word, or split the change |
| 70 | `model_mismatch`, `model_unconfirmed` | the answer came from another model than the one that was asked for; look at `--model` and the settings |
| 70 | `effort_mismatch` | the model does not have the effort that was asked for: name another one |
| 70 | `refused_by_model` | the model did not want to look at it. Do not word it anew; see [When Claude refuses](./high-risk.md#when-claude-refuses) |
| 70 | `isolation_violation` | it had or used a tool or an MCP server that it must not have, `implement` wrote outside of the worktree, the worktree changed during a turn of `architect --mode align`, or the answer of Codex held a secret. Report it, do not repeat it |
| 78 | `auth_required` | Codex is not signed in: the user runs `codex login` |
| 78 | `config_invalid` | the message names the file, and what is wrong in it |
| 78 | `consent_revoked` | see [A no from before](#a-no-from-before) |
| 124 | `timeout` | it was still at work at the limit: raise `--timeout`, or split the change |
| 124 | `idle_timeout` | nothing came from it for 15 minutes: run it once more. A higher `--timeout` does not help |

A run of the CLI that was started counts for `review.run_cap`, also when it failed. Only one that `rate_limited`, `api_error`
or `refused_by_model` ended does not, and neither does an export for the host. All of them together have a ceiling of three
times the cap. `retryable` in the DONE line says whether the same command may be tried again.

## Secrets

Before a snapshot leaves, the CLI looks for keys, tokens, passwords and files that hold them: in the whole tree, in the
files as they were before the change, in the names of files, in the targets of symbolic links, and in everything that
`--task`, `--contract`, `--attach` and `--prompt` take along.

- **What the change or the caller brings stops the run.** It exits 20 before a model has seen anything, and shows where, and
  never what. A real secret has to go: out of the commit, and to be replaced where it was in use, because it stands in the
  history.
- **A file that did not change is only left out.** The run goes on without it, and a note on stderr names it. Tell the user,
  because a real one there was committed long ago. Only when the name of the file holds the secret itself, or a specific
  high-entropy/structured secret from a withheld file also stands in another exported name, changed file, or input, does the
  run stop (printing the originating fingerprint so a false alarm can be allowlisted).
- **A false alarm:** the user puts its fingerprint into `~/.config/cofleet/leak-allowlist.txt`, one in a line. That of
  `~/.gemini/config/leak-allowlist.txt` counts as well.

`implement` works in the worktree itself, as the user's own Claude Code does there, so a local `.env` does not stop it. What
it takes along is looked at all the same.

It does not look for names of private projects, because a private repository is full of them. So it does not say
whether a text may be published.

## What is kept

Receipts, and the events of every run, lie in `~/.local/state/cofleet/`, readable by the user alone. The events hold the
parts of the code that the reviewer has read. `COFLEET_STATE_DIR` puts them elsewhere. Set but empty it is an error, and never the directory in the home. The snapshot
itself is deleted when the run ends. One that was exported for the host is deleted when its report is imported, or by the
next export or import once its 30 minutes are over.

The receipt of a run has its limit in `timeout_sec`, and in `usage` the tokens and turns that Claude Code reported. When a run
was ended before its result, they are added up from its messages, `cost_estimated_from_partial` is true, and what it wrote
itself may be more than that. `usage` is `null` when nothing was reported, and for the host.
