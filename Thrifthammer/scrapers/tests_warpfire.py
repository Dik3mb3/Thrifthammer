"""
Tests for the Warpfire Minis scraper (scrapers/retailers/warpfire_minis.py) and its command.

No network: every store answer comes from a fake ``http``. Run with
    python manage.py test scrapers.tests_warpfire --settings=thrifthammer.test_settings
"""

from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase

from prices.models import CurrentPrice, PriceHistory
from products.models import Category, Product, Retailer
from scrapers.models import ScrapeJob
from scrapers.retailers import gundam_feed, warpfire_minis
from scrapers.retailers.warpfire_minis import WarpfireMinisScraper

BASE = 'https://warpfireminis.com'
URL_40K = f'{BASE}/warhammer-40k/?limit=100&page=1'
URL_40K_2 = f'{BASE}/warhammer-40k/?limit=100&page=2'


def card(handle, price, button='Add to Cart', badge='', label_price=None, title='Some Kit NIB'):
    """One category-page product card the way BigCommerce renders it."""
    label = label_price or price
    badge_html = f'<div class="stock-badge"><span class="stock-message">{badge}</span></div>' if badge else ''
    return (
        f'<li class="product"><article class="card"><figure class="card-figure">{badge_html}'
        f'<figcaption class="card-figcaption"><div class="card-figcaption-body">'
        f'<a class="button button--small card-figcaption-button" href="{BASE}/{handle}/">{button}</a>'
        f'</div></figcaption></figure><div class="card-body"><h4 class="card-title">'
        f'<a aria-label="{title}, ${label}\n\n" href="{BASE}/{handle}/">{title}</a></h4>'
        f'<div class="card-text"><span class="price price--withoutTax" data-product-price-without-tax="">${price}</span>'
        f'</div></div></article></li>')


def listing(*cards, has_next=False):
    """A category page holding these cards, with a Next link when asked."""
    nxt = '<ul class="pagination"><li><a href="?page=2">Next</a></li></ul>' if has_next else ''
    return 200, f'<html><body><ul>{"".join(cards)}</ul>{nxt}</body></html>'.encode('utf-8'), None


def product_page(handle, price='25.00', availability='instock', currency='USD', og_handle=None):
    """A product page carrying the metadata Warpfire publishes."""
    html = (f'<html><head><meta property="og:url" content="{BASE}/{og_handle or handle}/">'
            f'<meta property="product:price:amount" content="{price}">'
            f'<meta property="product:price:currency" content="{currency}">'
            f'<meta property="og:availability" content="{availability}"></head></html>')
    return 200, html.encode('utf-8'), None


EMPTY = (200, b'<html><body><ul></ul></body></html>', None)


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
    """Reading links and category-page cards."""

    def setUp(self):
        """A scraper that never talks to the store."""
        self.scraper = WarpfireMinisScraper()

    def parse(self, html_card):
        """The (handle, item, note) of one card."""
        cards, _ = self.scraper._parse_listing(f'<html><ul>{html_card}</ul></html>')
        return cards[0]

    def test_handle_is_read_from_the_stored_link(self):
        """Only https://warpfireminis.com/<handle>/ links give a handle."""
        key = self.scraper.key_from_url
        self.assertEqual(key(f'{BASE}/Custodes-Kit-NIB/'), 'custodes-kit-nib')
        self.assertEqual(key('https://www.warpfireminis.com/kit'), 'kit')
        self.assertIsNone(key(f'{BASE}/warhammer-40k/?page=2'.replace('?page=2', 'a/b/')))
        self.assertIsNone(key('https://other.example/kit/'))
        self.assertIsNone(key(''))

    def test_in_stock_pre_order_and_out_of_stock_cards(self):
        """Add to Cart and Pre-Order mean in stock, Out of Stock means out; the price is read."""
        _, item, _ = self.parse(card('a', '25.50'))
        self.assertEqual((item.price, item.in_stock), (Decimal('25.50'), True))
        _, item, _ = self.parse(card('b', '1,234.00', button='Pre-Order Now'))
        self.assertEqual((item.price, item.in_stock), (Decimal('1234.00'), True))
        _, item, _ = self.parse(card('c', '30.00', button='Out of Stock', badge='Out of Stock'))
        self.assertEqual((item.price, item.in_stock), (Decimal('30.00'), False))

    def test_unclear_cards_are_left_out(self):
        """Two price copies that differ, an unknown button and a badge that disagrees give no item."""
        handle, item, note = self.parse(card('d', '25.00', label_price='26.00'))
        self.assertEqual((handle, item), ('d', None))
        self.assertIn('[no-price]', note)
        self.assertIn('[odd-stock]', self.parse(card('e', '25.00', button='Choose Options'))[2])
        self.assertIsNone(self.parse(card('f', '25.00', button='Add to Cart', badge='Out of Stock'))[1])

    def test_next_page_is_detected(self):
        """A pagination Next link means more pages."""
        self.assertTrue(self.scraper._parse_listing(listing(card('a', '5.00'), has_next=True)[1].decode())[1])
        self.assertFalse(self.scraper._parse_listing(listing(card('a', '5.00'))[1].decode())[1])

    def test_product_page_metadata(self):
        """Price and stock come from the metadata; another page, another currency or no stock is refused."""
        item = self.scraper._parse_product_page('kit', product_page('kit', '19.99', 'oos')[1].decode())
        self.assertEqual((item.price, item.in_stock), (Decimal('19.99'), False))
        for html in (product_page('kit', og_handle='other')[1], product_page('kit', currency='GBP')[1],
                     product_page('kit', availability='maybe')[1]):
            self.assertIsNone(self.scraper._parse_product_page('kit', html.decode()))


