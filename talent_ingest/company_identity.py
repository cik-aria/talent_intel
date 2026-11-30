"""Join primary directory and legal identity evidence without rewriting either source."""
from copy import deepcopy
from talent_ingest.artifacts import parse_timestamp
from talent_ingest.identity import normalize


def enrich_identity(registry,analysis,row,source_id,adapters,*,now):
    if not source_id:return row
    link=row.get('identity_link')
    if not link:raise ValueError('directory has no certified company link')
    a,b=link['quote_start'],link['quote_end']
    if type(a)is not int or type(b)is not int or not 0<=a<b<=len(analysis['content']) or analysis['content'][a:b]!=link['quote']:raise ValueError('company link evidence mismatch')
    source=registry.get('sources',source_id);endpoint=registry.get('source_registry',source['registry'])
    if endpoint['purpose']!='company_identity' or endpoint['authority_class']!='primary' or endpoint.get('usability') in ('needs_repair','unsuitable'):raise ValueError('ineligible legal identity source')
    if endpoint['url']!=link['url'] or endpoint['company']!=analysis['endpoint']['company']:raise ValueError('legal source not bound to directory company link')
    original,content=registry._capture(endpoint,registry.root/source['manifest_key'],now)
    for key,value in original.items():
        if key=='fetched_at' and parse_timestamp(value)==parse_timestamp(source[key]):continue
        if source.get(key)!=value:raise ValueError('legal capture binding changed')
    adapter=adapters.get(endpoint['adapter_version'])
    if adapter is None:raise ValueError('legal identity adapter not certified')
    legal=adapter(endpoint,source,content)
    required={'name_raw','registration_number','jurisdiction','quote','quote_start','quote_end'}
    if not isinstance(legal,dict) or set(legal)!=required:raise ValueError('invalid legal identity result')
    if any(not isinstance(legal[k],str) or not legal[k].strip() for k in ('name_raw','registration_number','jurisdiction','quote')):raise ValueError('missing legal identity fact')
    if normalize(legal['name_raw'])!=normalize(row['name_raw']):raise ValueError('directory and legal identity names differ')
    for key in ('registration_number','jurisdiction'):
        if row.get(key) and row[key]!=legal[key]:raise ValueError('conflicting legal identity fact')
    a,b=legal['quote_start'],legal['quote_end']
    if type(a)is not int or type(b)is not int or not 0<=a<b<=len(content) or content[a:b]!=legal['quote']:raise ValueError('legal quote mismatch')
    result=deepcopy(row)
    result.update(registration_number=legal['registration_number'],jurisdiction=legal['jurisdiction'])
    result['_legal']={'source':source,'endpoint':endpoint,'content':content,'proof':{'source':source_id,**{k:legal[k] for k in ('quote','quote_start','quote_end')}}}
    return result
