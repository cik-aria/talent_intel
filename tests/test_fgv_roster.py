import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from talent_ingest.artifacts import save_snapshot, utc_now
from talent_ingest.fgv_roster import (
    BOARD_URL, MANAGEMENT_URL, extract_fgv,
)


def card(slug, name, role, target=None, *, second_target=None, extra="", hidden=""):
    target = target or (
        "https://www.fgvholdings.com/wp-admin/admin-ajax.php?"
        f"action=my_team_profile&post_id={slug}&nonce=abc&term=30"
    )
    second_target = target if second_target is None else second_target
    return f"""
<div class="vc_col-md-4 bod-col" {hidden}>
  <div class="team-wrap">
    <div class="thumb-img">
      <a id="{slug}" data-fancybox data-type="ajax" data-src="{target}" href="javascript:;">
        <img src="/{slug}.jpg">
      </a>
    </div>
    <div class="bod-team-name">
      <h4><a data-fancybox data-type="ajax" data-src="{second_target}" href="javascript:;">
        {name}<span class="fgv-icon"></span>
      </a></h4>
      <div class="team-pos">{role}</div>
    </div>
    {extra}
  </div>
</div>"""


def html_page(section, cards, *, duplicate_heading=False):
    if section == "board":
        title, heading, wrapper = (
            "Board of Directors - FGV Holdings Berhad",
            "Board of Directors", "bodwrapper ch-smwrapper",
        )
    else:
        title, heading, wrapper = (
            "Senior Management - FGV Holdings Berhad",
            "Senior Management", "smwrapper ch-smwrapper",
        )
    extra_heading = f"<h2>{heading}</h2>" if duplicate_heading else ""
    return (
        f"<!DOCTYPE html><html><head><title>{title}</title></head><body>"
        f'<h2>{heading}</h2>{extra_heading}<div class="vc_row {wrapper}">'
        + "".join(cards) + "</div></body></html>"
    )


def bundle(content, url=BOARD_URL, *, company="FGV Holdings Berhad"):
    return {
        "company": company,
        "org_id": "ORG00514",
        "website": "https://www.fgvholdings.com",
        "manifest": "C:/captures/manifest.json",
        "pages": [{
            "url": url, "fetched_at": "2026-09-21T01:20:54Z",
            "sha256": "a" * 64, "content": content,
        }],
    }


