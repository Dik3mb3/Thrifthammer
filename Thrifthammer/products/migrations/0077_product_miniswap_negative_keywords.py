from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('products', '0076_product_market_price'),
    ]

    operations = [
        migrations.AddField(
            model_name='product',
            name='miniswap_negative_keywords',
            field=models.CharField(
                blank=True, default='', max_length=400,
                help_text=(
                    'Space-separated words that rule out a Miniswap listing for THIS product only '
                    '(a separate list from the eBay one; matched as whole words, any case, against '
                    'the listing title). Put a phrase in double quotes. A listing id such as '
                    'item_AbC123 blocks that one listing. e.g. "5" drops "5 Orlock Gang On Sprue" '
                    'when the real kit has ten models.'
                ),
            ),
        ),
    ]
