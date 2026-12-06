"""
Management command: update_gundam_ebay_prices

The scheduled eBay price refresh for Gundam: the Gundam counterpart of the
Warhammer command (products/management/commands/update_ebay_prices.py), run on
its own schedule, separately from every other category.

Same process as Warhammer: every run searches eBay again for every active
Gundam kit (official Browse API) and stores the listing the matcher picks.
  * Found: price (item + real shipping), the listing link with our eBay
    Partner Network parameters, in stock.
  * Not found: the row is emptied (no price, no link, not available), exactly
    like Warhammer, so a sold or ended listing never stays on the site.
  * A row with manual_url_override=True is never touched.
  * --shard K/N covers one slice of the kits (product id % N), like Warhammer.

The matching itself is the Gundam matcher already used to add every Gundam
eBay link (find_gundam_ebay_prices: kit-number search, sibling and negative
keywords, US first and worldwide by a 25% margin). This command imports it and
changes nothing in it. Sibling words are computed over the whole active Gundam
catalogue, so every kit is compared with all of its same-number siblings.

Guards added for Gundam (they make the run stop, they never change a row):
  * No EBAY_AFFILIATE_CAMPAIGN_ID: a real run refuses to start, so a link is
    never written without our affiliate parameters.
  * eBay answers "too many requests" (daily quota used up) anywhere while a kit
    is checked: the run stops at once and that kit and every later one keep
    their current row. A failed shipping look-up therefore never empties a row
    because of the quota.
  * --max-calls N: stop cleanly before using more than N eBay calls, so this
    job cannot eat the quota the Warhammer jobs need.

Usage:
    python manage.py update_gundam_ebay_prices --dry-run --limit 10
    python manage.py update_gundam_ebay_prices --shard 1/2 --max-calls 3000
    python manage.py update_gundam_ebay_prices --product 858 --dry-run
"""

import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from gundam.management.commands.find_gundam_ebay_prices import (
    _CALL_DELAY, _MAX_CANDIDATES, _add_epn_params, _build_term_sets, _pooled_winner, _safe,
    _search_outside_us,
)
from gundam.models import CurrentPrice, Product
from products.ebay_api_client import EbayAPIError, EbayBrowseAPI
from products.ebay_sharding import parse_shard_option, shard_products
from products.management.commands.update_ebay_prices import _with_db_retry
from products.models import Retailer

# eBay error text meaning the daily quota is used up. The message repeats the search words,
# so bare numbers are not used (a kit number like BB401 would match them).
_QUOTA_MARKERS = ('(http 429)', 'too many requests', 'exceeded', 'daily call limit')
# eBay error text meaning our credentials were refused.
_AUTH_MARKERS = ('(http 401)', 'invalid application', 'invalid access token')
# Most eBay calls one kit can take: two searches plus shipping look-ups in both pools.
_MAX_CALLS_PER_KIT = 8


class _StopRun(Exception):
    """eBay refused us (quota or credentials): stop the whole run, change nothing more."""


