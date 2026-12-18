"""
Tests for the Zatu Games scraper (scrapers/retailers/zatu_games.py), the shared one-page-per-product
loop (scrapers/retailers/price_rows.py) and the update_zatu_prices command.

No network: every store answer comes from a fake ``http``. Run with
    python manage.py test scrapers.tests_zatu --settings=thrifthammer.test_settings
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
from scrapers import chunked_command
from scrapers.management.commands import update_zatu_prices as command_module
from scrapers.models import ScrapeJob
from scrapers.retailers import gundam_feed
from scrapers.retailers.zatu_games import ZatuGamesScraper

BASE = 'https://zatu.com'
H = {name: f'kit-{name}' for name in ('up', 'out', 'back', 'gone', 'odd', 'broken', 'other', 'filled', 'twovar')}


def product_json(handle, price=2250, compare=3000, available=True, variants=1, data_handle=None,
                 top_price=None, top_available=None, grade=False):
    """
    A Shopify /products/<handle>.js answer: prices in pence, one entry per variant.

    ``grade=True`` adds the cheaper, unavailable "A Grade" outlet copy Zatu lists next to "New"; the
    top-level price and stock then mix both, as Zatu's do.
    """
    variant = {'title': 'Default Title', 'sku': 'GWS-99120108048', 'available': available,
               'price': price, 'compare_at_price': compare}
    listed = [dict(variant, id=number) for number in range(variants)]
    top = {'price': price if top_price is None else top_price,
           'available': available if top_available is None else top_available}
    if grade:
        listed = [dict(variant, id=1, title='New'),
                  dict(variant, id=2, title='A Grade', sku='OUTLET-GWS-99120108048-A', price=price - 400, available=False)]
        top = {'price': price - 400, 'available': True}
    data = {'id': 1, 'title': 'Kit', 'handle': data_handle or handle, **top, 'compare_at_price': compare,
            'variants': listed}
    return 200, json.dumps(data).encode('utf-8'), None


def shop_page(price=22.5, currency='GBP', shopify_currency='GBP'):
    """The shop's own product page: JSON-LD Product with one Offer, and the Shopify.currency script."""
    ld = {'@context': 'https://schema.org', '@graph': [
        {'@type': 'OnlineStore', 'name': 'Zatu Games'},
        {'@type': 'Product', 'name': 'Kit', 'offers': [
            {'@type': 'Offer', 'priceCurrency': currency, 'price': price,
             'availability': 'https://schema.org/InStock'}]}]}
    script = f'<script>Shopify.currency = {{"active":"{shopify_currency}","rate":"1.0"}};</script>'
    html = f'<html><head><script type="application/ld+json">{json.dumps(ld)}</script>{script}</head></html>'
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
        self.scraper = ZatuGamesScraper()

    def parse(self, **kwargs):
        """The FeedItem (or None) for a product answer built with these options."""
        handle = kwargs.pop('handle', H['up'])
        return self.scraper.parse_page(handle, product_json(handle, **kwargs)[1].decode())

    def test_handle_is_read_from_the_stored_link(self):
        """Only https://zatu.com/products/<handle> links give a handle."""
        key = self.scraper.key_from_url
        self.assertEqual(key(f'{BASE}/products/Adepta-Sororitas-Castigator'), 'adepta-sororitas-castigator')
        self.assertEqual(key('https://www.zatu.com/products/a-b'), 'a-b')
        self.assertIsNone(key(f'{BASE}/collections/warhammer'))
        self.assertIsNone(key(f'{BASE}/products/a/b'))
        self.assertIsNone(key(f'{BASE}/products'))
        self.assertIsNone(key('https://other.example/products/kit'))
        self.assertIsNone(key(''))

    def test_page_is_the_small_json_answer(self):
        """The product's own .js page is read, never the 1 MB shop page."""
        self.assertEqual(self.scraper.page_url('a-b'), f'{BASE}/products/a-b.js')

    def test_pence_become_pounds_and_stock_follows_available(self):
        """4349 pence is 43.49; sold out keeps its price and is not in stock."""
        item = self.parse(price=4349, compare=5700)
        self.assertEqual((item.price, item.in_stock), (Decimal('43.49'), True))
        item = self.parse(price=2000, compare=None, available=False)
        self.assertEqual((item.price, item.in_stock), (Decimal('20.00'), False))

    def test_new_variant_is_read_and_the_a_grade_outlet_copy_is_ignored(self):
        """Zatu's "New" listing gives the price and stock, not the cheaper unavailable "A Grade" one next to it."""
        item = self.parse(price=3999, compare=4000, grade=True)
        self.assertEqual((item.price, item.in_stock), (Decimal('39.99'), True))
        item = self.parse(price=3999, compare=4000, grade=True, available=False)
        self.assertEqual((item.price, item.in_stock), (Decimal('39.99'), False))

    def test_untrustworthy_answers_give_no_item_and_a_note(self):
        """Every kind of disagreement is refused and reported, never guessed."""
        cases = {
            'other-page': dict(data_handle='something-else'),
            'variants': dict(variants=2),
            'odd-price': dict(top_price=2300),
            'odd-price ': dict(price=3100, compare=3000),
            'odd-stock': dict(top_available=False),
        }
        for tag, kwargs in cases.items():
            self.scraper.notes.clear()
            self.assertIsNone(self.parse(**kwargs), tag)
            self.assertIn(f'[{tag.strip()}]', self.scraper.notes[0])
        self.scraper.notes.clear()
        self.assertIsNone(self.scraper.parse_page(H['up'], '<html>not json</html>'))
        self.assertIn('[unclear-page]', self.scraper.notes[0])
        self.scraper.notes.clear()
        self.assertIsNone(self.scraper.parse_page(H['up'], json.dumps({'handle': H['up'], 'variants': []})))
        self.assertIn('[variants]', self.scraper.notes[0])

    def test_shop_page_offer_and_currency_are_read(self):
        """The currency check reads JSON-LD and the Shopify.currency script."""
        html = shop_page(price=43.49)[1].decode()
        self.assertEqual(self.scraper._shop_page_offer(html), ('GBP', {Decimal('43.49')}))
        self.assertEqual(self.scraper._shop_currency(html), 'GBP')
        self.assertEqual(self.scraper._shop_page_offer('<html></html>'), (None, set()))
        self.assertIsNone(self.scraper._shop_currency('<html></html>'))


