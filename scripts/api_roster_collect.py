"""Collect company leadership rosters through the Anthropic API.

Uses Firecrawl and web search, then validates structured finalize_roster
output before passing it to the proposal helper. The runbook supplies the
collection rules. Collection does not approve or apply database changes.
Usage and batch options are available through --help."""

import argparse
import csv
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import sys
from pathlib import Path

import anthropic
import requests

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass

import engine_prototype as eng           # TODAY, _org_match_token, etc.
from agent_extract_helper import cmd_roster
from lib import org_registry

ROOT       = Path(__file__).resolve().parent.parent
RUNBOOK    = (ROOT / "docs" / "ROSTER_RUNBOOK.md").read_text(encoding="utf-8")
_NAME_TO_ORGID = None

sys.path.insert(0, str(ROOT))
from talent_ingest.artifacts import save_snapshot, utc_now  # noqa: E402 (path must be set up first)
SNAPSHOT_DIR = ROOT / "var" / "ingestion"  # shared content-addressed store


def _company_org_id(company: str) -> str | None:
    global _NAME_TO_ORGID
    if _NAME_TO_ORGID is None:
        _NAME_TO_ORGID = {}
        for r in csv.DictReader(open(ROOT / "config" / "companies.csv", encoding="utf-8")):
            _NAME_TO_ORGID[r.get("company") or r.get("name")] = r.get("org_id")
    return _NAME_TO_ORGID.get(company)


_ORGID_TO_WEBSITE = None


def _org_website(org_id: str) -> str:
    """orgs/orgs.json's website for org_id, or "" if unknown - the same registry
    org_registry.save_leadership_url already reads from. companies.csv (used by
    _company_org_id above) has no website column."""
    global _ORGID_TO_WEBSITE
    if _ORGID_TO_WEBSITE is None:
        try:
            doc = json.loads((ROOT / "orgs" / "orgs.json").read_text(encoding="utf-8"))
            _ORGID_TO_WEBSITE = {oid: o.get("website", "") for oid, o in doc.get("organisations", {}).items()}
        except (OSError, json.JSONDecodeError):
            _ORGID_TO_WEBSITE = {}
    return _ORGID_TO_WEBSITE.get(org_id, "")
FC_API     = "https://api.firecrawl.dev/v2"
FC_KEY     = os.getenv("FIRECRAWL_API_KEY")
MODEL      = "claude-sonnet-4-5"          # match the quality bar Sonnet agents proved
MAX_TURNS  = 24                           # safety valve on the tool-use loop
COST_IN, COST_OUT = 3.00, 15.00           # USD per MTok, Sonnet-tier
COLLECT_DIR = ROOT / "output" / "engine_cache" / "api_roster"
COLLECT_DIR.mkdir(parents=True, exist_ok=True)

SYSTEM_PROMPT = f"""You are collecting a company's CURRENT board + senior management
roster for the Talent Intelligence database. Follow this runbook exactly --
it is your complete instructions, including the iron date-discipline rules
(a live page's omission of a role is signal, never backfilled from older
material; datelines come from article bodies, never page chrome; corroborate
every appointment/resignation/death claim against real dated search results;
if a "recent" claim doesn't show up in search, presume it's misdated).

{RUNBOOK}

Tools available: firecrawl_map (discover URLs on a site), firecrawl_scrape
(fetch a page as markdown, always a fresh render), web_search (status
checks, news corroboration -- use it exactly as the runbook's Step 0 and
Step 3 describe). When you have completed Steps 0-4 for this company, call
finalize_roster with the complete result. Call finalize_roster with
company_status="needs_review" and an empty roster if the runbook's
escalation rules apply (no roster page found after ~4 attempts, or any
other blocking situation) -- do not guess or force an answer.

BE ECONOMICAL WITH web_search -- each call has a real cost. Budget: one
targeted search for Step 0 (status check), one for Step 3 (news sweep), and
at most 1-2 follow-ups only when a specific claim genuinely needs
corroboration (e.g. verifying a suspicious date or an ambiguous departure).
Do not issue near-duplicate searches or search speculatively "just in
case" -- 3-4 total searches per company should be enough for the great
majority of companies. This is a cost constraint, not a quality one: never
skip a search the runbook's date-discipline rules actually require."""

