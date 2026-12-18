"""
Shared catalogue-feed refresh for the Gundam retailers (Newtype, USA Gundam Store).

The Warhammer scrapers open one product page per row. These two stores publish
their whole Gundam catalogue as paged JSON instead (the same data their own
listing pages load), so one run reads the catalogue politely (one request at a
time, a 10-14 s gap) and then refreshes price and stock on our
gundam.CurrentPrice rows for that retailer. A row the catalogue does not contain
is looked up on its own product page, so every row is refreshed.

Rules (same spirit as scrapers/safeguards.py):
  * Price and stock only. The stored URL (where the Newtype affiliate tag lives)
    is never written; rows are matched by the product handle read from the URL.
  * A run that could not read the whole catalogue changes nothing.
  * A catalogue that matches fewer than half of our rows changes nothing (the
    store changed its feed or its handles; a person should look).
  * HTTP 429 (too many requests): wait the time the store asks for, once; if it
    still refuses, stop. HTTP 403: stop at once.
  * A row is blanked (price None, out of stock) only when the store confirms the
    product is gone or lists it without a price, and only through RunGuard, so a
    believable handful at most. A row that cannot be checked is left untouched.
  * manual_url_override rows get their price refreshed but never their stock.
  * Each run first reads the store's robots.txt and obeys it: an address it
    disallows is never requested (the run stops, nothing changed), and a
    Crawl-delay longer than our own gap is used instead (over MAX_CRAWL_DELAY,
    the run stops so a person can decide). If robots.txt cannot be read because
    the store is down or refusing, the run stops too; a missing robots.txt
    (404) means no restrictions.

Requests use Python's standard HTTP client with a plain user agent: the store
behind Cloudflare answered 429 to the ``requests`` library on the first request
but serves this client normally (checked 2026-12-03).
"""

import json
import logging
import random
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

from django.utils import timezone

from gundam.models import CurrentPrice
from products.models import Retailer
from scrapers.models import ScrapeJob
from scrapers.safeguards import RunGuard, finish_run

logger = logging.getLogger(__name__)

USER_AGENT = 'Mozilla/5.0 (compatible; catalog-check)'
ROBOTS_AGENT = 'catalog-check'  # our name in robots.txt (a group for it wins over "*")
ROBOTS_REFUSED = 'robots.txt'   # FeedReadError.status when robots.txt says no
MAX_CRAWL_DELAY = 60            # longest robots.txt Crawl-delay we run with (seconds)
DELAY_RANGE = (10.0, 14.0)      # seconds between two requests to the same store
RETRY_PAUSE = (20.0, 40.0)      # seconds before retrying a network or server error
MAX_RETRY_AFTER = 300           # longest 429 wait we accept (seconds); longer means stop
MIN_COVERAGE = 0.5              # share of our rows the catalogue must contain
MAX_PAGES = 400                 # safety cap per catalogue stream
MAX_MISSING_CHECKS = 60         # single-product look-ups per run, at most
GONE = object()                 # check_missing: the store says the product no longer exists


class FeedReadError(Exception):
    """The store could not be read (blocked, down, or an unexpected answer)."""

    def __init__(self, message, status=None):
        """Keep the HTTP status (None when the problem was not an HTTP answer)."""
        super().__init__(message)
        self.status = status

    @property
    def blocked(self):
        """True when the store answered 403 or 429, or its robots.txt says no (stop asking)."""
        return self.status in (403, 429, ROBOTS_REFUSED)


