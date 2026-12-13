from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('products', '0077_product_miniswap_negative_keywords'),
    ]

    operations = [
        migrations.AddField(
            model_name='product',
            name='miniswap_search_name',
            field=models.CharField(
                blank=True, default='', max_length=200,
                help_text=(
                    'A second name Miniswap sellers use for this product, e.g. "Ambot Automata" for the '
                    'Luther Pattern Excavation Automata. A listing may match this name OR the Miniswap '
                    'page name (it does not replace it). Quantity, negative keyword and price rules still apply.'
                ),
            ),
        ),
    ]
