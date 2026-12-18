"""
Tests for the price history chart (prices/chart.py) and its place on the product page.

Run with: python manage.py test prices.tests_price_chart --settings=thrifthammer.test_settings
"""

import datetime
import json
import re
from decimal import Decimal as D
from types import SimpleNamespace

from django.core.cache import cache
from django.test import TestCase, override_settings

from prices.chart import build_price_chart, get_price_chart
from prices.models import CurrentPrice, PriceHistory
from products.models import Category, Product, Retailer
from products.tests import _TEST_STORAGES

TODAY = datetime.date(2026, 12, 18)
START = TODAY - datetime.timedelta(days=9)          # ten tracked days: enough for a chart


def live(retailer):
    """A stand-in for a CurrentPrice row that is live today (only the fields the chart reads)."""
    return SimpleNamespace(retailer_id=retailer.id, price=D('1.00'), in_stock=True, not_available=False)


class ChartTestBase(TestCase):
    """Retailers, a product and a helper that writes history rows on chosen days."""

    def setUp(self):
        """Create US retailers (eBay, Amazon, Games Workshop), one UK retailer and a product."""
        cache.clear()
        self.ebay = Retailer.objects.create(name='eBay', slug='ebay', website='https://ebay.com')
        self.amazon = Retailer.objects.create(name='Amazon', slug='amazon', website='https://amazon.com')
        self.gw = Retailer.objects.create(name='Games Workshop', slug='games-workshop', website='https://gw.com')
        self.uk = Retailer.objects.create(name='eBay UK', slug='ebay-uk', website='https://ebay.co.uk', is_uk=True)
        self.category = Category.objects.create(name='40K', slug='warhammer-40000')
        self.product = Product.objects.create(
            name='Test Kit', slug='test-kit', gw_sku='TK-001', category=self.category, is_active=True,
            msrp=D('60.00'), msrp_gbp=D('45.00'),
        )

    def add(self, retailer, price, day, in_stock=True, product=None):
        """Write one history row recorded on ``day`` (a date, or a number of days after START)."""
        when = START + datetime.timedelta(days=day) if isinstance(day, int) else day
        row = PriceHistory.objects.create(product=product or self.product, retailer=retailer, price=D(price),
                                          in_stock=in_stock)
        PriceHistory.objects.filter(pk=row.pk).update(
            recorded_at=datetime.datetime.combine(when, datetime.time(12, 0), tzinfo=datetime.timezone.utc))

    def chart(self, region='us', reference='60.00', retailers=None):
        """Build the chart with every given retailer live today."""
        retailers = retailers if retailers is not None else [self.ebay, self.amazon, self.gw, self.uk]
        return build_price_chart(self.product, region, [live(r) for r in retailers], D(reference) if reference else None,
                                 today=TODAY)

    def long_history(self, days, prices):
        """Daily eBay readings for ``days`` days ending today, using ``prices(i)`` for day i."""
        for i in range(days):
            self.add(self.ebay, prices(i), TODAY - datetime.timedelta(days=days - 1 - i))

    @staticmethod
    def series(chart):
        """The chart's JSON as a dict."""
        return json.loads(chart['json'])


