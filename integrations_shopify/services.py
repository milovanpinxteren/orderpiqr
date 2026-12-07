"""Shop provisioning and connect-time product sync."""

import logging
import secrets

from django.contrib.auth.models import Group, User
from django.db import transaction
from django.utils import timezone

from integrations.models import Connection
# Full-catalog sync lives in the integrations core; re-exported here because
# this module has historically been its import path.
from integrations.services.catalog import enqueue_product_sync, sync_products  # noqa: F401
from integrations_shopify.client import ShopifyClient
from integrations_shopify.emails import send_welcome_email
from integrations_shopify.models import ShopifyShop
from orderpiqrApp.models import Customer, UserProfile

logger = logging.getLogger(__name__)

SHOP_INFO_QUERY = """
{ shop { name email myshopifyDomain } }
"""

SUBSCRIPTION_QUERY = """
{ currentAppInstallation { activeSubscriptions { name status currentPeriodEnd } } }
"""

SUBSCRIPTION_CHECK_INTERVAL = timezone.timedelta(hours=1)


def check_subscription(shop, force=False):
    """Refresh the cached Managed Pricing subscription state (throttled).

    Returns True when an active subscription exists (trials are ACTIVE in
    Shopify's model). On API failure the last known state is kept — billing
    checks must never take the console or sync down."""
    fresh = (shop.subscription_checked_at is not None
             and timezone.now() - shop.subscription_checked_at < SUBSCRIPTION_CHECK_INTERVAL)
    if fresh and not force:
        return shop.subscription_status == 'active'

    client = ShopifyClient(shop)
    try:
        subs = (client.graphql(SUBSCRIPTION_QUERY)
                ['currentAppInstallation']['activeSubscriptions'])
    except Exception:
        logger.exception("Subscription check failed for %s", shop.shop_domain)
        return shop.subscription_status == 'active'

    if subs:
        shop.subscription_status = 'active'
        shop.subscription_plan = subs[0].get('name') or ''
    else:
        shop.subscription_status = 'none'
        shop.subscription_plan = ''
    shop.subscription_checked_at = timezone.now()
    shop.save(update_fields=[
        'subscription_status', 'subscription_plan', 'subscription_checked_at'])
    return shop.subscription_status == 'active'


@transaction.atomic
def provision_shop(shop_domain):
    """Get or create the Customer + Connection + ShopifyShop for a shop.

    Called on first embedded-app load after installation. Also (re)activates
    a previously uninstalled shop."""
    shop = (ShopifyShop.objects
            .filter(shop_domain=shop_domain)
            .select_related('connection', 'connection__customer')
            .first())
    if shop:
        if shop.uninstalled_at:
            shop.uninstalled_at = None
            shop.save(update_fields=['uninstalled_at'])
            shop.connection.status = 'active'
            shop.connection.save(update_fields=['status'])
        return shop, False

    store_name = shop_domain.replace('.myshopify.com', '')
    customer = Customer.objects.create(
        name=store_name,
        description=f"Created via Shopify install ({shop_domain})",
    )
    connection = Connection.objects.create(
        customer=customer,
        platform='shopify',
        name=store_name,
        status='pending',  # active once token exchange succeeds
        auto_provisioned=True,
    )
    shop = ShopifyShop.objects.create(connection=connection, shop_domain=shop_domain)

    _provision_users(customer, store_name)
    logger.info("Provisioned new customer %s for shop %s", customer.pk, shop_domain)
    return shop, True


def _create_group_user(customer, base, group, email=''):
    """Create a user in `group` for `customer` with a unique username derived
    from `base` and a random password (the merchant sets a real one later).

    `email` matters more than it looks: a user with no address can never
    receive a password reset, so a self-install admin whose random password
    nobody ever saw would be locked out of orderpiqr.nl permanently. It is
    filled in from the shop's own email as soon as token exchange tells us
    what that is (see `activate_shop`).
    """
    username = base
    suffix = 2
    while User.objects.filter(username=username).exists():
        username = f"{base}{suffix}"
        suffix += 1
    user = User.objects.create_user(
        username=username, email=email, password=secrets.token_urlsafe(16))
    user.groups.add(group)
    UserProfile.objects.create(user=user, customer=customer)
    return user


def _provision_users(customer, store_name):
    """Create the companyadmin and orderpicker users, mirroring signup.
    Passwords are random; the merchant sets real ones from the console."""
    admin_group, _ = Group.objects.get_or_create(name='companyadmin')
    picker_group, _ = Group.objects.get_or_create(name='orderpicker')
    _create_group_user(customer, f"{store_name}_admin", admin_group)
    _create_group_user(customer, f"{store_name}_picker", picker_group)


def admin_user_for(customer):
    """The customer's companyadmin account (the oldest, if several)."""
    return (User.objects
            .filter(userprofile__customer=customer, groups__name='companyadmin')
            .order_by('pk')
            .first())


def backfill_user_emails(shop):
    """Give the auto-provisioned users the shop's email address.

    Only fills blanks: once a merchant has set a real address on an account we
    never overwrite it, and a shop linked to a pre-existing OrderPiqr account
    must keep that account's own addresses.
    """
    if not shop.shop_email or not shop.connection.auto_provisioned:
        return 0
    return (User.objects
            .filter(userprofile__customer=shop.connection.customer, email='')
            .update(email=shop.shop_email[:254]))


