"""Bounded adapter for MOF's Departments section."""
from html.parser import HTMLParser
import re

from talent_ingest.artifacts import validate_url


MOF_URL = "https://www.mof.gov.my/portal/en/profile/departments-agencies"

_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
}
_IGNORED_TAGS = {"script", "style", "template", "noscript", "nav"}


def _classes(attrs):
    return set(attrs.get("class", "").split())


def _is_hidden(attrs):
    if "hidden" in attrs or attrs.get("aria-hidden", "").strip().lower() == "true":
        return True
    style = attrs.get("style", "")
    return bool(re.search(
        r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\s*(?:!important\s*)?(?:;|$)",
        style,
        re.IGNORECASE,
    ))


class _MofPage(HTMLParser):
    def __init__(self, content):
        super().__init__(convert_charrefs=True)
        self.content = content
        self.line_starts = [0]
        self.line_starts.extend(match.end() for match in re.finditer("\n", content))
        self.div_depth = 0
        self.suppressed_tags = []
        self.canonicals = []
        self.blocks = []
        self.cards = []
        self.text_block = None
        self.heading = None
        self.subtitle = None
        self.card = None
        self.name = None
        self.intro_depth = None
        self.anchor = None
        self.malformed = False

    def _position(self):
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def _end_position(self):
        return self.content.index(">", self._position()) + 1

    @staticmethod
    def _text(parts):
        return " ".join("".join(parts).split())

    def handle_starttag(self, tag, raw_attrs):
        attrs = dict(raw_attrs)
        if tag == "div":
            self.div_depth += 1
        if self.name is not None:
            self.malformed = True

        suppressed = bool(self.suppressed_tags)
        starts_suppression = tag in _IGNORED_TAGS or _is_hidden(attrs)
        if suppressed or starts_suppression:
            if tag not in _VOID_TAGS:
                self.suppressed_tags.append(tag)
            return

        classes = _classes(attrs)
        start = self._position()
        if tag == "link" and "canonical" in attrs.get("rel", "").split():
            self.canonicals.append(attrs.get("href", ""))
        elif tag == "div" and {"sppb-addon", "sppb-addon-text-block"} <= classes:
            if self.text_block is not None:
                self.malformed = True
            self.text_block = {"depth": self.div_depth, "start": start, "title": None, "subtitle": None}
        elif tag == "h2" and "sppb-addon-title" in classes and self.text_block is not None:
            if self.heading is not None or self.text_block["title"] is not None:
                self.malformed = True
            self.heading = {"start": start, "text": []}
        elif tag == "div" and "sppb-addon-content" in classes and self.text_block is not None:
            if self.subtitle is not None or self.text_block["subtitle"] is not None:
                self.malformed = True
            self.subtitle = {"depth": self.div_depth, "text": []}
        elif tag == "div" and {"sppb-addon", "sppb-addon-person"} <= classes:
            if self.card is not None:
                self.malformed = True
            self.card = {"depth": self.div_depth, "start": start, "names": [], "links": []}
        elif tag == "span" and "sppb-person-name" in classes and self.card is not None:
            if self.name is not None:
                self.malformed = True
            self.name = {"start": start, "text": []}
        elif tag == "div" and "sppb-person-introtext" in classes and self.card is not None:
            if self.intro_depth is not None:
                self.malformed = True
            self.intro_depth = self.div_depth
        elif tag == "a" and self.card is not None and self.intro_depth is not None:
            if self.anchor is not None:
                self.malformed = True
            self.anchor = {"start": start, "url": attrs.get("href", "")}

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.suppressed_tags:
            if tag != self.suppressed_tags[-1]:
                self.malformed = True
            else:
                self.suppressed_tags.pop()
        else:
            end = self._end_position()
            if tag == "a" and self.anchor is not None:
                self.anchor["end"] = end
                self.card["links"].append(self.anchor)
                self.anchor = None
            elif tag == "span" and self.name is not None:
                self.name["end"] = end
                self.name["text"] = self._text(self.name["text"])
                self.card["names"].append(self.name)
                self.name = None
            elif tag == "h2" and self.heading is not None:
                self.heading["end"] = end
                self.heading["text"] = self._text(self.heading["text"])
                self.text_block["title"] = self.heading
                self.heading = None
            elif tag == "div":
                if self.intro_depth == self.div_depth:
                    if self.anchor is not None:
                        self.malformed = True
                    self.intro_depth = None
                if self.subtitle is not None and self.subtitle["depth"] == self.div_depth:
                    self.text_block["subtitle"] = self._text(self.subtitle["text"])
                    self.subtitle = None
                if self.card is not None and self.card["depth"] == self.div_depth:
                    if self.name is not None or self.anchor is not None or self.intro_depth is not None:
                        self.malformed = True
                    self.card["end"] = end
                    self.cards.append(self.card)
                    self.card = None
                if self.text_block is not None and self.text_block["depth"] == self.div_depth:
                    if self.heading is not None or self.subtitle is not None:
                        self.malformed = True
                    self.text_block["end"] = end
                    self.blocks.append(self.text_block)
                    self.text_block = None

        if tag == "div":
            self.div_depth -= 1
            if self.div_depth < 0:
                self.malformed = True

    def handle_data(self, data):
        if self.suppressed_tags:
            return
        if self.heading is not None:
            self.heading["text"].append(data)
        if self.subtitle is not None:
            self.subtitle["text"].append(data)
        if self.name is not None:
            self.name["text"].append(data)

    def close(self):
        super().close()
        if any((
            self.div_depth,
            self.suppressed_tags,
            self.text_block is not None,
            self.heading is not None,
            self.subtitle is not None,
            self.card is not None,
            self.name is not None,
            self.intro_depth is not None,
            self.anchor is not None,
        )):
            self.malformed = True


