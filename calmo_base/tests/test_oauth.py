from datetime import timedelta
from unittest.mock import patch

from freezegun import freeze_time
from lxml import etree

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests import new_test_user, tagged
from odoo.tools import mute_logger

from odoo.addons.calmo_base.lib.client import DEVICE_GRANT, CalmoApiError, CalmoOAuthError
from odoo.addons.calmo_base.models.calmo_account import CalmoAccount

from .common import CalmoCommon

REGISTER = ('POST', 'oauth/register')
DEVICE_CODE = ('POST', 'oauth/device/code')
TOKEN = ('POST', 'oauth/token')
TEAM = ('GET', 'team')
SCOPES = 'services:read servers:read services:write services:operate backups:create servers:write webhooks:write'


def device_answer(**values):
    """An answer of calmo.cloud's device code endpoint (Passport)."""
    return {
        'device_code': 'device-secret',
        'user_code': 'BCDFGHJK',
        'verification_uri': 'https://calmo.test/oauth/device',
        'verification_uri_complete': 'https://calmo.test/oauth/device?user_code=BCDFGHJK',
        'expires_in': 600,
        'interval': 5,
        **values,
    }


def token_answer(access='access-2', refresh='refresh-2'):
    """An answer of calmo.cloud's token endpoint: no scope in it."""
    return {'token_type': 'Bearer', 'expires_in': 3600, 'access_token': access, 'refresh_token': refresh}


def oauth_error(error, status=400, description="The request failed."):
    return CalmoOAuthError(description, error=error, status=status)


def team_answer(scopes=('services:read', 'servers:read'), uuid='team-1', name="HAV"):
    return {
        'data': {'uuid': uuid, 'name': name, 'plan': 'agency'},
        'token': {'name': "Odoo", 'scopes': list(scopes), 'surfaces': None},
    }


