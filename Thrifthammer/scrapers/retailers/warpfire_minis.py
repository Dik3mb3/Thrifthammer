"""
Warpfire Minis (warpfireminis.com) price and stock refresh for our Warhammer-range rows.

Warpfire is a BigCommerce store. Like the Gundam catalogue stores it shows prices
and stock on its public category pages (100 products a page), so one run reads
those pages politely (one request at a time, 10-14 s apart) and refreshes our
prices.CurrentPrice rows for the "warpfire-minis" retailer. A row whose product
no category page showed is looked up on its own product page, so every row is
refreshed.

Rules on top of gundam_feed.GundamFeedScraper (robots.txt, pacing, 403/429 stop,
run guard, links never written):
  * Price and stock only. The stored URL is never written; rows are matched by the
    product handle in the URL (https://warpfireminis.com/<handle>/).
  * A card counts as in stock when its button says "Add to Cart" or "Pre-Order"
    and as out of stock when it says "Out of Stock". Anything else (a button we
    do not know, a badge that disagrees with the button) leaves that row
    unchanged and is reported.
  * Every card's price is read twice (the price element and the product link's
    label); if they differ, or no price can be read, the row is left unchanged.
  * A price far from our own MSRP (under 40% or over 125%) is left unchanged and
    reported, so a wrong page or a changed page layout cannot write a wrong price.
  * A product page that no longer exists (404) means Warpfire removed the product:
    the row is blanked, only through RunGuard, so a believable handful at most.
    A page that answers with a different product (a redirect) is reported and left
    unchanged.
  * Prices are US dollars; a product page that says another currency is left unchanged.

Usage:
    python manage.py update_warpfire_prices --dry-run   # read the store, change nothing
    python manage.py update_warpfire_prices
"""

import re
from decimal import Decimal
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from scrapers.retailers.gundam_feed import (
    GONE, FeedItem, FeedReadError, GundamFeedScraper, to_price,
)
from scrapers.retailers.price_rows import PriceRowsMixin

BASE_URL = 'https://warpfireminis.com'
HOSTS = {'warpfireminis.com', 'www.warpfireminis.com'}
PAGE_SIZE = 100                    # products per category page (the store's own maximum)
MAX_PAGES = 40                     # safety cap per category
MAX_LOOKUPS = 300                  # product pages per run for rows no category page showed
PRICE_RATIO = (Decimal('0.4'), Decimal('1.25'))  # believable price / our MSRP
HTML_HEADERS = {'Accept': 'text/html'}

# Category pages read every run (checked 2026-12-09: together they list our rows).
CATEGORIES = (
    '/warhammer-40k/',
    '/age-of-sigmar/',
    '/star-wars-legion/',
    '/starcraft/',
    '/more-games/games-workshop/middle-earth-strategy-battle-game/',
)

_DOLLARS = re.compile(r'\$\s*([\d,]+\.\d{2})')
_BUY_WORDS = ('add to cart', 'pre-order', 'preorder')


