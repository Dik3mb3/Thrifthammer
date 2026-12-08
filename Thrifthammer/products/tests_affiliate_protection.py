"""
Tests that lock in ThriftHammer's affiliate income.

Affiliate links (Amazon, eBay, Noble Knight, Firestorm, Newtype) must keep their
tracking tag from the moment a URL is stored until the visitor clicks Buy.  These
tests protect each step without changing any production code:

1. URL builders       - every place that creates an affiliate URL tags it, and
                        re-running never loses or doubles the tag.
2. Scrapers           - the Noble Knight and Firestorm scrapers fetch pages with
                        the tag stripped (to keep bot traffic out of the retailer's
                        analytics) but must NEVER write that stripped URL back.
3. Scraper code rule  - no scraper or price command may write a URL, by reading the
                        source code. A future Newtype scraper is covered automatically.
4. Rendered pages     - product pages print the stored link exactly as stored.
5. Audit command      - ``check_affiliate_urls`` (including Newtype) finds missing
                        tags, repairs them, and leaves good URLs untouched.

Run with:
    python manage.py test products.tests_affiliate_protection --settings=thrifthammer.test_settings
"""

import ast
from decimal import Decimal
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.core.management import call_command
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils.html import escape

from gundam.management.commands import find_gundam_amazon_asins, find_gundam_ebay_prices
from gundam.models import CurrentPrice as GundamPrice
from gundam.models import Product as GundamProduct
from gundam.models import Series
from prices.models import CurrentPrice
from products.management.commands import find_amazon_asins, update_ebay_prices, update_ebay_uk_prices
from products.management.commands.check_affiliate_urls import (
    AMAZON_TAG, NEWTYPE_REF, NK_AWID, _check_amazon, _check_ebay, _check_newtype, _check_nk,
    _fix_amazon, _fix_ebay, _fix_newtype, _fix_nk,
)
from products.models import Category, Product, Retailer
from scrapers.retailers import firestorm_games_uk as firestorm
from scrapers.retailers import noble_knight as nk
from scrapers.safeguards import RunGuard

_TEST_STORAGES = {
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
}
FIRESTORM_AFF = '6a4ab07d1c6f9'
EPN_US, EPN_UK = '5339151938', '5339181589'
CAMPAIGNS = dict(
    AMAZON_ASSOCIATE_TAG=AMAZON_TAG, EBAY_AFFILIATE_CAMPAIGN_ID=EPN_US, EBAY_UK_AFFILIATE_CAMPAIGN_ID=EPN_UK,
)

AMAZON_URL = f'https://www.amazon.com/dp/B0C69CR9JH?tag={AMAZON_TAG}'
EBAY_URL = (
    'https://www.ebay.com/itm/407100851195?_skw=HG+Kit+-bits+-%22lot%22&hash=item1:g:abc~Fi'
    f'&mkcid=1&mkrid=711-53200-19255-0&toolid=10001&mkevt=1&campid={EPN_US}'
)
EBAY_UK_URL = (
    'https://www.ebay.co.uk/itm/275859064796?_skw=Once+a+Killer'
    f'&mkcid=1&mkrid=710-53481-19255-0&toolid=10001&mkevt=1&campid={EPN_UK}'
)
NK_URL = f'https://www.nobleknight.com/P/2147771458/Legion---Upgrade-Card-Pack?awid={NK_AWID}'
FIRESTORM_URL = f'https://www.firestormgames.co.uk/starcraft-rulebook-103505?aff={FIRESTORM_AFF}'
NEWTYPE_URL = f'https://newtype.us/p/QhU2RGM9Wb8E6hdMkiLW/h/1-550-big-zam-vintage?ref={NEWTYPE_REF}'
SOVRN_URL = 'https://sovrn.co/1332vpb'