class RunTests(TestCase):
    """A whole run against a fake store: rows refreshed, links kept, risky answers left alone."""

    def setUp(self):
        """One retailer, eight products with a row each (20.00, in stock), and no real sleeping."""
        patcher = mock.patch.object(gundam_feed.time, 'sleep')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.retailer = Retailer.objects.create(name='Warpfire Minis', slug='warpfire-minis', website=BASE)
        category = Category.objects.create(name='Cat', slug='cat')
        self.rows = {}
        for handle in ('up', 'out', 'back', 'gone', 'odd', 'unclear', 'pageonly', 'redirect'):
            product = Product.objects.create(name=f'Kit {handle}', slug=f'kit-{handle}', gw_sku=f'K-{handle}',
                                             category=category, msrp=Decimal('25.00'))
            self.rows[handle] = CurrentPrice.objects.create(
                product=product, retailer=self.retailer, price=Decimal('20.00'), in_stock=True,
                url=f'{BASE}/{handle}/', listing_title=f'Title {handle}')
        self.rows['back'].in_stock = False
        self.rows['back'].save()

    def store(self, url):
        """The fake store: page 1 of 40K lists five of our products, the other categories are empty."""
        if url == URL_40K:
            return listing(
                card('up', '22.50'), card('out', '20.00', button='Out of Stock', badge='Out of Stock'),
                card('back', '20.00'), card('odd', '3.00'), card('unclear', '20.00', button='Choose Options'))
        if url == f'{BASE}/gone/':
            return 404, b'', None
        if url == f'{BASE}/pageonly/':
            return product_page('pageonly', '21.00', 'oos')
        if url == f'{BASE}/redirect/':
            return product_page('redirect', og_handle='somewhere-else')
        return EMPTY

    def fresh(self, handle):
        """Reload one row."""
        return CurrentPrice.objects.get(id=self.rows[handle].id)

    def test_run_refreshes_rows_and_keeps_links(self):
        """Listed rows follow the card, unlisted rows follow their page, links and titles never change."""
        scraper = wire(WarpfireMinisScraper(), self.store)
        result = scraper.run()
        self.assertEqual(result.status, 'success', result.reason)
        up, out, back = self.fresh('up'), self.fresh('out'), self.fresh('back')
        self.assertEqual((up.price, up.in_stock), (Decimal('22.50'), True))
        self.assertEqual((out.price, out.in_stock), (Decimal('20.00'), False))
        self.assertEqual((back.price, back.in_stock), (Decimal('20.00'), True))
        pageonly = self.fresh('pageonly')
        self.assertEqual((pageonly.price, pageonly.in_stock), (Decimal('21.00'), False))
        for handle, row in self.rows.items():
            self.assertEqual(self.fresh(handle).url, f'{BASE}/{handle}/')
            self.assertEqual(self.fresh(handle).listing_title, f'Title {handle}')
        self.assertEqual(ScrapeJob.objects.get().status, 'success')

    def test_risky_answers_leave_the_row_unchanged(self):
        """An odd price, an unclear button and a page for another product change nothing and are reported."""
        scraper = wire(WarpfireMinisScraper(), self.store)
        scraper.run()
        for handle in ('odd', 'unclear', 'redirect'):
            row = self.fresh(handle)
            self.assertEqual((row.price, row.in_stock), (Decimal('20.00'), True), handle)
        notes = '\n'.join(scraper.notes)
        self.assertIn('[odd-price]', notes)
        self.assertIn('[odd-stock]', notes)
        self.assertIn('[other-page]', notes)

    def test_removed_product_is_blanked_through_the_guard(self):
        """A 404 product page blanks that row (price None, out of stock); nothing else is blanked."""
        wire(WarpfireMinisScraper(), self.store).run()
        gone = self.fresh('gone')
        self.assertEqual((gone.price, gone.in_stock), (None, False))
        self.assertEqual(CurrentPrice.objects.filter(price__isnull=True).count(), 1)

    def test_price_history_is_recorded_for_changes(self):
        """Saving through the model fires the price-history signal for a real change."""
        wire(WarpfireMinisScraper(), self.store).run()
        history = PriceHistory.objects.filter(product=self.rows['up'].product, retailer=self.retailer)
        self.assertTrue(history.filter(price=Decimal('22.50')).exists())

    def test_dry_run_writes_nothing(self):
        """A dry run reports changes but saves no row and no ScrapeJob."""
        result = wire(WarpfireMinisScraper(), self.store).run(dry_run=True)
        self.assertGreaterEqual(result.updated, 2)
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))
        self.assertEqual(ScrapeJob.objects.count(), 0)

    def test_second_page_is_read_when_there_is_a_next_link(self):
        """A Next link makes the scraper read the following page; it stops when there is none."""
        def store(url):
            if url == URL_40K:
                return listing(card('up', '22.50'), has_next=True)
            if url == URL_40K_2:
                return listing(card('out', '20.00', button='Out of Stock'))
            return self.store(url)
        scraper = wire(WarpfireMinisScraper(), store)
        scraper.run()
        self.assertIn(URL_40K_2, scraper.calls)
        self.assertNotIn(f'{BASE}/warhammer-40k/?limit=100&page=3', scraper.calls)

    def test_blocked_store_changes_nothing(self):
        """HTTP 403 on a category page stops the run and fails the job without touching any row."""
        scraper = wire(WarpfireMinisScraper(), lambda url: (403, b'', None))
        result = scraper.run()
        self.assertEqual(result.status, 'failed')
        for handle in self.rows:
            self.assertEqual(self.fresh(handle).price, Decimal('20.00'), handle)
        self.assertEqual(ScrapeJob.objects.get().status, 'failed')

    def test_too_little_coverage_changes_nothing(self):
        """A catalogue that matches under half of our handles is treated as a changed store, not trusted."""
        def store(url):
            return listing(card('up', '22.50')) if url == URL_40K else EMPTY
        result = wire(WarpfireMinisScraper(), store).run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))

    def test_robots_disallow_stops_the_run(self):
        """A path robots.txt forbids is never requested."""
        robots = (200, b'User-agent: *\nDisallow: /warhammer-40k/\n', None)
        scraper = wire(WarpfireMinisScraper(), self.store, robots=robots)
        result = scraper.run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(scraper.calls, [])

    def test_catalogue_listing_the_same_product_twice_differently_is_unclear(self):
        """Two cards for one handle with different prices leave that row unchanged."""
        def store(url):
            if url == URL_40K:
                return listing(card('up', '22.50'), card('up', '23.50'), card('out', '20.00'), card('back', '20.00'),
                               card('odd', '20.00'), card('unclear', '20.00'))
            return self.store(url) if url.startswith(f'{BASE}/') and '?limit' not in url else EMPTY
        scraper = wire(WarpfireMinisScraper(), store)
        scraper.run()
        self.assertEqual(self.fresh('up').price, Decimal('20.00'))
        self.assertIn('[listed-twice]', '\n'.join(scraper.notes))


