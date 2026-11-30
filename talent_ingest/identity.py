"""Read-only identity candidates and review proposals; never apply profile changes."""
from collections import Counter
import hashlib
import json
from pathlib import Path
import re
import unicodedata
from uuid import uuid4
from .artifacts import atomic_json, utc_now
from .deterministic import build_result


def normalize(value):
    return ' '.join(re.sub(r'[^\w]+',' ',unicodedata.normalize('NFKC',value).casefold()).split())


def active_roles(person, org_id):
    return [role for role in person.get('roles',[]) if role.get('org_id') == org_id
            and role.get('is_current') is True and role.get('status') not in ('ended','inactive')]


def match_rows(rows, people, org_id):
    results=[]
    for row in rows:
        candidates=[]
        for ref, person in sorted(people.items()):
            names={normalize(person['full_name']),normalize((person.get('name_honorifics') or '')+' '+person['full_name'])}
            reasons=[]
            if normalize(row['source_display_name']) in names: reasons.append('exact_name')
            if any(role.get('org_id') == org_id and role.get('source') == row['source_profile_url']
                   for role in person.get('roles',[])): reasons.append('exact_profile_url')
            if reasons:
                candidates.append({'person_ref':ref,'full_name':person['full_name'],'evidence':reasons,
                                   'has_current_org_role':bool(active_roles(person,org_id))})
        item={'source_row':row,'identity_status':'unmatched','candidates':candidates,
              'proposed_action':'review_new_person','review_status':'required'}
        if len(candidates)>1:
            item.update(identity_status='ambiguous',proposed_action='review_identity')
        elif candidates:
            ref=candidates[0]['person_ref'];roles=active_roles(people[ref],org_id)
            scoped=[r for r in roles if r.get('role_category') in
                    (('board',) if row['section']=='board' else ('executive','management'))]
            if any(normalize(r.get('role_title',''))==normalize(row['source_position']) for r in roles):
                action='no_change'
            elif not roles: action='review_role_addition'
            elif not scoped: action='review_role_scope'
            elif len(scoped)==1: action='review_title_change'
            else: action='review_multiple_roles'
            item.update(identity_status='candidate',candidate_person_ref=ref,before_roles=roles,comparison_roles=scoped,
                        proposed_action=action,proposed_source_title=row['source_position'])
        results.append(item)
    # One display name must not select different records across source sections.
    groups={}
    for item in results:
        key=normalize(item['source_row']['source_display_name'])
        groups.setdefault(key,{})
        for candidate in item['candidates']:
            groups[key][candidate['person_ref']]=candidate
    for item in results:
        combined=groups[normalize(item['source_row']['source_display_name'])]
        if len(combined)>1:
            item.update(identity_status='ambiguous',proposed_action='review_identity',
                        candidates=[combined[key] for key in sorted(combined)])
            for field in ('candidate_person_ref','before_roles','comparison_roles','proposed_source_title'):
                item.pop(field,None)
    targets={}
    for item in results:
        if item.get('candidate_person_ref') and len(item.get('comparison_roles',[]))==1:
            target=(item['candidate_person_ref'],json.dumps(item['comparison_roles'][0],sort_keys=True))
            targets.setdefault(target,set()).add(normalize(item['source_row']['source_position']))
    for item in results:
        if item['proposed_action']=='review_title_change':
            target=(item['candidate_person_ref'],json.dumps(item['comparison_roles'][0],sort_keys=True))
            if len(targets[target])>1: item['proposed_action']='review_multiple_roles'
    return results


def review(extraction_path, pb_snapshot, *, dry_run=False):
    extraction_path=Path(extraction_path).resolve()
    attempt_bytes=extraction_path.read_bytes()
    attempt=json.loads(attempt_bytes)
    if attempt.get('status')!='completed' or attempt.get('method')!='deterministic':
        raise ValueError('review requires a completed deterministic extraction')
    saved=attempt['result']
    verified=build_result(saved['source_manifest'],saved['org_id'])
    for key in ('rows','content_fingerprint','company','org_id','observed_at'):
        if saved.get(key)!=verified[key]:raise ValueError('extraction differs from verified evidence: '+key)
    from .pocketbase import load_snapshot, people_by_id, checksum, resolve_snapshot_path
    pb_snapshot=Path(pb_snapshot).resolve()
    if pb_snapshot.is_dir():raise ValueError('PocketBase snapshot required; people/*.json is not an authority')
    pb_snapshot=resolve_snapshot_path(pb_snapshot)
    snapshot=load_snapshot(pb_snapshot)
    people=people_by_id(snapshot)
    baseline=[{'person_ref':ref,'slug':person.get('slug'),'updated':person.get('updated'),
               'sha256':checksum(person)} for ref,person in sorted(people.items())]
    for person in people.values():
        if not isinstance(person.get('full_name'),str) or not isinstance(person.get('roles',[]),list):
            raise ValueError('invalid PocketBase person record')
    if verified.get('adapter') == 'bnm-board-certified-v1':
        from .certified_bnm import validate_registry, match_board_rows
        validate_registry(snapshot)
        proposals=match_board_rows(verified['rows'],people)
    else:
        proposals=match_rows(verified['rows'],people,verified['org_id'])
    # A candidate appearing anywhere in the roster is not an absence observation,
    # including unresolved duplicates. No end dates or departure actions are produced.
    seen={c['person_ref'] for item in proposals for c in item['candidates']}
    missing=[{'person_ref':ref,'full_name':person['full_name'],'current_roles':active_roles(person,verified['org_id']),
              'action':'investigate_only','reason':'No identity candidate in captured source rows; not evidence of departure'}
             for ref,person in people.items() if ref not in seen and active_roles(person,verified['org_id'])]
    result={'schema_version':1,'status':'review_required','org_id':verified['org_id'],
            'company':verified['company'],'created_at':utc_now(),'observed_at':verified['observed_at'],
            'extraction_path':str(extraction_path),'extraction_sha256':hashlib.sha256(attempt_bytes).hexdigest(),
            'authority':'pocketbase','pb_snapshot':str(pb_snapshot),'pb_snapshot_sha256':snapshot['sha256'],
            'pb_url':snapshot['source_url'],'baseline':baseline,'proposals':proposals,
            'not_observed':missing,'summary':dict(Counter(p['proposed_action'] for p in proposals)),
            'checks':{'source_fidelity':'passed','identity_approval':'pending','status_news_review':'pending',
                      'database_update':'not_applied'},'provider_calls':0,'mode':'dry_run' if dry_run else 'review'}
    if not dry_run:
        root=Path(verified['source_manifest']).resolve().parents[2]
        path=root/'reviews'/uuid4().hex/'review.json'
        result['review_path']=str(path)
        atomic_json(path,result)
    return result
