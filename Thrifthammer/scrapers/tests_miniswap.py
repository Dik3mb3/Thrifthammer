"""
Tests for the Miniswap scraper (scrapers/retailers/miniswap.py, miniswap_rules.py) and its command.

No network: every site answer comes from a fake ``http``, and the page and card markup copies what
miniswap.gg served on 2026-12-13. Run with
    python manage.py test scrapers.tests_miniswap --settings=thrifthammer.test_settings
"""

import json
import re
from datetime import timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from prices.models import CurrentPrice
from products.models import Category, Product, Retailer
from scrapers.management.commands import update_miniswap_prices as command_module
from scrapers.models import ScrapeJob
from scrapers.retailers import gundam_feed, miniswap_rules as rules
from scrapers.retailers.miniswap import (
    PAGE_DELAY, MiniswapScraper, listing_query, parse_card, parse_page, parse_shipping, to_money,
)

SITE = 'https://miniswap.gg'
PATH = '/us/category/games-workshop/warhammer-40k/space-marines/products'
TODAY = f'{timezone.localdate():%Y-%m-%d}'


def card_html(item_id, name, price, tag='On Sprue'):
    """One listing card, in the markup of a product page."""
    tags = f'<ul class="ms-product-tags"><li class="">{tag}</li></ul>' if tag else ''
    return (f'<li class="ms-listing-summary"><article><div class="image-wrapper"><a href="/us/item/{item_id}" '
            f'class="image-container"></a></div><div class="listing-summary-details"><div class="product">'
            f'<div class="title"><a class="name" href="/us/item/{item_id}">{name}</a>{tags}</div></div>'
            f'<div class="listing-summary-pricing"><span class="listing-summary-price "> ${price:,.2f} </span>'
            f'<span data-ship="{item_id}" class="listing-shipping"></span></div>'
            f'<span class="listing-quantities"><span>7 available</span><span class="sold">1 sold</span></span>'
            f'<div class="listing-summary-from"><span class="from"> from </span><a class="listing-summary-seller" '
            f'href="/us/account/acc_1">Seller <span class="listing-summary-seller-rating">(100%)</span></a></div>'
            f'</div></article></li>')


def page_html(name, msrp=60, cards=(), product_data=True):
    """A product page: schema.org data, the MSRP line and the listing cards."""
    graph = [{'@type': 'BreadcrumbList'}, {'@type': 'Product', 'name': name, 'sku': '99120101349',
                                          'offers': {'@type': 'AggregateOffer', 'lowPrice': 1, 'offerCount': 11}}]
    ld = f'<script type="application/ld+json">{json.dumps({"@context": "https://schema.org", "@graph": graph})}</script>'
    msrp_line = f'<ul><li> <span>MSRP</span> <span>${msrp:.2f}</span> </li></ul>' if msrp else ''
    return (f'<html><head>{ld if product_data else ""}</head><body><h1>{name}</h1>{msrp_line}'
            f'<ul>{"".join(card_html(*one) for one in cards)}</ul></body></html>')


def shipping_html(answers):
    """The shipping-estimate answer: {listing id: '7.68' | 'free' | 'abroad'}; ids not given are left out."""
    spans = []
    for item_id, how in answers.items():
        head = f'<span data-ship="{item_id}" data-ship-loaded hx-swap-oob="outerHTML:[data-ship=\'{item_id}\']"'
        if how == 'free':
            spans.append(f'{head} class="listing-shipping free">Free Shipping</span>')
        elif how == 'abroad':
            spans.append(f'{head} class="listing-shipping">+$14.00 Shipping<svg aria-label="Ships from GB"></svg></span>')
        else:
            spans.append(f'{head} class="listing-shipping">+${how} Shipping</span>')
    return ' '.join(spans)


# slug -> (page name, page MSRP, cards [(id, title, price, tag)]); each page shows one behaviour.
PAGES = {
    'wulfen': ('Wulfen', 67.5, [('item_w1', 'Wulfen', 32.00, 'On Sprue'), ('item_w2', 'Wulfen Bits', 1.00, ''),
                                ('item_w3', 'Wulfen', 49.88, 'On Sprue'), ('item_w4', 'Wulfen', 57.38, '')]),
    'ghostkeel': ('XV95 Ghostkeel Battlesuit', 100, [('item_g1', 'XV95 Ghostkeel Battlesuit', 76.00, 'On Sprue'),
                                                     ('item_g2', 'Ghostkeel Battlesuit with 2x Drones', 90.00, '')]),
    'steady': ('Steady', 60, [('item_s1', 'Steady', 50.00, '')]),
    'soldout': ('Soldout', 60, []),
    'partial': ('Partial', 60, [('item_p1', 'Partial Bits', 5.00, ''), ('item_p2', 'Partial only 3 models', 20.00, '')]),
    'edition': ('Edition', 100, [('item_e1', 'Edition', 55.00, '')]),
    'premium': ('Premium', 60, [('item_m1', 'Premium', 80.00, '')]),
    'gone': None,
    'noship': ('Noship', 60, [('item_n1', 'Noship', 40.00, '')]),
    'unclear': ('Unclear', 60, [('item_u1', 'Unclear', 40.00, '')]),
}
SHIPPING = {'item_w1': '7.68', 'item_w3': 'free', 'item_w4': '9.63', 'item_g1': '8.74', 'item_s1': '5.00',
            'item_e1': '8.00', 'item_m1': '9.00'}    # item_n1 is missing on purpose


