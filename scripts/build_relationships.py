"""
build_relationships.py — Mine PocketBase-derived reporting cache for relationship edges.

Relationship types detected:
  - same_org         : two people at the same organisation simultaneously
  - shared_employer  : two people at the same org at any point (may not overlap)
  - board_interlock  : both hold board/NED/chair roles at the same org
  - shared_education : same university
  - co_director      : both are directors/board members across multiple same orgs

Output: var/report_cache/exports/relationships.json  (nodes + edges for graph visualisation)
        var/report_cache/exports/relationships.csv   (flat edge list)

Usage:
    python scripts/build_relationships.py
    python scripts/build_relationships.py --min-confidence 0.7
    python scripts/build_relationships.py --org "Maybank"
"""

import argparse
import csv
import json
import re
from collections import defaultdict
from pathlib import Path
from datetime import datetime

ROOT        = Path(__file__).resolve().parent.parent
PEOPLE_DIR  = ROOT / "people"
OUTPUT_DIR  = ROOT / "var" / "report_cache" / "exports"
PUBLIC_DIR  = ROOT / "var" / "report_cache"
DUP_CSV     = ROOT / "config" / "duplicates.csv"


def canon(pid: str) -> str:
    """Preserve the identity provided by PocketBase; no local overrides."""
    return pid

# Helpers

def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")


def normalise_org(org: str) -> str:
    """Normalise org names for matching (strip Berhad/Bhd suffixes etc.)."""
    if not org:
        return ""
    org = org.strip()
    # Remove common suffixes that create false non-matches
    org = re.sub(r"\s+(Berhad|Bhd|Sdn\.?\s*Bhd\.?|Group|Holdings?|Corporation|Corp\.?|Ltd\.?|Inc\.?|Plc\.?)$",
                 "", org, flags=re.IGNORECASE).strip()
    # Collapse whitespace
    org = re.sub(r"\s+", " ", org)
    return org.lower()


def is_board_role(title: str) -> bool:
    if not title:
        return False
    t = title.lower()
    keywords = ["director", "chairman", "chairwoman", "chair", "trustee",
                "commissioner", "board member", "non-executive", "ned "]
    return any(k in t for k in keywords)


def _to_int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def years_overlap(a_from, a_to, b_from, b_to) -> bool:
    """Return True if two tenure ranges overlap (None = open-ended / unknown)."""
    af = _to_int(a_from)
    bf = _to_int(b_from)
    ae = _to_int(a_to) or 2026
    be = _to_int(b_to) or 2026
    if af is None or bf is None:
        return False
    return af <= be and bf <= ae


# Load all people

def load_people():
    import sys
    sys.path.insert(0,str(ROOT))
    from talent_ingest.pocketbase import load_report
    report=load_report(ROOT/'var'/'report_cache'/'data.json')
    return {p['_pid']:p for p in report['people']}


# Build org → people index

def build_org_index(people: dict):
    """Map normalised_org → list of (pid, role_dict)."""
    org_index = defaultdict(list)
    for pid, p in people.items():
        for role in p.get("roles", []):
            org = role.get("organization", "")
            if not org:
                continue
            norg = normalise_org(org)
            if len(norg) < 4:
                continue
            org_index[norg].append({
                "pid":        pid,
                "name":       p.get("full_name", pid),
                "org":        org,
                "norg":       norg,
                "title":      role.get("role_title", ""),
                "year_from":  role.get("year_from"),
                "year_to":    role.get("year_to"),
                "is_current": role.get("is_current", False),
                "is_board":   is_board_role(role.get("role_title", "")),
            })
    return org_index


def build_edu_index(people: dict):
    """Map normalised_institution → list of pids."""
    edu_index = defaultdict(list)
    for pid, p in people.items():
        edu = p.get("education_summary", "") or ""
        # Extract institution names heuristically (capitalised words after 'from'/'at'/'University'/'Institut')
        institutions = re.findall(
            r"(?:University|Universiti|Institut|College|School|Academy)\s+[\w\s,]+",
            edu, re.IGNORECASE
        )
        for inst in institutions:
            inst = inst.strip().rstrip(",.")
            ninst = normalise_org(inst)
            if len(ninst) > 6:
                edu_index[ninst].append({"pid": pid, "name": p.get("full_name", pid), "inst": inst})
    return edu_index


# Edge builders

def build_org_edges(org_index: dict) -> list[dict]:
    edges = []
    seen  = set()

    for norg, members in org_index.items():
        if len(members) < 2:
            continue
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, b = members[i], members[j]
                if a["pid"] == b["pid"]:
                    continue
                pair_key = tuple(sorted([a["pid"], b["pid"]])) + (norg,)
                if pair_key in seen:
                    continue
                seen.add(pair_key)

                overlap = years_overlap(a["year_from"], a["year_to"],
                                        b["year_from"], b["year_to"])

                # Board interlock: both hold board roles at same org
                if a["is_board"] and b["is_board"]:
                    rel_type   = "board_interlock"
                    confidence = 0.9 if overlap else 0.7
                # Same org, overlapping tenure
                elif overlap:
                    rel_type   = "same_org"
                    confidence = 0.85
                # Shared employer (no confirmed overlap)
                else:
                    rel_type   = "shared_employer"
                    confidence = 0.6

                edges.append({
                    "person_a":      a["pid"],
                    "person_a_name": a["name"],
                    "person_b":      b["pid"],
                    "person_b_name": b["name"],
                    "relationship":  rel_type,
                    "org":           a["org"],
                    "org_norm":      norg,
                    "role_a":        a["title"],
                    "role_b":        b["title"],
                    "year_from_a":   a["year_from"],
                    "year_from_b":   b["year_from"],
                    "confidence":    confidence,
                    "source":        "roles_data",
                })
    return edges


