"""
Price history for Gundam.

Every save of a gundam.CurrentPrice passes through here, so each scraper and
command is covered without changes of its own. QuerySet.update() skips signals:
the Gundam jobs use it only to stamp last_seen on rows whose price did not change.
"""

from django.db.models.signals import pre_save
from django.dispatch import receiver

from prices.history import record_price_change

from .models import CurrentPrice, PriceHistory


@receiver(pre_save, sender=CurrentPrice)
def track_gundam_price_history(sender, instance, **kwargs):
    """Record a reading when a Gundam price or its stock status changes."""
    record_price_change(PriceHistory, instance, ('product_id', 'retailer_id'))
