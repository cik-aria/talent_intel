"""Collect leadership rosters through the OpenRouter chat-completions API.

Uses Firecrawl map/scrape and structured finalize_roster output. It shares
the roster runbook and proposal helper with api_roster_collect.py. There is
no separate web-search tool; corroboration uses available page captures.
Token usage is tracked without Anthropic prompt-cache accounting."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import sys
from pathlib import Path

import requests
from openai import OpenAI

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass

import engine_prototype as eng
from agent_extract_helper import cmd_roster

ROOT       = Path(__file__).resolve().parent.parent
RUNBOOK    = (ROOT / "docs" / "ROSTER_RUNBOOK.md").read_text(encoding="utf-8")
FC_API     = "https://api.firecrawl.dev/v2"
FC_KEY     = os.getenv("FIRECRAWL_API_KEY")
OR_KEY     = os.getenv("OPENROUTER_API_KEY")
MAX_TURNS  = 24
# USD per MTok, OpenRouter discounted pricing as of the pilot (2026-07-30/31)
MODEL_PRICING = {
    "deepseek/deepseek-v4-flash-0731": (0.0786, 0.1572),
    "google/gemini-3.7-flash":         (0.375, 1.875),
    "tencent/hy3":                     (0.126, 0.522),
}
MODEL = os.getenv("OPENROUTER_MODEL", "deepseek/deepseek-v4-flash-0731")
COST_IN, COST_OUT = MODEL_PRICING.get(MODEL, (0.0, 0.0))
COLLECT_DIR = ROOT / "output" / "engine_cache" / "api_roster_openrouter"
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
(fetch a page as markdown, always a fresh render). You do not have a
separate web_search tool in this pilot -- use firecrawl_scrape on a
Google/news search-results URL if you need to corroborate a claim or run
a news sweep (e.g. scrape "https://news.google.com/rss/search?q=<query>").
When you have completed the runbook's steps for this company, call
finalize_roster with the complete result. Call finalize_roster with
company_status="needs_review" and an empty roster if the runbook's
escalation rules apply (no roster page found after ~4 attempts, or any
other blocking situation) -- do not guess or force an answer.

You MUST call finalize_roster to end the task -- never just stop
responding without calling it."""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "firecrawl_map",
            "description": "Discover URLs on a website, optionally filtered by search term. Use to find board-of-directors / leadership / management page URLs.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Base site URL, e.g. https://www.example.com"},
                    "search": {"type": "string", "description": "Optional filter term, e.g. 'board of directors management'"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "firecrawl_scrape",
            "description": "Fetch one page as markdown, freshly rendered (never cached) -- required for roster pages so the snapshot is genuinely current. Also usable on a Google News RSS URL for news sweeps/status checks.",
            "parameters": {
                "type": "object",
                "properties": {"url": {"type": "string"}},
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finalize_roster",
            "description": "Call this exactly once, when you have completed all runbook steps for this company (or are escalating per the runbook's escalation rules).",
            "parameters": {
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


def _fc_scrape(url: str) -> str:
    body = {"url": url, "formats": ["markdown"], "maxAge": 0, "onlyMainContent": True}
    r = requests.post(f"{FC_API}/scrape", headers={"Authorization": f"Bearer {FC_KEY}"}, json=body, timeout=180)
    if not r.ok:
        return f"ERROR {r.status_code}: {r.text[:300]}"
    data = r.json().get("data", {})
    md = data.get("markdown", "")
    if not md:
        return "ERROR: empty markdown returned"
    return md[:15000]


def collect_roster(company: str) -> dict:
    client = OpenAI(base_url="https://openrouter.ai/api/v1", api_key=OR_KEY)
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": f"Collect the current roster for: {company}"},
    ]
    usage = {"input_tokens": 0, "output_tokens": 0}

    for turn in range(MAX_TURNS):
        resp = client.chat.completions.create(
            model=MODEL, messages=messages, tools=TOOLS, max_tokens=4096,
        )
        u = resp.usage
        if u:
            usage["input_tokens"]  += u.prompt_tokens or 0
            usage["output_tokens"] += u.completion_tokens or 0

        msg = resp.choices[0].message
        tool_calls = msg.tool_calls or []
        finalize = next((tc for tc in tool_calls if tc.function.name == "finalize_roster"), None)
        if finalize:
            try:
                result = json.loads(finalize.function.arguments)
            except json.JSONDecodeError as e:
                raise RuntimeError(f"finalize_roster args failed to parse: {e}\n{finalize.function.arguments[:500]}")
            result["_usage"] = usage
            return result

        messages.append({"role": "assistant", "content": msg.content,
                         "tool_calls": [tc.model_dump() for tc in tool_calls] or None})

        if not tool_calls:
            messages.append({"role": "user", "content": "Continue per the runbook, or call finalize_roster if you're done or need to escalate."})
            continue

        for tc in tool_calls:
            try:
                args = json.loads(tc.function.arguments)
            except json.JSONDecodeError:
                args = {}
            print(f"    [{tc.function.name}] {json.dumps(args)[:120]}")
            if tc.function.name == "firecrawl_map":
                out = _fc_map(args.get("url", ""), args.get("search"))
            elif tc.function.name == "firecrawl_scrape":
                out = _fc_scrape(args.get("url", ""))
            else:
                out = f"unknown tool {tc.function.name}"
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": out})

    raise RuntimeError(f"hit MAX_TURNS ({MAX_TURNS}) without finalize_roster being called")


def collect_only(company: str) -> dict:
    result = collect_roster(company)
    u = result.pop("_usage")
    cost = u["input_tokens"]/1e6*COST_IN + u["output_tokens"]/1e6*COST_OUT
    result["cost_usd"] = cost
    result["_log"] = (
        f"  status={result['company_status']} | roster={len(result.get('roster', []))} "
        f"| tokens in={u['input_tokens']:,} out={u['output_tokens']:,} | cost=${cost:.4f}\n"
        f"  note: {result['status_note'][:200]}"
    )
    (COLLECT_DIR / f"{eng._company_slug(company)}.json").write_text(
        json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")
    return result


def emit_diff(company: str, result: dict) -> None:
    if result.get("company_status") != "ok" or not result.get("roster"):
        return
    spec_path = COLLECT_DIR / f"{eng._company_slug(company)}_spec.json"
    spec_path.write_text(json.dumps({
        "company": company, "as_at": result["as_at"], "sources": result["sources"],
        "notes": result["notes"], "roster": result["roster"],
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    cmd_roster(str(spec_path))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("company", nargs="?", help="single company name")
    ap.add_argument("--batch", type=Path, help="file with one company name per line")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    if not OR_KEY:
        print("ERROR: OPENROUTER_API_KEY not set in .env", file=sys.stderr)
        return 1

    if args.batch:
        companies = [l.strip() for l in args.batch.read_text(encoding="utf-8").splitlines() if l.strip()]
        workers = max(1, min(args.workers, 6))
        collected, failed = {}, []
        total_cost = 0.0
        print(f"Collecting {len(companies)} companies with {workers} worker(s) via {MODEL}...\n")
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
                print(f"=== {c} ===\n{r['_log']}\n  running total: ${total_cost:.3f}\n")

        if not args.dry_run:
            print("\nDiffing rosters against the DB...\n")
            for c in companies:
                if c not in collected:
                    continue
                try:
                    emit_diff(c, collected[c])
                except Exception as e:
                    print(f"  !! DIFF ERROR on {c}: {e}")
                    failed.append((c, f"diff: {e}"))

        print(f"\nBATCH DONE. {len(collected)}/{len(companies)} collected. Total cost: ${total_cost:.3f}")
        skipped = [c for c, r in collected.items() if r.get("company_status") != "ok"]
        if skipped:
            print(f"\nNEEDS-REVIEW / not staged ({len(skipped)}):")
            for c in skipped:
                print(f"  {c}: {collected[c].get('company_status')} -- {collected[c].get('status_note','')[:120]}")
        empty = [c for c, r in collected.items() if r.get("company_status") == "ok" and not r.get("roster")]
        if empty:
            print(f"\nEMPTY ROSTER despite status=ok ({len(empty)}):")
            for c in empty:
                print(f"  {c}")
        if failed:
            print(f"\nFAILED ({len(failed)}):")
            for c, e in failed:
                print(f"  {c}: {e[:200]}")
    elif args.company:
        r = collect_only(args.company)
        print(f"=== {args.company} ===\n{r['_log']}")
        if not args.dry_run:
            emit_diff(args.company, r)
    else:
        ap.error("provide a company name or --batch file")


if __name__ == "__main__":
    main()
