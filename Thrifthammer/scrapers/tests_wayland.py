"""
Tests for the Wayland Games scraper (scrapers/retailers/wayland_games.py) and its command.

No network: every store answer comes from a fake ``http``. Run with
    python manage.py test scrapers.tests_wayland --settings=thrifthammer.test_settings
"""

import json
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from prices.models import CurrentPrice
from products.models import Category, Product, Retailer
from scrapers.models import ScrapeJob
from scrapers.retailers import gundam_feed
from scrapers.management.commands import update_wayland_prices as command_module
from scrapers.retailers.wayland_games import PAGE_DELAY, WaylandGamesScraper

BASE = 'https://www.waylandgames.co.uk'
H = {name: f'kit-{name}-9900000000{n}' for n, name in enumerate(
    ('up', 'out', 'back', 'soon', 'gone', 'odd', 'unclear', 'other', 'filled'), start=1)}


def product_page(handle, final=24, regular=30, status='IN_STOCK', remaining=10, ld_price=None,
                 ld_availability=None, sku=None, currency='GBP', url=None, can_show=True):
    """A product page carrying the data Wayland publishes (JSON-LD and the server-side page data)."""
    sku = sku or handle.rsplit('-', 1)[-1]
    price = {'value': final, 'currency': currency}
    rrp = {'value': regular, 'currency': currency}
    product = {'sku': sku, 'url': url or f'/{handle}', 'stockStatus': status, 'remainingStock': remaining,
               'canShow': can_show, 'wishlistOnly': False,
               'priceRange': {'minimum_price': {'final_price': price, 'regular_price': rrp},
                              'maximum_price': {'final_price': price, 'regular_price': rrp}}}
    availability = ld_availability or ('https://schema.org/InStock' if status == 'IN_STOCK'
                                       else 'https://schema.org/OutOfStock')
    ld = {'@type': 'Product', 'sku': sku, 'offers': {
        '@type': 'Offer', 'priceCurrency': currency, 'price': f'{ld_price or final:.2f}', 'availability': availability}}
    data = {'props': {'pageProps': {'dehydratedState': {'queries': [
        {'queryKey': ['route', {}, handle], 'state': {'data': {}}},
        {'queryKey': ['product', 'simple', {}, 'GBP', sku], 'state': {'data': product}}]}}}}
    html = (f'<html><head><script type="application/ld+json">{json.dumps(ld)}</script></head><body>'
            f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(data)}</script></body></html>')
    return 200, html.encode('utf-8'), None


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


class ParseTests(SimpleTestCase):
    """Reading links and product pages."""

    def setUp(self):
        """A scraper that never talks to the store."""
        self.scraper = WaylandGamesScraper()

    def parse(self, **kwargs):
        """The FeedItem (or None) for a page built with these options."""
        handle = kwargs.pop('handle', H['up'])
        return self.scraper._parse_product_page(handle, product_page(handle, **kwargs)[1].decode())

    def test_handle_is_read_from_the_stored_link(self):
        """Only https://www.waylandgames.co.uk/<handle> links give a handle."""
        key = self.scraper.key_from_url
        self.assertEqual(key(f'{BASE}/Kaius-Konorius-99120101500'), 'kaius-konorius-99120101500')
        self.assertEqual(key('https://waylandgames.co.uk/a-b-1'), 'a-b-1')
        self.assertIsNone(key(f'{BASE}/a/b'))
        self.assertIsNone(key('https://other.example/kit'))
        self.assertIsNone(key(''))

    def test_older_products_under_manufacturer_a_z_are_read(self):
        """A product page with no code in its address is read, and checked against its own address."""
        key = self.scraper.key_from_url
        handle = 'manufacturer-a-z/games-workshop/legions-imperialis-civitas-imperialis-ruins'
        self.assertEqual(key(f'{BASE}/{handle}'), handle)
        self.assertIsNone(key(f'{BASE}/manufacturer-a-z/games-workshop'))
        self.assertIsNone(key(f'{BASE}/manufacturer-a-z/games-workshop/a/b'))
        self.assertIsNone(key(f'{BASE}/other-area/games-workshop/kit'))
        page = product_page(handle, final=40.8, regular=51, sku='99122699001')[1].decode()
        item = self.scraper._parse_product_page(handle, page)
        self.assertEqual((item.price, item.in_stock), (Decimal('40.80'), True))
        wrong = product_page(handle, final=40.8, regular=51, sku='99122699001', url='/something-else')[1].decode()
        self.assertIsNone(self.scraper._parse_product_page(handle, wrong))

    def test_in_stock_out_of_stock_and_coming_soon(self):
        """Units left means in stock; sold out keeps its price; in stock with no units is coming soon (not in stock)."""
        item = self.parse(final=24)
        self.assertEqual((item.price, item.in_stock), (Decimal('24.00'), True))
        item = self.parse(final=107.2, regular=134, status='OUT_OF_STOCK', remaining=None)
        self.assertEqual((item.price, item.in_stock), (Decimal('107.20'), False))
        item = self.parse(final=76, regular=95, remaining=None)
        self.assertEqual((item.price, item.in_stock), (Decimal('76.00'), False))

    def test_untrustworthy_pages_give_no_item_and_a_note(self):
        """Every kind of disagreement is refused and reported, never guessed."""
        cases = {
            'price-mismatch': dict(ld_price=25),
            'price-mismatch ': dict(currency='USD'),
            'other-page': dict(sku='99111111111'),
            'other-page ': dict(url='/somewhere-else-99000000001'),
            'odd-stock': dict(ld_availability='https://schema.org/OutOfStock'),
            'not-shown': dict(can_show=False),
            'odd-price': dict(final=31, regular=30),
        }
        for tag, kwargs in cases.items():
            self.scraper.notes.clear()
            self.assertIsNone(self.parse(**kwargs), tag)
            self.assertIn(f'[{tag.strip()}]', self.scraper.notes[0])
        self.scraper.notes.clear()
        self.assertIsNone(self.scraper._parse_product_page(H['up'], '<html>no data</html>'))
        self.assertIn('[unclear-page]', self.scraper.notes[0])


