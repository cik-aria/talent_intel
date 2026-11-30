"""Offline diagnostics for generic roster candidates; no database writes.

Replays candidate extraction from fresh, bound capture manifests. Resolves exact
identities against the PocketBase snapshot and reports source, identity and role
failures. Generic templates do not yet certify entity/section scope, so this
module produces held diagnostics, never load eligibility. Source-specific CIMB
and BNM adapters have separate paths. JSON flags cannot certify source scope.
"""
import hashlib
import json
import re
import unicodedata
from pathlib import Path

from .identity import normalize as _base_normalize
from .artifacts import load_snapshot as load_source_snapshot
from .roster_templates import extract_templates

ROOT = Path(__file__).resolve().parents[1]

# Honorifics observed in this codebase's own PB fixtures/tests (talent_ingest/pocketbase.py's
# `honorifics` field, tests/pb_fixtures.py, tests/test_identity_review.py's "Datuk" example,
# talent_ingest/cimb.py's `row.get('honorifics', '')`) plus the set the task itself names
# (Tan Sri, Dato', Datuk, YBhg) and their common Malay-administrative/religious-title
# neighbours. Sorted longest-first so a multi-word honorific ("Dato' Seri") is stripped whole
# rather than leaving a dangling "Seri" after a shorter prefix match ("Dato'") fires first.
HONORIFICS = sorted([
    "yang berbahagia", "yang amat berbahagia", "ybhg", "yab",
    "tan sri dato' seri", "tan sri dato' sri", "tan sri dato'", "tan sri datuk",
    "tan sri", "puan sri", "toh puan",
    "dato' seri diraja", "dato' seri", "dato' sri", "datin seri", "datin paduka",
    "datuk seri", "dato' paduka", "dato paduka",
    "dato'", "dato", "datin", "datuk",
    "tun", "tuan yang terutama",
    "ir. dr.", "ir dr", "prof. dr.", "prof dr", "assoc. prof. dr.", "assoc prof dr",
    "dr.", "dr", "prof.", "prof", "ir.", "ir",
    "encik", "puan", "cik", "tuan",
    "haji", "hajah", "h.j.", "hj.",
], key=len, reverse=True)

_APOSTROPHES = {"’": "'", "‘": "'", "´": "'", "`": "'", "ʼ": "'"}


def fold_apostrophes(value):
    for src, dst in _APOSTROPHES.items():
        value = value.replace(src, dst)
    return value


def strip_honorifics(value):
    """Strip a leading run of documented honorific tokens (case/apostrophe-insensitive).

    Only ever removes tokens anchored at the *start* of the string, one at a time, so a
    surname or given name that happens to contain an honorific-like substring elsewhere
    ("Irwan", "Drina") is never touched - the loop only matches a full token immediately
    followed by a word boundary/space, never a mid-word prefix.
    """
    text = fold_apostrophes(value).strip()
    changed = True
    while changed:
        changed = False
        lowered = text.lower()
        for token in HONORIFICS:
            token_folded = fold_apostrophes(token)
            if lowered.startswith(token_folded) and (
                len(text) == len(token_folded) or not text[len(token_folded)].isalnum()
            ):
                text = text[len(token_folded):].strip(" .,'")
                changed = True
                break
    return text


def normalize_person_name(value):
    """Whitespace/Unicode-normalised, honorific-stripped, case-folded name for comparison.

    Deliberately exact-match only (no fuzzy/similarity scoring): two names must normalise to
    the *same* string to be considered the same identity. This is the more conservative of
    the two options the task allows ("fuzzy matching may surface a candidate... but must
    never by itself be sufficient") - it never introduces a near-miss false positive that a
    similarity threshold could, at the cost of missing some genuine matches with spelling
    variants. Given the task's explicit correctness-over-coverage priority, that trade is
    intentional and is called out in the verification report rather than silently accepted.
    """
    return _base_normalize(strip_honorifics(str(value)))


def name_forms_for_person(person):
    """All normalised name forms a PocketBase person record could legitimately be matched
    under: the bare full_name, and honorifics+full_name concatenated (mirroring the existing
    approach in talent_ingest/identity.py's match_rows, so a source page that spells out an
    honorific inline still matches a person whose PB record keeps the honorific in a
    separate field)."""
    full = person.get('full_name', '')
    honorifics = person.get('name_honorifics') or person.get('honorifics') or ''
    forms = {normalize_person_name(full)}
    if honorifics:
        forms.add(normalize_person_name(honorifics + ' ' + full))
    return {f for f in forms if f}


def build_name_index(people):
    """normalised name -> set of person_ref for every distinct name form across the snapshot."""
    index = {}
    for ref, person in people.items():
        for form in name_forms_for_person(person):
            index.setdefault(form, set()).add(ref)
    return index


