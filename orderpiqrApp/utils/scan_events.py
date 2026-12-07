"""Best-effort recording of pick-flow health events (ScanEvent rows).

Health logging must NEVER break or slow down picking: every failure in here is
swallowed, and near-duplicate events (double-fired scanners, retrying clients)
are deduped server-side.
"""
import logging
from datetime import timedelta

from django.utils import timezone

from orderpiqrApp.models import ScanEvent

logger = logging.getLogger(__name__)

# Identical events inside this window are considered duplicates and skipped.
DEDUPE_WINDOW = timedelta(seconds=5)


def line_had_no_scannable_code(product):
    """True when nothing in the warehouse bears a code for this product.

    The question every hand-confirmed pick has to answer: was there a barcode
    the picker declined to scan, or none to scan at all? Answered here from the
    product rather than from the request, because the client must not be able
    to excuse its own overrides.

    A product we could not resolve answers False — "unscannable" is a claim
    about a specific catalogue row, and with no row there is nothing to prove
    it with, so the honest classification is the one that blames nobody's data.
    """
    if product is None:
        return False
    # Local import: integrations imports this app's models, so reaching the
    # other way at module level would close the cycle.
    from integrations.services.intake import code_is_placeholder
    try:
        return code_is_placeholder(product)
    except Exception:
        # Same contract as log_scan_event: classification is never worth
        # failing a pick over. But it is logged, unlike a lost health event:
        # if this ever starts throwing it throws for every pick, and the whole
        # override rate would quietly become fiction while looking healthy.
        logger.exception(
            "Could not classify product %s as scannable; recording the "
            "assertion as an override", getattr(product, 'pk', product))
        return False


def assertion_event_type(product):
    """Which ScanEvent a 'confirmed by hand' pick should be recorded as."""
    return 'unscannable_line' if line_had_no_scannable_code(product) else 'manual_override'


def unverified_reason_for(product):
    """ProductPick.unverified_reason for a pick a human asserted."""
    from orderpiqrApp.models import ProductPick
    if line_had_no_scannable_code(product):
        return ProductPick.UnverifiedReason.NO_SCANNABLE_CODE
    return ProductPick.UnverifiedReason.OVERRIDE


def log_scan_event(customer, device, event_type, scanned_code='', picklist_code='',
                   message='', reason='', severity=None, build_id='', client_ts=None):
    """Create a ScanEvent, best-effort.

    Returns the created ScanEvent, or None when the insert was skipped as a
    near-duplicate, or when anything at all went wrong.
    """
    try:
        scanned_code = str(scanned_code or '')[:255]
        picklist_code = str(picklist_code or '')[:255]
        message = str(message or '')[:2000]
        reason = str(reason or '')[:64]
        build_id = str(build_id or '')[:64]
        if severity not in dict(ScanEvent.SEVERITIES):
            severity = ScanEvent.DEFAULT_SEVERITY.get(event_type, 'warning')

        cutoff = timezone.now() - DEDUPE_WINDOW
        # `reason` is part of the key: the lifecycle and error types carry no
        # scanned_code, so without it a burst of genuinely different client
        # errors would collapse into a single row every 5 seconds.
        duplicate = ScanEvent.objects.filter(
            customer=customer,
            device=device,
            event_type=event_type,
            scanned_code=scanned_code,
            reason=reason,
            created_at__gte=cutoff,
        ).exists()
        if duplicate:
            return None

        return ScanEvent.objects.create(
            customer=customer,
            device=device,
            event_type=event_type,
            severity=severity,
            reason=reason,
            scanned_code=scanned_code,
            picklist_code=picklist_code,
            message=message,
            build_id=build_id,
            client_ts=client_ts,
        )
    except Exception:
        # Never let health logging take down the pick flow — but say so, or a
        # health page that has stopped being written to looks like a quiet
        # warehouse.
        logger.exception("Could not record %s scan event", event_type)
        return None


def log_auth_bounce(request, reason=None, message=''):
    """Record a picker being sent back to the name-entry or login screen.

    Best-effort by nature: at the moment of a bounce there is often no session
    and no resolvable device — that is what the bounce *is*. We attribute it
    from whatever remains (the authenticated user's customer, or a fingerprint
    registered to exactly one tenant) and skip it when nothing identifies the
    customer, rather than guessing.
    """
    try:
        # Imported here: utils.devices has no dependency on this module and
        # should not grow one.
        from orderpiqrApp.utils.devices import (
            get_customer, get_fingerprint, resolve_device_unauthenticated,
        )

        authenticated = getattr(request.user, 'is_authenticated', False)
        device = None
        customer = get_customer(request.user) if authenticated else None

        fingerprint = get_fingerprint(request)
        if fingerprint:
            resolved, ambiguous = resolve_device_unauthenticated(fingerprint)
            if resolved is not None and not ambiguous:
                device = resolved
                customer = customer or resolved.customer

        if customer is None:
            return None

        if reason is None:
            # An authenticated picker with no device row lost their local
            # identity (storage eviction); an unauthenticated one lost the
            # session itself. Very different fixes, so keep them apart.
            reason = 'device_unknown' if authenticated else 'session_lost'

        return log_scan_event(
            customer, device, 'auth_bounce', reason=reason,
            message=message or ('Device no longer recognised — picker sent to name entry'
                                if reason == 'device_unknown'
                                else 'No session — picker sent back to login'),
        )
    except Exception:
        # An auth bounce that cannot be recorded is the worst one to lose: this
        # event exists because "the app kicked me out" left no trace at all.
        logger.exception("Could not record auth bounce")
        return None