class FgvRosterTests(unittest.TestCase):
    @patch("talent_ingest.fgv_roster.load_snapshot")
    def test_extracts_decoded_fields_and_exact_raw_evidence(self, load):
        content = html_page("board", [
            card("101", "Dato&#8217; Example", "<div>Chairman</div><div>Independent Director</div>"),
            card("102", "Jane Example", "Non-Executive Director"),
        ])
        load.return_value = bundle(content)
        result = extract_fgv("manifest.json")

        self.assertEqual(result["adapter"], "fgv-leadership-html-v1")
        self.assertEqual(result["coverage"], "unverified")
        self.assertEqual(len(result["rows"]), 2)
        row = result["rows"][0]
        self.assertEqual(row["source_display_name"], "Dato’ Example")
        self.assertEqual(row["source_position"], "Chairman Independent Director")
        self.assertEqual(row["section"], "board")
        self.assertEqual(row["identity_status"], "unresolved")
        self.assertFalse(row["profile_target_is_identity_key"])
        self.assertIn("action=my_team_profile", row["source_profile_url"])

        evidence = row["evidence"]
        self.assertEqual(evidence["quote"], content[evidence["start_char"]:evidence["end_char"]])
        for field in evidence["fields"].values():
            self.assertEqual(field["quote"], content[field["start_char"]:field["end_char"]])
        self.assertIn("Dato&#8217; Example", evidence["fields"]["name"]["quote"])
        self.assertIn("<div>Chairman</div>", evidence["fields"]["position"]["quote"])

    @patch("talent_ingest.fgv_roster.load_snapshot")
    def test_management_scope_uses_exact_allowlist_and_heading(self, load):
        content = html_page("management", [card("201", "Jane Example", "Group Director").replace("term=30", "term=29")])
        load.return_value = bundle(content, MANAGEMENT_URL)
        row = extract_fgv("manifest.json")["rows"][0]
        self.assertEqual(row["section"], "management")

    @patch("talent_ingest.fgv_roster.load_snapshot")
    def test_rejects_disagreeing_duplicate_profile_targets(self, load):
        content = html_page("board", [
            card("101", "Jane Example", "Director", second_target="https://example.test/other"),
        ])
        load.return_value = bundle(content)
        with self.assertRaisesRegex(ValueError, "profile targets disagree"):
            extract_fgv("manifest.json")

    @patch("talent_ingest.fgv_roster.load_snapshot")
    def test_rejects_hidden_invalid_or_duplicate_cards(self, load):
        cases = [
            ([card("101", "Jane Example", "Director", hidden="hidden")], "hidden"),
            ([card("101", "", "Director")], "name"),
            ([card("101", "Jane Example", "")], "position"),
            ([card("101", "Jane Example", "Director")] * 2, "duplicate"),
        ]
        for cards, message in cases:
            with self.subTest(message=message):
                load.return_value = bundle(html_page("board", cards))
                with self.assertRaisesRegex(ValueError, message):
                    extract_fgv("manifest.json")

    @patch("talent_ingest.fgv_roster.load_snapshot")
    def test_rejects_scope_company_org_page_and_heading_drift(self, load):
        valid = html_page("board", [card("101", "Jane Example", "Director")])
        cases = [
            (bundle(valid, "https://www.fgvholdings.com/other"), "allowlisted"),
            (bundle(valid, company="FGV Holdings"), "company"),
            ({**bundle(valid), "org_id": "OTHER"}, "organisation"),
            ({**bundle(valid), "website": "https://example.test"}, "website"),
            ({**bundle(valid), "pages": bundle(valid)["pages"] * 2}, "one page"),
            (bundle(html_page("board", [card("101", "Jane Example", "Director")], duplicate_heading=True), BOARD_URL), "heading"),
        ]
        for value, message in cases:
            with self.subTest(message=message):
                load.return_value = value
                with self.assertRaisesRegex(ValueError, message):
                    extract_fgv("manifest.json")

    @patch("talent_ingest.fgv_roster.load_snapshot")
    def test_rejects_hidden_ancestor_or_heading_and_commented_heading(self, load):
        valid = html_page("board", [card("101", "Jane Example", "Director")])
        hidden_ancestor = valid.replace(
            '<div class="vc_row bodwrapper ch-smwrapper">',
            '<section hidden><div class="vc_row bodwrapper ch-smwrapper">',
        ).replace("</div></body>", "</div></section></body>")
        hidden_heading = valid.replace("<h2>Board of Directors</h2>", "<h2 hidden>Board of Directors</h2>")
        commented_heading = valid.replace("<h2>Board of Directors</h2>", "<!-- <h2>Board of Directors</h2> -->")
        for content, message in (
            (hidden_ancestor, "hidden"),
            (hidden_heading, "heading"),
            (commented_heading, "heading"),
        ):
            with self.subTest(message=message):
                load.return_value = bundle(content)
                with self.assertRaisesRegex(ValueError, message):
                    extract_fgv("manifest.json")

    @patch("talent_ingest.fgv_roster.load_snapshot")
    def test_rejects_indirect_name_selector_and_nonexact_profile_urls(self, load):
        valid_card = card("101", "Jane Example", "Director")
        indirect = valid_card.replace("<h4><a ", "<h4><span><a ").replace("</a></h4>", "</a></span></h4>")
        cases = [(html_page("board", [indirect]), "missing name")]
        base_target = "https://www.fgvholdings.com/wp-admin/admin-ajax.php?action=my_team_profile&post_id=101&nonce=abc&term=30"
        for target in (
            base_target + "&extra=x",
            base_target + "#fragment",
            base_target.replace("www.fgvholdings.com", "user@www.fgvholdings.com"),
            base_target.replace("www.fgvholdings.com", "www.fgvholdings.com:443"),
        ):
            cases.append((html_page("board", [card("101", "Jane Example", "Director", target=target)]), "invalid profile target"))
        for content, message in cases:
            with self.subTest(message=message):
                load.return_value = bundle(content)
                with self.assertRaisesRegex(ValueError, message):
                    extract_fgv("manifest.json")

    @patch("talent_ingest.fgv_roster.load_snapshot")
    def test_quoted_greater_than_does_not_shift_raw_offsets(self, load):
        raw_card = card("101", "Jane Example", "Director")
        raw_card = raw_card.replace("<h4><a ", '<h4><a data-note="x>y" ')
        raw_card = raw_card.replace('<div class="team-pos">', '<div data-note="x>y" class="team-pos">')
        content = html_page("board", [raw_card])
        load.return_value = bundle(content)
        row = extract_fgv("manifest.json")["rows"][0]
        evidence = row["evidence"]
        self.assertEqual(evidence["quote"], content[evidence["start_char"]:evidence["end_char"]])
        self.assertEqual("Jane Example", row["source_display_name"])
        self.assertEqual("Director", row["source_position"])
        for field in evidence["fields"].values():
            self.assertEqual(field["quote"], content[field["start_char"]:field["end_char"]])

    def test_real_loader_rejects_expired_and_hash_tampered_captures(self):
        content = html_page("board", [card("101", "Jane Example", "Director")])
        with tempfile.TemporaryDirectory() as tmp:
            manifest = save_snapshot(
                Path(tmp), company="FGV Holdings Berhad", org_id="ORG00514",
                website="https://www.fgvholdings.com",
                pages=[{"url": BOARD_URL, "fetched_at": utc_now(), "content": content}],
                failures=[],
            )
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data["pages"][0]["fetched_at"] = "2000-01-01T00:00:00Z"
            manifest.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "stale"):
                extract_fgv(manifest)
        with tempfile.TemporaryDirectory() as tmp:
            manifest = save_snapshot(
                Path(tmp), company="FGV Holdings Berhad", org_id="ORG00514",
                website="https://www.fgvholdings.com",
                pages=[{"url": BOARD_URL, "fetched_at": utc_now(), "content": content}],
                failures=[],
            )
            data = json.loads(manifest.read_text(encoding="utf-8"))
            blob = Path(tmp) / "blobs" / data["pages"][0]["sha256"] / "document.md"
            blob.write_bytes(blob.read_bytes() + b"x")
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                extract_fgv(manifest)

    @patch("talent_ingest.fgv_roster.load_snapshot")
    def test_rejects_card_outside_expected_scope_wrapper(self, load):
        content = html_page("board", [card("101", "Jane Example", "Director")])
        content = content.replace("bodwrapper ch-smwrapper", "other-wrapper")
        load.return_value = bundle(content)
        with self.assertRaisesRegex(ValueError, "scope wrapper"):
            extract_fgv("manifest.json")


