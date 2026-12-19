"""
Tests for the two browse page speed fixes.

1. The saved (cached) copy of a browse page holds only that page's products.
   Pickling a paginator pickles its whole queryset, so saving the copy used to
   load every matching product from the database.
2. PostgreSQL's JIT compiler is switched off for the app's connections.

Run with: python manage.py test products.tests_browse_speed --settings=thrifthammer.test_settings
"""

import decimal
import re

from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from prices.models import CurrentPrice
from products.models import Category, Faction, Product, Retailer
from products.tests import _TEST_STORAGES
from products.views import PRODUCTS_PER_PAGE

_LOCMEM = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'browse-speed'}}
EXTRA = 5
TOTAL = PRODUCTS_PER_PAGE + EXTRA
VARIANTS = (
    ('/products/', {}),
    ('/products/', {'page': '2'}),
    ('/products/', {'page': '999'}),
    ('/products/', {'page': 'abc'}),
    ('/products/', {'sort': 'price_asc', 'category': 'warhammer-40000', 'faction': 'space-marines'}),
    ('/products/', {'q': 'no-such-kit'}),
    ('/uk/products/', {}),
    ('/uk/products/', {'page': '2'}),
)


def _html(response):
    """Return the page without its per-request CSRF token."""
    return re.sub(r'name="csrfmiddlewaretoken" value="[^"]+"', '', response.content.decode())


@override_settings(STORAGES=_TEST_STORAGES, CACHES=_LOCMEM)
class BrowsePageCacheTest(TestCase):
    """The saved copy of a browse page is small and renders the same page."""

    @classmethod
    def setUpTestData(cls):
        """Create one full page of products and a few more, each priced in the US and UK."""
        category = Category.objects.create(name='Warhammer 40,000', slug='warhammer-40000')
        faction = Faction.objects.create(name='Space Marines', slug='space-marines', category=category)
        amazon = Retailer.objects.create(name='Amazon', slug='amazon', website='https://www.amazon.com')
        wayland = Retailer.objects.create(
            name='Wayland Games', slug='wayland-games', website='https://www.waylandgames.co.uk', is_uk=True,
        )
        for number in range(TOTAL):
            product = Product.objects.create(
                name=f'Kit {number:02d}', slug=f'kit-{number:02d}', gw_sku=f'K-{number:02d}',
                category=category, faction=faction, is_active=True,
                msrp=decimal.Decimal('50.00'), msrp_gbp=decimal.Decimal('40.00'),
            )
            for retailer, currency in ((amazon, 'USD'), (wayland, 'GBP')):
                CurrentPrice.objects.create(
                    product=product, retailer=retailer, currency=currency, in_stock=True,
                    price=decimal.Decimal('39.00') - decimal.Decimal(number) / 10,
                    url=f'https://example.test/{retailer.slug}/{number}',
                )

    def setUp(self):
        """Start every test with an empty cache."""
        cache.clear()

    def test_saved_copy_keeps_only_the_shown_products(self):
        """A repeat visit still knows the totals but carries no extra products."""
        self.client.get('/products/', {'sort': 'name'})
        context = self.client.get('/products/', {'sort': 'name'}).context
        self.assertEqual(list(context['paginator'].object_list), [])
        self.assertEqual(context['paginator'].count, TOTAL)
        self.assertEqual(context['paginator'].num_pages, 2)
        self.assertEqual([p.name for p in context['page_obj']], [p.name for p in context['products']])
        self.assertEqual(len(context['products']), PRODUCTS_PER_PAGE)

    def test_building_the_page_never_loads_the_whole_catalogue(self):
        """Apart from the count, the only product query asks for one page."""
        with CaptureQueriesContext(connection) as captured:
            self.client.get('/products/')
        listing = [
            q['sql'] for q in captured.captured_queries
            if '"min_price"' in q['sql'] and not q['sql'].startswith('SELECT COUNT')
        ]
        self.assertEqual(len(listing), 1, listing)
        self.assertIn(f'LIMIT {PRODUCTS_PER_PAGE}', listing[0])

    def test_repeat_visit_shows_the_same_page(self):
        """The first (built) and second (saved) responses match for each kind of request."""
        for path, params in VARIANTS:
            with self.subTest(path=path, params=params):
                first = self.client.get(path, params)
                second = self.client.get(path, params)
                self.assertEqual(first.status_code, 200)
                self.assertEqual(_html(first), _html(second))

    def test_page_links_survive_the_saved_copy(self):
        """Page two from the saved copy shows the remaining products and its links."""
        self.client.get('/products/', {'sort': 'name', 'page': '2'})
        response = self.client.get('/products/', {'sort': 'name', 'page': '2'})
        self.assertEqual(len(response.context['products']), EXTRA)
        self.assertContains(response, f'<strong style="color:var(--text-primary);">{TOTAL}</strong>')
        self.assertContains(response, 'aria-current="page">2</span>')
        self.assertContains(response, 'page=1" aria-label="Previous page"')
        self.assertContains(response, 'aria-disabled="true">Next')


class PostgresJitSettingTest(SimpleTestCase):
    """PostgreSQL connections start with JIT off; other databases are untouched."""

    def test_postgres_connections_turn_jit_off(self):
        """A PostgreSQL database gets the start-up option."""
        from thrifthammer.settings import _disable_postgres_jit
        database = _disable_postgres_jit({'ENGINE': 'django.db.backends.postgresql'})
        self.assertEqual(database['OPTIONS'], {'options': '-c jit=off'})

    def test_existing_options_are_kept(self):
        """Options already on the database stay, with JIT added after them."""
        from thrifthammer.settings import _disable_postgres_jit
        database = _disable_postgres_jit({
            'ENGINE': 'django.db.backends.postgresql',
            'OPTIONS': {'sslmode': 'require', 'options': '-c statement_timeout=5000'},
        })
        self.assertEqual(
            database['OPTIONS'],
            {'sslmode': 'require', 'options': '-c statement_timeout=5000 -c jit=off'},
        )

    def test_other_databases_are_left_alone(self):
        """SQLite does not accept the option, so it is not added."""
        from thrifthammer.settings import _disable_postgres_jit
        sqlite = {'ENGINE': 'django.db.backends.sqlite3', 'NAME': 'x'}
        self.assertEqual(_disable_postgres_jit(dict(sqlite)), sqlite)

    def test_the_site_database_setting_uses_it(self):
        """The setting the live site loads has the option whenever it is PostgreSQL."""
        from thrifthammer import settings as site_settings
        database = site_settings.DATABASES['default']
        if 'postgresql' not in database['ENGINE']:
            self.skipTest('No PostgreSQL database URL is configured here.')
        self.assertIn('-c jit=off', database['OPTIONS']['options'])