def person_org_roles(person, org_id):
    """Every role entry (any status/currency) this person's PB record carries at org_id.
    Used only as corroborating context for identity, and separately as the baseline a
    proposed role write would be compared/applied against - never as evidence of departure."""
    return [r for r in person.get('roles', []) if r.get('org_id') == org_id]


COMMITTEE_WORDS = re.compile(
    r'\b(committee|audit\s*(?:&|and)?\s*risk|nomination(?:\s*(?:&|and)\s*remuneration)?|'
    r'remuneration|risk\s*management\s*committee|excos?\b|exco\b)\b', re.I)
ALTERNATE_WORDS = re.compile(r'\balternate\b|\bnominee\s+director\b', re.I)
BOARD_WORDS = re.compile(r'\b(chair(?:man|person|woman)?|director|pengerusi|pengarah|ahli lembaga)\b', re.I)
EXEC_TITLE_WORDS = re.compile(
    r'\b(chief\s+\w+\s+officer|ceo|cfo|coo|cto|cio|president|group\s+ceo|managing\s+director|'
    r'ketua\s+pegawai|presiden)\b', re.I)
HISTORY_SECTION_HEADING = re.compile(
    r'^#{1,6}\s*(former|past|retired|ex[-\s]|alumni|non[-\s]?active|resigned)\b', re.I | re.M)


def classify_role_category(source_position):
    """Classify a raw extracted job-title string into a distinct, never-collapsed category.

    Returns one of: 'committee', 'alternate', 'board', 'executive', 'unspecified'. A title
    can read as both a committee membership and a directorship ("Director, Member of Audit
    Committee") - committee/alternate take priority because the task requires committee
    membership and alternate/nominee directorships to never be conflated with an executive
    appointment, even when the same string also names a board title.
    """
    if ALTERNATE_WORDS.search(source_position):
        return 'alternate'
    if COMMITTEE_WORDS.search(source_position):
        return 'committee'
    if EXEC_TITLE_WORDS.search(source_position) or re.search(
            r'\b(finance|financial|managing|operations?|human resources)\s+director\b', source_position, re.I):
        return 'executive'
    if BOARD_WORDS.search(source_position):
        return 'board'
    return 'unspecified'


def load_blob(sha256):
    blob = (ROOT / 'var' / 'ingestion' / 'blobs' / sha256 / 'document.md').resolve()
    if not blob.is_relative_to(ROOT / 'var' / 'ingestion' / 'blobs'):
        raise ValueError('evidence blob path escapes storage root')
    raw = blob.read_bytes()
    if hashlib.sha256(raw).hexdigest() != sha256:
        raise ValueError('evidence blob hash mismatch on disk')
    return raw.decode('utf-8')


def verify_evidence_entry(evidence):
    """Re-check one evidence entry against the immutable blob store, independent of whatever
    the extraction run held in memory - mirrors scripts/validate_evidence.py's own logic
    (same blob path convention, same sha256 recompute) but scoped to a single entry so a
    per-row verification pass can call it directly instead of shelling out."""
    if not isinstance(evidence, dict):
        return False, 'invalid_evidence_entry', None
    sha = evidence.get('sha256')
    if not isinstance(sha, str) or not re.fullmatch(r'[a-f0-9]{64}', sha):
        return False, 'missing_or_invalid_hash', None
    try:
        content = load_blob(sha)
    except (OSError, ValueError):
        return False, 'blob_unavailable_or_hash_mismatch', None
    quote = evidence.get('quote')
    if not isinstance(quote, str) or not quote:
        return False, 'missing_quote', content
    start, end = evidence.get('start_char'), evidence.get('end_char')
    if start is not None or end is not None:
        if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(content):
            return False, 'invalid_offsets', content
        if content[start:end] != quote:
            return False, 'offset_quote_mismatch', content
    elif quote not in content:
        return False, 'quote_not_found_in_blob', content
    return True, None, content


def verify_source_binding(row, org_id, cache=None):
    """Replay the candidate extractor from the cited capture, including original dates.

    This establishes source fidelity, not entity/appointment certification. The cache
    is scoped to one organisation pass; it must never be persisted across runs.
    """
    cache = cache if cache is not None else {}
    store = (ROOT / 'var' / 'ingestion').resolve()
    try:
        for ev in row['evidence']:
            path = Path(ev['source_manifest']).resolve()
            if not path.is_relative_to(store / 'runs'):
                return False, 'source_manifest_outside_capture_store'
            if path not in cache:
                bundle = load_source_snapshot(path)
                replayed, _ = extract_templates(bundle)
                cache[path] = (bundle, replayed)
            bundle, replayed = cache[path]
            if bundle['org_id'] != org_id:
                return False, 'source_manifest_org_mismatch'
            pages = [p for p in bundle['pages'] if p['url'] == ev.get('source_url')
                     and p['sha256'] == ev.get('sha256')
                     and p['fetched_at'] == ev.get('observed_at')]
            if len(pages) != 1:
                return False, 'source_manifest_metadata_mismatch'
            if not any(r['source_display_name'] == row['source_display_name']
                       and r['source_position'] == row['source_position']
                       and ev in r['evidence'] for r in replayed):
                return False, 'name_role_evidence_not_reproduced_from_source'
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return False, 'source_manifest_invalid: ' + str(exc)
    return True, None


