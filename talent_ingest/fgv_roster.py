"""Fail-closed offline extraction for reviewed FGV leadership HTML captures."""
from html import unescape
from html.parser import HTMLParser
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

from .artifacts import load_snapshot

ORG_ID = "ORG00514"
COMPANY = "FGV Holdings Berhad"
WEBSITE = "https://www.fgvholdings.com"
BOARD_URL = WEBSITE + "/about-fgv/board-of-directors/"
MANAGEMENT_URL = WEBSITE + "/about-fgv/senior-management/"
SCOPES = {
    BOARD_URL: {"section": "board", "title": "Board of Directors - FGV Holdings Berhad", "heading": "Board of Directors", "wrapper": "bodwrapper", "term": "30"},
    MANAGEMENT_URL: {"section": "management", "title": "Senior Management - FGV Holdings Berhad", "heading": "Senior Management", "wrapper": "smwrapper", "term": "29"},
}
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}


def _classes(attrs):
    value = dict(attrs).get("class", "")
    return set(value.split()) if isinstance(value, str) else set()


def _hidden(attrs):
    values = dict(attrs)
    classes = _classes(attrs)
    style = re.sub(r"\s+", "", str(values.get("style", "")).casefold())
    return ("hidden" in values or str(values.get("aria-hidden", "")).casefold() == "true"
            or "hidden" in classes or "d-none" in classes or "display:none" in style
            or "visibility:hidden" in style)


def _visible_text(parts):
    return " ".join("".join(parts).split())


class _HeadingParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.active = None
        self.values = {"title": [], "h2": []}
        self.body_hidden = False

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        inherited = self.stack[-1]["hidden"] if self.stack else False
        hidden = inherited or _hidden(attrs) or tag in {"script", "style", "noscript", "template"}
        frame = {"tag": tag, "hidden": hidden}
        if tag == "body" and _hidden(attrs):
            self.body_hidden = True
        if tag not in VOID_TAGS:
            self.stack.append(frame)
        if tag in self.values and not hidden:
            if self.active is not None:
                raise ValueError("nested page heading")
            self.active = {"tag": tag, "frame": frame, "parts": []}

    def handle_data(self, data):
        if self.active is not None and not self.stack[-1]["hidden"]:
            self.active["parts"].append(data)

    def handle_endtag(self, tag):
        tag = tag.casefold()
        if self.active is not None and self.active["tag"] == tag:
            self.values[tag].append(_visible_text(self.active["parts"]))
            self.active = None
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index]["tag"] == tag:
                del self.stack[index:]
                break


def _heading_values(content):
    parser = _HeadingParser()
    parser.feed(content)
    parser.close()
    return parser.values, parser.body_hidden


