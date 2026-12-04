"""
Tests for the Gundam catalogue-feed scrapers (Newtype, USA Gundam Store) and their command.

No network: every store answer comes from a fake ``http``. Run with
    python manage.py test gundam.tests_retailer_feeds --settings=thrifthammer.test_settings
"""

import ast
import base64
import json
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings

from gundam.models import CurrentPrice, Product
from products import tests_affiliate_protection as affiliate_tests
from products.models import Retailer
from scrapers.models import ScrapeJob
from scrapers import web_bot_auth
from scrapers.retailers import galactic_toys, gundam_feed, newtype, usa_gundam_store
from scrapers.retailers.galactic_toys import GalacticToysScraper
from scrapers.retailers.newtype import NewtypeScraper
from scrapers.retailers.usa_gundam_store import USAGundamStoreScraper

NT_URL = 'https://newtype.us/p/AbCdEfGhIjKlMnOpQrSt/h/hg-zaku-ii?ref=thxtgaho'
NT_URL_2 = 'https://newtype.us/p/ZyXwVuTsRqPoNmLkJiHg/h/mg-sazabi-ver-ka?ref=thxtgaho'
UGS_URL = 'https://www.usagundamstore.com/products/hguc-191-rx-78-2-gundam'


def ok(data):
    """A 200 JSON answer."""
    return 200, json.dumps(data).encode('utf-8'), None


def page_html(price, availability):
    """A product page carrying schema.org Product data the way Newtype's pages do."""
    ld = {'@context': 'http://schema.org', '@graph': [{'@type': 'Product', 'name': 'Kit', 'offers': [
        {'@type': 'Offer', 'price': price, 'availability': f'https://schema.org/{availability}'}]}]}
    return 200, f'<html><script type="application/ld+json">{json.dumps(ld)}</script></html>'.encode(), None


def nt_node(handle, price, available=True):
    """One product the way Newtype's listing API returns it."""
    return {'handle': handle, 'availableForSale': available,
            'priceRange': {'minVariantPrice': {'amount': price}}}


def nt_page(nodes, next_cursor=None):
    """One answer of the listing API."""
    return ok({'nodes': nodes, 'pageInfo': {'endCursor': next_cursor, 'hasNextPage': bool(next_cursor)}})


def wire(scraper, answer, robots=(404, b'', None)):
    """
    Plug a fake http into a scraper; every store call is recorded in scraper.calls.

    robots.txt requests get ``robots`` (default: none, so no restrictions) and
    are counted in scraper.robots_calls instead.
    """
    scraper.calls, scraper.robots_calls = [], []

    def fake_http(method, url, json_body=None, headers=None):
        if url.endswith('/robots.txt'):
            scraper.robots_calls.append(url)
            return robots
        scraper.calls.append((method, url, json_body))
        return answer(method, url, json_body)
    scraper.http = fake_http
    return scraper


class FeedTestBase(TestCase):
    """Gundam products with rows at one retailer; no real sleeping."""

    slug = ''
    urls = ()

    def setUp(self):
        """Create the retailer, products and price rows, and stub out time.sleep."""
        patcher = mock.patch.object(gundam_feed.time, 'sleep')
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)
        self.retailer = Retailer.objects.create(name=self.slug, slug=self.slug, website='https://example.test')
        self.rows = [self.add_row(url, i) for i, url in enumerate(self.urls)]

    def add_row(self, url, i):
        """One product and its price row (20.00, in stock)."""
        product = Product.objects.create(name=f'Kit {i}', slug=f'kit-{i}')
        return CurrentPrice.objects.create(product=product, retailer=self.retailer, price=Decimal('20.00'),
                                           url=url, listing_title=f'Store title {i}', in_stock=True)

    def fresh(self, i):
        """Reload row i from the database."""
        return CurrentPrice.objects.get(id=self.rows[i].id)


