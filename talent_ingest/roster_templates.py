"""Conservative markdown roster templates. Candidate evidence only, never PB writes."""
import html
import re
import unicodedata
from urllib.parse import urlsplit

ROLE = re.compile(r"\b(chair(?:man|person|woman)?|director|chief|ceo|cfo|coo|president|head|manager|secretary|commissioner|pengerusi|pengarah|ketua|presiden|setiausaha|pesuruhjaya|ahli lembaga)\b", re.I)
BAD_NAME = re.compile(r"\b(board|directors?|management|leadership|team|committee|corporate|read|more|view|profile|contact|about|group|company|berhad|bank|division|department|member|chief|chairman|president|officer|position|appointment|qualifications|experience|independent|executive|download|privacy|policy|lorem|ipsum|pengurusan|lembaga|jawatan|pengarah|pengerusi|ketua|"
                     # Institutional/career-history nouns: distinguish a person's name from a
                     # section heading, a bio-list bullet's own title fragment ("Principal, BCG"),
                     # or a demographic/qualification fragment ("Malaysian, Male").
                     # NOTE: 'associate' was tried here and reverted - it wrongly matched a real
                     # candidate's academic-title prefix ("Adjunct Associate Professor Keith Lim
                     # Hsiu Chin", ORG00545), confirmed by diffing extraction output before/after
                     # this whole change (see the audit note for output/local_extraction_results.md).
                     # Do not re-add 'associate' without re-running that diff.
                     r"development|procedure|programme|program|certification|sustainability|affairs|"
                     r"advisor|principal|consultant|coach|analyst|strategist|"
                     r"malaysian|chinese|indian|bumiputera|female|"
                     r"bsc|msc|mba|phd|llb|llm|hons|frcs|acca|cpa)\b", re.I)
BAD_NAME_SUBSTRING = re.compile(r"committee", re.I)  # catches concatenated compounds, e.g. "AUDITCOMMITTEE"
BAD_PAGE = re.compile(r"(?:^|/)(?:news|newsroom|media|press|announcement|annualreports?|wp-content|uploads|career|vacanc|test)(?:/|[-_])|\.(?:pdf|json)(?:$|[?#])", re.I)
ROSTER = re.compile(r"board|director|management|leadership|our-people|our-team|who-we-are|about|governance|corporate|pengurusan|lembaga|pengarah|organisasi|pengerusi", re.I)
HISTORY = re.compile(r"\b(former|past|previous|retired|resigned|deceased|appointed|appointment|joined|served|was|has been|bekas|bersara|dilantik)\b", re.I)

def clean(line):
    value = html.unescape(line.strip())
    value = re.sub(r'<br\s*/?>', ' ', value, flags=re.I)
    value = re.sub(r'^#{1,6}\s*', '', value)
    value = re.sub(r'^[-*]\s+', '', value)
    value = re.sub(r'\[([^\]]+)\]\([^\n]*\)', r'\1', value)
    value = value.strip('*_ \t\\')
    value = re.sub(r'^#{1,6}\s*', '', value)
    value = re.sub(r'\\+', ' ', value)
    return ' '.join(''.join(c for c in value if unicodedata.category(c) != 'Cf').split())

def is_name(value):
    if not 5 <= len(value) <= 110 or BAD_NAME.search(value) or BAD_NAME_SUBSTRING.search(value) or ROLE.search(value):
        return False
    if any(c in value for c in '[]<>:=|!#0123456789\ufffd'):
        return False
    if HISTORY.search(value) or re.search(r"\b(is|are|has|holds|the|of|for|from|with|at|since|master|bachelor|university|institute|positions?|appointments?|representative|budget|office|he|she|his|her|led|shared|should|must|degree|qualification|bankers)\b", value, re.I):
        return False
    words = value.split()
    particles = {'bin', 'binti', 'ibni', 'bt', 'a/l', 'a/p', 'al', 'de', 'van', 'der', '@'}
    return (2 <= len(words) <= 20 and sum(w[:1].isupper() for w in words) >= 2
            and all(w[:1].isupper() or w.lower() in particles or w.startswith('(') for w in words))