class _FgvParser(HTMLParser):
    def __init__(self, content, scope):
        super().__init__(convert_charrefs=False)
        self.content = content
        self.scope = scope
        self.line_starts = [0]
        self.line_starts.extend(m.end() for m in re.finditer(r"\n", content))
        self.div_stack = []
        self.page_stack = []
        self.stack = []
        self.card = None
        self.cards = []

    def _offset(self):
        line, column = self.getpos()
        return self.line_starts[line - 1] + column

    def _tag_end(self, start):
        end = self.content.find(">", start)
        if end < 0:
            raise ValueError("unterminated HTML tag")
        return end + 1

    def _ancestors_have(self, token):
        return any(token in frame["classes"] for frame in self.div_stack)

    def _in_class(self, token):
        return any(token in frame["classes"] for frame in self.stack)

    def _current_hidden(self):
        return any(frame["hidden"] for frame in self.stack)

    def _attribute_slice(self, raw_tag, tag_start, name):
        match = re.search(r"\b" + re.escape(name) + r"\s*=\s*([\"'])(.*?)\1", raw_tag, re.I | re.S)
        if not match:
            return None
        start, end = tag_start + match.start(2), tag_start + match.end(2)
        return {"raw": match.group(2), "decoded": unescape(match.group(2)),
                "evidence": {"start_char": start, "end_char": end, "quote": self.content[start:end]}}

    def handle_starttag(self, tag, attrs):
        tag = tag.casefold()
        start, classes = self._offset(), _classes(attrs)
        tag_end = start + len(self.get_starttag_text())
        page_hidden = self.page_stack[-1]["hidden"] if self.page_stack else False
        inherited_hidden = (page_hidden
                            or (self.stack[-1]["hidden"] if self.stack else False)
                            or (self.div_stack[-1]["hidden"] if self.div_stack else False))
        hidden = inherited_hidden or _hidden(attrs)

        if tag == "div" and "team-wrap" in classes:
            if self.card is not None:
                raise ValueError("nested team-wrap card")
            if not self._ancestors_have(self.scope["wrapper"]):
                raise ValueError("card outside expected scope wrapper")
            if hidden:
                raise ValueError("hidden card")
            self.card = {"start": start, "name": None, "position": None, "profiles": [], "errors": []}
            self.stack = [{"tag": "div", "classes": classes, "hidden": hidden, "start": start, "tag_end": tag_end}]
        elif self.card is not None:
            if hidden and not inherited_hidden:
                self.card["errors"].append("hidden content")
            frame = {"tag": tag, "classes": classes, "hidden": hidden, "start": start, "tag_end": tag_end}
            if tag not in VOID_TAGS:
                self.stack.append(frame)
            active_position = self.card.get("position")
            if active_position is not None and active_position["end_char"] is None and tag in {"div", "p", "br"}:
                active_position["parts"].append(" ")
            if tag == "div" and "team-pos" in classes:
                if self.card["position"] is not None:
                    self.card["errors"].append("duplicate position")
                self.card["position"] = {"frame": frame, "parts": [], "start_char": tag_end, "end_char": None, "quote": None}
            if tag == "a":
                target = self._attribute_slice(self.get_starttag_text(), start, "data-src")
                parent = self.stack[-2] if len(self.stack) >= 2 else None
                grandparent = self.stack[-3] if len(self.stack) >= 3 else None
                location = ""
                if parent and parent["tag"] == "div" and "thumb-img" in parent["classes"]:
                    location = "thumb"
                elif (parent and parent["tag"] == "h4" and grandparent
                      and grandparent["tag"] == "div" and "bod-team-name" in grandparent["classes"]):
                    location = "name"
                if target is not None:
                    self.card["profiles"].append({**target, "location": location})
                if location == "name":
                    if self.card["name"] is not None:
                        self.card["errors"].append("duplicate name")
                    self.card["name"] = {"frame": frame, "parts": [], "ranges": []}
        if tag == "div":
            self.div_stack.append({"classes": classes, "hidden": hidden})
        if tag not in VOID_TAGS:
            self.page_stack.append({"tag": tag, "hidden": hidden})

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.casefold() not in VOID_TAGS:
            self.handle_endtag(tag)

    def _append_text(self, decoded, start, end):
        if self.card is None or self._current_hidden():
            return
        name = self.card.get("name")
        if name is not None and name.get("frame") in self.stack and not self._in_class("fgv-icon"):
            name["parts"].append(decoded)
            if decoded.strip():
                name["ranges"].append((start, end))
        position = self.card.get("position")
        if position is not None and position["end_char"] is None and position["frame"] in self.stack:
            position["parts"].append(decoded)

    def handle_data(self, data):
        start = self._offset()
        self._append_text(data, start, start + len(data))

    def handle_entityref(self, name):
        start, raw = self._offset(), "&" + name + ";"
        self._append_text(unescape(raw), start, start + len(raw))

    def handle_charref(self, name):
        start, raw = self._offset(), "&#" + name + ";"
        self._append_text(unescape(raw), start, start + len(raw))

    def handle_endtag(self, tag):
        tag, start = tag.casefold(), self._offset()
        end = self._tag_end(start)
        if self.card is not None:
            if not self.stack or self.stack[-1]["tag"] != tag:
                raise ValueError("malformed card HTML")
            frame = self.stack[-1]
            name = self.card.get("name")
            if tag == "a" and name is not None and name.get("frame") is frame:
                if not name["ranges"]:
                    self.card["errors"].append("missing name")
                    name["evidence"] = None
                else:
                    field_start, field_end = name["ranges"][0][0], name["ranges"][-1][1]
                    name["evidence"] = {"start_char": field_start, "end_char": field_end,
                                        "quote": self.content[field_start:field_end]}
                    name["value"] = _visible_text(name["parts"])
            position = self.card.get("position")
            if tag == "div" and position is not None and position["frame"] is frame:
                position["end_char"] = start
                position["quote"] = self.content[position["start_char"]:start]
                position["value"] = _visible_text(position["parts"])
            is_card_end = tag == "div" and len(self.stack) == 1
            self.stack.pop()
            if is_card_end:
                self.card["end"] = end
                self._finish_card()
                self.card = None
        if tag == "div" and self.div_stack:
            self.div_stack.pop()
        for index in range(len(self.page_stack) - 1, -1, -1):
            if self.page_stack[index]["tag"] == tag:
                del self.page_stack[index:]
                break

    def _finish_card(self):
        card = self.card
        if card["errors"]:
            raise ValueError("; ".join(card["errors"]))
        name, position = card.get("name"), card.get("position")
        if not name or not name.get("value") or not name.get("evidence"):
            raise ValueError("card missing name")
        if not position or not position.get("value") or position.get("end_char") is None:
            raise ValueError("card missing position")
        profiles = card["profiles"]
        if len(profiles) != 2 or {p["location"] for p in profiles} != {"thumb", "name"}:
            raise ValueError("card requires matching image and name profile targets")
        thumb = next(p for p in profiles if p["location"] == "thumb")
        named = next(p for p in profiles if p["location"] == "name")
        if thumb["raw"] != named["raw"] or thumb["decoded"] != named["decoded"]:
            raise ValueError("card profile targets disagree")
        self._validate_target(thumb["decoded"])
        self.cards.append({
            "name": name["value"], "position": position["value"], "profile_target": thumb["decoded"],
            "start_char": card["start"], "end_char": card["end"],
            "fields": {
                "name": name["evidence"],
                "position": {"start_char": position["start_char"], "end_char": position["end_char"], "quote": position["quote"]},
                "profile_target": thumb["evidence"],
            },
        })

    def _validate_target(self, value):
        try:
            parsed = urlsplit(value)
            query = parse_qs(parsed.query, keep_blank_values=True)
        except ValueError as exc:
            raise ValueError("invalid profile target") from exc
        if (parsed.scheme != "https" or parsed.netloc != "www.fgvholdings.com"
                or parsed.username is not None or parsed.password is not None
                or parsed.port is not None or parsed.fragment
                or parsed.path != "/wp-admin/admin-ajax.php"
                or set(query) != {"action", "post_id", "nonce", "term"}
                or query.get("action") != ["my_team_profile"]
                or len(query.get("post_id", [])) != 1 or not query["post_id"][0].isdigit()
                or len(query.get("nonce", [])) != 1 or not query["nonce"][0]
                or query.get("term") != [self.scope["term"]]):
            raise ValueError("invalid profile target")

    def close(self):
        super().close()
        if self.card is not None or self.stack:
            raise ValueError("truncated card HTML")


