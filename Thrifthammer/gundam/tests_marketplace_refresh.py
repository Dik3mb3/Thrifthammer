"""
Tests for the scheduled Gundam Amazon and eBay refresh commands
(update_gundam_amazon_prices, update_gundam_ebay_prices).

No network: the Amazon and eBay clients are replaced by fakes. Run with
    python manage.py test gundam.tests_marketplace_refresh --settings=thrifthammer.test_settings
"""

from datetime import timedelta
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest import mock

import requests
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone

from gundam.management.commands import update_gundam_amazon_prices as amazon_cmd
from gundam.management.commands import update_gundam_ebay_prices as ebay_cmd
from gundam.models import CurrentPrice, Product
from products.ebay_api_client import EbayAPIError
from products.models import Retailer

TAG = 'tag=thrifthammer7-20'
CAMPAIGN = '5338000000'
EPN = f'mkcid=1&mkrid=711-53200-19255-0&toolid=10001&mkevt=1&campid={CAMPAIGN}'


def amazon_url(asin):
    """An Amazon link the way our rows store it (with the affiliate tag)."""
    return f'https://www.amazon.com/dp/{asin}?{TAG}'


class GundamAmazonRefreshTests(TestCase):
    """Price and stock refresh from the Creators API; the tagged link is never written."""

    def setUp(self):
        """Four kits: two share one ASIN, one has no link, one is inactive."""
        self.amazon = Retailer.objects.create(name='Amazon', slug='amazon', website='https://www.amazon.com')
        self.rows = [self.row('HG Zaku II', 'B000000001', '20.00'), self.row('HG Zaku II Twin', 'B000000001', '20.00'),
                     self.row('MG Sazabi', 'B000000002', '60.00'), self.row('RG Nu', None, None)]
        self.inactive = self.row('Old Kit', 'B000000003', '9.00', active=False)
        old = timezone.now() - timedelta(days=30)
        CurrentPrice.objects.all().update(last_seen=old)
        self.old = old

    def row(self, name, asin, price, active=True):
        """One Gundam kit and its Amazon row."""
        product = Product.objects.create(name=name, slug=name.lower().replace(' ', '-'), is_active=active)
        return CurrentPrice.objects.create(product=product, retailer=self.amazon, url=amazon_url(asin) if asin else '',
                                           price=Decimal(price) if price else None, in_stock=bool(price))

    def run_command(self, answers, *args):
        """Run the command with a fake Creators API answering ``answers``; returns the fake's calls."""
        client = mock.Mock()
        client.get_items.side_effect = (answers if callable(answers) else lambda asins: answers)
        with mock.patch.object(amazon_cmd, 'AmazonCreatorsClient', return_value=client), \
                mock.patch.object(amazon_cmd.time, 'sleep'):
            call_command('update_gundam_amazon_prices', *args, stdout=StringIO())
        return client.get_items.call_args_list

    def fresh(self, row):
        """Reload one row."""
        return CurrentPrice.objects.get(id=row.id)

    def test_prices_refresh_and_links_keep_the_tag(self):
        """Both kits on one ASIN update; unchanged rows get a fresh last_seen; every link is byte for byte the same."""
        calls = self.run_command({'B000000001': {'price': Decimal('17.50'), 'in_stock': True},
                                  'B000000002': {'price': Decimal('60.00'), 'in_stock': True}})
        self.assertEqual(sorted(calls[0].args[0]), ['B000000001', 'B000000002'])
        self.assertEqual([self.fresh(r).price for r in self.rows[:3]], [Decimal('17.50'), Decimal('17.50'), Decimal('60.00')])
        self.assertGreater(self.fresh(self.rows[2]).last_seen, self.old)
        self.assertEqual([self.fresh(r).url for r in self.rows], [r.url for r in self.rows])
        self.assertTrue(all(TAG in self.fresh(r).url for r in self.rows[:3]))

    def test_no_price_shows_no_price_and_out_of_stock(self):
        """Amazon answering without a price: no price, out of stock (Warhammer rule); the link stays."""
        self.run_command({'B000000002': {'price': None, 'in_stock': False}})
        sazabi = self.fresh(self.rows[2])
        self.assertEqual((sazabi.price, sazabi.in_stock, sazabi.url), (None, False, self.rows[2].url))

    def test_rows_without_a_link_and_inactive_kits_are_not_asked_for(self):
        """Only active kits with an ASIN link are looked up; the others are untouched."""
        calls = self.run_command({})
        self.assertNotIn('B000000003', calls[0].args[0])
        self.assertEqual(self.fresh(self.rows[3]).url, '')
        self.assertEqual(self.fresh(self.inactive).price, Decimal('9.00'))

    def test_dry_run_writes_nothing(self):
        """A dry run reads Amazon and saves nothing."""
        self.run_command({'B000000001': {'price': Decimal('1.00'), 'in_stock': False}}, '--dry-run')
        self.assertEqual(self.fresh(self.rows[0]).price, Decimal('20.00'))
        self.assertEqual(self.fresh(self.rows[0]).last_seen, self.old)

    def test_an_api_error_fails_loudly_and_changes_nothing(self):
        """A Creators API error stops the command with an error; no row changes."""
        def broken(asins):
            raise requests.HTTPError('500 Server Error')
        with self.assertRaises(CommandError):
            self.run_command(broken)
        self.assertEqual([self.fresh(r).price for r in self.rows[:3]], [Decimal('20.00'), Decimal('20.00'), Decimal('60.00')])

    def test_one_slow_answer_is_retried_and_the_run_carries_on(self):
        """A timeout on one call is tried again; the run then completes and saves the prices."""
        answer = {'B000000001': {'price': Decimal('17.50'), 'in_stock': True}}
        tries = []

        def slow_once(asins):
            tries.append(asins)
            if len(tries) == 1:
                raise requests.ReadTimeout('Read timed out')
            return answer
        calls = self.run_command(slow_once)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.fresh(self.rows[0]).price, Decimal('17.50'))

    def test_a_call_that_keeps_timing_out_fails_loudly_and_changes_nothing(self):
        """Three timeouts in a row stop the run with an error; no row changes."""
        def always_slow(asins):
            raise requests.ConnectionError('connection dropped')
        with self.assertRaises(CommandError):
            self.run_command(always_slow)
        self.assertEqual([self.fresh(r).price for r in self.rows[:3]], [Decimal('20.00'), Decimal('20.00'), Decimal('60.00')])

    def test_more_than_ten_asins_go_out_ten_at_a_time(self):
        """The ASINs are sent in batches of 10, like the shared client does."""
        for number in range(4, 17):
            self.row(f'Extra {number}', f'B0000000{number:02d}', '5.00')
        calls = self.run_command({})
        self.assertEqual([len(call.args[0]) for call in calls], [10, 5])


