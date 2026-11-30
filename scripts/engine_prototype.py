"""Find annual reports, extract leadership profiles and prepare proposals.

Report discovery checks the registry before searching. Downloads validate
PDF content and cache integrity. Extraction uses selected PDF pages, then
compares results with the configured local records. --push stages proposals
in PocketBase; it does not approve them. Run --help for operating options."""

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

import requests

TODAY = date.today()   # plain script, not a Workflow -- fine to call at runtime

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass

ROOT      = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / "output" / "engine_cache"
CACHE_DIR.mkdir(parents=True, exist_ok=True)
ROSTER_CSV = Path(r"D:\git\Co_Work\company_chairman_ceo_list.csv")

REGISTRY_PATH = ROOT / "config" / "report_registry.json"   # versioned, hand-fixable
PROPOSALS_DIR = ROOT / "output" / "proposals"
SNAPSHOT_DIR = ROOT / "var" / "ingestion"  # shared content-addressed store (see talent_ingest.artifacts)

sys.path.insert(0, str(ROOT))
from talent_ingest.artifacts import (  # noqa: E402 (path must be set up first)
    find_reusable_extraction, record_extraction_attempt, save_snapshot,
    unchanged_since_last_fetch, utc_now,
)

MODEL = "claude-haiku-4-5"   # cheap extraction tier -- $1/$5 per MTok
HAIKU_IN, HAIKU_OUT = 1.00, 5.00   # USD per MTok
USD_TO_MYR = 4.45

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}

# REGISTRY
#
# company -> {url, report_year, located, method}. An annual report changes
# ONCE A YEAR, so re-running web_search every pass (avg 9.3 searches/company
# measured on the first real batch) is paying to re-answer a solved question.
# Successes only -- failures always retry, so adding a new fallback (e.g. a
# browser harvest) automatically re-attempts the companies that need it.
# Versioned in config/ so hand-added URLs survive and travel with the repo.

def registry_load() -> dict:
    if REGISTRY_PATH.exists():
        try:
            return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"  [registry] unreadable ({e}) -- treating as empty")
    return {}


def registry_get(company: str) -> dict | None:
    """Return the cached entry if it's still fresh enough to skip LOCATE.
    Fresh = report_year within STALE_YEARS_WARN of today. A stale entry is
    returned as None so LOCATE runs again (and overwrites it on success)."""
    entry = registry_load().get(company)
    if not entry:
        return None
    year = entry.get("report_year") or 0
    if year and TODAY.year - year < STALE_YEARS_WARN:
        return entry
    print(f"  [registry] entry for {company!r} is stale (report_year={year}) -- re-locating")
    return None


