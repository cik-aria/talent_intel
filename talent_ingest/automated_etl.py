"""Verified ETL -> transactional PocketBase load. No human approval dependency."""
from collections import Counter
from pathlib import Path
import json
import subprocess
import sys
from .artifacts import atomic_json, validate_url
from .pocketbase import load_snapshot, people_by_id, checksum
from .decisions import validated_review
from .apply import ReviewerClient
from .jev import Evaluator, hold_reason

ROOT = Path(__file__).resolve().parents[1]
POLICY = 'automatic-etl-v1'


def role_inputs(review, proposal):
    row = proposal['source_row']
    person = {'person_id': proposal.get('candidate_person_ref'), 'full_name': row['source_display_name'],
              'org_id': review['org_id'], 'company': review['company']}
    fact = {'role_title': row['source_position'], 'company': review['company'],
            'source_url': row['source_profile_url'], 'evidence': row.get('evidence')}
    return checksum([person['person_id'], row]), person, fact


def role_context(row):
    """Read the independently replayed adapter's hash-checked source, never generated prose."""
    from .artifacts import load_snapshot as source_snapshot
    evidence = row.get('evidence') or {}
    try:
        bundle = source_snapshot(evidence.get('raw_manifest') or evidence['source_manifest'])
        pages = [p for p in bundle['pages'] if p['sha256'] == (evidence.get('raw_sha256') or evidence.get('sha256'))
                 and p['url'] == evidence['source_url']]
        if len(pages) != 1: return None
        text = pages[0]['content']
        if evidence.get('raw_manifest'):
            # Select the original structured profile object, not a reconstructed name/title claim.
            matches = []
            def visit(node):
                if isinstance(node, dict):
                    if (node.get('title') == row['source_display_name'] and node.get('label') == row['source_position']
                            and node.get('path') == row['source_profile_url']): matches.append(node)
                    for child in node.values(): visit(child)
                elif isinstance(node, list):
                    for child in node: visit(child)
            visit(json.loads(text))
            return json.dumps(matches[0], ensure_ascii=False) if len(matches) == 1 else None
        quote = evidence.get('quote') or row['source_display_name']
        index = text.find(quote)
        return text[max(0, index - 700):index + len(quote) + 700] if index >= 0 else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def plan_rows(review, people, evaluations=None):
    evaluations = evaluations or {}
    operations, held, unchanged = [], [], []
    for proposal in review['proposals']:
        row = proposal['source_row']
        ref = proposal.get('candidate_person_ref')
        reason = None
        action = proposal['proposed_action']
        if proposal['identity_status'] != 'candidate' or ref not in people:
            reason = 'identity_not_unique_or_not_existing'
        elif people[ref].get('is_manually_edited'):
            reason = 'manual_record_protected'
        elif action not in ('no_change', 'review_role_addition', 'review_title_change'):
            reason = 'role_scope_or_conflict_unverified'
        elif action == 'no_change':
            unchanged.append(ref)
            continue
        if reason:
            held.append({'person_id':ref,'source_row':row,'reason':reason})
            continue
        try:
            url = validate_url(row['source_profile_url'])
            if not row['source_position'].strip():
                raise ValueError('missing title')
        except (ValueError, KeyError, AttributeError):
            held.append({'person_id':ref,'reason':'invalid_source_fields'})
            continue
        evaluation_key, subject, fact = role_inputs(review, proposal)
        reason = hold_reason(subject, 'current_role', fact, evaluations.get(evaluation_key))
        if reason:
            held.append({'person_id': ref, 'source_row': row, 'reason': reason,
                         'verification': evaluations.get(evaluation_key)})
            continue
        person = people[ref]
        before = None
        if action == 'review_title_change':
            scoped = proposal.get('comparison_roles', [])
            if len(scoped) != 1:
                held.append({'person_id':ref,'reason':'role_target_not_unique'})
                continue
            before = scoped[0]
            after = dict(before)
            after.update(role_title=row['source_position'], evidence_urls=[url],
                         last_checked_at=review['observed_at'])
            operation = 'change_title'
        else:
            after = {'org_id':review['org_id'],'organization':review['company'],
                     'role_title':row['source_position'],
                     'role_category':'board' if row['section']=='board' else 'executive',
                     'source':url,'is_current':True,'status':'current',
                     'effective_on':'unknown','evidence_urls':[url],
                     'last_checked_at':review['observed_at']}
            operation = 'add_role'
        payload = {'person_id':ref,'org_id':review['org_id'],
                   'expected_revision':person.get('revision') or 0,
                   'expected_roles':person.get('roles') or [],
                   'operation':operation,'before':before,'after':after,'evidence_urls':[url],
                   'role_decision_ref':POLICY + ':' + checksum(row)}
        # Bind retries to the exact verified baseline and evidence; no random IDs or clocks.
        payload['idempotency_key'] = checksum({'policy':POLICY,'database':review['pb_url'],'payload':payload})
        operations.append(payload)
    counts = Counter(p['person_id'] for p in operations)
    for p in operations:
        if counts[p['person_id']] > 1:
            held.append({'person_id':p['person_id'],'reason':'multiple_operations_for_person'})
    return {'policy':POLICY,'pb_url':review['pb_url'],
            'operations':[p for p in operations if counts[p['person_id']] == 1],
            'held':held,'unchanged':unchanged,'jev_evaluations':evaluations}


