from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch

from markupsafe import Markup

from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged

from odoo.addons.calmo_base.lib.client import CalmoApiError
from odoo.addons.calmo_base.tests.common import CalmoCommon

LEGACY_MODEL = 'havsh.odoo'


class FakeLegacyOdoo(SimpleNamespace):
    """A record of the legacy model ``havsh.odoo`` as the import reads it."""

    def __init__(self, id, uuid, **values):
        super().__init__(**{
            'id': id,
            'uuid': uuid,
            'name': f"Legacy {id}",
            'description': False,
            'version': '18.0',
            'type': 'demo',
            'res_model': False,
            'res_id': 0,
            'odoo_created_at': datetime(2025, 3, 1, 8, 0),
            'odoo_updated_at': datetime(2025, 3, 2, 8, 0),
            'odoo_deleted_at': False,
            **values,
        })

    def _get_html_link(self):
        return Markup("<a href=# data-oe-model='%s' data-oe-id='%s'>%s</a>") % (LEGACY_MODEL, self.id, self.name)


class LegacyImportCommon(CalmoCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Service = cls.env['calmo.service'].with_context(active_test=False)
        cls.lead = cls.env['crm.lead'].create({'name': "ERP for ACME", 'type': 'opportunity'})

    def import_links(self, routes=None, user=None):
        with self.mock_api(routes) as api:
            action = self.account.with_user(user or self.manager).action_import_legacy_links()
        return action, api

    def service(self, uuid):
        return self.Service.search([('account_id', '=', self.account.id), ('uuid', '=', uuid)])

    def imported_notes(self, service):
        return service.message_ids.filtered(lambda message: 'Imported from the legacy HAV.sh record' in message.body)


@tagged('post_install', '-at_install')
class TestCalmoLegacyImport(LegacyImportCommon):
    """The import against a stand-in for the legacy model, so that it is
    tested whether the legacy module is installed or not."""

    def setUp(self):
        super().setUp()
        self.legacy = []
        patcher = patch.object(
            self.registry['calmo.account'], '_calmo_legacy_records', autospec=True,
            side_effect=lambda account: self.legacy,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_service_already_mirrored(self):
        live = self.Service.create({
            'account_id': self.account.id, 'uuid': 'service-1', 'name': "ACME Live",
            'type': 'live', 'state': 'active', 'server_id': self.server.id,
        })
        self.legacy = [FakeLegacyOdoo(7, 'service-1', res_model='crm.lead', res_id=self.lead.id)]
        action, api = self.import_links()
        self.assertFalse(api.calls)
        self.assertEqual(live.lead_id, self.lead)
        self.assertEqual(live.legacy_record_id, 7)
        self.assertEqual(live.name, "ACME Live", "the platform's values are kept")
        note = self.imported_notes(live)
        self.assertEqual(len(note), 1)
        self.assertIn('data-oe-model="havsh.odoo" data-oe-id="7"', note.body)
        self.assertEqual(action['params']['message'], (
            "Legacy import done. Matched: 1. Recorded as deleted: 0. Skipped: 0. "
            "Linked to an opportunity: 1. Imported before: 0."
        ))

    def test_service_mirrored_from_the_platform(self):
        self.legacy = [FakeLegacyOdoo(7, 'service-2', res_model='crm.lead', res_id=self.lead.id)]
        routes = {('GET', 'service-odoo/service-2'): {'data': self.service_data('service-2', type='demo')}}
        self.import_links(routes)
        service = self.service('service-2')
        self.assertEqual(service.state, 'active')
        self.assertTrue(service.active)
        self.assertEqual(service.name, "ACME Live")
        self.assertEqual(service.server_id, self.server)
        self.assertEqual(service.lead_id, self.lead)
        self.assertEqual(len(self.imported_notes(service)), 1)

    def test_service_gone_from_the_platform(self):
        self.legacy = [FakeLegacyOdoo(
            7, 'service-old', name="Demo Old", version='18.0', description="For the fair",
            res_model='crm.lead', res_id=self.lead.id, odoo_deleted_at=datetime(2025, 4, 1, 12, 0),
        )]
        routes = {('GET', 'service-odoo/service-old'): CalmoApiError("Not found.", status=404)}
        action, _api = self.import_links(routes)
        service = self.service('service-old')
        self.assertRecordValues(service, [{
            'name': "Demo Old",
            'description': "For the fair",
            'version': '18.0',
            'type': 'demo',
            'state': 'deleted',
            'active': False,
            'is_running': False,
            'lead_id': self.lead.id,
            'legacy_record_id': 7,
            'platform_created_at': datetime(2025, 3, 1, 8, 0),
            'platform_updated_at': datetime(2025, 3, 2, 8, 0),
            'platform_deleted_at': datetime(2025, 4, 1, 12, 0),
        }])
        self.assertEqual(len(self.imported_notes(service)), 1)
        self.assertIn("Recorded as deleted: 1.", action['params']['message'])

    def test_unknown_type_becomes_other(self):
        self.legacy = [FakeLegacyOdoo(7, 'service-old', type='trial')]
        self.import_links({('GET', 'service-odoo/service-old'): CalmoApiError("Not found.", status=404)})
        self.assertEqual(self.service('service-old').type, 'other')

    def test_service_of_another_team_is_skipped(self):
        self.legacy = [FakeLegacyOdoo(7, 'service-foreign', res_model='crm.lead', res_id=self.lead.id)]
        routes = {('GET', 'service-odoo/service-foreign'): CalmoApiError("This action is unauthorized.", status=403)}
        action, _api = self.import_links(routes)
        self.assertFalse(self.service('service-foreign'))
        self.assertFalse(self.lead.calmo_service_ids)
        self.assertIn("Skipped: 1.", action['params']['message'])

    def test_platform_error_aborts(self):
        self.legacy = [FakeLegacyOdoo(7, 'service-2')]
        routes = {('GET', 'service-odoo/service-2'): CalmoApiError("Server Error", status=500, unknown_outcome=True)}
        with self.assertRaisesRegex(UserError, "Server Error"):
            self.import_links(routes)

    def test_links_only_to_existing_leads(self):
        missing_lead = self.env['crm.lead'].create({'name': "Gone"})
        missing_lead_id = missing_lead.id
        missing_lead.unlink()
        partner = self.env['res.partner'].create({'name': "Not a lead"})
        self.legacy = [
            FakeLegacyOdoo(7, 'service-a', res_model='crm.lead', res_id=missing_lead_id),
            FakeLegacyOdoo(8, 'service-b', res_model='res.partner', res_id=partner.id),
            FakeLegacyOdoo(9, 'service-c'),
        ]
        routes = {
            ('GET', f'service-odoo/{uuid}'): CalmoApiError("Not found.", status=404)
            for uuid in ('service-a', 'service-b', 'service-c')
        }
        action, _api = self.import_links(routes)
        services = self.Service.search([('legacy_record_id', 'in', (7, 8, 9))])
        self.assertEqual(len(services), 3)
        self.assertFalse(services.lead_id)
        self.assertIn("Linked to an opportunity: 0.", action['params']['message'])

    def test_existing_lead_link_is_kept(self):
        other_lead = self.env['crm.lead'].create({'name': "Chosen in Odoo"})
        live = self.Service.create({
            'account_id': self.account.id, 'uuid': 'service-1', 'name': "ACME Live",
            'state': 'active', 'lead_id': other_lead.id,
        })
        self.legacy = [FakeLegacyOdoo(7, 'service-1', res_model='crm.lead', res_id=self.lead.id)]
        self.import_links()
        self.assertEqual(live.lead_id, other_lead)
        self.assertEqual(live.legacy_record_id, 7)

    def test_import_is_idempotent(self):
        self.legacy = [
            FakeLegacyOdoo(7, 'service-2', res_model='crm.lead', res_id=self.lead.id),
            FakeLegacyOdoo(8, 'service-old', res_model='crm.lead', res_id=self.lead.id),
        ]
        routes = {
            ('GET', 'service-odoo/service-2'): {'data': self.service_data('service-2', type='demo')},
            ('GET', 'service-odoo/service-old'): CalmoApiError("Not found.", status=404),
        }
        self.import_links(routes)
        services = self.lead.with_context(active_test=False).calmo_service_ids
        self.assertEqual(len(services), 2)
        services.filtered('active').lead_id = False  # unlinked by hand after the first import
        action, api = self.import_links(routes)
        self.assertFalse(api.calls)
        self.assertEqual(self.Service.search_count([('uuid', 'in', ('service-2', 'service-old'))]), 2)
        self.assertEqual(self.service('service-old').lead_id, self.lead)
        self.assertFalse(self.service('service-2').lead_id)
        for service in services:
            self.assertEqual(len(self.imported_notes(service)), 1)
        self.assertEqual(action['params']['message'], (
            "Legacy import done. Matched: 0. Recorded as deleted: 0. Skipped: 0. "
            "Linked to an opportunity: 0. Imported before: 2."
        ))

    def test_import_is_for_managers(self):
        self.legacy = [FakeLegacyOdoo(7, 'service-2')]
        for user in (self.user, self.operator):
            with self.subTest(user=user.login), self.assertRaises(AccessError):
                self.import_links(user=user)


@tagged('post_install', '-at_install')
class TestCalmoLegacyModel(LegacyImportCommon):
    """The import against the real legacy module, when it is installed."""

    def setUp(self):
        super().setUp()
        if LEGACY_MODEL not in self.env:
            self.skipTest("the legacy module hav_hav_sh is not installed")

    def test_import_from_the_legacy_module(self):
        account = self.account.with_user(self.manager)
        self.assertTrue(account.legacy_import_available)
        server = self.env['havsh.server'].create({'name': "Legacy Server", 'uuid': 'legacy-server-1'})
        Legacy = self.env[LEGACY_MODEL]
        running = Legacy.create({
            'name': "Demo ACME", 'version': '18.0', 'type': 'demo', 'server_id': server.id,
            'uuid': 'service-2', 'state': 'running', 'res_model': 'crm.lead', 'res_id': self.lead.id,
        })
        deleted = Legacy.create({
            'name': "Demo Old", 'version': '19.0', 'type': 'demo', 'server_id': server.id,
            'uuid': 'service-old', 'state': 'deleted', 'active': False,
            'res_model': 'crm.lead', 'res_id': self.lead.id,
            'odoo_created_at': datetime(2025, 3, 1, 8, 0), 'odoo_deleted_at': datetime(2025, 4, 1, 12, 0),
        })
        Legacy.create({
            'name': "Never Created", 'version': '20.0', 'type': 'demo', 'server_id': server.id,
            'res_model': 'crm.lead', 'res_id': self.lead.id,
        })
        routes = {
            ('GET', 'service-odoo/service-2'): {'data': self.service_data('service-2', type='demo')},
            ('GET', 'service-odoo/service-old'): CalmoApiError("Not found.", status=404),
        }
        action, api = self.import_links(routes)
        self.assertEqual(len(api.calls), 2, "the draft without uuid is not imported")
        services = self.lead.with_context(active_test=False).calmo_service_ids
        self.assertEqual(sorted(services.mapped('uuid')), ['service-2', 'service-old'])
        self.assertEqual(self.service('service-2').legacy_record_id, running.id)
        self.assertRecordValues(self.service('service-old'), [{
            'name': "Demo Old", 'version': '19.0', 'state': 'deleted', 'active': False,
            'legacy_record_id': deleted.id,
            'platform_created_at': datetime(2025, 3, 1, 8, 0),
            'platform_deleted_at': datetime(2025, 4, 1, 12, 0),
        }])
        self.assertIn(f"data-oe-id=\"{running.id}\"", self.imported_notes(self.service('service-2')).body)
        self.assertIn("Matched: 1. Recorded as deleted: 1.", action['params']['message'])
        _action, api = self.import_links(routes)
        self.assertFalse(api.calls)

    def test_account_form_offers_the_import(self):
        arch = self.env['calmo.account'].with_user(self.manager).get_views([(False, 'form')])['views']['form']['arch']
        self.assertIn('action_import_legacy_links', arch)


@tagged('post_install', '-at_install')
class TestCalmoWithoutLegacyModel(LegacyImportCommon):

    def setUp(self):
        super().setUp()
        if LEGACY_MODEL in self.env:
            self.skipTest("the legacy module hav_hav_sh is installed")

    def test_import_needs_the_legacy_module(self):
        self.assertFalse(self.account.with_user(self.manager).legacy_import_available)
        with self.assertRaisesRegex(UserError, "not installed"):
            self.import_links()
