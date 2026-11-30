"""
org_registry.py -- shared helper: whenever a roster collection run
confirms company_status="ok", save the website + the specific
board/leadership page it actually used back to orgs/orgs.json and the
PocketBase 'organisations' collection.

This is the standing version of what backfill_leadership_urls.py did as
a one-off catch-up pass. Deliberately NOT wired into bulk_scrape_rosters.py
(Phase 1) directly -- Phase 1 alone proves nothing about correctness
(confirmed live: it happily "succeeded" scraping an unrelated company's
site for a non-existent entity, Vertiq Capital Sdn Bhd). Only call
save_leadership_url() from a point where company_status="ok" has already
been confirmed by the LLM step (api_roster_collect.py /
api_roster_build_phase2.py's emit_diff()), same trust bar as the backfill
script's Pool 2.

Only fills gaps -- never overwrites an existing leadership_url (may be
manually verified, e.g. CIMB) and picks from the given URLs using the
same validated filter backfill_leadership_urls.py uses: same registrable
domain as the org's website, not a PDF, not a charter/policy/ToR
document, not a news/press-release/CSR/dashboard-style page.
"""

import os
from pathlib import Path
from urllib.parse import urlparse

import requests

ROOT   = Path(__file__).resolve().parent.parent.parent
PB_URL = os.getenv("POCKETBASE_URL", "").rstrip("/")

BOARD_KEYWORDS = ["board-of-director", "board_of_director", "boardofdirector",
                  "board-of-directors", "our-board", "directors", "board"]
MGMT_KEYWORDS  = ["management-team", "leadership-team", "senior-management",
                  "executive-leadership", "management", "leadership",
                  # Broader terms confirmed live: KWSP's actual accepted
                  # source (organisation-structure) matched none of the
                  # above, so a validated result got silently skipped
                  # instead of logged. These are lower-confidence signals
                  # than "board"/"management" -- kept in their own,
                  # lower-ranked keyword list so a real board/mgmt match
                  # still wins when both exist.
                  "organisation-structure", "organization-structure",
                  "corporate-structure", "our-people", "our-team",
                  "meet-the-team", "executives", "corporate-governance",
                  "governance"]
NOT_A_ROSTER = ["charter", "policy", "fit-and-proper", "fit-proper",
                "terms-of-reference", "-tor-", "_tor_",
                "news", "press-release", "press_release",
                "media-release", "media_release", "media-info",
                "csr", "award", "pledge", "programme", "certification",
                "onboarding", "dashboard", "selfcare", "waste-management",
                "management-system", "venues/",
                # Announcement-headline verbs -- a slug built from a news
                # title ("hrd-corp-appoints-five-national-figures-to-
                # strengthen-governance") matched "governance" but is
                # obviously a single-event article, not a roster page.
                "-appoints-", "-welcomes-", "-announces-", "-names-",
                "change-in-boardroom"]


def registrable_domain(url: str) -> str:
    host = urlparse(url).netloc.lower().split(":")[0]
    parts = host.split(".")
    return ".".join(parts[-3:]) if len(parts) >= 3 and parts[-2] in ("com", "co", "gov", "org", "net") else ".".join(parts[-2:])


def pick_leadership_url(urls: list, website: str) -> str | None:
    site_domain = registrable_domain(website) if website else None

    def is_roster_candidate(u):
        path = urlparse(u).path.lower()
        if path.endswith(".pdf"):
            return False
        if any(bad in path for bad in NOT_A_ROSTER):
            return False
        if site_domain and registrable_domain(u) != site_domain:
            return False
        return True

    def score(u):
        path = urlparse(u).path.lower()
        for i, kw in enumerate(BOARD_KEYWORDS):
            if kw in path:
                return (0, i)
        for i, kw in enumerate(MGMT_KEYWORDS):
            if kw in path:
                return (1, i)
        return (9, 0)

    candidates = [u for u in urls if is_roster_candidate(u)]
    ranked = sorted(candidates, key=score)
    return ranked[0] if ranked and score(ranked[0])[0] < 9 else None


_pb_token = None


def _pb_auth():
    global _pb_token
    if _pb_token or not PB_URL:
        return _pb_token
    email = os.getenv("PB_ADMIN_EMAIL", "")
    pwd = os.getenv("PB_ADMIN_PASSWORD", "")
    for path in ("/api/collections/_superusers/auth-with-password",
                 "/api/admins/auth-with-password"):
        try:
            r = requests.post(f"{PB_URL}{path}", json={"identity": email, "password": pwd}, timeout=15)
            if r.status_code == 200:
                _pb_token = r.json()["token"]
                return _pb_token
        except Exception:
            continue
    return None


def save_leadership_url(org_id: str, company: str, urls: list, website: str) -> None:
    """Best-effort: pick a leadership URL from `urls` and save it, but only
    if the org doesn't already have one. Never raises -- this is a nice-to-
    have side effect of a successful collection, not something that should
    ever break the collection itself."""
    if not org_id or not urls:
        return
    try:
        import json
        orgs_path = ROOT / "orgs" / "orgs.json"
        doc = json.loads(orgs_path.read_text(encoding="utf-8"))
        orgs = doc["organisations"]
        org = orgs.get(org_id)
        if org is None or org.get("leadership_url"):
            return  # unknown org, or already has one -- don't guess/overwrite

        url = pick_leadership_url(urls, website or org.get("website", ""))
        if not url:
            return

        from datetime import date
        verified_at = date.today().isoformat()
        org["leadership_url"] = url
        org["leadership_url_verified_at"] = verified_at
        orgs_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")

        token = _pb_auth()
        if not token:
            return
        r = requests.get(f"{PB_URL}/api/collections/organisations/records",
                         headers={"Authorization": f"Bearer {token}"},
                         params={"filter": f'org_id="{org_id}"', "perPage": 1}, timeout=15)
        items = r.json().get("items", []) if r.status_code == 200 else []
        if items:
            requests.patch(f"{PB_URL}/api/collections/organisations/records/{items[0]['id']}",
                           headers={"Authorization": f"Bearer {token}"},
                           json={"leadership_url": url, "leadership_url_verified_at": verified_at}, timeout=15)
    except Exception:
        pass  # never let this break the actual collection run
