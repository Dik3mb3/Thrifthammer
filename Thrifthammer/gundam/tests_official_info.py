"""Tests for the official Bandai links and kit write-up on Gundam product pages."""
from django.test import TestCase, override_settings

from .models import Product, Series

_TEST_STORAGES = {
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}

_OFFICIAL_URL = 'https://global.bandai-hobby.net/en-us/item/01_0000/'
_MANUAL_URL = 'https://manual.bandai-hobby.net/viewer.php?file=/pdf/1.pdf'


@override_settings(STORAGES=_TEST_STORAGES)
class OfficialInfoPageTest(TestCase):
    """The new sections appear only on kits that have the data for them."""

    def setUp(self):
        """Create one kit with nothing filled in and one fully filled in."""
        series = Series.objects.create(name='Mobile Suit Test Gundam')
        Product.objects.create(name='HG Plain Kit', slug='hg-plain-kit', series=series)
        Product.objects.create(
            name='PG Filled Kit', slug='pg-filled-kit', series=series,
            description='A short note about the kit.',
            official_url=_OFFICIAL_URL, manual_url=_MANUAL_URL,
            highlights='First feature\n\nSecond feature',
            box_contents='Beam rifle\nShield',
            kit_facts='Height: about 380 mm\nLine without a label',
        )

    def _page(self, slug):
        """Return the HTML of a kit's product page."""
        response = self.client.get(f'/gundam/{slug}/')
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_kit_without_data_is_unchanged(self):
        """No manual button, official button or About box until the fields are filled in."""
        html = self._page('hg-plain-kit')
        for text in ('Instruction Manual', 'See Bandai Official Page', 'About This Kit'):
            self.assertNotIn(text, html)

    def test_filled_kit_links_to_bandai(self):
        """Both buttons open Bandai in a new tab and are not marked as affiliate links."""
        html = self._page('pg-filled-kit')
        for url in (_OFFICIAL_URL, _MANUAL_URL):
            self.assertIn(f'href="{url}" target="_blank" rel="noopener noreferrer"', html)
        self.assertEqual(html.count('Instruction Manual'), 1)
        self.assertIn('See Bandai Official Page', html)

    def test_manual_button_sits_under_the_picture(self):
        """The manual button is in the picture column, ahead of the kit's title."""
        html = self._page('pg-filled-kit')
        self.assertLess(html.index('class="product-image-col"'), html.index('Instruction Manual'))
        self.assertLess(html.index('Instruction Manual'), html.index('<h1'))

    def test_filled_kit_shows_write_up(self):
        """The description, features, box contents and kit details are listed."""
        html = self._page('pg-filled-kit')
        for text in ('About This Kit', 'A short note about the kit.', '<li>First feature</li>',
                     '<li>Second feature</li>', '<li>Beam rifle</li>', '<dt>Height</dt>',
                     '<dd>about 380 mm</dd>'):
            self.assertIn(text, html)
        self.assertNotIn('Line without a label', html)

    def test_page_keeps_one_h1(self):
        """The new boxes do not add a second main heading."""
        self.assertEqual(self._page('pg-filled-kit').count('<h1'), 1)

    def test_fact_list_needs_a_label_and_a_value(self):
        """Lines missing either side of the colon are skipped; later colons stay in the value."""
        kit = Product(kit_facts='Scale: 1/60\n: no label\nNo value:\nSize: 2:1')
        self.assertEqual(kit.fact_list, [('Scale', '1/60'), ('Size', '2:1')])
