"""
Tests for the factions app.

Covers the wording of the faction landing page: the Warhammer 40,000 pages
must keep their exact existing text, and a faction in any other category
(A Song of Ice and Fire) must not be labelled as Warhammer. Also covers which
price each deal row shows and how many database queries the page may run.
"""

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from blog.models import Post, Tag
from prices.models import CurrentPrice
from products.models import Category, Faction, Product, Retailer

# Plain static files storage in tests: WhiteNoise's manifest storage needs
# `collectstatic` to have been run, which is not appropriate in tests.
_TEST_STORAGES = {
    'staticfiles': {
        'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
    },
}


@override_settings(STORAGES=_TEST_STORAGES)
class FactionPageWordingTest(TestCase):
    """The category-aware wording on /factions/<slug>/."""

    @classmethod
    def setUpTestData(cls):
        """One Warhammer 40,000 faction and one A Song of Ice and Fire faction, both with a hero image."""
        cls.wh40k = Category.objects.create(slug='warhammer-40000', name='Warhammer 40,000')
        cls.asoiaf = Category.objects.create(
            slug='asoiaf', name='A Song of Ice and Fire (ASOIAF)',
        )
        Faction.objects.create(
            slug='tyranids', name='Tyranids', category=cls.wh40k,
            synopsis='The swarm.', hero_image_url='https://example.com/tyranids.jpg',
        )
        Faction.objects.create(
            slug='asoiaf-house-stark', name='House Stark', category=cls.asoiaf,
            synopsis='The north remembers.', hero_image_url='https://example.com/stark.jpg',
        )

    def _get(self, slug):
        """Fetch a faction page and return its decoded HTML."""
        response = self.client.get(reverse('factions:detail', kwargs={'slug': slug}))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_warhammer_40k_page_wording_is_unchanged(self):
        """Every Warhammer-specific string on a 40K page is exactly what it was before."""
        html = self._get('tyranids')
        self.assertIn(
            'content="Compare prices on every Tyranids kit across US Warhammer retailers. '
            'Updated daily."',
            html,
        )
        self.assertIn(
            'content="Compare prices on every Tyranids kit across US Warhammer retailers."',
            html,
        )
        self.assertIn(
            '"description": "Compare prices on every Tyranids kit across US Warhammer '
            'retailers. Updated daily."',
            html,
        )
        self.assertIn('alt="Tyranids, Warhammer 40,000"', html)
        self.assertIn('<p class="faction-hero-eyebrow">Warhammer 40,000</p>', html)

    def test_asoiaf_page_is_not_labelled_warhammer(self):
        """A non-Warhammer faction shows its own category name and no Warhammer wording."""
        html = self._get('asoiaf-house-stark')
        self.assertIn(
            '<p class="faction-hero-eyebrow">A Song of Ice and Fire (ASOIAF)</p>', html,
        )
        self.assertIn('alt="House Stark, A Song of Ice and Fire (ASOIAF)"', html)
        self.assertIn(
            'content="Compare prices on every House Stark kit across US retailers. '
            'Updated daily."',
            html,
        )
        self.assertIn(
            '"description": "Compare prices on every House Stark kit across US retailers. '
            'Updated daily."',
            html,
        )
        self.assertNotIn('US Warhammer retailers', html)
        self.assertNotIn('faction-hero-eyebrow">Warhammer 40,000', html)
        self.assertNotIn('House Stark, Warhammer 40,000', html)


