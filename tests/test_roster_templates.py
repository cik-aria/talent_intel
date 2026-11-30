import unittest
from talent_ingest.roster_templates import extract_templates

class Templates(unittest.TestCase):
    def bundle(self, content, url='https://example.org/board-of-directors'):
        return {'website':'https://example.org', 'manifest':'manifest.json', 'pages':[
            {'url':url,'content':content,'sha256':'a'*64,'fetched_at':'2026-09-15T00:00:00Z'}]}
    def test_heading_position_and_link_cards(self):
        text='## Jane Example\n\nChairman\n\n### John Example\n\n##### Position:\n\n##### Independent Director\n\n[Mary Example](https://example.org/mary)\n\nChief Financial Officer'
        rows,_=extract_templates(self.bundle(text))
        self.assertEqual(len(rows),3)
        for row in rows:
            ev=row['evidence'][0]
            self.assertEqual(ev['quote'],text[ev['start_char']:ev['end_char']])
    def test_no_prose_history_navigation_or_image_names(self):
        text='## Board Members\n\nIndependent Director\n\nJane Example\n\nWas appointed Chief Executive in 2010\n\n![John Example](https://example.org/photo)\n\nChairman'
        rows,_=extract_templates(self.bundle(text));self.assertEqual(rows,[])
    def test_news_test_subdomain_and_other_entity_excluded(self):
        for url in ['https://example.org/news/board-change','https://test.example.org/board','https://other.org/board']:
            rows,_=extract_templates(self.bundle('Jane Example\n\nDirector',url));self.assertEqual(rows,[])
    def test_large_sources_not_truncated(self):
        rows,_=extract_templates(self.bundle(('unrelated text\n'*15000)+'\n## Jane Example\n\nDirector'))
        self.assertEqual(len(rows),1)
    def test_duplicate_cards_preserve_evidence(self):
        rows,_=extract_templates(self.bundle(('## Jane Example\n\nDirector\n\n')*2))
        self.assertEqual(len(rows),1);self.assertEqual(len(rows[0]['evidence']),2)
    def test_error_page_excluded(self):
        rows,_=extract_templates(self.bundle('# Error 404\n\nJane Example\n\nDirector'));self.assertEqual(rows,[])

    def test_biography_and_organisation_false_pairs_are_rejected(self):
        for name, role in [
            ('Present Appointments','Chairperson of Board Audit Committee'),
            ('Asian Institute of Chartered Bankers','Chief Internal Auditors Networking Group'),
            ('Mr. Chia is the brother of Dr. Chia Song Kun','Director'),
            ('Master of Engineering from University of Cambridge','He is the Director'),
            ('Other Positions','Group Executive Director')]:
            rows,_=extract_templates(self.bundle(name+'\n\n'+role));self.assertEqual(rows,[])
    def test_nested_heading_link_is_cleaned(self):
        rows,_=extract_templates(self.bundle('[### Jane Example](https://example.org/jane)\n\nChief Executive Officer'))
        self.assertEqual(rows[0]['source_display_name'],'Jane Example')

    def test_table_cells_and_inline_bold_names(self):
        text='| **Jane Example** Chief Executive Officer | **Mary Other**<br>**Binti Example** Chief Financial Officer |\n[**John Example** Independent Director](https://example.org/john)'
        rows,_=extract_templates(self.bundle(text))
        self.assertEqual(len(rows),3)
        self.assertEqual(rows[1]['source_display_name'],'Mary Other Binti Example')
        self.assertEqual(rows[2]['source_position'],'Independent Director')
        for row in rows:
            for e in row['evidence']:
                self.assertEqual(e['quote'],text[e['start_char']:e['end_char']])

    def test_career_history_bullet_fragments_are_not_names(self):
        # Found live in ORG00548 (MISC Berhad): a bio's own "- Title, Company" career-history
        # bullets were being read as a name/role pair. Neither line is a person's name.
        for text in [
            '- Principal, BCG\n- Project Manager & Consultant, BCG\n',
            '- Global Public Affairs Lead, Nestle S.A.\n\n- Group Director, Corporate Affairs, Communications and Wellness, Nestle (Malaysia) Berhad\n',
            '- Advisor, PETRONAS\n- Senior Vice President, Group Human Resource Management, PETRONAS\n',
        ]:
            rows, _ = extract_templates(self.bundle(text))
            self.assertEqual(rows, [], text)

    def test_section_heading_and_demographic_fragments_are_not_names(self):
        # Found live: a section heading ("Reporting Procedure", "NCIA AUDITCOMMITTEE") or a
        # qualification/demographic fragment ("BSc (Hons), USA", "Malaysian, Male") sitting next
        # to unrelated role-shaped text must never become a roster row.
        cases = [
            ('Reporting Procedure', 'The Chairman of the Committee shall report the proceedings of each Committee’s meeting to the Board.'),
            ('NCIA AUDITCOMMITTEE', 'Chairman'),
            ('BSc (Hons), USA', 'Independent Non-Executive Director'),
            ('Malaysian, Male', 'Chairman/Non-Independent Non-Executive Director'),
        ]
        for name, role in cases:
            rows, _ = extract_templates(self.bundle(name + '\n\n' + role))
            self.assertEqual(rows, [], name)

    def test_prose_role_starting_with_an_article_is_rejected(self):
        # Found live in ORG00508/ORG00735 (a REIT manager's "Sustainable Development" pull-quote)
        # and ORG00681 (a governance-policy "Reporting Procedure" clause): both are full sentences
        # that happen to contain a role keyword ("Manager", "Chairman"), not a job title. A real
        # title never opens with an article.
        text = ('Sustainable Development\n\nThe Manager strives to achieve sustainable development by '
                'focusing on safeguarding people’s health, operating the business responsibly, '
                'protecting the environment, and fostering good relationships with the communities '
                'in which the Manager operates.')
        rows, _ = extract_templates(self.bundle(text))
        self.assertEqual(rows, [])

    def test_academic_title_prefixed_real_name_is_still_accepted(self):
        # Regression guard: a fix that added 'associate' to the name-rejection list (to catch
        # "Principal, BCG"-style bio fragments) was reverted after diffing extraction output
        # found it wrongly dropped a genuine candidate from ORG00545 (MSU Health) with this exact
        # shape - an academic title prefixing a real name is common in this corpus and must not be
        # treated the same as a bare career-history fragment.
        text = '## Adjunct Associate Professor Keith Lim Hsiu Chin\n\nGroup Chief Medical Officer'
        rows, _ = extract_templates(self.bundle(text))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['source_display_name'], 'Adjunct Associate Professor Keith Lim Hsiu Chin')
        self.assertEqual(rows[0]['source_position'], 'Group Chief Medical Officer')

    def test_damaged_role_text_is_held_not_silently_presented(self):
        # Consistent with is_name's existing � rejection (see test_corrupt_source_name_is_held
        # in test_local_rosters.py for the BNM adapter's equivalent): a role containing a Unicode
        # replacement character means the source was damaged/undecodable there, and must not be
        # silently presented as a clean candidate value.
        text = '## Jane Example\n\nChairman� of the Board'
        rows, _ = extract_templates(self.bundle(text))
        self.assertEqual(rows, [])

    def test_same_person_two_different_roles_both_retained(self):
        # "Duplicate cards with multiple roles": unlike test_duplicate_cards_preserve_evidence
        # (the SAME name+role pair repeated, merged into one row with multiple evidence entries),
        # the SAME person appearing with two DIFFERENT roles on the page must produce two distinct
        # rows - collapsing them would silently drop one of the person's real roles.
        text = '## Jane Example\n\nChairman\n\n## Jane Example\n\nChief Executive Officer'
        rows, _ = extract_templates(self.bundle(text))
        self.assertEqual(len(rows), 2)
        positions = {row['source_position'] for row in rows}
        self.assertEqual(positions, {'Chairman', 'Chief Executive Officer'})

    def test_incomplete_name_or_role_pairs_produce_no_row(self):
        # A name with no adjacent role text, and role-shaped text with no preceding name, must
        # never be paired into a row - there is nothing to safely infer the missing half from.
        rows, _ = extract_templates(self.bundle('## Jane Example\n\nSome unrelated closing remarks.'))
        self.assertEqual(rows, [])
        rows, _ = extract_templates(self.bundle('Independent Non-Executive Director\n\nJane Example'))
        self.assertEqual(rows, [])
