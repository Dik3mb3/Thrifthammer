"""
Check that the Instruction Manual links on product pages still work.

Each product with a manual_url is asked, politely and one at a time, whether
its link still answers (see products/manual_links.py for the rules: pacing,
robots.txt, stop at the first block, Reddit never fetched, headers only).

  * A working link resets manual_fail_count to 0.
  * A definitely broken link adds 1; at 2 in a row the button is hidden.
  * A blocked or skipped link changes nothing.

Products checked within --min-hours are left alone, so a link has to fail on
two runs at least that far apart before its button disappears.

Usage:
    python manage.py check_manual_links --dry-run
    python manage.py check_manual_links --faction space-marines
    python manage.py check_manual_links --limit 50 --gap 8

Not added to the Procfile. The user (2026-12-18) wants every link checked once a
month, on the 15th, in one run: that is a Railway cron service (schedule
"0 2 15 * *", start command "python manage.py check_manual_links"). With a
monthly run a link has to fail on two months in a row before its button hides.
"""

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db.models import F
from django.utils import timezone

from products.manual_links import BLOCKED, BROKEN, DEFAULT_GAP, OK, SKIPPED, LinkChecker
from products.models import MANUAL_FAIL_LIMIT, Product


class Command(BaseCommand):
    """Check manual links and update each product's failure count."""

    help = 'Check the Instruction Manual links and hide the ones that stay broken.'

    def add_arguments(self, parser):
        """Register the command options."""
        parser.add_argument('--faction', help='Only products in this faction (slug).')
        parser.add_argument('--category', help='Only products in this category (slug).')
        parser.add_argument('--limit', type=int, default=0, help='Check at most this many links.')
        parser.add_argument('--gap', type=float, default=DEFAULT_GAP,
                            help='Seconds between two requests to the same site (default %(default)s).')
        parser.add_argument('--min-hours', type=float, default=20.0,
                            help='Skip links checked more recently than this (default %(default)s).')
        parser.add_argument('--dry-run', action='store_true', help='Check but do not save anything.')

    def handle(self, *args, **options):
        """Check every due link and print a summary."""
        products = list(self._due_products(options))
        self.stdout.write(f'{len(products)} link(s) to check' + (' (dry run)' if options['dry_run'] else ''))
        checker = LinkChecker(gap=options['gap'])
        tally = {OK: 0, BROKEN: 0, BLOCKED: 0, SKIPPED: 0}
        newly_hidden = 0
        for product in products:
            result = checker.check(product.manual_url)
            tally[result.status] += 1
            hidden = self._record(product, result, options['dry_run'])
            newly_hidden += hidden
            self.stdout.write(f'  [{result.status}] {product.slug}: {result.detail}'
                              + (' -> button hidden' if hidden else ''))
        self._summary(tally, newly_hidden, checker)

    def _due_products(self, options):
        """Return products with a link that has not been checked within --min-hours."""
        qs = Product.objects.exclude(manual_url='').order_by(F('manual_checked_at').asc(nulls_first=True), 'id')
        if options['faction']:
            qs = qs.filter(faction__slug=options['faction'])
        if options['category']:
            qs = qs.filter(category__slug=options['category'])
        cutoff = timezone.now() - timedelta(hours=options['min_hours'])
        due = [p for p in qs if p.manual_checked_at is None or p.manual_checked_at <= cutoff]
        return due[:options['limit']] if options['limit'] else due

    def _record(self, product, result, dry_run):
        """Save the result on the product; return True when this check just hid the button."""
        if result.status not in (OK, BROKEN):
            return False
        was_visible = product.show_manual_button
        product.manual_fail_count = 0 if result.status == OK else product.manual_fail_count + 1
        product.manual_checked_at = timezone.now()
        if not dry_run:
            # save() (not update()) so the product page cache is cleared by the signal.
            product.save(update_fields=['manual_fail_count', 'manual_checked_at', 'updated_at'])
        return was_visible and product.manual_fail_count >= MANUAL_FAIL_LIMIT

    def _summary(self, tally, newly_hidden, checker):
        """Print the totals and the sites that blocked the run."""
        self.stdout.write(
            f'Done: {tally[OK]} working, {tally[BROKEN]} broken, '
            f'{tally[BLOCKED]} blocked, {tally[SKIPPED]} skipped; {newly_hidden} button(s) newly hidden.'
        )
        if checker.blocked_sites:
            self.stdout.write(self.style.WARNING(
                'Blocked, not retried: ' + ', '.join(sorted(checker.blocked_sites))
            ))