@tagged('post_install', '-at_install')
class TestCalmoOAuth(CalmoCommon):
    """The sign-in with calmo.cloud. Renewals run in a transaction of their
    own (``registry.cursor()``); the registry's test mode, as Odoo's own
    tests use it, makes that cursor a ``TestCursor`` on the test's
    transaction, whose commit only releases a savepoint: nothing reaches the
    database. ``test_oauth_transactions`` covers real transactions."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.admin = new_test_user(cls.env, login='calmo_oauth_admin', groups='base.group_system')
        cls.signed_in = cls.env['calmo.account'].create({
            'name': "Signed In Team",
            'api_url': 'https://calmo.test',
            'panel_url': 'https://calmo.test/admin/hav',
        })
        cls.env.flush_all()
        cls.registry.enter_test_mode(cls.cr)
        cls.addClassCleanup(cls.registry.leave_test_mode)

    def connect(self, account=None, expires_in=timedelta(hours=1), **values):
        account = account or self.signed_in
        account.oauth_ids.write({
            'client_id': 'client-1',
            'access_token': 'access-1',
            'refresh_token': 'refresh-1',
            'access_expires_at': fields.Datetime.now() + expires_in,
            'refresh_expires_at': fields.Datetime.now() + timedelta(days=80),
            'state': 'connected',
            'connected_at': fields.Datetime.now() - timedelta(days=10),
            **values,
        })
        # the renewal reads it in a transaction of its own
        self.env.flush_all()
        return account

    def stored(self, account=None):
        """The sign-in as the database holds it."""
        account = account or self.signed_in
        self.env.flush_all()
        self.env.cr.execute(
            "SELECT client_id, access_token, refresh_token, state FROM calmo_account_oauth WHERE account_id = %s",
            [account.id],
        )
        return self.env.cr.dictfetchone()

    # ------------------------------------------------------------------
    # Authentication method
    # ------------------------------------------------------------------

    def test_new_accounts_sign_in_and_token_accounts_keep_their_token(self):
        account = self.env['calmo.account'].create({'name': "New"})
        self.assertRecordValues(account, [{'auth_method': 'oauth', 'oauth_state': 'disconnected'}])
        self.assertEqual(len(account.oauth_ids), 1)
        scripted = self.env['calmo.account'].create({'name': "Scripted", 'api_token': 'token'})
        self.assertEqual(scripted.auth_method, 'token')
        self.assertEqual(self.account.auth_method, 'token')
        with self.mock_api({TEAM: team_answer()}) as api:
            self.assertEqual(self.account._client().token, 'secret-token')
        self.assertFalse(api.calls)

    def test_requested_scopes_cover_the_features(self):
        self.assertEqual(self.signed_in.oauth_requested_scopes, SCOPES)

    def test_not_connected_account_refuses_every_call(self):
        with self.mock_api() as api:
            with self.assertRaisesRegex(CalmoApiError, "Connect to calmo.cloud") as caught:
                self.signed_in._client()
            self.assertFalse(caught.exception.unknown_outcome)
            with self.assertRaisesRegex(UserError, "Connect to calmo.cloud"):
                self.signed_in.action_sync_now()
        self.assertFalse(api.calls)

    # ------------------------------------------------------------------
    # Connecting
    # ------------------------------------------------------------------

    def start(self, routes=None):
        routes = {
            REGISTER: {'client_id': 'client-1', 'client_name': "Odoo", 'token_endpoint_auth_method': 'none'},
            DEVICE_CODE: device_answer(),
            **(routes or {}),
        }
        with self.mock_api(routes) as api:
            action = self.signed_in.with_user(self.admin).action_oauth_connect()
        return api, self.env['calmo.account.connect.wizard'].browse(action['res_id']), action

    def test_connect_registers_a_client_and_shows_the_code(self):
        self.env['ir.config_parameter'].set_param('web.base.url', 'https://erp.example.com')
        api, wizard, action = self.start()

        self.assertEqual(action['res_model'], 'calmo.account.connect.wizard')
        self.assertEqual(action['target'], 'new')
        self.assertEqual(api.calls[0], ('POST', 'oauth/register', None, {
            'client_name': f"Odoo {self.env.company.name}, Signed In Team (erp.example.com)",
            'grant_types': [DEVICE_GRANT, 'refresh_token'],
        }))
        self.assertEqual(api.calls[1], ('POST', 'oauth/device/code', {'client_id': 'client-1', 'scope': SCOPES}, None))
        self.assertRecordValues(wizard, [{
            'client_id': 'client-1', 'device_code': 'device-secret', 'user_code_display': 'BCDF-GHJK',
            'verification_uri': 'https://calmo.test/oauth/device', 'state': 'pending', 'interval': 5,
            'verification_uri_complete': 'https://calmo.test/oauth/device?user_code=BCDFGHJK',
        }])
        self.assertAlmostEqual(wizard.expires_at, fields.Datetime.now() + timedelta(minutes=10),
                               delta=timedelta(seconds=5))
        self.assertRecordValues(self.signed_in, [{'oauth_client_id': 'client-1', 'oauth_state': 'pending'}])
        self.assertEqual(wizard.with_user(self.admin).action_open_verification()['url'],
                         'https://calmo.test/oauth/device?user_code=BCDFGHJK')

        # the client is registered once: each one is a connected application
        api, wizard, action = self.start()
        self.assertFalse(api.called(*REGISTER))
        self.assertEqual(len(api.called(*DEVICE_CODE)), 1)

    def test_connect_registers_again_when_the_client_is_gone(self):
        self.connect(state='expired')
        answers = [oauth_error('invalid_client', status=401, description="Client authentication failed"),
                   device_answer()]
        api, wizard, action = self.start({
            REGISTER: {'client_id': 'client-2'},
            DEVICE_CODE: lambda params, json: answers.pop(0),
        })
        self.assertEqual([call[2]['client_id'] for call in api.called(*DEVICE_CODE)], ['client-1', 'client-2'])
        self.assertEqual(wizard.client_id, 'client-2')
        self.assertEqual(self.signed_in.oauth_client_id, 'client-2')

    def test_connect_while_connected_keeps_the_connection_until_approved(self):
        self.connect()
        api, wizard, action = self.start()
        self.assertEqual(self.signed_in.oauth_state, 'connected')
        self.assertEqual(self.stored()['access_token'], 'access-1')

    def test_reconnect_keeps_an_expired_sign_in_shown(self):
        # until a new sign-in is approved, the account still needs one
        self.connect(state='expired', access_token=False, refresh_token=False)
        api, wizard, action = self.start()
        self.assertEqual(self.signed_in.oauth_state, 'expired')
        self.assertEqual(self.stored()['state'], 'expired')
        self.assertIn(self.signed_in, self.env['calmo.account'].search([('oauth_state', '=', 'expired')]))

    def test_refused_code_request_is_shown(self):
        with self.mock_api({
            REGISTER: {'client_id': 'client-1'},
            DEVICE_CODE: oauth_error(None, status=429, description="Too Many Attempts."),
        }), self.assertRaisesRegex(UserError, "Too Many Attempts"):
            self.signed_in.with_user(self.admin).action_oauth_connect()

    def test_waiting_for_the_approval(self):
        api, wizard, action = self.start()
        wizard = wizard.with_user(self.admin)
        answers = [oauth_error('authorization_pending'), oauth_error('slow_down')]
        with self.mock_api({TOKEN: lambda params, json: answers.pop(0)}) as api:
            self.assertEqual(wizard.action_finish()['res_id'], wizard.id)
            self.assertIn("Not approved yet", wizard.message)
            self.assertEqual(api.called(*TOKEN)[0][2], {
                'grant_type': DEVICE_GRANT, 'client_id': 'client-1', 'device_code': 'device-secret',
            })
            # a click within the interval does not ask calmo.cloud
            wizard.action_finish()
            self.assertIn("Wait a few seconds", wizard.message)
            self.assertEqual(len(api.called(*TOKEN)), 1)
            with freeze_time(wizard.last_poll_at + timedelta(seconds=6)):
                wizard.action_finish()
            self.assertEqual(len(api.called(*TOKEN)), 2)
            self.assertIn("Wait a few seconds", wizard.message)
            self.assertEqual(wizard.interval, 10)
            self.assertEqual(wizard.state, 'pending')
        self.assertEqual(self.signed_in.oauth_state, 'pending')

    def test_denied_and_expired_codes_start_again(self):
        for error, state, message in (
            (oauth_error('access_denied', status=401), 'denied', "denied"),
            (oauth_error('expired_token'), 'expired', "no longer valid"),
            (oauth_error('invalid_request'), 'expired', "no longer valid"),
        ):
            with self.subTest(error=error.error):
                api, wizard, action = self.start()
                wizard = wizard.with_user(self.admin)
                with self.mock_api({TOKEN: error}):
                    wizard.action_finish()
                self.assertEqual(wizard.state, state)
                self.assertIn(message, wizard.message)
                with self.mock_api({REGISTER: {'client_id': 'client-1'}, DEVICE_CODE: device_answer(user_code='XZXZXZXZ')}):
                    wizard.action_restart()
                self.assertRecordValues(wizard, [{'state': 'pending', 'user_code': 'XZXZXZXZ', 'message': False}])

        api, wizard, action = self.start()
        with freeze_time(wizard.expires_at + timedelta(seconds=1)), self.mock_api() as api:
            wizard.with_user(self.admin).action_finish()
        self.assertFalse(api.calls)
        self.assertEqual(wizard.state, 'expired')

    def test_approved_sign_in_stores_the_tokens_and_tests_them(self):
        self.signed_in.write({'auth_method': 'token', 'api_token': 'legacy-token', 'last_sync_error': "Click Reconnect."})
        api, wizard, action = self.start()
        # until the code is approved the account keeps working with its token
        self.assertEqual(self.signed_in.auth_method, 'token')
        self.assertTrue(self.signed_in._calmo_is_authenticated())
        self.assertEqual(self.signed_in._calmo_access_token(), 'legacy-token')
        now = fields.Datetime.now()
        with self.mock_api({TOKEN: token_answer('access-1', 'refresh-1'), TEAM: team_answer()}) as api:
            action = wizard.with_user(self.admin).action_finish()

        self.assertEqual(action['params']['next'], {'type': 'ir.actions.act_window_close'})
        self.assertEqual(action['params']['type'], 'success')
        self.assertEqual(api.tokens[api.calls.index(('GET', 'team', None, None))], 'access-1')
        account = self.signed_in
        self.assertRecordValues(account, [{
            'auth_method': 'oauth', 'oauth_state': 'connected', 'oauth_client_id': 'client-1',
            'oauth_access_token': 'access-1', 'oauth_refresh_token': 'refresh-1',
            'oauth_connected_scopes': 'services:read servers:read', 'team_name': "HAV", 'last_sync_error': False,
            'api_token': False,
        }])
        self.assertAlmostEqual(account.oauth_access_expires_at, now + timedelta(hours=1), delta=timedelta(seconds=5))
        self.assertAlmostEqual(account.oauth_refresh_expires_at, now + timedelta(days=90), delta=timedelta(seconds=5))
        self.assertAlmostEqual(account.oauth_connected_at, now, delta=timedelta(seconds=5))
        self.assertFalse(wizard.device_code)
        self.assertEqual(self.stored()['refresh_token'], 'refresh-1')
        self.assertIn("Connected to calmo.cloud", account.message_ids[0].body)

    def test_approval_for_another_team_is_refused(self):
        # the approver picks the team on calmo.cloud; another team's tokens
        # would make the next synchronization archive the whole inventory
        self.connect()
        self.signed_in.write({'team_uuid': 'team-1', 'team_name': "HAV"})
        api, wizard, action = self.start()
        wizard = wizard.with_user(self.admin)
        with self.mock_api({TOKEN: token_answer('access-9', 'refresh-9'),
                            TEAM: team_answer(uuid='team-2', name="Other Team")}) as api:
            action = wizard.action_finish()
        self.assertEqual(api.tokens[api.calls.index(('GET', 'team', None, None))], 'access-9')
        self.assertEqual(action['res_id'], wizard.id)
        self.assertEqual(wizard.state, 'expired')
        self.assertFalse(wizard.device_code)
        for text in ("Other Team", "HAV", "Connected applications", "not stored"):
            self.assertIn(text, wizard.message)
        self.assertEqual(self.stored(), {
            'client_id': 'client-1', 'access_token': 'access-1', 'refresh_token': 'refresh-1', 'state': 'connected',
        })
        self.assertRecordValues(self.signed_in, [{'team_uuid': 'team-1', 'team_name': "HAV"}])
        self.assertFalse(self.signed_in.message_ids.filtered(lambda message: "Connected to" in message.body))

        # the team cannot be checked: nothing is stored either
        api, wizard, action = self.start()
        with self.mock_api({TOKEN: token_answer('access-9', 'refresh-9'),
                            TEAM: CalmoApiError("The platform did not answer.", unknown_outcome=True)}):
            wizard.with_user(self.admin).action_finish()
        self.assertEqual(wizard.state, 'expired')
        self.assertIn("could not be checked", wizard.message)
        self.assertEqual(self.stored()['access_token'], 'access-1')

        # approved for the account's team: connected
        api, wizard, action = self.start()
        with self.mock_api({TOKEN: token_answer('access-9', 'refresh-9'), TEAM: team_answer()}):
            action = wizard.with_user(self.admin).action_finish()
        self.assertEqual(action['params']['type'], 'success')
        self.assertEqual(self.stored()['access_token'], 'access-9')

    def test_tokens_are_stored_with_the_client_they_were_issued_to(self):
        api, first, action = self.start()
        # meanwhile another administrator starts a sign-in, which registers a new client
        answers = [oauth_error('invalid_client', status=401), device_answer()]
        self.start({REGISTER: {'client_id': 'client-2'}, DEVICE_CODE: lambda params, json: answers.pop(0)})
        self.assertEqual(self.signed_in.oauth_client_id, 'client-2')

        with self.mock_api({TOKEN: token_answer('access-1', 'refresh-1'), TEAM: team_answer()}) as api:
            first.with_user(self.admin).action_finish()
        self.assertEqual(api.called(*TOKEN)[0][2]['client_id'], 'client-1')
        self.assertEqual(self.stored()['client_id'], 'client-1')
        # calmo.cloud renews a refresh token for the client it was issued to only
        self.signed_in._calmo_oauth_save({'access_expires_at': fields.Datetime.now()})
        with self.mock_api({TOKEN: token_answer('access-2', 'refresh-2')}) as api:
            self.assertEqual(self.signed_in._calmo_access_token(), 'access-2')
        self.assertEqual(api.called(*TOKEN)[0][2]['client_id'], 'client-1')

    def test_approved_sign_in_whose_test_fails_stays_connected(self):
        api, wizard, action = self.start()
        refused = CalmoApiError("This API token does not have the services:read scope.", status=403)
        with self.mock_api({TOKEN: token_answer('access-1', 'refresh-1'), TEAM: refused}):
            action = wizard.with_user(self.admin).action_finish()
        self.assertEqual(action['params']['type'], 'warning')
        self.assertIn("services:read", action['params']['message'])
        self.assertEqual(self.signed_in.oauth_state, 'connected')

    # ------------------------------------------------------------------
    # Using and renewing the access token
    # ------------------------------------------------------------------

    def test_valid_access_token_is_used_as_it_is(self):
        self.connect(expires_in=timedelta(minutes=6))
        with self.mock_api({TEAM: team_answer()}) as api:
            self.signed_in.action_test_connection()
        self.assertEqual(api.calls[0][:2], TEAM)
        self.assertEqual(api.tokens, ['access-1'])

    def test_access_token_near_its_expiry_is_renewed(self):
        self.connect(expires_in=timedelta(minutes=4))
        now = fields.Datetime.now()
        with self.mock_api({TOKEN: token_answer(), TEAM: team_answer()}) as api:
            self.signed_in.action_test_connection()
        self.assertEqual(api.calls[0], ('POST', 'oauth/token', {
            'grant_type': 'refresh_token', 'client_id': 'client-1', 'refresh_token': 'refresh-1',
        }, None))
        self.assertEqual(api.tokens[1], 'access-2')
        self.assertRecordValues(self.signed_in, [{
            'oauth_access_token': 'access-2', 'oauth_refresh_token': 'refresh-2', 'oauth_state': 'connected',
        }])
        self.assertAlmostEqual(self.signed_in.oauth_access_expires_at, now + timedelta(hours=1),
                               delta=timedelta(seconds=5))
        self.assertAlmostEqual(self.signed_in.oauth_refresh_expires_at, now + timedelta(days=90),
                               delta=timedelta(seconds=5))
        # the new tokens are used by the next calls without renewing again
        with self.mock_api({TEAM: team_answer()}) as api:
            self.signed_in.action_test_connection()
        self.assertEqual(api.tokens, ['access-2'])

    def test_renewal_is_committed_by_a_transaction_of_its_own(self):
        self.connect(expires_in=-timedelta(minutes=1))
        events = []
        cursor = type(self.registry).cursor

        def spy_cursor(registry, *args, **kwargs):
            cr = cursor(registry, *args, **kwargs)
            events.append(('open', cr))
            commit = cr.commit
            cr.commit = lambda: events.append(('commit', cr)) or commit()
            return cr

        def refresh(params, json):
            events.append(('refresh', params['refresh_token']))
            return token_answer()

        with patch.object(type(self.registry), 'cursor', spy_cursor), self.mock_api({TOKEN: refresh}):
            token = self.signed_in._calmo_access_token()

        self.assertEqual(token, 'access-2')
        separate = events[0][1]
        self.assertIsNot(separate, self.env.cr)
        self.assertEqual(events, [('open', separate), ('refresh', 'refresh-1'), ('commit', separate)])
        # written by that transaction, not left to the caller's
        self.assertFalse(self.env.cache.has_dirty_fields(self.signed_in.sudo().oauth_ids))
        self.assertEqual(self.stored()['refresh_token'], 'refresh-2')

    def test_concurrent_renewal_uses_the_tokens_of_the_first(self):
        self.connect(expires_in=-timedelta(minutes=1))
        stale = self.signed_in.sudo().oauth_ids
        old = {'access_token': 'access-1', 'refresh_token': 'refresh-1',
               'access_expires_at': stale.access_expires_at, 'state': 'connected'}
        with self.mock_api({TOKEN: token_answer()}) as api:
            first = self.signed_in._calmo_access_token()
            # a second worker whose transaction still sees the old tokens
            stale._update_cache(old, validate=False)
            second = self.signed_in._calmo_access_token()
        self.assertEqual((first, second), ('access-2', 'access-2'))
        self.assertEqual(len(api.called(*TOKEN)), 1)

    def test_refused_access_token_is_renewed_once_and_the_call_sent_again(self):
        self.connect()
        answers = [CalmoApiError("Unauthenticated.", status=401), team_answer()]
        with self.mock_api({TOKEN: token_answer(), TEAM: lambda params, json: answers.pop(0)}) as api:
            self.signed_in.action_test_connection()
        self.assertEqual([call[:2] for call in api.calls], [TEAM, TOKEN, TEAM])
        self.assertEqual(api.tokens[2], 'access-2')
        self.assertEqual(self.signed_in.oauth_refresh_token, 'refresh-2')

    def test_refused_token_already_renewed_by_another_worker(self):
        self.connect()
        stale = self.signed_in.sudo().oauth_ids
        # another worker renewed: the platform revoked access-1 with refresh-1
        self.signed_in._calmo_oauth_save({'access_token': 'access-2', 'refresh_token': 'refresh-2'})
        stale._update_cache({'access_token': 'access-1'}, validate=False)
        answers = [CalmoApiError("Unauthenticated.", status=401), team_answer()]
        with self.mock_api({TEAM: lambda params, json: answers.pop(0)}) as api:
            self.signed_in.action_test_connection()
        self.assertEqual([call[:2] for call in api.calls], [TEAM, TEAM])
        self.assertEqual(api.tokens, ['access-1', 'access-2'])

    def test_new_token_refused_after_another_worker_renewed_keeps_the_sign_in(self):
        self.connect()
        answers = [CalmoApiError("Unauthenticated.", status=401), CalmoApiError("Unauthenticated.", status=401)]

        def team(params, json):
            if len(answers) == 1:
                # before the call is sent again, another worker renews the
                # token just issued, which revokes it
                self.signed_in._calmo_oauth_save({'access_token': 'access-3', 'refresh_token': 'refresh-3'})
            return answers.pop(0)

        with self.mock_api({TOKEN: token_answer(), TEAM: team}) as api, \
                self.assertRaisesRegex(UserError, "Try again"):
            self.signed_in.action_test_connection()
        self.assertEqual(api.tokens, ['access-1', None, 'access-2'])
        self.assertEqual(self.stored(), {
            'client_id': 'client-1', 'access_token': 'access-3', 'refresh_token': 'refresh-3', 'state': 'connected',
        })
        self.assertFalse(self.signed_in.message_ids.filtered(lambda message: "stopped working" in message.body))

    def test_api_token_refused_is_not_renewed(self):
        with self.mock_api({TEAM: CalmoApiError("Unauthenticated.", status=401)}) as api, \
                self.assertRaisesRegex(UserError, "Unauthenticated"):
            self.account.action_test_connection()
        self.assertEqual(len(api.calls), 1)

    # ------------------------------------------------------------------
    # A sign-in that stopped working
    # ------------------------------------------------------------------

    @mute_logger('odoo.addons.calmo_base.models.calmo_account')
    def test_revoked_refresh_token_needs_a_reconnection(self):
        self.connect(expires_in=-timedelta(minutes=1))
        revoked = oauth_error('invalid_grant', description="The refresh token is invalid.")
        with self.mock_api({TOKEN: revoked}) as api:
            with self.assertRaisesRegex(UserError, "Reconnect"):
                self.signed_in.action_sync_now()
            self.assertRecordValues(self.signed_in, [{
                'oauth_state': 'expired', 'oauth_access_token': False, 'oauth_refresh_token': False,
                'oauth_client_id': 'client-1',
            }])
            self.assertEqual(self.stored()['state'], 'expired')
            message = self.signed_in.message_ids[0]
            self.assertIn("stopped working", message.body)
            self.assertIn("refresh token is invalid", message.body)
            self.assertIn(self.admin.partner_id, message.partner_ids)
            self.assertNotIn(self.manager.partner_id, message.partner_ids)

            # every further call is refused without asking calmo.cloud, and nobody is told again
            with self.assertRaisesRegex(CalmoApiError, "Reconnect"):
                self.signed_in._client()
            with patch.object(self.env.cr, 'commit'):
                self.env['calmo.account']._cron_sync_inventory()
        self.assertEqual(len(api.called(*TOKEN)), 1)
        self.assertEqual(len(self.signed_in.message_ids.filtered(lambda m: "stopped working" in m.body)), 1)
        self.assertIn("Reconnect", self.signed_in.last_sync_error)
        self.assertIn(self.signed_in, self.env['calmo.account'].search([('oauth_state', '=', 'expired')]))

    @mute_logger('odoo.addons.calmo_base.models.calmo_account')
    def test_revoked_client_needs_a_reconnection(self):
        self.connect(expires_in=-timedelta(minutes=1))
        with self.mock_api({TOKEN: oauth_error('invalid_client', status=401)}), \
                self.assertRaisesRegex(CalmoApiError, "Reconnect"):
            self.signed_in._client()
        self.assertEqual(self.signed_in.oauth_state, 'expired')

    @mute_logger('odoo.addons.calmo_base.models.calmo_account')
    def test_new_access_token_refused_too_needs_a_reconnection(self):
        self.connect()
        refused = CalmoApiError("Unauthenticated.", status=401)
        with self.mock_api({TOKEN: token_answer(), TEAM: refused}) as api, \
                self.assertRaisesRegex(UserError, "Reconnect"):
            self.signed_in.action_test_connection()
        self.assertEqual([call[:2] for call in api.calls], [TEAM, TOKEN, TEAM])
        self.assertEqual(self.signed_in.oauth_state, 'expired')

    def test_failed_renewal_keeps_the_sign_in(self):
        self.connect(expires_in=-timedelta(minutes=1))
        for error in (CalmoApiError("The platform did not answer.", unknown_outcome=True),
                      oauth_error(None, status=429, description="Too Many Attempts.")):
            with self.subTest(error=str(error)), self.mock_api({TOKEN: error}), \
                    self.assertRaisesRegex(CalmoApiError, "did not renew") as caught:
                self.signed_in._client()
            # nothing was sent to the API: an order may be tried again
            self.assertFalse(caught.exception.unknown_outcome)
            self.assertRecordValues(self.signed_in, [{'oauth_state': 'connected', 'oauth_refresh_token': 'refresh-1'}])

    # ------------------------------------------------------------------
    # Disconnecting, scheduled actions, rights
    # ------------------------------------------------------------------

    def test_disconnect_forgets_the_tokens(self):
        self.connect()
        with self.mock_api() as api:
            action = self.signed_in.with_user(self.admin).action_oauth_disconnect()
        # calmo.cloud has no endpoint to revoke an application
        self.assertFalse(api.calls)
        self.assertRecordValues(self.signed_in, [{
            'oauth_state': 'disconnected', 'oauth_access_token': False, 'oauth_refresh_token': False,
            'oauth_connected_at': False, 'oauth_client_id': 'client-1',
        }])
        self.assertEqual(self.stored()['access_token'], None)
        self.assertIn("Connected applications", action['params']['message'])
        self.assertIn("https://calmo.test/admin/hav/api-tokens", action['params']['message'])

    def test_another_platform_address_forgets_the_sign_in(self):
        self.connect()
        self.signed_in.api_url = 'https://calmo.example'
        self.assertRecordValues(self.signed_in, [{
            'oauth_state': 'disconnected', 'oauth_client_id': False, 'oauth_access_token': False,
        }])
        # written by a transaction of its own, as the other changes of the sign-in
        self.assertFalse(self.env.cache.has_dirty_fields(self.signed_in.sudo().oauth_ids))
        self.assertEqual(self.stored(), {
            'client_id': None, 'access_token': None, 'refresh_token': None, 'state': 'disconnected',
        })
        # the same address changes nothing; an account never signed in needs no transaction
        with patch.object(CalmoAccount, '_calmo_oauth_save') as save:
            self.signed_in.api_url = 'https://calmo.example'
            self.env['calmo.account'].create({'name': "New"}).api_url = 'https://calmo.example'
        self.assertFalse(save.called)

    def test_scheduled_actions_use_the_connected_accounts(self):
        expired = self.connect(self.env['calmo.account'].create({'name': "Expired", 'api_url': 'https://calmo.test'}),
                               state='expired')
        pending = self.env['calmo.account'].create({'name': "Pending", 'api_url': 'https://calmo.test'})
        pending.oauth_ids.state = 'pending'
        self.connect()
        Account = self.env['calmo.account']
        connected = Account.search(Account._calmo_authenticated_domain())
        self.assertIn(self.signed_in, connected)
        self.assertIn(self.account, connected)
        self.assertNotIn(expired, connected)
        self.assertNotIn(pending, connected)
        self.assertIn(expired, Account.search(Account._calmo_authenticated_domain(('connected', 'expired'))))
        self.assertTrue(self.signed_in._calmo_is_authenticated())
        self.assertFalse(pending._calmo_is_authenticated())
        gone = CalmoApiError("Not found.", status=404)
        routes = {('GET', 'projects/project-1'): gone, ('GET', 'servers/server-1'): gone,
                  ('GET', 'provisioning-templates/template-1'): gone}
        with self.mock_api(routes) as api, patch.object(self.env.cr, 'commit'):
            Account._cron_sync_inventory()
        self.assertEqual(set(api.tokens), {'secret-token', 'access-1'})
        self.assertIn("Reconnect", expired.last_sync_error)
        self.assertFalse(pending.last_sync_error)
        self.assertFalse(self.signed_in.last_sync_error)

    def test_only_administrators_sign_in(self):
        self.connect()
        account = self.signed_in.with_user(self.manager)
        for method in ('action_oauth_connect', 'action_oauth_disconnect'):
            with self.subTest(method=method), self.mock_api() as api, self.assertRaises(AccessError):
                getattr(account, method)()
            self.assertFalse(api.calls)
        for field in ('oauth_client_id', 'oauth_access_token', 'oauth_refresh_token', 'oauth_access_expires_at',
                      'oauth_refresh_expires_at', 'oauth_ids'):
            with self.subTest(field=field), self.assertRaises(AccessError):
                account.read([field])
        # managers see the state, not the secrets
        self.assertRecordValues(account, [{'oauth_state': 'connected', 'auth_method': 'oauth'}])
        self.assertTrue(account.oauth_connected_at)
        self.assertEqual(self.env['calmo.account'].with_user(self.manager).search([('oauth_state', '=', 'connected')]),
                         self.signed_in)
        with self.assertRaises(AccessError):
            account.write({'auth_method': 'token'})
        with self.assertRaises(AccessError):
            self.env['calmo.account.oauth'].with_user(self.manager).search([])
        with self.assertRaises(AccessError):
            self.env['calmo.account.connect.wizard'].with_user(self.manager).create({'account_id': self.signed_in.id})
        # the sign-in is used for the actions of every user, as the API token is
        server = self.env['calmo.server'].create({'account_id': self.signed_in.id, 'uuid': 'server-2', 'name': "Two"})
        with self.mock_api({('GET', 'servers/server-2'): {'data': self.server_data('server-2')}}) as api:
            server.with_user(self.operator).action_refresh()
        self.assertEqual(api.tokens, ['access-1'])

    def test_wizard_actions_check_the_group(self):
        api, wizard, action = self.start()
        for method in ('action_finish', 'action_restart', 'action_open_verification'):
            with self.subTest(method=method), self.mock_api() as api, self.assertRaises(AccessError):
                getattr(wizard.with_user(self.manager), method)()
            self.assertFalse(api.calls)

    def test_views(self):
        def arch(user, debug=False):
            with self.developer_mode(debug):
                views = self.env['calmo.account'].with_user(user).get_views([(False, 'form')])
            return views, etree.fromstring(views['views']['form']['arch'])
        views, form = arch(self.manager)
        self.assertNotIn('oauth_access_token', views['models']['calmo.account']['fields'])
        self.assertFalse(form.xpath('//button[@name="action_oauth_connect" or @name="action_oauth_disconnect"]'))
        self.assertTrue(form.xpath('//field[@name="oauth_state"]'))
        views, form = arch(self.admin)
        self.assertEqual(len(form.xpath('//button[@name="action_oauth_connect"]')), 3)
        # the expiry dates are technical: developer mode
        self.assertFalse(form.xpath('//field[@name="oauth_refresh_expires_at"]'))
        views, form = arch(self.admin, debug=True)
        self.assertTrue(form.xpath('//field[@name="oauth_refresh_expires_at"]'))
        views, form = arch(self.manager, debug=True)
        self.assertFalse(form.xpath('//field[@name="oauth_refresh_expires_at"]'))
        wizard_views = self.env['calmo.account.connect.wizard'].with_user(self.admin).get_views([(False, 'form')])
        self.assertIn('user_code_display', wizard_views['models']['calmo.account.connect.wizard']['fields'])


@tagged('post_install', '-at_install')
class TestCalmoClientRenewal(CalmoCommon):
    """The client's answer to a refused access token, without an account."""

    def test_renewal_callback(self):
        from odoo.addons.calmo_base.lib.client import CalmoClient
        renewals = []

        def renew(token, final=False):
            renewals.append((token, final))
            if final:
                raise CalmoApiError("reconnect")
            return 'fresh'

        client = CalmoClient('https://calmo.test', 'stale', renew_token=renew)
        with self.mock_api({TEAM: CalmoApiError("Unauthenticated.", status=401)}) as api, \
                self.assertRaisesRegex(CalmoApiError, "reconnect"):
            client.get('team')
        self.assertEqual(renewals, [('stale', False), ('fresh', True)])
        self.assertEqual(api.tokens, ['stale', 'fresh'])

        # other refusals are not renewed
        renewals.clear()
        with self.mock_api({TEAM: CalmoApiError("Forbidden.", status=403)}), self.assertRaises(CalmoApiError):
            client.get('team')
        self.assertFalse(renewals)

    def test_account_client_renews_only_signed_in_accounts(self):
        with patch.object(CalmoAccount, '_calmo_oauth_renew') as renew:
            self.assertIsNone(self.account._client().renew_token)
        self.assertFalse(renew.called)
