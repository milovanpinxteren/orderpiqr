"""Order intake: the single place where external orders become OrderPiqr
Orders, regardless of platform."""

import logging

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from orderpiqrApp.models import Order, OrderLine, Product
from orderpiqrApp.utils.products import (
    add_alias_codes, code_conflict, resolve_product, set_primary_code,
)
from integrations.models import ExternalOrderLink, ProductLink

logger = logging.getLogger(__name__)

# ProductLink.match_method recorded when the variant carried no identifier at
# all and OrderPiqr had to invent the product code. Nothing in the warehouse
# is printed with such a code, so it must never be presented as a barcode.
PLACEHOLDER_MATCH = 'placeholder'


def _clip(value, limit):
    """External platforms allow longer text than our CharFields; clip instead
    of letting the DB reject the whole sync."""
    return (value or '')[:limit]


def _line_codes(line, config):
    """The line's identifier values, in chain order, empties dropped. Only the
    identifier types the connection matches on — ``variant_id`` and friends are
    internal platform ids, not anything printed on a box."""
    values = [
        str((line.identifiers or {}).get(id_type) or '').strip()
        for id_type in config['identifier_chain']
    ]
    return [value for value in values if value]


class UnresolvedLinesError(Exception):
    """Raised under the 'hold' unknown-product policy when one or more lines
    cannot be resolved to a Product."""

    def __init__(self, lines):
        self.lines = lines
        idents = ', '.join(
            (line.identifiers.get('barcode') or line.identifiers.get('sku')
             or line.external_variant_id or '?')
            for line in lines
        )
        super().__init__(f"Unresolved product identifiers: {idents}")


def resolve_line(connection, line, config):
    """Resolve an ExternalLine to a Product via ProductLink, falling back to
    the connection's identifier chain. Writes a ProductLink on first match."""
    link = (ProductLink.objects
            .filter(connection=connection,
                    external_variant_id=line.external_variant_id,
                    product__isnull=False)
            .select_related('product')
            .first())
    if link:
        return link.product

    for id_type in config['identifier_chain']:
        value = (line.identifiers or {}).get(id_type) or ''
        value = str(value).strip()
        if not value:
            continue
        product = resolve_product(connection.customer, value)
        if product:
            ProductLink.objects.update_or_create(
                connection=connection,
                external_variant_id=line.external_variant_id,
                defaults={
                    'product': product,
                    'external_product_id': line.external_product_id,
                    'identifier_value': _clip(value, 255),
                    'match_method': id_type,
                    'title': _clip(line.title, 255),
                },
            )
            return product
    return None


def _register_alias_codes(product, line, config):
    """Make the variant's *other* identifiers scannable too.

    A variant usually carries both an EAN and a SKU, but a product gets only
    the first one in the identifier chain as its primary code. The warehouse
    label is whichever the merchant happens to print, so a picker scanning the
    SKU of a barcode-coded product got "unknown product" on a catalog we
    imported ourselves.

    ``add_alias_codes`` drops the primary code and skips any code another
    product already owns, so this can never steal a code and send a picker to
    the wrong item.
    """
    codes = [code for code in _line_codes(line, config) if code != product.code]
    if not codes:
        return 0
    added, conflicts = add_alias_codes(product.customer, product, codes)
    if conflicts:
        logger.info("Alias codes skipped for product %s (owned elsewhere): %s",
                    product.code, conflicts)
    return added


def _external_code(connection, line, config):
    """The primary code an auto-created product gets, plus the match_method
    that records where it came from. Returns ``(code, match_method)``.

    A variant with no SKU and no barcode still has to be pickable — a fashion
    store that labels nothing would otherwise have its orders refused — so we
    invent a code from the platform variant id. That one is marked
    ``placeholder``: see ``code_is_placeholder``.
    """
    codes = _line_codes(line, config)
    if codes:
        return _clip(codes[0], 255), 'auto_created'
    return (_clip(f"{connection.platform}-{line.external_variant_id}", 255),
            PLACEHOLDER_MATCH)


