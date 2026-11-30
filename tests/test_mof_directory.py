import unittest
from pathlib import Path

from talent_ingest.mof_directory import MOF_URL, mof_departments


ENDPOINT = {
    "url": MOF_URL,
    "purpose": "cohort_list",
    "authority_class": "primary",
    "discovery_scope": "agency",
    "adapter_version": "mof-departments:v1",
}


def card(name, url=None, extra=""):
    link = "" if url is None else (
        f'<div class="sppb-person-introtext"><a href="{url}" target="_blank">Website</a></div>'
    )
    return (
        '<div class="sppb-addon sppb-addon-person">'
        '<div class="sppb-addon-content">'
        f'{extra}<div class="sppb-person-information">'
        f'<span class="sppb-person-name">{name}</span></div>{link}'
        '</div></div>'
    )


def page(departments, agencies=None, departments_title="Departments", departments_subtitle="under Ministry of Finance"):
    agencies = agencies or card("Bursa Malaysia Berhad", "https://www.bursamalaysia.com")
    return (
        '<!doctype html><html><head>'
        f'<link rel="canonical" href="{MOF_URL}"></head><body>'
        '<main>'
        '<div class="sppb-addon sppb-addon-text-block">'
        f'<h2 class="sppb-addon-title">{departments_title}</h2>'
        f'<div class="sppb-addon-content">{departments_subtitle}</div></div>'
        f'{departments}'
        '<div class="sppb-addon sppb-addon-text-block">'
        '<h2 class="sppb-addon-title">Agencies</h2>'
        '<div class="sppb-addon-content">under Ministry of Finance</div></div>'
        f'{agencies}</main></body></html>'
    )


class MofDirectoryTests(unittest.TestCase):
    def test_extracts_only_department_cards_with_exact_evidence(self):
        content = page(
            card("Malaysia Treasury", "https://www.mof.gov.my")
            + card("Royal Malaysian Customs &amp; Excise", "http://www.customs.gov.my/")
        )

        result = mof_departments(ENDPOINT, {}, content)

        self.assertFalse(result["complete"])
        self.assertEqual([row["name_raw"] for row in result["rows"]], [
            "Malaysia Treasury",
            "Royal Malaysian Customs & Excise",
        ])
        for row in result["rows"]:
            self.assertEqual(row["registration_number"], "")
            self.assertEqual(row["jurisdiction"], "")
            self.assertEqual(row["group_key"], "agency")
            self.assertEqual(row["status"], "verified")
            self.assertEqual(row["effective_at"], "")
            self.assertEqual(row["website"], "")
            self.assertEqual(content[row["quote_start"]:row["quote_end"]], row["quote"])
            link = row["identity_link"]
            self.assertEqual(content[link["quote_start"]:link["quote_end"]], link["quote"])
        self.assertNotIn("Bursa Malaysia Berhad", [row["name_raw"] for row in result["rows"]])

    def test_endpoint_contract_must_match_exactly(self):
        content = page(card("Malaysia Treasury", "https://www.mof.gov.my"))
        patches = [
            {"url": MOF_URL + "/"},
            {"purpose": "roster"},
            {"authority_class": "secondary"},
            {"discovery_scope": "glc"},
            {"adapter_version": "mof-departments:v2"},
        ]
        for patch in patches:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                mof_departments({**ENDPOINT, **patch}, {}, content)

    def test_wrong_hidden_or_truncated_section_boundaries_fail_closed(self):
        valid = page(card("Malaysia Treasury", "https://www.mof.gov.my"))
        variants = [
            valid.replace('rel="canonical"', 'rel="alternate"', 1),
            valid.replace(">Departments</h2>", ">Divisions</h2>", 1),
            valid.replace(">Agencies</h2>", ">Bodies</h2>", 1),
            valid.replace('<h2 class="sppb-addon-title">Departments', '<h2 hidden class="sppb-addon-title">Departments', 1),
            valid.replace("</h2>", "", 1),
            valid[:valid.index('<div class="sppb-addon sppb-addon-text-block"><h2 class="sppb-addon-title">Agencies')],
        ]
        for content in variants:
            with self.subTest(content=content), self.assertRaises(ValueError):
                mof_departments(ENDPOINT, {}, content)

    def test_ignores_suppressed_records_and_links_without_reassigning_links(self):
        departments = (
            '<script>' + card("Script Department", "https://script.example") + '</script>'
            '<nav>' + card("Navigation Department", "https://nav.example") + '</nav>'
            '<div hidden>' + card("Hidden Department", "https://hidden.example") + '</div>'
            + card(
                "Visible Department",
                None,
                '<div aria-hidden="true"><a href="https://hidden-link.example">Hidden link</a></div>',
            )
            + card("Second Department", "https://second.example")
        )

        rows = mof_departments(ENDPOINT, {}, page(departments))["rows"]

        self.assertEqual([row["name_raw"] for row in rows], ["Visible Department", "Second Department"])
        self.assertIsNone(rows[0]["identity_link"])
        self.assertEqual(rows[1]["identity_link"]["url"], "https://second.example")

    def test_rejects_ambiguous_card_content(self):
        duplicate_name = card("First", "https://first.example").replace(
            '</div><div class="sppb-person-introtext">',
            '<span class="sppb-person-name">Second</span></div><div class="sppb-person-introtext">',
        )
        duplicate_link = card("First", "https://first.example").replace(
            '</div></div>',
            '<a href="https://other.example">Other</a></div></div>',
            1,
        )
        for departments in (duplicate_name, duplicate_link):
            with self.subTest(departments=departments), self.assertRaises(ValueError):
                mof_departments(ENDPOINT, {}, page(departments))

    def test_rejects_nested_markup_in_name_evidence(self):
        departments = card("Visible <span>Nested</span> Department", "https://visible.example")
        with self.assertRaises(ValueError):
            mof_departments(ENDPOINT, {}, page(departments))

    def test_malformed_hidden_markup_cannot_expose_records(self):
        departments = (
            '<div hidden><span>Hidden</br></div>'
            + card("Must Stay Suppressed", "https://hidden.example")
        )
        with self.assertRaises(ValueError):
            mof_departments(ENDPOINT, {}, page(departments))

    _capture = Path(__file__).resolve().parents[1] / "var" / "directory_sources" / "mof-agencies.html"

    @unittest.skipUnless(_capture.exists(), "immutable MOF capture is not present")
    def test_actual_capture_replays_five_departments(self):
        capture = self._capture
        content = capture.read_text(encoding="utf-8")

        rows = mof_departments(ENDPOINT, {}, content)["rows"]

        self.assertEqual(len(rows), 5)
        self.assertEqual(rows[0]["name_raw"], "Malaysia Treasury")
        self.assertEqual(rows[-1]["name_raw"], "Langkawi Development Authority")
        self.assertTrue(all(row["identity_link"] for row in rows))
        self.assertNotIn("Bursa Malaysia Berhad", [row["name_raw"] for row in rows])


if __name__ == "__main__":
    unittest.main()
