"""
Tests for the eBay book matchers' item-ID block (update_ebay_book_prices and update_ebay_uk_book_prices).

A pure-digit token in Product.ebay_negative_keywords is an eBay item ID to block. The miniature matcher already honoured
that; the book matchers only appended "-<token>" to the eBay query, which cannot exclude an item by ID, so a blocked
listing kept winning on price (Armageddon: Season of Fire hardback row kept the cheaper paperback listing 860098332985).

Run with: python manage.py test products.tests_ebay_book_item_block --settings=thrifthammer.test_settings
"""

from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings

from prices.models import BookFormatPrice
from products.management.commands import update_ebay_book_prices as us_cmd
from products.management.commands import update_ebay_uk_book_prices as uk_cmd
from products.models import Category, Faction, Product, Retailer


def _item(legacy_id, title, price):
    """Return a search result dict shaped like EbayBrowseAPI.search_items() output."""
    return {
        'item_id': f'v1|{legacy_id}|0', 'title': title, 'price': Decimal(price), 'shipping': Decimal('0'),
        'total_cost': Decimal(price), 'url': f'https://www.ebay.com/itm/{legacy_id}',
    }


class HelperTest(SimpleTestCase):
    """The shared item-ID helpers and the UK local filter."""

    def test_legacy_item_id_extraction(self):
        """Browse API ids ("v1|<legacy>|0") reduce to the legacy number; anything else is unchanged."""
        self.assertEqual(us_cmd._legacy_item_id('v1|860098332985|0'), '860098332985')
        self.assertEqual(us_cmd._legacy_item_id('860098332985'), '860098332985')
        self.assertEqual(us_cmd._legacy_item_id(''), '')

    def test_blocked_ids_are_dropped_and_everything_else_kept(self):
        """Only pure-digit tokens act as IDs; words, quoted phrases and an empty field leave the results alone."""
        items = [_item('111', 'A', '5'), _item('222', 'B', '6')]
        product = mock.Mock(ebay_negative_keywords='foam "10 pack" 111')
        self.assertEqual([i['item_id'] for i in us_cmd._drop_blocked_item_ids(items, product)], ['v1|222|0'])
        for raw in ('', 'foam "111 222"', None):
            self.assertEqual(us_cmd._drop_blocked_item_ids(items, mock.Mock(ebay_negative_keywords=raw)), items)

    def test_armageddon_hardback_uses_its_query_override_with_negatives_layered_on(self):
        """The Armageddon hardback row searches the hardcover-worded override; its negatives are still appended."""
        product = mock.Mock(ebay_negative_keywords='860098332985 foam')
        query = us_cmd._build_query(product, '9781836093800', 'BOOK-40K-006:hardback')
        self.assertTrue(query.startswith('Armageddon Season of Fire Black Library hardcover -pb -paperback'))
        self.assertTrue(query.endswith('-860098332985 -foam'))
        # The paperback row keeps the default ISBN formula.
        default = us_cmd._build_query(mock.Mock(name='x', ebay_negative_keywords=''), '9781836094746', 'BOOK-40K-006:softback')
        self.assertTrue(default.startswith('9781836094746 '))

    def test_uk_local_filter_blocks_item_ids_and_title_words(self):
        """The UK re-check drops a blocked item ID as well as titles containing a negative word."""
        items = [_item('111', 'Book', '5'), _item('222', 'Book foam', '6'), _item('333', 'Book', '7')]
        kept = uk_cmd._local_negative_filter(items, mock.Mock(ebay_negative_keywords='111 foam'))
        self.assertEqual([i['item_id'] for i in kept], ['v1|333|0'])


class _FakeAPI:
    """Stand-in for EbayBrowseAPI: a cheap paperback listing (111) and a pricier hardcover (222)."""

    def __init__(self, use_sandbox=False):
        """Accept the real constructor's argument."""

    def search_items(self, query, max_results=10):
        """Return the two listings regardless of the query (eBay would not honour an item-ID exclusion)."""
        return [_item('111', 'Test Book (Pb) Black Library', '17.99'), _item('222', 'Test Book Hardcover', '38.99')]

    def _fetch_item_shipping(self, item_id):
        """Free shipping for every listing."""
        return Decimal('0')


@override_settings(EBAY_AFFILIATE_CAMPAIGN_ID='1234567890')
class UsCommandTest(TestCase):
    """update_ebay_book_prices end to end with a faked eBay API."""

    def setUp(self):
        """A hardback book with a GW US row that carries the ISBN."""
        cat = Category.objects.create(name='Books and Novels', slug='books-and-novels')
        faction = Faction.objects.create(name='Books', slug='books', category=cat)
        self.gw = Retailer.objects.create(name='Games Workshop', slug='games-workshop', website='https://x.com')
        self.product = Product.objects.create(name='Test Book', slug='test-book', gw_sku='BOOK-T-1', category=cat, faction=faction)
        BookFormatPrice.objects.create(
            product=self.product, retailer=self.gw, format=BookFormatPrice.FORMAT_HARDBACK,
            price=Decimal('30.00'), currency='USD', isbn='9781836093800', is_msrp_source=True,
        )

    def _run(self):
        """Run the US book matcher for the test book with the fake API and return the eBay row."""
        with mock.patch.object(us_cmd, 'EbayBrowseAPI', _FakeAPI):
            call_command('update_ebay_book_prices', skus='BOOK-T-1', delay=0, stdout=StringIO())
        return BookFormatPrice.objects.get(product=self.product, retailer__slug='ebay', format='hardback')

    def test_without_a_block_the_cheaper_paperback_wins(self):
        """Control: with no block the 17.99 paperback listing wins on price (the Armageddon bug)."""
        row = self._run()
        self.assertIn('/itm/111', row.url)

    def test_blocked_item_id_is_skipped_and_the_next_listing_wins(self):
        """Blocking the paperback's item ID makes the hardcover win."""
        Product.objects.filter(pk=self.product.pk).update(ebay_negative_keywords='111')
        row = self._run()
        self.assertIn('/itm/222', row.url)
        self.assertEqual(row.price, Decimal('38.99'))

    def test_blocking_every_result_records_not_found(self):
        """If every result is blocked the row is recorded as not found, never a blocked listing."""
        Product.objects.filter(pk=self.product.pk).update(ebay_negative_keywords='111 222')
        row = self._run()
        self.assertEqual((row.price, row.url, row.not_available), (None, '', True))