def code_is_placeholder(product):
    """True when ``product.code`` is one OrderPiqr invented for a variant that
    carried no identifier, so no label in the warehouse bears it.

    The pick UI must offer manual confirmation for such a line instead of
    showing the code as if it were scannable. Any real code reaching the
    product later — a barcode alias, or a primary promoted by
    ``refresh_product_codes`` — makes it scannable and this False again.
    """
    if product.barcodes.exists():
        return False
    return product.external_links.filter(match_method=PLACEHOLDER_MATCH).exists()


def refresh_product_codes(connection, line, config, product):
    """Push identifiers the platform reports *now* onto an already-linked
    product. Returns the number of alias codes added.

    ``resolve_line`` short-circuits on the existing ProductLink and never looks
    at the payload again, so a barcode the merchant adds in their shop after
    the first sync used to reach nothing: "go add the barcodes in your shop"
    was advice that quietly did nothing.

    A product whose code we invented is repointed at the first real identifier
    that arrives, and the invented code is dropped rather than kept as an alias
    — the "never forget a code" rule protects codes that exist on physical
    labels, and this one never did. Every other product keeps its primary code
    (the merchant's own, or the one that matched) and merely gains aliases:
    ``add_alias_codes`` skips any code another product owns, so a picker
    scanning it can never be sent to the wrong item.
    """
    codes = _line_codes(line, config)
    if not codes:
        return 0

    link = (ProductLink.objects
            .filter(connection=connection,
                    external_variant_id=line.external_variant_id)
            .first())
    if link is not None and link.match_method == PLACEHOLDER_MATCH:
        promoted = _clip(codes[0], 255)
        if code_conflict(product.customer, promoted, exclude_product=product):
            logger.info("Placeholder %s not promoted to %s: code owned by "
                        "another product", product.code, promoted)
        else:
            invented = product.code
            with transaction.atomic():
                set_primary_code(product, promoted)
                product.barcodes.filter(code=invented).delete()
                link.identifier_value = promoted
                link.match_method = 'auto_created'
                link.save(update_fields=['identifier_value', 'match_method'])
            logger.info("Product %s now scannable as %s (was a placeholder)",
                        product.pk, promoted)

    added, conflicts = add_alias_codes(product.customer, product, codes)
    if conflicts:
        logger.info("Alias codes skipped for product %s (owned elsewhere): %s",
                    product.code, conflicts)
    return added


def _auto_create_product(connection, line, config):
    """Create a Product for an unknown external variant (auto_create policy)."""
    code, match_method = _external_code(connection, line, config)

    product = resolve_product(connection.customer, code)
    if product is None:
        product = Product.objects.create(
            customer=connection.customer,
            code=code,
            description=line.title or code,
            location=_clip(getattr(line, 'location', ''), 50),
            active=True,
        )
        logger.info("Auto-created product %s for connection %s", code, connection.pk)
        _register_alias_codes(product, line, config)

    ProductLink.objects.update_or_create(
        connection=connection,
        external_variant_id=line.external_variant_id,
        defaults={
            'product': product,
            'external_product_id': line.external_product_id,
            'identifier_value': code,
            'match_method': match_method,
            'title': _clip(line.title, 255),
        },
    )
    return product


def next_queue_position(customer):
    max_pos = Order.objects.filter(
        customer=customer,
        status__in=['queued', 'in_progress'],
    ).aggregate(max_pos=Max('queue_position'))['max_pos']
    return (max_pos or 0) + 1


def _unique_order_code(customer, base_code):
    """Order codes are unique per customer; a manual order may already use
    this code, in which case we suffix."""
    code = base_code
    suffix = 2
    while Order.objects.filter(customer=customer, order_code=code).exists():
        code = f"{base_code}-{suffix}"
        suffix += 1
    return code


