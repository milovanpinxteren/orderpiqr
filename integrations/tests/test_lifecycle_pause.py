"""Pausing an integration has to actually hold incoming orders.

The portal promised "Incoming orders are on hold until you resume it", but
only polling stopped: webhook-delivered orders kept landing in the inbox and
the worker kept importing them straight into the picking queue. Dropping the
deliveries instead would be worse — WooCommerce does not redeliver a delivery
we answered with 200 — so a paused connection keeps its rows pending and
resuming replays them.
"""
from unittest.mock import patch

from django.test import TestCase

from integrations.management.commands.run_integrations_worker import Command
from integrations.models import Connection, WebhookInbox
from orderpiqrApp.models import Customer, Order, Product

WOO_ORDER_PAYLOAD = {
    'id': 1, 'number': '7898', 'status': 'processing',
    'line_items': [{'product_id': 93, 'quantity': 2, 'sku': 'WS-1'}],
}


class PausedInboxTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Example Company')
        Product.objects.create(customer=self.customer, code='WS-1',
                               description='Woo Single', active=True)
        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='paused')
        self.row = WebhookInbox.objects.create(
            connection=self.connection, topic='order.created',
            external_event_id='evt-1', payload=WOO_ORDER_PAYLOAD)

    def test_order_row_is_not_claimed_while_paused(self):
        self.assertEqual(Command().claim_inbox_rows(), [])
        self.row.refresh_from_db()
        # Pending, not skipped: the order is held, not thrown away.
        self.assertEqual(self.row.status, 'pending')

    def test_catalog_row_is_not_claimed_while_paused(self):
        self.row.topic = 'product.updated'
        self.row.save(update_fields=['topic'])
        self.assertEqual(Command().claim_inbox_rows(), [])

    def test_needs_mapping_row_is_not_retried_while_paused(self):
        from django.utils import timezone
        from datetime import timedelta
        WebhookInbox.objects.filter(pk=self.row.pk).update(
            status='needs_mapping',
            processed_at=timezone.now() - timedelta(hours=2))
        self.assertEqual(Command().claim_inbox_rows(), [])

    def test_lifecycle_row_is_claimed_while_paused(self):
        """An uninstall or a GDPR erasure cannot wait for a resume that may
        never come."""
        shopify = Connection.objects.create(
            customer=self.customer, platform='shopify', status='paused')
        row = WebhookInbox.objects.create(
            connection=shopify, topic='app/uninstalled',
            external_event_id='evt-uninstall', payload={})

        claimed = Command().claim_inbox_rows()

        self.assertEqual([r.pk for r in claimed], [row.pk])

    def test_active_connection_is_still_claimed(self):
        self.connection.status = 'active'
        self.connection.save(update_fields=['status'])

        claimed = Command().claim_inbox_rows()

        self.assertEqual([r.pk for r in claimed], [self.row.pk])

    def test_row_claimed_just_before_the_pause_is_handed_back(self):
        with patch('integrations.services.intake.import_external_order') as import_order:
            Command().process_inbox_row(self.row)

        self.row.refresh_from_db()
        self.assertEqual(self.row.status, 'pending')
        import_order.assert_not_called()
        self.assertFalse(Order.objects.exists())

    def test_resuming_replays_the_held_order(self):
        self.assertEqual(Command().claim_inbox_rows(), [])
        self.assertFalse(Order.objects.exists())

        self.connection.status = 'active'
        self.connection.save(update_fields=['status'])
        worker = Command()
        for row in worker.claim_inbox_rows():
            worker.process_inbox_row(row)

        self.row.refresh_from_db()
        self.assertEqual(self.row.status, 'processed')
        self.assertEqual(Order.objects.count(), 1)
