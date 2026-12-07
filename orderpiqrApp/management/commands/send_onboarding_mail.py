"""Send the onboarding mail to a merchant who signed up before it existed.

The mail now goes out automatically on self-signup, but four companies signed
up in the two weeks before that and received nothing at all — which is most of
why one of them has a queue of orders and a picker who has never opened the
app. This is how they get it after the fact.

Reports only unless --send is given, and refuses to mail the same merchant
twice unless --force: the one thing worse than never contacting a stranded
merchant is contacting them repeatedly.

    python manage.py send_onboarding_mail --customer 539
    python manage.py send_onboarding_mail --customer 539 --language nl
    python manage.py send_onboarding_mail --customer 539 --customer 538 --send
"""
from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.utils import translation

from orderpiqrApp.emails import resolve_language
from orderpiqrApp.models import Customer, EmailLog
from orderpiqrApp.onboarding import send_onboarding_email


def _user_in_group(customer, group):
    return (User.objects
            .filter(userprofile__customer=customer, groups__name=group)
            .order_by('pk')
            .first())


def _subject_for(customer, language):
    """The subject the mail will carry, rendered in the language it will be
    sent in — which is what makes it usable as an 'already sent' key."""
    from django.utils.translation import gettext as _
    with translation.override(resolve_language(language)):
        return _("OrderPiqr is ready for %(company)s") % {'company': customer.name}


class Command(BaseCommand):
    help = ("Send the onboarding mail to an existing customer's admin. "
            "Reports only unless --send is given.")

    def add_arguments(self, parser):
        parser.add_argument(
            '--customer', required=True, action='append',
            help='Customer id, or an exact customer name. Repeatable.')
        parser.add_argument(
            '--send', action='store_true',
            help='Actually send. Without it the command only reports.')
        parser.add_argument(
            '--language',
            help='Language to send in (e.g. nl). Defaults to %s, since an '
                 'existing customer carries no request language.'
                 % settings.LANGUAGE_CODE)
        parser.add_argument(
            '--force', action='store_true',
            help='Send even if this merchant was already mailed.')

    def handle(self, *args, **options):
        customers = [self._resolve_customer(value)
                     for value in options['customer']]
        send = options['send']
        language = options['language']
        force = options['force']

        # The duplicate guard below reads EmailLog, and EmailLog is written by
        # LoggingSMTPBackend as it sends. On a deployment configured with any
        # other backend nothing is recorded, so re-running this command would
        # mail the same merchant again — say so rather than letting the guard
        # look like it is working.
        if 'LoggingSMTPBackend' not in (settings.EMAIL_BACKEND or ''):
            self.stdout.write(self.style.WARNING(
                f'EMAIL_BACKEND is {settings.EMAIL_BACKEND!r}, which does not '
                f'record sends in EmailLog — the already-mailed check cannot '
                f'be trusted on this deployment.'))

        sendable, skipped = [], 0
        for customer in customers:
            admin = _user_in_group(customer, 'companyadmin')
            picker = _user_in_group(customer, 'orderpicker')
            subject = _subject_for(customer, language)

            self.stdout.write(f'Customer {customer.pk}: {customer.name}')
            if admin is None or not admin.email:
                self.stdout.write(self.style.WARNING(
                    '  no admin with an email address — cannot mail'))
                skipped += 1
                continue

            already = EmailLog.objects.filter(
                to_emails__icontains=admin.email, subject=subject,
                status='sent').exists()
            self.stdout.write(f'  admin:    {admin.get_username()} <{admin.email}>')
            self.stdout.write(f'  picker:   '
                              f'{picker.get_username() if picker else "none"}')
            self.stdout.write(f'  language: {resolve_language(language)}')
            self.stdout.write(f'  subject:  {subject}')

            if already and not force:
                self.stdout.write(self.style.WARNING(
                    '  already mailed this subject — skipping '
                    '(use --force to send again)'))
                skipped += 1
                continue
            if already:
                self.stdout.write(self.style.WARNING(
                    '  already mailed, sending again because --force'))
            sendable.append((customer, admin, picker))

        if not sendable:
            self.stdout.write(self.style.SUCCESS(
                f'Nothing to send ({skipped} skipped).'))
            return

        if not send:
            self.stdout.write(self.style.WARNING(
                f'Would mail {len(sendable)} merchant(s), {skipped} skipped. '
                f'Re-run with --send to actually send.'))
            return

        sent, failed = 0, []
        for customer, admin, picker in sendable:
            if send_onboarding_email(customer, admin, picker, language=language):
                sent += 1
                self.stdout.write(self.style.SUCCESS(
                    f'  sent to {admin.email} ({customer.name})'))
            else:
                failed.append(customer.name)
                self.stdout.write(self.style.ERROR(
                    f'  FAILED for {customer.name} — see the log and EmailLog'))

        self.stdout.write(self.style.SUCCESS(
            f'Sent {sent} mail(s), {skipped} skipped'
            + (f', {len(failed)} failed: {failed}' if failed else '')))

    def _resolve_customer(self, identifier):
        if identifier.isdigit():
            customer = Customer.objects.filter(pk=int(identifier)).first()
            if customer is not None:
                return customer
        matches = list(Customer.objects.filter(name=identifier)[:2])
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise CommandError(
                f'More than one customer is named {identifier!r}; use the id.')
        raise CommandError(f'No customer matching {identifier!r}.')
