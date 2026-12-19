"""
Tests for the scheduled Firestorm Games price refresh. No real request is made:
the scraper's HTTP method is replaced with a table of canned pages.
"""

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from prices.models import CurrentPrice
from products.list_cache import GENERATION_KEY
from products.models import Category, Product, Retailer
from scrapers.models import ScrapeJob
from scrapers.retailers.firestorm_games import BASE_URL, FirestormGamesScraper

AFF = '?aff=6a4ab07d1c6f9'
HANDLE = 'space-marines:-intercessors'
ROBOTS = b'User-agent: *\nAllow: /\n'


def page(handle=HANDLE, price='Our Price: \u00a334.00', buy=True):
    """A product page as the shop serves it, with the parts the scraper reads."""
    button = '<a class="btnAddToBasket">ADD TO CART</a>' if buy else '<span>Out of stock</span>'
    return (f'<html><head><title>Intercessors</title><link rel="canonical" href="{BASE_URL}/{handle}"></head>'
            f'<body><h3 class="price orange">{price}</h3>{button}</body></html>').encode('utf-8')


class FirestormRefreshTest(TestCase):
    """What a run changes, what it leaves alone and when it stops."""

    @classmethod
    def setUpTestData(cls):
        """One priced Firestorm row whose stored link carries the affiliate tag."""
        shop, _ = Retailer.objects.get_or_create(
            slug='firestorm-games',
            defaults={'name': 'Firestorm Games', 'website': BASE_URL, 'is_uk': True},
        )
        category = Category.objects.create(slug='warhammer-40000', name='Warhammer 40,000')
        product = Product.objects.create(
            name='Intercessors', slug='intercessors', category=category, msrp_gbp=40,
        )
        cls.row = CurrentPrice.objects.create(
            product=product, retailer=shop, price=30, in_stock=True, url=f'{BASE_URL}/{HANDLE}{AFF}',
        )

    def _run(self, status, body):
        """Run the scraper against one canned answer; return (result, addresses requested)."""
        scraper = FirestormGamesScraper()
        scraper.delay_range = scraper.retry_pause = (0, 0)
        asked = []

        def http(method, url, json_body=None, headers=None):
            asked.append(url)
            return (200, ROBOTS, None) if url.endswith('/robots.txt') else (status, body, None)

        scraper.http = http
        result = scraper.run()
        self.row.refresh_from_db()
        return result, asked

    def assert_unchanged(self):
        """The row still has its first price, stock and link."""
        self.assertEqual((self.row.price, self.row.in_stock), (Decimal('30'), True))
        self.assertEqual(self.row.url, f'{BASE_URL}/{HANDLE}{AFF}')

    def test_price_and_stock_are_refreshed_and_the_link_is_kept(self):
        """The new price is saved, the affiliate link stays, and the request leaves the tag off."""
        result, asked = self._run(200, page(buy=False))

        self.assertEqual(result.status, 'success')
        self.assertEqual((self.row.price, self.row.in_stock), (Decimal('34.00'), False))
        self.assertEqual(self.row.url, f'{BASE_URL}/{HANDLE}{AFF}')
        self.assertEqual(asked[-1], f'{BASE_URL}/{HANDLE}')

    def test_another_products_page_or_another_currency_changes_nothing(self):
        """Neither a different address nor a dollar price is saved or blanked."""
        for body in (page(handle='something-else'), page(price='Our Price: $45.00')):
            self._run(200, body)
            self.assert_unchanged()

    def test_a_refusal_or_a_bot_check_stops_the_run(self):
        """A 403, a 429 or a challenge page marks the run failed and keeps the price."""
        challenge = b'<html><head><title>Just a moment...</title></head></html>'
        for status, body in ((403, b''), (200, challenge)):
            result, _ = self._run(status, body)
            self.assertEqual(result.status, 'failed')
            self.assert_unchanged()

    def test_only_one_part_addresses_on_the_shops_own_host_are_read(self):
        """The handle ignores the query; other hosts and deeper paths are refused."""
        scraper = FirestormGamesScraper()
        self.assertEqual(scraper.key_from_url(f'{BASE_URL}/{HANDLE}{AFF}'), HANDLE)
        self.assertIsNone(scraper.key_from_url(f'https://example.com/{HANDLE}'))
        self.assertIsNone(scraper.key_from_url(f'{BASE_URL}/a/b'))


def make_row(number, handle):
    """A Firestorm row for a new product, seen ``number`` days after the first one."""
    shop, _ = Retailer.objects.get_or_create(
        slug='firestorm-games', defaults={'name': 'Firestorm Games', 'website': BASE_URL, 'is_uk': True},
    )
    category, _ = Category.objects.get_or_create(slug='warhammer-40000', defaults={'name': 'Warhammer 40,000'})
    product = Product.objects.create(name=handle, slug=f'kit-{number}', category=category, msrp_gbp=40)
    row = CurrentPrice.objects.create(product=product, retailer=shop, price=30, url=f'{BASE_URL}/{handle}{AFF}')
    CurrentPrice.objects.filter(pk=row.pk).update(last_seen=timezone.now() - timedelta(days=10 - number))
    return row


