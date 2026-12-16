"""
Tests for the Instruction Manual button and the manual link checker.

No test touches the network: the checker is given a fake session that answers
from a dictionary and records every address it is asked for.

Run with: python manage.py test products.tests_manual_links --settings=thrifthammer.test_settings
"""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

import requests
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from products.manual_links import (
    BLOCKED, BROKEN, OK, SKIPPED, LinkChecker, classify, is_never_fetch, site_of,
)
from products.models import Category, Faction, Product
from products.tests import _TEST_STORAGES

PDF = 'https://example.com/manuals/box.pdf'


class FakeResponse:
    """Stands in for a requests response (used as a context manager, headers only)."""

    def __init__(self, url, status, ctype='text/html', text=''):
        """Store the answer."""
        self.url, self.status_code, self.text = url, status, text
        self.headers = {'Content-Type': ctype}

    def __enter__(self):
        """Allow use in a with block."""
        return self

    def __exit__(self, *exc):
        """Nothing to close."""
        return False


class FakeSession:
    """Answers from a dict of url -> (status, content type, text) and records every request."""

    def __init__(self, answers=None):
        """Start with the given answers; robots.txt is a 404 unless one is given."""
        self.answers = answers or {}
        self.calls = []

    def get(self, url, **kwargs):
        """Return the stored answer, a 404 for robots.txt, or fail like a dead host."""
        self.calls.append(url)
        if url in self.answers:
            status, ctype, text = (list(self.answers[url]) + ['', ''])[:3]
            return FakeResponse(url, status, ctype or 'text/html', text)
        if url.endswith('/robots.txt'):
            return FakeResponse(url, 404)
        raise requests.exceptions.ConnectionError('dead host')


class FakeClock:
    """A clock that only moves when the checker sleeps, so pacing can be measured."""

    def __init__(self):
        """Start at zero."""
        self.now = 0.0
        self.sleeps = []

    def time(self):
        """Current fake time."""
        return self.now

    def sleep(self, seconds):
        """Record the pause and move the clock forward."""
        self.sleeps.append(seconds)
        self.now += seconds


def make_checker(answers=None, gap=5.0):
    """Return (checker, session, clock) wired to the fakes."""
    session, clock = FakeSession(answers), FakeClock()
    return LinkChecker(gap=gap, session=session, sleep=clock.sleep, clock=clock.time), session, clock


class ClassifyTest(SimpleTestCase):
    """HTTP answers are sorted into working, broken and blocked."""

    def test_status_codes(self):
        """200 works, 404/410/500 are broken, 403/429/503 mean we were refused."""
        self.assertEqual(classify(200, 'text/html', 'https://a.com/x').status, OK)
        for code in (404, 410, 500, 502, 400):
            self.assertEqual(classify(code, '', 'https://a.com/x').status, BROKEN, code)
        for code in (401, 403, 429, 451, 503):
            self.assertEqual(classify(code, '', 'https://a.com/x').status, BLOCKED, code)

    def test_pdf_link_must_return_a_pdf(self):
        """A .pdf link that answers with a web page (a soft 404) is broken."""
        self.assertEqual(classify(200, 'application/pdf', PDF).status, OK)
        self.assertEqual(classify(200, 'application/octet-stream', PDF).status, OK)
        self.assertEqual(classify(200, 'text/html; charset=utf-8', PDF).status, BROKEN)

    def test_site_helpers(self):
        """Hosts are lower-cased without www; Reddit is recognised."""
        self.assertEqual(site_of('https://WWW.Example.com/a'), 'example.com')
        self.assertTrue(is_never_fetch('reddit.com'))
        self.assertTrue(is_never_fetch('old.reddit.com'))
        self.assertFalse(is_never_fetch('notreddit.com'))


