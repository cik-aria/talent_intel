"""Check researched background facts against their sources before anything is loaded.

For every fact in results/*.jsonl (the format in var/enrich_*/SOL-BRIEF.md) this:
  1. rejects sources on sites the brief does not allow;
  2. reads the source through the general reader's access gate (robots.txt, plain GET,
     no challenge) — PDFs are downloaded once and read with pdftotext;
  3. checks the quote appears in the source text (whitespace, case and punctuation
     variants ignored);
  4. checks the value is supported by its own quote (e.g. age 58 -> "58" in the quote).
  5. requires a content-bound Jev score of at least 0.8; missing/error/low scores are held.

Writes <results>/<name>.verified.jsonl (each fact with verdict + evaluation receipt),
and <name>.held.jsonl for review. Nothing is written to PocketBase. Set TYPESAFE_API_KEY
in the local process environment; it is never written to evidence artifacts.

Usage:
    python scripts/verify_enrichment.py var/enrich_202610/results/p3-part1.jsonl [...]
"""
import argparse
import html
import json
import re
import sys
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from talent_ingest.general_reader import access
from talent_ingest.general_reader.annual_report import download, pages_text
from talent_ingest.jev import Evaluator, hold_reason

# Matched as the host or a parent domain (so "x.com" doesn't catch "supermax.com.my").
NOT_ALLOWED_DOMAINS = ("bursamalaysia.com", "linkedin.com", "wikipedia.org", "facebook.com", "twitter.com",
                       "x.com", "instagram.com", "investing.com", "thestar.com.my", "nst.com.my", "wsj.com",
                       "theorg.com", "zoominfo.com", "crunchbase.com", "rocketreach.co", "i3investor.com",
                       "insage.com.my", "reuters.com", "bloomberg.com", "bernama.com")
# Matched anywhere in the host.
NOT_ALLOWED_NAMES = ("klsescreener", "marketscreener", "theedgemalaysia", "malaymail", "freemalaysiatoday")


def not_allowed(host):
    return (any(host == d or host.endswith("." + d) for d in NOT_ALLOWED_DOMAINS)
            or any(name in host for name in NOT_ALLOWED_NAMES))
CACHE = ROOT / "var" / "enrich_cache"