class NewtypeScraperTests(FeedTestBase):
    """Newtype: prices and stock refresh for every row, the affiliate link never changes."""

    slug = 'newtype'
    urls = (NT_URL, NT_URL_2)

    def listing(self, method, url, body):
        """Kits stream in two pages (cursor), figures stream empty."""
        if body['browseHandle'] == 'type-figure':
            return nt_page([])
        if body.get('cursor') == 'c1':
            return nt_page([nt_node('MG-SAZABI-VER-KA', '64.50', False)])
        return nt_page([nt_node('hg-zaku-ii', '18.99'), nt_node('other', '9.99')], 'c1')

    def test_handle_is_read_from_the_stored_link(self):
        """The handle comes from /p/<id>/h/<handle>; other shapes are refused."""
        scraper = NewtypeScraper()
        self.assertEqual(scraper.key_from_url(NT_URL), 'hg-zaku-ii')
        self.assertIsNone(scraper.key_from_url('https://newtype.us/search?q=zaku'))
        self.assertIsNone(scraper.key_from_url(''))

    def test_run_updates_price_and_stock_and_keeps_the_link(self):
        """Price and stock change; URL (with ?ref=thxtgaho) and title stay byte for byte."""
        result = wire(NewtypeScraper(), self.listing).run()
        self.assertEqual((result.status, result.updated, result.went_out), ('success', 2, 1))
        zaku, sazabi = self.fresh(0), self.fresh(1)
        self.assertEqual((zaku.price, zaku.in_stock), (Decimal('18.99'), True))
        self.assertEqual((sazabi.price, sazabi.in_stock), (Decimal('64.50'), False))
        self.assertEqual([zaku.url, sazabi.url], [NT_URL, NT_URL_2])
        self.assertEqual(zaku.listing_title, 'Store title 0')
        self.assertEqual(ScrapeJob.objects.get().status, 'success')

    def test_only_the_listing_api_is_called_when_every_row_is_listed(self):
        """No product page (so no affiliate link) is requested; page 2 sends the cursor."""
        scraper = wire(NewtypeScraper(), self.listing)
        scraper.run()
        self.assertEqual({url for _, url, _ in scraper.calls}, {newtype.API_URL})
        self.assertIn('c1', [body.get('cursor') for _, _, body in scraper.calls])

    def test_rows_missing_from_the_listing_are_looked_up_on_their_page(self):
        """Found on its page: refreshed. 404: blanked. Pages are opened without ?ref=."""
        self.rows.append(self.add_row(NT_URL.replace('hg-zaku-ii', 'page-kit'), 2))
        self.rows.append(self.add_row(NT_URL.replace('hg-zaku-ii', 'gone-kit'), 3))

        def answer(method, url, body):
            if url.endswith('/h/page-kit'):
                return page_html('31.50', 'OutOfStock')
            if url.endswith('/h/gone-kit'):
                return 404, b'', None
            return self.listing(method, url, body)
        scraper = wire(NewtypeScraper(), answer)
        result = scraper.run()
        self.assertEqual((result.status, result.blanked, result.unseen), ('success', 1, 0))
        self.assertEqual((self.fresh(2).price, self.fresh(2).in_stock), (Decimal('31.50'), False))
        self.assertEqual((self.fresh(3).price, self.fresh(3).in_stock), (None, False))
        self.assertEqual([self.fresh(i).url for i in range(4)], [r.url for r in self.rows])
        pages = [url for _, url, _ in scraper.calls if url != newtype.API_URL]
        self.assertEqual(len(pages), 2)
        self.assertTrue(all('?' not in url and 'ref=' not in url for url in pages))
        self.assertEqual(len(result.lookups), 2)

    def test_a_page_without_product_data_is_left_alone(self):
        """A lookup that finds no price on the page changes nothing for that row and is noted."""
        self.rows.append(self.add_row(NT_URL.replace('hg-zaku-ii', 'odd-kit'), 2))

        def answer(method, url, body):
            return (200, b'<html>no data</html>', None) if url.endswith('/h/odd-kit') else self.listing(method, url, body)
        result = wire(NewtypeScraper(), answer).run()
        self.assertEqual((result.status, result.unseen), ('success', 1))
        self.assertEqual(self.fresh(2).price, Decimal('20.00'))
        self.assertIn('lookup-unclear', ScrapeJob.objects.get().errors)

    def test_page_data_is_read_like_the_listing(self):
        """In stock and pre-order count as buyable; sold out does not."""
        read = NewtypeScraper.item_from_page
        self.assertEqual(read(page_html('14.00', 'InStock')[1].decode()), gundam_feed.FeedItem(Decimal('14.00'), True))
        self.assertTrue(read(page_html('14.00', 'PreOrder')[1].decode()).in_stock)
        self.assertFalse(read(page_html('14.00', 'OutOfStock')[1].decode()).in_stock)
        self.assertIsNone(read('<html></html>'))

    def test_a_block_changes_nothing(self):
        """A 403 on any page stops the run at once: no row changes, the job fails."""
        def answer(method, url, body):
            return (403, b'', None) if body.get('cursor') else self.listing(method, url, body)
        result = wire(NewtypeScraper(), answer).run()
        self.assertEqual(result.status, 'failed')
        self.assertIn('403', result.reason)
        self.assertEqual([self.fresh(0).price, self.fresh(1).price], [Decimal('20.00')] * 2)
        self.assertEqual(ScrapeJob.objects.get().status, 'failed')

    def test_a_429_is_waited_out_once(self):
        """One 429: wait the Retry-After time, then carry on and succeed."""
        refused = []

        def answer(method, url, body):
            if not refused:
                refused.append(1)
                return 429, b'', '60'
            return self.listing(method, url, body)
        self.assertEqual(wire(NewtypeScraper(), answer).run().status, 'success')
        self.assertTrue(any(call.args[0] >= 60 for call in self.sleep.call_args_list))
        self.assertEqual(self.fresh(0).price, Decimal('18.99'))

    def test_a_second_429_or_a_long_wait_stops_the_run(self):
        """Refused again after waiting, or asked to wait too long: stop, nothing changed."""
        for retry_after, expected_calls in (('60', 2), ('3600', 1)):
            scraper = wire(NewtypeScraper(), lambda method, url, body, ra=retry_after: (429, b'', ra))
            self.assertEqual(scraper.run().status, 'failed')
            self.assertEqual(len(scraper.calls), expected_calls)
        self.assertEqual(self.fresh(0).price, Decimal('20.00'))

    def test_a_server_error_is_retried(self):
        """One 500 answer is retried and the run still succeeds."""
        failures = []

        def answer(method, url, body):
            if not failures:
                failures.append(1)
                return 500, b'', None
            return self.listing(method, url, body)
        self.assertEqual(wire(NewtypeScraper(), answer).run().status, 'success')
        self.assertEqual(self.fresh(0).price, Decimal('18.99'))

    def test_a_catalogue_missing_most_rows_changes_nothing(self):
        """If under half of our handles are in the catalogue, the store changed something: no writes."""
        result = wire(NewtypeScraper(), lambda method, url, body: nt_page([nt_node('unrelated', '5.00')])).run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(self.fresh(0).price, Decimal('20.00'))

    def test_unpriced_listing_is_blanked(self):
        """Listed without a price: blanked through the guard, link kept."""
        def answer(method, url, body):
            if body['browseHandle'] == 'type-figure':
                return nt_page([])
            return nt_page([nt_node('hg-zaku-ii', None), nt_node('mg-sazabi-ver-ka', '64.50')])
        result = wire(NewtypeScraper(), answer).run()
        self.assertEqual((result.status, result.blanked), ('success', 1))
        zaku = self.fresh(0)
        self.assertEqual((zaku.price, zaku.in_stock, zaku.url), (None, False, NT_URL))

    def test_manual_override_keeps_its_stock(self):
        """manual_url_override rows get the new price but keep the stock flag set by hand."""
        CurrentPrice.objects.filter(id=self.rows[1].id).update(manual_url_override=True)
        wire(NewtypeScraper(), self.listing).run()
        sazabi = self.fresh(1)
        self.assertEqual((sazabi.price, sazabi.in_stock), (Decimal('64.50'), True))

    def test_dry_run_writes_nothing(self):
        """A dry run reads the store, reports the changes and saves nothing (no ScrapeJob either)."""
        result = wire(NewtypeScraper(), self.listing).run(dry_run=True)
        self.assertEqual((result.status, result.updated), ('success', 2))
        self.assertEqual([self.fresh(0).price, self.fresh(1).price], [Decimal('20.00')] * 2)
        self.assertFalse(ScrapeJob.objects.exists())

    def test_robots_txt_disallowing_the_feed_stops_before_asking(self):
        """robots.txt says no to the listing API: it is never called and nothing changes."""
        robots = (200, b'User-agent: *\nDisallow: /api/\n', None)
        scraper = wire(NewtypeScraper(), self.listing, robots=robots)
        self.assertEqual(scraper.run().status, 'failed')
        self.assertEqual(scraper.calls, [])
        self.assertIn('robots.txt disallows /api/collection-filter', ScrapeJob.objects.get().errors)
        self.assertEqual(self.fresh(0).price, Decimal('20.00'))

    def test_robots_txt_disallowing_lookups_skips_them(self):
        """Listing allowed, product pages disallowed: the missing row is left as it is."""
        def answer(method, url, body):
            return nt_page([nt_node('hg-zaku-ii', '18.99')] if body['browseHandle'] == 'type-model_kit' else [])
        scraper = wire(NewtypeScraper(), answer, robots=(200, b'User-agent: *\nDisallow: /p/\n', None))
        self.assertEqual(scraper.run().status, 'success')
        self.assertEqual([url for _, url, _ in scraper.calls], [newtype.API_URL] * 2)
        self.assertEqual((self.fresh(0).price, self.fresh(1).price), (Decimal('18.99'), Decimal('20.00')))
        self.assertIn('lookup-skipped', ScrapeJob.objects.get().errors)

    def test_robots_txt_crawl_delay_is_used_and_read_once(self):
        """A Crawl-delay longer than our gap becomes the gap; robots.txt is read once per run."""
        robots = (200, b'User-agent: *\nCrawl-delay: 20\nDisallow: /cart\n', None)
        scraper = wire(NewtypeScraper(), self.listing, robots=robots)
        self.assertEqual(scraper.run().status, 'success')
        self.assertEqual(len(scraper.robots_calls), 1)
        gaps = [call.args[0] for call in self.sleep.call_args_list]
        self.assertTrue(gaps and all(gap >= 20 for gap in gaps))

    def test_unreadable_robots_txt_or_huge_delay_stops_the_run(self):
        """robots.txt down (5xx), blocked, or asking for an hour between requests: no crawling."""
        for robots in ((500, b'', None), (403, b'', None), (200, b'User-agent: *\nCrawl-delay: 3600\n', None)):
            scraper = wire(NewtypeScraper(), self.listing, robots=robots)
            self.assertEqual(scraper.run(dry_run=True).status, 'failed')
            self.assertEqual(scraper.calls, [])