class DailySeriesTests(ChartTestBase):
    """Best, Typical and Average price per day."""

    def test_each_retailer_carries_its_price_until_its_next_reading(self):
        """eBay 50 then 40 on day 5, Amazon 60 throughout: the stats follow the step lines."""
        self.add(self.ebay, '50.00', 0)
        self.add(self.amazon, '60.00', 0)
        self.add(self.ebay, '40.00', 5)
        data = self.series(self.chart())
        self.assertEqual(data['best'], [50.0] * 5 + [40.0] * 5)
        self.assertEqual(data['typical'], [55.0] * 5 + [50.0] * 5)
        self.assertEqual(data['average'], [55.0] * 5 + [50.0] * 5)
        self.assertEqual(len(data['best']), 10)
        self.assertEqual(data['start'], START.isoformat())

    def test_average_ignores_games_workshop_but_best_and_typical_count_it(self):
        """Games Workshop's own price is the MSRP, not a market price: left out of the Average only."""
        for day in range(0, 10, 3):
            self.add(self.gw, '55.00', day)
        self.add(self.ebay, '45.00', 0)
        self.add(self.amazon, '50.00', 0)
        data = self.series(self.chart())
        self.assertEqual(data['average'][0], 47.5)          # (45 + 50) / 2
        self.assertEqual(data['typical'][0], 50.0)          # median of 45, 50, 55
        self.assertEqual(data['best'][0], 45.0)

    def test_average_needs_two_retailers_besides_games_workshop(self):
        """With one other retailer the Average would only repeat the Best price, so it is left out."""
        for day in range(0, 10, 3):
            self.add(self.gw, '60.00', day)
        self.add(self.ebay, '45.00', 0)
        self.add(self.amazon, '50.00', 4)
        data = self.series(self.chart())
        self.assertEqual(data['average'][:4], [None] * 4)          # only eBay besides Games Workshop
        self.assertEqual(data['average'][4], 47.5)                 # Amazon joins: (45 + 50) / 2
        self.assertEqual(data['best'][0], 45.0)                    # Best and Typical are still drawn

    def test_out_of_stock_reading_takes_the_retailer_off_that_day(self):
        """A retailer that goes out of stock stops counting until it is back."""
        self.add(self.ebay, '40.00', 0)
        self.add(self.amazon, '60.00', 0)
        self.add(self.ebay, '40.00', 4, in_stock=False)
        self.add(self.ebay, '42.00', 8)
        data = self.series(self.chart())
        self.assertEqual(data['best'], [40.0] * 4 + [60.0] * 4 + [42.0] * 2)

    def test_a_retailer_no_longer_listed_stops_the_day_after_its_last_reading(self):
        """A blanked row writes no history, so a retailer with no live price is dropped after its last reading."""
        self.add(self.ebay, '30.00', 0)
        self.add(self.amazon, '60.00', 0)
        data = self.series(self.chart(retailers=[self.amazon]))
        self.assertEqual(data['best'][0], 30.0)             # still counted on its last reading's day
        self.assertEqual(data['best'][1:], [60.0] * 9)

    def test_uk_chart_uses_only_uk_retailers_and_pounds(self):
        """A UK page never mixes in US prices, and the chart is in pounds."""
        self.add(self.uk, '35.00', 0)
        self.add(self.ebay, '10.00', 0)
        chart = self.chart('uk', reference='45.00')
        self.assertEqual(chart['symbol'], '£')
        self.assertEqual(chart['currency'], 'GBP')
        self.assertEqual(set(self.series(chart)['best']), {35.0})
        self.assertEqual(self.series(self.chart())['best'][0], 10.0)    # the US chart has only the US row

    def test_too_little_history_gives_no_chart(self):
        """Fewer than seven tracked days: no chart."""
        for day in (6, 7, 8):
            self.add(self.ebay, '50.00', day)
        self.assertIsNone(self.chart())

    def test_no_history_gives_no_chart(self):
        """A product with no history rows has nothing to draw."""
        self.assertIsNone(self.chart())


class OutlierTests(ChartTestBase):
    """Bad scrapes are left out of the calculation and never deleted."""

    def test_readings_under_10_percent_or_over_200_percent_of_the_reference_are_skipped(self):
        """With a 60.00 reference, 5.00 and 125.00 are scrubbed, 6.00 and 120.00 are kept."""
        self.add(self.ebay, '50.00', 0)
        self.add(self.ebay, '5.00', 2)
        self.add(self.ebay, '125.00', 4)
        self.add(self.ebay, '6.00', 6)
        self.add(self.amazon, '120.00', 0)
        chart = self.chart()
        data = self.series(chart)
        self.assertEqual(chart['ignored_readings'], 2)
        self.assertEqual(data['best'], [50.0] * 6 + [6.0] * 4)       # the bad readings never happened
        self.assertEqual(data['typical'][0], 85.0)                    # 50 and 120 kept

    def test_scrubbed_readings_stay_in_the_database(self):
        """Building the chart does not delete or change a single history row."""
        self.add(self.ebay, '50.00', 0)
        self.add(self.ebay, '5.00', 2)
        self.add(self.ebay, '500.00', 4)
        before = list(PriceHistory.objects.order_by('id').values_list('id', 'price', 'in_stock', 'recorded_at'))
        for _ in range(2):
            self.chart()
        self.assertEqual(list(PriceHistory.objects.order_by('id').values_list('id', 'price', 'in_stock', 'recorded_at')),
                         before)

    def test_without_a_reference_the_median_reading_is_used(self):
        """No Games Workshop price or MSRP: 3.00 against a median of about 50 is still scrubbed."""
        for day in (0, 1, 2, 3):
            self.add(self.ebay, '50.00', day)
        self.add(self.amazon, '52.00', 0)
        self.add(self.amazon, '3.00', 5)
        chart = self.chart(reference=None)
        self.assertEqual(chart['ignored_readings'], 1)
        self.assertEqual(set(self.series(chart)['best']), {50.0})


