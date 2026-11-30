"""PocketBase-owned coverage; historical inventory is a one-time administrative seed."""
from pathlib import Path
import re
from talent_ingest.artifacts import parse_timestamp
from talent_ingest.source_registry import fingerprint,path_for

GROUPS={'bursa_top100':'FTSE Bursa Malaysia Top 100','glc':'Government-linked companies','state_glc':'State GLCs',
 'glic':'Government-linked investment companies','insurance':'Insurers and takaful','statutory':'Statutory bodies','agency':'Government agencies'}
TYPES={'Bursa 100':['bursa_top100'],'GLC (Listed)':['glc'],'GLC (Unlisted)':['glc'],'GLC (Bursa 100)':['bursa_top100','glc'],
 'State GLC':['state_glc'],'GLIC':['glic'],'Insurance':['insurance'],'Statutory Body':['statutory'],'Government Agency':['agency']}


def parse_inventory(text):
    rows={};section=None
    for line in text.splitlines():
        match=re.match(r'## (P1|P2|P3|REVIEW)\b',line)
        if match:section=match.group(1)
        if line.startswith('| ORG'):
            parts=[p.strip() for p in line.split('|')]
            if len(parts)<5 or section is None:raise ValueError('invalid inventory row')
            org_id=parts[1]
            if org_id in rows:raise ValueError('duplicate inventory organisation')
            rows[org_id]={'cohort':section,'historical_type':parts[3]}
    if not rows:raise ValueError('empty seed inventory')
    return rows


def reconcile_scope(inventory,organisations):
    seen=set();ids=set();rows=[];queue=[]
    for org in sorted(organisations,key=lambda r:r['id']):
        if org['id'] in ids or (org.get('org_id') and org['org_id'] in seen):raise ValueError('ambiguous PocketBase organisation ID')
        ids.add(org['id']);seen.add(org.get('org_id'))
        item=inventory.get(org.get('org_id'))
        groups=sorted(TYPES.get(item['historical_type'],[])) if item and item['cohort'] in ('P1','P2') else []
        if item and item['cohort'] in ('P1','P2') and not groups:raise ValueError('selected legacy type needs explicit mapping')
        row={'company':org['id'],'org_id':org.get('org_id',''),'groups':groups,'selected':bool(groups),
             'classification':'needs_classification' if not item or item['cohort']=='REVIEW' else 'legacy_provisional',
             'cohort':item['cohort'] if item else 'NEW'}
        rows.append(row)
        if row['classification']=='needs_classification':queue.append(org['id'])
    return {'rows':rows,'selected':sum(r['selected'] for r in rows),'retained_outside_scope':sum(not r['selected'] for r in rows),
            'classification_queue':queue,'missing_inventory_ids':sorted(set(inventory)-seen),'policy_fingerprint':fingerprint(inventory)}


def active(member,now):
    # Archived periods matter when a future re-entry replaces a still-active episode.
    for period in [member]+(member.get('periods') or []):
        if period.get('status') not in ('provisional','verified','disputed','ended'):continue
        start=period.get('effective_from');end=period.get('effective_to')
        if period.get('status')=='ended' and not end:continue
        if (not start or parse_timestamp(start)<=now) and (not end or parse_timestamp(end)>now):return True
    return False


def scan_jobs(organisations,memberships,groups,*,now,covered_ids=()):
    selected={g['group_key'] for g in groups if g.get('selected') is True}
    known={o['id'] for o in organisations};covered=set(covered_ids);jobs={}
    for member in memberships:
        company=member['company']
        if company in known and company not in covered and member['group_key'] in selected and active(member,now):
            jobs.setdefault(company,set()).add(member['group_key'])
    return [{'company':key,'groups':sorted(value)} for key,value in sorted(jobs.items())]


