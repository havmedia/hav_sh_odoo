from odoo.tests import tagged

from .common import CalmoSubscriptionCommon

ACTIONS = (
    'calmo_subscription.action_calmo_server_unlinked',
    'calmo_subscription.action_calmo_server_ended',
    'calmo_subscription.action_calmo_unlinked_hosting_lines',
)


@tagged('post_install', '-at_install')
class TestCalmoSubscriptionViews(CalmoSubscriptionCommon):

    def test_billing_actions_load(self):
        for xmlid in ACTIONS:
            action = self.env.ref(xmlid)
            self.assertTrue(action.path.startswith('calmo-'))
            with self.subTest(action=xmlid):
                views = self.env[action.res_model].with_user(self.seller).get_views(
                    action.views + [(False, 'search')],
                )
                self.assertEqual(set(views['views']), {'list', 'form', 'search'})

    def test_forms_load_with_and_without_calmo_rights(self):
        for model in ('sale.order', 'res.partner', 'product.template'):
            for user in (self.seller, self.sale_user):
                with self.subTest(model=model, user=user.login):
                    arch = self.env[model].with_user(user).get_views([(False, 'form')])['views']['form']['arch']
                    self.assertEqual('calmo_' in arch, user == self.seller)
        for model in ('calmo.server', 'calmo.provisioning'):
            for user in (self.seller, self.calmo_user):
                with self.subTest(model=model, user=user.login):
                    arch = self.env[model].with_user(user).get_views([(False, 'form')])['views']['form']['arch']
                    self.assertEqual('sale_line_id' in arch, user == self.seller)

    def test_seller_without_calmo_rights_confirms_a_hosting_subscription(self):
        subscription = self.create_subscription([self.hosting])
        subscription.user_id = self.sale_user
        subscription = subscription.with_user(self.sale_user)
        subscription.action_confirm()
        provisioning = self.env['calmo.provisioning'].search([('sale_order_id', '=', subscription.id)])
        self.assertEqual(provisioning.state, 'draft')
        subscription.set_close()
        self.assertEqual(subscription.subscription_state, '6_churn')
