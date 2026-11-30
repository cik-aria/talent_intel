"""Explicit reviewer attestations; no database writes or automatic role approvals."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
from uuid import uuid4
from .artifacts import atomic_json, parse_timestamp, utc_now, validate_url
from .identity import normalize, review


def digest(data):
    return hashlib.sha256(data).hexdigest()


def proposal_id(proposal):
    return digest(json.dumps(proposal,sort_keys=True,ensure_ascii=False).encode('utf-8'))


def validated_review(path):
    raw=Path(path).read_bytes();saved=json.loads(raw)
    if not isinstance(saved,dict):raise ValueError('review must be an object')
    if saved.get('authority')!='pocketbase':raise ValueError('legacy file-based review invalid; regenerate from PocketBase')
    fresh=review(saved['extraction_path'],saved['pb_snapshot'],dry_run=True)
    for key in ('authority','pb_url','pb_snapshot_sha256','org_id','company','observed_at','extraction_sha256','baseline','proposals','not_observed'):
        if saved.get(key)!=fresh[key]:raise ValueError('review/baseline changed; regenerate review: '+key)
    return saved,digest(raw)


def make_template(path):
    saved,sha=validated_review(path)
    return {'schema_version':1,'review_path':str(Path(path).resolve()),'review_sha256':sha,'reviewer':'',
            'decisions':[{'proposal_id':proposal_id(p),'source_display_name':p['source_row']['source_display_name'],
                          'section':p['source_row']['section'],'disposition':'pending','person_ref':None,
                          'rationale':'','evidence_urls':[]} for p in saved['proposals']],
            'checks':{'status':{'status':'pending','checked_at':'','note':'','evidence_urls':[]},
                      'news':{'status':'pending','artifact_path':'','artifact_sha256':'','query':'','note':''}}}


def fresh_timestamp(value):
    stamp=parse_timestamp(value);now=datetime.now(timezone.utc)
    if stamp>now+timedelta(minutes=5) or now-stamp>timedelta(hours=24):
        raise ValueError('check timestamp is stale or in the future')


def required_text(value,label):
    if not isinstance(value,str) or not value.strip():raise ValueError(label+' is required')


def citations(value):
    if not isinstance(value,list) or not value:raise ValueError('evidence URLs required')
    for url in value:
        if not isinstance(url,str):raise ValueError('invalid evidence URL')
        validate_url(url)


def record(input_path, *, dry_run=False, live_check=False):
    input_raw=Path(input_path).read_bytes();spec=json.loads(input_raw)
    if not isinstance(spec,dict):raise ValueError('decision input must be an object')
    if spec.get('schema_version')!=1:raise ValueError('unsupported decision schema')
    saved,review_sha=validated_review(spec['review_path'])
    if spec.get('review_sha256')!=review_sha:raise ValueError('review hash changed')
    proposals={proposal_id(p):p for p in saved['proposals']}
    decisions=spec.get('decisions')
    if not isinstance(decisions,list) or any(not isinstance(d,dict) for d in decisions):
        raise ValueError('decisions must be a list')
    ids=[d.get('proposal_id') for d in decisions]
    if len(ids)!=len(proposals) or len(set(ids))!=len(ids) or set(ids)!=set(proposals):
        raise ValueError('every proposal requires exactly one decision')
    refs={p['person_ref'] for p in saved['baseline']}
    aliases={};complete=True;has_action=False
    for decision in decisions:
        proposal=proposals[decision['proposal_id']];row=proposal['source_row']
        if decision.get('source_display_name')!=row['source_display_name'] or decision.get('section')!=row['section']:
            raise ValueError('decision source label changed')
        disposition=decision.get('disposition')
        if disposition not in ('pending','defer','reject','confirm_identity'):raise ValueError('invalid disposition')
        if disposition=='pending':complete=False;continue
        has_action=True
        required_text(decision.get('rationale'),'decision rationale')
        if disposition=='defer':complete=False
        if disposition!='confirm_identity':continue
        ref=decision.get('person_ref')
        if ref not in refs:raise ValueError('confirmation must name an existing baseline person')
        citations(decision.get('evidence_urls'))
        key=normalize(row['source_display_name'])
        if key in aliases and aliases[key]['person_ref']!=ref:raise ValueError('conflicting alias confirmations across sections')
        if key not in aliases:
            aliases[key]={'org_id':saved['org_id'],'source_display_name':row['source_display_name'],
                          'person_ref':ref,'evidence_urls':[],'proposal_ids':[]}
        aliases[key]['proposal_ids'].append(decision['proposal_id'])
        aliases[key]['evidence_urls']=sorted(set(aliases[key]['evidence_urls']+decision['evidence_urls']))
    checks=spec.get('checks',{})
    if not isinstance(checks,dict):raise ValueError('checks must be an object')
    news_evidence=None
    for kind in ('status','news'):
        check=checks.get(kind,{})
        if not isinstance(check,dict):raise ValueError(kind+' check must be an object')
        if check.get('status') not in ('pending','completed'):raise ValueError('invalid '+kind+' check status')
        if check['status']=='pending':complete=False;continue
        has_action=True;required_text(check.get('note'),kind+' review note')
        if kind=='status':
            citations(check.get('evidence_urls'));fresh_timestamp(check.get('checked_at'))
        else:
            required_text(check.get('artifact_path'),'news artifact')
            raw=Path(check['artifact_path']).read_bytes()
            if digest(raw)!=check.get('artifact_sha256'):raise ValueError('news artifact hash mismatch')
            news=json.loads(raw)
            if not isinstance(news,dict):raise ValueError('news artifact must be an object')
            if (news.get('status') not in ('success_empty','success_with_results') or news.get('errors') != []
                    or not isinstance(news.get('completed_languages'),list)
                    or sorted(news['completed_languages'])!=['en','ms']
                    or type(news.get('window_days')) is not int or news['window_days']<180
                    or not isinstance(news.get('items'),list)):
                raise ValueError('news sweep is incomplete or failed')
            if (news['status']=='success_empty') != (len(news['items'])==0):raise ValueError('news result status contradicts items')
            required_text(check.get('query'),'news query')
            if news.get('query')!=check['query']:raise ValueError('news query mismatch')
            fresh_timestamp(news.get('checked_at'))
            checked_date=parse_timestamp(news['checked_at']).date()
            for item in news['items']:
                if not isinstance(item,dict):raise ValueError('invalid news item')
                required_text(item.get('title'),'news title')
                required_text(item.get('date'),'news date')
                citations([item.get('link')])
                if item.get('lang') not in ('en','ms'):raise ValueError('invalid news item language')
                try:published=datetime.strptime(item['date'],'%Y-%m-%d').date()
                except ValueError as exc:raise ValueError('invalid news item date') from exc
                if not checked_date-timedelta(days=news['window_days'])<=published<=checked_date:
                    raise ValueError('news item outside declared date window')
            news_evidence={'sha256':digest(raw),'artifact':news}
    if has_action:required_text(spec.get('reviewer'),'reviewer')
    if live_check:
        from .pocketbase import refresh, Client
        client=Client.from_env()
        if client.url!=saved['pb_url'].rstrip('/'):raise ValueError('PocketBase instance mismatch')
        current=review(saved['extraction_path'],refresh(client=client),dry_run=True)
        if any(current[k]!=saved[k] for k in ('baseline','proposals','not_observed')):
            raise ValueError('live PocketBase baseline changed; regenerate review')
    result={'schema_version':1,'status':('ready_for_role_review' if live_check else 'pending_live_recheck') if complete else 'pending_review',
            'authority':'pocketbase','pb_recheck':'passed' if live_check else 'not_performed',
            'created_at':utc_now(),'reviewer':spec.get('reviewer',''),'org_id':saved['org_id'],
            'review_path':str(Path(spec['review_path']).resolve()),'review_sha256':review_sha,
            'input_sha256':digest(input_raw),'decisions':decisions,'checks':checks,
            'confirmed_aliases':list(aliases.values()),'news_evidence':news_evidence,
            'role_approval':'pending','database_update':'not_applied','provider_calls':0,
            'mode':'dry_run' if dry_run else 'record'}
    if not dry_run:
        # Store separately from both the review and any canonical person/alias registry.
        path=Path(spec['review_path']).resolve().parent/'decisions'/uuid4().hex/'decision.json'
        result['decision_path']=str(path);atomic_json(path,result)
    return result
