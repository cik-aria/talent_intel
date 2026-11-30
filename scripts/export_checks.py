"""
export_checks.py — Emit targeted data-quality check CSVs from public/data.json.

Each CSV isolates one verifiable dimension with just the columns your
verification process needs. Run:  python scripts/export_checks.py
Outputs to output/check_*.csv
"""

import csv, json, re
from pathlib import Path
from collections import defaultdict
from itertools import combinations

ROOT = Path(__file__).resolve().parent.parent
DATA = json.loads((ROOT / "public" / "data.json").read_text(encoding="utf-8"))["people"]
OUT = ROOT / "output"
OUT.mkdir(exist_ok=True)

# already-merged slugs (skip as duplicate candidates)
merged = set()
dup = ROOT / "config" / "duplicates.csv"
if dup.exists():
    for r in csv.DictReader(open(dup, encoding="utf-8")):
        merged.add((r.get("drop_slug") or "").strip())
        merged.add((r.get("keep_slug") or "").strip())

def w(name, header, rows):
    p = OUT / name
    with open(p, "w", newline="", encoding="utf-8-sig") as f:
        cw = csv.writer(f); cw.writerow(header); cw.writerows(rows)
    print(f"  {name}: {len(rows)} rows")

# 1) RISK PROFILE — verify each adverse finding is real, current, correctly rated
risk = []
for p in DATA:
    lvl = (p.get("risk_level") or "").strip()
    if lvl and lvl.lower() not in ("none", ""):
        risk.append([p["id"], p["full_name"], p.get("current_primary_org",""),
                     p.get("current_primary_role",""), lvl,
                     (p.get("risk_notes","") or "")[:500], p.get("risk_scanned_date",""),
                     p.get("source_linkedin","")])
risk.sort(key=lambda r: {"High":0,"Medium":1,"Low":2}.get(r[4],3))
w("check_risk_profile.csv",
  ["id","name","org","role","risk_level","risk_notes","risk_scanned_date","linkedin"], risk)

# 2) SUSPECTED DUPLICATES — same person under >1 record (not already merged)
STOP={"bin","binti","al","abd","abdul","mohd","muhammad","tan","sri","dato","datuk",
      "datin","tun","dr","prof","ir","haji","hajah","syed","raja","wan","nik","tengku","seri","bin/binti"}
def sig_tokens(n):
    return {t for t in re.findall(r"[a-z]+", (n or "").lower()) if len(t)>=4 and t not in STOP}
idx=defaultdict(list)
for p in DATA:
    if p["id"] in merged: continue
    for t in sig_tokens(p["full_name"]): idx[t].append(p)
pairs={}
for t,grp in idx.items():
    if len(grp)>40: continue
    for a,b in combinations(grp,2):
        if a["id"]==b["id"]: continue
        sa,sb=sig_tokens(a["full_name"]),sig_tokens(b["full_name"])
        shared=sa&sb
        if len(shared)<2: continue
        aa,ab=a.get("estimated_age") or 0, b.get("estimated_age") or 0
        if aa and ab and abs(aa-ab)>4: continue
        key=tuple(sorted([a["id"],b["id"]]))
        if key in pairs: continue
        pairs[key]=[a["id"],a["full_name"],a.get("current_primary_org",""),aa or "",
                    b["id"],b["full_name"],b.get("current_primary_org",""),ab or "",
                    " ".join(sorted(shared))]
w("check_suspected_duplicates.csv",
  ["id_a","name_a","org_a","age_a","id_b","name_b","org_b","age_b","shared_name_tokens"],
  sorted(pairs.values(), key=lambda r:-len(r[8].split())))

# 3) DECEASED / INACTIVE RISK — still alive AND still in the stated current role?
di=[]
for p in DATA:
    age=p.get("estimated_age") or 0
    ljc=p.get("last_job_change_year") or 0
    cur=[r for r in p.get("roles",[]) if r.get("is_current")]
    if age>=78 or (ljc and ljc<=2017) or not cur:
        di.append([p["id"],p["full_name"],p.get("current_primary_org",""),
                   p.get("current_primary_role",""),age or "",ljc or "",len(cur)])
di.sort(key=lambda r:-(r[4] if isinstance(r[4],int) else 0))
w("check_deceased_or_inactive.csv",
  ["id","name","org","role","estimated_age","last_job_change_year","num_current_roles"], di)

# 4) PHOTOS — does the image actually depict this person?
ph=[]
for p in DATA:
    url=p.get("photo_url","")
    if url:
        ph.append([p["id"],p["full_name"],p.get("current_primary_org",""),url,
                   p.get("photo_source",""),p.get("photo_confidence") or "",
                   p.get("photo_context_url","")])
ph.sort(key=lambda r:(r[5] if isinstance(r[5],(int,float)) else 1))
w("check_photos.csv",
  ["id","name","org","photo_url","photo_source","photo_confidence","photo_context_url"], ph)

print("\nDone — check_*.csv written to output/")
