"""The circuit breaker behind circuit-breaker.py. State lives in `$GITDIR/collab/`, shared by all linked worktrees:
  breakers/_repo.json            breaker of the whole repository (CLI integrity; cleared by doctor.sh)
  breakers/<slug>-<hash>.json    one file per scope (branch, else slice, else session)
  slices/<id>.json               slice contracts, written by `slice-init`
  sessions/<session>             the role of a session, written by claude-run.sh before it starts one
  evidence/<tree>-<gate>-<cmd>.json
                                 what an acceptance gate said about a tree, with its output in the .log beside it
  critics/<id>.json              what a second model said about a tree, with its report in the .report beside it;
                                 written once and never replaced
  .tickets/<nonce>               a run that preflight has let start and that `record` has not counted yet
  telemetry/breaker_events.jsonl every transition

An isolated review tree names the $GITDIR of its author in `collab-gitdir`; that one counts for it.
Writers take breakers/.lock; every JSON file is replaced atomically, so readers take no lock.
"""

import sys

sys.dont_write_bytecode = True  # never leave __pycache__ in the plugin
