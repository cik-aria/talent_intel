# Roster collection

Use this procedure to capture current board and senior-management lists and prepare proposals. It does not load PocketBase. Run commands from the repository root and supply the organisation configuration required by the selected helper.

## Source rules

- Use current official leadership pages for the current roster. Annual reports describe their reporting period.
- Read publication dates from the article body. Site headers can show today's date.
- Keep dated evidence for appointments, resignations and deaths.
- Keep the source date with quoted ages and tenures.
- A missing name requires review; it does not establish departure.
- Do not fill a vacant or unlisted seat from an older announcement.

## 0. Confirm the organisation

Check the organisation ID, legal name, operating status and official domain. Record renames, mergers and delistings with sources. Preserve the organisation ID when correcting a name. Resolve ambiguous entities before collecting their roster.

## 1. Find leadership pages

```powershell
python scripts/firecrawl_fetch.py map https://<company-site> --search "board of directors management"
```

Find both board and management pages. If the map is empty, check the group domain and official navigation. If no suitable page is found after about four attempts, record `NEEDS-REVIEW: no roster page found` and continue with another company.

## 2. Capture the pages

```powershell
python scripts/firecrawl_fetch.py scrape <board-page-url>
python scripts/firecrawl_fetch.py scrape <management-page-url>
```

The script requests a fresh capture and saves Markdown under `output/engine_cache/`. Check for missing sections, access blocks and unrelated text.

## 3. Check dated changes

Compare the roster with recent official announcements and reliable dated reports. Record discrepancies with source URLs and effective dates. An announced appointment is not current before its effective date.

The former news-sweep utility is not included in this package. Carry out this check separately; do not assume a news check ran as part of capture.

## 4. Prepare a roster file

Create one JSON file per organisation. Replace placeholders with sourced values.

```json
{
  "company": "<exact configured organisation name>",
  "as_at": "<capture date: YYYY-MM-DD>",
  "sources": ["https://<official-domain>/<leadership-page>"],
  "notes": "<dated discrepancies or unresolved questions>",
  "roster": [
    {
      "full_name": "<name without honorifics>",
      "honorifics": "<honorifics, or empty string>",
      "position": "<title as published>",
      "section": "board",
      "is_independent": null
    }
  ]
}
```

Use `board` or `management` for `section`. Set director independence only when the source establishes it; otherwise use `null`. Preserve patronymics such as bin, binti, a/l and a/p. Do not infer missing titles, dates or qualifications.

## 5. Generate proposals

```powershell
python scripts/agent_extract_helper.py roster <roster.json>
```

The helper writes under `output/proposals/`. Review updates, new-person candidates, possible departures and identity conflicts. A large departure count can indicate a wrong organisation match or incomplete capture.

Retain source URLs, capture dates, news notes and unresolved questions with the proposal. Confirm the helper's local inputs before running it on a new installation.

## Completion

Record each organisation's capture date, roster count, proposed changes and unresolved issues. Stop on provider quota errors. Hold unexplained large changes for review.

Do not automatically load, commit or push proposal files. Use the appropriate verified loading procedure described in [data pipeline](DATA_PIPELINE.md).

The API collectors also load this file as collection instructions. Preserve steps 0–4 and the roster field names when editing it. A blocking source or identity problem returns `company_status="needs_review"` with an empty roster through `finalize_roster`; it must not produce a guessed answer.