@override_settings(**CAMPAIGNS)
class UrlBuildersKeepTagsTest(SimpleTestCase):
    """Every URL builder in the code base produces a tagged URL, and is safe to re-run."""

    def test_amazon_builders_tag_the_asin_url(self):
        """The Amazon finders build tagged URLs and the audit helpers agree."""
        for build in (find_amazon_asins._build_url, find_gundam_amazon_asins._build_url):
            url = build('B0C69CR9JH')
            self.assertEqual(url, AMAZON_URL)
            self.assertTrue(_check_amazon(url))

    def test_amazon_repair_rebuilds_the_tag(self):
        """An untagged or decorated Amazon URL is rebuilt as the clean tagged URL."""
        self.assertFalse(_check_amazon('https://www.amazon.com/dp/B0C69CR9JH'))
        self.assertEqual(_fix_amazon('https://www.amazon.com/Kit/dp/B0C69CR9JH/ref=sr_1_1?x=1'), AMAZON_URL)

    def test_ebay_builders_tag_and_never_double_up(self):
        """US, UK and Gundam eBay builders add the tag, keep the search params, and are idempotent."""
        raw = 'https://www.ebay.com/itm/407100851195?_skw=HG+Kit+-bits+-%22lot%22&hash=item1:g:abc~Fi'
        builders = (
            (update_ebay_prices._add_epn_params, EPN_US),
            (find_gundam_ebay_prices._add_epn_params, EPN_US),
            (update_ebay_uk_prices._add_epn_params_uk, EPN_UK),
        )
        for build, campid in builders:
            once = build(raw, campid)
            self.assertTrue(_check_ebay(once, campid), once)
            self.assertIn('_skw=HG+Kit+-bits+-%22lot%22', once)
            self.assertEqual(build(once, campid), once)
            self.assertEqual(once.count('campid='), 1)

    def test_ebay_check_rejects_the_wrong_campaign(self):
        """A URL tagged for a different campaign is reported as untagged."""
        self.assertTrue(_check_ebay(EBAY_URL, EPN_US))
        self.assertFalse(_check_ebay(EBAY_URL, EPN_UK))
        self.assertEqual(_check_ebay(_fix_ebay(EBAY_URL, EPN_US), EPN_US), True)

    def test_noble_knight_tag(self):
        """Noble Knight URLs carry awid, and repair restores it without losing other params."""
        self.assertTrue(_check_nk(NK_URL))
        self.assertFalse(_check_nk(NK_URL.split('?')[0]))
        self.assertTrue(_check_nk(_fix_nk(NK_URL.split('?')[0] + '?x=1')))

    def test_newtype_tag(self):
        """Newtype URLs need the exact ref code; repair adds or replaces it and is idempotent."""
        self.assertTrue(_check_newtype(NEWTYPE_URL))
        bare = NEWTYPE_URL.split('?')[0]
        self.assertFalse(_check_newtype(bare))
        self.assertFalse(_check_newtype(bare + '?ref=someoneelse'))
        self.assertFalse(_check_newtype(bare + '?xref=' + NEWTYPE_REF))
        self.assertEqual(_fix_newtype(bare), NEWTYPE_URL)
        self.assertEqual(_fix_newtype(bare + '?ref=someoneelse'), NEWTYPE_URL)
        self.assertEqual(_fix_newtype(NEWTYPE_URL), NEWTYPE_URL)
        self.assertEqual(_fix_newtype(bare + '?size=2'), bare + '?size=2&ref=' + NEWTYPE_REF)


class _ScraperKeepsTagMixin:
    """Shared checks: a scraper run must leave the stored tagged URL exactly as it was."""

    module = None
    scraper_class = None
    slug = ''
    domain_url = ''
    tag = ''

    def setUp(self):
        """Create the retailer, a priced product row with a tagged URL, and a scraper."""
        self.retailer = Retailer.objects.create(name=self.slug, slug=self.slug, website='https://example.test')
        self.product = Product.objects.create(name='Kit', slug='kit', gw_sku='KIT1', msrp=Decimal('40.00'))
        self.entry = CurrentPrice.objects.create(
            product=self.product, retailer=self.retailer, price=Decimal('10.00'), url=self.domain_url)
        self.scraper = self.scraper_class()
        self.job = SimpleNamespace(prices_updated=0, products_found=0)

    def _stored_url(self):
        """Return the URL currently stored in the database."""
        return CurrentPrice.objects.get(pk=self.entry.pk).url

    def _refresh(self, outcome):
        """Run the real _refresh_entry with the page fetch mocked; return (guard, fetched_url)."""
        guard, errors = RunGuard(), []
        entry = CurrentPrice.objects.select_related('product').get(pk=self.entry.pk)
        with patch.object(self.scraper, '_fetch_with_retries', return_value=outcome) as fetch:
            self.scraper._refresh_entry(entry, self.job, guard, errors)
        return guard, fetch.call_args[0][0]

    def test_fetch_uses_stripped_url_but_database_keeps_the_tag(self):
        """The page is fetched without the tag, a price update is saved, and the tag survives."""
        guard, fetched = self._refresh((self.module._OK, Decimal('12.50'), True))
        self.assertNotIn(self.tag, fetched)
        self.assertEqual(self._stored_url(), self.domain_url)
        self.assertEqual(CurrentPrice.objects.get(pk=self.entry.pk).price, Decimal('12.50'))

    def test_every_other_outcome_keeps_the_tag(self):
        """Blocked, missing, no-price and failed fetches (and the held-back blanking) keep the tag."""
        kinds = [self.module._NO_PRICE, self.module._NOT_FOUND, self.module._BLOCKED, 'unexpected']
        if hasattr(self.module, '_DEAD_LINK'):
            kinds.append(self.module._DEAD_LINK)
        for kind in kinds:
            guard, _ = self._refresh((kind, None, False))
            guard.apply_blanks()
            self.assertEqual(self._stored_url(), self.domain_url, kind)

    def test_full_run_keeps_the_tag(self):
        """A whole scraper run (real run loop, only the fetch mocked) leaves the tagged URL alone."""
        with patch.object(self.scraper, '_fetch_with_retries', return_value=(self.module._OK, Decimal('9.99'), True)), \
                patch.object(self.module.time, 'sleep'):
            job = self.scraper.run()
        self.assertEqual(job.status, 'success')
        self.assertEqual(self._stored_url(), self.domain_url)
        self.assertEqual(CurrentPrice.objects.get(pk=self.entry.pk).price, Decimal('9.99'))