class LowTests(ChartTestBase):
    """The 30 / 90 / 365 day and all-time lows."""

    def test_price_falling_to_a_new_low_is_flagged_for_every_window_it_covers(self):
        """100 days at 50.00 then 40.00 today: 30-day, 90-day and all-time lows are all today's price."""
        self.long_history(101, lambda i: '50.00' if i < 100 else '40.00')
        chart = self.chart()
        labels = {low['label']: low for low in chart['lows']}
        self.assertEqual(set(labels), {'30-day low', '90-day low', 'All-time low'})   # 365 days not covered yet
        self.assertTrue(all(low['is_now'] and low['price'] == D('40.00') for low in labels.values()))
        self.assertEqual(chart['headline']['label'], 'All-time low')
        self.assertEqual(labels['All-time low']['retailer'], 'eBay')

    def test_a_price_that_never_moved_is_not_called_a_record(self):
        """The same price all the way back is its own low, but flagged as nothing."""
        self.long_history(101, lambda i: '50.00')
        chart = self.chart()
        self.assertTrue(chart['lows'])
        self.assertFalse(any(low['is_now'] for low in chart['lows']))
        self.assertIsNone(chart['headline'])

    def test_a_30_day_low_that_is_not_an_all_time_low(self):
        """A drop to 45.00 after an earlier 40.00: the 30-day low is today's, the all-time low is not."""
        prices = {0: '40.00'}
        self.long_history(101, lambda i: prices.get(i, '60.00') if i < 100 else '45.00')
        lows = {low['label']: low for low in self.chart()['lows']}
        self.assertTrue(lows['30-day low']['is_now'])
        self.assertFalse(lows['All-time low']['is_now'])
        self.assertEqual(lows['All-time low']['price'], D('40.00'))

    def test_all_time_low_needs_thirty_tracked_days(self):
        """Ten days of history: stats exist but no low windows at all."""
        for day in range(10):
            self.add(self.ebay, '50.00' if day < 9 else '40.00', day)
        self.assertEqual(self.chart()['lows'], [])

    def test_a_365_day_window_appears_once_history_covers_it(self):
        """A year and a bit of history adds the 365-day low."""
        self.long_history(380, lambda i: '50.00' if i < 379 else '40.00')
        labels = [low['label'] for low in self.chart()['lows']]
        self.assertEqual(labels, ['30-day low', '90-day low', '180-day low', '365-day low', 'All-time low'])

    def test_a_180_day_window_appears_once_history_covers_it(self):
        """Over 180 days of history adds the 180-day low, titled the way the page shows it."""
        self.long_history(200, lambda i: '50.00' if i < 199 else '40.00')
        lows = self.chart()['lows']
        self.assertEqual([low['label'] for low in lows], ['30-day low', '90-day low', '180-day low', 'All-time low'])
        self.assertEqual([low['title'] for low in lows],
                         ['Lowest 30 Days', 'Lowest 90 Days', 'Lowest 180 Days', 'Lowest All Time'])


