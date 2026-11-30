"""Allowlisted, value-bound UI projection of canonical PB records. No public raw cache."""
from copy import deepcopy
from datetime import timedelta
from urllib.parse import urlsplit
from . import freshness
from .artifacts import parse_timestamp
from .source_registry import TARGETS, fingerprint, target_context
from .read_model import _acquire_collections
from .relational_view import AUTHORITY, PERSON_FIELDS, ORGANISATION_FIELDS, HISTORY_FIELDS

VERSION = 'talent-ui:v1'
REQUIRED_FIELDS = {
    'people': {'full_name','honorifics','nationality','revision','is_manually_edited'},
    'organisations': {'revision','scan_enabled'},
    'person_history': {'person','company','revision','verification_status','appointment_status'},
    'coverage_memberships': {'company','group_key','status'},
    'source_registry': {'company','url','usability','last_success_at','next_due_at'},
    'sources': {'publisher','url_canonical','fetched_at','capture_status'},
    'record_evidence': {'source','field_path','raw_value','fact_kind','target_context_fingerprint'},
    'fact_verifications': {'evidence','field_key','verified_at','valid_until','value_fingerprint','target_context_fingerprint'},
}
ROW_FIELDS = {
    'people': (*PERSON_FIELDS,'revision','is_manually_edited','slug'),
    'organisations': (*ORGANISATION_FIELDS,'revision','scan_enabled'),
    'person_history': tuple(k for k in HISTORY_FIELDS if k not in ('migration_key','notes')),
    'coverage_memberships': ('id','company','group_key','status','effective_from','effective_to','revision'),
}
HEALTH_FIELDS=('id','company','url','purpose','usability','last_attempt_at','last_success_at','next_due_at')
RUN_FIELDS=('run_id','cycle','total_companies','succeeded','failed_terminal','needs_reconciliation','pending','stage_completions')

def safe_url(value):
    if not isinstance(value,str) or any(ord(c)<33 for c in value): return ''
    try:
        p=urlsplit(value)
        return value if p.scheme in ('http','https') and p.hostname and not p.username and not p.password else ''
    except ValueError:return ''

def acquire_ui_snapshot(client):
    rows,_=_acquire_collections(client,REQUIRED_FIELDS,VERSION)
    return rows

def _selected(row): return {k:row[k] for k in TARGETS if row.get(k)}

def _fact(table,row,field,data,index,now,unresolved):
    # No base/placeholder dict is built until a fact is actually eligible: at production scale
    # almost every field has no verification data, and always materialising an "unverified, no
    # evidence" object for each of them (previously ~1.3M allocations, ~800MB peak RSS for the
    # full snapshot) is what made this endpoint OOM. Absence from the envelope IS "unverified" --
    # freshness-ui.js's effectiveFactStatus() already treats a missing/undefined fact that way,
    # and every call site already skips rendering when facts[field] is falsy.
    target={next(k for k,v in TARGETS.items() if v==table):row['id']}
    value=row[field]; context=target_context(row)
    eligible=[]
    selector=(next(iter(target)),row['id'],field)
    for v in index['verification_facts'].get(selector,[]):
        if (_selected(v)!=target or v.get('field_key')!=field or v.get('value_fingerprint')!=fingerprint(value)
            or v.get('target_context_fingerprint')!=context or v.get('policy_version')!=freshness.POLICY):continue
        e=index['record_evidence'].get(v.get('evidence'),{});s=index['sources'].get(e.get('source'),{})
        if (_selected(e)!=target or e.get('alias') or e.get('field_path')!=field or e.get('raw_value')!=value
            or e.get('target_context_fingerprint')!=context or e.get('fact_kind')!=v.get('fact_kind')
            or e.get('claim_status')!='supports' or not e.get('quote') or s.get('capture_status')!='fetched'):continue
        try:
            stamp=parse_timestamp(v['verified_at'])
            if stamp>now or stamp!=parse_timestamp(s['fetched_at']) or stamp!=parse_timestamp(e['observed_at']):continue
            # Existing policy validates boundaries; never take arbitrary valid_until as truth.
            if freshness.status([v],target,field,value,now=now,target_record=row,fact_kind=v['fact_kind'])=='unverified':continue
        except (ValueError,KeyError,TypeError):continue
        eligible.append((stamp,v,e,s))
    if not eligible or unresolved or row.get('is_manually_edited'):return None
    latest=max(x[0] for x in eligible);chosen=[x for x in eligible if x[0]==latest]
    # Conflicting kinds cannot assert a current fact.
    kinds={x[1]['fact_kind'] for x in chosen}
    if len(kinds)!=1:return None
    kind=kinds.pop()
    if table=='person_history' and row.get('appointment_status')!='current' and kind=='current':return None
    state=freshness.status([x[1] for x in chosen],target,field,value,now=now,target_record=row,fact_kind=kind)
    base=dict(collection=table,record_id=row['id'],field=field,value=deepcopy(value),status=state,
        verified_at=latest.isoformat(),
        valid_until=(latest+timedelta(days=30)).isoformat() if kind=='current' else '',
        due_at=(latest+timedelta(days=25)).isoformat() if kind=='current' else '',evidence=[])
    seen=set()
    for _,v,e,s in chosen:
        if e['id'] in seen:continue
        seen.add(e['id']);base['evidence'].append(dict(id=e['id'],publisher=s.get('publisher',''),url=safe_url(s.get('url_canonical','')),
            observed_at=e['observed_at'],published_at=s.get('published_at',''),quote=e['quote']))
    return base

