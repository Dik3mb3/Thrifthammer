"""
Refresh price and stock for the Gundam retailers that publish a catalogue feed.

Usage:
    python manage.py update_gundam_retailer_prices                     # Newtype and USA Gundam Store
    python manage.py update_gundam_retailer_prices newtype             # one retailer
    python manage.py update_gundam_retailer_prices galactic-toys       # only when named (signed requests)
    python manage.py update_gundam_retailer_prices gundam-place-store  # only when named (signed requests)
    python manage.py update_gundam_retailer_prices hobbylink-japan     # only when named
    python manage.py update_gundam_retailer_prices gundam-planet       # only when named (signed requests)
    python manage.py update_gundam_retailer_prices --dry-run           # read the stores, write nothing

This only refreshes rows that already exist (price, in stock / out of stock,
blanking products the store confirms are gone). It never creates rows, never
writes a link (so affiliate codes stay exactly as stored) and runs no seeding or
matching step. Each retailer runs even if an earlier one failed; the command then
exits with an error so a scheduled run shows up as failed.
"""

from django.core.management.base import BaseCommand, CommandError

from scrapers.retailers.galactic_toys import GalacticToysScraper
from scrapers.retailers.gundam_place_store import GundamPlaceStoreScraper
from scrapers.retailers.gundam_planet import GundamPlanetScraper
from scrapers.retailers.hobbylink_japan import HobbyLinkJapanScraper
from scrapers.retailers.newtype import NewtypeScraper
from scrapers.retailers.usa_gundam_store import USAGundamStoreScraper

SCRAPERS = {
    'galactic-toys': GalacticToysScraper,
    'gundam-place-store': GundamPlaceStoreScraper,
    'hobbylink-japan': HobbyLinkJapanScraper,
    'gundam-planet': GundamPlanetScraper,
    'newtype': NewtypeScraper,
    'usa-gundam-store': USAGundamStoreScraper,
}
# Run when no retailer is named. Galactic Toys, Gundam Place Store, HobbyLink
# Japan and Gundam Planet only run when named; the scheduled job names them itself.
DEFAULT_RUN = ('newtype', 'usa-gundam-store')


class Command(BaseCommand):
    """Run the Gundam catalogue-feed scrapers."""

    help = 'Refresh price and stock for Gundam retailers from their catalogue feeds.'

    def add_arguments(self, parser):
        """Optional retailer slug and --dry-run."""
        parser.add_argument('retailer', nargs='?', choices=sorted(SCRAPERS),
                            help='Retailer slug (omit for ' + ' and '.join(DEFAULT_RUN) + ').')
        parser.add_argument('--dry-run', action='store_true',
                            help='Read the store catalogue and report what would change; write nothing.')

    def handle(self, *args, **options):
        """Run each selected scraper, print its summary, fail at the end if any run failed."""
        slugs = [options['retailer']] if options['retailer'] else list(DEFAULT_RUN)
        failed = []
        for slug in slugs:
            self.stdout.write(f'{slug}: reading the store catalogue{" (dry run)" if options["dry_run"] else ""}...')
            try:
                result = SCRAPERS[slug]().run(dry_run=options['dry_run'])
            except Exception as exc:  # one retailer crashing must not stop the next one
                self.stderr.write(self.style.ERROR(f'{slug}: crashed: {exc}'))
                failed.append(slug)
                continue
            self._report(slug, result, options['dry_run'])
            if result.status != 'success':
                failed.append(slug)
        if failed:
            raise CommandError('Did not complete cleanly: ' + ', '.join(failed))

    def _report(self, slug, result, dry_run):
        """Print one run's numbers, the rows looked up on their own page, and (dry run) sample changes."""
        verb = 'would update' if dry_run else 'updated'
        self.stdout.write(
            f'{slug}: {result.status} | rows {result.rows}, found {result.found}, not seen {result.unseen}, '
            f'{verb} {result.updated} (price up {result.price_up}, down {result.price_down}, '
            f'now out {result.went_out}, back in {result.came_back}), unchanged {result.unchanged}, '
            f'blanked {result.blanked}, requests {result.requests}')
        if result.reason:
            self.stderr.write(f'{slug}: {result.reason}')
        for line in result.lookups:
            self.stdout.write(f'    not in the listing, looked up: {line}')
        if dry_run:
            for line in result.samples:
                self.stdout.write(f'    {line}')
