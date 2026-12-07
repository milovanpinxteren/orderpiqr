"""Pick-flow health: shared logic behind the manage health page and the
`/api/health/outcomes/` endpoint. Extracted so the two surfaces can never
drift apart on what "lost" or "the window" means — one answer to "what
actually happened", read from two places.
"""
from datetime import datetime, time, timedelta

from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.translation import gettext as _

from orderpiqrApp.utils.build_id import get_build_id

# The "picked" predicate, used wherever a quantity needs to be split by
# outcome (health counters, R4's per-line aggregates) — one definition so the
# two never compute "picked" two different ways.
PICKED_Q = Q(outcome='picked')


def health_window(params):
    """Resolve the dashboard's time window from a dict-like of query params
    (``request.GET`` or ``request.query_params`` both work).

    Returns (start, end, preset, label). Every number on the page is computed
    from this one window — the previous version filtered the event list by the
    dates but the tiles by a separate rolling 7 days, and ignored the filter
    entirely for stale picklists, so three parts of one screen could describe
    three different periods.

    The default is the last 24 hours rather than the calendar day: shifts run
    into the evening, and the question is almost always asked the next morning.
    """
    now = timezone.now()
    date_from = parse_date(params.get('date_from', '') or '')
    date_to = parse_date(params.get('date_to', '') or '')

    if date_from or date_to:
        start = (timezone.make_aware(datetime.combine(date_from, time.min))
                 if date_from else now - timedelta(days=365))
        end = (timezone.make_aware(datetime.combine(date_to, time.max))
               if date_to else now)
        return start, end, 'custom', _('custom range')

    preset = params.get('preset') or '24h'
    today = timezone.localdate(now)
    if preset == 'today':
        return (timezone.make_aware(datetime.combine(today, time.min)), now,
                'today', _('today'))
    if preset == 'yesterday':
        yesterday = today - timedelta(days=1)
        return (timezone.make_aware(datetime.combine(yesterday, time.min)),
                timezone.make_aware(datetime.combine(yesterday, time.max)),
                'yesterday', _('yesterday'))
    if preset == '7d':
        return now - timedelta(days=7), now, '7d', _('last 7 days')
    if preset == '30d':
        return now - timedelta(days=30), now, '30d', _('last 30 days')
    return now - timedelta(hours=24), now, '24h', _('last 24 hours')