class RobotsRulesTests(SimpleTestCase):
    """robots.txt matching: longest rule wins, Allow wins ties, our own group beats "*"."""

    def test_usa_gundam_store_shape(self):
        """'Allow: /' first does not open /admin; the feed and .js addresses stay allowed."""
        rules = gundam_feed.RobotsRules('User-agent: *\nAllow: /\nDisallow: /admin\n'
                                        'Disallow: /collections/*sort_by*\nDisallow: /collections/*filter*&*filter*\n')
        self.assertTrue(rules.allows('/collections/rg/products.json?limit=250&page=2'))
        self.assertTrue(rules.allows('/products/hguc-191.js'))
        self.assertFalse(rules.allows('/admin'))
        self.assertFalse(rules.allows('/collections/rg?sort_by=price'))

    def test_newtype_shape(self):
        """Named bot groups do not apply to us; the API and product pages are allowed."""
        rules = gundam_feed.RobotsRules('User-agent: *\nDisallow: /policies/\nDisallow: /search\nAllow: /search/\n'
                                        'Disallow: */collections/*filter*&*filter*\n\n'
                                        'User-agent: Nutch\nDisallow: /\n\nUser-agent: AhrefsBot\nCrawl-delay: 10\n')
        self.assertTrue(rules.allows('/api/collection-filter'))
        self.assertTrue(rules.allows('/p/AbCd/h/hg-zaku-ii'))
        self.assertFalse(rules.allows('/policies/terms-of-service'))
        self.assertTrue(rules.allows('/search/'))
        self.assertIsNone(rules.crawl_delay)

    def test_our_group_wins_and_end_anchor(self):
        """A catalog-check group replaces "*"; "$" anchors the end; a longer Allow beats a Disallow."""
        rules = gundam_feed.RobotsRules('User-agent: *\nDisallow:\n\nUser-agent: catalog-check\n'
                                        'Disallow: /*.json$\nAllow: /collections/*.json$\nCrawl-delay: 20\n')
        self.assertFalse(rules.allows('/x/a.json'))
        self.assertTrue(rules.allows('/collections/a.json'))
        self.assertTrue(rules.allows('/x/a.json?page=1'))
        self.assertEqual(rules.crawl_delay, 20)
        self.assertTrue(gundam_feed.RobotsRules('').allows('/anything'))