TOOLS = [
    {
        "name": "firecrawl_map",
        "description": "Discover URLs on a website, optionally filtered by search term. Use to find board-of-directors / leadership / management page URLs.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Base site URL, e.g. https://www.example.com"},
                "search": {"type": "string", "description": "Optional filter term, e.g. 'board of directors management'"},
            },
            "required": ["url"],
        },
    },
    {
        "name": "firecrawl_scrape",
        "description": "Fetch one page as markdown, freshly rendered (never cached) -- required for roster pages so the snapshot is genuinely current.",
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
                "status_note": {"type": "string", "description": "One line explaining the status, with the CSV company_type this should become if it changed (e.g. 'GLC (Unlisted)', 'Delisted (2024)'), or the new name if renamed."},
                "as_at": {"type": "string", "description": "Today's date, YYYY-MM-DD"},
                "sources": {"type": "array", "items": {"type": "string"}},
                "notes": {"type": "string", "description": "Vacancies, in-flight changes, caveats -- with dated citations. Empty string if none."},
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


def _fc_map(url: str, search: str | None) -> str:
    body = {"url": url, "limit": 40}
    if search:
        body["search"] = search
    r = requests.post(f"{FC_API}/map", headers={"Authorization": f"Bearer {FC_KEY}"}, json=body, timeout=90)
    if not r.ok:
        return f"ERROR {r.status_code}: {r.text[:300]}"
    links = r.json().get("links", [])
    urls = [l["url"] if isinstance(l, dict) else l for l in links]
    return "\n".join(urls) if urls else "(no links found)"


def _fc_scrape(url: str, pages_sink: list | None = None) -> str:
    """Scrape one URL and return up to 15,000 chars for the model's context budget.

    The 15,000-char cap only ever applied to what got fed back into the tool-use loop; the
    scraped content itself was never persisted anywhere, so anything past that cutoff was lost
    outright the moment this returned. When pages_sink is given, the FULL untruncated content is
    appended there before truncation - the caller can persist it into the shared source store
    (talent_ingest.artifacts) so evidence isn't discarded, even though the model still only sees
    the capped excerpt."""
    body = {"url": url, "formats": ["markdown"], "maxAge": 0, "onlyMainContent": True}
    r = requests.post(f"{FC_API}/scrape", headers={"Authorization": f"Bearer {FC_KEY}"}, json=body, timeout=180)
    if not r.ok:
        return f"ERROR {r.status_code}: {r.text[:300]}"
    data = r.json().get("data", {})
    md = data.get("markdown", "")
    if not md:
        return "ERROR: empty markdown returned"
    if pages_sink is not None:
        pages_sink.append({"url": url, "content": md, "fetched_at": utc_now()})
    return md[:15000]  # cap per-page content so one huge page doesn't blow the context budget


def _strip_cache(messages: list):
    """Remove any cache_control markers left over from a previous turn.
    Anthropic caps a request at 4 total cache_control blocks (system + tools
    already use 2); marking a new breakpoint every turn WITHOUT clearing the
    old one accumulates past the cap and the API 400s once conversation
    history spans more than a couple of turns."""
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and "cache_control" in b:
                    del b["cache_control"]


def _mark_cache(messages: list):
    """Move the message-history cache breakpoint to the last content block.
    
    Keep one breakpoint so repeated turns can reuse earlier input tokens."""
    _strip_cache(messages)
    last = messages[-1]
    content = last["content"]
    if isinstance(content, str):
        last["content"] = [{"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}]
    else:
        blocks = list(content)
        blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
        last["content"] = blocks


def collect_roster(company: str) -> dict:
    """Run the tool-use loop for one company. Returns the finalize_roster
    input dict, plus a '_usage' key with token/cost totals."""
    client = anthropic.Anthropic()
    # system prompt + tools are identical every turn (the runbook alone is
    # several thousand tokens) -- cache both so only the first turn pays
    # full price for them.
    system_blocks = [{"type": "text", "text": SYSTEM_PROMPT,
                      "cache_control": {"type": "ephemeral"}}]
    tools = [dict(t) for t in TOOLS]
    tools[-1] = {**tools[-1], "cache_control": {"type": "ephemeral"}}

    messages = [{"role": "user", "content": f"Collect the current roster for: {company}"}]
    usage = {"input_tokens": 0, "output_tokens": 0, "search_calls": 0,
             "cache_read": 0, "cache_write": 0}
    # Full (untruncated) scraped pages, for the shared content-addressed store - separate from
    # the 15,000-char-capped copies the model actually sees. See _fc_scrape's docstring.
    manifest_pages: list = []
    org_id = _company_org_id(company) or ""
    website = _org_website(org_id) if org_id else ""

    def _persist_manifest_pages():
        # Best-effort: this store write is new infrastructure layered on top of an existing,
        # working collection loop - it must never be allowed to break that loop or its result.
        # Requires both a known org_id and a known website (save_snapshot validates website is a
        # real http(s) URL) - if either is unknown, there's nothing valid to persist against.
        if org_id and website and manifest_pages:
            try:
                save_snapshot(SNAPSHOT_DIR, company=company, org_id=org_id,
                              website=website, pages=manifest_pages, failures=[])
            except Exception as e:
                print(f"    WARN could not persist to shared source store: {e}")

    for turn in range(MAX_TURNS):
        resp = client.messages.create(
            model=MODEL, max_tokens=4096, system=system_blocks,
            tools=tools, messages=messages,
        )
        usage["input_tokens"]  += resp.usage.input_tokens
        usage["output_tokens"] += resp.usage.output_tokens
        usage["cache_read"]    += getattr(resp.usage, "cache_read_input_tokens", 0) or 0
        usage["cache_write"]   += getattr(resp.usage, "cache_creation_input_tokens", 0) or 0
        usage["search_calls"]  += sum(1 for b in resp.content
                                      if b.type == "server_tool_use" and b.name == "web_search")

        tool_uses = [b for b in resp.content if b.type == "tool_use"]
        finalize = next((b for b in tool_uses if b.name == "finalize_roster"), None)
        if finalize:
            _persist_manifest_pages()
            result = dict(finalize.input)
            result["_usage"] = usage
            return result

        assistant_content = [b.model_dump() for b in resp.content]

        if not tool_uses:
            # model stopped without calling a tool -- nudge it back on track
            messages.append({"role": "assistant", "content": assistant_content})
            messages.append({"role": "user", "content": "Continue per the runbook, or call finalize_roster if you're done or need to escalate."})
            _mark_cache(messages)
            continue

        messages.append({"role": "assistant", "content": assistant_content})
        tool_results = []
        for tu in tool_uses:
            print(f"    [{tu.name}] {json.dumps(tu.input)[:120]}")
            if tu.name == "firecrawl_map":
                out = _fc_map(tu.input["url"], tu.input.get("search"))
            elif tu.name == "firecrawl_scrape":
                out = _fc_scrape(tu.input["url"], pages_sink=manifest_pages)
            else:
                out = f"unknown tool {tu.name}"
            tool_results.append({"type": "tool_result", "tool_use_id": tu.id, "content": out})
        messages.append({"role": "user", "content": tool_results})
        _mark_cache(messages)

    raise RuntimeError(f"hit MAX_TURNS ({MAX_TURNS}) without finalize_roster being called")


def collect_only(company: str) -> dict:
    """Network-bound half: API loop + Firecrawl. Safe to run concurrently.
    Returns the finalize_roster result with cost/log attached; raises on
    failure so the caller can classify it."""
    result = collect_roster(company)
    u = result.pop("_usage")
    cost = (u["input_tokens"]/1e6*COST_IN
            + u["cache_write"]/1e6*COST_IN*1.25
            + u["cache_read"]/1e6*COST_IN*0.1
            + u["output_tokens"]/1e6*COST_OUT
            + u["search_calls"]/1000*10.0)
    result["cost_usd"] = cost
    result["_log"] = (
        f"  status={result['company_status']} | roster={len(result.get('roster', []))} "
        f"| tokens in={u['input_tokens']:,} cache_w={u['cache_write']:,} "
        f"cache_r={u['cache_read']:,} out={u['output_tokens']:,} "
        f"searches={u['search_calls']} | cost=${cost:.3f}\n"
        f"  note: {result['status_note'][:200]}"
    )
    COLLECT_DIR.mkdir(parents=True, exist_ok=True)
    (COLLECT_DIR / f"{eng._company_slug(company)}.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    return result


def emit_diff(company: str, result: dict) -> None:
    """Local half: write the spec and run the roster diff. NOT thread-safe --
    shares engine_prototype's people cache and writes into output/proposals --
    so the batch runner calls this serially after collection finishes."""
    if result.get("company_status") != "ok" or not result.get("roster"):
        return
    spec_path = COLLECT_DIR / f"{eng._company_slug(company)}_spec.json"
    spec_path.write_text(json.dumps({
        "company": company, "as_at": result["as_at"], "sources": result["sources"],
        "notes": result["notes"], "roster": result["roster"],
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    cmd_roster(str(spec_path))
    # Log the verified board/leadership URL back to the org registry (only
    # fills a gap, never overwrites) so future scrapes use it directly
    # instead of guessing.
    org_id = _company_org_id(company)
    if org_id:
        org_registry.save_leadership_url(org_id, company, result.get("sources", []), "")


def run_one(company: str, dry_run: bool = False) -> dict:
    print(f"=== {company} ===")
    result = collect_roster(company)
    u = result.pop("_usage")
    # cache writes cost 1.25x base input price; cache reads cost 0.1x --
    # both must be priced separately from u["input_tokens"] (the uncached
    # remainder), or a cache-heavy run looks artificially free.
    cost = (u["input_tokens"]/1e6*COST_IN
            + u["cache_write"]/1e6*COST_IN*1.25
            + u["cache_read"]/1e6*COST_IN*0.1
            + u["output_tokens"]/1e6*COST_OUT
            + u["search_calls"]/1000*10.0)
    print(f"  status={result['company_status']} | roster={len(result.get('roster', []))} "
          f"| tokens in={u['input_tokens']:,} cache_w={u['cache_write']:,} cache_r={u['cache_read']:,} "
          f"out={u['output_tokens']:,} searches={u['search_calls']} | cost=${cost:.3f}")
    print(f"  note: {result['status_note'][:200]}")

    out_path = COLLECT_DIR / f"{eng._company_slug(company)}.json"
    out_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")

    if result["company_status"] == "ok" and result.get("roster") and not dry_run:
        spec_path = COLLECT_DIR / f"{eng._company_slug(company)}_spec.json"
        spec_path.write_text(json.dumps({
            "company": company, "as_at": result["as_at"], "sources": result["sources"],
            "notes": result["notes"], "roster": result["roster"],
        }, indent=2, ensure_ascii=False), encoding="utf-8")
        cmd_roster(str(spec_path))

    result["cost_usd"] = cost
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("company", nargs="?", help="single company name")
    ap.add_argument("--batch", type=Path, help="file with one company name per line")
    ap.add_argument("--resume-from", type=int, default=1)
    ap.add_argument("--workers", type=int, default=4,
                    help="concurrent collectors (capped at 6 -- Firecrawl is the bottleneck)")
    ap.add_argument("--dry-run", action="store_true", help="collect only, skip the roster diff/emit step")
    args = ap.parse_args()

    if args.batch:
        companies = [l.strip() for l in args.batch.read_text(encoding="utf-8").splitlines() if l.strip()]
        if args.resume_from > 1:
            companies = companies[args.resume_from - 1:]

        # Collect concurrently (network-bound), then diff serially. Workers are
        # capped low on purpose: Firecrawl is the real bottleneck and it already
        # timed out repeatedly at 180s under SINGLE-threaded load, so a high
        # fan-out buys little and risks burning paid scrape quota on retries.
        workers = max(1, min(args.workers, 6))
        collected, failed = {}, []
        total_cost = 0.0
        print(f"Collecting {len(companies)} companies with {workers} worker(s)...\n")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(collect_only, c): c for c in companies}
            for fut in as_completed(futures):
                c = futures[fut]
                try:
                    r = fut.result()
                except Exception as e:
                    print(f"=== {c} ===\n  !! ERROR: {e}\n")
                    failed.append((c, str(e)))
                    continue
                total_cost += r["cost_usd"]
                collected[c] = r
                print(f"=== {c} ===\n{r['_log']}\n  running total: ${total_cost:.2f}\n")

        # Guard rail: status=ok with an empty roster means the model did the
        # research but never assembled the tool call correctly -- a silent
        # completion slip, not a schema error, so nothing else catches it.
        # Observed live on KWSP: notes correctly named the new Chairman/CIO/
        # CFO, roster was null. One retry (isolated, single-worker) fixed it,
        # so retry automatically here rather than relying on manual review.
        empty_roster = [c for c, r in collected.items()
                        if r.get("company_status") == "ok" and not r.get("roster")]
        still_empty = []
        if empty_roster and not args.dry_run:
            print(f"\n{len(empty_roster)} company/companies returned status=ok with an "
                  f"empty roster -- retrying serially: {', '.join(empty_roster)}\n")
            for c in empty_roster:
                try:
                    r = collect_only(c)
                    total_cost += r["cost_usd"]
                    if r.get("company_status") == "ok" and not r.get("roster"):
                        print(f"  {c}: still empty after retry -- flagging, needs manual review")
                        still_empty.append(c)
                    else:
                        collected[c] = r
                        print(f"  {c}: retry OK, roster={len(r.get('roster', []))}")
                except Exception as e:
                    print(f"  {c}: retry ERROR: {e}")
                    still_empty.append(c)

        if not args.dry_run:
            print("\nDiffing rosters against the DB...\n")
            for c in companies:                  # serial, and in input order
                if c not in collected or c in still_empty:
                    continue
                try:
                    emit_diff(c, collected[c])
                except Exception as e:
                    print(f"  !! DIFF ERROR on {c}: {e}")
                    failed.append((c, f"diff: {e}"))

        print(f"\nBATCH DONE. {len(collected) - len(still_empty)}/{len(companies)} collected. "
              f"Total cost: ${total_cost:.2f}")
        skipped = [c for c, r in collected.items()
                  if r.get("company_status") != "ok" and c not in still_empty]
        if skipped:
            print(f"\nNEEDS-REVIEW / not staged ({len(skipped)}):")
            for c in skipped:
                print(f"  {c}: {collected[c].get('company_status')} -- "
                      f"{collected[c].get('status_note','')[:120]}")
        if still_empty:
            print(f"\nEMPTY ROSTER after retry, not staged ({len(still_empty)}):")
            for c in still_empty:
                print(f"  {c}")
        if failed:
            print(f"\nFAILED ({len(failed)}):")
            for c, e in failed:
                print(f"  {c}: {e[:160]}")
    elif args.company:
        run_one(args.company, dry_run=args.dry_run)
    else:
        ap.error("provide a company name or --batch file")


if __name__ == "__main__":
    main()
