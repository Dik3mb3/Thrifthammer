"""
Gundam Place Store (gundamplacestore.com) price and stock refresh for our Gundam rows.

The store is a Shopify Hydrogen site. It has no public JSON feed, so this
scraper reads the same pages a shopper opens: the plain collection pages
(``/collections/<handle>``, up to 250 products each) and, for any product of
ours that no collection page showed, that product's own page
(``/products/<handle>``). Every page carries its full product data (price and
"available for sale" per variant) in the React Router data stream embedded in
the HTML; ``read_stream`` decodes it.

Why this covers every row (checked in the browser 2026-12-04): the store lists
in-stock products first and sold-out products last in every collection, and the
small series collections (Gundam SEED, Unicorn, ...) list everything. 991 of our
1,044 rows showed on plain collection pages, all 392 in-stock ones included; the
53 others were sold out and are looked up on their own page every run.

Rules on top of gundam_feed.GundamFeedScraper (robots.txt, pacing, 403/429
stop, run guard, links never written):
  * Every request is signed with our Web Bot Auth key (scrapers/web_bot_auth.py),
    the store's own request for bots; without WEB_BOT_AUTH_KEY the run stops
    before contacting the store. We never pretend to be a browser.
  * Only plain addresses are requested. robots.txt forbids the sorted, paged,
    cursor and country views of a collection, so those are never used.
  * Redirects are never followed. A product page that redirects (the store
    renamed or moved it) is reported for a person to check; its row and link
    are left exactly as they are.
  * A product counts as in stock when any variant is available for sale
    (pre-orders included), the same rule used when the rows were added.
  * The first 30 products of every collection page are also published as
    schema.org data; the two sources must agree or the run stops unchanged, so
    a change in the page format cannot write wrong prices.

Usage:
    python manage.py update_gundam_retailer_prices gundam-place-store --dry-run   # read, change nothing
    python manage.py update_gundam_retailer_prices gundam-place-store
"""

import gzip
import json
import re
import urllib.error
import urllib.request
from urllib.parse import quote, unquote, urlparse

from scrapers.retailers.gundam_feed import (
    GONE, USER_AGENT, FeedItem, FeedReadError, GundamFeedScraper, to_price,
)
from scrapers.web_bot_auth import Signer

BASE_URL = 'https://gundamplacestore.com'
HTML_HEADERS = {'Accept': 'text/html'}
MAX_LOOKUPS = 300  # product pages per run, at most (53 were needed on 2026-12-04)
BUYABLE = {'InStock', 'PreOrder', 'BackOrder', 'LimitedAvailability', 'OnlineOnly', 'InStoreOnly'}
COLLECTION_ROUTE = 'routes/collections.$handle'
PRODUCT_ROUTE = 'routes/products.$handle'

# Plain collection pages read every run: the grade and series collections plus
# the broad ones that surface in-stock items (new arrivals, pre-orders, sale).
COLLECTIONS = (
    'gundams', 'high-grade', 'master-grade', 'real-grade', 'perfect-grade', 'sd-bb', 're-100', 'mgsd',
    'mgex-master-grade-extreme', 'entry-grade', 'mega-size', 'figures', 'g-frames', 'haro', 'add-ons',
    'new-arrivals', 'pre-orders', 'sale',
    'mobile-suit-gundam', 'gundam-the-origin', '08th-ms-team', 'gundam-0080', 'stardust-memory',
    'zeta-gundam', 'gundam-zz', 'chars-counterattack', 'gundam-f91', 'victory-gundam', 'g-gundam',
    'gundam-wing', 'after-war-gundam-x', 'turn-a-gundam', 'gundam-seed', 'gundam-seed-destiny',
    'gundam-seed-astray', 'gundam-seed-stargazer', 'mobile-suit-gundam-seed-freedom',
    'gundam-seed-freedom-zero', 'gundam-00', 'gundam-unicorn', 'mobile-suit-gundam-narrative',
    'gundam-hathaway', 'mobile-suit-gundam-age', 'iron-blooded-orphans', 'the-witch-from-mercury',
    'gquuuuuux', 'msv', 'advance-of-zeta', 'gundam-thunderbolt', 'crossbone-gundam',
    'mobile-suit-moon-gundam', 'reconguista-in-g', 'g-unit', 'gundam-build-fighters',
    'gundam-build-fighters-try', 'gundam-build-fighters-battlogue', 'gundam-build-divers',
    'gundam-build-divers-re-rise', 'gundam-breaker-battlogue', 'gundam-requiem-for-vengeance',
    'gundam-rogue-orbit', 'gundam-rg-rx-zero',
)

