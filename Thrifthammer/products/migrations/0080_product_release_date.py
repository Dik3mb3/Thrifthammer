from django.db import migrations, models


class Migration(migrations.Migration):
    """Add the release date and the "release email sent" marker to Product (both optional, nothing is backfilled)."""

    dependencies = [
        ('products', '0079_product_manual_link'),
    ]

    operations = [
        migrations.AddField(
            model_name='product',
            name='release_date',
            field=models.DateField(
                blank=True, null=True, db_index=True,
                help_text=(
                    'Date the product goes on sale. Log it when a pre-order SKU is added: '
                    'on that date send_release_alerts emails the site owner that it has '
                    'officially released. Leave blank when no real date is known.'
                ),
            ),
        ),
        migrations.AddField(
            model_name='product',
            name='release_alert_sent_on',
            field=models.DateField(
                blank=True, null=True,
                help_text=(
                    'Set by send_release_alerts once the release email has gone out, so '
                    'each product is announced once. Set it by hand for products that '
                    'were already on sale when their release date was logged.'
                ),
            ),
        ),
    ]
