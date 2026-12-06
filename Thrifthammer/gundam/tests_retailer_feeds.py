"""
Tests for the Gundam catalogue-feed scrapers (Newtype, USA Gundam Store, Galactic Toys,
Gundam Place Store, HobbyLink Japan, Gundam Planet) and their command.

No network: every store answer comes from a fake ``http``. Run with
    python manage.py test gundam.tests_retailer_feeds --settings=thrifthammer.test_settings
"""

import ast
import base64
import gzip
import io
import json
import urllib.error
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest import mock
from urllib.parse import unquote

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase, override_settings

from gundam.models import CurrentPrice, Product
from products import tests_affiliate_protection as affiliate_tests
from products.models import Retailer
from scrapers.models import ScrapeJob
from scrapers import web_bot_auth
from scrapers.retailers import (
    galactic_toys, gundam_feed, gundam_place_store, gundam_planet, hobbylink_japan, newtype, usa_gundam_store,
)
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


GPS = gundam_place_store.BASE_URL
# The "User-agent: *" rules of the store's robots.txt (read 2026-12-04), the part that applies to us.
GPS_ROBOTS = (
    'User-agent: *\nDisallow: /admin\nDisallow: /cart\nDisallow: /checkout\nDisallow: /carts\nDisallow: /account\n'
    'Disallow: /collections/*sort_by*\nDisallow: /collections/*+*\nDisallow: */collections/*filter*&*filter*\n'
    'Disallow: /collections/*?*page=*\nDisallow: /collections/*?*cursor=*\nDisallow: /collections/*?*phcursor=*\n'
    'Disallow: /collections/*?*direction=*\nDisallow: /collections/*?*sortKey=*\n'
    'Disallow: /collections/*?*reverse=*\nDisallow: /collections/*?*countryIsoCode=*\n'
    'Disallow: /policies/\nDisallow: /search\nAllow: /search/\nDisallow: /search/?*\n\n'
    'User-agent: AhrefsBot\nCrawl-delay: 10\n'
)


class Deferred:
    """A value the page streams later (a turbo-stream promise)."""

    def __init__(self, ident, value):
        """Keep the promise id and its value."""
        self.ident, self.value = ident, value


def turbo_stream(root):
    """Encode ``root`` the way React Router streams loader data (flat values, deferred lines)."""
    values, later = [], []

    def ref(value):
        if value is None:
            return -5
        index = len(values)
        values.append(None)
        if isinstance(value, Deferred):
            values[index] = ['P', value.ident]
            later.append(value)
        elif isinstance(value, dict):
            values[index] = {f'_{ref(key)}': ref(item) for key, item in value.items()}
        elif isinstance(value, list):
            values[index] = [ref(item) for item in value]
        else:
            values[index] = value
        return index
    ref(root)
    text = json.dumps(list(values)) + '\n'
    for deferred in later:
        start = len(values)
        ref(deferred.value)
        text += f'P{deferred.ident}:' + json.dumps(values[start:]) + '\n'
    return text


def gps_page(loader, schema=None):
    """A store page: the data stream split over two enqueue calls, plus optional schema.org JSON."""
    text = turbo_stream({'loaderData': loader, 'actionData': None, 'errors': None})
    half = len(text) // 2
    calls = ''.join(f'<script>window.__reactRouterContext.streamController.enqueue({json.dumps(part)});</script>'
                    for part in (text[:half], text[half:]))
    ld = f'<script type="application/ld+json">{json.dumps(schema)}</script>' if schema else ''
    return f'<html><body>{ld}<div>Store page</div>{calls}</body></html>'.encode('utf-8')


def gps_node(handle, price, available=True, more=()):
    """One product node with one variant (price, available for sale), plus ``more`` (price, available) variants."""
    return {'handle': handle, 'title': handle.upper(), 'variants': {'nodes': [
        {'availableForSale': ok_to_buy, 'price': {'amount': amount, 'currencyCode': 'USD'}}
        for amount, ok_to_buy in ((price, available), *more)]}}


def gps_collection(nodes, deferred=True):
    """A collection page answer; the collection data streams later when ``deferred``."""
    data = {'collection': {'handle': 'c', 'products': {'nodes': nodes, 'pageInfo': {'hasNextPage': False}}}}
    route = Deferred(7, data) if deferred else data
    return 200, gps_page({'root': {'shop': 'x'}, gundam_place_store.COLLECTION_ROUTE: route}), None


