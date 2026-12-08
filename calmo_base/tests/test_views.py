from lxml import etree

from odoo.tests import tagged

from .common import CalmoCommon

ACTIONS = (
    'calmo_base.action_calmo_service',
    'calmo_base.action_calmo_server',
    'calmo_base.action_calmo_project',
    'calmo_base.action_calmo_provisioning',
    'calmo_base.action_calmo_provisioning_template',
    'calmo_base.action_calmo_account',
)


@tagged('post_install', '-at_install')
class TestCalmoViews(CalmoCommon):

    def test_every_view_loads(self):
        for xmlid in ACTIONS:
            action = self.env.ref(xmlid)
            for user in (self.env.user, self.user, self.operator, self.manager):
                with self.subTest(action=xmlid, user=user.login):
                    views = self.env[action.res_model].with_user(user).get_views(
                        [(False, 'list'), (False, 'form'), (False, 'search')],
                    )
                    self.assertEqual(set(views['views']), {'list', 'form', 'search'})

    def test_wizard_view_loads(self):
        views = self.env['calmo.service.delete.wizard'].with_user(self.manager).get_views([(False, 'form')])
        self.assertIn('confirmation', views['models']['calmo.service.delete.wizard']['fields'])

    def test_actions_have_their_own_paths(self):
        for xmlid in ACTIONS:
            self.assertTrue(self.env.ref(xmlid).path.startswith('calmo-'))

    def test_secrets_are_not_sent_to_non_administrators(self):
        views = self.env['calmo.account'].with_user(self.manager).get_views([(False, 'form')])
        fields = views['models']['calmo.account']['fields']
        self.assertNotIn('api_token', fields)
        self.assertNotIn('webhook_secret', fields)
        self.assertNotIn('api_token', views['views']['form']['arch'])

    def test_create_button_follows_the_rights(self):
        def invisible(user):
            arch = self.env['calmo.service'].with_user(user).get_views([(False, 'form')])['views']['form']['arch']
            return [node.get('invisible') for node in etree.fromstring(arch).xpath('//button[@name="action_create_on_platform"]')]
        # operators only create demo and test services
        self.assertEqual(invisible(self.operator), ["state != 'draft' or type not in ('demo', 'test')"])
        self.assertEqual(len(invisible(self.manager)), 2)
        self.assertEqual(invisible(self.user), [])