def registry_put(company: str, url: str, report_year: int, method: str = "web_search"):
    reg = registry_load()
    reg[company] = {
        "url": url,
        "report_year": report_year or None,
        "located": TODAY.isoformat(),
        "method": method,
    }
    REGISTRY_PATH.parent.mkdir(parents=True, exist_ok=True)
    REGISTRY_PATH.write_text(
        json.dumps(reg, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8")


# LOCATE
#
# Investigated and rejected as free/scrapeable LOCATE sources:
#   - bursamalaysia.com          -- Cloudflare bot-challenge page, no plain HTTP access
#   - klsescreener announcements -- per-stock filter is AJAX/JS-driven, not a GET param;
#                                    /v2/stocks/view/<TICKER> returns an empty body to
#                                    a plain `requests` client (needs a real browser)
#   - ddgs free text search      -- proven unreliable: returned Revenue Group's AR
#                                    when searching for MyEG (wrong company, silently)
#
# LOCATE therefore uses Claude's server-side web_search tool. It costs money
# (~$10/1k searches) but was the only approach in this investigation that
# reliably found the CORRECT company's CURRENT annual report -- verified
# against MyEG, then against two companies never touched by this script.

WEB_SEARCH_MODEL = "claude-haiku-4-5"
SEARCH_COST_USD_PER_1K = 10.0   # flat infra fee, on top of token cost

_search_call_count = 0   # accumulated across a run, for the final bill


STALE_YEARS_WARN = 2   # a report whose implied year is this many years behind
                       # the current one gets a loud warning (still usable --
                       # some smaller companies genuinely file late/annually
                       # with a lag -- but the human should know)


def _validate_pdf_url(url: str) -> tuple[bool, str]:
    """GET (not HEAD -- some hosts misreport HEAD) and confirm it's really a
    sizeable PDF. Returns (ok, detail-for-logging)."""
    try:
        r = requests.get(url, headers=UA, timeout=20, stream=True)
        chunk = next(r.iter_content(2048), b"")
        ctype = r.headers.get("Content-Type", "")
        is_pdf = chunk.startswith(b"%PDF") or "pdf" in ctype.lower()
        clen = int(r.headers.get("Content-Length", 0) or 0)
        r.close()
        if r.status_code == 200 and is_pdf and clen > 50_000:
            return True, f"{clen/1e6:.1f} MB"
        return False, f"status={r.status_code} ctype={ctype} len={clen} pdf_magic={chunk[:4]!r}"
    except Exception as e:
        return False, str(e)


def _freshness_year(url: str) -> int:
    """Estimate the report year from URL dates for candidate ranking.
    
    The result is a ranking hint, not a verified publication date."""
    years = [int(y) for y in re.findall(r"20\d{2}", url)]
    plausible = [y for y in years if 2015 <= y <= TODAY.year + 1]
    return max(plausible) if plausible else 0


def locate_annual_report(company: str, hint: str = "", exclude_urls: tuple = (),
                         use_registry: bool = True) -> str | None:
    """Single-URL convenience wrapper around locate_candidates()."""
    cands = locate_candidates(company, hint, exclude_urls, use_registry)
    return cands[0] if cands else None


def locate_candidates(company: str, hint: str = "", exclude_urls: tuple = (),
                      use_registry: bool = True) -> list[str]:
    """Ask Claude (web_search ONLY) for several candidate PDF URLs, validate
    each ourselves with a plain GET, and return ALL valid ones sorted
    freshest-first (not the model's own ranking -- that is about confidence
    the URL is real, not about recency, and a confidently-real stale PDF is
    still the wrong answer for a "who currently holds this role" database).

    Returning the whole list matters: the freshest candidate is sometimes a
    notice attachment or the wrong volume that extracts 0 directors while
    candidate #2 is the real AR (observed: Protasco's moomoo newsfile PDF
    outranked its actual chartnexus AR on URL year; G Capital's part-2
    financials volume outranked part-1). The pipeline walks the list.

    Checks the report registry first (unless use_registry=False or this is a
    hinted retry) -- a fresh cached URL whose PDF is already on disk, or that
    still validates live, costs zero searches.

    hint: extra instruction for a retry pass, e.g. asking for the specific
    VOLUME of a multi-part filing that contains the director profiles.
    exclude_urls: URLs already tried and found unusable this run.

    web_fetch was tried and dropped: when it fetches a PDF it embeds the
    WHOLE document to "verify" it, and real annual reports routinely exceed
    Claude's 100-page document-ingestion cap -- this is a hard 400, not a
    graceful degrade (observed: Nestle Malaysia's AR). Even capping
    max_content_tokens doesn't help; the page-count limit applies regardless.
    So verification is entirely client-side, and web_search is asked for a
    ranked LIST (not one guess) since a single candidate can be a dead/
    hallucinated filename (observed: IJM's first guess 404'd)."""
    global _search_call_count

    # A STALE registry entry is not discarded -- it becomes the last-resort
    # candidate. For companies whose latest available report genuinely IS
    # ~2 years old (non-Dec fiscal year-ends, late filers: G Capital, Axis,
    # Cuscapi), throwing the verified URL away forced a full re-search AND
    # re-extraction on EVERY run, with web_search sometimes finding nothing
    # at all (observed: Axis re-run failed where the registry URL worked).
    stale_fallback = None
    if use_registry and not hint:
        entry = registry_load().get(company)
        if entry and entry.get("url") and entry["url"] not in exclude_urls:
            url = entry["url"]
            year = entry.get("report_year") or 0
            is_fresh = year and TODAY.year - year < STALE_YEARS_WARN
            # zero-cost if the PDF is already in the disk cache; otherwise one
            # cheap GET to confirm the URL didn't rot since we recorded it
            import hashlib
            cached = CACHE_DIR / f"{hashlib.sha1(url.encode()).hexdigest()[:16]}.pdf"
            usable = (cached.exists() and cached.stat().st_size > 10000) \
                     or _validate_pdf_url(url)[0]
            if usable and is_fresh:
                print(f"  [locate] registry hit (report_year={year}): {url[:90]}")
                return [url]
            if usable:
                print(f"  [locate] registry entry is stale (report_year={year}) -- "
                      f"searching for something fresher, keeping it as fallback")
                stale_fallback = url
            else:
                print(f"  [locate] registry URL rotted -- re-locating")

    import anthropic
    client = anthropic.Anthropic()

    prompt = (
        f"Today's date is {TODAY.isoformat()}. Find the direct PDF download "
        f"URL for the MOST RECENT audited annual report of \"{company}\", a "
        f"company listed on Bursa Malaysia -- i.e. the annual report covering "
        f"its most recently completed financial year as of today, NOT an "
        f"older report you may recall from training. Malaysian listed "
        f"companies typically file within ~4-6 months of financial year-end, "
        f"so as of today the most recent filing is likely from the last "
        f"12-18 months -- treat anything older as probably outdated and keep "
        f"searching for a newer one before answering. "
        f"STRONGLY PREFER insage.com.my (BursaNews/Attachment or interactiveAR "
        f"mirror), klsescreener.com, or a Bursa Malaysia announcement attachment "
        f"link -- these host the same filing without corporate bot-protection. "
        f"Only use the company's own corporate website as a last resort, since "
        f"many corporate sites block automated downloads. List your TOP 3 "
        f"candidate PDF URLs, ranked most-likely-correct-AND-recent first, one "
        f"per line, with nothing else on each line -- no markdown, no "
        f"numbering, no commentary. If you are not confident about the exact "
        f"filename, prefer a source you saw as a clickable/verified link in "
        f"the search results over a guessed pattern."
    )
    if hint:
        prompt += f"\nIMPORTANT additional requirement: {hint}"
    if exclude_urls:
        prompt += ("\nDo NOT return any of these URLs (already tried, unusable):\n"
                   + "\n".join(exclude_urls))
    resp = client.messages.create(
        model=WEB_SEARCH_MODEL,
        max_tokens=1024,
        tools=[{"type": "web_search_20260209", "name": "web_search", "allowed_callers": ["direct"]}],
        messages=[{"role": "user", "content": prompt}],
    )
    _search_call_count += sum(
        1 for b in resp.content if b.type == "server_tool_use" and b.name == "web_search"
    )
    text = "\n".join(b.text for b in resp.content if b.type == "text")
    urls = re.findall(r"https?://\S+?\.pdf\b", text, re.I)
    if not urls:
        print(f"  [locate] Claude found no PDF URL. Raw reply: {text[:200]!r}")
        if stale_fallback:
            print(f"  [locate] falling back to stale registry URL")
            return [stale_fallback]
        return []

    valid = []
    for url in dict.fromkeys(u.rstrip(").,;\"'") for u in urls):  # dedupe, keep order
        if url in exclude_urls:
            continue
        ok, detail = _validate_pdf_url(url)
        if ok:
            year = _freshness_year(url)
            print(f"  [locate] validated PDF (year~{year or '?'}): {url[:100]} ({detail})")
            valid.append((year, url))
        else:
            print(f"  [locate] rejected candidate ({detail}): {url[:100]}")

    if not valid:
        if stale_fallback:
            print(f"  [locate] no fresh candidate validated -- falling back to "
                  f"stale registry URL")
            return [stale_fallback]
        return []

    valid.sort(key=lambda t: t[0], reverse=True)   # freshest first
    best_year = valid[0][0]
    if best_year and TODAY.year - best_year >= STALE_YEARS_WARN:
        print(f"  [locate] !! WARNING: freshest valid candidate looks ~{TODAY.year - best_year} "
              f"years old (year~{best_year}) -- may be outdated, verify manually")
    # NOTE: deliberately NOT written to the registry here. The registry must
    # hold the URL that actually YIELDED DIRECTORS -- caching a merely-valid
    # PDF would poison future runs in the multi-volume case (part 1 validates
    # fine but contains no profiles). The pipeline calls registry_put() after
    # a successful extraction instead.
    out = [u for _y, u in valid]
    if stale_fallback and stale_fallback not in out:
        out.append(stale_fallback)   # verified once, worth one more try after
                                     # every fresh candidate has failed
    return out


def locate_annual_report_ddg(company: str) -> str | None:
    """Free DDG text search fallback -- kept for comparison/offline use only.
    Proven unreliable (see rejection note above); do not use for a real run."""
    from ddgs import DDGS
    queries = [
        f'{company} annual report 2024 pdf "profile of directors"',
        f"{company} annual report 2024 filetype:pdf",
        f"{company} annual report pdf",
    ]
    # tokens that must appear in the URL or title so we don't grab
    # a DIFFERENT company's annual report (real failure mode: searching MyEG
    # returned Revenue Group's AR, scored high for being an insage PDF)
    stop = {"berhad", "bhd", "services", "group", "holdings", "sdn", "the"}
    tokens = [w.lower() for w in re.findall(r"[A-Za-z]+", company)
              if len(w) > 2 and w.lower() not in stop]
    candidates = []
    with DDGS() as ddg:
        for q in queries:
            try:
                for r in ddg.text(q, max_results=10):
                    url = r.get("href") or r.get("url") or ""
                    title = (r.get("title") or "").lower()
                    if ".pdf" not in url.lower():
                        continue
                    hay = url.lower() + " " + title
                    if not any(t in hay for t in tokens):
                        continue  # must actually be THIS company's document
                    score = 0
                    if "annual" in hay: score += 2
                    if "ar20" in url.lower() or "2024" in hay or "2025" in hay: score += 1
                    if any(h in url.lower() for h in ("insage", "bursa", "listedcompany")):
                        score += 2
                    candidates.append((score, url))
            except Exception as e:
                print(f"  [locate] search error on '{q[:40]}...': {e}")
        if candidates:
            candidates.sort(reverse=True)
            print("  [locate] candidates:")
            for s, u in candidates[:5]:
                print(f"    ({s}) {u[:110]}")
            return candidates[0][1]
    return None


# FETCH

def fetch_pdf(url: str) -> Path:
    """Download a PDF using a URL-keyed cache.
    
    Cached bytes must match their SHA-256 sidecar. Missing or invalid sidecars
    force another download. This detects local corruption; a changed remote
    document at the same URL is detected only by fetching it again."""
    import hashlib
    key = hashlib.sha1(url.encode()).hexdigest()[:16]
    path = CACHE_DIR / f"{key}.pdf"
    hash_path = CACHE_DIR / f"{key}.sha256"
    if path.exists() and path.stat().st_size > 10000 and hash_path.exists():
        if hashlib.sha256(path.read_bytes()).hexdigest() == hash_path.read_text(encoding="utf-8").strip():
            print(f"  [fetch] cache hit: {path.name} ({path.stat().st_size/1e6:.1f} MB)")
            return path
        print(f"  [fetch] cached file failed hash verification -- re-downloading: {path.name}")
    print(f"  [fetch] downloading {url[:100]}...")
    r = requests.get(url, headers=UA, timeout=120)
    r.raise_for_status()
    path.write_bytes(r.content)
    hash_path.write_text(hashlib.sha256(r.content).hexdigest(), encoding="utf-8")
    print(f"  [fetch] saved {path.name} ({len(r.content)/1e6:.1f} MB)")
    return path


DIRECTOR_HINTS = re.compile(
    r"\baged?\s+\d{2}\b|\bage\s*:|\bappoint(?:ed|ment)\b|\bdirectorship|\bqualification", re.I)
HEADER_PAT = re.compile(
    r"(board\s+of\s+directors|key\s+senior\s+management|directors)[’']?s?\s+profile"
    r"|profile\s+of\s+(the\s+)?(board\s+of\s+)?directors", re.I)

MAX_DOC_PAGES = 95   # Claude's PDF document-block ingestion caps at 100


def find_section_page_range(pages: list[str], buffer: int = 3) -> list[int]:
    """Cheap, GENEROUS page-range picker. Deliberately not precise -- Claude
    reads the actual sliced PDF pages natively (see extract_with_pdf), so
    the only job here is to bracket the right region without missing pages,
    not to hand-pick exactly which ones matter.

    Replaces a prior per-page regex/text-extraction pipeline that (a) mangled
    ligatures/formatting via pypdf's text extraction and (b) missed real
    content on reports where the section heading appears on only ONE page
    and subsequent bio pages don't repeat it (observed: Sarawak Oil Palms --
    the old code grabbed 1 of 12 real director pages)."""
    header_hits = [i for i, t in enumerate(pages) if HEADER_PAT.search(t[:400])]
    hint_counts = [len(DIRECTOR_HINTS.findall(t)) for t in pages]
    hint_hits = [i for i, c in enumerate(hint_counts) if c >= 2]

    anchors = sorted(set(header_hits) | set(hint_hits))
    if not anchors:
        return []

    # cluster into runs, allowing small gaps (e.g. a photo-only page with 0 hints)
    runs, run = [], [anchors[0]]
    for idx in anchors[1:]:
        if idx - run[-1] <= buffer + 1:
            run.append(idx)
        else:
            runs.append(run)
            run = [idx]
    runs.append(run)
    # drop single-page stray hits unless they're a real header match
    runs = [r for r in runs if len(r) >= 2 or r[0] in header_hits]
    if not runs:
        runs = [[anchors[0]]]

    lo = max(0, min(r[0] for r in runs) - buffer)
    hi = min(len(pages) - 1, max(r[-1] for r in runs) + buffer)

    if hi - lo + 1 > MAX_DOC_PAGES:
        # bracket is unexpectedly huge (false-positive hints scattered across
        # the whole doc) -- keep only the single densest run, tightly bounded
        best_run = max(runs, key=lambda r: sum(hint_counts[i] for i in r))
        lo = max(0, best_run[0] - buffer)
        hi = min(len(pages) - 1, best_run[-1] + buffer, lo + MAX_DOC_PAGES - 1)

    return list(range(lo, hi + 1))


OUTLINE_PAT = re.compile(
    r"profile\s+of\s+(the\s+)?(board\s+of\s+)?directors"
    r"|(board\s+of\s+)?directors[’']?s?\s+profile"
    r"|board\s+of\s+directors\b"
    r"|key\s+senior\s+management", re.I)


def find_section_from_outline(reader) -> list[int]:
    """Try the PDF's own table-of-contents bookmarks first. Professionally
    produced annual reports usually have an outline entry literally named
    'Profile of the Board of Directors' -- an exact, zero-cost answer that
    beats regex-hint clustering whenever it exists. Section end = the next
    bookmark at the same or shallower depth. Returns [] if no outline or
    no matching entry (caller falls back to find_section_page_range)."""
    flat = []   # (page_index, depth, title)

    def walk(items, depth=0):
        for item in items:
            if isinstance(item, list):
                walk(item, depth + 1)
                continue
            try:
                page = reader.get_destination_page_number(item)
                if page is not None:   # dead/unresolvable bookmark targets
                    flat.append((page, depth, str(getattr(item, "title", "") or "")))
            except Exception:
                continue

    try:
        walk(reader.outline or [])
    except Exception:
        return []
    if not flat:
        return []
    flat.sort(key=lambda t: t[0])

    n_pages = len(reader.pages)
    ranges = []
    for i, (page, depth, title) in enumerate(flat):
        if not OUTLINE_PAT.search(title):
            continue
        end = n_pages - 1
        for p2, d2, _ in flat[i + 1:]:
            if d2 <= depth and p2 > page:
                end = p2 - 1
                break
        # bookmarks can point a page early/late; pad by 2 both ways
        lo, hi = max(0, page - 2), min(n_pages - 1, end + 2)
        if hi - lo + 1 <= MAX_DOC_PAGES:
            ranges.append((lo, hi, title.strip()))

    if not ranges:
        return []
    lo = min(r[0] for r in ranges)
    hi = max(r[1] for r in ranges)
    if hi - lo + 1 > MAX_DOC_PAGES:   # matched sections far apart -- keep the first
        lo, hi = ranges[0][0], ranges[0][1]
    print(f"  [fetch] outline match: {', '.join(r[2] for r in ranges)!r}")
    return list(range(lo, hi + 1))


def find_director_pages(reader, pages: list[str]) -> list[int]:
    """Single entry point for section finding: outline/bookmarks first (exact,
    free), regex-hint clustering as fallback. Also warns explicitly when the
    PDF has no extractable text at all (scanned/image-only) -- in that case
    the regex fallback is blind and a [] result means 'cannot see', not
    'section absent'."""
    total_text = sum(len(t) for t in pages)
    if total_text < 200 * max(1, len(pages)) // 10:   # <~20 chars/page avg
        print(f"  [fetch] !! WARNING: near-zero extractable text "
              f"({total_text} chars over {len(pages)} pages) -- likely a "
              f"scanned/image PDF; text-based section finding is blind here")
    section = find_section_from_outline(reader)
    if section:
        return section
    return find_section_page_range(pages)


def slice_pdf(pdf_path: Path, page_indices: list[int]) -> bytes:
    """Cut the given 0-based page indices into a new small PDF (real pages,
    not extracted text) so Claude can read the actual layout natively --
    tables, multi-column bios, and photo-caption pairs all survive this,
    unlike pypdf's extract_text()."""
    from pypdf import PdfReader, PdfWriter
    import io
    reader = PdfReader(str(pdf_path))
    writer = PdfWriter()
    for i in page_indices:
        writer.add_page(reader.pages[i])
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


# EXTRACT

DIRECTORS_SCHEMA = {
    "type": "object",
    "properties": {
        "directors": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "full_name":   {"type": "string", "description": "Name without honorifics"},
                    "honorifics":  {"type": "string", "description": "e.g. Tan Sri, Dato', Dr. Empty if none."},
                    "age":         {"type": ["integer", "null"]},
                    "gender":      {"type": ["string", "null"], "description": "Male or Female if determinable from the text, else null"},
                    "nationality": {"type": ["string", "null"]},
                    "position":    {"type": "string", "description": "Role on this board, e.g. Chairman, Group Managing Director, Independent Non-Executive Director"},
                    "is_independent": {"type": ["boolean", "null"]},
                    "is_executive":   {"type": ["boolean", "null"]},
                    "date_appointed": {"type": ["string", "null"], "description": "As stated, e.g. '12 June 2018'"},
                    "qualifications": {"type": "array", "items": {"type": "string"}},
                    "other_listed_directorships": {
                        "type": "array", "items": {"type": "string"},
                        "description": "Other public/listed companies where this person holds directorships, as enumerated in the profile"
                    },
                    "evidence": {"type": "string", "description": "Short verbatim quote from the text supporting the position/age"},
                },
                "required": ["full_name", "honorifics", "age", "gender", "nationality",
                             "position", "is_independent", "is_executive", "date_appointed",
                             "qualifications", "other_listed_directorships", "evidence"],
                "additionalProperties": False,
            },
        },
        "document_year": {"type": ["string", "null"], "description": "Annual report year if identifiable"},
    },
    "required": ["directors", "document_year"],
    "additionalProperties": False,
}


