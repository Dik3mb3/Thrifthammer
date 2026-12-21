"""
Email the site owner when pre-ordered products reach their release date.

Every pre-order SKU carries a release_date. Run this once a day: any active
product whose release date is today or just passed, and that has not been
announced yet, goes into one email to ISSUE_REPORT_EMAIL saying these products
have officially released. Each product is announced once (release_alert_sent_on).

Products whose date is older than --window-days are left alone, so logging a
date for something that has been on sale for months never sends a stale alert.

Usage:
    python manage.py send_release_alerts              # send the email
    python manage.py send_release_alerts --dry-run    # list what would go out
"""

import datetime

from django.conf import settings
from django.core.mail import send_mail
from django.core.management.base import BaseCommand
from django.utils import timezone

from products.models import Product

SITE_URL = 'https://thrifthammer.com'
DEFAULT_WINDOW_DAYS = 7


def products_due(today, window_days=DEFAULT_WINDOW_DAYS):
    """Active, not yet announced products released on or before today (within the window)."""
    return list(
        Product.objects
        .filter(
            is_active=True,
            release_date__lte=today,
            release_date__gte=today - datetime.timedelta(days=window_days),
            release_alert_sent_on__isnull=True,
        )
        .order_by('release_date', 'gw_sku')
    )


def build_message(products):
    """Plain text body: one block per product with its SKU, date and page."""
    lines = ['These products have officially released:', '']
    for product in products:
        lines.append(f'{product.name} ({product.gw_sku})')
        lines.append(f'Released {product.release_date:%d %B %Y}')
        lines.append(f'{SITE_URL}/products/{product.slug}/')
        lines.append('')
    return '\n'.join(lines)


class Command(BaseCommand):
    """Send the daily release email and mark each product as announced."""

    help = 'Email the site owner about pre-ordered products that have reached their release date.'

    def add_arguments(self, parser):
        """Options for testing and for catching up after a missed day."""
        parser.add_argument('--dry-run', action='store_true',
                            help='List the products that would be announced. Send nothing, mark nothing.')
        parser.add_argument('--window-days', type=int, default=DEFAULT_WINDOW_DAYS,
                            help='Ignore release dates older than this many days (default %(default)s).')

    def handle(self, *args, **options):
        """Find the products due, send one email, then mark them announced."""
        today = timezone.localdate()
        due = products_due(today, options['window_days'])
        if not due:
            self.stdout.write('No products reached their release date. Nothing to send.')
            return
        for product in due:
            self.stdout.write(f'{product.gw_sku}  {product.name}  released {product.release_date}')
        if options['dry_run']:
            self.stdout.write(f'[dry run] {len(due)} product(s) would be announced.')
            return
        count = len(due)
        send_mail(
            subject=f'ThriftHammer: {count} product{"s" if count != 1 else ""} officially released',
            message=build_message(due),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[settings.ISSUE_REPORT_EMAIL],
            fail_silently=False,
        )
        # Marked only after the send worked, so a failed run is retried the next day.
        Product.objects.filter(pk__in=[p.pk for p in due]).update(release_alert_sent_on=today)
        self.stdout.write(self.style.SUCCESS(f'[sent] Release alert for {count} product(s) emailed.'))
