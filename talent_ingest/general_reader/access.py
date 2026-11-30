"""Plain-request access gate, run before any page is sent to Firecrawl.

Firecrawl renders pages in a browser, which can pass bot checks that refuse an ordinary
request. A page may be captured only if robots.txt allows it and a plain, self-identified
request gets a normal 200 response. Anything else (a challenge, a refusal, an error or no
response) holds the page for this month; it is never retried through Firecrawl.
"""
import re
import ssl
import time
from urllib import robotparser
from urllib.parse import urlsplit

import requests
import truststore
from requests.adapters import HTTPAdapter

AGENT = 'TalentIntelligenceBot'
USER_AGENT = f'Mozilla/5.0 (compatible; {AGENT}/1.0)'
TIMEOUT = 30
MAX_BYTES = 2_000_000
MIN_SPACING = 2.0
# Wording of challenge and block pages themselves.
INTERSTITIAL = re.compile(
    r'<title>\s*(just a moment|attention required|access denied|security check|verifying you are human'
    r'|pardon our interruption)|incapsula incident id|checking your browser before accessing'
    r'|please enable javascript and cookies to continue|sucuri website firewall', re.I)
# Bot-detection scripts. Cloudflare and AWS WAF also inject these into ordinary pages, so they
# count only on a response that is not a plain 200.
DETECTION_SCRIPT = re.compile(r'challenge-platform|/cdn-cgi/challenge|awswaf|_incapsula_resource|px-captcha'
                              r'|captcha-delivery', re.I)


def _challenged(response, body):
    headers = {k.lower(): v.lower() for k, v in response.headers.items()}
    if headers.get('cf-mitigated') == 'challenge':
        return True
    if headers.get('x-amzn-waf-action') in ('challenge', 'captcha'):
        return True
    head = body[:20000]
    if INTERSTITIAL.search(head):
        return True
    return response.status_code != 200 and bool(DETECTION_SCRIPT.search(head))


class _SystemTrustAdapter(HTTPAdapter):
    """Verify certificates with the operating system's trust store. Some sites send an incomplete
    chain; Windows fetches the missing intermediate, as a browser does, and certifi does not."""

    def init_poolmanager(self, *args, **kwargs):
        kwargs['ssl_context'] = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        return super().init_poolmanager(*args, **kwargs)


_session = requests.Session()
_session.mount('https://', _SystemTrustAdapter())


def _get(url):
    response = _session.get(url, headers={'User-Agent': USER_AGENT}, timeout=TIMEOUT, stream=True,
                            allow_redirects=True)
    raw = b''
    for chunk in response.iter_content(65536):
        raw += chunk
        if len(raw) >= MAX_BYTES:
            break
    response.close()
    try:
        return response, raw.decode(response.encoding or 'utf-8', errors='replace')
    except LookupError:  # a malformed charset in Content-Type, e.g. "utf-8,text/html"
        return response, raw.decode('utf-8', errors='replace')


class Gate:
    """One gate per run: caches robots.txt per host and spaces requests to each host."""

    def __init__(self, get=_get, sleep=time.sleep, clock=time.monotonic):
        self._get, self._sleep, self._clock = get, sleep, clock
        self._robots, self._last = {}, {}

    def _wait(self, host, delay):
        last = self._last.get(host)
        if last is not None:
            remaining = max(MIN_SPACING, delay or 0) - (self._clock() - last)
            if remaining > 0:
                self._sleep(remaining)
        self._last[host] = self._clock()

    def _robots_for(self, parts):
        host = parts.netloc.lower()
        if host in self._robots:
            return self._robots[host]
        self._wait(host, 0)
        try:
            response, body = self._get(f'{parts.scheme}://{parts.netloc}/robots.txt')
        except requests.RequestException as exc:
            entry = ('unreachable', f'robots.txt request failed: {type(exc).__name__}')
        else:
            if response.status_code >= 500:
                # RFC 9309: an unreachable robots.txt means assume full disallow.
                entry = ('unreachable', f'robots.txt HTTP {response.status_code}')
            elif response.status_code >= 400:
                # RFC 9309: an unavailable robots.txt (4xx) means no restrictions. The page
                # request below still has to pass on its own.
                entry = ('parsed', None)
            else:
                parser = robotparser.RobotFileParser()
                parser.parse(body.splitlines())
                entry = ('parsed', parser)
        self._robots[host] = entry
        return entry

    def check(self, url):
        """Return {'allowed': bool, 'reason': str, 'status_code': int|None}."""
        parts = urlsplit(url)
        if parts.scheme not in ('http', 'https') or not parts.netloc:
            return {'allowed': False, 'reason': 'invalid_url', 'status_code': None}
        state, parser = self._robots_for(parts)
        if state == 'unreachable':
            return {'allowed': False, 'reason': f'robots_unreachable: {parser}', 'status_code': None}
        delay = None
        if parser is not None:
            if not parser.can_fetch(AGENT, url):
                return {'allowed': False, 'reason': 'robots_disallowed', 'status_code': None}
            delay = parser.crawl_delay(AGENT)
        self._wait(parts.netloc.lower(), delay)
        try:
            response, body = self._get(url)
        except requests.RequestException as exc:
            return {'allowed': False, 'reason': f'plain_request_failed: {type(exc).__name__}', 'status_code': None}
        code = response.status_code
        if _challenged(response, body):
            return {'allowed': False, 'reason': 'bot_challenge', 'status_code': code}
        if code != 200:
            return {'allowed': False, 'reason': f'plain_request_http_{code}', 'status_code': code}
        return {'allowed': True, 'reason': 'ok', 'status_code': code}
