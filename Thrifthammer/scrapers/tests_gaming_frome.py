"""
Tests for the Gaming Frome scraper (scrapers/retailers/gaming_frome.py) and the
update_gaming_frome_prices command.

No network: every shop answer comes from a fake ``http``. Run with
    python manage.py test scrapers.tests_gaming_frome --settings=thrifthammer.test_settings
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
from scrapers.retailers import gaming_frome, gundam_feed
from scrapers.retailers.gaming_frome import GamingFromeScraper, stock_from_text

BASE = 'https://www.gamingfrome.co.uk'
CATEGORY = f'{BASE}/product-category/miniatures/'
PLAIN = [f'plain-{n}' for n in range(8)]                 # eight ordinary rows that never change (20.00, in stock)
NAMES = ['up', 'out', 'back', 'oddstock', 'noprice', 'dup', 'oddprice', 'lookup', 'gone', 'other', 'twin'] + PLAIN
IN_STOCK_LINE = '1 in stock (can be backordered)'


def card(slug, price='20.00', rrp='26.00', stock=IN_STOCK_LINE):
    """One product card as the shop prints it (price and RRP are optional)."""
    now = (f'<div class="gf__price-now">Our Price <span class="woocommerce-Price-amount amount">'
           f'<span class="woocommerce-Price-currencySymbol">&pound;</span>{price}</span></div>') if price else ''
    strike = (f'<div>RRP <span class="strikediag"><span class="woocommerce-Price-amount amount">'
              f'<span class="woocommerce-Price-currencySymbol">&pound;</span>{rrp}</span></span></div>') if rrp else ''
    return (f'<div class="brxe-block gf__product-card"><div class="gf__product-card_text-wrapper">'
            f'<a class="gf__product-card_title" href="{BASE}/product/{slug}/">{slug}</a>{now}{strike}</div>'
            f'<p class="stock">{stock}</p></div>')


def listing(cards, max_pages=2):
    """A category page holding these cards."""
    return (200, f'<html><div data-max-pages="{max_pages}">{"".join(cards)}</div></html>'.encode('utf-8'), None)


def product_page(slug, price='18.00', availability='https://schema.org/BackOrder', currency='GBP', url=None):
    """A product page with the JSON-LD Product block the shop prints."""
    data = {'@context': 'https://schema.org/', '@type': 'Product', 'name': slug, 'offers': [
        {'@type': 'Offer', 'price': price, 'priceCurrency': currency, 'availability': availability,
         'url': url or f'{BASE}/product/{slug}/'}]}
    return 200, f'<html><script type="application/ld+json">{json.dumps(data)}</script></html>'.encode('utf-8'), None


def wire(scraper, answer, robots=(404, b'', None)):
    """Plug a fake http into a scraper; every shop call is recorded in scraper.calls."""
    scraper.calls = []

    def fake_http(method, url, json_body=None, headers=None):
        if url.endswith('/robots.txt'):
            return robots
        scraper.calls.append(url)
        return answer(url)
    scraper.http = fake_http
    return scraper


class ParseTests(SimpleTestCase):
    """Stock wording, links and cards."""

    def setUp(self):
        """A scraper that never talks to the shop."""
        self.scraper = GamingFromeScraper()

    def test_stock_lines(self):
        """In stock, in stock (can be backordered) and back-order all count as in stock; out of stock does not."""
        for line in ('1 in stock', '12 in stock', '3 in stock (can be backordered)', 'Available on back-order',
                     '  available   on back-order '):
            self.assertIs(stock_from_text(line), True, line)
        self.assertIs(stock_from_text('Out of stock'), False)
        for line in ('', None, 'Coming soon', 'In stock soon', 'Out of stock now'):
            self.assertIsNone(stock_from_text(line), line)

    def test_slug_is_read_from_the_stored_link(self):
        """Only https://www.gamingfrome.co.uk/product/<slug>/ links give a slug."""
        key = self.scraper.key_from_url
        self.assertEqual(key(f'{BASE}/product/Space-Marine-Captain/'), 'space-marine-captain')
        self.assertEqual(key('https://gamingfrome.co.uk/product/a-b'), 'a-b')
        self.assertIsNone(key(f'{BASE}/product-category/miniatures/'))
        self.assertIsNone(key(f'{BASE}/product/a/b/'))
        self.assertIsNone(key(f'{BASE}/product/'))
        self.assertIsNone(key('https://other.example/product/kit/'))
        self.assertIsNone(key(''))

    def test_card_price_and_stock_are_read(self):
        """The Our Price figure and the stock line give the item; the RRP is only a sanity check."""
        slug, item, note = self.scraper._parse_card(self.parse_one(card('kit', price='23.60', rrp='29.50',
                                                                         stock='Available on back-order')))
        self.assertEqual((slug, item.price, item.in_stock, note), ('kit', Decimal('23.60'), True, ''))
        _, item, _ = self.scraper._parse_card(self.parse_one(card('kit', stock='Out of stock')))
        self.assertEqual((item.price, item.in_stock), (Decimal('20.00'), False))

    def test_unreadable_cards_are_left_out_and_reported(self):
        """No price, a price above the RRP and an unknown stock line each give no item and a note."""
        cases = {'[no-price]': card('kit', price=None), '[odd-price]': card('kit', price='30.00', rrp='26.00'),
                 '[odd-stock]': card('kit', stock='Coming soon')}
        for tag, html in cases.items():
            slug, item, note = self.scraper._parse_card(self.parse_one(html))
            self.assertEqual((slug, item), ('kit', None), tag)
            self.assertIn(tag, note)

    def test_a_dollar_card_is_not_read_as_pounds(self):
        """A price without the pound sign is refused."""
        html = card('kit').replace('&pound;', '$')
        self.assertIsNone(self.scraper._parse_card(self.parse_one(html))[1])

    def test_product_page_is_read_from_json_ld(self):
        """Price, GBP and availability (in stock, back-order, pre-order, out of stock) come from the Offer."""
        read = lambda **kw: self.scraper._parse_product_page('kit', product_page('kit', **kw)[1].decode())
        item = read(price='25.13')
        self.assertEqual((item.price, item.in_stock), (Decimal('25.13'), True))
        self.assertTrue(read(availability='https://schema.org/InStock').in_stock)
        self.assertTrue(read(availability='https://schema.org/PreOrder').in_stock)
        self.assertFalse(read(availability='https://schema.org/OutOfStock').in_stock)

    def test_untrustworthy_product_pages_are_refused(self):
        """Another page, dollars, an unknown availability and no data are reported and give no item."""
        read = lambda html: self.scraper._parse_product_page('kit', html)
        self.assertIsNone(read(product_page('kit', url=f'{BASE}/product/other/')[1].decode()))
        self.assertIsNone(read(product_page('kit', currency='USD')[1].decode()))
        self.assertIsNone(read(product_page('kit', availability='https://schema.org/Discontinued')[1].decode()))
        self.assertIsNone(read('<html>nothing</html>'))
        notes = '\n'.join(self.scraper.notes)
        self.assertIn('[other-page]', notes)
        self.assertIn('[unclear-page]', notes)

    @staticmethod
    def parse_one(html):
        """The first product-card tag of this HTML."""
        from bs4 import BeautifulSoup
        return BeautifulSoup(html, 'html.parser').select_one('div.gf__product-card')


