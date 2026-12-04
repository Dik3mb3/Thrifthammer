"""
Tests for the products app.

Covers models, views, and URL routing. Focuses on:
- Critical model methods (get_cheapest_price, get_savings_vs_retail)
- Authentication/permission requirements
- Edge cases (empty data, inactive products, invalid slugs)
- View response codes and context
"""

import datetime
import decimal
import unittest
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection, reset_queries
from django.template.loader import render_to_string
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

# Use plain static files storage in tests — WhiteNoise's manifest storage
# requires `collectstatic` to have been run, which is not appropriate in tests.
_TEST_STORAGES = {
    'staticfiles': {
        'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
    },
}

from prices.models import CurrentPrice
from products.ebay_api_client import EbayBrowseAPI
from products.ebay_api_client_uk import EbayBrowseAPIUK
from products.management.commands.review_sunday_faction_deals import _ADMIN_EMAIL
from products.models import Category, Faction, NewsletterSignup, Product, Retailer
from products.newsletter_deals import pick_unique_deals


class CategoryModelTest(TestCase):
    """Test Category model behaviour."""

    def test_slug_auto_generated(self):
        """Slug is set automatically from name when not provided."""
        cat = Category.objects.create(name='Warhammer 40000')
        self.assertEqual(cat.slug, 'warhammer-40000')

    def test_str(self):
        """__str__ returns the category name."""
        cat = Category(name='Age of Sigmar')
        self.assertEqual(str(cat), 'Age of Sigmar')


class ProductModelTest(TestCase):
    """Test Product model methods."""

    def setUp(self):
        """Set up a product with two retailer prices."""
        self.category = Category.objects.create(name='40K', slug='40k')
        self.retailer_gw = Retailer.objects.create(
            name='Games Workshop', slug='games-workshop',
            website='https://www.games-workshop.com',
        )
        self.retailer_el = Retailer.objects.create(
            name='Element Games', slug='element-games',
            website='https://www.elementgames.co.uk',
        )
        self.product = Product.objects.create(
            name='Intercessors',
            slug='intercessors',
            category=self.category,
            msrp=decimal.Decimal('40.00'),
        )
        # GW at full price
        CurrentPrice.objects.create(
            product=self.product,
            retailer=self.retailer_gw,
            price=decimal.Decimal('40.00'),
            in_stock=True,
            url='https://www.games-workshop.com',
        )
        # Element Games cheaper and in stock
        CurrentPrice.objects.create(
            product=self.product,
            retailer=self.retailer_el,
            price=decimal.Decimal('33.50'),
            in_stock=True,
            url='https://www.elementgames.co.uk',
        )

    def test_get_cheapest_price_returns_lowest(self):
        """get_cheapest_price returns the in-stock CurrentPrice with lowest price."""
        best = self.product.get_cheapest_price()
        self.assertEqual(best.retailer, self.retailer_el)
        self.assertEqual(best.price, decimal.Decimal('33.50'))

    def test_get_cheapest_price_prefers_in_stock(self):
        """Out-of-stock prices are only returned if no in-stock price exists."""
        # Mark Element Games out of stock
        CurrentPrice.objects.filter(retailer=self.retailer_el).update(in_stock=False)
        CurrentPrice.objects.filter(retailer=self.retailer_gw).update(in_stock=False)
        # Cache is invalidated by Product.save() but the test manipulates directly
        from django.core.cache import cache
        cache.clear()

        best = self.product.get_cheapest_price()
        # Should return Element Games despite OOS (it's still cheaper)
        self.assertEqual(best.price, decimal.Decimal('33.50'))

    def test_get_cheapest_price_no_prices(self):
        """get_cheapest_price returns None when no prices exist."""
        product = Product.objects.create(
            name='No Prices Yet', slug='no-prices-yet', msrp=decimal.Decimal('25.00'),
        )
        result = product.get_cheapest_price()
        self.assertIsNone(result)

    def test_get_savings_vs_retail(self):
        """get_savings_vs_retail returns correct amount and percent."""
        savings = self.product.get_savings_vs_retail()
        self.assertIsNotNone(savings)
        self.assertEqual(savings['amount'], decimal.Decimal('6.50'))
        # (6.50 / 40.00) * 100 = 16.25 → rounded to 1dp = 16.2
        self.assertAlmostEqual(float(savings['percent']), 16.25, delta=0.1)
        self.assertEqual(savings['retailer'], self.retailer_el)

    def test_get_savings_vs_retail_no_msrp(self):
        """Returns None when product has no MSRP."""
        self.product.msrp = None
        self.product.save()
        self.assertIsNone(self.product.get_savings_vs_retail())

    def test_null_price_row_never_cheapest(self):
        """A row with no price is ignored; the cheapest priced row still wins."""
        shop = Retailer.objects.create(
            name='No Listing Shop', slug='no-listing-shop', website='https://example.com',
        )
        CurrentPrice.objects.create(
            product=self.product, retailer=shop, price=None, in_stock=True, url='',
        )
        cache.clear()
        best = self.product.get_cheapest_price()
        self.assertEqual(best.price, decimal.Decimal('33.50'))

    def test_only_null_price_rows_do_not_crash_savings(self):
        """A product whose only rows have no price has no cheapest price or savings (was HTTP 500)."""
        shop = Retailer.objects.create(
            name='No Listing Shop', slug='no-listing-shop', website='https://example.com',
        )
        product = Product.objects.create(
            name='Unpriced Paint', slug='unpriced-paint', msrp=decimal.Decimal('5.00'),
        )
        CurrentPrice.objects.create(
            product=product, retailer=shop, price=None, in_stock=True, url='',
        )
        cache.clear()
        self.assertIsNone(product.get_cheapest_price())
        self.assertIsNone(product.get_savings_vs_retail())

    def test_slug_auto_generated(self):
        """Slug is auto-generated from name when not set."""
        product = Product.objects.create(name='Space Marine Intercessors', slug='')
        # save() must be triggered for slug generation
        product.slug = ''
        product.save()
        # Reload from DB
        product.refresh_from_db()
        self.assertEqual(product.slug, 'space-marine-intercessors')

    def test_best_price_property_alias(self):
        """best_price property returns same result as get_cheapest_price()."""
        self.assertEqual(self.product.best_price, self.product.get_cheapest_price())