def gps_schema(*offers):
    """A schema.org CollectionPage listing (handle, price, availability) offers."""
    return {'@type': 'CollectionPage', 'mainEntity': {'@type': 'ItemList', 'itemListElement': [
        {'@type': 'ListItem', 'item': {'@type': 'Product', 'url': f'{GPS}/products/{handle}',
                                       'offers': {'@type': 'Offer', 'price': price,
                                                  'availability': f'https://schema.org/{availability}'}}}
        for handle, price, availability in offers]}}


class GundamPlaceStoreReadingTests(SimpleTestCase):
    """The page data stream and the schema.org cross-check."""

    def test_stream_decodes_objects_nulls_and_deferred_values(self):
        """Nested objects, nulls and a value streamed later all come back as sent."""
        root = gundam_place_store.read_stream(gps_page({'a': Deferred(3, {'b': [1, None, 'x']}), 'n': None}).decode())
        self.assertEqual(root['loaderData'], {'a': {'b': [1, None, 'x']}, 'n': None})

    def test_a_page_without_a_stream_is_refused(self):
        """No data stream at all raises ValueError."""
        with self.assertRaises(ValueError):
            gundam_place_store.read_stream('<html>maintenance</html>')

    def test_collection_nodes_agree_with_schema_org(self):
        """Matching schema.org offers pass; a different price or stock flag stops the read."""
        nodes = [gps_node('kit-a', '12.99', True), gps_node('kit-b', '30.00', False)]
        page = gps_page({gundam_place_store.COLLECTION_ROUTE: {'collection': {'products': {'nodes': nodes}}}},
                        gps_schema(('kit-a', '12.99', 'InStock'), ('kit-b', '30.00', 'OutOfStock')))
        self.assertEqual(len(gundam_place_store.collection_nodes(page.decode())), 2)
        for bad in (('kit-a', '11.99', 'InStock'), ('kit-b', '30.00', 'InStock')):
            page = gps_page({gundam_place_store.COLLECTION_ROUTE: {'collection': {'products': {'nodes': nodes}}}},
                            gps_schema(bad))
            with self.assertRaises(ValueError):
                gundam_place_store.collection_nodes(page.decode())

    def test_stock_and_price_rules(self):
        """Lowest variant price; in stock when any variant can be bought (pre-orders included)."""
        item = gundam_place_store.item_from_node(gps_node('k', '50.00', False, more=[('45.00', True)]))
        self.assertEqual((item.price, item.in_stock), (Decimal('45.00'), True))
        item = gundam_place_store.item_from_node(gps_node('k', '9.99', False))
        self.assertEqual((item.price, item.in_stock), (Decimal('9.99'), False))

    def test_robots_rules_allow_only_plain_pages(self):
        """The store's rules: plain collection and product pages yes; sorted, paged or country views no."""
        rules = gundam_feed.RobotsRules(GPS_ROBOTS)
        self.assertTrue(rules.allows('/collections/high-grade'))
        self.assertTrue(rules.allows('/products/mg-v-dash-gundam-ver-ka'))
        for path in ('/collections/high-grade?sortKey=TITLE&reverse=true', '/collections/high-grade?page=2',
                     '/collections/gundams?after=abc&cursor=x', '/collections/high-grade?countryIsoCode=US',
                     '/search?q=zaku', '/cart'):
            self.assertFalse(rules.allows(path), path)
        self.assertIsNone(rules.crawl_delay)


