"""Catalogue sync: every variant the shop sells must end up pickable.

Fatma atelierr sells abayas. Nothing in that warehouse carries a barcode or a
SKU, so her first sync linked 89 of 334 variants and silently dropped the rest
— while order intake happily auto-created those same variants the moment an
order arrived, under a code (``woocommerce-<id>``) no scanner will ever read.
Two paths, two policies, and a merchant looking at "Products linked: 96" with
no denominator and no list.

These tests pin the single policy: sync creates exactly what intake would, and
a product whose code OrderPiqr invented is marked as such so the pick UI can
offer manual confirmation instead of presenting a code as a barcode.
"""
from unittest.mock import patch

from django.test import TestCase

from integrations.canonical import ExternalLine, ExternalOrder, ExternalVariant
from integrations.management.commands.run_integrations_worker import Command
from integrations.models import Connection, ProductLink
from integrations.services import intake
from integrations.services.catalog import enqueue_product_sync, sync_products
from integrations.services.intake import code_is_placeholder
from orderpiqrApp.models import Customer, Product
from orderpiqrApp.utils.products import resolve_product


class FakeConnector:
    """Stands in for a platform connector: sync_products only needs the
    catalogue it reports and the count it can afford to produce."""

    def __init__(self, variants, count=None):
        self.variants = variants
        self.count = count

    def fetch_variants(self):
        return iter(self.variants)

    def count_variants(self):
        return self.count


def variant(variant_id, identifiers=None, title='Abaya', product_id='p1'):
    return ExternalVariant(
        external_variant_id=variant_id, external_product_id=product_id,
        title=title, identifiers=identifiers or {})


