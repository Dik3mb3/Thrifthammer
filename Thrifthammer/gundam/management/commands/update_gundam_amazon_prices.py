"""
Management command: update_gundam_amazon_prices

Refreshes the Amazon price and stock of every Gundam kit that has an Amazon
link, through the official Amazon Creators API (the same client and the same
rules as the Warhammer command, scrapers/.../update_amazon_creators_prices.py),
but only for the Gundam table (gundam.CurrentPrice). Gundam is run on its own
schedule, separately from every other category.

Rules (same as the Warhammer command):
  - Only rows with an Amazon /dp/<ASIN> link are refreshed; rows without a link
    are left alone, and a row with manual_url_override and no link is skipped.
  - Only price, in_stock, not_available and last_seen are saved. The link
    (which carries the ?tag=thrifthammer7-20 affiliate code) is never written.
  - Amazon answering with no price: the row shows no price and out of stock.
  - Uses .save() so the cache-invalidation signals fire.
Gundam addition: rows Amazon confirms unchanged get last_seen refreshed, so the
date shows when the price was last checked.

Usage:
    python manage.py update_gundam_amazon_prices --dry-run          # read, change nothing
    python manage.py update_gundam_amazon_prices
    python manage.py update_gundam_amazon_prices --batch-tag zeta-gundam --dry-run
    python manage.py update_gundam_amazon_prices --product 858
"""

import time

import requests
from django.core.management.base import BaseCommand, CommandError
from django.db import InterfaceError, OperationalError, connection
from django.utils import timezone

from gundam.models import CurrentPrice
from products.models import Retailer
from scrapers.retailers.amazon_creators import _BATCH_SIZE, _CALL_DELAY, AmazonCreatorsClient, extract_asin

# Seconds to wait before the second and the third try of one GetItems call that timed out.
_RETRY_WAITS = (5, 15)


