"""
dedup_ai.py — AI-assisted duplicate detection for the talent pipeline.

Uses loose heuristics to generate candidate pairs, then calls Claude Haiku
to verify whether each pair is the same real person. Confirmed merges are
written to config/duplicates.csv which build_data.py reads on every build.

Usage:
    python scripts/dedup_ai.py               # full pass (all candidates)
    python scripts/dedup_ai.py --dry-run     # show candidates only, no AI
    python scripts/dedup_ai.py --limit 50    # process first 50 candidates
    python scripts/dedup_ai.py --show        # print current duplicates.csv
    python scripts/dedup_ai.py --reset       # clear duplicates.csv and re-run
"""

import argparse
import csv
import json
import os
import re
import sys
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:
    from openai import OpenAI as _OpenAI
except ImportError:
    _OpenAI = None

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass

ROOT        = Path(__file__).resolve().parent.parent
PEOPLE_DIR  = ROOT / "people"
DUP_CSV     = ROOT / "config" / "duplicates.csv"

STOP = {
    'bin', 'binti', 'al', 'abd', 'abdul', 'bte', 'bt', 'dato', 'datuk',
    'tan', 'sri', 'datin', 'tun', 'dr', 'prof', 'ir', 'haji', 'shaik',
    'sheikh', 'syed', 'nik', 'wan', 'raja', 'tengku', 'mohd', 'muhammad',
    'datu', 'pehin', 'puan', 'encik', 'tuan',
}

MODEL      = "deepseek-v4-flash"   # DeepSeek V4 via OpenAI-compatible API
BATCH_SIZE = 8

SYSTEM_PROMPT = """You are a Malaysian executive talent database deduplication assistant.
You will be given two person records. Determine if they refer to the same real individual.

Malaysian names vary due to:
- Honorifics added/removed (Dato', Datuk, Tan Sri, Tun, Dr)
- Bin/binti patronymics written differently or omitted
- Preferred name vs full legal name
- Spelling variants (Zulkiflee/Dzulkifli, Mohd/Muhammad, Mohamed/Mohammad)
- Chinese names written in different order (Lim Hock Guan vs Guan Hock Lim)
- Same person holding roles at multiple organisations (board member at several companies)

Key signals they ARE the same person:
- Very similar name (after removing honorifics/bin)
- Same approximate age (within 3-4 years)
- Career trajectory makes sense (e.g., moved from Company A to Company B)
- Same gender

Key signals they are DIFFERENT people:
- Different personal names (not just honorific difference)
- Age difference > 5 years
- Clearly different career backgrounds

Reply with EXACTLY one of these words on the first line:
SAME
DIFFERENT
UNSURE

Then on the next line, a brief reason in 15 words or fewer."""


# ---------------------------------------------------------------------------
# Name helpers
# ---------------------------------------------------------------------------

def name_words(name: str) -> set:
    result = set()
    for w in re.split(r"[\s/]+", name):
        w = re.sub(r"[^a-zA-Z]", "", w).lower()
        if w and w not in STOP and len(w) > 1:
            result.add(w)
    return result


def sig_words(name: str) -> set:
    return {w for w in name_words(name) if len(w) >= 5}


# ---------------------------------------------------------------------------
# Load / save
# ---------------------------------------------------------------------------

