import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from talent_ingest import local_verification as lv

ROOT = Path(__file__).resolve().parents[1]


def make_person(ref, full_name, honorifics='', roles=None, revision=1):
    return {'id': ref, 'full_name': full_name, 'name_honorifics': honorifics,
            'roles': roles or [], 'revision': revision}


def make_row(name, position, *, sha256, quote, start=0, end=None, url='https://example.com/board'):
    end = end if end is not None else len(quote)
    return {'source_display_name': name, 'source_position': position,
            'section': 'unverified', 'verification_status': 'candidate_only',
            'evidence': [{'source_url': url, 'observed_at': '2026-09-15T00:00:00Z',
                          'sha256': sha256, 'source_manifest': 'x', 'start_char': start,
                          'end_char': end, 'quote': quote}]}


class BlobFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.patcher = mock.patch.object(lv, 'ROOT', self.tmp)
        self.patcher.start()
        self.addCleanup(self.patcher.stop)
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        original_make_row = make_row
        def captured_row(*args, **kwargs):
            from talent_ingest.artifacts import save_snapshot, utc_now
            row = original_make_row(*args, **kwargs)
            ev = row['evidence'][0]
            blob = self.tmp / 'var/ingestion/blobs' / ev['sha256'] / 'document.md'
            if blob.exists():
                observed = utc_now()
                manifest = save_snapshot(self.tmp / 'var/ingestion', company='Example',
                    org_id='ORG00001', website='https://example.com', pages=[{
                        'url': ev['source_url'], 'content': blob.read_text(encoding='utf-8'),
                        'fetched_at': observed}], failures=[])
                ev.update(source_manifest=str(manifest), observed_at=observed)
            return row
        patcher = mock.patch(__name__ + '.make_row', side_effect=captured_row)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_blob(self, content):
        raw = content.encode('utf-8')
        sha = hashlib.sha256(raw).hexdigest()
        path = self.tmp / 'var' / 'ingestion' / 'blobs' / sha / 'document.md'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return sha


class Honorifics(unittest.TestCase):
    def test_common_honorifics_stripped(self):
        for raw in ("Tan Sri Dato' Zeti Akhtar Aziz", 'Datuk Zeti Akhtar Aziz',
                    'YBhg Tan Sri Dato’ Sri Zeti Akhtar Aziz'):
            self.assertEqual(lv.normalize_person_name(raw), lv.normalize_person_name('Zeti Akhtar Aziz'))

    def test_apostrophe_unicode_variants_fold_identically(self):
        self.assertEqual(lv.normalize_person_name("Dato’ Ahmad Zaki"),
                          lv.normalize_person_name("Dato' Ahmad Zaki"))

    def test_honorific_like_substring_inside_a_name_is_not_stripped(self):
        # "Irwan" must not lose "Ir" - the loop only matches a full token at a word boundary.
        self.assertEqual(lv.normalize_person_name('Irwan Serigar'), lv.strip_honorifics('Irwan Serigar').casefold())
        self.assertIn('irwan', lv.normalize_person_name('Irwan Serigar'))

    def test_different_people_stay_distinct_after_honorific_stripping(self):
        self.assertNotEqual(lv.normalize_person_name('Dato Sri Ahmad'),
                             lv.normalize_person_name('Dato Sri Ahmad Bin Yaakob'))

    def test_name_forms_for_person_includes_honorific_prefixed_form(self):
        person = make_person('p1', 'Zeti Akhtar Aziz', honorifics='Tan Sri')
        forms = lv.name_forms_for_person(person)
        self.assertIn(lv.normalize_person_name('Zeti Akhtar Aziz'), forms)
        self.assertIn(lv.normalize_person_name('Tan Sri Zeti Akhtar Aziz'), forms)


