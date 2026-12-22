"""
Refresh price and stock for every Noble Knight book row in one run.

The daily Noble Knight job already refreshes a slice of the books after the kits
(run_scrapers noble-knight-games). This command is for reading them all at once.

Usage:
    python manage.py update_noble_knight_book_prices --dry-run   # write nothing
    python manage.py update_noble_knight_book_prices
"""

from scrapers.retailers.noble_knight_books import NobleKnightBookScraper
from scrapers.store_price_command import StorePriceCommand


class Command(StorePriceCommand):
    """Run the Noble Knight book scraper over every book row."""

    help = 'Refresh price and stock for Noble Knight book rows.'
    scraper_class = NobleKnightBookScraper
