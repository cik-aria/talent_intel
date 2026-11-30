"""Read-only person proposals using the existing full-database identity resolver."""
from copy import deepcopy
import re
from urllib.parse import urlsplit
from .entity_apply import CONTRACT, validate_operation
from .source_registry import fingerprint


def _proof(ref):
    return (isinstance(ref,dict) and set(ref)=={'source','quote','quote_start','quote_end'}
        and isinstance(ref['source'],str) and re.fullmatch('[a-z0-9]{15}',ref['source'])
        and isinstance(ref['quote'],str) and bool(ref['quote'].strip())
        and type(ref['quote_start']) is int and type(ref['quote_end']) is int
        and ref['quote_start'] >= 0 and ref['quote_end']-ref['quote_start']==len(ref['quote']))


def plan_person(resolver, observation, fields, proofs, *, now):
    """Return an unsealed proposal; never persist identity, aliases or person records.

    The injected resolver must be the configured EntityResolver, not model advice.
    Downstream staging must recheck identities/baselines and certify every field.
    """
    base={'certification':'pending','database_update':'not_applied','stage_ready':False}
    def hold(reason):
        return {**base,'outcome':'held','reason':reason}
    if not isinstance(observation,dict) or observation.get('entity_type')!='person':
        return hold('person_observation_required')
    if not isinstance(fields,dict) or not fields or not set(fields)<={'full_name','honorifics','nationality'}:
        return hold('unsupported_person_fields')
    if any(not isinstance(v,str) or not v.strip() or len(v)>2048 for v in fields.values()):
        return hold('nonempty_raw_text_required')
    refs=observation.get('evidence')
    if not isinstance(refs,list) or not refs or not all(_proof(r) for r in refs):
        return hold('invalid_identity_evidence')
    if not isinstance(proofs,dict) or set(proofs)!=set(fields) or any(not _proof(p) or p not in refs for p in proofs.values()):
        return hold('exact_bound_field_proofs_required')
    try:
        decision=deepcopy(resolver.resolve(deepcopy(observation),now=now))
    except ValueError:
        return hold('identity_resolution_failed')
    if (decision.get('entity_type')!='person' or decision.get('method')!='deterministic'
            or decision.get('observation')!=observation or decision.get('contradictions')):
        return hold('deterministic_uncontradicted_identity_required')
    outcome=decision.get('outcome')
    wanted=deepcopy(fields)
    target_id='';revision=0
    if outcome=='matched':
        target_id=decision.get('selected_id')
        if not isinstance(target_id,str) or not re.fullmatch('[a-z0-9]{15}',target_id):
            return hold('invalid_selected_person')
        target=resolver.registry.get('people',target_id)
        candidates=decision.get('candidates',[])
        if (decision.get('candidate_count')!=1 or len(candidates)!=1 or candidates[0].get('id')!=target_id
                or target.get('id')!=target_id or target.get('is_manually_edited')):
            return hold('ambiguous_or_protected_person')
        revision=target.get('revision')
        if type(revision) is not int or candidates[0].get('revision')!=revision:
            return hold('stale_person_revision')
        if 'full_name' in wanted and wanted['full_name']!=target.get('full_name'):
            return hold('canonical_name_change_requires_policy')
        wanted={key:value for key,value in wanted.items() if target.get(key)!=value}
        if not wanted:
            return {**base,'outcome':'no_change','person_id':target_id}
        operation='update_person'
    elif outcome=='new_candidate':
        if not {ref['source'] for ref in refs} <= {proof['source'] for proof in proofs.values()}:
            return hold('identity_sources_missing_from_field_proofs')
        if decision.get('candidate_count')!=0 or decision.get('candidates')!=[] or decision.get('selected_id')!='':
            return hold('new_person_search_not_clear')
        if fields.get('full_name')!=observation.get('name_raw'):
            return hold('raw_name_required_for_new_person')
        try:
            profile=urlsplit(observation.get('profile_url',''))
            eligible=(profile.scheme=='https' and bool(profile.hostname) and not profile.username
                      and not profile.password and profile.port in (None,443) and profile.path not in ('','/')
                      and not profile.query and not profile.fragment)
        except (TypeError,ValueError):
            eligible=False
        if not eligible:
            return hold('stable_profile_observation_required')
        operation='create_person'
    else:
        return hold('identity_unresolved')
    op=dict(version=CONTRACT['version'],operation=operation,target=target_id,
            expected_revision=revision,fields=wanted)
    try:
        validate_operation(op)
    except ValueError:
        return hold('invalid_person_operation')
    return {**base,'outcome':'proposed','operation':op,
            'proofs':{key:deepcopy(proofs[key]) for key in wanted},
            'identity_decision':decision,'identity_fingerprint':fingerprint(decision),
            'identity_persistence_required':operation=='create_person',
            'reason':'downstream_identity_and_field_certification_required'}
