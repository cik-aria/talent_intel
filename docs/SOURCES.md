# Sources list

The Sources page lists every site the tool pulls from and when each was last pulled. Anyone signed in can read it. Only an admin can add, edit, remove or restore.

## What it is

One PocketBase collection called `data_sources`, with direct API rules set to `null` (locked). The browser never touches it directly. Everything goes through the routes in `pb_hooks/talent_sources.pb.js` and `talent_sources_lib.js`.

Initial seeding reads configured leadership pages, organisation URLs and feed definitions. Once the collection exists, the reader uses its active pages and does not restore disabled pages from older configuration.

If the collection does not exist yet, the reader falls back to `config/leadership_pages.json` and says so on the first line of its output.

`source_registry` in the schema is a different thing: it says which source may certify which kind of fact. Being on this list does not make a page acceptable evidence.

## The page

- Rows are numbered across the whole filtered list.
- The summary cards above the table are filters. Click one to filter, click it again to clear.
- **Export CSV** downloads every row that matches the current filters. Cells starting with `=`, `+`, `-` or `@` get a leading apostrophe so a spreadsheet will not run them as formulas.
- **Import CSV** (admin) needs `name`, `url` and `kind` columns. `org_id`, `scope` and `notes` are optional. The server checks every row first and shows what would be added and what would be skipped, and nothing is saved until you confirm. Limit: 500 rows and 1 MB.

## Rules the server enforces

- The address must be `http` or `https`, on a public host, with no login in it and no spaces, up to 500 characters. Private and numeric hosts are refused, because the pullers fetch whatever is listed.
- `http` and `https`, capital letters, a trailing slash or a `#fragment` do not make a new source. A duplicate is refused.
- A company page needs an organisation id that exists and a scope: `board`, `management` or `both`. Other kinds take neither.
- Remove only switches the source off. Role records cite these addresses, so rows are never deleted. Restore turns it back on.
- Editing a source changes name, address, kind, organisation, scope or note. If the address changes, the pull dates are cleared, because they belonged to the old address.
- If someone else changed the row first, you get a 409 and need to refresh.

## Last pulled

- `last_pull_at` is the last successful fetch.
- `last_attempt_at` is the last try.
- `last_pull_status` is `ok` or `blocked: <reason>`.

Only code that actually fetched a page writes these. A person cannot type them in. Pages never fetched show "Not recorded".

To record the pulls from a finished reader run:

```
python scripts/data_sources_admin.py record-run <run folder> --apply
```

The reader does not write these receipts itself. Pullers without receipt support can show no recorded fetch date even when the source has been fetched.

## Setting it up

Back up PocketBase first. The plan and seed commands need a recent snapshot at `var/pb_cache/latest.json`; create it with `python -m talent_ingest.cli refresh-db-cache`. Run each setup step separately.

1. `python scripts/data_sources_admin.py plan` and `seed` without `--apply` show what would happen.
2. `create-collection --apply` creates only the `data_sources` collection.
3. Copy the two hook files into your `pb_hooks` folder and restart PocketBase.
4. `seed --apply`, then deploy the web app.

Tests: `python -m pytest tests/test_data_sources.py`. The route tests need the PocketBase 0.22.14 binary.