class Command(BaseCommand):
    """Update Gundam Amazon prices and stock via the Creators API."""

    help = 'Refresh Gundam Amazon prices and stock (Creators API); links are never changed.'

    def add_arguments(self, parser):
        """Register command-line arguments."""
        parser.add_argument('--dry-run', action='store_true', help='Read Amazon, save nothing.')
        parser.add_argument('--batch-tag', default=None, metavar='TAG', help='Only kits with this batch_tag.')
        parser.add_argument('--product', type=int, default=None, metavar='ID', help='Only this Gundam product id.')
        parser.add_argument('--limit', type=int, default=None, metavar='N', help='Look up at most N ASINs.')

    def handle(self, *args, **options):
        """Entry point: group our rows by ASIN, ask Amazon, apply the answers."""
        try:
            retailer = Retailer.objects.get(slug='amazon')
        except Retailer.DoesNotExist:
            raise CommandError('Retailer with slug "amazon" not found.')
        by_asin = self._rows_by_asin(retailer, options)
        if not by_asin:
            self.stdout.write(self.style.WARNING('No Gundam Amazon rows with an ASIN link. Nothing to do.'))
            return
        self.stdout.write(f'Looking up {len(by_asin)} ASINs via Creators API...')
        try:
            answers = self._lookup(AmazonCreatorsClient(), list(by_asin))
        except requests.HTTPError as exc:
            body = exc.response.text[:500] if exc.response is not None else ''
            raise CommandError(f'Amazon API error: {exc} {body}; nothing was changed')
        except Exception as exc:  # network failure, bad credentials
            raise CommandError(f'Amazon API error: {exc}; nothing was changed')
        counts = self._apply(by_asin, answers, options['dry_run'])
        self._summary(counts, [asin for asin in by_asin if asin not in answers], options['dry_run'])
        if counts['failed']:
            raise CommandError(f'{counts["failed"]} rows could not be saved')

    def _lookup(self, client, asins):
        """Ask Amazon about every ASIN, 10 per call, pausing between calls like the shared client does."""
        answers = {}
        batches = [asins[i:i + _BATCH_SIZE] for i in range(0, len(asins), _BATCH_SIZE)]
        for index, batch in enumerate(batches, 1):
            if index > 1:
                time.sleep(_CALL_DELAY)
            answers.update(self._get_batch(client, batch, index, len(batches)))
        return answers

    def _get_batch(self, client, batch, number, total):
        """One GetItems call. A timeout or dropped connection is retried twice, so one slow answer
        from Amazon does not abandon a run of over a hundred calls; any other error is raised."""
        for attempt in range(len(_RETRY_WAITS) + 1):
            try:
                return client.get_items(batch)
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt == len(_RETRY_WAITS):
                    raise
                self.stdout.write(self.style.WARNING(
                    f'Batch {number}/{total}: {type(exc).__name__}, trying again in {_RETRY_WAITS[attempt]} s'))
                time.sleep(_RETRY_WAITS[attempt])

    def _rows_by_asin(self, retailer, options):
        """Our active Gundam Amazon rows with a link, grouped by ASIN (two kits may share one)."""
        qs = (CurrentPrice.objects.filter(retailer=retailer, product__is_active=True)
              .exclude(url='').select_related('product').order_by('id'))
        if options['product']:
            qs = qs.filter(product_id=options['product'])
        elif options['batch_tag']:
            qs = qs.filter(product__batch_tag=options['batch_tag'])
        by_asin, no_asin = {}, []
        for entry in qs:
            if entry.manual_url_override and not entry.url:
                continue
            asin = extract_asin(entry.url)
            if asin:
                by_asin.setdefault(asin, []).append(entry)
            else:
                no_asin.append(f'{entry.id} {entry.product.name}')
        if no_asin:
            self.stdout.write(self.style.WARNING(f'  Skipped {len(no_asin)} rows with no ASIN in the link: '
                                                 + '; '.join(no_asin)))
        if options['limit']:
            by_asin = dict(list(by_asin.items())[:options['limit']])
        self.stdout.write(f'Found {sum(len(rows) for rows in by_asin.values())} Gundam Amazon rows to refresh.')
        return by_asin

    def _apply(self, by_asin, answers, dry_run):
        """Compare each row with Amazon's answer and save the changes (unless dry run)."""
        counts = {'updated': 0, 'unchanged': 0, 'no_price': 0, 'failed': 0}
        unchanged_ids = []
        for asin, answer in answers.items():
            for entry in by_asin.get(asin, []):
                outcome = self._apply_one(entry, asin, answer['price'], answer['in_stock'], dry_run)
                counts[outcome] += 1
                if outcome == 'unchanged':
                    unchanged_ids.append(entry.id)
        if unchanged_ids and not dry_run:
            CurrentPrice.objects.filter(id__in=unchanged_ids).update(last_seen=timezone.now())
        return counts

    def _apply_one(self, entry, asin, new_price, new_in_stock, dry_run):
        """Apply one answer to one row; returns 'updated', 'unchanged', 'no_price' or 'failed'."""
        name = entry.product.name
        label = '[dry-run]' if dry_run else '[updated]'
        if new_price is None:
            self.stdout.write(f'  [no price] {name} - ASIN {asin}')
            if not dry_run and (entry.price is not None or entry.in_stock):
                entry.price, entry.in_stock = None, False
                if not self._save(entry, ['price', 'in_stock', 'last_seen']):
                    return 'failed'
            return 'no_price'
        if entry.price == new_price and entry.in_stock == new_in_stock:
            return 'unchanged'
        old = f'${entry.price:.2f}' if entry.price is not None else 'none'
        self.stdout.write(f'  {label} {name} - ${new_price:.2f} (was {old}), in_stock={new_in_stock}'
                          f'  [https://www.amazon.com/dp/{asin}]')
        if not dry_run:
            entry.price, entry.in_stock, entry.not_available = new_price, new_in_stock, False
            if not self._save(entry, ['price', 'in_stock', 'not_available', 'last_seen']):
                return 'failed'
        return 'updated'

    def _save(self, entry, update_fields):
        """Save one row; on a dropped database connection reconnect and retry once."""
        try:
            entry.save(update_fields=update_fields)
            return True
        except (OperationalError, InterfaceError) as exc:
            self.stderr.write(self.style.WARNING(f'  [db-retry] row {entry.id}: {exc}'))
            connection.close()
            time.sleep(2)
            try:
                entry.save(update_fields=update_fields)
                return True
            except (OperationalError, InterfaceError) as exc2:
                self.stderr.write(self.style.ERROR(f'  [db-error] row {entry.id}: {exc2}; skipped'))
                return False

    def _summary(self, counts, missing, dry_run):
        """Print the run summary (same layout as the Warhammer command)."""
        if missing:
            self.stdout.write(self.style.WARNING(f'  {len(missing)} ASIN(s) not returned by API: ' + ', '.join(missing)))
        style = self.style.ERROR if counts['failed'] else self.style.SUCCESS
        self.stdout.write(style(
            f'\nDone{" (DRY RUN - no changes saved)" if dry_run else ""}. '
            f'Updated: {counts["updated"]}  |  Unchanged: {counts["unchanged"]}  |  '
            f'No price: {counts["no_price"]}  |  Missing from API: {len(missing)}  |  Failed: {counts["failed"]}'))
