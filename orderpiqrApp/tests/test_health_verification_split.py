"""Why a picked line was not scan-verified, split three ways.

`lines_unverified` was answering two unrelated questions at once. A line
asserted over a barcode that existed is a verification problem worth chasing.
A line whose product carries only a code OrderPiqr invented, because the
variant had no SKU and no barcode, could not have been scanned by anyone — and
counting it the same way made a barcode-less merchant look like a compliance
disaster: a catalogue like Fatma's reads ~100% unverified while her pickers do
nothing wrong.

Rows are built directly rather than through the scan endpoints: these tests
are about what the health window reports, not about how a pick is recorded.
"""
from datetime import timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.utils import timezone

from integrations.models import Connection, ProductLink
from orderpiqrApp.models import (
    Customer, Device, PickList, Product, ProductPick, UserProfile,
)
from orderpiqrApp.utils.health import pick_outcomes

PICKED = ProductPick.Outcome.PICKED
OVERRIDE = ProductPick.UnverifiedReason.OVERRIDE
NO_CODE = ProductPick.UnverifiedReason.NO_SCANNABLE_CODE


class VerificationSplitTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Atelier')
        user = User.objects.create_user(username='picker9', password='pw12345678')
        UserProfile.objects.create(user=user, customer=self.customer)
        self.device = Device.objects.create(
            user=user, customer=self.customer, device_fingerprint='split-fp',
            name='Phone', description='', last_login=timezone.now(), lists_picked=0)
        self.picklist = PickList.objects.create(
            customer=self.customer, picklist_code='ORD-SPLIT', device=self.device)
        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active',
            config={'identifier_chain': ['barcode', 'sku']})

    def product(self, code, placeholder=False):
        product = Product.objects.create(
            customer=self.customer, code=code, description=f'Item {code}')
        if placeholder:
            ProductLink.objects.create(
                connection=self.connection, product=product,
                external_variant_id=code.split('-')[-1], identifier_value=code,
                match_method='placeholder')
        return product

    def pick(self, product, *, verified, reason=''):
        return ProductPick.objects.create(
            product=product, picklist=self.picklist, quantity=1,
            outcome=PICKED, scan_verified=verified, unverified_reason=reason)

    def outcomes(self):
        now = timezone.now()
        return pick_outcomes(self.customer,
                             now - timedelta(days=1), now + timedelta(minutes=1))[0]

    def test_the_three_reasons_are_counted_apart(self):
        self.pick(self.product('8712345678906'), verified=True)
        self.pick(self.product('8712345678913'), verified=False, reason=OVERRIDE)
        self.pick(self.product('woocommerce-41', placeholder=True),
                  verified=False, reason=NO_CODE)

        outcomes = self.outcomes()

        self.assertEqual(outcomes['lines_scan_verified'], 1)
        self.assertEqual(outcomes['lines_override'], 1)
        self.assertEqual(outcomes['lines_no_scannable_code'], 1)
        # The original counter still means what external consumers think.
        self.assertEqual(outcomes['lines_unverified'], 2)

    def test_history_is_neither_bucket(self):
        """Rows marked unverified before the reason existed are unknown, and
        must not be guessed into either column."""
        self.pick(self.product('8712345678920'), verified=False)

        outcomes = self.outcomes()

        self.assertEqual(outcomes['lines_unverified'], 1)
        self.assertEqual(outcomes['lines_override'], 0)
        self.assertEqual(outcomes['lines_no_scannable_code'], 0)
        self.assertEqual(outcomes['lines_unverified_unattributed'], 1)

    def test_a_barcodeless_catalogue_does_not_read_as_an_override_problem(self):
        """The whole point. Every line unscannable: the old percentage
        saturates, the override rate stays silent because nobody overrode
        anything."""
        for i in range(4):
            self.pick(self.product(f'woocommerce-5{i}', placeholder=True),
                      verified=False, reason=NO_CODE)

        outcomes = self.outcomes()

        self.assertEqual(outcomes['lines_unverified_pct'], 100.0)
        self.assertEqual(outcomes['lines_override_pct'], 0.0)

    def test_the_override_rate_ignores_lines_that_could_not_be_scanned(self):
        """One override out of two scannable lines is 50%, and three
        unscannable lines alongside them must not dilute it to 12.5%."""
        self.pick(self.product('8712345678937'), verified=True)
        self.pick(self.product('8712345678944'), verified=False, reason=OVERRIDE)
        for i in range(3):
            self.pick(self.product(f'woocommerce-6{i}', placeholder=True),
                      verified=False, reason=NO_CODE)

        self.assertEqual(self.outcomes()['lines_override_pct'], 50.0)

    def test_no_picks_at_all_reports_zero_not_a_crash(self):
        outcomes = self.outcomes()

        self.assertEqual(outcomes['lines_override_pct'], 0.0)
        self.assertEqual(outcomes['lines_unverified_pct'], 0.0)