class RobotsRules:
    """
    The robots.txt rules that apply to us (RFC 9309).

    The group naming ROBOTS_AGENT is used, else the "*" group. The longest
    matching rule decides, and Allow wins a tie; "*" matches anything and a
    final "$" anchors the end. Crawl-delay is not in the RFC but is honoured.
    """

    def __init__(self, text=''):
        """Parse robots.txt text (empty text = no restrictions)."""
        self.rules, self.crawl_delay = self._parse(text or '')

    @staticmethod
    def _parse(text):
        """Return ([(allow, pattern)], crawl delay or None) for our group."""
        groups, current, reading_agents = [], None, False
        for raw in text.splitlines():
            name, _, value = raw.split('#', 1)[0].partition(':')
            name, value = name.strip().lower(), value.strip()
            if name == 'user-agent':
                if not reading_agents:
                    current = {'agents': set(), 'rules': [], 'delay': None}
                    groups.append(current)
                current['agents'].add(value.lower())
                reading_agents = True
                continue
            reading_agents = reading_agents and not name
            if current is None or not name:
                continue
            if name in ('allow', 'disallow') and value:
                current['rules'].append((name == 'allow', value))
            elif name == 'crawl-delay':
                try:
                    current['delay'] = float(value)
                except ValueError:
                    pass
        mine = [g for g in groups if ROBOTS_AGENT in g['agents']] or [g for g in groups if '*' in g['agents']]
        delays = [g['delay'] for g in mine if g['delay'] is not None]
        return [rule for g in mine for rule in g['rules']], (max(delays) if delays else None)

    def allows(self, path):
        """True when robots.txt lets us request this path (path plus ?query)."""
        best, allowed = -1, True
        for allow, pattern in self.rules:
            regex = re.escape(pattern).replace(r'\*', '.*')
            if regex.endswith(r'\$'):
                regex = regex[:-2] + '$'
            if re.match(regex, path) and (len(pattern) > best or (len(pattern) == best and allow)):
                best, allowed = len(pattern), allow
        return allowed


@dataclass
class FeedItem:
    """One store listing: its price (Decimal, or None when unpriced) and whether it can be bought."""

    price: object
    in_stock: bool


@dataclass
class RunResult:
    """What one run found and did (or, for a dry run, would do)."""

    status: str = 'success'
    reason: str = ''
    rows: int = 0
    found: int = 0
    updated: int = 0
    unchanged: int = 0
    blanked: int = 0
    unseen: int = 0
    price_up: int = 0
    price_down: int = 0
    went_out: int = 0
    came_back: int = 0
    requests: int = 0
    samples: list = field(default_factory=list)
    lookups: list = field(default_factory=list)
    job: object = None


def to_price(value, cents=False):
    """Turn a feed price ('20.99', or 2099 when in cents) into a Decimal; None when missing or absurd."""
    if value in (None, ''):
        return None
    try:
        price = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if cents:
        price = price / 100
    price = price.quantize(Decimal('0.01'))
    return price if Decimal('0.50') <= price <= Decimal('5000') else None


def _retry_after_seconds(value):
    """Seconds from a Retry-After header (60 when missing or not a number)."""
    try:
        return max(0, int(str(value).strip()))
    except (TypeError, ValueError):
        return 60


