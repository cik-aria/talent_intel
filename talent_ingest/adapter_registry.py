"""Certified, positive-only roster observations for the relational rehearsal writer.

No dates are inferred from fetch time. BNM ordinal anchors are never identity keys.
Absent rows never cause updates, departures or deletions. No production dispatch.
"""
import json
import hashlib
import re
from copy import deepcopy
from .artifacts import load_snapshot, parse_timestamp
from .cimb import PAGE, discover_endpoint, select_rows
from .source_registry import fingerprint

VERSIONS = {'cimb-roster-v2:v1': 'ORG00417', 'bnm-roster-v2:v1': 'ORG00300'}
FIELDS = ['full_name','person','company','role_title','role_title_raw','role_category','appointment_status']


def extract_roster(version, org_id, url, content, pages):
    if VERSIONS.get(version) != org_id:
        raise ValueError('unsupported roster or company')
    result = []
    if version == 'cimb-roster-v2:v1':
        declarations = [p for p in pages if p['url'] == PAGE]
        if len(declarations) != 1 or discover_endpoint(declarations[0]['content']) != url:
            raise ValueError('CIMB feed must be declared by captured official root')
        rows = select_rows(json.loads(content))
        decoder = json.JSONDecoder()
        objects = []
        for match in re.finditer(r'\{', content):
            try:
                value, end = decoder.raw_decode(content, match.start())
                if isinstance(value, dict):objects.append((value, match.start(), end))
            except ValueError:pass
        for row in rows:
            matches = [(a,b) for obj,a,b in objects if obj.get('title','').strip() == row['full_name']
                       and obj.get('label','').strip() == row['position'] and obj.get('path') == row['profile_url']]
            if len(matches) != 1:raise ValueError('ambiguous CIMB raw row quote')
            a,b = matches[0]
            result.append(dict(name_raw=row['full_name'], role_title=row['position'],
                role_category=row['section'],profile_url=row['profile_url'],quote=content[a:b],quote_start=a,quote_end=b))
    else:
        from .certified_bnm import URL
        from .local_rosters import bnm_rows
        if url != URL:raise ValueError('wrong BNM URL')
        markers=('## BOD intro','### Board Members','## BOD details')
        if any(content.splitlines().count(m)!=1 for m in markers):raise ValueError('BNM section changed')
        a,b,c=[content.index(m) for m in markers]
        if not a<b<c or not re.search(r'^Board of Directors\s*$',content[a:b],re.M) or 'Central Bank of Malaysia Act 2009' not in content[a:b]:
            raise ValueError('BNM company section not certified')
        section=content[b+len(markers[1]):c]
        if re.search(r'^\s*#{1,6}\s',section,re.M):raise ValueError('unexpected BNM subsection')
        rows,issues=bnm_rows({'manifest':'','pages':[dict(url=url,content=content,fetched_at='',sha256='')]})
        if issues or not rows:raise ValueError('unsupported BNM rows')
        remainder=section
        for row in rows:
            quote=row['evidence']['quote']
            if content.count(quote)!=1:raise ValueError('ambiguous BNM row')
            start=content.index(quote);remainder=remainder.replace(quote,'',1)
            result.append(dict(name_raw=row['source_display_name'],role_title=row['source_position'],
                role_category='board',profile_url='',quote=quote,quote_start=start,quote_end=start+len(quote)))
        for line in remainder.splitlines():
            line=line.strip()
            if line and not (line.startswith('[![') and re.search(r'\]\(https://www\.bnm\.gov\.my/governance/bod#bod[0-9]+\)$',line)):
                raise ValueError('unparsed BNM section content')
    if len({(r['name_raw'],r['role_title'],r['role_category']) for r in result})!=len(result):raise ValueError('duplicate roster subject')
    return result


