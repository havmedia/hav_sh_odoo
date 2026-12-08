from datetime import datetime
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tools import SQL, mute_logger

from odoo.addons.calmo_base.lib.client import CalmoApiError, CalmoClient
from odoo.addons.calmo_base.models.calmo_provisioning import CalmoProvisioning

from .common import CalmoCommon, page


@tagged('post_install', '-at_install')
class TestCalmoSync(CalmoCommon):

    def full_inventory(self):
        return {
            ('GET', 'projects'): page([self.project_data(), self.project_data('project-2', name="Beta")]),
            ('GET', 'servers'): page([self.server_data(name="Server One Renamed")]),
            ('GET', 'service-odoo'): page([self.service_data()]),
            ('GET', 'provisioning-templates'): page([self.template_data()]),
            ('GET', 'provisionings'): page([self.provisioning_data()]),
        }

    def sync_trigger_count(self):
        return self.env['ir.cron.trigger'].search_count([
            ('cron_id', '=', self.env.ref('calmo_base.ir_cron_calmo_sync_inventory').id),
        ])

    def test_sync_mirrors_the_inventory(self):
        with self.mock_api(self.full_inventory()) as api:
            self.account.action_sync_now()

        self.assertEqual(self.server.name, "Server One Renamed")
        self.assertEqual(self.server.ip, '203.0.113.10')
        self.assertEqual(self.server.ssh_user, 'root')
        self.assertEqual(self.server.port, 22)
        self.assertEqual(self.server.provision_status, 'running')
        self.assertTrue(self.server.is_ready_for_odoo)
        self.assertFalse(self.server.is_compatible)
        self.assertEqual(self.server.platform_created_at, datetime(2026, 10, 1, 8, 0))

        Project = self.env['calmo.project']
        self.assertEqual(Project.search([('account_id', '=', self.account.id)]).mapped('uuid'), ['project-1', 'project-2'])
        self.assertEqual(self.project.platform_updated_at, datetime(2026, 11, 2, 9, 30))

        service = self.env['calmo.service'].search([('uuid', '=', 'service-1')])
        self.assertEqual(len(service), 1)
        self.assertRecordValues(service, [{
            'account_id': self.account.id,
            'name': "ACME Live",
            'state': 'active',
            'type': 'live',
            'version': '18.0',
            'is_running': True,
            'admin_user': 'admin',
            'python_version': '3.12',
            'initial_modules': 'crm,sale_management',
            'server_id': self.server.id,
            'project_id': self.project.id,
            'primary_hostname': 'erp.acme.example',
            'url': 'https://erp.acme.example',
            'backup_frequency': 'daily',
            'last_backup_at': datetime(2026, 11, 3, 2, 0),
            'platform_created_at': datetime(2026, 11, 1, 8, 0),
            'is_shared': False,
        }])
        self.assertEqual(service.hostname_ids.mapped('name'), ['erp.acme.example', 'acme-live.calmo.example'])
        self.assertEqual(self.server.service_ids, service)
        self.assertEqual(self.server.project_ids, self.project)
        self.assertEqual(self.project.server_ids, self.server)

        self.assertEqual(self.template.cloud_location, 'fsn1')
        self.assertEqual(self.template.project_placement, 'new')
        provisioning = self.env['calmo.provisioning'].search([('uuid', '=', 'provisioning-1')])
        self.assertRecordValues(provisioning, [{
            'account_id': self.account.id,
            'template_id': self.template.id,
            'customer_name': "ACME Inc.",
            'state': 'running',
            'platform_status': 'ordering_server',
            'started_at': datetime(2026, 12, 1, 10, 0),
        }])

        self.assertTrue(self.account.last_sync_at)
        self.assertFalse(self.account.last_sync_error)
        # the endpoints that accept per_page are asked for the largest pages
        self.assertEqual(api.called('GET', 'service-odoo')[0][2], {'per_page': 100, 'page': 1})
        self.assertEqual(api.called('GET', 'projects')[0][2], {'per_page': 100, 'page': 1})
        self.assertEqual(api.called('GET', 'servers')[0][2], {'page': 1})
        self.assertEqual(api.called('GET', 'provisionings')[0][2], {'page': 1})

    def test_test_connection_stores_the_team(self):
        routes = {('GET', 'team'): {'data': {'uuid': 'team-1', 'name': "HAV Media", 'plan': 'business'}}}
        with self.mock_api(routes):
            action = self.account.with_user(self.manager).action_test_connection()
        self.assertEqual(action['params']['type'], 'success')
        self.assertRecordValues(self.account, [{'team_uuid': 'team-1', 'team_name': "HAV Media", 'team_plan': 'business'}])

    def test_server_refresh(self):
        routes = {('GET', 'servers/server-1'): {'data': self.server_data(name="Renamed", is_reachable=False)}}
        with self.mock_api(routes):
            self.server.with_user(self.operator).action_refresh()
        self.assertRecordValues(self.server, [{'name': "Renamed", 'is_reachable': False, 'active': True}])
        with self.mock_api({('GET', 'servers/server-1'): CalmoApiError("Not found.", status=404)}):
            self.server.with_user(self.operator).action_refresh()
        self.assertFalse(self.server.active)

    def test_sync_is_idempotent(self):
        with self.mock_api(self.full_inventory()):
            self.account._sync_all()
        Service = self.env['calmo.service'].with_context(active_test=False)
        service = Service.search([('uuid', '=', 'service-1')])
        messages = service.message_ids
        write_date = service.write_date

        with self.mock_api(self.full_inventory()):
            self.account._sync_all()

        self.assertEqual(Service.search([('account_id', '=', self.account.id)]), service)
        self.assertEqual(service.message_ids, messages)
        self.assertEqual(service.write_date, write_date)
        self.assertEqual(len(service.hostname_ids), 2)

    def test_sync_tracks_changes(self):
        with self.mock_api(self.full_inventory()):
            self.account._sync_all()
        service = self.env['calmo.service'].search([('uuid', '=', 'service-1')])
        inventory = self.full_inventory()
        inventory['GET', 'service-odoo'] = page([self.service_data(is_running=False, hostnames=['new.acme.example'])])

        with self.mock_api(inventory):
            self.account._sync_all()

        self.env.flush_all()
        self.env.cr.flush()
        self.assertFalse(service.is_running)
        self.assertEqual(service.primary_hostname, 'new.acme.example')
        self.assertIn('is_running', service.message_ids.tracking_value_ids.field_id.mapped('name'))

    def test_sync_survives_unknown_values_and_missing_keys(self):
        inventory = {
            ('GET', 'projects'): page([self.project_data()]),
            ('GET', 'servers'): page([
                self.server_data(),
                {'uuid': 'server-2', 'port': 'ssh', 'is_compatible': None, 'brand_new_key': {}},
            ]),
            ('GET', 'service-odoo'): page([
                self.service_data('service-new-type', type='quantum', hostnames=None, backup_configurations=None),
                {'uuid': 'service-minimal'},
                {'name': "Without uuid"},
                'not an object',
            ]),
            ('GET', 'provisioning-templates'): page([self.template_data(), {'uuid': 'template-2'}]),
            ('GET', 'provisionings'): page([
                self.provisioning_data('provisioning-new-status', status='warming_up'),
                self.provisioning_data('provisioning-without-template', provisioning_template_uuid=None),
            ]),
        }
        with self.mock_api(inventory):
            self.account._sync_all()

        Service = self.env['calmo.service']
        self.assertEqual(Service.search([('uuid', '=', 'service-new-type')]).type, 'other')
        minimal = Service.search([('uuid', '=', 'service-minimal')])
        self.assertRecordValues(minimal, [{'name': 'service-minimal', 'state': 'active', 'type': 'demo'}])
        self.assertFalse(Service.search([('name', '=', "Without uuid")]))
        server = self.env['calmo.server'].search([('uuid', '=', 'server-2')])
        self.assertRecordValues(server, [{'name': 'server-2', 'port': 0, 'is_compatible': False}])
        self.assertTrue(self.env['calmo.provisioning.template'].search([('uuid', '=', 'template-2')]))
        Provisioning = self.env['calmo.provisioning']
        self.assertRecordValues(Provisioning.search([('uuid', '=', 'provisioning-new-status')]), [{
            'state': 'running', 'platform_status': 'warming_up',
        }])
        self.assertFalse(Provisioning.search([('uuid', '=', 'provisioning-without-template')]))
        self.assertFalse(self.account.last_sync_error)

    def test_sync_reads_every_page(self):
        pages = {
            1: page([self.service_data('service-a')], current_page=1, last_page=3),
            2: page([self.service_data('service-b')], current_page=2, last_page=3),
            3: page([self.service_data('service-c')], current_page=3, last_page=3),
        }
        with self.mock_api({('GET', 'service-odoo'): lambda params, json: pages[params['page']]}) as api:
            self.account._sync_services()

        self.assertEqual(len(api.called('GET', 'service-odoo')), 3)
        self.assertEqual(
            sorted(self.env['calmo.service'].search([('account_id', '=', self.account.id)]).mapped('uuid')),
            ['service-a', 'service-b', 'service-c'],
        )

    def test_records_the_platform_no_longer_has_are_marked_gone(self):
        Service = self.env['calmo.service']
        gone = Service.create({'account_id': self.account.id, 'uuid': 'service-gone', 'name': "Gone", 'state': 'active'})
        missed = Service.create({'account_id': self.account.id, 'uuid': 'service-missed', 'name': "Missed", 'state': 'active'})
        unshared = Service.create({'account_id': self.account.id, 'uuid': 'service-unshared', 'name': "Unshared",
                                   'state': 'active', 'is_shared': True})
        deleting = Service.create({'account_id': self.account.id, 'uuid': 'service-deleting', 'name': "Deleting",
                                   'state': 'deletion_requested'})
        draft = Service.create({'account_id': self.account.id, 'name': "Draft"})
        other_account = self.env['calmo.account'].create({'name': "Other Team", 'api_token': 'other-token'})
        foreign = Service.create({'account_id': other_account.id, 'uuid': 'service-foreign', 'name': "Foreign",
                                  'state': 'active'})
        old_server = self.env['calmo.server'].create({'account_id': self.account.id, 'uuid': 'server-old', 'name': "Old"})
        not_found = CalmoApiError("Not found.", status=404)
        routes = {
            ('GET', 'projects'): page([self.project_data()]),
            ('GET', 'servers'): page([self.server_data()]),
            ('GET', 'service-odoo'): page([]),
            ('GET', 'provisioning-templates'): page([]),
            ('GET', 'service-odoo/service-gone'): not_found,
            ('GET', 'service-odoo/service-deleting'): not_found,
            ('GET', 'service-odoo/service-unshared'): CalmoApiError("This action is unauthorized.", status=403),
            ('GET', 'service-odoo/service-missed'): {'data': {'uuid': 'service-missed', 'name': "Missed", 'is_running': True}},
            ('GET', 'servers/server-old'): not_found,
            ('GET', 'provisioning-templates/template-1'): not_found,
        }

        with self.mock_api(routes) as api:
            self.account._sync_all()

        for service in (gone, deleting, unshared):
            self.assertRecordValues(service, [{'state': 'deleted', 'active': False, 'is_running': False}])
            self.assertTrue(service.platform_deleted_at)
        self.assertRecordValues(missed, [{'state': 'active', 'active': True, 'is_running': True}])
        self.assertRecordValues(draft, [{'state': 'draft', 'active': True}])
        self.assertRecordValues(foreign, [{'state': 'active', 'active': True}])
        self.assertFalse(api.called('GET', 'service-odoo/service-foreign'))
        self.assertFalse(old_server.active)
        self.assertTrue(self.server.active)
        self.assertTrue(self.project.active)
        self.assertFalse(self.template.active)

    def test_a_failing_refresh_does_not_mark_a_record_gone(self):
        service = self.env['calmo.service'].create({
            'account_id': self.account.id, 'uuid': 'service-old', 'name': "Old", 'state': 'active',
        })
        routes = {
            ('GET', 'service-odoo'): page([self.service_data()]),
            ('GET', 'service-odoo/service-old'): CalmoApiError("Server Error", status=500),
        }
        with self.mock_api(routes), mute_logger('odoo.addons.calmo_base.models.calmo_account'):
            problems = self.account._sync_services()
        self.assertEqual(service.state, 'active')
        self.assertEqual(problems, ["Old could not be checked: Server Error"])
        # the rest of the listing is mirrored all the same
        self.assertTrue(self.env['calmo.service'].search([('uuid', '=', 'service-1')]))

    def test_a_deleted_service_that_reappears_comes_back(self):
        service = self.env['calmo.service'].create({
            'account_id': self.account.id, 'uuid': 'service-1', 'name': "ACME Live",
            'state': 'deleted', 'active': False,
        })
        with self.mock_api({('GET', 'service-odoo'): page([self.service_data()])}):
            self.account._sync_services()
        self.assertRecordValues(service, [{'state': 'active', 'active': True, 'platform_deleted_at': False}])

    def test_requested_service_becomes_active_once_running(self):
        service = self.env['calmo.service'].create({
            'account_id': self.account.id, 'uuid': 'service-1', 'name': "ACME Live", 'state': 'requested',
        })
        deploying = {'data': [{'uuid': 'operation-1', 'name': "Deploy Odoo", 'status': 'running'}], 'busy': True}
        with self.mock_api({
            ('GET', 'service-odoo'): page([self.service_data(is_running=False)]),
            ('GET', 'service-odoo/service-1/operations'): deploying,
        }):
            self.account._sync_services()
        self.assertEqual(service.state, 'requested')
        with self.mock_api({('GET', 'service-odoo'): page([self.service_data()])}) as api:
            self.account._sync_services()
        self.assertEqual(service.state, 'active')
        self.assertFalse(api.called('GET', 'service-odoo/service-1/operations'))

    def test_requested_service_whose_deployment_failed(self):
        service = self.env['calmo.service'].create({
            'account_id': self.account.id, 'uuid': 'service-1', 'name': "ACME Live", 'state': 'requested',
        })
        listing = {('GET', 'service-odoo'): page([self.service_data(is_running=False)])}
        # the deployment is queued but has not started yet
        with self.mock_api({**listing, ('GET', 'service-odoo/service-1/operations'): {'data': [], 'busy': False}}):
            self.account._sync_services()
        self.assertEqual(service.state, 'requested')
        # the operations cannot be read: asked again next time
        unreadable = CalmoApiError("Server Error", status=500)
        with self.mock_api({**listing, ('GET', 'service-odoo/service-1/operations'): unreadable}), \
                mute_logger('odoo.addons.calmo_base.models.calmo_service'):
            self.assertEqual(self.account._sync_services(), [])
        self.assertEqual(service.state, 'requested')

        failed = {'data': [
            {'uuid': 'operation-2', 'name': "Deploy Odoo", 'status': 'error'},
            {'uuid': 'operation-1', 'name': "Pull Image", 'status': 'success'},
        ], 'busy': False}
        with self.mock_api({**listing, ('GET', 'service-odoo/service-1/operations'): failed}):
            self.account._sync_services()
        self.assertEqual(service.state, 'active')
        self.assertIn('"Deploy Odoo" failed', service.last_error)

    def test_requested_service_deployed_but_stopped(self):
        service = self.env['calmo.service'].create({
            'account_id': self.account.id, 'uuid': 'service-1', 'name': "ACME Live", 'state': 'requested',
        })
        done = {'data': [{'uuid': 'operation-1', 'name': "Stop Odoo", 'status': 'success'}], 'busy': False}
        with self.mock_api({
            ('GET', 'service-odoo'): page([self.service_data(is_running=False)]),
            ('GET', 'service-odoo/service-1/operations'): done,
        }):
            self.account._sync_services()
        self.assertRecordValues(service, [{'state': 'active', 'last_error': False}])

    def test_a_restored_service_comes_back_from_deletion_requested(self):
        service = self.env['calmo.service'].create({
            'account_id': self.account.id, 'uuid': 'service-1', 'name': "ACME Live", 'state': 'deletion_requested',
        })
        with self.mock_api({('GET', 'service-odoo'): page([self.service_data()])}):
            self.account._sync_services()
        self.assertRecordValues(service, [{'state': 'active', 'is_running': True}])

    def test_server_customer_comes_from_its_projects(self):
        customer = self.env['res.partner'].create({'name': "ACME Inc."})
        other = self.env['res.partner'].create({'name': "Somebody Else"})
        self.project.partner_id = customer
        second_server = self.env['calmo.server'].create({
            'account_id': self.account.id, 'uuid': 'server-2', 'name': "Server Two", 'partner_id': other.id,
        })
        routes = {('GET', 'service-odoo'): page([
            self.service_data(),
            self.service_data('service-2', server_uuid='server-2'),
        ])}
        with self.mock_api(routes):
            self.account._sync_services()

        self.assertEqual(self.server.partner_id, customer)
        # a customer set by hand is never replaced
        self.assertEqual(second_server.partner_id, other)
        self.assertEqual(self.env['calmo.service'].search([('uuid', '=', 'service-1')]).partner_id, customer)

    def test_unknown_project_of_a_service_is_mirrored(self):
        routes = {('GET', 'service-odoo'): page([
            self.service_data(project_uuid='project-new', project_name="Newcomer"),
        ])}
        with self.mock_api(routes):
            self.account._sync_services()
        service = self.env['calmo.service'].search([('uuid', '=', 'service-1')])
        self.assertRecordValues(service.project_id, [{'uuid': 'project-new', 'name': "Newcomer", 'account_id': self.account.id}])

    # ------------------------------------------------------------------
    # Creation from Odoo racing a synchronization
    # ------------------------------------------------------------------

    def test_sync_creates_nothing_while_a_creation_is_in_flight(self):
        listing = {('GET', 'service-odoo'): page([self.service_data('service-new')])}
        key = self.env['calmo.service']._calmo_creation_lock_key(self.account)
        triggers = self.sync_trigger_count()
        # another transaction is between its POST and its commit
        with self.registry.cursor() as creating_cr:
            creating_cr.execute(SQL("SELECT pg_advisory_xact_lock_shared(hashtext(%s))", key))
            with self.mock_api(listing):
                self.account._sync_services()
            self.assertFalse(self.env['calmo.service'].search([('uuid', '=', 'service-new')]))
            self.assertEqual(self.sync_trigger_count(), triggers + 1)
            # the probe holds no lock that would hold back a creating transaction
            creating_cr.execute(SQL("SELECT pg_try_advisory_xact_lock(hashtext(%s))", key))
            self.assertTrue(creating_cr.fetchone()[0])
            creating_cr.rollback()

        with self.mock_api(listing):
            self.account._sync_services()
        self.assertEqual(self.env['calmo.service'].search_count([('uuid', '=', 'service-new')]), 1)

    def test_creation_lock_does_not_hold_back_other_records(self):
        key = self.env['calmo.server']._calmo_creation_lock_key(self.account)
        with self.registry.cursor() as creating_cr:
            creating_cr.execute(SQL("SELECT pg_advisory_xact_lock_shared(hashtext(%s))", key))
            with self.mock_api({('GET', 'service-odoo'): page([self.service_data('service-new')])}):
                self.account._sync_services()
            creating_cr.rollback()
        self.assertTrue(self.env['calmo.service'].search([('uuid', '=', 'service-new')]))

    def test_sync_after_creation_updates_the_created_record(self):
        service = self.env['calmo.service'].create({
            'account_id': self.account.id, 'name': "Demo ACME", 'type': 'demo',
            'server_id': self.server.id, 'version': '19.0',
        })
        created = self.service_data('service-new', name="Demo ACME", type='demo', is_running=False, hostnames=[])
        with self.mock_api({('POST', 'service-odoo'): {'data': created}}):
            service.action_create_on_platform()
        with self.mock_api({('GET', 'service-odoo'): page([dict(created, is_running=True)])}):
            self.account._sync_services()

        Service = self.env['calmo.service'].with_context(active_test=False)
        self.assertEqual(Service.search([('uuid', '=', 'service-new')]), service)
        self.assertEqual(service.state, 'active')

    def test_sync_tolerates_a_row_committed_meanwhile(self):
        # A row committed by another transaction after the synchronization
        # read the database is invisible to it; the insert then meets the
        # unique constraint. A row of the same transaction stands in here.
        existing = self.env['calmo.service'].create({
            'account_id': self.account.id, 'uuid': 'service-1', 'name': "ACME Live", 'state': 'active',
        })
        Service = self.env['calmo.service'].sudo()

        # an expected violation must not alarm log monitoring
        with self.assertNoLogs('odoo.sql_db', level='ERROR'):
            created = Service._calmo_create_from_api(self.account, self.service_data())

        self.assertFalse(created)
        self.assertEqual(Service.search([('uuid', '=', 'service-1')]), existing)

    # ------------------------------------------------------------------
    # Scheduled actions
    # ------------------------------------------------------------------

    def test_cron_isolates_failing_accounts(self):
        broken = self.env['calmo.account'].create({'name': "Broken Team", 'api_token': 'broken-token'})
        self.env['calmo.account'].create({'name': "Without Token"})
        archived = self.env['calmo.account'].create({'name': "Archived", 'api_token': 'old-token', 'active': False})
        tokens = []

        def request(client, method, path, params=None, json=None):
            tokens.append(client.token)
            if client.token == 'broken-token':
                raise CalmoApiError("Unauthenticated.", status=401)
            if path == 'service-odoo':
                return page([self.service_data()])
            return page([])

        with patch.object(CalmoClient, '_request', autospec=True, side_effect=request), \
                patch.object(self.env.cr, 'commit') as commit, \
                mute_logger('odoo.addons.calmo_base.models.calmo_account'):
            self.env['calmo.account']._cron_sync_inventory()

        self.assertEqual(broken.last_sync_error, "Unauthenticated.")
        self.assertFalse(broken.last_sync_at)
        self.assertFalse(self.account.last_sync_error)
        self.assertTrue(self.account.last_sync_at)
        self.assertTrue(self.env['calmo.service'].search([('uuid', '=', 'service-1'), ('account_id', '=', self.account.id)]))
        self.assertNotIn('old-token', tokens)
        self.assertEqual(set(tokens), {'secret-token', 'broken-token'})
        self.assertFalse(archived.last_sync_at)
        self.assertTrue(commit.called)

    @mute_logger('odoo.addons.calmo_base.models.calmo_account')
    def test_a_failing_provisioning_does_not_stop_the_synchronization(self):
        service = self.env['calmo.service'].create({
            'account_id': self.account.id, 'uuid': 'service-1', 'name': "Old name", 'state': 'active',
        })
        provisioning = self.env['calmo.provisioning'].create({
            'template_id': self.template.id, 'customer_name': "ACME Inc.",
        })
        provisioning.write({'uuid': 'provisioning-1', 'state': 'running'})
        other = self.env['calmo.provisioning'].create({'template_id': self.template.id, 'customer_name': "Beta Inc."})
        other.write({'uuid': 'provisioning-2', 'state': 'running'})
        inventory = self.full_inventory()
        inventory['GET', 'service-odoo'] = page([self.service_data(name="New name")])
        inventory['GET', 'provisionings'] = page([
            self.provisioning_data(status='completed'),
            self.provisioning_data('provisioning-2', status='failed'),
        ])

        with self.mock_api(inventory), patch.object(self.env.cr, 'commit'), \
                patch.object(CalmoProvisioning, '_calmo_on_completed', side_effect=ValueError("hook broken")):
            self.env['calmo.account']._cron_sync_inventory()

        self.assertEqual(service.name, "New name")
        # the transition is rolled back and tried again by the next poll
        self.assertRecordValues(provisioning, [{'state': 'running', 'last_error': "hook broken"}])
        self.assertEqual(other.state, 'failed')
        self.assertTrue(self.account.last_sync_at)
        self.assertEqual(self.account.last_sync_error, "Provisioning provisioning-1: hook broken")

    def test_provisionings_are_read_until_a_page_of_finished_ones(self):
        Provisioning = self.env['calmo.provisioning']
        for number in range(1, 4):
            Provisioning.create({'template_id': self.template.id, 'customer_name': "Old Inc."}).write({
                'uuid': f'provisioning-old-{number}', 'state': 'completed',
            })
        pages = {
            1: page([self.provisioning_data('provisioning-new'), self.provisioning_data('provisioning-old-1', status='completed')],
                    current_page=1, last_page=4),
            2: page([self.provisioning_data('provisioning-old-2', status='completed'),
                     self.provisioning_data('provisioning-old-3', status='completed')], current_page=2, last_page=4),
            3: page([self.provisioning_data('provisioning-unknown', status='completed')], current_page=3, last_page=4),
        }
        with self.mock_api({('GET', 'provisionings'): lambda params, json: pages[params['page']]}) as api:
            self.assertEqual(self.account._sync_provisionings(), [])

        self.assertEqual(len(api.called('GET', 'provisionings')), 2)
        self.assertTrue(Provisioning.search([('uuid', '=', 'provisioning-new')]))
        self.assertFalse(Provisioning.search([('uuid', '=', 'provisioning-unknown')]))

    def test_successful_sync_clears_the_last_error(self):
        self.account.last_sync_error = "Earlier failure"
        with self.mock_api(self.full_inventory()), patch.object(self.env.cr, 'commit'):
            self.env['calmo.account']._cron_sync_inventory()
        self.assertFalse(self.account.last_sync_error)
        self.assertTrue(self.account.last_sync_at)
