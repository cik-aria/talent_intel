"""Company-specific legal identity evidence for fund/state workstreams."""
import json
import re
from html.parser import HTMLParser

SELGATE_URL = "https://selgatecorporation.com/"
SELGATE_NAME = "Selgate Corporation Sdn Bhd"
SELGATE_REGISTRATION = "190684-D"
_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}


class _SelgateFooter(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.found = 0
        self.ignored = []
        self.visibility = []
        self.heading = None
        self.headings = []
        self.text = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        hidden = (
            any(value for _, value in self.visibility)
            or "hidden" in attrs
            or attrs.get("aria-hidden", "").lower() == "true"
            or bool(re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", attrs.get("style", ""), re.I))
        )
        if tag not in _VOID_TAGS:
            self.visibility.append((tag, hidden))
        if hidden:
            return
        if tag in ("script", "style", "template", "noscript", "nav"):
            self.ignored.append(tag)
        if self.ignored:
            return
        if tag == "div":
            if attrs.get("id") == "footer-outer":
                self.found += 1
                self.depth += 1
            elif self.depth:
                self.depth += 1
        if self.depth and tag == "h4":
            if self.heading is not None:
                raise ValueError("nested SELGATE legal heading")
            self.heading = []

    def handle_endtag(self, tag):
        hidden = any(value for _, value in self.visibility)
        match = next((i for i in range(len(self.visibility) - 1, -1, -1) if self.visibility[i][0] == tag), None)
        if match is not None:
            self.visibility = self.visibility[:match]
        if hidden:
            return
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
            return
        if tag == "h4" and self.heading is not None:
            self.headings.append(" ".join("".join(self.heading).split()))
            self.heading = None
        if tag == "div" and self.depth:
            self.depth -= 1

    def handle_data(self, data):
        if self.ignored or any(value for _, value in self.visibility) or not self.depth:
            return
        self.text.append(data)
        if self.heading is not None:
            self.heading.append(data)


def selgate_identity(endpoint, source, content):
    """Extract the official SELGATE legal name and raw published registration number."""
    required = {
        "url": SELGATE_URL,
        "purpose": "company_identity",
        "authority_class": "primary",
        "adapter_version": "selgate-legal:v1",
    }
    if any(endpoint.get(key) != value for key, value in required.items()):
        raise ValueError("SELGATE identity scope mismatch")
    envelope = json.loads(content)
    if not isinstance(envelope, dict) or set(envelope) != {"request_url", "final_url", "status", "redirects", "html"}:
        raise ValueError("invalid HTTP capture envelope")
    if (
        envelope["request_url"] != SELGATE_URL
        or envelope["final_url"] != SELGATE_URL
        or envelope["status"] != 200
        or envelope["redirects"] != []
        or not isinstance(envelope["html"], str)
    ):
        raise ValueError("unverified SELGATE response")
    footer = _SelgateFooter()
    footer.feed(envelope["html"])
    footer.close()
    if footer.found != 1 or footer.depth or footer.ignored or footer.heading is not None:
        raise ValueError("incomplete or wrong SELGATE footer")
    statement = f"{SELGATE_NAME} ({SELGATE_REGISTRATION})"
    if footer.headings.count(statement) != 1:
        raise ValueError("missing or conflicting SELGATE legal heading")
    visible_text = " ".join(" ".join(part.split()) for part in footer.text if part.strip())
    legacy_identifiers = re.findall(r"(?<![A-Z0-9])([0-9]{5,8}-[A-Z])(?![A-Z0-9])", visible_text)
    modern_identifiers = re.findall(r"(?<![0-9])([0-9]{12})(?![0-9])", visible_text)
    if legacy_identifiers != [SELGATE_REGISTRATION] or modern_identifiers:
        raise ValueError("missing or conflicting SELGATE identifier")
    positions = [match.start() for match in re.finditer(re.escape(statement), content)]
    if len(positions) != 1:
        raise ValueError("ambiguous SELGATE quote location")
    start = positions[0]
    return {
        "name_raw": SELGATE_NAME,
        "registration_number": SELGATE_REGISTRATION,
        "jurisdiction": "MY",
        "quote": statement,
        "quote_start": start,
        "quote_end": start + len(statement),
    }



PI_BRILLIANT_ROOT_URL = "https://www.pibrilliant.com.my/"
PI_BRILLIANT_POLICY_URL = "https://www.pibrilliant.com.my/privacy-and-pdp-policy/"
PI_BRILLIANT_NAME = "PI Brilliant Berhad"
PI_BRILLIANT_REGISTRATION = "263491-X"
PI_BRILLIANT_STATEMENT = (
    "PI Brilliant Berhad (Company No. 263491-X), the owner of the website"
)


def _http_envelope(content, expected_url, label):
    try:
        envelope = json.loads(content)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid {label} HTTP capture envelope") from exc
    if not isinstance(envelope, dict) or set(envelope) != {"request_url", "final_url", "status", "redirects", "html"}:
        raise ValueError(f"invalid {label} HTTP capture envelope")
    if (
        envelope["request_url"] != expected_url
        or envelope["final_url"] != expected_url
        or envelope["status"] != 200
        or envelope["redirects"] != []
        or not isinstance(envelope["html"], str)
    ):
        raise ValueError(f"unverified {label} response")
    return envelope


class _PiPage(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.visibility = []
        self.ignored = []
        self.paragraph = None
        self.paragraphs = []
        self.text = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        classes = set(str(values.get("class", "")).split())
        hidden = (
            any(value for _, value in self.visibility)
            or "hidden" in values
            or "hidden" in classes
            or values.get("aria-hidden", "").lower() == "true"
            or bool(re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", values.get("style", ""), re.I))
        )
        if tag not in _VOID_TAGS:
            self.visibility.append((tag, hidden))
        if hidden:
            return
        if tag in ("script", "style", "template", "noscript"):
            self.ignored.append(tag)
            return
        if self.ignored:
            return
        if tag == "p":
            # WordPress output contains implied paragraph boundaries that HTMLParser
            # does not synthesize. Finish the prior raw paragraph at the next <p>.
            if self.paragraph is not None:
                self.paragraphs.append(" ".join("".join(self.paragraph).split()))
            self.paragraph = []
        if tag == "a" and isinstance(values.get("href"), str):
            self.links.append(values["href"])

    def handle_endtag(self, tag):
        hidden = any(value for _, value in self.visibility)
        match = next((i for i in range(len(self.visibility) - 1, -1, -1) if self.visibility[i][0] == tag), None)
        if match is not None:
            self.visibility = self.visibility[:match]
        if hidden:
            return
        if self.ignored:
            if tag == self.ignored[-1]:
                self.ignored.pop()
            return
        if tag == "p" and self.paragraph is not None:
            self.paragraphs.append(" ".join("".join(self.paragraph).split()))
            self.paragraph = None

    def handle_data(self, data):
        if self.ignored or any(value for _, value in self.visibility):
            return
        self.text.append(data)
        if self.paragraph is not None:
            self.paragraph.append(data)


def _pi_page(content, url, label):
    envelope = _http_envelope(content, url, label)
    page = _PiPage()
    page.feed(envelope["html"])
    page.close()
    if page.visibility or page.ignored or page.paragraph is not None:
        raise ValueError(f"incomplete {label} HTML")
    return page


def pi_brilliant_root_policy_link(content):
    """Prove that the captured official root visibly links the pinned policy page."""
    page = _pi_page(content, PI_BRILLIANT_ROOT_URL, "PI Brilliant root")
    if page.links.count(PI_BRILLIANT_POLICY_URL) != 2:
        raise ValueError("missing or ambiguous PI Brilliant policy link")
    positions = [match.start() for match in re.finditer(re.escape(PI_BRILLIANT_POLICY_URL), content)]
    if len(positions) != 2:
        raise ValueError("ambiguous PI Brilliant root-link quote")
    start = positions[0]
    return {
        "quote": PI_BRILLIANT_POLICY_URL,
        "quote_start": start,
        "quote_end": start + len(PI_BRILLIANT_POLICY_URL),
    }


def pi_brilliant_identity(endpoint, source, content):
    """Extract PI Brilliant's raw legal identity from its pinned official policy page."""
    required = {
        "url": PI_BRILLIANT_POLICY_URL,
        "purpose": "company_identity",
        "authority_class": "primary",
        "adapter_version": "pi-brilliant-legal:v1",
    }
    if any(endpoint.get(key) != value for key, value in required.items()):
        raise ValueError("PI Brilliant identity scope mismatch")
    page = _pi_page(content, PI_BRILLIANT_POLICY_URL, "PI Brilliant policy")
    matching = [paragraph for paragraph in page.paragraphs if PI_BRILLIANT_STATEMENT in paragraph]
    if len(matching) != 2:
        raise ValueError("missing or conflicting PI Brilliant legal statement")
    visible_text = " ".join(" ".join(part.split()) for part in page.text if part.strip())
    legacy_identifiers = re.findall(r"(?<![A-Z0-9])([0-9]{5,8}-[A-Z])(?![A-Z0-9])", visible_text)
    modern_identifiers = re.findall(r"(?<![0-9])([0-9]{12})(?![0-9])", visible_text)
    if (legacy_identifiers != [PI_BRILLIANT_REGISTRATION, PI_BRILLIANT_REGISTRATION]
            or modern_identifiers != ["199301008754"]):
        raise ValueError("missing or conflicting PI Brilliant identifier")
    positions = [match.start() for match in re.finditer(re.escape(PI_BRILLIANT_STATEMENT), content)]
    if len(positions) != 2:
        raise ValueError("ambiguous PI Brilliant quote location")
    start = positions[0]
    return {
        "name_raw": PI_BRILLIANT_NAME,
        "registration_number": PI_BRILLIANT_REGISTRATION,
        "jurisdiction": "MY",
        "quote": PI_BRILLIANT_STATEMENT,
        "quote_start": start,
        "quote_end": start + len(PI_BRILLIANT_STATEMENT),
    }


def certified_fund_state_identity_adapters():
    # PI Brilliant remains outside this registry until the root-to-policy chain is
    # integrated and reviewed by the shared source-binding layer.
    return {"selgate-legal:v1": selgate_identity}