@override_settings(WEB_BOT_AUTH_KEY=GT_TEST_KEY)
class GundamPlaceStoreScraperTests(FeedTestBase):
    """Gundam Place Store: plain pages only, look-ups for the rest, moved pages reported, links kept."""

    slug = 'gundam-place-store'
    urls = tuple(f'{GPS}/products/{h}' for h in (
        'hg-zaku-ii', 'mg-sazabi', 'rg-nu', 'old-hgbf-kit', 'removed-kit', 'renamed-kit'))

    def answer(self, method, url, body):
        """Two collections; old-hgbf-kit on its own page; removed-kit 404; renamed-kit redirects."""
        pages = {
            f'{GPS}/collections/gundams': gps_collection(
                [gps_node('hg-zaku-ii', '18.99', True), gps_node('mg-sazabi', '60.00', False)]),
            f'{GPS}/collections/high-grade': gps_collection([gps_node('rg-nu', '41.00', True)], deferred=False),
            f'{GPS}/products/old-hgbf-kit': (200, gps_page({gundam_place_store.PRODUCT_ROUTE: {
                'product': gps_node('old-hgbf-kit', '22.99', True)}}), None),
            f'{GPS}/products/removed-kit': (404, b'not found', None),
        }
        if url == f'{GPS}/products/renamed-kit':
            self.scraper.last_location = f'{GPS}/products/renamed-kit-v2'
            return 301, b'', None
        return pages.get(url, (404, b'', None))

    def make(self, answer=None):
        """A scraper with two collections, wired to the fake store (robots.txt = the real rules)."""
        self.scraper = gundam_place_store.GundamPlaceStoreScraper()
        self.scraper.collections = ('gundams', 'high-grade')
        return wire(self.scraper, answer or self.answer, robots=(200, GPS_ROBOTS.encode(), None))

    def test_handle_is_read_from_the_stored_link(self):
        """Product links give their handle (percent-encoding undone); other links give None."""
        scraper = gundam_place_store.GundamPlaceStoreScraper()
        self.assertEqual(scraper.key_from_url(f'{GPS}/products/HG-Zaku-II'), 'hg-zaku-ii')
        self.assertEqual(scraper.key_from_url(f'{GPS}/products/tallgeese-%E2%85%B1'), 'tallgeese-ⅱ')
        self.assertIsNone(scraper.key_from_url('https://example.test/products/hg-zaku-ii'))
        self.assertIsNone(scraper.key_from_url(f'{GPS}/collections/gundams'))

    def test_run_refreshes_every_row_and_never_touches_links(self):
        """Collections refresh 3 rows, one is looked up, 404 blanks, a redirect is reported and left alone."""
        result = self.make().run()
        self.assertEqual((result.status, result.rows, result.found, result.unseen, result.blanked),
                         ('success', 6, 5, 1, 1))
        self.assertEqual([(self.fresh(i).price, self.fresh(i).in_stock) for i in range(6)], [
            (Decimal('18.99'), True), (Decimal('60.00'), False), (Decimal('41.00'), True),
            (Decimal('22.99'), True), (None, False), (Decimal('20.00'), True)])
        self.assertEqual([self.fresh(i).url for i in range(6)], list(self.urls))
        moved = [line for line in result.lookups if 'renamed-kit' in line]
        self.assertIn('MOVED', moved[0])
        self.assertIn('renamed-kit-v2', moved[0])

    def test_only_plain_allowed_addresses_are_requested(self):
        """Every request is a plain address the robots rules allow; rows seen in a collection are not looked up."""
        scraper = self.make()
        scraper.run()
        rules = gundam_feed.RobotsRules(GPS_ROBOTS)
        paths = [url[len(GPS):] for _, url, _ in scraper.calls]
        self.assertEqual(paths, ['/collections/gundams', '/collections/high-grade', '/products/old-hgbf-kit',
                                 '/products/removed-kit', '/products/renamed-kit'])
        self.assertTrue(all(rules.allows(path) and '?' not in path for path in paths))
        self.assertEqual(scraper.robots_calls, [f'{GPS}/robots.txt'])

    def test_a_changed_page_format_changes_nothing(self):
        """A collection page without its data stream stops the run before any write."""
        def answer(method, url, body):
            return (200, b'<html>new design</html>', None) if 'high-grade' in url else self.answer(method, url, body)
        result = self.make(answer).run()
        self.assertEqual(result.status, 'failed')
        self.assertIn('page format may have changed', ScrapeJob.objects.get().errors)
        self.assertEqual([self.fresh(i).price for i in range(6)], [Decimal('20.00')] * 6)

    def test_a_block_changes_nothing(self):
        """A 403 on a collection stops the run; nothing is written."""
        def answer(method, url, body):
            return (403, b'', None) if 'high-grade' in url else self.answer(method, url, body)
        self.assertEqual(self.make(answer).run().status, 'failed')
        self.assertEqual([self.fresh(i).price for i in range(6)], [Decimal('20.00')] * 6)

    def test_a_missing_collection_is_noted_not_fatal(self):
        """A collection the store removed (404) is noted; its rows are looked up instead."""
        def answer(method, url, body):
            if url.endswith('/collections/high-grade'):
                return 404, b'', None
            if url.endswith('/collections/gundams'):
                return gps_collection([gps_node('hg-zaku-ii', '18.99'), gps_node('mg-sazabi', '60.00', False),
                                       gps_node('old-hgbf-kit', '22.99')])
            return self.answer(method, url, body)
        scraper = self.make(answer)
        self.assertEqual(scraper.run().status, 'success')
        self.assertIn('[collection-gone] high-grade', ScrapeJob.objects.get().errors)
        self.assertIn(('GET', f'{GPS}/products/rg-nu', None), scraper.calls)

    def test_losing_most_rows_changes_nothing(self):
        """If the pages show under half of our rows (the store changed), the run stops before any write."""
        def answer(method, url, body):
            return (404, b'', None) if url.endswith('/collections/high-grade') else self.answer(method, url, body)
        self.assertEqual(self.make(answer).run().status, 'failed')
        self.assertEqual([self.fresh(i).price for i in range(6)], [Decimal('20.00')] * 6)

    def test_dry_run_writes_nothing(self):
        """A dry run reads the store and changes no row and no job."""
        result = self.make().run(dry_run=True)
        self.assertEqual((result.status, result.updated), ('success', 4))
        self.assertEqual([self.fresh(i).price for i in range(6)], [Decimal('20.00')] * 6)
        self.assertFalse(ScrapeJob.objects.exists())

    @override_settings(WEB_BOT_AUTH_KEY='')
    def test_without_a_key_the_store_is_not_contacted(self):
        """No signing key: the run fails before any request, robots.txt included."""
        scraper = self.make()
        self.assertEqual(scraper.run().status, 'failed')
        self.assertEqual((scraper.calls, scraper.robots_calls), ([], []))
        self.assertIn('WEB_BOT_AUTH_KEY', ScrapeJob.objects.get().errors)

    def test_real_http_signs_unzips_and_never_follows_redirects(self):
        """http() sends the signature headers and gzip, unzips the answer, returns a 301 with its target."""
        scraper = gundam_place_store.GundamPlaceStoreScraper()
        sent = []

        class Answer:
            status = 200
            headers = {'Content-Encoding': 'gzip'}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return gzip.compress(b'<html>ok</html>')

        def fake_open(request, timeout):
            sent.append(request)
            if request.full_url.endswith('/moved'):
                raise urllib.error.HTTPError(request.full_url, 301, 'Moved', {'Location': f'{GPS}/products/new'},
                                             io.BytesIO(b''))
            return Answer()
        scraper.opener.open = fake_open
        self.assertEqual(scraper.http('GET', f'{GPS}/collections/gundams')[:2], (200, b'<html>ok</html>'))
        self.assertEqual(scraper.http('GET', f'{GPS}/products/moved')[0], 301)
        self.assertEqual(scraper.last_location, f'{GPS}/products/new')
        headers = {name.lower(): value for name, value in sent[0].header_items()}
        self.assertEqual(headers['signature-agent'], '"https://thrifthammer.com"')
        self.assertIn('tag="web-bot-auth"', headers['signature-input'])
        self.assertEqual((headers['user-agent'], headers['accept-encoding']), (gundam_feed.USER_AGENT, 'gzip'))
        self.assertIsNone(gundam_place_store._NoRedirect().redirect_request(None, None, 301, '', {}, 'x'))


