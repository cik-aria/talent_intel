"""
populate_websites.py — Add official website URLs to orgs.json

Usage:
    python scripts/populate_websites.py --dry-run     # preview missing
    python scripts/populate_websites.py               # lookup + apply all missing
    python scripts/populate_websites.py --apply-known # apply hardcoded URLs only (no API)
"""

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ORGS_FILE = ROOT / "orgs" / "orgs.json"

try:
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env", override=True)
except ImportError:
    pass

# Hardcoded known URLs — no API call needed for these
KNOWN_URLS: dict[str, str] = {
    # Regulators & Central Bank
    "ORG00001": "https://www.akpk.org.my",
    "ORG00300": "https://www.bnm.gov.my",
    "ORG00301": "https://www.treasury.gov.my",
    "ORG00302": "https://www.sc.com.my",
    "ORG00303": "https://www.pidm.gov.my",
    "ORG00304": "https://www.labuanfsa.gov.my",
    # Bursa ecosystem
    "ORG00400": "https://www.bursamalaysia.com",
    "ORG00401": "https://www.khazanah.com.my",
    "ORG00402": "https://www.maybank.com",
    "ORG00404": "https://www.rhbgroup.com",
    "ORG00405": "https://www.rhbgroup.com",
    "ORG00408": "https://www.kwap.gov.my",
    "ORG00417": "https://www.cimb.com",
    "ORG00419": "https://www.aeonbank.com.my",
    "ORG00424": "https://www.bankislam.com",
    "ORG00425": "https://www.tm.com.my",
    # Banks & Finance
    "ORG00500": "https://www.affinbank.com.my",
    "ORG00501": "https://www.affinbank.com.my",
    "ORG00502": "https://www.affinbank.com.my",
    "ORG00504": "https://www.tnb.com.my",
    "ORG00505": "https://www.bsn.com.my",
    "ORG00506": "https://www.ltat.org.my",
    "ORG00507": "https://www.affinislamicbank.com.my",
    "ORG00510": "https://www.tabunghaji.gov.my",
    "ORG-KWSP-MY": "https://www.kwsp.gov.my",
    "ORG00403": "https://www.pnb.com.my",
    "ORG_BANKRAKYAT": "https://www.bankrakyat.com.my",
    "ORG_PUBLICBANK": "https://www.publicbank.com.my",
    "ORG_EXIM_MY": "https://www.exim.com.my",
    "ORG-SMEBANK-MY": "https://www.smebank.com.my",
    "ORG-BPMB-MY": "https://www.bpmb.com.my",
    "ORG_MIDF": "https://www.midf.com.my",
    "ORG-CIMB-IB": "https://www.cimb.com",
    "ORG_MBSB": "https://www.mbsb.com.my",
    "ORG_MBSB_IB": "https://www.mbsb.com.my",
    "ORG_AGRO": "https://www.agrobank.com.my",
    "ORG_ALRAJHI": "https://www.alrajhibank.com.my",
    "ORG_MDV": "https://www.mdv.com.my",
    "ORG-CIMB-SECURITIES": "https://www.cimbsecurities.com",
    "ORG_MDEC": "https://mdec.my",
    "ORG_POSMALAYSIA": "https://www.pos.com.my",
    "ORG-KLK-MY": "https://www.klk.com.my",
    "ORG-RAM-MY": "https://www.ram.com.my",
    "ORG-IGB-MY": "https://www.igb.com.my",
    "ORG_MICROSOFT_MY": "https://www.microsoft.com/en-my",
    "ORG_DELL": "https://www.dell.com/en-my",
    "ORG_HPE": "https://www.hpe.com/h41271/404D.aspx",
    "ORG_CITAGLOBAL": "https://www.citaglobal.com",
    "ORG_THETA_EDGE": "https://www.thetaedge.com",
    "ORG-MSWG-MY": "https://www.mswg.org.my",
    "ORG-SKP-MY": "https://www.skp.gov.my",
}


