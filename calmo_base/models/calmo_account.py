import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
from collections import Counter
from datetime import timedelta
from urllib.parse import urlsplit

import psycopg2.errors

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import SQL, format_datetime

from ..lib import webhook_signature
from ..lib.client import CalmoApiError, CalmoClient, CalmoOAuthClient
from .calmo_account_oauth import OAUTH_STATES
from .calmo_account_webhook import WEBHOOK_SOURCES

_logger = logging.getLogger(__name__)

# where the credentials are sent, and which ones
CONNECTION_FIELDS = ('api_url', 'verify_tls', 'auth_method')

# What the modules do on the platform, and the scope each needs. A sign-in
# asks for these scopes; the admin who approves it picks the scopes on
# calmo.cloud, which may differ.
OAUTH_SCOPES = [
    ('services:read', "synchronize projects and Odoo services"),
    ('servers:read', "synchronize servers, provisioning templates and provisionings"),
    ('services:write', "create Odoo services and request their deletion"),
    ('services:operate', "start, stop and restart Odoo services"),
    ('backups:create', "back up Odoo services"),
    ('servers:write', "order servers from provisioning templates"),
    ('webhooks:write', "register the webhooks for instant updates"),
]

# The scope that lets Odoo register its webhooks, and the token scope that
# grants every scope (a token created before scopes existed).
WEBHOOKS_SCOPE = 'webhooks:write'
ALL_SCOPES = '*'
# Host names calmo.cloud never sends webhooks to (besides private addresses).
PRIVATE_HOST_SUFFIXES = ('.localhost', '.local', '.internal')
# The ports calmo.cloud sends webhooks to.
WEBHOOK_PORTS = (443, 8443)

INSTANT_UPDATES_STATES = [
    ('on', "On"),
    ('partial', "Partly On"),
    ('manual', "Set Up by Hand"),
    ('off', "Off"),
]

# the fields of the account that show its sign-in
OAUTH_ACCOUNT_FIELDS = (
    'oauth_client_id', 'oauth_access_token', 'oauth_refresh_token', 'oauth_access_expires_at',
    'oauth_refresh_expires_at', 'oauth_state', 'oauth_connected_at', 'oauth_connected_scopes',
)

# what a sign-in forgets when it ends; the client stays registered
OAUTH_SIGNED_OUT = {
    'access_token': False,
    'refresh_token': False,
    'access_expires_at': False,
    'refresh_expires_at': False,
}

# How long a transaction of the sign-in waits for its lock. A renewal holds
# it during one call of the token endpoint (OAUTH_TIMEOUT, 40 seconds at
# most); a lock held by the very transaction that waits for it would never be
# released.
OAUTH_LOCK_TIMEOUT = '60s'
# how often such a transaction starts over when the worker it waited for
# changed the sign-in (repeatable read)
OAUTH_LOCK_ATTEMPTS = 5