GP = gundam_planet.BASE_URL
GP_ROBOTS = (  # the rules for * in www.gundamplanet.com/robots.txt as read 2026-12-04 (abridged, same paths)
    'User-agent: *\nAllow: /\nDisallow: /admin\nDisallow: /cart/\nDisallow: /checkout\nDisallow: /checkouts/\n'
    'Disallow: /orders\nDisallow: /account\nDisallow: /cart.js\nDisallow: /recommendations/products\n'
    'Disallow: /collections/*sort_by*\nDisallow: /collections/*+*\nDisallow: /collections/*filter*&*filter*\n'
    'Disallow: /*?*oseid=*\nDisallow: /*?*preview_theme_id=*\n')


def gp_product(handle, prices, available=True):
    """One product the way the Shopify collection feed returns it."""
    return {'handle': handle, 'title': 'Kit', 'variants': [{'price': p, 'available': available} for p in prices]}


@override_settings(WEB_BOT_AUTH_KEY=GT_TEST_KEY)
class GundamPlanetScraperTests(FeedTestBase):
    """Gundam Planet: the store-wide feed page by page, look-ups for the rest, signed requests, links kept."""

    slug = 'gundam-planet'
    urls = tuple(f'{GP}/products/{h}' for h in ('hg-zaku-ii', 'mg-sazabi', 'rg-nu', 'removed-kit'))

    def answer(self, method, url, body):
        """Page 1 is full (forces page 2); rg-nu only on its own page; removed-kit is 404."""
        if url == f'{GP}/collections/all/products.json?limit=250&page=1':
            filler = [gp_product(f'filler-{i}', ['1.00']) for i in range(249)]
            return ok({'products': filler + [gp_product('hg-zaku-ii', ['18.95'])]})
        if url == f'{GP}/collections/all/products.json?limit=250&page=2':
            return ok({'products': [gp_product('mg-sazabi', ['64.95', '59.95'], available=False)]})
        if url == f'{GP}/products/rg-nu.js':
            return ok({'available': True, 'variants': [{'price': 4195}]})
        return 404, b'', None

    def make(self, answer=None):
        """A scraper wired to the fake store (robots.txt = the real rules)."""
        return wire(gundam_planet.GundamPlanetScraper(), answer or self.answer, robots=(200, GP_ROBOTS.encode(), None))

    def test_handle_is_read_from_the_stored_link(self):
        """Gundam Planet product links give their handle; other sites and other pages give None."""
        scraper = gundam_planet.GundamPlanetScraper()
        self.assertEqual(scraper.key_from_url(f'{GP}/products/HG-Zaku-II'), 'hg-zaku-ii')
        self.assertEqual(scraper.key_from_url('https://gundamplanet.com/products/rg-nu'), 'rg-nu')
        self.assertIsNone(scraper.key_from_url('https://www.usagundamstore.com/products/rg-nu'))
        self.assertIsNone(scraper.key_from_url(f'{GP}/collections/all'))

    def test_run_refreshes_every_row_and_never_touches_links(self):
        """Feed rows refresh (lowest variant, any available), a look-up refreshes, a 404 blanks, links stay."""
        result = self.make().run()
        self.assertEqual((result.status, result.rows, result.found, result.blanked), ('success', 4, 4, 1))
        self.assertEqual([(self.fresh(i).price, self.fresh(i).in_stock) for i in range(4)], [
            (Decimal('18.95'), True), (Decimal('59.95'), False), (Decimal('41.95'), True), (None, False)])
        self.assertEqual([self.fresh(i).url for i in range(4)], list(self.urls))
        self.assertEqual([self.fresh(i).listing_title for i in range(4)], [f'Store title {i}' for i in range(4)])

    def test_only_allowed_addresses_are_requested(self):
        """Two feed pages, then one look-up per missing row; robots.txt allows every one."""
        scraper = self.make()
        scraper.run()
        paths = [url[len(GP):] for _, url, _ in scraper.calls]
        self.assertEqual(paths, ['/collections/all/products.json?limit=250&page=1',
                                 '/collections/all/products.json?limit=250&page=2',
                                 '/products/rg-nu.js', '/products/removed-kit.js'])
        rules = gundam_feed.RobotsRules(GP_ROBOTS)
        self.assertTrue(all(rules.allows(path) for path in paths))
        self.assertEqual(scraper.robots_calls, [f'{GP}/robots.txt'])

    def test_msrp_is_never_touched(self):
        """Some kits use the Gundam Planet price as MSRP; a refresh changes the row only, not the kit."""
        product = self.rows[0].product
        product.msrp = Decimal('25.00')
        product.save(update_fields=['msrp'])
        self.make().run()
        self.assertEqual(Product.objects.get(id=product.id).msrp, Decimal('25.00'))
        self.assertEqual(self.fresh(0).price, Decimal('18.95'))

    def test_a_block_changes_nothing(self):
        """A 403 on a feed page stops the run; nothing is written."""
        def answer(method, url, body):
            return (403, b'', None) if url.endswith('page=2') else self.answer(method, url, body)
        self.assertEqual(self.make(answer).run().status, 'failed')
        self.assertEqual([self.fresh(i).price for i in range(4)], [Decimal('20.00')] * 4)

    def test_dry_run_writes_nothing(self):
        """A dry run reads the store and changes no row and no job."""
        result = self.make().run(dry_run=True)
        self.assertEqual((result.status, result.updated, result.blanked), ('success', 3, 1))
        self.assertEqual([self.fresh(i).price for i in range(4)], [Decimal('20.00')] * 4)
        self.assertFalse(ScrapeJob.objects.exists())

    @override_settings(WEB_BOT_AUTH_KEY='')
    def test_without_a_key_the_store_is_not_contacted(self):
        """No signing key: the run fails before any request, robots.txt included."""
        scraper = self.make()
        self.assertEqual(scraper.run().status, 'failed')
        self.assertEqual((scraper.calls, scraper.robots_calls), ([], []))
        self.assertIn('WEB_BOT_AUTH_KEY', ScrapeJob.objects.get().errors)

    def test_every_request_is_signed(self):
        """The real http() adds the Web Bot Auth headers for Gundam Planet, and the signature verifies."""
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
            gundam_planet.GundamPlanetScraper().http('GET', f'{GP}/robots.txt')
        headers = {name.lower(): value for name, value in sent[0].header_items()}
        self.assertEqual(headers['user-agent'], gundam_feed.USER_AGENT)
        params = headers['signature-input'].split('=', 1)[1]
        signature = base64.b64decode(headers['signature'][len('sig1=:'):-1])
        base = web_bot_auth.signature_base([('"@authority"', 'www.gundamplanet.com'),
                                            ('"signature-agent"', '"https://thrifthammer.com"')], params)
        public = web_bot_auth.public_key(web_bot_auth.seed_from_text(GT_TEST_KEY))
        self.assertTrue(web_bot_auth.verify(public, base.encode('ascii'), signature))


