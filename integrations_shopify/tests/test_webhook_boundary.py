"""The Shopify webhook receiver, which had no test of any kind.

A mutation audit replaced its entire HMAC gate with `if False:` — accepting
every forged delivery — and the whole suite still passed. This endpoint is
where `app/uninstalled`, `shop/redact`, `customers/redact` and
`customers/data_request` arrive, and `shop/redact` now reaches `redact_shop()`,
which erases the shop record and tokens, drops every link, and cancels the
merchant's queued orders. It is the most destructive path in the system and
nothing held it in place.

Shaped after integrations_woocommerce/tests/test_webhooks.py, which caught the
equivalent Woo mutations immediately.
"""
import base64
import hashlib
import hmac
import json

from django.test import TestCase, TransactionTestCase, override_settings

from integrations.models import Connection, WebhookInbox
from integrations_shopify.models import ShopifyShop
from orderpiqrApp.models import Customer

API_SECRET = 'shpss_' + 'd' * 32
API_KEY = 'test-api-key'

# Topics that must still land for a connection we have already disconnected:
# shop/redact arrives 48h+ after app/uninstalled, and app/uninstalled itself
# gets redelivered. Dropping these would strand a merchant's data forever.
LIFECYCLE = ['app/uninstalled', 'shop/redact', 'customers/redact',
             'customers/data_request']


UNSIGNED = object()  # distinct from '', which is itself a case worth testing


