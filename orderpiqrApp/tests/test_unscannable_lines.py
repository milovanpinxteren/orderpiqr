"""A pick nobody could have scanned must not be filed as an override.

Fatma's catalogue is abayas with no barcodes anywhere. Her variants import with
a code OrderPiqr invented, so her picker's only way to finish a line is to
confirm it by hand — which until now was recorded identically to a picker
triple-tapping past a barcode that was right there on the box. One is the
merchant's catalogue and unavoidable; the other is the verification problem the
override rate exists to measure. These tests pin the difference, and pin that
the server decides it rather than the phone.
"""
import json

from django.contrib.auth.models import Group, User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import activate

from integrations.models import Connection, ProductLink
from integrations.services.intake import PLACEHOLDER_MATCH
from orderpiqrApp.models import (
    Customer, Device, PickList, Product, ProductBarcode, ProductPick, ScanEvent,
    UserProfile,
)
from orderpiqrApp.utils.devices import COOKIE_KEY

FINGERPRINT = 'unscannable-device-fp'


class UnscannableLineTestCase(TestCase):
    def setUp(self):
        activate('en')
        self.customer = Customer.objects.create(name='Fatma atelierr')
        picker_group, _ = Group.objects.get_or_create(name='orderpicker')
        self.picker = User.objects.create_user(username='picker1', password='pw12345678')
        self.picker.groups.add(picker_group)
        UserProfile.objects.create(user=self.picker, customer=self.customer)
        self.device = Device.objects.create(
            user=self.picker, customer=self.customer, device_fingerprint=FINGERPRINT,
            name='Test phone', description='', last_login=timezone.now(), lists_picked=0)
        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active',
            config={'identifier_chain': ['barcode', 'sku']})

        # An abaya that arrived with no SKU and no barcode: its code is one we
        # invented from the variant id, and no label in the warehouse bears it.
        self.abaya = Product.objects.create(
            customer=self.customer, code='woocommerce-8821', description='Black abaya M')
        ProductLink.objects.create(
            connection=self.connection, product=self.abaya,
            external_variant_id='8821', identifier_value='woocommerce-8821',
            match_method=PLACEHOLDER_MATCH)

        # A properly barcoded product, for the contrast.
        self.smoothie = Product.objects.create(
            customer=self.customer, code='8712345678906', description='Green smoothie')

        self.client.login(username='picker1', password='pw12345678')

    def claim(self, codes, order_id='ORD-1'):
        response = self.client.post('/orderpiqr/scan-picklist', data=json.dumps({
            'orderID': order_id,
            'picklist': codes,
            'deviceFingerprint': FINGERPRINT,
        }), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        return PickList.objects.get(picklist_code=order_id, customer=self.customer)

    def pick(self, code, order_id='ORD-1', manual_override=False, pick_id='p1',
             quantity=None):
        payload = {
            'orderID': order_id,
            'productCode': code,
            'deviceFingerprint': FINGERPRINT,
            'timeTakenMs': 500,
            'pickId': pick_id,
            'manualOverride': manual_override,
        }
        url = '/orderpiqr/product-pick'
        if quantity is not None:
            payload['quantity'] = quantity
            url = '/orderpiqr/bulk-product-pick'
        return self.client.post(url, data=json.dumps(payload),
                                content_type='application/json')

    def row(self, product, order_id='ORD-1'):
        return ProductPick.objects.get(
            picklist__picklist_code=order_id, product=product)


class HandConfirmedPickTests(UnscannableLineTestCase):
    def test_a_codeless_line_records_no_scannable_code(self):
        self.claim(['woocommerce-8821'])

        self.pick('woocommerce-8821', manual_override=True)

        pick = self.row(self.abaya)
        self.assertEqual(pick.outcome, ProductPick.Outcome.PICKED)
        self.assertFalse(pick.scan_verified)
        self.assertEqual(pick.unverified_reason,
                         ProductPick.UnverifiedReason.NO_SCANNABLE_CODE)

    def test_a_barcoded_line_confirmed_by_hand_is_still_an_override(self):
        """The case the override rate is actually about: there was a barcode."""
        self.claim(['8712345678906'])

        self.pick('8712345678906', manual_override=True)

        pick = self.row(self.smoothie)
        self.assertFalse(pick.scan_verified)
        self.assertEqual(pick.unverified_reason,
                         ProductPick.UnverifiedReason.OVERRIDE)

    def test_a_scanned_pick_records_no_reason_at_all(self):
        self.claim(['8712345678906'])

        self.pick('8712345678906', manual_override=False)

        pick = self.row(self.smoothie)
        self.assertTrue(pick.scan_verified)
        self.assertEqual(pick.unverified_reason, '')

    def test_a_product_that_gained_a_barcode_is_an_override_again(self):
        """The boundary code_is_placeholder draws: once any real code reaches
        the product a picker can scan it, so a hand-confirm is a choice."""
        ProductBarcode.objects.create(
            customer=self.customer, product=self.abaya, code='8712345000001')
        self.claim(['woocommerce-8821'])

        self.pick('woocommerce-8821', manual_override=True)

        self.assertEqual(self.row(self.abaya).unverified_reason,
                         ProductPick.UnverifiedReason.OVERRIDE)

    def test_the_client_cannot_claim_a_barcoded_line_was_unscannable(self):
        """There is deliberately no request field for this. The classification
        is the server's, because a metric a phone can set is not a metric."""
        self.claim(['8712345678906'])

        response = self.client.post('/orderpiqr/product-pick', data=json.dumps({
            'orderID': 'ORD-1',
            'productCode': '8712345678906',
            'deviceFingerprint': FINGERPRINT,
            'pickId': 'p-spoof',
            'manualOverride': True,
            # All of these are ignored; none of them is a real field.
            'unverifiedReason': 'no_scannable_code',
            'unscannable': True,
            'scannable': False,
        }), content_type='application/json')

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.row(self.smoothie).unverified_reason,
                         ProductPick.UnverifiedReason.OVERRIDE)

    def test_a_short_carries_no_unverified_reason(self):
        """A declared short is not a pick, so neither reason says anything true
        about it — the same rule scan_verified already follows."""
        self.claim(['woocommerce-8821'])

        response = self.client.post('/orderpiqr/product-pick', data=json.dumps({
            'orderID': 'ORD-1',
            'productCode': 'woocommerce-8821',
            'deviceFingerprint': FINGERPRINT,
            'pickId': 'p-short',
            'successful': False,
            'shortReason': 'not_found',
            'quantity': 1,
        }), content_type='application/json')

        self.assertEqual(response.status_code, 200, response.content)
        pick = self.row(self.abaya)
        self.assertEqual(pick.outcome, ProductPick.Outcome.SHORT)
        self.assertEqual(pick.unverified_reason, '')