def answer_for(url, pages=PAGES, shipping=SHIPPING):
    """The fake site: product pages by slug and the shipping-estimate answer."""
    if '/us/items/shipping-estimate' in url:
        ids = re.findall(r'items\[\]=([\w]+)', url)
        return 200, shipping_html({one: shipping[one] for one in ids if one in shipping}).encode(), None
    slug = url.split('?')[0].rsplit('/', 1)[-1]
    spec = pages[slug]
    if spec is None:
        return 404, b'', None
    name, msrp, cards = spec
    return 200, page_html(name, msrp, cards, product_data=slug != 'unclear').encode(), None


def wire(scraper, answer=answer_for, robots=(404, b'', None)):
    """Plug a fake http into a scraper; every site call is recorded in scraper.calls."""
    scraper.calls = []

    def fake_http(method, url, json_body=None, headers=None):
        if url.endswith('/robots.txt'):
            return robots
        scraper.calls.append(url)
        return answer(url)
    scraper.http = fake_http
    return scraper


class ParseTests(SimpleTestCase):
    """Reading cards, shipping, MSRP and the page address."""

    def test_money(self):
        """Dollar amounts come out as 2-place Decimals; no amount (or zero) gives None."""
        self.assertEqual(to_money(' $1,049.50 '), Decimal('1049.50'))
        self.assertEqual(to_money('+$7.68 Shipping'), Decimal('7.68'))
        self.assertIsNone(to_money('Free Shipping'))
        self.assertIsNone(to_money('$0.00'))

    def test_page_name_msrp_and_cards(self):
        """The page name and MSRP are read, and each card gives its id, title with condition, and item price."""
        page = parse_page(page_html('Wulfen', 67.5, PAGES['wulfen'][2]))
        self.assertEqual((page.name, page.msrp), ('Wulfen', Decimal('67.50')))
        self.assertEqual([card['id'] for card in page.cards], ['item_w1', 'item_w2', 'item_w3', 'item_w4'])
        self.assertEqual(page.cards[0]['title'], 'Wulfen On Sprue')
        self.assertEqual(page.cards[3]['title'], 'Wulfen')
        self.assertEqual(page.cards[0]['price'], Decimal('32.00'))
        self.assertEqual(page.cards[0]['ship'], None)

    def test_a_page_without_product_data_is_not_a_product_page(self):
        """No schema.org Product block: parse_page gives None."""
        self.assertIsNone(parse_page(page_html('X', cards=[('item_1', 'X', 5, '')], product_data=False)))

    def test_msrp_falls_back_to_the_page_text(self):
        """When the MSRP list item is missing, the text 'MSRP $x' is used; with neither, None."""
        html = page_html('X', msrp=None).replace('</body>', '<p>MSRP $42.00</p></body>')
        self.assertEqual(parse_page(html).msrp, Decimal('42.00'))
        self.assertIsNone(parse_page(page_html('X', msrp=None)).msrp)

    def test_cards_are_read_from_the_markup(self):
        """parse_card works on a single article."""
        from bs4 import BeautifulSoup
        article = BeautifulSoup(card_html('item_z', 'Rhino', 50.99, tag=''), 'html.parser').article
        self.assertEqual(parse_card(article)['title'], 'Rhino')
        self.assertEqual(parse_card(article)['id'], 'item_z')

    def test_shipping_answers(self):
        """A figure, free shipping and a ships-from-abroad flag are all understood."""
        found = parse_shipping(shipping_html({'item_a': '7.68', 'item_b': 'free', 'item_c': 'abroad'}))
        self.assertEqual(found['item_a'], (Decimal('7.68'), None))
        self.assertEqual(found['item_b'], (Decimal('0.00'), None))
        self.assertEqual(found['item_c'], (Decimal('14.00'), 'Ships from GB'))

    def test_the_page_address_carries_the_listing_filter(self):
        """Conditions, for sale, US sellers and cheapest first; --boxed-only drops On Sprue."""
        both = listing_query()
        self.assertIn('new_in_box', both)
        self.assertIn('on_sprue', both)
        self.assertIn('filter[domestic_only]=true', both)
        self.assertIn('sort_by=price_asc', both)
        self.assertNotIn('on_sprue', listing_query(boxed_only=True))

    def test_product_page_path_is_read_from_the_stored_link(self):
        """Only miniswap.gg /us/category/.../products/<slug> links give a key; the affiliate tag is ignored."""
        key = MiniswapScraper().key_from_url
        self.assertEqual(key(f'{SITE}{PATH}/wulfen?ref=thrifthammer'), f'{PATH}/wulfen')
        self.assertEqual(key(f'{SITE}{PATH}/Wulfen/'), f'{PATH}/wulfen')
        self.assertIsNone(key(f'{SITE}/us/item/item_abc'))
        self.assertIsNone(key('https://other.example/us/category/a/products/b'))
        self.assertIsNone(key(''))


