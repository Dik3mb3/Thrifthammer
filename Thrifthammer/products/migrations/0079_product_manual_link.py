from django.db import migrations, models


class Migration(migrations.Migration):
    """Add the instruction-manual link fields to Product (all optional, nothing is backfilled)."""

    dependencies = [
        ('products', '0078_product_miniswap_search_name'),
    ]

    operations = [
        migrations.AddField(
            model_name='product',
            name='manual_url',
            field=models.URLField(
                blank=True, default='', max_length=500,
                help_text=(
                    'Link to an instruction manual hosted elsewhere. Link only: never copy or '
                    're-host the file. The Instruction Manual button on the product page shows '
                    'only while this is filled in and the link checker has not found it broken.'
                ),
            ),
        ),
        migrations.AddField(
            model_name='product',
            name='manual_source',
            field=models.CharField(
                blank=True, default='', max_length=20,
                choices=[
                    ('official', 'Games Workshop (official PDF)'),
                    ('buildinstructions', 'Build Instructions (fan library)'),
                    ('aggregator', 'Manual aggregator site'),
                    ('community', 'Community thread or archive'),
                ],
                help_text='Where the manual link came from.',
            ),
        ),
        migrations.AddField(
            model_name='product',
            name='manual_checked_at',
            field=models.DateTimeField(
                blank=True, null=True,
                help_text='When the check_manual_links command last got a definite answer for this link.',
            ),
        ),
        migrations.AddField(
            model_name='product',
            name='manual_fail_count',
            field=models.PositiveSmallIntegerField(
                default=0,
                help_text=(
                    'Broken-link checks in a row. At 2 the button is hidden; a working check resets it to 0. '
                    'Set it back to 0 by hand to show the button again.'
                ),
            ),
        ),
    ]
