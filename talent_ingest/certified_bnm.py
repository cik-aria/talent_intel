"""BNM board certification from an exact official page; no network or writes."""
import re
from urllib.parse import urlsplit
from .artifacts import load_snapshot
from .pocketbase import checksum

ORG_ID = 'ORG00300'
COMPANY = 'Bank Negara Malaysia'
URL = 'https://www.bnm.gov.my/governance/bod'
ADAPTER = 'bnm-board-certified-v1'


def website_matches(value):
    p = urlsplit(value or '')
    return p.scheme == 'https' and p.netloc in ('www.bnm.gov.my', 'bnm.gov.my') and p.path in ('', '/') and not p.query and not p.fragment


def build_result(manifest, org_id):
    bundle = load_snapshot(manifest)
    if org_id != ORG_ID or bundle['org_id'] != ORG_ID or bundle['company'] != COMPANY:
        raise ValueError('BNM source entity mismatch')
    if not website_matches(bundle['website']):
        raise ValueError('BNM registered source website mismatch')
    pages = [p for p in bundle['pages'] if p['url'] == URL]
    if len(pages) != 1:
        raise ValueError('BNM exact official board page missing or duplicated')
    page = pages[0]
    text = page['content']
    markers = ('## BOD intro', '### Board Members', '## BOD details')
    if any(text.splitlines().count(m) != 1 for m in markers):
        raise ValueError('BNM section markers missing or duplicated')
    intro, start, end = [text.index(m) for m in markers]
    if not intro < start < end:
        raise ValueError('BNM section order invalid')
    introduction = text[intro:start]
    if not re.search(r'^Board of Directors\s*$', introduction, re.M) or 'Central Bank of Malaysia Act 2009' not in introduction:
        raise ValueError('BNM entity-specific board introduction missing')
    section = text[start + len(markers[1]):end]
    if re.search(r'^\s*#{1,6}\s', section, re.M):
        raise ValueError('BNM unexpected subsection; cannot certify current board scope')
    from .local_rosters import bnm_rows
    rows, issues = bnm_rows(bundle)
    if issues or not rows:
        raise ValueError('BNM unsupported or damaged board rows')
    # Every non-image line in the bounded section must belong to a parsed pair.
    # Otherwise a plain-text historical/subsidiary heading could silently change
    # the meaning of later rows even though the page URL and outer markers match.
    remainder = section
    for row in rows:
        remainder = remainder.replace(row['evidence']['quote'], '', 1)
    for line in remainder.splitlines():
        line = line.strip()
        if line and not (line.startswith('[![') and re.search(
                r'\]\(https://www\.bnm\.gov\.my/governance/bod#bod[0-9]+\)$', line)):
            raise ValueError('BNM unparsed content inside board section')
    urls = [r['source_profile_url'] for r in rows]
    names = [r['source_display_name'].casefold() for r in rows]
    if len(set(urls)) != len(urls) or len(set(names)) != len(names):
        raise ValueError('BNM duplicated member name or anchor')
    return {'schema_version': 1, 'method': 'deterministic', 'adapter': ADAPTER,
            'status': 'source_extracted', 'org_id': ORG_ID, 'company': COMPANY,
            'source_manifest': bundle['manifest'], 'observed_at': page['fetched_at'],
            'rows': rows, 'content_fingerprint': checksum(rows),
            'coverage': 'board_section_only', 'provider_calls': 0, 'extraction_cost_usd': 0,
            'checks': {'source_fidelity': 'passed', 'entity_section': 'passed', 'database_update': 'not_applied'}}


def validate_registry(snapshot):
    orgs = [o for o in snapshot['collections']['organisations'] if o.get('org_id') == ORG_ID]
    if len(orgs) != 1 or orgs[0].get('name') != COMPANY or not website_matches(orgs[0].get('website')):
        raise ValueError('PocketBase BNM organisation binding missing, duplicated or changed')
    urls = [u.strip() for u in re.split(r'[|\r\n]+', orgs[0].get('leadership_url') or '')]
    if URL not in urls:
        raise ValueError('PocketBase BNM leadership URL not registered')


def match_board_rows(rows, people):
    """Add a board appointment only to a unique, corroborated existing identity.

    Anchor numbers are positions on the page, not stable person/appointment IDs.
    They must never resolve identity or select a role to overwrite.
    """
    from .local_verification import normalize_person_name, normalize_role_title, name_forms_for_person
    results = []
    for row in rows:
        matches = [(ref, p) for ref, p in sorted(people.items())
                   if normalize_person_name(row['source_display_name']) in name_forms_for_person(p)]
        item = {'source_row': row, 'identity_status': 'unmatched', 'candidates': [],
                'proposed_action': 'review_new_person', 'review_status': 'required'}
        for ref, person in matches:
            item['candidates'].append({'person_ref': ref, 'full_name': person['full_name'],
                                       'evidence': ['exact_normalised_name']})
        if len(matches) > 1:
            item.update(identity_status='ambiguous', proposed_action='review_identity')
        elif matches:
            ref, person = matches[0]
            roles = [r for r in person.get('roles', []) if r.get('org_id') == ORG_ID]
            current = [r for r in roles if r.get('is_current') is True
                       and r.get('status') in ('active', 'current')
                       and not r.get('end_date') and not r.get('ended_on')]
            boards = [r for r in roles if r.get('role_category') == 'board']
            # Only exactly one current, equal-title board is a confirmed no-op.
            # Historical boards and differing titles need appointment evidence.
            if len(boards) == 1 and boards[0] in current and normalize_role_title(boards[0].get('role_title', '')) == normalize_role_title(row['source_position']):
                action = 'no_change'
            elif boards:
                action = 'review_multiple_roles'
            elif current and all(r.get('role_category') in ('executive', 'management') for r in current):
                action = 'review_role_addition'
            else:
                action = 'review_role_scope'
            item.update(identity_status='candidate', candidate_person_ref=ref,
                        before_roles=current, comparison_roles=boards,
                        proposed_action=action, proposed_source_title=row['source_position'])
        results.append(item)
    return results