# An in-memory cache, so cache reads are not counted as database queries.
@override_settings(
    STORAGES=_TEST_STORAGES,
    CACHES={'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'faction-deals-test',
    }},
)
class FactionPageDealsTest(TestCase):
    """The deal rows on /factions/<slug>/ and the queries needed to build them."""

    # Faction, products, price rows, blog posts, and the footer's two statistics.
    MAX_QUERIES = 6

    @classmethod
    def setUpTestData(cls):
        """A faction with a parent faction, a blog tag with one post, and three shops."""
        cls.category = Category.objects.create(slug='warhammer-40000', name='Warhammer 40,000')
        cls.parent = Faction.objects.create(slug='parent', name='Parent', category=cls.category)
        cls.tag = Tag.objects.create(name='Deals', slug='deals')
        cls.faction = Faction.objects.create(
            slug='child', name='Child', category=cls.category,
            parent_faction=cls.parent, blog_tag=cls.tag, synopsis='A faction.',
        )
        post = Post.objects.create(
            title='A tagged post', body='Body', status='published', published_at=timezone.now(),
        )
        post.tags.add(cls.tag)
        cls.shops = [
            Retailer.objects.create(
                name=f'Shop {letter}', slug=f'shop-{letter}', website='https://example.com/',
            )
            for letter in 'abc'
        ]

    def _product(self, name, faction, prices):
        """
        Create a product with an MSRP of 100 and one price row per shop.

        prices is a list of (price, not_available) pairs, in shop order.
        """
        product = Product.objects.create(
            name=name, slug=name.lower().replace(' ', '-'), category=self.category,
            faction=faction, msrp=100,
        )
        for shop, (price, not_available) in zip(self.shops, prices):
            CurrentPrice.objects.create(
                product=product, retailer=shop, price=price, not_available=not_available,
                url=f'https://example.com/{shop.slug}/{product.slug}',
            )
        return product

    def _get_counting_queries(self):
        """Fetch the faction page and return (response, number of queries it ran)."""
        cache.clear()  # So the footer's two statistics queries run every time.
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(reverse('factions:detail', kwargs={'slug': 'child'}))
        self.assertEqual(response.status_code, 200)
        return response, len(captured.captured_queries)

    def test_query_count_is_capped_and_does_not_grow_with_products(self):
        """Adding products to the page must not add queries."""
        self._product('First kit', self.faction, [(80, False), (90, False)])
        _, one_product = self._get_counting_queries()
        for number in range(15):
            self._product(f'Kit {number}', self.faction, [(70, False), (75, False), (60, True)])
        response, many_products = self._get_counting_queries()

        self.assertEqual(len(response.context['deals']), 10)
        self.assertEqual([post.title for post in response.context['related_posts']], ['A tagged post'])
        self.assertLessEqual(many_products, self.MAX_QUERIES)
        self.assertEqual(many_products, one_product)

    def _row(self, product, price, slug, **fields):
        """Add a price row from another shop to a product."""
        shop = Retailer.objects.create(
            name=slug, slug=slug, website='https://example.com/', is_uk=fields.pop('is_uk', False),
        )
        url = fields.pop('url', f'https://example.com/{slug}')
        return CurrentPrice.objects.create(
            product=product, retailer=shop, price=price, url=url, **fields,
        )

    def test_price_shop_and_link_come_from_one_buyable_us_listing(self):
        """A UK, sold-out, delisted or link-less listing never sets the price."""
        kit = self._product('Own kit', self.faction, [(90, False), (80, False), (50, True)])
        self._row(kit, 4, 'uk-shop', is_uk=True)
        self._row(kit, 20, 'sold-out-shop', in_stock=False)
        self._row(kit, 30, 'no-link-shop', url='')

        response, _ = self._get_counting_queries()
        deal = response.context['deals'][0]

        self.assertEqual(deal['price'], 80)
        self.assertEqual(deal['retailer'].name, 'Shop b')
        self.assertEqual(deal['buy_url'], 'https://example.com/shop-b/own-kit')
        self.assertEqual(deal['discount_pct'], 20.0)
        self.assertContains(response, '$80.00')
        self.assertNotContains(response, '$4.00')

    def test_products_nobody_in_the_us_can_supply_are_left_out(self):
        """Parent and shared kits are listed; a kit with only a UK listing is not."""
        self._product('Own kit', self.faction, [(80, False)])
        self._product('Parent kit', self.parent, [(95, False)])
        secondary = self._product('Shared kit', None, [(85, False)])
        secondary.secondary_factions.add(self.faction)
        self._product('Delisted kit', self.faction, [(10, True)])
        self._row(self._product('UK only kit', self.faction, []), 10, 'uk-only', is_uk=True)

        response, _ = self._get_counting_queries()
        names = [deal['product'].name for deal in response.context['deals']]

        self.assertEqual(names, ['Own kit', 'Shared kit', 'Parent kit'])
