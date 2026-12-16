"""The signup that could not be completed and would not say why.

A merchant filled in the form, took the placeholder the page offered for the
shared picker login — "picker" — and got back "That username or email is
already in use. Please choose a different one." No field was marked, all four
password boxes came back empty, and nothing on the page hinted that the name
belonged to another company entirely.

The cause is that these two usernames become Django auth users, and
User.username is unique across the whole installation. The form only ever
checked uniqueness *within* the new company, which for a company created one
line earlier can never match anything, so every collision fell through to the
database and surfaced as a bare IntegrityError.

These tests pin the form down to what the database actually enforces: the error
lands on the offending field, before anything is created — and the one thing
that is genuinely not unique, the email address, keeps working.
"""
from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from django.utils.translation import activate

from orderpiqrApp.models import Customer, UserProfile

from orderpiqrApp.tests.test_onboarding_mail import signup_payload


class UsernameCollisionTests(TestCase):
    def setUp(self):
        activate('en')
        Group.objects.get_or_create(name='companyadmin')
        Group.objects.get_or_create(name='orderpicker')
        # Another tenant, already holding the two names a new signup is most
        # likely to ask for.
        self.other = Customer.objects.create(name='Klein Oers')
        for username in ('picker', 'Kerstadmin'):
            user = User.objects.create_user(username=username, password='x' * 12)
            UserProfile.objects.create(user=user, customer=self.other)

    def post(self, **overrides):
        return self.client.post(reverse('signup'), signup_payload(**overrides))

    def assertNothingWasCreated(self, company_name):
        self.assertFalse(Customer.objects.filter(name=company_name).exists())
        self.assertEqual(User.objects.count(), 2)

    def test_a_picker_name_another_company_holds_is_refused_on_the_picker_field(self):
        response = self.post(company_name='Kerstdiner2026',
                             picker_profile_username='picker')

        self.assertEqual(response.status_code, 200)
        form = response.context['form']
        self.assertIn('This username is already taken.',
                      form.errors['picker_profile_username'])
        self.assertNothingWasCreated('Kerstdiner2026')

    def test_an_admin_name_another_company_holds_is_refused_on_the_admin_field(self):
        response = self.post(company_name='Kerstdiner2026',
                             admin_profile_username='Kerstadmin',
                             picker_profile_username='kerstpicker')

        form = response.context['form']
        self.assertIn('This username is already taken.',
                      form.errors['admin_profile_username'])
        self.assertNothingWasCreated('Kerstdiner2026')

    def test_a_name_that_differs_only_in_capitalisation_is_refused_too(self):
        """Postgres would accept "kerstadmin" next to "Kerstadmin" — two logins
        a support call can never tell apart."""
        response = self.post(company_name='Kerstdiner2026',
                             admin_profile_username='kerstadmin',
                             picker_profile_username='kerstpicker')

        form = response.context['form']
        self.assertIn('This username is already taken.',
                      form.errors['admin_profile_username'])
        self.assertNothingWasCreated('Kerstdiner2026')

    def test_the_merchant_is_never_left_with_an_unattributed_banner(self):
        """The old behaviour: a non-field error naming neither username."""
        response = self.post(company_name='Kerstdiner2026',
                             picker_profile_username='picker')

        self.assertEqual(response.context['form'].non_field_errors(), [])
        self.assertNotContains(response, 'already in use')

    def test_both_usernames_colliding_marks_both_fields(self):
        response = self.post(company_name='Kerstdiner2026',
                             admin_profile_username='Kerstadmin',
                             picker_profile_username='picker')

        form = response.context['form']
        self.assertIn('admin_profile_username', form.errors)
        self.assertIn('picker_profile_username', form.errors)


class WhatMustKeepWorkingTests(TestCase):
    """The opposite failure: refusing a signup that is perfectly fine."""

    def setUp(self):
        activate('en')
        Group.objects.get_or_create(name='companyadmin')
        Group.objects.get_or_create(name='orderpicker')

    def test_a_free_pair_of_usernames_still_creates_the_company(self):
        response = self.client.post(reverse('signup'), signup_payload())

        self.assertEqual(response.status_code, 302)
        self.assertTrue(Customer.objects.filter(name='Atelier Test').exists())
        self.assertTrue(User.objects.filter(username='picker').exists())

    def test_two_companies_may_share_an_email_address(self):
        """Email is deliberately not unique — one person signing up a second
        company, or an admin and picker sharing an inbox, is normal. The old
        error message blamed the email; nothing ever did."""
        self.client.post(reverse('signup'), signup_payload())

        response = self.client.post(reverse('signup'), signup_payload(
            company_name='Atelier Two',
            admin_profile_username='owner2',
            picker_profile_username='picker2',
        ))

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            User.objects.filter(email='owner@atelier.example').count(), 2)

    def test_the_form_does_not_offer_a_placeholder_that_is_bound_to_collide(self):
        """A fixed suggestion for a globally unique field works exactly once,
        for the first company ever to sign up."""
        response = self.client.get(reverse('signup'))

        self.assertNotContains(response, 'placeholder="picker"')
        self.assertNotContains(response, 'placeholder="admin"')
