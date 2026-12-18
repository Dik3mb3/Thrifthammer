"""
Zatu Games UK (zatu.com) price and stock refresh for our Zatu rows.

Zatu is a Shopify store. Every product has a small JSON page of its own, /products/<handle>.js
(about 3 KB: price in pence, "available", one entry per variant), which Shopify publishes for
shop pages to use and which Zatu's robots.txt allows (checked 2026-12-16: it blocks only
/search, /cart, checkout and account pages, sort and filter addresses; no Crawl-delay). So one
run opens every one of our Zatu products, one at a time, 2-3 s apart (about 2.5 hours for the
2,625 distinct products, so prices are never weeks old), and refreshes prices.CurrentPrice rows
for the "zatu-games" retailer. The shop's own product pages are about 1.3 MB each and are opened
only once per chunk of 300 products, for the currency check below.

Zatu's edge does throttle (a plain request for /products.json was answered HTTP 429 once on
2026-12-16). A 429 is waited out once for the time the store asks; a second 429, or a 403, stops
the run at once: the pages already read are kept and saved, the run is marked failed ("BLOCKED")
and the stalest-first order means the next run carries on with the pages not yet read. There is
no cooldown after a block (the next run starts normally). It never tries to get around a block,
and it never touches the cart or checkout.

Rules on top of price_rows.OnePagePerProductMixin (robots.txt, pacing, 403/429 stop, run guard,
links never written):
  * Price and stock only. A row is matched by the product handle in the URL
    (https://zatu.com/products/<handle>).
  * The .js page has no currency, and Zatu can show dollars to a visitor in another country
    (its first page may redirect to /en-us). So the first page read in each run is checked against
    the shop's own product page: its JSON-LD must say GBP, Shopify.currency must be GBP, and its
    price must equal the .js price (this also proves the pence-to-pounds step). Any difference
    stops the run and changes nothing.
  * Zatu also lists cheaper "A Grade" (outlet) copies of many kits as a second variant: a page
    with several variants is read through its variant titled "New" only (the page's own top-level
    price and stock mix the variants). No single "New" variant means the page is not read.
  * A page that answers for another product (a different handle, e.g. after a redirect) or has a
    price above its own compare-at price is reported and left unchanged.
  * "available" true is stored as in stock (that is what Zatu sells, pre-orders included), false
    as out of stock with the price kept, like the first snapshot did.
  * A 404/410 page means Zatu removed the product: the row is blanked, only through RunGuard, so
    a believable handful at most.
  * A price far from our msrp_gbp (under 40% or over 150%) or, without one, from the stored
    price (under a quarter or over four times) is reported and left unchanged.

Usage (through update_zatu_prices):
    python manage.py update_zatu_prices --dry-run --limit 10   # read 10 pages, change nothing
    python manage.py update_zatu_prices                        # every row, 2-3 s apart (about 2.5 hours)
    python manage.py update_zatu_prices --limit 300            # only the 300 stalest pages
"""

import json
import re
from urllib.parse import urlparse

from scrapers.retailers.gundam_feed import FeedItem, FeedReadError, GundamFeedScraper, to_price
from scrapers.retailers.price_rows import OnePagePerProductMixin

BASE_URL = 'https://zatu.com'
HOSTS = {'zatu.com', 'www.zatu.com'}
JSON_HEADERS = {'Accept': 'application/json'}
HTML_HEADERS = {'Accept': 'text/html'}

_JSON_LD = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)
_SHOPIFY_CURRENCY = re.compile(r'Shopify\.currency\s*=\s*(\{[^}]*\})')


