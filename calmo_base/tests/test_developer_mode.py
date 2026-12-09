from lxml import etree

from odoo.tests import new_test_user, tagged
from odoo.tools.view_validation import get_expression_field_names

from .common import CalmoCommon

# Fields that only developer mode (?debug=1, group "Technical Features") shows, to every user who sees the view.
TECHNICAL = {
    ('calmo.account', 'list'): {'api_url', 'auth_method'},
    ('calmo.account', 'form'): {'api_url', 'verify_tls', 'team_uuid', 'panel_url', 'oauth_requested_scopes'},
    ('calmo.server', 'list'): {'ip', 'system_only', 'provision_status'},
    ('calmo.server', 'form'): {
        'ip', 'port', 'ssh_user', 'slug', 'provision_status', 'system_only', 'is_compatible', 'is_docker_installed',
        'database_postgres', 'database_postgres_running', 'proxy_traefik', 'proxy_traefik_running',
        'monitoring_telegraf', 'monitoring_telegraf_running', 'uuid', 'platform_created_at', 'platform_updated_at',
    },
    ('calmo.service', 'list'): {'platform_created_at'},
    ('calmo.service', 'form'): {
        'uuid', 'python_version', 'odoo_image_tag', 'modules_upgrade_due', 'is_neutralized', 'mail_catcher',
        'platform_created_at', 'platform_updated_at', 'platform_deleted_at',
    },
    ('calmo.project', 'list'): {'platform_created_at'},
    ('calmo.project', 'form'): {'uuid', 'platform_created_at', 'platform_updated_at'},
    ('calmo.provisioning.template', 'list'): set(),
    ('calmo.provisioning.template', 'form'): {'uuid'},
    ('calmo.provisioning', 'list'): {'platform_status'},
    ('calmo.provisioning', 'form'): {'platform_status', 'uuid'},
}

# What a person running the hosting business needs: shown with and without developer mode.
VISIBLE = {
    ('calmo.account', 'list'): {'name', 'team_name', 'team_plan', 'oauth_state', 'last_sync_at', 'last_sync_error'},
    ('calmo.account', 'form'): {
        'name', 'team_name', 'team_plan', 'last_sync_at', 'last_sync_error', 'oauth_state', 'oauth_connected_at',
        'oauth_connected_scopes', 'demo_server_id', 'demo_version',
    },
    ('calmo.server', 'list'): {'name', 'partner_id', 'service_count', 'is_reachable', 'is_ready_for_odoo', 'internal'},
    ('calmo.server', 'form'): {
        'name', 'partner_id', 'internal', 'project_ids', 'is_reachable', 'is_ready_for_odoo', 'account_id',
        'service_count', 'description',
    },
    ('calmo.service', 'list'): {
        'name', 'type', 'version', 'partner_id', 'project_id', 'server_id', 'primary_hostname', 'is_running', 'state',
        'last_backup_at',
    },
    ('calmo.service', 'form'): {
        'name', 'state', 'type', 'version', 'is_running', 'url', 'admin_user', 'initial_modules', 'account_id',
        'server_id', 'project_id', 'partner_id', 'hostname_ids', 'backup_frequency', 'last_backup_at', 'is_shared',
        'last_error',
    },
    ('calmo.project', 'list'): {'name', 'partner_id', 'service_count', 'server_ids'},
    ('calmo.project', 'form'): {'name', 'partner_id', 'server_ids', 'account_id', 'service_count'},
    ('calmo.provisioning.template', 'list'): {'name', 'odoo_version', 'odoo_type', 'cloud_location', 'cloud_server_type'},
    ('calmo.provisioning.template', 'form'): {
        'name', 'odoo_version', 'odoo_type', 'project_placement', 'asks_for_project', 'cloud_location',
        'cloud_server_type', 'account_id', 'description',
    },
    ('calmo.provisioning', 'list'): {
        'customer_name', 'partner_id', 'template_id', 'server_id', 'service_id', 'state', 'ordered_by', 'ordered_at',
    },
    ('calmo.provisioning', 'form'): {
        'customer_name', 'template_id', 'partner_id', 'auto_order', 'project_id', 'new_project_name', 'state',
        'server_id', 'service_id', 'started_at', 'completed_at', 'ordered_by', 'ordered_at', 'last_error',
    },
}

