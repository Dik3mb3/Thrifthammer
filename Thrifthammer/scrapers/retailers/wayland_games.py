"""
Wayland Games UK (waylandgames.co.uk) price and stock refresh for our Warhammer-range rows.

Wayland's storefront is a Next.js shop. Its category pages put only the first 20 products in
the page itself; the rest load through the shop's own script API, which this scraper never
calls. Each product's own page, on the other hand, carries its price and stock in the page
(schema.org JSON-LD plus the server-side page data), and product pages are allowed by the
shop's robots.txt. So one run opens every one of our Wayland product pages (about 2,450) one at
a time, 1-2 s apart (a page answers in about 2.5 s, so a full run takes about 2.7 hours and no
price is ever weeks old), and refreshes prices.CurrentPrice rows for the "wayland-games" retailer.
robots.txt is read and obeyed by gundam_feed.GundamFeedScraper (checked 2026-12-11: only
/catalog/, /search, /checkout/, /customer/ and sorting parameters are disallowed, with no
Crawl-delay for us).

Wayland's pages sit behind PerimeterX bot scoring. A first local run of about 190 pages at
10-14 s apart was answered with HTTP 403 on page 146, and the block then covered the whole
address (even a normal browser got a "press and hold" check). The owner chose on 2026-12-16 to
read every page in one fast run anyway (1-2 s apart) so prices stay fresh, accepting that a
block may come. So on a 403/429 the scraper stops at once, keeps and saves the pages it had
already read, and marks the run failed ("BLOCKED"); the stalest rows go first, so the next run
carries on with the pages not yet read, after the command's one-hour wait. It never tries to get
around the block.

Rules on top of gundam_feed.GundamFeedScraper (robots.txt, pacing, 403/429 stop, run guard,
links never written):
  * Price and stock only. The stored URL is never written; a row is matched by the product
    handle in the URL (https://www.waylandgames.co.uk/<handle>). Rows that share a page
    (one box that builds several of our products) cost one request.
  * The price is the shop's own final price in pounds (what a shopper pays). It must be the
    same in the JSON-LD and in the page data, in GBP, and not above the shop's own RRP.
    Anything else leaves the row unchanged and is reported.
  * A sold-out page still shows its price: the price is stored with in_stock False. A page
    that says IN_STOCK but has no units left ("Stock Coming Soon", back order, pre-order)
    is stored as not in stock, like the first seed did.
  * A page that answers for another product (different sku or address) is reported and left
    unchanged. A price far from our msrp_gbp (under 40% or over 150%) is reported and left
    unchanged.
  * A 404/410 page means Wayland removed the product: the row is blanked, only through
    RunGuard, so a believable handful at most.
  * The stalest rows go first (oldest last_seen), so a run cut short still refreshes the
    rows that waited longest. ``limit`` caps the pages one run opens; the command splits a
    full run into chunks so a block loses at most one chunk of work.

Usage (through update_wayland_prices):
    python manage.py update_wayland_prices --dry-run --limit 20   # read 20 pages, change nothing
    python manage.py update_wayland_prices                        # every row, 1-2 s apart (about 2.7 hours)
    python manage.py update_wayland_prices --limit 200            # only the 200 stalest pages
"""

import json
import logging
import re
from decimal import Decimal
from urllib.parse import urlparse

from prices.models import CurrentPrice
from scrapers.retailers.gundam_feed import (
    GONE, FeedItem, FeedReadError, GundamFeedScraper, to_price,
)
from scrapers.retailers.price_rows import PriceRowsMixin

logger = logging.getLogger(__name__)

BASE_URL = 'https://www.waylandgames.co.uk'
HOSTS = {'waylandgames.co.uk', 'www.waylandgames.co.uk'}
PRICE_RATIO = (Decimal('0.4'), Decimal('1.5'))   # believable price / our msrp_gbp
PAGE_DELAY = (1.0, 2.0)                          # seconds between two pages (a full run fits in under 3 hours)
MAX_FAILURES_IN_A_ROW = 8                        # unreadable pages in a row before the chunk stops
HTML_HEADERS = {'Accept': 'text/html'}
IN_STOCK, OUT_OF_STOCK = 'IN_STOCK', 'OUT_OF_STOCK'

