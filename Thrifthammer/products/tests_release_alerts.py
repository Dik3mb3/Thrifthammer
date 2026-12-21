"""Tests for the release date email (send_release_alerts)."""

import datetime
from io import StringIO

from django.conf import settings
from django.core import mail
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from products.models import Category, Product

TODAY = datetime.date(2026, 12, 21)


def make_product(sku, name, release_date, **extra):
    """Create an active product with the given release date."""
    category, _ = Category.objects.get_or_create(name='Test Games', defaults={'slug': 'test-games'})
    return Product.objects.create(
        name=name, slug=name.lower().replace(' ', '-'), gw_sku=sku, category=category,
        release_date=release_date, **extra,
    )


class SendReleaseAlertsTests(TestCase):
    """One email lists the products released, and each product is announced once."""

    def run_command(self, *args):
        """Run the command as if today were TODAY; return what it printed."""
        out = StringIO()
        original = timezone.localdate
        timezone.localdate = lambda *a, **k: TODAY
        try:
            call_command('send_release_alerts', *args, stdout=out)
        finally:
            timezone.localdate = original
        return out.getvalue()

    def test_released_today_is_emailed_to_the_owner_and_marked(self):
        """A product released today goes out in one email and is marked as announced."""
        product = make_product('T-001', 'Alpha Kit', TODAY)
        self.run_command()
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, [settings.ISSUE_REPORT_EMAIL])
        self.assertIn('officially released', message.body)
        self.assertIn('Alpha Kit (T-001)', message.body)
        self.assertIn('https://thrifthammer.com/products/alpha-kit/', message.body)
        product.refresh_from_db()
        self.assertEqual(product.release_alert_sent_on, TODAY)

    def test_several_products_share_one_email(self):
        """Everything released goes in a single email, oldest release date first."""
        make_product('T-002', 'Beta Kit', TODAY)
        make_product('T-003', 'Gamma Kit', TODAY - datetime.timedelta(days=1))
        self.run_command()
        self.assertEqual(len(mail.outbox), 1)
        body = mail.outbox[0].body
        self.assertLess(body.index('Gamma Kit'), body.index('Beta Kit'))
        self.assertIn('2 products', mail.outbox[0].subject)

    def test_future_release_is_not_emailed(self):
        """A product that is still a pre-order stays quiet."""
        make_product('T-004', 'Delta Kit', TODAY + datetime.timedelta(days=1))
        self.run_command()
        self.assertEqual(len(mail.outbox), 0)

    def test_announced_once_only(self):
        """A second run the same day sends nothing."""
        make_product('T-005', 'Epsilon Kit', TODAY)
        self.run_command()
        self.run_command()
        self.assertEqual(len(mail.outbox), 1)

    def test_old_release_dates_are_ignored(self):
        """Logging a date for something long on sale never sends a stale alert."""
        make_product('T-006', 'Zeta Kit', TODAY - datetime.timedelta(days=30))
        self.run_command()
        self.assertEqual(len(mail.outbox), 0)

    def test_missed_day_is_caught_up(self):
        """A release from two days ago, never announced, still goes out."""
        make_product('T-007', 'Eta Kit', TODAY - datetime.timedelta(days=2))
        self.run_command()
        self.assertEqual(len(mail.outbox), 1)

    def test_hand_marked_products_are_skipped(self):
        """A product marked as announced by hand (already on sale when logged) stays quiet."""
        make_product('T-008', 'Theta Kit', TODAY, release_alert_sent_on=TODAY)
        self.run_command()
        self.assertEqual(len(mail.outbox), 0)

    def test_inactive_and_undated_products_are_skipped(self):
        """Hidden products and products with no release date never trigger an email."""
        make_product('T-009', 'Iota Kit', TODAY, is_active=False)
        make_product('T-010', 'Kappa Kit', None)
        self.run_command()
        self.assertEqual(len(mail.outbox), 0)

    def test_dry_run_sends_and_marks_nothing(self):
        """--dry-run lists the product but leaves the email and the marker alone."""
        product = make_product('T-011', 'Lambda Kit', TODAY)
        printed = self.run_command('--dry-run')
        self.assertIn('Lambda Kit', printed)
        self.assertEqual(len(mail.outbox), 0)
        product.refresh_from_db()
        self.assertIsNone(product.release_alert_sent_on)

    def test_failed_send_is_retried(self):
        """If the email fails the product is not marked, so tomorrow's run tries again."""
        product = make_product('T-012', 'Mu Kit', TODAY)
        original = mail.send_mail

        def boom(*args, **kwargs):
            raise OSError('smtp down')

        from products.management.commands import send_release_alerts
        send_release_alerts.send_mail = boom
        try:
            with self.assertRaises(OSError):
                self.run_command()
        finally:
            send_release_alerts.send_mail = original
        product.refresh_from_db()
        self.assertIsNone(product.release_alert_sent_on)