class CommandTests(TestCase):
    """The command prints the run's numbers and fails when the run fails."""

    def setUp(self):
        """One retailer and one row."""
        patcher = mock.patch.object(gundam_feed.time, 'sleep')
        patcher.start()
        self.addCleanup(patcher.stop)
        retailer = Retailer.objects.create(name='Warpfire Minis', slug='warpfire-minis', website=BASE)
        category = Category.objects.create(name='Cat', slug='cat')
        product = Product.objects.create(name='Kit', slug='kit', gw_sku='K-1', category=category, msrp=Decimal('25.00'))
        self.row = CurrentPrice.objects.create(product=product, retailer=retailer, price=Decimal('20.00'),
                                               in_stock=True, url=f'{BASE}/kit/')

    def run_command(self, answer, *args):
        """Run the command with a fake store; returns (stdout text, exception or None)."""
        out = StringIO()

        def fake_http(scraper, method, url, json_body=None, headers=None):
            return (404, b'', None) if url.endswith('/robots.txt') else answer(url)
        with mock.patch.object(WarpfireMinisScraper, 'http', fake_http):
            try:
                call_command('update_warpfire_prices', *args, stdout=out, stderr=StringIO())
            except CommandError as exc:
                return out.getvalue(), exc
        return out.getvalue(), None

    def test_dry_run_reports_and_writes_nothing(self):
        """The summary line shows the would-update count and the price stays."""
        text, error = self.run_command(lambda url: listing(card('kit', '22.00')) if url == URL_40K else EMPTY, '--dry-run')
        self.assertIsNone(error)
        self.assertIn('would update 1', text)
        self.assertEqual(CurrentPrice.objects.get(id=self.row.id).price, Decimal('20.00'))

    def test_failed_run_exits_with_an_error(self):
        """A blocked store makes the command raise, so the scheduled run shows as failed."""
        _, error = self.run_command(lambda url: (403, b'', None))
        self.assertIsNotNone(error)

    def test_real_run_updates_the_row(self):
        """Without --dry-run the row is saved."""
        _, error = self.run_command(lambda url: listing(card('kit', '22.00')) if url == URL_40K else EMPTY)
        self.assertIsNone(error)
        self.assertEqual(CurrentPrice.objects.get(id=self.row.id).price, Decimal('22.00'))