def membership_operation(company,group,status,memberships,*,effective_at):
    if status not in ('verified','ended'):raise ValueError('explicit entry or exit required')
    if effective_at:parse_timestamp(effective_at)
    if status=='ended' and not effective_at:raise ValueError('explicit exit date required')
    matches=[m for m in memberships if m['company']==company and m['group_key']==group]
    if len(matches)>1:raise ValueError('duplicate memberships require reconciliation')
    prior=matches[0] if matches else None
    if status=='ended' and prior is None:raise ValueError('cannot end an unknown membership')
    validate_membership_dates(prior or {},status,effective_at)
    fields={'company':company,'group_key':group,'status':status}
    if status=='ended':fields['effective_to']=effective_at
    elif prior is None or prior.get('status')=='ended':fields.update(effective_from=effective_at or '',effective_to='')
    return {'version':'entity-apply:v1','operation':'update_membership','target':prior['id'] if prior else '',
            'expected_revision':prior.get('revision',0) if prior else 0,'fields':fields}


def seed_scope(registry,inventory,*,apply=False):
    """Pre-cutover sandbox bootstrap only. Never downgrade verified memberships."""
    registry.client.assert_sandbox()
    state=registry.client.request('GET',path_for('entity_write_state','v2state00000001'),allow_missing=True)
    if state and state.get('mode')=='v2_rehearsal':raise ValueError('seed before v2 activation; no bypass')
    organisations=registry.client.records('organisations');plan=reconcile_scope(inventory,organisations)
    if not apply:return plan
    for group,label in GROUPS.items():
        registry.put_immutable('coverage_groups',{'id':fingerprint(['group',group])[:15],'group_key':group,'label':label,'selected':True})
    held=[]
    for row in plan['rows']:
        receipt={'id':row['company'],'company':row['company'],'policy_fingerprint':plan['policy_fingerprint'],
                 'groups':row['groups'],'classification':row['classification']}
        prior=registry.client.request('GET',path_for('coverage_seed_receipts',row['company']),allow_missing=True)
        if prior:
            registry.put_immutable('coverage_seed_receipts',receipt);continue
        company=registry.get('organisations',row['company'])
        if company.get('is_manually_edited'):held.append(row['company']);continue
        for group in row['groups']:
            mid=fingerprint(['seed_membership',row['company'],group])[:15]
            existing=[m for m in registry.client.records('coverage_memberships') if m['company']==row['company'] and m['group_key']==group]
            if existing and (len(existing)!=1 or existing[0]['id']!=mid):raise ValueError('existing membership needs reconciliation')
            registry.put_immutable('coverage_memberships',{'id':mid,'company':row['company'],'group_key':group,
                'status':'provisional','membership_key':row['company']+':'+group,'revision':0})
            import hashlib
            key=hashlib.sha256(('membership:'+row['company']+':'+group).encode()).hexdigest()
            registry.put_immutable('entity_unique_keys',{'id':key[:15],'key_hash':key,'target_collection':'coverage_memberships','target_id':mid})
        registry.client.request('PATCH',path_for('organisations',row['company']),{'scan_enabled':row['selected']})
        registry.put_immutable('coverage_seed_receipts',receipt)
    return {**plan,'held_manual':held}


def validate_membership_dates(prior,status,effective_at):
    start=prior.get('effective_from');end=prior.get('effective_to')
    if status=='ended':
        if not effective_at:raise ValueError('explicit exit date required')
        if start and parse_timestamp(effective_at)<parse_timestamp(start):raise ValueError('exit precedes entry')
    elif status=='verified' and prior.get('status')=='ended':
        if not effective_at or not end:raise ValueError('dated re-entry required')
        if parse_timestamp(effective_at)<parse_timestamp(end):raise ValueError('re-entry precedes exit')


def register_catalogue(registry,rows):
    """Bootstrap policy endpoints only; no live fetching or membership claims."""
    organisations=registry.client.records('organisations');registered=[];held=[]
    for row in rows:
        if row['group_key'] not in GROUPS:raise ValueError('unknown catalogue group')
        matches=[o for o in organisations if row.get('issuer_org_id') and o.get('org_id')==row['issuer_org_id']]
        if len(matches)!=1:
            held.append({'key':row['key'],'reason':'issuer_requires_verified_identity'});continue
        registered.append(registry.register_endpoint(company=matches[0]['id'],url=row['url'],purpose='cohort_list',
            discovery_scope=row['group_key'],authority_class='primary',adapter_version=row.get('adapter_version','unconfigured-directory'),
            allowed_facts=['name','registration_number','registration_jurisdiction','website','company','group_key','status','effective_from','effective_to']))
    return {'registered':registered,'held':held}
