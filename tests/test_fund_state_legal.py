import json
import unittest
from pathlib import Path

from talent_ingest.artifacts import load_snapshot
from talent_ingest.fund_state_legal import (
    PI_BRILLIANT_POLICY_URL,
    PI_BRILLIANT_ROOT_URL,
    SELGATE_URL,
    certified_fund_state_identity_adapters,
    pi_brilliant_identity,
    pi_brilliant_root_policy_link,
    selgate_identity,
)

ENDPOINT = {
    "url": SELGATE_URL,
    "purpose": "company_identity",
    "authority_class": "primary",
    "adapter_version": "selgate-legal:v1",
}
BODY = """<!doctype html><html><body>
<div id="footer-outer"><div id="footer-widgets">
<h4>Selgate Corporation Sdn Bhd (190684-D)</h4>
<p>Selgate is a wholly owned subsidiary of Perbadanan Kemajuan Negeri Selangor (PKNS).</p>
</div></div>
</body></html>"""
CAPTURE_ROOT = Path(__file__).resolve().parents[1] / "var" / "directory_sources" / "fund_state_workstream"
CAPTURE_POINTER = CAPTURE_ROOT / "selgate-identity-capture.json"


def envelope(body=BODY, **changes):
    payload = {
        "request_url": SELGATE_URL,
        "final_url": SELGATE_URL,
        "status": 200,
        "redirects": [],
        "html": body,
    }
    payload.update(changes)
    return json.dumps(payload, ensure_ascii=False)


class FundStateLegalTests(unittest.TestCase):
    def test_selgate_exact_published_identifier_and_quote(self):
        content = envelope()
        result = selgate_identity(ENDPOINT, {}, content)
        self.assertEqual(result["name_raw"], "Selgate Corporation Sdn Bhd")
        self.assertEqual(result["registration_number"], "190684-D")
        self.assertEqual(result["jurisdiction"], "MY")
        self.assertEqual(content[result["quote_start"]:result["quote_end"]], result["quote"])

    def test_selgate_scope_and_http_envelope_fail_closed(self):
        endpoint_changes = [
            {"url": "https://other.example/"},
            {"purpose": "cohort_list"},
            {"authority_class": "secondary"},
            {"adapter_version": "other:v1"},
        ]
        for change in endpoint_changes:
            with self.subTest(change=change), self.assertRaises(ValueError):
                selgate_identity({**ENDPOINT, **change}, {}, envelope())
        envelope_changes = [
            {"request_url": "https://other.example/"},
            {"final_url": "https://other.example/"},
            {"status": 403},
            {"redirects": [{"url": SELGATE_URL, "status": 301, "location": "https://other.example/"}]},
        ]
        for change in envelope_changes:
            with self.subTest(change=change), self.assertRaises(ValueError):
                selgate_identity(ENDPOINT, {}, envelope(**change))

    def test_hidden_obsolete_wrong_company_and_ambiguous_identifiers_are_rejected(self):
        variants = [
            BODY.replace('<div id="footer-outer">', '<div hidden id="footer-outer">'),
            BODY.replace('<body>', '<body aria-hidden="true">'),
            BODY.replace("<h4>", '<h4 style="display:none">'),
            BODY.replace('<div id="footer-widgets">', '<div id="footer-widgets" style="visibility: hidden">'),
            BODY.replace("Selgate Corporation", "Obsolete: Selgate Corporation"),
            BODY.replace("Selgate Corporation Sdn Bhd", "Other Corporation Sdn Bhd"),
            BODY.replace("</div></div>", "<h4>Other Sdn Bhd (999999-X)</h4></div></div>"),
            BODY.replace("</div></div>", "<h4>Selgate Corporation Sdn Bhd 198901001368</h4></div></div>"),
            BODY.replace("</div></div>", "<p>Company registration: 198901001368</p></div></div>"),
            BODY.replace("</div></div>", "<p>Company No. 999999-X</p></div></div>"),
            BODY.replace(
                '<div id="footer-outer">',
                '<h4>Selgate Corporation Sdn Bhd (190684-D)</h4><div id="footer-outer">',
            ).replace(
                '<div id="footer-widgets">\n<h4>Selgate Corporation Sdn Bhd (190684-D)</h4>',
                '<div id="footer-widgets">\n<h4>Other Corporation Sdn Bhd</h4>',
            ),
        ]
        for body in variants:
            with self.subTest(body=body), self.assertRaises(ValueError):
                selgate_identity(ENDPOINT, {}, envelope(body))

    def test_registry_exposes_only_certified_fund_state_family(self):
        self.assertEqual(certified_fund_state_identity_adapters(), {"selgate-legal:v1": selgate_identity})

    @unittest.skipUnless(CAPTURE_POINTER.exists(), "private SELGATE capture unavailable")
    def test_actual_selgate_capture_is_separate_from_synthetic_fixture(self):
        pointer = json.loads(CAPTURE_POINTER.read_text(encoding="utf-8"))
        self.assertEqual(pointer["url"], SELGATE_URL)
        self.assertTrue(pointer["fetched_at"])
        bundle = load_snapshot(Path(pointer["manifest"]))
        self.assertEqual(len(bundle["pages"]), 1)
        self.assertEqual(bundle["pages"][0]["url"], SELGATE_URL)
        self.assertEqual(bundle["pages"][0]["fetched_at"], pointer["fetched_at"])
        content = bundle["pages"][0]["content"]
        self.assertNotEqual(content, envelope())
        result = selgate_identity(ENDPOINT, {}, content)
        self.assertEqual(result["registration_number"], "190684-D")
        self.assertEqual(content[result["quote_start"]:result["quote_end"]], result["quote"])


