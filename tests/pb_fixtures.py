"""Synthetic PocketBase exports for offline tests; never read live database."""
import json
from pathlib import Path
from talent_ingest.pocketbase import save_snapshot

def from_people(directory):
    directory=Path(directory);records=[]
    for path in sorted(directory.glob('*.json')):
        p=json.loads(path.read_text(encoding='utf-8'))
        records.append({**p,'id':path.stem,'slug':path.stem,'honorifics':p.get('name_honorifics',''), 'updated':'2026-09-11 00:00:00.000Z'})
    root=directory.parent/'pb_cache'
    save_snapshot(root,'https://pb.example',{'people':records,'organisations':[
        {'id':'pb_org','org_id':'ORG00417','name':'CIMB','full_name':'CIMB Group Holdings Berhad','website':'https://www.cimb.com','leadership_url':''}], 'deletions':[]})
    return root/'latest.json'