def pick_outcomes(customer, start, end):
    """Did the work actually get recorded? The metric that measures real harm.

    Lines left pending on a list the client marked complete are picks the
    picker made and the server never stored. On 2026-10-11 that was 15.2% of
    all lines; nothing on the health page would have shown it.

    Lines left pending on a list that was *never* completed are the same harm
    through a second door, and this function used to miss them entirely: only
    completion resolves pending rows to lost, so an abandoned claim keeps its
    lines pending indefinitely and they counted as neither picked, short nor
    lost. At HF that was 385 lines over 37 lists while the page reported 0.12%
    unaccounted. They are now in `lines_lost` (identical harm) and also broken
    out as `lines_abandoned`, because the fix is a different one: a completion
    that never arrived is a client problem, a list nobody came back to is an
    operational one.

    Returns (outcomes, current_build) instead of mutating a view context, so
    both the HTML page and the API can call this the same way.
    """
    # Imported here (not at module level) to avoid a circular import: these
    # models import from orderpiqrApp.utils in turn.
    from orderpiqrApp.models import Device, PickList, ProductPick, abandoned_picklist_q

    picklists = PickList.objects.filter(
        customer=customer, pick_time__gte=start, pick_time__lte=end, archived=False)

    completed_ids = list(picklists.filter(successful=True).values_list('picklist_id', flat=True))
    # Disjoint from completed_ids by construction (successful=True vs NULL), so
    # the two can be concatenated below without double-counting a line.
    abandoned_ids = list(picklists.filter(abandoned_picklist_q())
                         .values_list('picklist_id', flat=True))
    total_lines = ProductPick.objects.filter(picklist__in=picklists).count()
    # Union on purpose: completion normally resolves pending rows to lost, but
    # a completion that bypassed the hooks (admin-direct ORM write) leaves them
    # pending — those are lost all the same, as are the pending rows on a list
    # that was abandoned before any completion could run.
    lost_lines = ProductPick.objects.filter(picklist__in=picklists).filter(
        Q(outcome='lost')
        | Q(outcome='pending', picklist_id__in=completed_ids + abandoned_ids)).count()
    abandoned_lines = ProductPick.objects.filter(
        picklist__in=picklists, outcome='pending', picklist_id__in=abandoned_ids).count()
    short_lines = ProductPick.objects.filter(
        picklist__in=picklists, outcome='short').count()

    # Was the work verified, or just asserted? Counted over picked rows whose
    # verification is known (scan_verified is NULL for everything recorded
    # before the column existed), so the percentage describes the rows it can
    # actually speak for instead of diluting itself with history.
    #
    # Split by *why* it was not verified, because one number was answering two
    # unrelated questions. A line asserted over an existing barcode is a
    # verification problem — scanner, label or habit — and worth chasing. A
    # line whose product carries no scannable code at all could not have been
    # scanned by anyone, so counting it as unverified made a barcode-less
    # merchant look like a compliance disaster: Fatma's catalogue would read
    # ~100% unverified while her pickers did nothing wrong.
    picked_rows = ProductPick.objects.filter(picklist__in=picklists, outcome='picked')
    verification = picked_rows.aggregate(
        verified=Count('pk', filter=Q(scan_verified=True)),
        unverified=Count('pk', filter=Q(scan_verified=False)),
        no_code=Count('pk', filter=Q(scan_verified=False,
                                     unverified_reason='no_scannable_code')),
        overridden=Count('pk', filter=Q(scan_verified=False,
                                        unverified_reason='override')),
    )
    verified_lines = verification['verified']
    unverified_lines = verification['unverified']
    no_code_lines = verification['no_code']
    override_lines = verification['overridden']
    known_verification = verified_lines + unverified_lines
    # Rows marked unverified before the reason column existed. Left explicit
    # rather than folded into either bucket: they are genuinely unknown, and
    # the override rate below excludes them for that reason.
    unattributed_lines = unverified_lines - no_code_lines - override_lines
    # Denominator is the lines that *could* have been scanned, so this stays
    # meaningful for a merchant with no barcodes instead of saturating.
    scannable_known = verified_lines + override_lines

    restarted = picklists.filter(notes__contains='Restarted by device')

    # Fleet facts for the same window, so every number on the page describes one
    # period. A device still on an older build matters because a half-rolled-out
    # deploy looks exactly like "the app broke this morning".
    devices_used = picklists.exclude(device__isnull=True).values('device_id').distinct().count()
    current_build = get_build_id()
    outcomes = {
        'lists_total': picklists.count(),
        'lists_completed': len(completed_ids),
        'lists_open': picklists.filter(successful__isnull=True).count(),
        'lists_abandoned': len(abandoned_ids),
        'lines_total': total_lines,
        'lines_short': short_lines,
        'lines_lost': lost_lines,
        'lines_lost_pct': round(100.0 * lost_lines / total_lines, 1) if total_lines else 0.0,
        'lines_abandoned': abandoned_lines,
        'lines_scan_verified': verified_lines,
        # Kept as it was, including its denominator: external consumers filter
        # on these two. The three fields below say *why*.
        'lines_unverified': unverified_lines,
        'lines_unverified_pct': (round(100.0 * unverified_lines / known_verification, 1)
                                 if known_verification else 0.0),
        'lines_no_scannable_code': no_code_lines,
        'lines_override': override_lines,
        'lines_unverified_unattributed': unattributed_lines,
        'lines_override_pct': (round(100.0 * override_lines / scannable_known, 1)
                               if scannable_known else 0.0),
        'lists_restarted': restarted.count(),
        'devices_used': devices_used,
        'devices_on_old_build': Device.objects.filter(
            customer=customer, last_login__gte=start, last_login__lte=end,
        ).exclude(last_build_id='').exclude(last_build_id=current_build).count(),
    }
    return outcomes, current_build


def build_pick_aggregates(order_ids):
    """One grouped query: how many units were picked/short/lost per
    (order, product), across that order's non-archived pick lists.

    Returns {(order_id, product_id): {'picked': n, 'short': n, 'lost': n}}.
    Deliberately a single query over all requested orders rather than one
    per order — this is what makes enriching a whole page of order lines
    cheap enough to do unconditionally (see OrderViewSet.get_serializer).
    """
    from orderpiqrApp.models import ProductPick

    rows = (ProductPick.objects
            .filter(picklist__order_id__in=order_ids, picklist__archived=False)
            .values('picklist__order_id', 'product_id')
            .annotate(
                picked=Coalesce(Sum('quantity', filter=PICKED_Q), 0),
                short=Coalesce(Sum('quantity', filter=Q(outcome='short')), 0),
                lost=Coalesce(Sum('quantity', filter=Q(outcome='lost')), 0),
            ))
    return {
        (row['picklist__order_id'], row['product_id']): {
            'picked': row['picked'],
            'short': row['short'],
            'lost': row['lost'],
        }
        for row in rows
    }
