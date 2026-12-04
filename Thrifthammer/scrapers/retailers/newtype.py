"""
Newtype (newtype.us) price and stock refresh for our Gundam rows.

Newtype's listing pages load their products from ``POST /api/collection-filter``
(the "Show more results" button): 20 products per answer with a cursor for the
next page. We send that same request for two streams, Gundam model kits and
Gundam figures (about 95 requests a run, 10-14 s apart), and read handle, price
(``priceRange.minVariantPrice.amount``) and ``availableForSale`` for every product.
A row of ours that neither stream contains is looked up on its own product page,
whose schema.org Product data carries the price and availability.

Our stored links look like ``https://newtype.us/p/<id>/h/<handle>?ref=thxtgaho``.
The ``ref`` is our GoAffPro affiliate code. This scraper only reads the handle
from the link and never writes the link, so the code can never be lost here. A
product page is requested without ``?ref=`` so scraper visits never count as
affiliate clicks. robots.txt disallows /search (not used); the listing and
product pages are allowed.

Usage:
    python manage.py update_gundam_retailer_prices newtype --dry-run   # read, change nothing
    python manage.py update_gundam_retailer_prices newtype
"""

import json
import re
from urllib.parse import urlparse, urlunparse

from scrapers.retailers.gundam_feed import (
    GONE, MAX_MISSING_CHECKS, MAX_PAGES, FeedItem, FeedReadError, GundamFeedScraper, to_price,
)

API_URL = 'https://newtype.us/api/collection-filter'

# (request params, browseHandle, listing page the request comes from)
STREAMS = (
    ({'type': 'model_kit', 'brand': 'gundam'}, 'type-model_kit', 'https://newtype.us/t/model_kit/brand/gundam'),
    ({'type': 'figure', 'brand': 'gundam'}, 'type-figure', 'https://newtype.us/t/figure/brand/gundam'),
)

# schema.org availability values that mean the product can be bought now (pre-orders included,
# like the listing API's availableForSale).
BUYABLE = {'InStock', 'LimitedAvailability', 'OnlineOnly', 'PreOrder', 'PreSale', 'BackOrder'}
LD_JSON = re.compile(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', re.S | re.I)


class NewtypeScraper(GundamFeedScraper):
    """Refresh Newtype prices and stock from its public listing API and product pages."""

    retailer_slug = 'newtype'
    label = 'newtype'

    def key_from_url(self, url):
        """Read the handle from https://newtype.us/p/<id>/h/<handle>?ref=... (None if not that shape)."""
        parts = [part for part in urlparse(url or '').path.split('/') if part]
        if len(parts) == 4 and parts[0] == 'p' and parts[2] == 'h':
            return parts[3].lower()
        return None

    def read_catalogue(self):
        """Walk every stream to its last page; raise FeedReadError if any page fails."""
        items = {}
        for params, browse_handle, referer in STREAMS:
            self._read_stream(params, browse_handle, referer, items)
        return items

    def _read_stream(self, params, browse_handle, referer, items):
        """Follow one stream's cursor until the API says there is no next page."""
        cursor = None
        for _ in range(MAX_PAGES):
            body = {'params': params, 'browseHandle': browse_handle, 'productFilters': [], 'q': ''}
            if cursor:
                body['cursor'] = cursor
            data = self.fetch_json('POST', API_URL, body, {'Origin': 'https://newtype.us', 'Referer': referer})
            nodes = data.get('nodes') if isinstance(data, dict) else None
            if not isinstance(nodes, list):
                raise FeedReadError(f'{browse_handle}: the answer had no product list')
            for node in nodes:
                self._add(items, node)
            info = data.get('pageInfo') or {}
            cursor = info.get('endCursor')
            if not info.get('hasNextPage') or not nodes:
                return
            if not cursor:
                raise FeedReadError(f'{browse_handle}: more pages announced but no cursor given')
        raise FeedReadError(f'{browse_handle}: still more pages after {MAX_PAGES}; stopped')

    @staticmethod
    def _add(items, node):
        """Keep one product's price and stock (the first time its handle is seen)."""
        handle = str((node or {}).get('handle') or '').lower()
        if not handle or handle in items:
            return
        amount = ((node.get('priceRange') or {}).get('minVariantPrice') or {}).get('amount')
        items[handle] = FeedItem(price=to_price(amount), in_stock=bool(node.get('availableForSale')))

    def check_missing(self, missing):
        """
        Open, one by one, the product page of each row the listing lacked (without ?ref=).

        404 = gone. A block stops the look-ups (the rest stay untouched); a page
        without readable product data is noted and left untouched.
        """
        found = {}
        for key, url in list(missing.items())[:MAX_MISSING_CHECKS]:
            page_url = urlunparse(urlparse(url)._replace(query='', fragment=''))
            try:
                html = self.fetch('GET', page_url, headers={'Accept': 'text/html'}).decode('utf-8', 'replace')
            except FeedReadError as exc:
                if exc.status == 404:
                    found[key] = GONE
                    continue
                self.notes.append(f'[lookup-skipped] {key}: {exc}')
                if exc.blocked:
                    break
                continue
            item = self.item_from_page(html)
            if item is None:
                self.notes.append(f'[lookup-unclear] {key}: no product price on its page')
            else:
                found[key] = item
        if len(missing) > MAX_MISSING_CHECKS:
            self.notes.append(f'[lookup-capped] {len(missing) - MAX_MISSING_CHECKS} rows not looked up this run')
        return found

    @staticmethod
    def item_from_page(html):
        """Price and availability from the page's schema.org Product data (None when absent)."""
        for block in LD_JSON.findall(html):
            try:
                data = json.loads(block)
            except ValueError:
                continue
            nodes = data.get('@graph', [data]) if isinstance(data, dict) else data
            for node in nodes if isinstance(nodes, list) else []:
                if not isinstance(node, dict) or node.get('@type') != 'Product':
                    continue
                offers = node.get('offers')
                for offer in offers if isinstance(offers, list) else [offers]:
                    price = to_price((offer or {}).get('price'))
                    if price is not None:
                        availability = str(offer.get('availability') or '').rsplit('/', 1)[-1]
                        return FeedItem(price=price, in_stock=availability in BUYABLE)
        return None
