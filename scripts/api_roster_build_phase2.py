"""
api_roster_build_phase2.py -- Phase 2: build rosters from bulk_scrape_rosters.py's
pre-fetched pages instead of calling firecrawl_map/scrape as tools mid-conversation.

Reads the latest _meta.json pointer and validates its immutable source manifest.
All dated source chunks are included within an explicit input budget. Sources
older than 24 hours, partial fetches, or legacy undated caches require refetching.
Native web search and fallback scraping remain paid operations. Roster coverage
is unverified and output is a local proposal for review.

--dry-run validates inputs without API calls or writes.
--collect-only performs paid extraction without emitting local proposals.

Usage:
    python scripts/api_roster_build_phase2.py --batch output/batch_all_remaining.txt
    python scripts/api_roster_build_phase2.py "Company Name Berhad" --dry-run
"""

import argparse
import csv
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
import sys
from pathlib import Path

import requests

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass


ROOT        = Path(__file__).resolve().parent.parent
RUNBOOK     = (ROOT / "docs" / "ROSTER_RUNBOOK.md").read_text(encoding="utf-8")
_NAME_TO_ORGID = None


def _company_org_id(company: str) -> str | None:
    global _NAME_TO_ORGID
    if _NAME_TO_ORGID is None:
        _NAME_TO_ORGID = {}
        for r in csv.DictReader(open(ROOT / "config" / "companies.csv", encoding="utf-8")):
            _NAME_TO_ORGID[r.get("company") or r.get("name")] = r.get("org_id")
    return _NAME_TO_ORGID.get(company)
FC_API      = "https://api.firecrawl.dev/v2"
FC_KEY      = os.getenv("FIRECRAWL_API_KEY")
MODEL       = "claude-sonnet-4-5"
MAX_TURNS   = 12                          # lower than phase 1's 24 -- pages are already fetched
COST_IN, COST_OUT = 3.00, 15.00
SCRAPE_DIR  = ROOT / "output" / "engine_cache" / "bulk_scrape"
COLLECT_DIR = ROOT / "output" / "engine_cache" / "api_roster_phase2"
sys.path.insert(0, str(ROOT))
from talent_ingest.artifacts import (atomic_json, build_source_message, check_source_content,
                                     load_snapshot, save_snapshot, utc_now)


def company_slug(company):
    return re.sub(r"[^a-z0-9]+", "_", company.lower()).strip("_")

SYSTEM_PROMPT = f"""You are building a company's CURRENT board + senior management
roster for the Talent Intelligence database. Follow this runbook exactly --
it is your complete instructions, including the iron date-discipline rules
(a live page's omission of a role is signal, never backfilled from older
material; datelines come from article bodies, never page chrome; corroborate
every appointment/resignation/death claim against real dated search results;
if a "recent" claim doesn't show up in search, presume it's misdated).

{RUNBOOK}

IMPORTANT -- pages have ALREADY BEEN SCRAPED for you. The user message
contains dated board-of-directors / management sources. Respect their actual
observation timestamps; retrieval alone does not establish current membership. Read them directly -- you do NOT need to call
firecrawl_map or firecrawl_scrape to get this content, it's already
below. Use firecrawl_scrape ONLY as a fallback if the provided pages
genuinely don't cover something you need (e.g. a specific press release
mentioned in a news result). It may fail if Firecrawl is out of credits
-- if so, work with what you have or escalate to needs_review, don't get
stuck retrying it.

Use web_search for Step 0 (status check) and Step 3 (news sweep) exactly
as the runbook describes -- BE ECONOMICAL, one search each is usually
enough, at most 1-2 follow-ups only when a specific claim needs
corroboration. 2-3 total searches per company should be enough for the
great majority of companies.

When you have completed the runbook's steps, call finalize_roster with
the complete result. Call finalize_roster with company_status=
"needs_review" and an empty roster if the runbook's escalation rules
apply (the provided pages don't actually contain a roster, or any other
blocking situation) -- do not guess or force an answer. You MUST call
finalize_roster to end the task."""

