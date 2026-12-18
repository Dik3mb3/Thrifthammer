"""
Refresh price and stock for our Zatu Games rows from the shop's own product pages.

Usage:
    python manage.py update_zatu_prices --dry-run --limit 10   # read 10 pages, write nothing
    python manage.py update_zatu_prices                        # every row, 2-3 s apart (about 2.5 hours)
    python manage.py update_zatu_prices --limit 300            # only the 300 stalest pages

Only refreshes rows that already exist (price, in stock / out of stock, blanking products the
shop confirms are gone). It never creates rows and never writes a link. The first page of each
chunk is checked against the shop's own page for currency (pounds) and price, so a shop that
shows dollars to our server changes nothing. There is no cooldown after a block: the next run
starts normally and, because the stalest rows go first, carries on with the pages not yet read.
See scrapers/retailers/zatu_games.py for every rule and scrapers/chunked_command.py for the
chunking.
"""

from scrapers.chunked_command import ChunkedPriceCommand
from scrapers.retailers.zatu_games import ZatuGamesScraper


class Command(ChunkedPriceCommand):
    """Run the Zatu Games scraper chunk by chunk."""

    help = 'Refresh price and stock for Zatu Games rows from the shop product pages.'
    retailer_slug = 'zatu-games'
    scraper_class = ZatuGamesScraper
    default_limit = 0
    block_cooldown = None
