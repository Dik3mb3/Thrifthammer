"""
Miniswap US (miniswap.gg) price and stock refresh for our Miniswap rows.

Miniswap is a peer-to-peer marketplace. Our Miniswap rows point at a product page (the page
that lists every seller's listing of one product), and the stored price is the cheapest
believable listing plus its shipping to a neutral zip code (66952), so it is always the price a
buyer pays in total. Listings are one-offs that sell, so the stored price goes stale fast. This
scraper re-reads the product pages and refreshes the rows.

Miniswap's terms ban automated requests, but its robots.txt allows product pages and the
shipping-estimate address (checked 2026-12-13: "User-agent: *" allows everything except the cart,
checkout, settings, account and API areas). This module is only built and tested here: nothing in
it has been run against the live site, and no schedule exists. gundam_feed.GundamFeedScraper reads
and obeys robots.txt on every run.

How one run works (small on purpose, like the Wayland scraper):
  * The stalest rows go first and a run opens a small batch of pages (the command defaults to 60),
    one at a time, 15-25 s apart. A page is opened once even when two of our products share it.
  * Each page is requested with Miniswap's own listing filter in the address: only "New in Box" and
    "On Sprue" listings, only for sale, only sellers in the US, cheapest first (``--boxed-only``
    leaves out "On Sprue"). The page holds each card's title and price but not its shipping, so the
    few cheapest believable cards of every page get their shipping from one batched
    shipping-estimate request per 40 cards. The rules that choose the card are in miniswap_rules.py.
  * A row gets the winning total, its shipping and its listing title. A page with no believable
    listing left (the listing sold) keeps the last price and is marked out of stock, like every
    other sold-out row; the price comes back when a new listing appears.
  * A page whose MSRP is more than 15% away from our product's MSRP (a different edition), a
    winning item price above 115% of MSRP, a page that cannot be read, or shipping that cannot be
    read leaves the row unchanged and is reported.
  * A 404/410 page means Miniswap removed the product: the row is blanked, only through RunGuard.
  * The stored link (with ``?ref=thrifthammer``, the affiliate tag) is never written, and rows with
    manual_url_override are never touched.
  * On a 403/429 or a challenge page the run stops at once, keeps and saves the pages it had
    already read, and is marked failed ("BLOCKED"); the command then waits an hour. Nothing is ever
    done to get around a block.

Usage (through update_miniswap_prices):
    python manage.py update_miniswap_prices --dry-run --limit 10   # read 10 pages, change nothing
    python manage.py update_miniswap_prices                        # the 60 stalest pages
"""

import json
import logging
import re
from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from django.utils import timezone

from prices.models import CurrentPrice
from scrapers.retailers import miniswap_rules as rules
from scrapers.retailers.gundam_feed import GONE, FeedItem, FeedReadError, GundamFeedScraper
from scrapers.retailers.price_rows import PriceRowsMixin

logger = logging.getLogger(__name__)

BASE_URL = 'https://miniswap.gg'
HOSTS = {'miniswap.gg', 'www.miniswap.gg'}
PAGE_DELAY = (15.0, 25.0)               # seconds between two requests
MAX_FAILURES_IN_A_ROW = 8               # unreadable pages in a row before the chunk stops
MAX_CARDS = 24                          # listing cards read per page (cheapest first)
SHIPPING_BATCH = 40                     # cards per shipping-estimate request
SHIPPING_ZIP = '66952'                  # the neutral zip the stored totals are priced to
MSRP_TOLERANCE = Decimal('0.15')        # page MSRP may differ this much from ours (edition check)
PREMIUM = Decimal('1.15')               # a winning item price above this share of MSRP is not believed
HTML_HEADERS = {'Accept': 'text/html'}
CONDITIONS = ('new_in_box', 'on_sprue')
TITLE_SUFFIX = ' (Miniswap,'            # listing_title = "<card title> (Miniswap, checked 2026-12-13)"; the first capture said "captured"
CHECKED = f'{TITLE_SUFFIX} checked '

_PRODUCT_PATH = re.compile(r'^/us/category/.+/products/[^/]+$')
_CHALLENGE = re.compile(r'Just a moment|cf-chl|challenge-platform/h/[a-z]/orchestrate', re.I)
_MONEY = re.compile(r'\$\s*([\d,]+(?:\.\d{1,2})?)')
_MSRP_TEXT = re.compile(r'MSRP\s*\$\s*([\d,.]+)')


