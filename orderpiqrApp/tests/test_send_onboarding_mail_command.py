"""Mailing a merchant who signed up before the onboarding mail existed.

The guard that matters is the duplicate one. These four merchants have been
sitting unmailed for weeks; the only thing worse than never contacting a
stranded merchant is contacting them twice because a command was re-run.
"""
from io import StringIO

from django.contrib.auth.models import Group, User
from django.core import mail
from django.core.management import CommandError, call_command
from django.test import TestCase

from orderpiqrApp.models import Customer, EmailLog, UserProfile


class SendOnboardingMailCommandTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Atelier Stranded')
        admin_group, _ = Group.objects.get_or_create(name='companyadmin')
        picker_group, _ = Group.objects.get_or_create(name='orderpicker')
        self.admin = User.objects.create_user(
            username='owner', email='owner@stranded.example', password='x')
        self.admin.groups.add(admin_group)
        UserProfile.objects.create(user=self.admin, customer=self.customer)
        self.picker = User.objects.create_user(
            username='picker', email='p@stranded.example', password='x')
        self.picker.groups.add(picker_group)
        UserProfile.objects.create(user=self.picker, customer=self.customer)

    def run_command(self, *args):
        out = StringIO()
        call_command('send_onboarding_mail', *args, stdout=out, stderr=out)
        return out.getvalue()

    def log_a_previous_send(self, language=None):
        """What LoggingSMTPBackend would have written on a real send."""
        from django.utils import translation
        from django.utils.translation import gettext
        from orderpiqrApp.emails import resolve_language
        with translation.override(resolve_language(language)):
            subject = gettext("OrderPiqr is ready for %(company)s") % {
                'company': self.customer.name}
        return EmailLog.objects.create(
            subject=subject, from_email='noreply@orderpiqr.nl',
            to_emails=self.admin.email, status='sent')

    def test_reporting_sends_nothing(self):
        output = self.run_command('--customer', str(self.customer.pk))

        self.assertEqual(len(mail.outbox), 0)
        self.assertIn('Would mail 1', output)
        self.assertIn('owner@stranded.example', output)

    def test_sending_mails_the_admin_only(self):
        self.run_command('--customer', str(self.customer.pk), '--send')

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['owner@stranded.example'])
        self.assertIn('Atelier Stranded', mail.outbox[0].subject)

    def test_a_backend_that_does_not_record_sends_is_called_out(self):
        """The guard reads EmailLog, which only LoggingSMTPBackend writes. The
        tests run on locmem, so this is also why the 'already mailed' cases
        below seed EmailLog directly instead of sending twice."""
        output = self.run_command('--customer', str(self.customer.pk))

        self.assertIn('does not record sends', output)

    def test_force_overrides_the_duplicate_guard(self):
        self.log_a_previous_send()

        output = self.run_command('--customer', str(self.customer.pk),
                                  '--send', '--force')

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('because --force', output)

    def test_a_language_is_honoured(self):
        self.run_command('--customer', str(self.customer.pk),
                         '--language', 'nl', '--send')

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('klaar', mail.outbox[0].subject)

    def test_an_admin_without_an_address_is_reported_not_crashed(self):
        self.admin.email = ''
        self.admin.save(update_fields=['email'])

        output = self.run_command('--customer', str(self.customer.pk), '--send')

        self.assertEqual(len(mail.outbox), 0)
        self.assertIn('cannot mail', output)

    def test_several_customers_in_one_run(self):
        other = Customer.objects.create(name='Second Stranded')
        admin = User.objects.create_user(
            username='owner2', email='owner2@second.example', password='x')
        admin.groups.add(Group.objects.get(name='companyadmin'))
        UserProfile.objects.create(user=admin, customer=other)

        self.run_command('--customer', str(self.customer.pk),
                         '--customer', str(other.pk), '--send')

        self.assertEqual(sorted(m.to[0] for m in mail.outbox),
                         ['owner2@second.example', 'owner@stranded.example'])

    def test_an_unknown_customer_is_an_error_before_anything_is_sent(self):
        with self.assertRaises(CommandError):
            self.run_command('--customer', 'No Such Company', '--send')
        self.assertEqual(len(mail.outbox), 0)

    def test_a_merchant_already_mailed_is_skipped(self):
        """Keyed on EmailLog so it survives a process restart — the command
        will be run more than once, by hand, probably days apart."""
        self.log_a_previous_send()

        output = self.run_command('--customer', str(self.customer.pk), '--send')

        self.assertEqual(len(mail.outbox), 0)
        self.assertIn('already mailed', output)

    def test_the_guard_is_per_language_subject(self):
        """A Dutch send is a different subject line, so an English send must
        not silently suppress it."""
        self.log_a_previous_send(language='en')

        self.run_command('--customer', str(self.customer.pk),
                         '--language', 'nl', '--send')

        self.assertEqual(len(mail.outbox), 1)
