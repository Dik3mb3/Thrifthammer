"""
Refresh price and stock for our Frontline Gaming rows from the store's public catalogue.

Usage:
    python manage.py update_frontline_prices --dry-run   # read the store, write nothing
    python manage.py update_frontline_prices

This only refreshes rows that already exist (price, in stock / out of stock, blanking
products the store confirms are gone). It never creates rows and never writes a link.
See scrapers/retailers/frontline_gaming.py for every rule.
"""

from scrapers.retailers.frontline_gaming import FrontlineGamingScraper
from scrapers.store_price_command import StorePriceCommand


class Command(StorePriceCommand):
    """Run the Frontline Gaming scraper."""

    help = 'Refresh price and stock for Frontline Gaming rows from the store catalogue.'
    scraper_class = FrontlineGamingScraper