class BulkHandConfirmedPickTests(UnscannableLineTestCase):
    def test_the_bulk_path_classifies_a_codeless_line_the_same_way(self):
        """"All N taken" is the high-volume assertion path, so a difference
        here would dominate the numbers."""
        self.claim(['woocommerce-8821', 'woocommerce-8821'])

        response = self.pick('woocommerce-8821', manual_override=True,
                             pick_id='bulk-1', quantity=2)

        self.assertEqual(response.status_code, 200, response.content)
        rows = ProductPick.objects.filter(product=self.abaya)
        self.assertEqual(rows.count(), 2)
        for pick in rows:
            self.assertFalse(pick.scan_verified)
            self.assertEqual(pick.unverified_reason,
                             ProductPick.UnverifiedReason.NO_SCANNABLE_CODE)

    def test_the_bulk_path_still_calls_a_barcoded_line_an_override(self):
        self.claim(['8712345678906', '8712345678906'])

        self.pick('8712345678906', manual_override=True, pick_id='bulk-2',
                  quantity=2)

        for pick in ProductPick.objects.filter(product=self.smoothie):
            self.assertEqual(pick.unverified_reason,
                             ProductPick.UnverifiedReason.OVERRIDE)


class AssertionScanEventTests(UnscannableLineTestCase):
    def test_a_codeless_line_logs_unscannable_line_not_manual_override(self):
        """So the merchant's missing barcodes stop arriving as override
        warnings on the health page."""
        self.claim(['woocommerce-8821'])

        self.pick('woocommerce-8821', manual_override=True)

        types = list(ScanEvent.objects.filter(customer=self.customer)
                     .values_list('event_type', flat=True))
        self.assertIn('unscannable_line', types)
        self.assertNotIn('manual_override', types)

    def test_it_is_info_severity_like_a_short_pick(self):
        self.claim(['woocommerce-8821'])

        self.pick('woocommerce-8821', manual_override=True)

        event = ScanEvent.objects.get(customer=self.customer,
                                      event_type='unscannable_line')
        self.assertEqual(event.severity, 'info')

    def test_a_barcoded_line_still_logs_manual_override(self):
        self.claim(['8712345678906'])

        self.pick('8712345678906', manual_override=True)

        types = list(ScanEvent.objects.filter(customer=self.customer)
                     .values_list('event_type', flat=True))
        self.assertIn('manual_override', types)
        self.assertNotIn('unscannable_line', types)

    def test_the_signal_survives_a_pick_whose_list_has_gone(self):
        """The override log deliberately sits ahead of the picklist 404; the
        classification has to survive with it, or a dead list would silently
        refile Fatma's lines as overrides."""
        response = self.pick('woocommerce-8821', order_id='GONE',
                             manual_override=True)

        self.assertEqual(response.status_code, 404)
        types = list(ScanEvent.objects.filter(customer=self.customer)
                     .values_list('event_type', flat=True))
        self.assertIn('unscannable_line', types)
        self.assertNotIn('manual_override', types)

    def test_an_unresolvable_code_stays_an_override(self):
        """'Unscannable' is a claim about a catalogue row. With no row there is
        nothing to prove it with, so it must not be asserted."""
        self.claim(['8712345678906'])

        response = self.pick('NO-SUCH-CODE', manual_override=True)

        self.assertEqual(response.status_code, 404)
        types = list(ScanEvent.objects.filter(customer=self.customer)
                     .values_list('event_type', flat=True))
        self.assertIn('manual_override', types)
        self.assertNotIn('unscannable_line', types)


