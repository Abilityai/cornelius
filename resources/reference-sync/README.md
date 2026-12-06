# Reference Sync

Keeps a read-only, searchable copy of an external knowledge source in a
**reference scope** under `Brain/`, so Cornelius can answer from it and cite
it. Deterministic: a script does the copying, no model call decides anything.
The first connector is **Confluence Cloud**.

```
resources/reference-sync/
├── run_refsync.sh          entry point (sync | status | precheck | fetch | check-credentials)
├── sources.example.json    copy to sources.json and edit
├── refsync/                the package (stdlib only)
│   ├── confluence.py       Confluence Cloud REST v2 (+ v1 restrictions) connector
│   ├── storage_md.py       storage format -> Markdown
│   ├── mask.py             credential masking
│   ├── sync.py             backfill / incremental / reconcile engine + pre-check
│   ├── notes.py            note writing + the host-local (gitignore) guard
│   └── cli.py, config.py, http.py, state.py, metrics.py
└── data/                   state, status, locks (gitignored)
.trinity/pre-check          Trinity scheduler hook: gates /reference-sync runs
.claude/skills/reference-sync/SKILL.md   the scheduled playbook
```

## What it copies, and what it never copies

The credential is a person's own token, and a person can usually read pages
that most colleagues cannot. The scope may only hold what **everyone with
access to the listed spaces** can read:

| Rule | How |
|---|---|
| Only allowlisted spaces | `spaces` in `sources.json`; optional `roots` limits a space to page subtrees |
| Never personal spaces | a `~key` is a config error; a space whose type is `personal` is refused at run time |
| No view restrictions | the page **and every ancestor** (pages and folders) must have an empty read restriction (`GET /wiki/rest/api/content/{id}/restriction/byOperation/read`) |
| Fail closed | a failed or unexpected restriction answer, or an ancestry that cannot be resolved, counts as restricted |
| Opt-out labels | pages carrying an `exclude_labels` label are skipped |
| Re-checked nightly | restrictions change without a new page version, so the reconcile pass re-checks every held page and purges what is now restricted, deleted, archived or moved out of scope |
| No secrets | bodies and titles are masked (`mask.py`: private keys, URL credentials, `password=`-style pairs, bearer/basic headers, cloud and SaaS token formats, secret rows in tables) before anything is written |

Only list spaces that every intended reader can open: space-level permissions
are the operator's call, the sync enforces everything below them.

## Host-local by default

`local_only: true` (the default) means the scope folder must be ignored by
git. The sync checks this itself before writing (`git check-ignore` on the
folder, and nothing under it may already be tracked) and refuses to run
otherwise, so a Trinity git sync can never publish the copy. The template's
`.gitignore` ignores `/Brain/Confluence/` and `resources/reference-sync/data/`;
add a line for any other `scope_folder` you configure.

## Notes

`Brain/<scope_folder>/<SPACE>/<id>-<slug>.md`, one per page or blog post:

```yaml
---
provenance: "reference"
scope: "Confluence"
type: "confluence-page"
status: "active"
title: "Restart the API"
source_url: "https://your-site.atlassian.net/wiki/spaces/ENG/pages/3/Restart+the+API"
page_id: "3"
version: 5
space: "ENG"
ancestors: ["Engineering Home", "Runbooks"]
labels: ["runbook"]
source_modified: "2026-11-20T09:30:00.000Z"
as_of: "2026-12-06"
synced_at: "2026-12-06T12:00:00Z"
masked: 1
---
```

The folder is a reference-scope **family** (`ScopeDef("Confluence", ...)` in
`memory_config.py`): mount it with `BRAIN_READ_SCOPE=core,Confluence` or one
space with `core,Confluence/ENG`; the `@lookup` role mount includes it. Hand
edits are overwritten; files in the folder that the sync did not write are
removed by the reconcile pass.

## Runs

| Mode | When | What |
|---|---|---|
| backfill | first run, or a new space | lists every page (metadata only), fetches up to `max_pages_per_run` new ones; the next run resumes |
| incremental | every scheduled tick | newest-first listing per space, stops at the watermark (minus 10 minutes overlap), fetches only changed pages |
| reconcile | once `reconcile_hours` have passed (or `--mode reconcile`) | full listing, restriction re-check of every held page and its ancestors, deletes and orphan clean-up |

After a run that wrote or removed notes, the local brain index is rebuilt
(`resources/local-brain-search/run_index.sh`, repeated until `remaining=0`).

### Scheduling on Trinity

Create one schedule whose message is `/reference-sync` (every 15 minutes is
fine). The shipped `.trinity/pre-check` hook runs before each tick: it asks
Confluence one cheap question per space ("anything newer than the
watermark?") and only lets the tick start a model turn when there is work, or
when a backfill or reconcile is due. Otherwise Trinity records a skipped run
at zero cost. With no source configured or no credential set it always skips,
so the schedule can be enabled before the feature is used. Other schedules
pass through the hook unchanged. Set `REFSYNC_RECONCILE_HOUR_UTC` in the
agent's `.env` to pin the reconcile to an hour of the day.

### Metrics

Each run records `refsync_status`, `refsync_pages_synced`,
`refsync_skipped_restricted` and `refsync_masked_values` (dimension
`source`), declared in `template.yaml`, through the agent's own key
(`POST /api/agents/<name>/metrics/points`). If that fails the playbook records
them with `record_metrics`. `run_refsync.sh status` prints the same numbers
plus per-space watermarks.

## Credential

A **read-only scoped API token** (id.atlassian.com, Security, "Create API token
with scopes", app Confluence) with exactly these scopes:

| Scope | Used for |
|---|---|
| `read:space:confluence` | resolving space keys |
| `read:page:confluence` | listing and reading pages, blog posts and their labels |
| `read:content.metadata:confluence` | page ancestors (when a parent is a folder) |
| `read:content-details:confluence` | read restrictions |

Scoped tokens must call the API gateway
(`https://api.atlassian.com/ex/confluence/<cloudId>`); the cloud id is read
from the site's public `/_edge/tenant_info` (or set `cloud_id`). Put the
token in the agent's `.env` as `CONFLUENCE_API_TOKEN` with the account email
as `CONFLUENCE_EMAIL` (on Trinity: Settings, Credentials, or the credentials
API). The token is sent only to the gateway, never to another host (pagination
links outside it are refused), and is never printed, logged or stored outside
`.env`. `run_refsync.sh check-credentials` validates it.

## Live reads

`run_refsync.sh fetch <page_id>` prints the current text of a page **the scope
already holds**, after re-checking its restrictions, masked the same way. It
writes nothing. Cornelius uses it before quoting a page word for word.

## Tests

`python3 -m unittest tests.test_reference_sync` runs the whole path against a
fake site (`tests/fixtures/reference_sync/site.json`) without a network call.