def extract_with_pdf(pdf_bytes: bytes, company: str, page_range_label: str):
    """Send the sliced PDF pages as a native document block -- Claude reads
    the real layout (tables, multi-column bios, photo-caption pairs) instead
    of pypdf's lossy extract_text() output (observed mangling ligatures/
    quotes on MyEG's report: 'BOARD OF DIRECTORS'S PROFILE' garbled)."""
    import anthropic, base64
    client = anthropic.Anthropic()
    b64 = base64.standard_b64encode(pdf_bytes).decode()

    prompt = (
        f"These pages are from the annual report of {company} (a Malaysian "
        f"listed company), sliced from around its director/senior-management "
        f"profile section (report pages {page_range_label}). Extract EVERY "
        f"director AND key senior management member profiled on these pages.\n"
        f"Rules:\n"
        f"- Use ONLY what the document states. If a field is not stated, use "
        f"null (or empty list) -- never guess.\n"
        f"- 'other_listed_directorships' = other public/listed companies named "
        f"in the person's profile as current directorships (exclude "
        f"{company} itself).\n"
        f"- If these pages do NOT actually contain director/management "
        f"profiles (e.g. this is the wrong section or a different report "
        f"volume), return an empty directors list -- do not fabricate."
    )

    resp = client.messages.create(
        model=MODEL,
        max_tokens=16000,
        output_config={"format": {"type": "json_schema", "schema": DIRECTORS_SCHEMA}},
        messages=[{
            "role": "user",
            "content": [
                {"type": "document",
                 "source": {"type": "base64", "media_type": "application/pdf", "data": b64}},
                {"type": "text", "text": prompt},
            ],
        }],
    )
    text = next(b.text for b in resp.content if b.type == "text")
    data = json.loads(text)
    return data, resp.usage


