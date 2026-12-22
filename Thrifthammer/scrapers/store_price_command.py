"""
Shared management command for the store scrapers that read a whole listing in one run
(Warpfire Minis, Frontline Gaming, Noble Knight books).

A command subclass sets ``help`` and ``scraper_class`` (a GundamFeedScraper built on one of
the price-row mixins). Every one of them takes ``--dry-run`` and exits with an error when the
run failed, so a scheduled run shows up as failed.
"""

from django.core.management.base import BaseCommand, CommandError


class StorePriceCommand(BaseCommand):
    """Run one store scraper and print what it did."""

    scraper_class = None

    def add_arguments(self, parser):
        """Only --dry-run."""
        parser.add_argument('--dry-run', action='store_true',
                            help='Read the store and report what would change; write nothing.')

    def handle(self, *args, **options):
        """Run the scraper, print its summary and fail when the run failed."""
        dry_run = options['dry_run']
        scraper = self.scraper_class()
        label = scraper.label
        self.stdout.write(f'{label}: reading the store{" (dry run)" if dry_run else ""}...')
        try:
            result = scraper.run(dry_run=dry_run)
        except Exception as exc:
            raise CommandError(f'{label} crashed: {exc}')
        self._report(result, scraper, dry_run)
        if result.status != 'success':
            raise CommandError(f'Did not complete cleanly: {label}')

    def _report(self, result, scraper, dry_run):
        """Print the run's numbers, the rows looked up on their own page, the notes and (dry run) sample changes."""
        label, verb = scraper.label, 'would update' if dry_run else 'updated'
        self.stdout.write(
            f'{label}: {result.status} | rows {result.rows}, found {result.found}, not seen {result.unseen}, '
            f'{verb} {result.updated} (price up {result.price_up}, down {result.price_down}, '
            f'now out {result.went_out}, back in {result.came_back}), unchanged {result.unchanged}, '
            f'blanked {result.blanked}, requests {result.requests}')
        if result.reason:
            self.stderr.write(f'{label}: {result.reason}')
        for line in result.lookups:
            self.stdout.write(f'    not in the store listing, looked up: {line}')
        for note in scraper.notes:
            self.stdout.write(f'    {note}')
        if dry_run:
            for line in result.samples:
                self.stdout.write(f'    {line}')