class RuleTests(SimpleTestCase):
    """The listing rules that decide which card is the price."""

    @staticmethod
    def card(title, price, ship=None, flag=None):
        """A card dict as the scraper builds it."""
        return {'id': title, 'title': title, 'price': Decimal(str(price)), 'ship': None if ship is None else Decimal(str(ship)),
                'ship_flag': flag}

    def reason(self, title, price=50, name='Wulfen', msrp=67.5):
        """Why check_card rejects a card (None when it passes)."""
        return rules.check_card(self.card(title, price), name, Decimal(str(msrp)))

    def test_whole_kits_pass(self):
        """A plain title, with or without the condition tag, passes."""
        self.assertIsNone(self.reason('Wulfen'))
        self.assertIsNone(self.reason('Wulfen On Sprue'))
        self.assertIsNone(self.reason('Wulfen NIB sealed'))

    def test_partial_kits_and_lots_are_rejected(self):
        """Bits, one sprue, only, without, built, quantities and counts never win."""
        for title in ('Wulfen Bits', 'Wulfen sprue A', 'Wulfen only', 'Wulfen without bases', 'Wulfen built',
                      'Wulfen x3', 'Wulfen (5)', 'Wulfen squad of 3', 'Wulfen 10x', 'Wulfen 5 models'):
            self.assertIsNotNone(self.reason(title), title)

    def test_other_products_are_rejected(self):
        """Missing name words, or extra words that point to another kit, reject the card."""
        self.assertIn('does not match', self.reason('Ghostkeel'))
        self.assertIn('words not in the product name', self.reason('Wulfen Sevireth'))

    def test_price_floor(self):
        """Under 45% of the MSRP is not believed; at 46% it is."""
        self.assertIn('below the floor', self.reason('Wulfen', price=30))
        self.assertIsNone(self.reason('Wulfen', price=31))

    def test_shortlist_drops_prices_far_below_the_median_and_keeps_six(self):
        """With three or more survivors, a price under 60% of their median goes; at most six are kept, cheapest first."""
        cards = [self.card('Wulfen', price) for price in (32, 60, 61, 62)]
        self.assertEqual([c['price'] for c in rules.shortlist(cards, 'Wulfen', Decimal('67.5'))],
                         [Decimal(60), Decimal(61), Decimal(62)])
        many = [self.card('Wulfen', 40 + n) for n in range(10)]
        self.assertEqual(len(rules.shortlist(many, 'Wulfen', Decimal('67.5'))), 6)

    def test_winner_is_the_lowest_total_with_usable_shipping(self):
        """Item + shipping decides; unknown or abroad shipping is skipped."""
        cards = [self.card('a', 32, ship=9.98), self.card('b', 40, ship=0), self.card('c', 30, ship=None),
                 self.card('d', 31, ship=14, flag='Ships from GB')]
        self.assertEqual(rules.pick_winner(cards)['title'], 'b')        # 40.00 beats 41.98
        self.assertIsNone(rules.pick_winner([cards[2], cards[3]]))

    def negated(self, title, negatives, card_id=None):
        """Why check_card rejects a card for a product that has its own negative list (None when it passes)."""
        card = self.card(title, 50)
        if card_id:
            card['id'] = card_id
        return rules.check_card(card, 'Wulfen', Decimal('67.5'), negatives)

    def test_product_negative_words_match_whole_words_only(self):
        """A word on the product's own list drops a title that has it, in any case; "5" is not in "2025"."""
        self.assertIsNone(self.negated('Wulfen 5', ''))
        self.assertIn('product negative keyword: 5', self.negated('Wulfen 5', '5'))
        self.assertIsNone(self.negated('Wulfen 2025', '5'))
        self.assertIn('product negative keyword', self.negated('Wulfen On SPRUE', 'Sprue'))

    def test_quoted_phrase_and_unbalanced_quotes(self):
        """A quoted phrase is one entry; a stray quote falls back to plain words instead of crashing."""
        self.assertIn('product negative keyword: on sprue', self.negated('Wulfen On Sprue', '"on sprue"'))
        self.assertIsNone(self.negated('Wulfen', "Ma'ak"))
        self.assertIn('product negative keyword: 5', self.negated('Wulfen 5', "Ma'ak 5"))

    def test_listing_id_blocks_only_that_listing(self):
        """An id on the list blocks that listing; the match is exact (ids are case-sensitive)."""
        self.assertIn('blocked listing', self.negated('Wulfen', 'item_AbC123', card_id='item_AbC123'))
        self.assertIsNone(self.negated('Wulfen', 'item_AbC123', card_id='item_abc123'))
        self.assertIsNone(self.negated('Wulfen', 'item_AbC123', card_id='item_Other'))

    def test_shortlist_applies_the_negatives(self):
        """The shortlist drops the blocked card and keeps the rest."""
        cards = [dict(self.card('Wulfen', 40), id='item_a'), dict(self.card('Wulfen', 50), id='item_b')]
        self.assertEqual(len(rules.shortlist(cards, 'Wulfen', Decimal('67.5'))), 2)
        self.assertEqual([c['id'] for c in rules.shortlist(cards, 'Wulfen', Decimal('67.5'), 'item_a')], ['item_b'])

    def named(self, title, search_names=('Ambot Automata',), negatives=''):
        """Why check_card rejects a card on the long-named Ambot page (None when it passes)."""
        return rules.check_card(self.card(title, 40), 'Luther Pattern Excavation Automata "Ambot"', Decimal(55),
                                negatives, search_names)

    def test_search_name_is_a_second_accepted_name(self):
        """The short name is rejected without the search name and accepted with it; the page name still works."""
        self.assertIn('does not match', self.named('Ambot Automata', search_names=()))
        self.assertIsNone(self.named('Ambot Automata'))
        self.assertIsNone(self.named("Luther Pattern Excavation Automata 'Ambot' On Sprue"))
        self.assertIsNotNone(self.named('Orlock Gang'))

    def test_search_name_does_not_switch_other_rules_off(self):
        """Counts, the built-in words and the product's own negative list still reject a search-name match."""
        self.assertIn('quantity in title', self.named('Ambot Automata (2 Models)'))
        self.assertIn('negative keyword', self.named('Ambot Automata bits'))
        self.assertIn('product negative keyword', self.named('Ambot Automata On Sprue', negatives='sprue'))