class FreshnessTests(ChartTestBase):
    """A low is dated from the day the price was first reached, and only a recent drop is fresh."""

    def test_a_drop_two_days_ago_is_fresh_and_remembers_the_old_price(self):
        """50.00 for months, 40.00 since two days ago: dated two days ago, fresh, was 50.00."""
        self.long_history(101, lambda i: '50.00' if i < 98 else '40.00')
        chart = self.chart()
        low = chart['headline']
        self.assertEqual(low['since'], TODAY - datetime.timedelta(days=2))
        self.assertTrue(low['fresh'])
        self.assertEqual(low['was'], D('50.00'))
        self.assertEqual(chart['verdict'], "$40.00 at eBay is the lowest price we've tracked. "
                                           "It dropped on 16 Dec from $50.00.")

    def test_a_price_that_has_sat_at_the_low_for_weeks_is_dated_from_the_drop_and_not_fresh(self):
        """The same 40.00 for 40 days is still the low, from the day it was reached, but not fresh."""
        self.long_history(101, lambda i: '50.00' if i < 60 else '40.00')
        chart = self.chart()
        low = chart['headline']
        self.assertEqual(low['since'], TODAY - datetime.timedelta(days=40))
        self.assertTrue(low['is_now'])
        self.assertFalse(low['fresh'])
        self.assertEqual(chart['verdict'], "$40.00 at eBay is the lowest price we've tracked. It has held since 8 Nov.")
        self.assertEqual(self.series(chart)['lows'][-1]['since'], '2026-11-08')
        self.assertTrue(low['held'])

    def test_a_low_that_is_not_on_now_is_dated_from_when_it_was_reached(self):
        """A 90-day dip to 40.00 that has since ended: the verdict names today's price and the lowest on record."""
        self.long_history(101, lambda i: '40.00' if 20 <= i < 25 else '50.00')
        chart = self.chart()
        self.assertIsNone(chart['headline'])
        self.assertEqual(chart['lows'][-1]['since'], TODAY - datetime.timedelta(days=80))
        self.assertFalse(chart['lows'][-1]['held'])
        self.assertEqual(chart['verdict'], "Best price today is $50.00 at eBay. "
                                           "The lowest we've tracked is $40.00 at eBay on 29 Sep.")

    def test_a_price_that_never_moved_says_so_instead_of_naming_a_low(self):
        """Flat for 100 days: no record to announce, and no pretending the lowest ever is something new."""
        self.long_history(101, lambda i: '50.00')
        self.assertEqual(self.chart()['verdict'],
                         "Best price today is $50.00 at eBay. The price has barely moved since we started tracking it "
                         "on 9 Sep.")

    def test_too_little_history_for_a_low_says_so(self):
        """Ten tracked days: lows need 30, and the verdict says that in plain words."""
        for day in range(10):
            self.add(self.ebay, '50.00', day)
        self.assertEqual(self.chart()['verdict'], "Best price today is $50.00 at eBay. We've tracked this since "
                                                   "9 Dec. That is not enough history to call a low yet.")


class NewRetailerTests(ChartTestBase):
    """A retailer's first two weeks of prices are not a record."""

    def test_a_newly_tracked_retailer_cannot_make_a_low_but_still_sets_the_best_price(self):
        """eBay at 50.00 for 100 days, Amazon first seen 3 days ago at 40.00: Best price 40.00, no low badge."""
        self.long_history(101, lambda i: '50.00')
        self.add(self.amazon, '40.00', TODAY - datetime.timedelta(days=3))
        chart = self.chart()
        self.assertEqual(chart['now']['best'], D('40.00'))
        self.assertEqual(chart['now']['retailer'], 'Amazon')
        self.assertEqual(self.series(chart)['best'][-1], 40.0)           # the line matches the price table
        self.assertIsNone(chart['headline'])
        self.assertEqual({low['price'] for low in chart['lows']}, {D('50.00')})
        self.assertEqual(chart['verdict'], "Best price today is $40.00 at Amazon. The lowest from retailers we've "
                                           "tracked longer is $50.00 at eBay on 9 Sep.")

    def test_a_retailer_counts_once_it_has_been_tracked_for_14_days(self):
        """Amazon first seen 20 days ago at 40.00 is an established retailer: its price is a real low."""
        self.long_history(101, lambda i: '50.00')
        self.add(self.amazon, '40.00', TODAY - datetime.timedelta(days=20))
        chart = self.chart()
        low = chart['headline']
        self.assertEqual((low['label'], low['price'], low['retailer']), ('All-time low', D('40.00'), 'Amazon'))
        self.assertEqual(low['since'], TODAY - datetime.timedelta(days=20))
        self.assertFalse(low['fresh'])

    def test_a_retailer_with_no_established_competition_gets_no_lows_at_all(self):
        """A product only newly tracked retailers have priced has no lows to show yet."""
        for day in range(10):
            self.add(self.amazon, '40.00', day)
        self.assertEqual(self.chart()['lows'], [])