# VERIFY

def norm_name(n):
    """Also strips Malay patronymic particles (bin/binti) -- 'Rozalila Binti
    Abdul Rahman' (live site) vs 'Rozalila Abdul Rahman' (DB) is the same
    person and must normalize identically, or every roster diff shows the
    same people as both a new hire and a departure (observed: Affin Bank,
    12 of 26 people were this exact false-positive pair)."""
    n = re.sub(r"\b(tan sri|dato' sri|dato sri|datuk seri|datuk|dato'|dato|datin|tun|dr\.?|ir\.?|ts\.?|prof\.?|haji|hajjah)\b",
               "", (n or "").lower())
    n = re.sub(r"[^a-z ]", "", n)
    n = re.sub(r"\b(bin|binti|bt|bte)\b", "", n)
    return re.sub(r"\s+", " ", n).strip()


_ORG_SUFFIXES = {"berhad", "bhd", "sdn", "group", "holdings", "corporation",
                 "international", "incorporated", "inc", "co", "company"}


def _norm_org(company: str) -> str:
    """Canonical form of an org name for EXACT comparison -- lowercased,
    punctuation and corporate suffixes (Berhad/Bhd/Group/Holdings/...)
    stripped, whitespace collapsed.

    Exact match on this, never substring/prefix. Prefix matching silently
    conflates sibling entities in a corporate family: the earlier two-word
    token reduced both 'Sime Darby Property Berhad' and 'Sime Darby Berhad'
    to 'sime darby', so diffing Sime Darby Property pulled in the whole
    parent-company board and flagged 26 possible departures where 3 were
    real (observed 2026-07-29). Malaysian GLC families -- SD Guthrie/Sime
    Darby, UEM Sunrise/UEM Edgenta, Affin Bank/Affin Hwang, Maybank/Maybank
    IB -- make this the norm, not the exception."""
    n = re.sub(r"[^a-z0-9 ]", " ", (company or "").lower())
    return " ".join(w for w in n.split() if w not in _ORG_SUFFIXES)