def mof_departments(endpoint, source, content):
    """Return visible cards from MOF's Departments section only."""
    expected = {
        "url": MOF_URL,
        "purpose": "cohort_list",
        "authority_class": "primary",
        "discovery_scope": "agency",
        "adapter_version": "mof-departments:v1",
    }
    if any(endpoint.get(key) != value for key, value in expected.items()):
        raise ValueError("MOF source scope mismatch")

    page = _MofPage(content)
    page.feed(content)
    page.close()
    if page.malformed or page.canonicals != [MOF_URL]:
        raise ValueError("incomplete or wrong MOF document")

    departments = [
        block for block in page.blocks
        if block["title"] and block["title"]["text"] == "Departments"
        and block["subtitle"] == "under Ministry of Finance"
    ]
    agencies = [
        block for block in page.blocks
        if block["title"] and block["title"]["text"] == "Agencies"
        and block["subtitle"] == "under Ministry of Finance"
    ]
    if len(departments) != 1 or len(agencies) != 1:
        raise ValueError("MOF section changed")
    start = departments[0]["end"]
    end = agencies[0]["start"]
    if start >= end:
        raise ValueError("MOF section order changed")

    cards = [card for card in page.cards if start <= card["start"] and card["end"] <= end]
    if not cards:
        raise ValueError("empty MOF departments directory")

    rows = []
    for card in cards:
        if len(card["names"]) != 1 or len(card["links"]) > 1:
            raise ValueError("ambiguous MOF department card")
        name = card["names"][0]
        if not name["text"]:
            raise ValueError("empty MOF department name")
        identity_link = None
        if card["links"]:
            link = card["links"][0]
            validate_url(link["url"])
            identity_link = {
                "url": link["url"],
                "quote": content[link["start"]:link["end"]],
                "quote_start": link["start"],
                "quote_end": link["end"],
            }
        rows.append({
            "name_raw": name["text"],
            "registration_number": "",
            "jurisdiction": "",
            "group_key": "agency",
            "status": "verified",
            "effective_at": "",
            "website": "",
            "identity_link": identity_link,
            "quote": content[name["start"]:name["end"]],
            "quote_start": name["start"],
            "quote_end": name["end"],
        })
    return {"rows": rows, "complete": False}
