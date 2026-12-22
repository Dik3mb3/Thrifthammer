"""
Shared pieces for the store scrapers built on gundam_feed.GundamFeedScraper that refresh
rows of the main prices.CurrentPrice table (Warpfire Minis, Wayland Games, Zatu Games, Gaming Frome).

The base class was written for the separate Gundam price table. PriceRowsMixin points it at
prices.CurrentPrice instead and adds one hook, ``_vet``, where a scraper can refuse a price
that is not believable for a row. OnePagePerProductMixin adds the whole "open each product's
own page, a small batch per run, stalest rows first" loop for stores whose category pages do
not show prices (Zatu; Wayland has its own older copy of the same loop).
"""

import logging
from decimal import Decimal

from django.utils import timezone

from prices.models import CurrentPrice
from scrapers.retailers.gundam_feed import GONE, FeedReadError

logger = logging.getLogger(__name__)


class PriceRowsMixin:
    """Make a GundamFeedScraper read and save prices.CurrentPrice rows."""

    price_model = CurrentPrice                  # the table rows are saved to (books use BookFormatPrice)

    def select_entries(self):
        """Our rows for this retailer that have a link and an active product (read only)."""
        return (
            CurrentPrice.objects
            .filter(retailer__slug=self.retailer_slug, product__is_active=True)
            .exclude(url='')
            .select_related('product')
            .order_by('id')
        )

    def _vet(self, entry, item):
        """The item, or None (reported by the scraper) when it is not believable for this row. Default: believe it."""
        return item

    def _plan_and_apply(self, by_key, catalogue, extra, guard, result, dry_run):
        """Compare every row with the store and save (or, in a dry run, only count) the changes."""
        unchanged = []
        for key, rows in by_key.items():
            found = catalogue.get(key) or extra.get(key)
            for entry in rows:
                self._compare_row(entry, self._vet(entry, found), guard, result, unchanged, dry_run)
        result.unchanged = len(unchanged)
        if not dry_run:
            # One save per row (not QuerySet.update): saving fires the price signals the site's caches rely on.
            for entry in self.price_model.objects.filter(id__in=unchanged):
                entry.last_seen = timezone.now()
                entry.save(update_fields=['last_seen'])


class UsdPriceVetMixin(PriceRowsMixin):
    """PriceRowsMixin for US stores: a price far from our MSRP is refused (Warpfire and Frontline)."""

    price_ratio = (Decimal('0.4'), Decimal('1.25'))  # believable new price / our msrp

    def _vet(self, entry, item):
        """The item, or None (reported) when a new price is far from our MSRP for this product."""
        msrp = entry.product.msrp
        if item is None or item is GONE or item.price is None or not msrp or item.price == entry.price:
            return item     # a price we already hold is no reason to keep the stock from updating
        low, high = self.price_ratio
        if not low <= item.price / msrp <= high:
            self.notes.append(f'[odd-price] row {entry.id} {entry.product.name[:50]}: ${item.price} '
                              f'against MSRP ${msrp}; row left unchanged')
            return None
        return item


class GbpPriceVetMixin(PriceRowsMixin):
    """
    PriceRowsMixin for the UK stores: a price far from our GW UK price is refused, and the
    change samples are written in pounds (Wayland, Zatu and Gaming Frome share these rules).
    """

    currency_symbol = '£'                            # UK stores: pounds in every report line
    price_ratio = (Decimal('0.4'), Decimal('1.5'))  # believable new price / our msrp_gbp
    change_ratio = (Decimal('0.25'), Decimal('4'))  # believable new price / stored price (no msrp_gbp)

    def _vet(self, entry, item):
        """The item, or None (reported) when its price is far from our GW UK price (or, without one, our stored price)."""
        if item is None or item is GONE or item.price is None:
            return item
        msrp = entry.product.msrp_gbp
        reference, (low, high) = (msrp, self.price_ratio) if msrp else (entry.price, self.change_ratio)
        if not reference or low <= item.price / reference <= high:
            return item
        against = f'GW UK £{reference}' if msrp else f'the stored price £{reference}'
        self.notes.append(f'[odd-price] row {entry.id} {entry.product.name[:50]}: £{item.price} '
                          f'against {against}; row left unchanged')
        return None


class OnePagePerProductMixin(GbpPriceVetMixin):
    """
    Refresh prices from each product's own page, one page at a time, a limited batch per run.

    A subclass sets ``retailer_slug``, ``label``, ``page_delay`` (seconds between two pages) and
    implements ``key_from_url(url)`` (the store's handle in one of our stored links),
    ``page_url(handle)`` and ``parse_page(handle, text)`` (a FeedItem, or None after adding a
    note saying why the page cannot be trusted). Rules shared by every store using it:
      * The stored URL is never written; rows sharing a page cost one request.
      * The stalest rows go first (oldest last_seen), so a run cut short still refreshes the
        rows that waited longest; ``limit`` caps the pages a run opens.
      * 404/410 = the store removed the product (GONE, blanked only through RunGuard).
      * 403/429 or a robots.txt refusal stops the run at once: the pages already read are kept
        and saved, the run is marked blocked (see GundamFeedScraper.block_error), and nothing is
        done to get around the block.
      * A price far from our msrp_gbp (or, without one, from the stored price) is left unchanged.
    """

    page_delay = (15.0, 25.0)                       # seconds between two pages
    page_headers = {'Accept': 'text/html'}
    max_failures_in_a_row = 8                       # unreadable pages in a row before the chunk stops

    def __init__(self, limit=None, skip=()):
        """``limit``: most product pages to open (None = all); ``skip``: handles already done this command run."""
        super().__init__()
        self.delay_range = self.page_delay
        self.limit = limit
        self.skip = set(skip)
        self.due_handles = []
        self.handles_read = set()

    # ------------------------------------------------------------------
    # Hooks for the subclasses
    # ------------------------------------------------------------------

    def page_url(self, handle):
        """The address of this handle's product page."""
        raise NotImplementedError

    def parse_page(self, handle, text):
        """FeedItem from the page text; None (after adding a note) when the page cannot be trusted."""
        raise NotImplementedError

    def on_first_item(self, handle, item):
        """Called once, with the first page that was read with confidence. May raise FeedReadError to stop the run."""

    # ------------------------------------------------------------------
    # Our rows
    # ------------------------------------------------------------------

    def select_entries(self):
        """Our rows with a link, stalest first, limited to ``limit`` product pages (read only)."""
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
        items, failures, first = {}, 0, True
        for number, handle in enumerate(self.due_handles, start=1):
            try:
                text = self.fetch('GET', self.page_url(handle), headers=self.page_headers).decode('utf-8', 'replace')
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
                if failures >= self.max_failures_in_a_row:
                    raise FeedReadError(f'{failures} product pages in a row could not be read; the run stopped')
                continue
            failures = 0
            self.handles_read.add(handle)
            item = self.parse_page(handle, text)
            if item is not None:
                if first:
                    first = False
                    self.on_first_item(handle, item)
                items[handle] = item
            if number % 50 == 0:
                logger.info('[%s] %d of %d pages read', self.label, number, len(self.due_handles))
        if not items:
            raise FeedReadError('no product page could be read; the store may have changed its pages')
        return items

    def _stop_blocked(self, exc, items):
        """
        The store answered 403/429 (or robots.txt refused): stop asking, but keep the pages already read.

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
