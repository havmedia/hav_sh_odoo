import json
from types import SimpleNamespace
from unittest.mock import patch

import requests
from urllib3.exceptions import MaxRetryError, NewConnectionError, ProtocolError

from odoo.tests import BaseCase, tagged

from odoo.addons.calmo_base.lib.client import (
    DEVICE_GRANT, CalmoApiError, CalmoClient, CalmoOAuthClient, CalmoOAuthError,
)


def response(status, body=None, content=None):
    answer = requests.Response()
    answer.status_code = status
    answer._content = content if content is not None else json.dumps(body).encode()
    return answer


@tagged('post_install', '-at_install')
class TestCalmoClient(BaseCase):

    def setUp(self):
        super().setUp()
        self.client = CalmoClient('https://calmo.test/', 'secret-token')
        patcher = patch('odoo.addons.calmo_base.lib.client.requests.request')
        self.request = patcher.start()
        self.addCleanup(patcher.stop)

    def test_request_is_authenticated_and_bounded(self):
        self.request.return_value = response(200, {'data': {'uuid': 'team-1'}})

        body = self.client.get('team', params={'x': 1})

        self.assertEqual(body, {'data': {'uuid': 'team-1'}})
        args, kwargs = self.request.call_args
        self.assertEqual(args, ('GET', 'https://calmo.test/api/team'))
        self.assertEqual(kwargs['headers'], {
            'Authorization': 'Bearer secret-token',
            'Accept': 'application/json',
        })
        self.assertEqual(kwargs['params'], {'x': 1})
        self.assertEqual(kwargs['timeout'], (10, 60))
        self.assertTrue(kwargs['verify'])
        self.assertFalse(kwargs['allow_redirects'])

    def test_verbs(self):
        self.request.return_value = response(200, {})
        self.client.post('service-odoo', json={'name': "Demo"})
        self.assertEqual(self.request.call_args.args[0], 'POST')
        self.assertEqual(self.request.call_args.kwargs['json'], {'name': "Demo"})
        self.client.patch('service-odoo/u', json={'name': "Other"})
        self.assertEqual(self.request.call_args.args, ('PATCH', 'https://calmo.test/api/service-odoo/u'))
        self.client.delete('service-odoo/u')
        self.assertEqual(self.request.call_args.args[0], 'DELETE')

    def test_tls_verification_can_be_disabled(self):
        self.request.return_value = response(200, {})
        CalmoClient('https://calmo.test', 'secret-token', verify=False).get('team')
        self.assertFalse(self.request.call_args.kwargs['verify'])

    def test_empty_success_body(self):
        self.request.return_value = response(204, content=b'')
        self.assertEqual(self.client.delete('service-odoo/u'), {})

    def test_validation_error_carries_message_and_errors(self):
        self.request.return_value = response(422, {
            'message': "The name field is required. (and 1 more error)",
            'errors': {
                'name': ["The name field is required."],
                'version': ["The selected version is invalid."],
            },
        })

        with self.assertRaises(CalmoApiError) as caught:
            self.client.post('service-odoo', json={})

        error = caught.exception
        self.assertEqual(error.status, 422)
        self.assertEqual(error.message, "The name field is required. (and 1 more error)")
        self.assertEqual(error.errors['version'], ["The selected version is invalid."])
        self.assertFalse(error.not_found)
        self.assertFalse(error.unknown_outcome)
        self.assertEqual(
            str(error),
            "The name field is required. (and 1 more error)\nThe selected version is invalid.",
        )

    def test_not_found(self):
        self.request.return_value = response(404, {'message': "No query results for model."})
        with self.assertRaises(CalmoApiError) as caught:
            self.client.get('service-odoo/gone')
        self.assertTrue(caught.exception.not_found)

    def test_conflict(self):
        self.request.return_value = response(409, {'message': "An action is already in progress on this service."})
        with self.assertRaises(CalmoApiError) as caught:
            self.client.post('service-odoo/u/start')
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(str(caught.exception), "An action is already in progress on this service.")

    def test_server_error_without_json_has_unknown_outcome(self):
        self.request.return_value = response(502, content=b'<html>Bad Gateway</html>')
        with self.assertRaises(CalmoApiError) as caught:
            self.client.post('provisioning-templates/t/provision', json={})
        self.assertEqual(caught.exception.status, 502)
        self.assertTrue(caught.exception.unknown_outcome)
        self.assertIn('502', str(caught.exception))

    def test_unreadable_success_has_unknown_outcome(self):
        self.request.return_value = response(200, content=b'<html>login</html>')
        with self.assertRaises(CalmoApiError) as caught:
            self.client.post('service-odoo', json={})
        self.assertTrue(caught.exception.unknown_outcome)

    def test_own_messages_are_translated_with_the_given_environment(self):
        env = SimpleNamespace(_=lambda source, *args: f"[{source % args}]")
        client = CalmoClient('https://calmo.test', 'secret-token', env=env)
        self.request.return_value = response(500, content=b'')
        with self.assertRaises(CalmoApiError) as caught:
            client.get('team')
        self.assertEqual(str(caught.exception), "[The platform answered with an error (HTTP 500).]")

    def test_redirect_is_an_error(self):
        self.request.return_value = response(302, content=b'')
        with self.assertRaises(CalmoApiError) as caught:
            self.client.post('service-odoo', json={})
        self.assertEqual(caught.exception.status, 302)
        self.assertFalse(caught.exception.unknown_outcome)

    def test_lost_answer_has_unknown_outcome(self):
        self.request.side_effect = requests.exceptions.ReadTimeout("secret-token must not leak")
        with self.assertRaises(CalmoApiError) as caught, self.assertLogs('odoo.addons.calmo_base.lib.client') as logs:
            self.client.post('provisioning-templates/t/provision', json={})
        self.assertTrue(caught.exception.unknown_outcome)
        self.assertIsNone(caught.exception.status)
        self.assertNotIn('secret-token', str(caught.exception))
        self.assertNotIn('secret-token', ''.join(logs.output))

    def test_failed_connection_has_known_outcome(self):
        self.request.side_effect = requests.exceptions.ConnectTimeout()
        with self.assertRaises(CalmoApiError) as caught, self.assertLogs('odoo.addons.calmo_base.lib.client'):
            self.client.post('provisioning-templates/t/provision', json={})
        self.assertFalse(caught.exception.unknown_outcome)

    def test_refused_connection_was_not_sent(self):
        # what requests raises for "connection refused" and for an unknown host
        refused = MaxRetryError(None, '/api/x', reason=NewConnectionError(None, "[Errno 111] Connection refused"))
        self.request.side_effect = requests.exceptions.ConnectionError(refused)
        with self.assertRaises(CalmoApiError) as caught, self.assertLogs('odoo.addons.calmo_base.lib.client'):
            self.client.post('provisioning-templates/t/provision', json={})
        self.assertFalse(caught.exception.unknown_outcome)
        self.assertEqual(str(caught.exception), "The platform could not be reached.")

    def test_connection_lost_after_sending_has_unknown_outcome(self):
        lost = ProtocolError('Connection aborted.', ConnectionResetError(104, 'Connection reset by peer'))
        self.request.side_effect = requests.exceptions.ConnectionError(lost)
        with self.assertRaises(CalmoApiError) as caught, self.assertLogs('odoo.addons.calmo_base.lib.client'):
            self.client.post('provisioning-templates/t/provision', json={})
        self.assertTrue(caught.exception.unknown_outcome)

    def test_unavailable_platform_did_not_act(self):
        self.request.return_value = response(503, {'message': "Service Unavailable"})
        with self.assertRaises(CalmoApiError) as caught:
            self.client.post('service-odoo', json={})
        self.assertEqual(caught.exception.status, 503)
        self.assertFalse(caught.exception.unknown_outcome)

    def test_paginate_follows_meta(self):
        pages = {
            1: {'data': [{'uuid': 'a'}, {'uuid': 'b'}], 'meta': {'current_page': 1, 'last_page': 3}},
            2: {'data': [{'uuid': 'c'}], 'meta': {'current_page': 2, 'last_page': 3}},
            3: {'data': [{'uuid': 'd'}], 'meta': {'current_page': 3, 'last_page': 3}},
        }
        self.request.side_effect = lambda method, url, **kwargs: response(200, pages[kwargs['params']['page']])

        items = list(self.client.paginate('service-odoo', {'per_page': 100}))

        self.assertEqual([item['uuid'] for item in items], ['a', 'b', 'c', 'd'])
        self.assertEqual(
            [call.kwargs['params'] for call in self.request.call_args_list],
            [{'per_page': 100, 'page': 1}, {'per_page': 100, 'page': 2}, {'per_page': 100, 'page': 3}],
        )

    def test_paginate_follows_next_link(self):
        pages = {
            1: {'data': [{'uuid': 'a'}], 'links': {'next': 'https://calmo.test/api/servers?page=2'}},
            2: {'data': [{'uuid': 'b'}], 'links': {'next': None}},
        }
        self.request.side_effect = lambda method, url, **kwargs: response(200, pages[kwargs['params']['page']])
        self.assertEqual([item['uuid'] for item in self.client.paginate('servers')], ['a', 'b'])

    def test_paginate_plain_list(self):
        self.request.return_value = response(200, {'data': [{'uuid': 'a'}]})
        self.assertEqual(list(self.client.paginate('servers')), [{'uuid': 'a'}])
        self.assertEqual(self.request.call_count, 1)

    def test_pages_can_be_left_early(self):
        self.request.side_effect = lambda method, url, **kwargs: response(200, {
            'data': [{'uuid': f"item-{kwargs['params']['page']}"}],
            'meta': {'current_page': kwargs['params']['page'], 'last_page': 5},
        })
        pages = self.client.pages('provisionings')
        self.assertEqual(next(pages), [{'uuid': 'item-1'}])
        self.assertEqual(next(pages), [{'uuid': 'item-2'}])
        pages.close()
        self.assertEqual(self.request.call_count, 2)

    def test_paginate_stops_on_empty_page(self):
        self.request.return_value = response(200, {'data': [], 'meta': {'current_page': 1, 'last_page': 9}})
        self.assertEqual(list(self.client.paginate('servers')), [])
        self.assertEqual(self.request.call_count, 1)