class CatalogSyncTests(TestCase):
    def setUp(self):
        self.customer = Customer.objects.create(name='Fatma atelierr')
        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active',
            config={'identifier_chain': ['barcode', 'sku']})

    def sync(self, variants, count=None, job=None):
        connector = FakeConnector(variants, count=count)
        with patch.object(Connection, 'get_connector', return_value=connector):
            return sync_products(self.connection, job=job)

    def link(self, variant_id):
        return ProductLink.objects.get(connection=self.connection,
                                       external_variant_id=variant_id)

    # ---- holes 1 and 2: one policy across sync and intake ----------------

    def test_variant_without_any_identifier_becomes_a_pickable_product(self):
        linked, unresolved = self.sync([variant('941', title='Abaya / Black / M')])

        self.assertEqual((linked, unresolved), (1, 0))
        link = self.link('941')
        self.assertEqual(link.product.code, 'woocommerce-941')
        self.assertEqual(link.product.description, 'Abaya / Black / M')
        self.assertEqual(link.match_method, 'placeholder')
        # The honest part: we know this code is not scannable.
        self.assertTrue(code_is_placeholder(link.product))

    def test_a_real_identifier_is_not_marked_placeholder(self):
        self.sync([variant('942', {'sku': 'ABAYA-BLACK-M'})])

        link = self.link('942')
        self.assertEqual(link.product.code, 'ABAYA-BLACK-M')
        self.assertEqual(link.match_method, 'auto_created')
        self.assertFalse(code_is_placeholder(link.product))

    def test_sync_and_intake_agree_on_the_same_variant(self):
        """The hole itself: whichever path sees the variant first, the other
        must find that product rather than invent a second one."""
        self.sync([variant('941')])
        synced = self.link('941').product

        order, created = intake.import_external_order(
            self.connection,
            ExternalOrder(external_order_id='2593', order_number='2593',
                          lines=[ExternalLine(external_variant_id='941',
                                              external_product_id='p1',
                                              quantity=1, title='Abaya')]))

        self.assertTrue(created)
        self.assertEqual(Product.objects.filter(customer=self.customer).count(), 1)
        self.assertEqual(order.lines.get().product, synced)

    def test_intake_first_then_sync_reuses_the_same_product(self):
        intake.import_external_order(
            self.connection,
            ExternalOrder(external_order_id='2594', order_number='2594',
                          lines=[ExternalLine(external_variant_id='941',
                                              external_product_id='p1',
                                              quantity=1, title='Abaya')]))
        imported = self.link('941').product

        linked, unresolved = self.sync([variant('941')])

        self.assertEqual((linked, unresolved), (1, 0))
        self.assertEqual(Product.objects.filter(customer=self.customer).count(), 1)
        self.assertEqual(self.link('941').product, imported)

    def test_previously_unresolved_link_is_healed(self):
        """Fatma's 238 rows with product=None: a re-sync must adopt them in
        place, not leave them and not duplicate them."""
        ProductLink.objects.create(
            connection=self.connection, external_variant_id='941',
            external_product_id='p1', product=None, match_method='',
            title='Abaya')

        self.sync([variant('941')])

        self.assertEqual(ProductLink.objects.filter(
            connection=self.connection, external_variant_id='941').count(), 1)
        self.assertIsNotNone(self.link('941').product)

    def test_hold_policy_still_refuses_identifierless_variants(self):
        """Only the auto_create policy changed. A merchant who asked us to
        hold unknown products still gets them held."""
        self.connection.config = {'identifier_chain': ['barcode', 'sku'],
                                  'unknown_product_policy': 'hold'}
        self.connection.save(update_fields=['config'])

        linked, unresolved = self.sync([variant('941')])

        self.assertEqual((linked, unresolved), (0, 1))
        self.assertIsNone(self.link('941').product)
        self.assertFalse(Product.objects.filter(customer=self.customer).exists())

    def test_a_catalogue_with_real_eans_is_untouched(self):
        """Healthy Fridge and KidsDream match on real codes; nothing about
        this change may invent anything for them."""
        existing = Product.objects.create(
            customer=self.customer, code='8719326391234',
            description='Smoothie', active=True)

        linked, unresolved = self.sync([
            variant('951', {'barcode': '8719326391234', 'sku': 'SM-1'}),
            variant('952', {'barcode': '8719326391241'}),
        ])

        self.assertEqual((linked, unresolved), (2, 0))
        self.assertEqual(self.link('951').product, existing)
        self.assertEqual(self.link('951').match_method, 'barcode')
        self.assertFalse(ProductLink.objects.filter(
            connection=self.connection, match_method='placeholder').exists())
        self.assertFalse(Product.objects.filter(
            customer=self.customer, code__startswith='woocommerce-').exists())

    def test_locked_manual_mapping_survives(self):
        product = Product.objects.create(
            customer=self.customer, code='MANUAL', description='Mapped by hand',
            active=True)
        ProductLink.objects.create(
            connection=self.connection, external_variant_id='941',
            external_product_id='p1', product=product, locked=True,
            match_method='manual')

        self.sync([variant('941', {'barcode': '8719326399999'})])

        link = self.link('941')
        self.assertEqual(link.product, product)
        self.assertEqual(link.match_method, 'manual')
        self.assertEqual(product.code, 'MANUAL')
        self.assertFalse(product.barcodes.exists())

    # ---- hole 4: identifiers added in the shop after the first sync ------

    def test_barcode_added_later_promotes_the_placeholder(self):
        """"Go add the barcodes in your shop" has to actually work."""
        self.sync([variant('941')])
        product = self.link('941').product
        self.assertEqual(product.code, 'woocommerce-941')

        self.sync([variant('941', {'barcode': '8719326391234'})])

        product.refresh_from_db()
        self.assertEqual(product.code, '8719326391234')
        self.assertEqual(resolve_product(self.customer, '8719326391234'), product)
        # The invented code was never printed on anything, so it is dropped
        # rather than kept as an alias.
        self.assertFalse(product.barcodes.filter(code='woocommerce-941').exists())
        self.assertIsNone(resolve_product(self.customer, 'woocommerce-941'))
        self.assertEqual(self.link('941').match_method, 'auto_created')
        self.assertFalse(code_is_placeholder(product))

    def test_sku_matched_product_gains_a_later_barcode_as_an_alias(self):
        """The merchant's own product keeps the code they gave it; the barcode
        they add later becomes scannable alongside it."""
        owner = Product.objects.create(
            customer=self.customer, code='ABAYA-BLACK-M',
            description='Abaya black M', active=True)
        self.sync([variant('942', {'sku': 'ABAYA-BLACK-M'})])
        self.assertEqual(self.link('942').match_method, 'sku')

        self.sync([variant('942', {'barcode': '8719326391234',
                                   'sku': 'ABAYA-BLACK-M'})])

        owner.refresh_from_db()
        self.assertEqual(owner.code, 'ABAYA-BLACK-M')
        self.assertEqual(resolve_product(self.customer, '8719326391234'), owner)

    def test_repeated_sync_adds_no_duplicate_aliases(self):
        variants = [variant('942', {'barcode': '8719326391234',
                                    'sku': 'ABAYA-BLACK-M'})]
        self.sync(variants)
        product = self.link('942').product
        self.sync([variant('942', {'barcode': '8719326391234',
                                   'sku': 'ABAYA-BLACK-M'})])

        self.assertEqual(
            list(product.barcodes.values_list('code', flat=True)),
            ['ABAYA-BLACK-M'])

    def test_a_code_another_product_owns_is_never_stolen(self):
        """Promotion must never point two products at one code: the picker
        scanning it would be sent to whichever won."""
        other = Product.objects.create(
            customer=self.customer, code='8719326391234',
            description='Something else', active=True)
        self.sync([variant('941')])
        placeholder = self.link('941').product

        self.sync([variant('941', {'barcode': '8719326391234'})])

        placeholder.refresh_from_db()
        self.assertEqual(placeholder.code, 'woocommerce-941')
        self.assertEqual(resolve_product(self.customer, '8719326391234'), other)
        self.assertEqual(self.link('941').match_method, 'placeholder')

    def test_a_manually_added_alias_makes_a_placeholder_scannable(self):
        self.sync([variant('941')])
        product = self.link('941').product

        product.barcodes.create(customer=self.customer, code='HAND-WRITTEN-1')

        self.assertFalse(code_is_placeholder(product))