class USAGundamStoreScraperTests(FeedTestBase):
    """USA Gundam Store: collection feeds, paging, and single-product look-ups."""

    slug = 'usa-gundam-store'
    urls = (UGS_URL, 'https://www.usagundamstore.com/products/filler-0', 'https://www.usagundamstore.com/products/extra',
            'https://www.usagundamstore.com/products/removed-kit', 'https://www.usagundamstore.com/products/moved-kit')

    @staticmethod
    def product(handle, prices, available):
        """One product the way a Shopify collection feed returns it."""
        return {'handle': handle, 'variants': [{'price': p, 'available': available} for p in prices]}

    def answer(self, method, url, body):
        """First collection has a full page (forces page 2); removed-kit is 404; moved-kit found by look-up."""
        if url.endswith('/products/removed-kit.js'):
            return 404, b'', None
        if url.endswith('/products/moved-kit.js'):
            return ok({'available': True, 'variants': [{'price': 2599}]})
        if url == usa_gundam_store.FEED_URL.format(usa_gundam_store.COLLECTIONS[0], 1):
            filler = [self.product(f'filler-{i}', ['1.00'], True) for i in range(249)]
            return ok({'products': filler + [self.product('hguc-191-rx-78-2-gundam', ['15.99', '13.99'], False)]})
        if url == usa_gundam_store.FEED_URL.format(usa_gundam_store.COLLECTIONS[0], 2):
            return ok({'products': [self.product('extra', ['2.00'], True)]})
        return ok({'products': []})

    def test_handle_is_read_from_the_stored_link(self):
        """The handle comes from /products/<handle>."""
        scraper = USAGundamStoreScraper()
        self.assertEqual(scraper.key_from_url(UGS_URL), 'hguc-191-rx-78-2-gundam')
        self.assertIsNone(scraper.key_from_url('https://www.usagundamstore.com/collections/rg'))

    def test_run_reads_pages_looks_up_missing_and_keeps_links(self):
        """Lowest variant price + any-available stock; 404 look-up blanks; .js prices are cents."""
        scraper = wire(USAGundamStoreScraper(), self.answer)
        result = scraper.run()
        self.assertEqual((result.status, result.blanked), ('success', 1))
        self.assertEqual((self.fresh(0).price, self.fresh(0).in_stock), (Decimal('13.99'), False))
        self.assertEqual((self.fresh(2).price, self.fresh(2).in_stock), (Decimal('2.00'), True))
        self.assertEqual((self.fresh(3).price, self.fresh(3).in_stock), (None, False))
        self.assertEqual((self.fresh(4).price, self.fresh(4).in_stock), (Decimal('25.99'), True))
        self.assertEqual([self.fresh(i).url for i in range(5)], list(self.urls))
        requested = [url for _, url, _ in scraper.calls]
        self.assertIn(usa_gundam_store.FEED_URL.format(usa_gundam_store.COLLECTIONS[0], 2), requested)
        self.assertEqual(len(requested), len(usa_gundam_store.COLLECTIONS) + 1 + 2)

    def test_a_missing_collection_is_noted_not_fatal(self):
        """A 404 collection is skipped with a note; the run still succeeds."""
        def answer(method, url, body):
            return (404, b'', None) if usa_gundam_store.COLLECTIONS[-1] in url else self.answer(method, url, body)
        self.assertEqual(wire(USAGundamStoreScraper(), answer).run().status, 'success')
        self.assertIn('collection-gone', ScrapeJob.objects.get().errors)

    def test_a_blocked_collection_changes_nothing(self):
        """A 403 on a collection page stops the run with no writes."""
        def answer(method, url, body):
            return (403, b'', None) if usa_gundam_store.COLLECTIONS[3] in url else self.answer(method, url, body)
        self.assertEqual(wire(USAGundamStoreScraper(), answer).run().status, 'failed')
        self.assertEqual([self.fresh(i).price for i in range(5)], [Decimal('20.00')] * 5)


