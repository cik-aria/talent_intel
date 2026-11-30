"""
research_company.py — 4-phase talent pipeline per company

Phase 1: Ensure org website URL is in orgs.json (lookup if missing)
Phase 2: Scrape org website -> complete list of people + roles
Phase 3: Deep profile each person (career, education, boards)
Phase 4: Risk scan each person (scandals, legal, regulatory)

Usage:
    python research_company.py "Khazanah Nasional Berhad" --batch-name khazanah
    python research_company.py "Maybank" --batch-name maybank --no-confirm
    python research_company.py "CIMB" --skip-risk
    python research_company.py "Bursa" --phases 1,2   # run specific phases only
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

# Ensure stdout/stderr can print arbitrary Unicode on Windows (default cp1252
# crashes on non-breaking hyphens, em-dashes, etc. from Gemini responses).
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

try:
    from anthropic import Anthropic
except ImportError:
    Anthropic = None

try:
    from openai import OpenAI as _OpenAI
except ImportError:
    _OpenAI = None

try:
    from google import genai as google_genai
    from google.genai import types as google_types
except ImportError:
    google_genai = None
    google_types = None

try:
    from firecrawl import FirecrawlApp
except ImportError:
    FirecrawlApp = None

ROOT = Path(__file__).resolve().parent.parent

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env", override=True)
except ImportError:
    pass

PEOPLE_DIR = ROOT / "people"
CONFIG_DIR = ROOT / "config"
ORGS_FILE = ROOT / "orgs" / "orgs.json"
SNAPSHOT_DIR = ROOT / "var" / "ingestion"  # shared content-addressed store (see talent_ingest.artifacts)

sys.path.insert(0, str(ROOT))
from talent_ingest.artifacts import save_snapshot, utc_now  # noqa: E402 (path must be set up first)


# ---------------------------------------------------------------------------
# Shared utilities
# ---------------------------------------------------------------------------

HONORIFICS = ["Tan Sri", "Tun", "Datuk Seri", "Dato' Seri", "Dato'", "Dato",
              "Datuk Wira", "Datuk", "Datin", "YM Raja", "Raja Datin Paduka",
              "Encik", "Puan", "Mr", "Mrs", "Ms", "Madam", "Dr", "Professor",
              "Prof", "YBhg.", "TS.", "Hj", "Haji", "Hajah", "Ir", "Sr", "JP"]


def slugify(name: str) -> str:
    cleaned = name
    for h in HONORIFICS:
        cleaned = re.sub(rf"\b{re.escape(h)}\b\.?", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[^\w\s]", "", cleaned.strip())
    return re.sub(r"\s+", "_", cleaned).lower()


# Tokens that signal a garbage/incomplete name (company suffixes, placeholders).
_BAD_NAME_TOKENS = {"berhad", "bhd", "sdn", "holdings", "corporation", "corp",
                    "group", "ventures", "systech", "unknown", "none", "na"}


def valid_person_name(name: str) -> tuple[bool, str]:
    """Reject obviously broken extracted names so garbage never gets persisted.

    Catches the failure modes seen in the validated roster audit: single-token
    names ('Edwin', 'Au'), duplicated short tokens ('Wan Wan', 'Md Bin Md'),
    and company-name-as-surname ('Michael Systech'). Deliberately high-precision
    — it does NOT try to reject plausible 2-token names (can't tell a truncated
    'Lay Lee' from a real one without a source), which the prompt rules address.
    """
    if not name or not name.strip():
        return False, "empty name"
    cleaned = name
    for h in HONORIFICS:
        cleaned = re.sub(rf"\b{re.escape(h)}\b\.?", "", cleaned, flags=re.IGNORECASE)
    toks = [t for t in re.findall(r"[A-Za-z][A-Za-z'./-]*", cleaned) if len(t) >= 2]
    if len(toks) < 2:
        return False, f"single-token / too-short name ({name!r})"
    low = [t.lower() for t in toks]
    for t in low:
        if len(t) <= 3 and low.count(t) >= 2:
            return False, f"duplicated short token '{t}' ({name!r})"
    if any(t in _BAD_NAME_TOKENS for t in low):
        return False, f"contains company/placeholder token ({name!r})"
    return True, ""


def load_schema() -> dict:
    with open(CONFIG_DIR / "schema.json", encoding="utf-8") as f:
        return json.load(f)


def load_orgs() -> dict:
    with open(ORGS_FILE, encoding="utf-8") as f:
        return json.load(f)


def save_orgs(orgs_data: dict) -> None:
    with open(ORGS_FILE, "w", encoding="utf-8") as f:
        json.dump(orgs_data, f, ensure_ascii=False, indent=2)


def call_perplexity(prompt: str, model: str = "sonar-pro", max_tokens: int = 8192) -> str:
    api_key = os.getenv("PERPLEXITY_API_KEY")
    if not api_key:
        print("ERROR: PERPLEXITY_API_KEY not set", file=sys.stderr)
        sys.exit(1)

    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": max_tokens,
        "temperature": 0,
    }).encode("utf-8")

    req = urllib.request.Request(
        "https://api.perplexity.ai/chat/completions",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )

    delays = [15, 30, 60, 120, 240]
    for attempt, delay in enumerate(delays + [None]):
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            result = data["choices"][0]["message"]["content"]
            print(f"  Response received ({len(result)} chars)")
            return result
        except urllib.error.HTTPError as e:
            if e.code == 429:
                if delay is None:
                    raise
                print(f"  Rate limited (attempt {attempt+1}), retrying in {delay}s...", flush=True)
                time.sleep(delay)
            elif e.code == 401:
                body = e.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"Perplexity quota exceeded or invalid key (HTTP 401): {body}")
            else:
                body = e.read().decode("utf-8", errors="replace")
                raise RuntimeError(f"Perplexity HTTP {e.code}: {body}")
    return ""


def call_anthropic(prompt: str, model: str = "claude-sonnet-4-6", use_tools: bool = True) -> str:
    api_key = os.getenv("ANTHROPIC_API_KEY")
    if not api_key:
        print("ERROR: ANTHROPIC_API_KEY not set", file=sys.stderr)
        sys.exit(1)

    client = Anthropic(api_key=api_key)
    tools = [{"type": "web_search_20250305", "name": "web_search"}] if use_tools else []
    print(f"  Calling {model}{' with web_search' if use_tools else ''}...", flush=True)

    messages = [{"role": "user", "content": prompt}]
    all_text: list[str] = []

    for attempt in range(6):
        create_kwargs = dict(model=model, max_tokens=16000, messages=messages)
        if use_tools:
            create_kwargs["tools"] = tools
        response = client.messages.create(**create_kwargs)
        text_blocks = [b.text for b in response.content if hasattr(b, "text")]
        all_text.extend(text_blocks)
        print(f"  Turn {attempt+1}: stop_reason={response.stop_reason}", flush=True)
        if response.stop_reason == "end_turn":
            break
        if response.stop_reason == "pause_turn":
            content_dicts = []
            fulfilled_ids = set()
            for b in response.content:
                b_type = getattr(b, "type", "")
                if b_type == "web_search_tool_result":
                    fulfilled_ids.add(getattr(b, "tool_use_id", ""))
                d = b.model_dump() if hasattr(b, "model_dump") else {"type": b_type}
                content_dicts.append(d)
            for b in response.content:
                if getattr(b, "type", "") == "server_tool_use" and b.id not in fulfilled_ids:
                    content_dicts.append({"type": "web_search_tool_result", "tool_use_id": b.id, "content": []})
            messages.append({"role": "assistant", "content": content_dicts})
            messages.append({"role": "user", "content": "Please continue and output the complete JSON now."})
            continue
        break

    result = "\n".join(all_text)
    print(f"  Total response: {len(result)} chars")
    return result


def call_gemini(prompt: str, model: str = "gemini-2.0-flash") -> str:
    """Call Gemini with Google Search grounding."""
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        print("ERROR: GEMINI_API_KEY not set", file=sys.stderr)
        sys.exit(1)
    if google_genai is None:
        print("ERROR: google-genai package not installed. Run: pip install google-genai", file=sys.stderr)
        sys.exit(1)

    print(f"  Calling {model} with Google Search...", flush=True)
    client = google_genai.Client(api_key=api_key)

    delays = [15, 30, 60, 120]
    for attempt, delay in enumerate(delays + [None]):
        try:
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=google_types.GenerateContentConfig(
                    tools=[google_types.Tool(google_search=google_types.GoogleSearch())],
                    temperature=0,
                    max_output_tokens=8192,
                )
            )
            result = response.text or ""
            print(f"  Response received ({len(result)} chars)")
            return result
        except Exception as e:
            err = str(e)
            if "429" in err or "quota" in err.lower() or "rate" in err.lower():
                if delay is None:
                    raise
                print(f"  Rate limited (attempt {attempt+1}), retrying in {delay}s...", flush=True)
                time.sleep(delay)
            else:
                raise
    return ""


def call_searxng_gemini(prompt: str, name: str, org: str,
                        model: str = "gemini-2.0-flash") -> str:
    """SearXNG + Gemini: search first (free), then extract with Gemini (no grounding).

    Replaces call_gemini() + Google Search grounding:
      - SearXNG finds the top 5 bio pages for the person (~free, self-hosted)
      - We scrape the text content from those pages
      - We inject the content into the prompt as context
      - Gemini extracts structured data (no grounding → cheaper)

    Cost saving: removes the $35/1k Google Search grounding fee.
    Only pays for Gemini's text generation (~$0.075/1M output tokens).
    """
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).parent))
    try:
        from lib.searxng_search import find_person_pages, is_available
        if not is_available():
            print("  [searxng] Not available — falling back to Gemini grounding")
            return call_gemini(prompt, model=model)
    except ImportError:
        return call_gemini(prompt, model=model)

    # 1. Search for bio pages
    print(f"  [searxng] Searching for: {name} @ {org[:40]}")
    pages = find_person_pages(name, org, max_results=6)
    if not pages:
        print("  [searxng] No pages found — falling back to Gemini grounding")
        return call_gemini(prompt, model=model)

    # 2. Scrape text from each page
    scraped = []
    for page in pages:
        url = page.get("url", "")
        snippet = page.get("content", "")
        if not url:
            continue
        try:
            import requests as _req
            r = _req.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10, allow_redirects=True)
            if r.ok and "html" in (r.headers.get("Content-Type", "") or ""):
                from bs4 import BeautifulSoup
                soup = BeautifulSoup(r.text, "html.parser")
                # Extract main readable text (strip nav, scripts, styles)
                for tag in soup(["script", "style", "nav", "footer", "header"]):
                    tag.decompose()
                text = soup.get_text(separator=" ", strip=True)
                text = " ".join(text.split())[:3000]    # cap at 3000 chars/page
                if len(text) > 200:
                    scraped.append(f"SOURCE: {url}\n{text}")
        except Exception:
            if snippet:
                scraped.append(f"SOURCE: {url}\n{snippet}")

    if not scraped:
        print("  [searxng] Could not scrape any pages — falling back to Gemini grounding")
        return call_gemini(prompt, model=model)

    # 3. Inject context into prompt and call Gemini WITHOUT grounding
    context_block = "\n\n---\n\n".join(scraped[:5])
    augmented_prompt = (
        f"Use the following web research context about {name} to fill in the profile. "
        f"Prefer information from these sources over your training data.\n\n"
        f"=== WEB RESEARCH CONTEXT ===\n{context_block}\n=== END CONTEXT ===\n\n"
        + prompt
    )
    print(f"  [searxng] Scraped {len(scraped)} pages, calling Gemini (no grounding)...")

    # Call Gemini WITHOUT grounding tool (pure text generation — much cheaper)
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key or google_genai is None:
        return call_gemini(prompt, model=model)    # fallback

    client = google_genai.Client(api_key=api_key)
    delays = [15, 30, 60]
    for attempt, delay in enumerate(delays + [None]):
        try:
            response = client.models.generate_content(
                model=model,
                contents=augmented_prompt,
                config=google_types.GenerateContentConfig(
                    temperature=0,
                    max_output_tokens=8192,
                )    # NO tools= → no grounding → no $35/1k charge
            )
            result = response.text or ""
            print(f"  Response received ({len(result)} chars, searxng+gemini)")
            return result
        except Exception as e:
            err = str(e)
            if ("429" in err or "quota" in err.lower()) and delay is not None:
                print(f"  Rate limited, retrying in {delay}s...")
                time.sleep(delay)
            else:
                raise
    return ""


def call_searxng_gemini_roster(prompt: str, company_name: str, year: int) -> str:
    """SearXNG + Gemini for ORG ROSTER extraction (Phase 2).

    Searches for the org's board/leadership pages, scrapes them, and feeds
    the content to Gemini (no grounding) to extract the people list.
    Falls back to call_gemini grounding if SearXNG is unavailable.
    """
    import sys as _sys
    _sys.path.insert(0, str(Path(__file__).parent))
    try:
        from lib.searxng_search import search_text, is_available
        if not is_available():
            print("  [searxng] Not available — falling back to Gemini grounding")
            return call_gemini(prompt, model="gemini-2.0-flash")
    except ImportError:
        return call_gemini(prompt, model="gemini-2.0-flash")

    # Search for the org's leadership/board pages
    queries = [
        f'{company_name} board of directors {year}',
        f'{company_name} leadership senior management {year}',
    ]
    pages, seen = [], set()
    for q in queries:
        for r in search_text(q, max_results=5):
            url = r.get("url", "")
            if url and url not in seen:
                seen.add(url)
                pages.append(r)

    if not pages:
        print("  [searxng] No roster pages found — falling back to Gemini grounding")
        return call_gemini(prompt, model="gemini-2.0-flash")

    # Scrape text from top pages
    scraped = []
    for page in pages[:8]:
        url = page.get("url", "")
        try:
            import requests as _req
            from bs4 import BeautifulSoup
            rr = _req.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10, allow_redirects=True)
            if rr.ok and "html" in (rr.headers.get("Content-Type", "") or ""):
                soup = BeautifulSoup(rr.text, "html.parser")
                for tag in soup(["script", "style", "nav", "footer", "header"]):
                    tag.decompose()
                text = " ".join(soup.get_text(separator=" ", strip=True).split())[:4000]
                if len(text) > 200:
                    scraped.append(f"SOURCE: {url}\n{text}")
        except Exception:
            if page.get("content"):
                scraped.append(f"SOURCE: {url}\n{page['content']}")

    if not scraped:
        print("  [searxng] Could not scrape roster pages — falling back to Gemini grounding")
        return call_gemini(prompt, model="gemini-2.0-flash")

    context = "\n\n---\n\n".join(scraped[:6])
    augmented = (
        f"Use this web research about {company_name}'s board and leadership "
        f"to build the people list. Only include people currently at the org.\n\n"
        f"=== WEB RESEARCH CONTEXT ===\n{context}\n=== END CONTEXT ===\n\n"
        + prompt
    )
    print(f"  [searxng] Scraped {len(scraped)} roster pages, extracting with Gemini...")

    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key or google_genai is None:
        return call_gemini(prompt, model="gemini-2.0-flash")
    client = google_genai.Client(api_key=api_key)
    for delay in [15, 30, None]:
        try:
            resp = client.models.generate_content(
                model="gemini-2.0-flash",
                contents=augmented,
                config=google_types.GenerateContentConfig(
                    temperature=0, max_output_tokens=8192),
            )
            out = resp.text or ""
            print(f"  Response received ({len(out)} chars, searxng+gemini roster)")
            return out
        except Exception as e:
            if ("429" in str(e) or "quota" in str(e).lower()) and delay:
                time.sleep(delay)
            else:
                raise
    return ""


def call_deepseek(prompt: str, model: str = "deepseek-v4-flash", max_tokens: int = 8192) -> str:
    """Call DeepSeek V4 via OpenAI-compatible API."""
    api_key = os.getenv("DEEPSEEK_API_KEY")
    if not api_key:
        print("ERROR: DEEPSEEK_API_KEY not set", file=sys.stderr)
        sys.exit(1)
    if _OpenAI is None:
        print("ERROR: openai package not installed. Run: pip install openai", file=sys.stderr)
        sys.exit(1)

    client = _OpenAI(api_key=api_key, base_url="https://api.deepseek.com")
    print(f"  Calling DeepSeek {model}...", flush=True)

    delays = [15, 30, 60, 120, 240]
    for attempt, delay in enumerate(delays + [None]):
        try:
            response = client.chat.completions.create(
                model=model,
                max_tokens=max_tokens,
                temperature=0,
                messages=[{"role": "user", "content": prompt}],
            )
            result = response.choices[0].message.content or ""
            print(f"  Response received ({len(result)} chars)")
            return result
        except Exception as e:
            err = str(e)
            if ("429" in err or "rate" in err.lower() or "quota" in err.lower()) and delay is not None:
                print(f"  Rate limited (attempt {attempt+1}), retrying in {delay}s...", flush=True)
                time.sleep(delay)
            else:
                raise
    return ""


def scrape_with_firecrawl(website: str, company_name: str,
                          max_pages: int = 4, max_chars: int = 20000, org_id: str = "") -> str:
    """Scrape org website with Firecrawl and return combined markdown.

    When org_id is supplied, each successfully scraped page is also persisted into the shared
    content-addressed store (talent_ingest.artifacts / var/ingestion) alongside whatever
    bulk_scrape_rosters.py and api_roster_build_phase2.py already write there - this is what lets
    a later run detect "this org's source content hasn't changed since last time" via
    artifacts.unchanged_since_last_fetch() and skip re-extraction. Persistence is best-effort and
    never blocks or fails this function's existing return value: this call's primary purpose
    (returning scraped markdown for the caller to extract from) is unaffected whether or not
    org_id was given or the store write succeeds.

    Cost controls:
      max_pages  – stop after this many successful scrapes (default 4)
      max_chars  – stop once combined content exceeds this (default 20 000)
    """
    api_key = os.getenv("FIRECRAWL_API_KEY")
    if not api_key:
        print("ERROR: FIRECRAWL_API_KEY not set", file=sys.stderr)
        sys.exit(1)
    if FirecrawlApp is None:
        print("ERROR: firecrawl-py not installed. Run: pip install firecrawl-py", file=sys.stderr)
        sys.exit(1)

    app = FirecrawlApp(api_key=api_key)
    combined = []
    manifest_pages = []  # raw per-page content for the shared store, separate from `combined`'s
                          # "### {url}\n\n{md}" formatting (which stays exactly as before)
    total_chars = 0

    # Deep nested paths first (more specific = more likely to be real leadership pages)
    # Short top-level paths often soft-404 back to the homepage on many sites
    paths = [
        # Nested under who-we-are (Khazanah, many MY/SG GLC patterns)
        "/who-we-are/our_managements", "/who-we-are/our_managements/",
        "/who-we-are/board-of-directors", "/who-we-are/board-of-directors/",
        "/who-we-are/leadership", "/who-we-are/management",
        # Nested under about / about-us
        "/about/leadership", "/about/management", "/about/board",
        "/about-us/leadership", "/about-us/management", "/about-us/board",
        # Corporate governance paths
        "/corporate/leadership", "/corporate/board", "/corporate-governance",
        "/governance/board", "/governance/leadership",
        # Short top-level paths (often soft-404 to homepage — tried last)
        "/leadership", "/our-leadership", "/management", "/our-management",
        "/board", "/board-of-directors", "/our-board", "/who-we-are",
        "",  # homepage — absolute last resort
    ]

    base = website.rstrip("/")
    scraped_urls: set[str] = set()
    seen_hashes: set[str] = set()  # detect soft-404s that return homepage content

    print(f"  [Firecrawl] Scraping {base} (max {max_pages} pages / {max_chars} chars)...", flush=True)
    for path in paths:
        if len(combined) >= max_pages:
            print(f"  [Firecrawl] Page cap ({max_pages}) reached — stopping")
            break
        if total_chars >= max_chars:
            print(f"  [Firecrawl] Char cap ({max_chars}) reached — stopping")
            break

        url = base + path
        if url in scraped_urls:
            continue
        try:
            result = app.scrape(url, formats=["markdown"])
            md = result.get("markdown", "") if isinstance(result, dict) else getattr(result, "markdown", "")
            if not md or len(md) <= 200:
                continue
            # Skip duplicate content (soft-404 pages that return the same homepage)
            h = hashlib.md5(md.encode()).hexdigest()
            if h in seen_hashes:
                print(f"  [Firecrawl] SKIP {url} — duplicate content (soft-404)")
                continue
            seen_hashes.add(h)
            combined.append(f"### {url}\n\n{md}")
            manifest_pages.append({"url": url, "content": md, "fetched_at": utc_now()})
            scraped_urls.add(url)
            total_chars += len(md)
            print(f"  [Firecrawl] Got {len(md):,} chars from {url} "
                  f"(total {total_chars:,} | pages {len(combined)}/{max_pages})")
        except Exception as e:
            if "404" in str(e) or "not found" in str(e).lower():
                continue
            print(f"  [Firecrawl] WARN {url}: {e}", flush=True)

    # The caller passes `website or company_name` as this function's `website` arg (see
    # phase2_get_people_list) - when no real website is known, that positional value is a company
    # NAME, not a URL. save_snapshot would reject it, so check first rather than attempt-and-warn
    # on every such call; a real website with genuinely nothing scraped is the only silent no-op.
    if org_id and manifest_pages and website.startswith(("http://", "https://")):
        try:
            save_snapshot(SNAPSHOT_DIR, company=company_name, org_id=org_id,
                          website=website, pages=manifest_pages, failures=[])
        except Exception as e:
            # Best-effort: this store write is new infrastructure, not this function's job.
            # Losing it must never take down the actual research run.
            print(f"  [Firecrawl] WARN could not persist to shared source store: {e}", flush=True)

    if not combined:
        print(f"  [Firecrawl] No content scraped — falling back to company name search")
        return f"Company: {company_name}\nWebsite: {website}\n(No scraped content available)"

    print(f"  [Firecrawl] Done — {len(combined)} page(s), {total_chars:,} chars total")
    return "\n\n---\n\n".join(combined)


def parse_json_array(text: str) -> list[dict]:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start, end = text.find("["), text.rfind("]")
    if start == -1 or end == -1:
        raise ValueError("No JSON array found")
    json_str = text[start:end+1]
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        pass
    repaired = re.sub(r",\s*([}\]])", r"\1", json_str)
    try:
        return json.loads(repaired)
    except json.JSONDecodeError:
        pass
    # Object-by-object recovery
    print("  Attempting object-by-object JSON recovery...", file=sys.stderr)
    people, brace_depth, bracket_depth, obj_start = [], 0, 0, None
    for i, ch in enumerate(json_str):
        if ch == "[":
            bracket_depth += 1
        elif ch == "]":
            bracket_depth -= 1
        elif ch == "{":
            if brace_depth == 0 and bracket_depth == 1:
                obj_start = i
            brace_depth += 1
        elif ch == "}":
            brace_depth -= 1
            if brace_depth == 0 and obj_start is not None:
                obj_str = re.sub(r",\s*([}\]])", r"\1", json_str[obj_start:i+1])
                try:
                    people.append(json.loads(obj_str))
                except json.JSONDecodeError as e:
                    print(f"  WARN: skipped one object: {e.msg}", file=sys.stderr)
                obj_start = None
    if people:
        print(f"  Recovered {len(people)} object(s) from malformed JSON", file=sys.stderr)
        return people
    raise ValueError("Could not parse JSON array even after recovery")


def parse_json_object(text: str) -> dict:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError("No JSON object found")
    json_str = text[start:end+1]
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        repaired = re.sub(r",\s*([}\]])", r"\1", json_str)
        return json.loads(repaired)


def write_person_json(person: dict, force: bool = False) -> Path | None:
    name = person.get("full_name", "unknown")
    ok, why = valid_person_name(name)
    if not ok:
        print(f"  SKIP save — invalid name: {why}", file=sys.stderr)
        return None
    slug = slugify(name)
    filepath = PEOPLE_DIR / f"{slug}.json"

    # Preserve fields that the Gemini pipeline doesn't generate (photos, manual edits)
    PRESERVE_FIELDS = (
        "photo_url", "photo_source", "photo_confidence",
        "photo_context_url", "photo_qid", "photo_extractor",
    )
    if filepath.exists() and not force:
        try:
            prev = json.loads(filepath.read_text(encoding="utf-8"))
            for k in PRESERVE_FIELDS:
                if k in prev and k not in person:
                    person[k] = prev[k]
        except Exception:
            pass

    if filepath.exists() and not force:
        backup = PEOPLE_DIR / f"{slug}.json.bak"
        if backup.exists():
            backup.unlink()
        filepath.rename(backup)
        print(f"  Backed up {slug}.json -> .bak")
    PEOPLE_DIR.mkdir(parents=True, exist_ok=True)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(person, f, indent=2, ensure_ascii=False)
    return filepath


# ---------------------------------------------------------------------------
# Phase 1 — Ensure org website URL is populated
# ---------------------------------------------------------------------------

def phase1_ensure_website(org_id: str, orgs_data: dict) -> str:
    """Return the org's website URL, looking it up via Perplexity if missing."""
    orgs = orgs_data["organisations"]
    org = orgs.get(org_id, {})
    website = org.get("website", "")
    if website:
        print(f"  [Phase 1] Website: {website}")
        return website

    full_name = org.get("full_name") or org.get("name", "")
    print(f"  [Phase 1] Website missing for {org_id} — looking up '{full_name}'...")
    prompt = (
        f"What is the official website URL of '{full_name}' (Malaysia)? "
        f"Reply with ONLY the URL (e.g. https://www.example.com). No explanation."
    )
    result = call_perplexity(prompt, model="sonar", max_tokens=128)
    m = re.search(r"https?://[^\s\"'>]+", result)
    url = m.group().rstrip("/.") if m else ""
    if url:
        orgs[org_id]["website"] = url
        save_orgs(orgs_data)
        print(f"  [Phase 1] Found and saved: {url}")
    else:
        print(f"  [Phase 1] WARN: could not find website for {full_name}")
    return url