class FgvSavedCaptureReplayTests(unittest.TestCase):
    ROOT = Path(__file__).resolve().parents[1]
    BOARD = ROOT / "var/leadership_url_review/group_a/runs/66d24420704249f9836261599111c458/manifest.json"
    MANAGEMENT = ROOT / "var/leadership_url_review/group_a/runs/508830c577bd4591822722af9b50a0b4/manifest.json"

    @unittest.skipUnless(os.getenv("RUN_FGV_CAPTURE_TESTS") == "1" and BOARD.is_file() and MANAGEMENT.is_file(), "set RUN_FGV_CAPTURE_TESTS=1 with private captures")
    def test_saved_verified_captures_are_held_for_hidden_body_context(self):
        artifact_loader = __import__("talent_ingest.artifacts", fromlist=["load_snapshot"]).load_snapshot
        for manifest in (self.BOARD, self.MANAGEMENT):
            bundle = artifact_loader(manifest)
            content = bundle["pages"][0]["content"]
            body_tag = re.search(r'<body\b[^>]*>', content, re.I)
            self.assertIsNotNone(body_tag, "body tag missing")
            self.assertRegex(body_tag.group(0), r'class=["\'][^"\']*\bhidden\b')
            with self.assertRaisesRegex(ValueError, "hidden_page_context"):
                extract_fgv(manifest)



if __name__ == "__main__":
    unittest.main()
