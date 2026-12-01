# Infographic brief

A plain description of the whole process and architecture, written so a designer or a drawing agent can turn it into one infographic without reading the code. Every statement here comes from the other docs. Nothing in it is a measured figure. If you add numbers, take them from your own database and say where they came from.

## One-line message

**A fact goes into the database only if we can show where it came from, and it is checked a second time before it is written.**

## Who it is for

People who need to understand how Talent Intel keeps board and senior-management records trustworthy: board and HR users, a new maintainer, a reviewer, a platform team that may host it.

## The picture in one sentence

Source pages go in on the left, pass through capture, extraction, verification and a planning step, land in one database, and come out on the right as pages, reports and answers from the TALIA assistant. A correction loop runs back from the user to the start.

## Main flow (draw left to right, six stages)

| # | Stage | What happens | Where it lives |
|---|---|---|---|
| 1 | **Sources** | Company leadership pages and annual reports. Other official filings can be captured by an operator-run step | outside the system |
| 2 | **Capture** | The page or PDF is fetched and saved as evidence, with the time and the address | `talent_ingest/`, `scripts/` |
| 3 | **Extract** | A language model reads the saved page and proposes names, roles and dates. Plain code then checks the output, for example that each quote really appears on the page | `talent_ingest/` |
| 4 | **Verify** | Each fact must pass the source rules and a second, independent check | `talent_ingest/` |
| 5 | **Plan** | The loader works out exactly what would change for each person. Anything doubtful is held, with a reason | `talent_ingest/` |
| 6 | **Load** | Passing changes are written through a guarded server route into the database | `pb_hooks/` and PocketBase |

After stage 6, a **report job** rebuilds summaries (relationships, pathways, succession) from the database and stores them back in it. These are analysis, not verified facts about a person.

## The two outputs (right side)

1. **The web app.** Static pages with no build step. It reads the database straight from the browser using the signed-in user's token. Pages: people directory, company directory, profiles, relationships, pathways, succession, reports.
2. **TALIA.** A chat assistant embedded in the app as a side panel. She answers from the database, can search the web in a labelled research mode, and is read-only. See [TALIA](TALIA.md).

## The correction loop (draw as a return arrow)

1. A user tells TALIA a record looks wrong, or she notices it.
2. She writes it to the **Talent Data Issue Log**. She cannot change any record.
3. The next monthly scan re-checks the flagged record against its sources.
4. If it is wrong, the fix goes through the same verify, plan and load path as everything else.
5. The log row is closed as Fixed, or as no change needed.

## The monthly scan (draw as a clock or calendar badge on the capture stage)

Once a month, a scheduled run revisits each tracked organisation's pages, verifies what it finds, loads what passes, publishes the reports, and re-checks the issue log. A company whose adapter is not complete is captured and then held, never loaded.

## The building blocks (draw as a layered stack or a hub)

| Block | Role |
|---|---|
| Web app (`public/`) | What people see |
| Database (PocketBase 0.22.x) | The only source of truth: people, organisations, role history |
| Server hooks (`pb_hooks/`) | Sign-in, user management, source list, guarded writes |
| Ingestion (`talent_ingest/`) | Capture, extract, verify, plan |
| Scripts (`scripts/`) | Scans, report builders, importers, admin helpers |
| Report store (`site_datasets`) | Rebuildable summaries |
| TALIA | Separate assistant service, outside this repository |

## Trust rules to show as callout badges

Pick four to six. These are the ideas people should remember.

- **One source of truth.** JSON and CSV files are disposable copies. Editing one does not change the database.
- **Evidence travels with the fact.** Source address, page number and exact quote are stored next to the value.
- **Hold, don't guess.** Two sources disagree, or the name could be someone else: the row is held, with a reason.
- **Absence is not departure.** A name missing from a website does not end a role. That needs a dated source, or a second month of absence.
- **Never delete people.** Duplicates are hidden and point at the record that was kept.
- **Same input, same result.** Retrying a load cannot write twice.
- **No silent overwrite.** A write is refused if the record changed since it was read.
- **Answers are leads, not decisions.** Verify before anyone is approached.

## Who can do what (a small access panel)

| Who | Can |
|---|---|
| Signed-in user | Read people, organisations and reports |
| App admin | Review and load changes through the guarded routes |
| TALIA | Read only. Logs issues, cannot write |
| PocketBase superuser | Operate the database. Not used for loading |

Sign-up is closed. Accounts are created by an admin.

## External services (small icons along the capture and extract stages)

A language model for extraction and TALIA, a page-fetch service, a verification model, a self-hosted search engine, and a browser-capture service for some filings. Names and settings are in the README. Show them as optional connectors, not core boxes.

## Suggested layout

- **Format.** Landscape, wide. One main horizontal band, a return arrow beneath it, a stack of blocks along the bottom.
- **Top band.** Six stages left to right with the "one-line message" as the title above them.
- **Right end.** Two output cards: web app and TALIA.
- **Under the band.** The correction loop as a curved arrow from TALIA back to the capture stage, passing through an "Issue log" box and a "Monthly scan" badge.
- **Bottom.** The building-block stack, then the trust-rule badges in a row.
- **Colour.** One accent colour for the database, one for the held or blocked path (a clear "hold" lane that branches off the plan stage), neutral for everything else.
- **Language.** One language only. Draft in English, and make a separate Malay version rather than mixing the two.

## A diagram for a drawing agent to start from

```mermaid
flowchart LR
  S[Sources<br/>leadership pages, annual reports] --> C[Capture<br/>save page as evidence]
  C --> E[Extract<br/>model proposes, code checks]
  E --> V[Verify<br/>source rules + independent check]
  V --> P[Plan<br/>what would change]
  P -->|passes| L[Load<br/>guarded route, one transaction]
  P -->|doubtful| H[Held, with a reason]
  L --> D[(PocketBase<br/>only source of truth)]
  D --> R[Report job<br/>relationships, pathways, succession]
  R --> D
  D --> A[Web app]
  D --> T[TALIA<br/>read-only chat]
  T -->|problem found| I[Issue log]
  I --> M[Monthly scan<br/>re-check flagged records]
  M --> C
```

## What not to draw

- No server addresses, hostnames, account names or credentials.
- No record counts or percentages unless you have them from your own database and cite where.
- No names of real people or companies. Use the placeholders Example Berhad and Jane Example if a sample is needed.
- Do not show TALIA with any write arrow into the database.

## Items to confirm before publishing the graphic

- `[TO CONFIRM: whether to name the model, framework and hosting provider on the graphic]`
- `[TO CONFIRM: logo, colours and typeface to use]`
- `[TO CONFIRM: English only, or English and Malay versions]`