HLJ = hobbylink_japan.BASE_URL
HLJ_ROBOTS = (  # hlj.com/robots.txt as read 2026-12-04
    'user-agent:*\nallow:/\ndisallow:/account/\ndisallow:/relatedproducts/\n'
    'disallow:/recommendproducts/\nallow:/account/login\nallow:/account/create\n')


def hlj_answer(status, price, yen):
    """One code's entry in the live price answer, shaped like HLJ's (every value a string)."""
    return {'sellPriceNoFormat': price, 'priceNoFormat': price, 'is_in_stock': True, 'stockStatusCode': status,
            'release_date': 'December 2026', 'JPYprice': yen, 'enMaker': 'Bandai', 'visibility_text': 'catalog'}


def hlj_codes(url):
    """The item codes one live price request asked for."""
    return unquote(url.split('item_codes=', 1)[1]).split(',')


class HobbyLinkJapanScraperTests(FeedTestBase):
    """HobbyLink Japan: USD live prices 24 codes at a time, HLJ's stock statuses, currency guard, links kept."""

    slug = 'hobbylink-japan'
    urls = tuple(f'{HLJ}/{h}' for h in (
        'hg-zaku-ii-bann30366', 'mg-sazabi-banh592422-up', 'rg-nu-banh600001', 'pg-unicorn-banh600002',
        'old-kit-ban953149', 'odd-kit-banh600003', 'removed-kit-bann10001', 'listed-kit-bann10002'))
    live = {
        'BANN30366': hlj_answer('instock', '18.61', '2500'),
        'BANH592422-UP': hlj_answer('backorder', '37.22', '5000'),
        'BANH600001': hlj_answer('outofstock', '26.05', '3500'),
        'BANH600002': hlj_answer('futurerelease', '100.50', '13500'),
        'BAN953149': hlj_answer('discontinued', '11.17', '1500'),
        'BANH600003': hlj_answer('newstatus', '9.99', '1340'),
    }

    def answer(self, method, url, body, live=None):
        """The endpoint answers for six codes; removed-kit's page is 404, listed-kit's page exists."""
        live = self.live if live is None else live
        if url.startswith(hobbylink_japan.PRICE_URL.format('')):
            return ok({code: live[code] for code in hlj_codes(url) if code in live})
        if url == f'{HLJ}/listed-kit-bann10002':
            return 200, b'<html>kit</html>', None
        return 404, b'', None

    def make(self, answer=None):
        """A scraper wired to the fake store (robots.txt = HLJ's real rules)."""
        return wire(hobbylink_japan.HobbyLinkJapanScraper(), answer or self.answer,
                    robots=(200, HLJ_ROBOTS.encode(), None))

    def with_live(self, **changes):
        """An answer function whose live prices differ from the default for some codes."""
        live = {**self.live, **{code.replace('_', '-'): value for code, value in changes.items()}}
        return lambda method, url, body: self.answer(method, url, body, live)

    def prices(self):
        """(price, in_stock) of every row, fresh from the database."""
        return [(self.fresh(i).price, self.fresh(i).in_stock) for i in range(len(self.urls))]

    def test_code_is_read_from_the_stored_link(self):
        """The code ends the link (relisting -up and reissue -2 kept); other links give None."""
        scraper = hobbylink_japan.HobbyLinkJapanScraper()
        self.assertEqual(scraper.key_from_url(f'{HLJ}/hg-zaku-ii-bann30366'), 'BANN30366')
        self.assertEqual(scraper.key_from_url(f'{HLJ}/mg-sazabi-banh592422-up'), 'BANH592422-UP')
        self.assertEqual(scraper.key_from_url('https://hlj.com/metal-robot-reissue-banc675392-2'), 'BANC675392-2')
        for url in (f'{HLJ}/search/?Word=zaku', f'{HLJ}/account/x-bann30366', 'https://www.nothlj.com/x-bann30366',
                    f'{HLJ}/no-code-here', ''):
            self.assertIsNone(scraper.key_from_url(url), url)

    def test_run_follows_hlj_statuses_and_keeps_links(self):
        """
        In stock, backorder and future release = in stock at HLJ's USD price; out of stock keeps
        its price; discontinued and a 404 page blank; an unknown status and a page with no live
        price stay unchanged and are reported.
        """
        result = self.make().run()
        self.assertEqual((result.status, result.rows, result.found, result.unseen, result.blanked),
                         ('success', 8, 6, 2, 2))
        self.assertEqual(self.prices(), [
            (Decimal('18.61'), True), (Decimal('37.22'), True), (Decimal('26.05'), False),
            (Decimal('100.50'), True), (None, False), (Decimal('20.00'), True), (None, False),
            (Decimal('20.00'), True)])
        self.assertEqual([self.fresh(i).url for i in range(8)], list(self.urls))
        self.assertEqual([self.fresh(i).listing_title for i in range(8)], [f'Store title {i}' for i in range(8)])
        errors = ScrapeJob.objects.get().errors
        self.assertIn('[unknown-status] BANH600003', errors)
        self.assertIn('[no-live-price] BANN10002', errors)

    def test_one_price_request_then_only_the_missing_pages(self):
        """Codes go sorted in one request; only codes the endpoint skipped are looked up; robots.txt allows all."""
        scraper = self.make()
        scraper.run()
        urls = [url for _, url, _ in scraper.calls]
        self.assertEqual(urls, [
            f'{HLJ}/search/livePrice/?item_codes=BAN953149%2CBANH592422-UP%2CBANH600001%2CBANH600002'
            '%2CBANH600003%2CBANN10001%2CBANN10002%2CBANN30366',
            f'{HLJ}/removed-kit-bann10001', f'{HLJ}/listed-kit-bann10002'])
        rules = gundam_feed.RobotsRules(HLJ_ROBOTS)
        self.assertTrue(all(rules.allows(url[len(HLJ):]) for url in urls))
        self.assertEqual(scraper.robots_calls, [f'{HLJ}/robots.txt'])

    def test_codes_are_asked_for_24_at_a_time(self):
        """28 codes make two requests (24 + 4) and no look-ups."""
        for i in range(20):
            self.add_row(f'{HLJ}/extra-kit-bann2{i:04d}', 100 + i)

        def answer(method, url, body):
            return ok({code: hlj_answer('instock', '10.00', '1340') for code in hlj_codes(url)})
        scraper = self.make(answer)
        self.assertEqual(scraper.run().status, 'success')
        self.assertEqual([len(hlj_codes(url)) for _, url, _ in scraper.calls], [24, 4])
        self.assertEqual(len({code for _, url, _ in scraper.calls for code in hlj_codes(url)}), 28)

    def test_yen_in_the_dollar_field_changes_nothing(self):
        """If the price field ever carried yen (price == yen), no row is changed."""
        live = {code: hlj_answer(a['stockStatusCode'], a['JPYprice'], a['JPYprice']) for code, a in self.live.items()}
        result = self.make(lambda method, url, body: self.answer(method, url, body, live)).run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual([self.fresh(i).price for i in range(8)], [Decimal('20.00')] * 8)
        self.assertIn('[odd-price]', ScrapeJob.objects.get().errors)

    def test_prices_far_too_low_change_nothing(self):
        """Prices 10 times too low for their yen price (a unit change) stop the run before any write."""
        live = {code: hlj_answer(a['stockStatusCode'], str(Decimal(a['sellPriceNoFormat']) / 10), a['JPYprice'])
                for code, a in self.live.items()}
        result = self.make(lambda method, url, body: self.answer(method, url, body, live)).run()
        self.assertEqual(result.status, 'failed')
        self.assertIn('do not look like US dollars', ScrapeJob.objects.get().errors)
        self.assertEqual([self.fresh(i).price for i in range(8)], [Decimal('20.00')] * 8)

    def test_answers_without_a_yen_price_change_nothing(self):
        """Without the yen price the currency cannot be confirmed, so nothing is written."""
        live = {code: {**a, 'JPYprice': None} for code, a in self.live.items()}
        result = self.make(lambda method, url, body: self.answer(method, url, body, live)).run()
        self.assertEqual(result.status, 'failed')
        self.assertIn('currency cannot be confirmed', ScrapeJob.objects.get().errors)
        self.assertEqual([self.fresh(i).price for i in range(8)], [Decimal('20.00')] * 8)

    def test_one_odd_price_is_left_unchanged_and_not_looked_up(self):
        """A single dollar price above its yen price / 80 leaves that row alone; the others refresh."""
        scraper = self.make(self.with_live(BANH600001=hlj_answer('instock', '350.00', '3500')))
        self.assertEqual(scraper.run().status, 'success')
        self.assertEqual(self.prices()[2], (Decimal('20.00'), True))
        self.assertEqual(self.prices()[0], (Decimal('18.61'), True))
        self.assertIn('[odd-price] BANH600001', ScrapeJob.objects.get().errors)
        self.assertNotIn(f'{HLJ}/rg-nu-banh600001', [url for _, url, _ in scraper.calls])

    def test_a_block_changes_nothing(self):
        """A 403 on the live price endpoint stops the run; nothing is written."""
        result = self.make(lambda method, url, body: (403, b'', None)).run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual([self.fresh(i).price for i in range(8)], [Decimal('20.00')] * 8)

    def test_a_block_during_look_ups_stops_them(self):
        """A 403 on a product page stops the look-ups; the live prices already read still apply."""
        def answer(method, url, body):
            return (403, b'', None) if url.endswith('removed-kit-bann10001') else self.answer(method, url, body)
        scraper = self.make(answer)
        self.assertEqual(scraper.run().status, 'success')
        self.assertNotIn(f'{HLJ}/listed-kit-bann10002', [url for _, url, _ in scraper.calls])
        self.assertEqual(self.prices()[6], (Decimal('20.00'), True))
        self.assertEqual(self.prices()[0], (Decimal('18.61'), True))
        self.assertIn('[lookup-skipped] BANN10001', ScrapeJob.objects.get().errors)

    def test_losing_most_codes_changes_nothing(self):
        """If the endpoint answers for under half of our codes, the run stops before any write."""
        result = self.make(self.with_live(**{code.replace('-', '_'): None for code in list(self.live)[:3]})).run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual([self.fresh(i).price for i in range(8)], [Decimal('20.00')] * 8)

    def test_dry_run_writes_nothing(self):
        """A dry run reads HLJ and changes no row and no job."""
        result = self.make().run(dry_run=True)
        self.assertEqual((result.status, result.updated, result.blanked), ('success', 4, 2))
        self.assertEqual([self.fresh(i).price for i in range(8)], [Decimal('20.00')] * 8)
        self.assertFalse(ScrapeJob.objects.exists())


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
        self.assertNotIn('gundam-place-store', out.getvalue())
        self.assertNotIn('hobbylink-japan', out.getvalue())
        self.assertNotIn('gundam-planet', out.getvalue())
        self.assertIn('the store was not contacted', ScrapeJob.objects.get().errors)

    def test_new_files_never_write_a_url(self):
        """The same AST rule as the affiliate tests, applied to the new command and scraper files."""
        rule = affiliate_tests.ScrapersNeverWriteUrlsTest()
        base = Path(__file__).resolve().parent.parent
        for name in ('gundam/management/commands/update_gundam_retailer_prices.py',
                     'scrapers/retailers/gundam_feed.py', 'scrapers/retailers/newtype.py',
                     'scrapers/retailers/usa_gundam_store.py', 'scrapers/retailers/galactic_toys.py',
                     'scrapers/retailers/gundam_place_store.py', 'scrapers/retailers/hobbylink_japan.py',
                     'scrapers/retailers/gundam_planet.py', 'gundam/management/commands/update_gundam_amazon_prices.py',
                     'scrapers/web_bot_auth.py', 'scrapers/views.py'):
            tree = ast.parse((base / name).read_text(encoding='utf-8'))
            self.assertEqual(rule._violations(tree), [], name)
