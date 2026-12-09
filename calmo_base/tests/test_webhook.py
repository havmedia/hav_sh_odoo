import base64
import hashlib
import hmac
import json
import time
from unittest.mock import patch

from werkzeug.test import EnvironBuilder
from werkzeug.wrappers import Request as WerkzeugRequest

from odoo import http
from odoo.tests import tagged

from odoo.addons.calmo_base.controllers.main import MAX_BODY_SIZE, CalmoWebhook
from odoo.addons.calmo_base.lib import webhook_signature

from .common import CalmoCommon


# secrets as calmo.cloud generates them: whsec_ and base64 of 32 random bytes
SECRET = 'whsec_' + base64.b64encode(bytes(range(32))).decode()
OLD_SECRET = 'whsec_' + base64.b64encode(bytes(range(100, 132))).decode()


def standard_signature(secret, webhook_id, timestamp, body):
    """``webhook-signature`` as the Standard Webhooks specification defines
    it: the key is the base64-decoded part after ``whsec_``."""
    key = base64.b64decode(secret.removeprefix('whsec_'))
    digest = hmac.new(key, f'{webhook_id}.{timestamp}.'.encode() + body, hashlib.sha256).digest()
    return 'v1,' + base64.b64encode(digest).decode()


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

    # ------------------------------------------------------------------
    # Standard Webhooks (webhooks Odoo registered)
    # ------------------------------------------------------------------

    def register(self, secret=SECRET, source='ServiceOdoo'):
        return self.env['calmo.account.webhook'].create({
            'account_id': self.account.id, 'source': source, 'uuid': f'webhook-{source}', 'secret': secret,
            'url': self.account.webhook_url,
        })

    def standard_headers(self, body=BODY, secrets=(SECRET,), webhook_id='5b0f3f0e-1d7c-4b8e-9c1a-2f0e8d7c6b5a',
                         timestamp=None):
        timestamp = str(int(time.time()) if timestamp is None else timestamp)
        return {
            'webhook-id': webhook_id,
            'webhook-timestamp': timestamp,
            'webhook-signature': ' '.join(
                standard_signature(secret, webhook_id, timestamp, body) for secret in secrets
            ),
        }

    def test_standard_webhooks_signature_triggers_a_synchronization(self):
        # a registered webhook needs no secret entered by hand
        self.account.webhook_secret = False
        self.register()
        self.register(secret=OLD_SECRET, source='Server')
        triggers = self.trigger_count()
        for secret in (SECRET, OLD_SECRET):
            with self.subTest(secret=secret):
                response = self.post(headers=self.standard_headers(secrets=(secret,)))
                self.assertEqual(response.status_code, 200)
        self.assertEqual(self.trigger_count(), triggers + 2)

    def test_reference_vector_of_the_specification(self):
        # the test vector of the Standard Webhooks libraries
        self.assertTrue(webhook_signature.verify(
            ['whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw'], b'{"test": 2432232314}',
            'msg_p5jXN8AQM9LWM0D4loKWxJek', '1614265330', 'v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE=',
            now=1614265330,
        ))

    def test_rotation_carries_two_signatures(self):
        """During a rotation's grace period calmo.cloud signs with the new and
        the old secret; either may be the one Odoo holds."""
        self.account.webhook_secret = False
        registration = self.register()
        for order in ((OLD_SECRET, SECRET), (SECRET, OLD_SECRET)):
            with self.subTest(order=order):
                self.assertEqual(self.post(headers=self.standard_headers(secrets=order)).status_code, 200)
        registration.secret = OLD_SECRET
        self.assertEqual(self.post(headers=self.standard_headers(secrets=(SECRET, OLD_SECRET))).status_code, 200)
        # after the grace period only the new secret signs
        self.assertEqual(self.post(headers=self.standard_headers(secrets=(SECRET,))).status_code, 403)

    def test_timestamp_must_be_within_five_minutes(self):
        self.account.webhook_secret = False
        self.register()
        now = int(time.time())
        for timestamp, status in ((now - 290, 200), (now + 290, 200), (now - 310, 403), (now + 310, 403),
                                  (now - 86400, 403)):
            with self.subTest(offset=timestamp - now):
                self.assertEqual(self.post(headers=self.standard_headers(timestamp=timestamp)).status_code, status)

    def test_tampered_request_is_refused(self):
        self.account.webhook_secret = False
        self.register()
        headers = self.standard_headers()
        self.assertEqual(self.post(body=self.BODY.replace(b'updated', b'deleted'), headers=headers).status_code, 403)
        self.assertEqual(self.post(headers={**headers, 'webhook-id': 'another-event'}).status_code, 403)
        later = str(int(headers['webhook-timestamp']) + 1)
        self.assertEqual(self.post(headers={**headers, 'webhook-timestamp': later}).status_code, 403)
        self.assertEqual(self.post(headers=self.standard_headers(secrets=(OLD_SECRET,))).status_code, 403)

    def test_missing_or_malformed_headers_are_refused(self):
        self.account.webhook_secret = False
        self.register()
        headers = self.standard_headers()
        signature = headers['webhook-signature'].removeprefix('v1,')
        triggers = self.trigger_count()
        for name in ('webhook-id', 'webhook-timestamp', 'webhook-signature'):
            with self.subTest(missing=name):
                self.assertEqual(self.post(headers={k: v for k, v in headers.items() if k != name}).status_code, 403)
        for name, value in (
            ('webhook-signature', ''),
            ('webhook-signature', 'v1,'),
            ('webhook-signature', signature),
            ('webhook-signature', f'v2,{signature}'),
            ('webhook-signature', f'v1 {signature}'),
            ('webhook-timestamp', ''),
            ('webhook-timestamp', 'yesterday'),
            ('webhook-timestamp', f"{headers['webhook-timestamp']}.0"),
            ('webhook-timestamp', f"-{headers['webhook-timestamp']}"),
            # longer than Python converts to an integer (4300 digits)
            ('webhook-timestamp', '9' * 5000),
        ):
            with self.subTest(header=name, value=value):
                self.assertEqual(self.post(headers={**headers, name: value}).status_code, 403)
        self.assertEqual(self.trigger_count(), triggers)

    def test_registered_webhook_needs_the_standard_signature(self):
        """``Signature`` (hex HMAC-SHA256 of the body, keyed with the secret
        as is, ``whsec_`` included) is accepted for the secret entered by hand
        only: it covers no timestamp."""
        self.account.webhook_secret = 'another-secret'
        self.register()
        self.assertEqual(self.post(headers={'Signature': self.sign(self.BODY, secret=SECRET)}).status_code, 403)
        # a webhook set up by hand in the panel gets a whsec_ secret as well
        self.account.webhook_secret = OLD_SECRET
        self.assertEqual(self.post(headers={'Signature': self.sign(self.BODY, secret=OLD_SECRET)}).status_code, 200)

    def test_secret_key(self):
        self.assertEqual(webhook_signature.secret_key(SECRET), bytes(range(32)))
        # like calmo.cloud: a secret without prefix, or whose rest is not base64, is the key itself
        self.assertEqual(webhook_signature.secret_key('webhook-secret'), b'webhook-secret')
        self.assertEqual(webhook_signature.secret_key('whsec_not base64!'), b'whsec_not base64!')

    def test_archived_account_refuses_registered_webhooks(self):
        self.register()
        # as an archived account that could not remove its webhooks on calmo.cloud
        self.env.flush_all()
        self.env.cr.execute("UPDATE calmo_account SET active = false WHERE id = %s", [self.account.id])
        self.account.invalidate_recordset(['active'])
        self.assertEqual(self.post(headers=self.standard_headers()).status_code, 404)