class GetPriceChartTests(ChartTestBase):
    """get_price_chart: exclusions and caching."""

    def test_out_of_print_products_with_an_average_market_price_get_no_chart(self):
        """uses_market_price products keep their Average Market Price and get no new chart."""
        for day in range(10):
            self.add(self.ebay, '50.00', day)
        self.product.uses_market_price = True
        self.assertIsNone(get_price_chart(self.product, 'us', [live(self.ebay)], D('60.00')))

    def test_books_get_no_chart(self):
        """Books are priced per format and have no history."""
        self.product.author = 'A. Writer'
        self.assertIsNone(get_price_chart(self.product, 'us', [live(self.ebay)], D('60.00')))

    def test_the_chart_is_cached_per_product_and_region(self):
        """A second call is served from the cache; the UK chart is separate."""
        for day in range(10):
            self.add(self.ebay, '50.00', day)
        first = get_price_chart(self.product, 'us', [live(self.ebay)], D('60.00'))
        PriceHistory.objects.all().delete()
        self.assertEqual(get_price_chart(self.product, 'us', [live(self.ebay)], D('60.00')), first)
        self.assertIsNone(get_price_chart(self.product, 'uk', [], D('45.00')))


class JsonTests(ChartTestBase):
    """The JSON that goes into the page."""

    def test_json_is_valid_and_every_array_has_one_entry_per_day(self):
        """Arrays line up with the days; null marks a day with no price."""
        self.add(self.ebay, '50.00', 0)
        self.add(self.ebay, '50.00', 8, in_stock=False)
        data = self.series(self.chart())
        for key in ('best', 'bestAt', 'typical', 'average'):
            self.assertEqual(len(data[key]), 10, key)
        self.assertEqual(data['best'][8:], [None] * 2)
        self.assertEqual(data['msrp'], 60.0)

    def test_a_script_tag_in_a_retailer_name_cannot_break_out_of_the_page(self):
        """The JSON never contains a literal < or >, so </script> cannot be formed."""
        hostile = Retailer.objects.create(name='</script><b>x', slug='evil', website='https://evil.example')
        self.add(hostile, '50.00', 0)
        chart = self.chart(retailers=[hostile])
        self.assertNotIn('<', chart['json'])
        self.assertNotIn('>', chart['json'])
        self.assertEqual(self.series(chart)['retailers'], ['</script><b>x'])


