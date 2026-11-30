"""Versioned v2 write contracts. Production dispatch is not enabled by this module."""
import json
import re
from pathlib import Path
from talent_ingest.source_registry import canonical_value

ROOT=Path(__file__).resolve().parents[1]
CONTRACT=json.loads((ROOT/'config/entity_apply_contract.json').read_text(encoding='utf-8-sig'))


def validate_operation(operation):
    if not isinstance(operation,dict) or set(operation)!={'version','operation','target','expected_revision','fields'}:
        raise ValueError('exact versioned operation shape required')
    if operation['version']!=CONTRACT['version'] or operation['operation'] not in CONTRACT['operations']:
        raise ValueError('unsupported operation version or name')
    spec=CONTRACT['operations'][operation['operation']]
    revision=operation['expected_revision'];target=operation['target'];fields=operation['fields']
    if type(revision)is not int or not 0<=revision<=9007199254740991:raise ValueError('invalid expected revision')
    if not isinstance(target,str) or (target and not re.fullmatch('[a-z0-9]{15}',target)):raise ValueError('invalid target ID')
    if spec.get('create') and (target or revision):raise ValueError('server allocates new IDs')
    if not spec.get('create') and not spec.get('upsert') and not target:raise ValueError('existing target required')
    if not target and revision:raise ValueError('new row revision must be zero')
    if not isinstance(fields,dict) or not fields:raise ValueError('nonempty fields required')
    allowed=spec['fields']
    if operation['operation']=='renew_fact':allowed=['collection','field','value','fact_kind']
    if not set(fields)<=set(allowed) or any(k not in fields or fields[k] in ('',None) for k in spec.get('required',[])):
        raise ValueError('field outside allowlist or required field missing')
    canonical_value(fields)
    if operation['operation']=='end_history' and fields.get('appointment_status')!='ended':raise ValueError('explicit departure required')
    if operation['operation']=='confirm_appointment' and fields.get('appointment_status')!='current':raise ValueError('confirm_appointment only transitions to current')
    if operation['operation']=='renew_fact':
        if set(fields)!=set(allowed) or fields['collection'] not in ('organisations','people','person_history','risk_records','coverage_memberships') or fields['fact_kind'] not in ('current','historical'):
            raise ValueError('invalid fact selector')
        if not isinstance(fields['field'],str) or not re.fullmatch('[a-z][a-z0-9_]*',fields['field']) or fields['field'] in ('id','revision','is_manually_edited','roles'):
            raise ValueError('protected fact field')
    for key in ('person','company','parent_company'):
        if key in fields and (not isinstance(fields[key],str) or not re.fullmatch('[a-z0-9]{15}',fields[key])):raise ValueError('invalid related ID')
    if operation['operation']=='record_risk' and not (fields.get('person') or fields.get('company')):raise ValueError('risk needs entity relation')
    for key in ('start_year','start_month','start_day','end_year','end_month','end_day','event_year','event_month','event_day'):
        if key in fields:
            value=fields[key];maximum=9999 if key.endswith('year') else 12 if key.endswith('month') else 31
            if type(value)is not int or not 1<=value<=maximum:raise ValueError('invalid date part')
    for key in ('start_precision','end_precision','event_precision'):
        if key in fields and fields[key] not in ('unknown','estimated_year','year','month','day'):raise ValueError('invalid date precision')
    return spec


