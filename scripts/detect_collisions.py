"""
detect_collisions.py — Flag "name collision" records: one person record that
actually conflates several different people sharing a common name.

Rule: nobody holds 2+ concurrent FULL-TIME EXECUTIVE roles (CEO / MD / President
/ Director-General / Governor / Executive Director-Chairman) at DIFFERENT
organisations at the same time. Such a record is physically impossible and is a
namesake conflation from extraction. Non-exec roles (NED, plain Chairman, board
seats) are NOT counted — genuine multi-board people are common and legitimate.

Confirmed genuine multi-role people (config/multirole_whitelist.json) are never
flagged.

Outputs:
  config/collisions.json     — slugs to quarantine (excluded from succession +
                               relationships by those builders)
  output/check_collisions.csv — for human verification

Usage: python scripts/detect_collisions.py
"""

import csv, json, re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Read source people files directly (collisions are single source records), so
# this can run BEFORE build_data.py without a data.json dependency.
DATA = []
for _f in sorted((ROOT / "people").glob("*.json")):
    if _f.name.startswith("_"):
        continue
    try:
        _d = json.loads(_f.read_text(encoding="utf-8"))
    except Exception:
        continue
    if _d.get("deceased"):
        continue
    _d["id"] = _f.stem
    DATA.append(_d)
WL = ROOT / "config" / "multirole_whitelist.json"
whitelist = set()
if WL.exists():
    whitelist = {n.lower() for n in json.loads(WL.read_text(encoding="utf-8")).get("names", [])}

EXEC = re.compile(r"chief executive|\bceo\b|managing director|group managing director|"
                  r"group chief executive|director[- ]?general|\bgovernor\b|"
                  r"executive chairman|executive director|\bpresident\b")
NOT_TOP = re.compile(r"deputy|vice|assistant|acting")

def norm_org(o):
    o = re.sub(r"\s+(berhad|bhd|sdn\.?\s*bhd\.?|group|holdings?|corporation|corp\.?|"
               r"ltd\.?|inc\.?|plc\.?)\b", "", (o or "").lower())
    return re.sub(r"[^a-z0-9]+", " ", o).strip()

def exec_orgs(p):
    orgs = {}
    for r in p.get("roles", []):
        if not r.get("is_current"):
            continue
        t = (r.get("role_title") or "").lower()
        if EXEC.search(t) and not NOT_TOP.search(t):
            o = norm_org(r.get("organization") or "")
            if o:
                orgs.setdefault(o, (r.get("role_title", ""), r.get("organization", "")))
    return orgs

collisions, rows = [], []
for p in DATA:
    if p["full_name"].lower() in whitelist:
        continue
    eo = exec_orgs(p)
    if len(eo) >= 2:
        collisions.append(p["id"])
        all_cur = sorted({(r.get("organization") or "") for r in p.get("roles", []) if r.get("is_current")})
        rows.append([p["id"], p["full_name"], len(eo),
                     " | ".join(f"{rt} @ {org}" for rt, org in eo.values()),
                     "; ".join(all_cur)])

# Union hand-verified collision names (catches non-exec collisions the rule misses)
MAN = ROOT / "config" / "collisions_manual.json"
if MAN.exists():
    man_names = {n.lower() for n in json.loads(MAN.read_text(encoding="utf-8")).get("names", [])}
    by_name = {p["full_name"].lower(): p for p in DATA}
    added = 0
    for nm in man_names:
        if nm in whitelist:
            continue
        p = by_name.get(nm)
        if p and p["id"] not in collisions:
            collisions.append(p["id"])
            all_cur = sorted({(r.get("organization") or "") for r in p.get("roles", []) if r.get("is_current")})
            rows.append([p["id"], p["full_name"], 0, "(hand-verified collision)", "; ".join(all_cur)])
            added += 1
    print(f"  + {added} hand-verified collisions unioned")

rows.sort(key=lambda r: -r[2])
(ROOT / "config" / "collisions.json").write_text(
    json.dumps({"_comment": "Records flagged as namesake conflations (2+ concurrent exec roles "
                "at different orgs). Excluded from succession + relationships.",
                "slugs": sorted(collisions)}, indent=2, ensure_ascii=False), encoding="utf-8")

OUT = ROOT / "output" / "check_collisions.csv"
with open(OUT, "w", newline="", encoding="utf-8-sig") as f:
    cw = csv.writer(f)
    cw.writerow(["id", "name", "n_exec_orgs", "conflicting_exec_roles", "all_current_orgs"])
    cw.writerows(rows)

print(f"Flagged {len(collisions)} collision records (whitelist: {len(whitelist)})")
print(f"  config/collisions.json + output/check_collisions.csv written")
for r in rows[:8]:
    print(f"  {r[2]} exec-orgs  {r[1]}")
