"""The two console endpoints that move tenants and set passwords.

`api_link_account` reassigns a connection to another customer and, via
`link_to_existing_account`, DELETES the auto-provisioned customer and its
users — that is what removed customer 434. It gates on three things in
sequence: the credentials authenticate, the user is a companyadmin, and the
user has a company profile. None of the three had an endpoint test; the
existing tests call the service function directly and so bypass all of them.

`api_set_picker_password` sets a tenant's warehouse credential and had no test
at all.
"""
import json

from django.contrib.auth.models import Group, User
from django.test import TestCase, override_settings
from django.utils import timezone

from integrations_shopify import services
from integrations_shopify.tests.test_console_endpoints import session_token
from orderpiqrApp.models import Customer, Device, PickList, UserProfile

API_SECRET = 'shpss_' + 'f' * 32
API_KEY = 'credential-api-key'
PASSWORD = 'linked-account-77'


@override_settings(SHOPIFY_API_SECRET=API_SECRET, SHOPIFY_API_KEY=API_KEY)
class LinkAccountEndpointTests(TestCase):
    def setUp(self):
        Group.objects.get_or_create(name='companyadmin')
        Group.objects.get_or_create(name='orderpicker')
        # The install's throwaway tenant.
        self.shop, _ = services.provision_shop('linkme.myshopify.com')
        self.throwaway = self.shop.connection.customer

        # The merchant's real, pre-existing OrderPiqr account.
        self.real_customer = Customer.objects.create(name='Real Warehouse BV')
        self.owner = self.make_user('owner', 'companyadmin', self.real_customer)

    def make_user(self, username, group_name, customer, with_profile=True):
        user = User.objects.create_user(username=username, password=PASSWORD)
        if group_name:
            user.groups.add(Group.objects.get_or_create(name=group_name)[0])
        if with_profile:
            UserProfile.objects.create(user=user, customer=customer)
        return user

    def post(self, body, shop=None, authenticated=True):
        headers = {}
        if authenticated:
            domain = (shop or self.shop).shop_domain
            headers['Authorization'] = f'Bearer {session_token(domain, API_SECRET, API_KEY)}'
        return self.client.post('/shopify/api/link-account/',
                                json.dumps(body),
                                content_type='application/json',
                                headers=headers)

    def assert_nothing_moved(self):
        """No gate failure may move the connection or delete the tenant."""
        self.shop.connection.refresh_from_db()
        self.assertEqual(self.shop.connection.customer_id, self.throwaway.pk)
        self.assertTrue(self.shop.connection.auto_provisioned)
        self.assertTrue(Customer.objects.filter(pk=self.throwaway.pk).exists())

    def test_without_a_session_token_it_is_rejected(self):
        response = self.post({'username': 'owner', 'password': PASSWORD},
                             authenticated=False)

        self.assertEqual(response.status_code, 401)
        self.assert_nothing_moved()

    def test_a_wrong_password_is_rejected(self):
        response = self.post({'username': 'owner', 'password': 'not-the-password'})

        self.assertEqual(response.status_code, 403)
        self.assert_nothing_moved()

    def test_an_unknown_username_is_rejected(self):
        response = self.post({'username': 'nobody', 'password': PASSWORD})

        self.assertEqual(response.status_code, 403)
        self.assert_nothing_moved()

    def test_a_picker_cannot_link_the_shop_to_their_tenant(self):
        """Gate two. Without the companyadmin check, any picker's credentials
        would move a shop onto their tenant and delete the original."""
        self.make_user('warehouse_hand', 'orderpicker', self.real_customer)

        response = self.post({'username': 'warehouse_hand', 'password': PASSWORD})

        self.assertEqual(response.status_code, 403)
        self.assert_nothing_moved()

    def test_a_companyadmin_without_a_company_is_rejected(self):
        """Gate three: no profile means no customer to link to."""
        self.make_user('orphan_admin', 'companyadmin', self.real_customer,
                       with_profile=False)

        response = self.post({'username': 'orphan_admin', 'password': PASSWORD})

        self.assertEqual(response.status_code, 403)
        self.assert_nothing_moved()

    def test_a_malformed_body_is_rejected(self):
        response = self.post({'username': 'owner'})

        self.assertEqual(response.status_code, 400)
        self.assert_nothing_moved()

    def test_the_owner_links_the_shop_and_the_throwaway_tenant_goes(self):
        """The happy path, which is also the customer-434 path: the unused
        auto-provisioned tenant and its users are removed deliberately."""
        response = self.post({'username': 'owner', 'password': PASSWORD})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['customer_name'], 'Real Warehouse BV')
        self.shop.connection.refresh_from_db()
        self.assertEqual(self.shop.connection.customer_id, self.real_customer.pk)
        self.assertFalse(self.shop.connection.auto_provisioned)
        self.assertFalse(Customer.objects.filter(pk=self.throwaway.pk).exists())
        self.assertFalse(
            User.objects.filter(username__startswith='linkme_').exists())
        # The merchant's own account survives, obviously.
        self.assertTrue(User.objects.filter(pk=self.owner.pk).exists())

    def test_a_throwaway_tenant_that_has_been_used_is_kept(self):
        """Guard on the deletion: picking history means it is not a throwaway
        any more, whatever the flag says."""
        device = Device.objects.create(
            customer=self.throwaway, name='Scanner 1', description='',
            last_login=timezone.now(), lists_picked=0)
        PickList.objects.create(customer=self.throwaway, device=device,
                                picklist_code='PL-1')

        response = self.post({'username': 'owner', 'password': PASSWORD})

        self.assertEqual(response.status_code, 200)
        self.assertTrue(Customer.objects.filter(pk=self.throwaway.pk).exists())


@override_settings(SHOPIFY_API_SECRET=API_SECRET, SHOPIFY_API_KEY=API_KEY)
class PickerPasswordEndpointTests(TestCase):
    def setUp(self):
        Group.objects.get_or_create(name='companyadmin')
        Group.objects.get_or_create(name='orderpicker')
        self.shop, _ = services.provision_shop('pickers.myshopify.com')
        self.other, _ = services.provision_shop('elsewhere.myshopify.com')

    def post(self, body, shop=None, authenticated=True):
        headers = {}
        if authenticated:
            domain = (shop or self.shop).shop_domain
            headers['Authorization'] = f'Bearer {session_token(domain, API_SECRET, API_KEY)}'
        return self.client.post('/shopify/api/picker-password/',
                                json.dumps(body),
                                content_type='application/json',
                                headers=headers)

    def test_unauthenticated_is_rejected(self):
        response = self.post({'password': 'warehouse-phone-1'},
                             authenticated=False)

        self.assertEqual(response.status_code, 401)

    def test_a_short_password_is_rejected(self):
        response = self.post({'password': 'short'})

        self.assertEqual(response.status_code, 400)

    def test_it_sets_the_password_of_this_shops_picker_only(self):
        response = self.post({'password': 'warehouse-phone-1'})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['username'], 'pickers_picker')
        picker = User.objects.get(username='pickers_picker')
        self.assertTrue(picker.check_password('warehouse-phone-1'))
        # The other merchant's picker is untouched.
        self.assertFalse(User.objects.get(username='elsewhere_picker')
                         .check_password('warehouse-phone-1'))

    def test_a_malformed_body_is_rejected(self):
        response = self.post({})

        self.assertEqual(response.status_code, 400)
