"""The WooCommerce product-linking console.

Fatma atelierr took 29 orders in two days with 245 of her 334 variants carrying
a code nobody could scan, and had no page that would tell her so, let alone let
her fix it. These tests cover what the page must show, what a merchant may
change, and — because this is a shared-tenant app — what must stay invisible.
"""
from django.contrib.auth.models import Group, User
from django.test import Client, TestCase
from django.urls import reverse
from django.utils.translation import activate

from integrations.models import Connection, ProductLink, SyncJob
from orderpiqrApp.models import Customer, Product, UserProfile


class ConsoleTestCase(TestCase):
    def setUp(self):
        activate('en')
        self.customer = Customer.objects.create(name='Atelier Tests')
        self.admin_group, _ = Group.objects.get_or_create(name='companyadmin')
        self.admin = User.objects.create_user(username='fatma', password='secret123')
        self.admin.groups.add(self.admin_group)
        UserProfile.objects.create(user=self.admin, customer=self.customer)
        self.client.login(username='fatma', password='secret123')

        self.connection = Connection.objects.create(
            customer=self.customer, platform='woocommerce', status='active',
            name='fatmaatelierr.com',
            config={'identifier_chain': ['barcode', 'sku']})

    def product(self, code, description='Abaya black M', customer=None):
        return Product.objects.create(
            customer=customer or self.customer, code=code,
            description=description)

    def link(self, variant_id, product=None, match_method='auto_created',
             connection=None, title='Abaya black M'):
        return ProductLink.objects.create(
            connection=connection or self.connection, product=product,
            external_variant_id=variant_id, title=title,
            identifier_value=product.code if product else '',
            match_method=match_method)

    def placeholder(self, variant_id='101', code='woocommerce-101'):
        product = self.product(code)
        return self.link(variant_id, product, match_method='placeholder'), product

    def console_url(self):
        return reverse('manage_integration_products', args=[self.connection.pk])

    def map_url(self):
        return reverse('manage_integration_product_map', args=[self.connection.pk])


class ConsolePageTests(ConsoleTestCase):
    def test_the_page_names_both_populations(self):
        self.placeholder('101')
        self.link('102', None, match_method='', title='Thobe white L')
        self.link('103', self.product('8712345678906', 'Scannable'),
                  match_method='barcode')

        response = self.client.get(self.console_url())

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['summary']['placeholder'], 1)
        self.assertEqual(response.context['summary']['unresolved'], 1)
        self.assertEqual(response.context['summary']['scannable'], 1)
        self.assertEqual(response.context['summary']['known'], 3)

    def test_the_linked_count_comes_with_a_denominator(self):
        """"Products linked: 96" with nothing to compare it to was the whole
        complaint."""
        self.placeholder('101')
        self.link('102', self.product('8712345678906', 'Scannable'),
                  match_method='barcode')

        response = self.client.get(reverse('manage_integrations'))

        summary = response.context['connections'][0]['summary']
        self.assertEqual(summary['linked'], 2)
        self.assertEqual(summary['known'], 2)
        self.assertContains(response, 'of 2 seen')

    def test_long_catalogues_are_paginated(self):
        for index in range(30):
            product = self.product(f'woocommerce-{index}', f'Item {index}')
            self.link(str(index), product, match_method='placeholder',
                      title=f'Item {index:02d}')

        response = self.client.get(self.console_url())

        self.assertEqual(len(response.context['needs_code'].object_list), 25)
        self.assertTrue(response.context['needs_code'].has_next)

    def test_a_second_page_can_be_reached(self):
        for index in range(30):
            product = self.product(f'woocommerce-{index}', f'Item {index}')
            self.link(str(index), product, match_method='placeholder',
                      title=f'Item {index:02d}')

        response = self.client.get(self.console_url(), {'needs_code_page': 2})

        self.assertEqual(len(response.context['needs_code'].object_list), 5)

    def test_progress_is_shown_without_ever_passing_one_hundred(self):
        SyncJob.objects.create(connection=self.connection, kind='product_sync',
                               status='running', total=53, processed=334)

        response = self.client.get(self.console_url())

        self.assertEqual(response.context['job']['percent'], 100)

    def test_shopify_merchants_are_sent_to_their_own_console(self):
        shopify = Connection.objects.create(
            customer=self.customer, platform='shopify', status='active')

        response = self.client.get(
            reverse('manage_integration_products', args=[shopify.pk]))

        self.assertRedirects(response, reverse('manage_integrations'))


class ConsoleAccessTests(ConsoleTestCase):
    def test_another_customers_connection_is_not_found(self):
        stranger = Customer.objects.create(name='Stranger BV')
        theirs = Connection.objects.create(
            customer=stranger, platform='woocommerce', status='active')

        response = self.client.get(
            reverse('manage_integration_products', args=[theirs.pk]))

        self.assertEqual(response.status_code, 404)

    def test_a_picker_cannot_open_the_console(self):
        picker = User.objects.create_user(username='picker', password='secret123')
        UserProfile.objects.create(user=picker, customer=self.customer)
        self.client.login(username='picker', password='secret123')

        response = self.client.get(self.console_url())

        self.assertEqual(response.status_code, 403)

    def test_anonymous_visitors_are_sent_to_log_in(self):
        self.client.logout()

        response = self.client.get(self.console_url())

        self.assertEqual(response.status_code, 302)
        self.assertIn('login', response['Location'])

    def test_mapping_requires_a_csrf_token(self):
        link, product = self.placeholder()
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.login(username='fatma', password='secret123')

        response = csrf_client.post(self.map_url(), {
            'action': 'assign_code', 'link_id': link.pk,
            'code': '8712345678906'})

        self.assertEqual(response.status_code, 403)
        product.refresh_from_db()
        self.assertEqual(product.code, 'woocommerce-101')

    def test_mapping_rejects_a_get(self):
        response = self.client.get(self.map_url())

        self.assertEqual(response.status_code, 405)

    def test_resync_rejects_a_get(self):
        response = self.client.get(
            reverse('manage_integration_resync', args=[self.connection.pk]))

        self.assertEqual(response.status_code, 405)

    def test_sync_status_is_scoped_to_the_customer(self):
        stranger = Customer.objects.create(name='Stranger BV')
        theirs = Connection.objects.create(
            customer=stranger, platform='woocommerce', status='active')
        SyncJob.objects.create(connection=theirs, kind='product_sync',
                               processed=7)

        response = self.client.get(
            reverse('manage_integration_sync_status', args=[theirs.pk]))

        self.assertEqual(response.status_code, 404)


