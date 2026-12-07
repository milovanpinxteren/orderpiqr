"""Give an existing customer the settings profile a new signup now gets.

Customers created before the profile existed inherit the global defaults,
which are tuned for a warehouse that scans barcodes. A merchant whose products
carry none is left with picklist search off (so an order that will not scan
cannot be opened at all), short pick off (so a line that cannot be found has no
honest ending) and picklists sorted by a shelf location nobody has filled in.

Deliberately a command and not a migration: it changes how a live warehouse
behaves, so it should happen when someone decides it should, for a customer
they name, and not silently on the next deploy.

    python manage.py apply_onboarding_defaults --customer 539
    python manage.py apply_onboarding_defaults --customer 539 --apply
    python manage.py apply_onboarding_defaults --customer 539 --apply --overwrite
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from orderpiqrApp.models import Customer, CustomerSettingValue, SettingDefinition
from orderpiqrApp.onboarding import NEW_CUSTOMER_SETTINGS, apply_new_customer_defaults


class Command(BaseCommand):
    help = ("Apply the new-customer settings profile to an existing customer. "
            "Reports only unless --apply is given.")

    def add_arguments(self, parser):
        parser.add_argument(
            '--customer', required=True,
            help='Customer id, or an exact customer name.')
        parser.add_argument(
            '--apply', action='store_true',
            help='Persist the changes. Without it the command only reports.')
        parser.add_argument(
            '--overwrite', action='store_true',
            help='Also replace values this customer has already chosen. '
                 'Off by default: their own choices outrank the profile.')

    def handle(self, *args, **options):
        customer = self._resolve_customer(options['customer'])
        apply_changes = options['apply']
        overwrite = options['overwrite']

        definitions = {
            definition.key: definition
            for definition in SettingDefinition.objects.filter(
                key__in=NEW_CUSTOMER_SETTINGS)
        }
        current = {
            value.definition.key: value.value
            for value in (CustomerSettingValue.objects
                          .filter(customer=customer,
                                  definition__key__in=NEW_CUSTOMER_SETTINGS)
                          .select_related('definition'))
        }

        self.stdout.write(f'Customer {customer.pk}: {customer.name}')
        planned = []
        for key, target in NEW_CUSTOMER_SETTINGS.items():
            if key not in definitions:
                self.stdout.write(f'  {key}: no such setting on this '
                                  f'deployment, skipping')
                continue
            if key not in current:
                planned.append(key)
                self.stdout.write(
                    f'  {key}: unset (inheriting '
                    f'{definitions[key].default_value!r}) -> {target!r}')
            elif current[key] != target:
                if overwrite:
                    planned.append(key)
                    self.stdout.write(
                        f'  {key}: {current[key]!r} -> {target!r}')
                else:
                    self.stdout.write(
                        f'  {key}: {current[key]!r} already chosen, keeping '
                        f'(use --overwrite to replace)')
            else:
                self.stdout.write(f'  {key}: already {target!r}')

        if not planned:
            self.stdout.write(self.style.SUCCESS('Nothing to change.'))
            return

        if not apply_changes:
            self.stdout.write(self.style.WARNING(
                f'Would change {len(planned)} setting(s). '
                f'Re-run with --apply to persist.'))
            return

        with transaction.atomic():
            written = apply_new_customer_defaults(customer, overwrite=overwrite)
        self.stdout.write(self.style.SUCCESS(
            f'Applied {len(written)} setting(s): {sorted(written)}'))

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