class PickerPayloadTests(UnscannableLineTestCase):
    """`index` tells the client which lines cannot be scanned, so it can stop
    showing an invented code as if it were a barcode."""

    def setUp(self):
        super().setUp()
        # index resolves the picker's device before it will render anything;
        # without the cookie it redirects to name entry.
        self.client.cookies[COOKIE_KEY] = FINGERPRINT

    def scannable_by_code(self):
        response = self.client.get(reverse('index'))
        self.assertEqual(response.status_code, 200)
        return {p['code']: p['scannable']
                for p in response.context['product_data']}

    def test_only_codeless_products_are_flagged(self):
        flags = self.scannable_by_code()

        self.assertFalse(flags['woocommerce-8821'])
        self.assertTrue(flags['8712345678906'])

    def test_a_barcode_alias_makes_it_scannable_again(self):
        ProductBarcode.objects.create(
            customer=self.customer, product=self.abaya, code='8712345000001')

        self.assertTrue(self.scannable_by_code()['woocommerce-8821'])

    def test_a_product_with_no_platform_link_is_scannable(self):
        """A product typed in by hand or imported from CSV has a code the
        merchant chose; absence of a link is not absence of a code."""
        Product.objects.create(customer=self.customer, code='HAND-1',
                               description='Typed in by the merchant')

        self.assertTrue(self.scannable_by_code()['HAND-1'])

    def test_another_customers_placeholder_does_not_leak_in(self):
        other = Customer.objects.create(name='Other Warehouse')
        other_connection = Connection.objects.create(
            customer=other, platform='woocommerce', status='active',
            config={'identifier_chain': ['barcode', 'sku']})
        theirs = Product.objects.create(customer=other, code='woocommerce-9999',
                                        description='Their abaya')
        ProductLink.objects.create(
            connection=other_connection, product=theirs,
            external_variant_id='9999', identifier_value='woocommerce-9999',
            match_method=PLACEHOLDER_MATCH)

        flags = self.scannable_by_code()

        self.assertNotIn('woocommerce-9999', flags)
        self.assertFalse(flags['woocommerce-8821'])

    def add_codeless_products(self, count):
        for i in range(count):
            product = Product.objects.create(
                customer=self.customer, code=f'woocommerce-90{i}',
                description=f'Abaya {i}')
            ProductLink.objects.create(
                connection=self.connection, product=product,
                external_variant_id=f'90{i}',
                identifier_value=f'woocommerce-90{i}',
                match_method=PLACEHOLDER_MATCH)

    def queries_for_index(self):
        with CaptureQueriesContext(connection) as captured:
            self.client.get(reverse('index'))
        return captured.captured_queries

    def test_the_flag_costs_the_same_queries_whatever_the_catalogue_size(self):
        """Pins the rule, not a magic total: calling code_is_placeholder() per
        product here would be ~4,800 extra queries on every app open for a
        Shopify-sized catalogue, and a total-count assertion would break on
        every unrelated change instead."""
        self.client.get(reverse('index'))  # warm session/settings lookups
        small = len(self.queries_for_index())

        self.add_codeless_products(12)
        large = len(self.queries_for_index())

        self.assertEqual(large, small,
                         'index issues more queries as the catalogue grows')

    def test_exactly_one_query_resolves_the_whole_catalogue(self):
        self.add_codeless_products(12)

        link_queries = [q for q in self.queries_for_index()
                        if 'productlink' in q['sql'].lower()]

        self.assertEqual(len(link_queries), 1, link_queries)