@tagged('post_install', '-at_install')
class TestCalmoOAuthClient(BaseCase):

    def setUp(self):
        super().setUp()
        self.client = CalmoOAuthClient('https://calmo.test/')
        patcher = patch('odoo.addons.calmo_base.lib.client.requests.request')
        self.request = patcher.start()
        self.addCleanup(patcher.stop)

    def test_endpoints_are_at_the_root_of_the_platform(self):
        self.request.return_value = response(201, {'client_id': '9f1c', 'client_name': "Odoo"})
        self.assertEqual(self.client.register("Odoo HAV (erp.example.com)"), '9f1c')
        args, kwargs = self.request.call_args
        self.assertEqual(args, ('POST', 'https://calmo.test/oauth/register'))
        self.assertEqual(kwargs['json'], {
            'client_name': "Odoo HAV (erp.example.com)",
            'grant_types': ['urn:ietf:params:oauth:grant-type:device_code', 'refresh_token'],
        })
        self.assertEqual(kwargs['headers'], {'Accept': 'application/json'})
        self.assertEqual(kwargs['timeout'], (10, 30))
        self.assertFalse(kwargs['allow_redirects'])

        self.request.return_value = response(200, {'device_code': 'd', 'user_code': 'BCDFGHJK'})
        self.client.device_code('9f1c', ['services:read', 'servers:read'])
        args, kwargs = self.request.call_args
        self.assertEqual(args, ('POST', 'https://calmo.test/oauth/device/code'))
        self.assertEqual(kwargs['data'], {'client_id': '9f1c', 'scope': 'services:read servers:read'})

        self.request.return_value = response(200, {'access_token': 'a', 'refresh_token': 'r', 'expires_in': 3600})
        self.client.poll('9f1c', 'd')
        args, kwargs = self.request.call_args
        self.assertEqual(args, ('POST', 'https://calmo.test/oauth/token'))
        self.assertEqual(kwargs['data'], {'grant_type': DEVICE_GRANT, 'client_id': '9f1c', 'device_code': 'd'})
        self.client.refresh('9f1c', 'r')
        self.assertEqual(self.request.call_args.kwargs['data'], {
            'grant_type': 'refresh_token', 'client_id': '9f1c', 'refresh_token': 'r',
        })

    def test_oauth_errors_carry_their_code(self):
        # as Passport (league/oauth2-server) answers them
        for status, body, code, message in (
            (400, {'error': 'authorization_pending', 'error_description': "The authorization request is still pending."},
             'authorization_pending', "The authorization request is still pending."),
            (401, {'error': 'access_denied', 'error_description': "The resource owner denied the request."},
             'access_denied', "The resource owner denied the request."),
            (400, {'error': 'invalid_grant', 'error_description': "The refresh token is invalid.",
                   'hint': "Token has been revoked"}, 'invalid_grant', "The refresh token is invalid."),
            (429, {'message': "Too Many Attempts."}, None, "Too Many Attempts."),
        ):
            with self.subTest(code=code):
                self.request.return_value = response(status, body)
                with self.assertRaises(CalmoOAuthError) as caught:
                    self.client.poll('9f1c', 'd')
                self.assertEqual(caught.exception.error, code)
                self.assertEqual(caught.exception.status, status)
                self.assertEqual(str(caught.exception), message)
                self.assertFalse(caught.exception.unknown_outcome)

    def test_registration_without_client_is_unreadable(self):
        self.request.return_value = response(201, {})
        with self.assertRaises(CalmoApiError):
            self.client.register("Odoo")

    def test_redirect_is_an_error(self):
        # e.g. the legacy domain hav.sh, which redirects /oauth to calmo.cloud
        self.request.return_value = response(308, content=b'')
        with self.assertRaisesRegex(CalmoApiError, "redirects"):
            self.client.refresh('9f1c', 'r')
