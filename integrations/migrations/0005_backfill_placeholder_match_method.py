from django.db import migrations


def _invented_code(platform, external_variant_id):
    """The code intake.py invents for a variant carrying no identifier."""
    return f"{platform}-{external_variant_id}"[:255]


def mark_placeholders(apps, schema_editor):
    """Reclassify links whose product code OrderPiqr invented.

    Until the permissive-intake fix, a variant with no SKU and no barcode was
    auto-created with a code built from the platform variant id and recorded as
    'auto_created' — indistinguishable from a product created off a real EAN.
    code_is_placeholder() reads match_method, so without this the distinction
    only exists for links made from now on and every merchant already running
    (Woo through the order-intake fallback, Shopify through sync as well) keeps
    unscannable codes presented as if a picker could scan them.

    The test is exact equality with the string intake would have built, not a
    prefix match: a merchant SKU can start with 'woocommerce-' but cannot also
    equal that merchant's own variant id. Locked links are manual overrides and
    are left alone.
    """
    ProductLink = apps.get_model('integrations', 'ProductLink')
    links = (ProductLink.objects
             .filter(match_method='auto_created', locked=False)
             .exclude(product=None)
             .select_related('connection'))

    stale = []
    for link in links.iterator(chunk_size=1000):
        invented = _invented_code(link.connection.platform, link.external_variant_id)
        if link.identifier_value == invented:
            link.match_method = 'placeholder'
            stale.append(link)
        if len(stale) >= 1000:
            ProductLink.objects.bulk_update(stale, ['match_method'])
            stale = []
    if stale:
        ProductLink.objects.bulk_update(stale, ['match_method'])


def unmark_placeholders(apps, schema_editor):
    ProductLink = apps.get_model('integrations', 'ProductLink')
    ProductLink.objects.filter(match_method='placeholder').update(
        match_method='auto_created')


class Migration(migrations.Migration):

    dependencies = [
        ('integrations', '0004_alter_productlink_match_method'),
    ]

    operations = [
        migrations.RunPython(mark_placeholders, unmark_placeholders),
    ]