def load_people() -> list:
    people = []
    for f in sorted(PEOPLE_DIR.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
            d["_slug"] = f.stem
            people.append(d)
        except Exception:
            continue
    return people


def load_existing_pairs() -> set:
    """Return set of (keep_slug, drop_slug) pairs already in duplicates.csv."""
    pairs = set()
    if DUP_CSV.exists():
        with open(DUP_CSV, encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                pairs.add((row["keep_slug"], row["drop_slug"]))
                pairs.add((row["drop_slug"], row["keep_slug"]))  # both directions
    return pairs


def known_drop_slugs() -> set:
    drops = set()
    if DUP_CSV.exists():
        with open(DUP_CSV, encoding="utf-8", newline="") as f:
            for row in csv.DictReader(f):
                drops.add(row["drop_slug"])
    return drops


def append_duplicate(keep: dict, drop: dict, reason: str) -> None:
    is_new = not DUP_CSV.exists()
    DUP_CSV.parent.mkdir(parents=True, exist_ok=True)
    with open(DUP_CSV, "a", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["keep_slug", "drop_slug", "keep_name", "drop_name", "reason"])
        if is_new:
            writer.writeheader()
        writer.writerow({
            "keep_slug": keep["_slug"],
            "drop_slug": drop["_slug"],
            "keep_name": keep.get("full_name", ""),
            "drop_name": drop.get("full_name", ""),
            "reason":    reason,
        })


# ---------------------------------------------------------------------------
# Candidate generation
# ---------------------------------------------------------------------------

def generate_candidates(people: list, skip_pairs: set, skip_drops: set) -> list:
    """
    Loose heuristic to surface likely-same pairs for AI review.
    Wider net than build_data.py: age ≤5 yrs, ≥1 sig word (≥5 chars).
    """
    active = [p for p in people if p["_slug"] not in skip_drops]

    by_gender = defaultdict(list)
    for p in active:
        g = (p.get("gender") or "unknown").lower().strip()
        by_gender[g].append(p)

    candidates = []
    seen = set()

    for group in by_gender.values():
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                a, b = group[i], group[j]
                pair = tuple(sorted([a["_slug"], b["_slug"]]))
                if pair in seen or pair in skip_pairs:
                    continue
                seen.add(pair)

                # Age — within 5 yrs; if both missing, skip (can't confirm)
                age_a = a.get("estimated_age") or 0
                age_b = b.get("estimated_age") or 0
                if age_a and age_b and abs(age_a - age_b) > 5:
                    continue
                if not age_a and not age_b:
                    continue  # nothing to anchor on

                # Name overlap — ≥1 significant word (≥5 chars)
                sig_a = sig_words(a.get("full_name", ""))
                sig_b = sig_words(b.get("full_name", ""))
                if not (sig_a & sig_b):
                    continue

                candidates.append((a, b))

    return candidates


# ---------------------------------------------------------------------------
# AI verification
# ---------------------------------------------------------------------------

def fmt_person(p: dict) -> str:
    roles = p.get("roles", [])
    current_roles = [r for r in roles if r.get("is_current")]
    role_lines = "\n".join(
        f"  - {r.get('role_title','')} @ {r.get('organization','')} ({r.get('year_from','')}–{'present' if r.get('is_current') else r.get('year_to','')})"
        for r in (current_roles or roles)[:4]
    )
    return (
        f"Name:        {p.get('full_name', '')}\n"
        f"Age:         {p.get('estimated_age', 'unknown')}\n"
        f"Gender:      {p.get('gender', 'unknown')}\n"
        f"Current org: {p.get('current_primary_org', '')}\n"
        f"Current role:{p.get('current_primary_role', '')}\n"
        f"Career stage:{p.get('career_stage', '')}\n"
        f"Experience:  {p.get('years_total_experience', 'unknown')} yrs\n"
        f"Education:   {p.get('education_summary', '')}\n"
        f"Roles:\n{role_lines}"
    )


def verify_pair(client, a: dict, b: dict) -> tuple:
    """Returns (verdict, reason) — single pair fallback."""
    results = verify_batch(client, [(a, b)])
    return results[0]


def verify_batch(client, pairs: list) -> list:
    """Verify up to BATCH_SIZE pairs in one API call. Returns list of (verdict, reason)."""
    if not pairs:
        return []

    sections = []
    for i, (a, b) in enumerate(pairs, 1):
        sections.append(
            f"=== PAIR {i} ===\n"
            f"-- Person A --\n{fmt_person(a)}\n\n"
            f"-- Person B --\n{fmt_person(b)}"
        )

    prompt = (
        f"Compare each of the {len(pairs)} pair(s) below and decide if each pair "
        "is the same real person.\n\n"
        + "\n\n".join(sections)
        + "\n\nReturn a JSON array — one object per pair in order:\n"
        '[{"pair":1,"verdict":"SAME|DIFFERENT|UNSURE","reason":"<15 words max>"},...]'
    )

    msg = client.chat.completions.create(
        model=MODEL,
        max_tokens=120 * len(pairs),   # extra headroom; thinking disabled below
        temperature=0,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",   "content": prompt},
        ],
        extra_body={"thinking": {"type": "disabled"}},  # no reasoning needed for classification
    )
    text = msg.choices[0].message.content.strip()

    # Parse JSON array from response
    try:
        # Find the JSON array
        start = text.find("[")
        end   = text.rfind("]") + 1
        arr   = json.loads(text[start:end])
        results = []
        for item in arr:
            v = str(item.get("verdict", "UNSURE")).upper()
            if "SAME" in v:        v = "SAME"
            elif "DIFFERENT" in v: v = "DIFFERENT"
            else:                  v = "UNSURE"
            results.append((v, item.get("reason", "")))
        # Pad if AI returned fewer rows than expected
        while len(results) < len(pairs):
            results.append(("UNSURE", "no response"))
        return results[:len(pairs)]
    except Exception:
        # Fallback: treat whole response as UNSURE for all pairs
        return [("UNSURE", "parse error")] * len(pairs)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def cmd_show() -> None:
    if not DUP_CSV.exists():
        print("  No duplicates.csv yet.")
        return
    with open(DUP_CSV, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    print(f"\n  {len(rows)} confirmed duplicate(s) in {DUP_CSV}\n")
    for r in rows:
        print(f"  KEEP  {r['keep_name']:<45} ({r['keep_slug']})")
        print(f"  DROP  {r['drop_name']:<45} ({r['drop_slug']})")
        print(f"        Reason: {r['reason']}")
        print()


def main() -> int:
    parser = argparse.ArgumentParser(description="AI-assisted duplicate detection")
    parser.add_argument("--dry-run", action="store_true", help="Show candidates, no AI calls")
    parser.add_argument("--show",    action="store_true", help="Print duplicates.csv and exit")
    parser.add_argument("--reset",   action="store_true", help="Delete duplicates.csv before running")
    parser.add_argument("--limit",   type=int, default=0,  help="Max candidates to process (0=all)")
    parser.add_argument("--workers", type=int, default=5,  help="Parallel workers (default: 5)")
    args = parser.parse_args()

    if args.show:
        cmd_show()
        return 0

    if args.reset and DUP_CSV.exists():
        DUP_CSV.unlink()
        print("  Cleared duplicates.csv")

    print(f"Loading people from {PEOPLE_DIR}...")
    people = load_people()
    print(f"  {len(people)} people loaded")

    existing_pairs = load_existing_pairs()
    drop_slugs     = known_drop_slugs()
    print(f"  {len(drop_slugs)} already confirmed drops (skipped)")

    print("Generating candidates...")
    candidates = generate_candidates(people, existing_pairs, drop_slugs)
    print(f"  {len(candidates)} candidate pairs to review")

    if not candidates:
        print("  Nothing to do.")
        return 0

    if args.dry_run:
        print("\nDry run — candidates (no AI calls):\n")
        for a, b in candidates:
            age_a = a.get("estimated_age", "?")
            age_b = b.get("estimated_age", "?")
            print(f"  {a.get('full_name',''):<45} (age {age_a})  @  {a.get('current_primary_org','')}")
            print(f"  {b.get('full_name',''):<45} (age {age_b})  @  {b.get('current_primary_org','')}")
            print()
        return 0

    if _OpenAI is None:
        print("ERROR: openai package not installed. Run: pip install openai")
        return 1

    if args.limit:
        candidates = candidates[:args.limit]
        print(f"  Limiting to {args.limit} pairs")

    client = _OpenAI(
        api_key=os.getenv("DEEPSEEK_API_KEY"),
        base_url="https://api.deepseek.com",
    )
    _lock   = threading.Lock()
    counts  = {"SAME": 0, "DIFFERENT": 0, "UNSURE": 0}
    total   = len(candidates)
    workers = args.workers

    # Split candidates into batches of BATCH_SIZE
    batches = [candidates[i:i + BATCH_SIZE] for i in range(0, total, BATCH_SIZE)]

    def _verify_batch(batch_pairs: list, base_idx: int):
        """Verify one batch; base_idx is the 1-based index of the first pair."""
        try:
            results = verify_batch(client, batch_pairs)
        except Exception as e:
            with _lock:
                print(f"  [batch starting {base_idx}] ERROR: {e}")
            return

        for offset, ((a, b), (verdict, reason)) in enumerate(zip(batch_pairs, results)):
            idx = base_idx + offset
            name_a = a.get("full_name", a["_slug"])
            name_b = b.get("full_name", b["_slug"])
            keep, drop = (a, b) if len(a.get("roles", [])) >= len(b.get("roles", [])) else (b, a)

            with _lock:
                counts[verdict] = counts.get(verdict, 0) + 1
                if verdict == "SAME":
                    append_duplicate(keep, drop, reason)
                    print(f"  [{idx:>3}/{total}] SAME      {name_a}  ==  {name_b}")
                    if reason:
                        print(f"               -> {reason}")
                elif verdict == "UNSURE":
                    print(f"  [{idx:>3}/{total}] UNSURE    {name_a}  ~?  {name_b}")
                    if reason:
                        print(f"               -> {reason}")
                else:
                    print(f"  [{idx:>3}/{total}] different {name_a}  !=  {name_b}")

    print(f"\nVerifying {total} pairs in {len(batches)} batch(es) with {MODEL} ({workers} workers)...\n")
    base = 1
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = []
        for batch in batches:
            futures.append(ex.submit(_verify_batch, batch, base))
            base += len(batch)
        for fut in as_completed(futures):
            fut.result()  # surface exceptions

    print(f"\n  Results: {counts['SAME']} SAME  {counts['DIFFERENT']} DIFFERENT  {counts['UNSURE']} UNSURE")
    print(f"  Duplicates file: {DUP_CSV}")
    print("\n  Run build_data.py to rebuild data.json with confirmed merges applied.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