_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
_JSON_LD = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
_CODE_AT_END = re.compile(r'-(\d{8,14})$')       # the GW code that ends almost every Wayland handle
# A few older products have no code in their address and sit under manufacturer-a-z/<brand>/<name>.
_MANUFACTURER_PATH = re.compile(r'^manufacturer-a-z/[a-z0-9-]+/[a-z0-9-]+$')


class WaylandGamesScraper(PriceRowsMixin, GundamFeedScraper):
    """Refresh Wayland Games prices and stock from the product pages."""

    retailer_slug = 'wayland-games'
    label = 'wayland-games'

    def __init__(self, limit=None, skip=()):
        """``limit``: most product pages to open (None = all); ``skip``: handles already done this command run."""
        super().__init__()
        self.delay_range = PAGE_DELAY
        self.limit = limit
        self.skip = set(skip)
        self.due_handles = []
        self.handles_read = set()

    # ------------------------------------------------------------------
    # Our rows
    # ------------------------------------------------------------------

    def key_from_url(self, url):
        """
        The product handle in https://www.waylandgames.co.uk/<handle> (lower case), or None.

        The handle is one path segment, or manufacturer-a-z/<brand>/<name> for the few
        older products whose address carries no code. Any other path is not a product page.
        """
        parts = urlparse(url or '')
        segments = [part.lower() for part in parts.path.split('/') if part]
        if parts.netloc.lower() not in HOSTS or not segments:
            return None
        handle = '/'.join(segments)
        if len(segments) == 1 or _MANUFACTURER_PATH.match(handle):
            return handle
        return None

    def select_entries(self):
        """Our Wayland rows with a link, stalest first, limited to ``limit`` product pages (read only)."""
        rows = (
            CurrentPrice.objects
            .filter(retailer__slug=self.retailer_slug, product__is_active=True)
            .exclude(url='')
            .select_related('product')
            .order_by('last_seen', 'id')
        )
        chosen, handles = [], []
        for entry in rows:
            key = self.key_from_url(entry.url)
            if key in self.skip or (key is None and self.skip):
                continue
            if key is not None and key not in handles:
                if self.limit is not None and len(handles) >= self.limit:
                    continue
                handles.append(key)
            chosen.append(entry)
        self.due_handles = handles
        return chosen

    # ------------------------------------------------------------------
    # The product pages
    # ------------------------------------------------------------------

    def read_catalogue(self):
        """Open each due product page and return {handle: FeedItem or GONE} for the pages read with confidence."""
        items, failures = {}, 0
        for number, handle in enumerate(self.due_handles, start=1):
            try:
                html = self.fetch('GET', f'{BASE_URL}/{handle}', headers=HTML_HEADERS).decode('utf-8', 'replace')
            except FeedReadError as exc:
                if exc.status in (404, 410):
                    items[handle] = GONE
                    self.handles_read.add(handle)
                    failures = 0
                    continue
                if exc.blocked:
                    return self._stop_blocked(exc, items)
                failures += 1
                self.notes.append(f'[lookup-skipped] {handle}: {exc}')
                if failures >= MAX_FAILURES_IN_A_ROW:
                    raise FeedReadError(f'{failures} product pages in a row could not be read; the run stopped')
                continue
            failures = 0
            self.handles_read.add(handle)
            item = self._parse_product_page(handle, html)
            if item is not None:
                items[handle] = item
            if number % 50 == 0:
                logger.info('[wayland-games] %d of %d pages read', number, len(self.due_handles))
        if not items:
            raise FeedReadError('no product page could be read; the store may have changed its pages')
        return items

    def _stop_blocked(self, exc, items):
        """
        The shop answered 403/429: stop asking, but keep the pages already read.

        With nothing read yet the error is raised (the run changes nothing). Otherwise
        ``block_error`` marks the run as blocked and the pages read so far are returned,
        so they are saved and only the unread pages wait for a later run.
        """
        self.block_error = f'{exc}; {len(items)} pages read before it were kept' if items else str(exc)
        if not items:
            raise exc
        self.notes.append(f'[blocked] {exc}; stopped after {len(items)} pages, the rest wait for the next run')
        return items

    def check_missing(self, missing):
        """Nothing more to look up: every page was already opened by read_catalogue."""
        return {}

    @staticmethod
    def _next_product(html):
        """The product record inside the page's server-side data, or None."""
        match = _NEXT_DATA.search(html)
        if not match:
            return None
        try:
            data = json.loads(match.group(1))
        except ValueError:
            return None
        state = ((data.get('props') or {}).get('pageProps') or {}).get('dehydratedState') or {}
        for query in state.get('queries') or []:
            if (query.get('queryKey') or [None])[0] == 'product':
                record = (query.get('state') or {}).get('data')
                return record if isinstance(record, dict) else None
        return None

    @staticmethod
    def _ld_offer(html):
        """The schema.org Offer of the page's Product block, or None."""
        for block in _JSON_LD.findall(html):
            try:
                data = json.loads(block)
            except ValueError:
                continue
            nodes = data if isinstance(data, list) else [data] + list(data.get('@graph') or [])
            for node in nodes:
                if isinstance(node, dict) and node.get('@type') == 'Product':
                    offer = node.get('offers')
                    return offer if isinstance(offer, dict) else None
        return None

    @staticmethod
    def _final_price(product):
        """(price, regular price) in GBP from the page data; (None, None) when missing, mixed or not pounds."""
        prices = (product.get('priceRange') or {})
        low, high = prices.get('minimum_price') or {}, prices.get('maximum_price') or {}
        final, regular = low.get('final_price') or {}, low.get('regular_price') or {}
        if final != (high.get('final_price') or {}) or final.get('currency') != 'GBP':
            return None, None
        return to_price(final.get('value')), to_price(regular.get('value'))

    def _page_problem(self, handle, product, offer):
        """(note tag, reason) when this page cannot be trusted for this handle, else None."""
        if product is None or offer is None:
            return 'unclear-page', 'price and stock data not found'
        code = _CODE_AT_END.search(handle)
        if (product.get('url') or '').strip('/').lower() != handle or (code and str(product.get('sku')) != code.group(1)):
            return 'other-page', 'the page answers for a different product'
        if product.get('canShow') is False or product.get('wishlistOnly'):
            return 'not-shown', 'the shop does not show this product'
        price, regular = self._final_price(product)
        if price is None or offer.get('priceCurrency') != 'GBP' or to_price(offer.get('price')) != price:
            return 'price-mismatch', 'price missing, not in pounds, or its two copies differ'
        if regular is not None and price > regular:
            return 'odd-price', f'price £{price} is above the shop\'s own RRP £{regular}'
        status, available = product.get('stockStatus'), str(offer.get('availability') or '')
        if (status, available.rsplit('/', 1)[-1]) not in ((IN_STOCK, 'InStock'), (OUT_OF_STOCK, 'OutOfStock')):
            return 'odd-stock', f'stock answer not understood ({status} / {available})'
        return None

    def _parse_product_page(self, handle, html):
        """FeedItem from a product page; None (reported) when the page cannot be trusted."""
        product, offer = self._next_product(html), self._ld_offer(html)
        problem = self._page_problem(handle, product, offer)
        if problem:
            self.notes.append(f'[{problem[0]}] {handle}: {problem[1]}; row left unchanged')
            return None
        price, _regular = self._final_price(product)
        in_stock = product['stockStatus'] == IN_STOCK and (product.get('remainingStock') or 0) > 0
        return FeedItem(price=price, in_stock=in_stock)

    # ------------------------------------------------------------------
    # Compare and save
    # ------------------------------------------------------------------

    def _vet(self, entry, item):
        """The item, or None (reported) when its price is far from our GW UK price for this product."""
        msrp = entry.product.msrp_gbp
        if item is None or item is GONE or item.price is None or not msrp:
            return item
        if not PRICE_RATIO[0] <= item.price / msrp <= PRICE_RATIO[1]:
            self.notes.append(f'[odd-price] row {entry.id} {entry.product.name[:50]}: £{item.price} '
                              f'against GW UK £{msrp}; row left unchanged')
            return None
        return item

    @staticmethod
    def _count_change(entry, new_price, new_stock, result):
        """The base tally, with pounds in the sample lines."""
        before = len(result.samples)
        GundamFeedScraper._count_change(entry, new_price, new_stock, result)
        if len(result.samples) > before:
            result.samples[-1] = result.samples[-1].replace('$', '£')