class RunTests(TestCase):
    """A whole run against a fake shop: rows refreshed, links kept, risky answers left alone."""

    def setUp(self):
        """One UK retailer and a row (20.00, in stock, GW UK 25.00) for each name; no real sleeping."""
        patcher = mock.patch.object(gundam_feed.time, 'sleep')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.retailer = Retailer.objects.create(name='Gaming Frome', slug='gaming-frome', website=BASE, is_uk=True)
        self.category = Category.objects.create(name='Cat', slug='cat')
        self.rows = {}
        for name in NAMES:
            self.rows[name] = self.add_row(name, f'{BASE}/product/kit-{name}/')
        CurrentPrice.objects.filter(id=self.rows['back'].id).update(in_stock=False)

    def add_row(self, name, url):
        """A product and its Gaming Frome row (20.00, in stock)."""
        product = Product.objects.create(name=f'Kit {name}', slug=f'kit-{name}', gw_sku=f'K-{name}', category=self.category,
                                         msrp=Decimal('30.00'), msrp_gbp=Decimal('25.00'))
        return CurrentPrice.objects.create(product=product, retailer=self.retailer, price=Decimal('20.00'),
                                           currency='GBP', in_stock=True, url=url, listing_title=f'Title {name}')

    def shop(self, url):
        """The fake shop: two category pages and one product page per look-up row."""
        if url == CATEGORY:
            return listing([
                card('kit-up', price='22.50'), card('kit-out', stock='Out of stock'),
                card('kit-back', stock='Available on back-order'), card('kit-oddstock', stock='Coming soon'),
                card('kit-noprice', price=None), card('kit-dup', price='21.00'), card('kit-oddprice', price='3.00', rrp='4.00'),
                card('kit-twin', price='23.00'), *[card(f'kit-{slug}') for slug in PLAIN]])
        if url == f'{CATEGORY}page/2/':
            return listing([card('kit-dup', price='22.00')])
        if url.endswith('/kit-lookup/'):
            return product_page('kit-lookup', price='18.00')
        if url.endswith('/kit-gone/'):
            return 404, b'', None
        if url.endswith('/kit-other/'):
            return product_page('kit-other', url=f'{BASE}/product/somewhere-else/')
        raise AssertionError(f'unexpected request {url}')

    def fresh(self, name):
        """Reload one row."""
        return CurrentPrice.objects.get(id=self.rows[name].id)

    def test_run_refreshes_rows_and_keeps_links(self):
        """Price and stock follow the shop (back-order = in stock); links and titles never change."""
        result = wire(GamingFromeScraper(), self.shop).run()
        self.assertEqual(result.status, 'success', result.reason)
        expected = {'up': ('22.50', True), 'out': ('20.00', False), 'back': ('20.00', True), 'lookup': ('18.00', True)}
        for name, (price, in_stock) in expected.items():
            row = self.fresh(name)
            self.assertEqual((row.price, row.in_stock, row.not_available), (Decimal(price), in_stock, False), name)
        for name in NAMES:
            self.assertEqual(self.fresh(name).url, f'{BASE}/product/kit-{name}/')
            self.assertEqual(self.fresh(name).listing_title, f'Title {name}')
        self.assertEqual(ScrapeJob.objects.get().status, 'success')

    def test_risky_answers_leave_the_row_unchanged_and_are_not_looked_up(self):
        """Unknown stock, no price, two different answers, an odd price and another page's data change nothing."""
        scraper = wire(GamingFromeScraper(), self.shop)
        scraper.run()
        for name in ('oddstock', 'noprice', 'dup', 'oddprice', 'other'):
            row = self.fresh(name)
            self.assertEqual((row.price, row.in_stock), (Decimal('20.00'), True), name)
        notes = '\n'.join(scraper.notes)
        for tag in ('[odd-stock]', '[no-price]', '[listed-twice]', '[odd-price]', '[other-page]'):
            self.assertIn(tag, notes)
        looked_up = [url for url in scraper.calls if '/product/' in url]
        self.assertEqual(sorted(looked_up), [f'{BASE}/product/kit-gone/', f'{BASE}/product/kit-lookup/',
                                             f'{BASE}/product/kit-other/'])

    def test_removed_product_is_blanked_through_the_guard(self):
        """A 404 product page blanks that row; no other row is blanked."""
        wire(GamingFromeScraper(), self.shop).run()
        gone = self.fresh('gone')
        self.assertEqual((gone.price, gone.in_stock), (None, False))
        self.assertEqual(CurrentPrice.objects.filter(price__isnull=True).count(), 1)

    def test_dual_kits_share_one_listing(self):
        """Two products linked to one shop page get the same price and cost no extra request."""
        twin = self.add_row('twin2', f'{BASE}/product/kit-twin/')
        scraper = wire(GamingFromeScraper(), self.shop)
        scraper.run()
        self.assertEqual(self.fresh('twin').price, Decimal('23.00'))
        self.assertEqual(CurrentPrice.objects.get(id=twin.id).price, Decimal('23.00'))
        self.assertEqual(len([url for url in scraper.calls if 'kit-twin' in url]), 0)

    def test_dry_run_writes_nothing(self):
        """A dry run reports changes but saves no row and no ScrapeJob; samples are in pounds."""
        result = wire(GamingFromeScraper(), self.shop).run(dry_run=True)
        self.assertGreaterEqual(result.updated, 3)
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))
        self.assertFalse(self.fresh('back').in_stock)
        self.assertEqual(ScrapeJob.objects.count(), 0)
        self.assertTrue(all('£' in line for line in result.samples))
        found = [line for line in result.lookups if 'found on its own page' in line]
        self.assertTrue(found)
        self.assertTrue(all('£' in line and '$' not in line for line in found))

    def test_blocked_shop_changes_nothing(self):
        """HTTP 403 on the first page stops the run and fails the job without touching any row."""
        before = {name: self.fresh(name).price for name in NAMES}
        result = wire(GamingFromeScraper(), lambda url: (403, b'', None)).run()
        self.assertEqual(result.status, 'failed')
        for name in NAMES:
            self.assertEqual(self.fresh(name).price, before[name], name)
        self.assertIn('(blocked)', ScrapeJob.objects.get().errors)

    def test_block_part_way_keeps_the_pages_already_read(self):
        """A 403 on category page 2 saves page 1, skips the look-ups and fails the job as BLOCKED."""
        def answer(url):
            return (403, b'', None) if url.endswith('page/2/') else self.shop(url)
        scraper = wire(GamingFromeScraper(), answer)
        result = scraper.run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(self.fresh('up').price, Decimal('22.50'))
        self.assertTrue(self.fresh('back').in_stock)
        self.assertEqual(self.fresh('lookup').price, Decimal('20.00'))           # no look-ups after a block
        self.assertFalse([url for url in scraper.calls if '/product/' in url])
        job = ScrapeJob.objects.get()
        self.assertEqual(job.status, 'failed')
        self.assertIn('BLOCKED', job.errors)

    def test_a_server_error_part_way_is_kept_and_fails_the_run(self):
        """Three 500s on page 2 end the reading early: page 1 is saved and the run is marked failed."""
        def answer(url):
            return (500, b'', None) if url.endswith('page/2/') else self.shop(url)
        result = wire(GamingFromeScraper(), answer).run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(self.fresh('up').price, Decimal('22.50'))

    def test_a_shop_that_shows_too_few_of_our_rows_changes_nothing(self):
        """If the category pages hold under half of our rows the pages probably changed: nothing is written."""
        result = wire(GamingFromeScraper(), lambda url: listing([card('kit-up', price='22.50')], max_pages=1)).run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))

    def test_a_price_far_from_our_gw_price_is_refused(self):
        """Against msrp_gbp when there is one (3.00 against 25.00 is under 40 percent)."""
        scraper = wire(GamingFromeScraper(), self.shop)
        scraper.run()
        self.assertIn('against GW UK £25.00', '\n'.join(scraper.notes))

    def test_quick_test_mode_reads_only_the_pages_asked_for(self):
        """--pages 1: one category page, no look-ups, and the run is reported as failed."""
        scraper = wire(GamingFromeScraper(max_pages=1), self.shop)
        result = scraper.run()
        self.assertEqual(result.status, 'failed')
        self.assertIn('test run', result.reason)
        self.assertEqual(scraper.calls, [CATEGORY])
        self.assertEqual(self.fresh('up').price, Decimal('22.50'))

    def test_robots_disallow_stops_the_run(self):
        """A path robots.txt forbids is never requested."""
        robots = (200, b'User-agent: *\nDisallow: /product-category/\n', None)
        scraper = wire(GamingFromeScraper(), self.shop, robots=robots)
        self.assertEqual(scraper.run().status, 'failed')
        self.assertEqual(scraper.calls, [])

    def test_a_full_run_fits_in_under_three_hours(self):
        """138 category pages plus the most look-ups, 10-14 s apart plus a 3 s answer, take under 3 hours."""
        scraper = GamingFromeScraper()
        seconds_per_request = sum(scraper.delay_range) / 2 + 3.0
        self.assertLess((138 + gaming_frome.MAX_LOOKUPS) * seconds_per_request, 3 * 3600)


