from datetime import date

from freezegun import freeze_time
from psycopg2 import IntegrityError

from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.calmo_base.lib.client import CalmoApiError

from .common import CalmoSubscriptionCommon

PROVISION = ('POST', 'provisioning-templates/template-1/provision')


@tagged('post_install', '-at_install')
class TestCalmoSubscriptionFlow(CalmoSubscriptionCommon):

    def provisionings(self, order):
        return self.env['calmo.provisioning'].search([('sale_order_id', '=', order.id)])

    def place_order(self, provisioning):
        with self.mock_api({PROVISION: {'data': self.provisioning_data(status='pending')}}):
            provisioning.with_user(self.manager).action_order()

    def complete(self, provisioning):
        routes = {
            ('GET', 'provisionings/provisioning-1'): {'data': self.provisioning_data(
                status='completed', server_uuid='server-new', service_uuid='service-new',
            )},
            ('GET', 'servers/server-new'): {'data': self.server_data('server-new', name="ACME Inc.")},
            ('GET', 'service-odoo/service-new'): {'data': self.service_data(
                'service-new', server_uuid='server-new', project_uuid='project-new', project_name="ACME Inc.",
            )},
        }
        with self.mock_api(routes):
            provisioning.with_user(self.operator).action_refresh()

    # ------------------------------------------------------------------
    # New subscription: a server order is prepared, never placed
    # ------------------------------------------------------------------

    def test_confirmation_prepares_a_draft_server_order(self):
        with self.mock_api() as api:
            subscription = self.start_subscription([self.hosting, self.hosting_byo, self.support])
        self.assertFalse(api.calls, "Confirming a subscription must not call the platform")

        provisioning = self.provisionings(subscription)
        self.assertRecordValues(provisioning, [{
            'state': 'draft',
            'template_id': self.template.id,
            'account_id': self.account.id,
            'customer_name': "ACME Inc.",
            'partner_id': self.customer.id,
            'project_id': False,
            'new_project_name': "ACME Inc.",
            'sale_line_id': self.line_of(subscription, self.hosting).id,
            'uuid': False,
        }])
        activity = self.activities(subscription, "Confirm server order")
        self.assertEqual(len(activity), 1)
        self.assertEqual(activity.user_id, subscription.user_id)
        self.assertIn(f'data-oe-id="{provisioning.id}"', activity.note)
        self.assertEqual(subscription.calmo_provisioning_count, 1)

        # preparing again finds the open order
        subscription._calmo_prepare_provisionings()
        self.assertEqual(self.provisionings(subscription), provisioning)

    def test_existing_project_of_the_customer_is_used(self):
        self.project.partner_id = self.customer
        subscription = self.start_subscription([self.hosting])
        self.assertRecordValues(self.provisionings(subscription), [{
            'project_id': self.project.id, 'new_project_name': False,
        }])

    def test_quantity_above_one_prepares_one_order(self):
        subscription = self.start_subscription([(self.hosting, 3)])
        self.assertEqual(len(self.provisionings(subscription)), 1)
        activity = self.activities(subscription, "Order the remaining servers")
        self.assertEqual(len(activity), 1)
        self.assertIn("Managed Odoo Server", activity.note)

    def test_archived_template_prepares_nothing(self):
        self.template.active = False
        subscription = self.start_subscription([self.hosting, self.support])
        self.assertFalse(self.provisionings(subscription))
        self.assertFalse(self.activities(subscription, "Confirm server order"))
        activity = self.activities(subscription, "Server order not prepared")
        self.assertEqual(len(activity), 1)
        self.assertIn("Managed Odoo Server", activity.note)
        self.assertTrue(self.line_of(subscription, self.hosting).calmo_unlinked_hosting)

    def test_lines_with_a_server_are_not_ordered_again(self):
        subscription = self.create_subscription([self.hosting])
        self.linked_server(self.line_of(subscription, self.hosting))
        with freeze_time('2026-01-01'):
            subscription.action_confirm()
        self.assertFalse(self.provisionings(subscription))
        self.assertFalse(self.activities(subscription, "Confirm server order"))

    def test_one_open_order_per_line(self):
        subscription = self.start_subscription([self.hosting])
        provisioning = self.provisionings(subscription)
        values = {
            'template_id': self.template.id,
            'customer_name': "ACME Inc.",
            'sale_line_id': provisioning.sale_line_id.id,
        }
        with self.assertRaises(IntegrityError), mute_logger('odoo.sql_db'):
            self.env['calmo.provisioning'].create(values)
        provisioning.action_cancel()
        provisioning.flush_recordset(['state'])
        retry = self.env['calmo.provisioning'].create(values)
        self.assertEqual(retry.sale_order_id, subscription)

    def test_order_completion_links_the_server(self):
        subscription = self.start_subscription([self.hosting])
        provisioning = self.provisionings(subscription)
        self.place_order(provisioning)
        self.assertEqual(provisioning.state, 'running')

        self.complete(provisioning)

        server = provisioning.server_id
        self.assertRecordValues(server, [{
            'uuid': 'server-new',
            'sale_line_id': self.line_of(subscription, self.hosting).id,
            'partner_id': self.customer.id,
            'billing_state': 'active',
        }])
        self.assertEqual(provisioning.service_id.project_id.partner_id, self.customer)
        self.assertEqual(provisioning.service_id.partner_id, self.customer)
        self.assertFalse(self.line_of(subscription, self.hosting).calmo_unlinked_hosting)
        self.assertTrue(any("is ready and linked" in message.body for message in subscription.message_ids))
        self.assertEqual(subscription.calmo_server_count, 1)
        self.assertEqual(subscription.calmo_service_count, 1)

    def test_order_failure_schedules_an_activity(self):
        subscription = self.start_subscription([self.hosting])
        provisioning = self.provisionings(subscription)
        self.place_order(provisioning)
        routes = {('GET', 'provisionings/provisioning-1'): {'data': self.provisioning_data(
            status='failed', last_error="The cloud provider has no capacity.",
        )}}
        with self.mock_api(routes):
            provisioning.action_refresh()
        activity = self.activities(subscription, "Server order failed")
        self.assertEqual(len(activity), 1)
        self.assertIn("no capacity", activity.note)

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_order_with_unknown_outcome_schedules_an_activity(self):
        subscription = self.start_subscription([self.hosting])
        provisioning = self.provisionings(subscription)
        lost = CalmoApiError("The platform did not answer.", unknown_outcome=True)
        with self.mock_api({PROVISION: lost}):
            provisioning.with_user(self.manager).action_order()
        self.assertEqual(provisioning.state, 'failed')
        self.assertEqual(len(self.activities(subscription, "Server order failed")), 1)

    # ------------------------------------------------------------------
    # Renewal and upsell: links move, nothing is ordered
    # ------------------------------------------------------------------

    def test_renewal_moves_the_server_links(self):
        subscription = self.start_subscription([self.hosting, self.hosting_byo, self.support])
        hosting_server = self.linked_server(self.line_of(subscription, self.hosting), uuid='server-hosting')
        byo_server = self.linked_server(self.line_of(subscription, self.hosting_byo), uuid='server-byo')
        prepared = self.provisionings(subscription)

        with freeze_time('2026-02-01'), self.mock_api() as api:
            renewal = self.env['sale.order'].browse(subscription.prepare_renewal_order()['res_id'])
            self.assertEqual(renewal.subscription_state, '2_renewal')
            renewal.action_confirm()

        self.assertFalse(api.calls)
        self.assertEqual(subscription.subscription_state, '5_renewed')
        self.assertEqual(renewal.subscription_state, '3_progress')
        self.assertEqual(renewal.origin_order_id, subscription)
        self.assertEqual(hosting_server.sale_line_id, self.line_of(renewal, self.hosting))
        self.assertEqual(byo_server.sale_line_id, self.line_of(renewal, self.hosting_byo))
        self.assertEqual(self.line_of(renewal, self.hosting).parent_line_id, self.line_of(subscription, self.hosting))
        self.assertEqual((hosting_server | byo_server).mapped('billing_state'), ['active', 'active'])
        self.assertFalse(renewal.order_line.filtered('calmo_unlinked_hosting'))
        # no server is ordered for a renewal, the prepared one moves with the line, and a renewal is no end
        self.assertEqual(self.env['calmo.provisioning'].search([]), prepared)
        self.assertRecordValues(prepared, [{'state': 'draft', 'sale_line_id': self.line_of(renewal, self.hosting).id}])
        self.assertFalse(self.activities(subscription, "Subscription ended"))
        self.assertTrue(any("Servers and server orders moved from" in message.body for message in renewal.message_ids))

    def test_renewal_moves_a_running_server_order(self):
        subscription = self.start_subscription([self.hosting])
        provisioning = self.provisionings(subscription)
        self.place_order(provisioning)
        with freeze_time('2026-02-01'):
            renewal = self.env['sale.order'].browse(subscription.prepare_renewal_order()['res_id'])
            renewal.action_confirm()
        self.assertEqual(provisioning.sale_line_id, self.line_of(renewal, self.hosting))

        self.complete(provisioning)
        self.assertRecordValues(provisioning.server_id, [{
            'sale_line_id': self.line_of(renewal, self.hosting).id, 'billing_state': 'active',
        }])
        self.assertFalse(self.activities(subscription | renewal, "Subscription ended"))

    def test_renewal_keeps_a_server_order_the_line_cannot_take(self):
        subscription = self.start_subscription([self.hosting])
        provisioning = self.provisionings(subscription)
        with freeze_time('2026-02-01'):
            renewal = self.env['sale.order'].browse(subscription.prepare_renewal_order()['res_id'])
            other = self.env['calmo.provisioning'].create({
                'template_id': self.template.id,
                'customer_name': "ACME Inc.",
                'sale_line_id': self.line_of(renewal, self.hosting).id,
            })
            renewal.action_confirm()
        self.assertEqual(provisioning.sale_line_id, self.line_of(subscription, self.hosting))
        self.assertEqual(other.sale_line_id, self.line_of(renewal, self.hosting))
        self.assertTrue(any("stay linked to" in message.body for message in renewal.message_ids))

    def test_renewal_without_matching_line_keeps_the_link(self):
        subscription = self.start_subscription([self.hosting_byo, self.support])
        server = self.linked_server(self.line_of(subscription, self.hosting_byo))
        with freeze_time('2026-02-01'):
            renewal = self.env['sale.order'].browse(subscription.prepare_renewal_order()['res_id'])
            self.line_of(renewal, self.hosting_byo).product_uom_qty = 0
            renewal.action_confirm()
        self.assertEqual(server.sale_line_id, self.line_of(subscription, self.hosting_byo))
        self.assertEqual(server.billing_state, 'ended')
        self.assertTrue(any("stay linked to" in message.body for message in renewal.message_ids))

    def test_renewal_with_two_lines_of_the_product_follows_the_parent_line(self):
        subscription = self.start_subscription([self.hosting_byo, (self.hosting_byo, 2)])
        first, second = subscription.order_line.sorted('id')
        server_one = self.linked_server(first, uuid='server-one')
        server_two = self.linked_server(second, uuid='server-two')
        with freeze_time('2026-02-01'):
            renewal = self.env['sale.order'].browse(subscription.prepare_renewal_order()['res_id'])
            renewal.action_confirm()
        self.assertEqual(server_one.sale_line_id.parent_line_id, first)
        self.assertEqual(server_two.sale_line_id.parent_line_id, second)
        self.assertEqual(server_one.sale_order_id, renewal)

    def test_upsell_orders_nothing(self):
        subscription = self.start_subscription([self.hosting, self.support])
        server = self.linked_server(self.line_of(subscription, self.hosting))
        prepared = self.provisionings(subscription)

        with freeze_time('2026-01-15'), self.mock_api() as api:
            upsell = self.env['sale.order'].browse(subscription.prepare_upsell_order()['res_id'])
            self.assertEqual(upsell.subscription_state, '7_upsell')
            self.line_of(upsell, self.hosting).product_uom_qty = 1
            upsell.order_line = [(0, 0, {'product_id': self.hosting_byo.id, 'product_uom_qty': 1})]
            upsell.action_confirm()

        self.assertFalse(api.calls)
        self.assertEqual(self.line_of(subscription, self.hosting).product_uom_qty, 2)
        self.assertEqual(server.sale_line_id, self.line_of(subscription, self.hosting))
        self.assertEqual(self.provisionings(subscription), prepared)
        self.assertFalse(self.provisionings(upsell))
        # the hosting sold by the upsell has no server yet, which the reconciliation shows
        self.assertTrue(self.line_of(subscription, self.hosting_byo).calmo_unlinked_hosting)
        self.assertFalse(upsell.order_line.filtered('calmo_unlinked_hosting'))

    # ------------------------------------------------------------------
    # End of the subscription: ask, never stop
    # ------------------------------------------------------------------

    def test_close_asks_about_each_server_once(self):
        subscription = self.start_subscription([self.hosting_byo, self.support])
        server = self.linked_server(self.line_of(subscription, self.hosting_byo), uuid='server-churn')
        reason = self.env.ref('sale_subscription.close_reason_1')

        with self.mock_api() as api:
            wizard = self.env['sale.subscription.close.reason.wizard'].with_context(
                active_id=subscription.id,
            ).create({'close_reason_id': reason.id})
            wizard.set_close()
        self.assertFalse(api.calls, "Closing a subscription must not stop anything")
        self.assertRecordValues(subscription, [{'subscription_state': '6_churn', 'close_reason_id': reason.id}])
        self.assertEqual(server.billing_state, 'ended')
        self.assertTrue(server.active)
        activity = self.activities(subscription, "Subscription ended")
        self.assertEqual(activity.summary, "Subscription ended: decide what happens to server server-churn")
        self.assertEqual(activity.user_id, subscription.user_id)

        # closing again (e.g. the expiration cron) adds nothing
        subscription.set_close(reason.id)
        self.assertEqual(len(self.activities(subscription, "Subscription ended")), 1)

        subscription.reopen_order()
        self.assertEqual(subscription.subscription_state, '3_progress')
        self.assertEqual(server.billing_state, 'active')

        subscription.set_close()
        self.assertEqual(subscription.subscription_state, '6_churn')
        self.assertEqual(len(self.activities(subscription, "Subscription ended")), 1)
        self.activities(subscription, "Subscription ended").action_done()
        subscription.reopen_order()
        subscription.set_close(close_reason_id=reason.id)
        self.assertEqual(len(self.activities(subscription, "Subscription ended")), 1)

    def test_close_withdraws_the_prepared_server_orders(self):
        subscription = self.start_subscription([self.hosting])
        provisioning = self.provisionings(subscription)
        subscription.set_close()
        self.assertEqual(provisioning.state, 'cancelled')
        self.assertFalse(self.activities(subscription, "Confirm server order"))
        self.assertTrue(any("prepared server orders were cancelled" in message.body
                            for message in subscription.message_ids))

    def test_cancel_withdraws_the_prepared_server_orders_and_asks_about_the_servers(self):
        subscription = self.create_subscription([self.hosting, self.hosting_byo])
        with freeze_time('2026-01-01'):
            subscription.action_confirm()
        server = self.linked_server(self.line_of(subscription, self.hosting_byo), uuid='server-cancel')
        provisioning = self.provisionings(subscription)

        with self.mock_api() as api:
            subscription.with_context(disable_cancel_warning=True).action_cancel()
        self.assertFalse(api.calls, "Cancelling a subscription must not stop anything")
        self.assertRecordValues(subscription, [{'state': 'cancel', 'subscription_state': False}])
        self.assertEqual(server.billing_state, 'ended')
        self.assertEqual(provisioning.state, 'cancelled')
        self.assertFalse(self.activities(subscription, "Confirm server order"))
        self.assertEqual(
            self.activities(subscription, "Subscription ended").summary,
            "Subscription ended: decide what happens to server server-cancel",
        )
        with self.assertRaises(UserError):
            provisioning.with_user(self.manager).action_order()

    def test_server_ordered_before_the_end_asks_when_it_is_ready(self):
        subscription = self.start_subscription([self.hosting])
        provisioning = self.provisionings(subscription)
        self.place_order(provisioning)
        subscription.set_close()
        self.assertEqual(provisioning.state, 'running')
        self.assertFalse(self.activities(subscription, "Subscription ended"))

        self.complete(provisioning)
        self.assertRecordValues(provisioning.server_id, [{
            'sale_line_id': self.line_of(subscription, self.hosting).id, 'billing_state': 'ended',
        }])
        self.assertEqual(len(self.activities(subscription, "Subscription ended")), 1)

    def test_close_at_the_end_of_the_period_waits_for_the_end(self):
        self.plan_month.write({'user_closable': True, 'user_closable_options': 'end_of_period'})
        subscription = self.start_subscription([self.hosting_byo])
        self.linked_server(self.line_of(subscription, self.hosting_byo))
        with freeze_time('2026-01-10'):
            subscription.with_context(allow_future_end_date=True).set_close()
        self.assertRecordValues(subscription, [{'subscription_state': '3_progress', 'end_date': date(2026, 1, 31)}])
        self.assertFalse(self.activities(subscription, "Subscription ended"))
        with freeze_time('2026-02-02'):
            self.env['sale.order']._cron_subscription_expiration()
        self.assertEqual(subscription.subscription_state, '6_churn')
        self.assertEqual(len(self.activities(subscription, "Subscription ended")), 1)
