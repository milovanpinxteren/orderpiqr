"""The 0005 backfill reclassifies links whose product code OrderPiqr invented.

Until the permissive-intake fix, a variant with no SKU and no barcode was
auto-created with a code built from the platform variant id and recorded as
'auto_created' — indistinguishable from a product created off a real EAN. So
code_is_placeholder() would keep calling every already-imported unscannable
product scannable, which is exactly the state Fatma's 26 order-created products
are in. These tests pin the criterion: an invented code and nothing else.
"""
from importlib import import_module

from django.apps import apps
from django.test import TestCase

from integrations.models import Connection, ProductLink
from orderpiqrApp.models import Customer, Product

migration = import_module(
    'integrations.migrations.0005_backfill_placeholder_match_method')


class PlaceholderBackfillCriterionTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Backfill Co')
        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active',
            config={'identifier_chain': ['barcode', 'sku']})

    def link(self, variant_id, identifier_value, connection=None, code=None,
             **kwargs):
        product = Product.objects.create(
            customer=self.customer, code=code or identifier_value,
            description=f'Product {variant_id}')
        return ProductLink.objects.create(
            connection=connection or self.connection, product=product,
            external_variant_id=variant_id,
            identifier_value=identifier_value,
            match_method=kwargs.pop('match_method', 'auto_created'),
            **kwargs)

    def run_backfill(self):
        migration.mark_placeholders(apps, None)

    def test_invented_code_is_reclassified(self):
        link = self.link('8821', 'woocommerce-8821')

        self.run_backfill()

        link.refresh_from_db()
        self.assertEqual(link.match_method, 'placeholder')

    def test_real_identifier_is_left_alone(self):
        link = self.link('8822', '8712345678906')

        self.run_backfill()

        link.refresh_from_db()
        self.assertEqual(link.match_method, 'auto_created')

    def test_merchant_sku_sharing_the_prefix_is_left_alone(self):
        """A SKU may well start with the platform name; it cannot also equal
        the merchant's own variant id."""
        link = self.link('8823', 'woocommerce-abaya-black-M')

        self.run_backfill()

        link.refresh_from_db()
        self.assertEqual(link.match_method, 'auto_created')

    def test_locked_manual_override_is_left_alone(self):
        link = self.link('8824', 'woocommerce-8824', locked=True)

        self.run_backfill()

        link.refresh_from_db()
        self.assertEqual(link.match_method, 'auto_created')

    def test_unresolved_row_is_left_alone(self):
        link = ProductLink.objects.create(
            connection=self.connection, product=None,
            external_variant_id='8825', identifier_value='woocommerce-8825',
            match_method='auto_created')

        self.run_backfill()

        link.refresh_from_db()
        self.assertEqual(link.match_method, 'auto_created')

    def test_each_connection_uses_its_own_platform_name(self):
        """Shopify has been minting these through sync as well, so the
        criterion has to be built per connection, not per string constant."""
        shopify = Connection.objects.create(
            customer=self.customer, platform='shopify', status='active',
            config={'identifier_chain': ['barcode', 'sku']})
        shopify_link = self.link('99', 'shopify-99', connection=shopify)
        woo_lookalike = self.link('99', 'shopify-99', code='woo-own-code')

        self.run_backfill()

        shopify_link.refresh_from_db()
        woo_lookalike.refresh_from_db()
        self.assertEqual(shopify_link.match_method, 'placeholder')
        # Same string, wrong platform for this connection: not invented here.
        self.assertEqual(woo_lookalike.match_method, 'auto_created')

    def test_reverse_restores_auto_created(self):
        link = self.link('8826', 'woocommerce-8826')

        self.run_backfill()
        migration.unmark_placeholders(apps, None)

        link.refresh_from_db()
        self.assertEqual(link.match_method, 'auto_created')
