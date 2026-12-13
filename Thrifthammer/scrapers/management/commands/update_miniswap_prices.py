"""
Refresh price, shipping and stock for our Miniswap rows from the marketplace's own product pages.

Usage:
    python manage.py update_miniswap_prices --dry-run --limit 10   # read 10 pages, write nothing
    python manage.py update_miniswap_prices                        # the 60 stalest pages, 15-25 s apart
    python manage.py update_miniswap_prices --limit 200            # the 200 stalest pages
    python manage.py update_miniswap_prices --boxed-only           # "New in Box" listings only, no "On Sprue"
    python manage.py update_miniswap_prices --limit 0 --gap 3-6    # every page, 3-6 s apart (a faster, riskier pace)
    python manage.py update_miniswap_prices --no-cooldown          # run even within an hour of a blocked run

Only refreshes rows that already exist (total price, shipping, the listing's title, in stock or out
of stock). It never creates rows and never writes a link. Miniswap's terms ban automated requests,
so this command has no schedule: run it by hand (or not at all) until Miniswap's public API is
available. See scrapers/retailers/miniswap.py for the rules.

A run is small on purpose (60 pages by default); the stalest rows always go first, so every row is
refreshed in turn. Pages are opened 15-25 s apart, in chunks; each chunk is saved before the next
starts. If the site answers 403/429, or shows a challenge page, the run stops at once, keeps and
saves the pages it already read, and is marked failed (the command exits with an error). The next
runs then do nothing for an hour (BLOCK_COOLDOWN) and restart after it; nothing is ever done to get
around a block.
"""

import random
import time
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from scrapers.models import ScrapeJob
from scrapers.retailers.miniswap import PAGE_DELAY, MiniswapScraper

DEFAULT_LIMIT = 60                       # pages per run when --limit is not given
DEFAULT_CHUNK = 150
MIN_GAP = 2.0                            # --gap may never go below this many seconds
BLOCK_COOLDOWN = timedelta(hours=1)      # after a blocked run, wait this long before asking again
RETAILER_SLUG = 'miniswap'


class Command(BaseCommand):
    """Run the Miniswap scraper chunk by chunk."""

    help = 'Refresh price, shipping and stock for Miniswap rows from the marketplace product pages.'

    def add_arguments(self, parser):
        """--dry-run, --limit, --chunk and --boxed-only."""
        parser.add_argument('--dry-run', action='store_true',
                            help='Read the pages and report what would change; write nothing.')
        parser.add_argument('--limit', type=int, default=DEFAULT_LIMIT,
                            help=f'Open at most this many product pages in total, stalest first '
                                 f'(default {DEFAULT_LIMIT}; 0 = every page).')
        parser.add_argument('--chunk', type=int, default=DEFAULT_CHUNK,
                            help=f'Pages per saved chunk (default {DEFAULT_CHUNK}).')
        parser.add_argument('--boxed-only', action='store_true',
                            help='Only "New in Box" listings count (leave out "On Sprue").')
        parser.add_argument('--no-cooldown', action='store_true',
                            help='Do not wait an hour after a blocked run (a new block still stops this run at once).')
        parser.add_argument('--gap', default='',
                            help=f'Seconds between two requests as LOW-HIGH, for example 3-6 (default '
                                 f'{PAGE_DELAY[0]:g}-{PAGE_DELAY[1]:g}; never under {MIN_GAP:g}).')

    @staticmethod
    def parse_gap(text):
        """'3-6' -> (3.0, 6.0); '' -> None (the scraper's own pace). Raises CommandError on anything else."""
        if not text:
            return None
        try:
            low, high = (float(part) for part in text.split('-'))
        except ValueError:
            raise CommandError(f'--gap must look like 3-6 (seconds), got {text!r}')
        if low < MIN_GAP or high < low:
            raise CommandError(f'--gap needs LOW of at least {MIN_GAP:g} s and HIGH not below LOW, got {text!r}')
        return low, high

    def handle(self, *args, **options):
        """Skip during a block cooldown; else run chunks until the limit (or every page) is done."""
        dry_run, chunk = options['dry_run'], max(1, options['chunk'])
        gap = self.parse_gap(options['gap'])
        remaining = options['limit'] if options['limit'] and options['limit'] > 0 else None
        waiting = '' if options['no_cooldown'] else self._cooldown_message()
        if waiting:
            self.stdout.write(f'miniswap: {waiting}')
            return
        done, chunks = set(), 0
        while remaining is None or remaining > 0:
            size = chunk if remaining is None else min(chunk, remaining)
            scraper = MiniswapScraper(limit=size, skip=done, boxed_only=options['boxed_only'], gap=gap)
            if not scraper.select_entries():
                break
            if chunks:
                time.sleep(random.uniform(*scraper.delay_range))
            chunks += 1
            self.stdout.write(f'miniswap: chunk {chunks}, {len(scraper.due_handles)} pages'
                              f'{" (dry run)" if dry_run else ""}...')
            try:
                result = scraper.run(dry_run=dry_run)
            except Exception as exc:
                raise CommandError(f'miniswap crashed: {exc}')
            self._report(result, scraper, dry_run)
            if result.status != 'success':
                raise CommandError('Did not complete cleanly: miniswap')
            done |= scraper.handles_read | set(scraper.due_handles)
            remaining = None if remaining is None else remaining - len(scraper.due_handles)
        self.stdout.write(f'miniswap: finished, {chunks} chunk(s), {len(done)} pages.')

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
        return (f'the site blocked the last run {int(waited.total_seconds() // 60)} min ago; '
                f'skipping this run (cooling down, about {minutes} min left)')

    def _report(self, result, scraper, dry_run):
        """Print one chunk's numbers, its notes and (dry run) sample changes."""
        verb = 'would update' if dry_run else 'updated'
        self.stdout.write(
            f'miniswap: {result.status} | rows {result.rows}, found {result.found}, not seen {result.unseen}, '
            f'{verb} {result.updated} (price up {result.price_up}, down {result.price_down}, '
            f'now out {result.went_out}, back in {result.came_back}), unchanged {result.unchanged}, '
            f'blanked {result.blanked}, requests {result.requests}')
        if result.reason:
            self.stderr.write(f'miniswap: {result.reason}')
        for note in scraper.notes:
            self.stdout.write(f'    {note}')
        if dry_run:
            for line in result.samples:
                self.stdout.write(f'    {line}')
