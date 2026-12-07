"""A new merchant should be able to pick on day one.

The global setting defaults are tuned for an established warehouse that scans
barcodes: picklist search off, short pick off, picklists sorted by shelf
location. For a store whose products carry no barcodes at all that leaves a
picker who cannot open an order and cannot honestly finish one.

The fix is per-customer overrides written for customers we create from now on.
The thing these tests mostly exist to protect is the other half of that
sentence: an existing customer — Healthy Fridge is the only merchant picking at
volume, on defaults they never set — must come out of this bit-for-bit
unchanged.
"""
from io import StringIO

from django.contrib.auth.models import Group
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse
from django.utils.translation import activate

from orderpiqrApp.models import (
    Customer, CustomerSettingValue, SettingDefinition,
)
from orderpiqrApp.onboarding import (
    NEW_CUSTOMER_SETTINGS, apply_new_customer_defaults,
)
from orderpiqrApp.utils.inventory import (
    is_picklist_search_enabled, is_short_pick_enabled,
)
from orderpiqrApp.views.main_views import get_customer_settings

from orderpiqrApp.tests.test_onboarding_mail import signup_payload


class ExistingCustomersAreUntouchedTests(TestCase):
    """The dangerous half. None of this may reach a customer we did not just
    create, and the global defaults must stay where they are."""

    def setUp(self):
        activate('en')
        self.established = Customer.objects.create(name='Established Co')

    def test_a_customer_with_no_overrides_still_resolves_to_the_old_defaults(self):
        self.assertFalse(is_picklist_search_enabled(self.established))
        self.assertFalse(is_short_pick_enabled(self.established))

    def test_signing_someone_else_up_writes_nothing_for_them(self):
        Group.objects.get_or_create(name='companyadmin')
        Group.objects.get_or_create(name='orderpicker')

        self.client.post(reverse('signup'), signup_payload())

        self.assertEqual(
            CustomerSettingValue.objects.filter(
                customer=self.established).count(), 0)
        self.assertFalse(is_picklist_search_enabled(self.established))

    def test_the_global_defaults_are_never_moved(self):
        """Changing SettingDefinition.default_value would silently alter live
        picking for every customer without an override."""
        apply_new_customer_defaults(
            Customer.objects.create(name='Brand New Co'))

        for key, expected in (('picklist_search_enabled', 'false'),
                              ('short_pick_enabled', 'false')):
            definition = SettingDefinition.objects.filter(key=key).first()
            if definition is not None:
                self.assertEqual(definition.default_value, expected)


class NewCustomerProfileTests(TestCase):
    def setUp(self):
        activate('en')
        self.customer = Customer.objects.create(name='Codeless Co')

    def test_search_and_short_pick_are_on_for_a_new_customer(self):
        apply_new_customer_defaults(self.customer)

        self.assertTrue(is_picklist_search_enabled(self.customer))
        self.assertTrue(is_short_pick_enabled(self.customer))

    def test_only_settings_that_exist_on_this_deployment_are_written(self):
        """The definitions are database rows seeded per deployment;
        picklist_sorting exists in production and not on a fresh install. A
        missing one is nothing to override, not an error."""
        written = apply_new_customer_defaults(self.customer)

        existing_keys = set(SettingDefinition.objects
                            .filter(key__in=NEW_CUSTOMER_SETTINGS)
                            .values_list('key', flat=True))
        self.assertEqual(set(written), existing_keys)
        self.assertTrue(existing_keys)

    def test_applying_twice_changes_nothing_and_duplicates_nothing(self):
        apply_new_customer_defaults(self.customer)
        before = dict(CustomerSettingValue.objects
                      .filter(customer=self.customer)
                      .values_list('definition__key', 'value'))

        self.assertEqual(apply_new_customer_defaults(self.customer), {})
        after = dict(CustomerSettingValue.objects
                     .filter(customer=self.customer)
                     .values_list('definition__key', 'value'))
        self.assertEqual(before, after)

    def test_a_choice_the_merchant_already_made_outranks_the_profile(self):
        definition = SettingDefinition.objects.get(key='short_pick_enabled')
        CustomerSettingValue.objects.create(
            customer=self.customer, definition=definition, value='false')

        apply_new_customer_defaults(self.customer)

        self.assertFalse(is_short_pick_enabled(self.customer))

    def test_overwrite_replaces_it_when_asked(self):
        definition = SettingDefinition.objects.get(key='short_pick_enabled')
        CustomerSettingValue.objects.create(
            customer=self.customer, definition=definition, value='false')

        apply_new_customer_defaults(self.customer, overwrite=True)

        self.assertTrue(is_short_pick_enabled(self.customer))

    def test_signup_gives_the_new_company_the_profile(self):
        Group.objects.get_or_create(name='companyadmin')
        Group.objects.get_or_create(name='orderpicker')

        self.client.post(reverse('signup'), signup_payload())

        new_customer = Customer.objects.get(name='Atelier Test')
        self.assertTrue(is_picklist_search_enabled(new_customer))
        self.assertTrue(is_short_pick_enabled(new_customer))

    def test_the_settings_page_still_reports_every_key(self):
        """get_customer_settings merges overrides over defaults; the profile
        must not make a key disappear from it."""
        keys_before = set(get_customer_settings(self.customer))

        apply_new_customer_defaults(self.customer)

        self.assertEqual(set(get_customer_settings(self.customer)),
                         keys_before)


class ApplyOnboardingDefaultsCommandTests(TestCase):
    def setUp(self):
        activate('en')
        self.customer = Customer.objects.create(name='Fatma Test')

    def run_command(self, *args):
        out = StringIO()
        call_command('apply_onboarding_defaults', *args, stdout=out)
        return out.getvalue()

    def test_without_apply_it_reports_and_writes_nothing(self):
        output = self.run_command('--customer', str(self.customer.pk))

        self.assertIn('Re-run with --apply', output)
        self.assertEqual(
            CustomerSettingValue.objects.filter(customer=self.customer).count(), 0)
        self.assertFalse(is_picklist_search_enabled(self.customer))

    def test_with_apply_it_writes(self):
        self.run_command('--customer', str(self.customer.pk), '--apply')

        self.assertTrue(is_picklist_search_enabled(self.customer))

    def test_it_can_be_named_by_company_name(self):
        self.run_command('--customer', 'Fatma Test', '--apply')

        self.assertTrue(is_picklist_search_enabled(self.customer))

    def test_an_unknown_customer_is_an_error_not_a_silent_no_op(self):
        with self.assertRaises(CommandError):
            self.run_command('--customer', 'No Such Company')

    def test_an_ambiguous_name_refuses_rather_than_guessing(self):
        Customer.objects.create(name='Fatma Test')

        with self.assertRaises(CommandError):
            self.run_command('--customer', 'Fatma Test')

    def test_running_it_twice_is_harmless(self):
        self.run_command('--customer', str(self.customer.pk), '--apply')
        output = self.run_command('--customer', str(self.customer.pk), '--apply')

        self.assertIn('Nothing to change', output)
