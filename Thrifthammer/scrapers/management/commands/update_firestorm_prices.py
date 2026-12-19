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
an error and the owner is emailed at once; check_price_run (GitHub, weekly) is the backstop for
a run that never started or died. To read more slowly after a
block, set FIRESTORM_PAGE_DELAY (seconds between pages, default 1.5) on the Railway service.
See scrapers/retailers/firestorm_games.py for every rule.
"""

from django.core.management.base import CommandError
from django.utils import timezone

from scrapers.alerts import email_price_problem
from scrapers.chunked_command import ChunkedPriceCommand
from scrapers.management.commands.check_price_run import find_problems
from scrapers.retailers.firestorm_games import FirestormGamesScraper


class Command(ChunkedPriceCommand):
    """Run the Firestorm Games scraper chunk by chunk."""

    help = 'Refresh price and stock for Firestorm Games rows from the shop product pages.'
    retailer_slug = 'firestorm-games'
    scraper_class = FirestormGamesScraper
    crash_retries = 5          # a passing database or cache fault must not end the run

    def handle(self, *args, **options):
        """Run every chunk; email the owner at once when a real run was blocked or failed."""
        started = timezone.now()
        try:
            super().handle(*args, **options)
        except CommandError as exc:
            if not options.get('dry_run'):
                self._tell_owner(started, str(exc))
            raise

    def _tell_owner(self, started, reason):
        """Email what went wrong; a mail problem is printed and never hides the run's own error."""
        try:
            email_price_problem(self.retailer_slug, [reason] + find_problems(self.retailer_slug, started))
        except Exception as exc:  # noqa: BLE001 - the mail server may fail in many ways
            self.stderr.write(f'Could not email the owner: {exc}')

    def stops_after_failure(self, scraper):
        """Only a block, or a shop that answered nothing at all, ends the run early."""
        return bool(scraper.block_error) or not scraper.handles_read