def ensure_picker_user(customer, base_name):
    """Return the customer's first orderpicker user, creating one when the
    account has none (e.g. a pre-Shopify account that never used pickers)."""
    picker = (User.objects
              .filter(userprofile__customer=customer, groups__name='orderpicker')
              .order_by('pk')
              .first())
    if picker:
        return picker
    picker_group, _ = Group.objects.get_or_create(name='orderpicker')
    return _create_group_user(customer, f"{base_name}_picker", picker_group)


def activate_shop(shop):
    """Mark the connection active and store shop metadata (post token
    exchange), then make sure the catalog is linked."""
    client = ShopifyClient(shop)
    try:
        info = client.graphql(SHOP_INFO_QUERY)['shop']
        shop.shop_name = info.get('name') or ''
        shop.shop_email = info.get('email') or ''
        shop.save(update_fields=['shop_name', 'shop_email'])
    except Exception:
        logger.exception("Could not fetch shop info for %s", shop.shop_domain)

    connection = shop.connection
    if connection.status != 'active' or connection.paused_reason:
        connection.status = 'active'
        # The shop answered, so whatever stopped the worker polling it is over
        # — a frozen shop paid up, or a locked one released. Leaving the reason
        # behind would leave a permanent accusation on a healthy connection.
        connection.paused_reason = ''
        connection.save(update_fields=['status', 'paused_reason'])

    # Now that we know the shop's email, make the accounts reachable: an
    # address to reset to, and a mail telling the merchant how.
    backfill_user_emails(shop)
    send_welcome_email(shop)

    check_subscription(shop, force=True)


@transaction.atomic
def link_to_existing_account(shop, target_customer):
    """Re-attach a connection to an existing OrderPiqr customer.

    Used when a merchant who already has an orderpiqr.nl account installed
    the app (which auto-provisioned a throwaway Customer). Imported artifacts
    tied to the old customer are discarded; the catalog is re-synced against
    the target customer's products afterwards (by the caller).
    """
    from orderpiqrApp.models import Order

    connection = shop.connection
    old_customer = connection.customer
    if old_customer.pk == target_customer.pk:
        return connection

    # Discard imported orders that were never picked, plus all links —
    # they reference the old customer's products.
    order_ids = list(connection.order_links.values_list('order_id', flat=True))
    connection.order_links.all().delete()
    Order.objects.filter(
        order_id__in=order_ids, status__in=['draft', 'queued', 'cancelled'],
    ).delete()
    connection.product_links.all().delete()

    # Drop the event history too: poll dedupe rows (poll-order-*) would
    # otherwise block the discarded orders from ever being re-imported for
    # the new customer. Resetting the poll cursor makes the worker re-import
    # recent open orders, same as on a fresh install.
    connection.inbox.all().delete()
    shop.last_synced_at = None
    shop.save(update_fields=['last_synced_at'])

    was_auto = connection.auto_provisioned
    connection.customer = target_customer
    connection.auto_provisioned = False
    connection.save(update_fields=['customer', 'auto_provisioned', 'updated_at'])

    if was_auto and not old_customer.picklist_set.exists():
        # Throwaway account was never used: remove it and its auto users.
        for profile in UserProfile.objects.filter(customer=old_customer).select_related('user'):
            profile.user.delete()
        old_customer.delete()
        logger.info("Removed auto-provisioned customer %s after linking shop %s",
                    old_customer.pk, shop.shop_domain)

    logger.info("Linked shop %s to existing customer %s",
                shop.shop_domain, target_customer.pk)
    return connection


@transaction.atomic
def redact_shop(connection, inbox_row=None):
    """Erase everything we hold about a shop (Shopify's shop/redact, which
    arrives 48h or more after the app is uninstalled).

    The tenant behind the connection is not always the shop's own throwaway
    account. A merchant who already has an OrderPiqr account can link the app
    to it (`link_to_existing_account`), and KidsDream.ch did exactly that:
    deleting the connection outright then took a live customer's order links
    and event history with it, leaving 4,779 products and two in-progress
    picks behind with no write-back path and nothing in the portal to explain
    where the integration went. So the shop's data goes either way, but a
    connection owned by a real tenant survives as a scrubbed, disconnected
    row. Idempotent: a redelivery finds nothing left to erase.
    """
    from integrations.services.intake import cancel_open_orders

    shop = getattr(connection, 'shopify_shop', None)
    domain = shop.shop_domain if shop else '(already redacted)'

    # Open picks can no longer be reported back to a shop that is gone, and
    # uninstall does not always reach us — close them before deleting the
    # links they are found by.
    cancelled = cancel_open_orders(connection, reason='shop data redacted')

    connection.order_links.all().delete()
    connection.product_links.all().delete()
    connection.outbox.all().delete()
    connection.sync_jobs.all().delete()
    connection.inbox.all().delete()
    if inbox_row is not None:
        # The shop/redact event was deleted with the rest of the inbox; mirror
        # what Model.delete() does so the worker knows not to save it again.
        inbox_row.pk = None
    if shop is not None:
        shop.delete()  # domain, tokens, scopes, shop name and email

    if connection.auto_provisioned:
        # The install's own throwaway tenant: nothing of the merchant's lives
        # on this side, so the connection goes too.
        connection.delete()
        logger.info("shop/redact: erased %s and deleted its auto-provisioned "
                    "connection (%s open orders cancelled)", domain, cancelled)
        return

    connection.name = 'Shopify store (redacted)'
    connection.status = 'disconnected'
    connection.save(update_fields=['name', 'status', 'updated_at'])
    logger.info("shop/redact: erased %s, kept connection %s for customer %s "
                "(%s open orders cancelled)",
                domain, connection.pk, connection.customer_id, cancelled)
