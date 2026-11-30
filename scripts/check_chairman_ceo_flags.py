"""
check_chairman_ceo_flags.py
Cross-reference the hand-validated chairman/CEO list against our people data.

For each validated entry:
  - Is the person in our data?
  - Do they have a current role at that org?
  - Are their is_chairman / is_csuite flags set correctly?

Output: output/check_chairman_ceo_flags.csv
"""

import csv, json, re
from pathlib import Path
from collections import defaultdict

ROOT = Path(__file__).resolve().parent.parent
CSV_PATH = Path(r"D:\git\Co_Work\company_chairman_ceo_list.csv")

# helpers

STRIP_SUFFIX = re.compile(
    r"\s+(berhad|bhd|sdn\.?\s*bhd\.?|group|holdings?|corporation|corp\.?|"
    r"ltd\.?|inc\.?|plc\.?|berhad\s+\(.*?\))\b",
    re.I,
)
JUNK = re.compile(r"[^a-z0-9]+")

def norm_org(o):
    o = STRIP_SUFFIX.sub("", (o or "").lower())
    return JUNK.sub(" ", o).strip()


HONORIFICS = re.compile(
    r"\b(tan sri|dato' sri|dato sri|datuk seri|datuk|dato'|dato|datin|tun|"
    r"tengku|nik|haji|hajjah|dr\.?|prof\.?|ir\.?|ts\.?)\b",
    re.I,
)

def strip_hon(name):
    return re.sub(r"\s+", " ", HONORIFICS.sub("", name)).strip()


def org_match(csv_norm, role_norm):
    """Return True if the two normalised org strings refer to the same entity."""
    if not csv_norm or not role_norm:
        return False
    # Exact
    if csv_norm == role_norm:
        return True
    # One contains the other
    if csv_norm in role_norm or role_norm in csv_norm:
        return True
    # Word-overlap: ≥60 % of the shorter string's words appear in the longer
    w1, w2 = set(csv_norm.split()), set(role_norm.split())
    shorter = min(len(w1), len(w2))
    if shorter == 0:
        return False
    overlap = len(w1 & w2)
    return overlap / shorter >= 0.60


# load data

data = json.loads((ROOT / "public" / "data.json").read_text(encoding="utf-8"))
people = data["people"]

# Pre-compute normalised org for every current role
for p in people:
    for r in p.get("roles", []):
        r["_org_norm"] = norm_org(r.get("organization", ""))

# Name → person(s) maps  (full name + de-honoric fallback)
name_full = defaultdict(list)
name_clean = defaultdict(list)
for p in people:
    name_full[p["full_name"].lower()].append(p)
    cl = strip_hon(p["full_name"].lower())
    if cl:
        name_clean[cl].append(p)


def find_person(raw_name):
    """Return matching person(s) from our data, or []."""
    key = raw_name.lower().strip()
    hits = name_full.get(key) or name_clean.get(strip_hon(key)) or []
    # Also try stripping parenthetical alt names from CSV e.g. "Foo Bar (Tan Sri Foo)"
    if not hits:
        key2 = re.sub(r"\s*\(.*?\)", "", key).strip()
        hits = name_full.get(key2) or name_clean.get(strip_hon(key2)) or []
    return hits


# load validated CSV

with open(CSV_PATH, encoding="utf-8-sig") as f:
    csv_rows = list(csv.DictReader(f))

# reconcile

out_rows = []

for row in csv_rows:
    val_name    = row["name"].strip()
    category    = row["category"].strip()   # 'Chairman' or 'CEO/MD'
    company     = row["company"].strip()
    company_id  = row["company_id"].strip()
    val_role    = row["role"].strip()
    source      = row["source"].strip()
    csv_org_norm = norm_org(company)

    candidates = find_person(val_name)

    if not candidates:
        out_rows.append(dict(
            company_id=company_id, company=company, category=category,
            validated_name=val_name, validated_role=val_role,
            in_our_data="NO", slug="", has_current_role_at_org="",
            our_current_role="", is_chairman="", is_csuite="", is_senior_mgmt="",
            status="NOT_IN_DATA", note="", source=source,
        ))
        continue

    for p in candidates:
        slug         = p["id"]
        is_chairman  = p.get("is_chairman", False)
        is_csuite    = p.get("is_csuite", False)
        is_sm        = p.get("is_senior_mgmt", False)

        cur_at_org = [
            r for r in p.get("roles", [])
            if r.get("is_current") and org_match(csv_org_norm, r["_org_norm"])
        ]

        if cur_at_org:
            our_role = " | ".join(r["role_title"] for r in cur_at_org)
            has_cur  = "YES"

            if category == "Chairman":
                status = "MATCH" if is_chairman else "FLAG_MISMATCH"
                note   = "" if is_chairman else "is_chairman should be True"
            else:
                status = "MATCH" if is_csuite else "FLAG_MISMATCH"
                note   = "" if is_csuite else "is_csuite should be True"
        else:
            our_role = ""
            has_cur  = "NO"
            # Check if they're in our data but with a different org
            any_cur  = [r for r in p.get("roles", []) if r.get("is_current")]
            if any_cur:
                other_orgs = ", ".join(
                    r.get("organization", "") for r in any_cur[:3]
                )
                status = "NO_CURRENT_ROLE_AT_ORG"
                note   = f"current elsewhere: {other_orgs}"
            else:
                status = "NO_CURRENT_ROLE"
                note   = "person found but no current roles at all"

        out_rows.append(dict(
            company_id=company_id, company=company, category=category,
            validated_name=val_name, validated_role=val_role,
            in_our_data="YES", slug=slug,
            has_current_role_at_org=has_cur,
            our_current_role=our_role,
            is_chairman="Y" if is_chairman else "N",
            is_csuite="Y" if is_csuite else "N",
            is_senior_mgmt="Y" if is_sm else "N",
            status=status, note=note, source=source,
        ))

# write

OUT = ROOT / "output" / "check_chairman_ceo_flags.csv"
with open(OUT, "w", newline="", encoding="utf-8-sig") as f:
    cw = csv.DictWriter(f, fieldnames=list(out_rows[0].keys()))
    cw.writeheader()
    cw.writerows(out_rows)

# summary

by_status = defaultdict(int)
for r in out_rows:
    by_status[r["status"]] += 1

print(f"Validated entries processed : {len(csv_rows)}")
print(f"Output rows                 : {len(out_rows)}")
print()
print("Status breakdown:")
for k, v in sorted(by_status.items(), key=lambda x: -x[1]):
    print(f"  {k:<30s} {v:>4d}")

# Spotlight: flag mismatches
mismatches = [r for r in out_rows if r["status"] == "FLAG_MISMATCH"]
if mismatches:
    print(f"\nFlag mismatches ({len(mismatches)}):")
    for r in mismatches[:30]:
        print(f"  {r['category']:10s} | {r['validated_name']:<40s} | {r['company'][:40]} | {r['note']}")

print(f"\nWritten: {OUT}")
