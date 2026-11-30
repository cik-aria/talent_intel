"""Read-only organisation planning from a versioned PocketBase snapshot."""
from pathlib import Path
from .artifacts import validate_url
from .pocketbase import load_snapshot

def plan_roster(root, org_id, snapshot_path=None):
    snapshot=load_snapshot(snapshot_path or Path(root)/'var'/'pb_cache'/'latest.json')
    matches=[o for o in snapshot['collections']['organisations'] if o.get('org_id')==org_id]
    if len(matches)!=1:raise ValueError('unknown or ambiguous PocketBase organisation: '+org_id)
    org=matches[0];website=org.get('website','')
    if website:validate_url(website)
    parts=[]
    for line in (org.get('leadership_url') or '').splitlines():
        if not line.strip():continue
        items=[u.strip() for u in line.split('|')]
        if any(not u for u in items):raise ValueError('registered leadership URL list contains an empty component')
        parts.extend(items)
    urls=list(dict.fromkeys(parts))
    for url in urls:
        if any(c.isspace() for c in url):raise ValueError('registered leadership URL contains whitespace')
        validate_url(url)
    company=org.get('full_name') or org.get('name')
    if not company:raise ValueError('PocketBase organisation name missing')
    return {'schema_version':1,'mode':'dry_run','paid_calls':False,'authority':'pocketbase',
            'org_id':org_id,'pb_record_id':org['id'],'company':company,
            'aliases':sorted({x for x in (org.get('name'),org.get('full_name')) if x}),
            'website':website,'registered_urls':urls,'coverage':'unverified',
            'stages':['discover','fetch','validate_sources','extract','etl_proposals'],
            'ready_to_fetch':bool(website),'paid_calls_required_to_execute':org_id!='ORG00417'}