class FakeEbay:
    """Stands in for EbayBrowseAPI: counts calls, can fail a search, keeps the response hooks."""

    def __init__(self, failures=None):
        self.session = SimpleNamespace(hooks={'response': []})
        self.api_calls_made = 0
        self.failures = failures or {}

    def search_items(self, query, max_results=10):
        """One search; raises the scripted error for this query, if any."""
        self.api_calls_made += 1
        if query in self.failures:
            raise self.failures[query]
        return []

    def answer_429(self):
        """Pretend eBay answered one request with "too many requests"."""
        for hook in self.session.hooks['response']:
            hook(SimpleNamespace(status_code=429))


def listing(item_id, total, pool='us'):
    """A matcher pick the way _pooled_winner returns it."""
    return {'url': f'https://www.ebay.com/itm/{item_id}', 'total_cost': Decimal(total), 'title': f'Kit {item_id}',
            'pool': pool, 'ships_from': 'US'}


@override_settings(EBAY_AFFILIATE_CAMPAIGN_ID=CAMPAIGN)
class GundamEbayRefreshTests(TestCase):
    """Same process as the Warhammer eBay job: every kit re-matched, not found empties, links carry EPN."""

    def setUp(self):
        """Four kits with eBay rows (one manually curated)."""
        self.ebay = Retailer.objects.create(name='eBay', slug='ebay', website='https://www.ebay.com')
        self.kits = [Product.objects.create(name=name, slug=f'kit-{i}') for i, name in
                     enumerate(('Alpha Kit', 'Bravo Kit', 'Charlie Kit', 'Delta Kit'))]
        self.rows = [CurrentPrice.objects.create(product=kit, retailer=self.ebay, price=Decimal('30.00'),
                                                 url=f'https://www.ebay.com/itm/9{i}?{EPN}', in_stock=True)
                     for i, kit in enumerate(self.kits)]
        self.rows[3].manual_url_override = True
        self.rows[3].save()

    def run_command(self, picks, *args, client=None):
        """Run with a fake eBay; ``picks`` maps a kit name to its pick (None = no match, a callable = side effect)."""
        client = client or FakeEbay()
        seen_terms = {}

        def pooled(cl, product, terms, us_items, abroad):
            seen_terms[product.name] = terms
            pick = picks.get(product.name)
            return pick(cl) if callable(pick) else pick
        out = StringIO()
        with mock.patch.object(ebay_cmd, 'EbayBrowseAPI', return_value=client), \
                mock.patch.object(ebay_cmd, '_search_outside_us', side_effect=lambda cl, q: cl.search_items(q) or []), \
                mock.patch.object(ebay_cmd, '_pooled_winner', side_effect=pooled), \
                mock.patch.object(ebay_cmd.time, 'sleep'):
            call_command('update_gundam_ebay_prices', *args, stdout=out)
        return out.getvalue(), seen_terms

    def state(self, i):
        """(price, url, in_stock, not_available) of row i."""
        row = CurrentPrice.objects.get(id=self.rows[i].id)
        return row.price, row.url, row.in_stock, row.not_available

    def test_found_kits_get_the_price_and_a_tagged_link(self):
        """A pick is stored with item + shipping as the price and our EPN parameters on the link."""
        self.run_command({'Alpha Kit': listing('111', '24.99'), 'Bravo Kit': listing('222', '41.50', 'worldwide'),
                          'Charlie Kit': listing('333', '9.99')})
        self.assertEqual(self.state(0), (Decimal('24.99'), f'https://www.ebay.com/itm/111?{EPN}', True, False))
        self.assertEqual(self.state(1)[1], f'https://www.ebay.com/itm/222?{EPN}')
        for i in range(3):
            self.assertTrue(self.state(i)[1].endswith(EPN))

    def test_not_found_empties_the_row_like_warhammer(self):
        """No match: no price, no link, not available, so an ended listing never stays on the site."""
        self.run_command({'Alpha Kit': None, 'Bravo Kit': listing('222', '41.50'), 'Charlie Kit': None})
        self.assertEqual(self.state(0), (None, '', False, True))
        self.assertEqual(self.state(1)[0], Decimal('41.50'))

    def test_a_manual_override_row_is_never_touched(self):
        """manual_url_override rows are skipped, as in the Warhammer job."""
        out, seen = self.run_command({'Delta Kit': listing('444', '1.00')})
        self.assertNotIn('Delta Kit', seen)
        self.assertEqual(self.state(3), (Decimal('30.00'), f'https://www.ebay.com/itm/93?{EPN}', True, False))
        self.assertIn('Manual override    : 1', out)

    @override_settings(EBAY_AFFILIATE_CAMPAIGN_ID='')
    def test_without_the_campaign_id_a_real_run_refuses(self):
        """No campaign id: a real run stops before contacting eBay, so no untagged link is ever written."""
        client = FakeEbay()
        with self.assertRaises(CommandError):
            self.run_command({'Alpha Kit': listing('111', '24.99')}, client=client)
        self.assertEqual(client.api_calls_made, 0)
        self.assertEqual(self.state(0)[1], f'https://www.ebay.com/itm/90?{EPN}')

    def test_dry_run_writes_nothing(self):
        """A dry run searches and saves nothing."""
        self.run_command({'Alpha Kit': None, 'Bravo Kit': listing('222', '1.00')}, '--dry-run')
        self.assertEqual([self.state(i)[0] for i in range(4)], [Decimal('30.00')] * 4)

    def test_quota_error_stops_the_run_and_keeps_the_rest(self):
        """eBay "too many requests" on a search: stop, error exit; earlier kits saved, that one and later unchanged."""
        client = FakeEbay({'Bravo Kit': EbayAPIError('eBay API error for "Bravo Kit": Too many requests. (HTTP 429)')})
        with self.assertRaises(CommandError):
            self.run_command({'Alpha Kit': listing('111', '24.99'), 'Charlie Kit': None}, client=client)
        self.assertEqual(self.state(0)[0], Decimal('24.99'))
        self.assertEqual([self.state(i)[0] for i in (1, 2)], [Decimal('30.00'), Decimal('30.00')])

    def test_quota_during_a_shipping_look_up_never_empties_a_row(self):
        """A 429 inside the matcher (shipping look-up) makes "no match" meaningless: the row stays as it was."""
        def quota_then_nothing(client):
            client.answer_429()
            return None
        with self.assertRaises(CommandError):
            self.run_command({'Alpha Kit': quota_then_nothing})
        self.assertEqual(self.state(0), (Decimal('30.00'), f'https://www.ebay.com/itm/90?{EPN}', True, False))

    def test_another_error_leaves_one_row_and_carries_on(self):
        """A non-quota error that happens to mention 401 (a kit number) skips that kit only."""
        client = FakeEbay({'Alpha Kit': EbayAPIError('eBay API error for "BB401 Alpha Kit": Internal error (HTTP 500)')})
        out, _ = self.run_command({'Bravo Kit': listing('222', '41.50')}, client=client)
        self.assertEqual(self.state(0)[0], Decimal('30.00'))
        self.assertEqual(self.state(1)[0], Decimal('41.50'))
        self.assertIn('Errors             : 1', out)

    def test_the_call_budget_stops_cleanly(self):
        """--max-calls stops before the budget is passed; no error exit; kits not reached keep their rows."""
        out, seen = self.run_command({'Alpha Kit': listing('111', '24.99'), 'Bravo Kit': listing('222', '1.00')},
                                     '--max-calls', '9')
        self.assertEqual(list(seen), ['Alpha Kit'])
        self.assertEqual(self.state(1)[0], Decimal('30.00'))
        self.assertIn('Not reached', out)

    def test_a_shard_covers_one_slice(self):
        """--shard 1/2 checks only kits whose id is even (id % 2 == 0)."""
        _, seen = self.run_command({}, '--shard', '1/2')
        expected = {kit.name for kit in self.kits if kit.id % 2 == 0 and kit.name != 'Delta Kit'}
        self.assertEqual(set(seen), expected)

    def test_sibling_words_come_from_the_whole_catalogue(self):
        """A kit is compared with same-number siblings in other series: Nemo (Unicorn Ver.) must say Unicorn."""
        Product.objects.create(name='HGUC MSA-003 Nemo', slug='nemo', batch_tag='zeta-gundam')
        unicorn = Product.objects.create(name='HGUC MSA-003 Nemo (Unicorn Ver.)', slug='nemo-u', batch_tag='gundam-unicorn')
        CurrentPrice.objects.create(product=unicorn, retailer=self.ebay, price=Decimal('25.00'), url='', in_stock=False)
        _, seen = self.run_command({}, '--batch-tag', 'gundam-unicorn', '--dry-run')
        self.assertIn('unicorn', seen['HGUC MSA-003 Nemo (Unicorn Ver.)']['required'])
