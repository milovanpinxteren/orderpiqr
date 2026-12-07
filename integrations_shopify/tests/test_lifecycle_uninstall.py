"""app/uninstalled, which had no test at all.

Three separate mutations of the handler survived the whole suite: not
cancelling the merchant's open orders, leaving the connection active, and
never clearing the access tokens. Each is a distinct and real consequence:

- An active connection keeps polling and keeps importing orders for a shop
  that has removed the app. That is the ghost-ingest fault we fixed once
  already on the WooCommerce side.
- Orders left queued are orders a picker can still claim and pick for a store
  we can no longer report fulfilment back to.
- Tokens we keep after uninstall are credentials to a shop that has revoked
  our access: no longer usable, and no longer ours to hold.

uninstall is also the first half of the erasure flow — shop/redact arrives 48h
or more later — so these effects are what the merchant lives with in between.
"""
from django.test import TestCase
from django.utils import timezone

from integrations.management.commands.run_integrations_worker import Command
from integrations.models import Connection, ExternalOrderLink, WebhookInbox
from integrations_shopify.models import ShopifyShop
from orderpiqrApp.models import Customer, Order


class AppUninstalledTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Leaving Shop BV')
        self.connection = Connection.objects.create(
            customer=self.customer, platform='shopify', status='active',
            name='leaving.myshopify.com')
        self.shop = ShopifyShop.objects.create(
            connection=self.connection, shop_domain='leaving.myshopify.com',
            scopes='read_orders,write_fulfillments')
        self.shop.access_token = 'shpat_live_access'
        self.shop.refresh_token = 'shprt_live_refresh'
        self.shop.save(update_fields=['encrypted_access_token',
                                      'encrypted_refresh_token'])

        self.queued = self.make_order('2001', 'queued', '900')
        self.draft = self.make_order('2002', 'draft', '901')
        self.in_progress = self.make_order('2003', 'in_progress', '902')
        self.completed = self.make_order('2004', 'completed', '903')

    def make_order(self, code, status, external_id):
        order = Order.objects.create(
            customer=self.customer, order_code=code, status=status,
            queue_position=1 if status == 'queued' else None)
        ExternalOrderLink.objects.create(
            connection=self.connection, order=order,
            external_order_id=external_id, external_order_number=code)
        return order

    def uninstall(self):
        """Deliver app/uninstalled the way production does: an inbox row the
        worker hands to the connector."""
        row = WebhookInbox.objects.create(
            connection=self.connection, topic='app/uninstalled',
            external_event_id='evt-uninstall',
            payload={'domain': 'leaving.myshopify.com'})
        Command().process_inbox_row(row)
        row.refresh_from_db()
        return row

    def test_the_event_is_processed(self):
        row = self.uninstall()

        self.assertEqual(row.status, 'processed')
        self.assertEqual(row.error, '')

    def test_the_connection_is_disconnected(self):
        """Otherwise the worker keeps polling a shop that removed the app and
        keeps turning its orders into picklists."""
        self.uninstall()

        self.connection.refresh_from_db()
        self.assertEqual(self.connection.status, 'disconnected')

    def test_the_access_tokens_are_cleared(self):
        self.uninstall()

        self.shop.refresh_from_db()
        self.assertEqual(self.shop.access_token, '')
        self.assertEqual(self.shop.refresh_token, '')
        self.assertEqual(self.shop.encrypted_access_token, '')
        self.assertEqual(self.shop.encrypted_refresh_token, '')

    def test_the_uninstall_is_timestamped(self):
        """provision_shop reads uninstalled_at to decide a reinstall is a
        reactivation rather than a fresh install."""
        before = timezone.now()

        self.uninstall()

        self.shop.refresh_from_db()
        self.assertIsNotNone(self.shop.uninstalled_at)
        self.assertGreaterEqual(self.shop.uninstalled_at, before)

    def test_orders_waiting_in_the_queue_are_cancelled(self):
        self.uninstall()

        self.queued.refresh_from_db()
        self.draft.refresh_from_db()
        self.assertEqual(self.queued.status, 'cancelled')
        self.assertEqual(self.draft.status, 'cancelled')
        self.assertIsNone(self.queued.queue_position)
        self.assertIn('uninstalled', self.queued.notes)

    def test_a_pick_already_underway_is_left_alone(self):
        """A picker holding the phone mid-list is not interrupted by the
        merchant uninstalling, and a completed pick is history."""
        self.uninstall()

        self.in_progress.refresh_from_db()
        self.completed.refresh_from_db()
        self.assertEqual(self.in_progress.status, 'in_progress')
        self.assertEqual(self.completed.status, 'completed')

    def test_another_customers_orders_are_untouched(self):
        other_customer = Customer.objects.create(name='Staying Shop BV')
        other_connection = Connection.objects.create(
            customer=other_customer, platform='shopify', status='active')
        other_order = Order.objects.create(
            customer=other_customer, order_code='3001', status='queued',
            queue_position=1)
        ExternalOrderLink.objects.create(
            connection=other_connection, order=other_order,
            external_order_id='950', external_order_number='3001')

        self.uninstall()

        other_order.refresh_from_db()
        other_connection.refresh_from_db()
        self.assertEqual(other_order.status, 'queued')
        self.assertEqual(other_connection.status, 'active')

    def test_a_redelivered_uninstall_is_harmless(self):
        """Shopify redelivers, and the connection is disconnected by then —
        the receiver lets lifecycle topics through precisely for this."""
        self.uninstall()

        row = WebhookInbox.objects.create(
            connection=self.connection, topic='app/uninstalled',
            external_event_id='evt-uninstall-2', payload={})
        Command().process_inbox_row(row)
        row.refresh_from_db()

        self.assertEqual(row.status, 'processed')
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.status, 'disconnected')
        self.assertEqual(Order.objects.filter(status='cancelled').count(), 2)

    def test_the_tenant_and_its_catalogue_survive(self):
        """Uninstall is not erasure; shop/redact is, 48h later."""
        self.uninstall()

        self.assertTrue(Customer.objects.filter(pk=self.customer.pk).exists())
        self.assertTrue(Connection.objects.filter(pk=self.connection.pk).exists())
        self.assertTrue(ShopifyShop.objects.filter(pk=self.shop.pk).exists())