def stage_operation(registry, operation, proofs, *, actor, operation_key, now, certifiers=None, identity=None):
    """Privileged shadow verifier seals an exact operation, not arbitrary service patches.

    Adapters are deployment-owned code; absent adapters hold every operation. A real
    production adapter and cutover remain separate stage gates.
    """
    from datetime import timedelta
    from talent_ingest.source_registry import fingerprint, path_for, CONFIG
    from talent_ingest.artifacts import parse_timestamp
    spec=validate_operation(operation)
    registry.client.assert_sandbox()
    if not re.fullmatch('[a-z0-9]{15}',actor) or not re.fullmatch('[a-f0-9]{32}',operation_key):raise ValueError('invalid actor or operation key')
    state=registry.get('entity_write_state','v2state00000001')
    if state['mode']!='v2_rehearsal':raise ValueError('v2 rehearsal not enabled')
    target=None
    collection=spec['collection'] or operation['fields']['collection']
    if operation['target']:
        target=registry.get(collection,operation['target'])
        if target.get('is_manually_edited') or target.get('revision',0)!=operation['expected_revision']:raise ValueError('manual or stale target')
    fields=operation['fields']
    validate_schema_fields(registry,collection,fields,operation,now,target)
    wanted={fields['field']:fields['value']} if operation['operation']=='renew_fact' else fields
    if not isinstance(proofs,dict) or set(proofs)!=set(wanted):raise ValueError('every field needs exact evidence')
    bound=[]
    for field,value in wanted.items():
        proof=proofs[field]
        if not isinstance(proof,dict) or set(proof)!={'source','quote','quote_start','quote_end'}:raise ValueError('invalid field proof')
        source=registry.get('sources',proof['source']);endpoint=registry.get('source_registry',source['registry'])
        if source.get('source_kind')!='web_capture' or endpoint.get('usability') in ('needs_repair','unsuitable') or endpoint['authority_class']!='primary':raise ValueError('ineligible source')
        recreated,content=registry._capture(endpoint,registry.root/source['manifest_key'],now)
        for k,v in recreated.items():
            actual=source.get(k)
            if k=='fetched_at' and parse_timestamp(v)==parse_timestamp(actual):continue
            if actual!=v:raise ValueError('source changed')
        start,end=proof['quote_start'],proof['quote_end']
        if type(start)is not int or type(end)is not int or not 0<=start<end<=len(content) or content[start:end]!=proof['quote']:raise ValueError('quote mismatch')
        scope=fields.get('company') or (target or {}).get('company') or (operation['target'] if collection=='organisations' else '')
        if scope and endpoint['company']!=scope and not (endpoint['purpose']=='cohort_list' and endpoint.get('discovery_scope') and collection in ('organisations','coverage_memberships')):raise ValueError('wrong company evidence')
        if endpoint['purpose']=='cohort_list' and collection=='coverage_memberships' and endpoint['discovery_scope']!=(fields.get('group_key') or (target or {}).get('group_key')):raise ValueError('wrong cohort evidence')
        if field not in endpoint['allowed_facts']:raise ValueError('field not source-certified')
        adapter=(certifiers or {}).get(endpoint['adapter_version'])
        if adapter is None or adapter(endpoint,{**source,'target_record':target},content,operation,{'field':field,'value':value,**proof}) is not True:
            raise ValueError('operation not certified by source adapter')
        bound.append({'field':field,'value':value,'value_fingerprint':fingerprint(value),**proof,'source_metadata':{k:source[k] for k in recreated},
            'registry_config':{k:endpoint.get(k,'') for k in CONFIG},'scope_company':scope})
    identity_key='';identity_json='';search_bindings={};identity_rows={}
    if operation['operation'] in ('create_company','create_person'):
        if not identity:raise ValueError('verified creation identity required')
        decision=registry.get('identity_resolutions',identity)
        if decision['outcome']!='new_candidate' or decision['method']!='deterministic':raise ValueError('unresolved or model identity cannot create')
        identity_json=decision['decision_json']
        saved=json.loads(identity_json)
        if not {x['source'] for x in saved['observation']['evidence']} <= {x['source'] for x in bound}:raise ValueError('identity evidence differs from operation sources')
        # No same-name candidate is a permit to create. A trusted source observer must
        # have previously produced this deterministic new-candidate decision.
        if saved['candidate_count'] or saved['contradictions']:raise ValueError('possible duplicate')
        name=fields.get('name',fields.get('full_name'))
        if saved['entity_type']!=('company' if collection=='organisations' else 'person') or saved['observation']['name_raw']!=name:raise ValueError('identity name mismatch')
        if operation['operation']=='create_company':
            if (saved['observation']['registration_number']!=fields['registration_number'] or saved['observation']['jurisdiction']!=fields['registration_jurisdiction']):raise ValueError('identity registration mismatch')
            identity_key='company:'+fields['registration_jurisdiction']+':'+fields['registration_number']
            for r in registry.client.records('organisations'):
                if r.get('registration_number')==fields['registration_number'] and r.get('registration_jurisdiction')==fields['registration_jurisdiction']:raise ValueError('existing company identifier')
        else:
            profile=saved['observation']['profile_url']
            if not profile:raise ValueError('person creation requires certified external identifier')
            identity_key='person-profile:'+profile
        # Recheck complete identity resolution search fingerprints, rejecting newly inserted duplicates.
        for table,baseline in saved['candidate_revisions']['tables'].items():
            rows=sorted(registry.client.records(table),key=lambda r:r['id'])
            if {'count':len(rows),'fingerprint':fingerprint(rows)}!=baseline:raise ValueError('creation identity baseline changed')
            identity_rows[table]=rows
    if identity:
        for table,keys in SEARCH_FIELDS.items():
            rows=identity_rows[table]
            projected=[{k:r.get(k,False if k=='is_manually_edited' else 0 if k=='revision' else '') for k in keys} for r in rows]
            search_bindings[table]={'keys':keys,'count':len(projected),'fingerprint':fingerprint(projected)}
    if operation['operation']=='create_history':identity_key='history-decision:'+operation_key
    if operation['operation']=='update_membership' and not operation['target']:identity_key='membership:'+fields['company']+':'+fields['group_key']
    payload={'version':CONTRACT['version'],'operation_key':operation_key,'operation':operation,'actor':actor,
        'generation':state['generation'],'proofs':bound,'identity_decision':identity or '',
        'identity_key':identity_key,'identity_json':identity_json,'search_bindings':search_bindings,'contract':CONTRACT}
    raw=json.dumps(payload,sort_keys=True,ensure_ascii=False,separators=(',',':'),allow_nan=False)
    import hashlib
    digest=hashlib.sha256(raw.encode()).hexdigest()
    prior=registry.client.request('GET',path_for('entity_write_plans',digest[:15]),allow_missing=True)
    expiry=prior['expires_at'] if prior else (now+timedelta(hours=1)).isoformat(timespec='milliseconds')
    return registry.put_immutable('entity_write_plans',{'id':digest[:15],'actor':actor,'payload_json':raw,
        'payload_hash':digest,'expires_at':expiry})

