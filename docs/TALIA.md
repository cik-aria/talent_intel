# TALIA

TALIA stands for Talent Analytics and Leadership Intelligence Assistant. She is a chat assistant that answers questions about the people and organisations in the Talent Intel database, in English or Malay.

TALIA is **not part of this repository**. This repo holds the app and the database rules she talks to. Her chat service, prompts and hosting are a separate deployment. This page describes what she does, what she can and cannot touch, and where she connects to the code that is here, so that someone building a similar assistant, or replacing her, has a clear specification.

Items marked `[TO CONFIRM: ...]` are decisions or facts the owner has not yet put in writing.

## What she is

| | |
|---|---|
| Purpose | Answer board, senior management and career questions from the database, with a source behind every fact |
| Users | Board and HR users who already have an app login |
| Languages | English and Malay |
| Channels | A web chat, which the app embeds as a side panel, and a messaging channel |
| Model and runtime | `[TO CONFIRM: model, agent framework and whether to name them publicly]` |
| Hosting | A separate server from the app and the database. `[TO CONFIRM: provider and region, if they should be public]` |
| Access | Her own sign-in, with an allow-list that is separate from the app's. A person can be in one and not the other |

## What she can do

She reads from the people and organisations data through a small set of tools. The names below are the ones used in the operating documents.

| Tool | What it does |
|---|---|
| `talent_search` | Ranked search for people by name, organisation or role. Results carry flags for bank conflict and independence |
| `talent_get` | Returns one person's full record and role history |
| `talent_role_filter` | Lists everyone who holds a role, by title and year, with optional organisation type (for example a government-linked company) and an age range |

Behaviour rules she follows:

- **Database first.** She answers from the database by default and does not answer who-is questions from memory.
- **Research mode.** When a user turns it on, she can also search the web. Web facts are labelled as such and cited with their source. They are never blended into database facts.
- **Numbers first.** When she counts people she gives the count, how many have a known age, and how many have none on record. Age is often missing, so this matters.
- **Long lists go to a sheet.** More than about ten rows are written to a spreadsheet, and the chat gets a short summary and the link.
- **Answers are leads, not decisions.** A person should verify a record before anyone is approached about a role.
- **Links.** Every person she names links to their profile in the app.

## What she cannot do

She is read-only. She holds no credentials that can write to the database, and she cannot approve, propose or sync changes. This was a deliberate change: an earlier version of the agent could stage proposals, and that ability was removed.

If a user tells her a record looks wrong, or she notices a problem herself, she writes a row to a **Talent Data Issue Log** spreadsheet instead. The row starts as open.

## How a correction travels

1. A user tells TALIA that something looks wrong, or she notices it.
2. She logs it in the issue log.
3. The next monthly scan re-checks every flagged record against its official sources and the latest annual report.
4. If the record is wrong, the correction goes through the normal reviewed load. See [Data pipeline](DATA_PIPELINE.md) and [Verification](VERIFICATION.md).
5. When the database shows the fix, the log row is set to Fixed. If the record was right, the row is closed as no change needed.

Records never change by hand and never change because of something TALIA says.

## How the app connects to her

All of it is in `public/workspace.js`:

- An **Ask TALIA** button sits in the top bar of each page. Its wording and starter question follow the page. For example the directory offers "Find executives who ", a profile asks about that person, and the company page asks about ticked companies.
- The button opens a side panel holding an iframe of TALIA's web chat, loaded in embed mode.
- The app and the chat talk only through `postMessage`. TALIA sends `talia:ready` when she has loaded, and the app sends `talia:prefill` with the starter question. The app checks the sender's origin before accepting a message and sends only to the configured address.
- The starter question is filled in but **never sent for the user**.
- If TALIA has not reported ready within six seconds, the panel shows a sign-in prompt. This usually means the user has not signed in to her service in this browser.
- A conversation begun in the panel is new. It does not continue chats the person had in the full web chat.

The address of her chat service is the `TALIA_URL` constant at the top of that block. In this repository it is a placeholder, `https://chat.example.com`. Replace it, and make sure the Content Security Policy in `public/_headers` allows that address in `frame-src`.

## What she needs from the data side

If you rebuild the assistant, give it:

- A way to read the people and organisations collections. An authenticated read-only account is enough. Use a PocketBase user with a non-admin role, not a superuser.
- A copy of the people collection if you want fast answers. The reference deployment keeps a local copy, checks it against the database every minute and reconciles it every 30 minutes.
- Somewhere to write the issue log, with no write path to the database.

The people fields and what each means are in [Architecture](ARCHITECTURE.md). The fields that changes may touch are in the `EDITABLE_FIELDS` list in `scripts/talent_agent.py`.

## Failure behaviour worth keeping

- If the database cannot be reached, say so. Do not answer from memory.
- If a search returns nothing, say so, rather than offering the nearest name.
- Never tell a user a record was updated. She cannot update records.

## Open items

- `[TO CONFIRM: system prompt, to be published or kept private]`
- `[TO CONFIRM: model, framework and hosting]`
- `[TO CONFIRM: who maintains TALIA and the issue log after any move to another platform]`
- `[TO CONFIRM: whether usage or prompts are logged, where, and for how long]`