# ---------------------------------------------------------------------------
# Phase 2 — Get complete people list from org website
# ---------------------------------------------------------------------------

PEOPLE_LIST_PROMPT = """You are building an official leadership roster for a talent intelligence pipeline.

Company: {company_name}
Official website: {website}
Current year: {year}

STEP 1 — Visit official website pages (PRIMARY source):
Navigate these pages on the official website and extract every named person listed:
- {website}/leadership
- {website}/board-of-directors
- {website}/management-team
- {website}/about-us/leadership
- {website}/corporate-governance
- {website}/our-people
Take the list exactly as it appears. Do not add or remove people based on other sources.

STEP 2 — Bursa Malaysia annual report (FALLBACK — only if website has no leadership page):
If the official website does not list its board or management team, visit Bursa Malaysia's website (bursamalaysia.com) and find the latest annual report filing for {company_name} to extract the Board of Directors and senior management roster.

Compile the definitive list:
Only include people who are CURRENTLY in the role as of {year}.

Include ONLY:
- Board of Directors: Chairman and all directors (independent and non-independent)
- Group CEO / Managing Director / President
- C-suite executives (CFO, COO, CHRO, CIO, CTO, CCO, General Counsel, Company Secretary)
- Named Executive Directors and senior management listed on the official leadership page

DO NOT include:
- Former or resigned members
- People not listed on the official website leadership/governance page or Bursa filing
- External advisors unless listed on the official page
- Staff below C-suite / Head-of-function level

NAME RULES (critical — names are used as the unique key):
- Give each person's COMPLETE name exactly as published. Never abbreviate,
  truncate, shorten, or drop any part of the name.
- Chinese names: keep ALL parts in the exact order shown (surname + given names,
  e.g. "Lee Lay Liang", "Ng Lee Tieng"). Never reorder or drop a syllable, and
  never output just two of three parts.
- Malay/Muslim names: include the FULL chain with bin/binti and every component
  (e.g. "Abdul Latif Bin Abu Seman"), not a shortened form.
- "name_honorifics" holds ONLY titles (Tan Sri, Tun, Datuk, Dato', Dr, etc.).
  Never move a real name word into honorifics, and never put a name word there.
- If you only have a partial name, a single word, or initials and cannot find
  the person's full name, OMIT that person entirely — do not guess or output a
  fragment. Never output a single-word name.

Return a JSON array — one object per person:
[
  {{
    "full_name": "<COMPLETE full name without honorifics — see NAME RULES>",
    "name_honorifics": "<Tan Sri / Datuk / Dato' / Dr / etc, or empty string>",
    "role_title": "<exact title as officially stated>",
    "section": "<board | management | investment | other>"
  }}
]

Return ONLY the JSON array. No preamble or explanation.
"""


