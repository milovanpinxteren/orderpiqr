"""The merchant-facing view of a connection's product links, and the two
manual repairs a merchant can make.

Three populations matter and must not be conflated. A variant is *scannable*
when it resolved to a product carrying a code that exists on a physical label.
It is a *placeholder* when it resolved to a product whose code OrderPiqr
invented from the variant id, because the variant carried no SKU and no barcode
— pickable, but nothing in the warehouse bears that code. It is *unresolved*
only under the ``hold``/``skip`` unknown-product policies, where no product is
created at all.

Shared by the Shopify embedded console and the WooCommerce portal console: the
rule for what may be mapped to what exists once, so the two cannot drift.
"""

from django.db import transaction
from django.db.models import Count, Q

from integrations.models import ProductLink, SyncJob
from integrations.services.intake import PLACEHOLDER_MATCH
from orderpiqrApp.utils.products import (
    code_conflict, resolve_product, set_primary_code,
)


class MappingError(Exception):
    """A repair the merchant asked for cannot be applied. ``reason`` is a
    stable machine string; each console renders its own wording, so no
    user-facing text lives in this layer."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


# ---- reading ---------------------------------------------------------------

def placeholder_links(connection):
    """Variants whose product exists but has no code anyone can scan.

    Mirrors ``intake.code_is_placeholder``: a product that has since gained a
    barcode alias is scannable again and drops out of this list, even though
    the link still records how it was created.
    """
    return (ProductLink.objects
            .filter(connection=connection,
                    match_method=PLACEHOLDER_MATCH,
                    product__isnull=False)
            .exclude(product__barcodes__isnull=False)
            .select_related('product')
            .order_by('title', 'external_variant_id'))


def unresolved_links(connection, limit=None):
    """Variants that matched no product at all."""
    links = (ProductLink.objects
             .filter(connection=connection, product__isnull=True)
             .order_by('title', 'external_variant_id'))
    return links[:limit] if limit else links


def linkage_summary(connection):
    """Counts for the console header.

    ``known`` is the number of variants this connection has *told us about*,
    not the size of the merchant's catalog — a variant we have never seen
    cannot be counted. The console says so rather than implying a total.
    """
    counts = (ProductLink.objects
              .filter(connection=connection)
              .aggregate(
                  known=Count('pk'),
                  linked=Count('pk', filter=Q(product__isnull=False)),
                  unresolved=Count('pk', filter=Q(product__isnull=True)),
                  locked=Count('pk', filter=Q(locked=True)),
              ))
    # Counted through the same queryset the list renders, so the number in the
    # header can never disagree with the rows underneath it.
    counts['placeholder'] = placeholder_links(connection).count()
    counts['scannable'] = counts['linked'] - counts['placeholder']
    return counts


def latest_sync_job(connection):
    """The job the console should be following.

    Tie-broken on pk: ``created_at`` alone is not a total order, and two jobs
    sharing a timestamp made the poller follow whichever row the database
    happened to return — showing the progress of a finished sync while the
    live one ran.
    """
    return (SyncJob.objects
            .filter(connection=connection, kind='product_sync')
            .order_by('-created_at', '-pk')
            .first())


def job_progress(job):
    """``job.as_dict()`` plus a percentage that cannot exceed 100.

    ``SyncJob.total`` is deliberately a floor that the sync corrects upward
    mid-run — an exact pre-count would walk the whole catalog twice over shared
    WordPress hosting — so ``processed`` can briefly overtake it between
    flushes.
    """
    if job is None:
        return None
    data = job.as_dict()
    total = job.total or 0
    data['percent'] = min(100, round(job.processed * 100 / total)) if total else None
    return data


# ---- repairing -------------------------------------------------------------

def _link_or_raise(connection, link_id):
    """Links are looked up *through* the connection, so a link id belonging to
    another tenant does not resolve — there is no path here that takes a bare
    primary key."""
    try:
        link_pk = int(link_id)
    except (TypeError, ValueError):
        raise MappingError('link_not_found')
    link = ProductLink.objects.filter(connection=connection, pk=link_pk).first()
    if link is None:
        raise MappingError('link_not_found')
    return link


def map_link_to_product(connection, link_id, product_code):
    """Point a variant at a product the customer already has.

    Both sides are scoped to this connection's customer, so a product code
    belonging to another tenant resolves to nothing. ``locked`` is set because
    a re-sync skips locked links entirely (see ``catalog.sync_products``) —
    without it the next sync would undo the merchant's work.
    """
    link = _link_or_raise(connection, link_id)
    code = str(product_code or '').strip()
    if not code:
        raise MappingError('product_not_found')
    product = resolve_product(connection.customer, code)
    if product is None:
        raise MappingError('product_not_found')

    link.product = product
    link.identifier_value = code
    link.match_method = 'manual'
    link.locked = True
    link.save(update_fields=['product', 'identifier_value', 'match_method',
                             'locked', 'updated_at'])
    return product


def assign_product_code(connection, link_id, new_code):
    """Give a product whose code OrderPiqr invented a real, scannable one.

    The invented code is dropped instead of being kept as an alias.
    ``set_primary_code`` retains the old primary so old labels keep scanning,
    but no label ever bore this one — the same rule
    ``intake.refresh_product_codes`` follows when the platform finally reports
    an identifier. A link that is not a placeholder keeps its old code as an
    alias, because that one may well be printed somewhere.
    """
    link = _link_or_raise(connection, link_id)
    product = link.product
    if product is None:
        raise MappingError('link_not_found')
    code = str(new_code or '').strip()[:255]
    if not code:
        raise MappingError('empty_code')
    if code == product.code:
        return product
    if code_conflict(connection.customer, code, exclude_product=product):
        raise MappingError('code_taken')

    was_placeholder = link.match_method == PLACEHOLDER_MATCH
    invented = product.code
    with transaction.atomic():
        set_primary_code(product, code)
        if was_placeholder:
            product.barcodes.filter(code=invented).delete()
        link.identifier_value = code
        link.match_method = 'manual'
        link.locked = True
        link.save(update_fields=['identifier_value', 'match_method', 'locked',
                                 'updated_at'])
    return product
