"""
Frontline Gaming (store.frontlinegaming.org) price and stock refresh for our rows.

Frontline is a Shopify store. Its public catalogue (/products.json, 250 products a page)
carries every product's price and stock, so one run reads about 31 pages politely (one
request at a time, 10-14 s apart) and refreshes our prices.CurrentPrice rows for the
"frontline-gaming" retailer. A row whose product the catalogue did not show is looked up
on its own /products/<handle>.js address, so every row is refreshed.

Rules on top of gundam_feed.GundamFeedScraper (robots.txt, pacing, 403/429 stop, run
guard, links never written):
  * Price and stock only. The stored URL is never written; rows are matched by the
    product handle in the URL (https://store.frontlinegaming.org/products/<handle>).
  * A product sold in several variants at different prices is left unchanged and
    reported: we cannot tell which one our row means.
  * A price far from our own MSRP (under 40% or over 125%) is left unchanged and reported.
  * A product address that no longer exists (404) means Frontline removed the product:
    the row is blanked, only through RunGuard, so a believable handful at most.

Usage:
    python manage.py update_frontline_prices --dry-run   # read the store, change nothing
    python manage.py update_frontline_prices
"""

from urllib.parse import quote, unquote, urlsplit

from scrapers.retailers.gundam_feed import (
    GONE, FeedItem, FeedReadError, GundamFeedScraper, to_price,
)
from scrapers.retailers.price_rows import UsdPriceVetMixin

BASE_URL = 'https://store.frontlinegaming.org'
HOSTS = {'store.frontlinegaming.org'}
PAGE_SIZE = 250       # products per catalogue page (Shopify's maximum)
MAX_PAGES = 80        # safety cap; the store had about 31 pages on 2026-12-22
MAX_LOOKUPS = 300     # own-address look-ups per run for rows the catalogue did not show


class FrontlineGamingScraper(UsdPriceVetMixin, GundamFeedScraper):
    """Refresh Frontline Gaming prices and stock from its public catalogue."""

    retailer_slug = 'frontline-gaming'
    label = 'frontline-gaming'

    def __init__(self):
        """Handles whose listing was unclear: left unchanged and not looked up."""
        super().__init__()
        self.unclear = set()

    def key_from_url(self, url):
        """The product handle in https://store.frontlinegaming.org/products/<handle>, or None."""
        parts = urlsplit(url or '')
        segments = [part for part in parts.path.split('/') if part]
        if parts.netloc.lower() not in HOSTS or len(segments) != 2 or segments[0] != 'products':
            return None
        return unquote(segments[1]).lower()

    def read_catalogue(self):
        """Read every catalogue page and return {handle: FeedItem} for the products that are clear."""
        items = {}
        for page in range(1, MAX_PAGES + 1):
            data = self.fetch_json('GET', f'{BASE_URL}/products.json?limit={PAGE_SIZE}&page={page}')
            products = data.get('products') if isinstance(data, dict) else None
            if products is None:
                raise FeedReadError('the catalogue answer has no product list; the store may have changed it')
            if not products:
                break
            for product in products:
                handle = str(product.get('handle', '')).lower()
                item = self._feed_item(product.get('variants'))
                if item is None:
                    self.unclear.add(handle)
                else:
                    items[handle] = item
        else:
            raise FeedReadError(f'the catalogue runs past {MAX_PAGES} pages; a person should look')
        if not items:
            raise FeedReadError('no products could be read; the store may have changed its catalogue')
        return items

    @staticmethod
    def _feed_item(variants, cents=False):
        """One product's price and stock; None when its variants disagree on price or say nothing."""
        if not variants or any(variant.get('available') is None for variant in variants):
            return None
        prices = {to_price(variant.get('price'), cents) for variant in variants}
        if len(prices) != 1 or None in prices:
            return None
        return FeedItem(price=prices.pop(), in_stock=any(variant['available'] for variant in variants))

    def check_missing(self, missing):
        """
        Look up on its own address each handle the catalogue did not give us.

        404 = Frontline removed the product (GONE). An answer that cannot be read
        with confidence is reported and left unchanged. A block stops the look-ups.
        """
        for handle in sorted(self.unclear.intersection(missing)):
            self.notes.append(f'[unclear] {handle}: its variants differ or show no price; row left unchanged')
        todo = [handle for handle in missing if handle not in self.unclear]
        found = {}
        for handle in todo[:MAX_LOOKUPS]:
            try:
                data = self.fetch_json('GET', f'{BASE_URL}/products/{quote(handle)}.js')
            except FeedReadError as exc:
                if exc.status == 404:
                    found[handle] = GONE
                    continue
                self.notes.append(f'[lookup-skipped] {handle}: {exc}')
                if exc.blocked:
                    break
                continue
            item = self._feed_item(data.get('variants'), cents=True)
            if item is None:
                self.notes.append(f'[unclear] {handle}: price or stock not readable; row left unchanged')
            else:
                found[handle] = item
        if len(todo) > MAX_LOOKUPS:
            self.notes.append(f'[lookup-capped] {len(todo) - MAX_LOOKUPS} rows not looked up this run')
        return found