class NobleKnightScraperKeepsTagTest(_ScraperKeepsTagMixin, TestCase):
    """Noble Knight scraper never loses awid."""

    module = nk
    scraper_class = nk.NoblekKnightScraper
    slug = 'noble-knight-games'
    domain_url = NK_URL
    tag = f'awid={NK_AWID}'

    def test_strip_helper_only_removes_the_tag_for_fetching(self):
        """The strip helper removes awid from a copy and leaves other params in place."""
        self.assertNotIn('awid', nk._strip_affiliate_params(NK_URL))
        self.assertIn('x=1', nk._strip_affiliate_params(NK_URL + '&x=1'))


class FirestormScraperKeepsTagTest(_ScraperKeepsTagMixin, TestCase):
    """Firestorm scraper never loses aff."""

    module = firestorm
    scraper_class = firestorm.FirestormGamesUKScraper
    slug = 'firestorm-games'
    domain_url = FIRESTORM_URL
    tag = f'aff={FIRESTORM_AFF}'

    def test_strip_helper_only_removes_the_tag_for_fetching(self):
        """The strip helper removes aff from a copy and leaves other params in place."""
        self.assertNotIn('aff=', firestorm._strip_affiliate_params(FIRESTORM_URL))
        self.assertIn('x=1', firestorm._strip_affiliate_params(FIRESTORM_URL + '&x=1'))


class ScrapersNeverWriteUrlsTest(SimpleTestCase):
    """
    Code rule: scrapers and price commands refresh price/stock only, never the URL.

    The stored URL is where the affiliate tag lives. Scrapers fetch a stripped copy,
    so a scraper that wrote its URL back would silently remove the tag. This reads
    the source (AST) of every scraper module and price command and fails if one
    assigns ``.url``, saves ``url`` in ``update_fields``, or passes ``url=`` to a
    database write. Any new file in scrapers/retailers (for example a Newtype
    scraper) is checked automatically.
    """

    BASE = Path(__file__).resolve().parent.parent
    EXTRA_FILES = (
        'scrapers/safeguards.py',
        'scrapers/management/commands/update_amazon_creators_prices.py',
        'prices/management/commands/update_amazon_book_prices.py',
    )
    WRITE_CALLS = {'update', 'update_or_create', 'create', 'get_or_create', 'bulk_update'}

    def _files(self):
        """Return every scraper source file that must obey the rule."""
        files = sorted((self.BASE / 'scrapers' / 'retailers').glob('*.py'))
        files += [self.BASE / name for name in self.EXTRA_FILES]
        return [path for path in files if path.name != '__init__.py']

    @staticmethod
    def _names_url(node):
        """True when an AST list/tuple/set literal contains the string 'url'."""
        return isinstance(node, (ast.List, ast.Tuple, ast.Set)) and any(
            isinstance(item, ast.Constant) and item.value == 'url' for item in node.elts
        )

    def _violations(self, tree):
        """Return a list of (line, description) for every URL write found in the tree."""
        found = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                found += [(node.lineno, 'assigns .url') for t in targets
                          if isinstance(t, ast.Attribute) and t.attr == 'url']
            if isinstance(node, ast.Call):
                name = getattr(node.func, 'attr', getattr(node.func, 'id', ''))
                for kw in node.keywords:
                    if kw.arg == 'update_fields' and self._names_url(kw.value):
                        found.append((node.lineno, 'saves url in update_fields'))
                    if kw.arg == 'url' and name in self.WRITE_CALLS:
                        found.append((node.lineno, f'passes url= to {name}()'))
                if name == '_save_entry' and len(node.args) > 1 and self._names_url(node.args[1]):
                    found.append((node.lineno, 'saves url through _save_entry'))
        return found

    def test_files_are_found(self):
        """The rule actually reads the scraper files (a rename must not silently skip them)."""
        files = self._files()
        self.assertGreaterEqual(len(files), 6)
        for path in files:
            self.assertTrue(path.exists(), path)
        names = {path.name for path in files}
        self.assertTrue({'noble_knight.py', 'firestorm_games_uk.py', 'amazon.py'} <= names)

    def test_no_scraper_writes_a_url(self):
        """No scraper or price command writes a URL."""
        problems = []
        for path in self._files():
            tree = ast.parse(path.read_text(encoding='utf-8'))
            problems += [f'{path.name}:{line} {what}' for line, what in self._violations(tree)]
        self.assertEqual(problems, [], 'These lines can strip affiliate tags: ' + '; '.join(problems))

    def test_the_rule_detects_a_violation(self):
        """Sanity check: the scanner flags each kind of URL write."""
        bad = ast.parse(
            "entry.url = clean\n"
            "entry.save(update_fields=['price', 'url'])\n"
            "CurrentPrice.objects.update_or_create(product=p, defaults={}, url=clean)\n"
            "self._save_entry(entry, ['url'])\n"
        )
        self.assertEqual(len(self._violations(bad)), 4)


