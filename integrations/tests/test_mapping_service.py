"""The rules behind both product-linking consoles.

The populations must stay apart: a placeholder product is pickable but carries
a code OrderPiqr invented, while an unresolved variant has no product at all.
Conflating them is how a merchant gets told to "fix" something that is already
fine, or never hears about the thing that stops a picker scanning.
"""
from django.test import TestCase

from integrations.models import Connection, ProductLink, SyncJob
from integrations.services import mapping
from orderpiqrApp.models import Customer, Product, ProductBarcode


class MappingServiceTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Atelier Tests')
        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active',
            config={'identifier_chain': ['barcode', 'sku']})

    # ---- helpers -----------------------------------------------------------

    def product(self, code, description='Abaya', customer=None):
        return Product.objects.create(
            customer=customer or self.customer, code=code,
            description=description)

    def link(self, variant_id, product=None, match_method='auto_created',
             connection=None, title='Abaya black M', **kwargs):
        return ProductLink.objects.create(
            connection=connection or self.connection, product=product,
            external_variant_id=variant_id, title=title,
            identifier_value=product.code if product else '',
            match_method=match_method, **kwargs)

    def placeholder(self, variant_id='101', code='woocommerce-101'):
        product = self.product(code)
        return self.link(variant_id, product, match_method='placeholder'), product

    # ---- reading -----------------------------------------------------------

    def test_placeholder_links_lists_products_with_an_invented_code(self):
        link, _product = self.placeholder()

        self.assertEqual(list(mapping.placeholder_links(self.connection)), [link])

    def test_a_product_that_gained_an_alias_is_scannable_again(self):
        """Mirrors intake.code_is_placeholder: any real code makes it
        scannable, even though the link still records how it was created."""
        link, product = self.placeholder()
        ProductBarcode.objects.create(
            product=product, customer=self.customer, code='8712345678906')

        self.assertEqual(list(mapping.placeholder_links(self.connection)), [])
        self.assertEqual(mapping.linkage_summary(self.connection)['placeholder'], 0)

    def test_scannable_products_are_not_listed_as_needing_a_code(self):
        self.link('201', self.product('8712345678906'), match_method='barcode')

        self.assertEqual(list(mapping.placeholder_links(self.connection)), [])

    def test_unresolved_links_are_only_the_productless_ones(self):
        unresolved = self.link('301', None, match_method='')
        self.placeholder('302')
        self.link('303', self.product('8700000000001'), match_method='sku')

        self.assertEqual(list(mapping.unresolved_links(self.connection)),
                         [unresolved])

    def test_summary_counts_add_up(self):
        self.placeholder('401')
        self.link('402', self.product('8700000000002'), match_method='barcode')
        self.link('403', None, match_method='')

        summary = mapping.linkage_summary(self.connection)

        self.assertEqual(summary['known'], 3)
        self.assertEqual(summary['linked'], 2)
        self.assertEqual(summary['placeholder'], 1)
        self.assertEqual(summary['scannable'], 1)
        self.assertEqual(summary['unresolved'], 1)

    def test_another_connection_is_never_counted_or_listed(self):
        other = Connection.objects.create(
            customer=Customer.objects.create(name='Someone Else'),
            platform='woocommerce', status='active')
        self.link('501', self.product('woocommerce-501'),
                  match_method='placeholder', connection=other)

        self.assertEqual(list(mapping.placeholder_links(self.connection)), [])
        self.assertEqual(mapping.linkage_summary(self.connection)['known'], 0)

    # ---- progress ----------------------------------------------------------

    def test_progress_never_exceeds_one_hundred_percent(self):
        """total is a floor the sync corrects upward, so processed can overtake
        it between flushes. A bar past 100% is not an option."""
        job = SyncJob.objects.create(
            connection=self.connection, kind='product_sync',
            total=53, processed=334)

        self.assertEqual(mapping.job_progress(job)['percent'], 100)

    def test_progress_is_unknown_before_the_catalogue_is_counted(self):
        job = SyncJob.objects.create(
            connection=self.connection, kind='product_sync', processed=10)

        self.assertIsNone(mapping.job_progress(job)['percent'])

    def test_progress_of_no_job_at_all(self):
        self.assertIsNone(mapping.job_progress(None))

    def test_latest_sync_job_is_the_newest_one(self):
        SyncJob.objects.create(connection=self.connection, kind='product_sync')
        newest = SyncJob.objects.create(connection=self.connection,
                                        kind='product_sync')

        self.assertEqual(mapping.latest_sync_job(self.connection), newest)

    # ---- assigning a real code --------------------------------------------

    def test_assigning_a_code_makes_the_product_scannable(self):
        link, product = self.placeholder()

        mapping.assign_product_code(self.connection, link.pk, '8712345678906')

        product.refresh_from_db()
        link.refresh_from_db()
        self.assertEqual(product.code, '8712345678906')
        self.assertEqual(link.match_method, 'manual')
        self.assertEqual(link.identifier_value, '8712345678906')
        self.assertTrue(link.locked)
        self.assertEqual(list(mapping.placeholder_links(self.connection)), [])

    def test_the_invented_code_is_dropped_not_kept_as_an_alias(self):
        """set_primary_code keeps the old primary so old labels keep scanning,
        but no label ever bore an invented code."""
        link, product = self.placeholder(code='woocommerce-101')

        mapping.assign_product_code(self.connection, link.pk, '8712345678906')

        self.assertEqual(list(product.barcodes.values_list('code', flat=True)), [])

    def test_a_real_code_being_replaced_is_kept_as_an_alias(self):
        """The merchant's own code may well be printed somewhere, so changing
        it must not make the old label stop scanning."""
        product = self.product('OLD-SKU-1')
        link = self.link('601', product, match_method='sku')

        mapping.assign_product_code(self.connection, link.pk, '8712345678906')

        product.refresh_from_db()
        self.assertEqual(product.code, '8712345678906')
        self.assertEqual(list(product.barcodes.values_list('code', flat=True)),
                         ['OLD-SKU-1'])

    def test_a_code_another_product_owns_is_refused(self):
        self.product('8712345678906', description='Something else')
        link, product = self.placeholder()

        with self.assertRaises(mapping.MappingError) as caught:
            mapping.assign_product_code(self.connection, link.pk, '8712345678906')

        self.assertEqual(caught.exception.reason, 'code_taken')
        product.refresh_from_db()
        self.assertEqual(product.code, 'woocommerce-101')

    def test_a_code_another_product_holds_as_an_alias_is_refused(self):
        other = self.product('8700000000003', description='Other')
        ProductBarcode.objects.create(
            product=other, customer=self.customer, code='8712345678906')
        link, _product = self.placeholder()

        with self.assertRaises(mapping.MappingError) as caught:
            mapping.assign_product_code(self.connection, link.pk, '8712345678906')

        self.assertEqual(caught.exception.reason, 'code_taken')

    def test_an_empty_code_is_refused(self):
        link, _product = self.placeholder()

        with self.assertRaises(mapping.MappingError) as caught:
            mapping.assign_product_code(self.connection, link.pk, '   ')

        self.assertEqual(caught.exception.reason, 'empty_code')

    def test_assigning_the_code_it_already_has_changes_nothing(self):
        link, product = self.placeholder()

        mapping.assign_product_code(self.connection, link.pk, 'woocommerce-101')

        link.refresh_from_db()
        self.assertEqual(link.match_method, 'placeholder')
        self.assertFalse(link.locked)

    def test_a_link_of_another_connection_cannot_be_touched(self):
        other_customer = Customer.objects.create(name='Someone Else')
        other = Connection.objects.create(
            customer=other_customer, platform='woocommerce', status='active')
        victim = self.product('woocommerce-701', customer=other_customer)
        link = self.link('701', victim, match_method='placeholder',
                         connection=other)

        with self.assertRaises(mapping.MappingError) as caught:
            mapping.assign_product_code(self.connection, link.pk, '8712345678906')

        self.assertEqual(caught.exception.reason, 'link_not_found')
        victim.refresh_from_db()
        self.assertEqual(victim.code, 'woocommerce-701')

    def test_a_nonsense_link_id_is_not_found(self):
        with self.assertRaises(mapping.MappingError) as caught:
            mapping.assign_product_code(self.connection, 'not-a-number', '123')

        self.assertEqual(caught.exception.reason, 'link_not_found')

    # ---- mapping to an existing product -----------------------------------

    def test_mapping_an_unresolved_variant_locks_the_link(self):
        product = self.product('8712345678906')
        link = self.link('801', None, match_method='')

        mapping.map_link_to_product(self.connection, link.pk, '8712345678906')

        link.refresh_from_db()
        self.assertEqual(link.product, product)
        self.assertEqual(link.match_method, 'manual')
        self.assertTrue(link.locked)

    def test_mapping_resolves_through_barcode_aliases(self):
        product = self.product('8700000000004')
        ProductBarcode.objects.create(
            product=product, customer=self.customer, code='ALIAS-1')
        link = self.link('802', None, match_method='')

        mapping.map_link_to_product(self.connection, link.pk, 'ALIAS-1')

        link.refresh_from_db()
        self.assertEqual(link.product, product)

    def test_mapping_to_another_customers_product_finds_nothing(self):
        stranger = Customer.objects.create(name='Stranger BV')
        self.product('STRANGER-1', customer=stranger)
        link = self.link('803', None, match_method='')

        with self.assertRaises(mapping.MappingError) as caught:
            mapping.map_link_to_product(self.connection, link.pk, 'STRANGER-1')

        self.assertEqual(caught.exception.reason, 'product_not_found')
        link.refresh_from_db()
        self.assertIsNone(link.product)

    def test_mapping_an_unknown_code_is_refused(self):
        link = self.link('804', None, match_method='')

        with self.assertRaises(mapping.MappingError) as caught:
            mapping.map_link_to_product(self.connection, link.pk, 'NOPE')

        self.assertEqual(caught.exception.reason, 'product_not_found')

    def test_mapping_an_empty_code_is_refused(self):
        link = self.link('805', None, match_method='')

        with self.assertRaises(mapping.MappingError) as caught:
            mapping.map_link_to_product(self.connection, link.pk, '')

        self.assertEqual(caught.exception.reason, 'product_not_found')