PHASE2_MODEL = "claude-haiku-4-5-20251001"  # always Haiku — needs real web_search to navigate pages

# ---------------------------------------------------------------------------
# Sparse-role expansion prompt (fired when a profile has < 3 roles but long exp)
# ---------------------------------------------------------------------------

SPARSE_EXPAND_PROMPT = """You are expanding an incomplete career history for the Malaysian leadership intelligence database.

Previous research on {name} found only {num_roles} role(s) but they have {years} years of experience.

Person: {name} ({honorifics})
Current role: {role_title} at {company_name}
Today: {today}

TASK: Find ALL previous employers, executive roles, and board positions this person has held.

Search specifically for:
- "{name} career history"
- "{name} biography"
- "{name} previous role" / "{name} former"
- "{name} LinkedIn" / Wikipedia page for {name}
- Annual reports, company announcements, news articles mentioning {name}

Return ONLY a JSON array of PAST / ADDITIONAL role objects.
Do NOT include their current role ({role_title} at {company_name}).
If you truly cannot find additional roles, return an empty array: []

[
  {{
    "org_id": "",
    "organization": "<full company name>",
    "role_title": "<exact title>",
    "role_category": "executive | board | advisory | government | academic",
    "role_subcategory": "<ceo | chairman | director | head_of_function | etc>",
    "seniority": "Executive | Senior Management | Board | Government | etc",
    "year_from": <integer or null>,
    "year_from_precision": "exact | estimated | unknown",
    "month_from": "",
    "year_to": <integer or null>,
    "year_to_precision": "exact | estimated | unknown",
    "is_current": false,
    "status": "ended",
    "tenure_years": <integer or null>,
    "tenure_display": "<e.g. '~5 years' or empty>",
    "concurrent": false,
    "primary_role": false,
    "employment_type": "full_time | non_executive | etc",
    "scope": "National | Regional | Global",
    "sector_transition": "same | adjacent | diff",
    "move_type": "promotion | lateral | concurrent_appointment",
    "source": "<source URL>",
    "source_confidence": <0.0-1.0>,
    "notes": ""
  }}
]
"""

