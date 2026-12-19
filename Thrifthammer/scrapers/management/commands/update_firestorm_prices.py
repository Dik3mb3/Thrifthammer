"""
Refresh price and stock for our Firestorm Games rows from the shop's own product pages.

Usage:
    python manage.py update_firestorm_prices --dry-run --limit 10   # read 10 pages, write nothing
    python manage.py update_firestorm_prices                        # every row (under 3 hours)
    python manage.py update_firestorm_prices --limit 300            # only the 300 stalest pages

Only refreshes rows that already exist (price, in stock / out of stock, blanking products the
shop confirms are gone). It never creates rows and never writes a link.

The run goes through every page. It ends early only when the shop blocks us (403, 429, a bot
check or robots.txt), or stops answering altogether; the pages already read are kept. A problem
that is not a block is reported and the run carries on. Either way the command then exits with
an error, and check_price_run (GitHub, weekly) emails the owner. To read more slowly after a
block, set FIRESTORM_PAGE_DELAY (seconds between pages, default 1.5) on the Railway service.
See scrapers/retailers/firestorm_games.py for every rule.
"""

from scrapers.chunked_command import ChunkedPriceCommand
from scrapers.retailers.firestorm_games import FirestormGamesScraper


class Command(ChunkedPriceCommand):
    """Run the Firestorm Games scraper chunk by chunk."""

    help = 'Refresh price and stock for Firestorm Games rows from the shop product pages.'
    retailer_slug = 'firestorm-games'
    scraper_class = FirestormGamesScraper

    def stops_after_failure(self, scraper):
        """Only a block, or a shop that answered nothing at all, ends the run early."""
        return bool(scraper.block_error) or not scraper.handles_read
