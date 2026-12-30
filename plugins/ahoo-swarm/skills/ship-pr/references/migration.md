# Migrating from `ahoo-claude-swarm` to `ahoo-swarm`

`ahoo-swarm` does not install `.git/hooks/pre-push` or write `.git/collab/`. Use `migrate` to inspect and cleanly
remove legacy `ahoo-claude-swarm` repository artifacts without losing user hooks or leak configuration.

## 1. Read-only preview (always run first)

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm_ship.py migrate
```

The preview modifies nothing and reports:
- Whether `.git/hooks/pre-push` matches the exact unmodified `ahoo-claude-swarm` template (`legacy_unmodified`), was
  edited by the user (`legacy_modified`), or is an unrelated hook (`foreign`).
- Whether `.git/hooks/pre-push.ahoo-chained` exists and its file mode.
- Whether `core.hooksPath` or `.husky/pre-push` contains the legacy pre-push delegate line.
- Whether `.git/collab/` exists and whether any unmerged branch still has open findings in `.git/collab/breakers/`.
- Which shared leak files (`~/.gemini/config/private-denylist.txt`, `~/.gemini/config/leak-allowlist.txt`) exist; both
  are preserved untouched because `ahoo-swarm` reads the same files and fingerprints.

## 2. Applying the migration

```bash
python3 -B -I /abs/path/to/ahoo-swarm/cli/swarm_ship.py migrate --apply
```

Safety guarantees of `--apply`:
- Requires explicit user confirmation (`force_ask` hook ticket or interactive terminal code).
- Writes timestamped backups under `~/.local/state/ahoo-swarm/repos/<repo>/migration-backups/` before modifying hooks.
- Restores `pre-push.ahoo-chained` to `pre-push` preserving its executable mode; removes `pre-push` if no chained hook
  exists.
- **Refuses** (`hook_modified`) to overwrite any user-modified, foreign, or symlinked `pre-push` hook.
- Never mutates tracked shared hooks such as `.husky/pre-push`; remove the legacy delegate line manually and commit it.
- Leaves `.git/collab/` untouched unless `--remove-collab` is passed, and refuses (`open_legacy_findings`) to delete
  `.git/collab/` when unmerged branches have open findings unless `--force-remove-collab` is explicitly passed.
- Preserves `~/.gemini/config/private-denylist.txt` and `~/.gemini/config/leak-allowlist.txt` untouched.

## 3. Uninstalling the legacy plugin

After migrating your repositories and confirming `ahoo-swarm` works as expected, uninstall the legacy plugin:

```bash
agy plugin uninstall ahoo-claude-swarm
```