TOOLS = [
    {
        "name": "firecrawl_scrape",
        "description": "Fallback only -- fetch one additional page as markdown, freshly rendered. The company's main board/management pages are already provided in the user message; only use this for something genuinely missing.",
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
    {"type": "web_search_20260209", "name": "web_search", "allowed_callers": ["direct"]},
    {
        "name": "finalize_roster",
        "description": "Call this exactly once, when you have completed all runbook steps for this company (or are escalating per the runbook's escalation rules).",
        "input_schema": {
            "type": "object",
            "properties": {
                "company_status": {
                    "type": "string",
                    "enum": ["ok", "renamed", "absorbed_skip", "needs_review"],
                    "description": "ok=roster collected normally. renamed=CSV name should change (say new name in status_note). absorbed_skip=fully absorbed into an acquirer, no roster produced (say acquirer in status_note). needs_review=blocked, escalate to human (say why in status_note).",
                },
                "status_note": {"type": "string"},
                "as_at": {"type": "string", "description": "Earliest supplied roster observation date, YYYY-MM-DD"},
                "sources": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "string"},
                "roster": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "full_name": {"type": "string"},
                            "honorifics": {"type": "string"},
                            "position": {"type": "string"},
                            "section": {"type": "string", "enum": ["board", "management"]},
                            "is_independent": {"type": ["boolean", "null"]},
                        },
                        "required": ["full_name", "honorifics", "position", "section", "is_independent"],
                    },
                },
            },
            "required": ["company_status", "status_note", "as_at", "sources", "notes", "roster"],
        },
    },
]


def _fc_scrape(url: str) -> str:
    body = {"url": url, "formats": ["markdown"], "maxAge": 0, "onlyMainContent": True}
    try:
        r = requests.post(f"{FC_API}/scrape", headers={"Authorization": f"Bearer {FC_KEY}"}, json=body, timeout=180)
    except Exception as e:
        return f"ERROR: {e}"
    if not r.ok:
        return f"ERROR {r.status_code}: {r.text[:300]}"
    md = r.json().get("data", {}).get("markdown", "")
    return md if md else "ERROR: empty markdown returned"


def _strip_cache(messages):
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and "cache_control" in b:
                    del b["cache_control"]


