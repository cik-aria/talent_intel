"""Run the annual-report extraction workflow across a company sample.

Records capture, extraction and proposal results for each company so failures
can be reviewed without stopping the whole sample."""

import argparse
import csv
import json
import re
import sys
import time
import traceback
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine_prototype as eng

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SAMPLE = ROOT / "output" / "engine_cache" / "batch_sample.tsv"
RESULTS_OUT    = ROOT / "output" / "engine_cache" / "batch_results.json"


def load_sample(path: Path):
    companies = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            parts = line.split("\t")
            companies.append(parts[0])
    return companies


def run_one(company: str, emit_proposals: bool = False) -> dict:
    """Isolated, timed run of LOCATE -> FETCH -> EXTRACT (-> PROPOSE) for one
    company, using the same retry/registry behaviour as single-company mode."""
    t0 = time.time()
    result = {
        "company": company,
        "status": None,        # "ok" | "locate_failed" | "fetch_failed" | "extract_failed" | "error"
        "url": None,
        "directors_found": 0,
        "search_calls": 0,
        "extract_input_tokens": 0,
        "extract_output_tokens": 0,
        "cost_usd": 0.0,
        "seconds": 0.0,
        "detail": "",
        "document_year": None,
        "is_stale": None,
        "from_registry": False,
    }
    calls_before = eng._search_call_count

    try:
        res = eng.run_pipeline(company)   # walks candidates, retries, registry
        result["search_calls"] = eng._search_call_count - calls_before
        result["from_registry"] = result["search_calls"] == 0 and res["status"] == "ok"
        result["status"] = res["status"]
        result["detail"] = res["detail"]
        result["url"] = res["url"] or (res["tried"][-1] if res["tried"] else None)

        result["extract_input_tokens"]  = sum(u.input_tokens for u in res["usages"])
        result["extract_output_tokens"] = sum(u.output_tokens for u in res["usages"])
        search_cost  = (result["search_calls"] / 1000) * eng.SEARCH_COST_USD_PER_1K
        extract_cost = (result["extract_input_tokens"] / 1e6 * eng.HAIKU_IN
                        + result["extract_output_tokens"] / 1e6 * eng.HAIKU_OUT)
        result["cost_usd"] = search_cost + extract_cost

        data = res["data"]
        if data:
            result["directors_found"] = len(data.get("directors", []))
            # staleness recorded so the batch summary can flag
            # "N successful companies used an outdated report"
            m = re.search(r"20\d{2}", str(data.get("document_year") or ""))
            if m:
                doc_year = int(m.group())
                result["document_year"] = doc_year
                result["is_stale"] = (eng.TODAY.year - doc_year) >= eng.STALE_YEARS_WARN
            if res["status"] == "ok" and emit_proposals:
                summary = eng.emit_proposals(data, company, res["url"], push=False)
                result["proposals"] = summary

    except Exception as e:
        msg = str(e)
        if "credit balance is too low" in msg or "insufficient_quota" in msg:
            # Not a pipeline failure -- an account/billing wall. Every
            # subsequent company will hit the exact same error at $0.00 and
            # 0 seconds, silently diluting the hit-rate stat with noise that
            # has nothing to do with LOCATE/EXTRACT quality (this is exactly
            # what happened on the first real batch run: it dragged a true
            # 80% hit rate down to a reported 43%). Abort the whole batch
            # instead of grinding through the rest of the list.
            raise SystemExit(
                "\n!! API credit balance exhausted -- stopping batch here.\n"
                "   Top up credits, then resume with the remaining companies."
            )
        result["status"] = "error"
        result["detail"] = f"{type(e).__name__}: {e}\n{traceback.format_exc()[-500:]}"

    result["seconds"] = round(time.time() - t0, 1)
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--companies-file", type=Path, default=DEFAULT_SAMPLE)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--resume-from", type=int, default=1,
                    help="1-based index to start at (e.g. after a credit-exhaustion abort)")
    ap.add_argument("--emit-proposals", action="store_true",
                    help="write output/proposals/<company>_<date>.json per success")
    args = ap.parse_args()

    companies = load_sample(args.companies_file)
    if args.resume_from > 1:
        companies = companies[args.resume_from - 1:]
        print(f"Resuming from company #{args.resume_from}")
    if args.limit:
        companies = companies[:args.limit]

    print(f"=== BATCH TEST: {len(companies)} companies ===\n")

    results = []
    for i, company in enumerate(companies, 1):
        print(f"[{i}/{len(companies)}] {company} ...", flush=True)
        r = run_one(company, emit_proposals=args.emit_proposals)
        results.append(r)
        tag = {"ok": "OK", "locate_failed": "LOCATE-FAIL", "fetch_failed": "FETCH-FAIL",
               "extract_failed": "EXTRACT-FAIL", "error": "ERROR"}[r["status"]]
        stale_tag = ""
        if r.get("is_stale") is True:
            stale_tag = f"  !! STALE (report year {r['document_year']})"
        elif r.get("document_year"):
            stale_tag = f"  (report year {r['document_year']})"
        print(f"    -> {tag}  ({r['seconds']}s, {r['search_calls']} searches, "
              f"{r['directors_found']} directors, ${r['cost_usd']:.4f}){stale_tag}")
        if r["status"] != "ok":
            print(f"       {r['detail'][:150]}")

    # aggregate
    ok      = [r for r in results if r["status"] == "ok"]
    failed  = [r for r in results if r["status"] != "ok"]
    total_cost = sum(r["cost_usd"] for r in results)
    total_directors = sum(r["directors_found"] for r in ok)

    print(f"\n{'='*70}")
    print(f"RESULTS: {len(ok)}/{len(results)} succeeded ({len(ok)/len(results)*100:.0f}% hit rate)")
    print(f"{'='*70}")

    if failed:
        print(f"\nFailures ({len(failed)}):")
        from collections import Counter
        by_status = Counter(r["status"] for r in failed)
        for status, count in by_status.most_common():
            print(f"  {status}: {count}")
        print()
        for r in failed:
            print(f"  [{r['status']}] {r['company']}: {r['detail'][:120]}")

    from_reg = [r for r in results if r.get("from_registry")]
    if from_reg:
        print(f"\nRegistry hits (zero search cost): {len(from_reg)}/{len(results)}")

    stale_ok = [r for r in ok if r.get("is_stale") is True]
    dated_ok = [r for r in ok if r.get("document_year")]
    if dated_ok:
        print(f"\nFreshness: {len(stale_ok)}/{len(dated_ok)} successful reports are "
              f"stale (>= {eng.STALE_YEARS_WARN} years old)")
        if stale_ok:
            for r in stale_ok:
                print(f"  !! {r['company']}: report year {r['document_year']}")

    print(f"\nDirectors extracted (successful companies): {total_directors}")
    print(f"Total cost this batch: ${total_cost:.4f} (~RM {total_cost*eng.USD_TO_MYR:.2f})")
    if ok:
        avg_cost_per_success = sum(r["cost_usd"] for r in ok) / len(ok)
        print(f"Avg cost per SUCCESSFUL company: ${avg_cost_per_success:.4f}"
              f" (~RM {avg_cost_per_success*eng.USD_TO_MYR:.2f})")

    hit_rate = len(ok) / len(results) if results else 0
    n_full = 268
    # extrapolate assuming failed companies still cost ~1 locate attempt before failing
    avg_cost_per_attempt = total_cost / len(results) if results else 0
    est_full_cost = avg_cost_per_attempt * n_full
    print(f"\nExtrapolated full corpus ({n_full} listed companies, "
          f"{hit_rate*100:.0f}% hit rate assumed):")
    print(f"  ~${est_full_cost:.2f} (~RM {est_full_cost*eng.USD_TO_MYR:.0f}) total")
    print(f"  ~{int(n_full*hit_rate)} companies would succeed, "
          f"~{n_full - int(n_full*hit_rate)} would need a fallback (e.g. stealth browser)")

    RESULTS_OUT.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nFull results saved: {RESULTS_OUT}")


if __name__ == "__main__":
    main()
