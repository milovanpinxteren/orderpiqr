"""Order intake for products that carry no code at all.

33 of Fatma atelierr's 40 open order lines sit on a ``woocommerce-<id>`` code
that OrderPiqr invented, because an abaya has no barcode and no SKU. Refusing
those orders is not an option — the shop sells them — so intake stays
permissive and the invented code is labelled for what it is.
"""
from django.test import TestCase

from integrations.canonical import ExternalLine, ExternalOrder
from integrations.models import Connection, ProductLink
from integrations.services import intake
from integrations.services.intake import code_is_placeholder
from orderpiqrApp.models import Customer, Product


def order(order_id, variant_id='941', identifiers=None, title='Abaya',
          quantity=1):
    return ExternalOrder(
        external_order_id=order_id, order_number=order_id,
        lines=[ExternalLine(external_variant_id=variant_id,
                            external_product_id='p1', quantity=quantity,
                            title=title, identifiers=identifiers or {})])


class PlaceholderCodeTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Fatma atelierr')
        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active',
            config={'identifier_chain': ['barcode', 'sku']})

    def test_order_line_without_identifiers_is_imported(self):
        imported, created = intake.import_external_order(
            self.connection, order('2593'))

        self.assertTrue(created)
        product = imported.lines.get().product
        self.assertEqual(product.code, 'woocommerce-941')
        self.assertEqual(product.description, 'Abaya')
        self.assertTrue(code_is_placeholder(product))

    def test_the_link_records_that_the_code_was_invented(self):
        intake.import_external_order(self.connection, order('2593'))

        link = ProductLink.objects.get(connection=self.connection,
                                       external_variant_id='941')
        self.assertEqual(link.match_method, 'placeholder')

    def test_a_second_order_for_the_same_variant_reuses_the_product(self):
        first, _ = intake.import_external_order(self.connection, order('2593'))
        second, _ = intake.import_external_order(self.connection, order('2594'))

        self.assertEqual(Product.objects.filter(customer=self.customer).count(), 1)
        self.assertEqual(first.lines.get().product,
                         second.lines.get().product)

    def test_a_coded_line_is_not_a_placeholder(self):
        imported, _ = intake.import_external_order(
            self.connection,
            order('2595', identifiers={'barcode': '8719326391234'}))

        product = imported.lines.get().product
        self.assertEqual(product.code, '8719326391234')
        self.assertFalse(code_is_placeholder(product))
        self.assertEqual(
            ProductLink.objects.get(connection=self.connection,
                                    external_variant_id='941').match_method,
            'auto_created')

    def test_skip_policy_still_drops_unknown_lines(self):
        self.connection.config = {'identifier_chain': ['barcode', 'sku'],
                                  'unknown_product_policy': 'skip'}
        self.connection.save(update_fields=['config'])

        imported, created = intake.import_external_order(
            self.connection, order('2596'))

        self.assertIsNone(imported)
        self.assertFalse(created)
        self.assertFalse(Product.objects.filter(customer=self.customer).exists())

    def test_hold_policy_still_raises(self):
        self.connection.config = {'identifier_chain': ['barcode', 'sku'],
                                  'unknown_product_policy': 'hold'}
        self.connection.save(update_fields=['config'])

        with self.assertRaises(intake.UnresolvedLinesError):
            intake.import_external_order(self.connection, order('2597'))

    def test_an_invented_code_is_clipped_to_the_column(self):
        """``platform-`` + the variant id can outgrow Product.code; the whole
        import used to die on the DB rejecting one row (House of Beers)."""
        imported, _ = intake.import_external_order(
            self.connection, order('2598', variant_id='9' * 250))

        self.assertEqual(len(imported.lines.get().product.code), 255)
