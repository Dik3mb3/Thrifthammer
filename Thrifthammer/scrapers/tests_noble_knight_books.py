"""
Tests for the Noble Knight book refresh (scrapers/retailers/noble_knight_books.py).

No network: every page comes from a fake ``http``. Run with
    python manage.py test scrapers.tests_noble_knight_books --settings=thrifthammer.test_settings
"""

import json
from decimal import Decimal
from unittest import mock

from django.test import TestCase
from django.utils import timezone

from prices.models import BookFormatPrice
from products.models import Category, Product, Retailer
from scrapers.models import ScrapeJob
from scrapers.retailers import gundam_feed
from scrapers.retailers.noble_knight import NoblekKnightScraper
from scrapers.retailers.noble_knight_books import NobleKnightBookScraper

BASE = 'https://www.nobleknight.com'


def url_for(number):
    """The page address for a product number."""
    return f'{BASE}/P/{number}/Some-Book'


def page(number, price='16.49', condition='NewCondition', stock='InStock', column=True):
    """A product page with its canonical link, product data and (for a copy on sale) its column."""
    offer = {'@type': 'Offer', 'price': price, 'itemCondition': f'https://schema.org/{condition}',
             'availability': f'https://schema.org/{stock}'}
    data = json.dumps({'@type': 'Product', 'offers': offer})
    shown = (f'<div class="col condition-col in_stock">Condition: MINT/New Our Price ${price}</div>'
             if column and condition == 'NewCondition' and stock == 'InStock' else '')
    html = (f'<html><head><link rel="canonical" href="{url_for(number)}">'
            f'<script type="application/ld+json">{data}</script></head><body>{shown}</body></html>')
    return 200, html.encode('utf-8'), None


HOME = (200, f'<html><head><link rel="canonical" href="{BASE}/"></head></html>'.encode('utf-8'), None)


def wire(scraper, pages):
    """Plug a fake http into a scraper: {product number: answer}."""
    scraper.calls = []

    def fake_http(method, url, json_body=None, headers=None):
        if url.endswith('/robots.txt'):
            return 404, b'', None
        scraper.calls.append(url)
        return pages[int(url.split('/P/')[1].split('/')[0])]
    scraper.http = fake_http
    return scraper


class BookRunTests(TestCase):
    """A whole book run against a fake store."""

    def setUp(self):
        """One retailer, five books with a paperback row each (16.00, in stock), and no real sleeping."""
        patcher = mock.patch.object(gundam_feed.time, 'sleep')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.retailer = Retailer.objects.create(name='Noble Knight Games', slug='noble-knight-games', website=BASE)
        category = Category.objects.create(name='Books', slug='books-and-novels')
        self.rows = {}
        for number in (1, 2, 3, 4, 5):
            product = Product.objects.create(name=f'Book {number}', slug=f'book-{number}', gw_sku=f'B-{number}',
                                             category=category)
            self.rows[number] = BookFormatPrice.objects.create(
                product=product, retailer=self.retailer, format='softback', price=Decimal('16.00'),
                in_stock=True, url=f'{url_for(number)}?awid=1576')
        self.pages = {
            1: page(1),                                                     # new copy, new price
            2: page(2, condition='UsedCondition', stock='OutOfStock'),      # used copies only
            3: page(3, stock='OutOfStock'),                                 # new copy sold out
            4: HOME,                                                        # listing removed
            5: page(5, price='99.00'),                                      # wildly different price
        }

    def fresh(self, number):
        """Reload one row."""
        return BookFormatPrice.objects.get(id=self.rows[number].id)

    def test_rows_follow_the_new_copy_only(self):
        """New price and stock are saved; used only goes out of stock; a removed listing is blanked."""
        scraper = wire(NobleKnightBookScraper(), self.pages)
        result = scraper.run()
        self.assertEqual(result.status, 'success', result.reason)
        self.assertEqual((self.fresh(1).price, self.fresh(1).in_stock), (Decimal('16.49'), True))
        self.assertEqual((self.fresh(2).price, self.fresh(2).in_stock), (Decimal('16.00'), False))
        self.assertEqual((self.fresh(3).price, self.fresh(3).in_stock), (Decimal('16.49'), False))
        self.assertEqual((self.fresh(4).price, self.fresh(4).in_stock), (None, False))
        self.assertEqual(self.fresh(5).price, Decimal('16.00'))
        self.assertIn('[odd-price]', '\n'.join(scraper.notes))
        for number in self.rows:
            self.assertEqual(self.fresh(number).url, f'{url_for(number)}?awid=1576')
            self.assertIn(url_for(number), scraper.calls)   # fetched without the affiliate id

    def test_dry_run_writes_nothing(self):
        """A dry run saves no row and no ScrapeJob."""
        wire(NobleKnightBookScraper(), self.pages).run(dry_run=True)
        self.assertEqual(self.fresh(1).price, Decimal('16.00'))
        self.assertEqual(ScrapeJob.objects.count(), 0)

    def test_blocked_store_changes_nothing(self):
        """HTTP 403 stops the run without touching any row."""
        blocked = {number: (403, b'', None) for number in self.rows}
        result = wire(NobleKnightBookScraper(), blocked).run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(self.fresh(1).price, Decimal('16.00'))

    def test_shard_picks_a_slice_of_the_books(self):
        """Only rows whose id falls in the shard are read, as for the kits."""
        chosen = NobleKnightBookScraper(shard=(0, 5)).select_entries()
        self.assertEqual([row.id % 5 for row in chosen], [0])

    def test_failed_book_pass_fails_the_kit_job(self):
        """run_books marks the day's job failed when the book pages are blocked."""
        job = ScrapeJob.objects.create(retailer=self.retailer, status='success', started_at=timezone.now())

        def blocked(scraper, method, url, json_body=None, headers=None):
            return (404, b'', None) if url.endswith('/robots.txt') else (403, b'', None)
        with mock.patch.object(NobleKnightBookScraper, 'http', blocked):
            lines = NoblekKnightScraper().run_books(job)
        self.assertEqual(job.status, 'failed')
        self.assertIn('Books:', job.errors)
        self.assertIn('books: failed', lines[0])

    def test_books_are_skipped_after_a_failed_kit_run(self):
        """A blocked kit run means the store is not asked again."""
        job = ScrapeJob.objects.create(retailer=self.retailer, status='failed', started_at=timezone.now())
        with mock.patch.object(NobleKnightBookScraper, 'run') as run:
            NoblekKnightScraper().run_books(job)
        run.assert_not_called()