def build_ui_projection(data,*,now,operator=False,run_reports=None):
    if not isinstance(data,dict) or set(data)!=set(REQUIRED_FIELDS):raise ValueError('explicit UI collection snapshot required')
    index={}
    for table,rows in data.items():
        if not isinstance(rows,list) or any(not isinstance(r,dict) or not r.get('id') for r in rows):raise ValueError('invalid canonical rows')
        index[table]={r['id']:r for r in rows}
        if len(index[table])!=len(rows):raise ValueError('duplicate canonical ID')
    index['verification_facts']={}
    for v in data['fact_verifications']:
        target=_selected(v)
        if len(target)==1:
            kind,record_id=next(iter(target.items()))
            index['verification_facts'].setdefault((kind,record_id,v.get('field_key')),[]).append(v)
    datasets={}
    for table,fields in ROW_FIELDS.items():
        projected=[]
        for row in sorted(data[table],key=lambda r:r['id']):
            r={k:deepcopy(row[k]) for k in fields if k in row}
            unresolved=table=='person_history' and (row.get('person') not in index['people'] or row.get('company') not in index['organisations'])
            if table=='person_history':
                r['company_relation_status']='resolved' if row.get('company') in index['organisations'] else 'unresolved'
                r['person_relation_status']='resolved' if row.get('person') in index['people'] else 'unresolved'
            candidates=(field for field in r if field in row and field not in ('id','revision','is_manually_edited','slug'))
            r['facts']={field:computed for field in candidates
                for computed in (_fact(table,row,field,data,index,now,unresolved),) if computed is not None}
            redacted={}
            if 'website' in r and safe_url(r['website'])!=r['website']:redacted['website']=''
            if table=='person_history' and row.get('appointment_status') not in ('current','ended','future','uncertain'):
                redacted['appointment_status']='unknown'
            for field,value in redacted.items():
                r[field]=value
                r['facts'][field]=dict(collection=table,record_id=row['id'],field=field,value=value,
                    status='unverified',verified_at='',valid_until='',due_at='',evidence=[])
            if 'website' in r:r['website']=safe_url(r['website'])
            projected.append(r)
        datasets[table]=projected
    datasets['source_health']=[{k:(safe_url(r.get(k,'')) if k=='url' else deepcopy(r.get(k,''))) for k in HEALTH_FIELDS}
        for r in data['source_registry']] if operator else []
    for health in datasets['source_health']:
        if health['usability'] not in ('pending_verification','usable','needs_repair','unsuitable'):health['usability']='unknown'
    operations={'status':'forbidden' if not operator else 'unavailable','runs':[]}
    if operator and run_reports is not None:
        runs=[]
        for source in run_reports:
            r={k:deepcopy(source.get(k)) for k in RUN_FIELDS}
            counts=[r[k] for k in ('total_companies','succeeded','failed_terminal','needs_reconciliation','pending')]
            if any(type(x)is not int or x<0 for x in counts) or sum(counts[1:])!=counts[0]:raise ValueError('invalid run scope counts')
            from .update_run import STAGES
            completions=r['stage_completions']
            if not isinstance(completions,dict) or any(type(v)is not int or not 0<=v<=counts[0] for k,v in completions.items() if k in STAGES):raise ValueError('invalid stage counts')
            r['stage_completions']={k:v for k,v in completions.items() if k in STAGES}
            r['spend']=None # update runner run_report has no canonical currency-qualified cost field.
            runs.append(r)
        operations={'status':'available','runs':runs}
    baseline=fingerprint({k:sorted(v,key=lambda r:r['id']) for k,v in data.items()})
    return dict(version=VERSION,authority=AUTHORITY,baseline_fingerprint=baseline,evaluated_at=now.isoformat(),datasets=datasets,operations=operations)