class CommandTests(TestCase):
    """The command prints the numbers and fails when the run did not complete cleanly."""

    def setUp(self):
        """One retailer, two rows (20.00, in stock); no real sleeping."""
        patcher = mock.patch.object(gundam_feed.time, 'sleep')
        patcher.start()
        self.addCleanup(patcher.stop)
        retailer = Retailer.objects.create(name='Gaming Frome', slug='gaming-frome', website=BASE, is_uk=True)
        category = Category.objects.create(name='Cat', slug='cat')
        self.rows = []
        for name in ('a', 'b'):
            product = Product.objects.create(name=f'Kit {name}', slug=f'kit-{name}', gw_sku=f'K-{name}', category=category,
                                             msrp=Decimal('30.00'), msrp_gbp=Decimal('25.00'))
            self.rows.append(CurrentPrice.objects.create(product=product, retailer=retailer, price=Decimal('20.00'),
                                                         currency='GBP', in_stock=True, url=f'{BASE}/product/kit-{name}/'))

    def run_command(self, answer, *args):
        """Run the command with a fake shop; returns (stdout text, exception or None)."""
        out = StringIO()

        def fake_http(scraper, method, url, json_body=None, headers=None):
            return (404, b'', None) if url.endswith('/robots.txt') else answer(url)
        with mock.patch.object(GamingFromeScraper, 'http', fake_http):
            try:
                call_command('update_gaming_frome_prices', *args, stdout=out, stderr=StringIO())
            except CommandError as exc:
                return out.getvalue(), exc
        return out.getvalue(), None

    @staticmethod
    def answer(url):
        """A shop of two category pages; both products are on the first, at 22.00 and in stock."""
        page = listing([card('kit-a', price='22.00'), card('kit-b', price='22.00')], max_pages=2)
        return page if url.endswith('/miniatures/') else listing([], max_pages=2)

    def prices(self):
        """The two row prices, in order."""
        return [CurrentPrice.objects.get(id=row.id).price for row in self.rows]

    def test_dry_run_reports_and_writes_nothing(self):
        """The summary shows the would-update count and every price stays."""
        text, error = self.run_command(self.answer, '--dry-run')
        self.assertIsNone(error)
        self.assertIn('would update 2', text)
        self.assertEqual(self.prices(), [Decimal('20.00')] * 2)

    def test_real_run_updates_the_rows(self):
        """A normal run refreshes every row and exits cleanly."""
        text, error = self.run_command(self.answer)
        self.assertIsNone(error)
        self.assertIn('gaming-frome: success', text)
        self.assertEqual(self.prices(), [Decimal('22.00')] * 2)

    def test_blocked_shop_exits_with_an_error(self):
        """A blocked shop makes the command raise, so the scheduled run shows as failed."""
        _, error = self.run_command(lambda url: (403, b'', None))
        self.assertIsNotNone(error)

    def test_pages_option_is_a_quick_test_that_ends_as_failed(self):
        """--pages 1 reads one page and exits with an error (it was not a full run)."""
        _, error = self.run_command(self.answer, '--dry-run', '--pages', '1')
        self.assertIsNotNone(error)


