import logging
from urllib.parse import urlsplit

from odoo import _, api, fields, models

from ..lib.client import CalmoApiError

_logger = logging.getLogger(__name__)

# The records Odoo mirrors whose changes calmo.cloud announces, as the
# platform names a webhook's source.
WEBHOOK_SOURCES = [
    ('ServiceOdoo', "Odoo Services"),
    ('Server', "Servers"),
]
# A restore saves the record, which announces an update as well.
WEBHOOK_EVENTS = ['created', 'updated', 'deleted']
# What ``data`` of an event holds: ``summary`` is the record's id and
# timestamps. Odoo never applies the payload, so it asks for the least.
WEBHOOK_DATA_OPTION = 'summary'
# How long calmo.cloud keeps signing with the secret a registration replaces
# when it takes over a webhook that already sends to this Odoo (see
# ``_calmo_register``).
ADOPTION_GRACE_HOURS = 24


class CalmoAccountWebhook(models.Model):
    """A webhook that Odoo registered on calmo.cloud for an account, one per
    source: readable by administrators only, since it holds the secret that
    the deliveries are signed with. calmo.cloud returns the secret once,
    when it creates the webhook or rotates its secret."""
    _name = 'calmo.account.webhook'
    _description = 'Calmo Cloud Registered Webhook'
    _rec_name = 'source'
    _order = 'account_id, source'

    account_id = fields.Many2one('calmo.account', required=True, ondelete='cascade', index=True, readonly=True)
    source = fields.Selection(WEBHOOK_SOURCES, required=True, readonly=True)
    uuid = fields.Char(string="Platform UUID", readonly=True, copy=False)
    secret = fields.Char(readonly=True, copy=False, groups='base.group_system')
    url = fields.Char(string="Registered URL", readonly=True, copy=False)
    registered_at = fields.Datetime(readonly=True, copy=False)
    last_ping_at = fields.Datetime(string="Last Test", readonly=True, copy=False)
    last_ping_delivered = fields.Boolean(string="Test Delivered", readonly=True, copy=False)
    last_ping_result = fields.Char(string="Test Result", readonly=True, copy=False)

    _sql_constraints = [
        ('account_source_uniq', 'unique(account_id, source)', "An account registers one webhook per source."),
    ]

    @api.model
    def _calmo_register(self, account, source, client):
        """Make sure that a webhook of ``source`` sends to the account's
        webhook URL, and return its registration.

        A registered webhook that still exists on calmo.cloud is kept, and
        moved to the current URL when that changed. Otherwise a webhook of
        the team with the same URL and source is taken over: one this Odoo
        registered in a transaction that was rolled back, or one set up by
        hand in the panel. Its secret is unknown here, so it is rotated, with
        a grace period: whoever still verifies with the old secret keeps
        working meanwhile, and this Odoo verifies with the new one at once.
        A webhook with another URL is never taken over. Otherwise a webhook is
        created.

        :raise CalmoApiError: when calmo.cloud refused or was not reached
        """
        url = account.webhook_url
        registration = self.search([('account_id', '=', account.id), ('source', '=', source)])
        if registration.uuid:
            try:
                remote = client.get(f'webhooks/{registration.uuid}').get('data') or {}
            except CalmoApiError as error:
                if not error.not_found:
                    raise
                _logger.info("Calmo: webhook %s of account %s is gone, registering it again",
                             registration.uuid, account.name)
            else:
                if remote.get('url') != url:
                    client.patch(f'webhooks/{registration.uuid}', json={'url': url})
                if registration.url != url:
                    registration.url = url
                return registration
        adopted = next((
            item for item in client.paginate('webhooks', {'source': source, 'per_page': 100})
            if isinstance(item, dict) and item.get('uuid') and item.get('source') == source and item.get('url') == url
        ), None)
        if adopted:
            answer = client.post(f"webhooks/{adopted['uuid']}/rotate-secret",
                                 json={'grace_period_hours': ADOPTION_GRACE_HOURS})
        else:
            host = urlsplit(url).hostname or ''
            answer = client.post('webhooks', json={
                'name': f"Odoo {host}"[:255],
                'description': _(
                    "Registered by Odoo for its account %s: it triggers the synchronization at once. Disconnecting "
                    "the account in Odoo deletes it.", account.name,
                ),
                'url': url,
                'source': source,
                'events': WEBHOOK_EVENTS,
                'data_option': WEBHOOK_DATA_OPTION,
            })
        data = answer.get('data') or {}
        if not data.get('uuid') or not isinstance(data.get('secret'), str) or not data['secret']:
            raise CalmoApiError(_("The platform sent an answer that could not be read."), unknown_outcome=True)
        vals = {
            'uuid': data['uuid'],
            'secret': data['secret'],
            'url': url,
            'registered_at': fields.Datetime.now(),
            'last_ping_at': False,
            'last_ping_delivered': False,
            'last_ping_result': False,
        }
        if registration:
            registration.write(vals)
            return registration
        return self.create(dict(vals, account_id=account.id, source=source))

    def _calmo_unregister(self, client):
        """Delete the webhooks on calmo.cloud and forget them. One that is
        gone already counts as deleted.

        :raise CalmoApiError: when calmo.cloud refused or was not reached;
            the registration is kept then
        """
        for registration in self:
            if registration.uuid:
                self._calmo_delete_on_platform(client, registration.uuid)
            registration.unlink()

    @api.model
    def _calmo_delete_on_platform(self, client, uuid):
        """Delete the webhook ``uuid`` on calmo.cloud; one that is gone
        already counts as deleted.

        :raise CalmoApiError: when calmo.cloud refused or was not reached
        """
        try:
            client.delete(f'webhooks/{uuid}')
        except CalmoApiError as error:
            if not error.not_found:
                raise

    def _calmo_ping(self, client):
        """Have calmo.cloud send a test event to the webhook now, and record
        what came of it."""
        self.ensure_one()
        try:
            answer = client.post(f'webhooks/{self.uuid}/ping')
        except CalmoApiError as error:
            delivered, result = False, str(error)
        else:
            # {delivered, status_code, error, duration_ms}; error is e.g. "HTTP 500" or "Timed out"
            delivered = answer.get('delivered') is True
            status = f"HTTP {answer['status_code']}" if answer.get('status_code') else None
            parts = [status] if status else []
            if answer.get('error') and answer['error'] != status:
                parts.append(str(answer['error']))
            if answer.get('duration_ms') is not None:
                parts.append(_("%s ms", answer['duration_ms']))
            result = ", ".join(parts) or (_("Delivered") if delivered else _("Not delivered"))
        self.write({
            'last_ping_at': fields.Datetime.now(),
            'last_ping_delivered': delivered,
            'last_ping_result': result,
        })
        return delivered