def _org_is_same(company: str, person: dict, org_id: str = "") -> bool:
    """Is this person's PRIMARY org the given company?

    Prefers org_id (authoritative) when both sides carry one; falls back to
    exact normalized-name match otherwise. org_id is only ~74% populated on
    person records, so the name path can't be dropped."""
    pid = (person.get("current_primary_org_id") or "").strip()
    if org_id and pid:
        return pid == org_id
    target = _norm_org(company)
    return bool(target) and _norm_org(person.get("current_primary_org")) == target


_ALL_PEOPLE_CACHE = None


def _all_people() -> list:
    """Read canonical PocketBase profiles once per ETL run; never local files."""
    global _ALL_PEOPLE_CACHE
    if _ALL_PEOPLE_CACHE is None:
        from lib.pb_reader import fetch_all_people
        _ALL_PEOPLE_CACHE = list(fetch_all_people().items())
    return _ALL_PEOPLE_CACHE


def _our_people_at(company: str, org_id: str = "") -> dict:
    """{normalized_name: (slug, person_dict)} for everyone whose primary org
    matches this company."""
    return {norm_name(p["full_name"]): (slug, p)
            for slug, p in _all_people()
            if _org_is_same(company, p, org_id)}


def _global_name_index() -> dict:
    """{normalized_name: [(slug, person), ...]} across the WHOLE DB. Needed
    because a director's primary org is often a DIFFERENT entity than the
    board being processed (observed: Loh Lay Choon sits on IJM Corporation's
    board but her record's primary org is IJM Plantations) -- matching only
    within the company's org would re-propose her as a duplicate 'new
    person'."""
    idx = {}
    for slug, p in _all_people():
        idx.setdefault(norm_name(p["full_name"]), []).append((slug, p))
    return idx


def verify(extracted, company: str):
    print("\n=== VERIFY ===")
    ours = {k: p for k, (_slug, p) in _our_people_at(company).items()}

    # validated roster rows for this company
    roster = {}
    if ROSTER_CSV.exists():
        import csv
        with open(ROSTER_CSV, encoding="utf-8-sig") as fp:
            for row in csv.DictReader(fp):
                if _norm_org(row.get("company")) == _norm_org(company):
                    roster[norm_name(row["name"])] = row

    print(f"  Our records at {company}: {len(ours)} | validated roster rows: {len(roster)}")
    print()
    for d in extracted["directors"]:
        key = norm_name(d["full_name"])
        in_ours   = "OURS" if key in ours else "----"
        in_roster = "ROSTER" if key in roster else "------"
        flags = []
        if d.get("is_independent"): flags.append("indep")
        if d.get("is_executive"):   flags.append("exec")
        print(f"  [{in_ours}|{in_roster}] {d['honorifics']} {d['full_name']}".strip())
        print(f"      {d['position']} | age {d['age']} | appointed {d['date_appointed']} | {','.join(flags) or '-'}")
        if d["other_listed_directorships"]:
            print(f"      other listed boards: {'; '.join(d['other_listed_directorships'][:4])}")
    # who do WE have that the AR doesn't list (execs below board level, or stale)?
    ar_names = {norm_name(d["full_name"]) for d in extracted["directors"]}
    missing = [p["full_name"] for k, p in ours.items() if k not in ar_names]
    if missing:
        print(f"\n  In our records but NOT in the AR board profile ({len(missing)}):")
        for n in missing[:15]:
            print(f"    - {n}")


# PROPOSE
#
# Turns an extraction into something actionable instead of a console printout.
# Two kinds of output, split by whether we already know the person:
#
#   updates    -- field-level {old, new} diffs for people already in the DB,
#                 shaped exactly like talent_agent.propose_update() so --push
#                 stages them into the PB talent_proposals collection and the
#                 existing human review flow (list-pending/approve/reject)
#                 applies them with is_manually_edited=true.
#   new_people -- full extracted profiles for names we don't have. These CANNOT
#                 go through talent_proposals (it's keyed to an existing slug);
#                 they stay in the proposals file for conversion into
#                 people/*.json via the normal file pipeline.
#
# Everything is also written to output/proposals/<company>_<date>.json so a
# batch run leaves a reviewable artifact per company either way.

# (pb_field, file_field, extracted_key) -- pb_field must be in
# talent_agent.EDITABLE_FIELDS; file_field is the people/*.json name for the
# same thing (they differ for honorifics).
PROPOSAL_FIELDS = [
    ("honorifics",           "name_honorifics",      "honorifics"),
    ("estimated_age",        "estimated_age",        "age"),
    ("gender",               "gender",               "gender"),
    ("nationality",          "nationality",          "nationality"),
    ("current_primary_role", "current_primary_role", "position"),
]
AGE_TOLERANCE = 1   # ages legitimately drift +1 every year; only propose a
                    # change when the gap is >= 2 (or we had no age at all),
                    # otherwise every annual pass floods review with +1 noise