# React Router writes its data stream into the page as
# window.__reactRouterContext.streamController.enqueue("<JSON string>") calls.
_ENQUEUE = re.compile(r'streamController\.enqueue\(("(?:[^"\x5c]|\x5c.)*")\)')
_LD_JSON = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)
# turbo-stream constants: HOLE, NaN, -Infinity, -0, null, Infinity, undefined.
_CONSTANTS = {-1: None, -2: None, -3: None, -4: 0, -5: None, -6: None, -7: None}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect: the 3xx comes back as an answer instead."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        """Refuse every redirect."""
        return None


def read_stream(html):
    """
    Decode the React Router (turbo-stream) data embedded in a page.

    The first line is a flat JSON array where objects map key indexes to value
    indexes; later lines ("P<id>:...") resolve deferred values. Returns the
    decoded root object ({'loaderData': {...}, ...}). Raises ValueError when the
    page has no stream or the stream is not in the expected shape.
    """
    chunks = [json.loads(match.group(1)) for match in _ENQUEUE.finditer(html)]
    lines = [line for line in ''.join(chunks).split('\n') if line]
    if not lines:
        raise ValueError('no data stream in the page')
    values, deferred = list(json.loads(lines[0])), {}
    for line in lines[1:]:
        tag, _, body = line.partition(':')
        data = json.loads(body)
        if isinstance(data, list):
            deferred[tag] = len(values)
            values.extend(data)
        else:
            deferred[tag] = ('index', data)
    root = _Hydrator(values, deferred).value(0)
    if not isinstance(root, dict):
        raise ValueError('the data stream does not start with an object')
    return root


class _Hydrator:
    """Rebuild values from the flat turbo-stream array (shared and cyclic references kept)."""

    def __init__(self, values, deferred):
        """Keep the flat values and where each deferred value starts."""
        self.values, self.deferred, self.cache = values, deferred, {}

    def value(self, index):
        """The value stored at ``index`` (negative indexes are constants)."""
        if index < 0:
            return _CONSTANTS.get(index)
        if index in self.cache:
            return self.cache[index]
        raw = self.values[index]
        if isinstance(raw, dict):
            out = self.cache[index] = {}
            for key, ref in raw.items():
                out[self.value(int(key[1:]))] = self.value(ref)
            return out
        if isinstance(raw, list) and raw and isinstance(raw[0], str):
            self.cache[index] = self._typed(raw)
            return self.cache[index]
        if isinstance(raw, list):
            out = self.cache[index] = []
            out.extend(None if ref == -1 else self.value(ref) for ref in raw)
            return out
        self.cache[index] = raw
        return raw

    def _typed(self, raw):
        """A typed value: a deferred (promise) result, a repeat, a date or URL; others are not needed."""
        kind = raw[0]
        if kind == 'P':
            start = self.deferred.get(f'P{raw[1]}')
            if isinstance(start, tuple):
                return self.value(start[1])
            return None if start is None else self.value(start)
        if kind == 'Z':
            return self.value(raw[1])
        if kind in ('D', 'U'):
            return raw[1]
        return None


def item_from_node(node):
    """FeedItem from one product node: lowest variant price, in stock when any variant can be bought."""
    variants = ((node or {}).get('variants') or {}).get('nodes') or []
    prices = [p for p in (to_price((v.get('price') or {}).get('amount')) for v in variants) if p is not None]
    return FeedItem(price=min(prices) if prices else None,
                    in_stock=any(bool(v.get('availableForSale')) for v in variants))


def collection_nodes(html):
    """
    The product nodes of a collection page, checked against its schema.org data.

    Raises ValueError when the page has no collection data, or when the
    schema.org listing (the first products) disagrees with the stream on a
    single-variant product's price or stock.
    """
    route = (read_stream(html).get('loaderData') or {}).get(COLLECTION_ROUTE)
    nodes = (((route or {}).get('collection') or {}).get('products') or {}).get('nodes')
    if not isinstance(nodes, list):
        raise ValueError('no collection product list in the page data')
    by_handle = {str(n.get('handle') or '').lower(): n for n in nodes if isinstance(n, dict)}
    for handle, offer in _schema_offers(html).items():
        node = by_handle.get(handle)
        if node is None or len(((node.get('variants') or {}).get('nodes') or [])) != 1:
            continue
        item = item_from_node(node)
        if (item.price, item.in_stock) != offer:
            raise ValueError(f'page data disagree on {handle}: stream {item.price} {item.in_stock}, '
                             f'schema.org {offer[0]} {offer[1]}')
    return nodes


def _schema_offers(html):
    """{handle: (price, in stock)} from the collection's schema.org ItemList (single offers only)."""
    offers = {}
    for match in _LD_JSON.finditer(html):
        try:
            data = json.loads(match.group(1))
        except ValueError:
            continue
        if not isinstance(data, dict) or data.get('@type') != 'CollectionPage':
            continue
        for element in ((data.get('mainEntity') or {}).get('itemListElement') or []):
            product = (element or {}).get('item') or {}
            offer = product.get('offers')
            handle = str(product.get('url') or '').rsplit('/products/', 1)[-1].lower()
            if isinstance(offer, dict) and handle:
                availability = str(offer.get('availability') or '').rsplit('/', 1)[-1]
                offers[unquote(handle)] = (to_price(offer.get('price')), availability in BUYABLE)
    return offers


