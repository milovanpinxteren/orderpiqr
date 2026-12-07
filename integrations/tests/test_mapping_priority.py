"""Ranking the needs-a-code pile by what actually cost a picker time.

Fatma has ~245 products carrying a code OrderPiqr invented. She will not type
245 barcodes, so a flat list is a page she opens once. The twenty that are
being ordered are the whole job, and the only evidence of which twenty those
are is ``ProductPick.unverified_reason='no_scannable_code'`` — a line a picker
had to confirm by hand because the catalogue gave them nothing to scan.
"""
from datetime import timedelta

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import activate

from integrations.models import Connection, ProductLink
from integrations.services import mapping
from integrations.services.intake import PLACEHOLDER_MATCH
from orderpiqrApp.models import (
    Customer, Device, PickList, Product, ProductPick, UserProfile,
)


class PlaceholderPriorityTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.customer = Customer.objects.create(name='Fatma atelierr')
        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active',
            config={'identifier_chain': ['barcode', 'sku']})
        picker = User.objects.create_user(username='picker', password='pw12345678')
        UserProfile.objects.create(user=picker, customer=self.customer)
        self.device = Device.objects.create(
            user=picker, customer=self.customer, device_fingerprint='fp-1',
            name='Phone', description='', last_login=self.now, lists_picked=0)

    # ---- fixtures ----------------------------------------------------------

    def placeholder(self, title, variant_id):
        """A product carrying an invented code, as intake would have made it."""
        product = Product.objects.create(
            customer=self.customer, code=f'woocommerce-{variant_id}',
            description=title)
        ProductLink.objects.create(
            connection=self.connection, product=product,
            external_variant_id=variant_id,
            identifier_value=f'woocommerce-{variant_id}',
            match_method=PLACEHOLDER_MATCH, title=title)
        return product

    def picked_by_hand(self, product, reason, days_ago=0, times=1):
        """Record `times` order lines confirmed by hand on a list from then.

        created_at is auto_now_add, so the age has to be forced with an update.
        """
        picklist = PickList.objects.create(
            customer=self.customer, device=self.device,
            picklist_code=f'ORD-{product.pk}-{days_ago}')
        PickList.objects.filter(pk=picklist.pk).update(
            created_at=self.now - timedelta(days=days_ago))
        for _ in range(times):
            ProductPick.objects.create(
                product=product, picklist=picklist, quantity=1,
                outcome=ProductPick.Outcome.PICKED,
                scan_verified=False, unverified_reason=reason)
        return picklist

    def ranked_titles(self):
        return [link.title for link
                in mapping.placeholder_links_by_priority(self.connection, self.now)]

    # ---- the contract ------------------------------------------------------

    def test_the_services_constant_matches_the_model(self):
        """The reason value is duplicated rather than imported, so that it
        cannot drift silently is this test's whole job."""
        self.assertEqual(mapping.NO_SCANNABLE_CODE,
                         ProductPick.UnverifiedReason.NO_SCANNABLE_CODE)

    # ---- ranking -----------------------------------------------------------

    def test_a_product_a_picker_hit_comes_first(self):
        self.placeholder('Abaya black M', '1')          # alphabetically first
        ordered = self.placeholder('Thobe white L', '2')
        self.picked_by_hand(ordered, mapping.NO_SCANNABLE_CODE)

        self.assertEqual(self.ranked_titles(),
                         ['Thobe white L', 'Abaya black M'])

    def test_more_hits_outrank_fewer(self):
        once = self.placeholder('Abaya black M', '1')
        twice = self.placeholder('Thobe white L', '2')
        self.picked_by_hand(once, mapping.NO_SCANNABLE_CODE, times=1)
        self.picked_by_hand(twice, mapping.NO_SCANNABLE_CODE, times=2)

        self.assertEqual(self.ranked_titles(),
                         ['Thobe white L', 'Abaya black M'])

    def test_products_nobody_hit_keep_the_existing_order(self):
        """Unhit rows must stay stable and must not fall off the list — she
        still needs to be able to fix one nobody has ordered yet."""
        for title, variant in (('Cuff gold', '3'), ('Abaya black M', '1'),
                               ('Thobe white L', '2')):
            self.placeholder(title, variant)

        self.assertEqual(self.ranked_titles(),
                         ['Abaya black M', 'Cuff gold', 'Thobe white L'])

    def test_a_hit_older_than_the_window_does_not_count(self):
        stale = self.placeholder('Abaya black M', '1')
        self.picked_by_hand(stale, mapping.NO_SCANNABLE_CODE, days_ago=31)

        link = mapping.placeholder_links_by_priority(
            self.connection, self.now).get(external_variant_id='1')
        self.assertEqual(link.picker_hits, 0)

    def test_a_hit_inside_the_window_counts(self):
        recent = self.placeholder('Abaya black M', '1')
        self.picked_by_hand(recent, mapping.NO_SCANNABLE_CODE, days_ago=29)

        link = mapping.placeholder_links_by_priority(
            self.connection, self.now).get(external_variant_id='1')
        self.assertEqual(link.picker_hits, 1)

    def test_an_override_is_not_a_missing_code(self):
        """The distinction the column exists for: a barcode existed and a human
        asserted the pick anyway. That is a verification problem, not a reason
        to tell this merchant to type a code."""
        product = self.placeholder('Abaya black M', '1')
        self.picked_by_hand(product, ProductPick.UnverifiedReason.OVERRIDE)

        link = mapping.placeholder_links_by_priority(
            self.connection, self.now).get(external_variant_id='1')
        self.assertEqual(link.picker_hits, 0)

    def test_a_scanned_pick_is_not_counted(self):
        product = self.placeholder('Abaya black M', '1')
        picklist = PickList.objects.create(
            customer=self.customer, device=self.device, picklist_code='ORD-S')
        ProductPick.objects.create(
            product=product, picklist=picklist, quantity=1,
            outcome=ProductPick.Outcome.PICKED, scan_verified=True)

        link = mapping.placeholder_links_by_priority(
            self.connection, self.now).get(external_variant_id='1')
        self.assertEqual(link.picker_hits, 0)

    def test_a_product_that_gained_a_barcode_leaves_the_list_entirely(self):
        """Inherited from placeholder_links: ranking must not resurrect a
        product that is already scannable again."""
        product = self.placeholder('Abaya black M', '1')
        self.picked_by_hand(product, mapping.NO_SCANNABLE_CODE)
        product.barcodes.create(customer=self.customer, code='8712345678906')

        self.assertEqual(self.ranked_titles(), [])

    def test_another_connections_picks_are_never_counted(self):
        """Two stores under one customer: the ranking is per connection."""
        other = Connection.objects.create(
            customer=self.customer, platform='shopify', status='active',
            config={'identifier_chain': ['barcode', 'sku']})
        mine = self.placeholder('Abaya black M', '1')
        self.picked_by_hand(mine, mapping.NO_SCANNABLE_CODE)

        ranked = list(mapping.placeholder_links_by_priority(other, self.now))
        self.assertEqual(ranked, [])

    # ---- the summary above the table ---------------------------------------

    def test_the_summary_counts_the_whole_population_not_the_page(self):
        for index in range(30):
            product = self.placeholder(f'Product {index:02d}', str(100 + index))
            if index < 4:
                self.picked_by_hand(product, mapping.NO_SCANNABLE_CODE)

        summary = mapping.placeholder_hit_summary(self.connection, self.now)

        self.assertEqual(summary, {'hit': 4, 'total': 30})

    def test_the_summary_agrees_with_the_rows(self):
        """A header that disagrees with the table under it is worse than no
        header, so both come from the same queryset."""
        for index in range(5):
            product = self.placeholder(f'Product {index}', str(index))
            if index in (1, 3):
                self.picked_by_hand(product, mapping.NO_SCANNABLE_CODE)

        summary = mapping.placeholder_hit_summary(self.connection, self.now)
        rows = list(mapping.placeholder_links_by_priority(self.connection, self.now))

        self.assertEqual(summary['hit'], len([r for r in rows if r.picker_hits]))
        self.assertEqual(summary['total'], len(rows))

    # ---- cost --------------------------------------------------------------

    def test_the_ranking_is_one_query_however_many_products(self):
        """KidsDream has 4,779 variants and the page shows 25. A per-row
        subquery or a Python loop would make this page unusable."""
        for index in range(3):
            product = self.placeholder(f'Product {index}', str(index))
            self.picked_by_hand(product, mapping.NO_SCANNABLE_CODE, times=index)

        with self.assertNumQueries(1):
            list(mapping.placeholder_links_by_priority(self.connection, self.now))

        for index in range(3, 25):
            product = self.placeholder(f'Product {index}', str(index))
            self.picked_by_hand(product, mapping.NO_SCANNABLE_CODE, times=1)

        with self.assertNumQueries(1):
            rows = list(mapping.placeholder_links_by_priority(self.connection, self.now))
        self.assertEqual(len(rows), 25)

    def test_the_summary_is_two_queries(self):
        for index in range(10):
            self.placeholder(f'Product {index}', str(index))

        with self.assertNumQueries(2):
            mapping.placeholder_hit_summary(self.connection, self.now)

    def test_the_count_survives_pagination_onto_the_page(self):
        """Paginator slices the queryset; an annotation that did not survive
        the slice would render every row as a dash."""
        activate('en')
        admin_group, _ = Group.objects.get_or_create(name='companyadmin')
        admin = User.objects.create_user(username='fatma', password='secret123')
        admin.groups.add(admin_group)
        UserProfile.objects.create(user=admin, customer=self.customer)
        self.client.login(username='fatma', password='secret123')

        # More rows than fit on a page, with the hit on one that sorts last
        # alphabetically — so it can only appear first if the ranking worked.
        for index in range(30):
            self.placeholder(f'Product {index:02d}', str(100 + index))
        ordered = self.placeholder('Zzz last alphabetically', '999')
        self.picked_by_hand(ordered, mapping.NO_SCANNABLE_CODE, times=3)

        response = self.client.get(
            reverse('manage_integration_products', args=[self.connection.pk]))

        self.assertEqual(response.status_code, 200)
        rows = response.context['needs_code'].object_list
        self.assertEqual(rows[0].title, 'Zzz last alphabetically')
        self.assertEqual(rows[0].picker_hits, 3)
        self.assertContains(response, '3&times;')
        self.assertEqual(response.context['hit_summary'],
                         {'hit': 1, 'total': 31})
        # The honesty clause, so a blank is not read as "nobody wants this".
        self.assertContains(response, 'does not mean nobody wants it')

    def test_reading_a_rows_product_costs_no_extra_query(self):
        """select_related survives the annotation; the template renders
        link.product.code for every row."""
        for index in range(5):
            self.placeholder(f'Product {index}', str(index))

        with self.assertNumQueries(1):
            for link in mapping.placeholder_links_by_priority(self.connection, self.now):
                self.assertTrue(link.product.code)