class RunTests(TestCase):
    """A whole run against a fake store: rows refreshed, links kept, risky answers left alone."""

    def setUp(self):
        """One retailer, nine products with a row each (20.00, in stock), and no real sleeping."""
        patcher = mock.patch.object(gundam_feed.time, 'sleep')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.shop = {}                              # options for the shop's own page (the currency check)
        self.retailer = Retailer.objects.create(name='Zatu Games', slug='zatu-games', website=BASE, is_uk=True)
        category = Category.objects.create(name='Cat', slug='cat')
        self.rows = {}
        for name, handle in H.items():
            product = Product.objects.create(name=f'Kit {name}', slug=f'kit-{name}', gw_sku=f'K-{name}', category=category,
                                             msrp=Decimal('30.00'), msrp_gbp=Decimal('25.00'))
            self.rows[name] = CurrentPrice.objects.create(
                product=product, retailer=self.retailer, price=Decimal('20.00'), currency='GBP', in_stock=True,
                url=f'{BASE}/products/{handle}', listing_title=f'Title {name}')
        CurrentPrice.objects.filter(id=self.rows['back'].id).update(in_stock=False)
        CurrentPrice.objects.filter(id=self.rows['filled'].id).update(price=None, in_stock=False, not_available=True)

    def store(self, url):
        """The fake store: one JSON page per handle (built to show one behaviour each) and the shop page."""
        if not url.endswith('.js'):
            shown = json.loads(self.store(f'{url}.js')[1])['price'] / 100       # the page agrees with the JSON page
            return shop_page(**{'price': shown, **self.shop})
        pages = {
            H['up']: product_json(H['up'], price=2250),
            H['out']: product_json(H['out'], price=2000, available=False),
            H['back']: product_json(H['back'], price=2000),
            H['gone']: (404, b'', None),
            H['odd']: product_json(H['odd'], price=300, compare=375),
            H['broken']: (200, b'<html>not json</html>', None),
            H['other']: product_json(H['other'], data_handle='kit-different'),
            H['filled']: product_json(H['filled'], price=1800, available=False),
            H['twovar']: product_json(H['twovar'], variants=2),
        }
        return pages[url.rsplit('/', 1)[-1][:-3]]

    def fresh(self, name):
        """Reload one row."""
        return CurrentPrice.objects.get(id=self.rows[name].id)

    def test_run_refreshes_rows_and_keeps_links(self):
        """Price and stock follow the page; links and titles never change."""
        result = wire(ZatuGamesScraper(), self.store).run()
        self.assertEqual(result.status, 'success', result.reason)
        expected = {'up': ('22.50', True), 'out': ('20.00', False), 'back': ('20.00', True), 'filled': ('18.00', False)}
        for name, (price, in_stock) in expected.items():
            row = self.fresh(name)
            self.assertEqual((row.price, row.in_stock, row.not_available), (Decimal(price), in_stock, False), name)
        for name, handle in H.items():
            self.assertEqual(self.fresh(name).url, f'{BASE}/products/{handle}')
            self.assertEqual(self.fresh(name).listing_title, f'Title {name}')
            self.assertEqual(self.fresh(name).currency, 'GBP')
        self.assertEqual(ScrapeJob.objects.get().status, 'success')

    def test_risky_answers_leave_the_row_unchanged(self):
        """An odd price, an unreadable page, another product's page and a two-variant page change nothing."""
        scraper = wire(ZatuGamesScraper(), self.store)
        scraper.run()
        for name in ('odd', 'broken', 'other', 'twovar'):
            row = self.fresh(name)
            self.assertEqual((row.price, row.in_stock), (Decimal('20.00'), True), name)
        notes = '\n'.join(scraper.notes)
        for tag in ('[odd-price]', '[unclear-page]', '[other-page]', '[variants]'):
            self.assertIn(tag, notes)

    def test_removed_product_is_blanked_through_the_guard(self):
        """A 404 page blanks that row (price None, out of stock); no other row is blanked."""
        wire(ZatuGamesScraper(), self.store).run()
        gone = self.fresh('gone')
        self.assertEqual((gone.price, gone.in_stock), (None, False))
        self.assertEqual(CurrentPrice.objects.filter(price__isnull=True).count(), 1)

    def test_price_far_from_our_gw_price_or_stored_price_is_refused(self):
        """Against msrp_gbp when there is one, else against the price we hold (a quarter to four times)."""
        scraper = wire(ZatuGamesScraper(), self.store)
        scraper.run()
        self.assertIn('against GW UK £25.00', '\n'.join(scraper.notes))
        Product.objects.update(msrp_gbp=None)
        CurrentPrice.objects.filter(id=self.rows['up'].id).update(price=Decimal('2.00'))
        scraper = wire(ZatuGamesScraper(), self.store)
        scraper.run()
        self.assertEqual(self.fresh('up').price, Decimal('2.00'))
        self.assertIn('against the stored price £2.00', '\n'.join(scraper.notes))

    def test_one_page_serves_every_row_that_shares_it(self):
        """Two products linked to one Zatu page cost one request and get the same price."""
        twin = Product.objects.create(name='Twin', slug='twin', gw_sku='K-twin', category=self.rows['up'].product.category,
                                      msrp=Decimal('30.00'), msrp_gbp=Decimal('25.00'))
        CurrentPrice.objects.create(product=twin, retailer=self.retailer, price=Decimal('20.00'), currency='GBP',
                                    in_stock=True, url=f'{BASE}/products/{H["up"]}')
        scraper = wire(ZatuGamesScraper(), self.store)
        scraper.run()
        self.assertEqual(scraper.calls.count(f'{BASE}/products/{H["up"]}.js'), 1)
        self.assertEqual(CurrentPrice.objects.get(product=twin).price, Decimal('22.50'))

    def test_stalest_rows_go_first_and_limit_caps_the_pages(self):
        """With a limit, the rows seen longest ago are the ones opened."""
        now = timezone.now()
        for age, name in enumerate(('filled', 'other', 'odd')):
            CurrentPrice.objects.filter(id=self.rows[name].id).update(last_seen=now - timedelta(days=10 - age))
        scraper = ZatuGamesScraper(limit=2)
        scraper.select_entries()
        self.assertEqual(scraper.due_handles, [H['filled'], H['other']])
        done = ZatuGamesScraper(limit=2, skip={H['filled']})
        done.select_entries()
        self.assertEqual(done.due_handles, [H['other'], H['odd']])

    def test_dry_run_writes_nothing(self):
        """A dry run reports changes but saves no row and no ScrapeJob."""
        result = wire(ZatuGamesScraper(), self.store).run(dry_run=True)
        self.assertGreaterEqual(result.updated, 3)
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))
        self.assertEqual(ScrapeJob.objects.count(), 0)
        self.assertTrue(all('£' in line for line in result.samples))

    def test_blocked_store_changes_nothing(self):
        """HTTP 403 on the first page stops the run and fails the job without touching any row."""
        before = {name: self.fresh(name).price for name in self.rows}
        result = wire(ZatuGamesScraper(), lambda url: (403, b'', None)).run()
        self.assertEqual(result.status, 'failed')
        for name in self.rows:
            self.assertEqual(self.fresh(name).price, before[name], name)
        job = ScrapeJob.objects.get()
        self.assertEqual(job.status, 'failed')
        self.assertIn('(blocked)', job.errors)

    def blocking_store(self, blocked_handle):
        """The fake store, except that one product's page is answered with HTTP 403."""
        def answer(url):
            return (403, b'', None) if url.endswith(f'{blocked_handle}.js') else self.store(url)
        return answer

    def test_block_part_way_keeps_the_pages_already_read(self):
        """A 403 on the 4th page saves the first three, leaves the rest alone and fails the job as BLOCKED."""
        scraper = wire(ZatuGamesScraper(), self.blocking_store(H['gone']))
        result = scraper.run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(scraper.calls.count(f'{BASE}/products/{H["gone"]}.js'), 1)   # the 403: no more asking after it
        self.assertEqual(self.fresh('up').price, Decimal('22.50'))      # read before the block: saved
        self.assertFalse(self.fresh('out').in_stock)
        self.assertTrue(self.fresh('back').in_stock)
        for name in ('gone', 'odd', 'broken', 'other', 'twovar'):
            row = self.fresh(name)                                      # after the block: untouched
            self.assertEqual((row.price, row.in_stock, row.not_available), (Decimal('20.00'), True, False), name)
        job = ScrapeJob.objects.get()
        self.assertEqual((job.status, job.prices_updated), ('failed', 3))
        self.assertIn('BLOCKED', job.errors)
        self.assertIn('3 pages read before it were kept', job.errors)

    def test_block_part_way_in_a_dry_run_writes_nothing(self):
        """A dry run that meets a block reports failed, saves no row and no job."""
        result = wire(ZatuGamesScraper(), self.blocking_store(H['gone'])).run(dry_run=True)
        self.assertEqual(result.status, 'failed')
        self.assertIn('blocked', result.reason)
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))
        self.assertEqual(ScrapeJob.objects.count(), 0)

    def test_a_full_run_fits_in_under_three_hours(self):
        """Pages are opened 2-3 s apart: with a 1 s answer, all 2,625 distinct Zatu pages take under 3 hours."""
        scraper = ZatuGamesScraper()
        self.assertEqual(scraper.delay_range, (2.0, 3.0))
        seconds_per_page = sum(scraper.delay_range) / 2 + 1.0
        self.assertLess(2625 * seconds_per_page, 3 * 3600)

    def test_robots_disallow_stops_the_run(self):
        """A path robots.txt forbids is never requested."""
        robots = (200, b'User-agent: *\nDisallow: /products/kit-\n', None)
        scraper = wire(ZatuGamesScraper(), self.store, robots=robots)
        self.assertEqual(scraper.run().status, 'failed')
        self.assertEqual(scraper.calls, [])

    def test_many_unreadable_pages_in_a_row_stop_the_run(self):
        """Eight pages in a row that cannot be read mean something is wrong: nothing is changed."""
        result = wire(ZatuGamesScraper(), lambda url: (500, b'', None)).run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))

    # -- the currency check -------------------------------------------------

    def test_currency_is_checked_once_against_the_shop_page(self):
        """The first readable product is also opened on the shop's own page, once per run."""
        scraper = wire(ZatuGamesScraper(), self.store)
        scraper.run()
        shop_calls = [url for url in scraper.calls if not url.endswith('.js')]
        self.assertEqual(shop_calls, [f'{BASE}/products/{H["up"]}'])
        self.assertEqual(scraper.checked_price, Decimal('22.50'))

    def test_a_gone_first_product_does_not_block_the_check(self):
        """The check runs on the first page that was read, so a removed product at the front is harmless."""
        CurrentPrice.objects.filter(id=self.rows['gone'].id).update(last_seen=timezone.now() - timedelta(days=30))
        scraper = wire(ZatuGamesScraper(), self.store)
        result = scraper.run()
        self.assertEqual(result.status, 'success', result.reason)
        self.assertEqual(self.fresh('up').price, Decimal('22.50'))

    def test_dollars_stop_the_run_and_change_nothing(self):
        """If Zatu shows dollars to our server, no row is touched."""
        for options in (dict(currency='USD'), dict(shopify_currency='USD'), dict(currency=None)):
            self.shop = options
            result = wire(ZatuGamesScraper(), self.store).run()
            self.assertEqual(result.status, 'failed', options)
            self.assertEqual(self.fresh('up').price, Decimal('20.00'), options)
        self.assertEqual(CurrentPrice.objects.filter(price=Decimal('22.50')).count(), 0)

    def test_a_price_that_differs_from_the_shop_page_stops_the_run(self):
        """The pence-to-pounds step is proven on every run: .js 2250 against a page saying 2250.00 stops it."""
        self.shop = {'price': 2250}
        result = wire(ZatuGamesScraper(), self.store).run()
        self.assertEqual(result.status, 'failed')
        self.assertIn('shows', result.reason)
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))
        self.assertEqual(CurrentPrice.objects.filter(price=Decimal('22.50')).count(), 0)


