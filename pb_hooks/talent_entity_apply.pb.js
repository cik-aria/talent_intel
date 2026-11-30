/** PB 0.22.14 only. Closed unless explicitly configured as an isolated v2 rehearsal. */
routerAdd('POST', '/api/talent/v2/apply', (c) => {
 const info=$apis.requestInfo(c), auth=info.authRecord;
 if(!auth || auth.collection().name!=='pipeline_services') return c.json(401,{error:'service_actor_required'});
 const d=info.data;
 if(Object.keys(d).sort().join(',')!=='operation_key,payload_hash,plan_id' || !/^[a-f0-9]{32}$/.test(d.operation_key||'') || !/^[a-z0-9]{15}$/.test(d.plan_id||'') || !/^[a-f0-9]{64}$/.test(d.payload_hash||'')) return c.json(400,{error:'invalid_request'});
 const canonical=v=>{if(v===null || typeof v!=='object')return JSON.stringify(v);if(Array.isArray(v))return '['+v.map(canonical).join(',')+']';return '{'+Object.keys(v).sort().map(k=>JSON.stringify(k)+':'+canonical(v[k])).join(',')+'}'};
 const read=(r,k)=>{const s=String(r.get(k));return !s||s==='null'?null:JSON.parse(s)};
 const timestamp=v=>Date.parse(String(v).replace(' ','T'));
 const idFor=s=>$security.sha256(s).slice(0,15);
 let result,committed=false;
 try {$app.dao().runInTransaction(dao=>{
  const actor=dao.findRecordById('pipeline_services',auth.id);
  if(!actor.getBool('enabled'))throw new Error('disabled_actor');
  const state=dao.findRecordById('entity_write_state','v2state00000001');
  if(state.getString('mode')!=='v2_rehearsal')throw new Error('v2_not_enabled');
  const marker=dao.findRecordsByFilter('talent_migration_sandbox','purpose = "relational-shadow-only"','',2,0);
  if(marker.length!==1)throw new Error('sandbox_required');
  const auditId=idFor(d.operation_key);
  let prior=null;try{prior=dao.findRecordById('entity_apply_audit',auditId)}catch(_){}
  if(prior){if(prior.getString('operation_key')!==d.operation_key || prior.getString('actor')!==auth.id || prior.getString('payload_hash')!==d.payload_hash)throw new Error('idempotency_conflict');result=JSON.parse(prior.getString('result_json'));result.outcome='already_applied';return}
  const seal=dao.findRecordById('entity_write_plans',d.plan_id),raw=seal.getString('payload_json');
  if(seal.getString('actor')!==auth.id || seal.getString('payload_hash')!==d.payload_hash || $security.sha256(raw)!==d.payload_hash || (!isFinite(timestamp(seal.getString('expires_at')))||timestamp(seal.getString('expires_at'))<=Date.now()))throw new Error('invalid_seal');
  const p=JSON.parse(raw),op=p.operation;
  if(p.version!=='entity-apply:v1'||p.actor!==auth.id||p.operation_key!==d.operation_key||p.generation!==state.getInt('generation'))throw new Error('stale_generation');
  // Contract is sealed by the privileged verifier; service actor cannot create or edit seals.
  const spec=p.contract.operations[op.operation];
  if(!spec||op.version!==p.version)throw new Error('unsupported_operation');
  const fields=op.fields,renew=op.operation==='renew_fact',collection=renew?fields.collection:spec.collection;
  const permitted=renew?['collection','field','value','fact_kind']:spec.fields;
  if(Object.keys(fields).some(k=>permitted.indexOf(k)<0)||!Object.keys(fields).length)throw new Error('field_not_allowed');
  for(const k of spec.required||[])if(fields[k]===undefined||fields[k]===null||fields[k]==='')throw new Error('required_field');
  if(op.operation==='end_history'&&fields.appointment_status!=='ended')throw new Error('departure_required');
  let record;
  if(op.target){record=dao.findRecordById(collection,op.target);if(record.getBool('is_manually_edited')||record.getInt('revision')!==op.expected_revision)throw new Error('revision_or_manual_conflict')}
  else {if(!spec.create&&!spec.upsert)throw new Error('target_required');if(op.expected_revision!==0)throw new Error('invalid_creation_revision');record=new Record(dao.findCollectionByNameOrId(collection))}
  if(op.operation==='confirm_appointment'&&record.getString('appointment_status')!=='future')throw new Error('confirm_appointment_requires_future');
  const before={target:op.target?JSON.parse(JSON.stringify(record.publicExport())):null,projection:null};
  if(collection==='coverage_memberships'){const owner=dao.findRecordById('organisations',fields.company||record.getString('company'));before.projection={id:owner.id,revision:owner.getInt('revision'),scan_enabled:owner.getBool('scan_enabled')}}
  if(collection==='person_history'&&!renew){const owner=dao.findRecordById('people',fields.person||record.getString('person'));before.projection={id:owner.id,revision:owner.getInt('revision'),roles:read(owner,'roles')}}
  if(spec.create&&op.target)throw new Error('server_allocates_id');
  const company=fields.company||(collection==='organisations'?op.target:record.getString('company'));
  const person=fields.person||(collection==='people'?op.target:record.getString('person'));
  for(const pair of [['organisations',company],['people',person]])if(pair[1]){const related=dao.findRecordById(pair[0],pair[1]);if(related.getBool('is_manually_edited'))throw new Error('related_manual_conflict')}
  if(fields.parent_company)dao.findRecordById('organisations',fields.parent_company);
  const values=renew?{[fields.field]:fields.value}:fields;
  if(p.proofs.length!==Object.keys(values).length)throw new Error('evidence_required');
  const seen={};
  for(const proof of p.proofs){
   if(seen[proof.field]||!Object.prototype.hasOwnProperty.call(values,proof.field)||canonical(values[proof.field])!==canonical(proof.value))throw new Error('field_proof_mismatch');seen[proof.field]=true;
   const src=dao.findRecordById('sources',proof.source),meta=proof.source_metadata;
   if(src.getString('source_kind')!=='web_capture'||src.getString('capture_status')!=='fetched')throw new Error('source_ineligible');
   for(const k of Object.keys(meta)){const actual=src.getString(k);if(k==='fetched_at'){if(timestamp(actual)!==timestamp(meta[k]))throw new Error('source_changed:'+k)}else if(actual!==meta[k])throw new Error('source_changed:'+k)}
   const fetched=timestamp(src.getString('fetched_at'));
   if(!isFinite(fetched)||fetched>Date.now()||Date.now()-fetched>86400000)throw new Error('stale_source');
   const reg=dao.findRecordById('source_registry',src.getString('registry'));
   if(['needs_repair','unsuitable'].indexOf(reg.getString('usability'))>=0)throw new Error('source_unusable');
   for(const k of Object.keys(proof.registry_config)){const actual=k==='allowed_facts'?read(reg,k):reg.getString(k);if(canonical(actual)!==canonical(proof.registry_config[k]))throw new Error('registry_changed')}
   if(reg.getString('authority_class')!=='primary'||(read(reg,'allowed_facts')||[]).indexOf(proof.field)<0)throw new Error('source_scope');
   const directory=reg.getString('purpose')==='cohort_list'&&reg.getString('discovery_scope')&&(collection==='organisations'||collection==='coverage_memberships');
   if(company&&reg.getString('company')!==company&&!directory)throw new Error('wrong_entity_evidence');
   if(directory&&!dao.findRecordsByFilter('coverage_groups','group_key = {:group} && selected = true','',1,0,{group:reg.getString('discovery_scope')}).length)throw new Error('cohort_no_longer_selected');
   if(directory&&collection==='coverage_memberships'&&reg.getString('discovery_scope')!==(fields.group_key||record.getString('group_key')))throw new Error('wrong_cohort_evidence');
   if(proof.scope_company!==company)throw new Error('scope_changed');
   if(typeof proof.quote!=='string'||!proof.quote||!Number.isInteger(proof.quote_start)||!Number.isInteger(proof.quote_end)||proof.quote_start<0||proof.quote_end<=proof.quote_start)throw new Error('invalid_quote');
   if(reg.getString('purpose')==='annual_report' && !(renew&&fields.fact_kind==='historical'))throw new Error('report_not_current');
  }
  if(p.identity_decision){const identity=dao.findRecordById('identity_resolutions',p.identity_decision);if(identity.getString('decision_json')!==p.identity_json||identity.getString('method')!=='deterministic'||identity.getString('outcome')!=='new_candidate')throw new Error('identity_not_verified')}
  for(const table of Object.keys(p.search_bindings||{})){const check=p.search_bindings[table];const rows=dao.findRecordsByFilter(table,'id != ""','id',0,0);const projected=rows.map(r=>{const o={};for(const k of check.keys)o[k]=k==='revision'?r.getInt(k):k==='is_manually_edited'?r.getBool(k):k==='id'?r.id:r.getString(k);return o});if(projected.length!==check.count||$security.sha256(canonical(projected))!==check.fingerprint)throw new Error('identity_search_changed')}
  if((op.operation==='create_company'||op.operation==='create_person')&&(!p.identity_key||!p.identity_decision))throw new Error('creation_identity_required');
  let unique=null;
  if(p.identity_key){const key=$security.sha256(p.identity_key);try{unique=dao.findRecordById('entity_unique_keys',key.slice(0,15))}catch(_){}if(unique)throw new Error('duplicate_identity');unique=new Record(dao.findCollectionByNameOrId('entity_unique_keys'));unique.set('id',key.slice(0,15));unique.set('key_hash',key)}
  if(collection==='coverage_memberships'&&!renew){
   const status=fields.status||record.getString('status'),start=fields.effective_from===undefined?record.getString('effective_from'):fields.effective_from,end=fields.effective_to===undefined?record.getString('effective_to'):fields.effective_to;
   if(status==='ended'&&(!end||(start&&timestamp(end)<timestamp(start))))throw new Error('invalid_membership_exit');
   if(record.getString('status')==='ended'&&status==='verified'&&(!start||!record.getString('effective_to')||timestamp(start)<timestamp(record.getString('effective_to'))))throw new Error('invalid_membership_reentry');
  }
  if(renew){const actual=record.get(fields.field);let v=actual;if(actual&&typeof actual==='object'){try{v=JSON.parse(String(actual))}catch(_){}}if(canonical(v)!==canonical(fields.value))throw new Error('fact_value_changed')}
  else {
   if(collection==='coverage_memberships'&&record.getString('status')==='ended'&&fields.status==='verified'){const periods=read(record,'periods')||[];periods.push({effective_from:record.getString('effective_from'),effective_to:record.getString('effective_to'),status:'ended'});record.set('periods',periods)}
   for(const k of Object.keys(fields))record.set(k,fields[k]);
   record.set('revision',(op.target?record.getInt('revision'):0)+1);
   if(collection==='person_history')record.set('verification_status','verified');
   if(collection==='risk_records')record.set('verification_status','corroborated');
   dao.saveRecord(record);
   if(op.operation==='create_company'){record.set('org_id','ORG_'+record.id);dao.saveRecord(record)}
  }
  if(unique){unique.set('target_collection',collection);unique.set('target_id',record.id);dao.saveRecord(unique)}
  if(p.identity_decision){
   const original=dao.findRecordById('identity_resolutions',p.identity_decision),decision=new Record(dao.findCollectionByNameOrId('identity_resolutions'));
   decision.set('entity_type',collection==='people'?'person':'company');decision.set(collection==='people'?'selected_person':'selected_company',record.id);decision.set('method','transactional_create');decision.set('outcome','matched');decision.set('policy_version','entity-apply:v1');decision.set('observation_key',original.getString('observation_key'));decision.set('reason','verified_creation');decision.set('decision_json',JSON.stringify({source_decision:original.id,operation_key:d.operation_key}));dao.saveRecord(decision);
   const observation=JSON.parse(original.getString('decision_json')).observation;const alias=new Record(dao.findCollectionByNameOrId('entity_aliases'));alias.set(collection==='people'?'person':'company',record.id);alias.set('alias_raw',observation.name_raw);alias.set('alias_search_key',observation.name_raw.toLowerCase());alias.set('alias_type','name');alias.set('namespace','source_name');alias.set('status','accepted');alias.set('context_company',observation.context_company||'');alias.set('resolution_decision',decision.id);dao.saveRecord(alias);
   if(collection==='people'&&observation.profile_url){const external=new Record(dao.findCollectionByNameOrId('entity_aliases'));external.set('person',record.id);external.set('alias_raw',observation.profile_url);external.set('alias_search_key',observation.profile_url);external.set('alias_type','verified_external_identifier');external.set('namespace','official_profile_url');external.set('status','accepted');external.set('resolution_decision',decision.id);dao.saveRecord(external)}
  }
  const targetField={organisations:'company',people:'person',person_history:'history',risk_records:'risk',coverage_memberships:'membership'}[collection];
  if(!targetField)throw new Error('unsupported_collection');
  for(const proof of p.proofs){
   const src=dao.findRecordById('sources',proof.source),observed=src.getString('fetched_at');
   const ev=new Record(dao.findCollectionByNameOrId('record_evidence'));
   ev.set('source',src.id);ev.set(targetField,record.id);ev.set('field_path',proof.field);ev.set('raw_value',proof.value);ev.set('quote',proof.quote);ev.set('quote_start',proof.quote_start);ev.set('quote_end',proof.quote_end);ev.set('observed_at',observed);ev.set('claim_status','supports');ev.set('extraction_method','transactional_verified_seal');ev.set('extraction_version','entity-apply:v1');ev.set('dedup_key',d.operation_key+':'+proof.field);
   const kind=renew?fields.fact_kind:((/^(start_|end_|event_)/.test(proof.field))?'historical':'current');ev.set('fact_kind',kind);dao.saveRecord(ev);
   const fact=new Record(dao.findCollectionByNameOrId('fact_verifications'));
   fact.set(targetField,record.id);fact.set('field_key',proof.field);fact.set('value_fingerprint',proof.value_fingerprint);fact.set('policy_version','fact-freshness:v1:30d');fact.set('evidence',ev.id);fact.set('verified_at',observed);fact.set('fact_kind',kind);fact.set('outcome','confirmed');fact.set('reason','transactional_verified_seal');
   fact.set('target_context_fingerprint',$security.sha256(canonical({id:record.id,person:record.getString('person'),company:record.getString('company')})));
   if(kind==='current')fact.set('valid_until',new Date(timestamp(observed)+30*86400000).toISOString());dao.saveRecord(fact);
  }
  if(collection==='person_history'&&!renew){
   const owner=dao.findRecordById('people',record.getString('person'));
   const histories=dao.findRecordsByFilter('person_history','person = {:person}','id',0,0,{person:owner.id});
   const roles=histories.map(h=>{let legacy=read(h,'legacy_payload')||{};if(Array.isArray(legacy)||typeof legacy!=='object')legacy={};let org='';if(h.getString('company'))org=dao.findRecordById('organisations',h.getString('company')).getString('org_id');const role=Object.assign({},legacy,{history_id:h.id,org_id:org,role_title:h.getString('role_title'),role_category:h.getString('role_category'),is_current:h.getString('appointment_status')==='current',status:h.getString('appointment_status')});for(const prefix of ['start','end']){for(const part of ['year','month','day'])role[prefix+'_'+part]=h.getInt(prefix+'_'+part)||null;role[prefix+'_precision']=h.getString(prefix+'_precision');delete role[prefix+'_date']}return role});
   owner.set('roles',roles);owner.set('revision',owner.getInt('revision')+1);dao.saveRecord(owner);
  }
  if(collection==='coverage_memberships'){
   const owner=dao.findRecordById('organisations',record.getString('company'));
   const selected=dao.findRecordsByFilter('coverage_groups','selected = true','',0,0).map(g=>g.getString('group_key'));
   const memberships=dao.findRecordsByFilter('coverage_memberships','company = {:company}','',0,0,{company:owner.id});
   const enabled=memberships.some(m=>selected.indexOf(m.getString('group_key'))>=0&&[{status:m.getString('status'),effective_from:m.getString('effective_from'),effective_to:m.getString('effective_to')}].concat(read(m,'periods')||[]).some(p=>['verified','provisional','disputed','ended'].indexOf(p.status)>=0&&(p.status!=='ended'||!!p.effective_to)&&(!p.effective_from||timestamp(p.effective_from)<=Date.now())&&(!p.effective_to||timestamp(p.effective_to)>Date.now())));
   if(owner.getBool('scan_enabled')!==enabled){owner.set('scan_enabled',enabled);owner.set('revision',owner.getInt('revision')+1);dao.saveRecord(owner)}
  }
  if(state.getInt('read_epoch')>=2147483647)throw new Error('read_epoch_exhausted');
  state.set('read_epoch',state.getInt('read_epoch')+1);
  state.set('generation',state.getInt('generation')+1);dao.saveRecord(state);
  result={outcome:'applied',plan_id:d.plan_id,identity_decision:p.identity_decision,operation_key:d.operation_key,target_id:record.id,collection:collection,revision:record.getInt('revision'),generation:state.getInt('generation')};
  const audit=new Record(dao.findCollectionByNameOrId('entity_apply_audit'));audit.set('id',auditId);audit.set('actor',auth.id);audit.set('operation_key',d.operation_key);audit.set('payload_hash',d.payload_hash);audit.set('result_json',JSON.stringify(result));audit.set('plan_id',d.plan_id);audit.set('before_json',JSON.stringify(before));let afterProjection=null;if(collection==='person_history'&&!renew){const owner=dao.findRecordById('people',record.getString('person'));afterProjection={id:owner.id,revision:owner.getInt('revision'),roles:read(owner,'roles')}}if(collection==='coverage_memberships'){const owner=dao.findRecordById('organisations',record.getString('company'));afterProjection={id:owner.id,revision:owner.getInt('revision'),scan_enabled:owner.getBool('scan_enabled')}}audit.set('after_json',JSON.stringify({target:record.publicExport(),projection:afterProjection}));dao.saveRecord(audit);
 });committed=true;return c.json(200,result)}catch(e){return c.json(committed?500:409,{outcome:committed?'uncertain':'held_conflict',error:String(e)})}
});