# Administrators only, and in developer mode only.
ADMIN_TECHNICAL = {
    'webhook_ids', 'webhook_url', 'webhook_secret', 'instant_updates_checked_at', 'oauth_access_expires_at',
    'oauth_refresh_expires_at',
}

# The instant updates: their status for managers, the buttons for administrators, both without developer mode.
INSTANT_UPDATES_FIELDS = {'instant_updates', 'instant_updates_note', 'instant_updates_ping'}
INSTANT_UPDATES_BUTTONS = {'action_register_webhooks', 'action_ping_webhooks', 'action_unregister_webhooks'}

MODIFIERS = ('invisible', 'readonly', 'required', 'column_invisible')


@tagged('post_install', '-at_install')
class TestCalmoDeveloperMode(CalmoCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.admin = new_test_user(cls.env, login='calmo_admin', groups='base.group_system')
        cls.users = (cls.user, cls.operator, cls.manager, cls.admin)

    def render(self, model, view_type, user, debug):
        with self.developer_mode(debug):
            views = self.env[model].with_user(user).get_views([(False, view_type)])
        return etree.fromstring(views['views'][view_type]['arch'])

    @staticmethod
    def field_nodes(arch):
        """The field nodes of the view itself, not of its embedded x2many views."""
        return arch.xpath('//field[not(ancestor::field)]')

    def shown(self, arch):
        """The fields the view declares, without those Odoo adds (hidden) for evaluating modifiers."""
        return {node.get('name') for node in self.field_nodes(arch) if node.get('data-used-by') is None}

    def test_users_have_the_technical_features_group(self):
        # developer mode only reveals what is restricted to "Technical Features" to members of that group:
        # every internal user is one (``has_group`` itself answers for the current session)
        group_no_one = self.env.ref('base.group_no_one')
        for user in self.users:
            self.assertIn(group_no_one.id, user._get_group_ids(), user.login)

    def test_technical_fields_need_developer_mode(self):
        for (model, view_type), technical in TECHNICAL.items():
            for user in self.users:
                with self.subTest(model=model, view_type=view_type, user=user.login):
                    without = self.shown(self.render(model, view_type, user, debug=False))
                    self.assertFalse(without & technical, "shown without developer mode")
                    self.assertFalse(VISIBLE[model, view_type] - without, "hidden without developer mode")
                    debug = self.shown(self.render(model, view_type, user, debug=True))
                    self.assertFalse(technical - debug, "missing in developer mode")
                    self.assertFalse(VISIBLE[model, view_type] - debug, "missing in developer mode")
                    # developer mode adds, it never takes away
                    self.assertFalse(without - debug)

    def test_modifiers_find_their_fields(self):
        """A field hidden from a user stays in the view (hidden) when a modifier of a shown element uses it."""
        for model, view_type in TECHNICAL:
            fields = self.env[model]._fields
            for user in self.users:
                for debug in (False, True):
                    with self.subTest(model=model, view_type=view_type, user=user.login, debug=debug):
                        arch = self.render(model, view_type, user, debug)
                        available = {node.get('name') for node in self.field_nodes(arch)}
                        for node in arch.iter():
                            if node is not arch and any(ancestor.tag == 'field' for ancestor in node.iterancestors()):
                                continue
                            for attribute, expression in node.attrib.items():
                                if attribute not in MODIFIERS and not attribute.startswith('decoration-'):
                                    continue
                                used = {name for name in get_expression_field_names(expression) if name in fields}
                                self.assertFalse(
                                    used - available, f"{node.tag} {node.get('name')}: {attribute}={expression!r}",
                                )

    def test_connection_details_and_webhook_are_for_administrators_in_developer_mode(self):
        for user in self.users:
            for debug in (False, True):
                with self.subTest(user=user.login, debug=debug):
                    arch = self.render('calmo.account', 'form', user, debug)
                    shown = self.shown(arch)
                    if user == self.admin and debug:
                        self.assertFalse(ADMIN_TECHNICAL - shown)
                    else:
                        self.assertFalse(ADMIN_TECHNICAL & shown)
                    self.assertEqual(bool(arch.xpath('//button[@name="action_generate_webhook_key"]')),
                                     user == self.admin and debug)
                    # only administrators edit where the token is sent
                    api_url = arch.xpath('//field[@name="api_url"][not(@data-used-by)]')
                    self.assertEqual(len(api_url), 1 if debug else 0)
                    if api_url:
                        self.assertEqual(api_url[0].get('readonly'), None if user == self.admin else '1')

    def test_instant_updates_for_managers_and_their_buttons_for_administrators(self):
        for user in self.users:
            for debug in (False, True):
                with self.subTest(user=user.login, debug=debug):
                    arch = self.render('calmo.account', 'form', user, debug)
                    shown = self.shown(arch)
                    if user in (self.manager, self.admin):
                        self.assertFalse(INSTANT_UPDATES_FIELDS - shown)
                    else:
                        self.assertFalse(INSTANT_UPDATES_FIELDS & shown)
                    buttons = {node.get('name') for node in arch.xpath('//button')}
                    self.assertEqual(buttons & INSTANT_UPDATES_BUTTONS,
                                     INSTANT_UPDATES_BUTTONS if user == self.admin else set())

    def test_authentication_method_is_chosen_in_developer_mode(self):
        def method_nodes(user, debug):
            arch = self.render('calmo.account', 'form', user, debug)
            return arch.xpath('//field[@name="auth_method"][not(@data-used-by)]')

        # administrators choose the method in developer mode
        nodes = method_nodes(self.admin, debug=True)
        self.assertEqual([(node.get('widget'), node.get('readonly'), node.get('invisible')) for node in nodes],
                         [('radio', None, None)])
        # others see it there, read-only
        nodes = method_nodes(self.manager, debug=True)
        self.assertEqual([(node.get('widget'), node.get('readonly'), node.get('invisible')) for node in nodes],
                         [(None, '1', None)])
        # without developer mode, an account that uses a token says so, and shows the token to administrators
        for user in (self.user, self.manager, self.admin):
            with self.subTest(user=user.login):
                nodes = method_nodes(user, debug=False)
                self.assertEqual(
                    [(node.get('widget'), node.get('readonly'), node.get('invisible')) for node in nodes],
                    [(None, '1', "auth_method != 'token'")],
                )
        for debug in (False, True):
            arch = self.render('calmo.account', 'form', self.admin, debug)
            token = arch.xpath('//field[@name="api_token"]')
            self.assertEqual([node.get('invisible') for node in token], ["auth_method != 'token'"])
            arch = self.render('calmo.account', 'form', self.manager, debug)
            self.assertFalse(arch.xpath('//field[@name="api_token"]'))

    def test_buttons_do_not_need_developer_mode(self):
        expected = {
            self.user: set(),
            self.operator: {'action_sync_now'},
            self.manager: {'action_sync_now', 'action_test_connection'},
            self.admin: {'action_sync_now', 'action_test_connection', 'action_oauth_connect', 'action_oauth_disconnect'},
        }
        for user, buttons in expected.items():
            with self.subTest(user=user.login):
                arch = self.render('calmo.account', 'form', user, debug=False)
                self.assertEqual({node.get('name') for node in arch.xpath('//header/button')} & {
                    'action_sync_now', 'action_test_connection', 'action_oauth_connect', 'action_oauth_disconnect',
                }, buttons)
        for model in ('calmo.service', 'calmo.server', 'calmo.project', 'calmo.provisioning.template'):
            with self.subTest(model=model):
                arch = self.render(model, 'form', self.user, debug=False)
                self.assertTrue(arch.xpath('//button[@name="action_open_on_platform"]'))
                # the button's modifier needs the uuid, which the user does not see
                self.assertEqual(arch.xpath('//field[@name="uuid"]/@invisible'), ['True'])

    def test_wizards_load(self):
        for model, user in (('calmo.service.delete.wizard', self.manager), ('calmo.account.connect.wizard', self.admin)):
            for debug in (False, True):
                with self.subTest(model=model, debug=debug):
                    self.render(model, 'form', user, debug)