@dataclass
class PageData:
    """What one product page says: its name and MSRP, the listing cards read, and the cheapest believable ones."""

    name: str
    msrp: object
    cards: list = field(default_factory=list)
    short: list = field(default_factory=list)


@dataclass
class MiniswapItem(FeedItem):
    """The page's answer: the winning total, or ``no_listing`` when no believable listing is left."""

    item_price: object = None
    shipping: object = None
    title: str = ''
    msrp: object = None
    no_listing: bool = False


def to_money(text):
    """The first dollar amount in ``text`` as a 2-place Decimal, or None."""
    found = _MONEY.search(text or '')
    if not found:
        return None
    try:
        amount = Decimal(found.group(1).replace(',', '')).quantize(Decimal('0.01'))
    except InvalidOperation:
        return None
    return amount if amount > 0 else None


def listing_query(boxed_only=False):
    """Miniswap's own listing filter for the page address: conditions, for sale, US sellers, cheapest first."""
    conditions = CONDITIONS[:1] if boxed_only else CONDITIONS
    parts = [f'filter[mini_assembly_status][]={condition}' for condition in conditions]
    return '?' + '&'.join(parts + ['filter[availability]=for_sale', 'filter[domestic_only]=true', 'sort_by=price_asc'])


def parse_card(article):
    """One listing card as a dict (id, title with its condition tag, item price); shipping is filled in later."""
    link = article.select_one('a.name[href*="/item/"]')
    product, price = article.select_one('.product'), article.select_one('.listing-summary-price')
    title = (product or link).get_text(' ', strip=True)
    return {'id': link['href'].rstrip('/').split('/')[-1], 'title': ' '.join(title.split()),
            'price': to_money(price.get_text()) if price else None, 'ship': None, 'ship_flag': None}


def parse_shipping(html):
    """{listing id: (shipping Decimal or None, flag text or None)} from a shipping-estimate answer."""
    found = {}
    for span in BeautifulSoup(html, 'html.parser').select('[data-ship]'):
        text = span.get_text(' ', strip=True)
        free = 'free' in (span.get('class') or []) or 'free shipping' in text.lower()
        flag = span.select_one('[aria-label]')
        found[span['data-ship']] = (Decimal('0.00') if free else to_money(text), flag['aria-label'] if flag else None)
    return found


def _ld_product(soup):
    """The schema.org Product block of the page (a dict), or None."""
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or '')
        except ValueError:
            continue
        for node in (data.get('@graph') or [data]) if isinstance(data, dict) else data:
            if isinstance(node, dict) and node.get('@type') == 'Product':
                return node
    return None


def _page_msrp(soup):
    """The page's MSRP in dollars, or None."""
    for item in soup.find_all('li'):
        spans = item.find_all('span', recursive=False)
        if len(spans) == 2 and spans[0].get_text(strip=True).upper() == 'MSRP':
            return to_money(spans[1].get_text())
    found = _MSRP_TEXT.search(soup.get_text(' '))
    return to_money('$' + found.group(1)) if found else None


def parse_page(html):
    """PageData from a product page; None when it is not a Miniswap product page (no Product data)."""
    soup = BeautifulSoup(html, 'html.parser')
    product = _ld_product(soup)
    if product is None:
        return None
    name = product.get('name') or (soup.h1.get_text(strip=True) if soup.h1 else '')
    articles = [art for art in soup.select('article') if art.select_one('a.name[href*="/item/"]')]
    return PageData(name=name, msrp=_page_msrp(soup), cards=[parse_card(art) for art in articles[:MAX_CARDS]])


