"""
Gundam Planet (gundamplanet.com) price and stock refresh for our Gundam rows.

Gundam Planet is a Shopify store, so this is the USA Gundam Store scraper
pointed at Gundam Planet: it reads the store-wide collection feed
(``/collections/all/products.json?limit=250&page=N``, every product the store
publishes, about 10-14 s between pages), takes the lowest variant price, and
counts a product in stock when any variant is available. A product of ours
the feed lacks is looked up on its own (``/products/<handle>.js``): a 404 means
the store removed it, so its price is blanked through the run guard.

Like Galactic Toys, the store answers unsigned scripts with a Cloudflare
challenge, and its robots.txt and agents.md ask automated clients to identify
themselves. Every request here (robots.txt included) is signed with our Web
Bot Auth key (scrapers/web_bot_auth.py); without WEB_BOT_AUTH_KEY the run
stops before contacting the store. We never pretend to be a browser.
robots.txt (read 2026-12-04) allows collection feeds and product pages; it
blocks cart, checkout, account and sorted or filtered collection views.

Only price and stock are refreshed. Links are never written, and the Gundam
Planet price that some kits use as their MSRP (Product.msrp) is not touched.

Usage:
    python manage.py update_gundam_retailer_prices gundam-planet --dry-run   # read, change nothing
    python manage.py update_gundam_retailer_prices gundam-planet
"""

from urllib.parse import urlparse

from scrapers.retailers.gundam_feed import FeedReadError
from scrapers.retailers.usa_gundam_store import USAGundamStoreScraper
from scrapers.web_bot_auth import Signer

BASE_URL = 'https://www.gundamplanet.com'
COLLECTIONS = ('all',)
HOSTS = {'www.gundamplanet.com', 'gundamplanet.com'}


class GundamPlanetScraper(USAGundamStoreScraper):
    """Refresh Gundam Planet prices and stock from its Shopify feed, with signed requests."""

    retailer_slug = 'gundam-planet'
    label = 'gundam-planet'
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
        """The handle from https://www.gundamplanet.com/products/<handle>; None for any other site."""
        if urlparse(url or '').netloc.lower() not in HOSTS:
            return None
        return super().key_from_url(url)

    def read_catalogue(self):
        """Read the store-wide collection; refuse to start without a signing key."""
        if self.signer is None:
            raise FeedReadError('WEB_BOT_AUTH_KEY is not set, so requests cannot be signed; '
                                'the store was not contacted')
        return super().read_catalogue()