class EntityApplyClient:
    """Dispatch journal precedes network I/O. Timeout recovery queries actor-owned audit."""
    def __init__(self,url,token,journal_root,*,session=None):
        from talent_ingest.relational_schema import require_loopback
        import requests
        require_loopback(url)
        self.url=url.rstrip('/');self.root=Path(journal_root).resolve();self.root.mkdir(parents=True,exist_ok=True)
        self.session=session or requests.Session();self.session.trust_env=False
        self.session.headers['Authorization']='Bearer '+token

    def dispatch(self,payload):
        from talent_ingest.artifacts import atomic_json
        if set(payload)!={'plan_id','payload_hash','operation_key'} or not re.fullmatch('[a-f0-9]{32}',payload['operation_key']):raise ValueError('invalid dispatch reference')
        journal=self.root/(payload['operation_key']+'.json')
        intent={'origin':self.url,'payload':payload}
        if journal.exists():
            prior=json.loads(journal.read_text(encoding='utf-8'))
            if prior['origin']!=self.url or prior['payload']!=payload:raise ValueError('journal key conflict')
        else:atomic_json(journal,{**intent,'outcome':'dispatch_pending'})
        try:
            response=self.session.post(self.url+'/api/talent/v2/apply',json=payload,timeout=30,allow_redirects=False)
            body=response.json()
            if response.status_code==200:
                valid=isinstance(body,dict) and body.get('outcome') in ('applied','already_applied') and body.get('operation_key')==payload['operation_key'] and bool(body.get('target_id'))
                result=body if valid else {'outcome':'applied_with_discrepancy','detail':'HTTP 200 response requires audit reconciliation'}
            elif response.status_code in (400,401,403,409):result={'outcome':'held_rejected','status':response.status_code,'detail':body}
            else:result=self.recover(payload)
        except Exception:
            # Includes a broken/malformed 200 response: never report a committed write as rejected.
            result=self.recover(payload)
        atomic_json(journal,{**intent,'result':result,'outcome':result['outcome']})
        return result

    def recover(self,payload):
        try:
            response=self.session.get(self.url+'/api/talent/v2/audit/'+payload['operation_key'],timeout=10,allow_redirects=False)
            if response.status_code==200:
                data=response.json()
                if data.get('payload_hash')!=payload['payload_hash']:return {'outcome':'uncertain','reason':'audit_payload_conflict'}
                result=data.get('result',{})
                if result.get('operation_key')==payload['operation_key'] and result.get('outcome')=='applied' and result.get('target_id'):
                    return {**result,'recovered_from_audit':True}
            return {'outcome':'uncertain','reason':'no_confirmed_audit; retry only the same operation key'}
        except Exception:return {'outcome':'uncertain','reason':'audit_unavailable; retry only the same operation key'}


