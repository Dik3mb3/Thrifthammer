"""
Gaming Frome (gamingfrome.co.uk) price and stock refresh for our Gaming Frome rows.

Gaming Frome is a WordPress / WooCommerce shop. Its public Miniatures category pages (24 products
a page, about 138 pages) show every product's "Our Price" and stock line, so one run reads those
pages politely (one request at a time, 10-14 s apart, about half an hour) and refreshes our
prices.CurrentPrice rows for the "gaming-frome" retailer. A row whose product no category page
showed (a product outside the Miniatures category, or one that moved between pages while the run
was reading) is looked up on its own product page, at most 250 per run (about an hour), so every
row is refreshed and the whole run stays well under three hours.

Only prices and stock are collected: no descriptions, no images, no page text is kept, and the
stored link is never written. The store's terms ban automated copying; the owner decided on
2026-12-16 that collecting prices only is acceptable, so this must never grow beyond that.

Rules on top of gundam_feed.GundamFeedScraper (robots.txt, pacing, 403/429 stop, run guard,
links never written) and price_rows.GbpPriceVetMixin (a price far from our GW UK price is left
unchanged):
  * Rows are matched by the product slug in the link (https://www.gamingfrome.co.uk/product/<slug>/);
    two of our products that share one listing (dual kits) share one request.
  * Stock, from the line the shop prints under each product:
      "N in stock" and "N in stock (can be backordered)"  = in stock
      "Available on back-order"                           = in stock (owner's rule, 2026-12-18:
                                                              back-order counts as in stock)
      "Out of stock"                                      = out of stock, price kept
    Any other wording leaves that row unchanged and is reported.
  * A card needs a readable price in pounds that is not above its own RRP; otherwise the row is
    left unchanged and reported. A product seen twice with different data is left unchanged.
  * A product page is read from its JSON-LD (price, GBP, availability InStock / BackOrder /
    PreOrder = in stock, OutOfStock = out of stock) and must be the page of the same slug.
  * A product page that no longer exists (404) means the shop removed the product: the row is
    blanked, only through RunGuard, so a believable handful at most.
  * A 403/429 stops the run at once: the pages already read are kept and saved, the run is marked
    failed ("BLOCKED"), and nothing is done to get around the block. A server error that ends
    the reading early is handled the same way (the pages read are kept, the run is marked failed).
  * A run that reads fewer than half of our rows (the shop changed its pages) changes nothing.

Usage (through update_gaming_frome_prices):
    python manage.py update_gaming_frome_prices --dry-run --pages 2   # read 2 pages, change nothing
    python manage.py update_gaming_frome_prices                       # every row (about 1.5 hours)
"""

import json
import re
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from scrapers.retailers.gundam_feed import (
    GONE, FeedItem, FeedReadError, GundamFeedScraper, to_price,
)
from scrapers.retailers.price_rows import GbpPriceVetMixin

BASE_URL = 'https://www.gamingfrome.co.uk'
HOSTS = {'gamingfrome.co.uk', 'www.gamingfrome.co.uk'}
CATEGORY_PATH = '/product-category/miniatures/'
MAX_PAGES = 200                    # safety cap on category pages (the shop has about 138)
MAX_LOOKUPS = 250                  # product pages per run for rows no category page showed
HTML_HEADERS = {'Accept': 'text/html'}

_POUNDS = re.compile(r'£\s*([\d,]+\.\d{2})')
_MAX_PAGES_ATTR = re.compile(r'data-max-pages="(\d+)"')
_IN_STOCK = re.compile(r'\d+ in stock( \(can be backordered\))?')
_AVAILABILITY = {'instock': True, 'backorder': True, 'preorder': True, 'outofstock': False}
_JSON_LD = re.compile(r'<script type="application/ld\+json"[^>]*>(.*?)</script>', re.S)


