"""Stage field-change proposals and review them from the command line.

Proposals record old and new values. Approval writes the selected fields to
the person record and then closes the proposal in a separate request.
Run --help for propose, list-pending, approve and reject options."""

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import requests

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass

PB_URL = os.getenv("POCKETBASE_URL", "https://pb.example.com").rstrip("/")

# Fields the agent is allowed to propose changes to. Deliberately excludes
# structural fields (slug, roles, org ids) — those go through the file pipeline.
EDITABLE_FIELDS = {
    "full_name", "honorifics", "preferred_name", "gender", "estimated_age",
    "nationality", "location", "current_primary_role", "current_primary_org",
    "career_stage", "years_total_experience", "years_in_current_role",
    "industry_experience_raw", "career_trajectory_summary", "education_summary",
    "key_qualifications", "notable_achievements", "media_visibility",
    "public_presence_level", "availability_signal", "data_quality",
    "is_chairman", "is_csuite", "is_senior_mgmt", "is_ne_director",
    "is_board_member", "is_gov", "num_current_boards", "num_past_boards",
    "num_employers", "risk_level", "risk_notes", "source_linkedin",
}

# Compact fields returned by search (keeps the agent's context small)
SEARCH_FIELDS = ("slug,full_name,current_primary_role,current_primary_org,"
                 "career_stage,is_chairman,is_csuite,is_gov")


def _now():
    return datetime.now(timezone.utc).isoformat()


class TalentClient:
    def __init__(self, url=PB_URL):
        self.url = url.rstrip("/")
        self.token = None

    def auth(self):
        """Authenticate as the agent's PB user account (agent@example.com), falling back
        to admin. AGENT_PB_* is used."""
        email = os.getenv("AGENT_PB_EMAIL") 
        pw    = os.getenv("AGENT_PB_PASSWORD")
        # Preferred: the agent's user account (users collection)
        if email and pw:
            r = requests.post(f"{self.url}/api/collections/users/auth-with-password",
                              json={"identity": email, "password": pw}, timeout=10)
            if r.status_code < 400:
                self.token = r.json()["token"]
                return
        # Fallback: admin/superuser
        email = os.getenv("PB_ADMIN_EMAIL"); pw = os.getenv("PB_ADMIN_PASSWORD")
        for ep in (f"{self.url}/api/collections/_superusers/auth-with-password",
                   f"{self.url}/api/admins/auth-with-password"):
            r = requests.post(ep, json={"identity": email, "password": pw}, timeout=10)
            if r.status_code < 400:
                self.token = r.json()["token"]
                return
        raise RuntimeError("PocketBase auth failed — set AGENT_PB_EMAIL/PASSWORD or PB_ADMIN_*")

    def _h(self):
        return {"Authorization": f"Bearer {self.token}"}

    # reads
    def search(self, query, limit=15):
        q = (query or "").replace('"', '')
        filt = f'full_name ~ "{q}" || current_primary_org ~ "{q}" || current_primary_role ~ "{q}"'
        r = requests.get(f"{self.url}/api/collections/people/records",
                         headers=self._h(),
                         params={"filter": filt, "perPage": limit,
                                 "sort": "full_name", "fields": SEARCH_FIELDS},
                         timeout=15)
        r.raise_for_status()
        return r.json().get("items", [])

    def get(self, slug):
        r = requests.get(f"{self.url}/api/collections/people/records",
                         headers=self._h(),
                         params={"filter": f'slug="{slug}"', "perPage": 1},
                         timeout=15)
        r.raise_for_status()
        items = r.json().get("items", [])
        return items[0] if items else None

    # propose (agent)
    def propose_update(self, slug, fields: dict, reason="", proposed_by="agent"):
        """Stage a change as a pending proposal. Returns the proposal record."""
        person = self.get(slug)
        if not person:
            raise ValueError(f"No person with slug '{slug}'")

        bad = [k for k in fields if k not in EDITABLE_FIELDS]
        if bad:
            raise ValueError(f"Not editable via agent: {bad}. Allowed: {sorted(EDITABLE_FIELDS)}")

        changes = {}
        for k, new in fields.items():
            old = person.get(k)
            if old != new:
                changes[k] = {"old": old, "new": new}
        if not changes:
            return {"noop": True, "message": "No fields differ from current values."}

        rec = {
            "slug":        slug,
            "full_name":   person.get("full_name", ""),
            "changes":     changes,
            "reason":      reason,
            "proposed_by": proposed_by,
            "proposed_at": _now(),
            "status":      "pending",
        }
        r = requests.post(f"{self.url}/api/collections/talent_proposals/records",
                          headers=self._h(), json=rec, timeout=15)
        r.raise_for_status()
        return r.json()

    # review (human)
    def list_pending(self, limit=100):
        r = requests.get(f"{self.url}/api/collections/talent_proposals/records",
                         headers=self._h(),
                         params={"filter": 'status="pending"', "perPage": limit,
                                 "sort": "proposed_at"},
                         timeout=15)
        r.raise_for_status()
        return r.json().get("items", [])

    def _proposal(self, proposal_id):
        r = requests.get(f"{self.url}/api/collections/talent_proposals/records/{proposal_id}",
                         headers=self._h(), timeout=15)
        r.raise_for_status()
        return r.json()

    def approve(self, proposal_id, reviewer="human"):
        """Apply an approved proposal to the person record, then mark it approved."""
        prop = self._proposal(proposal_id)
        if prop.get("status") != "pending":
            raise ValueError(f"Proposal is '{prop.get('status')}', not pending")

        person = self.get(prop["slug"])
        if not person:
            raise ValueError(f"Person '{prop['slug']}' no longer exists")

        patch = {field: chg["new"] for field, chg in (prop.get("changes") or {}).items()
                 if field in EDITABLE_FIELDS}
        patch["is_manually_edited"] = True
        patch["last_manual_edit"]    = _now()
        patch["last_manual_edit_by"] = f"agent:{reviewer}"

        r = requests.patch(f"{self.url}/api/collections/people/records/{person['id']}",
                           headers=self._h(), json=patch, timeout=15)
        r.raise_for_status()

        self._close(proposal_id, "approved", reviewer, "")
        return {"applied": list(patch.keys()), "slug": prop["slug"]}

    def reject(self, proposal_id, reviewer="human", note=""):
        prop = self._proposal(proposal_id)
        if prop.get("status") != "pending":
            raise ValueError(f"Proposal is '{prop.get('status')}', not pending")
        self._close(proposal_id, "rejected", reviewer, note)
        return {"rejected": proposal_id}

    def _close(self, proposal_id, status, reviewer, note):
        requests.patch(f"{self.url}/api/collections/talent_proposals/records/{proposal_id}",
                       headers=self._h(),
                       json={"status": status, "reviewed_by": reviewer,
                             "reviewed_at": _now(), "review_note": note},
                       timeout=15).raise_for_status()