class WarpfireMinisScraper(PriceRowsMixin, GundamFeedScraper):
    """Refresh Warpfire Minis prices and stock from its category pages."""

    retailer_slug = 'warpfire-minis'
    label = 'warpfire-minis'

    def __init__(self):
        """Handles whose listing was unclear: left unchanged and not looked up."""
        super().__init__()
        self.unclear = set()

    # ------------------------------------------------------------------
    # Our rows
    # ------------------------------------------------------------------

    def key_from_url(self, url):
        """The product handle in https://warpfireminis.com/<handle>/ (lower case), or None."""
        parts = urlparse(url or '')
        segments = [part for part in parts.path.split('/') if part]
        if parts.netloc.lower() not in HOSTS or len(segments) != 1:
            return None
        return segments[0].lower()

    # ------------------------------------------------------------------
    # Category pages
    # ------------------------------------------------------------------

    def read_catalogue(self):
        """Read every category page and return {handle: FeedItem} for the cards that could be read."""
        items = {}
        for path in CATEGORIES:
            for page in range(1, MAX_PAGES + 1):
                html = self.fetch('GET', f'{BASE_URL}{path}?limit={PAGE_SIZE}&page={page}',
                                  headers=HTML_HEADERS).decode('utf-8', 'replace')
                cards, has_next = self._parse_listing(html)
                if not cards:
                    break
                for handle, item, note in cards:
                    self._add_card(items, handle, item, note)
                if not has_next:
                    break
        if not items:
            raise FeedReadError('no product cards could be read; the store may have changed its pages')
        return items

    def _add_card(self, items, handle, item, note):
        """Keep one card; an unreadable card, or one seen twice with different data, is left out and reported."""
        if item is None:
            self._mark_unclear(items, handle, note)
        elif handle in items and items[handle] != item:
            self._mark_unclear(items, handle, f'[listed-twice] {handle}: two different prices or stock answers; '
                                              'row left unchanged')
        elif handle not in self.unclear:
            items[handle] = item

    def _mark_unclear(self, items, handle, note):
        """Leave this handle's rows unchanged for the whole run and report why (once)."""
        items.pop(handle, None)
        if handle not in self.unclear:
            self.unclear.add(handle)
            self.notes.append(note)

    def _parse_listing(self, html):
        """Return ([(handle, FeedItem or None, note)], has_next_page) for one category page."""
        soup = BeautifulSoup(html, 'html.parser')
        cards = [self._parse_card(card) for card in soup.select('li.product')]
        has_next = any(a.get_text(strip=True).lower() == 'next' for a in soup.select('.pagination a'))
        return [card for card in cards if card[0]], has_next

    def _parse_card(self, card):
        """One product card: (handle, FeedItem, '') or (handle, None, why it was left out)."""
        link = card.select_one('.card-title a')
        handle = self.key_from_url(link.get('href', '')) if link else None
        if not handle:
            return None, None, ''
        price_tag = card.select_one('[data-product-price-without-tax]')
        shown = _DOLLARS.search(price_tag.get_text(' ', strip=True)) if price_tag else None
        labelled = _DOLLARS.search(link.get('aria-label', ''))
        if not shown or not labelled or shown.group(1) != labelled.group(1):
            return handle, None, f'[no-price] {handle}: price missing or its two copies differ; row left unchanged'
        in_stock = self._card_stock(card)
        if in_stock is None:
            return handle, None, f'[odd-stock] {handle}: button not understood; row left unchanged'
        return handle, FeedItem(price=to_price(shown.group(1).replace(',', '')), in_stock=in_stock), ''

    @staticmethod
    def _card_stock(card):
        """True/False from the card's button and stock badge; None when they are unclear or disagree."""
        button = card.select_one('.card-figcaption-button')
        text = button.get_text(' ', strip=True).lower() if button else ''
        badge = card.select_one('.stock-message')
        badge_out = bool(badge and 'out of stock' in badge.get_text(' ', strip=True).lower())
        if 'out of stock' in text:
            return False
        if any(word in text for word in _BUY_WORDS):
            return None if badge_out else True
        return None

    # ------------------------------------------------------------------
    # Rows the category pages did not show
    # ------------------------------------------------------------------

    def check_missing(self, missing):
        """
        Look up on its own product page each handle the category pages did not show.

        404 = Warpfire removed the product (GONE). A page that cannot be read
        with confidence is reported and left unchanged. A block stops the look-ups.
        """
        found = {}
        todo = {handle: url for handle, url in missing.items() if handle not in self.unclear}
        for handle, url in list(todo.items())[:MAX_LOOKUPS]:
            try:
                html = self.fetch('GET', url, headers=HTML_HEADERS).decode('utf-8', 'replace')
            except FeedReadError as exc:
                if exc.status == 404:
                    found[handle] = GONE
                    continue
                self.notes.append(f'[lookup-skipped] {handle}: {exc}')
                if exc.blocked:
                    break
                continue
            item = self._parse_product_page(handle, html)
            if item is not None:
                found[handle] = item
        if len(todo) > MAX_LOOKUPS:
            self.notes.append(f'[lookup-capped] {len(todo) - MAX_LOOKUPS} rows not looked up this run')
        return found

    def _parse_product_page(self, handle, html):
        """FeedItem from a product page's metadata; None (reported) when it is not clearly this product."""
        soup = BeautifulSoup(html, 'html.parser')
        meta = {(m.get('property') or m.get('name') or ''): (m.get('content') or '') for m in soup.find_all('meta')}
        if self.key_from_url(meta.get('og:url', '')) != handle:
            self.notes.append(f'[other-page] {handle}: the page answers for a different address; row left unchanged')
            return None
        price = to_price(meta.get('product:price:amount'))
        availability = meta.get('og:availability', '').lower()
        if price is None or meta.get('product:price:currency', 'USD') != 'USD' or availability not in ('instock', 'oos'):
            self.notes.append(f'[unclear-page] {handle}: price, currency or stock not readable; row left unchanged')
            return None
        return FeedItem(price=price, in_stock=availability == 'instock')

    # ------------------------------------------------------------------
    # Compare and save
    # ------------------------------------------------------------------

    def _vet(self, entry, item):
        """The item, or None (reported) when its price is far from our MSRP for this product."""
        msrp = entry.product.msrp
        if item is None or item is GONE or item.price is None or not msrp:
            return item
        if not PRICE_RATIO[0] <= item.price / msrp <= PRICE_RATIO[1]:
            self.notes.append(f'[odd-price] row {entry.id} {entry.product.name[:50]}: ${item.price} '
                              f'against MSRP ${msrp}; row left unchanged')
            return None
        return item