def _parse(content, scope):
    heading_values, body_hidden = _heading_values(content)
    if body_hidden:
        raise ValueError("hidden_page_context: source body is marked hidden")
    titles, headings = heading_values["title"], heading_values["h2"]
    if titles.count(scope["title"]) != 1 or len(titles) != 1:
        raise ValueError("page title scope changed")
    if headings.count(scope["heading"]) != 1:
        raise ValueError("page heading scope changed")
    parser = _FgvParser(content, scope)
    parser.feed(content)
    parser.close()
    if not parser.cards:
        raise ValueError("no roster cards")
    names = [row["name"].casefold() for row in parser.cards]
    targets = [row["profile_target"] for row in parser.cards]
    if len(names) != len(set(names)) or len(targets) != len(set(targets)):
        raise ValueError("duplicate roster card")
    return parser.cards


def extract_fgv(manifest, org_id=ORG_ID):
    if org_id != ORG_ID:
        raise ValueError("FGV organisation mismatch")
    bundle = load_snapshot(manifest)
    if bundle.get("org_id") != ORG_ID:
        raise ValueError("FGV source organisation mismatch")
    if bundle.get("company") != COMPANY:
        raise ValueError("FGV source company label mismatch")
    if bundle.get("website") != WEBSITE:
        raise ValueError("FGV source website mismatch")
    pages = bundle.get("pages")
    if not isinstance(pages, list) or len(pages) != 1:
        raise ValueError("FGV endpoint manifest must contain one page")
    page = pages[0]
    scope = SCOPES.get(page.get("url"))
    if scope is None:
        raise ValueError("FGV source URL is not allowlisted")
    content = page.get("content")
    if not isinstance(content, str) or not content:
        raise ValueError("FGV source content missing")

    parsed = _parse(content, scope)
    source_manifest = bundle.get("manifest") or str(Path(manifest).resolve())
    rows = []
    for card in parsed:
        evidence = {
            "source_url": page["url"], "observed_at": page["fetched_at"],
            "sha256": page["sha256"], "source_manifest": source_manifest,
            "start_char": card["start_char"], "end_char": card["end_char"],
            "quote": content[card["start_char"]:card["end_char"]], "fields": card["fields"],
        }
        rows.append({
            "source_display_name": card["name"], "source_position": card["position"],
            "section": scope["section"], "identity_status": "unresolved",
            "source_profile_url": card["profile_target"],
            "profile_target_kind": "source_observation", "profile_target_is_identity_key": False,
            "evidence": evidence,
        })
    return {
        "org_id": ORG_ID, "company": bundle["company"], "source_manifest": source_manifest,
        "method": "deterministic", "adapter": "fgv-leadership-html-v1",
        "status": "source_extracted", "reason": "identity_verification_required",
        "coverage": "unverified", "rows": rows, "issues": [],
        "provider_calls": 0, "extraction_cost_usd": 0, "database_update": "not_applied",
        "identity_resolution": "pending",
    }