class CertifiedRoster:
    def __init__(self, registry, source_id, *, now):
        self.registry,self.source_id,self.now=registry,source_id,now
        self.source=registry.get('sources',source_id)
        self.endpoint=registry.get('source_registry',self.source['registry'])
        self.company=registry.get('organisations',self.endpoint['company'])
        if self.endpoint['purpose']!='leadership_roster' or self.endpoint['authority_class']!='primary':
            raise ValueError('ineligible roster endpoint')
        self.rows=self._replay()
        from .entity_resolution import EntityResolver
        self.resolver=EntityResolver(registry,observers={self.endpoint['adapter_version']:self.observe})

    def _replay(self):
        endpoint=self.registry.get('source_registry',self.source['registry'])
        if endpoint!=self.endpoint or endpoint.get('usability') in ('needs_repair','unsuitable'):
            raise ValueError('roster endpoint changed or unusable')
        original,content=self.registry._capture(endpoint,self.registry.root/self.source['manifest_key'],self.now)
        for k,v in original.items():
            if k=='fetched_at' and parse_timestamp(v)==parse_timestamp(self.source[k]):continue
            if self.source.get(k)!=v:raise ValueError('roster capture changed')
        if self.registry.get('organisations',endpoint['company'])!=self.company:
            raise ValueError('company baseline changed')
        bundle=load_snapshot(self.registry.root/self.source['manifest_key'],now=self.now)
        return extract_roster(endpoint['adapter_version'],self.company['org_id'],endpoint['url'],content,bundle['pages'])

    def ref(self,row):
        return dict(source=self.source_id,**{k:row[k] for k in ('quote','quote_start','quote_end')})

    def observation(self,row):
        return dict(entity_type='person',name_raw=row['name_raw'],context_company=self.company['id'],
                    role_title=row['role_title'],registration_number='',jurisdiction='',profile_url=row['profile_url'],evidence=[self.ref(row)])

    def observe(self,endpoint,source,content,observation):
        return (endpoint['id']==self.endpoint['id'] and source['id']==self.source_id
                and any(observation==self.observation(r) for r in self._replay()))

    def certify(self,endpoint,source,content,operation,proof):
        if endpoint['id']!=self.endpoint['id'] or source['id']!=self.source_id:return False
        rows=[r for r in self._replay() if all(proof.get(k)==v for k,v in self.ref(r).items())]
        if len(rows)!=1:return False
        row=rows[0];fields=operation['fields'];kind=operation['operation']
        if kind=='create_person':return fields=={'full_name':row['name_raw']} and not operation['target']
        if kind!='create_history' or operation['target']:return False
        decision=self.resolver.resolve(self.observation(row),now=self.now)
        if decision['outcome']!='matched':return False
        expected=dict(person=decision['selected_id'],company=self.company['id'],role_title=row['role_title'],
                      role_title_raw=row['role_title'],role_category=row['role_category'],appointment_status='current')
        if fields!=expected:return False
        # A current listing proves current role, not tenure dates or replacement of another episode.
        histories=self.registry.client.records('person_history')
        return not any(h.get('person')==expected['person'] and h.get('company')==expected['company'] for h in histories)

    def _transaction_support(self, evidence, history):
        """Replay transactional evidence via its sealed plan/audit, not source_adapter_replay keys."""
        from .source_registry import path_for
        try:
            field=evidence['field_path']
            key,separator,tail=evidence['dedup_key'].partition(':')
            if (evidence.get('fact_kind')!='current' or evidence.get('extraction_method')!='transactional_verified_seal'
                    or evidence.get('extraction_version')!='entity-apply:v1' or separator!=':' or tail!=field
                    or not re.fullmatch('[a-f0-9]{32}',key)
                    or any(evidence.get(k) for k in ('person','company','risk','membership','alias'))
                    or parse_timestamp(evidence['observed_at'])!=parse_timestamp(self.source['fetched_at'])):
                return False
            audit=self.registry.client.request('GET',path_for('entity_apply_audit',hashlib.sha256(key.encode()).hexdigest()[:15]),allow_missing=True)
            if not audit or audit['operation_key']!=key:return False
            plan=self.registry.get('entity_write_plans',audit['plan_id']);raw=plan['payload_json']
            if hashlib.sha256(raw.encode()).hexdigest()!=audit['payload_hash'] or plan['payload_hash']!=audit['payload_hash']:return False
            payload=json.loads(raw);result=json.loads(audit['result_json'])
            if (payload['operation_key']!=key or payload['actor']!=audit['actor']
                    or result['target_id']!=history['id'] or result['collection']!='person_history'
                    or result['outcome']!='applied' or result['operation_key']!=key
                    or result['plan_id']!=plan['id'] or result['revision']!=history['revision']):return False
            proofs=[p for p in payload['proofs'] if p['field']==field]
            if len(proofs)!=1:return False
            proof=proofs[0]
            return (proof['value']==evidence['raw_value'] and proof['value_fingerprint']==fingerprint(evidence['raw_value'])
                    and all(proof[k]==evidence[k] for k in ('source','quote','quote_start','quote_end'))
                    and proof['source_metadata']['content_sha256']==self.source['content_sha256']
                    and proof['source_metadata']['registry_fingerprint']==self.source['registry_fingerprint'])
        except (ValueError,KeyError,TypeError):
            return False

    def apply_row(self,row,dispatcher,*,actor):
        if row not in self._replay():raise ValueError('row not source certified')
        from .person_updates import plan_person
        from .proposal_orchestration import stage_person_proposal,dispatch_payload,operation_key
        from .entity_apply import stage_operation,CONTRACT
        observation=self.observation(row)
        proposal=plan_person(self.resolver,observation,{'full_name':row['name_raw']},{'full_name':self.ref(row)},now=self.now)
        certifiers={self.endpoint['adapter_version']:self.certify}
        if proposal['outcome']=='held':return proposal
        if proposal['outcome']=='proposed':
            plan=stage_person_proposal(self.registry,self.resolver,proposal,actor=actor,now=self.now,certifiers=certifiers)
            result=dispatcher.dispatch(dispatch_payload(plan))
            if result.get('outcome') not in ('applied','already_applied'):return result
            person=result['target_id']
        else:person=proposal['person_id']
        histories=[h for h in self.registry.client.records('person_history') if h.get('person')==person and h.get('company')==self.company['id']]
        if histories:
            if len(histories)==1:
                history=histories[0]
                expected=dict(person=person,company=self.company['id'],role_title=row['role_title'],role_title_raw=row['role_title'],role_category=row['role_category'],appointment_status='current')
                evidence=self.registry.client.records('record_evidence')
                supported=all(any(e.get('history')==history['id'] and e.get('source')==self.source_id
                    and e.get('field_path')==key and e.get('raw_value')==value and e.get('claim_status')=='supports'
                    and self._transaction_support(e,history)
                    and all(e.get(k)==v for k,v in self.ref(row).items() if k!='source') for e in evidence) for key,value in expected.items())
                if (all(history.get(k)==v for k,v in expected.items()) and not history.get('is_manually_edited')
                        and history.get('verification_status')=='verified' and supported):
                    return dict(outcome='existing',person=person,history=history['id'])
            return dict(outcome='held',reason='roster_cannot_resolve_episode_or_departure',person=person)
        fields=dict(person=person,company=self.company['id'],role_title=row['role_title'],role_title_raw=row['role_title'],
                    role_category=row['role_category'],appointment_status='current')
        op=dict(version=CONTRACT['version'],operation='create_history',target='',expected_revision=0,fields=fields)
        plan=stage_operation(self.registry,op,{k:self.ref(row) for k in fields},actor=actor,operation_key=operation_key(op),now=self.now,certifiers=certifiers)
        result=dispatcher.dispatch(dispatch_payload(plan))
        return {**result,'person':person}