def _company_slug(company: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", company.lower()).strip("_")


def _texts_equivalent(a, b) -> bool:
    """Punctuation/synonym-insensitive comparison so cosmetic differences
    ('and' vs '&', double spaces, case) don't generate review noise
    (observed: IJM's CEO title differing only by '&' vs 'and')."""
    def canon(s):
        s = str(s or "").lower().replace("&", " and ")
        return re.sub(r"[^a-z0-9]+", " ", s).strip()
    return canon(a) == canon(b)


# roles whose disappearance from a proposed new title suggests a demotion --
# usually a sign the AR profiled a DIFFERENT person with a similar name, not
# a real career change (observed: Cuscapi's COO "becoming" a Regional
# Operations Manager while his age went DOWN two years)
_SENIOR_ROLE_PAT = re.compile(
    r"\bchief\b|\bchairman\b|\bdirector\b|\bpresident\b|\bceo\b|\bcfo\b|\bcoo\b"
    r"|\bmanaging\b", re.I)


def _update_warnings(changes: dict) -> list[str]:
    """Red-flag shapes a human reviewer should weigh differently."""
    warns = []
    age = changes.get("estimated_age")
    if age and isinstance(age["old"], int) and isinstance(age["new"], int) \
            and age["new"] < age["old"]:
        warns.append("age_decreased")   # ages never go down -- likely a
                                        # same-name different-person match
    role = changes.get("current_primary_role")
    if role and _SENIOR_ROLE_PAT.search(str(role["old"] or "")) \
            and not _SENIOR_ROLE_PAT.search(str(role["new"] or "")):
        warns.append("role_seniority_drop")
    return warns


def emit_proposals(extracted: dict, company: str, source_url: str,
                   push: bool = False) -> dict:
    """Diff extraction against people/*.json and write the proposals file.
    With push=True, also stage the 'updates' into PB talent_proposals via
    talent_agent (needs AGENT_PB_* / PB_ADMIN_* in .env). Returns a summary.

    Safety valves (each motivated by a real case in the 28-company sample):
    - same slug matched by 2+ extracted profiles -> a 'conflicts' entry, no
      updates emitted for it (TRC: board + senior-management sections both
      profiled an 'Abdul Aziz bin Mohamed' with contradictory roles);
    - a stale report (>= STALE_YEARS_WARN years old) marks the whole file
      and every reason string -- our DB may be FRESHER than the report
      (Axis REIT's 2024 report proposing a 'promotion');
    - per-update 'warnings' for red-flag shapes (see _update_warnings)."""
    ours = _our_people_at(company)
    doc_year = str(extracted.get("document_year") or "")

    is_stale = False
    m = re.search(r"20\d{2}", doc_year)
    if m:
        is_stale = (TODAY.year - int(m.group())) >= STALE_YEARS_WARN
    reason = f"Annual report {doc_year} extraction: {source_url}"[:250]
    if is_stale:
        reason = f"[STALE {doc_year} REPORT -- DB may be fresher] " + reason[:200]

    # first pass: match every extracted profile to a slug (or new_people).
    # Org-scoped match first (most reliable), then a whole-DB name match --
    # board members' primary org is often a different entity (subsidiary,
    # other employer), and without the global fallback they'd be re-proposed
    # as duplicate new people. An ambiguous global match (same normalized
    # name at several orgs) becomes a conflict, never a guess.
    gidx = _global_name_index()
    new_people, by_slug, conflicts = [], {}, []
    for d in extracted.get("directors", []):
        key = norm_name(d["full_name"])
        if key in ours:
            slug, person = ours[key]
            via = "org"
        elif key in gidx:
            matches = gidx[key]
            if len(matches) > 1:
                conflicts.append({
                    "slug": None,
                    "note": (f"extracted '{d['full_name']}' matches "
                             f"{len(matches)} existing people at other orgs -- "
                             f"ambiguous, resolve manually"),
                    "profiles": [{"full_name": d["full_name"],
                                  "position": d["position"], "age": d["age"],
                                  "evidence": d.get("evidence")}],
                    "existing_candidates": [
                        {"slug": s, "org": p.get("current_primary_org")}
                        for s, p in matches],
                })
                continue
            slug, person = matches[0]
            via = "global-name"
        else:
            new_people.append({**d, "_provenance": {
                "company": company, "source_url": source_url,
                "document_year": doc_year, "extracted": TODAY.isoformat()}})
            continue
        entry = by_slug.setdefault(slug, {"person": person, "profiles": [],
                                          "via": via})
        entry["profiles"].append(d)

    # second pass: emit diffs for cleanly-matched slugs, conflicts otherwise
    updates = []
    for slug, m_ in by_slug.items():
        person, profiles = m_["person"], m_["profiles"]
        if len(profiles) > 1:
            conflicts.append({
                "slug": slug,
                "note": (f"{len(profiles)} extracted profiles matched this one "
                         f"person -- same-name collision or duplicate profiling; "
                         f"resolve manually, no updates emitted"),
                "profiles": [{"full_name": p["full_name"], "position": p["position"],
                              "age": p["age"], "evidence": p.get("evidence")}
                             for p in profiles],
            })
            continue
        d = profiles[0]
        changes = {}
        for pb_field, file_field, ekey in PROPOSAL_FIELDS:
            new = d.get(ekey)
            if new in (None, "", []):
                continue   # AR silent on this -- never propose erasing data
            old = person.get(file_field)
            if pb_field == "estimated_age" and isinstance(old, int) and isinstance(new, int):
                if abs(new - old) <= AGE_TOLERANCE:
                    continue
            if pb_field == "current_primary_role":
                # only meaningful if this company IS their primary org --
                # a board seat here doesn't change their day job elsewhere
                if not _org_is_same(company, person):
                    continue
                if _texts_equivalent(old, new):
                    continue
            if old != new:
                changes[pb_field] = {"old": old, "new": new}
        if changes:
            u = {"slug": slug, "full_name": d["full_name"],
                 "changes": changes, "reason": reason}
            warns = _update_warnings(changes)
            if m_["via"] == "global-name":
                # matched by name across the whole DB, not by this company's
                # org -- almost always the same human on multiple boards, but
                # worth the reviewer knowing
                u["matched_via"] = "global-name"
                u["matched_org"] = person.get("current_primary_org")
            if warns:
                u["warnings"] = warns
            updates.append(u)

    ar_names = {norm_name(d["full_name"]) for d in extracted.get("directors", [])}
    possible_departures = [p["full_name"] for k, (_s, p) in ours.items()
                           if k not in ar_names]

    out = {
        "company": company,
        "source_url": source_url,
        "document_year": doc_year or None,
        "stale_report": is_stale,
        "generated": TODAY.isoformat(),
        "updates": updates,
        "conflicts": conflicts,
        "new_people": new_people,
        "possible_departures": possible_departures,
    }
    PROPOSALS_DIR.mkdir(parents=True, exist_ok=True)
    path = PROPOSALS_DIR / f"{_company_slug(company)}_{TODAY.isoformat()}.json"
    path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n=== PROPOSE ===")
    n_warned = sum(1 for u in updates if u.get("warnings"))
    print(f"  updates: {len(updates)}"
          + (f" ({n_warned} with warnings)" if n_warned else "")
          + f" | conflicts: {len(conflicts)} | new people: {len(new_people)}"
          + f" | possible departures: {len(possible_departures)}")
    if is_stale:
        print(f"  !! STALE {doc_year} report -- every reason string is marked; "
              f"the DB may be fresher than these proposals")
    for c in conflicts:
        print(f"  !! CONFLICT {c['slug']}: "
              + " vs ".join(f"{p['full_name']} ({p['position']})" for p in c["profiles"]))
    for u in updates:
        if u.get("warnings"):
            print(f"  !! WARN {u['slug']}: {', '.join(u['warnings'])}")
    print(f"  written: {path}")

    if push and updates:
        from talent_agent import TalentClient
        client = TalentClient()
        client.auth()
        pushed = failed = 0
        for u in updates:
            try:
                fields = {f: chg["new"] for f, chg in u["changes"].items()}
                reason_ = u["reason"]
                if u.get("warnings"):
                    reason_ = f"[WARNINGS: {', '.join(u['warnings'])}] " + reason_
                r = client.propose_update(u["slug"], fields, reason=reason_[:250],
                                          proposed_by="research-engine")
                pushed += 0 if r.get("noop") else 1
            except Exception as e:
                failed += 1
                print(f"  [push] FAILED {u['slug']}: {e}")
        print(f"  [push] staged {pushed} proposal(s) into PB talent_proposals"
              + (f", {failed} failed" if failed else "")
              + (f" -- conflicts NOT pushed ({len(conflicts)})" if conflicts else ""))

    return {"updates": len(updates), "conflicts": len(conflicts),
            "new_people": len(new_people),
            "possible_departures": len(possible_departures),
            "stale_report": is_stale, "file": str(path)}


# MAIN

RETRY_HINT = ("this must be the volume/part of the filing that contains the "
              "PROFILES OF THE BOARD OF DIRECTORS (often labelled 'Governance' "
              "or 'Part 2/3' when the annual report is split into volumes)")


def _load_pages(pdf: Path):
    from pypdf import PdfReader
    reader = PdfReader(str(pdf))
    pages = []
    for page in reader.pages:
        try:
            pages.append(page.extract_text() or "")
        except Exception:
            pages.append("")
    return reader, pages


MAX_EXTRACT_ATTEMPTS = 2   # cost bound: at most 2 paid extraction calls/company

# How long a byte-identical prior extraction may be reused before a fresh paid extraction is
# forced regardless of content match. Without this bound, content-identical evidence from years
# ago would silently authorize reporting today's check as a verification performed today - the
# same "old evidence becomes fresh by being read today" failure talent_ingest.artifacts.
# load_snapshot's freshness check exists to prevent elsewhere. An annual report genuinely often
# doesn't change once published, so this is a policy choice about how long to trust that without
# a forced re-check, not a correctness requirement - 6 months means at most one "wasted"
# re-extraction of an unchanged report per year.
REUSE_MAX_AGE_HOURS = 24 * 180


def run_pipeline(company: str, pdf_url: str | None = None,
                 use_registry: bool = True, org_id: str = "") -> dict:
    """LOCATE -> FETCH -> EXTRACT, walking the full candidate list.

    Candidates are tried freshest-first. A candidate is skipped (next one
    tried) when it fails to download, has no profiles section, or extracts
    0 directors -- both extract-failure classes were observed with the real
    AR sitting unused at candidate #2 (Protasco, G Capital). When the list
    runs dry, ONE hinted LOCATE refill asks for the governance/profiles
    volume (multi-part filings: Malaysia Airports). Paid extraction calls
    are capped at MAX_EXTRACT_ATTEMPTS.

    Returns {status, detail, url, data, usages, tried}; status "ok" means
    data has >= 1 director and the registry was updated with the URL that
    actually yielded them. API exceptions (e.g. credit exhaustion) propagate
    to the caller."""
    result = {"status": None, "detail": "", "url": None, "data": None,
              "usages": [], "tried": []}

    queue = [pdf_url] if pdf_url else locate_candidates(company, use_registry=use_registry)
    if not queue:
        result["status"] = "locate_failed"
        result["detail"] = "no validated PDF URL found"
        return result
    refill_done = pdf_url is not None   # manual URL: user chose it, no refill
    extracts = 0

    while queue:
        url = queue.pop(0)
        result["tried"].append(url)
        print(f"  using: {url[:110]}")
        try:
            pdf = fetch_pdf(url)
            reader, pages = _load_pages(pdf)
        except Exception as e:
            print(f"  [fetch] download/parse failed ({type(e).__name__}: {e}) -- next candidate")
            result["status"] = "fetch_failed"
            result["detail"] = f"{type(e).__name__}: {e}"
        else:
            page_range = find_director_pages(reader, pages)
            if not page_range:
                print("  [fetch] no profiles section in this PDF -- next candidate")
                result["status"] = "extract_failed"
                result["detail"] = "no director/senior-management section found"
            else:
                label = f"{page_range[0]+1}-{page_range[-1]+1}"
                print(f"  [fetch] section page range: {label} ({len(page_range)} pages)")
                manifest_path = None
                if org_id:
                    # Best-effort: persist the derived page text (not the raw PDF bytes - the
                    # shared store is content:str-shaped) so a later run can detect via
                    # talent_ingest.artifacts.unchanged_since_last_fetch() whether this report's
                    # text is unchanged since last time. Gated on a confirmed profiles section
                    # (not merely "downloaded without exception") - persisting every rejected
                    # candidate PDF a multi-candidate run tries would make "most recent manifest
                    # for this org" usually a reject, not this org's actual usable source. Never
                    # allowed to break the pipeline itself.
                    page_text = "\n\n".join(pages)
                    try:
                        manifest_path = save_snapshot(
                            SNAPSHOT_DIR, company=company, org_id=org_id, website=url,
                            pages=[{"url": url, "content": page_text, "fetched_at": utc_now()}],
                            failures=[])
                    except Exception as e:
                        print(f"  [fetch] WARN could not persist to shared source store: {e}")

                reused = None
                reused_prior_manifest = None
                if manifest_path is not None:
                    try:
                        prior = unchanged_since_last_fetch(SNAPSHOT_DIR, manifest_path,
                                                           max_age_hours=REUSE_MAX_AGE_HOURS)
                        if prior is not None:
                            reused = find_reusable_extraction(SNAPSHOT_DIR, prior)
                            reused_prior_manifest = prior
                    except Exception as e:
                        print(f"  [fetch] WARN could not check for reusable extraction: {e}")

                if reused is not None:
                    # The report's text is byte-identical to a prior fetch (no older than
                    # REUSE_MAX_AGE_HOURS - see its definition above) whose extraction against
                    # THAT content already succeeded - skip the paid extraction call entirely and
                    # reuse its result. Still records a NEW attempt (status 'reused') against
                    # today's manifest, and still updates the registry with today's check, so
                    # "when was this last verified" stays honest even though nothing was
                    # re-extracted. result["reused_from"] carries the reused attempt's own
                    # recorded_at and the prior manifest's created_at, so a caller inspecting the
                    # result (not just the log line above) can see this was not a fresh
                    # extraction performed just now.
                    print(f"  [extract] report text unchanged since a prior successful "
                          f"extraction -- reusing it, no paid call")
                    data = reused["result"]["data"]
                    try:
                        record_extraction_attempt(
                            SNAPSHOT_DIR, source_manifest=manifest_path, org_id=org_id,
                            method="reused-extract", status="reused", result={"data": data})
                    except Exception as e:
                        print(f"  [fetch] WARN could not record reused extraction attempt: {e}")
                    doc_year = 0
                    m = re.search(r"20\d{2}", str(data.get("document_year") or ""))
                    if m:
                        doc_year = int(m.group())
                    registry_put(company, url, doc_year or _freshness_year(url),
                                 method="reused-extract")
                    result.update(status="ok", detail="reused from an unchanged prior extraction",
                                 url=url, data=data,
                                 reused_from={"attempt_recorded_at": reused.get("recorded_at"),
                                             "source_manifest_created_at":
                                                 reused_prior_manifest.get("created_at")})
                    return result

                pdf_slice = slice_pdf(pdf, page_range)
                data, usage = extract_with_pdf(pdf_slice, company, label)
                result["usages"].append(usage)
                extracts += 1
                if data.get("directors"):
                    if manifest_path is not None:
                        try:
                            record_extraction_attempt(
                                SNAPSHOT_DIR, source_manifest=manifest_path, org_id=org_id,
                                method="verified-extract", status="completed",
                                result={"data": data})
                        except Exception as e:
                            print(f"  [fetch] WARN could not record extraction attempt: {e}")
                    doc_year = 0
                    m = re.search(r"20\d{2}", str(data.get("document_year") or ""))
                    if m:
                        doc_year = int(m.group())
                    registry_put(company, url, doc_year or _freshness_year(url),
                                 method="verified-extract")
                    result.update(status="ok", detail="", url=url, data=data)
                    return result
                print("  [extract] 0 directors from this PDF -- next candidate")
                if manifest_path is not None:
                    try:
                        record_extraction_attempt(
                            SNAPSHOT_DIR, source_manifest=manifest_path, org_id=org_id,
                            method="verified-extract", status="failed",
                            error="0 directors extracted from a located+fetched PDF")
                    except Exception as e:
                        print(f"  [fetch] WARN could not record extraction attempt: {e}")
                result["status"] = "extract_failed"
                result["detail"] = "0 directors extracted from a located+fetched PDF"
                if extracts >= MAX_EXTRACT_ATTEMPTS:
                    result["detail"] += f" (stopped after {extracts} paid extraction attempts)"
                    return result

        if not queue and not refill_done:
            refill_done = True
            print("  [locate] candidates exhausted -- one hinted retry for the "
                  "governance/profiles volume")
            queue = locate_candidates(company, hint=RETRY_HINT,
                                      exclude_urls=tuple(result["tried"]),
                                      use_registry=False)

    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("company", nargs="?", default="MyEG Services Berhad")
    ap.add_argument("--pdf-url", default=None, help="Skip LOCATE, use this PDF")
    ap.add_argument("--no-registry", action="store_true",
                    help="Ignore config/report_registry.json, force a fresh LOCATE")
    ap.add_argument("--push", action="store_true",
                    help="Stage field diffs into PB talent_proposals (needs .env auth)")
    ap.add_argument("--no-proposals", action="store_true",
                    help="Skip the PROPOSE step (console verify only)")
    ap.add_argument("--org-id", default="",
                    help="Canonical org_id - when given, persist fetched report text into the "
                         "shared source store (var/ingestion) for cross-run change detection")
    args = ap.parse_args()

    print(f"=== PIPELINE: {args.company} ===")
    res = run_pipeline(args.company, pdf_url=args.pdf_url,
                       use_registry=not args.no_registry, org_id=args.org_id)
    if res["status"] != "ok":
        print(f"  FAILED ({res['status']}): {res['detail']} "
              f"-- tried {len(res['tried'])} PDF(s)."
              + ("" if res["tried"] else " Pass --pdf-url."))
        sys.exit(1)
    data, url = res["data"], res["url"]
    print(f"\n  document_year: {data.get('document_year')}")
    print(f"  directors extracted: {len(data['directors'])}")

    # Second, independent staleness check -- URL-based scoring in LOCATE can
    # miss cases where the year isn't in the URL at all (or --pdf-url was
    # passed manually, skipping LOCATE's check entirely). This reads what
    # Claude itself saw on the actual pages.
    doc_year_match = re.search(r"20\d{2}", str(data.get("document_year") or ""))
    if doc_year_match:
        age = TODAY.year - int(doc_year_match.group())
        if age >= STALE_YEARS_WARN:
            print(f"  !! WARNING: extracted document_year is {doc_year_match.group()} "
                  f"(~{age} years old) -- this report may be outdated")

    verify(data, args.company)

    if not args.no_proposals:
        emit_proposals(data, args.company, url, push=args.push)

    # cost
    in_toks  = sum(u.input_tokens for u in res["usages"])
    out_toks = sum(u.output_tokens for u in res["usages"])
    extract_cost = in_toks / 1e6 * HAIKU_IN + out_toks / 1e6 * HAIKU_OUT
    search_cost  = (_search_call_count / 1000) * SEARCH_COST_USD_PER_1K
    total_cost   = extract_cost + search_cost
    print("\n=== BILL ===")
    print(f"  [locate] web_search calls: {_search_call_count} -> ${search_cost:.4f}"
          f" (~RM {search_cost*USD_TO_MYR:.3f})")
    print(f"  [extract] calls: {len(res['usages'])} | input tokens: {in_toks:,}"
          f" | output tokens: {out_toks:,}")
    print(f"  [extract] cost         : ${extract_cost:.4f} (~RM {extract_cost*USD_TO_MYR:.3f})")
    print(f"  TOTAL this company    : ${total_cost:.4f} (~RM {total_cost*USD_TO_MYR:.3f})")
    est_full = total_cost * 268   # 268 Bursa-listed companies in config/companies.csv
    print(f"  extrapolated full corpus (268 listed companies): ~${est_full:.2f}"
          f" (~RM {est_full*USD_TO_MYR:.0f})  [halve extract cost with Batch API]")

    out = CACHE_DIR / "prototype_result.json"
    out.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\n  full extraction saved: {out}")


if __name__ == "__main__":
    main()
