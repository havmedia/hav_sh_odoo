from lxml import etree

from odoo import Command
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged

from .common import CalmoCommon, page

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

    def service_with_hostnames(self, uuid, server, *hostnames, **values):
        return self.env['calmo.service'].create({
            'account_id': self.account.id, 'uuid': uuid, 'name': uuid, 'type': 'live', 'state': 'active',
            'server_id': server.id,
            'hostname_ids': [Command.create({'name': name, 'sequence': index}) for index, name in enumerate(hostnames)],
            **values,
        })

    def test_synchronization_fills_in_the_panel_url_from_the_platform_hostnames(self):
        self.server.slug = 'co-fa'
        portal = self.server.copy({'uuid': 'server-2', 'slug': 'hav-portal'})
        self.service.hostname_ids = [Command.create({'name': 'acme.co-fa.hav-media.calmo.cloud'})]
        self.service_with_hostnames('portal', portal, 'portal.hav.media', 'hav-portal.hav-portal.hav-media.hav.sh')
        # a custom hostname that contains the slug of a server is outvoted
        self.service_with_hostnames('shop', self.server, 'shop.co-fa.example.de')
        self.account._calmo_fill_panel_url()
        self.assertEqual(self.account.panel_url, 'https://calmo.test/admin/hav-media')

    def test_panel_url_set_by_hand_is_kept(self):
        self.server.slug = 'co-fa'
        self.service.hostname_ids = [Command.create({'name': 'acme.co-fa.hav-media.calmo.cloud'})]
        self.account.panel_url = 'https://calmo.cloud/admin/other-team'
        self.account._calmo_fill_panel_url()
        self.assertEqual(self.account.panel_url, 'https://calmo.cloud/admin/other-team')

    def test_shared_services_and_custom_hostnames_tell_nothing(self):
        self.server.slug = 'co-fa'
        self.service.hostname_ids = [Command.create({'name': 'www.co-fa.de'})]
        shared = self.service_with_hostnames('shared', self.server, 'x.co-fa.partner-team.calmo.cloud', is_shared=True)
        self.account._calmo_fill_panel_url()
        self.assertFalse(self.account.panel_url)
        shared.is_shared = False
        self.account._calmo_fill_panel_url()
        self.assertEqual(self.account.panel_url, 'https://calmo.test/admin/partner-team')

    def test_synchronization_of_services_fills_it_in(self):
        self.server.slug = 'co-fa'
        service = self.service_data(hostnames=['acme.example.com', 'acme.co-fa.hav-media.calmo.cloud'])
        with self.mock_api({('GET', 'service-odoo'): page([service])}):
            self.account._sync_services()
        self.assertEqual(self.account.panel_url, 'https://calmo.test/admin/hav-media')
