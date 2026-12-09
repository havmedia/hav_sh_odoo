import itertools
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import urlsplit

from psycopg2 import IntegrityError

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import new_test_user, tagged
from odoo.tools import file_open, mute_logger

from odoo.addons.calmo_base.lib.client import CalmoApiError

from .common import CalmoCommon, page

BASE_URL = 'https://odoo.example.com'
LIMITED = ("This API token is limited to specific Odoo services or servers, so it cannot use webhooks: a webhook "
           "hears about the whole team.")


def webhook_data(uuid, source, url, secret=None, **values):
    """A webhook as calmo.cloud's WebhookResource renders it; ``secret``
    only in the answer to creating it or rotating its secret."""
    data = {
        'uuid': uuid,
        'name': f"Webhook {uuid}",
        'description': None,
        'url': url,
        'source': source,
        'events': ['created', 'updated', 'deleted'],
        'data_option': 'summary',
        'header_names': [],
        'previous_secret_expires_at': None,
        'created_at': '2026-12-09T10:00:00.000000Z',
        'updated_at': '2026-12-09T10:00:00.000000Z',
        **values,
    }
    if secret:
        data['secret'] = secret
    return data


class CalmoWebhookCommon(CalmoCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.admin = new_test_user(cls.env, login='calmo_webhook_admin', groups='base.group_system')
        cls.env['ir.config_parameter'].set_param('web.base.url', BASE_URL)

    def setUp(self):
        super().setUp()
        # what calmo.cloud holds: uuid -> webhook
        self.platform = {}
        self.sequence = itertools.count(1)

    def create_webhook(self, params=None, json=None):
        uuid = f"wh-{json['source']}-{next(self.sequence)}"
        self.platform[uuid] = webhook_data(uuid, json['source'], json['url'])
        return {'data': dict(self.platform[uuid], secret=f'whsec_{uuid}')}

    def routes(self, extra=None):
        """The webhooks endpoints of a platform that holds ``self.platform``."""
        routes = {
            ('GET', 'webhooks'): lambda params, json: page([
                webhook for webhook in self.platform.values() if webhook['source'] == params['source']
            ]),
            ('POST', 'webhooks'): self.create_webhook,
        }
        for uuid, webhook in self.platform.items():
            routes['GET', f'webhooks/{uuid}'] = {'data': webhook}
            routes['DELETE', f'webhooks/{uuid}'] = {'message': "Webhook deleted."}
        routes.update(extra or {})
        return routes

    def register(self, account=None):
        account = account or self.account
        with self.mock_api(self.routes()):
            account._calmo_register_webhooks()
        return account.webhook_ids

    def webhook_calls(self, api):
        return [call[:2] for call in api.calls if call[1].startswith('webhooks')]


@tagged('post_install', '-at_install')
class TestCalmoWebhookRegistration(CalmoWebhookCommon):

    def test_registration_creates_a_webhook_per_source(self):
        with self.mock_api(self.routes()) as api:
            action = self.account.with_user(self.admin).action_register_webhooks()
        self.assertEqual(action['params']['type'], 'success')
        url = self.account.webhook_url
        self.assertEqual(url, f'{BASE_URL}/calmo/webhook/{self.account.webhook_key}')
        # each source: an existing webhook with this URL is looked for first
        self.assertEqual([call[2] for call in api.called('GET', 'webhooks')], [
            {'source': 'ServiceOdoo', 'per_page': 100, 'page': 1},
            {'source': 'Server', 'per_page': 100, 'page': 1},
        ])
        created = [call[3] for call in api.called('POST', 'webhooks')]
        self.assertEqual([(body['source'], body['url'], body['events'], body['data_option'], body['name'])
                          for body in created], [
            ('ServiceOdoo', url, ['created', 'updated', 'deleted'], 'summary', "Odoo odoo.example.com"),
            ('Server', url, ['created', 'updated', 'deleted'], 'summary', "Odoo odoo.example.com"),
        ])
        self.assertIn("Test Team", created[0]['description'])
        self.assertRecordValues(self.account.webhook_ids, [
            {'source': 'Server', 'uuid': 'wh-Server-2', 'secret': 'whsec_wh-Server-2', 'url': url},
            {'source': 'ServiceOdoo', 'uuid': 'wh-ServiceOdoo-1', 'secret': 'whsec_wh-ServiceOdoo-1', 'url': url},
        ])
        self.assertTrue(all(self.account.webhook_ids.mapped('registered_at')))
        self.assertRecordValues(self.account, [{'instant_updates': 'on', 'instant_updates_note': False}])
        self.assertTrue(self.account.instant_updates_checked_at)

    def test_registration_is_idempotent(self):
        webhooks = self.register()
        with self.mock_api(self.routes()) as api:
            self.account._calmo_register_webhooks()
        # the registered webhooks are checked, nothing is created, changed or rotated
        self.assertEqual(self.webhook_calls(api),
                         [('GET', 'webhooks/wh-ServiceOdoo-1'), ('GET', 'webhooks/wh-Server-2')])
        self.assertEqual(self.account.webhook_ids, webhooks)
        self.assertEqual(len(self.platform), 2)

    def test_webhook_deleted_on_the_platform_is_registered_again(self):
        self.register()
        del self.platform['wh-ServiceOdoo-1']
        gone = CalmoApiError("Not found.", status=404)
        with self.mock_api(self.routes({('GET', 'webhooks/wh-ServiceOdoo-1'): gone})) as api:
            self.account._calmo_register_webhooks()
        self.assertEqual(len(api.called('POST', 'webhooks')), 1)
        self.assertEqual(sorted(self.account.webhook_ids.mapped('uuid')), ['wh-Server-2', 'wh-ServiceOdoo-3'])
        self.assertEqual(self.account.instant_updates, 'on')

    def test_webhook_with_this_url_is_taken_over(self):
        """A webhook of the team that already sends to this Odoo (set up by
        hand, or registered by a transaction that was rolled back) is taken
        over: its secret is unknown, so it is rotated, with a grace period."""
        url = self.account.webhook_url
        self.platform['by-hand'] = webhook_data('by-hand', 'ServiceOdoo', url, data_option='all')
        self.platform['other-odoo'] = webhook_data('other-odoo', 'ServiceOdoo', 'https://other.example.com/hook')
        self.platform['other-source'] = webhook_data('other-source', 'UptimeMonitor', url)
        rotated = {'data': dict(self.platform['by-hand'], secret='whsec_rotated')}
        with self.mock_api(self.routes({('POST', 'webhooks/by-hand/rotate-secret'): rotated})) as api:
            self.account._calmo_register_webhooks()
        self.assertEqual(api.called('POST', 'webhooks/by-hand/rotate-secret'),
                         [('POST', 'webhooks/by-hand/rotate-secret', None, {'grace_period_hours': 24})])
        # only the Server webhook is created; the others are left alone
        self.assertEqual([call[3]['source'] for call in api.called('POST', 'webhooks')], ['Server'])
        self.assertFalse([call for call in api.calls if call[0] in ('PATCH', 'DELETE')])
        service_webhook = self.account.webhook_ids.filtered(lambda webhook: webhook.source == 'ServiceOdoo')
        self.assertRecordValues(service_webhook, [{'uuid': 'by-hand', 'secret': 'whsec_rotated', 'url': url}])

    def test_webhook_with_another_url_is_never_taken_over(self):
        # e.g. the production's, seen from a copy on the same team
        other_key = self.account.webhook_url.replace(self.account.webhook_key, 'production-key')
        self.platform['production'] = webhook_data('production', 'ServiceOdoo', other_key)
        with self.mock_api(self.routes()) as api:
            self.account._calmo_register_webhooks()
        self.assertEqual(len(api.called('POST', 'webhooks')), 2)
        self.assertFalse([call for call in api.calls if 'production' in call[1]])
        self.assertNotIn('production', self.account.webhook_ids.mapped('uuid'))

    def test_new_webhook_url_moves_the_registered_webhooks(self):
        self.register()
        old_url = self.account.webhook_url
        routes = self.routes()
        for uuid in self.platform:
            routes['PATCH', f'webhooks/{uuid}'] = lambda params, json, uuid=uuid: {
                'data': dict(self.platform[uuid], **json),
            }
        with self.mock_api(routes) as api:
            action = self.account.with_user(self.admin).action_generate_webhook_key()
        self.assertFalse(action)
        new_url = self.account.webhook_url
        self.assertNotEqual(new_url, old_url)
        # the platform's webhooks are changed, not deleted and created again
        self.assertEqual(sorted((call[1], call[3]['url']) for call in api.calls if call[0] == 'PATCH'),
                         [('webhooks/wh-Server-2', new_url), ('webhooks/wh-ServiceOdoo-1', new_url)])
        self.assertFalse(api.called('POST', 'webhooks'))
        self.assertFalse([call for call in api.calls if call[0] == 'DELETE'])
        self.assertEqual(set(self.account.webhook_ids.mapped('url')), {new_url})

    def test_refusal_is_recorded_not_raised(self):
        refusals = (
            ('POST', 'webhooks', CalmoApiError(LIMITED, status=403)),
            ('GET', 'webhooks', CalmoApiError("This API token does not have the webhooks:read scope.", status=403)),
            ('POST', 'webhooks', CalmoApiError(
                "The given data was invalid.", status=422,
                errors={'url': ["calmo.cloud does not send webhooks to this address."]},
            )),
        )
        for method, path, error in refusals:
            with self.subTest(error=str(error)), self.mock_api(self.routes({(method, path): error})):
                action = self.account.with_user(self.admin).action_register_webhooks()
                self.assertEqual(action['params']['type'], 'warning')
                self.assertIn(str(error), action['params']['message'])
                self.assertIn("Instant updates are off", self.account.instant_updates_note)
                self.assertIn(str(error).splitlines()[-1], self.account.instant_updates_note)
                self.assertEqual(self.account.instant_updates, 'manual')
                self.assertFalse(self.account.webhook_ids)

    def test_one_source_may_fail_alone(self):
        self.account.webhook_secret = False

        def create(params=None, json=None):
            if json['source'] == 'Server':
                return CalmoApiError("This API token lacks the servers:read scope, so it cannot subscribe a webhook "
                                     "to these events.", status=422)
            return self.create_webhook(params=params, json=json)

        with self.mock_api(self.routes({('POST', 'webhooks'): create})):
            self.account._calmo_register_webhooks()
        self.assertEqual(self.account.webhook_ids.mapped('source'), ['ServiceOdoo'])
        self.assertEqual(self.account.instant_updates, 'partial')
        self.assertIn("Servers: This API token lacks the servers:read scope", self.account.instant_updates_note)

    def test_answer_without_secret_is_a_failure(self):
        answer = {'data': webhook_data('no-secret', 'Server', self.account.webhook_url)}
        with self.mock_api(self.routes({('POST', 'webhooks'): answer})):
            self.account._calmo_register_webhooks()
        self.assertFalse(self.account.webhook_ids)
        self.assertIn("could not be read", self.account.instant_updates_note)

    # ------------------------------------------------------------------
    # Test Connection and Connect
    # ------------------------------------------------------------------

    def team(self, scopes=('services:read', 'servers:read', 'webhooks:write'), **token):
        return {
            'data': {'uuid': 'team-1', 'name': "HAV Media", 'plan': 'agency'},
            'token': {'name': "Odoo", 'scopes': list(scopes), 'surfaces': None, 'projects': None, 'services': None,
                      'servers': None, **token},
        }

    def test_connection_test_registers_the_webhooks_when_the_token_may(self):
        for scopes in (('services:read', 'servers:read', 'webhooks:write'), ('*',)):
            with self.subTest(scopes=scopes):
                self.account.webhook_ids.unlink()
                self.platform.clear()
                with self.mock_api(self.routes({('GET', 'team'): self.team(scopes)})) as api:
                    action = self.account.with_user(self.manager).action_test_connection()
                self.assertEqual(action['params']['type'], 'success')
                self.assertEqual(len(api.called('POST', 'webhooks')), 2)
                self.assertEqual(self.account.with_user(self.manager).instant_updates, 'on')

    def test_connection_test_without_the_webhook_scope_registers_nothing(self):
        cases = (
            (self.team(('services:read', 'servers:read')), "webhooks:write"),
            (self.team(services=[{'uuid': 'service-1', 'name': "ACME"}]), "limited"),
            (self.team(projects=[{'uuid': 'project-1', 'name': "ACME"}]), "limited"),
            (self.team(servers=[]), "limited"),
        )
        for team, reason in cases:
            with self.subTest(token=team['token']), self.mock_api({('GET', 'team'): team}) as api:
                action = self.account.with_user(self.manager).action_test_connection()
                # the connection works: the note is on the account
                self.assertEqual(action['params']['type'], 'success')
                self.assertEqual(api.calls, [('GET', 'team', None, None)])
                self.assertIn(reason, self.account.instant_updates_note)
                self.assertFalse(self.account.webhook_ids)
        # an older platform does not tell the scopes: nothing is decided
        self.account.instant_updates_note = False
        with self.mock_api({('GET', 'team'): {'data': {'uuid': 'team-1', 'name': "HAV"}}}) as api:
            self.account.with_user(self.manager).action_test_connection()
        self.assertEqual(len(api.calls), 1)
        self.assertFalse(self.account.instant_updates_note)

    def test_connection_test_registers_nothing_for_a_private_address(self):
        for base_url in ('http://odoo.example.com', 'https://localhost:8069', 'https://odoo.local', 'https://odoo',
                         'https://erp.internal', 'https://10.0.0.5', 'https://192.168.1.2', 'https://127.0.0.1',
                         'https://[::1]', 'https://[fd00::1]', 'https://odoo.example.com:444'):
            self.env['ir.config_parameter'].set_param('web.base.url', base_url)
            with self.subTest(base_url=base_url), self.mock_api({('GET', 'team'): self.team()}) as api:
                self.account.with_user(self.manager).action_test_connection()
                self.assertEqual(len(api.calls), 1)
                self.assertIn("public https:// address", self.account.instant_updates_note)
        Account = self.env['calmo.account']
        for url in (BASE_URL, 'https://odoo.example.com:8443', 'https://odoo.example.com:8069', 'https://1.1.1.1'):
            with self.subTest(url=url):
                self.assertTrue(Account._calmo_is_public_url(urlsplit(url)))

    def test_registration_failure_never_breaks_the_connection_test(self):
        lost = CalmoApiError("The platform did not answer.", unknown_outcome=True)
        with self.mock_api(self.routes({('GET', 'team'): self.team(), ('POST', 'webhooks'): lost})):
            action = self.account.with_user(self.manager).action_test_connection()
        self.assertEqual(action['params']['type'], 'warning')
        self.assertIn("The connection works, but the instant updates are off", action['params']['message'])
        self.assertIn("The platform did not answer.", action['params']['message'])
        self.assertEqual(self.account.team_name, "HAV Media")
        self.assertIn("The platform did not answer.", self.account.instant_updates_note)

    # ------------------------------------------------------------------
    # Removing the webhooks
    # ------------------------------------------------------------------

    def test_unregister_deletes_the_registered_webhooks(self):
        self.register()
        # one of them was deleted in the panel already
        gone = CalmoApiError("Not found.", status=404)
        with self.mock_api(self.routes({('DELETE', 'webhooks/wh-Server-2'): gone})) as api:
            action = self.account.with_user(self.admin).action_unregister_webhooks()
        self.assertEqual(action['params']['type'], 'success')
        self.assertEqual(sorted(call[1] for call in api.calls), ['webhooks/wh-Server-2', 'webhooks/wh-ServiceOdoo-1'])
        self.assertTrue(all(call[0] == 'DELETE' for call in api.calls))
        self.assertFalse(self.account.webhook_ids)
        self.assertEqual(self.account.instant_updates, 'manual')

    def test_failed_removal_keeps_the_webhook(self):
        self.register()
        error = CalmoApiError("The platform could not be reached.")
        with self.mock_api(self.routes({('DELETE', 'webhooks/wh-Server-2'): error})):
            action = self.account.with_user(self.admin).action_unregister_webhooks()
        self.assertEqual(action['params']['type'], 'warning')
        self.assertEqual(self.account.webhook_ids.mapped('uuid'), ['wh-Server-2'])
        self.assertIn("Developer > Webhooks", self.account.instant_updates_note)
        self.assertIn("Servers: The platform could not be reached.", self.account.instant_updates_note)

    def test_archiving_removes_the_webhooks(self):
        self.register()
        with self.mock_api(self.routes()) as api:
            self.account.action_archive()
        self.assertEqual(sorted(call[:2] for call in api.calls),
                         [('DELETE', 'webhooks/wh-Server-2'), ('DELETE', 'webhooks/wh-ServiceOdoo-1')])
        self.assertFalse(self.account.active)
        self.assertFalse(self.account.webhook_ids)

    def test_archiving_is_never_blocked(self):
        self.register()
        error = CalmoApiError("The platform could not be reached.")
        with self.mock_api(self.routes({('DELETE', 'webhooks/wh-Server-2'): error,
                                          ('DELETE', 'webhooks/wh-ServiceOdoo-1'): error})):
            self.account.action_archive()
        self.assertFalse(self.account.active)
        self.assertIn("could not be removed", self.account.instant_updates_note)

    def test_deleting_the_account_removes_the_webhooks(self):
        other = self.account.copy({'name': "Other", 'api_token': 'other-token'})
        self.register(other)
        uuids = other.webhook_ids.mapped('uuid')
        with self.mock_api(self.routes()) as api, self.patch_notifications() as notify:
            other.unlink()
        self.assertEqual(sorted(call[1] for call in api.calls if call[0] == 'DELETE'),
                         sorted(f'webhooks/{uuid}' for uuid in uuids))
        notify.assert_not_called()
        # deleting is never blocked; the user is told which webhooks are left
        other = self.account.copy({'name': "Other", 'api_token': 'other-token'})
        self.register(other)
        url = other.webhook_url
        with self.mock_api(self.routes({
            ('DELETE', 'webhooks/wh-Server-4'): CalmoApiError("The platform could not be reached."),
        })) as api, self.patch_notifications() as notify, \
                self.assertLogs('odoo.addons.calmo_base.models.calmo_account', 'WARNING'):
            other.with_user(self.admin).unlink()
        self.assertFalse(other.exists())
        self.assertEqual(sorted(call[1] for call in api.calls),
                         ['webhooks/wh-Server-4', 'webhooks/wh-ServiceOdoo-3'])
        notify.assert_called_once()
        user, notification_type, message = notify.call_args.args
        self.assertEqual((user, notification_type, message['type']), (self.admin, 'simple_notification', 'warning'))
        self.assertIn("The account Other is deleted", message['message'])
        self.assertIn("Developer > Webhooks", message['message'])
        self.assertIn(f"Servers ({url}): The platform could not be reached.", message['message'])
        self.assertNotIn("Odoo Services", message['message'])

    def patch_notifications(self):
        return patch.object(type(self.env['res.users']), '_bus_send', autospec=True)

    def test_failed_deletion_removes_nothing(self):
        """The account still has synchronized records, which forbid deleting
        it: its webhooks stay on calmo.cloud, as Odoo shows them."""
        self.register()
        with self.mock_api(self.routes()) as api, mute_logger('odoo.sql_db'), self.assertRaises(IntegrityError):
            with self.env.cr.savepoint():
                self.account.with_user(self.admin).unlink()
        self.assertFalse(api.calls)
        self.assertEqual(self.account.webhook_ids.mapped('uuid'), ['wh-Server-2', 'wh-ServiceOdoo-1'])
        self.assertEqual(self.account.instant_updates, 'on')

    def test_failed_change_of_the_api_url_removes_nothing(self):
        self.register()
        with self.mock_api(self.routes()) as api, self.assertRaises(ValidationError):
            with self.env.cr.savepoint():
                self.account.with_user(self.admin).api_url = 'http://calmo.example'
        self.assertFalse(api.calls)
        self.assertEqual(self.account.api_url, 'https://calmo.test')
        self.assertEqual(self.account.webhook_ids.mapped('uuid'), ['wh-Server-2', 'wh-ServiceOdoo-1'])
        self.assertEqual(self.account.instant_updates, 'on')

    def test_only_those_who_may_change_the_account_reach_calmo_cloud(self):
        """Archiving or deleting an account deletes its webhooks on
        calmo.cloud: a user who may not do it reaches nothing there."""
        self.register()
        portal = new_test_user(self.env, login='calmo_webhook_portal', groups='base.group_portal')
        for user in (self.user, self.operator, self.employee, portal):
            account = self.env['calmo.account'].with_user(user).browse(self.account.id)
            with self.subTest(user=user.login), self.mock_api(self.routes()) as api:
                with self.assertRaises(AccessError):
                    account.write({'active': False})
                with self.assertRaises(AccessError):
                    account.action_archive()
                with self.assertRaises(AccessError):
                    account.unlink()
                self.assertFalse(api.calls)
        self.assertTrue(self.account.active)
        self.assertEqual(self.account.webhook_ids.mapped('uuid'), ['wh-Server-2', 'wh-ServiceOdoo-1'])
        # a manager may archive the account, which removes them
        with self.mock_api(self.routes()) as api:
            self.account.with_user(self.manager).action_archive()
        self.assertEqual(len(api.called('DELETE', 'webhooks/wh-Server-2')), 1)
        self.assertFalse(self.account.webhook_ids)

    def test_changing_the_api_url_removes_them_from_the_old_platform(self):
        self.register()
        with self.mock_api(self.routes()) as api:
            self.account.with_user(self.admin).api_url = 'https://new.calmo.test'
        self.assertEqual(sorted(call[:2] for call in api.calls),
                         [('DELETE', 'webhooks/wh-Server-2'), ('DELETE', 'webhooks/wh-ServiceOdoo-1')])
        self.assertEqual(set(api.base_urls), {'https://calmo.test'})
        self.assertFalse(self.account.webhook_ids)

    # ------------------------------------------------------------------
    # Test events
    # ------------------------------------------------------------------

    def test_ping_records_the_result(self):
        self.register()
        routes = self.routes({
            ('POST', 'webhooks/wh-ServiceOdoo-1/ping'): {
                'delivered': True, 'status_code': 200, 'error': None, 'duration_ms': 85,
            },
            ('POST', 'webhooks/wh-Server-2/ping'): {
                'delivered': False, 'status_code': 500, 'error': 'HTTP 500', 'duration_ms': 40,
            },
        })
        with self.mock_api(routes):
            action = self.account.with_user(self.admin).action_ping_webhooks()
        self.assertEqual(action['params']['type'], 'warning')
        service_webhook, server_webhook = (
            self.account.webhook_ids.filtered(lambda webhook: webhook.source == source)
            for source in ('ServiceOdoo', 'Server')
        )
        self.assertRecordValues(service_webhook, [{'last_ping_delivered': True, 'last_ping_result': "HTTP 200, 85 ms"}])
        self.assertRecordValues(server_webhook, [{'last_ping_delivered': False, 'last_ping_result': "HTTP 500, 40 ms"}])
        status = self.account.with_user(self.manager).instant_updates_ping
        self.assertIn("Odoo Services: delivered, HTTP 200, 85 ms", status)
        self.assertIn("Servers: not delivered, HTTP 500, 40 ms", status)
        self.assertIn("Odoo Services: delivered, HTTP 200, 85 ms", action['params']['message'])
        self.assertIn("Servers: not delivered, HTTP 500, 40 ms", action['params']['message'])

    def test_ping_rate_limit_and_unreachable_receiver(self):
        self.register()
        routes = self.routes({
            ('POST', 'webhooks/wh-ServiceOdoo-1/ping'): {
                'delivered': False, 'status_code': None, 'error': 'Timed out', 'duration_ms': 10000,
            },
            ('POST', 'webhooks/wh-Server-2/ping'): CalmoApiError(
                "Too many test events. Try again in a minute.", status=429,
            ),
        })
        with self.mock_api(routes):
            self.account.with_user(self.admin).action_ping_webhooks()
        self.assertEqual(sorted(self.account.webhook_ids.mapped('last_ping_result')),
                         ["Timed out, 10000 ms", "Too many test events. Try again in a minute."])
        self.assertFalse(any(self.account.webhook_ids.mapped('last_ping_delivered')))

    def test_ping_all_delivered(self):
        self.register()
        delivered = {'delivered': True, 'status_code': 204, 'error': None, 'duration_ms': 12}
        with self.mock_api(self.routes({
            ('POST', f'webhooks/{uuid}/ping'): delivered for uuid in self.account.webhook_ids.mapped('uuid')
        })):
            action = self.account.with_user(self.admin).action_ping_webhooks()
        self.assertEqual(action['params']['type'], 'success')

    # ------------------------------------------------------------------
    # Security and copies
    # ------------------------------------------------------------------

    def test_only_administrators_manage_webhooks_and_read_secrets(self):
        self.register()
        for user in (self.user, self.operator, self.manager):
            account = self.account.with_user(user)
            with self.subTest(user=user.login):
                for action in ('action_register_webhooks', 'action_unregister_webhooks', 'action_ping_webhooks',
                               'action_generate_webhook_key'):
                    with self.assertRaises(AccessError):
                        getattr(account, action)()
                with self.assertRaises(AccessError):
                    account.read(['webhook_ids'])
                with self.assertRaises(AccessError):
                    self.env['calmo.account.webhook'].with_user(user).search([])
                with self.assertRaises(AccessError):
                    self.account.webhook_ids.with_user(user).read(['secret'])
        # what everybody may see of it
        self.assertEqual(self.account.with_user(self.user).instant_updates, 'on')
        self.assertEqual(self.account.webhook_ids.with_user(self.admin).mapped('secret'),
                         ['whsec_wh-Server-2', 'whsec_wh-ServiceOdoo-1'])

    def test_neutralized_copy_never_touches_the_production_webhooks(self):
        self.register()
        self.env.flush_all()
        with file_open('calmo_base/data/neutralize.sql') as script:
            self.env.cr.execute(script.read())
        self.env.invalidate_all()
        account = self.account.with_context(active_test=False)
        self.assertRecordValues(account.webhook_ids, [{'uuid': False, 'secret': False}] * 2)
        self.assertEqual(account.instant_updates, 'off')
        # an administrator turns the copy on: a new URL and webhooks of its own
        with self.mock_api() as api:
            account.action_unarchive()
            account.with_user(self.admin).action_generate_webhook_key()
            account.api_token = 'copy-token'
        self.assertFalse(api.calls)
        with self.mock_api(self.routes()) as api:
            account._calmo_register_webhooks()
        self.assertFalse([call for call in api.calls if call[1] in ('webhooks/wh-ServiceOdoo-1', 'webhooks/wh-Server-2')
                          or call[0] in ('PATCH', 'DELETE')])
        self.assertEqual(len(api.called('POST', 'webhooks')), 2)
        self.assertEqual(account.instant_updates, 'on')
        self.assertEqual(len(account.webhook_ids), 2)


@tagged('post_install', '-at_install')
class TestCalmoWebhookDisconnect(CalmoWebhookCommon):
    """Disconnect removes the webhooks with the sign-in's token before it
    forgets it. The sign-in is written by a transaction of its own; the
    registry's test mode makes it a cursor on the test's transaction."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.signed_in = cls.env['calmo.account'].create({'name': "Signed In", 'api_url': 'https://calmo.test'})
        cls.signed_in.oauth_ids.write({
            'client_id': 'client-1', 'access_token': 'access-1', 'refresh_token': 'refresh-1',
            'access_expires_at': fields.Datetime.now() + timedelta(hours=1),
            'refresh_expires_at': fields.Datetime.now() + timedelta(days=80),
            'state': 'connected', 'connected_at': fields.Datetime.now(),
        })
        cls.env.flush_all()
        cls.registry.enter_test_mode(cls.cr)
        cls.addClassCleanup(cls.registry.leave_test_mode)

    def test_disconnect_removes_the_webhooks_first(self):
        self.register(self.signed_in)
        with self.mock_api(self.routes()) as api:
            action = self.signed_in.with_user(self.admin).action_oauth_disconnect()
        self.assertEqual(sorted(call[:2] for call in api.calls),
                         [('DELETE', 'webhooks/wh-Server-2'), ('DELETE', 'webhooks/wh-ServiceOdoo-1')])
        self.assertEqual(set(api.tokens), {'access-1'})
        self.assertFalse(self.signed_in.webhook_ids)
        self.assertEqual(self.signed_in.oauth_state, 'disconnected')
        self.assertNotIn("could not be removed", action['params']['message'])

    def test_changing_the_api_url_removes_them_with_the_old_sign_in(self):
        self.register(self.signed_in)
        with self.mock_api(self.routes()) as api:
            self.signed_in.with_user(self.admin).api_url = 'https://new.calmo.test'
        self.assertEqual(sorted(call[:2] for call in api.calls),
                         [('DELETE', 'webhooks/wh-Server-2'), ('DELETE', 'webhooks/wh-ServiceOdoo-1')])
        self.assertEqual((set(api.base_urls), set(api.tokens)), ({'https://calmo.test'}, {'access-1'}))
        self.assertFalse(self.signed_in.webhook_ids)
        self.assertEqual(self.signed_in.oauth_state, 'disconnected')

    def test_change_of_the_api_url_that_fails_removes_nothing(self):
        """Forgetting the sign-in fails (another operation holds it): the
        change is refused, and the webhooks stay on calmo.cloud."""
        self.register(self.signed_in)
        busy = CalmoApiError("The sign-in is being changed by another operation.")
        with self.mock_api(self.routes()) as api, self.assertRaises(UserError), \
                patch.object(type(self.signed_in), '_calmo_oauth_save', autospec=True, side_effect=busy):
            self.signed_in.with_user(self.admin).api_url = 'https://new.calmo.test'
        self.assertFalse(api.calls)
        self.assertEqual(self.signed_in.webhook_ids.mapped('uuid'), ['wh-Server-2', 'wh-ServiceOdoo-1'])

    def test_disconnect_is_never_blocked(self):
        self.register(self.signed_in)
        error = CalmoApiError("The platform could not be reached.")
        with self.mock_api(self.routes({('DELETE', 'webhooks/wh-Server-2'): error,
                                          ('DELETE', 'webhooks/wh-ServiceOdoo-1'): error})):
            action = self.signed_in.with_user(self.admin).action_oauth_disconnect()
        self.assertEqual(self.signed_in.oauth_state, 'disconnected')
        self.assertIn("could not be removed from calmo.cloud", action['params']['message'])
        self.assertIn("could not be removed from calmo.cloud", self.signed_in.instant_updates_note)