class MiniswapScraper(PriceRowsMixin, GundamFeedScraper):
    """Refresh Miniswap prices, shipping and stock from the product pages."""

    retailer_slug = 'miniswap'
    label = 'miniswap'

    def __init__(self, limit=None, skip=(), boxed_only=False, gap=None):
        """
        ``limit``: most product pages to open (None = all); ``skip``: pages already done;
        ``boxed_only``: no On Sprue; ``gap``: (low, high) seconds between requests, PAGE_DELAY when None.
        """
        super().__init__()
        self.delay_range = tuple(gap) if gap else PAGE_DELAY
        self.limit = limit
        self.skip = set(skip)
        self.boxed_only = boxed_only
        self.due_handles = []
        self.handles_read = set()
        self.page_negatives, self.page_search_names = {}, {}

    # ------------------------------------------------------------------
    # Our rows
    # ------------------------------------------------------------------

    def key_from_url(self, url):
        """The product page path (/us/category/.../products/<slug>, lower case) in our stored link, or None."""
        parts = urlparse(url or '')
        path = parts.path.rstrip('/').lower()
        if parts.netloc.lower() not in HOSTS or not _PRODUCT_PATH.match(path):
            return None
        return path

    def select_entries(self):
        """Our Miniswap rows with a link (never manual ones), stalest first, for at most ``limit`` product pages."""
        rows = (
            CurrentPrice.objects
            .filter(retailer__slug=self.retailer_slug, product__is_active=True, manual_url_override=False)
            .exclude(url='')
            .select_related('product')
            .order_by('last_seen', 'id')
        )
        chosen, pages = [], []
        self.page_negatives, self.page_search_names = {}, {}
        for entry in rows:
            key = self.key_from_url(entry.url)
            if key in self.skip or (key is None and self.skip):
                continue
            if key is not None and key not in pages:
                if self.limit is not None and len(pages) >= self.limit:
                    continue
                pages.append(key)
            chosen.append(entry)
            self._collect_page_rules(key, entry.product)
        self.due_handles = pages
        return chosen

    def _collect_page_rules(self, key, product):
        """Remember a row's negative list and search name for its page; rows that share a page (dual kits) share them."""
        if key is None:
            return
        if product.miniswap_negative_keywords:
            joined = f'{self.page_negatives.get(key, "")} {product.miniswap_negative_keywords}'
            self.page_negatives[key] = joined.strip()
        if product.miniswap_search_name:
            self.page_search_names.setdefault(key, []).append(product.miniswap_search_name)

    # ------------------------------------------------------------------
    # The pages
    # ------------------------------------------------------------------

    def read_catalogue(self):
        """Open each due product page, look up shipping for the cheapest cards, and return {page: item or GONE}."""
        items, pages = self._read_pages()
        if len(pages) >= 5 and not any(page.cards for page in pages.values()):
            raise FeedReadError('no listing card could be read on any page; the store may have changed its pages')
        if not self.block_error:
            self._resolve_shipping(pages)
        self._build_items(pages, items)
        if not items:
            raise FeedReadError('no product page could be read; the store may have changed its pages')
        return items

    def _read_pages(self):
        """Open the pages one at a time: ({page: GONE}, {page: PageData}); stops at the first block."""
        gone, pages, failures = {}, {}, 0
        for key in self.due_handles:
            try:
                html = self.fetch('GET', BASE_URL + key + listing_query(self.boxed_only), headers=HTML_HEADERS)
                page = self._parse(key, html.decode('utf-8', 'replace'))
            except FeedReadError as exc:
                if exc.status in (404, 410):
                    gone[key], failures = GONE, 0
                    self.handles_read.add(key)
                    continue
                if exc.blocked:
                    self._note_block(exc, len(gone) + len(pages))
                    break
                failures += 1
                self.notes.append(f'[lookup-skipped] {key}: {exc}')
                if failures >= MAX_FAILURES_IN_A_ROW:
                    raise FeedReadError(f'{failures} product pages in a row could not be read; the run stopped')
                continue
            failures = 0
            self.handles_read.add(key)
            if page is not None:
                pages[key] = page
        return gone, pages

    def _parse(self, key, html):
        """PageData for a page, None (reported) when it is not a product page; a challenge page raises a block."""
        page = parse_page(html)
        if page is None and _CHALLENGE.search(html):
            raise FeedReadError(f'{key} answered with a challenge page (blocked)', status=403)
        if page is None:
            self.notes.append(f'[unclear-page] {key}: no product data on the page; rows left unchanged')
            return None
        page.short = rules.shortlist(page.cards, page.name, page.msrp, self.page_negatives.get(key, ''),
                                     self.page_search_names.get(key, ()))
        return page

    def _note_block(self, exc, read):
        """The store answered 403/429: stop asking but keep the pages already read (nothing read = raise)."""
        self.block_error = f'{exc}; {read} pages read before it were kept' if read else str(exc)
        if not read:
            raise exc
        self.notes.append(f'[blocked] {exc}; stopped after {read} pages, the rest wait for the next run')

    def _resolve_shipping(self, pages):
        """Fill in the shipping of every shortlisted card, one request per SHIPPING_BATCH cards."""
        cards = {card['id']: card for page in pages.values() for card in page.short}
        ids = list(cards)
        for start in range(0, len(ids), SHIPPING_BATCH):
            batch = ids[start:start + SHIPPING_BATCH]
            url = (f'{BASE_URL}/us/items/shipping-estimate?' + '&'.join(f'items[]={one}' for one in batch)
                   + f'&zip={SHIPPING_ZIP}')
            try:
                html = self.fetch('GET', url, headers=HTML_HEADERS).decode('utf-8', 'replace')
            except FeedReadError as exc:
                if exc.blocked:
                    self.block_error = f'{exc}; shipping was not looked up for the pages read, they wait for the next run'
                    self.notes.append(f'[blocked] {exc}')
                    return
                self.notes.append(f'[shipping-skipped] {exc}')
                continue
            for listing_id, (ship, flag) in parse_shipping(html).items():
                if listing_id in cards:
                    cards[listing_id]['ship'], cards[listing_id]['ship_flag'] = ship, flag

    def _build_items(self, pages, items):
        """Turn each read page into its item: the winner, or "no listing left"; unreadable shipping = no item."""
        for key, page in pages.items():
            if not page.short:
                items[key] = MiniswapItem(price=None, in_stock=False, msrp=page.msrp, no_listing=True)
                continue
            winner = rules.pick_winner(page.short)
            if winner is None or self._could_beat(page.short, winner):
                if not self.block_error:
                    self.notes.append(f'[no-shipping] {key}: shipping unknown for a listing that could win; rows left unchanged')
                continue
            items[key] = MiniswapItem(
                price=winner['price'] + winner['ship'], in_stock=True, item_price=winner['price'],
                shipping=winner['ship'], title=winner['title'], msrp=page.msrp)

    @staticmethod
    def _could_beat(cards, winner):
        """True when a card without a shipping figure is cheap enough that it might have beaten the winner."""
        total = winner['price'] + winner['ship']
        return any(card['ship'] is None and card['price'] < total for card in cards)

    def check_missing(self, missing):
        """Nothing more to look up: every page was already opened by read_catalogue."""
        return {}

    # ------------------------------------------------------------------
    # Compare and save
    # ------------------------------------------------------------------

    def _vet(self, entry, item):
        """The item for this row, or None (reported) when the page is another edition; a premium price counts as sold."""
        if item is None or item is GONE:
            return item
        msrp, name = entry.product.msrp, entry.product.name[:50]
        if item.msrp and msrp and abs(item.msrp - msrp) / msrp > MSRP_TOLERANCE:
            self.notes.append(f'[edition] row {entry.id} {name}: page MSRP ${item.msrp} against ours ${msrp}; row left unchanged')
            return None
        if not item.no_listing and msrp and item.item_price > PREMIUM * msrp:
            self.notes.append(f'[premium] row {entry.id} {name}: cheapest listing ${item.item_price} is above 115% of '
                              f'MSRP ${msrp}; treated as no listing')
            return replace(item, price=entry.price, in_stock=False, no_listing=True)
        return replace(item, price=entry.price) if item.no_listing else item

    def _compare_row(self, entry, item, guard, result, unchanged_ids, dry_run):
        """Decide what happens to one row and apply it (unless dry run)."""
        if item is None:
            result.unseen += 1
            return
        result.found += 1
        guard.record_ok(entry.price is not None)
        if item is GONE:
            if entry.price is not None:
                guard.defer_blank(entry, 'product page removed')
            return
        if self._is_unchanged(entry, item):
            unchanged_ids.append(entry.id)
            return
        self._count_change(entry, item.price, item.in_stock, result)
        if dry_run:
            return
        entry.price, entry.in_stock, entry.not_available = item.price, item.in_stock, False
        fields = ['price', 'in_stock', 'not_available', 'last_seen']
        if not item.no_listing:
            entry.shipping_cost = item.shipping
            entry.listing_title = f'{item.title}{CHECKED}{timezone.localdate():%Y-%m-%d})'[:300]
            fields += ['shipping_cost', 'listing_title']
        entry.save(update_fields=fields)

    @staticmethod
    def _is_unchanged(entry, item):
        """True when the row already says what the page says (the checked date in the title does not count)."""
        same = entry.price == item.price and entry.in_stock == item.in_stock and not entry.not_available
        if item.no_listing:
            return same
        stored_title = (entry.listing_title or '').split(TITLE_SUFFIX)[0]
        return same and entry.shipping_cost == item.shipping and stored_title == item.title
