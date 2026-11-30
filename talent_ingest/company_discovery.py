"""Evidence-bound directory discovery; generic text is a candidate, never proof."""
import json
from uuid import uuid4
from pathlib import Path
from talent_ingest.artifacts import parse_timestamp,validate_url
from talent_ingest.source_registry import fingerprint,path_for
from talent_ingest.entity_resolution import EntityResolver
from talent_ingest.entity_apply import stage_operation
from talent_ingest.coverage import membership_operation

HEADERS=['Company','Registration','Jurisdiction','Status','Effective','Website']


def parse_directory(content,group):
    """Strict supported table shape. Callers must certify source-specific semantics."""
    rows=[];header=False;offset=0
    for line in content.splitlines(keepends=True):
        cells=[c.strip() for c in line.strip().strip('|').split('|')]
        if cells==HEADERS:header=True
        elif header and line.lstrip().startswith('|') and not all(set(c)<=set(':- ') for c in cells):
            if len(cells)!=6:raise ValueError('incomplete directory row')
            name,registration,jurisdiction,status,effective,website=cells
            if not name or status not in ('verified','ended'):raise ValueError('unsupported directory row')
            if effective:parse_timestamp(effective)
            if website:validate_url(website)
            quote=line.rstrip('\r\n')
            rows.append({'name_raw':name,'registration_number':registration,'jurisdiction':jurisdiction,
                'group_key':group,'status':status,'effective_at':effective,'website':website,
                'quote':quote,'quote_start':offset,'quote_end':offset+len(quote)})
        offset+=len(line)
    if not header:raise ValueError('unsupported directory layout')
    return rows


def validate_directory(result,group):
    if not isinstance(result,dict) or set(result)!={'rows','complete'} or type(result['complete'])is not bool or not isinstance(result['rows'],list):raise ValueError('invalid directory result')
    rows=[];held=[];seen={}
    for row in result['rows']:
        if row['group_key']!=group:raise ValueError('wrong source group')
        if row.get('context_relationship','') not in ('','subsidiary'):raise ValueError('unsupported directory context relationship')
        key=fingerprint([row['registration_number'],row['jurisdiction'],row['name_raw'] if not row['registration_number'] else '',group])
        comparable={k:v for k,v in row.items() if not k.startswith('quote')}
        if key in seen:
            if seen[key]!=comparable:raise ValueError('conflicting duplicate directory identities')
            continue
        seen[key]=comparable
        if row['status']=='ended' and (not result['complete'] or not row['effective_at']):
            held.append({'key':key,'reason':'exit_requires_complete_source_and_explicit_date'});continue
        rows.append({**row,'key':key})
    return {'rows':rows,'held':held,'complete':result['complete']}


