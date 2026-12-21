"""
Tests for the Gundam Assemble set-number rule (products.ebay_set_rules) in both eBay clients.

Plain unittest.TestCase with stand-in objects: no database and no eBay call.

Run with: python manage.py test products.tests_ebay_assemble_sets --settings=thrifthammer.test_settings
"""

import decimal
import unittest
from types import SimpleNamespace

from products.ebay_api_client import EbayBrowseAPI
from products.ebay_api_client_uk import EbayBrowseAPIUK
from products.ebay_set_rules import is_other_assemble_set

WRONG_PACK = 'GUNDAM ASSEMBLE - Expansion Pack 01 Tabletop Game Bandai'


def _product(sku, name, category='gundam-assemble'):
    """A product with just the fields the validators read."""
    return SimpleNamespace(
        gw_sku=sku, name=name, ebay_search_name=name.split(' (')[0],
        msrp=decimal.Decimal('40.00'), msrp_gbp=None,
        ebay_search_name_uk='', ebay_negative_keywords='', ebay_allowed_title_words='',
        ebay_allow_3d=False, ebay_allow_no_box=False,
        category=SimpleNamespace(slug=category),
    )


EX10 = _product('GA-EX10', 'Gundam Assemble Expansion Pack 10 (EX10)')
SC01 = _product('GA-SC01', 'Gundam Assemble Scenario Pack 01 (SC01)')


class SetRuleTest(unittest.TestCase):
    """Which titles the rule lets through."""

    def test_set_code_is_accepted(self):
        """The code alone identifies the set, however it is punctuated."""
        for title in ('Gundam Assemble EX10', 'Gundam Assemble [EX-10]', 'gundam assemble ex 10'):
            self.assertFalse(is_other_assemble_set(title, EX10), title)

    def test_set_type_and_number_are_accepted(self):
        """A title without the code needs both the set type and the number."""
        self.assertFalse(is_other_assemble_set('Gundam Assemble 10 Expansion Pack', EX10))

    def test_other_number_is_rejected(self):
        """Pack 01 is not pack 10."""
        self.assertTrue(is_other_assemble_set(WRONG_PACK, EX10))

    def test_other_set_type_with_same_number_is_rejected(self):
        """Expansion Pack 01 is not Scenario Pack 01."""
        self.assertTrue(is_other_assemble_set(WRONG_PACK, SC01))

    def test_other_categories_are_not_touched(self):
        """Only Gundam Assemble products are filtered."""
        paint = _product('GA-EX10', 'Paint Set 10', category='paint-supplies')
        self.assertFalse(is_other_assemble_set(WRONG_PACK, paint))


class ClientsUseTheRuleTest(unittest.TestCase):
    """Both clients apply the rule when validating and when explaining a rejection."""

    def _item(self, title):
        """A listing dict at a plausible price."""
        return {
            'title': title, 'url': 'https://www.ebay.com/itm/9', 'item_id': 'v1|9|0',
            'price': decimal.Decimal('35.00'), 'shipping': decimal.Decimal('0.00'),
            'total_cost': decimal.Decimal('35.00'), 'short_description': '', 'seller_username': 'seller9',
        }

    def test_wrong_set_is_rejected_and_right_set_accepted(self):
        """The EX01 listing is refused for EX10; the EX10 listing is not."""
        for client in (EbayBrowseAPI, EbayBrowseAPIUK):
            wrong = self._item(WRONG_PACK)
            right = self._item('Gundam Assemble Expansion Pack 10 EX10 Bandai')
            self.assertFalse(client._is_valid_result(wrong, EX10), client.__name__)
            self.assertTrue(client._is_valid_result(right, EX10), client.__name__)
            self.assertIn('another Gundam Assemble set', '; '.join(client._get_rejection_reasons(wrong, EX10)))
