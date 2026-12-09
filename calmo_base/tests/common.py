from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from odoo.tests import TransactionCase, new_test_user

from odoo.addons.calmo_base.lib.client import CalmoClient, CalmoOAuthClient

COLLECTIONS = ('projects', 'servers', 'service-odoo', 'provisioning-templates', 'provisionings', 'webhooks')


def page(items, current_page=1, last_page=1):
    """The body of one page of a Laravel resource collection."""
    return {
        'data': items,
        'links': {'next': f'https://calmo.test/api/x?page={current_page + 1}' if current_page < last_page else None},
        'meta': {'current_page': current_page, 'last_page': last_page, 'per_page': 15, 'total': len(items)},
    }


class FakeApi:
    """Stands in for ``CalmoClient._request`` and ``CalmoOAuthClient._request``.

    ``routes`` maps ``(method, path)`` to the decoded body to return, to an
    exception to raise, or to a callable taking ``params`` and ``json``. The
    form data sent to the OAuth endpoints (``oauth/...``) is passed and
    recorded as ``params``. A list endpoint without a route answers with an
    empty page, the team endpoint with an empty team; any other unknown call
    fails the test. ``tokens`` records the access token each API call was
    sent with, ``base_urls`` the platform address.
    """

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []
        self.tokens = []
        self.base_urls = []

    def __call__(self, client, method, path, params=None, json=None, data=None):
        if data is not None:
            params = data
        self.calls.append((method, path, params, json))
        self.tokens.append(getattr(client, 'token', None))
        self.base_urls.append(getattr(client, 'base_url', None))
        if (method, path) not in self.routes:
            if method == 'GET' and path in COLLECTIONS:
                return page([])
            if (method, path) == ('GET', 'team'):
                return {'data': {}}
            raise AssertionError(f"Unexpected API call: {method} {path}")
        response = self.routes[method, path]
        if callable(response):
            response = response(params=params, json=json)
        if isinstance(response, Exception):
            raise response
        return response

    def called(self, method, path):
        return [call for call in self.calls if call[:2] == (method, path)]


class CalmoCommon(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.account = cls.env['calmo.account'].create({
            'name': "Test Team",
            'api_url': 'https://calmo.test',
            'auth_method': 'token',
            'api_token': 'secret-token',
            'webhook_secret': 'webhook-secret',
        })
        cls.user = new_test_user(cls.env, login='calmo_user', groups='calmo_base.group_calmo_user')
        cls.operator = new_test_user(cls.env, login='calmo_operator', groups='calmo_base.group_calmo_operator')
        cls.manager = new_test_user(cls.env, login='calmo_manager', groups='calmo_base.group_calmo_manager')
        cls.employee = new_test_user(cls.env, login='calmo_employee', groups='base.group_user')
        cls.server = cls.env['calmo.server'].create({
            'account_id': cls.account.id,
            'uuid': 'server-1',
            'name': "Server One",
            'is_ready_for_odoo': True,
        })
        cls.project = cls.env['calmo.project'].create({
            'account_id': cls.account.id,
            'uuid': 'project-1',
            'name': "ACME",
        })
        cls.template = cls.env['calmo.provisioning.template'].create({
            'account_id': cls.account.id,
            'uuid': 'template-1',
            'name': "Small Server",
        })

    @contextmanager
    def developer_mode(self, debug=True):
        """Renders views as the web client does for a session with (or without) ``?debug=1``.

        Without a request, as in tests, the views leave out what needs developer mode
        (``base.group_no_one``).
        """
        fake_request = SimpleNamespace(session=SimpleNamespace(debug='1' if debug else ''))
        with patch('odoo.addons.base.models.ir_ui_view.request', fake_request):
            yield

    @contextmanager
    def mock_api(self, routes=None):
        api = FakeApi(routes)
        with patch.object(CalmoClient, '_request', autospec=True, side_effect=api), \
                patch.object(CalmoOAuthClient, '_request', autospec=True, side_effect=api):
            yield api

    # ------------------------------------------------------------------
    # API items as the platform's resources render them
    # ------------------------------------------------------------------

    @staticmethod
    def project_data(uuid='project-1', **values):
        return {
            'uuid': uuid,
            'name': "ACME",
            'services_count': 1,
            'created_at': '2026-11-01T08:00:00.000000Z',
            'updated_at': '2026-11-02T09:30:00.000000Z',
            **values,
        }

    @staticmethod
    def server_data(uuid='server-1', **values):
        return {
            'id': 44,
            'uuid': uuid,
            'name': "Server One",
            'slug': 'server-one',
            'description': None,
            'ip': '203.0.113.10',
            'port': 22,
            'user': 'root',
            'private_key_id': 3,
            'private_key_uuid': 'key-1',
            'is_reachable': True,
            'is_docker_installed': True,
            'database_postgres': True,
            'database_postgres_running': True,
            'proxy_traefik': True,
            'proxy_traefik_running': True,
            'monitoring_telegraf': False,
            'monitoring_telegraf_running': False,
            'system_only': False,
            'is_ready_for_odoo': True,
            'server_provider_id': None,
            'provision_status': 'running',
            'created_at': '2026-10-01T08:00:00.000000Z',
            'updated_at': '2026-10-02T08:00:00.000000Z',
            'is_compatible': None,
            **values,
        }

    @staticmethod
    def service_data(uuid='service-1', **values):
        return {
            'id': 382,
            'uuid': uuid,
            'name': "ACME Live",
            'description': None,
            'is_running': True,
            'version': '18.0',
            'python_version': '3.12',
            'admin_user': 'admin',
            'admin_password': 'never-stored',
            'type': 'live',
            'hostnames': ['erp.acme.example', 'acme-live.calmo.example'],
            'created_at': '2026-11-01T08:00:00.000000Z',
            'updated_at': '2026-11-03T10:15:00.000000Z',
            'postgres_password': 'never-stored',
            'initial_modules': ['crm', 'sale_management'],
            'mail_catcher': False,
            'is_neutralized': False,
            'server_id': 44,
            'server_uuid': 'server-1',
            'project_uuid': 'project-1',
            'project_name': "ACME",
            'is_shared': False,
            'share_role': None,
            'backup_configurations': [{
                'backup_destination_id': 5,
                'backup_destination_uuid': 'destination-1',
                'frequency': 'daily',
                'retention_count': 7,
                'is_primary': True,
                'last_backup_at': '2026-11-03T02:00:00.000000Z',
            }],
            'modules_upgrade_due': False,
            'odoo_image_tag': None,
            **values,
        }

    @staticmethod
    def template_data(uuid='template-1', **values):
        return {
            'id': 7,
            'uuid': uuid,
            'name': "Small Server",
            'description': "One customer, one server",
            'cloud_location': 'fsn1',
            'cloud_server_type': 'cx23',
            'odoo_version': '19.0',
            'odoo_type': 'live',
            'project_placement': 'new',
            'asks_for_project': False,
            **values,
        }

    @staticmethod
    def provisioning_data(uuid='provisioning-1', **values):
        return {
            'id': 12,
            'uuid': uuid,
            'provisioning_template_id': 7,
            'provisioning_template_uuid': 'template-1',
            'customer_name': "ACME Inc.",
            'status': 'ordering_server',
            'server_id': None,
            'server_uuid': None,
            'service_odoo_id': None,
            'service_uuid': None,
            'last_error': None,
            'started_at': '2026-12-01T10:00:00.000000Z',
            'completed_at': None,
            **values,
        }
