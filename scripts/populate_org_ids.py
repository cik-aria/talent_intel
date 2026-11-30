"""
populate_org_ids.py — Add org_id column to companies.csv and register new orgs in orgs.json

Usage:
    python scripts/populate_org_ids.py           # preview (dry run)
    python scripts/populate_org_ids.py --apply   # write changes
"""

import argparse
import csv
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPANIES_FILE = ROOT / "config" / "companies.csv"
ORGS_FILE = ROOT / "orgs" / "orgs.json"

CATEGORY_TO_SECTOR = {
    "Banking & Finance": "bank",
    "Insurance": "insurance",
    "Technology & Digital Economy": "technology",
    "Technology": "technology",
    "Digital Solutions": "technology",
    "Digital Services": "technology",
    "ICT Solutions": "technology",
    "Telecommunications": "telco",
    "Energy & Infrastructure": "energy_infra",
    "Energy": "energy",
    "Clean Energy": "energy",
    "Renewable Energy": "energy",
    "Infrastructure": "infrastructure",
    "Construction": "construction",
    "Construction & Energy": "construction",
    "Construction & Property": "construction",
    "Engineering & Construction": "construction",
    "Engineering": "construction",
    "Property Development": "property",
    "Property Developer": "property",
    "Property & Construction": "property",
    "Property & Real Estate": "property",
    "Property Investment": "property",
    "Property Investment & Development": "property",
    "Property Development & Investment": "property",
    "Property Development & Property Investment": "property",
    "Property, Investment & Environment": "property",
    "Luxury Lifestyle Properties": "property",
    "Township & Property": "property",
    "Real Estate Investment": "reit",
    "Investment & Trade": "investment",
    "Investment": "investment",
    "Investment Consortium": "investment",
    "Agriculture & Rural Development": "agriculture",
    "Oil Palm Tree Farming": "plantation",
    "Semiconductor": "technology",
    "Electronic Manufacturing Services": "manufacturing",
    "Electronic Manufacturing": "manufacturing",
    "Manufacturing": "manufacturing",
    "Automation": "manufacturing",
    "Electrical Technology": "manufacturing",
    "Automotive": "manufacturing",
    "Food & Beverages": "consumer",
    "Retail": "consumer",
    "Retail, Property, Hospitality & Services": "consumer",
    "Pharmaceutical": "healthcare",
    "Transportation": "logistics",
    "Airlines": "logistics",
    "Airports": "logistics",
    "Social & Economic Development": "government",
    "Regulation & Governance": "regulator",
    "Special Funds & Authorities": "pension_fund",
    "Civil Engineering & Infrastructure": "infrastructure",
    "Multi-Sector Holdings": "conglomerate",
    "Human Resource Management Solutions, Cybersecurity & E-Logistics": "technology",
    "Safety Management System Certification": "professional_body",
    "Developer": "technology",
}

# Explicit overrides: company name fragment (lower) -> correct org_id
# Prevents substring false-positives
MANUAL_OVERRIDES = {
    "maybank investment bank": None,          # gets new ID, not Maybank's ORG00402
    "prudential bsn takaful": None,           # gets new ID, not BSN's ORG00505
    "kumpulan wang simpanan pekerja": "ORG-KWSP-MY",  # EPF; full_name mismatch in registry
    "kumpulan wang simpanan pekerja": "ORG-KWSP-MY",  # EPF; full_name mismatch in registry
    "al-rajhi banking & investment corporation": "ORG_ALRAJHI",
    "bank pertanian malaysia berhad": "ORG_AGRO",
    "mbsb bank berhad": "ORG_MBSB",
    "malaysia building society berhad": "ORG_MBSB",
    "malaysia debt ventures berhad": "ORG_MDV",
    "citaglobal berhad": "ORG_CITAGLOBAL",
    "theta edge berhad": "ORG_THETA_EDGE",
    "kuala lumpur kepong berhad": "ORG-KLK-MY",
    "ram rating services berhad": "ORG-RAM-MY",
    "igb berhad": "ORG-IGB-MY",
    "microsoft malaysia": "ORG_MICROSOFT_MY",
    "dell international services": "ORG_DELL",
    "hewlett packard enterprise": "ORG_HPE",
    "pos malaysia berhad": "ORG_POSMALAYSIA",
    "cimb investment bank berhad": "ORG-CIMB-IB",
    "cimb securities sdn bhd": "ORG-CIMB-SECURITIES",
    "mbsb investment bank berhad": "ORG_MBSB_IB",
    "agrobank": "ORG_AGRO",
    "yayasan khazanah": "ORG_YKHAZANAH",
    "minority shareholders watch group": "ORG-MSWG-MY",
    "consumer credit commission": "ORG-SKP-MY",
    "suruhanjaya kredit pengguna": "ORG-SKP-MY",
    "j.p. morgan chase bank berhad": "ORG99002",
}


