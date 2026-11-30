"""build_leader_moves.py: leaders whose record shows a move, for the Leader finder.

One row per person with at least one flag, built from the PocketBase-derived report cache
(var/report_cache/data.json). A flag means the person's record shows a move; it says
nothing about what they intend. Flags:

  climbing        the current role is higher than the role before it, started within the last
                  two years, on the executive ladder (or recorded as a promotion)
  recent_move     the current role started within the last two years
  cross_sector    the latest move crossed sectors (recorded tag, or a different sector)
  exec_to_board   55+, no executive role now, an executive role ended in the last four years,
                  and at least one current board seat
  adding_boards   two or more board seats started in the last two years
  nearing_exit    holds a chairman or CEO seat and is at high retirement risk (see build_succession)
  between_roles   no current role; the last one ended within the last two years

Each row also carries where the person came from (previous role, organisation, sector) and
themes found in their earlier career (digital, sustainability, Islamic finance, data and AI).
Only dated roles can be placed in time, so people without dates are not in this list.

Output: var/report_cache/leader_moves.json (published to site_datasets as `leader_moves`).
"""
import json
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from build_pathways import classify_sector, clean_text, org_key   # noqa: E402
from build_succession import retirement_risk                       # noqa: E402

DATA_JSON = ROOT / "var" / "report_cache" / "data.json"
OUT_JSON = ROOT / "var" / "report_cache" / "leader_moves.json"
NOW = datetime.now().year
RECENT_YEARS = 2

THEMES = {
    "digital_tech": r"digital|technolog|software|cyber|fintech|e-?commerce|cloud|telecom|data cent|\bict\b|\bit\b",
    "sustainability": r"sustainab|\besg\b|climate|carbon|renewable|green|environment|clean energy",
    "islamic_finance": r"islamic|takaful|shariah|syariah|sukuk|waqf|zakat",
    "data_ai": r"\bai\b|artificial intelligence|analytics|machine learning|\bdata\b",
}
THEME_RX = {k: re.compile(v, re.I) for k, v in THEMES.items()}


def level(title: str) -> float:
    """Where a role sits on the ladder (2 = officer, 3 = head/senior VP, 4 = C-suite/ED, 5 = deputy CEO, 6 = top seat)."""
    t = clean_text(title).lower()
    if re.search(r"chairman|chairwoman|\bchair\b", t) and not re.search(r"committee|deputy|vice", t):
        return 6
    if re.search(r"chief executive|\bceo\b|managing director|group president|president director", t) \
            and not re.search(r"deputy|vice|assistant|acting", t):
        return 6
    if re.search(r"deputy (group )?(chief executive|ceo|managing director)|deputy president", t):
        return 5
    # Non-executive seats first: "Non-Executive Director" contains "Executive Director".
    if re.search(r"non-?\s?executive|independent (non|director)|board member", t) and not re.search(r"chief", t):
        return 3.5
    if re.search(r"chief|\bcfo\b|\bcoo\b|executive director|\bpresident\b", t):
        return 4
    if re.search(r"senior vice|vice president|head\b|general manager|\bgm\b|senior director|director,", t):
        return 3
    if re.search(r"manager|assistant|officer|analyst|engineer|executive\b", t):
        return 2
    return 2.5


def sector_of(role):
    return classify_sector(role.get("organization", ""))


def themes_in(text):
    return [k for k, rx in THEME_RX.items() if rx.search(text)]


def role_brief(role):
    return {"role": clean_text(role.get("role_title")), "org": clean_text(role.get("organization")),
            "sector": sector_of(role), "year": role.get("year_from") if isinstance(role.get("year_from"), int) else None}