def is_role(value):
    # A job title is a noun phrase, never a sentence: it does not open with an article ("The
    # Manager strives to achieve...", "The Chairman of the Committee shall report..." are prose,
    # caught here after slipping past the length/keyword checks below), and titles seen in this
    # corpus - even long multi-committee ones - stay under ~25 words; a longer run is prose.
    if re.match(r'^(the|a|an)\b', value, re.I) or len(value.split()) > 25:
        return False
    return (3 <= len(value) <= 250 and bool(ROLE.search(value)) and not HISTORY.search(value)
            # A replacement character means the source text was damaged/undecodable at this spot -
            # consistent with is_name's existing rule, hold the row rather than silently present
            # corrupted text as a clean candidate.
            and not any(c in value for c in '[]<>0123456789�') and not value.endswith(('?', '/', ','))
            and not re.search(r'\b(he|she|his|her|is|was|has|responsible|overseeing|holds|served|networking|employees)\b', value, re.I)
            and ROLE.search(value).start() < 40)

def page_allowed(page, website):
    parsed, site = urlsplit(page['url']), urlsplit(website)
    host = (parsed.hostname or '').removeprefix('www.')
    if host != (site.hostname or '').removeprefix('www.') or host.startswith(('test.', 'dev.', 'staging.')):
        return False
    if BAD_PAGE.search(parsed.path):
        return False
    first = page['content'][:1200].lower()
    if any(x in first for x in ['# error 404', '# 404', 'access denied', 'page not found', 'verify you are human', 'just a moment']):
        return False
    return bool(ROSTER.search(parsed.path) or re.search(r'^#{1,3} .*?(board|leadership|management|pengurusan|directors)', first, re.M))

def extract_templates(bundle):
    candidates = {}
    page_results = []
    for page in bundle['pages']:
        if not page_allowed(page, bundle['website']):
            page_results.append({'url': page['url'], 'status': 'excluded_source_scope', 'rows': 0})
            continue
        lines = page['content'].splitlines(keepends=True)
        spans, offset = [], 0
        for line in lines:
            if line.strip(): spans.append((offset, offset + len(line), line.strip(), clean(line)))
            offset += len(line)
        count = 0
        # Explicit bold name followed by a role, including separate table cells.
        pattern = r'\*\*([^*\n]+)\*\*((?:\s*<br>\s*\*\*[^*\n]+\*\*)*)[ \t]+([^|\n]+)'
        for match in re.finditer(pattern, page['content']):
            name = clean(match.group(1) + ' ' + re.sub(r'\*\*', '', match.group(2)))
            role = clean(re.sub(r'\]\(https?://.*$', '', match.group(3)))
            if not is_name(name) or not is_role(role): continue
            key = (name.casefold(), role.casefold())
            evidence = {'source_url': page['url'], 'observed_at': page['fetched_at'],
                'sha256': page['sha256'], 'source_manifest': bundle['manifest'],
                'start_char': match.start(), 'end_char': match.end(), 'quote': match.group(0)}
            if key not in candidates:
                candidates[key] = {'source_display_name': name, 'source_position': role,
                    'identity_status': 'unresolved', 'section': 'unverified',
                    'verification_status': 'candidate_only', 'evidence': []}
            candidates[key]['evidence'].append(evidence)
            count += 1
        for i, (start, end, raw, name) in enumerate(spans):
            if not is_name(name): continue
            # Accept explicit names in headings, emphasis, profile links, or adjacent card text.
            j = i + 1
            if j < len(spans) and spans[j][3].lower().rstrip(':') in ('position', 'jawatan'):
                j += 1
            if j >= len(spans) or spans[j][0] - end > 100: continue
            role = spans[j][3]
            if not is_role(role): continue
            # Never cross images, paragraphs, or biography blocks to infer a role.
            if spans[j][2].startswith(('![', '[!')): continue
            role_end = spans[j][1]
            if j + 1 < len(spans) and spans[j+1][0] - role_end < 10:
                continuation = spans[j+1][3]
                if continuation.lower().startswith(('and ', '& ')) and len(role + continuation) <= 250:
                    role += ' ' + continuation
                    role_end = spans[j+1][1]
            quote = page['content'][start:role_end]
            key = (name.casefold(), role.casefold())
            evidence = {'source_url': page['url'], 'observed_at': page['fetched_at'],
                'sha256': page['sha256'], 'source_manifest': bundle['manifest'],
                'start_char': start, 'end_char': role_end, 'quote': quote}
            if key in candidates:
                if evidence not in candidates[key]['evidence']: candidates[key]['evidence'].append(evidence)
            else:
                candidates[key] = {'source_display_name': name, 'source_position': role,
                    'identity_status': 'unresolved', 'section': 'unverified',
                    'verification_status': 'candidate_only', 'evidence': [evidence]}
            count += 1
        page_results.append({'url': page['url'], 'status': 'matched' if count else 'unsupported_structure', 'rows': count})
    return list(candidates.values()), page_results