def normalize_role_title(value):
    # Titles are not person names: never strip honorific-looking role tokens.
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def find_shared_evidence_shas(rows_by_org):
    """sha256 values that appear in more than one organisation's candidate rows.

    This is the generalised, deterministic form of the Etiqa-subsidiary problem the task
    flags by name: a single captured page cannot be trusted to represent more than one
    org_id's roster, however many distinct org_ids the extraction pipeline happened to run
    it against. Checked directly against this codebase's own 226-organisation output (see
    the verification report) and found real, non-hypothetical cases: e.g. ORG00627/00628/00629
    (Allianz Malaysia Berhad and two subsidiaries) all extracting rows from the exact same
    Allianz group board-of-directors page, and ORG00402/ORG00537 (two separate PocketBase
    organisation records both named "Maybank") sharing one captured page.
    """
    sha_orgs = {}
    for org_id, rows in rows_by_org.items():
        for row in rows:
            if not isinstance(row, dict):
                continue
            for ev in row.get('evidence', []) or []:
                sha = ev.get('sha256') if isinstance(ev, dict) else None
                if isinstance(sha, str):
                    sha_orgs.setdefault(sha, set()).add(org_id)
    return {sha for sha, orgs in sha_orgs.items() if len(orgs) > 1}


def _host(url):
    from urllib.parse import urlsplit
    return (urlsplit(url).hostname or '').removeprefix('www.').lower()


def organisation_scope_ok(row, org_record):
    """True only if every evidence source_url for this row shares a registered host with the
    org's *current* (live-snapshot) website or leadership_url. A shared top-level domain or a
    Malaysia-localised URL is deliberately NOT enough by itself - this checks the specific
    host, not merely that both are, say, ".com.my"."""
    if org_record is None:
        return False
    urls = re.split(r'[|\r\n]+', org_record.get('leadership_url') or '')
    registered_hosts = {_host(org_record.get('website') or '')} | {_host(u.strip()) for u in urls}
    registered_hosts.discard('')
    if not registered_hosts or not row.get('evidence'):
        return False
    for ev in row.get('evidence', []) or []:
        if _host(ev.get('source_url', '')) not in registered_hosts:
            return False
    return True


