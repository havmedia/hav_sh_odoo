from odoo.exceptions import AccessError
from odoo.tests import tagged

from .common import CalmoSubscriptionCommon


@tagged('post_install', '-at_install')
class TestCalmoBilling(CalmoSubscriptionCommon):

    def test_provisioning_template_marks_hosting_products(self):
        product = self.env['product.template'].create({'name': "Plain"})
        self.assertFalse(product.calmo_hosting)
        product.calmo_provisioning_template_id = self.template
        self.assertTrue(product.calmo_hosting)
        self.assertTrue(self.hosting.calmo_hosting)
        self.assertTrue(self.hosting_byo.calmo_hosting)
        self.assertFalse(self.support.calmo_hosting)

    def test_billing_state(self):
        subscription = self.start_subscription([self.hosting_byo])
        line = self.line_of(subscription, self.hosting_byo)
        self.assertEqual(self.server.billing_state, 'unlinked')

        self.server.sale_line_id = line
        self.assertRecordValues(self.server, [{
            'sale_order_id': subscription.id,
            'subscription_state': '3_progress',
            'billing_state': 'active',
        }])
        subscription.pause_subscription()
        self.assertEqual(self.server.billing_state, 'active')
        subscription.resume_subscription()

        subscription.set_close()
        self.assertEqual(self.server.billing_state, 'ended')

        self.server.internal = True
        self.assertEqual(self.server.billing_state, 'internal')
        system = self.env['calmo.server'].create({
            'account_id': self.account.id, 'uuid': 'server-system', 'name': "Monitoring", 'system_only': True,
        })
        self.assertEqual(system.billing_state, 'internal')

    def test_system_only_server_linked_by_hand_is_billed(self):
        # e.g. a customer's server that runs no Odoo but is paid for
        subscription = self.start_subscription([self.hosting_byo])
        system = self.env['calmo.server'].create({
            'account_id': self.account.id, 'uuid': 'server-system', 'name': "Web server", 'system_only': True,
        })
        self.assertEqual(system.billing_state, 'internal')
        system.sale_line_id = self.line_of(subscription, self.hosting_byo)
        self.assertEqual(system.billing_state, 'active')
        subscription.set_close()
        self.assertEqual(system.billing_state, 'ended')
        system.sale_line_id = False
        self.assertEqual(system.billing_state, 'internal')
        # marked internal by hand wins over a link
        system.write({'sale_line_id': self.line_of(subscription, self.hosting_byo).id, 'internal': True})
        self.assertEqual(system.billing_state, 'internal')

    def test_link_to_a_quotation_counts_as_ended(self):
        quotation = self.create_subscription([self.hosting_byo])
        self.server.sale_line_id = self.line_of(quotation, self.hosting_byo)
        self.assertEqual(self.server.billing_state, 'ended')
        quotation.action_cancel()
        self.assertEqual(self.server.billing_state, 'ended')

    def test_link_fills_the_customer(self):
        subscription = self.start_subscription([self.hosting_byo])
        self.server.sale_line_id = self.line_of(subscription, self.hosting_byo)
        self.assertEqual(self.server.partner_id, self.customer)

        other = self.env['res.partner'].create({'name': "Other Customer"})
        server = self.env['calmo.server'].create({
            'account_id': self.account.id, 'uuid': 'server-2', 'name': "Two", 'partner_id': other.id,
        })
        server.sale_line_id = self.line_of(subscription, self.hosting_byo)
        self.assertEqual(server.partner_id, other)

    def test_hosting_lines_without_server(self):
        subscription = self.start_subscription([self.hosting_byo, self.support])
        hosting_line = self.line_of(subscription, self.hosting_byo)
        self.assertTrue(hosting_line.calmo_unlinked_hosting)
        self.assertFalse(self.line_of(subscription, self.support).calmo_unlinked_hosting)
        unlinked = self.env['sale.order.line'].search([('calmo_unlinked_hosting', '=', True)])
        self.assertEqual(unlinked, hosting_line)

        server = self.linked_server(hosting_line)
        self.assertFalse(hosting_line.calmo_unlinked_hosting)
        # a server deleted on the platform no longer counts
        server.active = False
        self.assertTrue(hosting_line.calmo_unlinked_hosting)
        server.active = True

        subscription.set_close()
        self.assertFalse(hosting_line.calmo_unlinked_hosting)
        quotation = self.create_subscription([self.hosting_byo])
        self.assertFalse(quotation.order_line.calmo_unlinked_hosting)

    def test_suggest_subscription(self):
        subscription = self.start_subscription([self.hosting_byo])
        two_lines_customer = self.env['res.partner'].create({'name': "Big Customer", 'is_company': True})
        self.start_subscription([self.hosting_byo, self.hosting_byo], partner=two_lines_customer)
        lonely_customer = self.env['res.partner'].create({'name': "No Subscription"})

        Server = self.env['calmo.server']
        values = {'account_id': self.account.id}
        unique = Server.create(dict(values, uuid='s-unique', name="Unique", partner_id=self.contact.id))
        ambiguous = Server.create(dict(values, uuid='s-ambiguous', name="Ambiguous", partner_id=two_lines_customer.id))
        without_line = Server.create(dict(values, uuid='s-without-line', name="Lonely", partner_id=lonely_customer.id))
        without_customer = Server.create(dict(values, uuid='s-without-customer', name="Anonymous"))
        internal = Server.create(dict(values, uuid='s-internal', name="Internal", internal=True, partner_id=self.customer.id))
        servers = unique | ambiguous | without_line | without_customer | internal

        with self.assertRaises(AccessError):
            servers.with_user(self.calmo_user).action_suggest_subscription()
        action = servers.with_user(self.operator).action_suggest_subscription()

        self.assertEqual(
            action['params']['message'], "1 linked, 1 ambiguous, 1 without hosting line, 1 without customer.",
        )
        self.assertEqual(unique.sale_line_id, self.line_of(subscription, self.hosting_byo))
        self.assertEqual(unique.billing_state, 'active')
        self.assertFalse((ambiguous | without_line | without_customer | internal).sale_line_id)

        # the line is taken now: a second server of the customer is not linked to it
        second = Server.create(dict(values, uuid='s-second', name="Second", partner_id=self.customer.id))
        action = second.with_user(self.operator).action_suggest_subscription()
        self.assertFalse(second.sale_line_id)
        self.assertIn("1 without hosting line", action['params']['message'])

    def test_order_smart_buttons(self):
        subscription = self.start_subscription([self.hosting_byo])
        server = self.linked_server(self.line_of(subscription, self.hosting_byo), uuid='server-order')
        self.env['calmo.service'].create({
            'account_id': self.account.id, 'uuid': 'service-order', 'name': "ACME Live",
            'state': 'active', 'server_id': server.id,
        })
        subscription = subscription.with_user(self.seller)
        self.assertRecordValues(subscription, [{
            'calmo_server_count': 1,
            'calmo_service_count': 1,
            'calmo_provisioning_count': 0,
        }])
        servers = self.env['calmo.server'].search(subscription.action_view_calmo_servers()['domain'])
        self.assertEqual(servers, server)
        services = self.env['calmo.service'].search(subscription.action_view_calmo_services()['domain'])
        self.assertEqual(services.uuid, 'service-order')

    def test_partner_hosting_button(self):
        subscription = self.start_subscription([self.hosting_byo])
        self.linked_server(self.line_of(subscription, self.hosting_byo), uuid='server-partner')
        self.project.partner_id = self.customer
        self.env['calmo.service'].create({
            'account_id': self.account.id, 'uuid': 'service-demo', 'name': "ACME Demo",
            'state': 'active', 'server_id': self.server.id, 'project_id': self.project.id,
        })
        for partner in (self.customer, self.contact):
            self.assertEqual(partner.with_user(self.calmo_user).calmo_hosting_count, 2)
        action = self.contact.with_user(self.calmo_user).action_view_calmo_hosting()
        self.assertEqual(action['res_model'], 'calmo.server')
        self.assertEqual(self.env['calmo.server'].search(action['domain']).uuid, 'server-partner')

        demo_customer = self.env['res.partner'].create({'name': "Prospect"})
        self.project.partner_id = demo_customer
        action = demo_customer.with_user(self.calmo_user).action_view_calmo_hosting()
        self.assertEqual(action['res_model'], 'calmo.service')
        self.assertEqual(self.env['calmo.service'].search(action['domain']).uuid, 'service-demo')