class EvidenceIntegrity(BlobFixture):
    def test_matching_offsets_and_quote_pass(self):
        sha = self.write_blob('Header\n\n**Jane Tan**  Group CEO\n')
        row = make_row('Jane Tan', 'Group CEO', sha256=sha, quote='**Jane Tan**  Group CEO',
                        start=8, end=8 + len('**Jane Tan**  Group CEO'))
        ok, reason, _ = lv.verify_evidence_entry(row['evidence'][0])
        self.assertTrue(ok, reason)

    def test_tampered_offset_is_rejected(self):
        sha = self.write_blob('Header\n\n**Jane Tan**  Group CEO\n')
        row = make_row('Jane Tan', 'Group CEO', sha256=sha, quote='**Jane Tan**  Group CEO',
                        start=0, end=len('**Jane Tan**  Group CEO'))
        ok, reason, _ = lv.verify_evidence_entry(row['evidence'][0])
        self.assertFalse(ok)
        self.assertEqual(reason, 'offset_quote_mismatch')

    def test_stale_evidence_whose_blob_is_missing_is_rejected(self):
        row = make_row('Jane Tan', 'Group CEO', sha256='0' * 64, quote='x')
        ok, reason, _ = lv.verify_evidence_entry(row['evidence'][0])
        self.assertFalse(ok)
        self.assertEqual(reason, 'blob_unavailable_or_hash_mismatch')