# CLI

def _out(obj, as_json):
    if as_json:
        print(json.dumps(obj, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(obj, ensure_ascii=False, indent=2, default=str))


def main():
    p = argparse.ArgumentParser(description="Talent DB agent interface")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("search"); s.add_argument("query"); s.add_argument("--limit", type=int, default=15)
    g = sub.add_parser("get");    g.add_argument("slug")
    pr = sub.add_parser("propose")
    pr.add_argument("slug")
    pr.add_argument("--set", action="append", default=[], metavar="field=value",
                    help="field to change (repeatable)")
    pr.add_argument("--reason", default="")
    pr.add_argument("--by", default="agent")
    sub.add_parser("list-pending")
    a = sub.add_parser("approve"); a.add_argument("id"); a.add_argument("--by", default="human")
    rj = sub.add_parser("reject"); rj.add_argument("id"); rj.add_argument("--by", default="human"); rj.add_argument("--note", default="")

    args = p.parse_args()
    c = TalentClient()
    c.auth()

    if args.cmd == "search":
        _out(c.search(args.query, args.limit), args.json)
    elif args.cmd == "get":
        rec = c.get(args.slug)
        if not rec:
            print(f"No person with slug '{args.slug}'"); sys.exit(1)
        _out(rec, args.json)
    elif args.cmd == "propose":
        fields = {}
        for pair in args.set:
            if "=" not in pair:
                print(f"Bad --set '{pair}', expected field=value"); sys.exit(1)
            k, v = pair.split("=", 1)
            fields[k.strip()] = v.strip()
        _out(c.propose_update(args.slug, fields, args.reason, args.by), args.json)
    elif args.cmd == "list-pending":
        _out(c.list_pending(), args.json)
    elif args.cmd == "approve":
        _out(c.approve(args.id, args.by), args.json)
    elif args.cmd == "reject":
        _out(c.reject(args.id, args.by, args.note), args.json)


if __name__ == "__main__":
    main()
