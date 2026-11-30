"""Report cache built from the relational model: person_history is the only source of roles.

Produces the same top-level shape the existing analytics scripts consume from
var/report_cache/data.json (``_cache``/``stats``/``people`` with nested ``roles``), so
build_relationships/build_succession/build_pathways and build_csvs read it unchanged - but the
roles are derived by relational_view.derive_compatibility_people from person_history, carrying
persistent history IDs and company-ID joins, never from a stored people.roles array.

``_cache.report_model`` labels the output ``relational-v2`` so a consumer can tell it from the
legacy people.roles-based cache; nothing here falls back to that legacy shape silently. The
invalidation identity a downstream cache keys on is ``_cache.baseline_fingerprint`` (the
relational baseline, which changes on a history-only edit) together with ``people_sha256``.
"""
from .pocketbase import checksum, organisation_names
from .artifacts import utc_now
from .read_model import SUPPORTED_SCHEMA_ACQUISITION_VERSIONS
from .relational_view import (
    AUTHORITY, COMPATIBILITY_VERSION, PROJECTION_VERSION,
    build_relational_view, derive_compatibility_people,
)

REPORT_MODEL = "relational-v2"


def _csv_aliases(role):
    """Column aliases build_csvs.serialize_role_row already reads; precision stays explicit."""
    return {
        **role,
        "year_from_precision": role.get("start_precision", "unknown"),
        "year_to_precision": role.get("end_precision", "unknown"),
        "month_from": role.get("start_month") or "",
    }


def build_report(acquired):
    version = acquired.get("schema_acquisition_version")
    if version not in SUPPORTED_SCHEMA_ACQUISITION_VERSIONS:
        raise ValueError(f"unsupported acquisition version: {version}")
    snapshot = acquired["snapshot"]
    if snapshot.get("authority") != AUTHORITY:
        raise ValueError("pocketbase-relational-v2 authority required")
    view = build_relational_view(snapshot)
    people = []
    for person_id, person in derive_compatibility_people(snapshot).items():
        row = dict(person)
        row["_pid"] = person_id
        row["roles"] = [_csv_aliases(role) for role in person["roles"]]
        people.append(row)
    people.sort(key=lambda p: (p.get("full_name", "").casefold(), p["_pid"]))
    return {
        "_cache": {
            "kind": "report_cache",
            "authority": "pocketbase",
            "report_model": REPORT_MODEL,
            "projection_version": PROJECTION_VERSION,
            "compatibility_version": COMPATIBILITY_VERSION,
            "schema_acquisition_version": version,
            "baseline_fingerprint": view["baseline_fingerprint"],
            "generated_at": utc_now(),
            "people_sha256": checksum(people),
            "diagnostics_count": len(view["datasets"]["diagnostics"]),
        },
        "stats": {"total": len(people), "avg_years_experience": 0, "avg_age": 0},
        "organisations": organisation_names(snapshot.get("organisations", [])),
        "people": people,
    }