@override_settings(STORAGES=_TEST_STORAGES, **CAMPAIGNS)
class PagesShowStoredLinksTest(TestCase):
    """Product pages print each stored affiliate link exactly as stored (no stripping on the way out)."""

    def setUp(self):
        """Clear the page cache so every test renders fresh."""
        cache.clear()
        self.client = Client()

    @staticmethod
    def _retailer(slug):
        """Create a retailer with the given slug."""
        return Retailer.objects.create(name=slug, slug=slug, website='https://example.test')

    def _assert_buy_link(self, html, url):
        """The page has a sponsored Buy link whose href is the stored URL."""
        link = f'href="{escape(url)}" target="_blank" rel="noopener noreferrer sponsored"'
        self.assertIn(link, html, f'Buy link missing or changed for {url}')

    def test_warhammer_page_links(self):
        """Amazon, eBay, Noble Knight and Firestorm links appear unchanged on a product page."""
        product = Product.objects.create(
            name='Kit', slug='kit', msrp=Decimal('40.00'), category=Category.objects.create(name='40K', slug='40k'))
        urls = {'amazon': AMAZON_URL, 'ebay': EBAY_URL, 'noble-knight-games': NK_URL, 'firestorm-games': FIRESTORM_URL}
        for slug, url in urls.items():
            CurrentPrice.objects.create(
                product=product, retailer=self._retailer(slug), price=Decimal('30.00'), in_stock=True, url=url)
        html = self.client.get(reverse('products:detail', kwargs={'slug': product.slug})).content.decode()
        for url in urls.values():
            self._assert_buy_link(html, url)

    def test_gundam_page_links(self):
        """Amazon, eBay, Newtype and Galactic Toys (Sovrn) links appear unchanged on a Gundam page."""
        series = Series.objects.create(name='Test Series', slug='test-series')
        product = GundamProduct.objects.create(name='HG Test', slug='hg-test', series=series, is_active=True)
        urls = {'amazon': AMAZON_URL, 'ebay': EBAY_URL, 'newtype': NEWTYPE_URL, 'galactic-toys': SOVRN_URL}
        for slug, url in urls.items():
            GundamPrice.objects.create(
                product=product, retailer=self._retailer(slug), price=Decimal('20.00'), in_stock=True, url=url)
        html = self.client.get(reverse('gundam:detail', kwargs={'slug': product.slug})).content.decode()
        for url in urls.values():
            self._assert_buy_link(html, url)

    def test_affiliate_disclosures(self):
        """The product page names every program and the footer carries Amazon's required sentence."""
        product = Product.objects.create(
            name='Kit', slug='kit', msrp=Decimal('40.00'), category=Category.objects.create(name='40K', slug='40k'))
        CurrentPrice.objects.create(
            product=product, retailer=self._retailer('amazon'), price=Decimal('30.00'), in_stock=True, url=AMAZON_URL)
        html = self.client.get(reverse('products:detail', kwargs={'slug': product.slug})).content.decode()
        self.assertIn('small commission on Amazon, eBay, Noble Knight, and Firestorm Games purchases', html)
        self.assertIn('As an Amazon Associate I earn from qualifying purchases.', html)