@override_settings(STORAGES=_TEST_STORAGES)
class ProductPageTests(ChartTestBase):
    """The chart section on the product page."""

    def setUp(self):
        """Give the product a live price row at each of two retailers, then build the history."""
        super().setUp()
        for retailer, price in ((self.gw, '60.00'), (self.ebay, '45.00')):
            CurrentPrice.objects.create(product=self.product, retailer=retailer, price=D(price), in_stock=True)
        CurrentPrice.objects.create(product=self.product, retailer=self.uk, price=D('33.00'), currency='GBP',
                                    in_stock=True)
        PriceHistory.objects.all().delete()         # the rows above wrote history of their own (today only)
        today = datetime.datetime.now(datetime.timezone.utc).date()
        for i in range(12):
            day = today - datetime.timedelta(days=11 - i)
            self.add(self.ebay, '55.00' if i < 11 else '45.00', day)
            self.add(self.uk, '40.00' if i < 11 else '33.00', day)
            self.add(self.gw, '60.00', day)
        cache.clear()

    def page(self, path):
        """The page's HTML."""
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def section(self, path):
        """Just the chart section's HTML."""
        return re.search(r'<section class="ph-chart".*?</section>', self.page(path), re.S).group(0)

    def use_forty_days_of_history(self):
        """Replace the short history with 40 days, so the lows have something to show."""
        PriceHistory.objects.all().delete()
        today = datetime.datetime.now(datetime.timezone.utc).date()
        for i in range(40):
            day = today - datetime.timedelta(days=39 - i)
            self.add(self.ebay, '55.00' if i < 39 else '45.00', day)
            self.add(self.gw, '60.00', day)
        cache.clear()

    def test_figures_sit_in_boxes_with_only_a_label_and_a_price(self):
        """Title Case labels and a price: no 'now', no comma label, no writing beside the prices."""
        self.use_forty_days_of_history()
        section = self.section('/products/test-kit/')
        for label in ('Best Price', 'Typical Price', 'Average Price', 'Lowest 30 Days', 'Lowest All Time'):
            self.assertIn(f'<span class="ph-box-label">{label}</span>', section)
        self.assertEqual(len(re.findall(r'<li class="ph-box', section)), 5)
        self.assertEqual(len(re.findall(r'class="ph-box-value', section)), 5)
        for gone in ('Price Now', 'Price now', 'Lowest, ', 'class="ph-ledger"', 'ph-detail'):
            self.assertNotIn(gone, section)

    def test_where_and_when_a_low_was_reached_is_in_the_hover_and_for_screen_readers(self):
        """The retailer and date left the box face but stay in the title and the screen reader text."""
        self.use_forty_days_of_history()
        section = self.section('/products/test-kit/')
        self.assertRegex(section, r'<li class="ph-box[^"]*" title="eBay (since|reached) \d{1,2} [A-Z][a-z]{2} \d{4}">')
        self.assertRegex(section, r'<span class="sr-only">eBay (since|reached) ')

    def test_the_chart_text_has_no_commas(self):
        """Sentences, notes, labels and attributes avoid commas (the JSON and the noscript style are not text)."""
        self.use_forty_days_of_history()
        section = self.section('/products/test-kit/')
        text = re.sub(r'<script.*?</script>|<style.*?</style>', '', section, flags=re.S)
        self.assertNotIn(',', text)

    def test_us_page_shows_the_chart_in_dollars_with_a_single_h1(self):
        """Section, JSON, script and boxes are there; the SEO rules hold (one h1, the label is an h3)."""
        html = self.page('/products/test-kit/')
        self.assertIn('data-ph-chart', html)
        self.assertIn('js/price-chart.js', html)
        self.assertRegex(html, r'<h3 id="ph-chart-title"[^>]*>Price History</h3>')
        self.assertEqual(len(re.findall(r'<h1[ >]', html)), 1)
        self.assertIn('$45.00', html)
        match = re.search(r'<script type="application/json" id="ph-chart-data">(.*?)</script>', html, re.S)
        self.assertEqual(json.loads(match.group(1))['currency'], 'USD')

    def test_the_chart_section_has_no_arrow_glyphs(self):
        """The badge and flag arrows are gone: the section is plain words and numbers."""
        section = re.search(r'<section class="ph-chart".*?</section>', self.page('/products/test-kit/'), re.S).group(0)
        for glyph in ('&#9660;', '\u25bc', '\u25b2', '\u2192'):
            self.assertNotIn(glyph, section)

    def test_the_average_is_not_shown_with_only_one_retailer_besides_games_workshop(self):
        """Games Workshop and eBay only: the box says Not shown and the footnote says why."""
        html = self.page('/products/test-kit/')
        self.assertIn('Not shown', html)
        self.assertIn('Average Price needs two retailers in stock besides Games Workshop.', html)

    def test_the_average_appears_once_a_second_retailer_is_in_stock(self):
        """Two retailers besides Games Workshop: the Average is shown, with the reason Games Workshop is left out."""
        CurrentPrice.objects.create(product=self.product, retailer=self.amazon, price=D('50.00'), in_stock=True)
        today = datetime.datetime.now(datetime.timezone.utc).date()
        for i in range(12):
            self.add(self.amazon, '50.00', today - datetime.timedelta(days=11 - i))
        cache.clear()
        html = self.page('/products/test-kit/').replace('&#x27;', "'")
        self.assertIn('$47.50', html)                        # (45.00 + 50.00) / 2
        self.assertIn("Average Price leaves out Games Workshop's own price.", html)
        self.assertIn('Typical Price is the median of the retailers in stock.', html)
        self.assertNotIn('Not shown', html)

    def test_uk_page_shows_the_chart_in_pounds(self):
        """The UK page charts the UK retailer in pounds, not the US prices."""
        html = self.page('/uk/products/test-kit/')
        match = re.search(r'<script type="application/json" id="ph-chart-data">(.*?)</script>', html, re.S)
        data = json.loads(match.group(1))
        self.assertEqual(data['currency'], 'GBP')
        self.assertEqual(data['best'][-1], 33.0)
        self.assertIn('£33.00', html)

    def test_a_product_with_no_history_shows_no_chart_section(self):
        """No chart markup, no script tag, when there is nothing to draw."""
        PriceHistory.objects.all().delete()
        cache.clear()
        html = self.page('/products/test-kit/')
        self.assertNotIn('data-ph-chart', html)
        self.assertNotIn('price-chart.js', html)
