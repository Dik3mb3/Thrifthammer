"""
Tests for the Frontline Gaming scraper (scrapers/retailers/frontline_gaming.py) and its command.

No network: every store answer comes from a fake ``http``. Run with
    python manage.py test scrapers.tests_frontline --settings=thrifthammer.test_settings
"""

import json
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase

from prices.models import CurrentPrice
from products.models import Category, Product, Retailer
from scrapers.models import ScrapeJob
from scrapers.retailers import gundam_feed
from scrapers.retailers.frontline_gaming import FrontlineGamingScraper

BASE = 'https://store.frontlinegaming.org'
PAGE_1 = f'{BASE}/products.json?limit=250&page=1'


def variant(price='20.00', available=True):
    """One Shopify variant."""
    return {'price': price, 'available': available}


def catalogue(**products):
    """A catalogue page listing {handle: [variants]}."""
    body = {'products': [{'handle': handle, 'variants': variants} for handle, variants in products.items()]}
    return 200, json.dumps(body).encode('utf-8'), None


def wire(scraper, answer, robots=(404, b'', None)):
    """Plug a fake http into a scraper; every store call is recorded in scraper.calls."""
    scraper.calls = []

    def fake_http(method, url, json_body=None, headers=None):
        if url.endswith('/robots.txt'):
            return robots
        scraper.calls.append(url)
        return answer(url)
    scraper.http = fake_http
    return scraper


class LinkAndVariantTests(SimpleTestCase):
    """Reading stored links and variant lists."""

    def test_handle_is_read_from_the_stored_link(self):
        """Only https://store.frontlinegaming.org/products/<handle> links give a handle."""
        key = FrontlineGamingScraper().key_from_url
        self.assertEqual(key(f'{BASE}/products/Kit-A'), 'kit-a')
        self.assertIsNone(key(f'{BASE}/collections/all'))
        self.assertIsNone(key('https://other.example/products/kit-a'))
        self.assertIsNone(key(''))

    def test_variants_must_agree_on_the_price(self):
        """One price across variants is used; differing or missing prices give nothing."""
        item = FrontlineGamingScraper._feed_item
        both = item([variant(available=False), variant()])
        self.assertEqual((both.price, both.in_stock), (Decimal('20.00'), True))
        self.assertEqual(item([variant('2550', False)], cents=True).price, Decimal('25.50'))
        self.assertIsNone(item([variant(), variant('30.00')]))
        self.assertIsNone(item([{'price': '20.00'}]))
        self.assertIsNone(item([]))


class RunTests(TestCase):
    """A whole run against a fake store: rows refreshed, links kept, risky answers left alone."""

    def setUp(self):
        """One retailer, five products with a row each (20.00, in stock), and no real sleeping."""
        patcher = mock.patch.object(gundam_feed.time, 'sleep')
        patcher.start()
        self.addCleanup(patcher.stop)
        retailer = Retailer.objects.create(name='Frontline Gaming', slug='frontline-gaming', website=BASE)
        category = Category.objects.create(name='Cat', slug='cat')
        self.rows = {}
        for handle in ('up', 'out', 'odd', 'gone', 'unlisted'):
            product = Product.objects.create(name=f'Kit {handle}', slug=f'kit-{handle}', gw_sku=f'F-{handle}',
                                             category=category, msrp=Decimal('25.00'))
            self.rows[handle] = CurrentPrice.objects.create(
                product=product, retailer=retailer, price=Decimal('20.00'), in_stock=True,
                url=f'{BASE}/products/{handle}')

    def store(self, url):
        """The fake store: one catalogue page with three of our products."""
        if url == PAGE_1:
            return catalogue(up=[variant('22.00')], out=[variant(available=False)], odd=[variant('3.00')])
        if url == f'{BASE}/products/unlisted.js':
            return 200, json.dumps({'variants': [variant(2100, True)]}).encode('utf-8'), None
        if url == f'{BASE}/products/gone.js':
            return 404, b'', None
        return catalogue()

    def fresh(self, handle):
        """Reload one row."""
        return CurrentPrice.objects.get(id=self.rows[handle].id)

    def test_run_refreshes_rows_and_keeps_links(self):
        """Listed rows follow the catalogue, unlisted rows their own address, links never change."""
        result = wire(FrontlineGamingScraper(), self.store).run()
        self.assertEqual(result.status, 'success', result.reason)
        self.assertEqual(self.fresh('up').price, Decimal('22.00'))
        self.assertFalse(self.fresh('out').in_stock)
        self.assertEqual(self.fresh('unlisted').price, Decimal('21.00'))
        self.assertEqual((self.fresh('gone').price, self.fresh('gone').in_stock), (None, False))
        for handle in self.rows:
            self.assertEqual(self.fresh(handle).url, f'{BASE}/products/{handle}')

    def test_price_far_from_msrp_is_left_alone(self):
        """A price under 40% of MSRP is reported and not written."""
        scraper = wire(FrontlineGamingScraper(), self.store)
        scraper.run()
        self.assertEqual(self.fresh('odd').price, Decimal('20.00'))
        self.assertIn('[odd-price]', '\n'.join(scraper.notes))

    def test_a_price_we_already_hold_does_not_block_stock(self):
        """Far from MSRP but equal to the stored price: the stock still follows the store."""
        CurrentPrice.objects.filter(id=self.rows['odd'].id).update(price=Decimal('3.00'))

        def store(url):
            if url == PAGE_1:
                return catalogue(up=[variant('22.00')], out=[variant()], odd=[variant('3.00', False)])
            return self.store(url)
        wire(FrontlineGamingScraper(), store).run()
        self.assertEqual((self.fresh('odd').price, self.fresh('odd').in_stock), (Decimal('3.00'), False))

    def test_dry_run_writes_nothing(self):
        """A dry run reports changes but saves no row and no ScrapeJob."""
        result = wire(FrontlineGamingScraper(), self.store).run(dry_run=True)
        self.assertGreaterEqual(result.updated, 1)
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))
        self.assertEqual(ScrapeJob.objects.count(), 0)

    def test_blocked_store_changes_nothing(self):
        """HTTP 403 stops the run and fails the job without touching any row."""
        result = wire(FrontlineGamingScraper(), lambda url: (403, b'', None)).run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))

    def test_robots_disallow_stops_the_run(self):
        """A path robots.txt forbids is never requested."""
        robots = (200, b'User-agent: *\nDisallow: /products\n', None)
        scraper = wire(FrontlineGamingScraper(), self.store, robots=robots)
        self.assertEqual(scraper.run().status, 'failed')
        self.assertEqual(scraper.calls, [])

    def test_command_fails_when_the_store_blocks(self):
        """The command raises, so a scheduled run shows as failed."""
        def fake_http(scraper, method, url, json_body=None, headers=None):
            return (404, b'', None) if url.endswith('/robots.txt') else (403, b'', None)
        with mock.patch.object(FrontlineGamingScraper, 'http', fake_http), self.assertRaises(CommandError):
            call_command('update_frontline_prices', stdout=StringIO(), stderr=StringIO())
