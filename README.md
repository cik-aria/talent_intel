# Talent Intel

Talent Intel is used to maintain board, senior management and career details. The app has directories for people and companies, relationship views, succession reports and sourcing papers.

The frontend is plain HTML, CSS and JavaScript. We use PocketBase for data and login. The Python scripts collect source documents, check proposed changes and generate reports.

## Repository layout

| Folder | Contents |
|---|---|
| `public/` | Static frontend and compiled CSS |
| `pb_hooks/` | PocketBase routes for accounts, sources and guarded writes |
| `talent_ingest/` | Capture, extraction, verification and database utilities |
| `scripts/` | Command-line tools and maintenance scripts |
| `config/` | Schema contracts and matching policies |
| `tests/` | Python and Node tests, including source fixtures |
| `docs/` | Setup, feature notes and operating procedures |

Keep the main data in PocketBase. JSON and CSV files are used for processing and reports. Production data, credentials and run output are not included in this repository. The test fixtures include notes on their original sources.

## Requirements

- Python 3.11 or later.
- Node.js 20 or later for JavaScript tests.
- PocketBase 0.22.14 for the supplied integration fixtures. Check hook compatibility before using another version.

The frontend has no build step. Serve `public/` directly. The compiled Tailwind stylesheet is included.

## Install Python dependencies

Run from the repository root in PowerShell:

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

Set the connection details and required provider keys in `.env`. Some verification entry points read the process environment directly, so export `TYPESAFE_API_KEY` when running those commands. Do not put credentials in source files.

## Local PocketBase setup

Use a separate folder for the local test database. Add `pocketbase` to PATH, then run these commands from the project folder:

```powershell
New-Item -ItemType Directory -Path pbdev
Copy-Item pb_hooks pbdev/pb_hooks -Recurse
pocketbase migrate up --dir pbdev/pb_data
pocketbase admin create --dir pbdev/pb_data admin@example.test "replace-with-a-local-password"
pocketbase serve --http 127.0.0.1:8095 --dir pbdev/pb_data --hooksDir pbdev/pb_hooks
```

Leave PocketBase running. In another terminal, activate the virtual environment and set the same local credentials in `.env`:

```dotenv
POCKETBASE_URL=http://127.0.0.1:8095
PB_ADMIN_EMAIL=admin@example.test
PB_ADMIN_PASSWORD=replace-with-a-local-password
```

Then run:

```powershell
python scripts/bootstrap_local_pb.py --app-user admin@example.test --app-password "replace-with-another-local-password" --seed
python -m http.server 8000 --directory public
```

Open `http://127.0.0.1:8000/login.html` and use the application account. The bootstrap creates an **admin** account, closes direct users write rules, creates the required collections and sets the write mode to `legacy`. With `--seed`, it adds Example Berhad and Jane Example as synthetic records. It accepts only loopback addresses.

`config/relational_schema.json` is a migration contract, not a PocketBase collection export. Do not import it directly through the dashboard. The local setup does not configure external chat, media hosting, scheduled jobs or provider accounts.

## Deployment

Serve only `public/` through your static host. Keep PocketBase and Python jobs on the backend. Replace the placeholder service addresses used by the frontend, including `pb.example.com`. Local pages use PocketBase on port 8095.

Copy the required hooks and restart PocketBase. Set up the database schema and service settings separately. The migration scripts require a local database marked as a sandbox. Keep these checks in place and test the migration on a database copy before using it for production.

Use `scripts/setup_pb_auth.py` to check the users collection rules. Add the organisations, source pages and user accounts required for your installation. Take a database backup before changing the schema or loading data for the first time.

## External services

| Service | Purpose | Setting |
|---|---|---|
| Anthropic | Extract information from pages and reports | `ANTHROPIC_API_KEY` |
| Firecrawl | Fetch and map company pages | `FIRECRAWL_API_KEY` |
| TypeSafe / Jev | Verify claims against captured context | `TYPESAFE_API_KEY` |
| OpenRouter | Alternative extraction route | `OPENROUTER_API_KEY` |
| Camofox | Browser capture for supported filings | `CAMOFOX_API_KEY` |
| SearXNG | Self-hosted search | `SEARXNG_URL` |

Individual utilities also use Gemini, DeepSeek or Perplexity. Configure only the services required by your workflow. Provider calls may incur charges. New facts remain held when verification cannot complete, unless a valid cached evaluation is available.

## Tests

```powershell
python -m pytest tests
node --test tests/ui_read_contract.mjs tests/test_profile_render.cjs tests/test_auth_session.cjs tests/test_login_redirect.cjs tests/test_profile_facts.cjs tests/test_workspace_routes.cjs tests/test_papers_core.cjs tests/test_papers_docx.cjs
```

Set `TALENT_RELATIONAL_PB_BINARY` to the PocketBase 0.22.14 executable. Its default location is `var/relational_migration/runtime-0.22.14/pocketbase.exe`. Integration tests use disposable databases; never point them at production.

## Documentation

- [Architecture](docs/ARCHITECTURE.md)
- [Using the app](docs/USING_THE_APP.md)
- [Data pipeline](docs/DATA_PIPELINE.md)
- [Verification](docs/VERIFICATION.md)
- [TALIA](docs/TALIA.md)
- [Infographic brief](docs/INFOGRAPHIC_BRIEF.md)
- [Roster collection](docs/ROSTER_RUNBOOK.md)
- [Sources](docs/SOURCES.md)
- [User management](docs/USER_MANAGEMENT.md)

## Licence

Apache License 2.0. See `LICENSE` and `NOTICE`. Preserve licence notices when redistributing the code. Public-source fixture provenance is recorded in `tests/fixtures/bursa/README.md`.