_DECEASED_KEYWORDS = [
    "passed away", "has passed", "died ", "died on", "died in",
    "deceased", "late tan sri", "late dato", "al-marhum", "almarhum",
    "allahyarham", "posthumous",
]


def _is_deceased_from_risk(risk: dict) -> bool:
    """Return True if risk data suggests person has died."""
    text = " ".join([
        risk.get("risk_notes", ""),
        " ".join(risk.get("controversies", [])),
        " ".join(risk.get("reputational_flags", [])),
        " ".join(risk.get("legal_issues", [])),
    ]).lower()
    return any(kw in text for kw in _DECEASED_KEYWORDS)


def phase3_expand_career(person: dict, company_name: str,
                          provider: str, model: str) -> list[dict]:
    """Second-pass API call to find missing career history for a sparse profile."""
    name       = person.get("full_name", "")
    honorifics = person.get("name_honorifics", "")
    role_title = person.get("current_primary_role", "")
    num_roles  = len(person.get("roles", []))
    years      = person.get("years_total_experience", 0) or 0
    today      = datetime.now().strftime("%d %B %Y")

    prompt = SPARSE_EXPAND_PROMPT.format(
        name=name, honorifics=honorifics, role_title=role_title,
        company_name=company_name, num_roles=num_roles, years=years, today=today,
    )

    if provider == "anthropic":
        raw = call_anthropic(prompt, model=model)
    elif provider == "gemini":
        raw = call_gemini(prompt, model=model)
    elif provider == "deepseek":
        raw = call_deepseek(prompt, model=model, max_tokens=4000)
    else:
        raw = call_perplexity(prompt, model=model, max_tokens=4000)

    try:
        roles = parse_json_array(raw)
        return [r for r in roles if isinstance(r, dict)]
    except Exception as e:
        print(f"  WARN: sparse expand parse failed for {name}: {e}", file=sys.stderr)
        return []