def prepare(review_path, evaluator=None):
    # Re-extract source and compare the immutable evidence/baseline before planning.
    review, _ = validated_review(review_path)
    snapshot = load_snapshot(review['pb_snapshot'])
    people = people_by_id(snapshot)
    evaluator = evaluator or Evaluator(cache_dir=Path(review_path).resolve().parent / 'jev')
    evaluations = {}
    for proposal in review['proposals']:
        ref = proposal.get('candidate_person_ref')
        if (proposal['identity_status'] != 'candidate' or ref not in people
                or people[ref].get('is_manually_edited')
                or proposal['proposed_action'] not in ('review_role_addition', 'review_title_change')):
            continue
        key, subject, fact = role_inputs(review, proposal)
        evaluations[key] = evaluator.evaluate(subject, 'current_role', fact, role_context(proposal['source_row']))
    plan = plan_rows(review, people, evaluations)
    plan['review_path'] = str(Path(review_path).resolve())
    return plan


def execute(plan, client):
    # A v2 sealed operation must never fall through to the legacy roles writer.
    if plan.get('version') == 'entity-apply:v1' or plan.get('plan_id'):
        raise ValueError('v2 operations require EntityApplyClient; no legacy fallback')
    # JSON is a draft, never an authorization to write. Rebuild from source now.
    if plan.get('policy') != POLICY or not plan.get('review_path'):
        raise ValueError('plan has no supported source-verification boundary')
    fresh = prepare(plan['review_path'])
    if fresh != plan:
        raise ValueError('plan differs from freshly verified source and PocketBase baseline')
    if client.url.rstrip('/') != plan['pb_url'].rstrip('/'):
        raise ValueError('PocketBase instance mismatch')
    results = []
    for payload in plan['operations']:
        try:
            status, body = client.apply_role_decision(payload)
            if status == 200:
                outcome = 'already_applied' if body.get('reused') else 'applied'
            elif status == 409:
                outcome = 'held_conflict'
            elif status >= 500:
                outcome = 'uncertain'
            else:
                outcome = 'held_rejected'
            results.append({'idempotency_key':payload['idempotency_key'], 'outcome':outcome,'detail':body})
        except Exception as exc:
            # A network error can happen after commit. Preserve that uncertainty and continue.
            results.append({'idempotency_key':payload['idempotency_key'],'outcome':'uncertain','error':str(exc)})
    return {'results':results,'held':plan.get('held',[]),
            'any_applied':any(r['outcome'] in ('applied','already_applied') for r in results),
            'any_uncertain':any(r['outcome']=='uncertain' for r in results),
            'any_held':bool(plan.get('held')) or any(r['outcome'].startswith('held_') for r in results)}


def run(review_path, *, verify_only=False, client=None, refresh_fn=None):
    directory = Path(review_path).resolve().parent / 'automatic_load'
    recovery = False
    try:
        plan = prepare(review_path)
    except ValueError as exc:
        if verify_only or 'stale' not in str(exc).lower() or not (directory/'result.json').exists():
            raise
        # Expired evidence must never authorise a new write. Read the audit only.
        plan = json.loads((directory/'plan.json').read_text(encoding='utf-8'))
        recovery = True
    if not recovery:
        atomic_json(directory / 'plan.json',plan)
    if verify_only:
        result = {'status':'verified_not_loaded','operations':len(plan['operations']),'held':plan['held']}
    else:
        account = client or (ReviewerClient.from_env() if plan['operations'] else type('NoWrite',(),{'url':plan['pb_url']})())
        result = recover(plan,account) if recovery else execute(plan,account)
        result['cache_refresh'] = 'not_needed'
        if result['any_applied'] or result['any_uncertain']:
            try:
                if refresh_fn:
                    refresh_fn()
                else:
                    subprocess.run([sys.executable,str(ROOT/'scripts/refresh_reports.py'),'--publish'],cwd=ROOT,check=True)
                result['cache_refresh'] = 'published'
            except Exception as exc:
                result['cache_refresh'] = 'failed'
                result['cache_error'] = str(exc)
        result['status'] = ('retry_required' if result['any_uncertain'] or result['cache_refresh']=='failed'
                            else 'completed_with_held' if result['any_held'] else 'completed')
    atomic_json(directory / 'result.json',result)
    return result


def recover(plan, client):
    """After freshness expiry, resolve old outcomes without ever sending another write."""
    if client.url.rstrip('/') != plan['pb_url'].rstrip('/'):
        raise ValueError('PocketBase instance mismatch')
    results=[]
    for payload in plan['operations']:
        key=payload['idempotency_key']
        if len(key)!=64 or any(c not in '0123456789abcdef' for c in key):
            raise ValueError('invalid persisted operation key')
        try:
            import requests
            response=requests.get(client.url+'/api/collections/apply_audit/records',
                headers=client._headers(),params={'filter':'idempotency_key = "'+key+'"','perPage':2},timeout=20)
            response.raise_for_status()
            rows=response.json()['items']
            applied=len(rows)==1 and rows[0].get('person_id')==payload['person_id'] and rows[0].get('outcome')=='applied'
            results.append({'idempotency_key':key,'outcome':'already_applied' if applied else 'held_recapture_required'})
        except Exception as exc:
            results.append({'idempotency_key':key,'outcome':'uncertain','error':str(exc)})
    return {'results':results,'held':plan.get('held',[]),
            'any_applied':any(r['outcome']=='already_applied' for r in results),
            'any_uncertain':any(r['outcome']=='uncertain' for r in results),
            'any_held':bool(plan.get('held')) or any(r['outcome'].startswith('held_') for r in results)}
