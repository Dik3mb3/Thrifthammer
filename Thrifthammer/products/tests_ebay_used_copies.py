"""
Tests for how the eBay matcher treats out-of-print games (EbayBrowseAPI.find_best_match_for_product).

Out-of-print games (Product.uses_market_price True, priced by the Average Market Price) are
rarely on sale new, and many listings carry CALCULATED shipping. When the plain New search has
no valid listing, the matcher tries, in this order:
    1. New, fixed shipping (the normal search)
    2. New, calculated shipping (no price ceiling, there is no MSRP)
    3. Used, fixed shipping
    4. Used, calculated shipping (no price ceiling)
Every candidate goes through the same validation. Every other product keeps the New-only search
and the 125%-of-MSRP ceiling. Products that list "cards" as an allowed word also stop the search
from excluding "cards".

search_items and _fetch_item_shipping are mocked, so no real eBay call is made.

Run with: python manage.py test products.tests_ebay_used_copies --settings=thrifthammer.test_settings
"""

import decimal
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from products.ebay_api_client import EbayBrowseAPI

D = decimal.Decimal


def _product(**overrides):
    """A stand-in product: no MSRP, on the Average Market Price, no eBay overrides."""
    fields = dict(
        name='Test Game', msrp=None, uses_market_price=True,
        ebay_search_name='', ebay_negative_keywords='', ebay_allowed_title_words='',
        ebay_allow_3d=False, ebay_allow_no_box=False, category=None,
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _fixed_item(title='Test Game Board Game', item_id='v1|1|0', **overrides):
    """A parsed fixed-shipping listing that passes validation for the test product."""
    item = {
        'title': title, 'url': 'https://ebay.com/itm/1', 'item_id': item_id,
        'price': D('30.00'), 'shipping': D('5.00'), 'total_cost': D('35.00'),
        'short_description': '', 'seller_username': 'seller1',
    }
    item.update(overrides)
    return item


def _calculated_item(price='250.00', title='Test Game Board Game', item_id='v1|9|0'):
    """A parsed CALCULATED-shipping listing (shipping None until the item detail is read)."""
    return {
        'title': title, 'url': 'https://ebay.com/itm/9', 'item_id': item_id,
        'price': D(price), 'shipping': None, 'total_cost': D(price),
        'short_description': '', 'seller_username': 'seller2',
    }


class OutOfPrintSearchOrderTest(unittest.TestCase):
    """The four-step order, and that nothing else is touched."""

    def setUp(self):
        """A client with dummy keys and an out-of-print product."""
        self.product = _product()
        self.api = EbayBrowseAPI(app_id='test-app-id', cert_id='test-cert-id')

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping', return_value=D('5.00'))
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_used_copy_found_when_no_new_listing(self, mock_search, _shipping):
        """Nothing new at all: step 2 finds nothing, step 3 asks for USED and its valid listing wins."""
        mock_search.side_effect = [[], [], [_fixed_item(item_id='v1|2|0')]]
        result = self.api.find_best_match_for_product(self.product)
        self.assertEqual(result['item_id'], 'v1|2|0')
        self.assertEqual(mock_search.call_count, 3)
        calls = mock_search.call_args_list
        self.assertNotIn('conditions', calls[0].kwargs)
        self.assertEqual((calls[1].kwargs.get('conditions'), calls[1].kwargs.get('allow_calculated')), ('NEW', True))
        self.assertEqual(calls[2].kwargs.get('conditions'), 'USED')

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping', return_value=D('5.00'))
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_invalid_new_results_still_reach_the_used_search(self, mock_search, _shipping):
        """New results that all fail validation also lead on to the used search."""
        wrong = _fixed_item(title='Completely Different Product Sprue', item_id='v1|3|0')
        mock_search.side_effect = [[wrong], [], [_fixed_item(item_id='v1|4|0')]]
        self.assertEqual(self.api.find_best_match_for_product(self.product)['item_id'], 'v1|4|0')

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping', return_value=D('5.00'))
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_valid_new_listing_means_one_search(self, mock_search, _shipping):
        """A valid New listing is returned after a single search."""
        mock_search.return_value = [_fixed_item(item_id='v1|5|0')]
        self.assertEqual(self.api.find_best_match_for_product(self.product)['item_id'], 'v1|5|0')
        self.assertEqual(mock_search.call_count, 1)

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping', return_value=D('7.00'))
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_new_calculated_shipping_beats_any_used_copy(self, mock_search, _shipping):
        """A New copy with calculated shipping is taken before the used search ever runs."""
        mock_search.side_effect = [[], [_calculated_item('47.00')]]
        result = self.api.find_best_match_for_product(self.product)
        self.assertEqual((result['price'], result['shipping'], result['total_cost']), (D('47.00'), D('7.00'), D('54.00')))
        self.assertEqual(mock_search.call_count, 2)
        self.assertNotIn('USED', [c.kwargs.get('conditions') for c in mock_search.call_args_list])

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping', return_value=D('12.00'))
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_used_calculated_shipping_is_the_last_step_and_has_no_ceiling(self, mock_search, _shipping):
        """A $300 used copy with calculated shipping is accepted: no MSRP, so no ceiling."""
        mock_search.side_effect = [[], [], [], [_calculated_item('300.00')]]
        result = self.api.find_best_match_for_product(self.product)
        self.assertEqual(result['total_cost'], D('312.00'))
        last = mock_search.call_args_list[3].kwargs
        self.assertEqual((last.get('conditions'), last.get('allow_calculated')), ('USED', True))

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping', return_value=D('10.00'))
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_a_flagged_product_with_an_msrp_keeps_the_ceiling(self, mock_search, _shipping):
        """$18 + $10 shipping is over 125% of a $20 MSRP ($25), so it is rejected as before."""
        self.product.msrp = D('20.00')
        mock_search.side_effect = [[], [_calculated_item('18.00')], [], []]
        self.assertIsNone(self.api.find_best_match_for_product(self.product))

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping', return_value=None)
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_unresolvable_shipping_is_discarded(self, mock_search, _shipping):
        """A calculated candidate whose real shipping cannot be read (local pickup) is not used."""
        mock_search.side_effect = [[], [_calculated_item('47.00')], [], []]
        self.assertIsNone(self.api.find_best_match_for_product(self.product))

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping')
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_used_listings_still_pass_the_normal_validation(self, mock_search, mock_shipping):
        """A used listing for bits or sprues is rejected exactly like a new one, in all four steps."""
        bad = _fixed_item(title='Test Game Sprue Bits Only')
        mock_search.side_effect = [[], [], [bad], []]
        self.assertIsNone(self.api.find_best_match_for_product(self.product))
        self.assertEqual(mock_search.call_count, 4)
        mock_shipping.assert_not_called()

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping', return_value=D('5.00'))
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_a_product_with_an_msrp_is_unchanged(self, mock_search, _shipping):
        """Not flagged, with an MSRP: New only, calculated fallback with the ceiling, never a used search."""
        product = _product(uses_market_price=False, msrp=D('20.00'))
        mock_search.side_effect = [[], [_calculated_item('18.00')]]
        result = self.api.find_best_match_for_product(product)
        self.assertEqual(result['total_cost'], D('23.00'))
        self.assertEqual(mock_search.call_count, 2)
        self.assertEqual(mock_search.call_args_list[1].kwargs.get('conditions'), 'NEW')

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping')
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_a_product_without_msrp_or_flag_does_one_search(self, mock_search, mock_shipping):
        """No MSRP and not out of print: one search, no fallback, nothing else."""
        mock_search.return_value = []
        self.assertIsNone(self.api.find_best_match_for_product(_product(uses_market_price=False)))
        self.assertEqual(mock_search.call_count, 1)
        mock_shipping.assert_not_called()

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping')
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_a_product_without_the_flag_attribute_is_unchanged(self, mock_search, mock_shipping):
        """Stand-in products from other code paths have no flag at all: still one search."""
        product = _product()
        del product.uses_market_price
        mock_search.return_value = []
        self.assertIsNone(self.api.find_best_match_for_product(product))
        self.assertEqual(mock_search.call_count, 1)


class ConditionFilterTest(unittest.TestCase):
    """search_items builds the eBay condition filter from its conditions argument."""

    def setUp(self):
        """A client whose HTTP session returns an empty result page."""
        self.api = EbayBrowseAPI(app_id='test-app-id', cert_id='test-cert-id')
        self.api.session = MagicMock()
        self.api.session.get.return_value = MagicMock(ok=True, status_code=200, json=lambda: {})
        patcher = patch.object(EbayBrowseAPI, '_get_access_token', return_value='token')
        patcher.start()
        self.addCleanup(patcher.stop)

    def _filter_sent(self):
        """The eBay filter string of the last request."""
        return self.api.session.get.call_args.kwargs['params']['filter']

    def test_default_is_new_only_exactly_as_before(self):
        """No argument means the original filter string, unchanged."""
        self.api.search_items('test game')
        self.assertEqual(
            self._filter_sent(),
            'buyingOptions:{FIXED_PRICE},conditions:{NEW},itemLocationCountry:US',
        )

    def test_used_filter(self):
        """conditions='USED' swaps only the condition."""
        self.api.search_items('test game', conditions='USED')
        self.assertEqual(
            self._filter_sent(),
            'buyingOptions:{FIXED_PRICE},conditions:{USED},itemLocationCountry:US',
        )

    def test_any_other_condition_is_refused(self):
        """Only NEW and USED are accepted, and nothing is sent to eBay otherwise."""
        with self.assertRaises(ValueError):
            self.api.search_items('test game', conditions='REFURBISHED')
        self.api.session.get.assert_not_called()


class CardsQueryTest(unittest.TestCase):
    """A product that allows "cards" stops the search from excluding "cards", and only that."""

    DEFAULT = 'Test Game -bits -bitz -sprue -parts -decor -cards -datacards -"ny rangers" -"D&D" -5e -printing -"3D"'

    def test_default_query_is_unchanged(self):
        """Without the flag the query is byte for byte what it was before."""
        self.assertEqual(EbayBrowseAPI._build_search_query('Test Game'), self.DEFAULT)

    def test_allow_cards_drops_only_the_cards_exclusion(self):
        """-cards disappears; -datacards and every other exclusion stay."""
        query = EbayBrowseAPI._build_search_query('Test Game', allow_cards=True)
        self.assertEqual(query, self.DEFAULT.replace(' -cards', '', 1))
        self.assertIn('-datacards', query)

    def test_allows_cards_reads_the_allowed_title_words(self):
        """Only the exact word "cards" (any case) counts; "card", blanks and missing fields do not."""
        self.assertTrue(EbayBrowseAPI._allows_cards(_product(ebay_allowed_title_words='cards')))
        self.assertTrue(EbayBrowseAPI._allows_cards(_product(ebay_allowed_title_words='oop Cards')))
        self.assertFalse(EbayBrowseAPI._allows_cards(_product(ebay_allowed_title_words='card')))
        self.assertFalse(EbayBrowseAPI._allows_cards(_product(ebay_allowed_title_words='')))
        self.assertFalse(EbayBrowseAPI._allows_cards(SimpleNamespace(name='x')))

    @patch.object(EbayBrowseAPI, 'search_items', return_value=[])
    def test_the_matcher_sends_the_cards_query(self, mock_search):
        """find_best_match_for_product builds its query with the flag, so the first search has no -cards."""
        api = EbayBrowseAPI(app_id='test-app-id', cert_id='test-cert-id')
        api.find_best_match_for_product(_product(uses_market_price=False, ebay_allowed_title_words='cards'))
        query = mock_search.call_args_list[0].args[0]
        self.assertNotIn(' -cards', query)
        self.assertIn(' -datacards', query)
        mock_search.reset_mock()
        api.find_best_match_for_product(_product(uses_market_price=False))
        self.assertIn(' -cards ', mock_search.call_args_list[0].args[0])
