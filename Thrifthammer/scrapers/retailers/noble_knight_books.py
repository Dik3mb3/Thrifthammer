"""
Noble Knight Games price and stock refresh for our book rows (prices.BookFormatPrice).

The kit scraper (noble_knight.py) reads prices.CurrentPrice only. Books keep one row per
format, so they are refreshed here, on the same daily slice as the kits. Rules:
  * One product page at a time, 10-14 s apart, under the plain "catalog-check" name,
    robots.txt obeyed, and the first 403 or 429 stops the run.
  * Price and stock only. The stored link (with its affiliate id) is never written.
  * Only a new copy counts. A page with no new copy (sold out, or used copies only)
    marks the row out of stock and keeps its last price.
  * A removed listing sends back the homepage; its row is blanked, only through
    RunGuard, so a believable handful at most.
  * A price under a quarter or over four times the stored one is left unchanged. (Rare
    editions sell far above the GW price, so the GW price is no guide.)

Usage:
    python manage.py update_noble_knight_book_prices --dry-run   # every book row, write nothing
    python manage.py run_scrapers noble-knight-games --shard 3/7 # kits, then this slice of books
"""

import json
import re
from decimal import Decimal
from urllib.parse import urlsplit, urlunsplit

from bs4 import BeautifulSoup

from prices.models import BookFormatPrice
from scrapers.retailers.gundam_feed import GONE, FeedItem, GundamFeedScraper, to_price
from scrapers.retailers.price_rows import OnePagePerProductMixin
from scrapers.safeguards import select_slice

HOSTS = {'nobleknight.com', 'www.nobleknight.com'}
_CURRENT_PRICE = re.compile(r'(?:New|Sale) Price\s*\$\s*([\d,]+\.\d{2})', re.IGNORECASE)
_ANY_PRICE = re.compile(r'\$\s*([\d,]+\.\d{2})')


class NobleKnightBookScraper(OnePagePerProductMixin, GundamFeedScraper):
    """Refresh Noble Knight book prices from each book's own page."""

    retailer_slug = 'noble-knight-games'
    label = 'noble-knight-books'
    currency_symbol = '$'
    price_model = BookFormatPrice
    page_delay = (10.0, 14.0)
    change_ratio = (Decimal('0.25'), Decimal('4'))  # believable new price / stored price

    def __init__(self, shard=None, limit=None):
        """``shard`` (index, count) and ``limit`` pick a slice of the book rows, as for the kits."""
        super().__init__(limit=limit)
        self.shard = shard
        self.pages = {}

    def key_from_url(self, url):
        """The Noble Knight product number in /P/<number>/<name>, or None."""
        parts = urlsplit(url or '')
        segments = [part for part in parts.path.split('/') if part]
        if parts.netloc.lower() not in HOSTS or len(segments) < 2 or segments[0].upper() != 'P':
            return None
        return segments[1] if segments[1].isdigit() else None

    def select_entries(self):
        """This slice of our Noble Knight book rows, remembering each page's address without tracking."""
        rows = (
            BookFormatPrice.objects
            .filter(retailer__slug=self.retailer_slug, product__is_active=True)
            .exclude(url='')
            .select_related('product')
            .order_by('id')
        )
        chosen = list(select_slice(rows, self.shard, self.limit))
        self.pages = {}
        for entry in chosen:
            key = self.key_from_url(entry.url)
            if key:
                parts = urlsplit(entry.url)
                self.pages[key] = urlunsplit((parts.scheme, parts.netloc, parts.path, '', ''))
        self.due_handles = list(self.pages)
        return chosen

    def page_url(self, handle):
        """The stored page address, without the affiliate id."""
        return self.pages[handle]

    def parse_page(self, handle, text):
        """FeedItem for the new copy, GONE for a removed listing, or None (reported) when unclear."""
        soup = BeautifulSoup(text, 'html.parser')
        link = soup.select_one('link[rel="canonical"]')
        address = link.get('href', '') if link else ''
        if address and urlsplit(address).path in ('', '/'):
            return GONE
        if self.key_from_url(address) != handle:
            self.notes.append(f'[other-page] {handle}: the page answers for a different product; row left unchanged')
            return None
        item, used_only = self.new_copy(soup)
        if item:
            return item
        if used_only:
            return FeedItem(price=None, in_stock=False)
        self.notes.append(f'[unclear-page] {handle}: no new or used copy could be read; row left unchanged')
        return None

    @classmethod
    def new_copy(cls, soup):
        """
        What a product page says about a new copy, for books and kits alike.

        Returns ``(item, used_only)``: ``item`` is the FeedItem of the new copy (None
        when the page shows none), ``used_only`` is True when the page's product data
        lists second-hand copies and nothing else.
        """
        offers = cls._offers(soup)
        item = cls._new_column(soup) or cls._new_offer(offers)
        used_only = not item and bool(offers) and all(
            str(o.get('itemCondition', '')).endswith('UsedCondition') for o in offers)
        return item, used_only

    @staticmethod
    def _offers(soup):
        """The offers in the page's product data (a list, empty when there is none)."""
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                data = json.loads(script.string or '')
            except ValueError:
                continue
            for block in data if isinstance(data, list) else [data]:
                if isinstance(block, dict) and block.get('@type') == 'Product':
                    offers = block.get('offers') or []
                    return offers if isinstance(offers, list) else [offers]
        return []

    @staticmethod
    def _new_column(soup):
        """Price and stock from the page's "MINT/New" column, or None when there is no such column."""
        for column in soup.select('div.condition-col'):
            text = column.get_text(' ', strip=True)
            if 'MINT/New' not in text:
                continue
            found = _CURRENT_PRICE.search(text) or _ANY_PRICE.search(text)
            price = to_price(found.group(1).replace(',', '')) if found else None
            return FeedItem(price=price, in_stock='in_stock' in column.get('class', [])) if price else None
        return None

    @staticmethod
    def _new_offer(offers):
        """Price and stock of the new copy in the product data (how a sold out one shows), or None."""
        for offer in offers:
            if str(offer.get('itemCondition', '')).endswith('NewCondition'):
                price = to_price(offer.get('price'))
                in_stock = str(offer.get('availability', '')).endswith('InStock')
                return FeedItem(price=price, in_stock=in_stock) if price else None
        return None

    def _vet(self, entry, item):
        """
        What to apply to this row, or None (reported) when it cannot be trusted.

        No new copy on the page keeps the stored price and marks it out of stock; a
        new price wildly different from the stored one is refused.
        """
        if item is None or item is GONE:
            return item
        if item.price is None:
            return FeedItem(price=entry.price, in_stock=False)
        if not entry.price:
            return item
        low, high = self.change_ratio
        if low <= item.price / entry.price <= high:
            return item
        self.notes.append(f'[odd-price] row {entry.id} {entry.product.name[:50]}: ${item.price} '
                          f'against the stored ${entry.price}; row left unchanged')
        return None