class RunTests(TestCase):
    """A whole run against a fake store: rows refreshed, links kept, risky answers left alone."""

    def setUp(self):
        """One retailer, nine products with a row each (20.00, in stock), and no real sleeping."""
        patcher = mock.patch.object(gundam_feed.time, 'sleep')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.retailer = Retailer.objects.create(name='Wayland Games', slug='wayland-games', website=BASE, is_uk=True)
        category = Category.objects.create(name='Cat', slug='cat')
        self.rows = {}
        for name, handle in H.items():
            product = Product.objects.create(name=f'Kit {name}', slug=f'kit-{name}', gw_sku=f'K-{name}', category=category,
                                             msrp=Decimal('30.00'), msrp_gbp=Decimal('25.00'))
            self.rows[name] = CurrentPrice.objects.create(
                product=product, retailer=self.retailer, price=Decimal('20.00'), currency='GBP', in_stock=True,
                url=f'{BASE}/{handle}', listing_title=f'Title {name}')
        CurrentPrice.objects.filter(id=self.rows['back'].id).update(in_stock=False)
        CurrentPrice.objects.filter(id=self.rows['filled'].id).update(price=None, in_stock=False, not_available=True)

    def store(self, url):
        """The fake store: one page per handle, built to show one behaviour each."""
        pages = {
            H['up']: product_page(H['up'], final=22.5),
            H['out']: product_page(H['out'], final=20, status='OUT_OF_STOCK', remaining=None),
            H['back']: product_page(H['back'], final=20),
            H['soon']: product_page(H['soon'], final=20, remaining=None),
            H['gone']: (404, b'', None),
            H['odd']: product_page(H['odd'], final=3, regular=3.75),
            H['unclear']: product_page(H['unclear'], ld_price=21),
            H['other']: product_page(H['other'], sku='99111111111'),
            H['filled']: product_page(H['filled'], final=18, status='OUT_OF_STOCK', remaining=None),
        }
        return pages[url.rsplit('/', 1)[-1]]

    def fresh(self, name):
        """Reload one row."""
        return CurrentPrice.objects.get(id=self.rows[name].id)

    def test_run_refreshes_rows_and_keeps_links(self):
        """Price and stock follow the page; links and titles never change."""
        result = wire(WaylandGamesScraper(), self.store).run()
        self.assertEqual(result.status, 'success', result.reason)
        expected = {'up': ('22.50', True), 'out': ('20.00', False), 'back': ('20.00', True),
                    'soon': ('20.00', False), 'filled': ('18.00', False)}
        for name, (price, in_stock) in expected.items():
            row = self.fresh(name)
            self.assertEqual((row.price, row.in_stock, row.not_available), (Decimal(price), in_stock, False), name)
        for name, handle in H.items():
            self.assertEqual(self.fresh(name).url, f'{BASE}/{handle}')
            self.assertEqual(self.fresh(name).listing_title, f'Title {name}')
            self.assertEqual(self.fresh(name).currency, 'GBP')
        self.assertEqual(ScrapeJob.objects.get().status, 'success')

    def test_risky_answers_leave_the_row_unchanged(self):
        """An odd price, a price mismatch and a page for another product change nothing and are reported."""
        scraper = wire(WaylandGamesScraper(), self.store)
        scraper.run()
        for name in ('odd', 'unclear', 'other'):
            row = self.fresh(name)
            self.assertEqual((row.price, row.in_stock), (Decimal('20.00'), True), name)
        notes = '\n'.join(scraper.notes)
        for tag in ('[odd-price]', '[price-mismatch]', '[other-page]'):
            self.assertIn(tag, notes)

    def test_removed_product_is_blanked_through_the_guard(self):
        """A 404 page blanks that row (price None, out of stock); no other row is blanked."""
        wire(WaylandGamesScraper(), self.store).run()
        gone = self.fresh('gone')
        self.assertEqual((gone.price, gone.in_stock), (None, False))
        self.assertEqual(CurrentPrice.objects.filter(price__isnull=True).count(), 1)

    def test_one_page_serves_every_row_that_shares_it(self):
        """Two products linked to one Wayland page cost one request and get the same price."""
        twin = Product.objects.create(name='Twin', slug='twin', gw_sku='K-twin', category=self.rows['up'].product.category,
                                      msrp=Decimal('30.00'), msrp_gbp=Decimal('25.00'))
        CurrentPrice.objects.create(product=twin, retailer=self.retailer, price=Decimal('20.00'), currency='GBP',
                                    in_stock=True, url=f'{BASE}/{H["up"]}')
        scraper = wire(WaylandGamesScraper(), self.store)
        scraper.run()
        self.assertEqual(scraper.calls.count(f'{BASE}/{H["up"]}'), 1)
        self.assertEqual(CurrentPrice.objects.get(product=twin).price, Decimal('22.50'))

    def test_stalest_rows_go_first_and_limit_caps_the_pages(self):
        """With a limit, the rows seen longest ago are the ones opened."""
        now = timezone.now()
        for age, name in enumerate(('filled', 'other', 'odd')):
            CurrentPrice.objects.filter(id=self.rows[name].id).update(last_seen=now - timedelta(days=10 - age))
        scraper = WaylandGamesScraper(limit=2)
        scraper.select_entries()
        self.assertEqual(scraper.due_handles, [H['filled'], H['other']])
        done = WaylandGamesScraper(limit=2, skip={H['filled']})
        done.select_entries()
        self.assertEqual(done.due_handles, [H['other'], H['odd']])

    def test_dry_run_writes_nothing(self):
        """A dry run reports changes but saves no row and no ScrapeJob."""
        result = wire(WaylandGamesScraper(), self.store).run(dry_run=True)
        self.assertGreaterEqual(result.updated, 3)
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))
        self.assertEqual(ScrapeJob.objects.count(), 0)
        self.assertTrue(all('£' in line for line in result.samples))

    def test_blocked_store_changes_nothing(self):
        """HTTP 403 on a product page stops the run and fails the job without touching any row."""
        before = {name: self.fresh(name).price for name in self.rows}
        result = wire(WaylandGamesScraper(), lambda url: (403, b'', None)).run()
        self.assertEqual(result.status, 'failed')
        for name in self.rows:
            self.assertEqual(self.fresh(name).price, before[name], name)
        job = ScrapeJob.objects.get()
        self.assertEqual(job.status, 'failed')
        self.assertIn('BLOCKED', job.errors)

    def blocking_store(self, blocked_handle):
        """The fake store, except that one page is answered with HTTP 403."""
        def answer(url):
            return (403, b'', None) if url.endswith(blocked_handle) else self.store(url)
        return answer

    def test_block_part_way_keeps_the_pages_already_read(self):
        """A 403 on the 4th page saves the first three, leaves the rest alone and fails the job as BLOCKED."""
        scraper = wire(WaylandGamesScraper(), self.blocking_store(H['soon']))
        result = scraper.run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(len(scraper.calls), 4)                       # up, out, back, then the 403: no more asking
        self.assertEqual(self.fresh('up').price, Decimal('22.50'))    # read before the block: saved
        self.assertFalse(self.fresh('out').in_stock)
        self.assertTrue(self.fresh('back').in_stock)
        for name in ('soon', 'gone', 'odd', 'unclear', 'other'):
            row = self.fresh(name)                                    # after the block: untouched
            self.assertEqual((row.price, row.in_stock, row.not_available), (Decimal('20.00'), True, False), name)
        filled = self.fresh('filled')
        self.assertEqual((filled.price, filled.in_stock, filled.not_available), (None, False, True))
        job = ScrapeJob.objects.get()
        self.assertEqual((job.status, job.prices_updated), ('failed', 3))
        self.assertIn('BLOCKED', job.errors)
        self.assertIn('3 pages read before it were kept', job.errors)
        self.assertEqual(self.fresh('gone').in_stock, True)           # a page not read is never treated as gone

    def test_block_part_way_in_a_dry_run_writes_nothing(self):
        """A dry run that meets a block reports failed, saves no row and no job."""
        result = wire(WaylandGamesScraper(), self.blocking_store(H['soon'])).run(dry_run=True)
        self.assertEqual(result.status, 'failed')
        self.assertIn('blocked', result.reason)
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))
        self.assertEqual(ScrapeJob.objects.count(), 0)

    def test_a_full_run_fits_in_under_three_hours(self):
        """Pages are opened 1-2 s apart: with a 2.5 s answer, all 2,452 distinct Wayland pages take under 3 hours."""
        scraper = WaylandGamesScraper()
        self.assertEqual(scraper.delay_range, PAGE_DELAY)
        seconds_per_page = sum(PAGE_DELAY) / 2 + 2.5
        self.assertLess(2452 * seconds_per_page, 3 * 3600)

    def test_robots_disallow_stops_the_run(self):
        """A path robots.txt forbids is never requested."""
        robots = (200, b'User-agent: *\nDisallow: /kit-\n', None)
        scraper = wire(WaylandGamesScraper(), self.store, robots=robots)
        self.assertEqual(scraper.run().status, 'failed')
        self.assertEqual(scraper.calls, [])

    def test_many_unreadable_pages_in_a_row_stop_the_run(self):
        """Eight pages in a row that cannot be read mean something is wrong: nothing is changed."""
        result = wire(WaylandGamesScraper(), lambda url: (500, b'', None)).run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))


