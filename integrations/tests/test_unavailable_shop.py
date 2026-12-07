"""A shop that is gone should stop being polled.

Connection 134 in production was an auto-provisioned Shopify development store
that somebody deleted on 2026-09-28. Deleting a dev store does not reliably
deliver app/uninstalled, so the connection stayed 'active' and the worker
polled it every cycle for ten weeks, filing an identical ERROR traceback each
time — `GraphQL HTTP 402: {"errors":"Unavailable Shop"}`. Real failures had to
be read out from under it.

Paused rather than disconnected, deliberately: disconnecting cancels the
merchant's queued orders, which is how a tenant gets orphaned. A frozen shop
that pays up re-activates itself on the next embedded-app load.
"""
from unittest.mock import patch

from django.test import TestCase

from integrations.management.commands.run_integrations_worker import Command
from integrations.models import Connection
from integrations_shopify.client import ShopifyAPIError
from integrations_shopify.connector import ShopifyConnector
from integrations_shopify.models import ShopifyShop
from orderpiqrApp.models import Customer


class ShopUnavailableClassificationTests(TestCase):
    """Which failures mean 'gone' and which mean 'try again later'."""

    def setUp(self):
        self.customer = Customer.objects.create(name='Gone Shop Co')
        self.connection = Connection.objects.create(
            customer=self.customer, platform='shopify', status='active')
        self.shop = ShopifyShop.objects.create(
            connection=self.connection, shop_domain='8atekn-sf.myshopify.com')
        self.connector = ShopifyConnector(self.connection)

    def test_the_production_error_is_recognised(self):
        exc = ShopifyAPIError(
            'GraphQL HTTP 402: {"errors":"Unavailable Shop"}', status_code=402)

        self.assertTrue(self.connector.shop_unavailable(exc))

    def test_a_locked_or_missing_shop_is_recognised(self):
        for status in (402, 404, 423):
            exc = ShopifyAPIError(f'GraphQL HTTP {status}: nope',
                                  status_code=status)
            self.assertTrue(self.connector.shop_unavailable(exc), status)

    def test_the_body_alone_is_enough(self):
        """Seen returned without the status code to go with it."""
        self.assertTrue(self.connector.shop_unavailable(
            ShopifyAPIError('GraphQL errors: Unavailable Shop')))

    def test_a_transient_failure_is_not_a_gone_shop(self):
        """The important half: a bad minute must keep being retried, or one
        blip would pause a paying merchant's shop."""
        for exc in (ShopifyAPIError('GraphQL HTTP 500: boom', status_code=500),
                    ShopifyAPIError('GraphQL HTTP 503: nope', status_code=503),
                    ShopifyAPIError('GraphQL errors: [{"message": "throttled"}]'),
                    TimeoutError('read timeout'),
                    Exception('something else')):
            self.assertFalse(self.connector.shop_unavailable(exc), exc)

    def test_a_woocommerce_connector_never_claims_a_shop_is_gone(self):
        """The hook defaults off: only a platform that knows what its own
        status codes mean may answer True."""
        woo = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active')
        self.assertFalse(
            woo.get_connector().shop_unavailable(
                ShopifyAPIError('whatever', status_code=402)))


class WorkerPausesAnUnavailableShopTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Gone Shop Co')
        self.connection = Connection.objects.create(
            customer=self.customer, platform='shopify', status='active')
        ShopifyShop.objects.create(
            connection=self.connection, shop_domain='8atekn-sf.myshopify.com')
        self.command = Command()
        self.command._last_poll = {}

    def poll_raising(self, exc):
        with patch.object(ShopifyConnector, 'refresh_auth'), \
                patch.object(ShopifyConnector, 'poll', side_effect=exc):
            self.command.run_due_polls()
        self.connection.refresh_from_db()

    def test_an_unavailable_shop_is_paused_with_its_reason(self):
        self.poll_raising(ShopifyAPIError(
            'GraphQL HTTP 402: {"errors":"Unavailable Shop"}', status_code=402))

        self.assertEqual(self.connection.status, 'paused')
        self.assertIn('402', self.connection.paused_reason)

    def test_it_is_then_polled_no_further(self):
        """The whole point: one warning, not a traceback every cycle."""
        self.poll_raising(ShopifyAPIError('GraphQL HTTP 402: gone',
                                          status_code=402))
        self.command._last_poll = {}

        with patch.object(ShopifyConnector, 'refresh_auth'), \
                patch.object(ShopifyConnector, 'poll') as poll:
            self.command.run_due_polls()

        poll.assert_not_called()

    def test_a_transient_failure_leaves_the_connection_active(self):
        self.poll_raising(ShopifyAPIError('GraphQL HTTP 503: blip',
                                          status_code=503))

        self.assertEqual(self.connection.status, 'active')
        self.assertEqual(self.connection.paused_reason, '')

    def test_queued_orders_are_never_cancelled_by_this(self):
        """Pausing must not do what disconnecting does. A frozen shop may come
        back, and its merchant's queue has to still be there."""
        from orderpiqrApp.models import Order
        order = Order.objects.create(
            customer=self.customer, order_code='ORD-GONE', status='queued')

        self.poll_raising(ShopifyAPIError('GraphQL HTTP 402: gone',
                                          status_code=402))

        order.refresh_from_db()
        self.assertEqual(order.status, 'queued')