class CommandTests(TestCase):
    """The command works through chunks, prints the numbers and fails when a chunk fails."""

    def setUp(self):
        """One retailer and three rows; no real sleeping."""
        for target in (gundam_feed.time, chunked_command.time):
            patcher = mock.patch.object(target, 'sleep')
            patcher.start()
            self.addCleanup(patcher.stop)
        retailer = Retailer.objects.create(name='Zatu Games', slug='zatu-games', website=BASE, is_uk=True)
        category = Category.objects.create(name='Cat', slug='cat')
        self.rows = []
        for name in ('up', 'out', 'back'):
            product = Product.objects.create(name=f'Kit {name}', slug=f'kit-{name}', gw_sku=f'K-{name}',
                                             category=category, msrp=Decimal('30.00'))
            self.rows.append(CurrentPrice.objects.create(
                product=product, retailer=retailer, price=Decimal('20.00'), currency='GBP', in_stock=True,
                url=f'{BASE}/products/{H[name]}'))

    def run_command(self, answer, *args):
        """Run the command with a fake store; returns (stdout text, exception or None)."""
        out = StringIO()

        def fake_http(scraper, method, url, json_body=None, headers=None):
            return (404, b'', None) if url.endswith('/robots.txt') else answer(url)
        with mock.patch.object(ZatuGamesScraper, 'http', fake_http):
            try:
                call_command('update_zatu_prices', *args, stdout=out, stderr=StringIO())
            except CommandError as exc:
                return out.getvalue(), exc
        return out.getvalue(), None

    @staticmethod
    def answer(url):
        """Every product costs 22.00 and is in stock; the shop page agrees."""
        if not url.endswith('.js'):
            return shop_page(price=22)
        return product_json(url.rsplit('/', 1)[-1][:-3], price=2200)

    def prices(self):
        """The three row prices, in order."""
        return [CurrentPrice.objects.get(id=r.id).price for r in self.rows]

    def test_dry_run_reports_and_writes_nothing(self):
        """The summary line shows the would-update count and every price stays."""
        text, error = self.run_command(self.answer, '--dry-run', '--limit', '2')
        self.assertIsNone(error)
        self.assertIn('would update 2', text)
        self.assertEqual(self.prices(), [Decimal('20.00')] * 3)

    def test_chunks_are_saved_one_after_the_other(self):
        """With --chunk 2 three rows take two chunks and all end up refreshed."""
        text, error = self.run_command(self.answer, '--chunk', '2')
        self.assertIsNone(error)
        self.assertIn('chunk 2, 1 pages', text)
        self.assertIn('finished, 2 chunk(s), 3 pages', text)
        self.assertEqual(self.prices(), [Decimal('22.00')] * 3)
        self.assertEqual(ScrapeJob.objects.count(), 2)

    def test_limit_stops_after_that_many_pages(self):
        """--limit 1 opens one page and leaves the other rows for the next run."""
        _, error = self.run_command(self.answer, '--limit', '1')
        self.assertIsNone(error)
        self.assertEqual(sum(price == Decimal('22.00') for price in self.prices()), 1)

    def test_default_run_reads_every_page(self):
        """Without --limit a run refreshes every row in one go (the default limit is 0 = every page)."""
        self.assertEqual(command_module.Command.default_limit, 0)
        _, error = self.run_command(self.answer)
        self.assertIsNone(error)
        self.assertEqual(self.prices(), [Decimal('22.00')] * 3)

    def test_failed_chunk_exits_with_an_error(self):
        """A blocked store makes the command raise, so the scheduled run shows as failed."""
        _, error = self.run_command(lambda url: (403, b'', None))
        self.assertIsNotNone(error)

    def test_block_part_way_exits_with_an_error_but_keeps_the_pages(self):
        """A 403 on the 3rd page fails the command, yet the first two pages stay refreshed."""
        def answer(url):
            return (403, b'', None) if url.endswith(f'{H["back"]}.js') else self.answer(url)
        _, error = self.run_command(answer)
        self.assertIsNotNone(error)
        self.assertEqual(self.prices(), [Decimal('22.00'), Decimal('22.00'), Decimal('20.00')])
        self.assertIn('BLOCKED', ScrapeJob.objects.get().errors)

    def blocked_job(self, minutes_ago, errors='BLOCKED: https://zatu.com/products/x.js answered HTTP 403 (blocked)',
                    status='failed'):
        """A finished Zatu ScrapeJob that ended ``minutes_ago`` minutes ago."""
        finished = timezone.now() - timedelta(minutes=minutes_ago)
        return ScrapeJob.objects.create(retailer=self.rows[0].retailer, status=status, errors=errors,
                                        started_at=finished - timedelta(minutes=5), finished_at=finished)

    def test_no_wait_after_a_block(self):
        """Zatu has no cooldown: ten minutes after a blocked run the next run starts normally."""
        self.assertIsNone(command_module.Command.block_cooldown)
        self.blocked_job(minutes_ago=10)
        text, error = self.run_command(self.answer)
        self.assertIsNone(error)
        self.assertNotIn('skipping this run', text)
        self.assertEqual(self.prices(), [Decimal('22.00')] * 3)

    def test_a_subclass_can_still_ask_for_a_cooldown(self):
        """With ``block_cooldown`` set the base command skips a run for that long after a block, and only then."""
        with mock.patch.object(command_module.Command, 'block_cooldown', timedelta(hours=1)):
            self.blocked_job(minutes_ago=10)
            calls = []
            text, error = self.run_command(lambda url: calls.append(url) or self.answer(url))
            self.assertIsNone(error)
            self.assertEqual((calls, 'skipping this run' in text), ([], True))
            self.assertEqual(self.prices(), [Decimal('20.00')] * 3)
            ScrapeJob.objects.all().delete()
            self.blocked_job(minutes_ago=61)                       # an hour and a minute later it runs again
            _, error = self.run_command(self.answer)
            self.assertIsNone(error)
            self.assertEqual(self.prices(), [Decimal('22.00')] * 3)
