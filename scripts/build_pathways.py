"""
build_pathways.py — Feeder routes into target leadership roles.

Reads var/report_cache/data.json and, for each target destination role (Group CEO / MD
and Chairman), mines the career histories of everyone who reached that role to
surface:
  - feeder organisations (where they came from)
  - stepping-stone roles (the role held immediately before arriving)
  - sector origins (which sectors produce these leaders)
  - median years from first role to the target role
  - exemplar career paths

Output: var/report_cache/pathways.json  (consumed by public/pathways.html)

Usage:
    python scripts/build_pathways.py
"""

import argparse
import json
import re
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from statistics import median

ROOT      = Path(__file__).resolve().parent.parent
DATA_JSON = ROOT / "var" / "report_cache" / "data.json"
OUT_JSON  = ROOT / "var" / "report_cache" / "pathways.json"

# Sector classification (compact; mirrors build_succession)

def classify_sector(org: str) -> str:
    o = (org or "").lower()
    if not o:
        return "other"
    table = [
        ("banking",      ("bank", "rhb", "cimb", "maybank", "ambank", "alliance", "affin",
                          "hong leong", "public bank", "ocbc", "hsbc", "uob", "bsn", "agrobank")),
        ("insurance",    ("insurance", "takaful", "assurance", "allianz", "great eastern",
                          "etiqa", "prudential", "aia ", "axa ")),
        ("glc",          ("khazanah", "pnb", "kwsp", "kwap", "ltat", "tabung haji", "permodalan",
                          "jcorp", "ekovest", "sedc", "pkns", "sime darby", "ytl", "uem ",
                          "boustead", "petronas", "tnb ", "tenaga", "telekom malaysia", "axiata",
                          "celcom", "maxis", "digi")),
        ("conglomerate", ("genting", "mr d.i.y", "top glove", "press metal", "ioi ",
                          "kuala lumpur kepong", "hartalega", "supermax", "qsr", "berjaya")),
        ("tech",         ("digital", "tech", "mimos", "mdec", "skmm", "cybersecurity", "communications")),
        ("government",   ("ministry", "kementerian", "jabatan", "agency", "perbadanan", "lembaga",
                          "suruhanjaya", "commission", "authority", "council")),
        ("education",    ("university", "universiti", "institut", "college", "school", "research")),
        ("healthcare",   ("hospital", "medical", "health", "pharmaniaga")),
        ("plantation",   ("plantation", "felda", "felcra", "sawit", "estate")),
        ("property",     ("property", "real estate", "land", "sunrise", "i&p", "guocoland")),
        ("aviation",     ("aviation", "airport", "airlines", "mas ", "airasia", "firefly")),
        ("media",        ("media", "tv ", "broadcast", "astro", "rtm", "edge", "star ", "nst", "bernama")),
    ]
    for sector, kws in table:
        if any(k in o for k in kws):
            return sector
    return "other"

def normalise_org(org: str) -> str:
    if not org:
        return ""
    org = re.sub(r"\s+(Berhad|Bhd|Sdn\.?\s*Bhd\.?|Group|Holdings?|Corporation|Corp\.?|Ltd\.?|Inc\.?|Plc\.?)$",
                 "", org.strip(), flags=re.IGNORECASE).strip()
    return re.sub(r"\s+", " ", org)

# Text clean-up

# Some source names carry invisible zero-width characters.
_ZERO_WIDTH = re.compile(r"[​-‍⁠﻿]")

def clean_text(value) -> str:
    return re.sub(r"\s+", " ", _ZERO_WIDTH.sub("", str(value or ""))).strip()

# Target role detection

_CEO_KW = ("chief executive", " ceo", "group ceo", "group managing director",
           "managing director", "director general", "director-general", "governor")
# A "Director General of <X> Division" heads a division, not the organisation.
_SUB_UNIT = re.compile(r"\b(division|department|section|unit|branch|bahagian)\b")
_COMMITTEE = re.compile(r"committee|\bnrc\b|\bexco\b|\barc\b|\bbrc\b|\brmc\b")
# Titles naming a unit or a stand-in rather than the organisation's top seat (same rule
# as build_succession's is_top_seat).
_NOT_SEAT = re.compile(r"\bco[- ]?(chief|ceo)|\b(acting|interim)\b|past chair|former|chairman'?s office|"
                       r"subsidiary|\bbranch\b|\bregional\b|\bregion\b|\bunit\b|head of|country head")
_SEAT_QUALIFIER = re.compile(r"director|executive|officer|\bceo\b|president|board|member|chair")

def matches_target(title: str, target: str) -> bool:
    t = " " + clean_text(title).lower()
    if _NOT_SEAT.search(t.replace("’", "'")):
        return False
    if target == "chairman":
        is_chair = "chairman" in t or "chairwoman" in t or bool(re.search(r"\bchair\b", t))
        return is_chair and not _COMMITTEE.search(t) and not re.search(r"\b(deputy|vice)\b", t)
    if target == "ceo":
        if any(x in t for x in ("deputy", "vice", "assistant", "acting")):
            return False
        if ("director general" in t or "director-general" in t) and _SUB_UNIT.search(t):
            return False
        if "," in t and not _SEAT_QUALIFIER.search(t.split(",", 1)[1]):
            return False   # "Managing Director, Energy and Utilities" heads a unit
        return any(k in t for k in _CEO_KW)
    return False