def _mark_cache(messages):
    _strip_cache(messages)
    last = messages[-1]
    content = last["content"]
    if isinstance(content, str):
        last["content"] = [{"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}]
    else:
        blocks = list(content)
        blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
        last["content"] = blocks


def load_prefetched(slug: str) -> dict | None:
    """Require dated, hash-verified manifests; legacy undated files need a refetch."""
    meta_path = SCRAPE_DIR / slug / "_meta.json"
    if not meta_path.exists():
        return None
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if not meta.get("manifest"):
        raise ValueError("undated legacy prefetch has no source manifest; refetch sources")
    bundle = load_snapshot(meta["manifest"])
    if company_slug(bundle["company"]) != slug:
        raise ValueError("source manifest company mismatch")
    return bundle


def _organisations() -> list:
    """Organisation records from the local PocketBase snapshot; empty if there is none."""
    try:
        from talent_ingest.pocketbase import load_snapshot as load_pb
        return load_pb(ROOT / "var" / "pb_cache" / "latest.json")["collections"]["organisations"]
    except Exception:
        return []


def resolve_company_entry(entry: str, organisations: list) -> str:
    """An org_id in a batch file stands for that organisation's capture label (see scan_label)."""
    from bulk_scrape_rosters import scan_label
    for org in organisations:
        if org.get("org_id") == entry:
            return scan_label(org, organisations)
    return entry


def legal_name_note(prefetch: dict, organisations: list) -> str:
    """Tell the model the record's legal name when the short label differs from it, so an
    abbreviation such as "MAIS" is not mistaken for a different company than the website's."""
    for org in organisations or []:
        full = org.get("full_name")
        same_org = org.get("org_id") == prefetch.get("org_id")
        if same_org and full and company_slug(full) != company_slug(prefetch.get("company", "")):
            return (f"The organisation record's full legal name is: {full}. The name above is the "
                    "record's short label and may be an abbreviation; judge the website against the legal name.")
    return ""


def build_initial_message(company: str, prefetch: dict, organisations: list | None = None) -> str:
    message = build_source_message(company, prefetch)
    note = legal_name_note(prefetch, organisations)
    return message + chr(10) * 2 + note if note else message


def source_urls(value):
    """Read actual provider search-result URLs, excluding model-generated final output."""
    found = set()
    if isinstance(value, dict):
        if isinstance(value.get("url"), str):
            found.add(value["url"])
        for child in value.values():
            found.update(source_urls(child))
    elif isinstance(value, list):
        for child in value:
            found.update(source_urls(child))
    return found


def validate_roster_result(result, available_sources):
    if result.get("company_status") not in ("ok", "renamed", "absorbed_skip", "needs_review"):
        raise ValueError("invalid roster company_status")
    if not isinstance(result.get("roster"), list):
        raise ValueError("invalid roster output")
    sources = result.get("sources")
    if not isinstance(sources, list) or not all(isinstance(url, str) and url in available_sources for url in sources):
        raise ValueError("unobserved or invalid source in extraction output")
    if result["roster"] and not sources:
        raise ValueError("roster has no supporting source")
    for person in result["roster"]:
        if (not isinstance(person, dict)
                or not isinstance(person.get("full_name"), str) or not person["full_name"].strip()
                or not isinstance(person.get("position"), str) or not person["position"].strip()
                or not isinstance(person.get("honorifics"), str)
                or person.get("section") not in ("board", "management")
                or "is_independent" not in person
                or (person["is_independent"] is not None and type(person["is_independent"]) is not bool)):
            raise ValueError("invalid roster entry")
    for field in ("status_note", "notes"):
        if not isinstance(result.get(field), str):
            raise ValueError(f"invalid roster {field}")


def missing_source_names(roster, pages):
    """Conservative review gate, not proof of role, entity, or roster completeness.

    Search snippets cannot establish current membership. Spelling variants may
    require manual reconciliation rather than silently asserting an identity.
    """
    import unicodedata
    def normalize(value):
        value = unicodedata.normalize("NFKC", value).casefold()
        return " ".join(re.sub(r"[^\w]+", " ", value).split())
    texts = [" " + normalize(page["content"]) + " " for page in pages]
    return [person["full_name"] for person in roster
            if not any(" " + normalize(person["full_name"]) + " " in text for text in texts)]


def collect_roster(company: str, slug: str, *, manifest=None, org_id=None, allow_scrape=True) -> dict:
    try:
        prefetch = load_snapshot(manifest) if manifest else load_prefetched(slug)
        if manifest and (not org_id or prefetch['org_id'] != org_id or prefetch['company'] != company):
            raise ValueError('explicit source identity mismatch')
        initial_message = build_initial_message(company, prefetch, _organisations()) if prefetch else None
        problem = "No prefetched source manifest available"
    except (ValueError, OSError, KeyError, TypeError) as exc:
        prefetch = None
        problem = str(exc)
    if not prefetch:
        return {
            "company_status": "needs_review",
            "status_note": problem,
            "as_at": "", "sources": [], "notes": "", "roster": [],
            "_usage": {"input_tokens": 0, "output_tokens": 0, "search_calls": 0, "cache_read": 0, "cache_write": 0},
        }

    import anthropic
    client = anthropic.Anthropic()
    prompt = SYSTEM_PROMPT
    if not allow_scrape:
        prompt += "\nFor this run, use the supplied captures and web search only. No fallback scraping is available. Hold missing evidence rather than invent it."
    system_blocks = [{"type": "text", "text": prompt, "cache_control": {"type": "ephemeral"}}]
    tools = [dict(t) for t in TOOLS if allow_scrape or t.get("name") != "firecrawl_scrape"]
    tools[-1] = {**tools[-1], "cache_control": {"type": "ephemeral"}}

    messages = [{"role": "user", "content": initial_message}]
    available_sources = {p["url"] for p in prefetch["pages"]}
    source_manifests = [prefetch["manifest"]]
    evidence_pages = list(prefetch["pages"])
    source_chars = len(initial_message)
    search_evidence = []
    usage = {"input_tokens": 0, "output_tokens": 0, "search_calls": 0, "cache_read": 0, "cache_write": 0}

    for turn in range(MAX_TURNS):
        resp = client.messages.create(model=MODEL, max_tokens=4096, system=system_blocks, tools=tools, messages=messages)
        usage["input_tokens"]  += resp.usage.input_tokens
        usage["output_tokens"] += resp.usage.output_tokens
        usage["cache_read"]    += getattr(resp.usage, "cache_read_input_tokens", 0) or 0
        usage["cache_write"]   += getattr(resp.usage, "cache_creation_input_tokens", 0) or 0
        usage["search_calls"]  += sum(1 for b in resp.content if b.type == "server_tool_use" and b.name == "web_search")

        if getattr(resp, "stop_reason", None) in ("max_tokens", "refusal"):
            raise ValueError(f"incomplete extraction: {resp.stop_reason}; no roster staged")
        for block in resp.content:
            if block.type == "web_search_tool_result":
                evidence = block.model_dump()
                if isinstance(evidence.get("content"), dict) and evidence["content"].get("type") == "web_search_tool_result_error":
                    raise ValueError("web search failed; no roster staged: " + str(evidence["content"].get("error_code")))
                available_sources.update(source_urls(evidence))
                search_evidence.append(evidence)
        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        finalize = next((b for b in tool_uses if b.name == "finalize_roster"), None)
        if finalize:
            result = dict(finalize.input)
            validate_roster_result(result, available_sources)
            if result.get("company_status") == "ok" and not result["roster"]:
                result["company_status"] = "needs_review"
                result["status_note"] = "Extraction returned an empty roster; completeness unverified"
            if result.get("company_status") == "ok" and not search_evidence:
                result["company_status"] = "needs_review"
                result["status_note"] = "Required web search was not completed; status/news checks need review"
            result["_evidence_gaps"] = missing_source_names(result["roster"], evidence_pages)
            if result.get("company_status") == "ok" and result["_evidence_gaps"]:
                result["company_status"] = "needs_review"
                result["status_note"] = "Names lack matching fetched-page evidence: " + "; ".join(result["_evidence_gaps"])
            from talent_ingest.cimb import audit_roster
            result["_source_row_issues"] = audit_roster(result["roster"], prefetch["pages"])
            if result.get("company_status") == "ok" and result["_source_row_issues"]:
                result["company_status"] = "needs_review"
                result["status_note"] = "Structured source reconciliation failed: " + "; ".join(result["_source_row_issues"])
            result["_coverage"] = "unverified"
            result["as_at"] = prefetch["observed_at"][:10]
            result["_source_manifest"] = prefetch["manifest"]
            result["_source_manifests"] = source_manifests
            result["_search_evidence"] = search_evidence
            result["_usage"] = usage
            return result

        assistant_content = [b.model_dump() for b in resp.content]
        if not tool_uses:
            messages.append({"role": "assistant", "content": assistant_content})
            messages.append({"role": "user", "content": "Continue per the runbook, or call finalize_roster if you're done or need to escalate."})
            _mark_cache(messages)
            continue

        messages.append({"role": "assistant", "content": assistant_content})
        tool_results = []
        for tu in tool_uses:
            print(f"    [{tu.name}] {json.dumps(tu.input)[:120]}")
            if tu.name == "firecrawl_scrape" and not allow_scrape:
                raise ValueError("fallback scraping disabled for this run")
            out = _fc_scrape(tu.input["url"]) if tu.name == "firecrawl_scrape" else f"unknown tool {tu.name}"
            if tu.name == "firecrawl_scrape":
                if out.startswith("ERROR"):
                    raise ValueError("fallback source failed; no roster staged: " + out)
                check_source_content(out)
                source_chars += len(out)
                if source_chars > 120_000:
                    raise ValueError("fallback source exceeds input budget; needs split extraction")
                fallback = save_snapshot(Path(prefetch["manifest"]).parents[2], company=company,
                    org_id=prefetch["org_id"], website=prefetch["website"], failures=[],
                    pages=[{"url": tu.input["url"], "content": out, "fetched_at": utc_now()}])
                source_manifests.append(str(fallback))
                evidence_pages.append({"url": tu.input["url"], "content": out})
                available_sources.add(tu.input["url"])
            tool_results.append({"type": "tool_result", "tool_use_id": tu.id, "content": out})
        messages.append({"role": "user", "content": tool_results})
        _mark_cache(messages)

    raise RuntimeError(f"hit MAX_TURNS ({MAX_TURNS}) without finalize_roster being called")


def _collect_result(company: str, **options) -> dict:
    slug = company_slug(company)
    result = collect_roster(company, slug, **options)
    u = result["_usage"]
    cost = (u["input_tokens"]/1e6*COST_IN + u["cache_write"]/1e6*COST_IN*1.25
            + u["cache_read"]/1e6*COST_IN*0.1 + u["output_tokens"]/1e6*COST_OUT
            + u["search_calls"]/1000*10.0)
    result["cost_usd"] = cost
    result["_log"] = (
        f"  status={result['company_status']} | roster={len(result.get('roster', []))} "
        f"| tokens in={u['input_tokens']:,} cache_w={u['cache_write']:,} cache_r={u['cache_read']:,} "
        f"out={u['output_tokens']:,} searches={u['search_calls']} | cost=${cost:.3f}\n"
        f"  note: {result['status_note'][:200]}"
    )
    return result


def collect_only(company: str, **options) -> dict:
    """Keep every attempt, including provider failures, independently of latest output."""
    from uuid import uuid4
    attempt_id = uuid4().hex
    attempt_path = COLLECT_DIR / "attempts" / f"{attempt_id}.json"
    attempt = {"attempt_id": attempt_id, "company": company, "started_at": utc_now(),
               "status": "started", "model": MODEL, "cost_usd": None,
               "org_id": options.get("org_id"),
               "input_manifest": str(options["manifest"]) if options.get("manifest") else None}
    # A crash leaves an explicit started attempt, never a successful empty result.
    atomic_json(attempt_path, attempt)
    try:
        result = _collect_result(company, **options)
        result["_attempt_path"] = str(attempt_path)
        result["org_id"] = options.get("org_id")
        result["input_manifest"] = str(options["manifest"]) if options.get("manifest") else None
        attempt.update(status="completed", completed_at=utc_now(), result=result,
                       cost_usd=result["cost_usd"])
        atomic_json(attempt_path, attempt)
        result["org_id"] = options.get("org_id")
        result["input_manifest"] = str(options["manifest"]) if options.get("manifest") else None
        key = company_slug(options.get("org_id") or company)
        atomic_json(COLLECT_DIR / f"{key}.json", result)
        return result
    except Exception as exc:
        attempt.update(status="failed", completed_at=utc_now(), error=str(exc),
                       cost_note="Usage may have incurred before failure; cost unknown.")
        atomic_json(attempt_path, attempt)
        raise


def emit_diff(company: str, result: dict) -> None:
    if result.get("company_status") != "ok" or not result.get("roster"):
        return
    from agent_extract_helper import cmd_roster
    slug = company_slug(company)
    spec_path = COLLECT_DIR / f"{slug}_spec.json"
    spec_path.write_text(json.dumps({
        "company": company, "as_at": result["as_at"], "sources": result["sources"],
        "notes": result["notes"], "roster": result["roster"],
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    cmd_roster(str(spec_path))
    # Source registration is a separate reviewed operation; no implicit PB write.


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("company", nargs="?")
    ap.add_argument("--batch", type=Path)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--dry-run", action="store_true", help="Validate saved inputs only; no API calls or writes")
    ap.add_argument("--collect-only", action="store_true", help="Paid extraction, without local proposal emission")
    ap.add_argument("--only-prefetched", action="store_true", help="Select companies with a latest-source pointer")
    args = ap.parse_args(argv)
    if bool(args.company) == bool(args.batch):
        ap.error("provide exactly one company name or --batch file")
    companies = ([line.strip() for line in args.batch.read_text(encoding="utf-8").splitlines() if line.strip()]
                 if args.batch else [args.company])
    organisations = _organisations()
    companies = list(dict.fromkeys(resolve_company_entry(c, organisations) for c in companies))
    if args.only_prefetched:
        companies = [c for c in companies if (SCRAPE_DIR / company_slug(c) / "_meta.json").exists()]
    if not companies:
        print("No companies selected")
        return 2
    failed = []
    if args.dry_run:
        for company in companies:
            try:
                bundle = load_prefetched(company_slug(company))
                if not bundle:
                    raise ValueError("no source manifest")
                message = build_initial_message(company, bundle, organisations)
                print(f"READY {company}: {len(bundle['pages'])} sources, {len(message)} input chars, "
                      f"observed {bundle['observed_at']} (coverage unverified)")
            except (ValueError, OSError, KeyError, TypeError) as exc:
                failed.append(company)
                print(f"NEEDS-REVIEW {company}: {exc}")
        return 2 if failed else 0
    collected = {}
    with ThreadPoolExecutor(max_workers=max(1, min(args.workers, 10))) as pool:
        futures = {pool.submit(collect_only, c): c for c in companies}
        for future in as_completed(futures):
            company = futures[future]
            try:
                result = future.result()
                collected[company] = result
                print(f"{company}: {result['_log']}")
                if result.get("company_status") not in ("ok", "absorbed_skip"):
                    failed.append(company)
            except Exception as exc:
                failed.append(company)
                print(f"FAILED {company}: {exc}")
    if not args.collect_only:
        for company, result in collected.items():
            try:
                emit_diff(company, result)
            except Exception as exc:
                failed.append(company)
                print(f"DIFF FAILED {company}: {exc}")
    print(f"Finished: {len(companies) - len(set(failed))}/{len(companies)} successful; "
          f"{len(set(failed))} require attention")
    return 2 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
