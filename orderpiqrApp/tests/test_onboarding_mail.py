"""The email a self-signed-up merchant was never sent.

Four companies signed up in two weeks and the product said nothing to any of
them. One of them, a fashion store whose products carry no barcodes, has an
admin who logged in once and a picker who has never opened the app — while
orders piled up in a queue nobody knew was there. These tests cover the mail
that now goes out, and above all that it can never cost somebody their signup.
"""
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import Group, User
from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils.translation import activate

from orderpiqrApp.emails import resolve_language, send_templated_mail
from orderpiqrApp.models import Customer, UserProfile
from orderpiqrApp.onboarding import send_onboarding_email


def signup_payload(**overrides):
    payload = {
        'company_name': 'Atelier Test',
        'admin_email': 'owner@atelier.example',
        'admin_profile_username': 'owner',
        'admin_password1': 'quilted-lantern-74',
        'admin_password2': 'quilted-lantern-74',
        'picker_email': 'picker@atelier.example',
        'picker_profile_username': 'picker',
        'picker_password1': 'folded-harbour-51',
        'picker_password2': 'folded-harbour-51',
    }
    payload.update(overrides)
    return payload


class SignupSendsOnboardingMailTests(TestCase):
    def setUp(self):
        activate('en')
        Group.objects.get_or_create(name='companyadmin')
        Group.objects.get_or_create(name='orderpicker')

    def test_signing_up_sends_exactly_one_mail_to_the_admin(self):
        response = self.client.post(reverse('signup'), signup_payload())

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['owner@atelier.example'])

    def test_the_mail_says_where_picking_happens(self):
        """The one thing the product never told a new merchant: picking is on a
        phone, and the way in is a QR the admin has to print."""
        self.client.post(reverse('signup'), signup_payload())

        body = mail.outbox[0].body
        self.assertIn('picker', body)
        self.assertIn(reverse('manage_profile'), body)
        self.assertIn('Atelier Test', mail.outbox[0].subject)

    def test_the_invitation_to_reply_reaches_a_real_inbox(self):
        """The mail asks the merchant to reply, but it is sent from a noreply
        address — the whole point of contacting a stranded signup is that they
        can answer."""
        self.client.post(reverse('signup'), signup_payload())

        sent = mail.outbox[0]
        self.assertIn('reply', sent.body.lower())
        self.assertEqual(sent.reply_to, [settings.SUPPORT_EMAIL])
        self.assertNotIn('noreply', sent.reply_to[0])

    def test_it_warns_that_codeless_products_cannot_be_scanned(self):
        self.client.post(reverse('signup'), signup_payload())

        self.assertIn('without a SKU or a barcode', mail.outbox[0].body)

    def test_a_dead_mail_server_does_not_cost_the_merchant_their_account(self):
        with patch('orderpiqrApp.emails.EmailMultiAlternatives.send',
                   side_effect=OSError('connection refused')):
            response = self.client.post(reverse('signup'), signup_payload())

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(Customer.objects.filter(name='Atelier Test').exists())
        self.assertTrue(User.objects.filter(username='owner').exists())

    def test_a_broken_template_does_not_cost_them_their_account_either(self):
        """send_templated_mail promises never to raise, rendering included."""
        with patch('orderpiqrApp.emails.render_to_string',
                   side_effect=ValueError('bad template')):
            response = self.client.post(reverse('signup'), signup_payload())

        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(User.objects.filter(username='owner').exists())

    def test_the_signup_language_is_the_mail_language(self):
        """A merchant who signed up in Dutch should not be welcomed in
        English. LocaleMiddleware has already resolved it on the request."""
        with patch('orderpiqrApp.onboarding.send_templated_mail',
                   return_value=True) as send:
            response = self.client.post(
                reverse('signup'), signup_payload(),
                HTTP_ACCEPT_LANGUAGE='nl')

        self.assertEqual(response.status_code, 302)
        self.assertEqual(send.call_args.kwargs['language'], 'nl')


class OnboardingMailUnitTests(TestCase):
    def setUp(self):
        activate('en')
        self.customer = Customer.objects.create(name='Codeless Co')
        self.admin = User.objects.create_user(
            username='boss', email='boss@codeless.example', password='x')
        UserProfile.objects.create(user=self.admin, customer=self.customer)

    def test_an_admin_without_an_address_is_not_mailed(self):
        self.admin.email = ''
        self.admin.save(update_fields=['email'])

        self.assertFalse(send_onboarding_email(self.customer, self.admin))
        self.assertEqual(len(mail.outbox), 0)

    def test_a_missing_url_name_is_logged_not_raised(self):
        """Composing the mail must not raise into a signup that has already
        created the company."""
        with patch('orderpiqrApp.onboarding.reverse',
                   side_effect=Exception('no such url')):
            self.assertFalse(send_onboarding_email(self.customer, self.admin))
        self.assertEqual(len(mail.outbox), 0)

    def test_the_picker_username_is_optional(self):
        self.assertTrue(send_onboarding_email(self.customer, self.admin))
        self.assertEqual(len(mail.outbox), 1)


class LanguageResolutionTests(TestCase):
    """A worker, a webhook and a command have no user language; inheriting
    whatever was last active would mail a merchant in a stranger's language."""

    def test_a_supported_language_is_kept(self):
        self.assertEqual(resolve_language('nl'), 'nl')
        self.assertEqual(resolve_language('pl'), 'pl')

    def test_a_regional_variant_falls_back_to_its_base_catalog(self):
        self.assertEqual(resolve_language('de-at'), 'de')

    def test_an_unknown_or_missing_language_falls_back_to_the_default(self):
        self.assertEqual(resolve_language('zz'), 'en')
        self.assertEqual(resolve_language(''), 'en')
        self.assertEqual(resolve_language(None), 'en')


class SendTemplatedMailTests(TestCase):
    def test_no_recipient_means_no_send(self):
        self.assertFalse(send_templated_mail(
            to='', subject='x', template='email/onboarding.txt', context={}))
        self.assertFalse(send_templated_mail(
            to=[None, ''], subject='x',
            template='email/onboarding.txt', context={}))
        self.assertEqual(len(mail.outbox), 0)