TARGET_LABEL = {"chairman": "Chairman", "ceo": "Group CEO / Managing Director"}

# Organisation identity
# Feeder organisations are counted per organisation, not per spelling: roles carry an
# org_id about 40% of the time, so names are matched to ids through every role that has
# both ("PETRONAS" and "Petroliam Nasional Berhad (PETRONAS)" are the same company;
# "PETRONAS Gas" is not).

_LEGAL_SUFFIX = re.compile(r"\s+(berhad|bhd\.?|sdn\.?\s*bhd\.?|group|holdings?|corporation|corp\.?|"
                           r"limited|ltd\.?|inc\.?|plc\.?)$")

def org_key(name: str) -> str:
    n = clean_text(name).lower()
    n = re.sub(r"\([^)]*\)", " ", n)
    n = re.sub(r"[^\w&\s]", " ", n)
    n = re.sub(r"\s+", " ", n).strip()
    while True:
        stripped = _LEGAL_SUFFIX.sub("", n).strip()
        if stripped == n:
            return n
        n = stripped

def org_acronym(name: str) -> str:
    """The abbreviation in brackets, e.g. "PETRONAS" in "Petroliam Nasional Berhad (PETRONAS)".
    Only capitals count, so "(Malaysia)" in "OCBC Bank (Malaysia) Berhad" does not."""
    m = re.search(r"\(([A-Z][A-Z0-9&.\-]{1,14})\)", clean_text(name))
    return m.group(1).lower() if m else ""


class OrgIndex:
    def __init__(self, people: list, org_names: dict | None = None):
        self.names = {k: clean_text(v) for k, v in (org_names or {}).items() if k and v}
        self._ids = defaultdict(Counter)
        for oid, name in self.names.items():
            self._add(name, oid, 5)
        for p in people:
            for r in p.get("roles", []):
                if r.get("org_id") and r.get("organization"):
                    self._add(r["organization"], r["org_id"], 1)

    def _add(self, name, oid, weight):
        for key in {org_key(name), org_acronym(name)} - {""}:
            self._ids[key][oid] += weight

    def resolve(self, role: dict) -> str:
        """org_id for a role, from the role itself or from its name; '' when unknown."""
        if role.get("org_id"):
            return role["org_id"]
        name = role.get("organization", "")
        for key in (org_key(name), org_acronym(name)):
            if key and self._ids.get(key):
                return self._ids[key].most_common(1)[0][0]
        return ""

    def display(self, role: dict, oid: str) -> str:
        return self.names.get(oid) or normalise_org(clean_text(role.get("organization", "")))

# Stepping-stone bucketing

_BOARD_SEAT = re.compile(r"non[- ]?executive|independent|board member|member,? board|board director|"
                         r"member of the board|trustee|commission(er| member)|alternate director|^director$|"
                         r"^director ?/ ?board|^board of directors?$")
_GOVT = re.compile(r"ministry|kementerian|secretary[- ]general|state secretary|deputy secretary|undersecretary|"
                   r"under-secretary|director general|director-general|jabatan|civil service|governor|"
                   r"administrative and diplomatic|federal counsel|seconded officer|ambassador|high commissioner")
_FOUNDER = re.compile(r"\bfounder\b|co-founder|business operator|\bowner\b|entrepreneur")
_ACADEMIC = re.compile(r"professor|lecturer|\bdean\b|\bfellow\b|researcher|academic")
_PROFESSIONAL = re.compile(r"engineer|accountant|analyst|consultant|pilot|practitioner|doctor|physician|"
                           r"lawyer|advocate|auditor|architect|actuary|economist|scientist")

def role_bucket(title: str) -> str:
    t = clean_text(title).lower()
    if ("deputy" in t or "vice" in t) and ("chief executive" in t or "ceo" in t or "president" in t
                                           or "managing director" in t):
        return "Deputy / Vice CEO"
    if "chief financial" in t or re.search(r"\bcfo\b", t) or "finance director" in t:
        return "CFO / Finance Lead"
    if "chief operating" in t or re.search(r"\bcoo\b", t):
        return "COO / Operations Lead"
    if "chairman" in t or "chairwoman" in t or re.search(r"\bchair\b", t):
        return "Chairman elsewhere"
    if "chief executive" in t or re.search(r"\bceo\b", t) or "managing director" in t \
            or t in ("president", "president director", "president & ceo"):
        return "CEO of another organisation"
    if "chief" in t or "general counsel" in t:
        return "Other C-Suite (CRO/CTO/CHRO…)"
    if _GOVT.search(t):
        return "Government / Civil Service"
    if "executive director" in t and "non" not in t:
        return "Executive Director"
    if _BOARD_SEAT.search(t):
        return "Board seat (non-executive)"
    if "partner" in t:
        return "Partner (Advisory / Legal)"
    if _FOUNDER.search(t):
        return "Founder / Owner"
    if ("head" in t or "general manager" in t or re.search(r"\bgm\b", t) or "vice president" in t
            or "manager" in t or "director" in t):
        return "Head of Function / Senior Manager"
    if _ACADEMIC.search(t):
        return "Academic"
    if _PROFESSIONAL.search(t):
        return "Professional / Specialist"
    return "Other"

