"""
news_check.py -- Google News RSS sweep for boardroom changes (free, no key).

The eyeball layer for roster runs: pulls recent news headlines for a company
(EN + BM queries) so appointments/resignations/deaths that the company's own
website hasn't caught up with are visible next to the roster diff. Born from
a real miss: FGV's site omitted its GCEO (he'd resigned in March 2026) and
the roster was initially backfilled from a 16-month-old press release --
one Google News query would have caught it instantly.

Usage:
    python scripts/news_check.py "FGV Holdings"                    # print headlines
    python scripts/news_check.py "FGV Holdings" --person "Mohd Nazrul Izam"
    python scripts/news_check.py "FGV Holdings" --days 180
    python scripts/news_check.py "FGV Holdings" --attach output/proposals/fgv_..._roster_2026-07-17.json
"""

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import quote

import requests

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

# EN + BM boardroom-change vocabularies. Google News matches any of the OR'd
# terms; the two locales surface different outlets (The Edge vs BH/Utusan).
QUERIES = [
    ('en', '"{q}" (CEO OR chairman OR director OR appointed OR resigns OR "steps down" OR passes)'),
    ('ms', '"{q}" (dilantik OR "letak jawatan" OR pengerusi OR "ketua pegawai eksekutif" OR meninggal)'),
]
LOCALE = {"en": "hl=en-MY&gl=MY&ceid=MY:en", "ms": "hl=ms-MY&gl=MY&ceid=MY:ms"}


def fetch_news(query: str, days: int) -> dict:
    if days <= 0:
        raise ValueError("days must be positive")
    checked_at = datetime.now(timezone.utc)
    cutoff = checked_at - timedelta(days=days)
    seen, items, errors, completed = set(), [], [], []
    for lang, template in QUERIES:
        q = template.format(q=query)
        url = (f"https://news.google.com/rss/search?q={quote(q)}"
               f"&{LOCALE[lang]}")
        try:
            r = requests.get(url, timeout=20,
                             headers={"User-Agent": "Mozilla/5.0"})
            r.raise_for_status()
            root = ET.fromstring(r.content)
            if root.tag != "rss" or root.find("channel") is None:
                raise ValueError("response is not a valid RSS feed")
            completed.append(lang)
        except Exception as e:
            errors.append({"lang": lang, "error": f"{type(e).__name__}: {e}"})
            continue
        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            link  = (item.findtext("link") or "").strip()
            pub   = item.findtext("pubDate") or ""
            src_el = item.find("{https://news.google.com/rss}source")
            if src_el is None:
                src_el = item.find("source")
            source = (src_el.text or "").strip() if src_el is not None else ""
            try:
                dt = parsedate_to_datetime(pub)
                if dt.tzinfo is None:
                    raise ValueError("publication date has no timezone")
                if not title or not link:
                    raise ValueError("headline missing title or link")
            except Exception as exc:
                errors.append({"lang": lang, "error": f"invalid headline: {exc}"})
                continue
            if dt < cutoff or dt > checked_at + timedelta(minutes=5):
                continue
            key = title.lower()[:80]
            if key in seen:
                continue
            seen.add(key)
            items.append({"date": dt.date().isoformat(), "title": title,
                          "source": source, "link": link, "lang": lang})
    items.sort(key=lambda x: x["date"], reverse=True)
    status = ("failed" if not completed else "partial" if errors else
              "success_with_results" if items else "success_empty")
    return {"query": query, "checked_at": checked_at.isoformat(), "window_days": days,
            "status": status, "completed_languages": completed, "errors": errors, "items": items}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("company")
    ap.add_argument("--person", action="append", default=[],
                    help="additional per-person query (repeatable)")
    ap.add_argument("--days", type=int, default=120)
    ap.add_argument("--attach", default=None,
                    help="proposals JSON file to write a news_context section into")
    ap.add_argument("--limit", type=int, default=15, help="max headlines per query")
    args = ap.parse_args(argv)
    if args.limit < 1 or args.days < 1:
        ap.error("--limit and --days must be positive")

    all_news, results = {}, {}
    for q in [args.company] + args.person:
        result = fetch_news(q, args.days)
        results[q] = result
        items = result["items"][:args.limit]
        all_news[q] = items
        print(f"  News status: {result['status']}")
        for error in result["errors"]:
            print(f"  {error['lang']}: {error['error']}", file=sys.stderr)
        print(f"\n=== {q} (last {args.days} days, {len(items)} headlines) ===")
        for it in items:
            print(f"  {it['date']}  [{it['source']}]  {it['title']}")
        if not items and result["status"] == "success_empty":
            print("  (no headlines found in successful feeds)")

    if args.attach:
        p = Path(args.attach)
        d = json.loads(p.read_text(encoding="utf-8"))
        d["news_context"] = {
            "checked_at": datetime.now(timezone.utc).date().isoformat(),
            "window_days": args.days,
            "headlines": all_news,
            "query_results": results,
            "status": "complete" if all(r["status"].startswith("success_") for r in results.values()) else "incomplete",
            "display_limit": args.limit,
        }
        p.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\nattached news_context to {p}")
    return 0 if all(r["status"].startswith("success_") for r in results.values()) else 2


if __name__ == "__main__":
    sys.exit(main())
