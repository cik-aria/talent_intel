"""Pure report projection from explicit PocketBase relational-v2 collections."""
from copy import deepcopy
import hashlib
import json

AUTHORITY = "pocketbase-relational-v2"
PROJECTION_VERSION = "relational-report-view:v1"
COLLECTIONS = ("organisations", "people", "person_history")
ORGANISATION_FIELDS = ("id", "org_id", "name", "full_name", "parent_company", "sector", "country", "website")
PERSON_FIELDS = ("id", "full_name", "preferred_name", "honorifics", "nationality", "gender", "location", "languages")
HISTORY_FIELDS = (
    "id", "person", "company", "company_resolution", "company_name_raw", "role_title_raw",
    "role_title", "role_category", "role_subcategory", "seniority", "employment_type", "scope",
    "move_type", "sector_transition", "notes", "migration_key", "start_year", "start_month",
    "start_day", "end_year", "end_month", "end_day", "start_precision", "end_precision",
    "appointment_status", "primary_role", "concurrent", "verification_status", "first_observed_at",
    "last_verified_at", "revision", "is_manually_edited",
)


def _canonical(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError("snapshot must contain canonical JSON values") from exc


def _indexed(rows, label):
    if not isinstance(rows, list):
        raise ValueError("explicit collections must be lists")
    result = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
            raise ValueError(f"{label} row requires stable id")
        if row["id"] in result:
            raise ValueError(f"duplicate {label} id: {row['id']}")
        result[row["id"]] = row
    return result


def _allowed(row, fields):
    return {field: deepcopy(row[field]) for field in fields if field in row}


def build_relational_view(snapshot):
    if not isinstance(snapshot, dict) or snapshot.get("authority") != AUTHORITY:
        raise ValueError("pocketbase-relational-v2 authority required")
    if set(snapshot) != {"authority", *COLLECTIONS}:
        raise ValueError("explicit collections organisations, people and person_history required")
    indexed = {name: _indexed(snapshot[name], name) for name in COLLECTIONS}
    ordered_source = {name: [indexed[name][key] for key in sorted(indexed[name])] for name in COLLECTIONS}
    baseline = {"authority": AUTHORITY, "projection_version": PROJECTION_VERSION,
                "collections": ordered_source}
    fingerprint = hashlib.sha256(_canonical(baseline)).hexdigest()

    organisations = [_allowed(indexed["organisations"][key], ORGANISATION_FIELDS)
                     for key in sorted(indexed["organisations"])]
    people = [_allowed(indexed["people"][key], PERSON_FIELDS)
              for key in sorted(indexed["people"])]
    history, diagnostics = [], []
    for history_id in sorted(indexed["person_history"]):
        source = indexed["person_history"][history_id]
        person_id, company_id = source.get("person", ""), source.get("company", "")
        person_resolved = isinstance(person_id, str) and person_id in indexed["people"]
        company_resolved = isinstance(company_id, str) and company_id in indexed["organisations"]
        row = _allowed(source, HISTORY_FIELDS)
        row.update(
            person_relation_status="resolved" if person_resolved else "unresolved",
            company_relation_status="resolved" if company_resolved else "unresolved",
            appointment_status=source.get("appointment_status") or "unknown",
            verification_status=source.get("verification_status") or "unknown",
            freshness_status="not_asserted",
        )
        history.append(row)
        if not person_resolved:
            diagnostics.append({"kind": "dangling_person", "history_id": history_id,
                                "person_id": person_id})
        if not company_resolved:
            diagnostics.append({"kind": "dangling_company" if company_id else "unresolved_company",
                                "history_id": history_id, "company_id": company_id,
                                "company_name_raw": source.get("company_name_raw", "")})
    diagnostics.sort(key=lambda row: (row["history_id"], row["kind"]))
    return {"authority": AUTHORITY, "projection_version": PROJECTION_VERSION,
            "baseline_fingerprint": fingerprint,
            "datasets": {"organisations": organisations, "people": people,
                         "history": history, "diagnostics": diagnostics}}


COMPATIBILITY_VERSION = "relational-nested-roles:v1"


def derive_compatibility_people(snapshot):
    """Derive the read-only nested-role shape legacy report consumers expect, from
        person_history - never from a stored people.roles array.
    
        report cache requires nested-role compatibility to be *derived* from person_history with no
        silent legacy fallback after cutover, and report cache requires persistent history IDs, company
        ID joins and explicit labelling of unresolved/legacy/stale facts while keeping the old
        report shape where possible. This does both: every role carries its persistent
        ``history_id``, its company is joined by record ID (never by name), and each role states
        its own ``company_relation_status``/``verification_status`` rather than silently looking
        resolved and verified.
    
        ``organization``/``year_from``/``year_to`` are compatibility aliases for existing report
        scripts. ``organization`` is the joined organisation's name, or "" when the history row's
        company does not resolve - an unresolved company is labelled and kept, never dropped and
        never back-filled from ``company_name_raw`` as though it were a resolved join. Callers
        that must distinguish the two have ``company_name_raw`` and ``company_relation_status``.
    
        A legacy_payload, if present on a row, is deliberately ignored: it is archived provenance,
        not an authority this projection may read values from."""
    if not isinstance(snapshot, dict) or snapshot.get("authority") != AUTHORITY:
        raise ValueError("pocketbase-relational-v2 authority required")
    if set(snapshot) != {"authority", *COLLECTIONS}:
        raise ValueError("explicit collections organisations, people and person_history required")
    organisations = _indexed(snapshot["organisations"], "organisations")
    people = _indexed(snapshot["people"], "people")
    histories = _indexed(snapshot["person_history"], "person_history")

    roles_by_person = {}
    for history_id in sorted(histories):
        source = histories[history_id]
        person_id = source.get("person", "")
        company_id = source.get("company", "")
        company = organisations.get(company_id) if isinstance(company_id, str) else None
        status = source.get("appointment_status") or "unknown"
        role = {
            "history_id": history_id,
            "company": company_id if isinstance(company_id, str) else "",
            "org_id": (company or {}).get("org_id", ""),
            "organization": (company or {}).get("name", ""),
            "company_name_raw": source.get("company_name_raw", ""),
            "company_relation_status": "resolved" if company is not None else "unresolved",
            "role_title": source.get("role_title", ""),
            "role_title_raw": source.get("role_title_raw", ""),
            "role_category": source.get("role_category", ""),
            "status": status,
            "is_current": status == "current",
            "verification_status": source.get("verification_status") or "unknown",
            "is_manually_edited": bool(source.get("is_manually_edited")),
            "freshness_status": "not_asserted",
        }
        for prefix in ("start", "end"):
            for part in ("year", "month", "day"):
                value = source.get(f"{prefix}_{part}")
                role[f"{prefix}_{part}"] = value if isinstance(value, int) and value else None
            role[f"{prefix}_precision"] = source.get(f"{prefix}_precision") or "unknown"
        role["year_from"] = role["start_year"]
        role["year_to"] = role["end_year"]
        roles_by_person.setdefault(person_id, []).append(role)

    result = {}
    for person_id in sorted(people):
        person = _allowed(people[person_id], PERSON_FIELDS)
        # Existing consumers read name_honorifics; keep that alias, drop nothing else silently.
        person["name_honorifics"] = people[person_id].get("honorifics", "")
        person["roles"] = roles_by_person.get(person_id, [])
        person["compatibility_version"] = COMPATIBILITY_VERSION
        result[person_id] = person
    return result
