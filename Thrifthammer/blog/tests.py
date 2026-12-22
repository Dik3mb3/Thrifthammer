"""Tests for the blog app: who can open a post detail page."""
import datetime

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import Post, Tag

User = get_user_model()

_TEST_STORAGES = {
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}


def _make_post(slug, status=Post.STATUS_PUBLISHED, published_at=None):
    """Create and return a minimal Post for testing."""
    return Post.objects.create(
        title=f'Post {slug}',
        slug=slug,
        excerpt='Excerpt.',
        body='<p>Body.</p>',
        status=status,
        published_at=published_at,
        author='ThriftHammer',
    )


@override_settings(STORAGES=_TEST_STORAGES)
class PostDetailVisibilityTest(TestCase):
    """Drafts and scheduled posts are hidden from visitors but open to staff."""

    def setUp(self):
        """Create a live post, a draft, a scheduled post and three kinds of user."""
        past = timezone.now() - datetime.timedelta(days=1)
        future = timezone.now() + datetime.timedelta(days=1)
        self.live = _make_post('live-post', published_at=past)
        self.draft = _make_post('draft-post', status=Post.STATUS_DRAFT)
        self.scheduled = _make_post('scheduled-post', published_at=future)
        self.member = User.objects.create_user('member', password='testpass123')
        self.staff = User.objects.create_user('editor', password='testpass123', is_staff=True)

    def _get(self, post):
        """Fetch the detail page for a post."""
        return self.client.get(reverse('blog:post_detail', kwargs={'slug': post.slug}))

    def test_visitor_sees_live_post_only(self):
        """Anonymous visitors get the live post and 404 for the draft and scheduled post."""
        self.assertEqual(self._get(self.live).status_code, 200)
        self.assertEqual(self._get(self.draft).status_code, 404)
        self.assertEqual(self._get(self.scheduled).status_code, 404)

    def test_regular_member_cannot_open_draft(self):
        """A logged-in non-staff user is treated like any visitor."""
        self.client.force_login(self.member)
        self.assertEqual(self._get(self.draft).status_code, 404)
        self.assertEqual(self._get(self.scheduled).status_code, 404)

    def test_staff_can_preview_draft_and_scheduled(self):
        """Staff can open drafts and scheduled posts to proofread them."""
        self.client.force_login(self.staff)
        self.assertEqual(self._get(self.draft).status_code, 200)
        self.assertEqual(self._get(self.scheduled).status_code, 200)
        self.assertEqual(self._get(self.live).status_code, 200)

    def test_draft_never_listed_publicly(self):
        """The draft does not appear in the public blog list, even for staff."""
        self.client.force_login(self.staff)
        response = self.client.get(reverse('blog:post_list'))
        self.assertNotContains(response, 'Post draft-post')


@override_settings(STORAGES=_TEST_STORAGES)
class CheatSheetPrintButtonTest(TestCase):
    """The Download PDF button script is attached to both keyword cheat sheet posts only."""

    def _page(self, slug):
        """Return the rendered detail page for a published post with this slug."""
        _make_post(slug, published_at=timezone.now() - datetime.timedelta(days=1))
        return self.client.get(reverse('blog:post_detail', kwargs={'slug': slug})).content.decode()

    def test_both_cheat_sheets_get_exactly_one_print_handler(self):
        """The 40K and Age of Sigmar cheat sheet pages each carry one window.print() handler."""
        for slug in ('warhammer-40k-11th-edition-core-keywords-cheat-sheet',
                     'age-of-sigmar-4th-edition-core-keywords-cheat-sheet'):
            self.assertEqual(self._page(slug).count('window.print()'), 1, slug)

    def test_other_posts_have_no_print_handler(self):
        """An ordinary post does not load the cheat sheet print script."""
        self.assertEqual(self._page('an-ordinary-post').count('window.print()'), 0)


@override_settings(STORAGES=_TEST_STORAGES)
class TagPageTest(TestCase):
    """Tag pages only exist for tags that have at least one published post."""

    def setUp(self):
        """Create a tag with a live post, a tag with only a draft, and an unused tag."""
        past = timezone.now() - datetime.timedelta(days=1)
        self.live_tag = Tag.objects.create(name='Live Tag')
        self.draft_tag = Tag.objects.create(name='Draft Tag')
        self.unused_tag = Tag.objects.create(name='Unused Tag')
        _make_post('tagged-live', published_at=past).tags.add(self.live_tag)
        _make_post('tagged-draft', status=Post.STATUS_DRAFT).tags.add(self.draft_tag)

    def _get(self, slug):
        """Fetch a tag page."""
        return self.client.get(reverse('blog:tag_list', kwargs={'tag_slug': slug}))

    def test_tag_with_published_post_is_ok(self):
        """A tag with a published post renders normally."""
        self.assertEqual(self._get(self.live_tag.slug).status_code, 200)

    def test_empty_tags_and_unknown_slugs_are_404(self):
        """Unused tags, draft-only tags and made-up slugs return a real 404."""
        for slug in (self.unused_tag.slug, self.draft_tag.slug, 'does-not-exist'):
            self.assertEqual(self._get(slug).status_code, 404, slug)