def norm(text):
    text = unicodedata.normalize("NFKC", html.unescape(text or "")).lower()
    text = text.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')
    text = re.sub(r"[‐-―\-]", "-", text)
    text = re.sub(r"[^\w%'&/.,-]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def html_text(body):
    body = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", body)
    return re.sub(r"(?s)<[^>]+>", " ", body)


class Sources:
    def __init__(self, bursa_store=None):
        self.gate = access.Gate()
        self.cache = {}
        from talent_ingest.bursa import EvidenceStore
        self.bursa = EvidenceStore(bursa_store) if bursa_store else None

    def verify_bursa(self, line, field, fact):
        """Explicit browser-evidence path; Bursa never falls back to plain HTTP."""
        host = urlsplit(fact['source_url']).hostname or ''
        if host != 'bursamalaysia.com' and not host.endswith('.bursamalaysia.com'):
            return None
        if self.bursa is None:
            return False, 'Bursa requires --bursa-store with captured evidence'
        from talent_ingest.bursa import company_matches, person_name
        try:
            manifest, parsed, pages = self.bursa.source(fact['source_url'], fact.get('evidence_manifest'))
            company = manifest['company']
            if (line.get('org_id') != company['org_id'] or line.get('stock_code') != company['stock_code']
                    or not company_matches(line.get('company', ''), company)):
                return False, 'Bursa company/stock/org identity mismatch'
            name = person_name(line.get('full_name') or '')
            if not name:
                return False, 'Bursa person identity required'
            quote = fact.get('quote', '')
            if pages is not None:
                page = fact.get('page')
                if isinstance(page, str) and page.isdigit(): page = int(page)
                if type(page) is not int or not 1 <= page <= len(pages):
                    return False, 'Bursa report requires a valid PDF page number'
                source = pages[page - 1]
                if not re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', person_name(quote)):
                    return False, 'Bursa quote does not identify the person'
                if field in ('appointment', 'resignation'):
                    return False, 'Bursa events require a structured change announcement'
            else:
                source = parsed['text']
                event = parsed['event']
                if field in ('appointment', 'resignation'):
                    if not event or event['event_type'] != field or person_name(event['full_name']) != name:
                        return False, 'Bursa event/person does not match the captured filing'
                    keys = ('event_type','role_title','effective_date','announcement_date','company','stock_code','announcement_id')
                    if any(fact.get(k) != event[k] for k in keys) or fact.get('value') != event['effective_date']:
                        return False, 'Bursa event differs from captured source fields'
                    if not quote or norm(quote) not in norm(source):
                        return False, 'quote not found in captured Bursa filing'
                    return True, 'source verified; identity/role approval still required'
                if person_name(parsed['fields'].get('Name','')) != name:
                    return False, 'Bursa filing does not identify the person'
                if field == 'date_of_appointment' and (not event or event['event_type'] != 'appointment'
                        or fact.get('value') != event['effective_date']):
                    return False, 'appointment date must match an explicit appointment effective date'
            if not quote or norm(quote) not in norm(source):
                return False, 'quote not found on captured Bursa source/page'
            value = (fact.get('role_title',''), fact.get('organization','')) if field == 'career_history' else fact if field == 'age' else fact.get('value')
            ok = value_supported(field, value, quote)
            return ok, 'ok' if ok else 'value not supported by its quote'
        except (ValueError, OSError, KeyError, TypeError) as exc:
            return False, 'Bursa evidence unavailable: ' + str(exc)

    def text(self, url):
        if url in self.cache:
            return self.cache[url]
        result = (None, "")
        host = urlsplit(url).netloc.lower()
        if self.bursa and (host == 'bursamalaysia.com' or host.endswith('.bursamalaysia.com')):
            try:
                _, parsed, pages = self.bursa.source(url)
                result = ('\n'.join(pages) if pages is not None else parsed['text'], 'ok')
            except (ValueError, OSError, KeyError, TypeError) as exc:
                result = (None, str(exc))
        elif not_allowed(host):
            result = (None, "source site not allowed")
        elif url.lower().split("?")[0].endswith(".pdf"):
            pdf, err = download(url, self.gate, CACHE)
            if pdf is None:
                result = (None, err or "pdf unavailable")
            else:
                try:
                    result = (pages_text(pdf, 1, 2000), "ok")
                except Exception as exc:  # noqa: BLE001 — record, don't stop the run
                    result = (None, f"pdftotext failed: {exc}")
        else:
            check = self.gate.check(url)
            if not check["allowed"]:
                result = (None, f"access gate: {check['reason']}")
            else:
                try:
                    response, body = access._get(url)
                except Exception as exc:  # noqa: BLE001 — a dropped connection is a per-source result, not a crash
                    self.cache[url] = (None, f"fetch failed: {type(exc).__name__}")
                    return self.cache[url]
                if body.lstrip().startswith("%PDF") or "pdf" in response.headers.get("Content-Type", ""):
                    pdf, err = download(url, self.gate, CACHE)
                    result = (pages_text(pdf, 1, 2000), "ok") if pdf else (None, err)
                else:
                    result = (html_text(body), "ok")
        self.cache[url] = (norm(result[0]) if result[0] else None, result[1])
        return self.cache[url]


def quote_found(quote, source):
    q = norm(quote)
    if not q:
        return False
    if q in source:
        return True
    # Allow small extraction differences (line breaks inside words, dropped symbols): every
    # run of 6 consecutive quote words must appear.
    words = q.split()
    if len(words) < 6:
        return False
    runs = [" ".join(words[i:i + 6]) for i in range(0, len(words) - 5, 3)]
    tail = " ".join(words[-6:])
    if tail not in runs:
        runs.append(tail)
    # The end of a quote is where the date or age usually sits, so it must always match.
    return tail in source and sum(r in source for r in runs) >= max(1, -(-len(runs) * 4 // 5))


MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september",
          "october", "november", "december")
# Only cues that name a gender. Honorifics such as Dato', Datuk and Tan Sri are used for women too.
GENDER_CUES = {"male": r"\b(male|he|his|him|encik|mr|tuan)\b|\ben\.",
               "female": r"\b(female|she|her|puan|ms|mrs|madam|cik|datin|toh puan)\b|\bpn\."}
SHORT_ROLES = {"ceo", "cfo", "coo", "cto", "cio", "cmo", "gm", "md", "vp", "svp", "evp"}
GENERIC = {"berhad", "bhd", "malaysia", "malaysian", "group", "holdings", "holding", "corporation", "corp", "company", "limited", "ltd", "sdn", "pte", "plc", "inc", "the", "and", "for"}
LEGAL = {"berhad", "bhd", "sdn", "group", "holdings", "holding", "corporation", "corp", "limited", "ltd", "the", "of", "and"}


def tokens_share(text, q, share):
    tokens = [t for t in norm(text).split() if (len(t) >= 3 or t in SHORT_ROLES) and t not in GENERIC]
    return bool(tokens) and sum(re.search(rf"\b{re.escape(t)}\b", q) is not None for t in tokens) / len(tokens) >= share


def org_named(org, q):
    """The organisation is in the quote by name, bracketed abbreviation or initials (e.g. BHB, TNB)."""
    if not org:
        return True
    if tokens_share(org, q, 0.5):
        return True
    abbrev = re.findall(r"\(([A-Za-z&]{2,12})\)", org)
    words = [w for w in re.findall(r"[A-Za-z]+", org)]
    initials = {"".join(w[0] for w in words).lower(), "".join(w[0] for w in words if w.lower() not in LEGAL).lower()}
    candidates = {a.lower() for a in abbrev} | {i for i in initials if len(i) >= 2}
    return any(re.search(rf"\b{re.escape(c)}\b", q) for c in candidates)


def date_in(value, q):
    m = re.match(r"(\d{4})(?:-(\d{2}))?(?:-(\d{2}))?", str(value))
    if not m:
        return str(value).lower() in q
    year, month, day = m.group(1), m.group(2), m.group(3)
    if year not in q:
        return False
    name = MONTHS[int(month) - 1] if month else ""
    if month and not re.search(rf"\b({name}|{name[:3]})\b", q) and f"/{int(month)}/" not in q \
            and f"/{month}/" not in q and f"-{month}-" not in q:
        return False
    return not day or re.search(rf"\b0?{int(day)}\b", q) is not None


def value_supported(field, value, quote):
    q = norm(quote)
    if value in (None, "", []):
        return False
    if field == "age":
        v = value.get("value") if isinstance(value, dict) else value
        return re.search(rf"\b{re.escape(str(v))}\b", q) is not None
    if field == "gender":
        return re.search(GENDER_CUES.get(str(value).lower(), r"$^"), q) is not None
    if field == "nationality":
        return re.search(rf"\b{re.escape(str(value).lower())}\b", q) is not None
    if field == "date_of_appointment":
        return date_in(value, q)
    if field == "career_history":
        role, org = value
        return tokens_share(role, q, 0.6) and org_named(org, q)
    text = str(value.get("value") if isinstance(value, dict) else value)
    return tokens_share(text, q, 0.6)


def facts_of(line):
    for field, item in (line.get("facts") or {}).items():
        for fact in (item if isinstance(item, list) else [item]):
            if isinstance(fact, dict):
                yield field, fact
    for role in line.get("career_history") or []:
        if isinstance(role, dict):
            yield "career_history", role


def evidence_context(sources, fact):
    """Use the exact captured PDF page/version, never a whole-report or live Bursa fallback."""
    host = (urlsplit(fact['source_url']).hostname or '').lower()
    if host == 'bursamalaysia.com' or host.endswith('.bursamalaysia.com'):
        if not getattr(sources, 'bursa', None):
            return None
        try:
            _, parsed, pages = sources.bursa.source(fact['source_url'], fact.get('evidence_manifest'))
            if pages is not None:
                page = fact.get('page')
                if isinstance(page, str) and page.isdigit(): page = int(page)
                if type(page) is not int or not 1 <= page <= len(pages): return None
                source = norm(pages[page - 1])
            else:
                source = norm(parsed['text'])
        except (ValueError, OSError, KeyError, TypeError):
            return None
    else:
        source, _ = sources.text(fact['source_url'])
    quote = norm(fact.get('quote', ''))
    index = source.find(quote) if source and quote else -1
    return source[max(0, index - 700):index + len(quote) + 700] if index >= 0 else None


def verify(path, sources, evaluator=None, *, rows=None):
    evaluator = evaluator or Evaluator(cache_dir=ROOT / 'var' / 'jev_cache')
    out, totals = [], {"facts": 0, "verified": 0}
    reasons = {}
    if rows is None:
        rows = [json.loads(raw) for raw in Path(path).read_text(encoding='utf-8').splitlines() if raw.strip()]
    for line in rows:
        checked = []
        for field, fact in facts_of(line):
            valid_url = isinstance(fact.get('source_url'), str) and fact['source_url'].strip()
            bursa_result = sources.verify_bursa(line, field, fact) if valid_url else (False, 'source_url_required')
            source, why = (None, '') if bursa_result is not None else sources.text(fact["source_url"])
            if bursa_result is not None:
                verdict, reason = bursa_result
            elif source is None:
                verdict, reason = False, why
            elif not quote_found(fact.get("quote", ""), source):
                verdict, reason = False, "quote not found in source"
            else:
                if field == "career_history":
                    value = (fact.get("role_title", ""), fact.get("organization", ""))
                else:
                    value = fact if field == "age" else fact.get("value")
                ok = value_supported(field, value, fact.get("quote", ""))
                verdict, reason = ok, "ok" if ok else "value not supported by its quote"
            rules_verified, rule_reason = verdict, reason
            evaluation = None
            if verdict:
                evaluation = evaluator.evaluate(line, field, fact, evidence_context(sources, fact))
                reason = hold_reason(line, field, fact, evaluation) or 'ok'
                verdict = reason == 'ok'
            totals["facts"] += 1
            totals["verified"] += verdict
            reasons[reason] = reasons.get(reason, 0) + 1
            checked.append({"field": field, "fact": fact, "verified": verdict, "reason": reason,
                            "rules_verified": rules_verified, "rule_reason": rule_reason,
                            "verification": evaluation,
                            "jev": evaluation.get('score') if evaluation else None})
        out.append({"person_id": line.get("person_id"), "full_name": line.get("full_name"),
                    **{k: line[k] for k in ('org_id', 'stock_code', 'company') if k in line},
                    "status": line.get("status"), "checks": checked})
    target = Path(path).with_suffix(".verified.jsonl")
    target.write_text("\n".join(json.dumps(o, ensure_ascii=False) for o in out) + "\n", encoding="utf-8")
    held = [{**row, 'checks': [c for c in row['checks'] if not c['verified']]} for row in out]
    held = [row for row in held if row['checks']]
    Path(path).with_suffix('.held.jsonl').write_text(
        ''.join(json.dumps(row, ensure_ascii=False) + '\n' for row in held), encoding='utf-8')
    return totals, reasons, target


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("results", nargs="+", type=Path)
    ap.add_argument("--bursa-store", type=Path, help="Read hash-checked Camofox Bursa captures; never re-fetch them over HTTP")
    args = ap.parse_args(argv)
    sources = Sources(bursa_store=args.bursa_store)
    for path in args.results:
        totals, reasons, target = verify(path, sources)
        print(f"{path.name}: {totals['verified']}/{totals['facts']} facts verified -> {target.name}")
        for reason, n in sorted(reasons.items(), key=lambda kv: -kv[1]):
            print(f"   {n:4d}  {reason}")


if __name__ == "__main__":
    raise SystemExit(main())
