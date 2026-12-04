"""
Galactic Toys (galactictoys.com) price and stock refresh for our Gundam rows.

Galactic Toys is a Shopify store, so it publishes the same public JSON feed as
USA Gundam Store and this scraper reuses that one: it reads the store's Gundam
collection (``/collections/gundam-test/products.json``, about 480 products, two
pages) and looks up on its own page any product of ours the collection lacks.

Differences from USA Gundam Store:
  * The store answers unsigned scripts with 403, and its agents.md asks
    server-to-server clients to identify themselves with Web Bot Auth. Every
    request here (robots.txt included) is signed with our key
    (scrapers/web_bot_auth.py); without WEB_BOT_AUTH_KEY the run stops before
    contacting the store. We never pretend to be a browser.
  * A product whose title says PRE-ORDER is not in stock (it cannot ship yet),
    the same rule used when the rows were added on 2026-12-04.
  * Our MG Barbatos Lupus row is the Galactic Toys affiliate test link (a Sovrn
    short link). Its handle is known (SHORT_LINKS), so its price and stock are
    refreshed like any other row; its link is never written, like every link.

Usage:
    python manage.py update_gundam_retailer_prices galactic-toys --dry-run   # read, change nothing
    python manage.py update_gundam_retailer_prices galactic-toys
"""

from scrapers.retailers.gundam_feed import FeedReadError
from scrapers.retailers.usa_gundam_store import USAGundamStoreScraper
from scrapers.web_bot_auth import Signer

BASE_URL = 'https://galactictoys.com'
COLLECTIONS = ('gundam-test',)
PREORDER = 'pre-order'

# Affiliate short links whose target cannot be read from the link itself:
# short link -> the store handle it redirects to (checked 2026-11-30).
SHORT_LINKS = {
    'https://sovrn.co/1332vpb': 'bandai-gundam-ibo-gundam-barbatos-lupus-mg-1-100-scale-model-kit',
}


class GalacticToysScraper(USAGundamStoreScraper):
    """Refresh Galactic Toys prices and stock from its Shopify feed, with signed requests."""

    retailer_slug = 'galactic-toys'
    label = 'galactic-toys'
    base_url = BASE_URL
    collections = COLLECTIONS

    def __init__(self):
        """Load our Web Bot Auth key (None when WEB_BOT_AUTH_KEY is not set)."""
        super().__init__()
        self.signer = Signer.from_settings()

    def http(self, method, url, json_body=None, headers=None):
        """Send one request carrying our Web Bot Auth signature headers."""
        signed = dict(headers or {})
        if self.signer is not None:
            signed.update(self.signer.request_headers(url))
        return super().http(method, url, json_body, signed)

    def key_from_url(self, url):
        """The handle from /products/<handle>, or from SHORT_LINKS for an affiliate short link."""
        return SHORT_LINKS.get((url or '').strip()) or super().key_from_url(url)

    def read_catalogue(self):
        """Read the Gundam collection; refuse to start without a signing key."""
        if self.signer is None:
            raise FeedReadError('WEB_BOT_AUTH_KEY is not set, so requests cannot be signed; '
                                'the store was not contacted')
        return super().read_catalogue()

    def _add(self, items, product):
        """Keep one product like USA Gundam Store does, then mark a pre-order out of stock."""
        super()._add(items, product)
        handle = str((product or {}).get('handle') or '').lower()
        if handle in items and _is_preorder(product):
            items[handle].in_stock = False

    def _item_from_product_js(self, data):
        """Read a single product page answer, with the same pre-order rule."""
        item = super()._item_from_product_js(data)
        if item is not None and _is_preorder(data):
            item.in_stock = False
        return item


def _is_preorder(product):
    """True when the product title says PRE-ORDER."""
    return PREORDER in str((product or {}).get('title') or '').lower()