@override_settings(STORAGES=_TEST_STORAGES)
class BlogSitemapLastmodTest(TestCase):
    """Only the kept-up-to-date Black Friday post reports its last edit; every other post keeps its publication date."""

    def _lastmod(self, xml, slug):
        """The lastmod line of one post inside the sitemap."""
        return xml.split(f'/blog/{slug}/')[1].split('</url>')[0]

    def test_black_friday_post_follows_updated_at_other_posts_keep_published_at(self):
        """An edited Black Friday post shows updated_at; an ordinary edited post still shows published_at; drafts stay out."""
        published = timezone.now() - datetime.timedelta(days=30)
        edited = timezone.now() - datetime.timedelta(days=2)
        live = _make_post('warhammer-black-friday-deals', published_at=published)
        ordinary = _make_post('ordinary-post', published_at=published)
        # auto_now would overwrite updated_at on save, so set a known edit date directly.
        Post.objects.filter(pk__in=[live.pk, ordinary.pk]).update(updated_at=edited)
        _make_post('hidden-draft', status=Post.STATUS_DRAFT)

        xml = self.client.get('/sitemap.xml').content.decode()
        self.assertIn(f'<lastmod>{edited:%Y-%m-%d}</lastmod>', self._lastmod(xml, 'warhammer-black-friday-deals'))
        self.assertIn(f'<lastmod>{published:%Y-%m-%d}</lastmod>', self._lastmod(xml, 'ordinary-post'))
        self.assertNotIn(f'{edited:%Y-%m-%d}', self._lastmod(xml, 'ordinary-post'))
        self.assertNotIn('hidden-draft', xml)

    def test_miniature_wargaming_black_friday_post_follows_updated_at(self):
        """The sister Black Friday post is also kept up to date, so its lastmod follows its last edit."""
        published = timezone.now() - datetime.timedelta(days=30)
        edited = timezone.now() - datetime.timedelta(days=2)
        post = _make_post('miniature-wargaming-black-friday-deals', published_at=published)
        Post.objects.filter(pk=post.pk).update(updated_at=edited)

        xml = self.client.get('/sitemap.xml').content.decode()
        self.assertIn(f'<lastmod>{edited:%Y-%m-%d}</lastmod>', self._lastmod(xml, 'miniature-wargaming-black-friday-deals'))


class LiveBestPriceTest(TestCase):
    """A <span data-th-best="slug"> in a post shows the product's current cheapest price and follows the scrapers."""

    def setUp(self):
        """One product with a single eBay price."""
        from decimal import Decimal

        from prices.models import CurrentPrice
        from products.models import Category, Product, Retailer

        category = Category.objects.create(name='Warhammer 40,000', slug='warhammer-40000')
        self.product = Product.objects.create(
            name='Test Battleforce', slug='test-battleforce', gw_sku='TB-1', msrp=Decimal('255'), category=category, is_active=True,
        )
        self.ebay = Retailer.objects.create(name='eBay', slug='ebay', website='https://ebay.com')
        self.amazon = Retailer.objects.create(name='Amazon', slug='amazon', website='https://amazon.com')
        self.mm = Retailer.objects.create(name='Miniature Market', slug='miniature-market', website='https://miniaturemarket.com')
        CurrentPrice.objects.create(product=self.product, retailer=self.ebay, price=Decimal('195.10'), currency='USD',
                                    url='https://www.ebay.com/itm/1', in_stock=True)
        self.body = '<ul><li>Best: <span class="th-best" data-th-best="test-battleforce">fallback text</span></li></ul>'

    def _render(self):
        """Run a post body through the same two filters the template uses."""
        from django.core.cache import cache

        from blog.templatetags.blog_extras import live_prices, sanitize_html

        cache.clear()
        return live_prices(sanitize_html(self.body))

    def test_shows_cheapest_retailer_and_price_with_a_sponsored_link(self):
        """The fallback text is replaced by 'eBay $195.10' linking to the listing, marked sponsored."""
        out = self._render()
        self.assertIn('eBay <span class="bf-price">$195.10</span>', out)
        self.assertNotIn('fallback text', out)
        self.assertIn('href="https://www.ebay.com/itm/1"', out)
        self.assertIn('rel="noopener noreferrer sponsored"', out)

    def test_follows_a_new_cheaper_price_and_a_non_sponsored_retailer(self):
        """When a scraper records a cheaper price at another retailer, the blog shows that retailer."""
        from decimal import Decimal

        from prices.models import CurrentPrice

        CurrentPrice.objects.create(product=self.product, retailer=self.mm, price=Decimal('180.00'), currency='USD',
                                    url='https://www.miniaturemarket.com/x', in_stock=True)
        out = self._render()
        self.assertIn('Miniature Market <span class="bf-price">$180</span>', out)
        self.assertNotIn('sponsored', out)

    def test_unknown_product_keeps_the_fallback_text(self):
        """A slug that matches no active product leaves the written text alone."""
        self.body = self.body.replace('test-battleforce', 'no-such-product')
        self.assertIn('fallback text', self._render())


