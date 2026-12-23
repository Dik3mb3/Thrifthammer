"""
The one rule for price history, shared by every price table.

A reading is added when a price row is created with a price, or when its price or
stock status changes. Each history table has its own model; the price rows they
watch are saved by scrapers, commands and the admin alike.
"""


def record_price_change(history_model, row, identity_fields):
    """
    Add a history reading for a price row that is about to be saved.

    ``identity_fields`` are the columns that say what was priced, copied from the row
    onto the reading (for example product_id and retailer_id). Call from pre_save,
    while the database still holds the old values. A row with no price is skipped:
    there is nothing to chart.
    """
    if row.price is None:
        return
    if row.pk:
        old = type(row).objects.filter(pk=row.pk).values('price', 'in_stock').first()
        if old and old['price'] == row.price and old['in_stock'] == row.in_stock:
            return
    identity = {field: getattr(row, field) for field in identity_fields}
    history_model.objects.create(price=row.price, in_stock=row.in_stock, **identity)
