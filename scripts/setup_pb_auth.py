"""Configure PocketBase account roles and access rules.

Adds the users role field, locks direct users writes, configures people and
proposal access, and optionally creates an application account. Run --help
for connection and account options."""

import argparse
import os
import sys
from pathlib import Path

import requests

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=True)
except ImportError:
    pass


def admin_auth(url, email, password):
    r = requests.post(f"{url}/api/admins/auth-with-password",
                      json={"identity": email, "password": password}, timeout=10)
    r.raise_for_status()
    token = r.json()["token"]
    print(f"  ✓ Authenticated as admin: {email}")
    return token


def get_collection(url, token, name):
    r = requests.get(f"{url}/api/collections/{name}",
                     headers={"Authorization": f"Bearer {token}"}, timeout=10)
    if r.status_code == 200:
        return r.json()
    return None


def patch_collection(url, token, col_id, payload):
    r = requests.patch(f"{url}/api/collections/{col_id}",
                       headers={"Authorization": f"Bearer {token}"},
                       json=payload, timeout=10)
    if not r.ok:
        print(f"  ERROR: {r.status_code} {r.text[:500]}")
        sys.exit(1)
    return r.json()


def ensure_role_field(url, token, users_col):
    """Add 'role' text field to users collection if not already present."""
    existing = [f["name"] for f in users_col.get("schema", [])]
    if "role" in existing:
        print("  ✓ 'role' field already exists in users collection")
        return

    schema = users_col.get("schema", [])
    schema.append({"name": "role", "type": "text", "required": False})
    patch_collection(url, token, users_col["id"], {"schema": schema})
    print("  ✓ Added 'role' field to users collection")


def lock_users_rules(url, token, users_col):
    """Close the stock PocketBase rules on the users collection.

    A fresh PocketBase lets anyone create a user (createRule "") and lets a user edit their own
    record (updateRule "id = @request.auth.id"). Because the app trusts the text field users.role,
    that means anyone could sign up as an admin or promote themselves. Accounts and roles are
    managed only through the /api/talent/users routes (and the PocketBase admin UI), so every
    write rule is closed and a user may only view their own record.
    """
    want = {"listRule": None, "viewRule": "id = @request.auth.id",
            "createRule": None, "updateRule": None, "deleteRule": None}
    if all(users_col.get(r, "missing") == want[r] for r in want):
        print("  ✓ 'users' collection rules already closed")
        return
    patch_collection(url, token, users_col["id"], want)
    print("  ✓ Closed users rules: no public sign-up, no self-edit, no self-delete")


def set_people_rules(url, token, people_col):
    """Require auth to browse; require the 'admin' app-role to write.

    This is personal data on real individuals. list/view must require a
    logged-in user (no public read). write operations (create/update/delete)
    must require role="admin" -- previously ANY logged-in user (including
    role="user" accounts) could PATCH any person record directly via the raw
    PocketBase API or edit.html, completely bypassing the propose-then-
    confirm review flow that talent_agent.py/the agent/the research engine are
    built around. That flow was only ever a client-side convention, not an
    enforced permission -- this closes that gap.
    """
    auth_rule  = "@request.auth.id != \"\""
    admin_rule = "@request.auth.role = \"admin\""
    read_rules  = ("listRule", "viewRule")
    write_rules = ("createRule", "updateRule", "deleteRule")

    want = {r: auth_rule for r in read_rules}
    want.update({r: admin_rule for r in write_rules})

    if all(people_col.get(r, None) == want[r] for r in want):
        print("  ✓ 'people' collection rules already correct (read=auth, write=admin)")
        return

    patch_collection(url, token, people_col["id"], want)
    print("  ✓ Set people collection: list/view require auth, "
          "create/update/delete require role=admin")


