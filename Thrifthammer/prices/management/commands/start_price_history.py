"""
Record a first history reading for every Gundam and book price that has none.

History is otherwise written only when a price or stock status changes, so a price
that holds steady would never appear in it. Each first reading is dated when the
price was last checked (the row's last_seen), never today, and nothing is made up.
Safe to run again: a price that already has history is left alone.

    python manage.py start_price_history --dry-run
    python manage.py start_price_history
"""

from django.core.management.base import BaseCommand

from gundam.models import CurrentPrice as GundamPrice
from gundam.models import PriceHistory as GundamHistory
from prices.models import BookFormatPrice, BookFormatPriceHistory

BATCH = 500     # rows per insert, so no single statement holds the database for long

TABLES = (
    ('Gundam', GundamPrice, GundamHistory, ('product_id', 'retailer_id')),
    ('Books', BookFormatPrice, BookFormatPriceHistory, ('product_id', 'retailer_id', 'format')),
)


def first_readings(price_model, history_model, identity):
    """Unsaved history rows for the priced, available price rows that have no history yet."""
    have = set(history_model.objects.values_list(*identity))
    rows = price_model.objects.filter(price__isnull=False, not_available=False).values(
        *identity, 'price', 'in_stock', 'last_seen')
    return [
        history_model(price=row['price'], in_stock=row['in_stock'], recorded_at=row['last_seen'],
                      **{field: row[field] for field in identity})
        for row in rows.iterator()
        if tuple(row[field] for field in identity) not in have
    ]


class Command(BaseCommand):
    """Start the Gundam and book price history from the prices already on file."""

    help = 'Record a first history reading for Gundam and book prices that have none.'

    def add_arguments(self, parser):
        """Add the dry-run switch."""
        parser.add_argument('--dry-run', action='store_true', help='Count only; write nothing.')

    def handle(self, *args, **options):
        """Write (or count) the first readings, table by table."""
        dry = options['dry_run']
        for label, price_model, history_model, identity in TABLES:
            readings = first_readings(price_model, history_model, identity)
            if not dry:
                for start in range(0, len(readings), BATCH):
                    history_model.objects.bulk_create(readings[start:start + BATCH])
            verb = 'would be recorded' if dry else 'recorded'
            self.stdout.write(f'{label}: {len(readings)} first readings {verb}.')