class RunTests(TestCase):
    """A whole run against a fake site: rows refreshed, links kept, risky answers left alone."""

    def setUp(self):
        """One retailer, one product with a row per fake page, and no real sleeping."""
        patcher = mock.patch.object(gundam_feed.time, 'sleep')
        patcher.start()
        self.addCleanup(patcher.stop)
        self.retailer = Retailer.objects.create(name='Miniswap', slug='miniswap', website=SITE)
        self.category = Category.objects.create(name='Cat', slug='cat')
        old = {'wulfen': ('45.00', '9.00'), 'ghostkeel': ('64.63', '9.63'), 'steady': ('55.00', '5.00')}
        self.rows = {}
        for slug in PAGES:
            msrp = Decimal('67.50') if slug == 'wulfen' else Decimal('100') if slug == 'ghostkeel' else Decimal('60')
            product = Product.objects.create(name=f'Kit {slug}', slug=f'kit-{slug}', gw_sku=f'K-{slug}',
                                             category=self.category, msrp=msrp)
            price, ship = old.get(slug, ('50.00', '6.00'))
            self.rows[slug] = CurrentPrice.objects.create(
                product=product, retailer=self.retailer, price=Decimal(price), shipping_cost=Decimal(ship), in_stock=True,
                url=f'{SITE}{PATH}/{slug}?ref=thrifthammer',
                listing_title=f'{slug} old title (Miniswap, captured 2026-12-09 to 2026-12-11)')
        CurrentPrice.objects.filter(id=self.rows['steady'].id).update(listing_title='Steady (Miniswap, captured 2026-12-11)')

    def fresh(self, slug):
        """Reload one row."""
        return CurrentPrice.objects.get(id=self.rows[slug].id)

    def test_run_refreshes_total_shipping_and_title(self):
        """The winner's total, its shipping and its title are stored; the link and the affiliate tag stay."""
        result = wire(MiniswapScraper()).run()
        self.assertEqual(result.status, 'success', result.reason)
        wulfen = self.fresh('wulfen')
        self.assertEqual((wulfen.price, wulfen.shipping_cost, wulfen.in_stock), (Decimal('39.68'), Decimal('7.68'), True))
        self.assertEqual(wulfen.listing_title, f'Wulfen On Sprue (Miniswap, checked {TODAY})')
        ghost = self.fresh('ghostkeel')
        self.assertEqual((ghost.price, ghost.shipping_cost), (Decimal('84.74'), Decimal('8.74')))
        for slug in PAGES:
            self.assertEqual(self.fresh(slug).url, f'{SITE}{PATH}/{slug}?ref=thrifthammer')
            self.assertEqual(self.fresh(slug).currency, 'USD')
        self.assertEqual(ScrapeJob.objects.get().status, 'success')

    def test_row_that_already_matches_only_gets_a_new_last_seen(self):
        """Same total, shipping and title: nothing but last_seen moves (the old title and its date stay)."""
        before = self.fresh('steady')
        wire(MiniswapScraper()).run()
        after = self.fresh('steady')
        self.assertEqual((after.price, after.shipping_cost, after.listing_title),
                         (before.price, before.shipping_cost, before.listing_title))
        self.assertGreater(after.last_seen, before.last_seen)

    def test_sold_listing_keeps_the_last_price_and_goes_out_of_stock(self):
        """No believable listing left (none, or only partial kits): price and shipping stay, stock goes out."""
        wire(MiniswapScraper()).run()
        for slug in ('soldout', 'partial'):
            row = self.fresh(slug)
            self.assertEqual((row.price, row.shipping_cost, row.in_stock), (Decimal('50.00'), Decimal('6.00'), False), slug)
            self.assertTrue(row.listing_title.startswith(f'{slug} old title'))

    def test_a_sold_listing_comes_back_when_a_new_one_appears(self):
        """A row marked out of stock goes back in stock, with the new total, when the page has a believable listing."""
        CurrentPrice.objects.filter(id=self.rows['steady'].id).update(in_stock=False, price=Decimal('40.00'))
        wire(MiniswapScraper()).run()
        row = self.fresh('steady')
        self.assertEqual((row.price, row.in_stock), (Decimal('55.00'), True))

    def test_risky_pages_leave_the_row_unchanged_or_sold(self):
        """Another edition, unreadable shipping and a page without product data change nothing; a premium price counts as sold."""
        scraper = wire(MiniswapScraper())
        scraper.run()
        for slug in ('edition', 'noship', 'unclear'):
            row = self.fresh(slug)
            self.assertEqual((row.price, row.shipping_cost, row.in_stock), (Decimal('50.00'), Decimal('6.00'), True), slug)
        premium = self.fresh('premium')
        self.assertEqual((premium.price, premium.in_stock), (Decimal('50.00'), False))
        notes = '\n'.join(scraper.notes)
        for tag in ('[edition]', '[no-shipping]', '[unclear-page]', '[premium]'):
            self.assertIn(tag, notes)

    def test_removed_product_page_is_blanked_through_the_guard(self):
        """A 404 page blanks that row (price None, out of stock); no other row is blanked."""
        wire(MiniswapScraper()).run()
        gone = self.fresh('gone')
        self.assertEqual((gone.price, gone.in_stock), (None, False))
        self.assertEqual(CurrentPrice.objects.filter(price__isnull=True).count(), 1)

    def test_requests_are_one_per_page_plus_one_shipping_batch(self):
        """Ten pages and a handful of cards cost ten page requests and a single shipping request."""
        scraper = wire(MiniswapScraper())
        scraper.run()
        shipping = [url for url in scraper.calls if 'shipping-estimate' in url]
        pages = [url for url in scraper.calls if 'shipping-estimate' not in url]
        self.assertEqual((len(pages), len(shipping)), (len(PAGES), 1))
        self.assertIn('zip=66952', shipping[0])
        self.assertNotIn('item_w2', shipping[0])        # a partial kit never gets a shipping look-up
        self.assertTrue(all('on_sprue' in url for url in pages))

    def test_boxed_only_leaves_on_sprue_out_of_the_address(self):
        """--boxed-only asks Miniswap for New in Box listings only."""
        scraper = wire(MiniswapScraper(boxed_only=True))
        scraper.run(dry_run=True)
        pages = [url for url in scraper.calls if 'shipping-estimate' not in url]
        self.assertTrue(pages and all('on_sprue' not in url and 'new_in_box' in url for url in pages))

    def test_one_page_serves_every_row_that_shares_it(self):
        """Two products linked to one Miniswap page cost one request and get the same total."""
        twin = Product.objects.create(name='Twin', slug='twin', gw_sku='K-twin', category=self.category, msrp=Decimal('67.50'))
        CurrentPrice.objects.create(product=twin, retailer=self.retailer, price=Decimal('45.00'), in_stock=True,
                                    url=f'{SITE}{PATH}/wulfen?ref=thrifthammer')
        scraper = wire(MiniswapScraper())
        scraper.run()
        self.assertEqual(sum(f'{PATH}/wulfen?' in url for url in scraper.calls), 1)
        self.assertEqual(CurrentPrice.objects.get(product=twin).price, Decimal('39.68'))

    def test_manual_rows_are_never_touched(self):
        """A row with manual_url_override is left alone and costs no request."""
        CurrentPrice.objects.filter(id=self.rows['wulfen'].id).update(manual_url_override=True)
        scraper = wire(MiniswapScraper())
        scraper.run()
        self.assertEqual(self.fresh('wulfen').price, Decimal('45.00'))
        self.assertFalse(any(f'{PATH}/wulfen?' in url for url in scraper.calls))

    def test_stalest_rows_go_first_and_limit_caps_the_pages(self):
        """With a limit, the rows seen longest ago are the ones opened."""
        now = timezone.now()
        for age, slug in enumerate(('soldout', 'edition', 'noship')):
            CurrentPrice.objects.filter(id=self.rows[slug].id).update(last_seen=now - timedelta(days=10 - age))
        scraper = MiniswapScraper(limit=2)
        scraper.select_entries()
        self.assertEqual(scraper.due_handles, [f'{PATH}/soldout', f'{PATH}/edition'])
        done = MiniswapScraper(limit=2, skip={f'{PATH}/soldout'})
        done.select_entries()
        self.assertEqual(done.due_handles, [f'{PATH}/edition', f'{PATH}/noship'])

    def test_dry_run_writes_nothing(self):
        """A dry run reports changes but saves no row and no ScrapeJob."""
        result = wire(MiniswapScraper()).run(dry_run=True)
        self.assertGreaterEqual(result.updated, 3)
        self.assertEqual(self.fresh('wulfen').price, Decimal('45.00'))
        self.assertEqual(ScrapeJob.objects.count(), 0)

    def test_blocked_site_changes_nothing(self):
        """HTTP 403 on the first page stops the run and fails the job without touching any row."""
        before = {slug: self.fresh(slug).price for slug in self.rows}
        scraper = wire(MiniswapScraper(), lambda url: (403, b'', None))
        result = scraper.run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(len(scraper.calls), 1)
        for slug in self.rows:
            self.assertEqual(self.fresh(slug).price, before[slug], slug)
        self.assertIn('BLOCKED', ScrapeJob.objects.get().errors)

    def test_challenge_page_counts_as_a_block(self):
        """A 200 answer that is a bot-check page stops the run like a 403."""
        scraper = wire(MiniswapScraper(), lambda url: (200, b'<html><title>Just a moment...</title></html>', None))
        self.assertEqual(scraper.run().status, 'failed')
        self.assertEqual(len(scraper.calls), 1)

    def test_block_part_way_keeps_the_pages_already_read(self):
        """A 403 on the 3rd page saves what was read, asks for no shipping, and leaves the rest untouched."""
        def answer(url):
            return (403, b'', None) if url.split('?')[0].endswith('/steady') else answer_for(url)
        scraper = wire(MiniswapScraper(), answer)
        scraper.limit = None
        result = scraper.run()
        self.assertEqual(result.status, 'failed')
        order = [url.split('?')[0].rsplit('/', 1)[-1] for url in scraper.calls]
        self.assertEqual(order[-1], 'steady')
        self.assertFalse(any('shipping-estimate' in url for url in scraper.calls))   # no more asking after a block
        self.assertEqual(self.fresh('wulfen').price, Decimal('45.00'))               # needed shipping: waits for the next run
        job = ScrapeJob.objects.get()
        self.assertEqual(job.status, 'failed')
        self.assertIn('BLOCKED', job.errors)

    def test_block_on_the_shipping_request_keeps_pages_that_need_none(self):
        """A 403 on the shipping look-up fails the run; rows that needed shipping stay, sold pages are saved."""
        def answer(url):
            return (403, b'', None) if 'shipping-estimate' in url else answer_for(url)
        result = wire(MiniswapScraper(), answer).run()
        self.assertEqual(result.status, 'failed')
        self.assertEqual(self.fresh('wulfen').price, Decimal('45.00'))
        self.assertFalse(self.fresh('soldout').in_stock)

    def test_robots_disallow_stops_the_run(self):
        """A path robots.txt forbids is never requested."""
        robots = (200, b'User-agent: *\nDisallow: /us/category\n', None)
        scraper = wire(MiniswapScraper(), robots=robots)
        self.assertEqual(scraper.run().status, 'failed')
        self.assertEqual(scraper.calls, [])

    def test_a_cheaper_listing_without_shipping_blocks_the_update(self):
        """If a card that could beat the winner has no shipping figure, the row is left unchanged."""
        shipping = dict(SHIPPING)
        del shipping['item_w1']             # the $32 card, cheaper than the would-be winner
        scraper = wire(MiniswapScraper(), lambda url: answer_for(url, shipping=shipping))
        scraper.run()
        self.assertEqual(self.fresh('wulfen').price, Decimal('45.00'))
        self.assertIn('[no-shipping] ' + f'{PATH}/wulfen', '\n'.join(scraper.notes))

    def test_pages_are_spaced_like_the_wayland_scraper(self):
        """Miniswap waits 15-25 s between requests, wider than the Gundam feeds."""
        self.assertEqual(MiniswapScraper().delay_range, PAGE_DELAY)
        self.assertGreaterEqual(PAGE_DELAY[0], 15)
        self.assertGreater(PAGE_DELAY[0], gundam_feed.DELAY_RANGE[1])

    def test_many_unreadable_pages_in_a_row_stop_the_run(self):
        """Eight pages in a row that cannot be read mean something is wrong: nothing is changed."""
        self.assertEqual(wire(MiniswapScraper(), lambda url: (500, b'', None)).run().status, 'failed')
        self.assertEqual(self.fresh('wulfen').price, Decimal('45.00'))

    def set_negatives(self, slug, text):
        """Give one product its own Miniswap negative list."""
        Product.objects.filter(id=self.rows[slug].product_id).update(miniswap_negative_keywords=text)

    def test_blocked_listing_id_hands_the_page_to_the_next_listing(self):
        """Blocking the cheapest listing's id moves the row to the next believable one; other rows are untouched."""
        self.set_negatives('wulfen', 'item_w1')
        result = wire(MiniswapScraper()).run()
        self.assertEqual(result.status, 'success', result.reason)
        wulfen = self.fresh('wulfen')
        self.assertEqual((wulfen.price, wulfen.shipping_cost), (Decimal('49.88'), Decimal('0.00')))
        self.assertEqual(self.fresh('ghostkeel').price, Decimal('84.74'))

    def test_negative_word_drops_every_listing_with_that_word(self):
        """A word on the product's own list drops each listing whose title has it, here both On Sprue cards."""
        self.set_negatives('wulfen', 'sprue')
        wire(MiniswapScraper()).run()
        wulfen = self.fresh('wulfen')
        self.assertEqual((wulfen.price, wulfen.listing_title), (Decimal('67.01'), f'Wulfen (Miniswap, checked {TODAY})'))

    def test_negatives_of_one_product_do_not_touch_another(self):
        """A word on Wulfen's list changes nothing for the Ghostkeel page."""
        self.set_negatives('wulfen', 'sprue Ghostkeel')
        wire(MiniswapScraper()).run()
        self.assertEqual(self.fresh('ghostkeel').price, Decimal('84.74'))

    def test_rows_that_share_a_page_share_their_negative_lists(self):
        """Two products on one Miniswap page (a dual kit): either one's list applies to the page's listings."""
        twin = Product.objects.create(name='Kit twin', slug='kit-twin', gw_sku='K-twin', category=self.category,
                                      msrp=Decimal('67.50'), miniswap_negative_keywords='item_w3')
        CurrentPrice.objects.create(product=twin, retailer=self.retailer, price=Decimal('45.00'), in_stock=True,
                                    url=f'{SITE}{PATH}/wulfen?ref=thrifthammer')
        self.set_negatives('wulfen', 'item_w1')
        scraper = MiniswapScraper()
        scraper.select_entries()
        self.assertEqual(sorted(scraper.page_negatives[f'{PATH}/wulfen'].split()), ['item_w1', 'item_w3'])
        self.assertEqual(scraper.page_negatives.keys() & {f'{PATH}/steady'}, set())

    def test_search_name_lets_a_listing_under_another_name_win(self):
        """With the page's own listings blocked, a listing titled with the search name is taken; else the row sells out."""
        pages = dict(PAGES, wulfen=('Wulfen', 67.5, [('item_w9', 'Space Wolf Beasts', 40.00, '')]))
        shipping = dict(SHIPPING, item_w9='5.00')

        def answer(url):
            return answer_for(url, pages=pages, shipping=shipping)

        wire(MiniswapScraper(), answer).run()
        self.assertFalse(self.fresh('wulfen').in_stock)
        Product.objects.filter(id=self.rows['wulfen'].product_id).update(miniswap_search_name='Space Wolf Beasts')
        wire(MiniswapScraper(), answer).run()
        wulfen = self.fresh('wulfen')
        self.assertEqual((wulfen.price, wulfen.in_stock), (Decimal('45.00'), True))
        self.assertEqual(wulfen.listing_title, f'Space Wolf Beasts (Miniswap, checked {TODAY})')