def _yf(role: dict):
    y = role.get("year_from")
    return y if isinstance(y, int) else None


def _distinct(roles: list) -> list:
    seen, out = set(), []
    for r in roles:
        k = (clean_text(r.get("role_title")).lower(), org_key(r.get("organization", "")))
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


def mine_target(people: list, target: str, max_exemplars: int = 8, org_names: dict | None = None) -> dict:
    feeder_orgs   = Counter()
    feeder_label  = {}
    stepping      = Counter()
    sector_orig   = Counter()
    years_list    = []
    exemplars     = []
    orgs          = OrgIndex(people, org_names)

    for p in people:
        roles = [r for r in p.get("roles", []) if r.get("role_title")]
        # Arrival = the earliest dated role matching the target. Without a date we can't
        # know which role came immediately before, so the person is left out rather than
        # guessed at (that guess used roles held after the arrival).
        target_roles = [r for r in roles if matches_target(r.get("role_title", ""), target) and _yf(r) is not None]
        if not target_roles:
            continue
        arrival = min(target_roles, key=_yf)
        arrival_yr = _yf(arrival)

        prior = _distinct(sorted((r for r in roles if _yf(r) is not None and _yf(r) < arrival_yr), key=_yf))
        if not prior:
            continue

        immediate = prior[-1]
        oid = orgs.resolve(immediate)
        key = oid or "name:" + org_key(immediate.get("organization", ""))
        if key != "name:":
            feeder_orgs[key] += 1
            feeder_label.setdefault(key, orgs.display(immediate, oid))
        stepping[role_bucket(immediate.get("role_title", ""))] += 1

        first = prior[0]
        sector_orig[classify_sector(first.get("organization", ""))] += 1
        years_list.append(arrival_yr - _yf(first))

        path = [{"org": clean_text(r.get("organization", "")), "role": clean_text(r.get("role_title", "")),
                 "year": _yf(r)} for r in prior + [arrival]]
        exemplars.append({
            "id":    p.get("id"),
            "name":  clean_text(p.get("full_name")),
            "steps": len(prior),
            "orgs":  len({org_key(r.get("organization", "")) for r in prior}),
            "dest":  org_key(arrival.get("organization", "")),
            "tracked": orgs.resolve(arrival) in orgs.names,
            "path":  path,
        })

    # Examples: well-documented climbs (several dated steps across several organisations)
    # into an organisation we track, one per destination so the list isn't one company's
    # succession. Without organisation records (tests, older caches) any destination counts.
    exemplars.sort(key=lambda e: (-min(e["steps"], 8), -e["orgs"], e["name"]))
    chosen, used = [], set()
    for e in exemplars:
        if e["steps"] >= 3 and e["dest"] not in used and (e["tracked"] or not orgs.names):
            chosen.append(e)
            used.add(e["dest"])
        if len(chosen) == max_exemplars:
            break

    return {
        "target_role":  TARGET_LABEL[target],
        "kind":         target,
        "n_people":     sum(stepping.values()),
        "feeder_orgs":  [{"org": feeder_label[k], "count": c} for k, c in feeder_orgs.most_common(15)],
        "stepping_stones": [{"role": r, "count": c} for r, c in stepping.most_common(14)],
        "sector_origins":  [{"sector": s, "count": c} for s, c in sector_orig.most_common() if s != "other"],
        "median_years_to_target": round(median(years_list)) if years_list else None,
        "n_with_timing": len(years_list),
        "exemplars":    [{"id": e["id"], "name": e["name"], "path": e["path"]} for e in chosen],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exemplars", type=int, default=8)
    args = ap.parse_args()

    if not DATA_JSON.exists():
        raise SystemExit(f"ERROR: {DATA_JSON} not found — run build_data.py first")

    import sys
    sys.path.insert(0,str(ROOT))
    from talent_ingest.pocketbase import load_report
    data = load_report(DATA_JSON)
    people = data.get("people", [])
    print(f"Loaded {len(people)} people from data.json")

    org_names = data.get("organisations") or {}
    targets = [mine_target(people, t, args.exemplars, org_names) for t in ("ceo", "chairman")]

    out = {
        "generated": datetime.now(timezone.utc).isoformat(),
        "targets":   targets,
    }
    from talent_ingest.report_cache import write_dataset
    write_dataset(OUT_JSON,out,data)
    size_kb = OUT_JSON.stat().st_size / 1024
    print(f"\nWrote {OUT_JSON} ({size_kb:.0f} KB)")
    for t in targets:
        print(f"  {t['target_role']}: {t['n_people']} people, "
              f"median {t['median_years_to_target']}y to target, "
              f"{len(t['feeder_orgs'])} feeder orgs")


if __name__ == "__main__":
    main()
