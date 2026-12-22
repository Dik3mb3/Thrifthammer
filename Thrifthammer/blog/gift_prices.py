"""
Amazon and Steam prices for gift guide posts.

Kit prices live in our database. The guide's other gifts do not, so their prices are fetched
here and kept in the 'external' cache, which clear_cache leaves alone. A price older than MAX_AGE_SECONDS is never shown: Amazon's terms
do not allow a stale price, and the row then says "Check price on Amazon" instead.
"""
import logging
import re
import time
from decimal import Decimal

import requests
from django.core.cache import caches

from scrapers.retailers.amazon_creators import AmazonCreatorsClient

from .models import Post

logger = logging.getLogger(__name__)

CACHE_ALIAS = 'external'
CACHE_KEY = 'gg_external_prices_v1'
# The last list price (MSRP) Amazon reported for each ASIN. Kept for good: Amazon only sends it at times.
LIST_KEY = 'gg_list_prices_v1'
MAX_AGE_SECONDS = 30 * 60 * 60
STEAM_URL = 'https://store.steampowered.com/api/appdetails'
STEAM_PAUSE_SECONDS = 1.5
AMAZON_BATCH = 10
AMAZON_PAUSE_SECONDS = 1.1

_ASIN_RE = re.compile(r'data-gg-asin="([A-Z0-9]{10})"')
_STEAM_RE = re.compile(r'data-gg-steam="(\d+)"')


def load_prices():
    """Every cached reading and remembered list price, read once for a whole page."""
    cache = caches[CACHE_ALIAS]
    return cache.get(CACHE_KEY) or {}, cache.get(LIST_KEY) or {}


def current_price(kind, key, entries=None):
    """(price, percent off, dollars saved) for one ASIN or Steam app, or None without a fresh price."""
    if entries is None:
        entries = load_prices()[0]
    entry = entries.get(f'{kind}:{key}')
    if not entry or time.time() - entry['at'] > MAX_AGE_SECONDS or not entry['price']:
        return None
    saved = entry.get('saved')
    return Decimal(entry['price']), entry.get('off', 0), Decimal(saved) if saved else None


def guide_ids():
    """The ASINs and Steam app ids used by any post."""
    bodies = ' '.join(Post.objects.filter(body__contains='data-gg-').values_list('body', flat=True))
    return sorted(set(_ASIN_RE.findall(bodies))), sorted(set(_STEAM_RE.findall(bodies)))


def refresh_gift_prices():
    """Fetch fresh prices for every gift guide row and cache them; returns how many were priced."""
    asins, app_ids = guide_ids()
    if not asins and not app_ids:
        return 0
    entries = caches[CACHE_ALIAS].get(CACHE_KEY) or {}
    entries.update(_amazon_entries(asins))
    entries.update(_steam_entries(app_ids))
    caches[CACHE_ALIAS].set(CACHE_KEY, entries, MAX_AGE_SECONDS)
    return sum(1 for entry in entries.values() if entry['price'])


def _entry(price, off=0, saved=None):
    """One cached reading."""
    return {
        'price': str(price) if price else None, 'off': off,
        'saved': str(saved) if saved else None, 'at': time.time(),
    }


def _amazon_entries(asins):
    """
    Current Amazon prices, ten items a request. An out-of-stock or unpriced item is stored with
    no price. A request that fails keeps the older readings of its ten items.
    """
    if not asins:
        return {}
    client = AmazonCreatorsClient()
    results = {}
    for start in range(0, len(asins), AMAZON_BATCH):
        if start:
            time.sleep(AMAZON_PAUSE_SECONDS)
        try:
            results.update(client.get_items(asins[start:start + AMAZON_BATCH]))
        except requests.RequestException as exc:
            logger.warning('Amazon prices for ten gift items not read: %s', exc)
    _remember_list_prices(results)
    return {
        f'asin:{asin}': _entry(
            found['price'] if found.get('in_stock') else None, found.get('off', 0), found.get('saved'))
        for asin, found in results.items()
    }


def _remember_list_prices(results):
    """Keep each list price Amazon reports, so a later sale can still be measured against it."""
    reported = {asin: str(found['list_price']) for asin, found in results.items() if found.get('list_price')}
    if reported:
        cache = caches[CACHE_ALIAS]
        cache.set(LIST_KEY, {**(cache.get(LIST_KEY) or {}), **reported}, None)


def _steam_entries(app_ids):
    """Current US Steam prices, one app at a time; an app that fails keeps its older reading."""
    entries = {}
    for index, app_id in enumerate(app_ids):
        if index:
            time.sleep(STEAM_PAUSE_SECONDS)
        try:
            response = requests.get(
                STEAM_URL, params={'appids': app_id, 'cc': 'us', 'filters': 'price_overview'}, timeout=15,
            )
            response.raise_for_status()
            overview = response.json()[app_id]['data']['price_overview']
            price = Decimal(overview['final']) / 100
            saved = Decimal(overview.get('initial', overview['final'])) / 100 - price
            entries[f'steam:{app_id}'] = _entry(price, overview['discount_percent'], max(saved, 0))
        except (requests.RequestException, KeyError, TypeError, ValueError) as exc:
            logger.warning('Steam price for %s not read: %s', app_id, exc)
    return entries
