# Using the app

These notes explain the pages and how the reports are calculated. The figures shown depend on the data available in PocketBase.

## Signing in

Sign-in uses PocketBase user accounts. There is no public sign-up. An admin adds people on the Users page. The session token stays in the browser, every data request carries it, and a page without a token sends you to the login page.

## Navigation

- **Left menu:** Talent Directory, Company Directory, Relationships, Pathways, Succession.
- **Top bar:** page title, the optional chat button and your account badge. The badge menu has your email, Data status, Sources, and Sign out.
- **No site-wide search.** Each page has its own: people by name, companies, a person in Relationships.
- **Column help:** the small â“˜ beside a heading explains that column. Clicking the heading still sorts.
- **Filters reset when you reopen the page.** Select them again for each visit.
- **Data status:** shows how complete the records are. *Completeness* is a grid of fields against groups (everyone, chairmen, C-suite, board members, career stages) showing the share of people with a real value. *Activity* is a calendar of the days records changed.

The chat button opens a side panel that embeds a separate chat assistant, if you run one. It is optional, and the address is set in `public/workspace.js`. Remove the button if you do not use it.

## Talent Directory

Every person in the database.

- The list loads 500 at a time and is saved in the browser. On the next visit the page checks a change signature and reuses the saved copy if nothing changed.
- The stats line shows total people, organisations with talent, average experience and average age. Averages ignore people recorded as 0, because 0 means unknown.
- Chips filter by stage (Pinnacle, Portfolio, Senior Executive, Executive) and by suitability (Chairman, C-Suite, NE Director, Board Member).
- **More filters** adds organisation, photo, LinkedIn, experience, current role, gender and risk profile.
- **Shortlists** are saved in your browser only. They are not shared between people or devices.
- **Order:** fuller records come first (high data quality, then medium, low, and records with only a name and roles). Inside a tier it is A to Z by name, ignoring titles like "Dato'". Click a heading to sort by it. 25 rows a page.

## Company Directory

The organisations you track.

- **Total talents** counts people with a *current* role there, each once.
- **Board, Management, Other** split those people by role. A person who is both director and CEO of the same company is one person but appears in both columns.
- Every count links to the Talent Directory, filtered to exactly those people, matched by organisation id.
- Sectors are grouped into 12 families for display. The recorded sector shows on hover and the record is not changed.
- Industries are not stored on organisations. Each company shows the industry most often written on its people's records.
- Opens sorted by Total talents, highest first.

## Profile

One person.

- Top: name, current position, a line of facts (age, gender, nationality, stage, location), availability and suitability.
- Stats strip: counted from the role list, so it always agrees with it. Unknown figures are left out, not shown as 0.
- Current roles come first, with the start year and a **Source** link to the page the role was read from. Past roles follow.
- Background cards appear only when there is something to show. "Not available" counts as empty.
- A verified date of birth, when there is one, is shown with its source and replaces the estimated age. Partial birthdays and ages worked backward from a birth year are never used.
- The top bar shows the record's data quality.

## Relationships

Who is connected to whom.

The network is built from role histories. Two people are linked when they:

| Link | Meaning | Confidence |
|---|---|---|
| Co-director | sit together on two or more boards | 0.95 |
| Board interlock | both hold board roles at one organisation | 0.9 with overlapping years, 0.7 without |
| Same organisation | at the same organisation at the same time | 0.85 |
| Shared employer | same organisation, no confirmed overlap | 0.6 |
| Shared education | same university | 0.55 |

The page uses links at 0.7 or above by default.

The full network is large (tens of megabytes at scale), so the page opens empty and downloads it once, the first time you search, pick a shortcut or open an insight. From a profile, the link loads a small per-person file instead.

You can find a person's network, use shortcuts (most connected, a sector, co-directors only), filter by confidence, and find the shortest chain of shared boards or careers between two people.

## Pathways

**Leader finder** shows leaders whose record shows a move, with how far their network reaches.

| Flag | Rule |
|---|---|
| Climbing | The current role is higher on the executive ladder than the one before it and started in the last two years, or is recorded as a promotion. Moves into non-executive seats do not count. |
| Recent move | The current role started in the last two years. |
| Changed sector | The latest move crossed sectors. |
| Executive to board | 55 or older, no executive role now, an executive role that ended in the last four years, and at least one current board seat. |
| Adding boards | Two or more board seats started in the last two years. |
| Nearing exit | Holds a chairman or CEO seat and is at high retirement risk. |
| Between roles | No current role, and the last one ended in the last two years. |

A flag means the record shows a move. It says nothing about what the person intends.

**Reach** is how many people someone is linked to at confidence 0.7 or higher. Wide is the top quarter, medium the middle, narrow the rest.

Only people whose current role has a start year can be placed in time, so this shows part of the people in motion. Coverage grows as dates are filled in.

**Routes to the top** looks at people who reached Group CEO or Chairman. For each one it finds the earliest dated role that matches, then looks at what came before.
- Division heads, business-unit heads, co-, acting and interim holders and committee chairs do not count as top seats.
- A person whose target role has no date is left out, because what came before cannot be known.
- It reports feeder organisations (merged under one name), stepping-stone roles, sector of origin, median years to reach the seat, and example paths.

## Succession

Who could take over key seats: chairman, Group CEO and non-executive directors.

- Each chairman or CEO seat has one holder. If several are recorded, the most recently appointed is kept and the rest go on a review list.
- Unit heads, co- and acting titles, and seats that go with another office are not treated as succession seats.

Retirement risk comes from age and years in the seat:

| Age | Risk |
|---|---|
| 64 or older | High |
| 58 to 63 | Medium, or High after 10+ years in the seat |
| under 58 | Low, or Medium at 56+ with 12+ years in the seat |
| not recorded | Unknown |

Candidates are scored on industry experience (the largest part), fit for the role, whether they are already inside the organisation, availability, experience, board breadth and career stage. Points come off for risk flags and for age outside the range for that role (chairman 48 to 69, CEO 42 to 60, board 45 to 67). A candidate must be younger than the person in the seat.

Readiness: *Ready-now* needs a known, age-appropriate profile with a real tie to the role. *1 to 2 years* and *3 to 5 years* are emerging.

**Succession radar** asks a different question: who is closely tied to a company's leaders from the outside? It ranks people by the strength of their links to the current leaders.

Both views are indicative. They do not replace a proper review.

## Keeping data current

The monthly scan, the report job and the research steps are covered in [DATA_PIPELINE.md](DATA_PIPELINE.md). Supported workflows capture sources, verify changes, load eligible records and rebuild reports.

## Known limits

- Many records hold only a name and roles. They sort last and say so.
- Age is often unknown, and retirement risk depends on it.
- Organisation ids can be missing on older roles, so some matching falls back to the organisation name.
- Some seats have more than one recorded holder, and some people appear under two spellings. The reports keep one holder and list the rest for review.
- Shortlists live in one browser.

## External services and media

The chat backend and its access configuration are supplied separately. The Guide and landing pages may reference narration or video files outside this source package; confirm those assets before deployment.
