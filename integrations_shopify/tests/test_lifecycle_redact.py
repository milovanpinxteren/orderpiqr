"""shop/redact must erase the shop without destroying the tenant.

KidsDream.ch signed up for OrderPiqr themselves and linked the Shopify app to
that account. When the app was uninstalled, shop/redact ran a bare
connection.delete(), which took the live customer's order links and event
history with it: 4,779 products and two in-progress picks left behind with no
write-back path and nothing in the portal to say where the integration went.
"""
from django.test import TestCase

from integrations.management.commands.run_integrations_worker import Command
from integrations.models import (
    Connection, ExternalOrderLink, ProductLink, SyncOutbox, WebhookInbox,
)
from integrations_shopify.models import ShopifyShop
from integrations_shopify.services import redact_shop
from orderpiqrApp.models import Customer, Order, Product


class RedactShopTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='KidsDream')
        self.connection = Connection.objects.create(
            customer=self.customer, platform='shopify', status='disconnected',
            name='kidsdream.myshopify.com', auto_provisioned=False)
        self.shop = ShopifyShop.objects.create(
            connection=self.connection, shop_domain='kidsdream.myshopify.com',
            shop_email='daniel@example.com')
        self.product = Product.objects.create(
            customer=self.customer, code='8719326391234',
            description='Kids tee', active=True)
        ProductLink.objects.create(
            connection=self.connection, product=self.product,
            external_variant_id='111', external_product_id='222',
            match_method='barcode')
        self.queued = self.make_order('1011', 'queued', '501')
        self.in_progress = self.make_order('1012', 'in_progress', '502')
        SyncOutbox.objects.create(
            connection=self.connection, action='fulfill_order',
            order=self.in_progress)
        self.row = WebhookInbox.objects.create(
            connection=self.connection, topic='shop/redact',
            external_event_id='evt-redact',
            payload={'shop_domain': 'kidsdream.myshopify.com'})

    def make_order(self, code, status, external_id):
        order = Order.objects.create(
            customer=self.customer, order_code=code, status=status,
            queue_position=1 if status == 'queued' else None)
        ExternalOrderLink.objects.create(
            connection=self.connection, order=order,
            external_order_id=external_id, external_order_number=code)
        return order

    def test_shop_data_is_erased(self):
        redact_shop(self.connection)

        self.assertFalse(ShopifyShop.objects.exists())
        self.assertFalse(ProductLink.objects.exists())
        self.assertFalse(ExternalOrderLink.objects.exists())
        self.assertFalse(SyncOutbox.objects.exists())
        self.assertFalse(WebhookInbox.objects.exists())

    def test_a_real_tenant_survives(self):
        redact_shop(self.connection)

        self.connection.refresh_from_db()
        self.assertEqual(self.connection.status, 'disconnected')
        self.assertNotIn('kidsdream', self.connection.name)
        # The merchant's own account and catalogue are not Shopify's to erase.
        self.assertTrue(Customer.objects.filter(pk=self.customer.pk).exists())
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())
        self.assertEqual(Order.objects.count(), 2)

    def test_open_orders_are_closed_and_picks_in_progress_are_kept(self):
        redact_shop(self.connection)

        self.queued.refresh_from_db()
        self.in_progress.refresh_from_db()
        self.assertEqual(self.queued.status, 'cancelled')
        self.assertIsNone(self.queued.queue_position)
        self.assertIn('redacted', self.queued.notes)
        self.assertEqual(self.in_progress.status, 'in_progress')

    def test_auto_provisioned_connection_is_deleted(self):
        self.connection.auto_provisioned = True
        self.connection.save(update_fields=['auto_provisioned'])

        redact_shop(self.connection)

        self.assertFalse(Connection.objects.exists())
        # Even then the tenant's own rows are left to the account owner.
        self.assertTrue(Customer.objects.filter(pk=self.customer.pk).exists())

    def test_redelivery_is_a_no_op(self):
        redact_shop(self.connection)
        redact_shop(Connection.objects.get(pk=self.connection.pk))

        self.assertFalse(ShopifyShop.objects.exists())
        self.assertTrue(Connection.objects.filter(pk=self.connection.pk).exists())

    def test_worker_survives_losing_the_event_it_is_processing(self):
        """The redact deletes the inbox row being handled, so the worker must
        not try to save it afterwards."""
        worker = Command()
        worker.process_inbox_row(self.row)

        self.assertFalse(WebhookInbox.objects.filter(pk=self.row.pk).exists())
        self.assertTrue(Connection.objects.filter(pk=self.connection.pk).exists())
        self.assertFalse(ShopifyShop.objects.exists())