class Command(BaseCommand):
    """Refresh Gundam eBay prices: search every kit again and store the matcher's pick."""

    help = 'Scheduled Gundam eBay refresh (same process as the Warhammer eBay job, Gundam table only).'

    def add_arguments(self, parser):
        """Register command-line arguments."""
        parser.add_argument('--dry-run', action='store_true', help='Search eBay, save nothing.')
        parser.add_argument('--product', type=int, default=None, metavar='ID', help='Only this Gundam product id.')
        parser.add_argument('--batch-tag', default=None, metavar='TAG', help='Only kits with this batch_tag.')
        parser.add_argument('--limit', type=int, default=None, metavar='N', help='Check at most N kits.')
        parser.add_argument('--shard', default=None, metavar='K/N', help='Only slice K of N (product id %% N).')
        parser.add_argument('--max-calls', type=int, default=None, metavar='N',
                            help='Stop before this run uses more than N eBay calls.')

    def handle(self, *args, **options):
        """Entry point."""
        dry_run = options['dry_run']
        campaign_id = getattr(settings, 'EBAY_AFFILIATE_CAMPAIGN_ID', '')
        if not campaign_id and not dry_run:
            raise CommandError('EBAY_AFFILIATE_CAMPAIGN_ID is not set; refusing to write eBay links '
                               'without our affiliate parameters. Nothing was changed.')
        try:
            retailer = Retailer.objects.get(slug='ebay')
        except Retailer.DoesNotExist:
            raise CommandError('Retailer with slug "ebay" not found.')
        terms = _build_term_sets(list(Product.objects.filter(is_active=True).order_by('id')))
        kits = self._kits(options)
        rows = {cp.product_id: cp for cp in CurrentPrice.objects.filter(retailer=retailer, product__in=kits)}
        client = self._client()
        self.stdout.write(f'{"DRY RUN - nothing will be saved. " if dry_run else ""}Checking {len(kits)} Gundam kits.')
        counts, stop_reason = self._run(kits, terms, rows, client, retailer, campaign_id, options)
        self._summary(counts, client, stop_reason, len(kits), dry_run)
        if stop_reason:
            raise CommandError(stop_reason)

    def _kits(self, options):
        """The active kits this run covers (filters, then the shard, then the limit), in id order."""
        qs = Product.objects.filter(is_active=True).order_by('id')
        if options['product']:
            qs = qs.filter(id=options['product'])
        elif options['batch_tag']:
            qs = qs.filter(batch_tag=options['batch_tag'])
        shard = parse_shard_option(options['shard'])
        kits = list(qs)
        if shard:
            kits, summary = shard_products(qs, shard)
            kits = list(kits)
            self.stdout.write(summary)
        return kits[:options['limit']] if options['limit'] else kits

    def _client(self):
        """The shared eBay client, with a note of every "too many requests" answer it receives."""
        try:
            client = EbayBrowseAPI()
        except ValueError as exc:
            raise CommandError(str(exc))
        client.quota_hit = False

        def watch(response, *args, **kwargs):
            if response.status_code == 429:
                client.quota_hit = True
        client.session.hooks['response'].append(watch)
        return client

    def _run(self, kits, terms, rows, client, retailer, campaign_id, options):
        """Check every kit; returns (counts, reason the run stopped early or '')."""
        counts = {'updated': 0, 'not_found': 0, 'errors': 0, 'manual': 0, 'unchanged_left': 0}
        max_calls = options['max_calls']
        for index, kit in enumerate(kits, 1):
            row = rows.get(kit.id)
            if row is not None and row.manual_url_override:
                counts['manual'] += 1
                continue
            if max_calls is not None and client.api_calls_made + _MAX_CALLS_PER_KIT > max_calls:
                counts['unchanged_left'] = len(kits) - index + 1
                self.stdout.write(self.style.WARNING(f'Call budget of {max_calls} reached; stopping.'))
                return counts, ''
            if index > 1:
                time.sleep(_CALL_DELAY)
            try:
                winner = self._match(kit, terms.get(kit.pk), client)
            except _StopRun as exc:
                counts['unchanged_left'] = len(kits) - index + 1
                return counts, f'{exc}; kit "{_safe(kit.name)}" and the {len(kits) - index} after it were left unchanged'
            except (EbayAPIError, RuntimeError) as exc:
                self.stdout.write(self.style.ERROR(f'[{index}] {_safe(kit.name)}: eBay error, row left unchanged: {exc}'))
                counts['errors'] += 1
                continue
            outcome = self._save(kit, winner, retailer, campaign_id, options['dry_run'], index)
            counts[outcome] += 1
        return counts, ''

    def _match(self, kit, kit_terms, client):
        """The matcher's pick for one kit (None = no match). Raises _StopRun on quota or credential errors."""
        if not kit_terms:
            return None
        client.quota_hit = False
        try:
            items = client.search_items(kit_terms['query'], max_results=_MAX_CANDIDATES)
            time.sleep(_CALL_DELAY)
            abroad = _search_outside_us(client, kit_terms['query'])
            winner = _pooled_winner(client, kit, kit_terms, items, abroad)
        except (EbayAPIError, RuntimeError) as exc:
            _raise_if_fatal(str(exc))
            raise
        if client.quota_hit:
            raise _StopRun('eBay answered "too many requests" (daily quota used up)')
        return winner

    def _save(self, kit, winner, retailer, campaign_id, dry_run, index):
        """Store the pick, or empty the row when nothing matched (Warhammer rule). Returns the outcome."""
        if winner is None:
            self.stdout.write(f'[{index}] {_safe(kit.name)}: not found on eBay')
            defaults = {'price': None, 'url': '', 'in_stock': False, 'not_available': True, 'currency': 'USD'}
            outcome = 'not_found'
        else:
            url = _add_epn_params(winner['url'], campaign_id)
            where = '' if winner.get('pool') != 'worldwide' else f' [from {winner.get("ships_from") or "?"}]'
            self.stdout.write(f'[{index}] {_safe(kit.name)}: ${winner["total_cost"]:.2f}{where} '
                              f'{_safe(winner["title"])[:70]}')
            defaults = {'price': winner['total_cost'], 'url': url, 'in_stock': True, 'not_available': False,
                        'currency': 'USD'}
            outcome = 'updated'
        if dry_run:
            return outcome
        _, ok = _with_db_retry(
            lambda: CurrentPrice.objects.update_or_create(product=kit, retailer=retailer, defaults=defaults),
            self.stderr, self.style)
        return outcome if ok else 'errors'

    def _summary(self, counts, client, stop_reason, total, dry_run):
        """Print the run summary (same layout as the Warhammer command)."""
        self.stdout.write('\n' + '=' * 50)
        self.stdout.write(f'  Kits in this run   : {total}')
        self.stdout.write(self.style.SUCCESS(f'  Prices updated     : {counts["updated"]}'))
        self.stdout.write(self.style.WARNING(f'  Not found on eBay  : {counts["not_found"]}'))
        if counts['manual']:
            self.stdout.write(f'  Manual override    : {counts["manual"]} (skipped)')
        if counts['errors']:
            self.stdout.write(self.style.ERROR(f'  Errors             : {counts["errors"]} (rows left unchanged)'))
        if counts['unchanged_left']:
            self.stdout.write(self.style.WARNING(f'  Not reached        : {counts["unchanged_left"]} (rows left unchanged)'))
        self.stdout.write(f'  API calls used     : {client.api_calls_made}')
        if stop_reason:
            self.stdout.write(self.style.ERROR(f'  STOPPED: {stop_reason}'))
        if dry_run:
            self.stdout.write(self.style.WARNING('  DRY RUN - no changes saved to database.'))
        self.stdout.write('=' * 50)


def _raise_if_fatal(message):
    """Turn a quota or credential error into _StopRun; leave any other error to the caller."""
    lowered = message.lower()
    if any(marker in lowered for marker in _QUOTA_MARKERS):
        raise _StopRun(f'eBay daily quota used up ({message[:200]})')
    if any(marker in lowered for marker in _AUTH_MARKERS):
        raise _StopRun(f'eBay refused our credentials ({message[:200]})')
