"""
clean_pb.py — Live cleanup of PocketBase people records.

Connects directly to the public PocketBase API (no VPS access needed).
Runs passes in dry-run mode by default; use --apply to commit changes.

Passes
──────
  deceased   Delete records where deceased=true (or honorific implies it)
  names      Standardise full_name / honorifics (casing, stray honorifics)
  career     Normalise career_stage values to canonical set
  avail      Normalise availability_normalized to Low / Mid / High / Unknown
  risk       Normalise risk_level to None / Low / Medium / High / Critical
  all        Run all passes

Usage
─────
  python scripts/clean_pb.py --pass all --dry-run          # preview everything
  python scripts/clean_pb.py --pass deceased --apply       # delete deceased
  python scripts/clean_pb.py --pass names --apply          # fix names
  python scripts/clean_pb.py --pass all --apply            # full cleanup
  python scripts/clean_pb.py --report                      # counts only
"""

import argparse
import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import urlencode, quote
from urllib.request import urlopen, Request
from urllib.error import HTTPError

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass

# Config

PB_URL   = os.environ.get("POCKETBASE_URL", "https://pb.example.com")
PB_EMAIL = os.environ.get("POCKETBASE_ADMIN_EMAIL", "")
PB_PASS  = os.environ.get("POCKETBASE_ADMIN_PASSWORD", "")

# HTTP helpers

def _req(method: str, path: str, body: dict | None = None, token: str = "") -> dict:
    url  = PB_URL.rstrip("/") + path
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except HTTPError as e:
        try:
            err = json.loads(e.read())
        except Exception:
            err = {"message": str(e)}
        raise RuntimeError(f"HTTP {e.code} {path}: {err.get('message', err)}")


def pb_admin_auth(email: str, password: str) -> str:
    """Authenticate as PocketBase admin; return token."""
    data = _req("POST", "/api/admins/auth-with-password",
                {"identity": email, "password": password})
    return data["token"]


def pb_fetch_all(token: str, collection: str = "people") -> list[dict]:
    """Fetch every record in collection using pagination."""
    records = []
    page    = 1
    per     = 200
    while True:
        path = f"/api/collections/{collection}/records?page={page}&perPage={per}&skipTotal=0"
        data = _req("GET", path, token=token)
        batch = data.get("items", [])
        records.extend(batch)
        print(f"  fetched page {page} ({len(batch)} records, {len(records)} total)", end="\r")
        if len(batch) < per:
            break
        page += 1
    print(f"  fetched {len(records)} records total.             ")
    return records


def pb_patch(token: str, record_id: str, payload: dict) -> dict:
    return _req("PATCH", f"/api/collections/people/records/{record_id}", payload, token=token)


def pb_delete(token: str, record_id: str) -> None:
    _req("DELETE", f"/api/collections/people/records/{record_id}", token=token)


# Deceased detection

DECEASED_HONORIFICS = {
    "al-marhum", "almarhum", "allahyarham", "allahyarhamah",
    "arwah", "al marhum", "al-marhumah", "almarhumah",
}

DECEASED_KEYWORDS = [
    "passed away", "has passed", "died ", "died on", "died in",
    "deceased", "late tan sri", "late dato", "late dato'", "late datin",
    "al-marhum", "almarhum", "allahyarham", "allahyarhamah", "posthumous",
    "in memoriam", "obituary",
]

def _is_deceased(rec: dict) -> tuple[bool, str]:
    """Return (is_deceased, reason)."""
    if rec.get("deceased"):
        return True, "deceased=true in record"
    hon = (rec.get("honorifics") or "").lower().strip()
    if any(kw in hon for kw in DECEASED_HONORIFICS):
        return True, f"honorific implies deceased: '{rec.get('honorifics')}'"
    full = (rec.get("full_name") or "").lower()
    if any(kw in full for kw in DECEASED_HONORIFICS):
        return True, f"name contains deceased marker: '{rec.get('full_name')}'"
    notes = (rec.get("risk_notes") or "").lower()
    for kw in DECEASED_KEYWORDS:
        if kw in notes:
            return True, f"risk_notes contains '{kw}'"
    return False, ""


# Name standardisation

HONORIFIC_TOKENS = {
    # Titles that should be in honorifics, not full_name
    "tan sri", "tan sri dato'", "tan sri dato", "tun", "tun dr",
    "dato' seri", "dato seri", "datuk seri", "datuk", "dato'", "dato",
    "datin", "datin seri", "datin paduka",
    "dr.", "dr", "prof.", "prof", "haji", "hajjah", "hj.", "hjh.",
    "ir.", "ir", "sr.", "sr",
    "encik", "puan", "cik", "mr", "mrs", "ms",
    "yab", "ybhg", "yb", "yang amat berhormat", "yang berhormat",
    "ybm", "yang berbahagia",
}

