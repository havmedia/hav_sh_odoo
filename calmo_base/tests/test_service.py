from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import tagged

from odoo.addons.calmo_base.lib.client import CalmoApiError

from .common import CalmoCommon


@tagged('post_install', '-at_install')
class TestCalmoService(CalmoCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Service = cls.env['calmo.service']
        cls.live = cls.Service.create({
            'account_id': cls.account.id,
            'uuid': 'service-1',
            'name': "ACME Live",
            'type': 'live',
            'state': 'active',
            'is_running': True,
            'server_id': cls.server.id,
            'project_id': cls.project.id,
        })

    def draft(self, **values):
        return self.Service.create({
            'account_id': self.account.id,
            'name': "Demo ACME",
            'type': 'demo',
            'server_id': self.server.id,
            'version': '19.0',
            **values,
        })

    def created(self, uuid='service-new', **values):
        values = {
            'name': "Demo ACME", 'type': 'demo', 'version': '19.0', 'is_running': False,
            'hostnames': ['demo-acme.calmo.example'], **values,
        }
        return {'data': self.service_data(uuid, **values)}

    def sync_trigger_count(self):
        return self.env['ir.cron.trigger'].search_count([
            ('cron_id', '=', self.env.ref('calmo_base.ir_cron_calmo_sync_inventory').id),
        ])

    # ------------------------------------------------------------------
    # Creation
    # ------------------------------------------------------------------

    def test_create_on_platform(self):
        service = self.draft(
            description="For the sales meeting", project_id=self.project.id,
            initial_modules='crm, sale_management', admin_user='boss',
        )
        with self.mock_api({('POST', 'service-odoo'): self.created()}) as api:
            self.assertTrue(service.with_user(self.operator).action_create_on_platform())

        self.assertEqual(api.called('POST', 'service-odoo')[0][3], {
            'name': "Demo ACME",
            'description': "For the sales meeting",
            'version': '19.0',
            'type': 'demo',
            'server_uuid': 'server-1',
            'project_uuid': 'project-1',
            'initial_modules': ['crm', 'sale_management'],
            'admin_user': 'boss',
        })
        self.assertRecordValues(service, [{
            'uuid': 'service-new',
            'state': 'requested',
            'primary_hostname': 'demo-acme.calmo.example',
            'last_error': False,
        }])

    def test_create_running_service_is_active(self):
        service = self.draft()
        with self.mock_api({('POST', 'service-odoo'): self.created(is_running=True)}):
            service.action_create_on_platform()
        self.assertEqual(service.state, 'active')

    def test_create_with_new_project(self):
        service = self.draft(new_project_name="Brand New")
        response = self.created(project_uuid='project-brand-new', project_name="Brand New")
        with self.mock_api({('POST', 'service-odoo'): response}) as api:
            service.action_create_on_platform()

        payload = api.called('POST', 'service-odoo')[0][3]
        self.assertEqual(payload['new_project_name'], "Brand New")
        self.assertNotIn('project_uuid', payload)
        self.assertRecordValues(service.project_id, [{'uuid': 'project-brand-new', 'name': "Brand New"}])
        self.assertFalse(service.new_project_name)

    def test_demo_defaults_come_from_the_account(self):
        self.account.write({'demo_server_id': self.server.id, 'demo_version': '20.0'})
        service = self.Service.create({'account_id': self.account.id, 'name': "Demo ACME"})
        with self.mock_api({('POST', 'service-odoo'): self.created()}) as api:
            service.action_create_on_platform()
        payload = api.called('POST', 'service-odoo')[0][3]
        self.assertEqual((payload['server_uuid'], payload['version']), ('server-1', '20.0'))

    def test_demo_defaults_do_not_apply_to_test_services(self):
        self.account.write({'demo_server_id': self.server.id})
        service = self.Service.create({'account_id': self.account.id, 'name': "Test ACME", 'type': 'test'})
        with self.mock_api() as api, self.assertRaisesRegex(UserError, "Choose the server"):
            service.with_user(self.operator).action_create_on_platform()
        self.assertFalse(api.calls)

    def test_default_account(self):
        self.assertEqual(self.Service.create({'name': "Demo"}).account_id, self.account)
        self.env['calmo.account'].create({'name': "Second Team"})
        self.assertFalse(self.env['calmo.account']._default_account())

    def test_platform_refusal_raises_for_a_user(self):
        service = self.draft()
        refusal = CalmoApiError(
            "The selected server does not exist, is not ready for Odoo or does not belong to your team.",
            status=422,
            errors={'server_uuid': ["The selected server does not exist, is not ready for Odoo or does not belong to your team."]},
        )
        with self.mock_api({('POST', 'service-odoo'): refusal}), \
                self.assertRaisesRegex(UserError, "is not ready for Odoo"):
            service.with_user(self.operator).action_create_on_platform()

    def test_platform_refusal_is_recorded_for_automation(self):
        service = self.draft()
        refusal = CalmoApiError("The name has already been taken.", status=422)
        with self.mock_api({('POST', 'service-odoo'): refusal}):
            self.assertFalse(service.sudo().action_create_on_platform())

        self.assertRecordValues(service, [{'state': 'draft', 'uuid': False, 'last_error': "The name has already been taken."}])
        self.assertIn("The name has already been taken.", service.message_ids[0].body)

    def test_missing_server_is_recorded_for_automation(self):
        service = self.Service.create({'account_id': self.account.id, 'name': "Demo ACME"})
        with self.mock_api() as api:
            self.assertFalse(service.sudo().action_create_on_platform())
        self.assertFalse(api.calls)
        self.assertIn("Choose the server", service.last_error)

    def test_unknown_outcome_warns_about_a_duplicate(self):
        service = self.draft()
        lost = CalmoApiError("The platform did not answer.", unknown_outcome=True)
        with self.mock_api({('POST', 'service-odoo'): lost}):
            service.sudo().action_create_on_platform()
        self.assertIn("may have been created nevertheless", service.last_error)

    def test_answer_without_uuid_is_an_error(self):
        service = self.draft()
        with self.mock_api({('POST', 'service-odoo'): {'data': {}}}):
            self.assertFalse(service.sudo().action_create_on_platform())
        self.assertEqual(service.state, 'draft')
        self.assertIn("names no service", service.last_error)

    def test_create_only_from_draft(self):
        with self.mock_api() as api, self.assertRaisesRegex(UserError, "already created"):
            self.live.with_user(self.operator).action_create_on_platform()
        self.assertFalse(api.calls)

    def test_one_service_at_a_time_for_users(self):
        services = self.draft() | self.draft(name="Demo Two")
        with self.mock_api() as api, self.assertRaises(UserError):
            services.with_user(self.operator).action_create_on_platform()
        self.assertFalse(api.calls)

    def test_automation_creates_several_services(self):
        services = self.draft() | self.draft(name="Demo Two")
        responses = iter([self.created(), self.created(uuid='service-two', name="Demo Two")])
        with self.mock_api({('POST', 'service-odoo'): lambda params, json: next(responses)}):
            self.assertTrue(services.sudo().action_create_on_platform())
        self.assertEqual(services.mapped('uuid'), ['service-new', 'service-two'])

    def test_live_services_need_a_manager(self):
        service = self.draft(type='live')
        with self.mock_api() as api, self.assertRaises(AccessError):
            service.with_user(self.operator).action_create_on_platform()
        self.assertFalse(api.calls)
        with self.mock_api({('POST', 'service-odoo'): self.created(type='live')}):
            service.with_user(self.manager).action_create_on_platform()
        self.assertEqual(service.state, 'requested')

    def test_platform_made_types_cannot_be_created(self):
        service = self.draft(type='copy')
        with self.mock_api() as api, self.assertRaisesRegex(UserError, "Only live, test and demo"):
            service.with_user(self.manager).action_create_on_platform()
        self.assertFalse(api.calls)

    def test_initial_modules_are_technical_names(self):
        with self.assertRaises(ValidationError):
            self.draft(initial_modules='crm, Sales Management')
        # mirrored values are the platform's business
        self.live.initial_modules = 'Some-Module'

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    def test_operations(self):
        accepted = {'message': "Service start initiated"}
        routes = {
            ('POST', 'service-odoo/service-1/start'): accepted,
            ('POST', 'service-odoo/service-1/stop'): accepted,
            ('POST', 'service-odoo/service-1/restart'): accepted,
            ('POST', 'service-odoo/service-1/create-backup'): {'message': "Backup creation initiated", 'data': {}},
        }
        live = self.live.with_user(self.operator)
        triggers = self.sync_trigger_count()
        with self.mock_api(routes) as api:
            for action in (live.action_start, live.action_stop, live.action_restart, live.action_backup):
                self.assertEqual(action()['tag'], 'display_notification')

        self.assertEqual([call[:2] for call in api.calls], [
            ('POST', 'service-odoo/service-1/start'),
            ('POST', 'service-odoo/service-1/stop'),
            ('POST', 'service-odoo/service-1/restart'),
            ('POST', 'service-odoo/service-1/create-backup'),
        ])
        self.assertIn("Backup requested.", self.live.message_ids[0].body)
        self.assertGreater(self.sync_trigger_count(), triggers)

    def test_busy_service(self):
        busy = CalmoApiError("An action is already in progress on this service.", status=409)
        with self.mock_api({('POST', 'service-odoo/service-1/restart'): busy}), \
                self.assertRaisesRegex(UserError, "is busy: An action is already in progress"):
            self.live.with_user(self.operator).action_restart()

    def test_backup_refusal_is_shown(self):
        refusal = CalmoApiError("This service has no backup destination configured.", status=422)
        with self.mock_api({('POST', 'service-odoo/service-1/create-backup'): refusal}), \
                self.assertRaisesRegex(UserError, "no backup destination"):
            self.live.action_backup()

    def test_operations_need_a_service_on_the_platform(self):
        with self.mock_api() as api, self.assertRaisesRegex(UserError, "does not exist on the platform"):
            self.draft().action_start()
        self.assertFalse(api.calls)

    def test_refresh(self):
        routes = {('GET', 'service-odoo/service-1'): {'data': self.service_data(is_running=False, busy=True)}}
        with self.mock_api(routes):
            self.live.with_user(self.operator).action_refresh()
        self.assertFalse(self.live.is_running)
        self.assertEqual(self.live.primary_hostname, 'erp.acme.example')

    def test_refresh_of_a_deleted_service(self):
        routes = {('GET', 'service-odoo/service-1'): CalmoApiError("Not found.", status=404)}
        with self.mock_api(routes):
            self.live.action_refresh()
        self.assertRecordValues(self.live, [{'state': 'deleted', 'active': False}])

    def test_refresh_does_not_take_forbidden_for_gone(self):
        routes = {('GET', 'service-odoo/service-1'): CalmoApiError("This action is unauthorized.", status=403)}
        with self.mock_api(routes), self.assertRaisesRegex(UserError, "unauthorized"):
            self.live.action_refresh()

    # ------------------------------------------------------------------
    # Deletion
    # ------------------------------------------------------------------

    def open_deletion(self, service, user):
        action = service.with_user(user).action_request_deletion()
        self.assertEqual(action['res_model'], 'calmo.service.delete.wizard')
        return self.env['calmo.service.delete.wizard'].with_user(user).with_context(action['context']).create({})

    def test_deletion_needs_the_service_name(self):
        wizard = self.open_deletion(self.live, self.manager)
        wizard.confirmation = "ACME"
        with self.mock_api() as api, self.assertRaisesRegex(UserError, "does not match"):
            wizard.action_confirm()
        self.assertFalse(api.calls)

    def test_deletion(self):
        wizard = self.open_deletion(self.live, self.manager)
        wizard.confirmation = " ACME Live "
        routes = {('DELETE', 'service-odoo/service-1'): {'message': "Service deleted successfully"}}
        with self.mock_api(routes) as api:
            wizard.action_confirm()
        self.assertTrue(api.called('DELETE', 'service-odoo/service-1'))
        self.assertRecordValues(self.live, [{'state': 'deletion_requested', 'active': True, 'is_running': False}])

        # the next synchronization that no longer finds it completes the deletion
        routes = {('GET', 'service-odoo/service-1'): CalmoApiError("Not found.", status=404)}
        with self.mock_api(routes):
            self.account._sync_services()
        self.assertRecordValues(self.live, [{'state': 'deleted', 'active': False}])

    def test_deletion_of_a_service_already_gone(self):
        wizard = self.open_deletion(self.live, self.manager)
        wizard.confirmation = "ACME Live"
        with self.mock_api({('DELETE', 'service-odoo/service-1'): CalmoApiError("Not found.", status=404)}):
            wizard.action_confirm()
        self.assertEqual(self.live.state, 'deleted')

    def test_deletion_needs_a_manager(self):
        with self.assertRaises(AccessError):
            self.live.with_user(self.operator).action_request_deletion()

    def test_services_on_the_platform_cannot_be_unlinked(self):
        with self.assertRaisesRegex(UserError, "Request its deletion"):
            self.live.unlink()
        draft = self.draft()
        draft.with_user(self.operator).unlink()
        self.assertFalse(draft.exists())

    # ------------------------------------------------------------------
    # Presentation
    # ------------------------------------------------------------------

    def test_open_url(self):
        self.live.hostname_ids = [(0, 0, {'name': 'erp.acme.example', 'sequence': 1})]
        action = self.live.with_user(self.user).action_open_url()
        self.assertEqual(action['url'], 'https://erp.acme.example')
        with self.assertRaises(UserError):
            self.draft().action_open_url()

    def test_customer_comes_from_the_project(self):
        customer = self.env['res.partner'].create({'name': "ACME Inc."})
        self.project.with_user(self.operator).partner_id = customer
        self.assertEqual(self.live.partner_id, customer)