def verify_row(row, org_id, org_record, people, name_index, shared_shas, *, source_cache=None):
    """Verify one candidate row. Returns a full result dict; never raises for a bad row -
    every failure mode becomes a held_* outcome with a specific reason instead."""
    checks = []
    if not isinstance(row, dict) or any(not isinstance(row.get(k), str) or not row[k].strip()
            for k in ('source_display_name', 'source_position')):
        return {'org_id': org_id, 'outcome': 'held_source_quality', 'reason': 'malformed_candidate_row'}
    result = {
        'org_id': org_id,
        'source_display_name': row['source_display_name'],
        'source_position': row['source_position'],
        'pb_snapshot_authority': 'pocketbase',
    }

    # 1. Evidence integrity, re-checked independently of the extraction run's in-memory copy.
    evidence = row.get('evidence')
    if not isinstance(evidence, list) or not evidence or any(not isinstance(ev, dict) for ev in evidence):
        return dict(result, outcome='held_source_quality', reason='missing_or_invalid_evidence', checks=checks)
    for ev in evidence:
        ok, reason, _ = verify_evidence_entry(ev)
        checks.append({'check': 'evidence_integrity', 'source_url': ev.get('source_url'),
                        'sha256': ev.get('sha256'), 'passed': ok, 'detail': reason})
        if not ok:
            result.update(outcome='held_source_quality', reason=reason, checks=checks,
                           evidence=evidence)
            return result

    ok, reason = verify_source_binding(row, org_id, source_cache)
    if not ok:
        return dict(result, outcome='held_source_quality', reason=reason, checks=checks, evidence=evidence)

    # 2. Organisation scope.
    shared = {ev.get('sha256') for ev in evidence} & shared_shas
    scope_ok = organisation_scope_ok(row, org_record)
    checks.append({'check': 'organisation_scope', 'passed': bool(scope_ok and not shared),
                    'shared_with_other_orgs': bool(shared), 'host_registered': scope_ok})
    if shared:
        result.update(outcome='held_organisation_scope',
                       reason='evidence_shared_with_other_org_ids', checks=checks, evidence=evidence)
        return result
    if not scope_ok:
        result.update(outcome='held_organisation_scope',
                       reason='source_host_not_registered_to_org_in_live_snapshot',
                       checks=checks, evidence=evidence)
        return result

    # 3. Role category / currency. Committee and alternate roles are held, never collapsed
    # into an executive/board write; a preceding "Former"/"Past"/... heading in the same blob
    # holds the row as historical regardless of the extracted title text.
    category = classify_role_category(row['source_position'])
    checks.append({'check': 'role_category', 'category': category})
    if category == 'unspecified':
        return dict(result, outcome='held_role_currency', reason='role_category_not_certified',
                    checks=checks, evidence=evidence)
    if category in ('committee', 'alternate'):
        result.update(outcome='held_role_currency',
                       reason='committee_membership_or_alternate_directorship_not_an_executive_role',
                       checks=checks, evidence=evidence)
        return result
    historical = False
    for ev in evidence:
        start = ev.get('start_char')
        if not isinstance(start, int):
            continue
        try:
            content = load_blob(ev['sha256'])
        except (OSError, ValueError, KeyError):
            continue
        window = content[:start]
        if HISTORY_SECTION_HEADING.search(window):
            historical = True
            break
    checks.append({'check': 'historical_section_scan', 'flagged': historical})
    if historical:
        result.update(outcome='held_role_currency',
                       reason='row_appears_under_a_former_past_retired_section_heading',
                       checks=checks, evidence=evidence)
        return result

    # 4. Identity resolution.
    normalized = normalize_person_name(row['source_display_name'])
    matches = sorted(name_index.get(normalized, set()))
    checks.append({'check': 'identity_name_match', 'normalized_name': normalized,
                    'matched_person_refs': matches})
    if not matches:
        result.update(outcome='held_unknown_identity', reason='no_pocketbase_person_matches_name',
                       checks=checks, evidence=evidence)
        return result
    if len(matches) > 1:
        result.update(outcome='held_ambiguous_identity',
                       reason='multiple_pocketbase_people_share_this_normalised_name',
                       candidate_person_ids=matches, checks=checks, evidence=evidence)
        return result

    person_ref = matches[0]
    person = people[person_ref]
    existing_roles = person_org_roles(person, org_id)
    checks.append({'check': 'corroborating_context', 'existing_roles_at_org': len(existing_roles)})
    if not existing_roles:
        result.update(outcome='held_insufficient_evidence',
                       reason='unique_name_match_but_no_corroborating_role_at_this_org_in_pb',
                       candidate_person_id=person_ref, checks=checks, evidence=evidence)
        return result

    if person.get('is_manually_edited'):
        return dict(result, outcome='held_insufficient_evidence', reason='manual_record_protected', checks=checks)
    scoped = [r for r in existing_roles if r.get('role_category') == category
              and r.get('is_current') is True and r.get('status', 'current') == 'current'
              and not r.get('end_date') and not r.get('ended_on')]
    checks.append({'check': 'role_target_scope', 'scoped_existing_roles': len(scoped)})
    if len(scoped) > 1:
        result.update(outcome='held_insufficient_evidence', reason='role_target_not_unique',
                       candidate_person_id=person_ref, checks=checks, evidence=evidence)
        return result

    proposed_title = row['source_position']
    if scoped and normalize_role_title(scoped[0].get('role_title', '')) == normalize_role_title(proposed_title):
        operation, before = 'confirm_existing', scoped[0]
    elif scoped:
        return dict(result, outcome='held_insufficient_evidence',
                    reason='different_title_does_not_prove_same_appointment',
                    candidate_person_id=person_ref, checks=checks, evidence=evidence)
    else:
        # A corroborating role exists at this org but in a different category; do not
        # auto-add a second, differently-scoped role under this conservative pass.
        result.update(outcome='held_insufficient_evidence',
                       reason='no_matching_current_role_in_source_category',
                       candidate_person_id=person_ref, checks=checks, evidence=evidence)
        return result

    # Generic templates certify adjacency only. An editable row.section/flag or
    # registered host cannot establish which legal entity this roster represents.
    # Source-specific adapters must implement that contract before generic loading.
    return dict(result, outcome='held_organisation_scope',
                reason='entity_section_not_certified_by_source_adapter',
                candidate_person_id=person_ref, checks=checks, evidence=evidence)


def verify_organisation(org_id, rows, org_record, people, name_index, shared_shas):
    row_results, source_cache = [], {}
    for row in rows:
        try:
            row_results.append(verify_row(row, org_id, org_record, people, name_index,
                                          shared_shas, source_cache=source_cache))
        except Exception as exc:
            row_results.append({'org_id': org_id, 'outcome': 'held_source_quality',
                                'reason': 'row_verification_error', 'error': type(exc).__name__})
    return {'org_id': org_id, 'rows_checked': len(rows), 'row_results': row_results}