@mock.patch('scrapers.chunked_command.time.sleep')
@mock.patch('scrapers.retailers.gundam_feed.time.sleep')
class FirestormWholeRunTest(TestCase):
    """The scheduled command goes through every page unless the shop blocks it."""

    def setUp(self):
        """Two rows, the first one stalest, so it is read first."""
        self.first, self.second = make_row(1, 'first-kit'), make_row(2, 'second-kit')
        self.asked = []

    def _command(self, first_answer):
        """Run the command one page per chunk; the second page is always a good one."""
        def http(scraper, method, url, json_body=None, headers=None):
            self.asked.append(url)
            if url.endswith('/robots.txt'):
                return 200, ROBOTS, None
            return first_answer if url.endswith('first-kit') else (200, page('second-kit'), None)

        with mock.patch.object(FirestormGamesScraper, 'http', http), self.assertRaises(CommandError):
            call_command('update_firestorm_prices', chunk=1, verbosity=0, stdout=mock.Mock(), stderr=mock.Mock())
        self.second.refresh_from_db()

    def test_a_problem_that_is_not_a_block_does_not_end_the_run(self, *sleeps):
        """An untrusted page fails its own chunk; the next product is still refreshed."""
        self._command((200, page('some-other-kit'), None))
        self.assertEqual(self.second.price, Decimal('34.00'))

    def test_a_block_ends_the_run_at_once_and_emails_the_owner(self, *sleeps):
        """After a 403 no further product page is requested, and one email says it was blocked."""
        self._command((403, b'', None))
        self.assertEqual(self.second.price, Decimal('30'))
        self.assertNotIn(f'{BASE_URL}/second-kit', self.asked)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('BLOCKED', mail.outbox[0].body)
        self.assertIn('FIRESTORM_PAGE_DELAY', mail.outbox[0].body)


@mock.patch('scrapers.chunked_command.time.sleep')
@mock.patch('scrapers.retailers.gundam_feed.time.sleep')
class FirestormCrashTest(TestCase):
    """A crash part way through is carried on from, not the end of the run."""

    def setUp(self):
        """One row to refresh."""
        self.row = make_row(1, 'first-kit')

    def _command(self, crashes):
        """Run the command with the first ``crashes`` chunks blowing up."""
        real_run, seen = FirestormGamesScraper.run, []

        def run(scraper, **options):
            seen.append(1)
            if len(seen) <= crashes:
                ScrapeJob.objects.create(retailer=self.row.retailer, status='running', started_at=timezone.now())
                raise ValueError('lost the cache')
            return real_run(scraper, **options)

        def http(scraper, method, url, json_body=None, headers=None):
            return 200, ROBOTS if url.endswith('/robots.txt') else page('first-kit'), None

        with mock.patch.object(FirestormGamesScraper, 'run', run), mock.patch.object(FirestormGamesScraper, 'http', http):
            call_command('update_firestorm_prices', verbosity=0, stdout=mock.Mock(), stderr=mock.Mock())
        self.row.refresh_from_db()

    def test_one_crash_is_carried_on_from(self, *sleeps):
        """The row is read on the next try and the crashed batch is recorded as failed."""
        self._command(crashes=1)
        self.assertEqual(self.row.price, Decimal('34.00'))
        self.assertEqual(ScrapeJob.objects.filter(status='running').count(), 0)
        self.assertEqual(mail.outbox, [])

    def test_crashing_every_time_ends_the_run_and_emails_the_owner(self, *sleeps):
        """It gives up after a few tries instead of looping."""
        with self.assertRaises(CommandError):
            self._command(crashes=99)
        self.assertIn('crashed', mail.outbox[0].body)


class ListGenerationTest(TestCase):
    """Saving a price never fails because the page-cache counter has been thrown out."""

    def test_missing_counter_is_restarted_and_then_counts_on(self):
        """The counter comes back higher than any old number and moves on with each save."""
        cache.delete(GENERATION_KEY)
        with mock.patch.object(cache, 'incr', side_effect=ValueError('gone')):
            row = make_row(1, 'first-kit')
        first = cache.get(GENERATION_KEY)
        self.assertGreater(first, 1_000_000)
        row.price = 31
        row.save()
        self.assertGreater(cache.get(GENERATION_KEY), first)


class CheckPriceRunTest(TestCase):
    """The weekly check emails the owner only when something went wrong."""

    def setUp(self):
        """One row that has just been refreshed."""
        self.row = make_row(10, 'fresh-kit')

    def _check(self):
        """Run the check for the Firestorm runs."""
        call_command('check_price_run', 'firestorm-games', stdout=mock.Mock())

    def _job(self, status, errors=''):
        """A finished run."""
        return ScrapeJob.objects.create(
            retailer=self.row.retailer, status=status, errors=errors, started_at=timezone.now(),
        )

    def test_a_good_run_sends_nothing(self):
        """A successful run that refreshed the rows is quiet."""
        self._job('success')
        self._check()
        self.assertEqual(mail.outbox, [])

    def test_a_blocked_run_is_emailed_with_the_reason(self):
        """The email carries the block line and how to slow the run down."""
        self._job('failed', 'ABORTED: page answered HTTP 429 (blocked); nothing was changed')
        with self.assertRaises(CommandError):
            self._check()
        self.assertIn('HTTP 429 (blocked)', mail.outbox[0].body)
        self.assertIn('FIRESTORM_PAGE_DELAY', mail.outbox[0].body)

    def test_a_run_that_never_started_is_emailed(self):
        """No job at all is a problem too."""
        with self.assertRaises(CommandError):
            self._check()
        self.assertIn('No run started', mail.outbox[0].body)