class LinkCheckerTest(SimpleTestCase):
    """The checker is polite: robots.txt, pacing, one block ends the site, Reddit is off limits."""

    def test_working_pdf(self):
        """A PDF that answers 200 is OK and only the headers are asked for."""
        checker, session, _ = make_checker({PDF: (200, 'application/pdf')})
        self.assertEqual(checker.check(PDF).status, OK)
        self.assertEqual(session.calls, ['https://example.com/robots.txt', PDF])

    def test_dead_host_and_missing_page_are_broken(self):
        """A connection error and a 404 both count as broken."""
        checker, _, _ = make_checker({'https://example.com/gone': (404,)})
        self.assertEqual(checker.check('https://example.com/gone').status, BROKEN)
        self.assertEqual(checker.check('https://nowhere.test/a').status, BROKEN)

    def test_robots_disallow_means_not_fetched(self):
        """A path robots.txt forbids is skipped and never requested."""
        robots = 'User-agent: *\nDisallow: /manuals/'
        checker, session, _ = make_checker({'https://example.com/robots.txt': (200, 'text/plain', robots)})
        self.assertEqual(checker.check(PDF).status, SKIPPED)
        self.assertNotIn(PDF, session.calls)

    def test_robots_is_read_once_per_site(self):
        """Two links on one site cost one robots.txt request."""
        a, b = 'https://example.com/a.pdf', 'https://example.com/b.pdf'
        checker, session, _ = make_checker({a: (200, 'application/pdf'), b: (200, 'application/pdf')})
        checker.check(a)
        checker.check(b)
        self.assertEqual(session.calls.count('https://example.com/robots.txt'), 1)

    def test_first_block_stops_the_site(self):
        """After a 403 the rest of that site is skipped without another request."""
        a, b = 'https://example.com/a.pdf', 'https://example.com/b.pdf'
        checker, session, _ = make_checker({a: (403,)})
        self.assertEqual(checker.check(a).status, BLOCKED)
        self.assertEqual(checker.check(b).status, SKIPPED)
        self.assertNotIn(b, session.calls)
        self.assertIn('example.com', checker.blocked_sites)

    def test_blocked_robots_stops_the_site(self):
        """A refused robots.txt counts as a block and the page is not requested."""
        checker, session, _ = make_checker({'https://example.com/robots.txt': (403,)})
        self.assertEqual(checker.check(PDF).status, BLOCKED)
        self.assertEqual(session.calls, ['https://example.com/robots.txt'])

    def test_robots_server_error_skips(self):
        """If robots.txt cannot be read (500), nothing is fetched and nothing is blamed on the link."""
        checker, session, _ = make_checker({'https://example.com/robots.txt': (500,)})
        self.assertEqual(checker.check(PDF).status, SKIPPED)
        self.assertNotIn(PDF, session.calls)

    def test_reddit_is_never_fetched(self):
        """Reddit links are skipped before any request, robots.txt included."""
        checker, session, _ = make_checker()
        result = checker.check('https://www.reddit.com/r/Warhammer40k/comments/abc/manual/')
        self.assertEqual(result.status, SKIPPED)
        self.assertEqual(session.calls, [])

    def test_requests_to_one_site_are_spaced(self):
        """The second and later requests to a site wait out the gap; another site does not."""
        a, b = 'https://example.com/a.pdf', 'https://example.com/b.pdf'
        other = 'https://other.test/c.pdf'
        checker, _, clock = make_checker({a: (200, 'application/pdf'), b: (200, 'application/pdf'),
                                          other: (200, 'application/pdf')}, gap=5.0)
        checker.check(a)
        self.assertEqual(clock.sleeps, [5.0])  # robots.txt then the PDF, same site
        checker.check(b)
        self.assertEqual(clock.sleeps, [5.0, 5.0])
        checker.check(other)
        self.assertEqual(clock.sleeps, [5.0, 5.0, 5.0])  # one wait between its own two requests only

    def test_slow_sites_get_a_longer_pause(self):
        """Build Instructions is paced at 12 seconds whatever the default gap."""
        url = 'https://www.buildinstructions.com/some-kit'
        checker, _, clock = make_checker({url: (200,)}, gap=1.0)
        checker.check(url)
        self.assertEqual(clock.sleeps, [12.0])


@override_settings(STORAGES=_TEST_STORAGES)
class ManualButtonPageTest(TestCase):
    """The Instruction Manual button on the product page."""

    def setUp(self):
        """Create one product with no link and one with a link."""
        category = Category.objects.create(name='Warhammer 40,000', slug='warhammer-40000')
        faction = Faction.objects.create(name='Space Marines', slug='space-marines', category=category)
        make = lambda name, slug, **kw: Product.objects.create(
            name=name, slug=slug, gw_sku=f'T-{slug}', category=category, faction=faction, is_active=True, **kw)
        self.plain = make('Plain Box', 'plain-box')
        self.linked = make('Linked Box', 'linked-box', manual_url=PDF, manual_source='official')

    def _html(self, product, prefix='/products/'):
        """Return a product page's HTML."""
        response = self.client.get(f'{prefix}{product.slug}/')
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_no_link_no_button(self):
        """Products without a manual link look exactly as before."""
        self.assertNotIn('Instruction Manual', self._html(self.plain))

    def test_button_links_out_in_a_new_tab(self):
        """One button, opening the link in a new tab, not marked as sponsored or nofollow."""
        html = self._html(self.linked)
        self.assertEqual(html.count('Instruction Manual'), 1)
        self.assertIn(f'href="{PDF}" target="_blank" rel="noopener noreferrer"', html)
        self.assertNotIn('sponsored', html.split(PDF)[1][:120])

    def test_button_sits_under_the_picture(self):
        """It is inside the picture column and ahead of the product title."""
        html = self._html(self.linked)
        self.assertLess(html.index('class="product-image-col"'), html.index('Instruction Manual'))
        self.assertLess(html.index('Instruction Manual'), html.index('<h1'))
        self.assertEqual(html.count('<h1'), 1)

    def test_uk_page_has_the_button_too(self):
        """The UK twin of the page shows the same button."""
        self.assertEqual(self._html(self.linked, '/uk/products/').count('Instruction Manual'), 1)

    def test_one_failed_check_keeps_the_button_two_hide_it(self):
        """The button survives one broken check and disappears at the second."""
        Product.objects.filter(pk=self.linked.pk).update(manual_fail_count=1)
        self.linked.refresh_from_db()
        self.assertTrue(self.linked.show_manual_button)
        self.linked.manual_fail_count = 2
        self.linked.save()
        self.assertFalse(self.linked.show_manual_button)
        self.assertNotIn('Instruction Manual', self._html(self.linked))


