"""
Link checker for the Instruction Manual button.

The manual links on product pages point at sites we do not control (Games
Workshop's PDF host, fan libraries, forum threads). Links die, so the
check_manual_links command asks each one whether it still answers, politely:

- one request at a time, with a pause between requests to the same site;
- robots.txt is read first and a disallowed link is not fetched;
- the first block (403, 429, 503, a challenge page) stops requests to that site
  for the rest of the run and is never retried or bypassed;
- Reddit is never fetched by automation (links found through search only);
- only the response headers are read, no PDF is ever downloaded or stored.

A check ends in one of four results:

    OK       the link answers (counts as working, resets the failure count)
    BROKEN   a definite failure (404, 410, a server error, a dead host, a
             ".pdf" link that does not return a PDF); adds 1 to the failure count
    BLOCKED  the site refused us; says nothing about the link, count unchanged
    SKIPPED  not checked (robots.txt, policy, or the site blocked us earlier)
"""

import time
import urllib.robotparser
from dataclasses import dataclass
from urllib.parse import urlsplit

import requests

OK = 'ok'
BROKEN = 'broken'
BLOCKED = 'blocked'
SKIPPED = 'skipped'

USER_AGENT = 'ThriftHammerLinkChecker/1.0 (+https://thrifthammer.com)'
ROBOTS_TOKEN = 'ThriftHammerLinkChecker'

# Seconds to wait between two requests to the same site.
DEFAULT_GAP = 5.0
# Fan-run and community sites get a gentler pace.
SLOW_SITES = {
    'buildinstructions.com': 12.0,
    'manuals.plus': 12.0,
}
# Never fetched by automation, whatever robots.txt says.
NEVER_FETCH = ('reddit.com', 'redd.it')

# Status codes meaning "the site refused us", not "the link is dead".
BLOCK_CODES = frozenset({401, 403, 429, 451, 503})
# Status codes meaning the page is gone.
GONE_CODES = frozenset({404, 410})
PDF_TYPES = ('pdf', 'octet-stream')


@dataclass(frozen=True)
class CheckResult:
    """The outcome of checking one link."""

    status: str
    detail: str = ''


def site_of(url):
    """Return the lower-case host of a URL without a leading www."""
    host = (urlsplit(url).hostname or '').lower()
    return host[4:] if host.startswith('www.') else host


def is_never_fetch(host):
    """True for sites that automation must not request (Reddit)."""
    return any(host == d or host.endswith('.' + d) for d in NEVER_FETCH)


def classify(status_code, content_type, url):
    """Turn an HTTP answer into OK, BROKEN or BLOCKED."""
    if status_code in BLOCK_CODES:
        return CheckResult(BLOCKED, f'HTTP {status_code}')
    if status_code in GONE_CODES or status_code >= 400:
        return CheckResult(BROKEN, f'HTTP {status_code}')
    path = urlsplit(url).path.lower()
    wrong_type = path.endswith('.pdf') and not any(t in (content_type or '').lower() for t in PDF_TYPES)
    if wrong_type:
        return CheckResult(BROKEN, f'not a PDF ({content_type or "no content type"})')
    return CheckResult(OK, f'HTTP {status_code}')


class LinkChecker:
    """Checks links one at a time with per-site pacing, robots.txt and block handling."""

    def __init__(self, gap=DEFAULT_GAP, session=None, sleep=time.sleep, clock=time.monotonic):
        """Set the pause between same-site requests; sleep and clock can be swapped in tests."""
        self.gap = gap
        self.session = session or requests.Session()
        self._sleep = sleep
        self._clock = clock
        self._last_request = {}
        self._robots = {}
        self.blocked_sites = set()

    def check(self, url):
        """Check one link and return a CheckResult."""
        site = site_of(url)
        if not site:
            return CheckResult(BROKEN, 'not a usable web address')
        if is_never_fetch(site):
            return CheckResult(SKIPPED, 'never fetched by automation')
        if site in self.blocked_sites:
            return CheckResult(SKIPPED, 'site blocked us earlier in this run')
        rules = self._robots_for(site, url)
        if isinstance(rules, CheckResult):
            return rules
        if not rules.can_fetch(ROBOTS_TOKEN, url):
            return CheckResult(SKIPPED, 'robots.txt does not allow it')
        return self._fetch_and_classify(site, url)

    def _fetch_and_classify(self, site, url):
        """Request the link (headers only) and classify the answer."""
        try:
            code, ctype, final_url, _body = self._get(site, url)
        except requests.exceptions.RequestException as exc:
            return CheckResult(BROKEN, f'{type(exc).__name__}')
        result = classify(code, ctype, final_url)
        if result.status == BLOCKED:
            self.blocked_sites.add(site)
        return result

    def _get(self, site, url, want_body=False):
        """
        Paced GET; returns (status, content type, final URL, body).

        Only the headers are read unless want_body is set (used for the small
        robots.txt file), so a PDF is never downloaded.
        """
        self._wait_turn(site)
        try:
            with self.session.get(
                url, headers={'User-Agent': USER_AGENT}, timeout=(10, 20),
                stream=True, allow_redirects=True,
            ) as resp:
                body = resp.text[:200_000] if want_body and resp.status_code == 200 else ''
                return resp.status_code, resp.headers.get('Content-Type', ''), resp.url, body
        finally:
            self._last_request[site] = self._clock()

    def _wait_turn(self, site):
        """Sleep until the pause since the last request to this site has passed."""
        pause = SLOW_SITES.get(site, self.gap)
        last = self._last_request.get(site)
        if last is not None:
            wait = pause - (self._clock() - last)
            if wait > 0:
                self._sleep(wait)

    def _robots_for(self, site, url):
        """Return a parsed robots.txt for the site, or a CheckResult if it cannot be used."""
        if site in self._robots:
            return self._robots[site]
        parts = urlsplit(url)
        robots_url = f'{parts.scheme}://{parts.netloc}/robots.txt'
        try:
            code, _ctype, _final, body = self._get(site, robots_url, want_body=True)
        except requests.exceptions.RequestException:
            return CheckResult(SKIPPED, 'robots.txt could not be read')
        if code in BLOCK_CODES:
            self.blocked_sites.add(site)
            return CheckResult(BLOCKED, f'robots.txt answered HTTP {code}')
        if code >= 500:
            return CheckResult(SKIPPED, f'robots.txt answered HTTP {code}')
        # 404 and other "no file" answers mean nothing is disallowed.
        parser = urllib.robotparser.RobotFileParser()
        parser.parse(body.splitlines())
        parser.modified()  # older Pythons refuse every URL until this is called
        self._robots[site] = parser
        return parser
