from datetime import timedelta
from unittest.mock import patch

from freezegun import freeze_time
from lxml import etree

from odoo.exceptions import AccessError
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger

from odoo.addons.calmo_base.lib.client import CalmoApiError
from odoo.addons.calmo_base.models.calmo_provisioning import CalmoProvisioning
from odoo.addons.calmo_subscription.models.sale_order import SaleOrder

from .common import CalmoSubscriptionCommon

PROVISION = ('POST', 'provisioning-templates/template-1/provision')


@tagged('post_install', '-at_install')
class TestCalmoAutoOrder(CalmoSubscriptionCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.hosting_auto = cls.env['product.template'].create({
            'name': "Managed Odoo Server, ordered automatically",
            'type': 'service',
            'recurring_invoice': True,
            'list_price': 120.0,
            'calmo_provisioning_template_id': cls.template.id,
            'calmo_auto_order': True,
        }).product_variant_id
        cls.cron = cls.env.ref('calmo_base.ir_cron_calmo_order_provisionings')

    def provisionings(self, order):
        return self.env['calmo.provisioning'].search([('sale_order_id', '=', order.id)])

    def triggers(self):
        return self.env['ir.cron.trigger'].search([('cron_id', '=', self.cron.id)])

    def run_cron(self):
        with patch.object(CalmoProvisioning, '_calmo_commit', autospec=True):
            self.env['calmo.provisioning']._cron_order_queued()

    # ------------------------------------------------------------------
    # The product option
    # ------------------------------------------------------------------

    def test_only_managers_set_the_option(self):
        sales_manager = new_test_user(
            self.env, login='calmo_sales_manager',
            groups='sales_team.group_sale_manager,calmo_base.group_calmo_operator',
        )
        calmo_manager = new_test_user(
            self.env, login='calmo_sales_and_calmo_manager',
            groups='sales_team.group_sale_manager,calmo_base.group_calmo_manager',
        )
        product = self.hosting.product_tmpl_id
        ProductTemplate = self.env['product.template']
        values = {'name': "Auto", 'calmo_provisioning_template_id': self.template.id, 'calmo_auto_order': True}
        other = self.env['calmo.provisioning.template'].create({
            'account_id': self.account.id, 'uuid': 'template-2', 'name': "Large Server",
        })

        with self.assertRaises(AccessError):
            product.with_user(sales_manager).calmo_auto_order = True
        with self.assertRaises(AccessError):
            ProductTemplate.with_user(sales_manager).create(values)
        with self.assertRaises(AccessError):
            # changing what an automatic product orders spends money as well
            self.hosting_auto.product_tmpl_id.with_user(sales_manager).calmo_provisioning_template_id = other
        # everything else stays open to the sales managers
        product.with_user(sales_manager).write({'list_price': 95.0, 'calmo_auto_order': False})
        copy = self.hosting_auto.product_tmpl_id.with_user(sales_manager).copy()
        self.assertFalse(copy.calmo_auto_order)

        product.with_user(calmo_manager).calmo_auto_order = True
        self.assertTrue(product.calmo_auto_order)
        self.assertTrue(ProductTemplate.with_user(calmo_manager).create(values).calmo_auto_order)

    def test_clearing_the_template_clears_the_option(self):
        product = self.hosting_auto.product_tmpl_id
        product.calmo_provisioning_template_id = False
        self.assertFalse(product.calmo_auto_order)
        self.assertTrue(product.calmo_hosting)

    def test_product_form_shows_the_option_to_calmo_users(self):
        def auto_order_fields(user):
            arch = self.env['product.template'].with_user(user).get_views([(False, 'form')])['views']['form']['arch']
            return [
                (node.get('readonly'), node.get('invisible'))
                for node in etree.fromstring(arch).xpath('//field[@name="calmo_auto_order"]')
            ]
        manager = new_test_user(
            self.env, login='calmo_product_manager',
            groups='sales_team.group_sale_manager,calmo_base.group_calmo_manager',
        )
        self.assertEqual(auto_order_fields(manager), [(None, "not calmo_provisioning_template_id")])
        self.assertEqual(auto_order_fields(self.seller), [("1", "not calmo_provisioning_template_id")])
        self.assertEqual(auto_order_fields(self.sale_user), [])

    def test_open_template_on_platform_from_the_product(self):
        self.account.panel_url = 'https://calmo.cloud/admin/hav-media'
        url = 'https://calmo.cloud/admin/hav-media/provisioning-templates?search=Small%20Server'
        product = self.hosting.product_tmpl_id.with_user(self.seller)
        self.assertEqual(product.calmo_panel_url, 'https://calmo.cloud/admin/hav-media')
        self.assertEqual(product.action_calmo_open_template_on_platform()['url'], url)

        # the variant form inherits the button of the template form
        variant = self.hosting.with_user(self.seller)
        arch = variant.get_views([(False, 'form')])['views']['form']['arch']
        self.assertTrue(etree.fromstring(arch).xpath('//button[@name="action_calmo_open_template_on_platform"]'))
        self.assertEqual(variant.action_calmo_open_template_on_platform()['url'], url)

    # ------------------------------------------------------------------
    # Confirmation queues the order, the scheduled action places it
    # ------------------------------------------------------------------

    def test_confirmation_queues_the_order_without_a_to_do(self):
        before = self.triggers()
        with self.mock_api() as api:
            subscription = self.start_subscription([self.hosting_auto, self.hosting, self.support])
        self.assertFalse(api.calls, "Confirming a subscription must not call the platform")

        queued = self.provisionings(subscription).filtered('auto_order')
        manual = self.provisionings(subscription) - queued
        self.assertRecordValues(queued, [{
            'state': 'draft',
            'sale_line_id': self.line_of(subscription, self.hosting_auto).id,
            'customer_name': "ACME Inc.",
            'new_project_name': "ACME Inc.",
        }])
        self.assertRecordValues(manual, [{'state': 'draft', 'auto_order': False}])
        self.assertEqual(len(self.triggers() - before), 1)
        # the to-do names only the order that waits for a person
        activity = self.activities(subscription, "Confirm server order")
        self.assertEqual(len(activity), 1)
        self.assertIn(f'data-oe-id="{manual.id}"', activity.note)
        self.assertNotIn(f'data-oe-id="{queued.id}"', activity.note)
        self.assertTrue(any("ordered automatically" in message.body for message in subscription.message_ids))

    def test_product_without_the_option_is_unchanged(self):
        before = self.triggers()
        subscription = self.start_subscription([self.hosting])
        self.assertRecordValues(self.provisionings(subscription), [{'state': 'draft', 'auto_order': False}])
        self.assertEqual(self.triggers(), before)
        self.assertEqual(len(self.activities(subscription, "Confirm server order")), 1)
        with self.mock_api() as api:
            self.run_cron()
        self.assertFalse(api.calls)
        self.assertEqual(self.provisionings(subscription).state, 'draft')

    def test_cron_orders_and_completion_links_the_server(self):
        subscription = self.start_subscription([self.hosting_auto])
        provisioning = self.provisionings(subscription)
        with self.mock_api({PROVISION: {'data': self.provisioning_data(status='pending')}}) as api:
            self.run_cron()
            self.run_cron()
        self.assertEqual(len(api.called(*PROVISION)), 1)
        self.assertEqual(api.calls[0][3], {'customer_name': "ACME Inc."})
        # ordered on behalf of who confirmed the subscription
        self.assertNotEqual(self.env.user, self.env.ref('base.user_root'))
        self.assertRecordValues(provisioning, [{'state': 'running', 'ordered_by': self.env.user.id}])

        routes = {
            ('GET', 'provisionings/provisioning-1'): {'data': self.provisioning_data(
                status='completed', server_uuid='server-new', service_uuid='service-new',
            )},
            ('GET', 'servers/server-new'): {'data': self.server_data('server-new', name="ACME Inc.")},
            ('GET', 'service-odoo/service-new'): {'data': self.service_data(
                'service-new', server_uuid='server-new', project_uuid='project-new', project_name="ACME Inc.",
            )},
        }
        with self.mock_api(routes), patch.object(self.env.cr, 'commit'):
            self.env['calmo.account']._cron_poll_provisionings()
        self.assertRecordValues(provisioning.server_id, [{
            'uuid': 'server-new',
            'sale_line_id': self.line_of(subscription, self.hosting_auto).id,
            'partner_id': self.customer.id,
            'billing_state': 'active',
        }])
        self.assertEqual(provisioning.service_id.project_id.partner_id, self.customer)
        self.assertTrue(any("is ready and linked" in message.body for message in subscription.message_ids))

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_timeout_fails_once_and_asks_a_person(self):
        subscription = self.start_subscription([self.hosting_auto])
        provisioning = self.provisionings(subscription)
        lost = CalmoApiError("The platform did not answer.", unknown_outcome=True)
        with self.mock_api({PROVISION: lost}) as api:
            self.run_cron()
            self.run_cron()
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(provisioning.state, 'failed')
        self.assertIn("may have gone through", provisioning.last_error)
        activity = self.activities(subscription, "Server order failed")
        self.assertEqual(len(activity), 1)
        self.assertIn("may have gone through", activity.note)

    def test_refusal_fails_and_asks_a_person(self):
        subscription = self.start_subscription([self.hosting_auto])
        provisioning = self.provisionings(subscription)
        refusal = CalmoApiError("The given data was invalid.", status=422, errors={
            'customer_name': ["The customer name has already been taken."],
        })
        with self.mock_api({PROVISION: refusal}):
            self.run_cron()
        self.assertEqual(provisioning.state, 'failed')
        self.assertIn("already been taken", provisioning.last_error)
        activity = self.activities(subscription, "Server order failed")
        self.assertEqual(len(activity), 1)
        self.assertIn("already been taken", activity.note)
        # the line may be ordered again by hand
        self.assertTrue(self.line_of(subscription, self.hosting_auto).calmo_unlinked_hosting)

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_order_that_never_reaches_the_platform_asks_a_person(self):
        subscription = self.start_subscription([self.hosting_auto])
        provisioning = self.provisionings(subscription)
        unreachable = CalmoApiError("The platform could not be reached.")
        for minutes in (5, 30, 65):
            with self.mock_api({PROVISION: unreachable}), \
                    freeze_time(provisioning.create_date + timedelta(minutes=minutes)):
                self.run_cron()
            if minutes < 60:
                self.assertTrue(provisioning.auto_order)
                self.assertFalse(self.activities(subscription, "Server not ordered automatically"))
        self.assertRecordValues(provisioning, [{'state': 'draft', 'auto_order': False}])
        activity = self.activities(subscription, "Server not ordered automatically")
        self.assertEqual(len(activity), 1)
        self.assertIn("could not be reached", activity.note)
        self.assertIn(f'data-oe-id="{provisioning.id}"', activity.note)

    def test_account_without_token_prepares_a_manual_order(self):
        self.account.api_token = False
        before = self.triggers()
        subscription = self.start_subscription([self.hosting_auto])
        self.assertRecordValues(self.provisionings(subscription), [{'state': 'draft', 'auto_order': False}])
        self.assertEqual(self.triggers(), before)
        self.assertEqual(len(self.activities(subscription, "Confirm server order")), 1)
        self.assertFalse(any("ordered automatically" in message.body for message in subscription.message_ids))

    def test_token_removed_after_queueing_asks_a_person(self):
        subscription = self.start_subscription([self.hosting_auto])
        provisioning = self.provisionings(subscription)
        self.account.api_token = False
        with self.mock_api() as api:
            self.run_cron()
        self.assertFalse(api.calls)
        self.assertRecordValues(provisioning, [{'state': 'draft', 'auto_order': False}])
        self.assertEqual(len(self.activities(subscription, "Server not ordered automatically")), 1)

    def test_quantity_above_one_asks_for_the_remaining_servers(self):
        subscription = self.start_subscription([(self.hosting_auto, 3)])
        self.assertEqual(len(self.provisionings(subscription)), 1)
        activity = self.activities(subscription, "Order the remaining servers")
        self.assertEqual(len(activity), 1)
        self.assertIn("Managed Odoo Server, ordered automatically", activity.note)

    def test_option_turned_off_after_queueing_asks_a_person(self):
        subscription = self.start_subscription([self.hosting_auto])
        provisioning = self.provisionings(subscription)
        self.hosting_auto.sudo().calmo_auto_order = False
        with self.mock_api() as api:
            self.run_cron()
        self.assertFalse(api.calls)
        self.assertRecordValues(provisioning, [{'state': 'draft', 'auto_order': False}])
        activity = self.activities(subscription, "Server not ordered automatically")
        self.assertEqual(len(activity), 1)
        self.assertIn("was turned off", activity.note)

    def test_line_linked_to_a_server_after_queueing_is_not_ordered(self):
        subscription = self.start_subscription([self.hosting_auto])
        provisioning = self.provisionings(subscription)
        self.linked_server(self.line_of(subscription, self.hosting_auto))
        with self.mock_api() as api:
            self.run_cron()
        self.assertFalse(api.calls)
        self.assertEqual(provisioning.state, 'cancelled')
        self.assertTrue(any("already has the server server-linked" in message.body
                            for message in subscription.message_ids))

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_subscription_ended_while_the_order_was_sent_asks_a_person(self):
        subscription = self.start_subscription([self.hosting_auto])
        provisioning = self.provisionings(subscription)
        # left by a run that died while the order was on its way
        provisioning.sudo().ordered_at = '2026-01-01 00:05:00'
        subscription.set_close()
        self.assertEqual(provisioning.state, 'draft')
        with self.mock_api() as api:
            self.run_cron()
        self.assertFalse(api.calls)
        self.assertEqual(provisioning.state, 'failed')
        activity = self.activities(subscription, "Server order failed")
        self.assertEqual(len(activity), 1)
        self.assertIn("may have gone through", activity.note)

    def test_closed_subscription_withdraws_the_queued_order(self):
        subscription = self.start_subscription([self.hosting_auto])
        provisioning = self.provisionings(subscription)
        subscription.set_close()
        self.assertEqual(provisioning.state, 'cancelled')
        with self.mock_api() as api:
            self.run_cron()
        self.assertFalse(api.calls)

    def test_subscription_ended_before_the_cron_ran_is_not_ordered(self):
        for end in ('close', 'cancel'):
            with self.subTest(end=end):
                subscription = self.create_subscription([self.hosting_auto])
                with freeze_time('2026-01-01'):
                    subscription.action_confirm()
                provisioning = self.provisionings(subscription)
                # ended by a transaction that did not see the queued order yet
                with patch.object(SaleOrder, '_calmo_withdraw_prepared_provisionings', autospec=True):
                    if end == 'close':
                        subscription.set_close()
                    else:
                        subscription.with_context(disable_cancel_warning=True).action_cancel()
                self.assertEqual(provisioning.state, 'draft')

                with self.mock_api() as api:
                    self.run_cron()
                self.assertFalse(api.calls)
                self.assertEqual(provisioning.state, 'cancelled')
                self.assertTrue(any("no longer runs" in message.body for message in provisioning.message_ids))
                # the salesperson sees it on the subscription
                self.assertTrue(any("was cancelled, nothing was ordered" in message.body
                                    for message in subscription.message_ids))
                self.assertFalse(self.activities(subscription, "Server order failed"))

    def test_renewal_without_the_line_cancels_the_queued_order_with_a_note(self):
        subscription = self.start_subscription([self.hosting_auto, self.support])
        provisioning = self.provisionings(subscription)
        with freeze_time('2026-02-01'):
            renewal = self.env['sale.order'].browse(subscription.prepare_renewal_order()['res_id'])
            self.line_of(renewal, self.hosting_auto).product_uom_qty = 0
            renewal.action_confirm()
        self.assertEqual(provisioning.sale_order_id, subscription)
        with self.mock_api() as api:
            self.run_cron()
        self.assertFalse(api.calls)
        self.assertEqual(provisioning.state, 'cancelled')
        self.assertTrue(any("was cancelled, nothing was ordered" in message.body
                            for message in subscription.message_ids))

    def test_renewal_keeps_the_queued_order(self):
        subscription = self.start_subscription([self.hosting_auto])
        provisioning = self.provisionings(subscription)
        with freeze_time('2026-02-01'), self.mock_api() as api:
            renewal = self.env['sale.order'].browse(subscription.prepare_renewal_order()['res_id'])
            renewal.action_confirm()
        self.assertFalse(api.calls)
        self.assertRecordValues(provisioning, [{
            'state': 'draft', 'auto_order': True, 'sale_line_id': self.line_of(renewal, self.hosting_auto).id,
        }])
        self.assertEqual(len(self.provisionings(renewal)), 1)
        with self.mock_api({PROVISION: {'data': self.provisioning_data(status='pending')}}) as api:
            self.run_cron()
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(provisioning.state, 'running')