def build_row(p):
    roles = [r for r in p.get("roles", []) if r.get("role_title")]
    dated = sorted([r for r in roles if isinstance(r.get("year_from"), int)], key=lambda r: r["year_from"])
    current = [r for r in roles if r.get("is_current")]
    current_dated = [r for r in dated if r.get("is_current")]
    tags = {}

    newest = max(current_dated, key=lambda r: (r["year_from"], level(r["role_title"]))) if current_dated else None
    prior = [r for r in dated if newest and r is not newest and r["year_from"] < newest["year_from"]]
    prev = max(prior, key=lambda r: r["year_from"]) if prior else None
    recent = bool(newest) and NOW - newest["year_from"] <= RECENT_YEARS

    if recent:
        tags["recent_move"] = f"Current role since {newest['year_from']}"
        if prev:
            up = level(newest["role_title"]) - level(prev["role_title"])
            executive = newest.get("role_category") == "executive" or newest.get("move_type") == "promotion"
            if up >= 1 and executive:
                confirmed = newest.get("move_type") == "promotion"
                tags["climbing"] = (f"Up from {clean_text(prev['role_title'])} ({prev['year_from']})"
                                    + ("; recorded as a promotion" if confirmed else ""))
            if newest.get("sector_transition") == "diff" or (
                    sector_of(prev) != sector_of(newest) and "other" not in (sector_of(prev), sector_of(newest))):
                tags["cross_sector"] = f"{sector_of(prev)} to {sector_of(newest)}"

    recent_boards = [r for r in current_dated if r.get("role_category") == "board" and NOW - r["year_from"] <= RECENT_YEARS]
    if len(recent_boards) >= 2:
        tags["adding_boards"] = f"{len(recent_boards)} board seats since {min(r['year_from'] for r in recent_boards)}"

    age = p.get("estimated_age") or 0
    valid = p.get("age_valid_year") or 0
    if age and valid and valid < date.today().year:
        age += date.today().year - valid   # the stored age is valid for age_valid_year
    boards_now = [r for r in current if r.get("role_category") == "board"]
    exec_now = [r for r in current if r.get("role_category") == "executive"]
    ended_exec = [r for r in roles if not r.get("is_current") and r.get("role_category") == "executive"
                  and isinstance(r.get("year_to"), int) and NOW - r["year_to"] <= 4]
    if age >= 55 and boards_now and not exec_now and ended_exec:
        last = max(ended_exec, key=lambda r: r["year_to"])
        tags["exec_to_board"] = f"Executive role ended {last['year_to']}; {len(boards_now)} board seat(s) now"

    top_now = [r for r in current if level(r["role_title"]) >= 6]
    if top_now and retirement_risk(p) == "High":
        tags["nearing_exit"] = f"Age {age}; holds a top seat"

    if not current:
        ended = [r for r in roles if isinstance(r.get("year_to"), int) and NOW - r["year_to"] <= RECENT_YEARS]
        if ended:
            last = max(ended, key=lambda r: r["year_to"])
            tags["between_roles"] = f"{clean_text(last['role_title'])} ended {last['year_to']}"

    if not tags:
        return None

    from_role = prev or (max([r for r in dated if not r.get("is_current")], key=lambda r: r.get("year_to") or r["year_from"], default=None))
    earlier = [r for r in roles if r is not newest]
    earlier_text = " ".join([clean_text(r.get("role_title")) + " " + clean_text(r.get("organization")) for r in earlier]
                            + [str(x) for x in (p.get("industry_experience") or [])])
    now_text = " ".join(clean_text(r.get("role_title")) + " " + clean_text(r.get("organization")) for r in current)
    top = newest or (max(current, key=lambda r: level(r["role_title"])) if current else None)
    return {
        "id": p.get("slug") or p.get("_pid") or p.get("id"),
        "name": clean_text(p.get("full_name")),
        "age": age or None,
        "stage": p.get("career_stage") or "",
        "tags": tags,
        "now": role_brief(top) if top else None,
        "from": role_brief(from_role) if from_role else None,
        "steps_up": (level(newest["role_title"]) - level(prev["role_title"])) if newest and prev else None,
        "themes_before": themes_in(earlier_text),
        "themes_now": themes_in(now_text),
    }


GRAPH_JSON = ROOT / "var" / "report_cache" / "relationships_graph.json"
MIN_CONFIDENCE = 0.7   # the explorer's default, so a person's reach here matches their network there


def reach_by_person():
    """Connections per person (people they are linked to at confidence 0.7+), from the relationship
    network. Reach is how widely connected someone is: a person with many links can be introduced,
    or is introduced, across many boards. None when the network has not been built."""
    if not GRAPH_JSON.exists():
        return None
    graph = json.loads(GRAPH_JSON.read_text(encoding="utf-8"))
    peers = {}
    for e in graph["edges"]:
        if (e.get("weight") or 0) >= MIN_CONFIDENCE:
            peers.setdefault(e["source"], set()).add(e["target"])
            peers.setdefault(e["target"], set()).add(e["source"])
    return {n["id"]: len(peers.get(n["id"], ())) for n in graph["nodes"]}


def reach_tiers(reach):
    """Wide / medium / narrow relative to everyone in the network (top quarter, middle, rest)."""
    counts = sorted(v for v in (reach or {}).values() if v > 0)
    if not counts:
        return lambda v: None
    wide, medium = counts[int(len(counts) * 0.75)], counts[int(len(counts) * 0.4)]
    return lambda v: "wide" if v >= wide else "medium" if v >= medium else "narrow" if v > 0 else "none"


def main():
    from talent_ingest.pocketbase import load_report
    from talent_ingest.report_cache import write_dataset
    data = load_report(DATA_JSON)
    people = [p for p in data.get("people", []) if not p.get("is_collision")]
    rows = [r for r in (build_row(p) for p in people) if r]
    reach = reach_by_person()
    tiers = reach_tiers(reach)
    for r in rows:
        r["reach"] = reach.get(r["id"], 0) if reach is not None else None
        r["reach_tier"] = tiers(r["reach"]) if reach is not None else None
    # Climbing first, then the widest reach, then the most recent move.
    rows.sort(key=lambda r: (-("climbing" in r["tags"]), -(r["reach"] or 0), -((r["now"] or {}).get("year") or 0), r["name"]))
    counts = {k: sum(1 for r in rows if k in r["tags"]) for k in
              ("climbing", "recent_move", "cross_sector", "exec_to_board", "adding_boards", "nearing_exit", "between_roles")}
    dated_current = sum(1 for p in people if any(r.get("is_current") and isinstance(r.get("year_from"), int) for r in p.get("roles", [])))
    out = {"generated": datetime.now(timezone.utc).isoformat(), "as_of_year": NOW, "recent_years": RECENT_YEARS,
           "coverage": {"people": len(people), "with_dated_current_role": dated_current,
                        "with_reach": sum(1 for r in rows if r["reach"])},
           "counts": counts, "themes": list(THEMES), "leaders": rows}
    write_dataset(OUT_JSON, out, data)
    print(f"Wrote {OUT_JSON} ({OUT_JSON.stat().st_size // 1024} KB): {len(rows)} people flagged")
    print("  " + ", ".join(f"{k} {v}" for k, v in counts.items()))
    print(f"  coverage: {dated_current} of {len(people)} people have a dated current role")


if __name__ == "__main__":
    main()