class ZatuGamesScraper(OnePagePerProductMixin, GundamFeedScraper):
    """Refresh Zatu Games prices and stock from the products' own JSON pages."""

    retailer_slug = 'zatu-games'
    label = 'zatu-games'
    page_delay = (2.0, 3.0)                  # seconds between two pages (a full run fits in under 3 hours)
    page_headers = JSON_HEADERS

    def __init__(self, limit=None, skip=()):
        """The price the shop's own page showed for the first page read (None until the currency check ran)."""
        super().__init__(limit=limit, skip=skip)
        self.checked_price = None

    # ------------------------------------------------------------------
    # Our rows and the pages
    # ------------------------------------------------------------------

    def key_from_url(self, url):
        """The product handle in https://zatu.com/products/<handle> (lower case), or None."""
        parts = urlparse(url or '')
        segments = [part for part in parts.path.split('/') if part]
        if parts.netloc.lower() not in HOSTS or len(segments) != 2 or segments[0].lower() != 'products':
            return None
        return segments[1].lower()

    def page_url(self, handle):
        """The small JSON page of one product."""
        return f'{BASE_URL}/products/{handle}.js'

    # ------------------------------------------------------------------
    # Reading one product
    # ------------------------------------------------------------------

    def parse_page(self, handle, text):
        """FeedItem from a product's JSON page; None (reported) when it cannot be trusted for this handle."""
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return self._refuse('unclear-page', handle, 'the answer is not a product')
        if str(data.get('handle') or '').lower() != handle:
            return self._refuse('other-page', handle, 'the page answers for a different product')
        variant = self._new_variant(data.get('variants'))
        if variant is None:
            return self._refuse('variants', handle, 'no single "New" listing found among the variants')
        price, compare = to_price(variant.get('price'), cents=True), to_price(variant.get('compare_at_price'), cents=True)
        if price is None or not isinstance(variant.get('price'), int):
            return self._refuse('odd-price', handle, 'price missing or not whole pence')
        if len(data['variants']) == 1 and variant.get('price') != data.get('price'):
            return self._refuse('odd-price', handle, 'the price and its copy differ')
        if compare is not None and price > compare:
            return self._refuse('odd-price', handle, f'price £{price} is above the shop\'s own compare-at price £{compare}')
        available = variant.get('available')
        if not isinstance(available, bool) or (len(data['variants']) == 1 and available != data.get('available')):
            return self._refuse('odd-stock', handle, f'stock answer not understood ({available})')
        return FeedItem(price=price, in_stock=available)

    @staticmethod
    def _new_variant(variants):
        """
        The one variant to read: the only one, or the one titled "New" when Zatu also lists "A Grade"
        (outlet) copies of the same kit. None when there is no single such variant.

        A page's own top-level price and stock mix every variant (the cheapest price, available
        if any copy is), so with several variants they are not used.
        """
        variants = [v for v in (variants or []) if isinstance(v, dict)]
        if len(variants) == 1:
            return variants[0]
        new = [v for v in variants if str(v.get('title') or '').strip().lower() == 'new']
        return new[0] if len(new) == 1 else None

    def _refuse(self, tag, handle, reason):
        """Note why this page was not trusted and return None, so its rows stay unchanged."""
        self.notes.append(f'[{tag}] {handle}: {reason}; row left unchanged')
        return None

    # ------------------------------------------------------------------
    # The currency check
    # ------------------------------------------------------------------

    def on_first_item(self, handle, item):
        """
        Open the shop's own page of the first product read and check currency and price against it.

        Zatu may show dollars to a visitor in another country and the JSON page carries no
        currency, so a run whose first page is not in pounds, or whose price differs from the
        shop page, stops here and changes nothing.
        """
        html = self.fetch('GET', f'{BASE_URL}/products/{handle}', headers=HTML_HEADERS).decode('utf-8', 'replace')
        currency, prices = self._shop_page_offer(html)
        if currency != 'GBP' or self._shop_currency(html) not in ('GBP', None):
            raise FeedReadError(f'zatu.com is not showing prices in pounds ({currency}); the run stopped')
        if item.price not in prices:
            shown = ', '.join(f'£{price}' for price in sorted(prices)) or 'no price'
            raise FeedReadError(f'the product page of {handle} shows {shown} but its JSON page says £{item.price}; '
                                'the run stopped')
        self.checked_price = item.price

    @staticmethod
    def _shop_page_offer(html):
        """(currency, {prices}) of the Offers in the page's JSON-LD Product block, or (None, set())."""
        for block in _JSON_LD.findall(html):
            try:
                data = json.loads(block)
            except ValueError:
                continue
            nodes = data.get('@graph') if isinstance(data, dict) and '@graph' in data else [data]
            for node in nodes if isinstance(nodes, list) else []:
                if isinstance(node, dict) and node.get('@type') == 'Product':
                    offers = node.get('offers')
                    offers = [o for o in (offers if isinstance(offers, list) else [offers]) if isinstance(o, dict)]
                    if offers:
                        return offers[0].get('priceCurrency'), {to_price(o.get('price')) for o in offers} - {None}
        return None, set()

    @staticmethod
    def _shop_currency(html):
        """The currency in the page's Shopify.currency script (e.g. 'GBP'), or None when the page has none."""
        match = _SHOPIFY_CURRENCY.search(html)
        if not match:
            return None
        try:
            return json.loads(match.group(1)).get('active')
        except ValueError:
            return 'unreadable'
