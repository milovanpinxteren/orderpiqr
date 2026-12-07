"""Two pickers, or one picker's outbox flush racing their own live scan.

The suite had no concurrency test of any kind — grep it for `threading` and
nothing comes back — so every `select_for_update` in the project could be
deleted without a single failure. These tests exist so that cannot happen
again, and they are why the successful-pick branch now takes a row lock.

They are meaningless on sqlite, where `select_for_update` is a silent no-op,
and they need real connections per thread, hence `TransactionTestCase`.

The interleaving is forced rather than hoped for: a barrier inside
`ProductPick.save` holds the first writer until the second has also finished
reading. With a row lock the second reader cannot get that far, the barrier
times out, and the two requests serialise — which is the whole point.
"""
import json
import threading
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import Group, User
from django.db import connection
from django.test import Client, TransactionTestCase
from django.utils import timezone
from django.utils.translation import activate

from orderpiqrApp.models import (
    Customer, Device, PickList, Product, ProductPick, UserProfile,
)

FINGERPRINT = 'concurrency-device-fp'
BARRIER_TIMEOUT = 3.0

# Announced rather than silently vacuous. On sqlite `select_for_update` is a
# no-op, so these tests would pass whether or not the lock exists — a green run
# that proves nothing is worse than a reported skip, which is the whole reason
# the lock went undefended in the first place.
NEEDS_ROW_LOCKS = skipUnless(
    connection.vendor == 'postgresql',
    'row locks are a no-op outside Postgres; this test would prove nothing')


class ConcurrentPickTestCase(TransactionTestCase):
    """Fixtures mirror ScanEndpointTestCase, which is a TestCase and so cannot
    be shared with threads."""

    def setUp(self):
        activate('en')
        self.customer = Customer.objects.create(name='Healthy Fridge')
        picker_group, _ = Group.objects.get_or_create(name='orderpicker')
        self.picker = User.objects.create_user(username='picker1', password='pw12345678')
        self.picker.groups.add(picker_group)
        UserProfile.objects.create(user=self.picker, customer=self.customer)
        self.device = Device.objects.create(
            user=self.picker, customer=self.customer, device_fingerprint=FINGERPRINT,
            name='Test phone', description='', last_login=timezone.now(), lists_picked=0)
        self.smoothie = Product.objects.create(
            customer=self.customer, code='SMOOTHIE-1', description='Green smoothie')

        # Two units of the same product on one list: the realistic shape, and
        # the one where a lost update is invisible in the response.
        self.client.login(username='picker1', password='pw12345678')
        response = self.client.post('/orderpiqr/scan-picklist', data=json.dumps({
            'orderID': 'ORD-1',
            'picklist': ['SMOOTHIE-1', 'SMOOTHIE-1'],
            'deviceFingerprint': FINGERPRINT,
        }), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.picklist = PickList.objects.get(picklist_code='ORD-1', customer=self.customer)
        self.assertEqual(self.pending_count(), 2)

    def pending_count(self):
        return ProductPick.objects.filter(
            picklist=self.picklist, outcome=ProductPick.Outcome.PENDING).count()

    def outcome_count(self, outcome):
        return ProductPick.objects.filter(
            picklist=self.picklist, outcome=outcome).count()

    def post_pick(self, pick_id, results, index, **extra):
        """Run one pick request on this thread's own DB connection."""
        payload = {
            'orderID': 'ORD-1',
            'productCode': 'SMOOTHIE-1',
            'deviceFingerprint': FINGERPRINT,
            'timeTakenMs': 500,
            'pickId': pick_id,
        }
        payload.update(extra)
        client = Client()
        client.login(username='picker1', password='pw12345678')
        try:
            response = client.post('/orderpiqr/product-pick', data=json.dumps(payload),
                                   content_type='application/json')
            results[index] = (response.status_code, response.json())
        except Exception as exc:                      # surfaced by the asserts
            results[index] = ('raised', repr(exc))
        finally:
            connection.close()

    def race_two_picks(self, held_outcome, **extra):
        """Fire two picks whose reads are forced to overlap.

        The barrier releases the first writer only once a second writer has
        also reached the point of writing. Under a row lock the second never
        arrives, the barrier times out, and the requests serialise.
        """
        barrier = threading.Barrier(2, timeout=BARRIER_TIMEOUT)
        original_save = ProductPick.save

        def synchronised_save(pick, *args, **kwargs):
            if pick.outcome == held_outcome:
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass                              # serialised; carry on
            return original_save(pick, *args, **kwargs)

        results = [None, None]
        with patch.object(ProductPick, 'save', synchronised_save):
            threads = [
                threading.Thread(target=self.post_pick,
                                 args=(f'pick-{i}', results, i), kwargs=extra)
                for i in range(2)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
                self.assertFalse(thread.is_alive(), "pick request never returned")
        return results


@NEEDS_ROW_LOCKS
class ConcurrentSuccessfulPickTests(ConcurrentPickTestCase):
    def test_two_concurrent_picks_mark_two_distinct_rows(self):
        """Two units physically picked must leave two rows picked.

        Without a lock both requests read the same PENDING row and both write
        it: one row records two units, the second row stays pending for ever,
        and `remaining_for_product` tells the picker to go and fetch a unit
        that is already in the box.
        """
        results = self.race_two_picks(ProductPick.Outcome.PICKED)

        for status, body in results:
            self.assertEqual(status, 200, body)

        marked = {body['updated_productpick_id'] for _status, body in results
                  if body.get('status') == 'ok'}
        self.assertEqual(self.outcome_count(ProductPick.Outcome.PICKED), 2)
        self.assertEqual(self.pending_count(), 0)
        self.assertEqual(len(marked), 2, "both requests claimed the same row")

    def test_a_concurrent_pick_beyond_the_ordered_quantity_is_refused(self):
        """One unit on the list, two scans at once: exactly one succeeds and
        the other is told there is nothing left, rather than both being
        confirmed."""
        ProductPick.objects.filter(
            picklist=self.picklist,
            outcome=ProductPick.Outcome.PENDING).order_by('id').last().delete()
        self.assertEqual(self.pending_count(), 1)

        results = self.race_two_picks(ProductPick.Outcome.PICKED)

        statuses = sorted(body.get('status') for _code, body in results)
        self.assertEqual(statuses, ['noop', 'ok'])
        self.assertEqual(self.outcome_count(ProductPick.Outcome.PICKED), 1)


@NEEDS_ROW_LOCKS
class ConcurrentShortPickTests(ConcurrentPickTestCase):
    def test_two_concurrent_shorts_do_not_double_count_the_same_unit(self):
        """The short branch has always held a lock. This is the test that was
        missing to keep it there."""
        results = self.race_two_picks(ProductPick.Outcome.SHORT,
                                      successful=False, shortReason='not_found')

        for status, body in results:
            self.assertEqual(status, 200, body)

        marked = {body['updated_productpick_id'] for _status, body in results
                  if body.get('status') == 'ok'}
        self.assertEqual(self.outcome_count(ProductPick.Outcome.SHORT), 2)
        self.assertEqual(len(marked), 2, "both declarations claimed the same row")
