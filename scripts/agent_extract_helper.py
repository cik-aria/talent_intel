"""Prepare annual-report captures and emit roster proposals.

The operator supplies the report URL and extracted JSON. The helper validates
and caches the PDF, slices director pages, and writes proposals without loading
PocketBase. Use prep, commit or roster; run --help for arguments."""

import argparse
import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import engine_prototype as eng

SLICE_OUT = eng.CACHE_DIR / "agent_slice.pdf"


def cmd_prep(company: str, url: str) -> int:
    ok, detail = eng._validate_pdf_url(url)
    if not ok:
        print(f"REJECTED: {detail}")
        return 1
    pdf = eng.fetch_pdf(url)
    reader, pages = eng._load_pages(pdf)
    print(f"pages: {len(pages)}")
    section = eng.find_director_pages(reader, pages)
    if not section:
        print("NO SECTION FOUND -- try another URL/volume "
              "(multi-part filing?) or inspect the PDF manually")
        return 2
    label = f"{section[0]+1}-{section[-1]+1}"
    SLICE_OUT.write_bytes(eng.slice_pdf(pdf, section))
    print(f"section pages: {label} ({len(section)} pages)")
    print(f"sliced PDF: {SLICE_OUT}")
    print(f"freshness year (from URL): {eng._freshness_year(url) or '?'}")
    return 0


def cmd_commit(company: str, url: str, json_file: str) -> int:
    data = json.loads(Path(json_file).read_text(encoding="utf-8"))
    directors = data.get("directors")
    if not isinstance(directors, list) or not directors:
        print("ERROR: extraction JSON has no directors[]")
        return 1
    required = {"full_name", "honorifics", "age", "gender", "nationality",
                "position", "is_independent", "is_executive", "date_appointed",
                "qualifications", "other_listed_directorships", "evidence"}
    for i, d in enumerate(directors):
        missing = required - set(d)
        if missing:
            print(f"ERROR: directors[{i}] ({d.get('full_name','?')}) missing keys: {sorted(missing)}")
            return 1

    doc_year = 0
    import re
    m = re.search(r"20\d{2}", str(data.get("document_year") or ""))
    if m:
        doc_year = int(m.group())
        age = eng.TODAY.year - doc_year
        if age >= eng.STALE_YEARS_WARN:
            print(f"!! WARNING: document_year {doc_year} is ~{age} years old")

    eng.registry_put(company, url, doc_year or eng._freshness_year(url),
                     method="agent-extract")
    summary = eng.emit_proposals(data, company, url, push=False)
    print(f"\nregistry updated; proposals: {json.dumps(summary, indent=1)}")
    return 0


def cmd_roster(json_file: str) -> int:
    """Website-first roster diff (plan Phase 0/1). Input JSON:

    {"company": "...", "as_at": "YYYY-MM-DD", "sources": ["url", ...],
     "roster": [{"full_name": "...", "honorifics": "...", "position": "...",
                 "section": "board"|"management", "is_independent": bool|null}]}

    Matches each roster member against the DB (org-scoped, then whole-DB by
    name -- same order and same safety valves as the AR emitter), then writes
    output/proposals/<company>_roster_<date>.json:
      updates    -- title/honorific diffs for known people (admin-review queue)
      new_people -- minimal stubs (roster gives name+title only; depth fields
                    come later from the AR-enrichment pass)
      possible_departures -- in DB at this org but absent from the live site
    """
    spec = json.loads(Path(json_file).read_text(encoding="utf-8"))
    company = spec["company"]
    as_at   = spec.get("as_at") or eng.TODAY.isoformat()
    sources = spec.get("sources", [])
    roster  = spec["roster"]
    if not roster:
        print("ERROR: empty roster")
        return 1

    ours = eng._our_people_at(company)
    gidx = eng._global_name_index()
    reason = f"Live site roster as at {as_at}: {sources[0] if sources else '?'}"[:250]

    updates, conflicts, new_people = [], [], []
    for m_ in roster:
        key = eng.norm_name(m_["full_name"])
        person = slug = None
        if key in ours:
            slug, person = ours[key]
        elif key in gidx:
            matches = gidx[key]
            if len(matches) > 1:
                conflicts.append({"full_name": m_["full_name"],
                                  "note": f"ambiguous: {len(matches)} name matches",
                                  "candidates": [s for s, _p in matches]})
                continue
            slug, person = matches[0]

        if person is None:
            new_people.append({
                "full_name": m_["full_name"],
                "honorifics": m_.get("honorifics", ""),
                "position": m_["position"],
                "is_independent": m_.get("is_independent"),
                "is_executive": m_.get("section") == "management" or None,
                "_provenance": {"company": company, "source_url": sources[0] if sources else "",
                                "as_at": as_at, "collected_via": "website-roster"},
            })
            continue

        changes = {}
        new_h = m_.get("honorifics") or ""
        if new_h and not (person.get("name_honorifics") or ""):
            changes["honorifics"] = {"old": person.get("name_honorifics"), "new": new_h}
        if eng._org_is_same(company, person):
            old_role = person.get("current_primary_role")
            if not eng._texts_equivalent(old_role, m_["position"]):
                changes["current_primary_role"] = {"old": old_role, "new": m_["position"]}
        if changes:
            updates.append({"slug": slug, "full_name": m_["full_name"],
                            "changes": changes, "reason": reason})

    roster_keys = {eng.norm_name(m_["full_name"]) for m_ in roster}
    possible_departures = [p["full_name"] for k, (_s, p) in ours.items()
                           if k not in roster_keys]

    out = {
        "company": company, "as_at": as_at, "sources": sources,
        "collected_via": "website-roster",
        "notes": spec.get("notes", ""),   # vacancies, in-flight changes, caveats
        "updates": updates, "conflicts": conflicts, "new_people": new_people,
        "possible_departures": possible_departures,
        # Retain the complete dated roster for later comparisons, including incoming roles.
        "roster": roster,
    }
    eng.PROPOSALS_DIR.mkdir(parents=True, exist_ok=True)
    path = eng.PROPOSALS_DIR / f"{eng._company_slug(company)}_roster_{eng.TODAY.isoformat()}.json"
    path.write_text(json.dumps(out, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"roster: {len(roster)} on site | updates: {len(updates)} | "
          f"conflicts: {len(conflicts)} | new people: {len(new_people)} | "
          f"possible departures: {len(possible_departures)}")
    for u in updates:
        print(f"  UPDATE {u['slug']}: {list(u['changes'])}")
    for n in new_people:
        print(f"  NEW    {n['full_name']} -- {n['position'][:60]}")
    for d in possible_departures:
        print(f"  GONE?  {d}")
    print(f"written: {path}")
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prep");   p.add_argument("company"); p.add_argument("url")
    c = sub.add_parser("commit"); c.add_argument("company"); c.add_argument("url"); c.add_argument("json_file")
    r = sub.add_parser("roster"); r.add_argument("json_file")
    args = ap.parse_args()
    if args.cmd == "prep":
        sys.exit(cmd_prep(args.company, args.url))
    if args.cmd == "roster":
        sys.exit(cmd_roster(args.json_file))
    sys.exit(cmd_commit(args.company, args.url, args.json_file))


if __name__ == "__main__":
    main()