class RowVerification(BlobFixture):
    def org(self, org_id='ORG00001', website='https://example.com', leadership_url=''):
        return {'org_id': org_id, 'website': website, 'leadership_url': leadership_url}

    def test_unknown_identity_is_held_not_guessed(self):
        sha = self.write_blob('**Somebody New** Director\n')
        row = make_row('Somebody New', 'Director', sha256=sha, quote='**Somebody New** Director',
                        end=len('**Somebody New** Director'))
        result = lv.verify_row(row, 'ORG00001', self.org(), {}, {}, set())
        self.assertEqual(result['outcome'], 'held_unknown_identity')

    def test_same_name_different_person_is_ambiguous_not_a_guess(self):
        sha = self.write_blob('**Ahmad Bin Ali** Director\n')
        row = make_row('Ahmad Bin Ali', 'Director', sha256=sha, quote='**Ahmad Bin Ali** Director',
                        end=len('**Ahmad Bin Ali** Director'))
        people = {'p1': make_person('p1', 'Ahmad Bin Ali'), 'p2': make_person('p2', 'Ahmad Bin Ali')}
        index = lv.build_name_index(people)
        result = lv.verify_row(row, 'ORG00001', self.org(), people, index, set())
        self.assertEqual(result['outcome'], 'held_ambiguous_identity')
        self.assertEqual(sorted(result['candidate_person_ids']), ['p1', 'p2'])

    def test_unique_name_match_without_corroborating_role_is_held(self):
        sha = self.write_blob('**Jane Tan** Director\n')
        row = make_row('Jane Tan', 'Director', sha256=sha, quote='**Jane Tan** Director',
                        end=len('**Jane Tan** Director'))
        people = {'p1': make_person('p1', 'Jane Tan', roles=[])}
        index = lv.build_name_index(people)
        result = lv.verify_row(row, 'ORG00001', self.org(), people, index, set())
        self.assertEqual(result['outcome'], 'held_insufficient_evidence')
        self.assertEqual(result['reason'], 'unique_name_match_but_no_corroborating_role_at_this_org_in_pb')

    def test_different_title_is_not_assumed_same_appointment(self):
        sha = self.write_blob('**Jane Tan** Group Chief Executive Officer\n')
        quote = '**Jane Tan** Group Chief Executive Officer'
        row = make_row('Jane Tan', 'Group Chief Executive Officer', sha256=sha, quote=quote, end=len(quote))
        existing_role = {'org_id': 'ORG00001', 'role_title': 'Chief Executive Officer',
                          'role_category': 'executive', 'is_current': True, 'status': 'current'}
        people = {'p1': make_person('p1', 'Jane Tan', roles=[existing_role])}
        index = lv.build_name_index(people)
        result = lv.verify_row(row, 'ORG00001', self.org(), people, index, set())
        self.assertEqual(result['outcome'], 'held_insufficient_evidence')
        self.assertEqual(result['reason'], 'different_title_does_not_prove_same_appointment')

    def test_partial_roster_never_touches_unrelated_existing_roles(self):
        other_role = {'org_id': 'ORG99999', 'role_title': 'Trustee', 'role_category': 'board',
                       'is_current': True, 'status': 'current'}
        this_role = {'org_id': 'ORG00001', 'role_title': 'Director', 'role_category': 'board',
                     'is_current': True, 'status': 'current'}
        sha = self.write_blob('**Jane Tan** Director\n')
        quote = '**Jane Tan** Director'
        row = make_row('Jane Tan', 'Director', sha256=sha, quote=quote, end=len(quote))
        people = {'p1': make_person('p1', 'Jane Tan', roles=[other_role, this_role])}
        index = lv.build_name_index(people)
        result = lv.verify_row(row, 'ORG00001', self.org(), people, index, set())
        self.assertEqual(result['outcome'], 'held_organisation_scope')
        self.assertEqual(people['p1']['roles'], [other_role, this_role])
        self.assertNotIn('proposed_operation', result)

    def test_committee_membership_is_held_and_distinct_from_executive(self):
        sha = self.write_blob('**Jane Tan** Director, Member of Audit Committee\n')
        quote = '**Jane Tan** Director, Member of Audit Committee'
        row = make_row('Jane Tan', 'Director, Member of Audit Committee', sha256=sha, quote=quote, end=len(quote))
        people = {'p1': make_person('p1', 'Jane Tan', roles=[{'org_id': 'ORG00001', 'role_title': 'Director',
                                                               'role_category': 'board', 'is_current': True}])}
        index = lv.build_name_index(people)
        result = lv.verify_row(row, 'ORG00001', self.org(), people, index, set())
        self.assertEqual(result['outcome'], 'held_role_currency')
        self.assertIn('committee', result['reason'])

    def test_alternate_director_is_held_and_distinct_from_committee(self):
        self.assertEqual(lv.classify_role_category('Alternate Director to Encik Ahmad'), 'alternate')
        self.assertNotEqual(lv.classify_role_category('Alternate Director to Encik Ahmad'),
                             lv.classify_role_category('Member, Nomination Committee'))

    def test_historical_section_heading_holds_role_currency(self):
        content = '## Former Directors\n\n**Jane Tan** Director\n'
        quote = '**Jane Tan** Director'
        start = content.index(quote)
        sha = self.write_blob(content)
        row = make_row('Jane Tan', 'Director', sha256=sha, quote=quote, start=start, end=start + len(quote))
        people = {'p1': make_person('p1', 'Jane Tan', roles=[{'org_id': 'ORG00001', 'role_title': 'Director',
                                                               'role_category': 'board', 'is_current': True}])}
        index = lv.build_name_index(people)
        result = lv.verify_row(row, 'ORG00001', self.org(), people, index, set())
        self.assertEqual(result['outcome'], 'held_role_currency')
        self.assertEqual(result['reason'], 'row_appears_under_a_former_past_retired_section_heading')

    def test_current_section_heading_is_not_flagged_historical(self):
        content = '## Board of Directors\n\n**Jane Tan** Director\n'
        quote = '**Jane Tan** Director'
        start = content.index(quote)
        sha = self.write_blob(content)
        row = make_row('Jane Tan', 'Director', sha256=sha, quote=quote, start=start, end=start + len(quote))
        people = {'p1': make_person('p1', 'Jane Tan', roles=[{'org_id': 'ORG00001', 'role_title': 'Director',
                                                               'role_category': 'board', 'is_current': True}])}
        index = lv.build_name_index(people)
        result = lv.verify_row(row, 'ORG00001', self.org(), people, index, set())
        self.assertEqual(result['outcome'], 'held_organisation_scope')

    def test_shared_evidence_across_two_orgs_is_organisation_scope_held(self):
        sha = self.write_blob('**Jane Tan** Director\n')
        quote = '**Jane Tan** Director'
        row = make_row('Jane Tan', 'Director', sha256=sha, quote=quote, end=len(quote))
        people = {'p1': make_person('p1', 'Jane Tan', roles=[{'org_id': 'ORG00001', 'role_title': 'Director',
                                                               'role_category': 'board', 'is_current': True}])}
        index = lv.build_name_index(people)
        result = lv.verify_row(row, 'ORG00001', self.org(), people, index, {sha})
        self.assertEqual(result['outcome'], 'held_organisation_scope')
        self.assertEqual(result['reason'], 'evidence_shared_with_other_org_ids')

    def test_source_host_not_matching_registered_website_is_held(self):
        sha = self.write_blob('**Jane Tan** Director\n')
        quote = '**Jane Tan** Director'
        row = make_row('Jane Tan', 'Director', sha256=sha, quote=quote, end=len(quote),
                        url='https://example.com/board')
        people = {'p1': make_person('p1', 'Jane Tan', roles=[{'org_id': 'ORG00001', 'role_title': 'Director',
                                                               'role_category': 'board', 'is_current': True}])}
        index = lv.build_name_index(people)
        result = lv.verify_row(row, 'ORG00001', self.org(website='https://some-subsidiary-group.example'), people, index, set())
        self.assertEqual(result['outcome'], 'held_organisation_scope')
        self.assertEqual(result['reason'], 'source_host_not_registered_to_org_in_live_snapshot')

    def test_find_shared_evidence_shas_detects_the_etiqa_style_pattern(self):
        rows_by_org = {
            'ORG_GROUP': [make_row('A', 'Director', sha256='a' * 64, quote='q')],
            'ORG_SUB1': [make_row('B', 'Director', sha256='a' * 64, quote='q')],
            'ORG_SUB2': [make_row('C', 'Director', sha256='b' * 64, quote='q')],
        }
        self.assertEqual(lv.find_shared_evidence_shas(rows_by_org), {'a' * 64})

    def test_deterministic_rerun_same_input_same_output(self):
        sha = self.write_blob('**Jane Tan** Director\n')
        quote = '**Jane Tan** Director'
        row = make_row('Jane Tan', 'Director', sha256=sha, quote=quote, end=len(quote))
        people = {'p1': make_person('p1', 'Jane Tan', roles=[{'org_id': 'ORG00001', 'role_title': 'Director',
                                                               'role_category': 'board', 'is_current': True}])}
        index = lv.build_name_index(people)
        first = lv.verify_row(row, 'ORG00001', self.org(), people, index, set())
        second = lv.verify_row(row, 'ORG00001', self.org(), people, index, set())
        self.assertEqual(first, second)

    def test_pb_baseline_change_between_runs_changes_the_outcome_deterministically(self):
        sha = self.write_blob('**Jane Tan** Director\n')
        quote = '**Jane Tan** Director'
        row = make_row('Jane Tan', 'Director', sha256=sha, quote=quote, end=len(quote))
        people_before = {'p1': make_person('p1', 'Jane Tan', roles=[])}
        index_before = lv.build_name_index(people_before)
        before = lv.verify_row(row, 'ORG00001', self.org(), people_before, index_before, set())
        self.assertEqual(before['outcome'], 'held_insufficient_evidence')
        people_after = {'p1': make_person('p1', 'Jane Tan',
                        roles=[{'org_id': 'ORG00001', 'role_title': 'Director', 'role_category': 'board',
                                'is_current': True}])}
        index_after = lv.build_name_index(people_after)
        after = lv.verify_row(row, 'ORG00001', self.org(), people_after, index_after, set())
        self.assertEqual(after['outcome'], 'held_organisation_scope')

    def test_one_org_failure_does_not_affect_verification_of_another_row(self):
        # A row whose evidence blob is entirely missing must not raise or block sibling rows.
        good_sha = self.write_blob('**Jane Tan** Director\n')
        good_quote = '**Jane Tan** Director'
        good_row = make_row('Jane Tan', 'Director', sha256=good_sha, quote=good_quote, end=len(good_quote))
        bad_row = make_row('Ghost Person', 'Director', sha256='f' * 64, quote='missing')
        people = {'p1': make_person('p1', 'Jane Tan', roles=[{'org_id': 'ORG00001', 'role_title': 'Director',
                                                               'role_category': 'board', 'is_current': True}])}
        index = lv.build_name_index(people)
        org_result = lv.verify_organisation('ORG00001', [bad_row, good_row], self.org(), people, index, set())
        outcomes = [r['outcome'] for r in org_result['row_results']]
        self.assertEqual(outcomes, ['held_source_quality', 'held_organisation_scope'])


if __name__ == '__main__':
    unittest.main()