class CommandTests(TestCase):
    """The command works through chunks, prints the numbers and fails when a chunk fails."""

    def setUp(self):
        """One retailer and three rows; no real sleeping."""
        for target in (gundam_feed.time, __import__('scrapers.management.commands.update_wayland_prices',
                                                    fromlist=['time']).time):
            patcher = mock.patch.object(target, 'sleep')
            patcher.start()
            self.addCleanup(patcher.stop)
        retailer = Retailer.objects.create(name='Wayland Games', slug='wayland-games', website=BASE, is_uk=True)
        category = Category.objects.create(name='Cat', slug='cat')
        self.rows = []
        for name in ('up', 'out', 'back'):
            product = Product.objects.create(name=f'Kit {name}', slug=f'kit-{name}', gw_sku=f'K-{name}',
                                             category=category, msrp=Decimal('30.00'))
            self.rows.append(CurrentPrice.objects.create(
                product=product, retailer=retailer, price=Decimal('20.00'), currency='GBP', in_stock=True,
                url=f'{BASE}/{H[name]}'))

    def run_command(self, answer, *args):
        """Run the command with a fake store; returns (stdout text, exception or None)."""
        out = StringIO()

        def fake_http(scraper, method, url, json_body=None, headers=None):
            return (404, b'', None) if url.endswith('/robots.txt') else answer(url)
        with mock.patch.object(WaylandGamesScraper, 'http', fake_http):
            try:
                call_command('update_wayland_prices', *args, stdout=out, stderr=StringIO())
            except CommandError as exc:
                return out.getvalue(), exc
        return out.getvalue(), None

    @staticmethod
    def answer(url):
        """Every page costs 22.00 and is in stock."""
        handle = url.rsplit('/', 1)[-1]
        return product_page(handle, final=22)

    def test_dry_run_reports_and_writes_nothing(self):
        """The summary line shows the would-update count and every price stays."""
        text, error = self.run_command(self.answer, '--dry-run', '--limit', '2')
        self.assertIsNone(error)
        self.assertIn('would update 2', text)
        self.assertTrue(all(CurrentPrice.objects.get(id=r.id).price == Decimal('20.00') for r in self.rows))

    def test_chunks_are_saved_one_after_the_other(self):
        """With --chunk 2 three rows take two chunks and all end up refreshed."""
        text, error = self.run_command(self.answer, '--chunk', '2')
        self.assertIsNone(error)
        self.assertIn('chunk 2, 1 pages', text)
        self.assertIn('finished, 2 chunk(s), 3 pages', text)
        self.assertTrue(all(CurrentPrice.objects.get(id=r.id).price == Decimal('22.00') for r in self.rows))
        self.assertEqual(ScrapeJob.objects.count(), 2)

    def test_limit_stops_after_that_many_pages(self):
        """--limit 1 opens one page and leaves the other rows for the next run."""
        _, error = self.run_command(self.answer, '--limit', '1')
        self.assertIsNone(error)
        self.assertEqual(sum(CurrentPrice.objects.get(id=r.id).price == Decimal('22.00') for r in self.rows), 1)

    def test_failed_chunk_exits_with_an_error(self):
        """A blocked store makes the command raise, so the scheduled run shows as failed."""
        _, error = self.run_command(lambda url: (403, b'', None))
        self.assertIsNotNone(error)

    def prices(self):
        """The three row prices, in order."""
        return [CurrentPrice.objects.get(id=r.id).price for r in self.rows]

    def blocked_job(self, minutes_ago, errors='BLOCKED: https://www.waylandgames.co.uk/x answered HTTP 403 (blocked)',
                    status='failed'):
        """A finished Wayland ScrapeJob that ended ``minutes_ago`` minutes ago."""
        finished = timezone.now() - timedelta(minutes=minutes_ago)
        return ScrapeJob.objects.create(retailer=self.rows[0].retailer, status=status, errors=errors,
                                        started_at=finished - timedelta(minutes=5), finished_at=finished)

    def test_default_run_reads_every_page(self):
        """Without --limit a run refreshes every row in one go (DEFAULT_LIMIT 0 = every page)."""
        self.assertEqual(command_module.DEFAULT_LIMIT, 0)
        _, error = self.run_command(self.answer)
        self.assertIsNone(error)
        self.assertEqual(self.prices(), [Decimal('22.00')] * 3)

    def test_block_part_way_exits_with_an_error_but_keeps_the_pages(self):
        """A 403 on the 3rd page fails the command, yet the first two pages stay refreshed."""
        def answer(url):
            return (403, b'', None) if url.endswith(H['back']) else self.answer(url)
        _, error = self.run_command(answer)
        self.assertIsNotNone(error)
        self.assertEqual(self.prices(), [Decimal('22.00'), Decimal('22.00'), Decimal('20.00')])
        self.assertIn('BLOCKED', ScrapeJob.objects.get().errors)

    def test_cooldown_skips_the_run_for_an_hour_after_a_block(self):
        """Ten minutes after a blocked run nothing is requested, nothing is written and the exit is clean."""
        self.blocked_job(minutes_ago=10)
        calls = []

        def answer(url):
            calls.append(url)
            return self.answer(url)
        text, error = self.run_command(answer)
        self.assertIsNone(error)
        self.assertEqual(calls, [])
        self.assertIn('skipping this run', text)
        self.assertEqual(self.prices(), [Decimal('20.00')] * 3)
        self.assertEqual(ScrapeJob.objects.count(), 1)

    def test_dry_run_also_waits_out_the_cooldown(self):
        """A dry run asks the shop for pages too, so it waits as well."""
        self.blocked_job(minutes_ago=5)
        calls = []
        self.run_command(lambda url: calls.append(url) or self.answer(url), '--dry-run')
        self.assertEqual(calls, [])

    def test_run_restarts_after_the_hour(self):
        """An hour and a minute after a block the run goes ahead normally."""
        self.blocked_job(minutes_ago=61)
        _, error = self.run_command(self.answer)
        self.assertIsNone(error)
        self.assertEqual(self.prices(), [Decimal('22.00')] * 3)

    def test_only_a_block_causes_a_cooldown(self):
        """A failed run for another reason, or a successful one, does not hold the next run back."""
        self.blocked_job(minutes_ago=5, errors='ABORTED: the catalogue matched only 1 of our 3 handles')
        self.blocked_job(minutes_ago=4, errors='', status='success')
        _, error = self.run_command(self.answer)
        self.assertIsNone(error)
        self.assertEqual(self.prices(), [Decimal('22.00')] * 3)
