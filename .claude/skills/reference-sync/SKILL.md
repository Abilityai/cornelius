---
name: reference-sync
description: Sync the configured external sources (Confluence) into host-local reference scopes under Brain/, then reindex. Deterministic - a script does the work, this playbook runs it and reports. Headless (never asks). Use on the schedule, after changing resources/reference-sync/sources.json, or when asked to refresh the wiki copy.
automation: autonomous
allowed-tools: [Bash, Read]
user-invocable: true
argument-hint: "[--reconcile | --full | --status]"
metadata:
  version: "1.0"
  created: 2026-12-06
  author: Cornelius
  changelog:
    - "1.0: Initial version - runs resources/reference-sync/run_refsync.sh, reports a receipt, records metrics when the script could not"
---

# Reference Sync

> First print one line: `reference-sync v1.0 - recent: initial version`.

The work is done by `resources/reference-sync/run_refsync.sh` (see `resources/reference-sync/README.md`). It copies only pages that have no view restriction on themselves or any ancestor, from allowlisted non-personal spaces, masks credential-like text, writes `Brain/<scope_folder>/<SPACE>/<id>-<slug>.md`, removes what was deleted, moved out or restricted, and reindexes. This playbook never decides what to copy and never edits those notes.

## Step 1 - Run it

Pick the mode from the argument, then run exactly one command:

| Argument | Command |
|---|---|
| (none) | `resources/reference-sync/run_refsync.sh sync` |
| `--reconcile` | `resources/reference-sync/run_refsync.sh sync --mode reconcile` |
| `--full` | `resources/reference-sync/run_refsync.sh sync --mode full` |
| `--status` | `resources/reference-sync/run_refsync.sh status` (then go to Step 3) |

A first backfill or a reindex can take several minutes; it prints one JSON object per source when it ends. Do not run a second copy while one is running (it would answer `busy`).

## Step 2 - Metrics fallback

Each JSON line has `metrics_recorded`. When it is `false` and the `record_metrics` tool is available, record one batch for that source (use the run's `finished` as `ts`, `dims: {"source": <source>}`):
- `refsync_status` = `state` (ok | partial | error | dormant | busy)
- `refsync_pages_synced` = `pages_held`, `refsync_skipped_restricted` = `skipped_restricted`, `refsync_masked_values` = `masked_values` (only the ones present as integers)

If the tool is not available, skip this step silently.

## Step 3 - Reply with a receipt, nothing else

```text
reference-sync receipt
skill: reference-sync v1.0
source: <source>  state: <state>  mode: <mode>
pages held: <pages_held>  written: <written>  removed: <deleted>  unchanged: <unchanged>
skipped: restricted <skipped_restricted>, excluded label <skipped_label>, errors <skipped_error>
backfill complete: <yes|no>  last reconcile: <last_reconcile>
reindex: <reindex>
problems: <none | the reason / first errors, one line each>
```

One block per source. For `dormant`, write only the source, `state: dormant` and the reason.

## Never

- Never print, echo or read back a credential, the agent's `.env`, or an Authorization header.
- Never edit, move or commit files under the synced scope folder, and never `git add -f` them; the folder is gitignored on purpose (host-local copy made with one person's credential).
- Never fetch pages outside the synced scope to "fill in" a run, and never change `sources.json` from this playbook.
- Never treat a synced page as the person's own thinking (no crystallize, no graduate).
