"""Tenant isolation on the embedded console's JSON endpoints.

`api_unresolved` and `api_map_product` had no test of any kind. Dropping the
`connection=` filter from either queryset left the whole suite green. The
existing endpoint tests cannot express this class of bug because they patch
`_authenticated_shop` to return one shop, so there is never a second merchant
to leak to. These mint real App Bridge session tokens instead and let the view
resolve the shop itself, which is the only way the scoping is genuinely
exercised.

What a leak would cost: `api_unresolved` would list another merchant's product
titles, and `api_map_product` would let one merchant repoint another's variant
at a code in their own catalogue — sending that merchant's picker to the wrong
physical item on every subsequent order for it.
"""
import json

import jwt
from django.test import TestCase, override_settings
from django.utils import timezone

from integrations.models import Connection, ProductLink
from integrations_shopify.models import ShopifyShop
from orderpiqrApp.models import Customer, Product

API_SECRET = 'shpss_' + 'e' * 32
API_KEY = 'console-api-key'


def session_token(shop_domain, secret=API_SECRET, audience=API_KEY):
    """A valid App Bridge session token for `shop_domain`."""
    now = timezone.now().timestamp()
    return jwt.encode(
        {
            'iss': f'https://{shop_domain}/admin',
            'dest': f'https://{shop_domain}',
            'aud': audience,
            'sub': '1',
            'exp': now + 600,
            'nbf': now - 10,
            'iat': now,
        },
        secret,
        algorithm='HS256',
    )


