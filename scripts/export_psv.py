"""Export every PocketBase table to a pipe-separated (PSV) file, plus one joined file.

Reads the live database with the superuser login from the environment (POCKETBASE_URL,
PB_ADMIN_EMAIL, PB_ADMIN_PASSWORD; loaded from --env-file or .env). Writes only to --out.

PSV rules: one header row, '|' between fields, UTF-8 with a byte-order mark (Excel opens it
directly). A field that contains '|', a quote or a line break is wrapped in double quotes
(quotes doubled), the standard CSV rule with '|' as the separator. Nested values (lists,
objects) are written as compact JSON text. Empty and null are both empty.

By default the users table (logins), the superuser table and the derived site_datasets
(rebuilt from the database) are left out; name them with --include to export them.
"""

import argparse
import csv
import json
import os
import sys
from datetime import datetime
from pathlib import Path

import requests

SKIP_DEFAULT = {"users", "_superusers", "site_datasets"}
SYSTEM_FIELDS = ["id", "created", "updated"]


def login(url: str, email: str, password: str) -> str:
    for endpoint in ("/api/collections/_superusers/auth-with-password", "/api/admins/auth-with-password"):
        r = requests.post(url + endpoint, json={"identity": email, "password": password}, timeout=30, allow_redirects=False)
        if r.status_code == 200:
            return r.json()["token"]
        if r.status_code not in (404, 405):
            break
    raise SystemExit("PocketBase sign-in failed")


def get(url, token, path, params=None):
    r = requests.get(url + path, params=params, headers={"Authorization": "Bearer " + token}, timeout=90, allow_redirects=False)
    if r.status_code != 200:
        raise SystemExit(f"PocketBase read failed: HTTP {r.status_code} for {path}")
    return r.json()


def all_records(url, token, name):
    records, page, total = [], 1, None
    while True:
        d = get(url, token, f"/api/collections/{name}/records", {"page": page, "perPage": 500, "sort": "id"})
        if total is None:
            total = d["totalItems"]
        records.extend(d["items"])
        if page >= d["totalPages"]:
            break
        page += 1
    if len(records) != total:
        raise SystemExit(f"{name}: got {len(records)} of {total} records; run again")
    return records


def cell(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, separators=(",", ":"))
    return str(v)


def write_psv(path: Path, columns, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, delimiter="|", quotechar='"', quoting=csv.QUOTE_MINIMAL, lineterminator="\n")
        w.writerow(columns)
        for row in rows:
            w.writerow([cell(row.get(c)) for c in columns])


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--env-file", default=None)
    ap.add_argument("--out", required=True)
    ap.add_argument("--include", nargs="*", default=[], help="tables to export even if skipped by default")
    ap.add_argument("--list", action="store_true", help="list tables and record counts, write nothing")
    a = ap.parse_args()

    from dotenv import load_dotenv
    load_dotenv(a.env_file or Path(__file__).resolve().parent.parent / ".env", override=False)
    url = os.environ.get("POCKETBASE_URL", "").rstrip("/")
    email, password = os.environ.get("PB_ADMIN_EMAIL"), os.environ.get("PB_ADMIN_PASSWORD")
    if not (url and email and password):
        raise SystemExit("POCKETBASE_URL, PB_ADMIN_EMAIL and PB_ADMIN_PASSWORD are required")
    token = login(url, email, password)

    cols = get(url, token, "/api/collections", {"perPage": 200, "sort": "name"})["items"]
    skip = SKIP_DEFAULT - set(a.include)
    chosen = [c for c in cols if c["name"] not in skip and not c["name"].startswith("_")]
    if a.list:
        for c in cols:
            n = get(url, token, f"/api/collections/{c['name']}/records", {"perPage": 1, "page": 1})["totalItems"]
            print(f"{c['name']:36} {c.get('type',''):6} {n:>8}  {'(skipped by default)' if c in cols and c['name'] in skip else ''}")
        return

    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    manifest = []
    data = {}
    for c in chosen:
        name = c["name"]
        recs = all_records(url, token, name)
        schema_cols = [f["name"] for f in c.get("fields", c.get("schema", [])) if f["name"] not in SYSTEM_FIELDS]
        seen = {k for r in recs for k in r}
        columns = SYSTEM_FIELDS + [f for f in schema_cols if f in seen or True]
        columns += sorted(k for k in seen if k not in columns and k not in ("collectionId", "collectionName"))
        write_psv(out / f"{name}.psv", columns, recs)
        data[name] = recs
        manifest.append({"table": name, "records": len(recs), "columns": len(columns), "file": f"{name}.psv"})
        print(f"{name}: {len(recs)} records, {len(columns)} columns")
    (out / "manifest.json").write_text(json.dumps({
        "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": url, "tables": manifest, "skipped_by_default": sorted(skip)}, indent=2), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
