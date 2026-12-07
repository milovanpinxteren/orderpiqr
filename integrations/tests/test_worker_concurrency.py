"""Two worker dynos must never claim the same inbox row.

`claim_inbox_rows` marks rows 'processing' under
`select_for_update(skip_locked=True)`, which is the only thing standing between
a scaled worker and importing a merchant's order twice. Deleting that lock
broke no test — the suite had no concurrency test anywhere — so this is the
test that keeps it.

Meaningless on sqlite, where `select_for_update` is a silent no-op, and needs a
real connection per thread, hence `TransactionTestCase`.
"""
import threading
from unittest import skipUnless
from unittest.mock import patch

from django.db import connection
from django.test import TransactionTestCase

from integrations.management.commands.run_integrations_worker import Command
from integrations.models import Connection, WebhookInbox
from orderpiqrApp.models import Customer, Product

WOO_ORDER_PAYLOAD = {
    'id': 1, 'number': '7898', 'status': 'processing',
    'line_items': [{'product_id': 93, 'quantity': 2, 'sku': 'WS-1'}],
}
BARRIER_TIMEOUT = 3.0

# Reported as skipped rather than passing vacuously: skip_locked is a no-op
# outside Postgres, so this would be green with or without the claim lock.
NEEDS_ROW_LOCKS = skipUnless(
    connection.vendor == 'postgresql',
    'row locks are a no-op outside Postgres; this test would prove nothing')


@NEEDS_ROW_LOCKS
class ConcurrentInboxClaimTests(TransactionTestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Example Company')
        Product.objects.create(customer=self.customer, code='WS-1',
                               description='Woo Single', active=True)
        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active')
        self.row = WebhookInbox.objects.create(
            connection=self.connection, topic='order.created',
            external_event_id='evt-1', payload=WOO_ORDER_PAYLOAD)

    def claim(self, results, index):
        try:
            results[index] = [row.pk for row in Command().claim_inbox_rows()]
        except Exception as exc:                      # surfaced by the asserts
            results[index] = ('raised', repr(exc))
        finally:
            connection.close()

    def test_two_concurrent_claims_never_return_the_same_row(self):
        """One delivery, two dynos reaching for it at the same moment.

        The barrier holds whichever worker won the lock at the point of marking
        the row, so the loser is provably inside its own claim at the same
        time. With the lock it skips the row and claims nothing; without it,
        both carry the row off and the merchant's order is imported twice —
        two picklists for one order, and a picker sent to fetch it twice.
        """
        barrier = threading.Barrier(2, timeout=BARRIER_TIMEOUT)
        original_save = WebhookInbox.save

        def synchronised_save(row, *args, **kwargs):
            if row.status == 'processing':
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass                              # skipped the row; carry on
            return original_save(row, *args, **kwargs)

        results = [None, None]
        with patch.object(WebhookInbox, 'save', synchronised_save):
            threads = [threading.Thread(target=self.claim, args=(results, i))
                       for i in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
                self.assertFalse(thread.is_alive(), "claim never returned")

        for claimed in results:
            self.assertIsInstance(claimed, list, claimed)

        claimed_pks = results[0] + results[1]
        self.assertEqual(claimed_pks, [self.row.pk],
                         "the same delivery was claimed by both workers")
        self.row.refresh_from_db()
        self.assertEqual(self.row.status, 'processing')