def validate_schema_fields(registry,collection,fields,operation,now,target):
    from talent_ingest.artifacts import parse_timestamp,validate_url
    from datetime import date
    schema={f['name']:f for f in registry.client.collection(collection)['schema']}
    values={fields['field']:fields['value']} if operation['operation']=='renew_fact' else fields
    for key,value in values.items():
        field=schema.get(key)
        if field is None:raise ValueError('field absent from installed schema')
        kind=field['type']
        if kind in ('text','select','url','date','relation') and not isinstance(value,str):raise ValueError('field must be text: '+key)
        if kind=='number' and (type(value) not in (int,float)):raise ValueError('field must be numeric')
        if kind=='bool' and type(value)is not bool:raise ValueError('field must be boolean')
        if kind=='select' and value not in field['options']['values']:raise ValueError('invalid enum')
        if kind=='date' and value:parse_timestamp(value)
        if key in ('website','leadership_url') and value:validate_url(value)
        if kind=='relation':registry.get({'person':'people','company':'organisations','parent_company':'organisations'}[key],value)
    if target:
        for key in ('person','company','group_key'):
            if key in fields and fields[key]!=target.get(key):raise ValueError('relation/episode identity cannot be reassigned')
    combined={**(target or {}),**fields}
    for prefix in ('start','end','event'):
        year,month,day=[combined.get(prefix+'_'+part,0) for part in ('year','month','day')]
        precision=combined.get(prefix+'_precision','unknown')
        if day and not month or month and not year:raise ValueError('incomplete date components')
        if precision in ('year','estimated_year','month','day') and not year:raise ValueError('date precision requires year')
        if precision in ('month','day') and not month or precision=='day' and not day:raise ValueError('date precision mismatch')
        if year and month and day:date(year,month,day)
    if collection=='coverage_memberships' and operation['operation']!='renew_fact':
        from talent_ingest.coverage import validate_membership_dates
        validate_membership_dates(target or {},combined.get('status'),combined.get('effective_to') if combined.get('status')=='ended' else combined.get('effective_from'))
    if collection=='person_history':
        start=(combined.get('start_year') or 0,combined.get('start_month') or 1,combined.get('start_day') or 1)
        if combined.get('appointment_status')=='current' and start>(now.year,now.month,now.day):raise ValueError('future appointment cannot be current')
        end=(combined.get('end_year') or 0,combined.get('end_month') or 1,combined.get('end_day') or 1)
        if end[0] and start[0] and end<start:raise ValueError('end precedes start')
        if operation['operation']=='confirm_appointment' and (target or {}).get('appointment_status')!='future':raise ValueError('confirm_appointment requires an existing future appointment')


SEARCH_FIELDS={
 'organisations':['id','name','registration_number','registration_jurisdiction','revision','is_manually_edited'],
 'people':['id','full_name','revision','is_manually_edited'],
 'person_history':['id','person','company','role_title','appointment_status','verification_status','revision','is_manually_edited'],
 'entity_aliases':['id','person','company','context_company','alias_raw','alias_type','namespace','status','resolution_decision']
}