def build_edu_edges(edu_index: dict) -> list[dict]:
    edges = []
    seen  = set()
    for ninst, members in edu_index.items():
        if len(members) < 2:
            continue
        for i in range(len(members)):
            for j in range(i + 1, len(members)):
                a, b = members[i], members[j]
                if a["pid"] == b["pid"]:
                    continue
                pair_key = tuple(sorted([a["pid"], b["pid"]])) + (ninst,)
                if pair_key in seen:
                    continue
                seen.add(pair_key)
                edges.append({
                    "person_a":      a["pid"],
                    "person_a_name": a["name"],
                    "person_b":      b["pid"],
                    "person_b_name": b["name"],
                    "relationship":  "shared_education",
                    "org":           a["inst"],
                    "org_norm":      ninst,
                    "role_a":        "alumnus",
                    "role_b":        "alumnus",
                    "year_from_a":   None,
                    "year_from_b":   None,
                    "confidence":    0.55,
                    "source":        "education_data",
                })
    return edges


def build_co_director_edges(edges: list[dict]) -> list[dict]:
    """Find pairs who are both board members at 2+ orgs — stronger signal."""
    board_pairs = defaultdict(list)
    for e in edges:
        if e["relationship"] == "board_interlock":
            key = tuple(sorted([e["person_a"], e["person_b"]]))
            board_pairs[key].append(e["org"])

    co_dir_edges = []
    seen = set()
    for (pa, pb), orgs in board_pairs.items():
        if len(orgs) >= 2:
            key = (pa, pb, "co_director")
            if key not in seen:
                seen.add(key)
                co_dir_edges.append({
                    "person_a":      pa,
                    "person_a_name": next(e["person_a_name"] for e in edges if e["person_a"] == pa or e["person_b"] == pa),
                    "person_b":      pb,
                    "person_b_name": next(e["person_b_name"] for e in edges if e["person_a"] == pb or e["person_b"] == pb),
                    "relationship":  "co_director",
                    "org":           " | ".join(orgs[:5]),
                    "org_norm":      "",
                    "role_a":        "board",
                    "role_b":        "board",
                    "year_from_a":   None,
                    "year_from_b":   None,
                    "confidence":    0.95,
                    "source":        "roles_data",
                })
    return co_dir_edges


# Graph output

def classify_sector(org: str, role: str = "") -> str:
    """Map an org+role to a coarse sector for visual grouping."""
    o = (org or "").lower()
    r = (role or "").lower()
    if not o:
        return "other"
    if any(k in o for k in ("bank", "rhb", "cimb", "maybank", "ambank", "alliance",
                              "affin", "hong leong", "public bank", "ocbc", "hsbc",
                              "uob", "bsn", "agrobank")):
        return "banking"
    if any(k in o for k in ("insurance", "takaful", "assurance", "allianz",
                              "great eastern", "etiqa", "prudential", "aia ", "axa ")):
        return "insurance"
    if any(k in o for k in ("khazanah", "pnb", "kwsp", "kwap", "ltat",
                              "tabung haji", "permodalan", "jcorp", "ekovest",
                              "sedc", "pkns", "sime darby", "ytl", "uem ",
                              "boustead", "petronas", "tnb ", "tenaga",
                              "telekom malaysia", "axiata", "celcom", "maxis", "digi")):
        return "glc"
    if any(k in o for k in ("genting", "mr d.i.y", "top glove", "press metal",
                              "ioi ", "kuala lumpur kepong", "hartalega",
                              "supermax", "qsr", "berjaya")):
        return "conglomerate"
    if any(k in o for k in ("digital", "tech", "mimos", "mdec", "skmm",
                              "cybersecurity", "communications")):
        return "tech"
    if any(k in o for k in ("ministry", "kementerian", "jabatan", "agency",
                              "perbadanan", "lembaga", "suruhanjaya",
                              "commission", "authority", "council")):
        return "government"
    if any(k in o for k in ("university", "universiti", "institut", "college",
                              "school", "research")):
        return "education"
    if any(k in o for k in ("hospital", "medical", "health", "pharmaniaga")):
        return "healthcare"
    if any(k in o for k in ("plantation", "felda", "felcra", "sawit", "estate")):
        return "plantation"
    if any(k in o for k in ("property", "real estate", "land", "sunrise",
                              "i&p", "guocoland")):
        return "property"
    if any(k in o for k in ("aviation", "airport", "airlines", "mas ",
                              "airasia", "firefly")):
        return "aviation"
    if any(k in o for k in ("media", "tv ", "broadcast", "astro", "rtm",
                              "edge", "star ", "nst", "bernama")):
        return "media"
    return "other"