class CompanyDiscovery:
    def __init__(self,registry,dispatcher,*,adapters=None,identity_adapters=None):
        from talent_ingest.directory_adapters import certified_adapters
        self.registry=registry;self.client=registry.client;self.dispatcher=dispatcher
        self.adapters=dict(certified_adapters() if adapters is None else adapters)
        from talent_ingest.legal_adapters import certified_identity_adapters
        self.identity_adapters=dict(certified_identity_adapters() if identity_adapters is None else identity_adapters)

    def analyse(self,source_id,*,now):
        source=self.registry.get('sources',source_id);endpoint=self.registry.get('source_registry',source['registry'])
        if endpoint['purpose']!='cohort_list' or endpoint['authority_class']!='primary' or endpoint.get('usability') in ('needs_repair','unsuitable'):raise ValueError('ineligible directory')
        groups=self.client.records('coverage_groups');group=endpoint.get('discovery_scope')
        if not any(g['group_key']==group and g['selected'] for g in groups):raise ValueError('directory outside selected policy')
        original,content=self.registry._capture(endpoint,self.registry.root/source['manifest_key'],now)
        for key,value in original.items():
            if key=='fetched_at' and parse_timestamp(source[key])==parse_timestamp(value):continue
            if source.get(key)!=value:raise ValueError('capture binding changed')
        adapter=self.adapters.get(endpoint['adapter_version'])
        if adapter is None:raise ValueError('directory adapter not certified')
        result=validate_directory(adapter(endpoint,source,content),group)
        for row in result['rows']:
            start,end=row['quote_start'],row['quote_end']
            if type(start)is not int or type(end)is not int or not 0<=start<end<=len(content) or content[start:end]!=row['quote']:raise ValueError('directory evidence mismatch')
        return {**result,'source':source,'endpoint':endpoint,'content':content}

    def _identity(self,analysis,row):
        endpoint=analysis['endpoint'];source_id=analysis['source']['id']
        evidence={'source':source_id,'quote':row['quote'],'quote_start':row['quote_start'],'quote_end':row['quote_end']}
        observation={'entity_type':'company','name_raw':row['name_raw'],'context_company':endpoint['company'],'role_title':'',
            'registration_number':row['registration_number'],'jurisdiction':row['jurisdiction'],'profile_url':'','evidence':[evidence]}
        bindings=[(endpoint,analysis['source'],analysis['content'])]
        if row.get('_legal'):
            legal=row['_legal'];observation['evidence'].append(legal['proof'])
            observation['evidence'].append({'source':source_id,**{k:row['identity_link'][k] for k in ('quote','quote_start','quote_end')}})
            bindings.append((legal['endpoint'],legal['source'],legal['content']))
        observers={version:lambda e,s,c,o:o==observation and any(e['id']==be['id'] and s['id']==bs['id'] and c==bc for be,bs,bc in bindings) for version in {e['adapter_version'] for e,_,_ in bindings}}
        resolver=EntityResolver(self.registry,observers=observers)
        return resolver,observation

    @staticmethod
    def _relationship_conflict(analysis,row,decision):
        # A certified subsidiary listing cannot rename/resolve to its own parent.
        return (row.get('context_relationship')=='subsidiary' and
                decision['selected_id']==analysis['endpoint']['company'])

    def inspect_entries(self,source_id,*,now,enrichments=None):
        """Read-only identity readiness; never persist decisions or dispatch writes."""
        analysis=self.analyse(source_id,now=now);entries=[];counts={}
        for row in analysis['rows']:
            from talent_ingest.company_identity import enrich_identity
            row=enrich_identity(self.registry,analysis,row,(enrichments or {}).get(row['key']),self.identity_adapters,now=now)
            resolver,observation=self._identity(analysis,row)
            decision=resolver.resolve(observation,now=now)
            outcome=decision['outcome'];reason=decision['reason']
            if self._relationship_conflict(analysis,row,decision):
                outcome='held_identity';reason='directory_relationship_identity_conflict'
            if outcome=='uncertain':outcome='held_identity'
            if outcome=='new_candidate' and (row['status']=='ended' or not row['registration_number'] or not row['jurisdiction']):
                outcome='held_identity';reason='verified_legal_identifier_required'
            counts[outcome]=counts.get(outcome,0)+1
            entries.append({'key':row['key'],'outcome':outcome,'reason':reason,'selected_id':decision['selected_id'] if outcome!='held_identity' else '','candidate_count':decision['candidate_count']})
        return {'source':source_id,'complete':analysis['complete'],'entries':entries,'counts':counts,'held':analysis['held']}

    def _save(self,record):
        prior=self.client.request('GET',path_for('company_discovery_runs',record['id']),allow_missing=True)
        return self.client.request('PATCH' if prior else 'POST',path_for('company_discovery_runs',record['id'] if prior else None),record)

    def _resume_relationship_hold(self,source_id,receipt):
        """Never resend a legacy plan that could turn a directory parent into its child."""
        if not receipt.get('company') and not receipt.get('pending_payload'):return None
        source=self.registry.get('sources',source_id)
        endpoint=self.registry.get('source_registry',source['registry'])
        adapter=self.adapters.get(endpoint['adapter_version'])
        if getattr(adapter,'context_relationship','')!='subsidiary':return None
        parent=endpoint['company'];conflict=receipt.get('company')==parent
        pending=receipt.get('pending_payload')
        if pending:
            import hashlib
            seal=self.registry.get('entity_write_plans',pending['plan_id'])
            raw=seal['payload_json']
            if seal['payload_hash']!=pending['payload_hash'] or hashlib.sha256(raw.encode()).hexdigest()!=pending['payload_hash']:
                raise ValueError('pending discovery seal binding changed')
            operation=json.loads(raw)['operation']
            conflict=conflict or operation.get('target')==parent or operation.get('fields',{}).get('company')==parent
        if not conflict:return None
        reason='directory_relationship_identity_conflict'
        if pending:
            # Audit GET only: a legacy commit is reported, an unknown result is never resent.
            recovered=self.dispatcher.recover(pending)
            if recovered['outcome'] in ('applied','already_applied'):
                return {**recovered,'outcome':'applied_with_discrepancy','reason':reason,'requires_reconciliation':True,'automatic_retry_disabled':True}
            return {'outcome':'uncertain','reason':reason,'audit_result':recovered,'requires_reconciliation':True,'automatic_retry_disabled':True}
        return {'outcome':'applied_with_discrepancy' if receipt.get('status')=='complete' else 'held_identity',
                'reason':reason,'company':parent,'requires_reconciliation':True,'automatic_retry_disabled':True}

    def apply_entry(self,source_id,row_key,*,actor,now,identity_source=None):
        receipt_id=fingerprint(['discovery',source_id,row_key])[:15]
        receipt=self.client.request('GET',path_for('company_discovery_runs',receipt_id),allow_missing=True) or {'id':receipt_id,'status':'new','company':'','membership':'','pending_payload':None}
        if (receipt.get('status')!='new' or receipt.get('pending_payload') or receipt.get('company') or receipt.get('membership')) and receipt.get('enrichment_source','')!=(identity_source or ''):raise ValueError('discovery enrichment changed during resume')
        receipt['enrichment_source']=identity_source or ''
        relationship_hold=self._resume_relationship_hold(source_id,receipt)
        if relationship_hold:return relationship_hold
        if receipt['status']=='complete':return {'outcome':'already_applied','company':receipt['company']}
        if receipt.get('pending_payload'):
            recovered=self.dispatcher.dispatch(receipt['pending_payload'])
            if recovered['outcome'] in ('applied','already_applied'):
                receipt[receipt['pending_phase']]=recovered['target_id'];receipt['status']=receipt['pending_phase']+'_ready'
            elif not (recovered.get('outcome')=='held_rejected' and recovered.get('status')==409 and recovered.get('detail',{}).get('outcome')=='held_conflict'):
                return recovered
            # The hook checks the audit before returning a definitive uncommitted conflict.
            # Unknown outcomes retain the exact pending key. Only a rejected seal is replanned.
            receipt['pending_payload']=None;self._save(receipt)
        analysis=self.analyse(source_id,now=now)
        matches=[r for r in analysis['rows'] if r['key']==row_key]
        if len(matches)!=1:raise ValueError('entry missing/held; no absence-based change')
        from talent_ingest.company_identity import enrich_identity
        row=enrich_identity(self.registry,analysis,matches[0],identity_source,self.identity_adapters,now=now);endpoint=analysis['endpoint']
        if self._relationship_conflict(analysis,row,{'selected_id':receipt['company']}):
            return {'outcome':'held_identity','reason':'directory_relationship_identity_conflict','requires_reconciliation':True}
        evidence={'source':source_id,'quote':row['quote'],'quote_start':row['quote_start'],'quote_end':row['quote_end']}
        resolver,observation=self._identity(analysis,row)
        def dispatch(op,phase,identity=None):
            operation_key=uuid4().hex
            wanted=[op['fields']['field']] if op['operation']=='renew_fact' else list(op['fields'])
            proofs={k:(row['_legal']['proof'] if row.get('_legal') and k in ('registration_number','registration_jurisdiction') else evidence) for k in wanted}
            bindings=[(endpoint,analysis['source'],analysis['content'])]
            if row.get('_legal'):
                legal=row['_legal'];bindings.append((legal['endpoint'],legal['source'],legal['content']))
            certifiers={version:lambda e,s,c,o,p:o==op and proofs[p['field']]['source']==s['id'] and any(e['id']==be['id'] and s['id']==bs['id'] and c==bc for be,bs,bc in bindings) for version in {e['adapter_version'] for e,_,_ in bindings}}
            seal=stage_operation(self.registry,op,proofs,actor=actor,operation_key=operation_key,now=now,certifiers=certifiers,identity=identity)
            receipt.update(pending_phase=phase,pending_payload={'plan_id':seal['id'],'payload_hash':seal['payload_hash'],'operation_key':operation_key})
            self._save(receipt)
            result=self.dispatcher.dispatch(receipt['pending_payload'])
            if result['outcome'] in ('applied','already_applied'):
                receipt[phase]=result['target_id'];receipt.update(status=phase+'_ready',pending_payload=None);self._save(receipt)
            return result
        if not receipt['company']:
            decision=resolver.resolve(observation,now=now)
            if self._relationship_conflict(analysis,row,decision):return {'outcome':'held_identity','reason':'directory_relationship_identity_conflict'}
            if decision['outcome']=='uncertain':return {'outcome':'held_identity','reason':decision['reason']}
            if decision['outcome']=='new_candidate':
                if row['status']=='ended' or not row['registration_number'] or not row['jurisdiction']:return {'outcome':'held_identity','reason':'verified_legal_identifier_required'}
                identity=resolver.persist(decision,now=now)['id']
                fields={'name':row['name_raw'],'registration_number':row['registration_number'],'registration_jurisdiction':row['jurisdiction']}
                if row['website']:fields['website']=row['website']
                result=dispatch({'version':'entity-apply:v1','operation':'create_company','target':'','expected_revision':0,'fields':fields},'company',identity)
                if result['outcome'] not in ('applied','already_applied'):return result
            else:
                company=self.registry.get('organisations',decision['selected_id'])
                fields={k:v for k,v in {'name':row['name_raw'],'website':row['website']}.items() if v and company.get(k)!=v}
                if fields:
                    result=dispatch({'version':'entity-apply:v1','operation':'update_company','target':company['id'],'expected_revision':company.get('revision',0),'fields':fields},'company')
                    if result['outcome'] not in ('applied','already_applied'):return result
                else:receipt.update(company=company['id'],status='company_ready');self._save(receipt)
        if not receipt['membership']:
            members=self.client.records('coverage_memberships')
            op=membership_operation(receipt['company'],row['group_key'],row['status'],members,effective_at=row['effective_at'] or None)
            result=dispatch(op,'membership')
            if result['outcome'] not in ('applied','already_applied'):return result
        if row['website']:
            self.registry.register_endpoint(company=receipt['company'],url=row['website'],purpose='leadership_discovery',
                allowed_facts=['role_title','full_name'],adapter_version='unconfigured')
        receipt['status']='complete';self._save(receipt)
        return {'outcome':'applied','company':receipt['company'],'membership':receipt['membership']}
