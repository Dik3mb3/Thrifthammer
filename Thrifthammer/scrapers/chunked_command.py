"""
Base for the commands that refresh one store's prices from its product pages, stalest rows first
(update_zatu_prices; update_wayland_prices has its own older copy of the same loop).

A command subclass sets ``retailer_slug``, ``scraper_class`` (an OnePagePerProductMixin scraper
taking ``limit`` and ``skip``) and, optionally, ``default_limit`` (0 = every page, the default),
``default_chunk`` and ``block_cooldown``. The base adds --dry-run, --limit and --chunk, works
through the pages chunk by chunk (each chunk is saved before the next starts), prints the numbers
and, when a chunk fails, exits with an error so a scheduled run shows as failed.

If the store answers 403/429 the run stops at once, keeps and saves the pages it already read,
and is marked failed; nothing is ever done to get around a block. A subclass may set
``block_cooldown`` (a timedelta) so the next runs do nothing for that long after a block; the
default is None: the next run simply starts normally.
"""

import random
import time

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from scrapers.models import ScrapeJob


CRASH_PAUSE = 30                         # seconds to wait before carrying on after a crash


class ChunkedPriceCommand(BaseCommand):
    """Run a one-page-per-product scraper chunk by chunk."""

    retailer_slug = ''
    scraper_class = None
    default_limit = 0                    # pages per run when --limit is not given (0 = every page)
    default_chunk = 300
    block_cooldown = None                # timedelta to wait after a blocked run, or None for no wait
    crash_retries = 0                    # crashed chunks to carry on past before giving up

    def add_arguments(self, parser):
        """--dry-run, --limit and --chunk."""
        parser.add_argument('--dry-run', action='store_true',
                            help='Read the pages and report what would change; write nothing.')
        parser.add_argument('--limit', type=int, default=self.default_limit,
                            help=f'Open at most this many product pages in total, stalest first '
                                 f'(default {self.default_limit}; 0 = every page).')
        parser.add_argument('--chunk', type=int, default=self.default_chunk,
                            help=f'Pages per saved chunk (default {self.default_chunk}).')

    def handle(self, *args, **options):
        """Skip during a block cooldown; else run chunks until the limit (or every page) is done."""
        dry_run, chunk = options['dry_run'], max(1, options['chunk'])
        remaining = options['limit'] if options['limit'] and options['limit'] > 0 else None
        waiting = self._cooldown_message()
        if waiting:
            self.stdout.write(f'{self.retailer_slug}: {waiting}')
            return
        done, chunks, failed, crashes = set(), 0, 0, 0
        while remaining is None or remaining > 0:
            size = chunk if remaining is None else min(chunk, remaining)
            scraper = self.scraper_class(limit=size, skip=done)
            if not scraper.select_entries():
                break
            if chunks:
                time.sleep(random.uniform(*scraper.page_delay))
            chunks += 1
            self.stdout.write(f'{self.retailer_slug}: chunk {chunks}, {len(scraper.due_handles)} pages'
                              f'{" (dry run)" if dry_run else ""}...')
            try:
                result = scraper.run(dry_run=dry_run)
            except Exception as exc:
                crashes += 1
                self._close_crashed_job(exc)
                if crashes > self.crash_retries:
                    raise CommandError(f'{self.retailer_slug} crashed: {exc}')
                self.stderr.write(f'{self.retailer_slug}: chunk {chunks} crashed ({exc}); carrying on.')
                time.sleep(CRASH_PAUSE)
                continue          # rows not yet saved are still the stalest, so they are read again
            self._report(result, scraper, dry_run)
            if result.status != 'success':
                failed += 1
                if self.stops_after_failure(scraper):
                    raise CommandError(f'Did not complete cleanly: {self.retailer_slug}')
            done |= scraper.handles_read | set(scraper.due_handles)
            remaining = None if remaining is None else remaining - len(scraper.due_handles)
        self.stdout.write(f'{self.retailer_slug}: finished, {chunks} chunk(s), {len(done)} pages.')
        if failed:
            raise CommandError(f'{failed} chunk(s) did not complete cleanly: {self.retailer_slug}')

    def _close_crashed_job(self, exc):
        """Record a crashed chunk as failed, so it does not stay "running" for ever."""
        ScrapeJob.objects.filter(retailer__slug=self.retailer_slug, status='running').update(
            status='failed', errors=f'ABORTED: this batch crashed: {exc}')

    def stops_after_failure(self, scraper):
        """Whether a chunk that failed ends the whole run (default: yes)."""
        return True

    def _cooldown_message(self):
        """A message when the latest run was blocked less than ``block_cooldown`` ago (skip this run), else ''."""
        if not self.block_cooldown:
            return ''
        job = ScrapeJob.objects.filter(retailer__slug=self.retailer_slug).order_by('-id').first()
        if not job or job.status != 'failed' or not job.finished_at:
            return ''
        errors = job.errors or ''
        if 'BLOCKED' not in errors and '(blocked)' not in errors:
            return ''
        waited = timezone.now() - job.finished_at
        if waited >= self.block_cooldown:
            return ''
        minutes = max(1, int((self.block_cooldown - waited).total_seconds() // 60))
        return (f'the shop blocked the last run {int(waited.total_seconds() // 60)} min ago; '
                f'skipping this run (cooling down, about {minutes} min left)')

    def _report(self, result, scraper, dry_run):
        """Print one chunk's numbers, its notes and (dry run) sample changes."""
        verb = 'would update' if dry_run else 'updated'
        name = self.retailer_slug
        self.stdout.write(
            f'{name}: {result.status} | rows {result.rows}, found {result.found}, not seen {result.unseen}, '
            f'{verb} {result.updated} (price up {result.price_up}, down {result.price_down}, '
            f'now out {result.went_out}, back in {result.came_back}), unchanged {result.unchanged}, '
            f'blanked {result.blanked}, requests {result.requests}')
        if result.reason:
            self.stderr.write(f'{name}: {result.reason}')
        for note in scraper.notes:
            self.stdout.write(f'    {note}')
        if dry_run:
            for line in result.samples:
                self.stdout.write(f'    {line}')