class ConsoleRepairTests(ConsoleTestCase):
    def test_a_merchant_can_give_a_product_the_code_on_its_label(self):
        link, product = self.placeholder()

        response = self.client.post(self.map_url(), {
            'action': 'assign_code', 'link_id': link.pk,
            'code': '8712345678906'}, follow=True)

        product.refresh_from_db()
        link.refresh_from_db()
        self.assertEqual(product.code, '8712345678906')
        self.assertTrue(link.locked)
        self.assertContains(response, 'can now be scanned')

    def test_a_code_another_product_owns_is_refused_with_a_reason(self):
        self.product('8712345678906', 'Something else')
        link, product = self.placeholder()

        response = self.client.post(self.map_url(), {
            'action': 'assign_code', 'link_id': link.pk,
            'code': '8712345678906'}, follow=True)

        product.refresh_from_db()
        self.assertEqual(product.code, 'woocommerce-101')
        self.assertContains(response, 'already uses that code')

    def test_an_unresolved_variant_can_be_pointed_at_a_product(self):
        target = self.product('8712345678906', 'Thobe white L')
        link = self.link('201', None, match_method='', title='Thobe white L')

        self.client.post(self.map_url(), {
            'action': 'map_product', 'link_id': link.pk,
            'product_code': '8712345678906'})

        link.refresh_from_db()
        self.assertEqual(link.product, target)
        self.assertTrue(link.locked)

    def test_a_variant_cannot_be_mapped_to_another_customers_product(self):
        stranger = Customer.objects.create(name='Stranger BV')
        theirs = self.product('STRANGER-1', 'Not yours', customer=stranger)
        link = self.link('202', None, match_method='')

        response = self.client.post(self.map_url(), {
            'action': 'map_product', 'link_id': link.pk,
            'product_code': 'STRANGER-1'}, follow=True)

        link.refresh_from_db()
        self.assertIsNone(link.product)
        self.assertContains(response, 'No product in your catalogue')
        self.assertEqual(theirs.external_links.count(), 0)

    def test_a_link_belonging_to_another_connection_cannot_be_repaired(self):
        stranger = Customer.objects.create(name='Stranger BV')
        other = Connection.objects.create(
            customer=stranger, platform='woocommerce', status='active')
        victim = self.product('woocommerce-301', 'Theirs', customer=stranger)
        link = self.link('301', victim, match_method='placeholder',
                         connection=other)

        response = self.client.post(self.map_url(), {
            'action': 'assign_code', 'link_id': link.pk,
            'code': '8712345678906'}, follow=True)

        victim.refresh_from_db()
        self.assertEqual(victim.code, 'woocommerce-301')
        self.assertContains(response, 'no longer in the list')

    def test_an_unknown_action_changes_nothing(self):
        link, product = self.placeholder()

        self.client.post(self.map_url(), {
            'action': 'delete_everything', 'link_id': link.pk,
            'code': '8712345678906'})

        product.refresh_from_db()
        self.assertEqual(product.code, 'woocommerce-101')

    def test_a_repair_returns_to_the_page_the_merchant_was_on(self):
        link, _product = self.placeholder()

        response = self.client.post(self.map_url(), {
            'action': 'assign_code', 'link_id': link.pk,
            'code': '8712345678906', 'needs_code_page': '2',
            'unresolved_page': '3'})

        self.assertIn('needs_code_page=2', response['Location'])
        self.assertIn('unresolved_page=3', response['Location'])

    def test_resync_queues_a_job(self):
        response = self.client.post(
            reverse('manage_integration_resync', args=[self.connection.pk]),
            follow=True)

        self.assertEqual(
            SyncJob.objects.filter(connection=self.connection,
                                   kind='product_sync').count(), 1)
        self.assertContains(response, 'Re-sync queued')

    def test_clicking_resync_twice_does_not_stack_jobs(self):
        url = reverse('manage_integration_resync', args=[self.connection.pk])

        self.client.post(url)
        self.client.post(url)

        self.assertEqual(
            SyncJob.objects.filter(connection=self.connection).count(), 1)

    def test_resync_on_another_customers_connection_is_not_found(self):
        stranger = Customer.objects.create(name='Stranger BV')
        theirs = Connection.objects.create(
            customer=stranger, platform='woocommerce', status='active')

        response = self.client.post(
            reverse('manage_integration_resync', args=[theirs.pk]))

        self.assertEqual(response.status_code, 404)
        self.assertEqual(SyncJob.objects.count(), 0)