def stock_from_text(text):
    """True (in stock, back-order included), False (out of stock) or None (wording not understood)."""
    line = ' '.join((text or '').lower().split())
    if line == 'out of stock':
        return False
    if line == 'available on back-order' or _IN_STOCK.fullmatch(line):
        return True
    return None


class GamingFromeScraper(GbpPriceVetMixin, GundamFeedScraper):
    """Refresh Gaming Frome prices and stock from its category pages."""

    retailer_slug = 'gaming-frome'
    label = 'gaming-frome'

    def __init__(self, max_pages=None):
        """``max_pages``: read only this many category pages and skip the look-ups (a quick test run)."""
        super().__init__()
        self.max_pages = max_pages
        self.unclear = set()   # slugs whose listing was unclear: left unchanged, not looked up

    # ------------------------------------------------------------------
    # Our rows
    # ------------------------------------------------------------------

    def key_from_url(self, url):
        """The product slug in https://www.gamingfrome.co.uk/product/<slug>/ (lower case), or None."""
        parts = urlparse(url or '')
        segments = [part for part in parts.path.split('/') if part]
        if parts.netloc.lower() not in HOSTS or len(segments) != 2 or segments[0].lower() != 'product':
            return None
        return segments[1].lower()

    # ------------------------------------------------------------------
    # Category pages
    # ------------------------------------------------------------------

    def read_catalogue(self):
        """Read the Miniatures category pages and return {slug: FeedItem} for the cards that could be read."""
        items, page, last = {}, 1, MAX_PAGES
        while page <= last:
            if self.max_pages and page > self.max_pages:
                self.block_error = f'test run: only {self.max_pages} category pages were read'
                break
            path = CATEGORY_PATH if page == 1 else f'{CATEGORY_PATH}page/{page}/'
            try:
                html = self.fetch('GET', f'{BASE_URL}{path}', headers=HTML_HEADERS).decode('utf-8', 'replace')
            except FeedReadError as exc:
                if exc.status == 404 and items:
                    break                                    # past the last page
                if not items:
                    raise
                self.block_error = f'{exc}; {len(items)} products read before it were kept'
                self.notes.append(f'[stopped-early] {exc}; the rest waits for the next run')
                break
            cards = self._parse_listing(html)
            if page == 1:
                match = _MAX_PAGES_ATTR.search(html)
                last = min(int(match.group(1)), MAX_PAGES) if match else MAX_PAGES
            if not cards:
                break
            for slug, item, note in cards:
                self._add_card(items, slug, item, note)
            page += 1
        if not items:
            raise FeedReadError('no product cards could be read; the shop may have changed its pages')
        return items

    def _add_card(self, items, slug, item, note):
        """Keep one card; an unreadable card, or one seen twice with different data, is left out and reported."""
        if item is None:
            self._mark_unclear(items, slug, note)
        elif slug in items and items[slug] != item:
            self._mark_unclear(items, slug, f'[listed-twice] {slug}: two different prices or stock answers; '
                                            'row left unchanged')
        elif slug not in self.unclear:
            items[slug] = item

    def _mark_unclear(self, items, slug, note):
        """Leave this slug's rows unchanged for the whole run and report why (once)."""
        items.pop(slug, None)
        if slug not in self.unclear:
            self.unclear.add(slug)
            self.notes.append(note)

    def _parse_listing(self, html):
        """[(slug, FeedItem or None, note)] for the product cards of one category page."""
        soup = BeautifulSoup(html, 'html.parser')
        cards = [self._parse_card(card) for card in soup.select('div.gf__product-card')]
        return [card for card in cards if card[0]]

    def _parse_card(self, card):
        """One product card: (slug, FeedItem, '') or (slug, None, why it was left out)."""
        link = card.select_one('a.gf__product-card_title')
        slug = self.key_from_url(link.get('href', '')) if link else None
        if not slug:
            return None, None, ''
        shown = _POUNDS.search(self._amount_text(card.select_one('.gf__price-now')))
        if not shown:
            return slug, None, f'[no-price] {slug}: no price in pounds on the card; row left unchanged'
        price = to_price(shown.group(1).replace(',', ''))
        rrp = _POUNDS.search(self._amount_text(card.select_one('.strikediag')))
        if price is None or (rrp and price > to_price(rrp.group(1).replace(',', ''))):
            return slug, None, f'[odd-price] {slug}: price {shown.group(1)} not believable on the card; row left unchanged'
        stock_tag = card.select_one('.stock')
        in_stock = stock_from_text(stock_tag.get_text(' ', strip=True) if stock_tag else '')
        if in_stock is None:
            return slug, None, f'[odd-stock] {slug}: stock line not understood; row left unchanged'
        return slug, FeedItem(price=price, in_stock=in_stock), ''

    @staticmethod
    def _amount_text(tag):
        """The text of a price tag's amount ("£23.60"), or '' when the tag is missing."""
        amount = tag.select_one('.woocommerce-Price-amount') if tag else None
        return amount.get_text('', strip=True) if amount else ''

    # ------------------------------------------------------------------
    # Rows the category pages did not show
    # ------------------------------------------------------------------

    def check_missing(self, missing):
        """
        Look up on its own product page each slug the category pages did not show (at most MAX_LOOKUPS).

        404 = the shop removed the product (GONE). A page that cannot be read with confidence is
        reported and left unchanged. A block stops the look-ups.
        """
        found = {}
        todo = {slug: url for slug, url in missing.items() if slug not in self.unclear}
        for slug, url in list(todo.items())[:MAX_LOOKUPS]:
            try:
                html = self.fetch('GET', url, headers=HTML_HEADERS).decode('utf-8', 'replace')
            except FeedReadError as exc:
                if exc.status in (404, 410):
                    found[slug] = GONE
                    continue
                self.notes.append(f'[lookup-skipped] {slug}: {exc}')
                if exc.blocked:
                    self.block_error = str(exc)
                    break
                continue
            item = self._parse_product_page(slug, html)
            if item is not None:
                found[slug] = item
        if len(todo) > MAX_LOOKUPS:
            self.notes.append(f'[lookup-capped] {len(todo) - MAX_LOOKUPS} rows not looked up this run')
        return found

    def _parse_product_page(self, slug, html):
        """FeedItem from a product page's JSON-LD; None (reported) when it is not clearly this product."""
        offer = self._product_offer(html)
        if offer is None or self.key_from_url(offer.get('url', '')) != slug:
            return self._refuse('other-page', slug, 'no product data, or the page answers for a different address')
        price = to_price(offer.get('price'))
        availability = str(offer.get('availability') or '').rsplit('/', 1)[-1].lower()
        if price is None or offer.get('priceCurrency') != 'GBP' or availability not in _AVAILABILITY:
            return self._refuse('unclear-page', slug, 'price, currency or stock not readable')
        return FeedItem(price=price, in_stock=_AVAILABILITY[availability])

    @staticmethod
    def _product_offer(html):
        """{url, price, priceCurrency, availability} of the first Offer in the page's JSON-LD Product, or None."""
        for block in _JSON_LD.findall(html):
            try:
                data = json.loads(block)
            except ValueError:
                continue
            nodes = data.get('@graph') if isinstance(data, dict) and '@graph' in data else [data]
            for node in nodes if isinstance(nodes, list) else []:
                if not isinstance(node, dict) or node.get('@type') != 'Product':
                    continue
                offers = node.get('offers')
                offers = [o for o in (offers if isinstance(offers, list) else [offers]) if isinstance(o, dict)]
                if offers:
                    return {'url': offers[0].get('url') or node.get('url'), 'price': offers[0].get('price'),
                            'priceCurrency': offers[0].get('priceCurrency'),
                            'availability': offers[0].get('availability')}
        return None

    def _refuse(self, tag, slug, reason):
        """Note why this page was not trusted and return None, so its rows stay unchanged."""
        self.notes.append(f'[{tag}] {slug}: {reason}; row left unchanged')
        return None
