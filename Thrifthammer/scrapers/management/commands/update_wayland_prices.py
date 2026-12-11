"""
Refresh price and stock for our Wayland Games rows from the shop's own product pages.

Usage:
    python manage.py update_wayland_prices --dry-run --limit 20   # read 20 pages, write nothing
    python manage.py update_wayland_prices                        # every row, about 12 s per page
    python manage.py update_wayland_prices --limit 600            # only the 600 stalest pages

Only refreshes rows that already exist (price, in stock / out of stock, blanking products the
shop confirms are gone). It never creates rows and never writes a link. A full run opens one
page per distinct link, 10-14 s apart (about 8 hours for 2,500 rows), in chunks: each chunk is
saved before the next starts, so a block or a crash loses at most one chunk. The command exits
with an error when a chunk failed, so a scheduled run shows up as failed.
"""

import random
import time

from django.core.management.base import BaseCommand, CommandError

from scrapers.retailers.gundam_feed import DELAY_RANGE
from scrapers.retailers.wayland_games import WaylandGamesScraper

DEFAULT_CHUNK = 150


class Command(BaseCommand):
    """Run the Wayland Games scraper chunk by chunk."""

    help = 'Refresh price and stock for Wayland Games rows from the shop product pages.'

    def add_arguments(self, parser):
        """--dry-run, --limit and --chunk."""
        parser.add_argument('--dry-run', action='store_true',
                            help='Read the pages and report what would change; write nothing.')
        parser.add_argument('--limit', type=int, default=None,
                            help='Open at most this many product pages in total (stalest first). Default: all.')
        parser.add_argument('--chunk', type=int, default=DEFAULT_CHUNK,
                            help=f'Pages per saved chunk (default {DEFAULT_CHUNK}).')

    def handle(self, *args, **options):
        """Run chunks until every due page is done (or the limit is reached); fail when a chunk fails."""
        dry_run, remaining, chunk = options['dry_run'], options['limit'], max(1, options['chunk'])
        done, chunks = set(), 0
        while remaining is None or remaining > 0:
            size = chunk if remaining is None else min(chunk, remaining)
            scraper = WaylandGamesScraper(limit=size, skip=done)
            if not scraper.select_entries():
                break
            if chunks:
                time.sleep(random.uniform(*DELAY_RANGE))
            chunks += 1
            self.stdout.write(f'wayland-games: chunk {chunks}, {len(scraper.due_handles)} pages'
                              f'{" (dry run)" if dry_run else ""}...')
            try:
                result = scraper.run(dry_run=dry_run)
            except Exception as exc:
                raise CommandError(f'wayland-games crashed: {exc}')
            self._report(result, scraper, dry_run)
            if result.status != 'success':
                raise CommandError('Did not complete cleanly: wayland-games')
            done |= scraper.handles_read | set(scraper.due_handles)
            remaining = None if remaining is None else remaining - len(scraper.due_handles)
        self.stdout.write(f'wayland-games: finished, {chunks} chunk(s), {len(done)} pages.')

    def _report(self, result, scraper, dry_run):
        """Print one chunk's numbers, its notes and (dry run) sample changes."""
        verb = 'would update' if dry_run else 'updated'
        self.stdout.write(
            f'wayland-games: {result.status} | rows {result.rows}, found {result.found}, not seen {result.unseen}, '
            f'{verb} {result.updated} (price up {result.price_up}, down {result.price_down}, '
            f'now out {result.went_out}, back in {result.came_back}), unchanged {result.unchanged}, '
            f'blanked {result.blanked}, requests {result.requests}')
        if result.reason:
            self.stderr.write(f'wayland-games: {result.reason}')
        for note in scraper.notes:
            self.stdout.write(f'    {note}')
        if dry_run:
            for line in result.samples:
                self.stdout.write(f'    {line}')