class BlogThumbnailTest(TestCase):
    """A <span data-th-thumb="slug"> in a post shows that product's real picture, and nothing when there is none."""

    def setUp(self):
        """One product with an image, one without."""
        from decimal import Decimal

        from products.models import Category, Product

        category = Category.objects.create(name='Warhammer 40,000', slug='warhammer-40000')
        self.with_image = Product.objects.create(
            name='Tom & Jerry Battleforce', slug='with-image', gw_sku='TI-1', msrp=Decimal('255'), category=category, is_active=True,
            image_url='https://www.warhammer.com/app/resources/catalog/product/920x950/99120101001_Box01.jpg',
        )
        self.no_image = Product.objects.create(
            name='No Picture Box', slug='no-image', gw_sku='TI-2', msrp=Decimal('100'), category=category, is_active=True,
        )

    def _render(self, body):
        """Run a post body through the same two filters the template uses."""
        from blog.templatetags.blog_extras import live_prices, sanitize_html

        return live_prices(sanitize_html(body))

    def test_thumbnail_is_a_small_webp_picture_with_size_and_alt(self):
        """A WebP source via the site's resizer plus the original image, with width, height, lazy loading and escaped alt text."""
        out = self._render('<p><span class="th-thumb" data-th-thumb="with-image"></span><strong>Box</strong></p>')
        self.assertIn('<picture><source srcset="https://wsrv.nl/?url=https%3A%2F%2Fwww.warhammer.com', out)
        self.assertIn('output=webp&amp;w=144&amp;h=144&amp;fit=cover" type="image/webp">', out)
        self.assertIn('alt="Tom &amp; Jerry Battleforce"', out)
        self.assertIn('width="72" height="72" loading="lazy"', out)
        self.assertIn('src="https://www.warhammer.com/app/resources/catalog/product/920x950/99120101001_Box01.jpg"', out)
        self.assertNotIn('data-th-thumb', out)

    def test_no_image_unknown_or_inactive_product_shows_nothing(self):
        """Never a placeholder: the marker simply disappears."""
        from products.models import Product

        Product.objects.filter(pk=self.with_image.pk).update(is_active=False)
        for slug in ('no-image', 'no-such-product', 'with-image'):
            out = self._render(f'<p><span data-th-thumb="{slug}"></span>Box</p>')
            self.assertEqual(out, '<p>Box</p>', slug)

    def test_host_that_blocks_the_resizer_gets_the_plain_image(self):
        """iwata-airbrush.com 404s through the resizer, so it is loaded directly like on the product cards."""
        from products.models import Product

        Product.objects.filter(pk=self.with_image.pk).update(image_url='https://iwata-airbrush.com/media/x.jpg')
        out = self._render('<p><span data-th-thumb="with-image"></span></p>')
        self.assertNotIn('wsrv.nl', out)
        self.assertIn('<img src="https://iwata-airbrush.com/media/x.jpg"', out)


@override_settings(STORAGES=_TEST_STORAGES)
class BlogGalleryTest(TestCase):
    """The swipe gallery markup survives sanitising, and its script loads only on posts that contain one."""

    GALLERY = (
        '<div class="th-gallery" role="region" aria-label="Store sale flyers" tabindex="0">'
        '<div><img src="/static/images/blog/flyer-1.webp" alt="Flyer one" width="640" height="800" loading="lazy"></div>'
        '<div><img src="/static/images/blog/flyer-2.webp" alt="Flyer two" width="640" height="800" loading="lazy"></div>'
        '</div><script>alert(1)</script>'
    )

    def test_gallery_markup_survives_and_scripts_do_not(self):
        """Region role, label, keyboard focus and the image attributes stay; an injected script is removed."""
        from blog.templatetags.blog_extras import sanitize_html

        out = sanitize_html(self.GALLERY)
        for expected in ('class="th-gallery"', 'role="region"', 'aria-label="Store sale flyers"', 'tabindex="0"',
                         'width="640" height="800"', 'loading="lazy"', 'alt="Flyer two"'):
            self.assertIn(expected, out)
        self.assertNotIn('<script', out)

    def test_script_only_on_posts_with_a_gallery(self):
        """A post with a gallery loads the arrows script; an ordinary post does not."""
        with_gallery = _make_post('with-gallery', published_at=timezone.now())
        Post.objects.filter(pk=with_gallery.pk).update(body=self.GALLERY)
        _make_post('without-gallery', published_at=timezone.now())

        self.assertContains(self.client.get('/blog/with-gallery/'), 'th-gallery-btn')
        self.assertNotContains(self.client.get('/blog/without-gallery/'), 'th-gallery-btn')