class DeliveryMixin:
    def setUp(self):
        self.customer = Customer.objects.create(name='Shop Owner BV')
        self.connection = Connection.objects.create(
            customer=self.customer, platform='shopify', status='active')
        self.shop = ShopifyShop.objects.create(
            connection=self.connection, shop_domain='boundary.myshopify.com')

    def sign(self, body, secret=API_SECRET):
        return base64.b64encode(
            hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()

    def deliver(self, payload=None, topic='orders/create',
                domain='boundary.myshopify.com', event_id='evt-1',
                signature=UNSIGNED, omit_signature=False,
                path='/shopify/webhooks'):
        body = json.dumps(payload if payload is not None else {'id': 4711}).encode()
        headers = {
            'X-Shopify-Topic': topic,
            'X-Shopify-Shop-Domain': domain,
            'X-Shopify-Webhook-Id': event_id,
        }
        if not omit_signature:
            headers['X-Shopify-Hmac-Sha256'] = (
                self.sign(body) if signature is UNSIGNED else signature)
        return self.client.post(path, body, content_type='application/json',
                                headers=headers)


@override_settings(SHOPIFY_API_SECRET=API_SECRET, SHOPIFY_API_KEY=API_KEY)
class ShopifyWebhookBoundaryTests(DeliveryMixin, TestCase):

    # ---- authenticity -----------------------------------------------------

    def test_a_correctly_signed_delivery_is_stored(self):
        response = self.deliver()

        self.assertEqual(response.status_code, 200)
        row = WebhookInbox.objects.get()
        self.assertEqual(row.connection, self.connection)
        self.assertEqual(row.topic, 'orders/create')
        self.assertEqual(row.external_event_id, 'evt-1')
        self.assertEqual(row.status, 'pending')
        self.assertEqual(row.payload, {'id': 4711})

    def test_a_forged_signature_is_rejected(self):
        """The mutation that started this file: anyone knowing a shop domain
        could otherwise POST a shop/redact and erase the merchant's data."""
        response = self.deliver(signature=self.sign(b'{}', secret='w' * 32))

        self.assertEqual(response.status_code, 401)
        self.assertFalse(WebhookInbox.objects.exists())

    def test_a_missing_signature_header_is_rejected(self):
        response = self.deliver(omit_signature=True)

        self.assertEqual(response.status_code, 401)
        self.assertFalse(WebhookInbox.objects.exists())

    def test_an_empty_signature_header_is_rejected(self):
        response = self.deliver(signature='')

        self.assertEqual(response.status_code, 401)
        self.assertFalse(WebhookInbox.objects.exists())

    def test_a_signature_over_a_different_body_is_rejected(self):
        """Signed with our real secret, but for another payload — a replayed
        header against swapped content."""
        response = self.deliver(signature=self.sign(b'{"id": 9999}'))

        self.assertEqual(response.status_code, 401)
        self.assertFalse(WebhookInbox.objects.exists())

    def test_a_forged_redact_never_reaches_the_erasure_path(self):
        """The consequence spelled out: the shop and its links must survive a
        delivery we cannot authenticate."""
        response = self.deliver(topic='shop/redact', signature='not-a-real-hmac')

        self.assertEqual(response.status_code, 401)
        self.assertTrue(ShopifyShop.objects.filter(pk=self.shop.pk).exists())
        self.assertTrue(Connection.objects.filter(pk=self.connection.pk).exists())
        self.assertFalse(WebhookInbox.objects.exists())

    # ---- routing and idempotency ------------------------------------------

    def test_both_the_slashed_and_unslashed_paths_accept_posts(self):
        """Shopify delivers without a trailing slash and APPEND_SLASH cannot
        redirect a POST."""
        for index, path in enumerate(('/shopify/webhooks', '/shopify/webhooks/')):
            response = self.deliver(path=path, event_id=f'evt-path-{index}')
            self.assertEqual(response.status_code, 200, path)
        self.assertEqual(WebhookInbox.objects.count(), 2)

    def test_an_unknown_shop_is_acknowledged_without_a_row(self):
        """A GDPR webhook can arrive after the shop record is already gone;
        erroring would make Shopify retry forever."""
        response = self.deliver(domain='never-heard-of.myshopify.com')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(WebhookInbox.objects.exists())

    def test_a_malformed_body_still_verifies_and_stores_an_empty_payload(self):
        body = b'not json at all'
        response = self.client.post(
            '/shopify/webhooks', body, content_type='application/json',
            headers={'X-Shopify-Topic': 'orders/create',
                     'X-Shopify-Shop-Domain': 'boundary.myshopify.com',
                     'X-Shopify-Webhook-Id': 'evt-bad-json',
                     'X-Shopify-Hmac-Sha256': self.sign(body)})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(WebhookInbox.objects.get().payload, {})

    # ---- the disconnected asymmetry ---------------------------------------

    def test_an_ordinary_topic_for_a_disconnected_shop_is_dropped(self):
        self.connection.status = 'disconnected'
        self.connection.save(update_fields=['status'])

        response = self.deliver(topic='orders/create')

        self.assertEqual(response.status_code, 200)
        self.assertFalse(WebhookInbox.objects.exists())

    def test_every_lifecycle_topic_for_a_disconnected_shop_still_lands(self):
        """Load-bearing asymmetry: shop/redact arrives 48h+ after uninstall,
        by which time the connection is disconnected. Dropping it would leave
        us holding data Shopify has told us to erase."""
        self.connection.status = 'disconnected'
        self.connection.save(update_fields=['status'])

        for topic in LIFECYCLE:
            response = self.deliver(topic=topic, event_id=f'evt-{topic}')
            self.assertEqual(response.status_code, 200, topic)

        self.assertEqual(
            set(WebhookInbox.objects.values_list('topic', flat=True)),
            set(LIFECYCLE))

    def test_a_paused_shop_still_ingests(self):
        """Pause is held in the worker, not at the receiver — dropping here
        would lose the order outright, since we answer 200 and Shopify never
        redelivers a 200."""
        self.connection.status = 'paused'
        self.connection.save(update_fields=['status'])

        response = self.deliver()

        self.assertEqual(response.status_code, 200)
        self.assertEqual(WebhookInbox.objects.count(), 1)

    def test_a_get_is_not_allowed(self):
        self.assertEqual(self.client.get('/shopify/webhooks').status_code, 405)


@override_settings(SHOPIFY_API_SECRET=API_SECRET, SHOPIFY_API_KEY=API_KEY)
class ShopifyWebhookRedeliveryTests(DeliveryMixin, TransactionTestCase):
    """Redelivery dedupe, which needs real autocommit to be tested honestly.

    The receiver catches the IntegrityError from the unique event id without
    opening a savepoint first (the WooCommerce receiver wraps the insert in
    `transaction.atomic()`; this one does not). Under a plain TestCase the
    poisoned transaction makes every later query raise, which says nothing
    about production: requests run in autocommit, so the failed insert is its
    own transaction and the 200 is honest. TransactionTestCase reproduces that
    faithfully instead of asserting against an artefact of the harness.
    """

    def test_a_duplicate_delivery_is_ignored(self):
        self.deliver(event_id='dup-1')
        response = self.deliver(event_id='dup-1')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(WebhookInbox.objects.count(), 1)

    def test_the_same_event_id_for_another_shop_is_not_a_duplicate(self):
        """Dedupe is per connection: two merchants' deliveries must never
        collide just because Shopify reused a webhook id."""
        other_customer = Customer.objects.create(name='Other Shop BV')
        other_connection = Connection.objects.create(
            customer=other_customer, platform='shopify', status='active')
        ShopifyShop.objects.create(connection=other_connection,
                                   shop_domain='other.myshopify.com')

        self.deliver(event_id='shared-1')
        response = self.deliver(event_id='shared-1',
                                domain='other.myshopify.com')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(WebhookInbox.objects.count(), 2)
        self.assertEqual(
            WebhookInbox.objects.filter(connection=other_connection).count(), 1)
