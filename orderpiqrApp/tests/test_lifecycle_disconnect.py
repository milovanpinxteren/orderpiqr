"""Disconnecting from the portal must empty the queue it filled.

Every other path that closes a connection — the plugin's own disconnect, a
re-pair, a Shopify uninstall — cancels the orders it imported. The portal
button did not, which is how NELA COLLECTIVE still had 18 orders waiting in
their picking queue a month after disconnecting on 11-09.
"""
from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from django.utils.translation import activate

from integrations.models import Connection, ExternalOrderLink
from integrations_woocommerce.models import WooCommerceStore
from orderpiqrApp.models import Customer, Order, UserProfile


class PortalDisconnectTests(TestCase):
    def setUp(self):
        activate('en')
        self.customer = Customer.objects.create(name='House of Tests')
        admin_group, _ = Group.objects.get_or_create(name='companyadmin')
        self.admin = User.objects.create_user(username='boss', password='secret123')
        self.admin.groups.add(admin_group)
        UserProfile.objects.create(user=self.admin, customer=self.customer)
        self.client.login(username='boss', password='secret123')

        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active',
            name='Test Store')
        WooCommerceStore.objects.create(
            connection=self.connection, store_url='https://shop.example.com')

    def make_order(self, code, status, external_id):
        order = Order.objects.create(
            customer=self.customer, order_code=code, status=status,
            queue_position=1 if status == 'queued' else None)
        ExternalOrderLink.objects.create(
            connection=self.connection, order=order,
            external_order_id=external_id, external_order_number=code)
        return order

    def disconnect(self):
        return self.client.post(reverse('manage_integration_disconnect',
                                        args=[self.connection.pk]))

    def test_open_orders_are_cancelled(self):
        queued = self.make_order('1001', 'queued', '1')
        draft = self.make_order('1002', 'draft', '2')
        in_progress = self.make_order('1003', 'in_progress', '3')

        self.disconnect()

        self.connection.refresh_from_db()
        self.assertEqual(self.connection.status, 'disconnected')
        for order in (queued, draft, in_progress):
            order.refresh_from_db()
        self.assertEqual(queued.status, 'cancelled')
        self.assertEqual(draft.status, 'cancelled')
        self.assertIsNone(queued.queue_position)
        self.assertIn('disconnected in portal', queued.notes)
        # Work a picker already started is never thrown away.
        self.assertEqual(in_progress.status, 'in_progress')

    def test_merchant_is_told_how_many_orders_were_cancelled(self):
        self.make_order('1001', 'queued', '1')
        self.make_order('1002', 'queued', '2')

        response = self.disconnect()

        message = str(list(response.wsgi_request._messages)[0])
        self.assertIn('2 orders', message)

    def test_another_customers_orders_are_untouched(self):
        other_customer = Customer.objects.create(name='Other company')
        other_connection = Connection.objects.create(
            customer=other_customer, platform='woocommerce', status='active')
        theirs = Order.objects.create(
            customer=other_customer, order_code='2001', status='queued',
            queue_position=1)
        ExternalOrderLink.objects.create(
            connection=other_connection, order=theirs, external_order_id='9')

        self.disconnect()

        theirs.refresh_from_db()
        self.assertEqual(theirs.status, 'queued')

    def test_disconnecting_twice_does_not_recancel(self):
        self.disconnect()
        order = self.make_order('1001', 'queued', '1')

        self.disconnect()

        # Already disconnected: nothing left to close, and an order that
        # arrived some other way is not swept up by a second click.
        order.refresh_from_db()
        self.assertEqual(order.status, 'queued')
