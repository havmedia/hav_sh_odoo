from lxml import etree

from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged

from .common import CalmoCommon

PANEL_URL = 'https://calmo.cloud/admin/hav-media'


@tagged('post_install', '-at_install')
class TestCalmoPanelLinks(CalmoCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.service = cls.env['calmo.service'].create({
            'account_id': cls.account.id,
            'uuid': 'service-1',
            'name': "ACME Live & Test",
            'type': 'live',
            'state': 'active',
            'server_id': cls.server.id,
        })

    def test_links_open_the_searched_list_of_the_panel(self):
        self.account.panel_url = PANEL_URL + '/'
        for record, url in (
            (self.template, PANEL_URL + '/provisioning-templates?search=Small%20Server'),
            (self.server, PANEL_URL + '/servers?search=Server%20One'),
            (self.service, PANEL_URL + '/service-odoos?search=ACME%20Live%20%26%20Test'),
            (self.project, PANEL_URL + '/projects?search=ACME'),
        ):
            with self.subTest(model=record._name):
                action = record.with_user(self.user).action_open_on_platform()
                self.assertEqual(action, {'type': 'ir.actions.act_url', 'url': url, 'target': 'new'})
                self.assertEqual(record.with_user(self.user).account_panel_url, PANEL_URL + '/')

    def test_no_link_without_panel_url(self):
        self.assertFalse(self.server.account_panel_url)
        self.assertFalse(self.server._calmo_panel_url())
        with self.assertRaisesRegex(UserError, "panel URL"):
            self.server.with_user(self.user).action_open_on_platform()

    def test_buttons_are_hidden_without_panel_url_or_uuid(self):
        for model in ('calmo.provisioning.template', 'calmo.server', 'calmo.service', 'calmo.project'):
            with self.subTest(model=model):
                arch = self.env[model].with_user(self.user).get_views([(False, 'form')])['views']['form']['arch']
                buttons = etree.fromstring(arch).xpath('//button[@name="action_open_on_platform"]')
                self.assertEqual([button.get('invisible') for button in buttons], ["not uuid or not account_panel_url"])

    def test_links_need_calmo_rights(self):
        self.account.panel_url = PANEL_URL
        with self.assertRaises(AccessError):
            self.server.with_user(self.employee).action_open_on_platform()

    def test_panel_url_must_use_https(self):
        for url in ('http://calmo.cloud/admin/hav-media', 'javascript:alert(1)', 'calmo.cloud/admin/hav-media'):
            with self.subTest(url=url), self.assertRaises(ValidationError):
                self.account.panel_url = url
        self.account.with_user(self.manager).panel_url = PANEL_URL
        self.assertEqual(self.account.panel_url, PANEL_URL)
        with self.assertRaises(AccessError):
            self.account.with_user(self.operator).panel_url = 'https://calmo.cloud/admin/other'

    def test_connection_test_leaves_the_panel_url_alone(self):
        # the API does not tell the team's address in the panel
        with self.mock_api({('GET', 'team'): {'data': {'uuid': 'team-1', 'name': "HAV Media", 'plan': 'business'}}}):
            self.account.with_user(self.manager).action_test_connection()
        self.assertEqual(self.account.team_name, "HAV Media")
        self.assertFalse(self.account.panel_url)