class ReportCurrencySignTests(SimpleTestCase):
    """Report lines use $ for US stores and £ for UK stores."""

    def test_lookup_line_uses_the_stores_own_sign(self):
        """The base scraper (US) prints $; a UK scraper prints £ and never a dollar sign."""
        item = gundam_feed.FeedItem(price=Decimal('12.50'), in_stock=True)
        us_line = gundam_feed.GundamFeedScraper()._describe_lookup('kit', [], item)
        uk_line = GamingFromeScraper()._describe_lookup('kit', [], item)
        self.assertIn('$12.50', us_line)
        self.assertIn('£12.50', uk_line)
        self.assertNotIn('$', uk_line)

    def test_change_samples_use_the_stores_own_sign(self):
        """A UK scraper's change sample shows pounds on both sides of the arrow."""
        class Row:
            """A stand-in CurrentPrice row."""
            price, in_stock = Decimal('20.00'), True
            product = mock.Mock(name='product')
        Row.product.name = 'Kit'
        result = gundam_feed.RunResult()
        GamingFromeScraper()._count_change(Row, Decimal('18.00'), True, result)
        self.assertEqual(result.samples, ['Kit: £20.00 -> £18.00, in -> in'])
        result = gundam_feed.RunResult()
        gundam_feed.GundamFeedScraper()._count_change(Row, Decimal('18.00'), True, result)
        self.assertEqual(result.samples, ['Kit: $20.00 -> $18.00, in -> in'])