class BlogOffBadgeTest(TestCase):
    """<span data-th-off="slug"> shows the live percent off MSRP, and disappears when there is no real discount."""

    def setUp(self):
        """A 200 dollar product with one eBay price."""
        from decimal import Decimal

        from prices.models import CurrentPrice
        from products.models import Category, Product, Retailer

        category = Category.objects.create(name='Warhammer 40,000', slug='warhammer-40000')
        self.product = Product.objects.create(name='Box', slug='off-box', gw_sku='OF-1', msrp=Decimal('200'), category=category, is_active=True)
        ebay = Retailer.objects.create(name='eBay', slug='ebay', website='https://ebay.com')
        self.row = CurrentPrice.objects.create(product=self.product, retailer=ebay, price=Decimal('150.00'), currency='USD',
                                               url='https://www.ebay.com/itm/9', in_stock=True)

    def _render(self):
        """Run a post body through the same two filters the template uses."""
        from django.core.cache import cache

        from blog.templatetags.blog_extras import live_prices, sanitize_html

        cache.clear()
        return live_prices(sanitize_html('<h4>Box <span class="x" data-th-off="off-box"></span></h4>'))

    def test_badge_follows_the_live_price(self):
        """25 percent off at 150 on 200; a cheaper price moves the badge; at MSRP or above the badge is gone."""
        from decimal import Decimal

        self.assertIn('<span class="bf-badge">25% off</span>', self._render())
        type(self.row).objects.filter(pk=self.row.pk).update(price=Decimal('120.00'))
        self.assertIn('40% off', self._render())
        type(self.row).objects.filter(pk=self.row.pk).update(price=Decimal('200.00'))
        self.assertNotIn('off', self._render().replace('data-th-off', ''))


@override_settings(STORAGES=_TEST_STORAGES)
class BlogUpdatedLineTest(TestCase):
    """The Black Friday post shows 'Updated <date>' once edited on a later day; no other post ever shows it."""

    def test_updated_date_only_on_the_black_friday_post(self):
        """Black Friday: same-day shows nothing, a later edit shows the real date; an ordinary post edited later shows nothing."""
        published = timezone.now() - datetime.timedelta(days=5)
        edited = timezone.now() - datetime.timedelta(days=1)
        live = _make_post('warhammer-black-friday-deals', published_at=published)
        ordinary = _make_post('ordinary-edited-post', published_at=published)
        Post.objects.filter(pk__in=[live.pk, ordinary.pk]).update(updated_at=edited)

        self.assertIn('Updated <time datetime="', self.client.get('/blog/warhammer-black-friday-deals/').content.decode())
        self.assertNotIn('Updated <time', self.client.get('/blog/ordinary-edited-post/').content.decode())
        Post.objects.filter(pk=live.pk).update(updated_at=published)
        self.assertNotIn('Updated <time', self.client.get('/blog/warhammer-black-friday-deals/').content.decode())