@override_settings(SHOPIFY_API_SECRET=API_SECRET, SHOPIFY_API_KEY=API_KEY)
class ConsoleTenantIsolationTests(TestCase):
    def setUp(self):
        self.shop_a, self.conn_a, self.cust_a = self.make_shop('alpha')
        self.shop_b, self.conn_b, self.cust_b = self.make_shop('beta')

        # One unresolved variant per merchant.
        self.link_a = ProductLink.objects.create(
            connection=self.conn_a, product=None,
            external_variant_id='a-1', identifier_value='',
            title='Alpha Hoodie')
        self.link_b = ProductLink.objects.create(
            connection=self.conn_b, product=None,
            external_variant_id='b-1', identifier_value='',
            title='Beta Kettle')
        # A product in A's catalogue, so A has something legitimate to map to.
        self.product_a = Product.objects.create(
            customer=self.cust_a, code='8712345678906', description='Hoodie')

    def make_shop(self, handle):
        customer = Customer.objects.create(name=f'{handle.title()} BV')
        connection = Connection.objects.create(
            customer=customer, platform='shopify', status='active',
            config={'identifier_chain': ['barcode', 'sku']})
        shop = ShopifyShop.objects.create(
            connection=connection, shop_domain=f'{handle}.myshopify.com')
        return shop, connection, customer

    def auth(self, shop):
        return {'Authorization': f'Bearer {session_token(shop.shop_domain)}'}

    def get_unresolved(self, shop):
        return self.client.get('/shopify/api/unresolved/',
                               headers=self.auth(shop))

    def post_map(self, shop, link_id, product_code):
        return self.client.post(
            '/shopify/api/map-product/',
            json.dumps({'link_id': link_id, 'product_code': product_code}),
            content_type='application/json', headers=self.auth(shop))

    # ---- the session token actually works --------------------------------

    def test_a_real_session_token_authenticates(self):
        """Guards the rest of this file: if token minting broke, everything
        below would pass as a 401 and prove nothing."""
        response = self.get_unresolved(self.shop_a)

        self.assertEqual(response.status_code, 200)
        self.assertEqual([row['title'] for row in response.json()['unresolved']],
                         ['Alpha Hoodie'])

    def test_unresolved_rejects_an_unauthenticated_request(self):
        response = self.client.get('/shopify/api/unresolved/')

        self.assertEqual(response.status_code, 401)

    def test_map_product_rejects_an_unauthenticated_request(self):
        response = self.client.post(
            '/shopify/api/map-product/',
            json.dumps({'link_id': self.link_a.pk, 'product_code': '8712345678906'}),
            content_type='application/json')

        self.assertEqual(response.status_code, 401)

    def test_a_token_signed_with_the_wrong_secret_is_rejected(self):
        token = session_token(self.shop_a.shop_domain, secret='w' * 40)
        response = self.client.get('/shopify/api/unresolved/',
                                   headers={'Authorization': f'Bearer {token}'})

        self.assertEqual(response.status_code, 401)

    # ---- isolation --------------------------------------------------------

    def test_unresolved_never_lists_another_merchants_variants(self):
        response = self.get_unresolved(self.shop_a)

        titles = [row['title'] for row in response.json()['unresolved']]
        ids = [row['id'] for row in response.json()['unresolved']]
        self.assertEqual(titles, ['Alpha Hoodie'])
        self.assertNotIn('Beta Kettle', titles)
        self.assertNotIn(self.link_b.pk, ids)

    def test_a_merchant_cannot_map_another_merchants_variant(self):
        """The dangerous one: B's picker would be sent to A's product."""
        before = ProductLink.objects.get(pk=self.link_b.pk)

        response = self.post_map(self.shop_a, self.link_b.pk, '8712345678906')

        self.assertEqual(response.status_code, 404)
        after = ProductLink.objects.get(pk=self.link_b.pk)
        self.assertIsNone(after.product)
        self.assertEqual(after.match_method, before.match_method)
        self.assertEqual(after.identifier_value, before.identifier_value)
        self.assertFalse(after.locked)

    def test_a_merchant_cannot_map_to_another_merchants_product_code(self):
        """A's code must be unreachable from B's console even though B owns
        the link being repaired."""
        response = self.post_map(self.shop_b, self.link_b.pk, '8712345678906')

        self.assertEqual(response.status_code, 404)
        self.link_b.refresh_from_db()
        self.assertIsNone(self.link_b.product)

    def test_a_merchant_can_map_their_own_variant(self):
        """The happy path, so the isolation tests above cannot pass merely
        because mapping is broken for everyone."""
        response = self.post_map(self.shop_a, self.link_a.pk, '8712345678906')

        self.assertEqual(response.status_code, 200)
        self.link_a.refresh_from_db()
        self.assertEqual(self.link_a.product, self.product_a)
        self.assertEqual(self.link_a.match_method, 'manual')
        self.assertTrue(self.link_a.locked)

    def test_a_mapped_variant_leaves_the_unresolved_list(self):
        self.post_map(self.shop_a, self.link_a.pk, '8712345678906')

        response = self.get_unresolved(self.shop_a)

        self.assertEqual(response.json()['unresolved'], [])

    def test_a_nonexistent_link_is_a_404_not_a_crash(self):
        response = self.post_map(self.shop_a, 99999999, '8712345678906')

        self.assertEqual(response.status_code, 404)

    def test_a_malformed_body_is_a_400(self):
        response = self.client.post(
            '/shopify/api/map-product/', 'not json',
            content_type='application/json', headers=self.auth(self.shop_a))

        self.assertEqual(response.status_code, 400)

    def test_sync_status_is_scoped_to_the_requesting_shop(self):
        """api_sync_status was in the same untested set."""
        response = self.client.get('/shopify/api/sync-status/',
                                   headers=self.auth(self.shop_a))

        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()['job'])

    def test_sync_status_rejects_an_unauthenticated_request(self):
        self.assertEqual(
            self.client.get('/shopify/api/sync-status/').status_code, 401)

    def test_sync_products_rejects_an_unauthenticated_request(self):
        self.assertEqual(
            self.client.post('/shopify/api/sync-products/').status_code, 401)

    def test_config_rejects_an_unauthenticated_request(self):
        self.assertEqual(
            self.client.post('/shopify/api/config/', '{}',
                             content_type='application/json').status_code, 401)
