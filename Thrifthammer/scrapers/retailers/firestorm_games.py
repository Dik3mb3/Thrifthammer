"""
Firestorm Games UK (firestormgames.co.uk) price and stock refresh for our Firestorm rows.

The same design as the other UK stores (Zatu, Wayland, Gaming Frome): one product page at a
time with a plain, honest user agent, the shop's robots.txt read first and obeyed (checked
2026-12-19: "User-agent: *" is allowed everywhere, no Crawl-delay), and a stop at the first
403, 429 or bot check. Nothing is ever done to get around a block. A full run opens about
2,440 pages 1.5-2.5 s apart, which takes under 3 hours.

Rules on top of price_rows.OnePagePerProductMixin (pacing, run guard, stalest rows first,
links never written, so the ?aff= affiliate tag in our stored link is never touched):
  * A row is matched by the one-part address in its URL; the query (the affiliate tag) is
    left out of the request, so our own refresh is not counted as an affiliate click.
  * The page must name that same address as its canonical one, or the row is left unchanged.
  * The price is the shop's "Our Price" in pounds. A price shown any other way is left
    unchanged; a page with no price at all is blanked, only through RunGuard.

Usage (through update_firestorm_prices):
    python manage.py update_firestorm_prices --dry-run --limit 10   # read 10 pages, change nothing
    python manage.py update_firestorm_prices                        # every row (under 3 hours)
"""

import os
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from scrapers.retailers.firestorm_games_uk import FirestormGamesUKScraper
from scrapers.retailers.gundam_feed import FeedItem, FeedReadError, GundamFeedScraper
from scrapers.retailers.price_rows import OnePagePerProductMixin

BASE_URL = 'https://www.firestormgames.co.uk'
HOSTS = {'firestormgames.co.uk', 'www.firestormgames.co.uk'}

_BOT_CHECK = re.compile(rb'<title>\s*(just a moment|attention required)', re.I)


class FirestormGamesScraper(OnePagePerProductMixin, GundamFeedScraper):
    """Refresh Firestorm Games prices and stock from the product pages."""

    retailer_slug = 'firestorm-games'
    label = 'firestorm-games'
    page_delay = (1.5, 2.5)                  # seconds between two pages (a full run fits in under 3 hours)
    max_failures_in_a_row = 40               # unreadable pages in a row before the shop counts as down

    def __init__(self, limit=None, skip=()):
        """FIRESTORM_PAGE_DELAY (seconds, at least 1) slows the run down without a code change."""
        super().__init__(limit=limit, skip=skip)
        shortest = max(1.0, float(os.environ.get('FIRESTORM_PAGE_DELAY') or self.page_delay[0]))
        self.page_delay = self.delay_range = (shortest, shortest + 1.0)

    def key_from_url(self, url):
        """The product's address in https://www.firestormgames.co.uk/<address>, or None."""
        parts = urlsplit(url or '')
        segments = [part for part in parts.path.split('/') if part]
        if parts.netloc.lower() not in HOSTS or len(segments) != 1:
            return None
        return segments[0]

    def page_url(self, handle):
        """The product page, without the affiliate tag."""
        return f'{BASE_URL}/{handle}'

    def fetch(self, method, url, json_body=None, headers=None, obey_robots=True):
        """The base fetch, treating a bot-check page answered with 200 as a block."""
        body = super().fetch(method, url, json_body, headers, obey_robots)
        if _BOT_CHECK.search(body):
            raise FeedReadError(f'{url} showed a bot check (blocked)', status=403)
        return body

    def parse_page(self, handle, text):
        """FeedItem from a product page; None (reported) when the page cannot be trusted."""
        soup = BeautifulSoup(text, 'html.parser')
        canonical = soup.find('link', rel='canonical')
        address = urlsplit(canonical.get('href', '')).path.strip('/') if canonical else ''
        if address.lower() != handle.lower():
            return self._refuse('other-page', handle, 'the page answers for a different address')
        page_text = soup.get_text().lower()
        price = FirestormGamesUKScraper._extract_price(soup)
        if price is None:
            if 'our price' in page_text:
                return self._refuse('odd-price', handle, 'a price is shown, but not in pounds')
            return FeedItem(price=None, in_stock=False)
        return FeedItem(price=price, in_stock=FirestormGamesUKScraper._extract_in_stock(soup, page_text))

    def _refuse(self, tag, handle, reason):
        """Note why this page was not trusted and return None, so its rows stay unchanged."""
        self.notes.append(f'[{tag}] {handle}: {reason}; row left unchanged')
        return None
