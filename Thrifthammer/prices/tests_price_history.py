"""Tests that price history is kept for Warhammer, book and Gundam prices."""

from datetime import timedelta
from decimal import Decimal as D
from io import StringIO

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from gundam.models import CurrentPrice as GundamPrice
from gundam.models import PriceHistory as GundamHistory
from gundam.models import Product as GundamProduct
from prices.models import BookFormatPrice, BookFormatPriceHistory, CurrentPrice, PriceHistory
from products.models import Category, Product, Retailer
from products.tests import _TEST_STORAGES


class RecorderChecks:
    """The same checks for each price table; subclasses say which table and row."""

    history = None      # history model
    row_model = None    # price model

    def row_fields(self):
        """Fields that identify one price row."""
        raise NotImplementedError

    def setUp(self):
        """One shop for every table."""
        self.shop = Retailer.objects.create(name='Shop', slug='shop', website='https://shop.example')

    def make(self, **extra):
        """Save a new price row."""
        values = {**self.row_fields(), 'price': D('30.00'), 'in_stock': True, **extra}
        return self.row_model.objects.create(**values)

    def readings(self):
        """(price, in stock) of every reading, oldest first."""
        return list(self.history.objects.order_by('id').values_list('price', 'in_stock'))

    def test_new_price_is_recorded(self):
        """A new row with a price starts its history."""
        self.make()
        self.assertEqual(self.readings(), [(D('30.00'), True)])

    def test_price_and_stock_changes_are_recorded(self):
        """One reading per change of price or stock status."""
        row = self.make()
        row.price = D('25.00')
        row.save()
        row.in_stock = False
        row.save(update_fields=['in_stock', 'last_seen'])
        self.assertEqual(self.readings(), [(D('30.00'), True), (D('25.00'), True), (D('25.00'), False)])

    def test_unchanged_save_adds_nothing(self):
        """Saving the same price and stock again records nothing."""
        self.make().save()
        self.assertEqual(len(self.readings()), 1)

    def test_blank_price_adds_nothing(self):
        """There is nothing to chart without a price, but the price coming back is recorded."""
        row = self.make()
        row.price = None
        row.save()
        self.assertEqual(len(self.readings()), 1)
        row.price = D('30.00')
        row.save()
        self.assertEqual(len(self.readings()), 2)

    def test_first_reading_is_dated_when_the_price_was_checked(self):
        """The start command records what is on file, dated at last_seen, once."""
        seen = timezone.now() - timedelta(days=40)
        row = self.make()
        self.history.objects.all().delete()
        self.row_model.objects.filter(pk=row.pk).update(last_seen=seen)

        call_command('start_price_history', '--dry-run', stdout=StringIO())
        self.assertEqual(self.history.objects.count(), 0)
        call_command('start_price_history', stdout=StringIO())
        call_command('start_price_history', stdout=StringIO())

        reading = self.history.objects.get()
        self.assertEqual((reading.price, reading.recorded_at), (D('30.00'), seen))

    def test_start_command_skips_rows_without_a_real_price(self):
        """A blank or not-available row gets no first reading."""
        row = self.make()
        self.history.objects.all().delete()
        for change in ({'price': None}, {'price': D('30.00'), 'not_available': True}):
            self.row_model.objects.filter(pk=row.pk).update(**change)
            call_command('start_price_history', stdout=StringIO())
            self.assertEqual(self.history.objects.count(), 0)


@override_settings(STORAGES=_TEST_STORAGES)
class GundamPriceHistoryTests(RecorderChecks, TestCase):
    """Gundam prices keep a history."""

    history = GundamHistory
    row_model = GundamPrice

    def row_fields(self):
        """A kit at the shop."""
        kit, _ = GundamProduct.objects.get_or_create(name='Kit', defaults={'slug': 'kit'})
        return {'product': kit, 'retailer': self.shop}


class WarhammerRows(TestCase):
    """A miniature or book product to price."""

    def product(self):
        """One product in one category."""
        category, _ = Category.objects.get_or_create(name='40K', slug='warhammer-40000')
        product, _ = Product.objects.get_or_create(
            slug='thing', defaults={'name': 'Thing', 'category': category, 'gw_sku': 'T-1'})
        return product


@override_settings(STORAGES=_TEST_STORAGES)
class BookPriceHistoryTests(RecorderChecks, WarhammerRows):
    """Book prices keep a history per format."""

    history = BookFormatPriceHistory
    row_model = BookFormatPrice

    def row_fields(self):
        """A paperback at the shop."""
        return {'product': self.product(), 'retailer': self.shop, 'format': BookFormatPrice.FORMAT_SOFTBACK}

    def test_formats_are_kept_apart(self):
        """Two formats of one book have separate histories."""
        self.make()
        self.make(format=BookFormatPrice.FORMAT_HARDBACK, price=D('45.00'))
        self.assertEqual(
            sorted(BookFormatPriceHistory.objects.values_list('format', 'price')),
            [('hardback', D('45.00')), ('softback', D('30.00'))])


@override_settings(STORAGES=_TEST_STORAGES)
class MiniaturePriceHistoryTests(WarhammerRows):
    """The existing Warhammer history behaves as before."""

    def test_changes_are_recorded_once_each(self):
        """Create, price change and a repeat save give two readings."""
        shop = Retailer.objects.create(name='Shop', slug='shop', website='https://shop.example')
        row = CurrentPrice.objects.create(product=self.product(), retailer=shop, price=D('30.00'))
        row.price = D('28.00')
        row.save()
        row.save()
        self.assertEqual(
            list(PriceHistory.objects.order_by('id').values_list('price', flat=True)), [D('30.00'), D('28.00')])
