"""Strict PocketBase reader. Local profile JSON is ETL/archive, never a fallback."""
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:sys.path.insert(0,str(ROOT))
from talent_ingest.pocketbase import Client, people_by_id


def fetch_all_people(pb_url=None, token=None, prefer_pb=True, include_deleted=False):
    if not prefer_pb:raise ValueError('Local profile JSON is not authoritative; use a PocketBase snapshot')
    client=Client(pb_url,token) if pb_url and token else Client.from_env()
    if pb_url and client.url!=pb_url.rstrip('/'):raise ValueError('PocketBase URL mismatch')
    records=client.list_records('people')
    deleted=[] if include_deleted else client.list_records('deletions')
    people=people_by_id({'collections':{'people':records,'deletions':deleted}})
    result={}
    for person in people.values():
        slug=person.get('slug') or person['id']
        if slug in result:raise ValueError('Duplicate PocketBase slug; resolve in database')
        person['_pid']=slug;result[slug]=person
    return result


def load_people_from_json(*args,**kwargs):
    raise RuntimeError('Disabled: people/*.json is not a database. Refresh cache from PocketBase.')