@override_settings(STORAGES=_TEST_STORAGES)
class BlackFridayCrawlReadinessTest(TestCase):
    """Once published, the Black Friday post is indexable, canonical, structured and listed in the sitemap."""

    def setUp(self):
        """A published post with the header image, as it will be on the live site."""
        self.published = timezone.now() - datetime.timedelta(hours=1)
        self.post = Post.objects.create(
            title='Warhammer Black Friday & Cyber Monday Deals 2026', slug='warhammer-black-friday-deals',
            excerpt='Every deal.', body='<h2 id="bf-battleforce">Battleforce Deals</h2><p>Body.</p>', status=Post.STATUS_PUBLISHED,
            published_at=self.published, author='ThriftHammer', meta_title='Warhammer Black Friday Deals 2026 | ThriftHammer',
            meta_description='Every Warhammer Black Friday and Cyber Monday deal in one place.',
            featured_image_url='https://thrifthammer.com/static/images/blog/black-friday-2026-header.5ae28d235469.webp',
            featured_image_alt='Black Friday graphic',
        )

    def test_page_is_indexable_with_one_h1_canonical_and_valid_structured_data(self):
        """200, no noindex anywhere, self canonical, one H1, og:image, and Article JSON-LD with both dates."""
        import json
        import re

        response = self.client.get('/blog/warhammer-black-friday-deals/')
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('X-Robots-Tag', response.headers)
        self.assertIn('<meta name="robots" content="index, follow">', html)
        self.assertNotIn('noindex', html)
        self.assertIn('<link rel="canonical" href="https://thrifthammer.com/blog/warhammer-black-friday-deals/">', html)
        self.assertEqual(len(re.findall(r'<h1\b', html)), 1)
        self.assertIn('<meta property="og:image" content="https://thrifthammer.com/static/images/blog/black-friday-2026-header.5ae28d235469.webp">', html)
        blocks = [json.loads(b) for b in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]
        article = next(b for b in blocks if b.get('@type') == 'Article')
        self.assertIn('datePublished', article)
        self.assertIn('dateModified', article)
        self.assertEqual(article['image'], self.post.featured_image_url)

    def test_published_post_is_in_the_sitemap_and_robots_points_to_it(self):
        """The sitemap lists the post with a lastmod; robots.txt allows the blog and names the sitemap."""
        xml = self.client.get('/sitemap.xml').content.decode()
        self.assertIn('/blog/warhammer-black-friday-deals/</loc>', xml)
        self.assertIn('<lastmod>', xml.split('/blog/warhammer-black-friday-deals/')[1].split('</url>')[0])
        robots = self.client.get('/robots.txt').content.decode()
        self.assertIn('Sitemap: https://thrifthammer.com/sitemap.xml', robots)
        self.assertNotIn('Disallow: /blog', robots)


