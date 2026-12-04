"""
HobbyLink Japan (hlj.com) price and stock refresh for our Gundam rows.

HLJ's own search pages load prices from a public endpoint,
``/search/livePrice/?item_codes=A,B,...``, which answers for many products at
once. Our rows' links end with the HLJ item code (``...-bann30366``;
``...-banh592422-up`` for a relisting, ``...-banc675392-2`` for a reissue),
so one run asks for our codes 24 at a time (about 60 requests, 10-14 s apart)
and refreshes every row from the answers. A code the endpoint does not answer for is looked up on its own
product page: a 404 means HLJ removed it.

Rules on top of gundam_feed.GundamFeedScraper (robots.txt, pacing, 403/429
stop, run guard, links never written):
  * Stock follows HLJ's status. In stock and backorder (orderable, HLJ sources
    it from the maker; the user's decision 2026-12-04) and future release
    (orderable pre-order) count as in stock. Out of stock keeps its price and
    shows out of stock. Discontinued and order stop mean HLJ no longer sells
    it: the row is blanked through the run guard, the same as a removed product.
  * A status we have never seen leaves that row unchanged and is reported.
  * Prices are US dollars. Each answer also carries the yen price, and the run
    stops with nothing changed unless the typical yen-to-dollar ratio looks
    like a real exchange rate, so a switch to yen pricing cannot write wrong
    prices. One answer whose dollar price is above its yen price / 80 is left
    unchanged and reported.
  * No affiliate code yet: links are plain product URLs (never written anyway).

Usage:
    python manage.py update_gundam_retailer_prices hobbylink-japan --dry-run   # read, change nothing
    python manage.py update_gundam_retailer_prices hobbylink-japan
"""

import re
import statistics
from decimal import Decimal, InvalidOperation
from urllib.parse import quote, urlparse

from scrapers.retailers.gundam_feed import (
    GONE, FeedItem, FeedReadError, GundamFeedScraper, to_price,
)

BASE_URL = 'https://www.hlj.com'
HOSTS = {'www.hlj.com', 'hlj.com'}
PRICE_URL = BASE_URL + '/search/livePrice/?item_codes={}'
BATCH = 24                                  # codes per livePrice request (what HLJ's own pages ask for)
ORDERABLE = {'instock', 'backorder', 'futurerelease'}
ENDED = {'discontinued', 'orderstop'}
KNOWN = ORDERABLE | ENDED | {'outofstock'}
YEN_PER_DOLLAR = (Decimal('80'), Decimal('250'))  # a believable exchange rate
MAX_LOOKUPS = 60                            # product pages per run for codes the endpoint skipped

# HLJ item codes: letters then digits, "-up" for a relisting or "-2", "-3" for a reissue
# (BANN30366, BANH592422-UP, BANC675392-2).
_CODE = re.compile(r'-([a-z]{2,6}\d{3,8}(?:-up|-\d{1,2})?)$')


class HobbyLinkJapanScraper(GundamFeedScraper):
    """Refresh HobbyLink Japan prices and stock from its live price endpoint."""

    retailer_slug = 'hobbylink-japan'
    label = 'hobbylink-japan'

    def __init__(self):
        """Codes answered with something unclear: left unchanged and not looked up."""
        super().__init__()
        self.unclear = set()

    def key_from_url(self, url):
        """The HLJ item code (upper case) at the end of https://www.hlj.com/<slug>-<code>, or None."""
        parts = urlparse(url or '')
        segments = [part for part in parts.path.split('/') if part]
        if parts.netloc.lower() not in HOSTS or len(segments) != 1:
            return None
        match = _CODE.search(segments[0].lower())
        return match.group(1).upper() if match else None

    def read_catalogue(self):
        """Ask the live price endpoint for every code of ours, BATCH at a time."""
        codes = sorted({key for key in (self.key_from_url(e.url) for e in self.select_entries()) if key})
        items, ratios = {}, []
        for start in range(0, len(codes), BATCH):
            batch = codes[start:start + BATCH]
            data = self.fetch_json('GET', PRICE_URL.format(quote(','.join(batch), safe='')))
            if not isinstance(data, dict):
                raise FeedReadError('the live price answer was not a list of products')
            for code in batch:
                item = self._item(code, data.get(code), ratios)
                if item is not None:
                    items[code] = item
        priced = sum(1 for item in items.values() if item is not GONE and item.price is not None)
        self._check_currency(ratios, priced)
        return items

    def _item(self, code, answer, ratios):
        """FeedItem (or GONE) from one code's answer; None when absent or unclear (left unchanged)."""
        if not isinstance(answer, dict):
            return None
        status = str(answer.get('stockStatusCode') or '').lower()
        if status in ENDED:
            return GONE
        if status not in KNOWN:
            return self._unclear(code, f'[unknown-status] {code}: "{status}"; row left unchanged')
        price = to_price(answer.get('sellPriceNoFormat'))
        yen = _decimal(answer.get('JPYprice'))
        if price is not None and yen:
            if yen / price < YEN_PER_DOLLAR[0]:
                return self._unclear(code, f'[odd-price] {code}: ${price} for {yen} yen; row left unchanged')
            ratios.append(yen / price)
        return FeedItem(price=price, in_stock=status in ORDERABLE)

    def _unclear(self, code, note):
        """Report one unclear answer; its row stays as it is and is not looked up."""
        self.unclear.add(code)
        self.notes.append(note)
        return None

    @staticmethod
    def _check_currency(ratios, priced):
        """Stop the run unless the prices are clearly dollars (yen per dollar in a believable range)."""
        if priced and not ratios:
            raise FeedReadError('no yen price came with the answers, so the currency cannot be confirmed')
        if not ratios:
            return
        median = statistics.median(ratios)
        low, high = YEN_PER_DOLLAR
        if not low <= median <= high:
            raise FeedReadError(f'prices do not look like US dollars (about {median:.1f} yen per price unit)')

    def check_missing(self, missing):
        """
        Look up on its own page each code the endpoint did not answer for.

        404 = HLJ removed the product (GONE). A page that still exists is
        reported and left unchanged (it has no live price to read). A block
        stops the look-ups.
        """
        found = {}
        missing = {code: url for code, url in missing.items() if code not in self.unclear}
        for code, url in list(missing.items())[:MAX_LOOKUPS]:
            try:
                self.fetch('GET', url, headers={'Accept': 'text/html'})
            except FeedReadError as exc:
                if exc.status == 404:
                    found[code] = GONE
                    continue
                self.notes.append(f'[lookup-skipped] {code}: {exc}')
                if exc.blocked:
                    break
                continue
            self.notes.append(f'[no-live-price] {code}: the page exists but the price endpoint skipped it')
        if len(missing) > MAX_LOOKUPS:
            self.notes.append(f'[lookup-capped] {len(missing) - MAX_LOOKUPS} rows not looked up this run')
        return found


def _decimal(value):
    """A positive Decimal from a number or numeric string (commas allowed); None otherwise."""
    try:
        number = Decimal(str(value).replace(',', ''))
    except (InvalidOperation, ValueError):
        return None
    return number if number > 0 else None