def _title_case_name(name: str) -> str:
    """
    Smart title case for Malaysian names.
    Preserves: bin/binti/a/l/a/p, all-caps abbreviations, particles.
    """
    preserves = {"bin", "binti", "bte", "bt", "a/l", "a/p", "s/o", "d/o",
                 "dan", "and", "van", "de", "al", "al-"}
    words = name.split()
    out   = []
    for w in words:
        wl = w.lower()
        if wl in preserves:
            out.append(wl)
        elif w.isupper() and len(w) <= 4:
            out.append(w)       # keep acronyms e.g. KL, CEO
        elif "-" in w:
            out.append("-".join(p.capitalize() for p in w.split("-")))
        else:
            out.append(w.capitalize())
    return " ".join(out)


def _clean_name(rec: dict) -> tuple[dict | None, list[str]]:
    """
    Return (patch_payload, list_of_changes) or (None, []) if no change needed.
    Checks:
      - extra whitespace
      - stray honorific tokens at start of full_name
      - all-lowercase or ALL-CAPS names
    """
    changes  = []
    payload  = {}
    name     = rec.get("full_name") or ""
    hon      = rec.get("honorifics") or ""

    # 1. Strip extra whitespace
    clean_name = " ".join(name.split())
    if clean_name != name:
        changes.append(f"whitespace: '{name}' → '{clean_name}'")
        name = clean_name
        payload["full_name"] = name

    # 2. Detect & strip stray honorific at START of full_name
    name_lower = name.lower()
    for tok in sorted(HONORIFIC_TOKENS, key=len, reverse=True):
        if name_lower.startswith(tok + " "):
            stripped = name[len(tok):].strip()
            changes.append(f"honorific in name: '{name}' → name='{stripped}', honorifics+='{tok}'")
            payload["full_name"] = stripped
            existing_hons = {h.strip().lower() for h in hon.split(",")} if hon else set()
            if tok.lower() not in existing_hons:
                payload["honorifics"] = (hon + ", " + tok).strip(", ") if hon else tok
            name = stripped
            name_lower = name.lower()
            break

    # 3. Fix casing if all-lowercase or ALL-CAPS (more than 3 words)
    words = name.split()
    if len(words) >= 2:
        if name == name.lower():
            fixed = _title_case_name(name)
            changes.append(f"casing (all lower): '{name}' → '{fixed}'")
            payload["full_name"] = fixed
        elif name == name.upper():
            fixed = _title_case_name(name)
            changes.append(f"casing (ALL CAPS): '{name}' → '{fixed}'")
            payload["full_name"] = fixed

    return (payload, changes) if payload else (None, [])


# Career stage normalisation

STAGE_MAP = {
    "pinnacle":          "Pinnacle",
    "portfolio":         "Portfolio",
    "senior executive":  "Senior Executive",
    "senior exec":       "Senior Executive",
    "sr exec":           "Senior Executive",
    "executive":         "Executive",
    "exec":              "Executive",
    "mid-level":         "Executive",
    "mid level":         "Executive",
    "junior":            "Executive",
}

def _clean_stage(rec: dict) -> tuple[dict | None, list[str]]:
    stage = (rec.get("career_stage") or "").strip()
    canon = STAGE_MAP.get(stage.lower())
    if canon and canon != stage:
        return {"career_stage": canon}, [f"stage: '{stage}' → '{canon}'"]
    return None, []


# Availability normalisation

AVAIL_MAP = {
    "low":          "Low",
    "not available": "Low",
    "unavailable":  "Low",
    "none":         "Low",
    "mid":          "Mid",
    "medium":       "Mid",
    "moderate":     "Mid",
    "high":         "High",
    "available":    "High",
    "very high":    "High",
    "unknown":      "Unknown",
    "":             "Unknown",
}

def _clean_avail(rec: dict) -> tuple[dict | None, list[str]]:
    avail = (rec.get("availability_normalized") or "").strip()
    canon = AVAIL_MAP.get(avail.lower())
    if canon and canon != avail:
        return {"availability_normalized": canon}, [f"avail: '{avail}' → '{canon}'"]
    return None, []


# Risk level normalisation

RISK_MAP = {
    "none":     "",
    "no risk":  "",
    "low":      "Low",
    "medium":   "Medium",
    "med":      "Medium",
    "moderate": "Medium",
    "high":     "High",
    "critical": "Critical",
    "very high": "High",
}

def _clean_risk(rec: dict) -> tuple[dict | None, list[str]]:
    risk = (rec.get("risk_level") or "").strip()
    canon = RISK_MAP.get(risk.lower())
    if canon is not None and canon != risk:
        return {"risk_level": canon}, [f"risk: '{risk}' → '{canon or '(blank)'}' "]
    return None, []


# Runner