def phase2_get_people_list(company_name: str, website: str,
                           provider: str = "anthropic", model: str = None, org_id: str = "") -> list[dict]:
    """Get complete people list from org website using the specified provider."""
    p2_model = model or (PHASE2_MODEL if provider == "anthropic" else
                         ("gemini-2.0-flash" if provider == "gemini" else
                          ("deepseek-v4-flash" if provider == "deepseek" else
                           (PHASE2_MODEL if provider == "firecrawl" else "sonar-pro"))))
    print(f"\n  [Phase 2] Getting people list via {provider}/{p2_model} ({website})...")
    year = datetime.now().year

    if provider == "firecrawl":
        # Scrape website → extract with Haiku (no web_search — content already scraped)
        FC_MAX_CHARS = 20000
        markdown = scrape_with_firecrawl(website or company_name, company_name,
                                         max_chars=FC_MAX_CHARS, org_id=org_id)
        extract_prompt = (
            f"Below is scraped content from {company_name}'s website.\n"
            f"Extract ALL people mentioned with their roles into a JSON array.\n"
            f"Each item: {{\"full_name\": \"...\", \"current_primary_role\": \"...\", "
            f"\"name_honorifics\": \"...\"}}\n"
            f"NAME RULES: give each person's COMPLETE name exactly as written — never "
            f"truncate, shorten, reorder, or drop any part. Keep all parts of Chinese "
            f"names in order (e.g. 'Lee Lay Liang') and the full bin/binti chain of Malay "
            f"names. 'name_honorifics' holds only titles (Tan Sri/Datuk/Dr/etc), never a "
            f"name word. If you cannot find a person's full name, omit them — never output "
            f"a single-word or partial name.\n"
            f"Return ONLY the JSON array, no explanation.\n\n"
            f"{markdown[:FC_MAX_CHARS]}"
        )
        raw = call_anthropic(extract_prompt, model=PHASE2_MODEL, use_tools=False)
    else:
        prompt = PEOPLE_LIST_PROMPT.format(company_name=company_name, website=website or company_name, year=year)
        if provider == "anthropic":
            raw = call_anthropic(prompt, model=p2_model)
        elif provider == "searxng":
            raw = call_searxng_gemini_roster(prompt, company_name, year)
        elif provider == "gemini":
            raw = call_gemini(prompt, model=p2_model)
        elif provider == "deepseek":
            raw = call_deepseek(prompt, model=p2_model, max_tokens=4000)
        else:
            raw = call_perplexity(prompt, model=p2_model, max_tokens=4000)

    try:
        people = parse_json_array(raw)
        # Drop garbage/incomplete names before they ever become profiles
        clean, dropped = [], 0
        for p in people:
            ok, why = valid_person_name(p.get("full_name", ""))
            if ok:
                clean.append(p)
            else:
                dropped += 1
                print(f"  [Phase 2] Dropped invalid name: {why}", file=sys.stderr)
        if dropped:
            print(f"  [Phase 2] Dropped {dropped} invalid/garbage name(s)")
        people = clean
        # Deduplicate by normalised name
        seen, unique = set(), []
        for p in people:
            key = re.sub(r"\s+", " ", p.get("full_name", "").lower().strip())
            if key and key not in seen:
                seen.add(key)
                unique.append(p)
        if len(unique) < len(people):
            print(f"  [Phase 2] Removed {len(people) - len(unique)} duplicates")
        print(f"  [Phase 2] Found {len(unique)} unique people")
        return unique
    except Exception as e:
        print(f"  [Phase 2] ERROR parsing people list: {e}", file=sys.stderr)
        return []


# ---------------------------------------------------------------------------
# Phase 3 — Deep profile each person
# ---------------------------------------------------------------------------

