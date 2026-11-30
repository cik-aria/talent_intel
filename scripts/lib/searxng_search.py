"""
searxng_search.py — Search client for a self-hosted SearXNG instance.

Used in two ways:
  1. Image search → find headshots for fetch_photos.py
  2. Text search  → find biographical pages for profile research

The SearXNG instance must have JSON format enabled. Run locally:
    docker run -d --name searxng -p 8888:8080 \
      -v /path/to/settings.yml:/etc/searxng/settings.yml \
      searxng/searxng:latest

Settings.yml must include:
    search:
      formats: [html, json]
    server:
      limiter: false

Config via env vars (.env):
    SEARXNG_URL=http://localhost:8888   (default)
"""

import os
import time
from pathlib import Path
from urllib.parse import urlparse

try:
    import requests
except ImportError:
    requests = None

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent.parent / ".env", override=False)
except ImportError:
    pass

SEARXNG_URL = os.getenv("SEARXNG_URL", "http://localhost:8888").rstrip("/")

HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; TalentPipeline/1.0)"}

# Domains to penalise in image scoring
BAD_IMG_DOMAINS = {
    "pinterest", "pinimg", "shutterstock", "alamy", "gettyimages",
    "depositphotos", "istockphoto", "pexels", "unsplash",
    "freepik", "flaticon", "lucide", "heroicons",
}
GOOD_IMG_DOMAINS = {
    "theedgemarkets", "theedgemalaysia", "thestar", "nst.com.my",
    "businesstoday", "malaysiakini", "bernama", "themalaysianreserve",
    "khazanah", "bursamalaysia", "kwsp", "pnb.com.my",
    "bloomberg", "reuters", "channelnewsasia", "scoop.my",
    "krinstitute", "weforum", "linkedin",
    "wikipedia", "wikimedia",
}


def is_available() -> bool:
    """Quick ping to check if SearXNG is reachable."""
    if requests is None:
        return False
    try:
        r = requests.get(f"{SEARXNG_URL}/healthz", timeout=3)
        return r.status_code in (200, 405)
    except Exception:
        try:
            r = requests.get(SEARXNG_URL, timeout=3)
            return r.status_code == 200
        except Exception:
            return False


def search_text(query: str, max_results: int = 10,
                engines: str = "") -> list[dict]:
    """
    Full-text search. Returns list of:
      {title, url, content, engine, score}
    """
    if requests is None:
        return []
    params = {
        "q":      query,
        "format": "json",
        "categories": "general",
    }
    if engines:
        params["engines"] = engines
    try:
        r = requests.get(f"{SEARXNG_URL}/search",
                         params=params, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return []
        return r.json().get("results", [])[:max_results]
    except Exception:
        return []


def search_images(query: str, max_results: int = 20) -> list[dict]:
    """
    Image search. Returns list of:
      {title, url, img_src, thumbnail_src, source, score}
    Sorted by relevance score (good domains first, bad penalised).
    """
    if requests is None:
        return []
    params = {
        "q":          query,
        "format":     "json",
        "categories": "images",
    }
    try:
        r = requests.get(f"{SEARXNG_URL}/search",
                         params=params, headers=HEADERS, timeout=15)
        if r.status_code != 200:
            return []
        items = r.json().get("results", [])
    except Exception:
        return []

    def score(item):
        img = (item.get("img_src") or "").lower()
        src = (item.get("url") or "").lower()
        s = 0
        for d in GOOD_IMG_DOMAINS:
            if d in img or d in src:
                s += 3
        for d in BAD_IMG_DOMAINS:
            if d in img or d in src:
                s -= 5
        # Prefer named files (not just / root)
        path = urlparse(item.get("img_src","")).path
        if path and path != "/" and "." in path.split("/")[-1]:
            s += 1
        # Skip tiny or SVG
        if img.endswith(".svg") or img.endswith(".ico"):
            s -= 10
        return s

    ranked = sorted(items, key=score, reverse=True)
    return ranked[:max_results]


def find_person_photo(name: str, org: str = "",
                      min_score: int = -2) -> dict | None:
    """
    Convenience: find the best headshot for a person.
    Returns {img_src, url, title} or None.
    """
    # Strip honorifics from name for the query
    import re
    clean = re.sub(
        r"^(Tan Sri|Dato'?|Datuk|Datin|Tun|Dr\.?|Prof\.?|Ir\.?\s?|Hj\.?|"
        r"Hajjah?|Tengku|Tunku|Raja|Haji|YBhg|YB)\s+",
        "", name, flags=re.IGNORECASE
    ).strip()
    org_short = (org or "").split("(")[0].strip()[:50]

    query = f'"{clean}" {org_short} headshot portrait'.strip()
    results = search_images(query, max_results=10)

    import re
    # Name tokens to verify img_src or page title mentions them
    name_tokens = [t.lower() for t in clean.split() if len(t) >= 4]

    for item in results:
        img    = (item.get("img_src") or "").lower()
        title  = (item.get("title") or "").lower()
        src    = (item.get("url") or "").lower()

        if not img or img.endswith(".svg") or img.endswith(".ico"):
            continue
        # Must look like an image file (has extension or known image CDN)
        if not re.search(r"\.(jpg|jpeg|png|webp|avif|gif)", img):
            if "images" not in img and "photo" not in img and "media" not in img:
                continue
        # At least one name token must appear in title OR URL (img_src alone
        # often uses hashed filenames, so we don't require it there)
        name_in_context = any(t in title or t in src for t in name_tokens)
        # Also accept if a good domain is in the source URL (trusted source)
        from_good_domain = any(d in src for d in GOOD_IMG_DOMAINS)
        if name_tokens and not name_in_context and not from_good_domain:
            continue
        return {
            "img_src": item.get("img_src"),
            "url":     item.get("url"),
            "title":   item.get("title"),
            "source":  "searxng",
        }
    return None


def find_person_pages(name: str, org: str = "",
                      max_results: int = 8) -> list[dict]:
    """
    Convenience: find biographical web pages for a person.
    Returns list of {title, url, content} — ready to feed to an LLM.
    """
    import re
    clean = re.sub(
        r"^(Tan Sri|Dato'?|Datuk|Datin|Tun|Dr\.?|Prof\.?|Hj\.?|"
        r"Tengku|Tunku|Raja|Haji)\s+",
        "", name, flags=re.IGNORECASE
    ).strip()
    org_short = (org or "").split("(")[0].strip()[:50]
    query = f'"{clean}" {org_short} career biography'.strip()
    return search_text(query, max_results=max_results)
