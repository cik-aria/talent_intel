"""PocketBase is authoritative. JSON snapshots are read-only, replaceable caches."""
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import os
import re
from pathlib import Path
from uuid import uuid4
from .artifacts import atomic_json, parse_timestamp, utc_now, validate_url

ROOT=Path(__file__).resolve().parents[1]
CACHE_ROOT=ROOT/'var'/'pb_cache'
COLLECTIONS=('people','organisations','deletions')


def checksum(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode('utf-8')).hexdigest()


class Client:
    def __init__(self,url,token=None):
        validate_url(url);self.url=url.rstrip('/');self.token=token
    @classmethod
    def from_env(cls):
        from dotenv import load_dotenv
        load_dotenv(ROOT/'.env',override=False)
        url=os.getenv('POCKETBASE_URL','')
        if not url:raise ValueError('POCKETBASE_URL is required; no local-file fallback')
        client=cls(url)
        import requests
        email=os.getenv('PB_ADMIN_EMAIL');password=os.getenv('PB_ADMIN_PASSWORD')
        if not email or not password:raise ValueError('PocketBase credentials are required')
        for endpoint in ('/api/collections/_superusers/auth-with-password','/api/admins/auth-with-password'):
            response=requests.post(client.url+endpoint,json={'identity':email,'password':password},timeout=20,allow_redirects=False)
            if response.status_code==200:
                client.token=response.json()['token'];return client
            if response.status_code not in (404,405):break
        raise RuntimeError('PocketBase authentication failed; no local-file fallback')
    def get_json(self,path,params):
        import requests
        response=requests.get(self.url+path,params=params,headers={'Authorization':'Bearer '+self.token},timeout=45,allow_redirects=False)
        if response.status_code!=200:raise RuntimeError('PocketBase read failed: HTTP '+str(response.status_code))
        return response.json()
    def list_records(self,collection):
        if collection not in COLLECTIONS:raise ValueError('unsupported snapshot collection')
        records=[];seen=set();page=1;total=None
        while True:
            data=self.get_json('/api/collections/'+collection+'/records',{'page':page,'perPage':500,'sort':'id'})
            if not isinstance(data,dict) or data.get('page')!=page or not isinstance(data.get('items'),list):raise ValueError('invalid PB page')
            if total is None:total=data['totalItems']
            if data['totalItems']!=total:raise ValueError('PocketBase changed during pagination; retry')
            for record in data['items']:
                if not isinstance(record,dict) or not record.get('id') or record['id'] in seen:raise ValueError('invalid/duplicate PB record')
                seen.add(record['id']);records.append(record)
            if page>=data['totalPages']:break
            if not data['items']:raise ValueError('incomplete PocketBase page')
            page+=1
        if len(records)!=total:raise ValueError('incomplete PocketBase collection')
        return records


def save_snapshot(root,url,collections):
    validate_url(url)
    if set(collections)!=set(COLLECTIONS):raise ValueError('incomplete PB snapshot')
    for name,records in collections.items():
        if not isinstance(records,list) or any(not isinstance(r,dict) or not r.get('id') for r in records):raise ValueError('invalid PB collection')
        if len({r['id'] for r in records})!=len(records):raise ValueError('duplicate PB IDs')
    if not collections['people']:raise ValueError('empty people snapshot requires investigation; cache preserved')
    payload={'schema_version':1,'kind':'pb_snapshot','authority':'pocketbase','source_url':url,
             'fetched_at':utc_now(),'collections':collections}
    payload['sha256']=checksum(payload)
    root=Path(root);path=root/uuid4().hex/'snapshot.json'
    atomic_json(path,payload)
    atomic_json(root/'latest.json',{'snapshot_path':str(path.resolve()),'sha256':payload['sha256']})
    return path.resolve()


def refresh(root=CACHE_ROOT,client=None):
    client=client or Client.from_env()
    collections={name:client.list_records(name) for name in COLLECTIONS}
    # A second read detects records edited/added/deleted during the first pass.
    for name in COLLECTIONS:
        if checksum(collections[name])!=checksum(client.list_records(name)):
            raise ValueError('PocketBase changed during snapshot; retry without replacing cache')
    return save_snapshot(root,client.url,collections)


