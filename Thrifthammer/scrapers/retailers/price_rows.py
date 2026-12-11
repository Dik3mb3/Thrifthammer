"""
Shared piece for the store scrapers built on gundam_feed.GundamFeedScraper that refresh
rows of the main prices.CurrentPrice table (Warpfire Minis, Wayland Games).

The base class was written for the separate Gundam price table. This mixin points it at
prices.CurrentPrice instead and adds one hook, ``_vet``, where a scraper can refuse a price
that is not believable for a row.
"""

from django.utils import timezone

from prices.models import CurrentPrice


class PriceRowsMixin:
    """Make a GundamFeedScraper read and save prices.CurrentPrice rows."""

    def select_entries(self):
        """Our rows for this retailer that have a link and an active product (read only)."""
        return (
            CurrentPrice.objects
            .filter(retailer__slug=self.retailer_slug, product__is_active=True)
            .exclude(url='')
            .select_related('product')
            .order_by('id')
        )

    def _vet(self, entry, item):
        """The item, or None (reported by the scraper) when it is not believable for this row. Default: believe it."""
        return item

    def _plan_and_apply(self, by_key, catalogue, extra, guard, result, dry_run):
        """Compare every row with the store and save (or, in a dry run, only count) the changes."""
        unchanged = []
        for key, rows in by_key.items():
            found = catalogue.get(key) or extra.get(key)
            for entry in rows:
                self._compare_row(entry, self._vet(entry, found), guard, result, unchanged, dry_run)
        result.unchanged = len(unchanged)
        if not dry_run:
            # One save per row (not QuerySet.update): saving fires the price signals the site's caches rely on.
            for entry in CurrentPrice.objects.filter(id__in=unchanged):
                entry.last_seen = timezone.now()
                entry.save(update_fields=['last_seen'])