@override_settings(STORAGES=_TEST_STORAGES)
class CheckManualLinksCommandTest(TestCase):
    """The check_manual_links command updates counts and hides dead links."""

    def setUp(self):
        """Create two factions with one linked product each."""
        category = Category.objects.create(name='Warhammer 40,000', slug='warhammer-40000')
        self.marines = Faction.objects.create(name='Space Marines', slug='space-marines', category=category)
        self.orks = Faction.objects.create(name='Orks', slug='orks', category=category)
        self.a = self._product('Marine Box', 'marine-box', self.marines, 'https://example.com/a.pdf')
        self.b = self._product('Ork Box', 'ork-box', self.orks, 'https://other.test/b.pdf')

    @staticmethod
    def _product(name, slug, faction, url):
        """Create a linked product."""
        return Product.objects.create(
            name=name, slug=slug, gw_sku=f'T-{slug}', category=faction.category, faction=faction,
            is_active=True, manual_url=url, manual_source='official')

    def _run(self, answers, *args):
        """Run the command against the fake session and return its output."""
        out = StringIO()
        session = FakeSession(answers)
        with patch('products.manual_links.requests.Session', return_value=session):
            call_command('check_manual_links', '--gap', '0', *args, stdout=out)
        self.session = session
        return out.getvalue()

    def test_working_link_resets_the_count(self):
        """A good answer sets the count back to 0 and stamps the check time."""
        Product.objects.filter(pk=self.a.pk).update(manual_fail_count=1)
        self._run({'https://example.com/a.pdf': (200, 'application/pdf'),
                   'https://other.test/b.pdf': (200, 'application/pdf')})
        self.a.refresh_from_db()
        self.assertEqual(self.a.manual_fail_count, 0)
        self.assertIsNotNone(self.a.manual_checked_at)

    def test_two_broken_checks_in_a_row_hide_the_button(self):
        """Broken on two runs (spaced out) hides the button; the product page follows at once."""
        self.assertIn('Instruction Manual', self.client.get('/products/marine-box/').content.decode())
        answers = {'https://example.com/a.pdf': (404,), 'https://other.test/b.pdf': (200, 'application/pdf')}
        self._run(answers)
        self.a.refresh_from_db()
        self.assertEqual(self.a.manual_fail_count, 1)
        self.assertTrue(self.a.show_manual_button)
        out = self._run(answers, '--min-hours', '0')
        self.a.refresh_from_db()
        self.assertEqual(self.a.manual_fail_count, 2)
        self.assertFalse(self.a.show_manual_button)
        self.assertIn('1 button(s) newly hidden', out)
        self.assertNotIn('Instruction Manual', self.client.get('/products/marine-box/').content.decode())

    def test_blocked_and_skipped_links_change_nothing(self):
        """A 403 and a robots.txt refusal leave the count and the check time alone."""
        robots = 'User-agent: *\nDisallow: /'
        self._run({'https://example.com/a.pdf': (403,), 'https://other.test/robots.txt': (200, 'text/plain', robots)})
        for product in (self.a, self.b):
            product.refresh_from_db()
            self.assertEqual(product.manual_fail_count, 0)
            self.assertIsNone(product.manual_checked_at)

    def test_recently_checked_links_are_left_alone(self):
        """Within --min-hours a link is not requested again."""
        Product.objects.filter(pk=self.a.pk).update(manual_checked_at=timezone.now() - timedelta(hours=2))
        self._run({'https://other.test/b.pdf': (200, 'application/pdf')})
        self.assertNotIn('https://example.com/a.pdf', self.session.calls)

    def test_dry_run_saves_nothing(self):
        """--dry-run reports but does not write."""
        out = self._run({'https://example.com/a.pdf': (404,), 'https://other.test/b.pdf': (404,)}, '--dry-run')
        self.assertIn('2 broken', out)
        for product in (self.a, self.b):
            product.refresh_from_db()
            self.assertEqual(product.manual_fail_count, 0)
            self.assertIsNone(product.manual_checked_at)

    def test_faction_filter(self):
        """--faction limits the run to that faction's links."""
        self._run({'https://example.com/a.pdf': (200, 'application/pdf')}, '--faction', 'space-marines')
        self.assertNotIn('https://other.test/b.pdf', self.session.calls)
        self.b.refresh_from_db()
        self.assertIsNone(self.b.manual_checked_at)

    def test_products_without_a_link_are_ignored(self):
        """Only products with a manual_url are ever requested."""
        Product.objects.create(name='Bare Box', slug='bare-box', gw_sku='T-bare', category=self.a.category,
                               faction=self.marines, is_active=True)
        out = self._run({'https://example.com/a.pdf': (200, 'application/pdf'),
                         'https://other.test/b.pdf': (200, 'application/pdf')})
        self.assertIn('2 link(s) to check', out)
