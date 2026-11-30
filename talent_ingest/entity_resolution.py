"""Evidence-bound identity decisions in shadow PocketBase; never creates/merges masters."""
from copy import deepcopy
import json
from pathlib import Path
import re
from talent_ingest.identity import normalize
from talent_ingest.artifacts import parse_timestamp
from talent_ingest.source_registry import fingerprint, path_for

TABLES=('organisations','people','person_history','entity_aliases')
FIELDS={'entity_type','name_raw','context_company','role_title','registration_number','jurisdiction','profile_url','evidence'}


def load_policy():
    return json.loads((Path(__file__).resolve().parents[1]/'config/identity_match_policy.json').read_text(encoding='utf-8-sig'))


def name_key(value, policy):
    key=normalize(value)
    prefixes=sorted((normalize(p) for p in policy['honorifics']),key=len,reverse=True)
    while True:
        prefix=next((p for p in prefixes if key.startswith(p+' ')),None)
        if prefix is None:return key
        key=key[len(prefix)+1:]


class EntityResolver:
    def __init__(self, registry, *, observers=None, policy=None):
        self.registry=registry
        self.client=registry.client
        self.client.assert_sandbox()
        self.observers=dict(observers or {})
        self.policy=deepcopy(policy or load_policy())

    def _observation(self, observation, now):
        if not isinstance(observation,dict) or set(observation)!=FIELDS:raise ValueError('invalid identity observation')
        if observation['entity_type'] not in ('company','person'):raise ValueError('invalid entity type')
        for key in FIELDS-{'evidence'}:
            if not isinstance(observation[key],str) or len(observation[key])>2048:raise ValueError('invalid observation text')
        if not name_key(observation['name_raw'],self.policy):raise ValueError('missing name')
        if observation['entity_type']=='person' and not observation['context_company']:raise ValueError('resolve company first')
        if observation['context_company']:self.registry.get('organisations',observation['context_company'])
        evidence=observation['evidence']
        if not isinstance(evidence,list) or not 1<=len(evidence)<=self.policy['max_evidence']:raise ValueError('bounded evidence required')
        bindings=[]
        for ref in evidence:
            if not isinstance(ref,dict) or set(ref)!={'source','quote','quote_start','quote_end'}:raise ValueError('invalid citation')
            source=self.registry.get('sources',ref['source'])
            if source.get('source_kind')!='web_capture':raise ValueError('live captured evidence required')
            endpoint=self.registry.get('source_registry',source['registry'])
            if endpoint.get('usability') in ('needs_repair','unsuitable') or endpoint['authority_class']!='primary':raise ValueError('ineligible identity source')
            recreated,content=self.registry._capture(endpoint,self.registry.root/source['manifest_key'],now)
            for key,value in recreated.items():
                actual=source.get(key)
                if key=='fetched_at' and actual and parse_timestamp(actual)==parse_timestamp(value):continue
                if actual!=value:raise ValueError('source binding mismatch')
            start,end,quote=ref['quote_start'],ref['quote_end'],ref['quote']
            if (type(start)is not int or type(end)is not int or not isinstance(quote,str) or
                not 0<=start<end<=len(content) or end-start>self.policy['max_quote_chars'] or content[start:end]!=quote):raise ValueError('invalid citation offsets')
            adapter=self.observers.get(endpoint['adapter_version'])
            if adapter is None or adapter(endpoint,source,content,deepcopy(observation)) is not True:
                raise ValueError('identity observation not source-certified')
            bindings.append({'source':source['id'],'hash':source['content_sha256'],'registry':source['registry_fingerprint']})
        return bindings

    def resolve(self, observation, *, now, _exclude_decision=''):
        observation=deepcopy(observation)
        bindings=self._observation(observation,now)
        state={table:sorted(self.client.records(table),key=lambda r:r['id']) for table in TABLES}
        if _exclude_decision:
            state['entity_aliases']=[a for a in state['entity_aliases'] if a.get('resolution_decision')!=_exclude_decision]
        baseline={'tables':{table:{'count':len(rows),'fingerprint':fingerprint(rows)} for table,rows in state.items()}}
        kind=observation['entity_type'];table='people' if kind=='person' else 'organisations'
        key=name_key(observation['name_raw'],self.policy); candidates=[]; qualified=[]; contradictions=[]
        for row in state[table]:
            names={name_key(row.get('full_name' if kind=='person' else 'name',''),self.policy)}
            aliases=[a for a in state['entity_aliases'] if a.get(kind)==row['id'] and not a.get('company' if kind=='person' else 'person') and a.get('status')=='accepted' and a.get('context_company','') in ('',observation['context_company'])]
            names.update(name_key(a['alias_raw'],self.policy) for a in aliases if a.get('alias_type') in ('name','former_name','abbreviation'))
            name_match=key in names
            identifier_match=False
            reasons=[]
            if kind=='company':
                identifier_match=bool(observation['registration_number'] and observation['jurisdiction'] and
                    observation['registration_number']==row.get('registration_number') and
                    observation['jurisdiction']==row.get('registration_jurisdiction'))
                if identifier_match:reasons.append('scoped_registration')
                if name_match and observation['registration_number'] and row.get('registration_number') and not identifier_match:
                    contradictions.append({'id':row['id'],'reason':'conflicting_registration'})
            profile_match=bool(observation['profile_url'] and any(a.get('alias_type')=='verified_external_identifier' and
                a.get('namespace')=='official_profile_url' and a['alias_raw']==observation['profile_url'] for a in aliases))
            context_match=kind=='person' and bool(observation['role_title']) and any(
                h.get('person')==row['id'] and h.get('company')==observation['context_company'] and
                h.get('appointment_status')=='current' and h.get('verification_status')=='verified' and normalize(h.get('role_title',''))==normalize(observation['role_title'])
                for h in state['person_history'])
            if name_match:reasons.append('name_candidate')
            if profile_match:reasons.append('verified_profile_identifier')
            if context_match and name_match:reasons.append('current_company_role')
            if reasons:
                candidates.append({'id':row['id'],'revision':row.get('revision',0),'name':row.get('full_name' if kind=='person' else 'name',''),'reasons':reasons})
                if identifier_match or (profile_match and name_match) or (kind=='person' and name_match and context_match):qualified.append(row['id'])
                if row.get('is_manually_edited'):contradictions.append({'id':row['id'],'reason':'manual_identity_protection'})
        selected='';outcome='new_candidate' if not candidates else 'uncertain'
        if len(candidates)==1 and len(qualified)==1 and not contradictions:
            selected=qualified[0];outcome='matched'
        if len(candidates)>self.policy['max_candidates']:
            contradictions.append({'reason':'candidate_limit_exceeded'})
        baseline['candidates']=[{'id':c['id'],'revision':c['revision']} for c in candidates[:self.policy['max_candidates']]]
        result={'entity_type':kind,'observation':observation,'observation_key':fingerprint(observation),
            'outcome':outcome,'selected_id':selected,'candidates':candidates[:self.policy['max_candidates']],
            'candidate_count':len(candidates),'candidate_revisions':baseline,'contradictions':contradictions,
            'evidence_bindings':bindings,'policy_version':self.policy['version'],'policy_fingerprint':fingerprint(self.policy),
            'method':'deterministic','reason':'corroborated_unique_identity' if selected else 'no_safe_unique_match'}
        result['input_fingerprint']=fingerprint(result)
        return result

    def persist(self, decision, *, now):
        # Recompute from live PB, including negative search space, not just selected record.
        record_id=fingerprint(['identity',decision])[:15]
        checked=self.resolve(decision['observation'],now=now,_exclude_decision=record_id)
        if fingerprint(checked)!=fingerprint(decision):raise ValueError('stale or modified identity decision')
        body=dict(id=record_id,entity_type=decision['entity_type'],observation_key=decision['observation_key'],
            method='deterministic',policy_version=decision['policy_version'],input_fingerprint=decision['input_fingerprint'],
            reason=decision['reason'],outcome=decision['outcome'],candidate_revisions=decision['candidate_revisions'],
            evidence_ids=decision['observation']['evidence'],contradictions=decision['contradictions'],usage={},
            selected_person=decision['selected_id'] if decision['entity_type']=='person' else '',
            selected_company=decision['selected_id'] if decision['entity_type']=='company' else '',
            decision_json=json.dumps(decision,sort_keys=True,ensure_ascii=False,separators=(',',':')))
        saved=self.registry.put_immutable('identity_resolutions',body)
        if decision['outcome']=='matched':
            alias=dict(person=body['selected_person'],company=body['selected_company'],
                alias_raw=decision['observation']['name_raw'],alias_search_key=name_key(decision['observation']['name_raw'],self.policy),
                alias_type='name',namespace='source_name',status='accepted',
                context_company=decision['observation']['context_company'],resolution_decision=record_id)
            alias['id']=fingerprint(['alias',{k:v for k,v in alias.items() if k!='resolution_decision'}])[:15]
            prior=self.client.request('GET',path_for('entity_aliases',alias['id']),allow_missing=True)
            if prior:
                # Preserve first provenance; each subsequent observation has its own resolution audit.
                alias['resolution_decision']=prior['resolution_decision']
            self.registry.put_immutable('entity_aliases',alias)
        return saved

    def persist_model(self, advice, *, now):
        """Persist model advice as an unresolved audit; never grant it an accepted alias."""
        from talent_ingest.identity_ai import validate_response
        base=advice['base']
        if fingerprint(self.resolve(base['observation'],now=now))!=fingerprint(base):raise ValueError('stale model baseline')
        validate_response(advice['response'],base)
        expected='new_candidate' if advice['response']['outcome']=='new_candidate' and base['outcome']=='new_candidate' else 'uncertain'
        if advice['outcome']!=expected or advice['selected_id']!='' or advice['suggested_id']!=advice['response']['selected_id']:
            raise ValueError('model cannot authorize identity writes')
        key=fingerprint(['model_advice',advice])
        return self.registry.put_immutable('identity_resolutions',dict(id=key[:15],entity_type=base['entity_type'],
            observation_key=base['observation_key'],method='model_advice',model_version=advice['model_version'],
            prompt_version=advice['prompt_version'],policy_version=base['policy_version'],
            input_fingerprint=base['input_fingerprint'],reason=advice['response']['reason'],outcome=expected,
            candidate_revisions=base['candidate_revisions'],evidence_ids=base['observation']['evidence'],
            contradictions=base['contradictions'],usage=advice['usage'],selected_person='',selected_company='',
            decision_json=json.dumps(advice,sort_keys=True,ensure_ascii=False,separators=(',',':'))))
