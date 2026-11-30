"""Publish derived report caches only; this module cannot upsert people/organisations."""
import json
from pathlib import Path
from .pocketbase import Client, COLLECTIONS, checksum
from .artifacts import atomic_json

KEYS=('relationships_graph','succession','pathways','leader_moves')


def write_dataset(path,payload,source_report):
    meta=source_report['_cache']
    if meta.get('authority')!='pocketbase':raise ValueError('PocketBase report source required')
    body=dict(payload);body['_cache']={**meta,'kind':'derived_report_cache','payload_sha256':checksum(payload)}
    atomic_json(path,body)


def dataset_files(root):
    """The fixed report files plus the per-person network shards (key = file stem)."""
    cache=Path(root)/'var'/'report_cache'
    files=[(key,cache/(key+'.json')) for key in KEYS]
    shard_dir=cache/'relationships_ego'
    if shard_dir.is_dir():
        files+=[(path.stem,path) for path in sorted(shard_dir.glob('relationships_ego_*.json'))]
    return files


def publish(root,client=None):
    datasets={};root=Path(root)
    for key,path in dataset_files(root):
        payload=json.loads(path.read_text(encoding='utf-8'))
        meta=payload.get('_cache',{})
        body={k:v for k,v in payload.items() if k!='_cache'}
        if meta.get('authority')!='pocketbase' or meta.get('kind')!='derived_report_cache' or meta.get('payload_sha256')!=checksum(body):
            raise ValueError('unverified derived cache: '+key)
        datasets[key]=payload
    client=client or Client.from_env()
    collections={name:client.list_records(name) for name in COLLECTIONS}
    expected=checksum(collections)
    for name in COLLECTIONS:
        if checksum(client.list_records(name))!=checksum(collections[name]):raise ValueError('PocketBase changed during cache publication check')
    if any(p['_cache'].get('records_sha256')!=expected or p['_cache'].get('source_url','').rstrip('/')!=client.url for p in datasets.values()):
        raise ValueError('report source no longer matches PocketBase; rebuild all caches')
    existing=client.get_json('/api/collections/site_datasets/records',{'perPage':500,'fields':'id,key'})
    if existing.get('totalPages',1)>1:raise ValueError('unexpected site_datasets pagination')
    by_key={}
    for record in existing['items']:
        if record.get('key') in by_key:raise ValueError('duplicate site dataset key')
        by_key[record.get('key')]=record['id']
    import requests
    for key,payload in datasets.items():
        path=client.url+'/api/collections/site_datasets/records'
        kwargs={'headers':{'Authorization':'Bearer '+client.token},'json':{'key':key,'payload':payload},'timeout':60,'allow_redirects':False}
        response=requests.patch(path+'/'+by_key[key],**kwargs) if key in by_key else requests.post(path,**kwargs)
        if response.status_code not in (200,201):raise RuntimeError('derived cache publish failed: '+key+' HTTP '+str(response.status_code))
    shards=sum(key.startswith('relationships_ego_') for key in datasets)
    return {'published':[k for k in datasets if not k.startswith('relationships_ego_')]+([f'relationships_ego x{shards}'] if shards else []),
            'canonical_records_written':0}