class CommandTests(TestCase):
    """The command works through chunks, prints the numbers and fails when a chunk fails."""

    def setUp(self):
        """One retailer and three rows; no real sleeping."""
        for target in (gundam_feed.time, command_module.time):
            patcher = mock.patch.object(target, 'sleep')
            patcher.start()
            self.addCleanup(patcher.stop)
        retailer = Retailer.objects.create(name='Miniswap', slug='miniswap', website=SITE)
        category = Category.objects.create(name='Cat', slug='cat')
        self.rows = []
        for slug in ('steady', 'soldout', 'wulfen'):
            product = Product.objects.create(name=f'Kit {slug}', slug=f'kit-{slug}', gw_sku=f'K-{slug}', category=category,
                                             msrp=Decimal('67.50') if slug == 'wulfen' else Decimal('60'))
            self.rows.append(CurrentPrice.objects.create(
                product=product, retailer=retailer, price=Decimal('40.00'), in_stock=True,
                url=f'{SITE}{PATH}/{slug}?ref=thrifthammer'))

    def run_command(self, answer, *args):
        """Run the command with a fake site; returns (stdout text, exception or None)."""
        out = StringIO()

        def fake_http(scraper, method, url, json_body=None, headers=None):
            return (404, b'', None) if url.endswith('/robots.txt') else answer(url)
        with mock.patch.object(MiniswapScraper, 'http', fake_http):
            try:
                call_command('update_miniswap_prices', *args, stdout=out, stderr=StringIO())
            except CommandError as exc:
                return out.getvalue(), exc
        return out.getvalue(), None

    def prices(self):
        """The three row prices, in order."""
        return [CurrentPrice.objects.get(id=r.id).price for r in self.rows]

    def blocked_job(self, minutes_ago, errors='BLOCKED: https://miniswap.gg/x answered HTTP 403 (blocked)', status='failed'):
        """A finished Miniswap ScrapeJob that ended ``minutes_ago`` minutes ago."""
        finished = timezone.now() - timedelta(minutes=minutes_ago)
        return ScrapeJob.objects.create(retailer=self.rows[0].retailer, status=status, errors=errors,
                                        started_at=finished - timedelta(minutes=5), finished_at=finished)

    def test_dry_run_reports_and_writes_nothing(self):
        """The summary line shows the would-update count and every price stays."""
        text, error = self.run_command(answer_for, '--dry-run', '--limit', '2')
        self.assertIsNone(error)
        self.assertIn('would update', text)
        self.assertEqual(self.prices(), [Decimal('40.00')] * 3)

    def test_chunks_are_saved_one_after_the_other(self):
        """With --chunk 2 three rows take two chunks and all are refreshed."""
        text, error = self.run_command(answer_for, '--chunk', '2')
        self.assertIsNone(error)
        self.assertIn('finished, 2 chunk(s), 3 pages', text)
        self.assertEqual(self.prices(), [Decimal('55.00'), Decimal('40.00'), Decimal('39.68')])
        self.assertEqual(ScrapeJob.objects.count(), 2)

    def test_default_run_is_small(self):
        """Without --limit a run opens DEFAULT_LIMIT pages; --limit 0 means every page."""
        self.assertEqual(command_module.DEFAULT_LIMIT, 60)
        with mock.patch.object(command_module, 'DEFAULT_LIMIT', 1):
            _, error = self.run_command(answer_for)
        self.assertIsNone(error)
        self.assertEqual(sum(price != Decimal('40.00') for price in self.prices()), 1)

    def test_gap_option_sets_the_pace_and_is_validated(self):
        """--gap 3-6 reaches the scraper (also between chunks); nonsense or under 2 s is refused before any request."""
        seen = []
        original = MiniswapScraper.__init__

        def spy(scraper, *args, **kwargs):
            original(scraper, *args, **kwargs)
            seen.append(scraper.delay_range)
        with mock.patch.object(MiniswapScraper, '__init__', spy):
            _, error = self.run_command(answer_for, '--gap', '3-6', '--chunk', '2')
        self.assertIsNone(error)
        self.assertEqual(set(seen), {(3.0, 6.0)})
        for bad in ('1-5', '6-3', 'fast', '3'):
            calls = []
            _, error = self.run_command(lambda url: calls.append(url) or answer_for(url), '--gap', bad)
            self.assertIsNotNone(error, bad)
            self.assertEqual(calls, [], bad)
        self.assertEqual(MiniswapScraper().delay_range, PAGE_DELAY)  # no option, same slow default

    def test_blocked_site_exits_with_an_error(self):
        """A blocked site makes the command raise, so a scheduled run would show as failed."""
        _, error = self.run_command(lambda url: (403, b'', None))
        self.assertIsNotNone(error)
        self.assertIn('BLOCKED', ScrapeJob.objects.get().errors)

    def test_cooldown_skips_the_run_for_an_hour_after_a_block(self):
        """Ten minutes after a blocked run nothing is requested and nothing is written; after an hour it restarts."""
        self.blocked_job(minutes_ago=10)
        calls = []
        text, error = self.run_command(lambda url: calls.append(url) or answer_for(url))
        self.assertIsNone(error)
        self.assertEqual(calls, [])
        self.assertIn('skipping this run', text)
        self.assertEqual(self.prices(), [Decimal('40.00')] * 3)
        ScrapeJob.objects.all().delete()
        self.blocked_job(minutes_ago=61)
        _, error = self.run_command(answer_for)
        self.assertIsNone(error)
        self.assertEqual(self.prices()[0], Decimal('55.00'))

    def test_no_cooldown_option_runs_right_after_a_block(self):
        """--no-cooldown skips the wait, and a new block still stops the run at once."""
        self.blocked_job(minutes_ago=10)
        _, error = self.run_command(answer_for, '--no-cooldown')
        self.assertIsNone(error)
        self.assertEqual(self.prices()[0], Decimal('55.00'))
        self.blocked_job(minutes_ago=1)
        _, error = self.run_command(lambda url: (403, b'', None), '--no-cooldown')
        self.assertIsNotNone(error)
        self.assertEqual(self.prices()[0], Decimal('55.00'))

    def test_only_a_block_causes_a_cooldown(self):
        """A failed run for another reason, or a successful one, does not hold the next run back."""
        self.blocked_job(minutes_ago=5, errors='ABORTED: the catalogue matched only 1 of our 3 handles')
        self.blocked_job(minutes_ago=4, errors='', status='success')
        _, error = self.run_command(answer_for)
        self.assertIsNone(error)
        self.assertEqual(self.prices()[0], Decimal('55.00'))