PROFILE_PROMPT = """You are building a talent profile for a Malaysian leadership intelligence database.

Person: {name} ({honorifics})
Current role: {role_title}
Company: {company_name} (org_id: {org_id})
Today's date: {today}

Search for detailed information about this person:
- LinkedIn profile
- Official company bio
- News articles and press releases
- Annual reports
- Board announcements

Return a single JSON object (not an array) with this schema:

{{
  "full_name": "{name}",
  "name_honorifics": "{honorifics}",
  "preferred_name": "<shorter common form if any>",
  "gender": "Male | Female",
  "estimated_age": <integer>,
  "nationality": "Malaysian | etc",
  "location": "Kuala Lumpur, Malaysia",
  "current_primary_role": "{role_title}",
  "current_primary_org": "{company_name}",
  "current_primary_org_id": "{org_id}",
  "career_stage": "Pinnacle | Senior Executive | Executive | Portfolio | Mid-career",
  "years_total_experience": <integer>,
  "years_in_current_role": <integer>,
  "num_employers": <integer>,
  "num_current_boards": <integer>,
  "num_past_boards": <integer>,
  "avg_tenure_years": <integer>,
  "longest_tenure_years": <integer>,
  "industry_experience": "<comma-separated sectors with years>",
  "career_trajectory_summary": "<2-3 sentence career arc>",
  "last_job_change_year": <integer>,
  "education_summary": "<degrees with institutions>",
  "key_qualifications": "<short qualification labels>",
  "core_skills": "<comma-separated>",
  "languages": "<comma-separated>",
  "notable_achievements": "<bullet-style summary>",
  "public_presence_level": "Low | Medium | Medium-High | High | Very High",
  "media_visibility": "<short description>",
  "published_works": "<if any>",
  "availability_signal": "High | Medium | Med-low | Limited | Low | Very Low | None (active {role_title})",
  "data_quality": "high | medium | low",
  "extraction_confidence": <0.0-1.0>,
  "source_linkedin": "<LinkedIn URL if found>",
  "source_other": "<list of source URLs>",
  "_metadata": {{
    "batch_source": "{batch_source}",
    "profiled_date": "{now_iso}",
    "last_updated": "{now_iso}",
    "profile_model": "{model_tag}",
    "research_notes": "<caveats or gaps>"
  }},
  "roles": [
    {{
      "org_id": "<canonical org_id from registry — use {org_id} for current role>",
      "organization": "<full name>",
      "role_title": "<title>",
      "role_category": "executive | board | advisory | professional_body | academic",
      "role_subcategory": "ceo | chairman | head_of_function | senior_management | non_executive_director | committee_chair | etc",
      "seniority": "Executive | Senior Management | Board | etc",
      "year_from": <integer>, "year_from_precision": "exact | estimated | unknown",
      "month_from": "",
      "year_to": <integer or null>, "year_to_precision": "exact | estimated | unknown | n_a",
      "is_current": <bool>,
      "status": "active | ended",
      "tenure_years": <integer>,
      "tenure_display": "<human-readable>",
      "concurrent": <bool>,
      "primary_role": <bool>,
      "employment_type": "full_time | part_time | non_executive | honorary | ex_officio",
      "scope": "Global | Regional | National",
      "sector_transition": "same | adjacent | diff",
      "move_type": "promotion | lateral | first_role | concurrent_appointment",
      "source": "<source URL>",
      "source_confidence": <0.0-1.0>,
      "notes": ""
    }}
  ]
}}

Return ONLY the JSON object. No preamble, no markdown fences.
If data is incomplete, use data_quality "low" and extraction_confidence 0.3 — never refuse to output.
"""


