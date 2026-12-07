"""Asserting a pick through the REST API records *why* it was not scanned.

This is the fourth path that marks a line unverified, alongside the triple-tap
override, the bulk confirm and the picker's confirm button. It is the one most
easily forgotten, because nothing about an API call resembles a warehouse — but
a line asserted here lands in the same accounting, and if it is filed as an
override it blames a picker for a merchant's missing barcodes.

The classification is made from the product, never from the request: a caller
cannot ask to be recorded as unscannable.
"""
from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from integrations.models import Connection, ProductLink
from orderpiqrApp.models import (
    Customer, Device, PickList, Product, ProductPick, UserProfile,
)


class ApiAssertionReasonTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Atelier API')
        user = User.objects.create_user(username='api-picker', password='x')
        UserProfile.objects.create(user=user, customer=self.customer)
        self.client = APIClient()
        self.client.force_authenticate(user=user)

        self.device = Device.objects.create(
            customer=self.customer, name='Scanner', description='',
            last_login=timezone.now(), lists_picked=0)
        self.picklist = PickList.objects.create(
            customer=self.customer, device=self.device, picklist_code='ORD-API',
            pick_started=True)
        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active',
            config={'identifier_chain': ['barcode', 'sku']})

    def pick_for(self, code, placeholder=False, alias=None):
        product = Product.objects.create(
            customer=self.customer, code=code, description=f'Item {code}')
        if placeholder:
            ProductLink.objects.create(
                connection=self.connection, product=product,
                external_variant_id='77', identifier_value=code,
                match_method='placeholder')
        if alias:
            product.barcodes.create(customer=self.customer, code=alias)
        return ProductPick.objects.create(
            product=product, picklist=self.picklist, quantity=1,
            outcome=ProductPick.Outcome.PENDING)

    def assert_success(self, pick):
        response = self.client.post(f'/api/productpicks/{pick.pk}/success/')
        self.assertEqual(response.status_code, 200, response.content)
        pick.refresh_from_db()
        return pick

    def test_a_barcoded_product_is_recorded_as_an_override(self):
        pick = self.assert_success(self.pick_for('8712345678906'))

        self.assertIs(pick.scan_verified, False)
        self.assertEqual(pick.unverified_reason,
                         ProductPick.UnverifiedReason.OVERRIDE)

    def test_a_product_with_only_an_invented_code_is_not_an_override(self):
        pick = self.assert_success(self.pick_for('woocommerce-77', placeholder=True))

        self.assertIs(pick.scan_verified, False)
        self.assertEqual(pick.unverified_reason,
                         ProductPick.UnverifiedReason.NO_SCANNABLE_CODE)

    def test_a_placeholder_that_has_since_gained_a_barcode_is_an_override(self):
        """The boundary code_is_placeholder draws: once any real code reaches
        the product, a human asserting the pick is choosing not to scan it."""
        pick = self.assert_success(
            self.pick_for('woocommerce-77', placeholder=True, alias='8712345678913'))

        self.assertEqual(pick.unverified_reason,
                         ProductPick.UnverifiedReason.OVERRIDE)

    def test_the_caller_cannot_choose_its_own_reason(self):
        pick = self.pick_for('8712345678920')

        response = self.client.post(
            f'/api/productpicks/{pick.pk}/success/',
            {'unverified_reason': 'no_scannable_code', 'scan_verified': True},
            format='json')

        self.assertEqual(response.status_code, 200, response.content)
        pick.refresh_from_db()
        self.assertIs(pick.scan_verified, False)
        self.assertEqual(pick.unverified_reason,
                         ProductPick.UnverifiedReason.OVERRIDE)