def run_pass(pass_name: str, records: list[dict], token: str,
             dry_run: bool) -> tuple[int, int]:
    """
    Run a single cleanup pass.
    Returns (changes_found, changes_applied).
    """
    found   = 0
    applied = 0

    for rec in records:
        rid  = rec["id"]
        name = rec.get("full_name", rec.get("slug", rid))

        payload  = {}
        messages = []

        if pass_name == "deceased":
            is_dec, reason = _is_deceased(rec)
            if is_dec:
                found += 1
                print(f"  [DECEASED] {name} — {reason}")
                if not dry_run:
                    try:
                        pb_delete(token, rid)
                        applied += 1
                        print(f"             ✓ deleted")
                    except Exception as e:
                        print(f"             ✗ {e}")
            continue  # deceased pass uses delete, skip merge below

        elif pass_name == "names":
            p, msgs = _clean_name(rec)
            if p: payload.update(p); messages.extend(msgs)

        elif pass_name == "career":
            p, msgs = _clean_stage(rec)
            if p: payload.update(p); messages.extend(msgs)

        elif pass_name == "avail":
            p, msgs = _clean_avail(rec)
            if p: payload.update(p); messages.extend(msgs)

        elif pass_name == "risk":
            p, msgs = _clean_risk(rec)
            if p: payload.update(p); messages.extend(msgs)

        if not payload:
            continue

        found += 1
        for msg in messages:
            print(f"  [{pass_name.upper()}] {name}: {msg}")

        if not dry_run:
            try:
                pb_patch(token, rid, payload)
                applied += 1
            except Exception as e:
                print(f"    ✗ PATCH failed: {e}")

    return found, applied


# Entry point

PASSES = ["deceased", "names", "career", "avail", "risk"]

def main():
    parser = argparse.ArgumentParser(description="PocketBase people cleanup")
    parser.add_argument("--pass", dest="passes", nargs="+",
                        choices=PASSES + ["all"], default=["all"],
                        help="Which passes to run (default: all)")
    parser.add_argument("--apply", action="store_true",
                        help="Actually apply changes (default is dry-run)")
    parser.add_argument("--report", action="store_true",
                        help="Show counts only, no change details")
    parser.add_argument("--pb-url",   default=PB_URL,   help="PocketBase URL")
    parser.add_argument("--pb-email", default=PB_EMAIL, help="Admin email")
    parser.add_argument("--pb-pass",  default=PB_PASS,  help="Admin password")
    args = parser.parse_args()

    global PB_URL
    PB_URL = args.pb_url.rstrip("/")

    dry_run = not args.apply

    # Auth
    email    = args.pb_email or input("PocketBase admin email: ").strip()
    password = args.pb_pass  or input("PocketBase admin password: ").strip()

    print(f"\n→ Authenticating with {PB_URL}…")
    try:
        token = pb_admin_auth(email, password)
        print("  ✓ Authenticated\n")
    except Exception as e:
        print(f"  ✗ Auth failed: {e}")
        sys.exit(1)

    # Fetch
    print("→ Fetching all people records…")
    records = pb_fetch_all(token)
    total   = len(records)

    if args.report:
        # Quick counts only
        dec    = sum(1 for r in records if _is_deceased(r)[0])
        stages = {}
        for r in records:
            s = r.get("career_stage") or "(blank)"
            stages[s] = stages.get(s, 0) + 1
        avails = {}
        for r in records:
            a = r.get("availability_normalized") or "(blank)"
            avails[a] = avails.get(a, 0) + 1
        risks = {}
        for r in records:
            rv = r.get("risk_level") or "(blank)"
            risks[rv] = risks.get(rv, 0) + 1

        print(f"\n{'─'*50}")
        print(f"  Total records     : {total}")
        print(f"  Deceased          : {dec}")
        print(f"\n  Career stages:")
        for k, v in sorted(stages.items(), key=lambda x: -x[1]):
            print(f"    {k:<30} {v}")
        print(f"\n  Availability:")
        for k, v in sorted(avails.items(), key=lambda x: -x[1]):
            print(f"    {k:<30} {v}")
        print(f"\n  Risk level:")
        for k, v in sorted(risks.items(), key=lambda x: -x[1]):
            print(f"    {k:<30} {v}")
        return

    # Run passes
    selected = PASSES if "all" in args.passes else args.passes
    mode_str = "DRY RUN (no changes)" if dry_run else "APPLY MODE"
    print(f"→ Running passes: {', '.join(selected)}  [{mode_str}]\n")
    if dry_run:
        print("  (use --apply to commit changes)\n")

    summary = {}
    for p in selected:
        print(f"{'─'*50}")
        print(f"  Pass: {p.upper()}")
        found, applied = run_pass(p, records, token, dry_run)
        summary[p] = (found, applied)
        label = "would change" if dry_run else "changed"
        print(f"  → {found} {label}" + (f", {applied} applied" if not dry_run else "") + "\n")

    # Summary
    print(f"{'═'*50}")
    print(f"  SUMMARY  ({mode_str})")
    print(f"{'─'*50}")
    for p, (found, applied) in summary.items():
        if dry_run:
            print(f"  {p:<12}  {found} would be changed")
        else:
            print(f"  {p:<12}  {applied}/{found} applied")
    print(f"{'═'*50}\n")

    if dry_run and any(v[0] for v in summary.values()):
        print("  Run with --apply to commit these changes.\n")


if __name__ == "__main__":
    main()