GT_URL = 'https://galactictoys.com/products/hg-zaku-ii'
SOVRN_URL = 'https://sovrn.co/1332vpb'
GT_TEST_KEY = 'n4Ni-HpISpVObnQMW0wOhCKROaIKqKtW_2ZYb2p9KcU'  # RFC 9421 public test key, never ours


@override_settings(WEB_BOT_AUTH_KEY=GT_TEST_KEY)
class GalacticToysScraperTests(FeedTestBase):
    """Galactic Toys: signed requests, the pre-order rule and the Sovrn short-link row."""

    slug = 'galactic-toys'
    urls = (GT_URL, SOVRN_URL, 'https://galactictoys.com/products/mg-preorder-kit',
            'https://galactictoys.com/products/removed-kit')

    @staticmethod
    def product(handle, price, title='Kit'):
        """One product the way the Shopify collection feed returns it."""
        return {'handle': handle, 'title': title, 'variants': [{'price': price, 'available': True}]}

    def answer(self, method, url, body):
        """The Gundam collection on one short page; removed-kit is 404 on its own page."""
        if url.endswith('/products/removed-kit.js'):
            return 404, b'', None
        if url == galactic_toys.BASE_URL + '/collections/gundam-test/products.json?limit=250&page=1':
            return ok({'products': [
                self.product('hg-zaku-ii', '12.46'),
                self.product(galactic_toys.SHORT_LINKS[SOVRN_URL], '71.40'),
                self.product('mg-preorder-kit', '55.00', title='PRE-ORDER MG Kit (Ships March)'),
            ]})
        return 404, b'', None

    def test_handles_including_the_sovrn_short_link(self):
        """The Sovrn link maps to its known handle; product links give their own."""
        scraper = GalacticToysScraper()
        self.assertEqual(scraper.key_from_url(GT_URL), 'hg-zaku-ii')
        self.assertEqual(scraper.key_from_url(SOVRN_URL), galactic_toys.SHORT_LINKS[SOVRN_URL])
        self.assertIsNone(scraper.key_from_url('https://sovrn.co/unknown'))

    def test_run_refreshes_rows_and_never_touches_links(self):
        """Prices refresh (the Sovrn row too), pre-orders are out of stock, a 404 blanks, links stay."""
        scraper = wire(GalacticToysScraper(), self.answer)
        result = scraper.run()
        self.assertEqual((result.status, result.blanked), ('success', 1))
        self.assertEqual((self.fresh(0).price, self.fresh(0).in_stock), (Decimal('12.46'), True))
        self.assertEqual((self.fresh(1).price, self.fresh(1).in_stock), (Decimal('71.40'), True))
        self.assertEqual((self.fresh(2).price, self.fresh(2).in_stock), (Decimal('55.00'), False))
        self.assertEqual((self.fresh(3).price, self.fresh(3).in_stock), (None, False))
        self.assertEqual([self.fresh(i).url for i in range(4)], list(self.urls))

    @override_settings(WEB_BOT_AUTH_KEY='')
    def test_without_a_key_the_store_is_not_contacted(self):
        """No signing key: the run fails before any request, robots.txt included."""
        scraper = wire(GalacticToysScraper(), self.answer)
        self.assertEqual(scraper.run().status, 'failed')
        self.assertEqual((scraper.calls, scraper.robots_calls), ([], []))
        self.assertIn('WEB_BOT_AUTH_KEY', ScrapeJob.objects.get().errors)
        self.assertEqual(self.fresh(0).price, Decimal('20.00'))

    def test_every_request_is_signed(self):
        """The real http() adds the three Web Bot Auth headers, and the signature verifies."""
        sent = []

        class Answer:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{}'

        def fake_urlopen(request, timeout):
            sent.append(request)
            return Answer()
        with mock.patch.object(gundam_feed.urllib.request, 'urlopen', fake_urlopen):
            GalacticToysScraper().http('GET', 'https://galactictoys.com/robots.txt')
        headers = {name.lower(): value for name, value in sent[0].header_items()}
        self.assertEqual(headers['signature-agent'], '"https://thrifthammer.com"')
        self.assertIn('tag="web-bot-auth"', headers['signature-input'])
        self.assertEqual(headers['user-agent'], gundam_feed.USER_AGENT)
        params = headers['signature-input'].split('=', 1)[1]
        signature = base64.b64decode(headers['signature'][len('sig1=:'):-1])
        base = web_bot_auth.signature_base([('"@authority"', 'galactictoys.com'),
                                            ('"signature-agent"', '"https://thrifthammer.com"')], params)
        public = web_bot_auth.public_key(web_bot_auth.seed_from_text(GT_TEST_KEY))
        self.assertTrue(web_bot_auth.verify(public, base.encode('ascii'), signature))