class GiftGuideRowTest(TestCase):
    """Gift rows show a real price from a real deal, and never a stale or misleading one."""

    def setUp(self):
        """One kit with offers at several stores, one of them dearer than MSRP."""
        from decimal import Decimal

        from django.core.cache import caches

        from blog.gift_prices import CACHE_ALIAS
        from prices.models import CurrentPrice
        from products.models import Category, Faction, Product, Retailer

        caches[CACHE_ALIAS].clear()          # prices another test cached would show up here
        category = Category.objects.create(name='Warhammer 40,000', slug='warhammer-40000')
        faction = Faction.objects.create(name='Necrons', slug='necrons', category=category)
        self.product = Product.objects.create(
            name='Necron Combat Patrol', slug='necron-combat-patrol', gw_sku='NC-1', msrp=Decimal('177'),
            category=category, faction=faction, is_active=True,
        )
        for slug, name, price in (('ebay', 'eBay', '133.00'), ('miniswap', 'Miniswap', '140.00'),
                                  ('amazon', 'Amazon', '300.00')):
            retailer = Retailer.objects.create(name=name, slug=slug, website=f'https://{slug}.com')
            CurrentPrice.objects.create(product=self.product, retailer=retailer, price=Decimal(price),
                                        currency='USD', url=f'https://{slug}.com/item', in_stock=True)

    def _render(self, body):
        """Run a post body through the same filters, in the same order, as the template."""
        from django.core.cache import cache

        from blog.templatetags.blog_extras import gift_guide, live_prices, sanitize_html

        cache.clear()
        return gift_guide(live_prices(sanitize_html(body)))

    def test_kit_row_shows_best_deal_saving_and_filter_values(self):
        """Cheapest real offer, sponsored link, product page link, saving against MSRP and the army filter."""
        out = self._render('<ul><li data-gg-product="necron-combat-patrol">Overlord and Warriors.</li></ul>')
        self.assertIn('data-gg-game="40k"', out)
        self.assertIn('data-gg-army="necrons"', out)
        self.assertIn('data-gg-price="133.00"', out)
        self.assertIn('data-gg-off="25"', out)
        self.assertIn('data-gg-saved="44.00"', out)
        self.assertIn('>25% off / $44 saved</span>', out)
        self.assertIn('href="https://ebay.com/item" target="_blank" rel="noopener noreferrer sponsored">eBay</a>', out)
        self.assertIn('href="/products/necron-combat-patrol/">Necron Combat Patrol</a>', out)

    def test_a_cheaper_loose_sprue_listing_wins_and_says_so(self):
        """Every shop competes; a listing still on the sprue is labelled and its affiliate link marked."""
        from prices.models import CurrentPrice

        CurrentPrice.objects.filter(retailer__slug='miniswap').update(
            price=40, url='https://miniswap.gg/item?ref=thrifthammer',
            listing_title='Necron Combat Patrol On Sprue (Miniswap, checked today)',
        )
        out = self._render('<ul><li data-gg-product="necron-combat-patrol">Note.</li></ul>')
        self.assertIn('rel="noopener noreferrer sponsored">Miniswap</a> <span class="gg-label">(on sprue)</span>', out)
        self.assertIn('data-gg-price="40.00"', out)

    def test_each_list_is_ordered_by_dollars_saved_and_keeps_its_show_all_cut(self):
        """The bigger saving moves up into the visible rows and the other drops under Show All."""
        from prices.models import CurrentPrice
        from products.models import Product, Retailer

        small = Product.objects.create(
            name='Small Saving', slug='small-saving', gw_sku='SS-1', msrp=20,
            category=self.product.category, faction=self.product.faction, is_active=True,
        )
        CurrentPrice.objects.create(product=small, retailer=Retailer.objects.get(slug='ebay'), price=19,
                                    currency='USD', url='https://ebay.com/small', in_stock=True)
        out = self._render('<ul class="gg-list"><li data-gg-product="small-saving">A.</li>'
                           '<li class="gg-more" data-gg-product="necron-combat-patrol">B.</li></ul>')
        self.assertLess(out.index('Necron Combat Patrol'), out.index('Small Saving'))
        self.assertEqual(out.count('gg-row gg-more'), 1)
        self.assertLess(out.index('Necron Combat Patrol'), out.index('gg-row gg-more'))

    def test_names_carry_no_long_dashes_and_no_line_is_added_under_them(self):
        """A dash in a product name is rewritten; an empty marker gets no line under the name."""
        self.product.name = 'Necrons Combat Patrol \u2013 Box'
        self.product.save()
        out = self._render('<ul><li data-gg-product="necron-combat-patrol"></li></ul>')
        self.assertIn('>Necrons Combat Patrol: Box</a>', out)
        self.assertNotIn('gg-note', out)
        self.product.name = 'Spearhead: Necrons \u2013 Canoptek'
        self.product.save()
        out = self._render('<ul><li data-gg-product="necron-combat-patrol"></li></ul>')
        self.assertIn('>Spearhead: Necrons (Canoptek)</a>', out)

    def test_no_saving_is_claimed_against_an_estimated_msrp(self):
        """A description starting *Estimate means the MSRP is a guess, so no saving is printed."""
        self.product.description = '*Estimate - split from a boxed set.'
        self.product.save()
        out = self._render('<ul><li data-gg-product="necron-combat-patrol">Note.</li></ul>')
        self.assertIn('$133', out)
        self.assertNotIn('% off', out)

    def test_row_with_only_offers_above_msrp_says_there_is_no_deal(self):
        """When nothing is at or below MSRP the row links to the product page and prints no price."""
        from prices.models import CurrentPrice

        CurrentPrice.objects.filter(retailer__slug__in=['ebay', 'miniswap']).delete()
        out = self._render('<ul><li data-gg-product="necron-combat-patrol">Note.</li></ul>')
        self.assertIn('No deal in stock right now.', out)
        self.assertNotIn('data-gg-price', out)

    def test_amazon_row_never_shows_a_price_it_does_not_have(self):
        """With nothing cached the row says to check Amazon; the link carries our tag."""
        out = self._render('<ul><li data-gg-asin="B000000001"><strong>Wet Palette</strong> Keeps paint wet.</li></ul>')
        self.assertIn('Check price on Amazon', out)
        self.assertIn('https://www.amazon.com/dp/B000000001?tag=', out)
        self.assertNotIn('$', out)

    def test_amazon_row_shows_a_fresh_price_and_drops_an_old_one(self):
        """A price cached today is shown; one older than the limit is not."""
        import time

        from django.core.cache import caches

        from blog.gift_prices import CACHE_ALIAS, CACHE_KEY, MAX_AGE_SECONDS
        from blog.templatetags.blog_extras import gift_guide

        cache = caches[CACHE_ALIAS]

        body = '<ul><li data-gg-asin="B000000001"><strong>Wet Palette</strong></li></ul>'
        entry = {'price': '29.99', 'off': 25, 'saved': '10.00', 'at': time.time()}
        cache.set(CACHE_KEY, {'asin:B000000001': entry})
        self.assertIn('$29.99', gift_guide(body))
        self.assertIn('>25% off / $10 saved</span>', gift_guide(body))
        cache.set(CACHE_KEY, {'asin:B000000001': {'price': '29.99', 'off': 0, 'at': time.time() - MAX_AGE_SECONDS - 5}})
        self.assertNotIn('$29.99', gift_guide(body))

    def _cache_amazon(self, price, saved=None, list_price=None):
        """Put one fresh Amazon reading, and optionally a remembered list price, in the cache."""
        import time

        from django.core.cache import caches

        from blog.gift_prices import CACHE_ALIAS, CACHE_KEY, LIST_KEY

        cache = caches[CACHE_ALIAS]
        cache.clear()
        cache.set(CACHE_KEY, {'asin:B000000001': {'price': price, 'off': 0, 'saved': saved, 'at': time.time()}})
        if list_price:
            cache.set(LIST_KEY, {'B000000001': list_price}, None)

    def test_amazon_saving_is_measured_against_the_list_price(self):
        """The marker's MSRP, or the last list price Amazon sent, gives the '% off / $ saved' line."""
        from blog.templatetags.blog_extras import gift_guide

        self._cache_amazon('30.00')
        written = gift_guide('<ul><li data-gg-asin="B000000001" data-gg-msrp="40.00"><strong>Figure</strong></li></ul>')
        self.assertIn('>25% off / $10 saved</span>', written)
        self._cache_amazon('30.00', list_price='50.00')
        remembered = gift_guide('<ul><li data-gg-asin="B000000001"><strong>Figure</strong></li></ul>')
        self.assertIn('>40% off / $20 saved</span>', remembered)

    def test_a_price_far_over_list_is_not_shown_as_a_gift_price(self):
        """A reseller asking far more than MSRP gets a link and no number."""
        from blog.templatetags.blog_extras import gift_guide

        self._cache_amazon('90.00')
        out = gift_guide('<ul><li data-gg-asin="B000000001" data-gg-msrp="40.00"><strong>Figure</strong></li></ul>')
        self.assertIn('Over list price right now', out)
        self.assertNotIn('$90', out)
        self.assertNotIn('data-gg-price', out)

    def test_contents_lines_carry_the_number_of_gifts_in_their_section(self):
        """The table of contents counts each section's rows."""
        out = self._render(
            '<div class="gg-toc"><ul><li><a href="#kits">Kits</a></li></ul></div>'
            '<div class="gg-section" id="kits"><ul class="gg-list">'
            '<li data-gg-product="necron-combat-patrol">Note.</li></ul></div>')
        self.assertIn('<a href="#kits">Kits</a> <span class="gg-toc-count">1</span>', out)

    def test_a_pinned_row_stays_above_bigger_savings(self):
        """A row marked to lead its list is not pushed down by the savings order."""
        out = self._render(
            '<ul class="gg-list"><li data-gg-product="necron-combat-patrol">Saves.</li>'
            '<li data-gg-pin="1" data-gg-asin="B000TEST01" data-gg-img=""><strong>Pinned Gift</strong></li></ul>')
        self.assertLess(out.index('Pinned Gift'), out.index('Necron Combat Patrol'))

    def test_a_link_row_shows_the_shop_and_never_a_price(self):
        """A shop we have no prices for gets a plain link, not marked as paying us."""
        out = self._render(
            '<ul class="gg-list"><li data-gg-link="https://shop.example/case" data-gg-store="Case Shop">'
            '<strong>Metal Case</strong> Holds models.</li></ul>')
        self.assertIn('See price at Case Shop', out)
        self.assertIn('href="https://shop.example/case"', out)
        self.assertNotIn('sponsored', out)
        self.assertNotIn('gg-price', out)

    def test_a_body_with_no_markers_is_left_alone(self):
        """Ordinary posts are untouched."""
        self.assertEqual(self._render('<p>Just words.</p>'), '<p>Just words.</p>')