@transaction.atomic
def import_external_order(connection, ext_order):
    """Create an Order (+lines +ExternalOrderLink) from an ExternalOrder.

    Idempotent on (connection, external_order_id). Returns (order, created);
    order is None when every line was skipped. Raises UnresolvedLinesError
    under the 'hold' policy.
    """
    existing = (ExternalOrderLink.objects
                .filter(connection=connection, external_order_id=ext_order.external_order_id)
                .select_related('order')
                .first())
    if existing:
        return existing.order, False

    config = connection.get_config()
    customer = connection.customer

    resolved = []
    unresolved = []
    for line in ext_order.lines:
        if line.quantity < 1:
            continue
        product = resolve_line(connection, line, config)
        if product is None:
            policy = config['unknown_product_policy']
            if policy == 'auto_create':
                product = _auto_create_product(connection, line, config)
            elif policy == 'skip':
                logger.info("Skipping unresolved line %s on order %s",
                            line.external_variant_id, ext_order.external_order_id)
                continue
            else:  # hold
                unresolved.append(line)
                continue
        resolved.append((product, line.quantity))

    if unresolved:
        raise UnresolvedLinesError(unresolved)
    if not resolved:
        return None, False

    base_code = ext_order.order_number or ext_order.external_order_id
    order_code = _unique_order_code(customer, str(base_code))

    if config['auto_queue']:
        status, queue_position = 'queued', next_queue_position(customer)
    else:
        status, queue_position = 'draft', None

    order = Order.objects.create(
        customer=customer,
        order_code=order_code,
        notes=ext_order.note or '',
        status=status,
        queue_position=queue_position,
        source=connection.platform,
    )
    OrderLine.objects.bulk_create([
        OrderLine(order=order, product=product, quantity=quantity)
        for product, quantity in resolved
    ])
    ExternalOrderLink.objects.create(
        connection=connection,
        order=order,
        external_order_id=ext_order.external_order_id,
        external_order_number=str(ext_order.order_number or ''),
    )
    logger.info("Imported order %s (%s) for connection %s",
                order_code, ext_order.external_order_id, connection.pk)
    return order, True


@transaction.atomic
def cancel_open_orders(connection, reason=''):
    """Cancel every still-open order this connection imported.

    Called when a connection stops being the live link to the store (plugin
    disconnected, app uninstalled, store re-paired). Orders a picker already
    started or finished are left alone — only draft/queued ones go.

    Without this, a re-pair imports the store's open orders again on the new
    connection while the old copies sit in the queue forever, and because
    order codes are unique per customer the new copies arrive suffixed
    ('7898' + '7898-2'). That is exactly how NELA COLLECTIVE ended up with a
    queue of 49 orders of which 31 were duplicates.
    """
    order_ids = list(connection.order_links.values_list('order_id', flat=True))
    open_orders = Order.objects.filter(
        order_id__in=order_ids, status__in=['draft', 'queued'])
    stamp = f"[{timezone.now():%Y-%m-%d %H:%M}] Cancelled: {connection.platform} "
    stamp += reason or 'connection closed'
    count = 0
    for order in open_orders:
        order.status = 'cancelled'
        order.queue_position = None
        order.notes = f"{order.notes}\n{stamp}" if order.notes else stamp
        order.save(update_fields=['status', 'queue_position', 'notes'])
        count += 1
    if count:
        logger.info("Cancelled %s open orders on connection %s (%s)",
                    count, connection.pk, reason)
    return count


@transaction.atomic
def cancel_external_order(connection, external_order_id, reason=''):
    """Cancel the local Order for an externally cancelled/fulfilled order.
    Completed orders are left alone. Returns the order or None."""
    link = (ExternalOrderLink.objects
            .filter(connection=connection, external_order_id=str(external_order_id))
            .select_related('order')
            .first())
    if not link:
        return None
    order = link.order
    if order.status in ('completed', 'cancelled'):
        return order

    order.status = 'cancelled'
    order.queue_position = None
    stamp = f"[{timezone.now():%Y-%m-%d %H:%M}] Cancelled via {connection.platform}"
    if reason:
        stamp += f": {reason}"
    order.notes = f"{order.notes}\n{stamp}" if order.notes else stamp
    order.save(update_fields=['status', 'queue_position', 'notes'])
    logger.info("Cancelled order %s from external event", order.order_code)
    return order