def set_proposal_rules(url, token, proposals_col):
    """talent_proposals: creating/reading a proposal stays open to any
    logged-in user (the agent, the research engine, any authenticated app user
    can propose a change -- that's the point, low-friction proposing).
    Approving/rejecting (an update to status) requires role="admin" --
    previously any logged-in user could PATCH a proposal's status directly,
    i.e. self-approve, bypassing human review entirely. delete is already
    superuser-only (unset rule) and stays that way."""
    auth_rule  = "@request.auth.id != \"\""
    admin_rule = "@request.auth.role = \"admin\""
    want = {
        "listRule":   auth_rule,
        "viewRule":   auth_rule,
        "createRule": auth_rule,
        "updateRule": admin_rule,
    }

    if all(proposals_col.get(r, None) == want[r] for r in want):
        print("  ✓ 'talent_proposals' collection rules already correct")
        return

    patch_collection(url, token, proposals_col["id"], want)
    print("  ✓ Set talent_proposals: create/list/view require auth, "
          "update (approve/reject) requires role=admin")


def create_user(url, token, email, password, role="editor"):
    """Create a user in the users auth collection."""
    # Check if already exists
    r = requests.get(f"{url}/api/collections/users/records",
                     headers={"Authorization": f"Bearer {token}"},
                     params={"filter": f'email="{email}"', "perPage": 1},
                     timeout=10)
    if r.ok and r.json().get("items"):
        print(f"  ✓ User '{email}' already exists — skipping")
        return

    r = requests.post(f"{url}/api/collections/users/records",
                      headers={"Authorization": f"Bearer {token}"},
                      json={
                          "email":           email,
                          "password":        password,
                          "passwordConfirm": password,
                          "role":            role,
                          "emailVisibility": True,
                      },
                      timeout=10)
    if r.ok:
        print(f"  ✓ Created user: {email}  (role={role})")
    else:
        print(f"  ERROR creating user: {r.status_code} {r.text[:400]}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url",      default=os.getenv("POCKETBASE_URL", "https://pb.example.com"))
    parser.add_argument("--email",    default=os.getenv("PB_ADMIN_EMAIL", ""))
    parser.add_argument("--password", default=os.getenv("PB_ADMIN_PASSWORD", ""))
    parser.add_argument("--new-user", dest="new_user", default=None,
                        help="Email for the new user account to create")
    parser.add_argument("--new-pass", dest="new_pass", default=None,
                        help="Password for the new user account")
    parser.add_argument("--role",     default="editor",
                        help="Role for new user: editor or admin (default: editor)")
    args = parser.parse_args()

    if not args.email or not args.password:
        print("ERROR: Set PB_ADMIN_EMAIL and PB_ADMIN_PASSWORD in .env or pass --email/--password")
        sys.exit(1)

    url   = args.url.rstrip("/")
    token = admin_auth(url, args.email, args.password)

    # 1. users collection — add role field
    print("\n  [1/3] users collection — adding 'role' field...")
    users_col = get_collection(url, token, "users")
    if not users_col:
        print("  ERROR: 'users' collection not found. PocketBase may not have initialised yet.")
        sys.exit(1)
    ensure_role_field(url, token, users_col)
    lock_users_rules(url, token, get_collection(url, token, "users"))

    # 2. people collection — set auth rules
    print("\n  [2/4] people collection — setting access rules...")
    people_col = get_collection(url, token, "people")
    if not people_col:
        print("  ERROR: 'people' collection not found. Run scripts/bootstrap_local_pb.py first.")
        sys.exit(1)
    set_people_rules(url, token, people_col)

    # 2b. talent_proposals collection — set auth rules (skipped if not created yet)
    print("\n  [3/4] talent_proposals collection — setting access rules...")
    proposals_col = get_collection(url, token, "talent_proposals")
    if not proposals_col:
        print("  (not created yet — run sync_to_pb.py first, then re-run this script)")
    else:
        set_proposal_rules(url, token, proposals_col)

    # 3. Create user (optional)
    if args.new_user and args.new_pass:
        print(f"\n  [4/4] Creating user '{args.new_user}' (role={args.role})...")
        create_user(url, token, args.new_user, args.new_pass, args.role)
    else:
        print("\n  [4/4] No --new-user/--new-pass provided — skipping user creation")
        print("        To create a user, run:")
        print(f"        python scripts/setup_pb_auth.py --new-user you@email.com --new-pass YourPass123!")

    print("\n  Done.")
    print(f"  PocketBase admin UI: {url}/_/")


if __name__ == "__main__":
    main()
