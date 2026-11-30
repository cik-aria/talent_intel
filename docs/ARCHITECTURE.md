# Architecture

Talent Intel stores leadership records and the evidence used to update them. The static frontend reads PocketBase through authenticated requests. Python jobs prepare changes and rebuild reports.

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

Capture saves the page or PDF with its URL and timestamp. Extraction proposes structured values. Verification checks the evidence, identity and supported scope. The loader prepares changes against a specific database baseline. Guarded routes check that baseline before committing supported operations.

Report jobs read PocketBase and publish calculated datasets. These contain analysis such as relationship strength, retirement risk and candidate scores. They are not additional verified profile facts.

## Storage rules

PocketBase record IDs identify people and organisations. Names and slugs are attributes and can change. Local snapshots, proposals and report files do not replace canonical records.

The legacy model stores roles as JSON on person records. The relational model stores role history in separate collections defined by `config/relational_schema.json`. Write-state configuration controls the active path. Migration and cutover must be planned separately from normal data loads.

Duplicate-handling workflows can hide a record and link it to the retained person. Do not assume all maintenance scripts share the same deletion or verification policy; check the selected entry point.

## Write protection

Transactional hooks compare the expected record state and reject conflicting writes. Supported routes also use operation keys to make retries safe. Source evidence and audit identity remain attached to the operation.

Legacy utilities remain in the repository and have different contracts. In particular, `talent_agent.py` applies field proposals through separate REST requests. It does not provide the same transaction guarantees as the guarded role and entity routes.

## Report consistency

Snapshot acquisition validates pagination, record counts and duplicate IDs. Two matching full reads reduce inconsistency but are not an atomic database snapshot.

Legacy report publication writes datasets sequentially. A partial failure can leave mixed generations; rerun the complete publication. Generation-based cache utilities validate all files before switching their latest pointer. These are separate publication paths.

## Hosting and configuration

The frontend needs only a static web server. PocketBase runs separately, with the supplied hooks. Python jobs need private storage for evidence and checkpoints. Serve no database, capture or cache directories from the web root.

Provider accounts, external chat, scheduled jobs and guide media are configured separately. The local bootstrap creates a disposable database with synthetic records; it is not a production installer.

See [README](../README.md) for setup and [data pipeline](DATA_PIPELINE.md) for operating commands.
