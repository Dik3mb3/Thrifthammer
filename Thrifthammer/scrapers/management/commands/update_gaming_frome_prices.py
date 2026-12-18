"""
Refresh price and stock for our Gaming Frome rows from the shop's category pages.

Usage:
    python manage.py update_gaming_frome_prices --dry-run --pages 2   # read 2 pages, write nothing
    python manage.py update_gaming_frome_prices --dry-run             # read everything, write nothing
    python manage.py update_gaming_frome_prices                       # every row (about 1.5 hours)

Only refreshes rows that already exist (price, in stock / out of stock, blanking products the
shop confirms are gone). Back-order counts as in stock. It never creates rows and never writes a
link. A run that was stopped early (a block, a server error, or --pages) saves the pages it read
and exits with an error, so a scheduled run shows up as failed. See
scrapers/retailers/gaming_frome.py for every rule.
"""

from django.core.management.base import BaseCommand, CommandError

from scrapers.retailers.gaming_frome import GamingFromeScraper


class Command(BaseCommand):
    """Run the Gaming Frome scraper."""

    help = 'Refresh price and stock for Gaming Frome rows from the shop category pages.'

    def add_arguments(self, parser):
        """--dry-run and --pages."""
        parser.add_argument('--dry-run', action='store_true',
                            help='Read the shop and report what would change; write nothing.')
        parser.add_argument('--pages', type=int, default=0,
                            help='A quick test: read only this many category pages and skip the product look-ups '
                                 '(the run then ends as failed; the pages read are still saved unless --dry-run).')

    def handle(self, *args, **options):
        """Run the scraper, print its summary and fail when the run did not complete cleanly."""
        dry_run = options['dry_run']
        self.stdout.write(f'gaming-frome: reading the shop{" (dry run)" if dry_run else ""}...')
        scraper = GamingFromeScraper(max_pages=options['pages'] or None)
        try:
            result = scraper.run(dry_run=dry_run)
        except Exception as exc:
            raise CommandError(f'gaming-frome crashed: {exc}')
        self._report(result, scraper, dry_run)
        if result.status != 'success':
            raise CommandError('Did not complete cleanly: gaming-frome')

    def _report(self, result, scraper, dry_run):
        """Print the run's numbers, the rows looked up on their own page, the notes and (dry run) sample changes."""
        verb = 'would update' if dry_run else 'updated'
        self.stdout.write(
            f'gaming-frome: {result.status} | rows {result.rows}, found {result.found}, not seen {result.unseen}, '
            f'{verb} {result.updated} (price up {result.price_up}, down {result.price_down}, '
            f'now out {result.went_out}, back in {result.came_back}), unchanged {result.unchanged}, '
            f'blanked {result.blanked}, requests {result.requests}')
        if result.reason:
            self.stderr.write(f'gaming-frome: {result.reason}')
        for line in result.lookups:
            self.stdout.write(f'    not on a category page, looked up: {line}')
        for note in scraper.notes:
            self.stdout.write(f'    {note}')
        if dry_run:
            for line in result.samples:
                self.stdout.write(f'    {line}')