PI_STATEMENT = "PI Brilliant Berhad (Company No. 263491-X), the owner of the website"
PI_BODY = f"""<!doctype html><html><body>
<main><p>The term PI Brilliant refers to {PI_STATEMENT}, whose registered office is in Selangor.</p>
<p>The term PI Brilliant refers to {PI_STATEMENT}, whose registered office is in Selangor.</p>
<footer>PI Brilliant Berhad (199301008754)</footer></main>
</body></html>"""
PI_ENDPOINT = {
    "url": PI_BRILLIANT_POLICY_URL,
    "purpose": "company_identity",
    "authority_class": "primary",
    "adapter_version": "pi-brilliant-legal:v1",
}
PI_CAPTURE_POINTER = CAPTURE_ROOT / "pi-brilliant-identity-capture.json"


def pi_envelope(body=PI_BODY, *, url=PI_BRILLIANT_POLICY_URL, **changes):
    payload = {"request_url": url, "final_url": url, "status": 200, "redirects": [], "html": body}
    payload.update(changes)
    return json.dumps(payload, ensure_ascii=False)


class PiBrilliantLegalTests(unittest.TestCase):
    def test_exact_duplicate_layout_returns_one_raw_legal_quote(self):
        content = pi_envelope()
        result = pi_brilliant_identity(PI_ENDPOINT, {}, content)
        self.assertEqual(result["name_raw"], "PI Brilliant Berhad")
        self.assertEqual(result["registration_number"], "263491-X")
        self.assertEqual(result["jurisdiction"], "MY")
        self.assertEqual(result["quote"], PI_STATEMENT)
        self.assertEqual(content[result["quote_start"]:result["quote_end"]], PI_STATEMENT)

    def test_scope_http_and_certified_duplicate_layout_fail_closed(self):
        for change in ({"url": PI_BRILLIANT_ROOT_URL}, {"purpose": "cohort_list"},
                       {"authority_class": "secondary"}, {"adapter_version": "other:v1"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                pi_brilliant_identity({**PI_ENDPOINT, **change}, {}, pi_envelope())
        for change in ({"request_url": PI_BRILLIANT_ROOT_URL}, {"final_url": PI_BRILLIANT_ROOT_URL},
                       {"status": 403}, {"redirects": [{"status": 301}]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                pi_brilliant_identity(PI_ENDPOINT, {}, pi_envelope(**change))
        variants = [
            PI_BODY.replace("<main>", "<main hidden>"),
            PI_BODY.replace("<main>", '<main class="hidden">'),
            PI_BODY.replace("<p>The term", '<p style="display:none">The term', 1),
            PI_BODY.replace("<p>The term", '<p aria-hidden="true">The term', 1),
            PI_BODY.replace(f"<p>The term PI Brilliant refers to {PI_STATEMENT}, whose registered office is in Selangor.</p>", "", 1),
            PI_BODY.replace("PI Brilliant Berhad", "Other Brilliant Berhad", 1),
            PI_BODY.replace("</main>", "<p>Company No. 999999-X</p></main>"),
            PI_BODY.replace("199301008754", "199901001234"),
            PI_BODY.replace("</main>", "<p>Registration 199901001234</p></main>"),
        ]
        for body in variants:
            with self.subTest(body=body), self.assertRaises(ValueError):
                pi_brilliant_identity(PI_ENDPOINT, {}, pi_envelope(body))

    def test_root_policy_link_is_visible_exact_and_offset_bound(self):
        root_body = f'<html><body><nav><a href="{PI_BRILLIANT_POLICY_URL}">Privacy</a>' \
                    f'<a href="{PI_BRILLIANT_POLICY_URL}">Privacy mobile</a></nav></body></html>'
        content = pi_envelope(root_body, url=PI_BRILLIANT_ROOT_URL)
        result = pi_brilliant_root_policy_link(content)
        self.assertEqual(content[result["quote_start"]:result["quote_end"]], result["quote"])
        for body in (root_body.replace("<nav>", "<nav hidden>"),
                     root_body.replace(PI_BRILLIANT_POLICY_URL, "https://example.test/privacy/", 1)):
            with self.subTest(body=body), self.assertRaises(ValueError):
                pi_brilliant_root_policy_link(pi_envelope(body, url=PI_BRILLIANT_ROOT_URL))

    @unittest.skipUnless(PI_CAPTURE_POINTER.exists(), "private PI Brilliant capture unavailable")
    def test_actual_root_to_policy_chain_and_legal_identity(self):
        pointer = json.loads(PI_CAPTURE_POINTER.read_text(encoding="utf-8"))
        bundle = load_snapshot(Path(pointer["manifest"]))
        self.assertEqual([page["url"] for page in bundle["pages"]], [PI_BRILLIANT_ROOT_URL, PI_BRILLIANT_POLICY_URL])
        self.assertEqual(len(pointer["pages"]), 2)
        for page, metadata in zip(bundle["pages"], pointer["pages"]):
            self.assertEqual(page["url"], metadata["url"])
            self.assertEqual(page["fetched_at"], metadata["fetched_at"])
            self.assertEqual(page["sha256"], metadata["capture_sha256"])
        link = pi_brilliant_root_policy_link(bundle["pages"][0]["content"])
        self.assertEqual(bundle["pages"][0]["content"][link["quote_start"]:link["quote_end"]], link["quote"])
        result = pi_brilliant_identity(PI_ENDPOINT, {}, bundle["pages"][1]["content"])
        self.assertEqual(result["registration_number"], "263491-X")
        self.assertEqual(bundle["pages"][1]["content"][result["quote_start"]:result["quote_end"]], result["quote"])


if __name__ == "__main__":
    unittest.main()
