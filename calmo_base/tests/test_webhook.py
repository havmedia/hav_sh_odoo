import hashlib
import hmac
import json
from unittest.mock import patch

from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request as WerkzeugRequest

from odoo import http
from odoo.tests import tagged

from odoo.addons.calmo_base.controllers.main import MAX_BODY_SIZE, CalmoWebhook

from .common import CalmoCommon


class FakeRequest:
    """The part of ``odoo.http.request`` the webhook controller uses."""
    make_response = http.Request.make_response
    make_json_response = http.Request.make_json_response

    def __init__(self, env, httprequest):
        self.env = env
        self.httprequest = httprequest


@tagged('post_install', '-at_install')
class TestCalmoWebhook(CalmoCommon):

    # As the platform's model webhooks send it: a JSON list holding one event,
    # encoded by PHP's json_encode, which escapes slashes.
    BODY = (
        b'[{"event":"updated","module":"ServiceOdoo","triggered_at":"2026-12-08T10:00:00.000000Z",'
        b'"data":{"id":382,"uuid":"service-from-webhook","name":"Webhook \\/ Demo","type":"demo"}}]'
    )

    def sign(self, body, secret='webhook-secret'):
        return hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

    def post(self, key=None, body=BODY, headers=None):
        httprequest = WerkzeugRequest(EnvironBuilder(
            method='POST',
            path=f'/calmo/webhook/{key or self.account.webhook_key}',
            data=body,
            content_type='application/json',
            headers=headers if headers is not None else {'Signature': self.sign(body)},
        ).get_environ())
        public_env = self.env(user=self.env.ref('base.public_user'))
        with patch('odoo.addons.calmo_base.controllers.main.request', FakeRequest(public_env, httprequest)):
            return CalmoWebhook().calmo_webhook(key or self.account.webhook_key)

    def trigger_count(self):
        return self.env['ir.cron.trigger'].search_count([
            ('cron_id', '=', self.env.ref('calmo_base.ir_cron_calmo_sync_inventory').id),
        ])

    def test_signed_call_triggers_a_synchronization(self):
        triggers = self.trigger_count()
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.get_data()), {'status': 'ok'})
        self.assertEqual(self.trigger_count(), triggers + 1)
        # the content is a hint, never applied
        self.assertFalse(self.env['calmo.service'].with_context(active_test=False).search([
            ('uuid', '=', 'service-from-webhook'),
        ]))

    def test_signature_covers_the_raw_body(self):
        # Decoding and encoding the body again would change its bytes and
        # break the signature: it must be checked on what arrived.
        self.assertNotEqual(json.dumps(json.loads(self.BODY), separators=(',', ':')).encode(), self.BODY)
        self.assertEqual(self.post().status_code, 200)
        self.assertEqual(self.post(headers={'Signature': self.sign(self.BODY).upper()}).status_code, 200)

    def test_wrong_signature_is_refused(self):
        triggers = self.trigger_count()
        for headers in (
            {},
            {'Signature': ''},
            {'Signature': self.sign(self.BODY, secret='guessed')},
            {'Signature': self.sign(self.BODY + b' ')},
        ):
            with self.subTest(headers=headers):
                self.assertEqual(self.post(headers=headers).status_code, 403)
        self.assertEqual(self.trigger_count(), triggers)

    def test_account_without_secret_refuses_everything(self):
        self.account.webhook_secret = False
        self.assertEqual(self.post(headers={'Signature': self.sign(self.BODY, secret='')}).status_code, 403)

    def test_unknown_key(self):
        self.assertEqual(self.post(key='not-a-key').status_code, 404)
        self.account.active = False
        self.assertEqual(self.post().status_code, 404)

    def test_body_too_large(self):
        body = b'[' + b' ' * MAX_BODY_SIZE + b']'
        self.assertEqual(self.post(body=body).status_code, 413)
