import threading
import time
from contextlib import contextmanager
from datetime import timedelta
from unittest.mock import patch

import psycopg2.errors

from odoo import SUPERUSER_ID, api, fields
from odoo.modules.registry import DummyRLock, Registry
from odoo.tests import BaseCase, get_db_name, tagged
from odoo.tools import mute_logger

from odoo.addons.calmo_base.lib.client import CalmoApiError, CalmoClient, CalmoOAuthClient, CalmoOAuthError

ACCOUNT_MODULE = 'odoo.addons.calmo_base.models.calmo_account'


@tagged('post_install', '-at_install')
class TestCalmoOAuthTransactions(BaseCase):
    """The renewal of the sign-in with real, committed transactions.

    The calmo.cloud token endpoint rotates the refresh token, so what
    matters is what reaches the database: these tests use cursors of their
    own as Odoo's ``TestIrSequence*`` tests do, and delete the account they
    commit when they end.
    """

    def setUp(self):
        super().setUp()
        self.registry = Registry(get_db_name())
        with self.environment() as env:
            account = env['calmo.account'].create({
                'name': "Calmo Transactions Test", 'api_url': 'https://calmo.test',
            })
            account.oauth_ids.write({
                'client_id': 'client-1',
                'access_token': 'access-1',
                'refresh_token': 'refresh-1',
                'access_expires_at': fields.Datetime.now() - timedelta(minutes=1),
                'refresh_expires_at': fields.Datetime.now() + timedelta(days=80),
                'state': 'connected',
            })
            self.account_id = account.id
        self.addCleanup(self.delete_account)
        self.refreshes = []
        patcher = patch.object(CalmoOAuthClient, 'refresh', autospec=True, side_effect=self.refresh)
        self.refresh_mock = patcher.start()
        self.addCleanup(patcher.stop)

    @contextmanager
    def environment(self):
        """A new transaction, committed when the ``with`` block ends."""
        with self.registry.cursor() as cr:
            yield api.Environment(cr, SUPERUSER_ID, {})

    def delete_account(self):
        with self.environment() as env:
            env['calmo.account'].browse(self.account_id).unlink()

    def refresh(self, client, client_id, refresh_token):
        """calmo.cloud's token endpoint: each refresh token works once."""
        self.refreshes.append(refresh_token)
        number = len(self.refreshes) + 1
        return {'token_type': 'Bearer', 'expires_in': 3600,
                'access_token': f'access-{number}', 'refresh_token': f'refresh-{number}'}

    def stored(self, columns="access_token, refresh_token, state"):
        with self.environment() as env:
            env.cr.execute(
                f"SELECT {columns} FROM calmo_account_oauth WHERE account_id = %s",  # noqa: S608 - test constant
                [self.account_id],
            )
            return env.cr.fetchone()

    def notifications(self):
        """The committed notifications that the sign-in stopped working."""
        with self.environment() as env:
            return env['mail.message'].search_count([
                ('model', '=', 'calmo.account'), ('res_id', '=', self.account_id),
                ('body', 'ilike', 'stopped working'),
            ])

    @contextmanager
    def threads(self):
        """The test runner holds the registry lock, which an environment on
        a new cursor takes: threads get a dummy one, as the threads of Odoo's
        HTTP tests do (Registry.enter_test_mode)."""
        with patch.object(Registry, '_lock', DummyRLock()):
            yield

    def test_rollback_of_the_caller_keeps_the_new_tokens(self):
        with self.environment() as env:
            account = env['calmo.account'].browse(self.account_id)
            self.assertEqual(account._calmo_access_token(), 'access-2')
            account.write({'name': "Renamed"})
            env.flush_all()
            # e.g. the call made with the token failed
            env.cr.rollback()
        self.assertEqual(self.stored(), ('access-2', 'refresh-2', 'connected'))
        self.assertEqual(self.refreshes, ['refresh-1'])
        with self.environment() as env:
            account = env['calmo.account'].browse(self.account_id)
            self.assertEqual(account.name, "Calmo Transactions Test")
            # the next transaction uses the stored token without renewing
            self.assertEqual(account._calmo_access_token(), 'access-2')
        self.assertEqual(self.refreshes, ['refresh-1'])

    def test_caller_writes_its_account_after_a_renewal(self):
        # The caller read the account before the renewal committed: under
        # repeatable read it could not write a row changed meanwhile, so the
        # renewal writes the sign-in, never the account.
        with self.environment() as env:
            account = env['calmo.account'].browse(self.account_id)
            self.assertEqual(account.name, "Calmo Transactions Test")
            self.assertEqual(account._calmo_access_token(), 'access-2')
            account._calmo_record_sync([])
            self.assertEqual(account._calmo_access_token(), 'access-2')
        with self.environment() as env:
            self.assertTrue(env['calmo.account'].browse(self.account_id).last_sync_at)
        self.assertEqual(self.stored(), ('access-2', 'refresh-2', 'connected'))

    def test_concurrent_renewals_renew_once(self):
        first_renewing = threading.Event()
        release_first = threading.Event()
        refresh = self.refresh

        def slow_refresh(client, client_id, refresh_token):
            first_renewing.set()
            # holds the lock until the second worker waits for it
            release_first.wait(20)
            return refresh(client, client_id, refresh_token)

        results = {}

        def worker(name):
            try:
                with self.environment() as env:
                    account = env['calmo.account'].browse(self.account_id)
                    account.name  # the transaction's snapshot predates the renewal
                    results[name] = account._calmo_access_token()
                    if name == 'second':
                        # it waited for the renewal, and still writes its account
                        account._calmo_record_sync([])
            except Exception as error:  # noqa: BLE001 - reported by the assertions below
                results[name] = error

        self.refresh_mock.side_effect = slow_refresh
        with self.threads():
            first = threading.Thread(target=worker, args=('first',))
            first.start()
            self.assertTrue(first_renewing.wait(20), results)
            second = threading.Thread(target=worker, args=('second',))
            second.start()
            waiting = self.wait_for_lock_waiter()
            release_first.set()
            first.join(30)
            second.join(30)
        self.assertTrue(waiting, "the second worker should have waited for the lock")

        self.assertEqual(results, {'first': 'access-2', 'second': 'access-2'})
        self.assertEqual(self.refreshes, ['refresh-1'])
        self.assertEqual(self.stored(), ('access-2', 'refresh-2', 'connected'))

    def wait_for_lock_waiter(self, count=1):
        for _attempt in range(200):
            with self.environment() as env:
                env.cr.execute("""
                    SELECT count(*) FROM pg_stat_activity
                     WHERE datname = current_database() AND wait_event_type = 'Lock'
                """)
                if env.cr.fetchone()[0] >= count:
                    return True
            time.sleep(0.05)
        return False

    def test_waiting_workers_start_over_until_they_have_the_lock(self):
        # Under repeatable read, a worker that waited for the lock fails when
        # the holder changed the sign-in, and starts over. With two waiting,
        # the one that starts over second waits for the first, which changes
        # the sign-in too: it has to start over again.
        holding = threading.Event()
        release = threading.Event()
        Oauth = self.registry['calmo.account.oauth']
        write = Oauth.write

        def slow_write(records, vals):
            if vals.get('client_id') == 'holder':
                holding.set()
                release.wait(20)
            else:
                # keeps the lock while the other waiter waits for it
                time.sleep(0.5)
            return write(records, vals)

        results = {}

        def worker(name):
            try:
                with self.environment() as env:
                    env['calmo.account'].browse(self.account_id)._calmo_oauth_save({'client_id': name})
                results[name] = 'saved'
            except Exception as error:  # noqa: BLE001 - reported by the assertions below
                results[name] = error

        with self.threads(), patch.object(Oauth, 'write', slow_write):
            holder = threading.Thread(target=worker, args=('holder',))
            holder.start()
            self.assertTrue(holding.wait(20))
            waiters = [threading.Thread(target=worker, args=(name,)) for name in ('waiter-1', 'waiter-2')]
            for waiter in waiters:
                waiter.start()
            waiting = self.wait_for_lock_waiter(count=2)
            release.set()
            for thread in [holder, *waiters]:
                thread.join(30)
        self.assertTrue(waiting, "both workers should have waited for the lock")
        self.assertEqual(results, {'holder': 'saved', 'waiter-1': 'saved', 'waiter-2': 'saved'})
        self.assertIn(self.stored("client_id")[0], ('waiter-1', 'waiter-2'))

    # ------------------------------------------------------------------
    # A sign-in that stopped working
    # ------------------------------------------------------------------

    @mute_logger(ACCOUNT_MODULE)
    def test_rollback_of_the_caller_keeps_the_expiry(self):
        # e.g. Synchronize Now shows the refusal, which rolls back its request
        self.refresh_mock.side_effect = CalmoOAuthError(
            "The refresh token is invalid.", error='invalid_grant', status=400,
        )
        with self.environment() as env:
            account = env['calmo.account'].browse(self.account_id)
            with self.assertRaisesRegex(CalmoApiError, "Reconnect"):
                account._calmo_access_token()
            env.cr.rollback()
        self.assertEqual(self.stored(), (None, None, 'expired'))
        self.assertEqual(self.notifications(), 1)
        # the next transactions do not ask calmo.cloud again
        with self.environment() as env, self.assertRaisesRegex(CalmoApiError, "Reconnect"):
            env['calmo.account'].browse(self.account_id)._calmo_access_token()
        self.assertEqual(self.refreshes, [])
        self.assertEqual(self.refresh_mock.call_count, 1)

    @mute_logger(ACCOUNT_MODULE)
    def test_rollback_of_the_caller_keeps_the_expiry_of_a_refused_new_token(self):
        with self.environment() as env:
            account = env['calmo.account'].browse(self.account_id)
            with self.assertRaisesRegex(CalmoApiError, "Reconnect"):
                account._calmo_oauth_renew('access-1', final=True)
            env.cr.rollback()
        self.assertEqual(self.stored(), (None, None, 'expired'))
        self.assertEqual(self.notifications(), 1)

    # ------------------------------------------------------------------
    # The sign-in written in the transaction that uses it
    # ------------------------------------------------------------------

    def test_address_change_and_sign_in_in_one_transaction(self):
        # e.g. a server action that moves the account and connects it
        with patch(f'{ACCOUNT_MODULE}.OAUTH_LOCK_TIMEOUT', '2s'), self.environment() as env:
            account = env['calmo.account'].browse(self.account_id)
            account.write({'api_url': 'https://calmo2.test'})
            env.flush_all()
            account._calmo_oauth_save({'client_id': 'client-2'})
            account.write({'name': "Moved"})
        self.assertEqual(self.stored("client_id, access_token, refresh_token, state"),
                         ('client-2', None, None, 'disconnected'))
        with self.environment() as env:
            self.assertEqual(env['calmo.account'].browse(self.account_id).api_url, 'https://calmo2.test')

    def test_lock_held_by_the_caller_fails_instead_of_waiting_forever(self):
        with patch(f'{ACCOUNT_MODULE}.OAUTH_LOCK_TIMEOUT', '1s'), self.environment() as env:
            env.cr.execute("SELECT id FROM calmo_account_oauth WHERE account_id = %s FOR UPDATE", [self.account_id])
            with self.assertRaisesRegex(CalmoApiError, "Try again"):
                env['calmo.account'].browse(self.account_id)._calmo_access_token()
        self.assertEqual(self.stored(), ('access-1', 'refresh-1', 'connected'))
        self.assertEqual(self.refreshes, [])

    # ------------------------------------------------------------------
    # Finishing a sign-in
    # ------------------------------------------------------------------

    @mute_logger('odoo.sql_db')
    def test_finish_run_again_after_a_rollback_completes_the_sign_in(self):
        # Odoo runs a request again when it failed on a concurrent update,
        # here the synchronization writing the account. The device code was
        # exchanged by the first run, whose tokens are committed: calmo.cloud
        # refuses it the second time.
        now = fields.Datetime.now()
        with self.environment() as env:
            account = env['calmo.account'].browse(self.account_id)
            account.write({'auth_method': 'token', 'api_token': 'legacy-token', 'last_sync_error': "Old error"})
            account.oauth_ids.write({'state': 'pending', 'access_token': False, 'refresh_token': False})
            wizard_id = env['calmo.account.connect.wizard'].create({
                'account_id': account.id, 'client_id': 'client-1', 'device_code': 'device-1', 'user_code': 'BCDFGHJK',
                'verification_uri': 'https://calmo.test/oauth/device', 'requested_at': now,
                'expires_at': now + timedelta(minutes=10),
            }).id
        polls = []

        def poll(client, client_id, device_code):
            polls.append((client_id, device_code))
            if len(polls) > 1:
                raise CalmoOAuthError("Device code has been revoked", error='invalid_request', status=400)
            with self.environment() as env:
                env['calmo.account'].browse(self.account_id)._calmo_record_sync([])
            return {'token_type': 'Bearer', 'expires_in': 3600,
                    'access_token': 'access-7', 'refresh_token': 'refresh-7'}

        def request(client, method, path, params=None, json=None):
            self.assertEqual((method, path, client.token), ('GET', 'team', 'access-7'))
            return {'data': {'uuid': 'team-1', 'name': "HAV", 'plan': 'agency'}, 'token': {'scopes': ['services:read']}}

        with patch.object(CalmoOAuthClient, 'poll', autospec=True, side_effect=poll), \
                patch.object(CalmoClient, '_request', autospec=True, side_effect=request), \
                self.environment() as env:
            wizard = env['calmo.account.connect.wizard'].browse(wizard_id)
            with self.assertRaises(psycopg2.errors.SerializationFailure):
                wizard.action_finish()
                env.flush_all()
            env.cr.rollback()
            action = wizard.action_finish()

        self.assertEqual(polls, [('client-1', 'device-1'), ('client-1', 'device-1')])
        self.assertEqual(action['params']['type'], 'success')
        self.assertEqual(action['params']['next'], {'type': 'ir.actions.act_window_close'})
        self.assertEqual(self.stored("client_id, access_token, refresh_token, state"),
                         ('client-1', 'access-7', 'refresh-7', 'connected'))
        with self.environment() as env:
            account = env['calmo.account'].browse(self.account_id)
            self.assertRecordValues(account, [{
                'auth_method': 'oauth', 'last_sync_error': False, 'team_uuid': 'team-1',
                'oauth_connected_scopes': 'services:read',
            }])
            self.assertFalse(env['calmo.account.connect.wizard'].browse(wizard_id).device_code)
            self.assertEqual(len(account.message_ids.filtered(lambda message: "Connected to" in message.body)), 1)