routerAdd('GET','/api/talent/v2/audit/:key',(c)=>{
 const auth=$apis.requestInfo(c).authRecord;
 if(!auth||auth.collection().name!=='pipeline_services')return c.json(401,{error:'service_actor_required'});
 try{const actor=$app.dao().findRecordById('pipeline_services',auth.id);if(!actor.getBool('enabled'))return c.json(403,{error:'disabled_actor'});const key=c.pathParam('key');if(!/^[a-f0-9]{32}$/.test(key))return c.json(400,{error:'invalid_key'});const r=$app.dao().findRecordById('entity_apply_audit',$security.sha256(key).slice(0,15));if(r.getString('actor')!==auth.id)return c.json(404,{error:'not_found'});return c.json(200,{payload_hash:r.getString('payload_hash'),result:JSON.parse(r.getString('result_json'))})}catch(_){return c.json(404,{error:'not_found'})}
});

// Registration only: this creates an unverified company-specific endpoint.
// Capture bytes, source certification and field evidence use separate contracts.
routerAdd('POST','/api/talent/v2/register-source',(c)=>{
 const info=$apis.requestInfo(c),auth=info.authRecord,d=info.data;
 if(!auth||auth.collection().name!=='pipeline_services')return c.json(401,{error:'service_actor_required'});
 const keys='adapter_version,allowed_facts,authority_class,company,discovery_scope,expected_generation,operation_key,purpose,replaces,url,version';
 if(Object.keys(d).sort().join(',')!==keys||
    d.version!=='source-registry-create:v1'||!/^[a-f0-9]{32}$/.test(d.operation_key||'')||
    !/^[a-z0-9]{15}$/.test(d.company||'')||!Number.isSafeInteger(d.expected_generation)||
    d.expected_generation<0||typeof d.url!=='string'||d.url.length>2048||
    !/^https:\/\/(?:[a-z0-9-]+\.)+[a-z]{2,}(?::443)?(?:[/?][^\s#]*)?$/i.test(d.url)||
    typeof d.purpose!=='string'||!/^[a-z][a-z0-9_-]{0,63}$/.test(d.purpose)||
    typeof d.adapter_version!=='string'||!/^[A-Za-z0-9._:-]{1,128}$/.test(d.adapter_version)||
    ['primary','secondary'].indexOf(d.authority_class)<0||
    !Array.isArray(d.allowed_facts)||d.allowed_facts.length<1||d.allowed_facts.length>64||
    d.allowed_facts.some(x=>typeof x!=='string'||!/^[a-z][a-z0-9_]*$/.test(x))||
    typeof d.replaces!=='string'||(d.replaces&&!/^[a-z0-9]{15}$/.test(d.replaces))||
    d.discovery_scope!=='')return c.json(400,{error:'invalid_request'});
 const canonical=v=>{if(v===null||typeof v!=='object')return JSON.stringify(v);if(Array.isArray(v))return '['+v.map(canonical).join(',')+']';return '{'+Object.keys(v).sort().map(k=>JSON.stringify(k)+':'+canonical(v[k])).join(',')+'}'};
 const facts=Array.from(new Set(d.allowed_facts)).sort();
 const config={company:d.company,url:d.url,purpose:d.purpose,allowed_facts:facts,
  adapter_version:d.adapter_version,authority_class:d.authority_class,
  replaces:d.replaces,discovery_scope:''};
 const registryKey=$security.sha256(canonical(config)),recordId=registryKey.slice(0,15);
 const payloadHash=$security.sha256(canonical(d)),auditKey='source-registry:'+d.operation_key;
 const auditId=$security.sha256(auditKey).slice(0,15);
 let result;
 try{$app.dao().runInTransaction(dao=>{
  const actor=dao.findRecordById('pipeline_services',auth.id);
  if(!actor.getBool('enabled')||actor.getString('capability')!=='source_registry'||
     [d.company,'*'].indexOf(actor.getString('company_scope'))<0)throw new Error('actor_not_authorized');
  const state=dao.findRecordById('entity_write_state','v2state00000001');
  if(state.getString('mode')!=='relational_v2'||!state.getBool('v2_activated'))throw new Error('v2_not_enabled');
  let prior=null;try{prior=dao.findRecordById('entity_apply_audit',auditId)}catch(_){}
  if(prior){
   if(prior.getString('operation_key')!==auditKey||prior.getString('actor')!==auth.id||
      prior.getString('payload_hash')!==payloadHash)throw new Error('idempotency_conflict');
   result=JSON.parse(prior.getString('result_json'));result.outcome='already_applied';return;
  }
  dao.findRecordById('organisations',d.company);
  if(d.replaces){
   const replaced=dao.findRecordById('source_registry',d.replaces);
   if(replaced.getString('company')!==d.company)throw new Error('replacement_company_mismatch');
  }
  const writeAudit=(before,after)=>{
   const audit=new Record(dao.findCollectionByNameOrId('entity_apply_audit'));
   audit.set('id',auditId);audit.set('actor',auth.id);audit.set('operation_key',auditKey);
   audit.set('payload_hash',payloadHash);audit.set('before_json',JSON.stringify(before));
   audit.set('after_json',JSON.stringify(after));
   audit.set('result_json',JSON.stringify(result));dao.saveRecord(audit);
  };
  let existing=null;try{existing=dao.findRecordById('source_registry',recordId)}catch(_){}
  if(existing){
   let storedFacts;
   try{storedFacts=JSON.parse(String(existing.get('allowed_facts')))}catch(_){throw new Error('registry_collision')}
   if(existing.getString('registry_key')!==registryKey||
      Object.keys(config).some(k=>k==='allowed_facts'?canonical(storedFacts)!==canonical(facts):existing.getString(k)!==config[k]))throw new Error('registry_collision');
   result={outcome:'already_registered',registry_id:existing.id,registry_key:registryKey,
           generation:state.getInt('generation')};
   const unchanged=existing.publicExport();writeAudit(unchanged,unchanged);return;
  }
  if(state.getInt('generation')!==d.expected_generation)throw new Error('stale_generation');
  if(state.getInt('read_epoch')>=2147483647||state.getInt('generation')>=2147483647)throw new Error('writer_counter_exhausted');
  const registry=new Record(dao.findCollectionByNameOrId('source_registry'));
  registry.set('id',recordId);
  for(const k of Object.keys(config))registry.set(k,config[k]);
  registry.set('registry_key',registryKey);registry.set('usability','pending_verification');
  registry.set('revision',0);dao.saveRecord(registry);
  state.set('read_epoch',state.getInt('read_epoch')+1);
  state.set('generation',state.getInt('generation')+1);dao.saveRecord(state);
  result={outcome:'created',registry_id:registry.id,registry_key:registryKey,
          generation:state.getInt('generation')};
  writeAudit(null,registry.publicExport());
 });return c.json(200,result)}catch(e){
  const code=String(e.message||e);
  if(['actor_not_authorized','v2_not_enabled'].indexOf(code)>=0)return c.json(403,{error:code});
  return c.json(409,{error:['stale_generation','idempotency_conflict','registry_collision','replacement_company_mismatch'].indexOf(code)>=0?code:'source_registration_rejected'});
 }
});

// Rehearsal-only repair of source eligibility. The service may change one
// existing endpoint to needs_repair/unsuitable. Promotion needs fresh certification.
routerAdd('POST','/api/talent/v2/source-usability',(c)=>{
 const info=$apis.requestInfo(c),auth=info.authRecord,d=info.data;
 if(!auth||auth.collection().name!=='pipeline_services')return c.json(401,{error:'service_actor_required'});
 const statuses=['pending_verification','usable','needs_repair','unsuitable'];
 if(Object.keys(d).sort().join(',')!=='expected_revision,expected_usability,operation_key,reason,registry_id,usability,version'||
    d.version!=='source-usability:v1'||!/^[a-f0-9]{32}$/.test(d.operation_key||'')||
    !/^[a-z0-9]{15}$/.test(d.registry_id||'')||!Number.isSafeInteger(d.expected_revision)||
    d.expected_revision<0||statuses.indexOf(d.expected_usability)<0||['needs_repair','unsuitable'].indexOf(d.usability)<0||
    d.expected_usability===d.usability||typeof d.reason!=='string'||!d.reason.trim()||d.reason.length>1000)
    return c.json(400,{error:'invalid_request'});
 const canonical=v=>{if(v===null||typeof v!=='object')return JSON.stringify(v);if(Array.isArray(v))return '['+v.map(canonical).join(',')+']';return '{'+Object.keys(v).sort().map(k=>JSON.stringify(k)+':'+canonical(v[k])).join(',')+'}'};
 const hash=$security.sha256(canonical(d)),key='source-usability:'+d.operation_key,auditId=$security.sha256(key).slice(0,15);
 let result;
 try{$app.dao().runInTransaction(dao=>{
  const actor=dao.findRecordById('pipeline_services',auth.id);
  if(!actor.getBool('enabled'))throw new Error('disabled_actor');
  const state=dao.findRecordById('entity_write_state','v2state00000001');
  if(state.getString('mode')!=='v2_rehearsal')throw new Error('v2_not_enabled');
  if(dao.findRecordsByFilter('talent_migration_sandbox','purpose = "relational-shadow-only"','',2,0).length!==1)throw new Error('sandbox_required');
  let prior=null;try{prior=dao.findRecordById('entity_apply_audit',auditId)}catch(_){}
  if(prior){if(prior.getString('operation_key')!==key||prior.getString('actor')!==auth.id||prior.getString('payload_hash')!==hash)throw new Error('idempotency_conflict');result=JSON.parse(prior.getString('result_json'));result.outcome='already_applied';return}
  const registry=dao.findRecordById('source_registry',d.registry_id);
  if(registry.getBool('is_manually_edited')||registry.getInt('revision')!==d.expected_revision||registry.getString('usability')!==d.expected_usability)throw new Error('source_revision_conflict');
  if(state.getInt('read_epoch')>=2147483647||state.getInt('generation')>=2147483647)throw new Error('writer_counter_exhausted');
  const before=JSON.parse(JSON.stringify(registry.publicExport()));
  registry.set('usability',d.usability);registry.set('reason',d.reason);registry.set('revision',d.expected_revision+1);dao.saveRecord(registry);
  state.set('read_epoch',state.getInt('read_epoch')+1);state.set('generation',state.getInt('generation')+1);dao.saveRecord(state);
  result={outcome:'applied',operation_key:d.operation_key,registry_id:registry.id,revision:registry.getInt('revision'),generation:state.getInt('generation')};
  const audit=new Record(dao.findCollectionByNameOrId('entity_apply_audit'));
  audit.set('id',auditId);audit.set('actor',auth.id);audit.set('operation_key',key);audit.set('payload_hash',hash);audit.set('before_json',JSON.stringify(before));audit.set('after_json',JSON.stringify(registry.publicExport()));audit.set('result_json',JSON.stringify(result));dao.saveRecord(audit);
 });return c.json(200,result)}catch(e){
  const code=String(e.message||e);
  if(code==='v2_not_enabled'||code==='sandbox_required'||code==='disabled_actor')return c.json(403,{error:code});
  return c.json(409,{error:code==='source_revision_conflict'||code==='idempotency_conflict'?code:'source_write_rejected'});
 }
});

// REST writers, including admin REST clients, cannot bypass an explicit v2 or frozen mode.
// Pre-schema fixtures have no state collection. After schema installation, a missing
// state record fails closed. Keep each JSVM hook self-contained.
onRecordBeforeCreateRequest((e)=>{const installed=$app.dao().findCollectionsByType('base').some(x=>x.name==='entity_write_state');if(!installed)return;let state;try{state=$app.dao().findRecordById('entity_write_state','v2state00000001')}catch(_){throw new ForbiddenError('write state unconfigured')}if(state.getString('mode')!=='legacy')throw new ForbiddenError('use transactional v2 writer')},'people','organisations','person_history','risk_records','coverage_memberships');
onRecordBeforeUpdateRequest((e)=>{const installed=$app.dao().findCollectionsByType('base').some(x=>x.name==='entity_write_state');if(!installed)return;let state;try{state=$app.dao().findRecordById('entity_write_state','v2state00000001')}catch(_){throw new ForbiddenError('write state unconfigured')}if(state.getString('mode')!=='legacy')throw new ForbiddenError('use transactional v2 writer')},'people','organisations','person_history','risk_records','coverage_memberships');
onRecordBeforeDeleteRequest((e)=>{const installed=$app.dao().findCollectionsByType('base').some(x=>x.name==='entity_write_state');if(!installed)return;let state;try{state=$app.dao().findRecordById('entity_write_state','v2state00000001')}catch(_){throw new ForbiddenError('write state unconfigured')}if(state.getString('mode')!=='legacy')throw new ForbiddenError('use transactional v2 writer')},'people','organisations','person_history','risk_records','coverage_memberships');

// Source, provenance and identity REST writes have no transactional read-epoch
// contract yet. Do not permit them in frozen/production mode: an old PB 0.22
// onModelAfterUpdate hook can report HTTP 400 after both writes have committed.
// Rehearsal remains open for legacy fixture staging; it cannot publish a cache.
const guardedEvidenceTables=['source_registry','sources','record_evidence','fact_verifications','identity_resolutions','entity_aliases','entity_unique_keys','coverage_groups'];
const guardEvidenceRest=(e)=>{
 const installed=$app.dao().findCollectionsByType('base').some(x=>x.name==='entity_write_state');
 if(!installed)return;
 let state;try{state=$app.dao().findRecordById('entity_write_state','v2state00000001')}catch(_){throw new ForbiddenError('write state unconfigured')}
 if(state.getString('mode')==='frozen'||state.getString('mode')==='relational_v2')throw new ForbiddenError('transactional evidence writer required');
};
onRecordBeforeCreateRequest(guardEvidenceRest,...guardedEvidenceTables);
onRecordBeforeUpdateRequest(guardEvidenceRest,...guardedEvidenceTables);
onRecordBeforeDeleteRequest(guardEvidenceRest,...guardedEvidenceTables);

// Mode transitions are monotonic after v2 activation. Frozen keeps reads available
// while both writer families are denied; it must never reopen legacy REST.
onRecordBeforeCreateRequest((e)=>{
 const mode=e.record.getString('mode');
 if(['legacy','frozen','relational_v2','v2_rehearsal'].indexOf(mode)<0)throw new ForbiddenError('invalid writer mode');
 if(mode==='relational_v2'||mode==='v2_rehearsal')e.record.set('v2_activated',true);
 e.record.set('read_epoch',0);
},'entity_write_state');
onRecordBeforeUpdateRequest((e)=>{
 const prior=$app.dao().findRecordById('entity_write_state',e.record.id);
 const mode=e.record.getString('mode');
 if(['legacy','frozen','relational_v2','v2_rehearsal'].indexOf(mode)<0)throw new ForbiddenError('invalid writer mode');
 const activated=prior.getBool('v2_activated')||prior.getString('mode')==='relational_v2'||prior.getString('mode')==='v2_rehearsal';
 if(activated&&mode==='legacy')throw new ForbiddenError('legacy mode cannot resume after v2 activation');
 if(activated||mode==='relational_v2'||mode==='v2_rehearsal')e.record.set('v2_activated',true);
 // Every mode boundary invalidates plans sealed before a freeze or activation.
 e.record.set('read_epoch',prior.getInt('read_epoch'));
 const previousGeneration=prior.getInt('generation');
 if(mode!==prior.getString('mode')){
  if(previousGeneration>=2147483647)throw new ForbiddenError('writer generation exhausted');
  e.record.set('generation',previousGeneration+1);
 }else e.record.set('generation',previousGeneration);
},'entity_write_state');
onRecordBeforeDeleteRequest((e)=>{
 const prior=$app.dao().findRecordById('entity_write_state',e.record.id);
 if(prior.getBool('v2_activated')||prior.getString('mode')==='relational_v2'||prior.getString('mode')==='v2_rehearsal')throw new ForbiddenError('activated writer state cannot be deleted');
},'entity_write_state');

// Named-user manual corrections are deliberately separate from source certification.
routerAdd('POST','/api/talent/v2/manual-edit',(c)=>{
 const info=$apis.requestInfo(c),auth=info.authRecord,d=info.data;
 if(!auth||auth.collection().name!=='users')return c.json(401,{error:'named_user_required'});
 const keys='collection,expected_revision,fields,operation_key,reason,target,version';
 const allow={people:['full_name','honorifics','nationality'],person_history:['role_title','role_title_raw','role_category']};
 if(Object.keys(d).sort().join(',')!==keys||d.version!=='manual-edit:v1'||!/^[a-f0-9]{32}$/.test(d.operation_key||'')||!/^[a-z0-9]{15}$/.test(d.target||'')||!Number.isSafeInteger(d.expected_revision)||d.expected_revision<0||!allow[d.collection]||typeof d.reason!=='string'||!d.reason.trim()||d.reason.length>1000||!d.fields||Array.isArray(d.fields)||typeof d.fields!=='object'||!Object.keys(d.fields).length)return c.json(400,{error:'invalid_request'});
 for(const k of Object.keys(d.fields))if(allow[d.collection].indexOf(k)<0||typeof d.fields[k]!=='string'||d.fields[k].length>2000||(['full_name','role_title'].indexOf(k)>=0&&!d.fields[k].trim()))return c.json(400,{error:'invalid_request'});
 const canonical=v=>{if(v===null||typeof v!=='object')return JSON.stringify(v);if(Array.isArray(v))return '['+v.map(canonical).join(',')+']';return '{'+Object.keys(v).sort().map(k=>JSON.stringify(k)+':'+canonical(v[k])).join(',')+'}'};
 const hash=$security.sha256(canonical(d)),key='manual:'+d.operation_key,auditId=$security.sha256(key).slice(0,15),actorKey='users:'+auth.id;
 let result;
 try{$app.dao().runInTransaction(dao=>{
  const user=dao.findRecordById('users',auth.id);if(user.getString('role')!=='admin')throw new Error('forbidden');
  const state=dao.findRecordById('entity_write_state','v2state00000001');
  if(state.getString('mode')!=='v2_rehearsal')throw new Error('v2_not_enabled');
  if(dao.findRecordsByFilter('talent_migration_sandbox','purpose = "relational-shadow-only"','',2,0).length!==1)throw new Error('sandbox_required');
  let previous=null;try{previous=dao.findRecordById('entity_apply_audit',auditId)}catch(_){}
  if(previous){if(previous.getString('actor')!==actorKey||previous.getString('payload_hash')!==hash||previous.getString('operation_key')!==key)throw new Error('idempotency_conflict');result=JSON.parse(previous.getString('result_json'));result.outcome='already_applied';return}
  const record=dao.findRecordById(d.collection,d.target);
  const schema=JSON.parse(JSON.stringify(record.collection().schema));
  for(const k of Object.keys(d.fields)){
   const field=schema.find(f=>f.name===k);
   if(!field||['text','select'].indexOf(field.type)<0)throw new Error('invalid_schema');
   const options=field.options||{};
   if(field.type==='select'&&(options.values||[]).indexOf(d.fields[k])<0)throw new Error('invalid_schema');
   if(field.type==='text'&&((options.max>0&&d.fields[k].length>options.max)||(options.min>0&&d.fields[k].length<options.min)))throw new Error('invalid_schema');
  }
  if(record.getInt('revision')!==d.expected_revision)throw new Error('revision_conflict');
  if(record.getInt('revision')>=9007199254740991)throw new Error('revision_conflict');
  if(Object.keys(d.fields).every(k=>record.getString(k)===d.fields[k]))throw new Error('no_change');
  const before=JSON.parse(JSON.stringify(record.publicExport()));
  for(const k of Object.keys(d.fields))record.set(k,d.fields[k]);
  record.set('is_manually_edited',true);record.set('revision',d.expected_revision+1);
  if(d.collection==='person_history')record.set('verification_status','unverified');
  dao.saveRecord(record);
  const persisted=dao.findRecordById(d.collection,record.id);
  if(Object.keys(d.fields).some(k=>persisted.getString(k)!==d.fields[k])||persisted.getInt('revision')!==d.expected_revision+1||!persisted.getBool('is_manually_edited'))throw new Error('persisted_value_mismatch');
  if(state.getInt('read_epoch')>=2147483647)throw new Error('read_epoch_exhausted');
  state.set('read_epoch',state.getInt('read_epoch')+1);dao.saveRecord(state);
  result={outcome:'applied',target_id:record.id,collection:d.collection,revision:record.getInt('revision'),operation_key:d.operation_key};
  const audit=new Record(dao.findCollectionByNameOrId('entity_apply_audit'));
  audit.set('id',auditId);audit.set('actor',actorKey);audit.set('operation_key',key);audit.set('payload_hash',hash);
  audit.set('before_json',JSON.stringify({record:before,reason:d.reason,request:d}));audit.set('after_json',JSON.stringify(record.publicExport()));audit.set('result_json',JSON.stringify(result));dao.saveRecord(audit);
 });return c.json(200,result)}catch(e){
  const code=String(e.message||e);
  if(code==='revision_conflict'||code==='idempotency_conflict')return c.json(409,{error:code});
  if(code==='forbidden'||code==='v2_not_enabled'||code==='sandbox_required')return c.json(403,{error:code});
  if(code==='no_change')return c.json(400,{error:code});
  return c.json(400,{error:'manual_edit_rejected'});
 }
});

// Old queue endpoints cannot schedule legacy writes after rehearsal authority switch.
onRecordBeforeCreateRequest((e)=>{const installed=$app.dao().findCollectionsByType('base').some(x=>x.name==='entity_write_state');if(!installed)return;let state;try{state=$app.dao().findRecordById('entity_write_state','v2state00000001')}catch(_){throw new ForbiddenError('write state unconfigured')}if(state.getString('mode')!=='legacy')throw new ForbiddenError('legacy maintenance disabled')},'maintenance_queue','deletions');
onRecordBeforeUpdateRequest((e)=>{const installed=$app.dao().findCollectionsByType('base').some(x=>x.name==='entity_write_state');if(!installed)return;let state;try{state=$app.dao().findRecordById('entity_write_state','v2state00000001')}catch(_){throw new ForbiddenError('write state unconfigured')}if(state.getString('mode')!=='legacy')throw new ForbiddenError('legacy maintenance disabled')},'maintenance_queue','deletions');
onRecordBeforeDeleteRequest((e)=>{const installed=$app.dao().findCollectionsByType('base').some(x=>x.name==='entity_write_state');if(!installed)return;let state;try{state=$app.dao().findRecordById('entity_write_state','v2state00000001')}catch(_){throw new ForbiddenError('write state unconfigured')}if(state.getString('mode')!=='legacy')throw new ForbiddenError('legacy maintenance disabled')},'maintenance_queue','deletions');