class CalmoAccount(models.Model):
    _name = 'calmo.account'
    _inherit = ['mail.thread', 'calmo.mixin']
    _description = 'Calmo Cloud Account'
    _order = 'name, id'

    name = fields.Char(required=True, tracking=True)
    active = fields.Boolean(default=True, tracking=True)
    company_id = fields.Many2one('res.company', string="Company", default=lambda self: self.env.company)
    api_url = fields.Char(string="API URL", required=True, default='https://calmo.cloud', tracking=True)
    auth_method = fields.Selection(
        [('oauth', "Sign in with calmo.cloud"), ('token', "API Token")],
        string="Authentication", required=True, default='oauth', tracking=True,
        help="Sign in with calmo.cloud: an admin of the team approves this Odoo on calmo.cloud and Odoo "
             "renews its access by itself. API Token: a token created on calmo.cloud's API Tokens page "
             "is entered here.",
    )
    api_token = fields.Char(string="API Token", groups='base.group_system', copy=False)
    oauth_ids = fields.One2many('calmo.account.oauth', 'account_id', groups='base.group_system')
    oauth_client_id = fields.Char(
        string="OAuth Client ID", compute='_compute_oauth_secrets', groups='base.group_system', copy=False,
    )
    oauth_access_token = fields.Char(compute='_compute_oauth_secrets', groups='base.group_system', copy=False)
    oauth_refresh_token = fields.Char(compute='_compute_oauth_secrets', groups='base.group_system', copy=False)
    oauth_access_expires_at = fields.Datetime(
        string="Access Token Expires", compute='_compute_oauth_secrets', groups='base.group_system', copy=False,
    )
    oauth_refresh_expires_at = fields.Datetime(
        string="Sign-in Expires", compute='_compute_oauth_secrets', groups='base.group_system', copy=False,
        help="The refresh token lapses when it is not used for 90 days. The synchronization every "
             "15 minutes renews it.",
    )
    oauth_state = fields.Selection(
        OAUTH_STATES, string="calmo.cloud Sign-in", compute='_compute_oauth_status', search='_search_oauth_state',
    )
    oauth_connected_at = fields.Datetime(string="Connected Since", compute='_compute_oauth_status', copy=False)
    oauth_connected_scopes = fields.Char(
        string="Granted Scopes", compute='_compute_oauth_status', copy=False,
        help="The scopes calmo.cloud grants, as Test Connection last read them.",
    )
    oauth_requested_scopes = fields.Char(
        string="Requested Scopes", compute='_compute_oauth_requested_scopes',
        help="The scopes a sign-in asks for: what the installed modules do on the platform.",
    )
    webhook_secret = fields.Char(groups='base.group_system', copy=False)
    webhook_key = fields.Char(
        groups='base.group_system', copy=False, readonly=True,
        default=lambda self: secrets.token_urlsafe(32),
    )
    webhook_url = fields.Char(string="Webhook URL", compute='_compute_webhook_url', groups='base.group_system')
    webhook_ids = fields.One2many(
        'calmo.account.webhook', 'account_id', string="Registered Webhooks", groups='base.group_system',
    )
    instant_updates = fields.Selection(
        INSTANT_UPDATES_STATES, compute='_compute_instant_updates',
        help="On: Odoo registered its webhooks on calmo.cloud, and every change of a server or an Odoo service "
             "triggers the synchronization at once. Set Up by Hand: webhooks created in the panel are verified "
             "with the account's webhook secret. Off: the synchronization runs every 15 minutes only.",
    )
    instant_updates_note = fields.Text(
        readonly=True, copy=False,
        help="Why the instant updates are off, or what failed when the webhooks were last registered or removed.",
    )
    instant_updates_checked_at = fields.Datetime(string="Webhooks Checked", readonly=True, copy=False)
    instant_updates_ping = fields.Text(string="Last Test", compute='_compute_instant_updates')
    verify_tls = fields.Boolean(string="Verify TLS Certificate", default=True)
    team_uuid = fields.Char(string="Team UUID", readonly=True, copy=False)
    team_name = fields.Char(readonly=True, copy=False)
    team_plan = fields.Char(readonly=True, copy=False)
    team_slug = fields.Char(readonly=True, copy=False, help="The team's handle in the panel's addresses.")
    panel_url = fields.Char(
        string="calmo.cloud Panel URL", tracking=True,
        help="Address of the team in the calmo.cloud admin panel, e.g. https://calmo.cloud/admin/my-team. "
             "Used for the \"Open on calmo.cloud\" links. Test Connection and every synchronization take it from "
             "calmo.cloud. A platform that does not return it leaves a value entered by hand; an empty one is then "
             "filled in from the platform hostnames of the team's services.",
    )
    last_sync_at = fields.Datetime(string="Last Synchronization", readonly=True, copy=False)
    last_sync_error = fields.Text(string="Last Synchronization Error", readonly=True, copy=False)
    demo_server_id = fields.Many2one(
        'calmo.server', string="Demo Server", domain="[('account_id', '=', id), ('is_ready_for_odoo', '=', True)]",
        help="Server used for a demo service that is created without a server.",
    )
    demo_version = fields.Char(
        string="Demo Odoo Version", default='20.0',
        help="Odoo version used for a demo service that is created without a version.",
    )

    _sql_constraints = [
        ('webhook_key_uniq', 'unique(webhook_key)', "The webhook key must be unique."),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        if not self._calmo_is_administrator():
            for vals in vals_list:
                self._calmo_check_connection_values(vals)
            self = self._calmo_without_defaults(CONNECTION_FIELDS)
        for vals in vals_list:
            # an account created with a token, e.g. by a script, uses it
            if vals.get('api_token') and 'auth_method' not in vals:
                vals['auth_method'] = 'token'
        accounts = super().create(vals_list)
        self.env['calmo.account.oauth'].sudo().create([{'account_id': account.id} for account in accounts])
        return accounts

    def write(self, vals):
        if not self._calmo_is_administrator():
            self._calmo_check_connection_values(vals)
        # nothing is sent to calmo.cloud for a user who may not make the change
        self.check_access('write')
        moved = self.browse()
        if 'api_url' in vals:
            moved = self.filtered(lambda account: account.api_url != vals['api_url'])
        # The webhooks were registered on the platform at the old address, and
        # an archived account answers no webhook: they are removed once the
        # change is made, so that a change that fails removes nothing, with a
        # client made now, from the old address and credentials.
        leaving = moved
        if 'active' in vals and not vals['active']:
            leaving |= self.filtered('active')
        removals = [(account, account._calmo_webhook_connection())
                    for account in leaving.sudo().filtered('webhook_ids')]
        result = super().write(vals)
        if removals:
            self.flush_recordset()
        for account in moved.sudo():
            # The sign-in and its client belong to the platform at the old
            # address. Like every change of the sign-in, forgetting it is
            # committed by a transaction of its own (even if this one is
            # rolled back): one that this transaction wrote too would wait
            # for this one forever.
            oauth = account.oauth_ids[:1]
            if oauth.client_id or oauth.state != 'disconnected':
                try:
                    account._calmo_oauth_save(dict(
                        OAUTH_SIGNED_OUT, client_id=False, state='disconnected', connected_at=False,
                        connected_scopes=False,
                    ))
                except CalmoApiError as error:
                    raise UserError(str(error)) from error
        # best effort, it never fails the change
        for account, connection in removals:
            account._calmo_unregister_webhooks(connection)
        return result

    def unlink(self):
        # nothing is sent to calmo.cloud for a user who may not delete
        self.check_access('unlink')
        # The platform would otherwise keep sending to this Odoo. The webhooks
        # are deleted there once the accounts are, so that a deletion that
        # fails (e.g. of an account that still has synchronized records)
        # deletes nothing, with a client made now.
        removals = [(account.name, account._calmo_webhook_connection(), [
            (webhook.source, webhook.uuid, webhook.url) for webhook in account.webhook_ids.filtered('uuid')
        ]) for account in self.sudo().filtered('webhook_ids')]
        result = super().unlink()
        for name, (client, problem), webhooks in removals:
            problems = [problem] if problem else []
            for source, uuid, url in webhooks if client else ():
                try:
                    self.env['calmo.account.webhook']._calmo_delete_on_platform(client, uuid)
                except CalmoApiError as error:
                    problems.append(f"{dict(WEBHOOK_SOURCES)[source]} ({url}): {error}")
            if problems:
                self._calmo_report_leftover_webhooks(name, problems)
        return result

    @api.model
    def _calmo_report_leftover_webhooks(self, name, problems):
        """Tell the user who deleted the account ``name`` which of its
        webhooks are left on calmo.cloud: nothing in Odoo records them any
        more. The notification is sent once the deletion is committed."""
        message = _(
            "The account %(name)s is deleted, but its webhooks could not be removed from calmo.cloud, which keeps "
            "sending to this Odoo. Delete them in the panel under Developer > Webhooks:\n%(problems)s",
            name=name, problems="\n".join(problems),
        )
        _logger.warning("Calmo: %s", message)
        self.env.user._bus_send('simple_notification', {
            'type': 'warning',
            'title': _("Webhooks left on calmo.cloud"),
            'message': message,
            'sticky': True,
        })

    def _calmo_check_connection_values(self, vals):
        # only those who may read the credentials decide where they are sent
        if any(name in vals for name in CONNECTION_FIELDS):
            raise AccessError(_(
                "Only administrators may change the API URL, the TLS verification and the authentication.",
            ))

    @api.depends('oauth_ids.client_id', 'oauth_ids.access_token', 'oauth_ids.refresh_token',
                 'oauth_ids.access_expires_at', 'oauth_ids.refresh_expires_at')
    def _compute_oauth_secrets(self):
        for account in self:
            oauth = account.sudo().oauth_ids[:1]
            account.oauth_client_id = oauth.client_id
            account.oauth_access_token = oauth.access_token
            account.oauth_refresh_token = oauth.refresh_token
            account.oauth_access_expires_at = oauth.access_expires_at
            account.oauth_refresh_expires_at = oauth.refresh_expires_at

    @api.depends('oauth_ids.state', 'oauth_ids.connected_at', 'oauth_ids.connected_scopes')
    def _compute_oauth_status(self):
        for account in self:
            oauth = account.sudo().oauth_ids[:1]
            account.oauth_state = oauth.state or 'disconnected'
            account.oauth_connected_at = oauth.connected_at
            account.oauth_connected_scopes = oauth.connected_scopes

    def _search_oauth_state(self, operator, value):
        if operator not in ('=', '!=', 'in', 'not in'):
            raise UserError(_("Unsupported search on the sign-in."))
        states = [value] if isinstance(value, str) else list(value)
        accounts = self.env['calmo.account.oauth'].sudo().search([('state', 'in', states)]).account_id
        return [('id', 'in' if operator in ('=', 'in') else 'not in', accounts.ids)]

    def _compute_oauth_requested_scopes(self):
        for account in self:
            account.oauth_requested_scopes = ' '.join(account._calmo_oauth_scopes())

    @api.depends('webhook_key')
    def _compute_webhook_url(self):
        for account in self:
            if account.webhook_key:
                account.webhook_url = f'{account.get_base_url()}/calmo/webhook/{account.webhook_key}'
            else:
                account.webhook_url = False

    @api.depends('webhook_ids.uuid', 'webhook_ids.last_ping_at', 'webhook_secret')
    def _compute_instant_updates(self):
        sources = dict(WEBHOOK_SOURCES)
        for account in self:
            registered = account.sudo().webhook_ids.filtered(lambda webhook: webhook.uuid and webhook.secret)
            if registered and set(registered.mapped('source')) == set(sources):
                account.instant_updates = 'on'
            elif registered:
                account.instant_updates = 'partial'
            elif account.sudo().webhook_secret:
                account.instant_updates = 'manual'
            else:
                account.instant_updates = 'off'
            account.instant_updates_ping = '\n'.join(
                _("%(records)s: %(result)s (%(date)s)",
                  records=sources[webhook.source],
                  result=(_("delivered, %s", webhook.last_ping_result) if webhook.last_ping_delivered
                          else _("not delivered, %s", webhook.last_ping_result)),
                  date=format_datetime(self.env, webhook.last_ping_at))
                for webhook in registered.filtered('last_ping_at')
            ) or False

    @api.constrains('api_url')
    def _check_api_url(self):
        for account in self:
            url = urlsplit(account.api_url or '')
            # the token travels in a header: plain http only for local development
            if url.scheme != 'https' and not (url.scheme == 'http' and url.hostname in ('localhost', '127.0.0.1')):
                raise ValidationError(_("The API URL must start with https://."))

    @api.constrains('panel_url')
    def _check_panel_url(self):
        for account in self.filtered('panel_url'):
            url = urlsplit(account.panel_url)
            if url.scheme != 'https' or not url.hostname:
                raise ValidationError(_("The panel URL must start with https://."))

    @api.model
    def _default_account(self):
        """Return the active account of the current company if there is exactly one."""
        accounts = self.sudo().search([('company_id', 'in', [False, self.env.company.id])], limit=2)
        return self.browse(accounts.ids) if len(accounts) == 1 else self.browse()

    @api.model
    def _calmo_authenticated_domain(self, oauth_states=('connected',)):
        """Domain of the accounts that have credentials: an API token, or a
        sign-in in one of ``oauth_states``."""
        return [
            '|',
            '&', ('auth_method', '=', 'token'), ('api_token', '!=', False),
            '&', ('auth_method', '=', 'oauth'), ('oauth_state', 'in', list(oauth_states)),
        ]

    def _calmo_is_authenticated(self):
        """Tell whether the account can call the platform."""
        self.ensure_one()
        account = self.sudo()
        if account.auth_method == 'token':
            return bool(account.api_token)
        return account.oauth_state == 'connected'

    def _client(self):
        self.ensure_one()
        account = self.sudo()
        token = account._calmo_access_token()
        renew_token = account._calmo_oauth_renew if account.auth_method == 'oauth' else None
        return CalmoClient(account.api_url, token, verify=account.verify_tls, env=self.env, renew_token=renew_token)

    def _calmo_access_token(self):
        """Return the token to call the API with: the API token, or an
        access token of the sign-in valid for some minutes more, renewed
        when needed.

        :raise CalmoApiError: when the account is not signed in or the sign-in
            cannot be renewed; nothing was sent to the API then
        """
        self.ensure_one()
        account = self.sudo()
        if account.auth_method == 'token':
            if not account.api_token:
                raise UserError(_("No API token is configured for the account %s.", account.name))
            return account.api_token
        oauth = account.oauth_ids[:1]
        if oauth.state != 'connected':
            raise CalmoApiError(account._calmo_oauth_refusal())
        if oauth._calmo_access_token_valid():
            return oauth.access_token
        return account._calmo_oauth_refresh()

    # ------------------------------------------------------------------
    # Sign-in with calmo.cloud (OAuth device flow)
    # ------------------------------------------------------------------
    # calmo.cloud rotates the refresh token: each renewal revokes the refresh
    # token it was given, and the access token issued with it. Renewing in
    # the caller's transaction would lose the only valid refresh token when
    # that transaction rolls back, and two workers renewing at once would
    # make one of them use a revoked token. The sign-in is therefore written
    # by short transactions of its own, committed at once, that lock its row
    # first: a worker that waited for the lock finds the tokens the other one
    # stored and uses them (see also calmo.account.oauth).

    def _calmo_oauth_scopes(self):
        """Return the scopes a sign-in asks for. Modules that call more of
        the API add theirs."""
        return [scope for scope, _purpose in OAUTH_SCOPES]

    def _calmo_oauth_client(self):
        account = self.sudo()
        return CalmoOAuthClient(account.api_url, verify=account.verify_tls, env=self.env)

    def _calmo_oauth_refusal(self):
        """Return why the account cannot call the platform with its sign-in."""
        self.ensure_one()
        if self.sudo().oauth_ids[:1].state == 'expired':
            return _(
                "The sign-in of the account %s with calmo.cloud has expired or was revoked: an administrator "
                "must click \"Reconnect\" on the account.", self.name,
            )
        return _(
            "The account %s is not connected to calmo.cloud: an administrator must click "
            "\"Connect to calmo.cloud\" on the account.", self.name,
        )

    def _calmo_oauth_locked(self):
        """Lock the sign-in of the account and return it.

        Meant for a transaction of its own (see ``_calmo_oauth_transaction``):
        the lock is its first statement, so that it reads what the worker it
        waited for committed. Under repeatable read such a transaction fails
        when that worker changed the row; it then starts over, a few times,
        since other workers may be waiting too.

        :raise CalmoApiError: when the lock could not be had
        """
        self.ensure_one()
        cr = self.env.cr
        query = SQL("SELECT id FROM calmo_account_oauth WHERE account_id = %s FOR NO KEY UPDATE", self.id)
        for _attempt in range(OAUTH_LOCK_ATTEMPTS):
            cr.execute(SQL("SET LOCAL lock_timeout = %s", OAUTH_LOCK_TIMEOUT))
            try:
                cr.execute(query, log_exceptions=False)
                break
            except psycopg2.errors.SerializationFailure:
                cr.rollback()
            except psycopg2.errors.LockNotAvailable as error:
                cr.rollback()
                raise CalmoApiError(_(
                    "The sign-in of the account %s is being changed by another operation. Try again in a "
                    "minute.", self.name,
                )) from error
        else:
            raise CalmoApiError(_(
                "The sign-in of the account %s is being changed by other operations. Try again in a minute.",
                self.name,
            ))
        row = cr.fetchone()
        if not row:
            # created by a transaction that is not committed yet
            raise CalmoApiError(_("Save the account first."))
        return self.env['calmo.account.oauth'].browse(row[0])

    def _calmo_oauth_transaction(self):
        """Return a new cursor for a transaction of its own, committed when
        its ``with`` block ends."""
        return self.env.registry.cursor()

    def _calmo_oauth_reload(self, values):
        """Show values of the sign-in that another transaction committed to
        this one, whose snapshot (repeatable read) still holds the old ones."""
        self.ensure_one()
        for oauth in self.sudo().oauth_ids:
            oauth._update_cache(values, validate=False)
        self.invalidate_recordset(OAUTH_ACCOUNT_FIELDS)

    @api.model
    def _calmo_oauth_values(self, oauth):
        return {name: oauth[name] for name in (
            'client_id', 'access_token', 'refresh_token', 'access_expires_at', 'refresh_expires_at', 'state',
            'connected_at',
        )}

    def _calmo_oauth_committed(self):
        """Return the values of the sign-in as last committed, after any
        transaction that is changing it."""
        self.ensure_one()
        with self._calmo_oauth_transaction() as cr:
            account = self.with_env(self.env(cr=cr, su=True))
            values = account._calmo_oauth_values(account._calmo_oauth_locked())
        self._calmo_oauth_reload(values)
        return values

    def _calmo_oauth_save(self, values):
        """Write ``values`` on the sign-in in a transaction of its own,
        committed at once."""
        self.ensure_one()
        with self._calmo_oauth_transaction() as cr:
            account = self.with_env(self.env(cr=cr, su=True))
            account._calmo_oauth_locked().write(values)
        self._calmo_oauth_reload(values)

    def _calmo_oauth_refresh(self, refused_token=None):
        """Renew the access token and return it.

        A token another worker renewed meanwhile is used as it is, unless it
        is ``refused_token``, the one the platform just refused.

        :raise CalmoApiError: when the sign-in was revoked or expired (it is
            then marked so) or could not be renewed now; nothing was sent to
            the API then
        """
        self.ensure_one()
        refusal = None
        with self._calmo_oauth_transaction() as cr:
            account = self.with_env(self.env(cr=cr, su=True))
            oauth = account._calmo_oauth_locked()
            if oauth.state != 'connected':
                refusal = account._calmo_oauth_refusal()
            elif oauth.access_token == refused_token or not oauth._calmo_access_token_valid():
                try:
                    answer = account._calmo_oauth_client().refresh(oauth.client_id, oauth.refresh_token)
                    oauth.write(oauth._calmo_values_from_token(answer))
                except CalmoApiError as error:
                    if not account._calmo_oauth_revoked(error):
                        # the sign-in stays as it is: the next call tries again
                        raise CalmoApiError(_("calmo.cloud did not renew the sign-in: %s", error)) from error
                    account._calmo_oauth_expire(oauth, error)
                    refusal = account._calmo_oauth_refusal()
            values = account._calmo_oauth_values(oauth)
        self._calmo_oauth_reload(values)
        if refusal:
            raise CalmoApiError(refusal)
        return values['access_token']

    @api.model
    def _calmo_oauth_revoked(self, error):
        """Tell whether the token endpoint's ``error`` means that the
        sign-in is over: the refresh token was revoked, expired or rotated
        already (``invalid_grant``), or the client is gone."""
        return getattr(error, 'error', None) in ('invalid_grant', 'invalid_client') or error.status == 401

    def _calmo_oauth_renew(self, refused_token, final=False):
        """Answer a 401 of the API: renew the access token, or, when the
        renewed one was refused too (``final``), end the sign-in, unless
        another worker renewed it meanwhile."""
        self.ensure_one()
        if not final:
            return self._calmo_oauth_refresh(refused_token=refused_token)
        with self._calmo_oauth_transaction() as cr:
            account = self.with_env(self.env(cr=cr, su=True))
            oauth = account._calmo_oauth_locked()
            # a renewal by another worker revokes the token just refused
            renewed = oauth.state == 'connected' and oauth.access_token != refused_token
            if not renewed:
                account._calmo_oauth_expire(oauth, _("calmo.cloud refused a new access token"))
            values = account._calmo_oauth_values(oauth)
        self._calmo_oauth_reload(values)
        if renewed:
            raise CalmoApiError(self.env._(
                "calmo.cloud refused the access token of the account %s while it was being renewed. Try again.",
                self.name,
            ))
        raise CalmoApiError(self._calmo_oauth_refusal())

    def _calmo_oauth_expire(self, oauth, reason):
        """Mark the locked sign-in ``oauth`` as needing a reconnection and
        tell the administrators, once."""
        self.ensure_one()
        if oauth.state != 'connected':
            return
        _logger.warning("Calmo: the sign-in of account %s ended: %s", self.name, reason)
        oauth.write(dict(OAUTH_SIGNED_OUT, state='expired'))
        administrators = self.env.ref('base.group_system').users.filtered(lambda user: user.active and not user.share)
        self.message_post(
            body=_(
                "The sign-in with calmo.cloud stopped working (%(reason)s). Nothing is synchronized or sent to "
                "calmo.cloud until an administrator clicks \"Reconnect\" on the account.",
                reason=reason,
            ),
            partner_ids=administrators.partner_id.ids,
            message_type='comment',
            subtype_xmlid='mail.mt_comment',
        )

    def _calmo_oauth_client_name(self):
        """Return the name the approval page and Connected applications
        show: which Odoo, and which of its accounts, asks."""
        self.ensure_one()
        company = self.company_id or self.env.company
        host = urlsplit(self.get_base_url()).hostname or ''
        return f"Odoo {company.name}, {self.name} ({host})"[:255]

    def _calmo_oauth_client_id(self, register=False):
        """Return the id of the account's OAuth client, registering one with
        calmo.cloud first if there is none or ``register`` is set. Each
        client is one entry under Connected applications on calmo.cloud."""
        self.ensure_one()
        account = self.sudo()
        client_id = account.oauth_ids[:1].client_id
        if not client_id or register:
            client_id = account._calmo_oauth_client().register(account._calmo_oauth_client_name())
            account._calmo_oauth_save({'client_id': client_id})
        return client_id

    def _calmo_oauth_start(self):
        """Start a sign-in: ask calmo.cloud for a code the user approves.

        :return: the client id and the answer of the device code endpoint
        :raise CalmoApiError: when calmo.cloud refused or was not reached
        """
        self.ensure_one()
        account = self.sudo()
        client_id = account._calmo_oauth_client_id()
        client = account._calmo_oauth_client()
        try:
            answer = client.device_code(client_id, account._calmo_oauth_scopes())
        except CalmoApiError as error:
            if error.status != 401:
                raise
            # the client was deleted on calmo.cloud: register a new one
            client_id = account._calmo_oauth_client_id(register=True)
            answer = client.device_code(client_id, account._calmo_oauth_scopes())
        if not all(isinstance(answer.get(key), str) for key in ('device_code', 'user_code', 'verification_uri')):
            raise CalmoApiError(_("The platform sent an answer that could not be read."))
        # a sign-in that expired stays shown as such until a new one is approved
        if account.oauth_state == 'disconnected':
            account._calmo_oauth_save({'state': 'pending'})
        return client_id, answer

    def _calmo_oauth_connect(self, answer, client_id):
        """Store the tokens of an approved sign-in, issued to the client
        ``client_id``.

        An account that mirrors a team already accepts a sign-in for that
        team only: the approver picks the team on calmo.cloud, and the next
        synchronization with another team's tokens would mark the whole
        inventory of the account as gone.

        :raise CalmoApiError: when the tokens were not stored; the sign-in
            stays as it was then
        """
        self.ensure_one()
        account = self.sudo()
        values = self.env['calmo.account.oauth']._calmo_values_from_token(answer)
        if account.team_uuid:
            account._calmo_oauth_check_team(values['access_token'])
        account._calmo_oauth_save(dict(values, client_id=client_id, connected_at=fields.Datetime.now()))

    def _calmo_oauth_check_team(self, access_token):
        """Make sure that ``access_token`` acts for the account's team.

        :raise CalmoApiError: when it acts for another team or the team
            could not be read
        """
        self.ensure_one()
        client = CalmoClient(self.api_url, access_token, verify=self.verify_tls, env=self.env)
        try:
            team = client.get('team').get('data') or {}
        except CalmoApiError as error:
            raise CalmoApiError(_(
                "The sign-in was approved, but its team could not be checked, so it was not stored: %s\n"
                "Start again.", error,
            )) from error
        if team.get('uuid') != self.team_uuid:
            raise CalmoApiError(_(
                "The code was approved for the team %(other)s, but the account %(account)s mirrors the team "
                "%(team)s. The sign-in was not stored and the account stays as it was. On calmo.cloud, revoke "
                "this Odoo under Connected applications of the team %(other)s, then start again and pick the "
                "team %(team)s. To mirror another team, create another account.",
                other=team.get('name') or team.get('uuid') or '?',
                account=self.name,
                team=self.team_name or self.team_uuid,
            ))

    def _calmo_oauth_connected(self):
        """Use the sign-in whose tokens were just stored, and test it.

        :return: the notification to show
        """
        self.ensure_one()
        # the error may say to reconnect: the next synchronization tells what still fails
        # a pasted token is no longer used: do not keep a copy of it
        self.write({'auth_method': 'oauth', 'api_token': False, 'last_sync_error': False})
        self.message_post(body=_("Connected to calmo.cloud by %s.", self.env.user.name))
        try:
            return self.action_test_connection()
        except UserError as error:
            return self._calmo_notification(
                _("Signed in to calmo.cloud, but the test of the connection failed:\n%s", error),
                notification_type='warning',
            )

    def _calmo_oauth_tokens_page(self):
        """Return the address of the team's API Tokens page on calmo.cloud,
        which lists the connected applications, if the panel URL is known."""
        self.ensure_one()
        return f"{self.panel_url.rstrip('/')}/api-tokens" if self.panel_url else False

    def _calmo_verify_standard_webhook(self, body, headers):
        """Tell whether a delivery carries valid Standard Webhooks headers
        signed with the secret of one of the webhooks Odoo registered."""
        self.ensure_one()
        return webhook_signature.verify(
            self.sudo().webhook_ids.mapped('secret'), body,
            headers.get('webhook-id'), headers.get('webhook-timestamp'), headers.get('webhook-signature'),
        )

    def _calmo_verify_webhook_signature(self, body, signature):
        """Tell whether ``signature`` is the hex HMAC-SHA256 of the raw
        request ``body`` under the account's webhook secret: the legacy
        ``Signature`` header, for webhooks set up by hand in the panel."""
        self.ensure_one()
        secret = self.sudo().webhook_secret
        if not secret or not signature:
            return False
        expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected.encode(), signature.strip().lower().encode())

    @api.model
    def _calmo_trigger_sync(self, delay_minutes=0):
        cron = self.env.ref('calmo_base.ir_cron_calmo_sync_inventory').sudo()
        cron._trigger(at=fields.Datetime.now() + timedelta(minutes=delay_minutes))

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def action_test_connection(self):
        """Read the team, and register the webhooks when the token may.
        A failed registration is recorded and shown, never raised."""
        self._calmo_check_group('calmo_base.group_calmo_manager')
        problems = []
        for account in self:
            try:
                body = account._client().get('team')
            except CalmoApiError as error:
                raise UserError(str(error)) from error
            team = body.get('data') or {}
            account.write({'team_uuid': team.get('uuid')})
            account._calmo_store_team(team)
            token = body.get('token') if isinstance(body.get('token'), dict) else {}
            # the scopes in force: those picked when the sign-in was approved
            scopes = token.get('scopes')
            if account.auth_method == 'oauth' and isinstance(scopes, list):
                granted = ' '.join(str(scope) for scope in scopes)
                if granted != account.oauth_connected_scopes:
                    account._calmo_oauth_save({'connected_scopes': granted})
            problem = account.sudo()._calmo_register_webhooks_after_test(token)
            if problem:
                problems.append(problem)
        if problems:
            return self._calmo_notification(
                _("The connection works, but the instant updates are off:\n%s", "\n".join(problems)),
                notification_type='warning',
            )
        return self._calmo_notification(_("The connection works."))

    def _calmo_store_team(self, team):
        """Store the display values of the team that ``GET /api/team``
        returned: name, plan, slug and panel URL. The panel URL that
        calmo.cloud builds replaces the one stored; a platform that returns
        none leaves it (see ``_calmo_fill_panel_url``)."""
        self.ensure_one()
        vals = {}
        for key, field in (('name', 'team_name'), ('plan', 'team_plan'), ('slug', 'team_slug')):
            if key in team:
                vals[field] = team[key] if isinstance(team[key], str) and team[key] else False
        panel_url = team.get('panel_url')
        if panel_url:
            url = urlsplit(panel_url) if isinstance(panel_url, str) else None
            if url and url.scheme == 'https' and url.hostname:
                vals['panel_url'] = panel_url
            else:
                _logger.warning("Calmo: account %s: the platform returned an unusable panel URL %r",
                                self.name, panel_url)
        vals = {field: value for field, value in vals.items() if self[field] != value}
        if vals:
            self.write(vals)

    def action_oauth_connect(self):
        """Start a sign-in with calmo.cloud and show its code."""
        self._calmo_check_group('base.group_system')
        self.ensure_one()
        wizard = self.env['calmo.account.connect.wizard'].create({'account_id': self.id})
        wizard._calmo_request_code()
        return wizard._calmo_reopen()

    def action_oauth_disconnect(self):
        """Remove the registered webhooks from calmo.cloud, then forget the
        tokens of the sign-in. calmo.cloud offers no way to revoke them from
        here: an admin revokes the application under Connected applications
        on calmo.cloud."""
        self._calmo_check_group('base.group_system')
        problems = []
        for account in self:
            problem = account.sudo()._calmo_unregister_webhooks()
            if problem:
                problems.append(problem)
            account._calmo_oauth_save(dict(OAUTH_SIGNED_OUT, state='disconnected', connected_at=False,
                                           connected_scopes=False))
            account.message_post(body=_("Disconnected from calmo.cloud by %s.", self.env.user.name))
        message = _(
            "The tokens are forgotten. Also revoke the application on calmo.cloud: API Tokens page, "
            "Connected applications.",
        )
        pages = [account._calmo_oauth_tokens_page() for account in self if account.panel_url]
        if pages:
            message = f"{message}\n{chr(10).join(pages)}"
        if problems:
            message = f"{message}\n{chr(10).join(problems)}"
        return self._calmo_notification(message, notification_type='warning')

    def action_sync_now(self):
        self._calmo_check_group('calmo_base.group_calmo_operator')
        self.check_access('read')
        problems = []
        for account in self.sudo():
            try:
                account_problems = account._sync_all()
            except CalmoApiError as error:
                raise UserError(str(error)) from error
            account._calmo_record_sync(account_problems)
            problems += account_problems
        if problems:
            return self._calmo_notification(
                _("The inventory is synchronized, except:\n%s", "\n".join(problems)), notification_type='warning',
            )
        return self._calmo_notification(_("The inventory is synchronized."))

    def action_generate_webhook_key(self):
        """Give the accounts a new webhook URL. The previous one stops
        working: the registered webhooks are moved to the new one, webhooks
        set up by hand must be changed in the panel."""
        self._calmo_check_group('base.group_system')
        problems = []
        for account in self:
            account.webhook_key = secrets.token_urlsafe(32)
            if account.sudo().webhook_ids.filtered('uuid'):
                problem = account.sudo()._calmo_register_webhooks()
                if problem:
                    problems.append(problem)
        if problems:
            return self._calmo_notification(
                _("The webhook URL is new, but the webhooks on calmo.cloud could not be moved to it:\n%s",
                  "\n".join(problems)),
                notification_type='warning',
            )
        return False

    def action_register_webhooks(self):
        """Register the webhooks of the accounts on calmo.cloud."""
        self._calmo_check_group('base.group_system')
        problems = []
        for account in self:
            problem = account.sudo()._calmo_register_webhooks()
            if problem:
                problems.append(problem)
        if problems:
            return self._calmo_notification(
                _("The instant updates are off:\n%s", "\n".join(problems)), notification_type='warning',
            )
        return self._calmo_notification(_("The webhooks are registered: changes on calmo.cloud now trigger the "
                                          "synchronization at once."))

    def action_unregister_webhooks(self):
        """Delete the webhooks Odoo registered for the accounts on calmo.cloud."""
        self._calmo_check_group('base.group_system')
        problems = []
        for account in self:
            problem = account.sudo()._calmo_unregister_webhooks()
            if problem:
                problems.append(problem)
        if problems:
            return self._calmo_notification("\n".join(problems), notification_type='warning')
        return self._calmo_notification(_("The webhooks are removed from calmo.cloud."))

    def action_ping_webhooks(self):
        """Have calmo.cloud send a test event to each registered webhook.

        calmo.cloud sends it while this request waits for its answer, so the
        test needs a second worker of this Odoo free to receive it."""
        self._calmo_check_group('base.group_system')
        lines = []
        delivered = True
        for account in self.sudo():
            webhooks = account.webhook_ids.filtered('uuid')
            if not webhooks:
                lines.append(_("%s: no webhook is registered.", account.name))
                delivered = False
                continue
            try:
                client = account._client()
            except (CalmoApiError, UserError) as error:
                lines.append(f"{account.name}: {error}")
                delivered = False
                continue
            for webhook in webhooks:
                delivered = webhook._calmo_ping(client) and delivered
            lines.append(account.instant_updates_ping or '')
        return self._calmo_notification(
            "\n".join(line for line in lines if line), notification_type='success' if delivered else 'warning',
        )

    # ------------------------------------------------------------------
    # Webhooks
    # ------------------------------------------------------------------
    # Odoo registers one webhook per source with calmo.cloud (``POST
    # /api/webhooks``, scope webhooks:write) and keeps the secret calmo.cloud
    # returns once. A delivery only triggers the synchronization early: its
    # payload is never applied.

    def _calmo_webhook_refusal(self, token=None):
        """Return why the account cannot register webhooks, or False.

        :param token: the ``token`` block of ``GET /api/team``, which tells
            the token's scopes and limits; without it, calmo.cloud decides
        """
        self.ensure_one()
        if not self._calmo_is_authenticated():
            return _("the account is not connected to calmo.cloud.")
        scopes = (token or {}).get('scopes')
        if isinstance(scopes, list) and not {WEBHOOKS_SCOPE, ALL_SCOPES} & set(scopes):
            return _(
                "the access to calmo.cloud does not include \"Manage webhooks\" (%s). Reconnect and approve it.",
                WEBHOOKS_SCOPE,
            )
        if any((token or {}).get(limit) is not None for limit in ('projects', 'services', 'servers')):
            return _(
                "the access to calmo.cloud is limited to some projects, Odoo services or servers, and calmo.cloud "
                "refuses webhooks to such an access: a webhook hears about the whole team.",
            )
        url = urlsplit(self.get_base_url())
        if not self._calmo_is_public_url(url):
            return _(
                "calmo.cloud only sends webhooks to a public https:// address, and this Odoo's address is %s.",
                self.get_base_url(),
            )
        return False

    @api.model
    def _calmo_is_public_url(self, url):
        """Tell whether calmo.cloud may send webhooks to ``url`` (a split
        URL), as far as this Odoo can tell without looking up its host:
        https, a host that is no local name and no private address, and a
        port calmo.cloud sends to. calmo.cloud checks it again."""
        host = (url.hostname or '').lower()
        try:
            port = url.port
        except ValueError:
            return False
        if url.scheme != 'https' or not host or ('.' not in host and ':' not in host):
            return False
        if host == 'localhost' or host.endswith(PRIVATE_HOST_SUFFIXES):
            return False
        if port and port not in WEBHOOK_PORTS and not 1024 <= port <= 65535:
            return False
        try:
            return ipaddress.ip_address(host).is_global
        except ValueError:
            return True

    def _calmo_register_webhooks_after_test(self, token):
        """Register the webhooks after a successful connection test, when
        the token may: webhooks are optional, so any failure is recorded on
        the account and returned, never raised.

        :param token: the ``token`` block of ``GET /api/team``
        :return: the failure to show, or False; a missing scope or an
            address calmo.cloud does not send to is only recorded
        """
        self.ensure_one()
        scopes = token.get('scopes')
        if not isinstance(scopes, list):
            # an older platform: it does not tell the scopes
            return False
        refusal = self._calmo_webhook_refusal(token)
        if refusal:
            self._calmo_record_webhooks(self._calmo_instant_updates_off(refusal))
            return False
        try:
            return self._calmo_register_webhooks(token)
        except UserError as error:
            # the account is being registered by another operation
            return str(error)

    @api.model
    def _calmo_instant_updates_off(self, reason):
        return _("Instant updates are off: %s", reason)

    def _calmo_record_webhooks(self, note):
        """Record the outcome of a registration or removal of webhooks."""
        self.ensure_one()
        self.write({'instant_updates_note': note or False, 'instant_updates_checked_at': fields.Datetime.now()})

    def _calmo_register_webhooks(self, token=None):
        """Register a webhook per source on calmo.cloud for the account's
        webhook URL, or check those registered (idempotent).

        The account is locked first, and every run writes it: a concurrent
        run waits or is refused, and one that started before this one
        committed fails on the changed row (repeatable read) and is run again
        by Odoo, then finds the webhooks registered here.

        :return: what failed, as a message, or False
        :raise UserError: when another operation holds the account
        """
        self.ensure_one()
        self._calmo_lock_for_platform_call()
        reason = self._calmo_webhook_refusal(token)
        problems = []
        if not reason:
            if not self.webhook_key:
                self.webhook_key = secrets.token_urlsafe(32)
            try:
                client = self._client()
            except CalmoApiError as error:
                reason = str(error)
        if not reason:
            for source, label in WEBHOOK_SOURCES:
                try:
                    with self.env.cr.savepoint():
                        self.env['calmo.account.webhook']._calmo_register(self, source, client)
                except CalmoApiError as error:
                    _logger.warning("Calmo: registering the %s webhook of account %s failed: %s",
                                    source, self.name, error)
                    problems.append(f"{label}: {error}")
            reason = "\n".join(problems)
        note = self._calmo_instant_updates_off(reason) if reason else False
        self._calmo_record_webhooks(note)
        return note

    def _calmo_webhook_connection(self):
        """Return a client to delete the webhooks Odoo registered with, made
        from the account's current address and credentials, or why there is
        none.

        :return: ``(client, problem)``, either of them None; both when no
            webhook is registered on calmo.cloud
        """
        self.ensure_one()
        account = self.sudo()
        if not account.webhook_ids.filtered('uuid'):
            return None, None
        if not account._calmo_is_authenticated():
            return None, _("the account is not connected to calmo.cloud.")
        try:
            return account._client(), None
        except (CalmoApiError, UserError) as error:
            return None, str(error)

    def _calmo_unregister_webhooks(self, connection=None):
        """Delete the webhooks Odoo registered on calmo.cloud and forget
        them. Best effort: a webhook that could not be deleted stays
        registered, and the failure is recorded on the account and returned.

        :param connection: what ``_calmo_webhook_connection`` returned
            before the address or the credentials changed; made now by default
        :return: what failed, as a message, or False
        """
        self.ensure_one()
        if not self.webhook_ids:
            return False
        client, problem = connection or self._calmo_webhook_connection()
        # never registered on calmo.cloud, or blanked in a neutralized copy
        self.webhook_ids.filtered(lambda webhook: not webhook.uuid).unlink()
        problems = [problem] if problem and self.webhook_ids else []
        for webhook in self.webhook_ids if client else ():
            try:
                with self.env.cr.savepoint():
                    webhook._calmo_unregister(client)
            except CalmoApiError as error:
                problems.append(f"{dict(WEBHOOK_SOURCES)[webhook.source]}: {error}")
        note = False
        if problems:
            note = _(
                "The webhooks of this Odoo could not be removed from calmo.cloud; delete them in the panel under "
                "Developer > Webhooks:\n%s", "\n".join(problems),
            )
            _logger.warning("Calmo: account %s: %s", self.name, note)
        self._calmo_record_webhooks(note)
        return note

    # ------------------------------------------------------------------
    # Synchronization
    # ------------------------------------------------------------------

    def _sync_all(self):
        """Mirror the inventory of the account.

        A record that cannot be mirrored does not stop the others.

        :return: the problems with single records, as messages
        """
        self.ensure_one()
        return (
            self._sync_team()
            + self._sync_projects()
            + self._sync_servers()
            + self._sync_services()
            + self._sync_provisioning_templates()
            + self._sync_provisionings()
        )

    def _calmo_record_sync(self, problems):
        self.write({'last_sync_at': fields.Datetime.now(), 'last_sync_error': "\n".join(problems) or False})

    def _sync_team(self):
        """Refresh the team's display values, its panel URL among them.
        The team's uuid is its identity: values of another team (a token
        replaced by one of another team) are not taken over."""
        team = self._client().get('team').get('data') or {}
        if self.team_uuid and team.get('uuid') and team['uuid'] != self.team_uuid:
            _logger.warning("Calmo: account %s mirrors team %s, but its token acts for team %s",
                            self.name, self.team_uuid, team['uuid'])
            return []
        self._calmo_store_team(team)
        return []

    def _sync_projects(self):
        return self._calmo_sync_collection('calmo.project', per_page=100)

    def _sync_servers(self):
        return self._calmo_sync_collection('calmo.server')

    def _sync_services(self):
        problems = self._calmo_sync_collection('calmo.service', per_page=100)
        self.env['calmo.server'].search([
            ('account_id', '=', self.id), ('partner_id', '=', False),
        ])._calmo_fill_partner()
        self._calmo_fill_panel_url()
        return problems

    def _calmo_fill_panel_url(self):
        """Fill in an empty panel URL from the platform hostnames.

        Only for a platform whose ``GET /api/team`` does not return
        ``panel_url`` yet (see ``_sync_team``). The platform domain of a
        server is ``<server slug>.<team slug>.<zone>`` and a service's
        platform hostname is ``<service slug>.<platform domain>``, so the
        slug is the label after the server's slug. The most frequent one
        wins, which leaves out a custom hostname that happens to contain a
        server's slug.
        """
        self.ensure_one()
        api_url = urlsplit(self.api_url or '')
        if self.panel_url or api_url.scheme != 'https':
            return
        slugs = Counter()
        services = self.env['calmo.service'].with_context(active_test=False).search([
            ('account_id', '=', self.id), ('is_shared', '=', False), ('server_id.slug', '!=', False),
        ])
        for service in services:
            marker = f'.{service.server_id.slug}.'
            for hostname in service.hostname_ids.mapped('name'):
                service_slug, found, domain = hostname.partition(marker)
                if found and service_slug and '.' in domain:
                    slugs[domain.split('.', 1)[0]] += 1
        if not slugs:
            return
        slug = slugs.most_common(1)[0][0]
        if re.fullmatch(r'[a-z0-9][a-z0-9-]*', slug):
            self.panel_url = f'https://{api_url.netloc}/admin/{slug}'

    def _sync_provisioning_templates(self):
        return self._calmo_sync_collection('calmo.provisioning.template')

    def _sync_provisionings(self):
        """Mirror the provisionings, newest first.

        A provisioning no longer changes once it has completed or failed,
        so the reading stops at a page that holds only provisionings already
        mirrored in one of these states: the older ones are known, and the
        running ones are polled apart. Each provisioning is mirrored on its
        own, since a transition runs hooks of other modules.
        """
        self.ensure_one()
        Provisioning = self.env['calmo.provisioning']
        problems = []
        for items in self._client().pages(Provisioning._calmo_api_path):
            items = [item for item in items if isinstance(item, dict) and item.get('uuid')]
            uuids = {item['uuid'] for item in items}
            over = Provisioning.search_count([
                ('account_id', '=', self.id), ('uuid', 'in', list(uuids)), ('state', 'in', ('completed', 'failed')),
            ])
            for item in items:
                try:
                    with self.env.cr.savepoint():
                        Provisioning._calmo_upsert_from_api(self, [item])
                except Exception as error:  # noqa: BLE001 - one provisioning must not stop the others
                    _logger.exception("Calmo: mirroring provisioning %s failed", item['uuid'])
                    message = str(error) or type(error).__name__
                    Provisioning._calmo_find(self, item['uuid']).write({'last_error': message})
                    problems.append(_("Provisioning %(uuid)s: %(error)s", uuid=item['uuid'], error=message))
            if uuids and over == len(uuids):
                break
        return problems

    def _calmo_sync_collection(self, model_name, per_page=None):
        """Mirror one resource collection of the platform: upsert what it
        lists and mark what it no longer has as gone.

        :return: the problems with single records, as messages
        """
        self.ensure_one()
        Model = self.env[model_name]
        # only some list endpoints take per_page; the others page by 15
        params = {'per_page': per_page} if per_page else None
        items = list(self._client().paginate(Model._calmo_api_path, params))
        Model._calmo_upsert_from_api(self, items)
        # A listing can miss a record that exists: pages shift when a record
        # is deleted meanwhile, and a record created from Odoo may be newer
        # than the listing. Each missing record is therefore asked for by
        # uuid and only a refusal marks it as gone: "not found", or
        # "forbidden" for a record the token no longer reaches (a share that
        # was revoked), since the listing just proved the token's scope.
        listed = {item.get('uuid') for item in items if isinstance(item, dict)}
        problems = []
        for record in Model._calmo_search_unlisted(self, listed):
            try:
                record._calmo_refresh(gone_statuses=(403, 404))
            except CalmoApiError as error:
                # left as it is: only a refusal proves that it is gone
                _logger.warning("Calmo: %s %s could not be checked: %s", model_name, record.uuid, error)
                problems.append(_("%(record)s could not be checked: %(error)s", record=record.display_name, error=error))
        return problems

    @api.model
    def _cron_sync_inventory(self):
        for account in self.search(self._calmo_authenticated_domain(('connected', 'expired'))):
            if not account._calmo_is_authenticated():
                # an expired sign-in: shown where the failed synchronizations are
                refusal = account._calmo_oauth_refusal()
                if account.last_sync_error != refusal:
                    account.last_sync_error = refusal
                    self.env.cr.commit()
                continue
            try:
                with self.env.cr.savepoint():
                    problems = account._sync_all()
            except Exception as error:  # noqa: BLE001 - one account must not stop the others
                if str(error) == account._calmo_oauth_refusal():
                    # the sign-in ended during this run: expected, already reported to the administrators
                    _logger.warning("Calmo: synchronization of account %s stopped: %s", account.name, error)
                else:
                    _logger.exception("Calmo: synchronization of account %s failed", account.name)
                account.last_sync_error = str(error) or type(error).__name__
            else:
                account._calmo_record_sync(problems)
            self.env.cr.commit()

    @api.model
    def _cron_poll_provisionings(self):
        provisionings = self.env['calmo.provisioning'].search([
            ('state', '=', 'running'), ('uuid', '!=', False),
            ('account_id', 'in', self.search(self._calmo_authenticated_domain()).ids),
        ])
        for provisioning in provisionings:
            try:
                with self.env.cr.savepoint():
                    provisioning._calmo_refresh()
            except Exception as error:  # noqa: BLE001 - one provisioning must not stop the others
                _logger.exception("Calmo: polling provisioning %s failed", provisioning.uuid)
                provisioning.last_error = str(error) or type(error).__name__
            self.env.cr.commit()
