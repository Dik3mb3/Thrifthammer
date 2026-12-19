"""
Tests for the "(*excludes shipping)" note on Gaming Frome price rows.

Gaming Frome charges postage on every order (no free-shipping threshold), so the price it
lists is not the total a buyer pays. Its row on a UK product page says so; other retailers'
rows, rows with no price and the US pages show nothing extra.

Run with: python manage.py test products.tests_shipping_note --settings=thrifthammer.test_settings
"""

import decimal
import re

from django.test import TestCase, override_settings

from prices.models import CurrentPrice
from products.models import SHIPPING_NOTE, Category, Faction, Product, Retailer
from products.tests import _TEST_STORAGES

NOTE = '(*excludes shipping)'


def _text(response):
    """Return the page as plain text with tags removed and whitespace collapsed."""
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', response.content.decode()))


class RetailerShippingNoteTest(TestCase):
    """Only Gaming Frome carries the note."""

    def test_note_text_is_the_agreed_wording(self):
        """The wording is exactly what the site owner asked for."""
        self.assertEqual(SHIPPING_NOTE, NOTE)

    def test_gaming_frome_has_the_note(self):
        """Gaming Frome's retailer record returns the note."""
        retailer = Retailer.objects.create(name='Gaming Frome', slug='gaming-frome', website='https://www.gamingfrome.co.uk')
        self.assertEqual(retailer.shipping_note, NOTE)

    def test_other_retailers_have_no_note(self):
        """Every other retailer returns an empty note."""
        for slug in ('wayland-games', 'zatu-games', 'ebay-uk', 'games-workshop'):
            retailer = Retailer(name=slug, slug=slug)
            self.assertEqual(retailer.shipping_note, '', slug)


@override_settings(STORAGES=_TEST_STORAGES)
class ShippingNoteOnProductPageTest(TestCase):
    """The note shows on Gaming Frome's row of a UK product page and nowhere else."""

    def setUp(self):
        """Create one product priced by Gaming Frome and Wayland Games in the UK."""
        category = Category.objects.create(name='Warhammer 40,000', slug='warhammer-40000')
        faction = Faction.objects.create(name='Space Marines', slug='space-marines', category=category)
        self.product = Product.objects.create(
            name='Test Box', slug='test-box', gw_sku='T-1', category=category, faction=faction,
            msrp=decimal.Decimal('55.00'), msrp_gbp=decimal.Decimal('45.00'), is_active=True,
        )
        self.frome = Retailer.objects.create(
            name='Gaming Frome', slug='gaming-frome', website='https://www.gamingfrome.co.uk', is_uk=True,
        )
        self.wayland = Retailer.objects.create(
            name='Wayland Games', slug='wayland-games', website='https://www.waylandgames.co.uk', is_uk=True,
        )

    def _price(self, retailer, price, **extra):
        """Create one price row for the test product."""
        return CurrentPrice.objects.create(
            product=self.product, retailer=retailer, price=decimal.Decimal(price),
            url=f'https://example.test/{retailer.slug}', in_stock=True, **extra,
        )

    def test_gaming_frome_row_shows_the_note(self):
        """Gaming Frome's row carries the note right after its price."""
        self._price(self.frome, '30.00')
        self._price(self.wayland, '32.00')
        response = self.client.get('/uk/products/test-box/')
        self.assertEqual(response.status_code, 200)
        self.assertRegex(_text(response), r'£30\.00 (Best )?\(\*excludes shipping\)')

    def test_headline_shows_the_note_when_gaming_frome_is_cheapest(self):
        """The Best Price headline names Gaming Frome with the note; the table row has it too."""
        self._price(self.frome, '30.00')
        self._price(self.wayland, '32.00')
        response = self.client.get('/uk/products/test-box/')
        self.assertRegex(
            response.content.decode(),
            r'best-price-retailer">\s*at Gaming Frome\s*<span class="best-price-note">\(\*excludes shipping\)</span>',
        )
        self.assertEqual(_text(response).count(NOTE), 2)

    def test_headline_has_no_note_when_another_retailer_is_cheapest(self):
        """With Wayland cheapest, the headline has no note and only Gaming Frome's own row does."""
        self._price(self.wayland, '28.00')
        self._price(self.frome, '30.00')
        response = self.client.get('/uk/products/test-box/')
        self.assertRegex(response.content.decode(), r'best-price-retailer">\s*at Wayland Games\s*(?!<span class="best-price-note">)')
        self.assertNotIn('best-price-note', response.content.decode())
        self.assertEqual(_text(response).count(NOTE), 1)

    def test_no_note_without_a_gaming_frome_row(self):
        """A page with only other retailers has no note."""
        self._price(self.wayland, '32.00')
        response = self.client.get('/uk/products/test-box/')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(NOTE, _text(response))

    def test_no_note_on_a_row_without_a_price(self):
        """A Gaming Frome row marked not available has no price, so nothing to qualify."""
        CurrentPrice.objects.create(
            product=self.product, retailer=self.frome, price=None, url='', in_stock=False, not_available=True,
        )
        self._price(self.wayland, '32.00')
        response = self.client.get('/uk/products/test-box/')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(NOTE, _text(response))

    def test_us_page_has_no_note(self):
        """The US product page never lists Gaming Frome, so it never shows the note."""
        self._price(self.frome, '30.00')
        response = self.client.get('/products/test-box/')
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(NOTE, _text(response))
