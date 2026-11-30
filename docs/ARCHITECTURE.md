# Architecture

Leadership details and their supporting evidence are stored in PocketBase. The frontend reads this data after login. Python jobs prepare updates and generate reports.

## Components

| Component | Location | Responsibility |
|---|---|---|
| Frontend | `public/` | Directories, profiles, reports and account pages |
| Database | PocketBase | Canonical records, authentication and audit data |
| Hooks | `pb_hooks/` | User/source routes and transactional write checks |
| Ingestion | `talent_ingest/` | Source capture, extraction, identity checks and verification |
| Command-line tools | `scripts/` | Batch jobs, migrations, exports and maintenance |
| Report storage | `site_datasets` | Derived relationship, pathway and succession datasets |

## Data flow

```text
Sources -> capture -> extraction -> verification -> load plan -> PocketBase
PocketBase -> validated snapshot -> report builders -> site_datasets -> frontend
```

First, save the page or PDF along with its URL and capture time. Extract the required fields, then check the source, person and role. The load plan records the database values used during review. The write route checks these values again before saving.

Report jobs read PocketBase and publish calculated datasets. These contain analysis such as relationship strength, retirement risk and candidate scores. They are not additional verified profile facts.

## Storage rules

Use PocketBase IDs to identify people and organisations. Names and slugs can change. Local snapshots, proposals and reports are working copies; the main records remain in PocketBase.

The legacy model stores roles as JSON on person records. The relational model stores role history in separate collections defined by `config/relational_schema.json`. Write-state configuration controls the active path. Migration and cutover must be planned separately from normal data loads.

Duplicate-handling workflows can hide a record and link it to the retained person. Do not assume all maintenance scripts share the same deletion or verification policy; check the selected entry point.

## Write protection

Transactional hooks compare the expected record state and reject conflicting writes. Supported routes also use operation keys to make retries safe. Source evidence and audit identity remain attached to the operation.

The older utilities have their own write rules. `talent_agent.py` now uses `/api/talent/proposals/approve`. This route checks the proposed old values and saves the person and proposal in one transaction. Install `talent_proposals.pb.js` before using it. Frozen and v2 modes block this route.

## Report consistency

The snapshot job checks every page, the total record count and duplicate IDs. It reads the full data twice and compares the results. The database can still change between requests, so this is not an atomic snapshot.

The older report publisher saves datasets one by one. If a save fails, some reports may be newer than others. Run the full publish command again. The generation-based cache tools work differently: they check all files before updating the latest pointer.

## Hosting and configuration

The frontend needs only a static web server. PocketBase runs separately, with the supplied hooks. Python jobs need private storage for evidence and checkpoints. Serve no database, capture or cache directories from the web root.

Provider accounts, external chat, scheduled jobs and guide media are configured separately. The local bootstrap creates a disposable database with synthetic records; it is not a production installer.

See [README](../README.md) for setup and [data pipeline](DATA_PIPELINE.md) for operating commands.
