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

from django.core.management.base import BaseCommand, CommandError

from scrapers.retailers.warpfire_minis import WarpfireMinisScraper


class Command(BaseCommand):
    """Run the Warpfire Minis scraper."""

    help = 'Refresh price and stock for Warpfire Minis rows from the store category pages.'

    def add_arguments(self, parser):
        """Only --dry-run."""
        parser.add_argument('--dry-run', action='store_true',
                            help='Read the store and report what would change; write nothing.')

    def handle(self, *args, **options):
        """Run the scraper, print its summary and fail when the run failed."""
        dry_run = options['dry_run']
        self.stdout.write(f'warpfire-minis: reading the store{" (dry run)" if dry_run else ""}...')
        scraper = WarpfireMinisScraper()
        try:
            result = scraper.run(dry_run=dry_run)
        except Exception as exc:
            raise CommandError(f'warpfire-minis crashed: {exc}')
        self._report(result, scraper, dry_run)
        if result.status != 'success':
            raise CommandError('Did not complete cleanly: warpfire-minis')

    def _report(self, result, scraper, dry_run):
        """Print the run's numbers, the rows looked up on their own page, the notes and (dry run) sample changes."""
        verb = 'would update' if dry_run else 'updated'
        self.stdout.write(
            f'warpfire-minis: {result.status} | rows {result.rows}, found {result.found}, not seen {result.unseen}, '
            f'{verb} {result.updated} (price up {result.price_up}, down {result.price_down}, '
            f'now out {result.went_out}, back in {result.came_back}), unchanged {result.unchanged}, '
            f'blanked {result.blanked}, requests {result.requests}')
        if result.reason:
            self.stderr.write(f'warpfire-minis: {result.reason}')
        for line in result.lookups:
            self.stdout.write(f'    not on a category page, looked up: {line}')
        for note in scraper.notes:
            self.stdout.write(f'    {note}')
        if dry_run:
            for line in result.samples:
                self.stdout.write(f'    {line}')