def load_snapshot(path,max_age_hours=24):
    path=Path(path).resolve();data=json.loads(path.read_text(encoding='utf-8'))
    if path.name=='latest.json':
        target=Path(data['snapshot_path']).resolve()
        if not target.is_relative_to(path.parent):raise ValueError('cache pointer escapes cache root')
        loaded=load_snapshot(target,max_age_hours)
        if loaded['sha256']!=data['sha256']:raise ValueError('cache pointer checksum mismatch')
        return loaded
    if data.get('schema_version')!=1 or data.get('kind')!='pb_snapshot' or data.get('authority')!='pocketbase':raise ValueError('PocketBase snapshot required; legacy JSON is not authoritative')
    content={k:v for k,v in data.items() if k!='sha256'}
    if checksum(content)!=data.get('sha256'):raise ValueError('PB cache modified; refresh from database')
    stamp=parse_timestamp(data['fetched_at']);now=datetime.now(timezone.utc)
    if now-stamp>timedelta(hours=max_age_hours) or stamp>now+timedelta(minutes=5):raise ValueError('PB cache stale; refresh from database')
    return data


def resolve_snapshot_path(path):
    path=Path(path).resolve()
    if path.name=='latest.json':
        pointer=json.loads(path.read_text(encoding='utf-8'))
        target=Path(pointer['snapshot_path']).resolve()
        if not target.is_relative_to(path.parent):raise ValueError('cache pointer escapes root')
        if load_snapshot(target)['sha256']!=pointer['sha256']:raise ValueError('cache pointer hash mismatch')
        return target
    return path


def people_by_id(snapshot):
    deleted={r['slug'] for r in snapshot['collections']['deletions'] if r.get('slug')}
    result={}
    for row in snapshot['collections']['people']:
        if row.get('slug') in deleted:continue
        person=dict(row)
        # Compatibility alias only; the persisted payload remains the raw PB record.
        person['name_honorifics']=row.get('honorifics','')
        result[row['id']]=person
    return result


def organisation_names(records):
    """org_id -> display name for reports. Some records carry only "Malaysia" as the short
    name (e.g. "Nestle (Malaysia) Berhad"); those fall back to the full name."""
    names={}
    for r in records:
        name=(r.get('name') or '').strip()
        if not name or name.casefold()=='malaysia':name=(r.get('full_name') or name).strip()
        if r.get('org_id') and name:names[r['org_id']]=name
    return names


def completed_age_from_dob(value, as_of):
    """Completed age from an explicit date only; partial or inferred dates stay unknown."""
    if not isinstance(value, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
        return None
    try:
        born = date.fromisoformat(value)
    except ValueError:
        return None
    if born > as_of:
        return None
    return as_of.year - born.year - ((as_of.month, as_of.day) < (born.month, born.day))


def report_data(snapshot, as_of=None):
    # Malaysia's current calendar day, independent of the VPS timezone.
    as_of = as_of or datetime.now(timezone(timedelta(hours=8))).date()
    people=[]
    for record in people_by_id(snapshot).values():
        person={k:v for k,v in record.items() if k not in ('collectionId','collectionName','name_honorifics')}
        exact_age = completed_age_from_dob(person.get('date_of_birth'), as_of)
        if exact_age is not None:
            # Report-only projection: keep the raw snapshot and evidence unchanged.
            # Downstream builders must not bring this already-current age forward again.
            person['estimated_age'] = exact_age
            person['age_valid_year'] = as_of.year
        person['_pid']=person.get('slug') or person['id']
        people.append(person)
    people.sort(key=lambda p:p.get('full_name','').casefold())
    def avg(field):
        values=[p[field] for p in people if type(p.get(field)) in (int,float) and p[field]>0]
        return round(sum(values)/len(values),1) if values else 0
    return {'_cache':{'kind':'report_cache','authority':'pocketbase','generated_at':utc_now(),
                      'records_sha256':checksum(snapshot['collections']),'snapshot_sha256':snapshot['sha256'],'source_url':snapshot['source_url'],
                      'source_fetched_at':snapshot['fetched_at'],'people_sha256':checksum(people)},
            'stats':{'total':len(people),'avg_years_experience':avg('years_total_experience'),'avg_age':avg('estimated_age')},
            'organisations':organisation_names(snapshot['collections'].get('organisations',[])),
            'people':people}


def load_report(path):
    data=json.loads(Path(path).read_text(encoding='utf-8'));meta=data.get('_cache',{})
    if meta.get('authority')!='pocketbase' or meta.get('kind')!='report_cache' or meta.get('people_sha256')!=checksum(data.get('people')):
        raise ValueError('Regenerate report cache from PocketBase; legacy/local JSON cannot be used')
    return data
