"""
Refresh price and stock for our Wayland Games rows from the shop's own product pages.

Usage:
    python manage.py update_wayland_prices --dry-run --limit 20   # read 20 pages, write nothing
    python manage.py update_wayland_prices                        # the 60 stalest pages, 15-25 s apart
    python manage.py update_wayland_prices --limit 200            # the 200 stalest pages
    python manage.py update_wayland_prices --limit 0              # every row (many hours)

Only refreshes rows that already exist (price, in stock / out of stock, blanking products the
shop confirms are gone). It never creates rows and never writes a link.

Wayland's pages are behind bot scoring, so a run is small on purpose (60 pages by default) and
meant to run several times a day, like the eBay and Amazon refreshes: the stalest rows always go
first, so every row is refreshed in turn. Pages are opened 15-25 s apart, in chunks; each chunk
is saved before the next starts.

If the shop answers 403/429 the run stops at once, keeps and saves the pages it already read,
and is marked failed (the command exits with an error, so a scheduled run shows as failed). The
next runs then do nothing for an hour (BLOCK_COOLDOWN) and restart after it; nothing is ever
done to get around a block.
"""

import random
import time
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from scrapers.models import ScrapeJob
from scrapers.retailers.wayland_games import PAGE_DELAY, WaylandGamesScraper

DEFAULT_LIMIT = 60                       # pages per run when --limit is not given
DEFAULT_CHUNK = 150
BLOCK_COOLDOWN = timedelta(hours=1)      # after a blocked run, wait this long before asking again
RETAILER_SLUG = 'wayland-games'


class Command(BaseCommand):
    """Run the Wayland Games scraper chunk by chunk."""

    help = 'Refresh price and stock for Wayland Games rows from the shop product pages.'

    def add_arguments(self, parser):
        """--dry-run, --limit and --chunk."""
        parser.add_argument('--dry-run', action='store_true',
                            help='Read the pages and report what would change; write nothing.')
        parser.add_argument('--limit', type=int, default=DEFAULT_LIMIT,
                            help=f'Open at most this many product pages in total, stalest first '
                                 f'(default {DEFAULT_LIMIT}; 0 = every page).')
        parser.add_argument('--chunk', type=int, default=DEFAULT_CHUNK,
                            help=f'Pages per saved chunk (default {DEFAULT_CHUNK}).')

    def handle(self, *args, **options):
        """Skip during a block cooldown; else run chunks until the limit (or every page) is done."""
        dry_run, chunk = options['dry_run'], max(1, options['chunk'])
        remaining = options['limit'] if options['limit'] and options['limit'] > 0 else None
        waiting = self._cooldown_message()
        if waiting:
            self.stdout.write(f'wayland-games: {waiting}')
            return
        done, chunks = set(), 0
        while remaining is None or remaining > 0:
            size = chunk if remaining is None else min(chunk, remaining)
            scraper = WaylandGamesScraper(limit=size, skip=done)
            if not scraper.select_entries():
                break
            if chunks:
                time.sleep(random.uniform(*PAGE_DELAY))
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

    @staticmethod
    def _cooldown_message():
        """A message when the latest run was blocked less than BLOCK_COOLDOWN ago (skip this run), else ''."""
        job = ScrapeJob.objects.filter(retailer__slug=RETAILER_SLUG).order_by('-id').first()
        if not job or job.status != 'failed' or not job.finished_at:
            return ''
        errors = job.errors or ''
        if 'BLOCKED' not in errors and '(blocked)' not in errors:
            return ''
        waited = timezone.now() - job.finished_at
        if waited >= BLOCK_COOLDOWN:
            return ''
        minutes = max(1, int((BLOCK_COOLDOWN - waited).total_seconds() // 60))
        return (f'the shop blocked the last run {int(waited.total_seconds() // 60)} min ago; '
                f'skipping this run (cooling down, about {minutes} min left)')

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