def product_from_page(html):
    """The product object of a product page (None when the page has no product)."""
    route = (read_stream(html).get('loaderData') or {}).get(PRODUCT_ROUTE)
    if not isinstance(route, dict):
        raise ValueError('no product data in the page')
    product = route.get('product')
    return product if isinstance(product, dict) else None


class GundamPlaceStoreScraper(GundamFeedScraper):
    """Refresh Gundam Place Store prices and stock from its plain pages, with signed requests."""

    retailer_slug = 'gundam-place-store'
    label = 'gundam-place-store'
    base_url = BASE_URL
    collections = COLLECTIONS

    def __init__(self):
        """Load our Web Bot Auth key and an HTTP opener that never follows redirects."""
        super().__init__()
        self.signer = Signer.from_settings()
        self.opener = urllib.request.build_opener(_NoRedirect)
        self.last_location = None
        self.moved = {}  # handle -> where the store redirected its page

    def http(self, method, url, json_body=None, headers=None):
        """One signed GET (gzip accepted); a redirect is returned as its 3xx, never followed."""
        all_headers = {'User-Agent': USER_AGENT, 'Accept': 'text/html', 'Accept-Encoding': 'gzip'}
        all_headers.update(headers or {})
        if self.signer is not None:
            all_headers.update(self.signer.request_headers(url))
        request = urllib.request.Request(url, headers=all_headers, method=method)
        self.last_location = None
        try:
            with self.opener.open(request, timeout=60) as response:
                return response.status, _body(response.read(), response.headers), None
        except urllib.error.HTTPError as exc:
            if 300 <= exc.code < 400:
                self.last_location = exc.headers.get('Location')
            return exc.code, _body(exc.read(), exc.headers), exc.headers.get('Retry-After')

    def key_from_url(self, url):
        """Read the handle from https://gundamplacestore.com/products/<handle> (None if not that shape)."""
        parts = urlparse(url or '')
        segments = [part for part in parts.path.split('/') if part]
        if parts.netloc.lower().endswith('gundamplacestore.com') and len(segments) == 2 \
                and segments[0] == 'products':
            return unquote(segments[1]).lower()
        return None

    def read_catalogue(self):
        """Read every plain collection page; refuse to start without a signing key."""
        if self.signer is None:
            raise FeedReadError('WEB_BOT_AUTH_KEY is not set, so requests cannot be signed; '
                                'the store was not contacted')
        items = {}
        for collection in self.collections:
            url = f'{BASE_URL}/collections/{collection}'
            try:
                html = self.fetch('GET', url, headers=HTML_HEADERS).decode('utf-8', 'replace')
            except FeedReadError as exc:
                if exc.status == 404 or _is_redirect(exc.status):
                    # A renamed or removed collection is not a block: note it and go on.
                    self.notes.append(f'[collection-gone] {collection}: {exc}')
                    continue
                raise
            try:
                nodes = collection_nodes(html)
            except (ValueError, KeyError, TypeError, IndexError, RecursionError) as exc:
                raise FeedReadError(f'{url}: could not read the product data ({exc}); '
                                    'the page format may have changed')
            for node in nodes:
                handle = str((node or {}).get('handle') or '').lower()
                if handle and handle not in items:
                    items[handle] = item_from_node(node)
        return items

    def check_missing(self, missing):
        """
        Look up, one by one, our products that no collection page showed.

        404 = the store removed the product (GONE). A redirect is reported and
        the row left alone. A block stops the look-ups (the rest stay
        untouched); any other problem skips that product only.
        """
        found = {}
        for key in list(missing)[:MAX_LOOKUPS]:
            try:
                html = self.fetch('GET', f'{BASE_URL}/products/{quote(key)}',
                                  headers=HTML_HEADERS).decode('utf-8', 'replace')
            except FeedReadError as exc:
                if exc.status == 404:
                    found[key] = GONE
                elif _is_redirect(exc.status):
                    self.moved[key] = self.last_location or '(no address given)'
                else:
                    self.notes.append(f'[lookup-skipped] {key}: {exc}')
                    if exc.blocked:
                        break
                continue
            item = self._item_from_page(key, html)
            if item is not None:
                found[key] = item
        if len(missing) > MAX_LOOKUPS:
            self.notes.append(f'[lookup-capped] {len(missing) - MAX_LOOKUPS} rows not looked up this run')
        return found

    def _item_from_page(self, key, html):
        """FeedItem from a product page; None (noted or marked moved) when unreadable or another product."""
        try:
            product = product_from_page(html)
        except (ValueError, KeyError, TypeError, IndexError, RecursionError) as exc:
            self.notes.append(f'[lookup-unreadable] {key}: {exc}')
            return None
        if product is None:  # a 200 page without a product is unclear, not proof it is gone
            self.notes.append(f'[lookup-unreadable] {key}: the page has no product')
            return None
        handle = str(product.get('handle') or '').lower()
        if handle != key:
            self.moved[key] = f'{BASE_URL}/products/{handle}'
            return None
        return item_from_node(product)

    def _describe_lookup(self, key, rows, item):
        """Like the base description, but a moved product says where it went."""
        if key in self.moved:
            names = ' / '.join(f'row {row.id} {row.product.name}' for row in rows)
            return (f'{names} [{key}]: MOVED, the store now sends this page to {self.moved[key]}; '
                    'row and link left unchanged, a person should check')
        return super()._describe_lookup(key, rows, item)


def _is_redirect(status):
    """True for an HTTP 3xx status."""
    return isinstance(status, int) and 300 <= status < 400


def _body(raw, headers):
    """The answer body, gunzipped when the store compressed it."""
    if raw and (headers.get('Content-Encoding') or '').lower() == 'gzip':
        return gzip.decompress(raw)
    return raw