class CommandTests(TestCase):
    """update_gundam_retailer_prices runs each retailer and fails loudly."""

    def test_one_failure_does_not_stop_the_other_and_fails_the_command(self):
        """Newtype crashing (no retailer row) still lets USA Gundam Store run, then the command errors."""
        Retailer.objects.create(name='usa-gundam-store', slug='usa-gundam-store', website='https://example.test')
        out = StringIO()
        with self.assertRaises(CommandError):
            call_command('update_gundam_retailer_prices', stdout=out, stderr=StringIO())
        self.assertIn('usa-gundam-store: success', out.getvalue())
        self.assertNotIn('galactic-toys', out.getvalue())  # only runs when named
        self.assertIn('the store was not contacted', ScrapeJob.objects.get().errors)

    def test_new_files_never_write_a_url(self):
        """The same AST rule as the affiliate tests, applied to the new command and scraper files."""
        rule = affiliate_tests.ScrapersNeverWriteUrlsTest()
        base = Path(__file__).resolve().parent.parent
        for name in ('gundam/management/commands/update_gundam_retailer_prices.py',
                     'scrapers/retailers/gundam_feed.py', 'scrapers/retailers/newtype.py',
                     'scrapers/retailers/usa_gundam_store.py', 'scrapers/retailers/galactic_toys.py',
                     'scrapers/web_bot_auth.py', 'scrapers/views.py'):
            tree = ast.parse((base / name).read_text(encoding='utf-8'))
            self.assertEqual(rule._violations(tree), [], name)