class SyncProgressTests(TestCase):
    """Hole 7: job 103 reported total=53, processed=334."""

    def setUp(self):
        self.customer = Customer.objects.create(name='Fatma atelierr')
        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active',
            config={'identifier_chain': ['barcode', 'sku']})

    def run_job(self, variants, count):
        job = enqueue_product_sync(self.connection)
        connector = FakeConnector(variants, count=count)
        with patch.object(Connection, 'get_connector', return_value=connector):
            Command().process_sync_jobs()
        job.refresh_from_db()
        return job

    def test_denominator_is_corrected_when_the_count_is_a_floor(self):
        """WooCommerce can count products but not variations, so a catalogue
        of variable products overruns the count it gave us."""
        job = self.run_job([variant(str(i)) for i in range(901, 904)], count=1)

        self.assertEqual(job.status, 'done')
        self.assertEqual(job.processed, 3)
        self.assertEqual(job.total, 3)
        self.assertGreaterEqual(job.total, job.processed)

    def test_an_exact_count_is_left_alone(self):
        job = self.run_job([variant(str(i)) for i in range(901, 904)], count=3)

        self.assertEqual(job.total, 3)
        self.assertEqual(job.processed, 3)

    def test_an_uncountable_catalogue_still_reports_progress(self):
        job = self.run_job([variant('901')], count=None)

        self.assertEqual(job.status, 'done')
        self.assertIsNone(job.total)
        self.assertEqual(job.processed, 1)
        self.assertEqual(job.linked, 1)