@override_settings(**CAMPAIGNS)
class CheckAffiliateUrlsCommandTest(TestCase):
    """The audit finds missing tags (Newtype included), repairs them, and leaves good URLs alone."""

    WARHAMMER = {
        'amazon': (AMAZON_URL, 'https://www.amazon.com/dp/B0C69CR9JH'),
        'ebay': (EBAY_URL, 'https://www.ebay.com/itm/407100851195?_skw=HG+Kit'),
        'ebay-uk': (EBAY_UK_URL, 'https://www.ebay.co.uk/itm/275859064796?_skw=Once+a+Killer'),
        'noble-knight-games': (NK_URL, NK_URL.split('?')[0]),
    }

    def setUp(self):
        """Create one tagged row per audited retailer (Warhammer table plus Newtype on the Gundam table)."""
        product = Product.objects.create(name='Kit', slug='kit', msrp=Decimal('40.00'))
        self.rows = {}
        for slug, (tagged, _bare) in self.WARHAMMER.items():
            retailer = Retailer.objects.create(name=slug, slug=slug, website='https://example.test')
            self.rows[slug] = CurrentPrice.objects.create(
                product=product, retailer=retailer, price=Decimal('10.00'), url=tagged)
        series = Series.objects.create(name='Test Series', slug='test-series')
        gundam = GundamProduct.objects.create(name='HG Test', slug='hg-test', series=series)
        newtype = Retailer.objects.create(name='Newtype', slug='newtype', website='https://newtype.us')
        self.newtype_row = GundamPrice.objects.create(
            product=gundam, retailer=newtype, price=Decimal('20.00'), url=NEWTYPE_URL)

    @staticmethod
    def _run(*args):
        """Run the command and return its output."""
        out = StringIO()
        call_command('check_affiliate_urls', *args, stdout=out)
        return out.getvalue()

    def _stored(self):
        """Return {slug: stored URL} for every audited row."""
        urls = {slug: CurrentPrice.objects.get(pk=row.pk).url for slug, row in self.rows.items()}
        urls['newtype'] = GundamPrice.objects.get(pk=self.newtype_row.pk).url
        return urls

    def _untag_everything(self):
        """Strip the tag from every audited row, as a buggy scraper would."""
        for slug, row in self.rows.items():
            CurrentPrice.objects.filter(pk=row.pk).update(url=self.WARHAMMER[slug][1])
        GundamPrice.objects.filter(pk=self.newtype_row.pk).update(url=NEWTYPE_URL.split('?')[0])

    def test_clean_data_passes_and_includes_newtype(self):
        """With every URL tagged the audit reports success and covers Newtype."""
        out = self._run()
        self.assertIn('Newtype', out)
        self.assertIn('All affiliate URLs are correctly tagged', out)

    def test_apply_leaves_correct_urls_byte_for_byte_unchanged(self):
        """Running with --apply on good data changes nothing."""
        before = self._stored()
        self._run('--apply')
        self.assertEqual(self._stored(), before)

    def test_missing_tags_are_reported_but_not_changed_in_a_dry_run(self):
        """A dry run lists every untagged URL (five retailers) and writes nothing."""
        self._untag_everything()
        before = self._stored()
        out = self._run()
        self.assertEqual(out.count('[MISSING]'), 5)
        self.assertIn('Missing: 1', out)
        self.assertEqual(self._stored(), before)

    def test_apply_restores_every_tag(self):
        """--apply restores Amazon, eBay, eBay UK, Noble Knight and Newtype to their tagged form."""
        self._untag_everything()
        self._run('--apply')
        stored = self._stored()
        self.assertEqual(stored['amazon'], AMAZON_URL)
        self.assertTrue(_check_ebay(stored['ebay'], EPN_US))
        self.assertTrue(_check_ebay(stored['ebay-uk'], EPN_UK))
        self.assertTrue(_check_nk(stored['noble-knight-games']))
        self.assertEqual(stored['newtype'], NEWTYPE_URL)
        self.assertIn('All affiliate URLs are correctly tagged', self._run())

    def test_newtype_filter_only_touches_newtype(self):
        """--retailer newtype repairs Newtype and leaves the other retailers alone."""
        self._untag_everything()
        before = self._stored()
        self._run('--retailer', 'newtype', '--apply')
        after = self._stored()
        self.assertEqual(after['newtype'], NEWTYPE_URL)
        for slug in self.WARHAMMER:
            self.assertEqual(after[slug], before[slug])

    def test_other_retailer_filter_skips_newtype(self):
        """Filtering to another retailer does not audit Newtype."""
        GundamPrice.objects.filter(pk=self.newtype_row.pk).update(url=NEWTYPE_URL.split('?')[0])
        out = self._run('--retailer', 'amazon')
        self.assertNotIn('Newtype', out)