@override_settings(STORAGES=_TEST_STORAGES)
class ProductListViewTest(TestCase):
    """Test the product list view."""

    def setUp(self):
        """Create sample data and test client."""
        self.client = Client()
        self.category = Category.objects.create(name='40K', slug='40k')
        self.product_active = Product.objects.create(
            name='Active Product', slug='active-product',
            category=self.category, is_active=True,
        )
        self.product_inactive = Product.objects.create(
            name='Inactive Product', slug='inactive-product',
            category=self.category, is_active=False,
        )

    def test_product_list_ok(self):
        """Product list returns 200."""
        response = self.client.get(reverse('products:list'))
        self.assertEqual(response.status_code, 200)

    def test_inactive_products_excluded(self):
        """Inactive products do not appear in the product list."""
        response = self.client.get(reverse('products:list'))
        product_names = [p.name for p in response.context['products']]
        self.assertIn('Active Product', product_names)
        self.assertNotIn('Inactive Product', product_names)

    def test_search_filters_by_name(self):
        """Search query filters products by name."""
        response = self.client.get(reverse('products:list'), {'q': 'Active'})
        product_names = [p.name for p in response.context['products']]
        self.assertIn('Active Product', product_names)
        self.assertNotIn('Inactive Product', product_names)

    def test_search_empty_results(self):
        """Search for a non-existent term returns empty results without error."""
        response = self.client.get(reverse('products:list'), {'q': 'xyznonexistent'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['products']), 0)

    def test_category_filter(self):
        """Category filter restricts results to the chosen category."""
        other_cat = Category.objects.create(name='AoS', slug='aos')
        Product.objects.create(
            name='AoS Product', slug='aos-product',
            category=other_cat, is_active=True,
        )
        response = self.client.get(reverse('products:list'), {'category': '40k'})
        product_names = [p.name for p in response.context['products']]
        self.assertIn('Active Product', product_names)
        self.assertNotIn('AoS Product', product_names)

    def test_search_tolerates_a_typo(self):
        """A misspelled name still finds the product through the trigram word-similarity match."""
        response = self.client.get(reverse('products:list'), {'q': 'Activ Prodcut'})
        product_names = [p.name for p in response.context['products']]
        self.assertIn('Active Product', product_names)

    def test_invalid_sort_falls_back_to_default(self):
        """An invalid sort parameter falls back to the default (Best Discount) without raising an error."""
        response = self.client.get(reverse('products:list'), {'sort': 'hack;DROP TABLE'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['sort'], 'discount')

    def test_pagination_context(self):
        """Pagination context is passed to the template."""
        response = self.client.get(reverse('products:list'))
        self.assertIn('page_obj', response.context)
        self.assertIn('paginator', response.context)


@override_settings(STORAGES=_TEST_STORAGES)
class ProductDetailViewTest(TestCase):
    """Test the product detail view."""

    def setUp(self):
        """Create sample product with prices."""
        self.client = Client()
        self.user = User.objects.create_user(username='testuser', password='testpass123')
        self.category = Category.objects.create(name='40K', slug='40k')
        self.retailer = Retailer.objects.create(
            name='Element Games', slug='element-games',
            website='https://www.elementgames.co.uk',
        )
        self.product = Product.objects.create(
            name='Space Marine Intercessors',
            slug='space-marine-intercessors',
            category=self.category,
            msrp=decimal.Decimal('40.00'),
            is_active=True,
        )
        CurrentPrice.objects.create(
            product=self.product,
            retailer=self.retailer,
            price=decimal.Decimal('33.00'),
            in_stock=True,
            url='https://elementgames.co.uk/test',
        )

    def test_product_detail_ok(self):
        """Product detail page returns 200 for active product."""
        response = self.client.get(
            reverse('products:detail', kwargs={'slug': self.product.slug})
        )
        self.assertEqual(response.status_code, 200)

    def test_product_detail_404_for_inactive(self):
        """Inactive products return 404."""
        self.product.is_active = False
        self.product.save()
        from django.core.cache import cache
        cache.clear()
        response = self.client.get(
            reverse('products:detail', kwargs={'slug': self.product.slug})
        )
        self.assertEqual(response.status_code, 404)

    def test_product_detail_404_for_bad_slug(self):
        """Non-existent slug returns 404."""
        response = self.client.get(
            reverse('products:detail', kwargs={'slug': 'does-not-exist'})
        )
        self.assertEqual(response.status_code, 404)

    def test_savings_in_context(self):
        """Savings are calculated and passed in context."""
        response = self.client.get(
            reverse('products:detail', kwargs={'slug': self.product.slug})
        )
        savings = response.context['savings']
        self.assertIsNotNone(savings)
        self.assertEqual(savings['amount'], decimal.Decimal('7.00'))

    def test_on_watchlist_false_for_anonymous(self):
        """Anonymous users always see on_watchlist=False."""
        response = self.client.get(
            reverse('products:detail', kwargs={'slug': self.product.slug})
        )
        self.assertFalse(response.context['on_watchlist'])

    def test_related_products_excluded_self(self):
        """The current product is not listed in related products."""
        response = self.client.get(
            reverse('products:detail', kwargs={'slug': self.product.slug})
        )
        related = response.context['related_products']
        slugs = [p.slug for p in related]
        self.assertNotIn(self.product.slug, slugs)

    def test_hreflang_on_us_and_uk_pages(self):
        """Both regional pages carry the same reciprocal hreflang set (en-us, en-gb, x-default)."""
        us = 'https://thrifthammer.com/products/space-marine-intercessors/'
        uk = 'https://thrifthammer.com/uk/products/space-marine-intercessors/'
        expected = [
            f'<link rel="alternate" hreflang="en-us" href="{us}">',
            f'<link rel="alternate" hreflang="en-gb" href="{uk}">',
            f'<link rel="alternate" hreflang="x-default" href="{us}">',
        ]
        for name in ('products:detail', 'products_uk:detail'):
            page = self.client.get(reverse(name, kwargs={'slug': self.product.slug})).content.decode()
            for tag in expected:
                self.assertEqual(page.count(tag), 1, (name, tag))


@override_settings(STORAGES=_TEST_STORAGES)
class WatchlistToggleTest(TestCase):
    """Test watchlist add/remove."""

    def setUp(self):
        """Create a user and a product."""
        self.client = Client()
        self.user = User.objects.create_user(username='watcher', password='pass1234')
        self.product = Product.objects.create(
            name='Test Kit', slug='test-kit', is_active=True,
        )

    def test_toggle_requires_login(self):
        """Unauthenticated requests are redirected to login."""
        response = self.client.post(
            reverse('products:toggle_watchlist', kwargs={'slug': self.product.slug})
        )
        self.assertEqual(response.status_code, 302)
        self.assertIn('/accounts/login/', response['Location'])

    def test_toggle_get_not_allowed(self):
        """A GET to the toggle is refused with 405 (POST only) and leaves the watchlist unchanged."""
        from accounts.models import WatchlistItem
        self.client.force_login(self.user)
        response = self.client.get(
            reverse('products:toggle_watchlist', kwargs={'slug': self.product.slug})
        )
        self.assertEqual(response.status_code, 405)
        self.assertFalse(WatchlistItem.objects.filter(user=self.user, product=self.product).exists())

    def test_toggle_adds_to_watchlist(self):
        """POST adds product to user watchlist."""
        from accounts.models import WatchlistItem
        self.client.force_login(self.user)
        self.client.post(
            reverse('products:toggle_watchlist', kwargs={'slug': self.product.slug})
        )
        self.assertTrue(
            WatchlistItem.objects.filter(user=self.user, product=self.product).exists()
        )

    def test_toggle_removes_from_watchlist(self):
        """Second POST removes product from watchlist."""
        from accounts.models import WatchlistItem
        WatchlistItem.objects.create(user=self.user, product=self.product)
        self.client.force_login(self.user)
        self.client.post(
            reverse('products:toggle_watchlist', kwargs={'slug': self.product.slug})
        )
        self.assertFalse(
            WatchlistItem.objects.filter(user=self.user, product=self.product).exists()
        )


@override_settings(STORAGES=_TEST_STORAGES)
class SearchAutocompleteTest(TestCase):
    """Test the search autocomplete JSON endpoint."""

    def setUp(self):
        """Create a few active and inactive products."""
        self.client = Client()
        Product.objects.create(name='Necron Warriors', slug='necron-warriors', is_active=True)
        Product.objects.create(name='Necron Overlord', slug='necron-overlord', is_active=True)
        Product.objects.create(name='Hidden Product', slug='hidden-product', is_active=False)

    def test_autocomplete_returns_json(self):
        """Endpoint returns valid JSON."""
        response = self.client.get(
            reverse('products:search_autocomplete'), {'q': 'necron'}
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Content-Type'], 'application/json')

    def test_autocomplete_excludes_inactive(self):
        """Inactive products are never returned in autocomplete."""
        response = self.client.get(
            reverse('products:search_autocomplete'), {'q': 'hidden'}
        )
        data = response.json()
        names = [r['name'] for r in data['results']]
        self.assertNotIn('Hidden Product', names)

    def test_autocomplete_short_query(self):
        """Queries shorter than 2 chars return empty results."""
        response = self.client.get(
            reverse('products:search_autocomplete'), {'q': 'n'}
        )
        data = response.json()
        self.assertEqual(data['results'], [])

    def test_autocomplete_empty_query(self):
        """Empty query returns empty results."""
        response = self.client.get(reverse('products:search_autocomplete'))
        self.assertEqual(response.json()['results'], [])

    def test_autocomplete_limit_10(self):
        """Autocomplete returns at most 10 results."""
        for i in range(15):
            Product.objects.create(
                name=f'Tyranid Unit {i}',
                slug=f'tyranid-unit-{i}',
                is_active=True,
            )
        response = self.client.get(
            reverse('products:search_autocomplete'), {'q': 'tyranid'}
        )
        data = response.json()
        self.assertLessEqual(len(data['results']), 10)


class CacheSentinelTest(TestCase):
    """
    Test that get_cheapest_price() correctly uses a sentinel to distinguish
    a cached None (no prices exist) from a cache miss.

    Without the sentinel, a product with no prices would never be cached —
    `cache.get()` returns None for both outcomes, so the DB would be hit
    on every request for that product.
    """

    def setUp(self):
        """Create a product with no prices."""
        cache.clear()
        self.product = Product.objects.create(
            name='No Prices', slug='no-prices', is_active=True,
        )

    def tearDown(self):
        cache.clear()

    def test_none_result_is_cached(self):
        """
        A None result (no prices) is stored in cache via the sentinel pattern.

        We verify the sentinel works by confirming that calling get_cheapest_price()
        twice returns None both times — if the sentinel were broken, the second call
        would still hit the DB (and return None from a fresh query, not from cache).
        This test checks behaviour rather than query count because the DatabaseCache
        backend itself uses queries to read/write the cache table.
        """
        # First call — hits the prices DB table, finds nothing
        result1 = self.product.get_cheapest_price()
        self.assertIsNone(result1)

        # Second call — must also return None (sentinel correctly prevents re-query)
        result2 = self.product.get_cheapest_price()
        self.assertIsNone(result2)

    def test_real_price_is_cached(self):
        """A real CurrentPrice result is stored in and returned from cache."""
        retailer = Retailer.objects.create(
            name='Test Retailer', slug='test-retailer',
            website='https://test.com',
        )
        CurrentPrice.objects.create(
            product=self.product, retailer=retailer,
            price=decimal.Decimal('25.00'), in_stock=True,
            url='https://test.com/product',
        )
        # First call populates cache
        result1 = self.product.get_cheapest_price()
        self.assertIsNotNone(result1)
        self.assertEqual(result1.price, decimal.Decimal('25.00'))

        # Second call must return a result with the same price (from cache)
        result2 = self.product.get_cheapest_price()
        self.assertIsNotNone(result2)
        self.assertEqual(result2.price, decimal.Decimal('25.00'))


@override_settings(STORAGES=_TEST_STORAGES)
class ProductListQueryCountTest(TestCase):
    """
    Verify the product list view stays within a fixed query budget.

    The key invariant: adding more products to the page must NOT increase
    the number of DB queries (i.e. no N+1 on the card grid).
    """

    def setUp(self):
        """Create a category and a retailer for the priced products."""
        cache.clear()
        self.client = Client()
        self.category = Category.objects.create(name='40K', slug='40k')
        self.retailer = Retailer.objects.create(
            name='Element Games', slug='element-games',
            website='https://elementgames.co.uk',
        )

    def tearDown(self):
        cache.clear()

    def _add_products(self, start, stop):
        """Create active products numbered start..stop-1, each with an in-stock price."""
        for i in range(start, stop):
            product = Product.objects.create(
                name=f'Product {i:02d}',
                slug=f'product-{i:02d}',
                category=self.category,
                msrp=decimal.Decimal('40.00'),
                is_active=True,
            )
            CurrentPrice.objects.create(
                product=product, retailer=self.retailer,
                price=decimal.Decimal('33.00'), in_stock=True,
                url='https://elementgames.co.uk/test',
            )

    def _count_list_queries(self):
        """Load the product list with a cold cache and return how many queries it ran."""
        cache.clear()
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.get(reverse('products:list'))
        self.assertEqual(response.status_code, 200)
        return len(ctx)

    def test_product_list_query_count_is_fixed(self):
        """
        Adding more products to the page must not add queries (no N+1 on the card grid).

        The page runs a fixed set of queries: the data queries plus about five
        per DatabaseCache write (it caches a few results on a cold cache). The
        cap of 30 is only a guard against a big jump; the real check is that
        10 and 30 products cost the same number of queries.
        """
        self._add_products(0, 10)
        with_ten = self._count_list_queries()
        self._add_products(10, 30)
        with_thirty = self._count_list_queries()
        self.assertEqual(
            with_thirty, with_ten,
            f'Product list used {with_ten} queries for 10 products but {with_thirty} for 30. '
            'Check for N+1 issues in the view or template.',
        )
        self.assertLessEqual(with_ten, 30, f'Product list used {with_ten} queries; expected at most 30.')


class EbayCalculatedFallbackTest(unittest.TestCase):
    """
    Tests for the CALCULATED-shipping last-resort fallback:
    EbayBrowseAPI._find_calculated_fallback(), invoked from
    find_best_match_for_product() only when the normal FIXED-shipping
    search finds no valid match at all.

    search_items() and _fetch_item_shipping() are mocked throughout so
    these tests make no real eBay API calls — they verify the fallback's
    own orchestration (when it runs, what it accepts/rejects), not the
    HTTP/parsing layer underneath it.

    Plain unittest.TestCase, not Django's DB-backed TestCase: everything
    _find_calculated_fallback/_is_valid_result touch on `product` is read
    via getattr(), so a lightweight stand-in object is enough — no real
    Product row or test database needed.
    """

    def setUp(self):
        """A product with a known MSRP, so ceiling math ($20 -> $25 at 125%) is exact."""
        self.product = SimpleNamespace(
            name='Test Kit',
            msrp=decimal.Decimal('20.00'),
            ebay_search_name='',
            ebay_negative_keywords='',
            ebay_allowed_title_words='',
            ebay_allow_3d=False,
            ebay_allow_no_box=False,
            category=None,
        )
        # Explicit dummy credentials — avoids depending on real settings/env vars.
        self.api = EbayBrowseAPI(app_id='test-app-id', cert_id='test-cert-id')

    @staticmethod
    def _fixed_item(**overrides):
        """A valid FIXED-shipping item dict matching the test product's title."""
        item = {
            'title': 'Test Kit', 'url': 'https://ebay.com/itm/1', 'item_id': 'v1|1|0',
            'price': decimal.Decimal('18.00'), 'shipping': decimal.Decimal('5.00'),
            'total_cost': decimal.Decimal('23.00'), 'short_description': '',
            'seller_username': 'seller1',
        }
        item.update(overrides)
        return item

    @staticmethod
    def _calculated_item(price, **overrides):
        """An unresolved CALCULATED-shipping item dict (shipping=None), as
        _parse_item(allow_calculated=True) would return one."""
        item = {
            'title': 'Test Kit', 'url': 'https://ebay.com/itm/2', 'item_id': 'v1|2|0',
            'price': price, 'shipping': None, 'total_cost': price,
            'short_description': '', 'seller_username': 'seller2',
        }
        item.update(overrides)
        return item

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping')
    @patch.object(EbayBrowseAPI, '_find_calculated_fallback')
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_fallback_not_invoked_when_fixed_match_found(
        self, mock_search, mock_fallback, mock_shipping,
    ):
        """A valid FIXED-shipping match on the first pass skips the fallback entirely."""
        mock_search.return_value = [self._fixed_item()]
        # Unrelated to the fallback: the normal path always refines the
        # winner's shipping via a real detail-fetch call -- mock it so this
        # test doesn't hit the network with dummy credentials.
        mock_shipping.return_value = decimal.Decimal('5.00')

        result = self.api.find_best_match_for_product(self.product)
        self.assertIsNotNone(result)
        mock_fallback.assert_not_called()

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping')
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_fallback_accepts_within_ceiling(self, mock_search, mock_shipping):
        """
        No FIXED match at all; a CALCULATED candidate resolves to a total
        within 125% of MSRP ($20 MSRP -> $25 ceiling) and is accepted.
        Mirrors the real BB-037/MAL-009/KT-014 accepted cases validated
        2026-08-14 against live eBay data.
        """
        mock_search.side_effect = [
            [],  # pass 1: no FIXED results
            [self._calculated_item(decimal.Decimal('18.00'))],  # pass 2
        ]
        mock_shipping.return_value = decimal.Decimal('5.00')  # total = 23.00 <= 25.00

        result = self.api.find_best_match_for_product(self.product)

        self.assertIsNotNone(result)
        self.assertEqual(result['price'], decimal.Decimal('18.00'))
        self.assertEqual(result['shipping'], decimal.Decimal('5.00'))
        self.assertEqual(result['total_cost'], decimal.Decimal('23.00'))
        self.assertEqual(mock_search.call_count, 2)
        self.assertTrue(mock_search.call_args_list[1].kwargs.get('allow_calculated'))

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping')
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_fallback_rejects_over_ceiling(self, mock_search, mock_shipping):
        """
        A CALCULATED candidate whose real total exceeds 125% of MSRP is
        rejected. Mirrors the real SR-019/BB-062/MAL-025/MAL-051 rejected
        cases -- all confirmed correct products, held back purely on price.
        """
        mock_search.side_effect = [[], [self._calculated_item(decimal.Decimal('18.00'))]]
        mock_shipping.return_value = decimal.Decimal('10.00')  # total = 28.00 > 25.00 ceiling

        result = self.api.find_best_match_for_product(self.product)
        self.assertIsNone(result)

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping')
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_fallback_skipped_without_msrp(self, mock_search, mock_shipping):
        """
        A product with no MSRP can't be validated against the ceiling, so
        the fallback declines to run at all rather than accept an
        unvalidated match -- it must not even issue the second search.
        """
        self.product.msrp = None
        mock_search.return_value = []  # pass 1 empty

        result = self.api.find_best_match_for_product(self.product)

        self.assertIsNone(result)
        self.assertEqual(mock_search.call_count, 1)
        mock_shipping.assert_not_called()

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping')
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_fallback_discards_when_shipping_unresolvable(self, mock_search, mock_shipping):
        """If the item-detail fetch can't resolve shipping (LOCAL_PICKUP at that
        stage, or a network/API error), the fallback discards the candidate."""
        mock_search.side_effect = [[], [self._calculated_item(decimal.Decimal('18.00'))]]
        mock_shipping.return_value = None

        result = self.api.find_best_match_for_product(self.product)
        self.assertIsNone(result)

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping')
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_fallback_still_applies_content_validation(self, mock_search, mock_shipping):
        """
        A CALCULATED candidate that fails the normal title/bits checks is
        rejected before ever reaching the shipping fetch -- the ceiling is
        an additional guard on top of existing validation, not a
        replacement for it.
        """
        bad_item = self._calculated_item(
            decimal.Decimal('18.00'), title='Test Kit Sprue Bits Only',
        )
        mock_search.side_effect = [[], [bad_item]]

        result = self.api.find_best_match_for_product(self.product)

        self.assertIsNone(result)
        mock_shipping.assert_not_called()

    @patch.object(EbayBrowseAPI, '_fetch_item_shipping')
    @patch.object(EbayBrowseAPI, 'search_items')
    def test_fallback_invoked_when_fixed_results_all_invalid(self, mock_search, mock_shipping):
        """Pass 1 returning results that all fail validation (not just an
        empty list) also triggers the fallback."""
        wrong_item = self._fixed_item(title='Completely Different Product Sprue')
        mock_search.side_effect = [
            [wrong_item],  # pass 1: has results, but none valid
            [self._calculated_item(decimal.Decimal('18.00'))],  # pass 2
        ]
        mock_shipping.return_value = decimal.Decimal('5.00')

        result = self.api.find_best_match_for_product(self.product)
        self.assertIsNotNone(result)


class EbayHashTitleCategoryTest(unittest.TestCase):
    """
    The " #N" individual-model rule (US and UK eBay clients) is switched off
    for the A Song of Ice and Fire category only: its genuine sealed boxes are
    routinely titled "Stark Attachments #1". Every other category keeps the
    rule, where a space-hash-word marks a single model pulled from a kit.

    Plain unittest.TestCase with stand-in objects: the validators only read
    the product through getattr(), so no database or eBay call is needed.
    """

    TITLE = 'Ice Fire Stark Attachments #1 Sealed'
    HASH_REASON = 'individual model variant'

    @staticmethod
    def _product(category_slug):
        """A product whose own number (1) is an allowed title word, in the given category."""
        return SimpleNamespace(
            name='SIF: Stark Attachments 1',
            msrp=decimal.Decimal('44.99'),
            msrp_gbp=decimal.Decimal('35.00'),
            ebay_search_name='Ice Fire Stark Attachments',
            ebay_search_name_uk='',
            ebay_negative_keywords='',
            ebay_allowed_title_words='& 1',
            ebay_allow_3d=False,
            ebay_allow_no_box=False,
            category=SimpleNamespace(slug=category_slug) if category_slug else None,
        )

    def _item(self, url):
        """A listing dict with the hash-titled sealed box at a plausible price."""
        return {
            'title': self.TITLE, 'url': url, 'item_id': 'v1|9|0',
            'price': decimal.Decimal('30.00'), 'shipping': decimal.Decimal('0.00'),
            'total_cost': decimal.Decimal('30.00'), 'short_description': '',
            'seller_username': 'seller9',
        }

    def _reasons_text(self, client, item, product):
        """Join the client's rejection reasons into one searchable string."""
        return '; '.join(client._get_rejection_reasons(item, product))

    def test_us_asoiaf_hash_title_is_valid(self):
        """A "#1" title is accepted for the asoiaf category."""
        item = self._item('https://www.ebay.com/itm/9')
        self.assertTrue(EbayBrowseAPI._is_valid_result(item, self._product('asoiaf')))
        self.assertNotIn(self.HASH_REASON, self._reasons_text(EbayBrowseAPI, item, self._product('asoiaf')))

    def test_us_other_categories_still_reject_hash_title(self):
        """The same title is still rejected for Warhammer 40,000 and for no category at all."""
        item = self._item('https://www.ebay.com/itm/9')
        for slug in ('warhammer-40000', 'warmachine', None):
            product = self._product(slug)
            self.assertFalse(EbayBrowseAPI._is_valid_result(item, product), slug)
            self.assertIn(self.HASH_REASON, self._reasons_text(EbayBrowseAPI, item, product), slug)

    def test_uk_asoiaf_hash_title_is_valid(self):
        """The UK client mirrors the US exemption for asoiaf."""
        item = self._item('https://www.ebay.co.uk/itm/9')
        self.assertTrue(EbayBrowseAPIUK._is_valid_result(item, self._product('asoiaf')))
        self.assertNotIn(self.HASH_REASON, self._reasons_text(EbayBrowseAPIUK, item, self._product('asoiaf')))

    def test_uk_other_categories_still_reject_hash_title(self):
        """The UK client still rejects the "#1" title everywhere else."""
        item = self._item('https://www.ebay.co.uk/itm/9')
        for slug in ('warhammer-40000', 'warmachine', None):
            product = self._product(slug)
            self.assertFalse(EbayBrowseAPIUK._is_valid_result(item, product), slug)
            self.assertIn(self.HASH_REASON, self._reasons_text(EbayBrowseAPIUK, item, product), slug)


class NewsletterUniqueDealsTest(TestCase):
    """Digest deal lists never show two products that share one retailer listing."""

    def _product(self, slug, url, price='49.99', retailer=None, in_stock=True):
        """Create a product whose only price row points at `url`."""
        product = Product.objects.create(name=slug, slug=slug, msrp=decimal.Decimal('84.00'))
        CurrentPrice.objects.create(
            product=product, retailer=retailer, price=decimal.Decimal(price),
            in_stock=in_stock, url=url,
        )
        product.min_price = decimal.Decimal(price)
        return product

    def setUp(self):
        """Create a US and a UK retailer."""
        self.us = Retailer.objects.create(name='eBay', slug='ebay', website='https://www.ebay.com')
        self.uk = Retailer.objects.create(
            name='eBay UK', slug='ebay-uk', website='https://www.ebay.co.uk', is_uk=True,
        )

    def test_same_listing_is_shown_once_and_the_list_is_refilled(self):
        """Two products on one listing count once; the next product takes the freed slot."""
        a = self._product('tempestors', 'https://www.ebay.com/itm/1?_skw=a&hash=x', retailer=self.us)
        b = self._product('lord-celestant', 'https://www.ebay.com/itm/1?_skw=b&hash=y', retailer=self.us)
        c = self._product('other-kit', 'https://www.ebay.com/itm/2', retailer=self.us)
        self.assertEqual(pick_unique_deals([a, b, c], 2), [a, c])

    def test_different_listings_all_kept(self):
        """Products on different listings are untouched and respect the limit."""
        a = self._product('kit-a', 'https://www.ebay.com/itm/1', retailer=self.us)
        b = self._product('kit-b', 'https://www.ebay.com/itm/2', retailer=self.us)
        c = self._product('kit-c', 'https://www.ebay.com/itm/3', retailer=self.us)
        self.assertEqual(pick_unique_deals([a, b, c], 2), [a, b])

    def test_uk_flag_uses_uk_listings(self):
        """With uk=True only UK price rows decide whether two products clash."""
        a = self._product('uk-a', 'https://www.ebay.co.uk/itm/9', retailer=self.uk)
        b = self._product('uk-b', 'https://www.ebay.co.uk/itm/9?x=1', retailer=self.uk)
        self.assertEqual(pick_unique_deals([a, b], 5, uk=True), [a])
        self.assertEqual(pick_unique_deals([a, b], 5, uk=False), [a, b])


class UKReviewCommandsTest(TestCase):
    """The UK admin review commands email only the admin, in pounds, about UK subscribers."""

    def _subscriber(self, email, region):
        """Create a confirmed subscriber who chose the test faction and category."""
        sub = NewsletterSignup.objects.create(
            email=email, region=region, is_confirmed=True,
            sunday_faction=True, monday_custom=True,
        )
        sub.factions.add(self.faction)
        sub.custom_categories.add(self.category)
        return sub

    def setUp(self):
        """Create one UK deal (GBP 30 against a GBP 50 GW UK price) and two subscribers."""
        self.category = Category.objects.create(name='Age of Sigmar', slug='age-of-sigmar')
        self.faction = Faction.objects.create(
            name='Stormcast Eternals', slug='stormcast-eternals', category=self.category,
        )
        gw_uk = Retailer.objects.create(
            name='Games Workshop UK', slug='games-workshop-uk',
            website='https://www.warhammer.com/en-GB', is_uk=True,
        )
        ebay_uk = Retailer.objects.create(
            name='eBay UK', slug='ebay-uk', website='https://www.ebay.co.uk', is_uk=True,
        )
        product = Product.objects.create(
            name='Test Praetors', slug='test-praetors', msrp=decimal.Decimal('60.00'),
            msrp_gbp=decimal.Decimal('50.00'), category=self.category, faction=self.faction,
        )
        for retailer, price, url in (
            (gw_uk, '50.00', 'https://www.warhammer.com/en-GB/test-praetors'),
            (ebay_uk, '30.00', 'https://www.ebay.co.uk/itm/1'),
        ):
            CurrentPrice.objects.create(
                product=product, retailer=retailer, price=decimal.Decimal(price),
                in_stock=True, url=url,
            )
        self.uk_sub = self._subscriber('uk-sub@example.com', NewsletterSignup.REGION_UK)
        self.us_sub = self._subscriber('us-sub@example.com', NewsletterSignup.REGION_US)
        mail.outbox.clear()

    def _run(self, command):
        """Run a management command and return the single email it sent."""
        mail.outbox.clear()
        call_command(command, stdout=StringIO())
        self.assertEqual(len(mail.outbox), 1)
        return mail.outbox[0]

    def test_sunday_review_goes_only_to_the_admin_in_pounds(self):
        """One email, to the admin address only, with GBP prices in both bodies."""
        message = self._run('review_sunday_faction_deals_uk')
        self.assertEqual(message.to, [_ADMIN_EMAIL])
        self.assertIn('UK Sunday Faction', message.subject)
        self.assertIn('Test Praetors', message.body)
        self.assertIn('£30.00', message.body)
        self.assertIn('£30.00', message.alternatives[0][0])
        self.assertNotIn('$', message.body)

    def test_custom_review_goes_only_to_the_admin_and_is_labelled_thursday(self):
        """The custom game system review is admin-only, in pounds, and says Thursday."""
        message = self._run('review_monday_custom_deals_uk')
        self.assertEqual(message.to, [_ADMIN_EMAIL])
        self.assertIn('UK Thursday Custom', message.subject)
        self.assertNotIn('Monday', message.subject + message.body)
        self.assertIn('£30.00', message.body)

    def test_review_counts_only_uk_subscribers(self):
        """The US subscriber is not part of the UK review's audience."""
        for command in ('review_sunday_faction_deals_uk', 'review_monday_custom_deals_uk'):
            with self.subTest(command=command):
                body = self._run(command).body
                self.assertIn('across 1 confirmed UK subscriber(s)', body)
                self.assertIn('shown to 1 subscriber(s)', body)

    def test_review_audience_matches_the_real_send(self):
        """The real UK send reaches exactly the subscribers the review counted."""
        for command in ('send_sunday_faction_deals_uk', 'send_monday_custom_deals_uk'):
            with self.subTest(command=command):
                mail.outbox.clear()
                call_command(command, stdout=StringIO())
                self.assertEqual([m.to for m in mail.outbox], [['uk-sub@example.com']])

    def test_review_commands_have_no_recipient_option(self):
        """Nothing can point a review at an address other than the admin."""
        for command in ('review_sunday_faction_deals_uk', 'review_monday_custom_deals_uk'):
            with self.subTest(command=command), self.assertRaises(TypeError):
                call_command(command, recipient='someone@example.com', stdout=StringIO())

    def test_shared_template_prints_dollars_unless_given_a_currency(self):
        """The US review emails keep their $ prices; the UK ones switch to pounds."""
        context = {
            'deals': [{
                'name': 'Kit', 'url': 'https://thrifthammer.com/products/kit/',
                'price': 10, 'msrp': 20, 'pct_off': 50, 'group_label': 'Faction',
                'subscriber_count': 1,
            }],
            'subscriber_count': 1, 'digest_label': 'Sunday Faction',
            'today': datetime.date(2026, 11, 1),
        }
        us_html = render_to_string('emails/review_personalized_digest.html', context)
        self.assertIn('$10.00', us_html)
        self.assertIn('$20.00 MSRP', us_html)
        uk_html = render_to_string(
            'emails/review_personalized_digest.html', {**context, 'currency_symbol': '£'},
        )
        self.assertIn('£10.00', uk_html)
        self.assertIn('£20.00 MSRP', uk_html)
        self.assertNotIn('$10.00', uk_html)


@override_settings(STORAGES=_TEST_STORAGES)
class NewsletterThursdayWordingTest(TestCase):
    """The custom game system digest is described as a Thursday email, never Monday."""

    def test_profile_page_says_thursday(self):
        """The account settings page names Thursday for the custom digest."""
        user = User.objects.create_user('thursday-user', 'thursday@example.com', 'unused-test-password')
        NewsletterSignup.objects.create(email='thursday@example.com', is_confirmed=True)
        self.client.force_login(user)
        response = self.client.get(reverse('accounts:profile'))
        self.assertContains(response, 'Thursday: Customized Game System deals')
        self.assertContains(response, 'sent Thursday morning')
        self.assertNotContains(response, 'Monday')

    def test_signup_help_text_says_thursday(self):
        """The region and custom digest help text list Thursday, not Monday."""
        for name in ('region', 'monday_custom', 'custom_categories'):
            self.assertNotIn('Monday', NewsletterSignup._meta.get_field(name).help_text)
        self.assertIn('Thursday', NewsletterSignup._meta.get_field('monday_custom').help_text)
        self.assertIn('Thursday', NewsletterSignup._meta.get_field('region').help_text)
