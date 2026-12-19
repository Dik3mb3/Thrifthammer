"""
Email the owner when a store's scheduled price refresh was blocked, failed or did not finish.

Usage:
    python manage.py check_price_run firestorm-games              # runs of the last 30 hours
    python manage.py check_price_run firestorm-games --hours 48

It only reads the database (the store is never contacted). On trouble it sends one email to
ISSUE_REPORT_EMAIL and exits with an error, so the scheduled GitHub run also shows as failed.
Trouble means: no run at all, a run that did not end in success, or fewer than 9 in 10 of our
rows refreshed.
"""

from datetime import timedelta

from django.conf import settings
from django.core.mail import send_mail
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from prices.models import CurrentPrice
from scrapers.models import ScrapeJob

MIN_REFRESHED = 0.9


def find_problems(slug, since):
    """A list of sentences saying what went wrong with this store's refresh since ``since``."""
    jobs = ScrapeJob.objects.filter(retailer__slug=slug, started_at__gte=since).order_by('started_at')
    if not jobs:
        return ['No run started at all.']
    problems = []
    for job in jobs:
        if job.status != 'success':
            lines = [line for line in (job.errors or '').splitlines()
                     if 'block' in line.lower() or 'ABORTED' in line or 'NOT APPLIED' in line]
            problems.append(f'Run {job.pk} ended as "{job.status}". ' + ' '.join(lines[:3]))
    rows = CurrentPrice.objects.filter(retailer__slug=slug, product__is_active=True).exclude(url='')
    total, fresh = rows.count(), rows.filter(last_seen__gte=since).count()
    if fresh < total * MIN_REFRESHED:
        problems.append(f'Only {fresh} of {total} products were refreshed.')
    return problems


class Command(BaseCommand):
    """Check the latest refresh of one store and email the owner about problems."""

    help = 'Email the owner when a store price refresh was blocked, failed or did not finish.'

    def add_arguments(self, parser):
        """The retailer slug and how far back to look."""
        parser.add_argument('retailer', help='Retailer slug, e.g. firestorm-games.')
        parser.add_argument('--hours', type=int, default=30, help='How far back to look (default 30).')

    def handle(self, *args, **options):
        """Report success, or email the problems and exit with an error."""
        slug = options['retailer']
        problems = find_problems(slug, timezone.now() - timedelta(hours=options['hours']))
        if not problems:
            self.stdout.write(f'{slug}: the latest refresh completed.')
            return
        body = '\n'.join(problems) + (
            '\n\nIf it says blocked: the shop may be throttling us. Read more slowly by setting '
            'FIRESTORM_PAGE_DELAY (seconds between pages) on the firestorm-prices Railway service.\n'
        )
        send_mail(
            subject=f'ThriftHammer: {slug} price update needs attention',
            message=body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[settings.ISSUE_REPORT_EMAIL],
            fail_silently=False,
        )
        raise CommandError(f'{slug}: ' + ' '.join(problems))
