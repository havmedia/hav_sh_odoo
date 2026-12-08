from unittest.mock import patch

from odoo.exceptions import AccessError, UserError
from odoo.tests import tagged
from odoo.tools import SQL, mute_logger

from odoo.addons.calmo_base.lib.client import CalmoApiError
from odoo.addons.calmo_base.models.calmo_provisioning import CalmoProvisioning

from .common import CalmoCommon


@tagged('post_install', '-at_install')
class TestCalmoProvisioning(CalmoCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.customer = cls.env['res.partner'].create({'name': "ACME Inc."})

    def draft(self, **values):
        return self.env['calmo.provisioning'].create({
            'template_id': self.template.id,
            'customer_name': "ACME Inc.",
            'partner_id': self.customer.id,
            **values,
        })

    def ordered(self, provisioning):
        with self.mock_api({('POST', 'provisioning-templates/template-1/provision'): {
            'data': self.provisioning_data(status='pending', started_at=None),
        }}):
            provisioning.with_user(self.manager).action_order()

    def test_order(self):
        provisioning = self.draft()
        self.assertEqual(provisioning.account_id, self.account)
        response = {'data': self.provisioning_data(status='pending', started_at=None)}
        with self.mock_api({('POST', 'provisioning-templates/template-1/provision'): response}) as api:
            action = provisioning.with_user(self.manager).action_order()

        self.assertEqual(action['params']['type'], 'success')
        self.assertEqual(api.called('POST', 'provisioning-templates/template-1/provision')[0][3], {
            'customer_name': "ACME Inc.",
        })
        self.assertRecordValues(provisioning, [{
            'uuid': 'provisioning-1',
            'state': 'running',
            'platform_status': 'pending',
            'ordered_by': self.manager.id,
            'last_error': False,
        }])
        self.assertTrue(provisioning.ordered_at)

    def test_a_record_is_ordered_once(self):
        provisioning = self.draft()
        self.ordered(provisioning)
        with self.mock_api() as api, self.assertRaisesRegex(UserError, "Only a draft can be ordered"):
            provisioning.with_user(self.manager).action_order()
        self.assertFalse(api.calls)

    def test_order_with_project(self):
        self.template.asks_for_project = True
        provisioning = self.draft(project_id=self.project.id)
        self.ordered(provisioning)
        provisioning = self.draft(new_project_name="ACME")
        with self.mock_api({('POST', 'provisioning-templates/template-1/provision'): {
            'data': self.provisioning_data('provisioning-2'),
        }}) as api:
            provisioning.action_order()
        self.assertEqual(api.calls[0][3], {'customer_name': "ACME Inc.", 'new_project_name': "ACME"})

    def test_project_is_checked_before_ordering(self):
        self.template.asks_for_project = True
        provisioning = self.draft()
        with self.mock_api() as api, self.assertRaisesRegex(UserError, "asks for a project"):
            provisioning.action_order()
        self.assertFalse(api.calls)

    def test_project_is_only_sent_when_asked_for(self):
        provisioning = self.draft(project_id=self.project.id)
        with self.mock_api({('POST', 'provisioning-templates/template-1/provision'): {
            'data': self.provisioning_data(),
        }}) as api:
            provisioning.action_order()
        self.assertEqual(api.calls[0][3], {'customer_name': "ACME Inc."})

    def test_customer_name_is_checked_before_ordering(self):
        for name in ("AB", "  AB  ", "x" * 256):
            provisioning = self.draft(customer_name=name)
            with self.mock_api() as api, self.assertRaisesRegex(UserError, "between 3 and 255"):
                provisioning.action_order()
            self.assertFalse(api.calls)

    def test_deleted_template_cannot_be_ordered(self):
        provisioning = self.draft()
        self.template.active = False
        with self.mock_api() as api, self.assertRaisesRegex(UserError, "no longer exists"):
            provisioning.action_order()
        self.assertFalse(api.calls)

    def test_refused_order_stays_draft(self):
        provisioning = self.draft()
        refusal = CalmoApiError("The template asks for the project.", status=422)
        with self.mock_api({('POST', 'provisioning-templates/template-1/provision'): refusal}), \
                self.assertRaisesRegex(UserError, "asks for the project"):
            provisioning.with_user(self.manager).action_order()
        self.assertEqual(provisioning.state, 'draft')

    def test_order_with_unknown_outcome_cannot_be_repeated(self):
        provisioning = self.draft()
        lost = CalmoApiError("The platform did not answer.", unknown_outcome=True)
        with self.mock_api({('POST', 'provisioning-templates/template-1/provision'): lost}), \
                patch.object(CalmoProvisioning, '_calmo_on_failed', autospec=True) as on_failed:
            action = provisioning.with_user(self.manager).action_order()

        self.assertEqual(action['params']['type'], 'danger')
        self.assertRecordValues(provisioning, [{'state': 'failed', 'uuid': False, 'ordered_by': self.manager.id}])
        self.assertIn("may have gone through", provisioning.last_error)
        self.assertEqual(on_failed.call_count, 1)
        with self.mock_api() as api, self.assertRaises(UserError):
            provisioning.action_order()
        self.assertFalse(api.calls)

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_failing_hook_keeps_the_failed_order(self):
        provisioning = self.draft()
        lost = CalmoApiError("The platform did not answer.", unknown_outcome=True)
        with self.mock_api({('POST', 'provisioning-templates/template-1/provision'): lost}), \
                patch.object(CalmoProvisioning, '_calmo_on_failed', side_effect=ValueError("hook")):
            provisioning.action_order()
        self.assertEqual(provisioning.state, 'failed')

    def test_order_needs_a_manager(self):
        provisioning = self.draft()
        with self.mock_api() as api, self.assertRaises(AccessError):
            provisioning.with_user(self.operator).action_order()
        self.assertFalse(api.calls)

    def test_cancel(self):
        provisioning = self.draft()
        with self.assertRaises(AccessError):
            provisioning.with_user(self.operator).action_cancel()
        provisioning.with_user(self.manager).action_cancel()
        self.assertEqual(provisioning.state, 'cancelled')
        with self.assertRaises(UserError):
            provisioning.action_cancel()

    def test_progress_and_completion(self):
        provisioning = self.draft()
        self.ordered(provisioning)
        server = self.server_data('server-new', name="ACME Inc.")
        service = self.service_data('service-new', server_uuid='server-new', project_uuid='project-1')
        routes = {('GET', 'provisionings/provisioning-1'): {'data': self.provisioning_data(status='creating_odoo')}}
        with self.mock_api(routes) as api, \
                patch.object(CalmoProvisioning, '_calmo_on_completed', autospec=True) as on_completed:
            provisioning.with_user(self.operator).action_refresh()
            self.assertRecordValues(provisioning, [{'state': 'running', 'platform_status': 'creating_odoo'}])

            api.routes.update({
                ('GET', 'provisionings/provisioning-1'): {'data': self.provisioning_data(
                    status='completed', server_uuid='server-new', service_uuid='service-new',
                    completed_at='2026-12-01T10:20:00.000000Z',
                )},
                ('GET', 'servers/server-new'): {'data': server},
                ('GET', 'service-odoo/service-new'): {'data': service},
            })
            provisioning.action_refresh()
            provisioning.action_refresh()

        self.assertEqual(on_completed.call_count, 1)
        self.assertRecordValues(provisioning, [{'state': 'completed', 'platform_status': 'completed'}])
        self.assertEqual(provisioning.server_id.uuid, 'server-new')
        self.assertEqual(provisioning.service_id.uuid, 'service-new')
        self.assertEqual(provisioning.service_id.server_id, provisioning.server_id)

    def test_completion_waits_for_a_service_held_back(self):
        provisioning = self.draft()
        self.ordered(provisioning)
        routes = {
            ('GET', 'provisionings/provisioning-1'): {'data': self.provisioning_data(
                status='completed', server_uuid='server-1', service_uuid='service-new',
            )},
            ('GET', 'service-odoo/service-new'): {'data': self.service_data('service-new')},
        }
        key = self.env['calmo.service']._calmo_creation_lock_key(self.account)
        # another transaction is creating a service of the account: the
        # provisioning's service cannot be mirrored meanwhile
        with self.registry.cursor() as creating_cr:
            creating_cr.execute(SQL("SELECT pg_advisory_xact_lock_shared(hashtext(%s))", key))
            with self.mock_api(routes), \
                    patch.object(CalmoProvisioning, '_calmo_on_completed', autospec=True) as on_completed:
                provisioning.action_refresh()
            creating_cr.rollback()
        self.assertFalse(on_completed.called)
        self.assertRecordValues(provisioning, [{'state': 'running', 'platform_status': 'completed', 'service_id': False}])

        with self.mock_api(routes), patch.object(CalmoProvisioning, '_calmo_on_completed', autospec=True) as on_completed:
            provisioning.action_refresh()
        self.assertEqual(on_completed.call_count, 1)
        self.assertEqual(provisioning.state, 'completed')
        self.assertEqual(provisioning.service_id.uuid, 'service-new')

    def test_completion_note(self):
        provisioning = self.draft()
        self.ordered(provisioning)
        routes = {('GET', 'provisionings/provisioning-1'): {'data': self.provisioning_data(status='completed', server_uuid='server-1')}}
        with self.mock_api(routes):
            provisioning.action_refresh()
        self.assertEqual(provisioning.server_id, self.server)
        self.assertTrue(any("Provisioning completed" in message.body for message in provisioning.message_ids))

    def test_failure(self):
        provisioning = self.draft()
        self.ordered(provisioning)
        routes = {('GET', 'provisionings/provisioning-1'): {'data': self.provisioning_data(
            status='failed', last_error="The cloud provider has no capacity.",
        )}}
        with self.mock_api(routes), \
                patch.object(CalmoProvisioning, '_calmo_on_failed', autospec=True) as on_failed:
            provisioning.action_refresh()
            provisioning.action_refresh()
        self.assertEqual(on_failed.call_count, 1)
        self.assertRecordValues(provisioning, [{'state': 'failed', 'last_error': "The cloud provider has no capacity."}])

    def test_provisioning_unknown_to_the_platform_fails(self):
        provisioning = self.draft()
        self.ordered(provisioning)
        with self.mock_api({('GET', 'provisionings/provisioning-1'): CalmoApiError("Not found.", status=404)}):
            provisioning.action_refresh()
        self.assertEqual(provisioning.state, 'failed')
        self.assertIn("no longer knows", provisioning.last_error)

    def test_sync_does_not_duplicate_an_order(self):
        provisioning = self.draft()
        self.ordered(provisioning)
        with self.mock_api({('GET', 'provisionings'): {'data': [self.provisioning_data()]}}):
            self.account._sync_provisionings()
        self.assertEqual(self.env['calmo.provisioning'].search([('uuid', '=', 'provisioning-1')]), provisioning)

    def test_cron_polls_running_provisionings(self):
        running = self.draft()
        self.ordered(running)
        broken = self.draft(customer_name="Broken Inc.")
        broken.write({'uuid': 'provisioning-broken', 'state': 'running'})
        draft = self.draft(customer_name="Not Ordered")
        routes = {
            ('GET', 'provisionings/provisioning-1'): {'data': self.provisioning_data(status='completed')},
            ('GET', 'provisionings/provisioning-broken'): CalmoApiError("Server Error", status=500),
        }
        with self.mock_api(routes) as api, patch.object(self.env.cr, 'commit'), \
                mute_logger('odoo.addons.calmo_base.models.calmo_account'):
            self.env['calmo.account']._cron_poll_provisionings()

        self.assertEqual(running.state, 'completed')
        self.assertRecordValues(broken, [{'state': 'running', 'last_error': "Server Error"}])
        self.assertEqual(draft.state, 'draft')
        self.assertEqual(len(api.calls), 2)
