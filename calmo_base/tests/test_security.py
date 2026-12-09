from lxml import etree

from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged
from odoo.tools import file_open

from .common import CalmoCommon

SECRET_FIELDS = (
    'api_token', 'webhook_secret', 'webhook_key', 'webhook_url', 'webhook_ids', 'oauth_ids', 'oauth_client_id',
    'oauth_access_token', 'oauth_refresh_token', 'oauth_access_expires_at', 'oauth_refresh_expires_at',
)


@tagged('post_install', '-at_install')
class TestCalmoSecurity(CalmoCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.service = cls.env['calmo.service'].create({
            'account_id': cls.account.id, 'uuid': 'service-1', 'name': "ACME Live",
            'state': 'active', 'type': 'live', 'server_id': cls.server.id,
        })
        cls.admin = new_test_user(cls.env, login='calmo_admin', groups='base.group_system')

    def test_secrets_are_for_administrators_only(self):
        for user in (self.user, self.operator, self.manager):
            account = self.account.with_user(user)
            self.assertEqual(account.name, "Test Team")
            self.assertFalse(set(SECRET_FIELDS) & set(account.fields_get()))
            for field in SECRET_FIELDS:
                with self.assertRaises(AccessError):
                    account.read([field])
        account = self.account.with_user(self.admin)
        self.assertEqual(account.api_token, 'secret-token')
        self.assertEqual(account.webhook_secret, 'webhook-secret')
        self.assertTrue(account.webhook_url.endswith(f'/calmo/webhook/{account.webhook_key}'))

    def test_webhook_key_is_random(self):
        other = self.env['calmo.account'].create({'name': "Other"})
        self.assertGreaterEqual(len(other.webhook_key), 40)
        self.assertNotEqual(other.webhook_key, self.account.webhook_key)
        self.assertFalse(other.copy().webhook_key == other.webhook_key)

    def test_administrators_are_managers(self):
        self.assertTrue(self.admin.has_group('calmo_base.group_calmo_manager'))
        self.assertTrue(self.manager.has_group('calmo_base.group_calmo_user'))
        self.assertFalse(self.operator.has_group('calmo_base.group_calmo_manager'))

    def test_users_without_group_see_nothing(self):
        for model in ('calmo.account', 'calmo.project', 'calmo.server', 'calmo.service',
                      'calmo.provisioning.template', 'calmo.provisioning'):
            with self.assertRaises(AccessError):
                self.env[model].with_user(self.employee).search([])
        portal = new_test_user(self.env, login='calmo_portal', groups='base.group_portal')
        with self.assertRaises(AccessError):
            self.env['calmo.service'].with_user(portal).search([])
        menu = self.env.ref('calmo_base.menu_calmo_root')
        visible = self.env['ir.ui.menu'].with_user(self.employee)._visible_menu_ids()
        self.assertNotIn(menu.id, visible)
        self.assertIn(menu.id, self.env['ir.ui.menu'].with_user(self.user)._visible_menu_ids())
        configuration = self.env.ref('calmo_base.menu_calmo_configuration')
        self.assertNotIn(configuration.id, self.env['ir.ui.menu'].with_user(self.operator)._visible_menu_ids())
        self.assertIn(configuration.id, self.env['ir.ui.menu'].with_user(self.manager)._visible_menu_ids())

    def test_users_read_only(self):
        service = self.service.with_user(self.user)
        self.assertEqual(service.name, "ACME Live")
        with self.assertRaises(AccessError):
            service.write({'description': "Changed"})
        with self.assertRaises(AccessError):
            self.server.with_user(self.user).write({'internal': True})

    def test_operators_edit_links(self):
        customer = self.env['res.partner'].create({'name': "ACME Inc."})
        self.server.with_user(self.operator).write({'partner_id': customer.id, 'internal': False})
        self.project.with_user(self.operator).write({'partner_id': customer.id})
        with self.assertRaises(AccessError):
            self.env['calmo.server'].with_user(self.operator).create({'account_id': self.account.id, 'name': "New"})
        with self.assertRaises(AccessError):
            self.account.with_user(self.operator).write({'name': "Renamed"})

    def test_actions_check_groups(self):
        checks = [
            (self.account, 'action_test_connection', self.operator),
            (self.account, 'action_sync_now', self.user),
            (self.service, 'action_create_on_platform', self.user),
            (self.service, 'action_start', self.user),
            (self.service, 'action_stop', self.user),
            (self.service, 'action_restart', self.user),
            (self.service, 'action_backup', self.user),
            (self.service, 'action_refresh', self.user),
            (self.service, 'action_request_deletion', self.operator),
            (self.server, 'action_refresh', self.user),
        ]
        with self.mock_api() as api:
            for record, method, user in checks:
                with self.subTest(method=method, user=user.login), self.assertRaises(AccessError):
                    getattr(record.with_user(user), method)()
        self.assertFalse(api.calls)

    def test_deletion_wizard_checks_group(self):
        wizard = self.env['calmo.service.delete.wizard'].create({
            'service_id': self.service.id, 'confirmation': "ACME Live",
        })
        with self.mock_api() as api, self.assertRaises(AccessError):
            wizard.with_user(self.operator).action_confirm()
        self.assertFalse(api.calls)

    def test_superuser_passes_group_checks(self):
        self.env['calmo.service'].with_user(self.employee).sudo()._calmo_check_group('calmo_base.group_calmo_manager')
        with self.assertRaises(AccessError):
            self.env['calmo.service'].with_user(self.employee)._calmo_check_group('calmo_base.group_calmo_user')

    def test_multi_company(self):
        other_company = self.env['res.company'].create({'name': "Other Company"})
        other_account = self.env['calmo.account'].create({'name': "Other Team", 'company_id': other_company.id})
        other_service = self.env['calmo.service'].create({
            'account_id': other_account.id, 'uuid': 'service-other', 'name': "Other",
            'state': 'active', 'hostname_ids': [(0, 0, {'name': 'other.example'})],
        })
        Service = self.env['calmo.service'].with_user(self.manager)
        self.assertIn(self.service, Service.search([]))
        self.assertNotIn(other_service, Service.search([]))
        self.assertFalse(self.env['calmo.service.hostname'].with_user(self.manager).search([('name', '=', 'other.example')]))
        self.assertNotIn(other_account, self.env['calmo.account'].with_user(self.manager).search([]))

        self.manager.write({'company_ids': [(4, other_company.id)]})
        Service = Service.with_context(allowed_company_ids=[self.env.company.id, other_company.id])
        self.assertIn(other_service, Service.search([]))

    # ------------------------------------------------------------------
    # Where the token goes
    # ------------------------------------------------------------------

    def test_only_administrators_choose_where_the_token_goes(self):
        account = self.account.with_user(self.manager)
        for vals in ({'api_url': 'https://attacker.example'}, {'verify_tls': False}):
            with self.subTest(vals=vals), self.assertRaises(AccessError):
                account.write(vals)
        with self.assertRaises(AccessError):
            self.env['calmo.account'].with_user(self.manager).create({'name': "Other", 'api_url': 'https://attacker.example'})
        other = self.env['calmo.account'].with_user(self.manager).with_context(
            default_api_url='https://attacker.example', default_verify_tls=False,
        ).create({'name': "Other"})
        self.assertRecordValues(other, [{'api_url': 'https://calmo.cloud', 'verify_tls': True}])
        # the rest of the configuration stays with the managers
        account.write({'name': "Renamed", 'demo_version': '19.0'})
        self.env['calmo.account'].with_user(self.manager).create({'name': "Second Team"})

        with self.mock_api({('GET', 'team'): {'data': {'uuid': 'team-1', 'name': "HAV", 'plan': 'pro'}}}) as api:
            account.action_test_connection()
        self.assertEqual(api.calls[0][:2], ('GET', 'team'))
        self.assertEqual(self.account.api_url, 'https://calmo.test')

        self.account.with_user(self.admin).write({'api_url': 'https://calmo.example', 'verify_tls': False})
        self.assertEqual(self.account.api_url, 'https://calmo.example')

    def test_connection_fields_are_read_only_for_managers(self):
        def editable(user):
            # the connection is technical: developer mode
            with self.developer_mode():
                arch = self.env['calmo.account'].with_user(user).get_views([(False, 'form')])['views']['form']['arch']
            nodes = etree.fromstring(arch).xpath('//field[@name="api_url" or @name="verify_tls"]')
            self.assertEqual(len(nodes), 2)
            return {node.get('name'): node.get('readonly') != '1' for node in nodes}
        self.assertEqual(editable(self.manager), {'api_url': False, 'verify_tls': False})
        self.assertEqual(editable(self.admin), {'api_url': True, 'verify_tls': True})

    # ------------------------------------------------------------------
    # Values only the platform sets
    # ------------------------------------------------------------------

    def test_users_cannot_set_the_platform_identity(self):
        service = self.service.with_user(self.operator)
        for vals in ({'uuid': 'service-1?_method=DELETE&x='}, {'state': 'deleted'}, {'state': 'draft'}):
            with self.subTest(vals=vals), self.assertRaises(AccessError):
                service.write(vals)
        Service = self.env['calmo.service'].with_user(self.operator)
        with self.assertRaises(AccessError):
            Service.create({'name': "Crafted", 'uuid': '../servers/server-1?_method=DELETE&x=', 'state': 'active'})
        crafted = Service.with_context(default_uuid='../servers/server-1', default_state='active').create({'name': "Crafted"})
        self.assertRecordValues(crafted, [{'uuid': False, 'state': 'draft'}])
        with self.assertRaises(AccessError):
            self.server.with_user(self.manager).write({'uuid': 'server-2'})
        provisioning = self.env['calmo.provisioning'].create({'template_id': self.template.id, 'customer_name': "ACME"})
        with self.assertRaises(AccessError):
            provisioning.with_user(self.manager).write({'state': 'running', 'uuid': 'provisioning-1'})
        # so a live service cannot be turned into one Odoo lets delete
        with self.assertRaisesRegex(UserError, "Request its deletion"):
            service.unlink()
        self.assertTrue(self.service.exists())
        # the links stay editable
        service.write({'description': "Main ERP"})
        # administrators may read the token anyway, and correct a mirror
        self.service.with_user(self.admin).write({'uuid': 'service-2'})
        self.assertEqual(self.service.uuid, 'service-2')

    def test_a_crafted_uuid_never_reaches_the_platform(self):
        crafted = self.env['calmo.service'].create({
            'account_id': self.account.id, 'name': "Crafted", 'state': 'active',
            'uuid': '../servers/server-1?_method=DELETE&x=',
        })
        with self.mock_api() as api:
            for action in (crafted.action_stop, crafted.action_refresh):
                with self.subTest(action=action.__name__), self.assertRaisesRegex(UserError, "not an identifier"):
                    action()
        self.assertFalse(api.calls)

    # ------------------------------------------------------------------
    # Companies
    # ------------------------------------------------------------------

    def other_company_account(self):
        other_company = self.env['res.company'].create({'name': "Other Company"})
        return self.env['calmo.account'].create({
            'name': "Other Team", 'company_id': other_company.id, 'api_token': 'other-token',
        })

    def test_records_stay_with_the_accounts_of_the_user(self):
        second_account = self.env['calmo.account'].create({'name': "Second Team"})
        with self.assertRaisesRegex(UserError, "cannot be moved"):
            self.service.with_user(self.operator).write({'account_id': second_account.id})
        other_account = self.other_company_account()
        with self.assertRaises(AccessError):
            self.service.with_user(self.operator).write({'account_id': other_account.id})
        draft = self.env['calmo.service'].with_user(self.operator).create({'name': "Draft", 'account_id': self.account.id})
        with self.assertRaises(AccessError):
            draft.write({'account_id': other_account.id})
        with self.assertRaises(AccessError):
            self.env['calmo.service'].with_user(self.operator).create({'name': "Draft", 'account_id': other_account.id})
        self.assertEqual(self.service.account_id, self.account)

    def test_actions_on_records_of_other_companies_are_refused(self):
        other_account = self.other_company_account()
        other_server = self.env['calmo.server'].create({'account_id': other_account.id, 'uuid': 'server-x', 'name': "X"})
        other_service = self.env['calmo.service'].create({
            'account_id': other_account.id, 'uuid': 'service-x', 'name': "X", 'state': 'active',
        })
        with self.mock_api() as api:
            for record, user in ((other_account, self.operator), (other_server, self.operator), (other_service, self.operator)):
                method = 'action_sync_now' if record._name == 'calmo.account' else 'action_refresh'
                with self.subTest(model=record._name), self.assertRaises(AccessError):
                    getattr(record.with_user(user), method)()
        self.assertFalse(api.calls)

    # ------------------------------------------------------------------
    # Webhook key and neutralization
    # ------------------------------------------------------------------

    def test_new_webhook_key(self):
        old_key = self.account.webhook_key
        with self.assertRaises(AccessError):
            self.account.with_user(self.manager).action_generate_webhook_key()
        self.account.with_user(self.admin).action_generate_webhook_key()
        self.assertNotEqual(self.account.webhook_key, old_key)
        self.assertGreaterEqual(len(self.account.webhook_key), 40)

    def test_neutralization(self):
        signed_in = self.env['calmo.account'].create({'name': "Signed In", 'api_url': 'https://calmo.test'})
        signed_in.oauth_ids.write({
            'client_id': 'client-1', 'access_token': 'access-1', 'refresh_token': 'refresh-1',
            'access_expires_at': '2027-01-01 10:00:00', 'refresh_expires_at': '2027-03-01 10:00:00',
            'state': 'connected', 'connected_at': '2026-12-01 10:00:00', 'connected_scopes': 'services:read',
        })
        # a sign-in being approved: its device code fetches the tokens
        self.env['calmo.account.connect.wizard'].create({
            'account_id': signed_in.id, 'client_id': 'client-1', 'device_code': 'device-secret',
        })
        self.env.flush_all()
        with file_open('calmo_base/data/neutralize.sql') as script:
            self.env.cr.execute(script.read())
        self.env.invalidate_all()
        account = self.account.with_context(active_test=False)
        self.assertRecordValues(account, [{
            'active': False, 'api_token': False, 'webhook_secret': False, 'webhook_key': False, 'webhook_url': False,
        }])
        self.assertFalse(self.env['calmo.account'].search([('api_token', '!=', False)]))
        # the copy must neither use nor change the production's connected application
        self.assertRecordValues(signed_in, [{
            'active': False, 'oauth_client_id': False, 'oauth_access_token': False, 'oauth_refresh_token': False,
            'oauth_access_expires_at': False, 'oauth_refresh_expires_at': False, 'oauth_state': 'disconnected',
            'oauth_connected_at': False, 'oauth_connected_scopes': False,
        }])
        self.assertFalse(self.env['calmo.account.connect.wizard'].search([]))
        # an administrator who turns the copy back on can get a webhook URL again
        account.action_generate_webhook_key()
        self.assertTrue(account.webhook_url)