def call_perplexity(prompt: str) -> str:
    api_key = os.getenv("PERPLEXITY_API_KEY")
    if not api_key:
        print("ERROR: PERPLEXITY_API_KEY not set", file=sys.stderr)
        sys.exit(1)

    payload = json.dumps({
        "model": "sonar",
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 256,
        "temperature": 0,
    }).encode("utf-8")

    delays = [10, 20, 40]
    for attempt, delay in enumerate(delays + [None], 1):
        try:
            req = urllib.request.Request(
                "https://api.perplexity.ai/chat/completions",
                data=payload,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data["choices"][0]["message"]["content"].strip()
        except urllib.error.HTTPError as e:
            if e.code == 429 and delay is not None:
                print(f"    Rate limited — waiting {delay}s...")
                time.sleep(delay)
            else:
                raise
    return ""


def find_website(org_name: str, country: str = "Malaysia") -> str:
    prompt = (
        f"What is the official website URL of '{org_name}' ({country})? "
        f"Reply with ONLY the URL (e.g. https://www.example.com). No explanation."
    )
    result = call_perplexity(prompt)
    # Extract first URL-looking token
    import re
    m = re.search(r"https?://[^\s\"'>]+", result)
    return m.group().rstrip("/.") if m else ""


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="Show missing without making changes")
    parser.add_argument("--apply-known", action="store_true", help="Apply hardcoded URLs only, no API calls")
    args = parser.parse_args()

    orgs_data = json.loads(ORGS_FILE.read_text(encoding="utf-8"))
    orgs = orgs_data["organisations"]

    missing = [(oid, v) for oid, v in orgs.items() if not v.get("website")]
    has_url = len(orgs) - len(missing)

    print(f"\nOrgs with website: {has_url}/{len(orgs)}")
    print(f"Missing:          {len(missing)}")

    if args.dry_run:
        print("\nMissing websites:")
        for oid, v in missing:
            known = KNOWN_URLS.get(oid, "")
            tag = f" -> {known}" if known else " [needs API lookup]"
            print(f"  {oid:<25} {v['full_name'][:55]:<55}{tag}")
        return 0

    updated = 0

    # Apply hardcoded known URLs
    for oid, url in KNOWN_URLS.items():
        if oid in orgs and not orgs[oid].get("website"):
            orgs[oid]["website"] = url
            updated += 1

    if args.apply_known:
        with open(ORGS_FILE, "w", encoding="utf-8") as f:
            json.dump(orgs_data, f, ensure_ascii=False, indent=2)
        print(f"\n[updated] Applied {updated} known URLs to {ORGS_FILE}")
        return 0

    # API lookup for remaining missing
    still_missing = [(oid, v) for oid, v in orgs.items() if not v.get("website")]
    print(f"\nLooking up {len(still_missing)} remaining URLs via Perplexity...\n")

    api_updated = 0
    for i, (oid, v) in enumerate(still_missing, 1):
        name = v.get("full_name") or v.get("name", "")
        country = v.get("country", "Malaysia")
        print(f"[{i}/{len(still_missing)}] {name[:60]}", end=" ... ", flush=True)
        url = find_website(name, country)
        if url:
            orgs[oid]["website"] = url
            api_updated += 1
            print(url)
        else:
            print("(not found)")
        time.sleep(1)  # gentle rate limiting

    total_updated = updated + api_updated
    with open(ORGS_FILE, "w", encoding="utf-8") as f:
        json.dump(orgs_data, f, ensure_ascii=False, indent=2)

    print(f"\n[updated] {ORGS_FILE}")
    print(f"  Known URLs applied: {updated}")
    print(f"  API lookups:        {api_updated}")
    print(f"  Total updated:      {total_updated}")
    remaining = sum(1 for v in orgs.values() if not v.get("website"))
    if remaining:
        print(f"  Still missing:      {remaining} (manual fill needed)")

    return 0


if __name__ == "__main__":
    sys.exit(main())
