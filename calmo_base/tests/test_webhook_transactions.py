from contextlib import contextmanager
from unittest.mock import patch

import psycopg2.errors

from odoo import SUPERUSER_ID, api
from odoo.exceptions import UserError
from odoo.modules.registry import Registry
from odoo.tests import BaseCase, get_db_name, tagged

from odoo.addons.calmo_base.lib.client import CalmoClient

from .common import FakeApi, page

ACCOUNT_CLASS = 'odoo.addons.calmo_base.models.calmo_account.CalmoAccount'


@tagged('post_install', '-at_install')
class TestCalmoWebhookTransactions(BaseCase):
    """Two registrations of the same account at once, with real, committed
    transactions (see ``test_oauth_transactions``): the second never creates
    webhooks a second time."""

    def setUp(self):
        super().setUp()
        self.registry = Registry(get_db_name())
        with self.environment() as env:
            account = env['calmo.account'].create({
                'name': "Calmo Webhook Transactions Test", 'api_url': 'https://calmo.test',
                'auth_method': 'token', 'api_token': 'secret-token',
            })
            self.account_id = account.id
        self.addCleanup(self.delete_account)
        # this test database has no public address
        patcher = patch(f'{ACCOUNT_CLASS}._calmo_is_public_url', return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.platform = {}

    @contextmanager
    def environment(self):
        """A new transaction, committed when the ``with`` block ends."""
        with self.registry.cursor() as cr:
            yield api.Environment(cr, SUPERUSER_ID, {})

    def delete_account(self):
        with self.environment() as env:
            env['calmo.account.webhook'].search([('account_id', '=', self.account_id)]).unlink()
            env['calmo.account'].browse(self.account_id).unlink()

    def create_webhook(self, params=None, json=None):
        uuid = f"wh-{json['source']}"
        self.platform[uuid] = {'uuid': uuid, 'source': json['source'], 'url': json['url']}
        return {'data': dict(self.platform[uuid], secret=f'whsec_{uuid}')}

    @contextmanager
    def mock_api(self):
        fake = FakeApi({
            ('GET', 'webhooks'): lambda params, json: page([
                webhook for webhook in self.platform.values() if webhook['source'] == params['source']
            ]),
            ('POST', 'webhooks'): self.create_webhook,
            ('GET', 'webhooks/wh-ServiceOdoo'): lambda params, json: {'data': self.platform['wh-ServiceOdoo']},
            ('GET', 'webhooks/wh-Server'): lambda params, json: {'data': self.platform['wh-Server']},
        })
        with patch.object(CalmoClient, '_request', autospec=True, side_effect=fake):
            yield fake

    def test_registration_waits_for_no_one(self):
        """A registration of an account that another transaction holds is
        refused before anything is sent."""
        with self.environment() as env:
            env.cr.execute("SELECT id FROM calmo_account WHERE id = %s FOR UPDATE", [self.account_id])
            with self.environment() as other, self.mock_api() as fake:
                with self.assertRaisesRegex(UserError, "being processed"):
                    other['calmo.account'].browse(self.account_id)._calmo_register_webhooks()
            self.assertFalse(fake.calls)

    def test_concurrent_registration_is_run_again_and_finds_the_webhooks(self):
        with self.environment() as late:
            account = late['calmo.account'].browse(self.account_id)
            account.name  # the transaction's snapshot predates the other registration
            with self.environment() as first, self.mock_api() as fake:
                first['calmo.account'].browse(self.account_id)._calmo_register_webhooks()
            self.assertEqual(len(fake.called('POST', 'webhooks')), 2)
            # it does not see the webhooks just registered, and must not register them again
            with self.mock_api() as fake, self.assertRaises(psycopg2.errors.SerializationFailure):
                account._calmo_register_webhooks()
            self.assertFalse(fake.calls)
            late.cr.rollback()
        # Odoo runs a request that failed so again: it then keeps the webhooks
        with self.environment() as again, self.mock_api() as fake:
            account = again['calmo.account'].browse(self.account_id)
            account._calmo_register_webhooks()
            self.assertEqual(account.instant_updates, 'on')
        self.assertFalse(fake.called('POST', 'webhooks'))
        self.assertEqual(len(fake.calls), 2)