def normalize(s: str) -> str:
    return re.sub(r"\s+", " ", s.lower().strip())


def strip_abbrev(s: str) -> str:
    """Remove trailing parenthetical abbreviations: 'Foo Berhad (FB)' -> 'foo berhad'"""
    return re.sub(r"\s*\([A-Z0-9\s&]+\)\s*$", "", s).strip()


def build_org_lookup(orgs: dict) -> dict[str, str]:
    lookup: dict[str, str] = {}
    for oid, v in orgs.items():
        for field in ("full_name", "name"):
            key = normalize(v.get(field, ""))
            if key and key not in lookup:
                lookup[key] = oid
    return lookup


def next_free_id(orgs: dict, start: int) -> int:
    used = set()
    for k in orgs:
        m = re.match(r"ORG(\d{5})$", k)
        if m:
            used.add(int(m.group(1)))
    n = start
    while n in used:
        n += 1
    return n


def derive_short_name(full_name: str) -> str:
    """Extract abbreviation from parentheses or use first words."""
    m = re.search(r"\(([A-Za-z0-9\s&]{2,15})\)", full_name)
    if m:
        return m.group(1).strip()
    words = full_name.split()
    return " ".join(words[:3]) if len(words) >= 3 else full_name


def match_company(company: str, lookup: dict) -> str | None:
    norm = normalize(company)

    # Check manual overrides first
    for fragment, oid in MANUAL_OVERRIDES.items():
        if fragment in norm:
            return oid  # None means "force new ID"

    # Exact match
    if norm in lookup:
        return lookup[norm]

    # Match after stripping abbreviation
    base = normalize(strip_abbrev(company))
    if base in lookup:
        return lookup[base]

    # Match if org full_name exactly contained in company name (or vice versa) — stricter than before
    for key, oid in lookup.items():
        if key and len(key) > 10:  # avoid short false positives
            if key == norm or key == base:
                return oid

    return None


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="Write changes (default: dry run)")
    args = parser.parse_args()

    companies = list(csv.DictReader(COMPANIES_FILE.read_text(encoding="utf-8").splitlines()))
    orgs_data = json.loads(ORGS_FILE.read_text(encoding="utf-8"))
    orgs = orgs_data["organisations"]

    lookup = build_org_lookup(orgs)
    next_id = next_free_id(orgs, 511)

    new_orgs: dict[str, dict] = {}
    assignments: list[tuple] = []  # (row_index, company, org_id, status)

    for c in companies:
        company = c["company"]
        existing = match_company(company, lookup)

        if existing:
            assignments.append((c["no"], company, existing, "existing"))
        else:
            # Generate new ID
            oid = f"ORG{next_id:05d}"
            next_id = next_free_id({**orgs, **new_orgs, oid: {}}, next_id + 1)
            sector = CATEGORY_TO_SECTOR.get(c["category"], "corporation")
            short = derive_short_name(company)
            new_orgs[oid] = {
                "name": short,
                "full_name": company,
                "country": "Malaysia",
                "sector": sector,
            }
            # Add to lookup so duplicates in CSV reuse same ID
            lookup[normalize(company)] = oid
            assignments.append((c["no"], company, oid, "new"))

    existing_count = sum(1 for _, _, _, s in assignments if s == "existing")
    new_count = sum(1 for _, _, _, s in assignments if s == "new")
    print(f"\nOrg ID assignments: {existing_count} existing matched, {new_count} new IDs generated")

    if not args.apply:
        print("\n--- EXISTING MATCHES ---")
        for no, co, oid, s in assignments:
            if s == "existing":
                print(f"  [{no:>3}] {co[:55]:<55} -> {oid}")
        print("\n--- NEW IDS (first 30) ---")
        count = 0
        for no, co, oid, s in assignments:
            if s == "new":
                print(f"  [{no:>3}] {co[:55]:<55} -> {oid}")
                count += 1
                if count >= 30:
                    print(f"  ... ({new_count - 30} more)")
                    break
        print("\nRun with --apply to write changes.")
        return 0

    # Update companies.csv
    fieldnames = list(companies[0].keys())
    if "org_id" not in fieldnames:
        fieldnames.append("org_id")
    rows_out = []
    for c, (no, _, oid, _) in zip(companies, assignments):
        row = dict(c)
        row["org_id"] = oid
        rows_out.append(row)

    with open(COMPANIES_FILE, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows_out)
    print(f"\n[updated] {COMPANIES_FILE} — added org_id column")

    # Update orgs.json
    orgs.update(new_orgs)
    with open(ORGS_FILE, "w", encoding="utf-8") as f:
        json.dump(orgs_data, f, ensure_ascii=False, indent=2)
    print(f"[updated] {ORGS_FILE} — added {len(new_orgs)} new orgs")
    print(f"\nTotal orgs in registry: {len(orgs)}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
