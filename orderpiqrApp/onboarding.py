"""What a brand-new merchant gets handed on their first day.

Two things, both of which were missing. The settings a warehouse needs before
it can pick anything at all, and one email explaining where picking actually
happens — because it happens on a phone, and nothing in the product said so.
"""
import logging

from django.conf import settings
from django.urls import reverse
from django.utils.translation import gettext_lazy as _

from orderpiqrApp.emails import send_templated_mail

logger = logging.getLogger(__name__)

# Written as per-customer overrides for customers we create from now on.
#
# Deliberately NOT changed on SettingDefinition.default_value: every customer
# without an override inherits that, including Healthy Fridge, who are the only
# merchant currently picking at volume. Moving a global default would silently
# change live picking behaviour for a warehouse that never asked for it, which
# is a far worse failure than a new merchant having to flip a switch.
#
# picklist_search_enabled and short_pick_enabled are both documented as "off
# unless asked for", and that is right for an established warehouse. For a
# merchant on day one it inverts: a store whose products carry no barcodes has
# nothing to scan, so search is the only way to open an order, and a short is
# the only honest way to finish one when an item cannot be found. Signing up is
# the ask.
#
# picklist_sorting is set to 'original' because a new catalogue has no shelf
# locations, and sorting a picklist by an empty field produces an arbitrary
# order that looks broken to the person holding the phone.
NEW_CUSTOMER_SETTINGS = {
    'orderpicking_enabled': 'true',
    'picklist_search_enabled': 'true',
    'short_pick_enabled': 'true',
    'picklist_sorting': 'original',
}


def apply_new_customer_defaults(customer, overwrite=False):
    """Write the starting profile for `customer`. Returns {key: value} written.

    Existing values are left alone unless `overwrite` — a merchant who has
    already chosen something must keep it, and this runs on paths that can be
    retried. A key with no SettingDefinition row is skipped rather than
    failing: the definitions are database rows seeded per deployment, so a
    setting that exists in production need not exist on a fresh install.
    """
    from orderpiqrApp.models import CustomerSettingValue, SettingDefinition

    definitions = {
        definition.key: definition
        for definition in SettingDefinition.objects.filter(
            key__in=NEW_CUSTOMER_SETTINGS)
    }

    written = {}
    for key, value in NEW_CUSTOMER_SETTINGS.items():
        definition = definitions.get(key)
        if definition is None:
            logger.info("No SettingDefinition for %s; nothing to override", key)
            continue

        existing, created = CustomerSettingValue.objects.get_or_create(
            customer=customer, definition=definition,
            defaults={'value': value})
        if created:
            written[key] = value
        elif overwrite and existing.value != value:
            existing.value = value
            existing.save(update_fields=['value'])
            written[key] = value

    if written:
        logger.info("Applied onboarding settings to customer %s: %s",
                    customer.pk, written)
    return written


def send_onboarding_email(customer, admin_user, picker_user=None,
                          language=None):
    """Mail a freshly signed-up merchant how to get their picker working.

    True when a mail went out. Guarded on the admin having an address — it is
    optional at signup — and deliberately sent to the admin only: the picker
    cannot act on any of it, and the picker's own way in is a QR the admin has
    to print.
    """
    if not admin_user or not admin_user.email:
        return False

    try:
        context = {
            'company': customer.name,
            'admin_username': admin_user.get_username(),
            'picker_username': (picker_user.get_username()
                                if picker_user else None),
            'app_url': settings.APP_BASE_URL,
            'picker_access_url': (
                f"{settings.APP_BASE_URL}{reverse('manage_profile')}"),
        }
        # Left uninterpolated on purpose: `%` on a lazy string resolves it in
        # whatever language is active here, which is the request's at signup
        # and nothing at all from a command. send_templated_mail interpolates
        # it inside the recipient's language instead.
        subject = _("OrderPiqr is ready for %(company)s")
        subject_params = {'company': customer.name}
    except Exception:
        # Reached from signup, which has already created the account. Nothing
        # that happens while composing a welcome mail may turn that into an
        # error page for a merchant whose company now exists.
        logger.exception("Could not compose the onboarding email for "
                         "customer %s", getattr(customer, 'pk', None))
        return False

    sent = send_templated_mail(
        to=admin_user.email,
        subject=subject,
        template='email/onboarding.txt',
        context=context,
        language=language,
        subject_params=subject_params,
    )
    if sent:
        logger.info("Onboarding email sent to customer %s", customer.pk)
    return sent