class GundamFeedScraper:
    """
    Base class: subclasses set ``retailer_slug`` and ``label`` and implement
    ``key_from_url``, ``read_catalogue`` and ``check_missing``.
    """

    retailer_slug = ''
    label = ''
    currency_symbol = '$'  # the sign in report lines: $ for US stores, a UK store's class sets '£'

    def __init__(self):
        """Set the pacing; nothing is fetched yet."""
        self.delay_range = DELAY_RANGE
        self.retry_pause = RETRY_PAUSE
        self.requests_made = 0
        self.notes = []
        self.robots = {}  # origin -> RobotsRules, read once per run
        # Set by a subclass when the store blocked it (403/429) after some pages were already
        # read: the pages read are kept, the rest is left for a later run, and the run is
        # marked failed so a person (and the command's cooldown) can see the block.
        self.block_error = None

    # ------------------------------------------------------------------
    # Hooks for the subclasses
    # ------------------------------------------------------------------

    def key_from_url(self, url):
        """Return the store's product handle read from one of our stored URLs (None if unreadable)."""
        raise NotImplementedError

    def read_catalogue(self):
        """Return {handle: FeedItem} for the whole catalogue, or raise FeedReadError."""
        raise NotImplementedError

    def check_missing(self, missing):
        """Look up {handle: stored url} the catalogue did not contain: {handle: FeedItem or GONE}."""
        raise NotImplementedError

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------

    def http(self, method, url, json_body=None, headers=None):
        """One request with the standard library client: (status, body bytes, Retry-After header)."""
        data = None if json_body is None else json.dumps(json_body).encode('utf-8')
        all_headers = {'User-Agent': USER_AGENT, 'Accept': 'application/json'}
        if data is not None:
            all_headers['Content-Type'] = 'application/json'
        all_headers.update(headers or {})
        request = urllib.request.Request(url, data=data, headers=all_headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return response.status, response.read(), None
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read(), exc.headers.get('Retry-After')

    def fetch(self, method, url, json_body=None, headers=None, obey_robots=True):
        """
        Send one paced request and return the body of a 200 answer.

        The store's robots.txt is checked first (see _obey_robots). A network
        error or a 5xx answer is retried twice after a longer pause. A 429 is
        waited out once (the time the store asks for, up to MAX_RETRY_AFTER);
        a second 429, a 403 or any other non-200 answer raises FeedReadError,
        so the run stops at the first sign of trouble.
        """
        if obey_robots:
            self._obey_robots(url)
        waited_429, failures = False, 0
        while True:
            if self.requests_made:
                time.sleep(random.uniform(*self.delay_range))
            self.requests_made += 1
            try:
                status, body, retry_after = self.http(method, url, json_body, headers)
            except OSError as exc:  # network failure or timeout
                status, body, retry_after = None, b'', None
                problem = f'network error: {exc}'
            if status == 200:
                return body
            if status == 429 and not waited_429 and _retry_after_seconds(retry_after) <= MAX_RETRY_AFTER:
                waited_429 = True
                logger.warning('[%s] HTTP 429 on %s; waiting %s s as asked', self.label, url, retry_after)
                time.sleep(_retry_after_seconds(retry_after) + random.uniform(1, 5))
                continue
            if status in (403, 429):
                raise FeedReadError(f'{url} answered HTTP {status} (blocked)', status=status)
            if status is not None and status < 500:
                raise FeedReadError(f'{url} answered HTTP {status}', status=status)
            failures += 1
            problem = problem if status is None else f'HTTP {status}'
            logger.warning('[%s] %s on %s (attempt %d of 3)', self.label, problem, url, failures)
            if failures == 3:
                raise FeedReadError(f'{url} failed three times ({problem})', status=status)
            time.sleep(random.uniform(*self.retry_pause))

    def _obey_robots(self, url):
        """Raise FeedReadError(ROBOTS_REFUSED) unless the store's robots.txt allows this address."""
        parts = urlsplit(url)
        origin = f'{parts.scheme}://{parts.netloc}'
        if origin not in self.robots:
            self.robots[origin] = self._load_robots(origin)
        path = (parts.path or '/') + (f'?{parts.query}' if parts.query else '')
        if not self.robots[origin].allows(path):
            raise FeedReadError(f'{origin}/robots.txt disallows {path}; not requested', status=ROBOTS_REFUSED)

    def _load_robots(self, origin):
        """
        Read one store's robots.txt (a paced request like any other).

        404 or another plain 4xx = no robots.txt, so no restrictions. A block
        or an unreachable store raises: without its rules we do not crawl. A
        Crawl-delay longer than our gap replaces it; one over MAX_CRAWL_DELAY
        stops the run.
        """
        try:
            text = self.fetch('GET', f'{origin}/robots.txt', headers={'Accept': 'text/plain'},
                              obey_robots=False).decode('utf-8', 'replace')
        except FeedReadError as exc:
            if isinstance(exc.status, int) and 400 <= exc.status < 500 and not exc.blocked:
                return RobotsRules('')
            raise FeedReadError(f'could not read {origin}/robots.txt ({exc}); not crawling without it',
                                status=exc.status if exc.blocked else ROBOTS_REFUSED)
        rules = RobotsRules(text)
        if rules.crawl_delay and rules.crawl_delay > MAX_CRAWL_DELAY:
            raise FeedReadError(f'{origin}/robots.txt asks for {rules.crawl_delay:g} s between requests '
                                f'(over {MAX_CRAWL_DELAY}); a person should decide', status=ROBOTS_REFUSED)
        low, high = self.delay_range
        if rules.crawl_delay and rules.crawl_delay > low:
            self.delay_range = (rules.crawl_delay, rules.crawl_delay + (high - low))
            logger.warning('[%s] %s robots.txt Crawl-delay %g s: using it', self.label, origin, rules.crawl_delay)
        return rules

    def fetch_json(self, method, url, json_body=None, headers=None):
        """fetch() and decode the JSON answer (FeedReadError when it is not JSON)."""
        body = self.fetch(method, url, json_body, headers)
        try:
            return json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError, ValueError):
            raise FeedReadError(f'{url} answered 200 but not with JSON')

    # ------------------------------------------------------------------
    # The run
    # ------------------------------------------------------------------

    def select_entries(self):
        """Our rows for this retailer that have a link and an active product (read only)."""
        return (
            CurrentPrice.objects
            .filter(retailer__slug=self.retailer_slug, product__is_active=True)
            .exclude(url='')
            .select_related('product')
            .order_by('id')
        )

    def run(self, dry_run=False):
        """
        Read the store's catalogue, look up rows it lacks, and refresh our rows.

        With ``dry_run`` the store is read but nothing at all is written (no
        ScrapeJob either): the result says what a real run would change.
        """
        retailer = Retailer.objects.get(slug=self.retailer_slug)
        job = None if dry_run else ScrapeJob.objects.create(
            retailer=retailer, status='running', started_at=timezone.now())
        result, guard, errors = RunResult(job=job), RunGuard(), []
        by_key = self._group_rows(list(self.select_entries()), errors)
        result.rows = sum(len(rows) for rows in by_key.values())
        if not by_key:
            errors.append('no rows with a link for this retailer; the store was not contacted')
            return self._finish(result, guard, errors, job, dry_run)
        try:
            catalogue = self.read_catalogue()
            missing = {key: rows[0].url for key, rows in by_key.items() if key not in catalogue}
            if not self.block_error and len(missing) > len(by_key) * (1 - MIN_COVERAGE):
                raise FeedReadError(
                    f'the catalogue matched only {len(by_key) - len(missing)} of our {len(by_key)} '
                    f'handles (under {MIN_COVERAGE:.0%}); the store may have changed its feed')
            if self.block_error:
                extra = {}  # blocked part way: the unread pages wait for the next run, nothing is looked up
            else:
                extra = self.check_missing(missing) if missing else {}
                result.lookups = [self._describe_lookup(key, by_key[key], extra.get(key)) for key in missing]
        except FeedReadError as exc:
            guard.tripped_reason = f'{exc}; nothing was changed'
            catalogue, extra = {}, {}
        result.requests = self.requests_made
        errors.extend(self.notes)
        if not guard.tripped:
            self._plan_and_apply(by_key, catalogue, extra, guard, result, dry_run)
        return self._finish(result, guard, errors, job, dry_run)

    def _group_rows(self, entries, errors):
        """Group our rows by store handle (two of our products can share one listing)."""
        by_key = {}
        for entry in entries:
            key = self.key_from_url(entry.url)
            if not key:
                errors.append(f'[bad-url] row {entry.id} ({entry.product.name}): {entry.url}')
                continue
            by_key.setdefault(key, []).append(entry)
        return by_key

    def _describe_lookup(self, key, rows, item):
        """One line for a row the catalogue lacked: what its own page said."""
        names = ' / '.join(f'row {row.id} {row.product.name}' for row in rows)
        if item is GONE:
            outcome = 'gone (the store says the product no longer exists)'
        elif item is None:
            outcome = 'not checked or unclear, left unchanged'
        else:
            outcome = (f'found on its own page: {self.currency_symbol}{item.price}, '
                       f'{"in stock" if item.in_stock else "out of stock"}')
        return f'{names} [{key}]: {outcome}'

    def _plan_and_apply(self, by_key, catalogue, extra, guard, result, dry_run):
        """Compare every row with the store and save (or, in a dry run, only count) the changes."""
        unchanged_ids = []
        for key, rows in by_key.items():
            item = catalogue.get(key) or extra.get(key)
            for entry in rows:
                self._compare_row(entry, item, guard, result, unchanged_ids, dry_run)
        result.unchanged = len(unchanged_ids)
        if unchanged_ids and not dry_run:
            CurrentPrice.objects.filter(id__in=unchanged_ids).update(last_seen=timezone.now())

    def _compare_row(self, entry, item, guard, result, unchanged_ids, dry_run):
        """Decide what happens to one row and apply it (unless dry run)."""
        was_priced = entry.price is not None
        if item is None:
            result.unseen += 1
            return
        result.found += 1
        guard.record_ok(was_priced)
        if item is GONE or item.price is None:
            if was_priced:
                guard.defer_blank(entry, 'no longer listed' if item is GONE else 'listed without a price')
            return
        manual = entry.manual_url_override
        new_stock = entry.in_stock if manual else item.in_stock
        if entry.price == item.price and (manual or (entry.in_stock == new_stock and not entry.not_available)):
            unchanged_ids.append(entry.id)
            return
        self._count_change(entry, item.price, new_stock, result)
        if dry_run:
            return
        entry.price = item.price
        if manual:
            entry.save(update_fields=['price', 'last_seen'])
            return
        entry.in_stock = new_stock
        entry.not_available = False
        entry.save(update_fields=['price', 'in_stock', 'not_available', 'last_seen'])

    def _count_change(self, entry, new_price, new_stock, result):
        """Tally one changed row (direction of the price move, stock flips) and keep a few samples."""
        result.updated += 1
        if entry.price is not None and new_price > entry.price:
            result.price_up += 1
        elif entry.price is not None and new_price < entry.price:
            result.price_down += 1
        if entry.in_stock and not new_stock:
            result.went_out += 1
        elif not entry.in_stock and new_stock:
            result.came_back += 1
        if len(result.samples) < 15:
            sign = self.currency_symbol
            result.samples.append(
                f'{entry.product.name[:60]}: {sign}{entry.price} -> {sign}{new_price}, '
                f'{"in" if entry.in_stock else "out"} -> {"in" if new_stock else "out"}')

    def _finish(self, result, guard, errors, job, dry_run):
        """Apply believable blanks, close the ScrapeJob and fill in the result."""
        if guard.tripped:
            result.status, result.reason = 'failed', guard.tripped_reason
        elif guard.blank_candidates and not guard.blanks_ok():
            result.status = 'failed'
            result.reason = (f'{len(guard.blank_candidates)} rows looked gone, more than the '
                             f'{guard.allowed_blanks()} a normal run has; nothing was blanked')
        if self.block_error:
            result.status = 'failed'
            result.reason = result.reason or f'blocked: {self.block_error}'
            errors.append(f'BLOCKED: {self.block_error}')
        if dry_run:
            result.blanked = len(guard.blank_candidates) if result.status == 'success' else 0
            return result
        job.products_found, job.prices_updated = result.rows, result.updated
        finish_status = finish_run(job, guard, errors, self.label)
        result.blanked = len(guard.blank_candidates) if finish_status == 'success' else 0
        # A block always ends the job as failed, even though the pages read before it were saved.
        result.status = 'failed' if self.block_error else finish_status
        if result.status != finish_status:
            job.status = result.status
            job.save(update_fields=['status'])
        return result
