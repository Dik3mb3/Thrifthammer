"""
Tests for barcode matching of Codexes and Battletomes (products/ebay_rulebooks.py).
"""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from products import ebay_rulebooks as rulebooks
from products.ebay_api_client import EbayBrowseAPI
from products.ebay_api_client_uk import EbayBrowseAPIUK

ISBN13 = '9781804576236'
OLD_ISBN13 = '9781839066955'


def _book(**overrides):
    """A current Battletome as the matcher sees it."""
    fields = {
        'name': 'Chaos Battletome: Blades of Khorne', 'isbn': '1804576239',
        'msrp': Decimal('62.00'), 'msrp_gbp': Decimal('39.50'),
        'ebay_negative_keywords': '', 'category': None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _item(number, price, title='Battletome: Blades of Khorne'):
    """A parsed search result."""
    return {
        'title': title, 'url': f'https://www.ebay.com/itm/{number}',
        'item_id': f'v1|{number}|0', 'price': Decimal(price), 'shipping': Decimal('0'),
        'total_cost': Decimal(price), 'short_description': '', 'seller_username': 'shop',
    }


def _detail(gtin=ISBN13, shipping='0.00', currency='USD', aspects=None):
    """An item detail response body."""
    return {
        'gtin': gtin,
        'localizedAspects': [{'name': name, 'value': value} for name, value in (aspects or {}).items()],
        'shippingOptions': [{'shippingCost': {'value': shipping, 'currency': currency}}],
    }


def _client(cls, items, details):
    """A real client whose search and item detail calls are faked."""
    api = cls(app_id='app', cert_id='cert')
    api._get_access_token = lambda: 'token'
    api.search_items = MagicMock(return_value=items)

    def get(url, **kwargs):
        body = details[url.split('|')[1]]
        return MagicMock(status_code=200, ok=True, json=lambda: body)

    api.session = MagicMock()
    api.session.get.side_effect = get
    return api


class IsbnAndNameTests(SimpleTestCase):
    """The barcode and faction helpers."""

    def test_either_isbn_form_gives_both(self):
        """ISBN-10 and ISBN-13 describe the same book."""
        both = {'1804576239', ISBN13}
        self.assertEqual(rulebooks.isbn_codes('1804576239'), both)
        self.assertEqual(rulebooks.isbn_codes('978-1-80457-623-6'), both)
        self.assertEqual(rulebooks.isbn_codes('180457774X'), {'180457774X', '9781804577745'})

    def test_mistyped_isbn_is_ignored(self):
        """A wrong check digit must not drive matching."""
        self.assertEqual(rulebooks.isbn_codes('1804576238'), set())
        self.assertEqual(rulebooks.isbn_codes(''), set())

    def test_faction_words(self):
        """Only the faction has to be in the title."""
        self.assertEqual(
            rulebooks.faction_words('Order Battletome: Lumineth Realm-lords'), ['lumineth', 'realmlord'],
        )
        self.assertEqual(rulebooks.faction_words('Codex: Orks (11th Edition)'), ['ork'])
        self.assertEqual(
            rulebooks.faction_words("Destruction Battletome: Ogor Mawtribes - Gamer's Edition"),
            ['ogor', 'mawtribe'],
        )

    def test_titles(self):
        """Used, collector's and wrong-faction titles fail."""
        product = _book()
        self.assertTrue(rulebooks.title_is_acceptable('Blades Of Khorne Battletome (Hardback)', product))
        for title in ('Pre-Loved Blades of Khorne', "Blades of Khorne Collector's Edition",
                      'Blades of Khorne + Datacards', 'Battletome: Skaven',
                      'Blades of Khorne New Minor Edge Damage', 'Damaged Blades of Khorne'):
            self.assertFalse(rulebooks.title_is_acceptable(title, product), title)

    def test_only_rulebooks_with_an_isbn(self):
        """Kits, and books with no ISBN, keep title matching."""
        self.assertTrue(rulebooks.uses_barcode_matching(_book()))
        self.assertFalse(rulebooks.uses_barcode_matching(_book(isbn='')))
        self.assertFalse(rulebooks.uses_barcode_matching(_book(name='Khorne Bloodreavers')))


class FindRulebookListingTests(SimpleTestCase):
    """Choosing a listing."""

    def test_cheapest_with_the_right_barcode_wins(self):
        """A cheaper old edition is passed over."""
        api = _client(
            EbayBrowseAPI, [_item(1, '40.00'), _item(2, '50.00')],
            {'1': _detail(gtin=OLD_ISBN13), '2': _detail()},
        )
        result = api.find_best_match_for_product(_book())
        self.assertEqual(result['item_id'], 'v1|2|0')
        api.search_items.assert_called_once_with(ISBN13, max_results=rulebooks.MAX_RESULTS)

    def test_no_barcode_means_no_price(self):
        """There is no fall back to a title search."""
        api = _client(EbayBrowseAPI, [_item(1, '50.00')], {'1': _detail(gtin=None)})
        self.assertIsNone(api.find_best_match_for_product(_book()))
        self.assertEqual(api.search_items.call_count, 1)

    def test_isbn_in_item_specifics_counts(self):
        """Sellers often fill the ISBN aspect and leave the GTIN empty."""
        detail = _detail(gtin=None, aspects={'ISBN': '978-1-80457-623-6'})
        api = _client(EbayBrowseAPI, [_item(1, '50.00')], {'1': detail})
        self.assertIsNotNone(api.find_best_match_for_product(_book()))

    def test_other_language_is_skipped(self):
        """A foreign copy with the English barcode typed in is not ours."""
        api = _client(EbayBrowseAPI, [_item(1, '50.00')], {'1': _detail(aspects={'Language': 'Spanish'})})
        self.assertIsNone(api.find_best_match_for_product(_book()))

    def test_delivered_price_decides(self):
        """Shipping counts, and dearer listings are not looked up."""
        api = _client(
            EbayBrowseAPI, [_item(1, '40.00'), _item(2, '45.00'), _item(3, '49.00')],
            {'1': _detail(shipping='8.00'), '2': _detail(), '3': _detail()},
        )
        result = api.find_best_match_for_product(_book())
        self.assertEqual((result['item_id'], result['total_cost']), ('v1|2|0', Decimal('45.00')))
        self.assertEqual(api.session.get.call_count, 2)

    def test_blocked_item_and_word_still_apply(self):
        """The product's own blocks are honoured."""
        items = [_item(111, '40.00'), _item(2, '45.00', 'Blades of Khorne Battletome sealed')]
        api = _client(EbayBrowseAPI, items, {'111': _detail(), '2': _detail()})
        self.assertIsNone(api.find_best_match_for_product(_book(ebay_negative_keywords='111 sealed')))
        api.session.get.assert_not_called()

    def test_price_far_below_list_is_refused(self):
        """Half of list price is the floor, as for other products."""
        api = _client(EbayBrowseAPI, [_item(1, '20.00')], {'1': _detail()})
        self.assertIsNone(api.find_best_match_for_product(_book()))

    def test_uk_client_uses_barcodes_and_pounds(self):
        """The UK matcher follows the same rule."""
        api = _client(EbayBrowseAPIUK, [_item(1, '30.00')], {'1': _detail(currency='GBP', shipping='2.50')})
        result = api.find_best_match_for_product(_book())
        self.assertEqual(result['total_cost'], Decimal('32.50'))
        self.assertEqual(api.session.get.call_args.kwargs['headers']['X-EBAY-C-MARKETPLACE-ID'], 'EBAY_GB')

    def test_server_error_is_raised_not_read_as_not_found(self):
        """A failing eBay must not clear a good price."""
        api = _client(EbayBrowseAPI, [_item(1, '50.00')], {})
        api.session.get.side_effect = None
        api.session.get.return_value = MagicMock(status_code=503, ok=False)
        with self.assertRaises(RuntimeError):
            api.find_best_match_for_product(_book())

    def test_kits_keep_title_matching(self):
        """Products that are not rulebooks never reach the barcode matcher."""
        api = EbayBrowseAPIUK(app_id='app', cert_id='cert')
        api.search_items = MagicMock(return_value=[])
        with patch('products.ebay_api_client_uk.find_rulebook_listing') as barcode_path:
            api.find_best_match_for_product(SimpleNamespace(name='Khorne Bloodreavers'))
        barcode_path.assert_not_called()
        self.assertIn('Khorne Bloodreavers', api.search_items.call_args.args[0])
