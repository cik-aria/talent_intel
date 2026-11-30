import unittest
from talent_ingest.artifacts import check_source_content


def nav_padding(n_words=250):
    # Realistic site-wide navigation/footer markdown chrome, pushing real content well past
    # the first 600 characters - the exact shape of gap that let ORG00635's 404 body slip
    # past a header-only check.
    return ' '.join(f'[Nav Item {i}](https://example.com/{i})' for i in range(n_words))


class TruePositives(unittest.TestCase):
    def test_404_heading_within_header_still_caught(self):
        with self.assertRaises(ValueError):
            check_source_content('# 404 Not Found\n\nThe page you requested could not be found.')

    def test_etiqa_style_404_body_beyond_first_600_chars_is_caught(self):
        # Reproduces the real corpus case (ORG00635, Etiqa Family Takaful): breadcrumb nav
        # markdown pushes the actual "## Page Not Found" body to roughly character 1450.
        content = (nav_padding() + '\n\n' +
                   '- [Home](https://www.etiqa.com.my/)\n'
                   '/- [About Us](https://www.etiqa.com.my/v2/about-us)\n\n'
                   '## Page Not Found\n\n'
                   'The page you are looking for does not exist.\n\n'
                   'Try searching for what you need:\n')
        self.assertGreater(content.index('## Page Not Found'), 600)
        with self.assertRaises(ValueError):
            check_source_content(content)

    def test_permission_denied_body_beyond_header_is_caught(self):
        content = nav_padding() + '\n\nYou do not have permission to view this page.\n'
        self.assertGreater(content.index('You do not have permission'), 600)
        with self.assertRaises(ValueError):
            check_source_content(content)

    def test_sharepoint_azure_ad_redirect_is_caught(self):
        content = (nav_padding() + '\n\nPlease wait while we redirect you to your '
                   "organization's sign-in page.\n")
        with self.assertRaises(ValueError):
            check_source_content(content)

    def test_header_markers_still_caught_as_before(self):
        with self.assertRaises(ValueError):
            check_source_content('403 Forbidden\n\nYou need permission to access this resource.')


class FalsePositives(unittest.TestCase):
    def test_recaptcha_footer_boilerplate_not_flagged(self):
        # Real corpus text from ORG00660 (Inta Bina) and ORG00694 (Aemulus): a genuine
        # director-profile page whose footer includes a reCAPTCHA widget. Both were
        # originally miscounted as challenge pages by an earlier, cruder classifier; the
        # actual page content is a real roster.
        content = (
            '##### Ong Chuin Tein\n\n###### Chief Operating Officer\n\n'
            '##### Yeoh Chee Keong\n\n###### Chief Financial Officer\n\n'
            'reCAPTCHA\n\nRecaptcha requires verification.\n\nprotected by **reCAPTCHA**\n'
        )
        self.assertEqual(check_source_content(content), content)

    def test_support_chat_widget_script_not_flagged(self):
        content = ('# Board of Directors\n\n**Jane Tan**  Chairman\n\n' +
                   nav_padding(300) +
                   '\n\n<script>window.chatWidget.init({provider:"Zendesk"})</script>\n'
                   'Need help? Chat with our support team.\n')
        self.assertEqual(check_source_content(content), content)

    def test_unrelated_prose_use_of_error_word_not_flagged(self):
        content = ('# Risk Management\n\n' + nav_padding(300) +
                   '\n\nThe Board reviews the error-tolerance policy annually and considers '
                   'operational risk reporting from management each quarter.\n')
        self.assertEqual(check_source_content(content), content)

    def test_sharepoint_public_page_with_ordinary_sign_in_nav_link_not_flagged(self):
        # Real corpus case (ORG00787, SSM): a public SharePoint commission-members page keeps
        # an ordinary "[Sign In]" staff-portal link in its navigation while still serving full
        # public biography content - this must NOT be treated as an authentication wall.
        content = (
            '[Sign In](https://www.ssm.com.my/_layouts/15/Authenticate.aspx?Source=%2FPages)\n\n'
            'MENU\n\n' + nav_padding(200) + '\n\n'
            '## Members of the Commission\n\n'
            "YBhg. Dato' Seri Mohd Sayuthi bin Bakar was appointed as a Commission Member on "
            '1 December 2023 and commencing from 1 March 2026, he was appointed as acting '
            'Chairman.\n'
        )
        self.assertEqual(check_source_content(content), content)

    def test_content_far_beyond_scan_window_is_not_scanned(self):
        # Bounded, not unbounded: an error phrase placed well past MAX_CONTENT_SCAN_CHARS is
        # deliberately not inspected - a genuine error body is never buried that deep, and an
        # unbounded scan would make this check scale with document size for no benefit.
        content = '# Board of Directors\n\n**Jane Tan**  Chairman\n\n' + ('x ' * 15000) + \
            '\n\nThe page you are looking for does not exist.\n'
        self.assertGreater(len(content), 20_000)
        self.assertEqual(check_source_content(content), content)


if __name__ == '__main__':
    unittest.main()