def build_graph(people: dict, edges: list[dict]) -> dict:
    """Build a nodes + edges structure for D3/Cytoscape."""
    # Only include people who appear in at least one edge
    connected_pids = set()
    deg            = defaultdict(int)
    for e in edges:
        connected_pids.add(e["person_a"])
        connected_pids.add(e["person_b"])
        deg[e["person_a"]] += 1
        deg[e["person_b"]] += 1

    nodes = []
    for pid in connected_pids:
        p = people.get(pid, {})
        org  = p.get("current_primary_org", "")
        role = p.get("current_primary_role", "")
        nodes.append({
            "id":      pid,
            "label":   p.get("full_name", pid),
            "org":     org,
            "role":    role,
            "sector":  classify_sector(org, role),
            "degree":  deg[pid],
            "photo":   p.get("photo_url", "") or "",
        })

    # Sort by degree (so the front-end can default to top-N)
    nodes.sort(key=lambda n: -n["degree"])

    graph_edges = []
    for e in edges:
        graph_edges.append({
            "source": e["person_a"],
            "target": e["person_b"],
            "type":   e["relationship"],
            "label":  e["org"],
            "weight": e["confidence"],
        })

    return {"nodes": nodes, "edges": graph_edges}


# Main

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--min-confidence", type=float, default=0.0,
                        help="Only output edges at or above this confidence")
    parser.add_argument("--org", default=None,
                        help="Filter edges to those involving this org name")
    parser.add_argument("--person", default=None,
                        help="Filter edges to those involving this person slug or name")
    parser.add_argument("--type", default=None,
                        help="Filter by relationship type (same_org|board_interlock|shared_employer|shared_education|co_director)")
    args = parser.parse_args()

    print("Loading PocketBase-derived report cache...")
    people = load_people()

    print("Building org index...")
    org_index = build_org_index(people)
    print(f"  {len(org_index)} unique organisations")

    print("Building education index...")
    edu_index = build_edu_index(people)
    print(f"  {len(edu_index)} unique institutions")

    print("Mining edges...")
    edges  = build_org_edges(org_index)
    edges += build_edu_edges(edu_index)
    edges += build_co_director_edges(edges)
    print(f"  {len(edges)} raw edges found")

    # Apply filters
    if args.min_confidence > 0:
        edges = [e for e in edges if e["confidence"] >= args.min_confidence]

    if args.org:
        needle = args.org.lower()
        edges  = [e for e in edges if needle in e["org"].lower()]

    if args.person:
        needle = args.person.lower()
        edges  = [e for e in edges
                  if needle in e["person_a"].lower() or needle in e["person_b"].lower()
                  or needle in e["person_a_name"].lower() or needle in e["person_b_name"].lower()]

    if args.type:
        edges = [e for e in edges if e["relationship"] == args.type]

    print(f"  {len(edges)} edges after filters")

    # Summary
    by_type = defaultdict(int)
    for e in edges:
        by_type[e["relationship"]] += 1
    print("\nEdge breakdown:")
    for t, n in sorted(by_type.items(), key=lambda x: -x[1]):
        print(f"  {t:25s} {n:>6,}")

    # Write outputs
    OUTPUT_DIR.mkdir(parents=True,exist_ok=True)

    # JSON (full)
    out_json = OUTPUT_DIR / "relationships.json"
    out_json.write_text(json.dumps(edges, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"\nWrote {out_json}")

    # Graph JSON (nodes + edges for vis)
    graph = build_graph(people, edges)
    import sys
    sys.path.insert(0,str(ROOT))
    from talent_ingest.pocketbase import load_report
    from talent_ingest.report_cache import write_dataset
    source_report=load_report(ROOT/"var"/"report_cache"/"data.json")
    out_graph = OUTPUT_DIR / "relationships_graph.json"
    write_dataset(out_graph,graph,source_report)
    print(f"Wrote {out_graph}  ({len(graph['nodes'])} nodes, {len(graph['edges'])} edges)")

    # Write the dataset cache used by the site_datasets publisher
    PUBLIC_DIR.mkdir(parents=True,exist_ok=True)
    pub_graph = PUBLIC_DIR / "relationships_graph.json"
    write_dataset(pub_graph,graph,source_report)
    print(f"Wrote {pub_graph}")

    # CSV (flat edge list)
    out_csv = OUTPUT_DIR / "relationships.csv"
    fields = ["person_a", "person_a_name", "person_b", "person_b_name",
              "relationship", "org", "role_a", "role_b",
              "year_from_a", "year_from_b", "confidence", "source"]
    with open(out_csv, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(sorted(edges, key=lambda e: (-e["confidence"], e["person_a_name"])))
    print(f"Wrote {out_csv}")

    print("\nDone.")


if __name__ == "__main__":
    main()
