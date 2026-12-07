"""Merging two products must not drop their platform mapping.

`merge_products` repoints order lines, picks and inventory logs, and the
comment above the `external_links` line says those links "would otherwise
cascade away with the source product". Nothing asserted it: the line could be
deleted and the whole suite stayed green.

What it costs when it breaks is quiet. A merchant dedupes two rows of the same
article; the Shopify/WooCommerce variant mapping dies with the source product;
the next order for that variant resolves to nothing and auto-creates a fresh
product — on an invented placeholder code, for a catalogue with no barcodes —
so the duplicate they just cleaned up is back, and any manual mapping work
they did is gone.
"""
from django.test import TestCase

from integrations.models import Connection, ProductLink
from orderpiqrApp.models import Customer, Product
from orderpiqrApp.utils.products import merge_products


class MergeKeepsPlatformLinksTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Atelier')
        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active',
            config={'identifier_chain': ['barcode', 'sku']})
        self.target = Product.objects.create(
            customer=self.customer, code='ABAYA-BLACK-M', description='Abaya black M')
        self.source = Product.objects.create(
            customer=self.customer, code='woocommerce-8821', description='Abaya black M dup')

    def link_for(self, product, variant_id='8821'):
        return ProductLink.objects.create(
            connection=self.connection, product=product,
            external_variant_id=variant_id, identifier_value=product.code,
            match_method='placeholder', title='Abaya black M')

    def test_the_source_variant_mapping_survives_and_points_at_the_target(self):
        link = self.link_for(self.source)

        merge_products(self.target, self.source)

        link.refresh_from_db()
        self.assertEqual(link.product_id, self.target.pk)

    def test_no_mapping_is_lost_in_the_merge(self):
        self.link_for(self.source, variant_id='8821')
        self.link_for(self.target, variant_id='8822')

        merge_products(self.target, self.source)

        self.assertEqual(ProductLink.objects.count(), 2)
        self.assertEqual(
            set(ProductLink.objects.values_list('product_id', flat=True)),
            {self.target.pk})

    def test_the_merged_away_code_still_resolves_to_the_target(self):
        """Belt and braces: the mapping survives *and* the old code scans, so
        a label printed before the merge still works."""
        self.link_for(self.source)

        merge_products(self.target, self.source)

        self.assertIn('woocommerce-8821',
                      self.target.barcodes.values_list('code', flat=True))
