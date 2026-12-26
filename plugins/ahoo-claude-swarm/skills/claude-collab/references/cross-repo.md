# Read-Only Cross-Repo Downstream Audit (`audit`)

Use `claude-run.sh audit -a <external-repo-dir> -s ./schemas/audit.json` when validating a public framework design against a local private downstream repository.

## Hard Confidentiality & Safety Controls

1. **Strict read-only enforcement:** `--add-dir` in Claude CLI grants edit access by default; `claude-run.sh` automatically appends every `-a` directory to sandbox `denyWrite` and enforces `--safe-mode` + `--no-session-persistence` + before/after git tree fingerprinting.
2. **Two-zone structured output (`schemas/audit.json`):**
   - `generic_requirements`: sanitized, domain-agnostic framework requirements with **zero** external repository names, business entities, file paths, or domain jargon. **Only this array may leave the local private audit folder.**
   - `private_evidence`: local paths, symbols, and observations kept strictly inside local scratch/private notes—never pasted into public repos, issues, commit messages, or PR descriptions.
3. **Mandatory pre-push scan:** `pr-delivery`'s `leak-scan.sh` checks diffs, commit messages, and PR bodies against `~/.gemini/config/private-denylist.txt` (one regex/term per line, local only) and reports only matched entry numbers—never echoing the sensitive term.
