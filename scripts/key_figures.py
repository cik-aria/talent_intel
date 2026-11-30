"""Read-only key figures for the documentation, computed from a PocketBase data.db.

Mirrors the rules the Data Status page uses (placeholder text and zero do not count,
age from a date of birth or from estimated_age brought forward to the current year),
so the documentation and the website agree.

    python3 scripts/key_figures.py /root/pocketbase/pb_data/data.db
"""
import json
import re
import sqlite3
import sys
from datetime import date

PLACEHOLDER = re.compile(r"^\s*(not (disclosed|available|stated|specified|found)|n/?a|unknown|none|-)(\s|$|[.,;:])", re.I)


def has(value):
    if value is None:
        return False
    if isinstance(value, (int, float)):
        return value > 0
    text = str(value).strip()
    return text not in ("", "[]", "null") and not PLACEHOLDER.match(text)


def valid_dob(value, today):
    try:
        y, m, d = (int(part) for part in str(value).split("-"))
        return date(y, m, d) <= today
    except (ValueError, TypeError):
        return False


def age_known(row, today):
    if valid_dob(row["date_of_birth"], today):
        return True
    try:
        return int(float(row["estimated_age"])) > 0
    except (TypeError, ValueError):
        return False


def pct(count, total):
    return round(100 * count / total, 1) if total else 0.0


def main(path):
    today = date.today()
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    people = [r for r in db.execute("select * from people") if not has(r["merged_into"])]
    n = len(people)
    segments = {
        "all": lambda r: True,
        "chairmen": lambda r: bool(r["is_chairman"]),
        "csuite": lambda r: bool(r["is_csuite"]),
        "board": lambda r: bool(r["is_board_member"]),
    }

    def dated_current(r):
        try:
            roles = json.loads(r["roles"] or "[]")
        except ValueError:
            return False
        return any(x.get("is_current") and (x.get("year_from") or 0) > 0 for x in roles)

    fields = {
        "age": lambda r: age_known(r, today),
        "gender": lambda r: has(r["gender"]),
        "nationality": lambda r: has(r["nationality"]),
        "education": lambda r: has(r["education_summary"]),
        "qualifications": lambda r: has(r["key_qualifications"]),
        "current_role_start_date": dated_current,
    }
    core = lambda r: has(r["gender"]) and has(r["nationality"]) and age_known(r, today) and has(r["education_summary"])
    thin = lambda r: not (has(r["gender"]) or has(r["nationality"]) or age_known(r, today)
                          or has(r["education_summary"]) or has(r["key_qualifications"]))

    out = {
        "as_of": today.isoformat(),
        "people_visible": n,
        "people_total_rows": db.execute("select count(*) from people").fetchone()[0],
        "organisations": db.execute("select count(*) from organisations").fetchone()[0],
        "organisations_scan_enabled": db.execute("select count(*) from organisations where scan_enabled=1").fetchone()[0],
        "role_history_rows": db.execute("select count(*) from person_history").fetchone()[0],
        "deletions": db.execute("select count(*) from deletions").fetchone()[0],
        "people_with_date_of_birth": sum(1 for r in people if valid_dob(r["date_of_birth"], today)),
        "core_four_complete_pct": pct(sum(1 for r in people if core(r)), n),
        "name_and_roles_only": sum(1 for r in people if thin(r)),
        "last_record_update": db.execute("select max(updated) from people").fetchone()[0],
        "last_history_update": db.execute("select max(updated) from person_history").fetchone()[0],
        "segments": {k: sum(1 for r in people if f(r)) for k, f in segments.items()},
        "completeness_pct": {
            name: {seg: pct(sum(1 for r in people if sf(r) and f(r)), sum(1 for r in people if sf(r)))
                   for seg, sf in segments.items()}
            for name, f in fields.items()
        },
    }
    row = db.execute("select * from site_datasets where key='succession'").fetchone()
    if row:
        payload = row["payload"] if "payload" in row.keys() else row["data"] if "data" in row.keys() else None
        try:
            data = json.loads(payload) if isinstance(payload, str) else payload
            roles = data.get("roles") or data.get("seats") or []
            risks = [str((x.get("risk") or x.get("retirement_risk") or "")).lower() for x in roles]
            out["succession_seats"] = len(roles)
            out["succession_risk_unknown_pct"] = pct(sum(1 for x in risks if x in ("", "unknown")), len(roles))
        except Exception as exc:
            out["succession_error"] = type(exc).__name__
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "pb_data/data.db")
