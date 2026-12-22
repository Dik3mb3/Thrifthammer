"""
Refresh price and stock for our Warpfire Minis rows from the store's category pages.

Usage:
    python manage.py update_warpfire_prices --dry-run   # read the store, write nothing
    python manage.py update_warpfire_prices

This only refreshes rows that already exist (price, in stock / out of stock,
blanking products the store confirms are gone). It never creates rows and never
writes a link. The command exits with an error when the run failed, so a
scheduled run shows up as failed.
"""

from scrapers.retailers.warpfire_minis import WarpfireMinisScraper
from scrapers.store_price_command import StorePriceCommand


class Command(StorePriceCommand):
    """Run the Warpfire Minis scraper."""

    help = 'Refresh price and stock for Warpfire Minis rows from the store category pages.'
    scraper_class = WarpfireMinisScraper
