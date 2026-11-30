# Data pipeline

Use this sequence to capture sources, verify changes, load data and refresh reports. Refer to [architecture](ARCHITECTURE.md) for the project structure.

## Before running

- PocketBase is the only authority. Files in `var/` are evidence, plans and disposable caches.
- A cache can be rebuilt. Never import one back as profile data.
- People are identified by their PocketBase record ID, not by name or slug.
- If the database cannot be read, the run stops. There is no fallback to local files.
- A failed refresh keeps the previous snapshot. Each file is replaced as a whole, never half written.

Set these in `.env` (never in a JSON file): `POCKETBASE_URL`, `PB_ADMIN_EMAIL`, `PB_ADMIN_PASSWORD`. For loading you also need a normal user account with the admin role, set as `PB_ETL_EMAIL` and `PB_ETL_PASSWORD`. Use the account type required by the selected writer. Automatic role routes require an application account; administrative utilities have separate credential requirements.

## Step by step

```
# 1. Read the database. Two full passes must agree before the snapshot is kept.
python -m talent_ingest.cli refresh-db-cache

# 2. Plan work for one organisation from that snapshot.
python -m talent_ingest.cli plan --org ORG00001 --snapshot var/pb_cache/latest.json --dry-run

# 3. Capture sources only (no loading). Put one organisation name or id per line in companies.txt.
python scripts/bulk_scrape_rosters.py --batch companies.txt --workers 2 --dry-run
python scripts/bulk_scrape_rosters.py --batch companies.txt --workers 2

# 4. Verify an existing reconciliation file. This can call the verification provider.
python scripts/verify_and_load.py --review <reconciliation.json> --verify-only

# 5. Load what passed. Re-run with the same file after a network error. Do not regenerate it.
python scripts/verify_and_load.py --review <reconciliation.json>

# 6. Rebuild the report summaries and publish them.
python scripts/refresh_reports.py --publish
```

The capture commands do not produce `reconciliation.json` by themselves. Complete the supported extraction and identity-review stages first. Adapter support determines which changes can proceed. Snapshots older than the configured freshness limit (normally 24 hours) are refused; refresh before planning.

## What the loader will and will not do

Supported automatic role loading can:

- add a role, or change a single scoped title, for a person it can match to exactly one existing record
- load a new person only when a verified adapter exists for that source
- keep a manually edited record untouched

The workflow holds:

- ambiguous names, conflicting dates, unsupported sources, uncertain scope
- anything that fails verification (see [VERIFICATION.md](VERIFICATION.md))
- any end of a role that rests only on a name disappearing from a page

Each write carries an idempotency key and the exact record version it expects. If someone else changed the record in between, the write is refused and you re-read. After a network failure the loader looks up what actually committed before it does anything else.

If the evidence has expired by the time you retry, nothing new is written from it. Capture again.

## After a load

Derived summaries (relationships, pathways, succession) are rebuilt from the database and stored in `site_datasets`. Publishing checks hashes and re-reads the database first. It never writes people or organisations. The three datasets are written one after another, not as one transaction. If one fails, run the whole refresh again.

CSV exports for Power BI or spreadsheets come from `scripts/build_csvs.py`. They use PocketBase IDs, so old joins on earlier ids need updating.

## Monthly scan

`scripts/monthly_scan.py` runs the same steps on a schedule: capture changed or due pages, verify, load what passes, and publish reports. Turning it on changes behaviour, so back up PocketBase and try one company first. A company whose adapter is not complete is captured and then held, never loaded.

## Backups

Back up `pb_data` before any schema change or first load. Keep at least one copy off the server.

## If something goes wrong

- *Stale snapshot error:* run `refresh-db-cache`.
- *Verification held everything:* check the key is set, then read the reasons in the held file.
- *Write refused as changed:* someone edited the record. Refresh and plan again.
- *Partial report publish:* run `refresh_reports.py --publish` again.

## Separate maintenance paths

Use `monthly_load.py` for reviewed monthly plans and `talent_agent.py` for field proposals. Each has its own checks. Continue using `verify_and_load.py` for the normal verified load.

For a reviewed monthly capture, supply its actual capture date when creating the plan:

```powershell
python -m talent_ingest.monthly_load plan --run var/general_reader/reviewed-run --db var/snapshot/data.db --merges var/merges.json --scan-date 2026-12-01 --out var/monthly-plan.json
python -m talent_ingest.monthly_load apply --plan var/monthly-plan.json --pb http://127.0.0.1:8095 --env .env --ledger var/monthly-ledger.jsonl
```

`plan-removals` also requires `--scan-date`. Both planners accept `--scan-id` when several captures share a date. The default ID is `monthly_scan_YYYYMMDD`. Apply uses the scan details saved in the plan, even if you run it on a later date. Use the same plan when retrying. For older plans without scan details, take a fresh database snapshot and prepare the plan again from the reviewed capture.

The proposal client approves through `/api/talent/proposals/approve`. Install `pb_hooks/talent_proposals.pb.js` and restart PocketBase first. The route requires an application administrator or PocketBase administrator. It compares the current values with the proposed old values and writes the person and proposal together. A conflict leaves the pending proposal unchanged. Read the record and review a fresh proposal instead of forcing the old values through. After an uncertain network response, read the proposal status before retrying. Frozen and v2 modes block this legacy route.