def phase3_profile_person(stub: dict, company_name: str, org_id: str, batch_source: str,
                           provider: str, model: str) -> dict | None:
    """Deep profile a single person given their name and role."""
    name = stub.get("full_name", "")
    honorifics = stub.get("name_honorifics", "")
    role_title = stub.get("role_title", "")
    today = datetime.now().strftime("%d %B %Y")
    now_iso = datetime.now(timezone.utc).isoformat()
    model_tag = f"{provider}/{model}"

    prompt = PROFILE_PROMPT.format(
        name=name, honorifics=honorifics, role_title=role_title,
        company_name=company_name, org_id=org_id,
        batch_source=batch_source, now_iso=now_iso, model_tag=model_tag, today=today,
    )

    if provider in ("anthropic", "firecrawl"):
        raw = call_anthropic(prompt, model=model)
    elif provider == "searxng":
        raw = call_searxng_gemini(prompt, name=name, org=company_name, model=model)
    elif provider == "gemini":
        raw = call_gemini(prompt, model=model)
    elif provider == "deepseek":
        raw = call_deepseek(prompt, model=model, max_tokens=6000)
    else:
        raw = call_perplexity(prompt, model=model, max_tokens=6000)

    try:
        person = parse_json_object(raw)
        # Ensure metadata is stamped
        meta = person.setdefault("_metadata", {})
        meta["batch_source"] = batch_source
        meta["profile_model"] = model_tag
        meta["last_updated"] = now_iso
        return person
    except Exception as e:
        print(f"  WARN: could not parse profile for {name}: {e}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# Phase 4 — Risk scan per person
# ---------------------------------------------------------------------------

RISK_PROMPT = """You are conducting a reputational and legal risk scan on a Malaysian public figure.

Person: {name}
Current role: {role} at {org}
Today: {today}

Search for adverse public information using these terms:
"{name} scandal", "{name} corruption", "{name} charged", "{name} investigated",
"{name} MACC", "{name} misconduct", "{name} lawsuit", "{name} controversy",
"{name} fraud", "{name} bribery", "{name} arrested", "{name} convicted"

Return a single JSON object:
{{
  "controversies": ["<public controversy or allegation — empty list if none>"],
  "legal_issues": ["<litigation, criminal charges, court proceedings>"],
  "regulatory_actions": ["<regulatory sanctions or enforcement actions>"],
  "reputational_flags": ["<media criticism, political controversy, failed ventures>"],
  "risk_level": "None | Low | Medium | High",
  "risk_notes": "<plain-English summary, or 'No adverse findings as of {today}' if clean>",
  "risk_sources": ["<source URLs>"],
  "scanned_date": "{now_iso}"
}}

Rules: None = no adverse findings. Low = minor/unverified. Medium = confirmed without legal consequence. High = criminal charges or major sanctions.
Return ONLY the JSON object.
"""


def phase4_risk_scan(person: dict, provider: str, model: str) -> dict | None:
    """Risk scan a single person, return risk_profile dict."""
    name = person.get("full_name") or person.get("name", "")
    role = person.get("current_primary_role", "")
    org = person.get("current_primary_org", "")
    today = datetime.now().strftime("%d %B %Y")
    now_iso = datetime.now(timezone.utc).isoformat()

    prompt = RISK_PROMPT.format(name=name, role=role, org=org, today=today, now_iso=now_iso)

    if provider in ("anthropic", "firecrawl"):
        raw = call_anthropic(prompt, model=model)
    elif provider == "gemini":
        raw = call_gemini(prompt, model=model)
    elif provider == "deepseek":
        raw = call_deepseek(prompt, model=model, max_tokens=2048)
    else:
        raw = call_perplexity(prompt, model="sonar-pro", max_tokens=2048)

    try:
        risk = parse_json_object(raw)
        if "scanned_date" not in risk:
            risk["scanned_date"] = now_iso
        return risk
    except Exception as e:
        print(f"  WARN: could not parse risk for {name}: {e}", file=sys.stderr)
        return None


# ---------------------------------------------------------------------------
# Main orchestrator
# ---------------------------------------------------------------------------

def cmd_resparse(provider: str, model: str, workers: int, force: bool) -> int:
    """Re-research all people files that have sparse role histories."""
    sparse = []
    for fpath in sorted(PEOPLE_DIR.glob("*.json")):
        try:
            d = json.loads(fpath.read_text(encoding="utf-8"))
            if d.get("deceased"):
                continue
            roles = d.get("roles", [])
            years = d.get("years_total_experience") or 0
            already_expanded = d.get("_metadata", {}).get("sparse_expanded", False)
            if len(roles) < 3 and years >= 20 and (force or not already_expanded):
                sparse.append((fpath, d))
        except Exception:
            continue

    print(f"\n=== Resparse: {len(sparse)} sparse profile(s) to expand ===\n")
    if not sparse:
        print("  Nothing to do.")
        return 0

    _lock = threading.Lock()

    def _expand_one(args_tuple):
        idx, (fpath, person) = args_tuple
        name    = person.get("full_name", fpath.stem)
        company = person.get("current_primary_org", "")
        roles   = person.get("roles", [])
        years   = person.get("years_total_experience") or 0
        with _lock:
            print(f"  [{idx:>2}/{len(sparse)}] Expanding {name} ({len(roles)} roles, {years}y)...")

        extra = phase3_expand_career(person, company, provider, model)
        if extra:
            seen = {(r.get("organization", "").lower(), r.get("role_title", "").lower())
                    for r in roles}
            added = 0
            for r in extra:
                key = (r.get("organization", "").lower(), r.get("role_title", "").lower())
                if key not in seen:
                    roles.append(r)
                    seen.add(key)
                    added += 1
            roles.sort(key=lambda r: (not r.get("is_current", False), -(r.get("year_from") or 0)))
            person["roles"] = roles
            person.setdefault("_metadata", {})["sparse_expanded"] = True
            person["_metadata"]["last_updated"] = datetime.now(timezone.utc).isoformat()
            if len(roles) >= 3:
                person["_metadata"].pop("sparse_roles", None)
            with open(fpath, "w", encoding="utf-8") as f:
                json.dump(person, f, indent=2, ensure_ascii=False)
            with _lock:
                print(f"  [{idx:>2}/{len(sparse)}] [+{added}] {name} now has {len(roles)} roles")
        else:
            person.setdefault("_metadata", {})["sparse_expanded"] = True
            person.setdefault("_metadata", {})["sparse_roles"] = True
            with open(fpath, "w", encoding="utf-8") as f:
                json.dump(person, f, indent=2, ensure_ascii=False)
            with _lock:
                print(f"  [{idx:>2}/{len(sparse)}] [no extra found] {name}")

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = [ex.submit(_expand_one, (i, item)) for i, item in enumerate(sparse, 1)]
        for fut in as_completed(futures):
            fut.result()

    print(f"\n  Done. Rebuild data.json with: python build_data.py")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="4-phase talent pipeline per company")
    parser.add_argument("company", nargs="?", default="",
                        help="Company name, e.g. 'Khazanah Nasional Berhad' (omit with --resparse)")
    parser.add_argument("--resparse", action="store_true",
                        help="Re-expand all people with < 3 roles and ≥ 20y experience")
    parser.add_argument("--batch-name", help="Override batch_source slug")
    parser.add_argument("--org-id", default="", help="Canonical org_id for this company")
    parser.add_argument("--no-confirm", action="store_true", help="Auto-save without confirmation")
    parser.add_argument("--force-overwrite", action="store_true", help="Overwrite existing person files")
    parser.add_argument("--provider", choices=["anthropic", "perplexity", "gemini", "firecrawl", "deepseek", "searxng"], default="gemini",
                        help="searxng = SearXNG discovers bio pages, Gemini extracts (no grounding, approx 80pct cheaper)")
    parser.add_argument("--model", default=None)
    parser.add_argument("--skip-risk", action="store_true", help="Skip Phase 4 risk scan")
    parser.add_argument("--phases", default=None,
                        help="Comma-separated phases to run, e.g. '1,2,3' (default: all)")
    parser.add_argument("--workers", type=int, default=5,
                        help="Parallel workers for Phase 3 & 4 (default: 5)")
    args = parser.parse_args()

    if args.model is None:
        if args.provider == "perplexity":
            args.model = "sonar-pro"
        elif args.provider == "gemini":
            args.model = "gemini-2.0-flash"
        elif args.provider == "firecrawl":
            args.model = PHASE2_MODEL  # Haiku for extraction
        elif args.provider == "deepseek":
            args.model = "deepseek-v4-flash"
        elif args.provider in ("gemini", "searxng"):
            args.model = "gemini-2.0-flash"
        else:
            args.model = "claude-sonnet-4-6"

    # Standalone resparse mode
    if args.resparse:
        return cmd_resparse(args.provider, args.model, args.workers, args.force_overwrite)

    if not args.company:
        parser.error("company name is required (or use --resparse)")

    run_phases = set(range(1, 5))
    if args.phases:
        run_phases = {int(p) for p in args.phases.split(",")}
    if args.skip_risk:
        run_phases.discard(4)

    batch_source = args.batch_name or slugify(args.company)
    print(f"\n=== Pipeline: {args.company} (batch: {batch_source}) ===\n")

    orgs_data = load_orgs()

    # --- Phase 1: Ensure website ---
    website = ""
    if 1 in run_phases:
        if args.org_id:
            website = phase1_ensure_website(args.org_id, orgs_data)
            orgs_data = load_orgs()  # reload in case it was updated
        else:
            print("  [Phase 1] No org_id provided — skipping website lookup")

    # Always try to load website from orgs.json when Phase 1 is skipped
    if not website and args.org_id:
        org = orgs_data.get("organisations", {}).get(args.org_id, {})
        website = org.get("website", "")
        if website:
            print(f"  Using website from orgs.json: {website}")

    # Stubs file — persists phase 2 output so phase 3 can load it in a separate run
    OUTPUT_DIR = ROOT / "output"
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    stubs_file = OUTPUT_DIR / f"_stubs_{batch_source}.json"

    # --- Phase 2: Get people list ---
    people_stubs: list[dict] = []
    if 2 in run_phases:
        print(f"\n{'='*60}")
        print(f"Phase 2 — People List")
        print(f"{'='*60}")
        people_stubs = phase2_get_people_list(args.company, website, args.provider, args.model,
                                              org_id=args.org_id)
        if not people_stubs:
            print("  ERROR: No people found in Phase 2 — aborting", file=sys.stderr)
            return 1

        # Apply denylist (config/denylist.json) — drop names that should never
        # be flagged as current at this org (past board members, ghosts, etc.)
        denylist_file = ROOT / "config" / "denylist.json"
        if denylist_file.exists():
            try:
                deny_data = json.loads(denylist_file.read_text(encoding="utf-8"))
                # Per-batch denylist: { "khazanah": ["mohaiyani shamsudin", ...] }
                batch_denied = [n.lower() for n in deny_data.get(args.batch_name or "", [])]
                # Global denylist applies everywhere
                global_denied = [n.lower() for n in deny_data.get("_global", [])]
                all_denied = batch_denied + global_denied
                if all_denied:
                    before = len(people_stubs)
                    people_stubs = [
                        s for s in people_stubs
                        if not any(d in (s.get("full_name","") or "").lower() for d in all_denied)
                    ]
                    dropped = before - len(people_stubs)
                    if dropped:
                        print(f"  [Phase 2] Denylist removed {dropped} name(s)")
            except Exception as e:
                print(f"  [Phase 2] WARN: denylist load failed: {e}", file=sys.stderr)

        # Save stubs so phase 3 can load them in a separate run
        stubs_file.write_text(json.dumps(people_stubs, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n  People found:")
        for i, s in enumerate(people_stubs, 1):
            print(f"    {i:2d}. {s.get('full_name','?'):<40} [{s.get('role_title','')}]")

    # --- Phase 3: Deep profile each person ---
    profiles: list[dict] = []
    if 3 in run_phases:
        print(f"\n{'='*60}")
        print(f"Phase 3 — Deep Profile ({len(people_stubs)} people)")
        print(f"{'='*60}")

        if not people_stubs:
            # Load stubs saved by phase 2 (supports running phases separately)
            if stubs_file.exists():
                people_stubs = json.loads(stubs_file.read_text(encoding="utf-8"))
                print(f"  Loaded {len(people_stubs)} stubs from {stubs_file.name}")
            else:
                # Last resort: rebuild stubs from existing people files
                for f in sorted(PEOPLE_DIR.glob("*.json")):
                    try:
                        d = json.loads(f.read_text(encoding="utf-8"))
                        if d.get("_metadata", {}).get("batch_source") == batch_source:
                            people_stubs.append({
                                "full_name": d.get("full_name", ""),
                                "name_honorifics": d.get("name_honorifics", ""),
                                "role_title": d.get("current_primary_role", ""),
                            })
                    except Exception:
                        continue
                print(f"  Loaded {len(people_stubs)} stubs from people/ dir (no stubs file found)")

        _p3_lock = threading.Lock()
        FRESH_DAYS = 90  # skip profiles updated within this many days

        def _profile_one(args_tuple):
            idx, stub = args_tuple
            name = stub.get("full_name", "?")
            # Skip-if-fresh check
            if not args.force_overwrite:
                slug = slugify(name)
                existing = PEOPLE_DIR / f"{slug}.json"
                if existing.exists():
                    try:
                        d = json.loads(existing.read_text(encoding="utf-8"))
                        lu = d.get("_metadata", {}).get("last_updated") or \
                             d.get("_metadata", {}).get("profiled_date") or ""
                        if lu:
                            age = (datetime.now(timezone.utc) -
                                   datetime.fromisoformat(lu.replace("Z", "+00:00"))).days
                            if age < FRESH_DAYS:
                                with _p3_lock:
                                    print(f"  [{idx:>2}/{len(people_stubs)}] [SKIP {age}d] {name}")
                                return None
                    except Exception:
                        pass
            # Call API
            person = phase3_profile_person(
                stub, args.company, args.org_id, batch_source, args.provider, args.model
            )
            if not person:
                with _p3_lock:
                    print(f"  [{idx:>2}/{len(people_stubs)}] [FAIL] {name}")
                return None

            # Sparse-role expansion
            roles = person.get("roles", [])
            years = person.get("years_total_experience") or 0
            if len(roles) < 3 and years >= 20:
                with _p3_lock:
                    print(f"  [{idx:>2}/{len(people_stubs)}] [SPARSE] {name} — "
                          f"{len(roles)} role(s) for {years}y exp, expanding...")
                extra = phase3_expand_career(person, args.company, args.provider, args.model)
                if extra:
                    seen = {((r.get("organization") or "").lower(), (r.get("role_title") or "").lower())
                            for r in roles}
                    for r in extra:
                        key = ((r.get("organization") or "").lower(), (r.get("role_title") or "").lower())
                        if key not in seen:
                            roles.append(r)
                            seen.add(key)
                    roles.sort(key=lambda r: (not r.get("is_current", False), -(r.get("year_from") or 0)))
                    person["roles"] = roles
                    person.setdefault("_metadata", {})["sparse_expanded"] = True
                    with _p3_lock:
                        print(f"  [{idx:>2}/{len(people_stubs)}] [EXPANDED] {name} — "
                              f"now {len(roles)} role(s)")
                if len(person.get("roles", [])) < 3:
                    person.setdefault("_metadata", {})["sparse_roles"] = True

            with _p3_lock:
                print(f"  [{idx:>2}/{len(people_stubs)}] [OK] {name} ({len(person.get('roles',[]))} roles)")
            return person

        print(f"  Running {args.workers} workers in parallel...\n")
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = [ex.submit(_profile_one, (i, s)) for i, s in enumerate(people_stubs, 1)]
            for fut in as_completed(futures):
                result = fut.result()
                if result:
                    profiles.append(result)

        if not profiles:
            print("  ERROR: No profiles generated", file=sys.stderr)
            return 1

        print(f"\n  Profiled {len(profiles)}/{len(people_stubs)} people")

        if not args.no_confirm:
            ans = input(f"\nSave {len(profiles)} profiles? [y/N] ").strip().lower()
            if ans != "y":
                print("Aborted.")
                return 0

        for person in profiles:
            path = write_person_json(person, force=args.force_overwrite)
            if path:
                print(f"  [saved] {path.name}")

    # --- Phase 4: Risk scan ---
    if 4 in run_phases:
        print(f"\n{'='*60}")
        print(f"Phase 4 — Risk Scan")
        print(f"{'='*60}")

        # Load saved people for this batch
        batch_files = [
            f for f in sorted(PEOPLE_DIR.glob("*.json"))
            if json.loads(f.read_text(encoding="utf-8")).get("_metadata", {}).get("batch_source") == batch_source
        ]

        _p4_lock = threading.Lock()
        RISK_FRESH_DAYS = 90
        # Phase 4 uses plain sonar (5x cheaper than sonar-pro; search is sufficient)
        risk_provider = "perplexity"
        risk_model    = "sonar"

        def _risk_one(args_tuple):
            idx, fpath = args_tuple
            person = json.loads(fpath.read_text(encoding="utf-8"))
            name = person.get("full_name", fpath.stem)
            # Skip-if-fresh
            if not args.force_overwrite:
                rp = person.get("risk_profile", {})
                sd = rp.get("scanned_date") or rp.get("risk_scanned_date") or ""
                if sd:
                    try:
                        age = (datetime.now(timezone.utc) -
                               datetime.fromisoformat(sd.replace("Z", "+00:00"))).days
                        if age < RISK_FRESH_DAYS:
                            with _p4_lock:
                                print(f"  [{idx:>2}/{len(batch_files)}] [SKIP {age}d] {name}")
                            return
                    except Exception:
                        pass
            # Call API
            risk = phase4_risk_scan(person, risk_provider, risk_model)
            if risk:
                person["risk_profile"] = risk
                # Deceased detection
                if _is_deceased_from_risk(risk):
                    person["deceased"] = True
                    with _p4_lock:
                        print(f"  [{idx:>2}/{len(batch_files)}] [DECEASED] {name} — marked from risk scan")
                with _p4_lock:
                    with open(fpath, "w", encoding="utf-8") as f:
                        json.dump(person, f, indent=2, ensure_ascii=False)
                level = risk.get("risk_level", "?")
                tag = " ☠ DECEASED" if person.get("deceased") else ""
                with _p4_lock:
                    print(f"  [{idx:>2}/{len(batch_files)}] [{level}]{tag} {name} — {risk.get('risk_notes','')[:70]}")
            else:
                with _p4_lock:
                    print(f"  [{idx:>2}/{len(batch_files)}] [FAIL] {name}")

        print(f"  Running {args.workers} workers in parallel...\n")
        with ThreadPoolExecutor(max_workers=args.workers) as ex:
            futures = [ex.submit(_risk_one, (i, fp)) for i, fp in enumerate(batch_files, 1)]
            for fut in as_completed(futures):
                fut.result()

    # --- Auto-build CSVs ---
    print(f"\n{'='*60}")
    print("Building CSVs...")
    build_cmd = [sys.executable, str(Path(__file__).parent / "build_csvs.py")]
    if batch_source:
        build_cmd += ["--batch", batch_source]
    subprocess.run(build_cmd, cwd=str(ROOT))

    print(f"\n=== Done: {args.company} ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
