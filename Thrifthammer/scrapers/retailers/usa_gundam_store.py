"""
USA Gundam Store (usagundamstore.com) price and stock refresh for our Gundam rows.

The store runs on Shopify, which publishes every collection as public JSON:
``/collections/<handle>/products.json?limit=250&page=N``. We read the store's
Gundam collections (about 60 requests a run, 10-14 s apart). The price is the
lowest variant price and the product is in stock when any variant is available
(the same rules used when the links were first added). robots.txt allows these
addresses (it only blocks cart, checkout, account and sorted/filtered views).

A product of ours that none of these collections contains is looked up on its
own (``/products/<handle>.js``): a 404 means the store removed it, so its price
is blanked through the run guard; a normal answer refreshes it as usual.

There is no affiliate program, so links are plain product URLs; this scraper
never writes them anyway.

Usage:
    python manage.py update_gundam_retailer_prices usa-gundam-store --dry-run   # read, change nothing
    python manage.py update_gundam_retailer_prices usa-gundam-store
"""

from urllib.parse import quote, urlparse

from scrapers.retailers.gundam_feed import (
    GONE, MAX_MISSING_CHECKS, MAX_PAGES, FeedItem, FeedReadError, GundamFeedScraper, to_price,
)

BASE_URL = 'https://www.usagundamstore.com'
FEED_URL = BASE_URL + '/collections/{}/products.json?limit=250&page={}'
PAGE_SIZE = 250

COLLECTIONS = (
    'bandai-model-kits', 'hg-model-kits', 'mg-kits', 'rg', 'pg-gundam-kits', 'gundam-bb-sd', 'sd-cs',
    're-100-reborn-model-kits', 'robot-spirits', 'metal-build', 'gundam-figure', 'gundam-universe', 'p-bandai',
    'petitgguy-beargguy', 'figure-rise-standard',
    'mobile-suit-gundam-0079', 'mobile-suit-gundam-seed-1', 'gundam-00-series', 'mobile-suit-gundam-chars-counterattack',
    'mobile-suit-gundam-wing', 'iron-blooded-orphans-ibo', 'mobile-suit-gundam-unicorn', 'mobile-suit-gundam-zz',
    'mobile-suit-zeta-gundam', 'mobile-suit-gundam-the-witch-from-mercury-', 'mobile-suit-gundam-0083-stardust-memory',
    'mobile-suit-gundam-gquuuuuux', 'mobile-suit-gundam-age', 'mobile-fighter-g-gundam', 'mobile-suit-gundam-the-origin',
    'mobile-suit-gundam-f91', 'mobile-suit-gundam-0080-war-in-the-pocket', 'mobile-suit-gundam-thunderbolt',
    'mobile-suit-gundam-the-08th-ms-team', 'gundam-build-fighters-1', 'gundam-build-divers', 'gundam-wing', 'gundam-00',
    'gundam-age', 'gundam-seed-freedom', 'gundam-converge', 'gundam-assemble', 'gundam-character-figures',
    'resin-gundam-kit', 'x-gundam', 'turn-a-gundam',
)


class USAGundamStoreScraper(GundamFeedScraper):
    """Refresh USA Gundam Store prices and stock from its public Shopify collection feeds."""

    retailer_slug = 'usa-gundam-store'
    label = 'usa-gundam-store'
    base_url = BASE_URL
    collections = COLLECTIONS

    def key_from_url(self, url):
        """Read the handle from https://www.usagundamstore.com/products/<handle> (None if not that shape)."""
        parts = [part for part in urlparse(url or '').path.split('/') if part]
        if len(parts) == 2 and parts[0] == 'products':
            return parts[1].lower()
        return None

    def read_catalogue(self):
        """Read every collection page by page; raise FeedReadError if a page fails."""
        items = {}
        for collection in self.collections:
            self._read_collection(collection, items)
        return items

    def _read_collection(self, collection, items):
        """Read one collection until a page comes back shorter than a full page."""
        for page in range(1, MAX_PAGES + 1):
            try:
                data = self.fetch_json('GET', self.feed_url(collection, page))
            except FeedReadError as exc:
                if exc.status == 404:
                    # A renamed or removed collection is not a block: note it and go on.
                    self.notes.append(f'[collection-gone] {collection}: {exc}')
                    return
                raise
            products = data.get('products') if isinstance(data, dict) else None
            if not isinstance(products, list):
                raise FeedReadError(f'{collection} page {page}: the answer had no product list')
            for product in products:
                self._add(items, product)
            if len(products) < PAGE_SIZE:
                return
        raise FeedReadError(f'{collection}: still more pages after {MAX_PAGES}; stopped')

    def feed_url(self, collection, page):
        """One page of a collection's public JSON feed."""
        return f'{self.base_url}/collections/{collection}/products.json?limit={PAGE_SIZE}&page={page}'

    @staticmethod
    def _add(items, product):
        """Keep one product: lowest variant price, in stock when any variant is available."""
        handle = str((product or {}).get('handle') or '').lower()
        if not handle or handle in items:
            return
        variants = product.get('variants') or []
        prices = [p for p in (to_price(v.get('price')) for v in variants) if p is not None]
        items[handle] = FeedItem(price=min(prices) if prices else None,
                                 in_stock=any(bool(v.get('available')) for v in variants))

    def check_missing(self, missing):
        """
        Look up, one by one, our products that no collection contained.

        404 = the store removed the product (GONE). A block stops the look-ups
        (the rest stay untouched); any other problem skips that product only.
        """
        found = {}
        for key in list(missing)[:MAX_MISSING_CHECKS]:
            try:
                data = self.fetch_json('GET', f'{self.base_url}/products/{quote(key)}.js')
            except FeedReadError as exc:
                if exc.status == 404:
                    found[key] = GONE
                    continue
                self.notes.append(f'[lookup-skipped] {key}: {exc}')
                if exc.blocked:
                    break
                continue
            item = self._item_from_product_js(data)
            if item is not None:
                found[key] = item
        if len(missing) > MAX_MISSING_CHECKS:
            self.notes.append(f'[lookup-capped] {len(missing) - MAX_MISSING_CHECKS} rows not looked up this run')
        return found

    @staticmethod
    def _item_from_product_js(data):
        """Price (cents in this endpoint) and availability from a /products/<handle>.js answer."""
        if not isinstance(data, dict):
            return None
        variants = data.get('variants') or []
        prices = [p for p in (to_price(v.get('price'), cents=True) for v in variants) if p is not None]
        if not prices and data.get('price') is not None:
            prices = [p for p in [to_price(data.get('price'), cents=True)] if p is not None]
        return FeedItem(price=min(prices) if prices else None, in_stock=bool(data.get('available')))
