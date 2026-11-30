"""Local, source-specific roster extraction. No network or model clients."""
import re
from .artifacts import load_snapshot
from .deterministic import build_result

BNM_URL = 'https://www.bnm.gov.my/governance/bod'

def bnm_rows(bundle):
    pages = [p for p in bundle['pages'] if p['url'].rstrip('/') == BNM_URL]
    if len(pages) != 1:
        raise ValueError('BNM board source missing or duplicated')
    page = pages[0]
    text = page['content']
    start, end = '### Board Members', '## BOD details'
    if text.count(start) != 1 or text.count(end) != 1:
        raise ValueError('BNM board section structure changed')
    section = text.split(start, 1)[1].split(end, 1)[0]
    pattern = r'^\[([^\]\n]+)\]\((https://www\.bnm\.gov\.my/governance/bod#bod[0-9]+)\)\s*\n\s*([^\n]+)'
    pairs = list(re.finditer(pattern, section, re.M))
    links = re.findall(r'^\[[^!\]\n][^\]\n]*\]\(https://www\.bnm\.gov\.my/governance/bod#bod[0-9]+\)', section, re.M)
    if not pairs or len(pairs) != len(links):
        raise ValueError('BNM name/role pair coverage mismatch')
    roles = {'Chairperson', 'Ex Officio Member', 'Independent Non-Executive Member'}
    rows, issues = [], []
    for match in pairs:
        name, url, role = match.groups()
        name, role = name.strip(), role.strip()
        if role not in roles or '\ufffd' in name or len(name.split()) < 2:
            issues.append('Unsupported role or damaged source name: ' + name)
            continue
        rows.append({'source_display_name': name, 'source_position': role, 'section': 'board',
                     'identity_status': 'unresolved', 'source_profile_url': url,
                     'evidence': {'source_url': page['url'], 'observed_at': page['fetched_at'],
                                  'sha256': page['sha256'], 'source_manifest': bundle['manifest'],
                                  'quote': match.group(0)}})
    return rows, issues

def extract_local(manifest, org_id):
    bundle = load_snapshot(manifest)
    if bundle['org_id'] != org_id:
        raise ValueError('source organisation mismatch')
    base = {'org_id': org_id, 'company': bundle['company'], 'source_manifest': bundle['manifest'],
            'method': 'deterministic', 'provider_calls': 0, 'extraction_cost_usd': 0,
            'database_update': 'not_applied', 'identity_resolution': 'pending'}
    if org_id == 'ORG00417':
        result = build_result(manifest, org_id)
        result.update(base)
        return result
    if org_id == 'ORG00300':
        rows, issues = bnm_rows(bundle)
        return {**base, 'adapter': 'bnm-board-v1', 'status': 'held' if issues else 'source_extracted',
                'rows': rows, 'issues': issues, 'coverage': 'board_section_only',
                'reason': 'source_text_damaged' if issues else 'identity_verification_required'}
    from .roster_templates import extract_templates
    rows, pages = extract_templates(bundle)
    return {**base, 'adapter': 'markdown-roster-cards-v1',
            'status': 'candidates_extracted' if rows else 'held',
            'reason': 'scope_and_identity_verification_required' if rows else 'no_supported_roster_structure',
            'coverage': 'unverified', 'rows': rows, 'page_results': pages}