class GiftPriceRefreshTest(TestCase):
    """The refresh collects ids from posts and caches what the stores answer."""

    def test_amazon_saving_is_only_taken_from_a_list_or_recent_price(self):
        """Amazon's own saving figures are read; any other basis claims nothing."""
        from decimal import Decimal

        from scrapers.retailers.amazon_creators import AmazonCreatorsClient

        def item(basis):
            price = {'money': {'amount': 25.68}, 'savingBasis': {'savingBasisType': basis},
                     'savings': {'money': {'amount': 19.32}, 'percentage': 43}}
            return {'offersV2': {'listings': [{'price': price}]}}

        self.assertEqual(AmazonCreatorsClient._extract_saving(item('LIST_PRICE')), (Decimal('19.32'), 43))
        self.assertEqual(AmazonCreatorsClient._extract_saving(item('LOWEST_PRICE')), (None, 0))
        self.assertEqual(AmazonCreatorsClient._extract_saving({}), (None, 0))

    def test_only_a_list_price_counts_as_msrp(self):
        """A recent 'was' price is a saving, never a list price."""
        from decimal import Decimal

        from scrapers.retailers.amazon_creators import AmazonCreatorsClient

        def item(basis):
            price = {'money': {'amount': 30}, 'savingBasis': {'savingBasisType': basis, 'money': {'amount': 40}}}
            return {'offersV2': {'listings': [{'price': price}]}}

        self.assertEqual(AmazonCreatorsClient._extract_list_price(item('LIST_PRICE')), Decimal('40'))
        self.assertIsNone(AmazonCreatorsClient._extract_list_price(item('WAS_PRICE')))
        self.assertIsNone(AmazonCreatorsClient._extract_list_price({}))

    def test_list_prices_are_kept_and_a_failed_request_costs_only_its_own_items(self):
        """A list price outlives the reading that carried it, and one bad request does not stop the rest."""
        from decimal import Decimal
        from unittest import mock

        from django.core.cache import caches

        from blog import gift_prices

        caches[gift_prices.CACHE_ALIAS].clear()
        asins = [f'B0000000{number:02d}' for number in range(12)]
        first = {asins[0]: {'price': Decimal('30'), 'in_stock': True, 'list_price': Decimal('40')}}
        with mock.patch.object(gift_prices, 'AmazonCreatorsClient') as client, \
                mock.patch.object(gift_prices.time, 'sleep'):
            client.return_value.get_items.side_effect = [gift_prices.requests.ConnectionError('down'), first]
            entries = gift_prices._amazon_entries(asins[1:] + asins[:1])
            client.return_value.get_items.side_effect = None
            client.return_value.get_items.return_value = {asins[0]: {'price': Decimal('30'), 'in_stock': True}}
            gift_prices._amazon_entries(asins[:1])
        self.assertIn(f'asin:{asins[0]}', entries)
        self.assertEqual(gift_prices.load_prices()[1], {asins[0]: '40'})

    def test_refresh_caches_amazon_and_steam_prices(self):
        """One in-stock Amazon item and one Steam game are priced; an out-of-stock item is not."""
        from decimal import Decimal
        from unittest import mock

        from django.core.cache import caches

        from blog import gift_prices

        caches[gift_prices.CACHE_ALIAS].clear()
        post = _make_post('gift-post')
        post.body = ('<ul><li data-gg-asin="B000000001">a</li><li data-gg-asin="B000000002">b</li>'
                     '<li data-gg-steam="42">c</li></ul>')
        post.save()
        steam = mock.Mock()
        steam.json.return_value = {'42': {'data': {'price_overview': {'final': 1499, 'discount_percent': 75}}}}
        amazon = {'B000000001': {'price': Decimal('10.50'), 'in_stock': True},
                  'B000000002': {'price': Decimal('9.00'), 'in_stock': False}}
        with mock.patch.object(gift_prices, 'AmazonCreatorsClient') as client, \
                mock.patch.object(gift_prices.requests, 'get', return_value=steam):
            client.return_value.get_items.return_value = amazon
            self.assertEqual(gift_prices.refresh_gift_prices(), 2)
        self.assertEqual(gift_prices.current_price('asin', 'B000000001'), (Decimal('10.50'), 0, None))
        self.assertIsNone(gift_prices.current_price('asin', 'B000000002'))
        self.assertEqual(gift_prices.current_price('steam', '42')[:2], (Decimal('14.99'), 75))

    @override_settings(CACHES={
        alias: {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': alias}
        for alias in ('default', 'external')
    })
    def test_clearing_the_cache_keeps_the_gift_prices(self):
        """The Amazon job and deploys clear the cache; the fetched prices must survive that."""
        import io

        from django.core.cache import cache, caches
        from django.core.management import call_command

        from blog.gift_prices import CACHE_ALIAS, CACHE_KEY

        caches[CACHE_ALIAS].set(CACHE_KEY, {'asin:B000000001': {'price': '1.00', 'off': 0, 'at': 0}})
        cache.set('something_else', 'gone')
        call_command('clear_cache', stdout=io.StringIO())
        self.assertIsNotNone(caches[CACHE_ALIAS].get(CACHE_KEY))
        self.assertIsNone(cache.get('something_else'))

class GiftGuideQueryTest(TestCase):
    """The guide holds hundreds of rows, so its queries must not grow with them."""

    def test_query_count_does_not_grow_with_the_number_of_rows(self):
        """One row and four rows cost the same number of queries."""
        from decimal import Decimal

        from django.core.cache import cache
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from blog.gift_guide import render_gift_guide
        from products.models import Category, Product

        category = Category.objects.create(name='Warhammer 40,000', slug='warhammer-40000')
        for number in range(4):
            Product.objects.create(name=f'Kit {number}', slug=f'kit-{number}', gw_sku=f'K-{number}',
                                   msrp=Decimal('50'), category=category, is_active=True)

        def _count(rows):
            body = ''.join(f'<li data-gg-product="kit-{number}">x</li>' for number in range(rows))
            cache.clear()
            with CaptureQueriesContext(connection) as queries:
                render_gift_guide(body)
            return len(queries)

        self.assertEqual(_count(1), _count(4))

    def test_cached_prices_are_read_once_for_the_whole_page(self):
        """A page full of Amazon rows asks the price cache once."""
        from unittest import mock

        from blog import gift_guide

        body = ''.join(f'<li data-gg-asin="B0000000{number:02d}">x</li>' for number in range(20))
        with mock.patch.object(gift_guide, 'load_prices', return_value=({}, {})) as load:
            gift_guide.render_gift_guide(body)
        load.assert_called_once_with()
