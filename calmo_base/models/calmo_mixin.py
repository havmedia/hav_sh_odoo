import logging
import re
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

import psycopg2.errors

from odoo import _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import SQL, mute_logger

from ..lib.client import CalmoApiError

_logger = logging.getLogger(__name__)

# what a uuid may contain: it becomes a segment of the request's URL
UUID_RE = re.compile(r'[A-Za-z0-9_-]+')


class CalmoMixin(models.AbstractModel):
    _name = 'calmo.mixin'
    _description = 'Calmo Cloud Mixin'

    def _calmo_check_group(self, xmlid):
        """Raise unless the caller belongs to the group ``xmlid``.

        A superuser environment passes, so that scheduled actions and
        automation rules keep working.
        """
        if not self.env.su and not self.env.user.has_group(xmlid):
            group = self.env.ref(xmlid).sudo()
            raise AccessError(_("This action requires the access right \"%s\".", group.full_name))

    def _calmo_is_administrator(self):
        """Tell whether the caller may read the API token, and so decide
        where it is sent and which records of the platform it reaches."""
        return self.env.su or self.env.user.has_group('base.group_system')

    def _calmo_without_defaults(self, field_names):
        """Return ``self`` in a context that gives no default to ``field_names``."""
        keys = {f'default_{name}' for name in field_names}
        return self.with_context({key: value for key, value in self.env.context.items() if key not in keys})

    @api.model
    def _calmo_notification(self, message, notification_type='success'):
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': _("Calmo Cloud"),
                'message': message,
                'type': notification_type,
                'sticky': notification_type != 'success',
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }

    @api.model
    def _calmo_to_datetime(self, value):
        """Convert an ISO 8601 timestamp of the API to a naive UTC datetime."""
        if not value or not isinstance(value, str):
            return False
        try:
            moment = datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return False
        if moment.tzinfo:
            moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
        return moment.replace(microsecond=0)

    def _calmo_lock_for_platform_call(self):
        """Lock the records, so that two concurrent clicks cannot both send
        the same request to the platform."""
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute(SQL(
                    "SELECT id FROM %s WHERE id IN %s FOR UPDATE NOWAIT",
                    SQL.identifier(self._table), tuple(self.ids),
                ), log_exceptions=False)
        except psycopg2.errors.LockNotAvailable:
            raise UserError(_("This record is being processed by someone else. Try again in a moment.")) from None


class CalmoMirrorMixin(models.AbstractModel):
    """Records that mirror a resource of the platform, matched by uuid."""
    _name = 'calmo.mirror.mixin'
    _inherit = ['calmo.mixin']
    _description = 'Calmo Cloud Mirrored Record'

    # path of the resource collection in the API
    _calmo_api_path = None
    # slug of the resource in the platform's admin panel, if it has one
    _calmo_panel_resource = None
    # Fields that only the platform's answers set, as superuser. They decide
    # which record of the platform an action reaches with the account's
    # token and whether it is allowed; ``readonly`` protects them in views
    # only. Administrators may correct them.
    _calmo_platform_fields = ('uuid',)

    account_id = fields.Many2one(
        'calmo.account', string="Account", required=True, index=True, ondelete='restrict',
        default=lambda self: self.env['calmo.account']._default_account(),
    )
    uuid = fields.Char(string="UUID", readonly=True, copy=False, index=True)
    account_panel_url = fields.Char(related='account_id.panel_url')

    _sql_constraints = [
        ('account_uuid_uniq', 'unique(account_id, uuid)', "This record of the platform is already mirrored."),
    ]

    @api.model_create_multi
    def create(self, vals_list):
        if not self._calmo_is_administrator():
            for vals in vals_list:
                self._calmo_check_platform_values(vals)
                self._calmo_check_account_access(vals)
            self = self._calmo_without_defaults(self._calmo_platform_fields)
        return super().create(vals_list)

    def write(self, vals):
        if not self._calmo_is_administrator():
            self._calmo_check_platform_values(vals)
            self._calmo_check_account_access(vals)
        if 'account_id' in vals and any(record.uuid and record.account_id.id != vals['account_id'] for record in self):
            raise UserError(_("A record of the platform cannot be moved to another account."))
        return super().write(vals)

    def _calmo_check_platform_values(self, vals):
        protected = [name for name in self._calmo_platform_fields if name in vals]
        if protected:
            raise AccessError(_(
                "Only the platform sets these values: %s",
                ", ".join(self._fields[name]._description_string(self.env) for name in protected),
            ))

    @api.model
    def _calmo_check_account_access(self, vals):
        # the user acts with the account's token: it must be one of theirs
        if vals.get('account_id'):
            self.env['calmo.account'].browse(vals['account_id']).check_access('read')

    @api.model
    def _calmo_resource_path(self, uuid, *parts):
        """Return the API path of the record ``uuid`` of the platform,
        followed by ``parts``."""
        if not UUID_RE.fullmatch(uuid or ''):
            raise UserError(_("%s is not an identifier of the platform.", uuid))
        return '/'.join((self._calmo_api_path, uuid, *parts))

    # ------------------------------------------------------------------
    # Links to the platform's admin panel
    # ------------------------------------------------------------------
    # The panel addresses records by an internal id that the API does not
    # expose, so a link opens the resource's list searched by name. Its
    # search is a query parameter of the list page (Filament's
    # ``?search=``).

    def _calmo_panel_url(self):
        """Return the address of the panel's list of this kind of record,
        searched by the record's name, or False without a panel URL."""
        self.ensure_one()
        panel_url = self.account_id.sudo().panel_url
        if not panel_url or not self._calmo_panel_resource:
            return False
        query = urlencode({'search': self.name}, quote_via=quote)
        return f"{panel_url.rstrip('/')}/{self._calmo_panel_resource}?{query}"

    def action_open_on_platform(self):
        self._calmo_check_group('calmo_base.group_calmo_user')
        self.ensure_one()
        self.check_access('read')
        url = self._calmo_panel_url()
        if not url:
            raise UserError(_("Enter the calmo.cloud panel URL on the account %s first.", self.account_id.display_name))
        return {'type': 'ir.actions.act_url', 'url': url, 'target': 'new'}

    # ------------------------------------------------------------------
    # Creation on the platform vs. synchronization
    # ------------------------------------------------------------------
    # A record created from Odoo gets its uuid from the platform's answer. A
    # synchronization running at that moment would see the new uuid on the
    # platform, not find it in Odoo and create a second record. The creating
    # transaction therefore takes a shared advisory lock before it calls the
    # platform and keeps it until it commits; the synchronization creates
    # nothing while that lock is held. A creation committed after the
    # synchronization started is invisible to it, but then its insert meets
    # the unique constraint, which _calmo_create_from_api tolerates.

    @api.model
    def _calmo_creation_lock_key(self, account):
        return f'calmo_creation:{self._name}:{account.id}'

    @api.model
    def _calmo_lock_creation(self, account):
        self.env.cr.execute(SQL(
            "SELECT pg_advisory_xact_lock_shared(hashtext(%s))",
            self._calmo_creation_lock_key(account),
        ))

    @api.model
    def _calmo_creation_in_flight(self, account):
        # The probe releases the lock at once: keeping it would make a user's
        # creation wait for the end of the synchronization.
        key = self._calmo_creation_lock_key(account)
        self.env.cr.execute(SQL(
            """SELECT CASE WHEN pg_try_advisory_lock(hashtext(%s))
                           THEN pg_advisory_unlock(hashtext(%s))
                           ELSE false END""",
            key, key,
        ))
        return not self.env.cr.fetchone()[0]

    # ------------------------------------------------------------------
    # API payload -> records
    # ------------------------------------------------------------------

    @api.model
    def _calmo_vals_from_api(self, account, data):
        """Map one item of the API to field values. Only keys present in
        ``data`` are mapped, so partial payloads never erase anything."""
        return {}

    @api.model
    def _calmo_create_vals_from_api(self, account, data):
        """Return the values of a new record, or nothing when the item
        cannot be mirrored."""
        vals = self._calmo_vals_from_api(account, data)
        vals.update(account_id=account.id, uuid=data['uuid'])
        if 'name' in self._fields:
            vals.setdefault('name', data['uuid'])
        return vals

    @api.model
    def _calmo_find(self, account, uuid):
        if not uuid:
            return self.browse()
        return self.with_context(active_test=False).search([
            ('account_id', '=', account.id), ('uuid', '=', uuid),
        ], limit=1)

    @api.model
    def _calmo_find_or_fetch(self, account, uuid):
        """Return the record mirroring ``uuid``, reading it from the platform
        when it is not mirrored yet."""
        record = self._calmo_find(account, uuid)
        if record or not uuid:
            return record
        try:
            data = account._client().get(self._calmo_resource_path(uuid)).get('data')
        except CalmoApiError as error:
            if error.not_found:
                return self.browse()
            raise
        return self._calmo_upsert_from_api(account, [data])

    @api.model
    def _calmo_upsert_from_api(self, account, items):
        """Create or update the records of ``account`` described by the API
        ``items`` and return them.

        Mirroring is done as superuser: what the platform says is recorded
        whatever the access rights of the user who triggered it.
        """
        Model = self.sudo().with_context(active_test=False)
        items = [item for item in items if isinstance(item, dict) and item.get('uuid')]
        existing = {
            record.uuid: record
            for record in Model.search([
                ('account_id', '=', account.id),
                ('uuid', 'in', [item['uuid'] for item in items]),
            ])
        }
        for item in items:
            record = existing.get(item['uuid'])
            if record:
                record._calmo_write_from_api(item)
            else:
                existing[item['uuid']] = Model._calmo_create_from_api(account, item)
        return self.browse([record.id for record in existing.values() if record])

    @api.model
    def _calmo_create_from_api(self, account, data):
        if self._calmo_creation_in_flight(account):
            _logger.info("Calmo: %s %s is being created from Odoo, left to the next synchronization",
                         self._name, data['uuid'])
            account._calmo_trigger_sync(delay_minutes=1)
            return self.browse()
        vals = self._calmo_create_vals_from_api(account, data)
        if not vals:
            return self.browse()
        try:
            # the violation below is expected: it must not be logged as an error
            with self.env.cr.savepoint(), mute_logger('odoo.sql_db'):
                return self.with_context(mail_create_nolog=True, mail_create_nosubscribe=True).create(vals)
        except psycopg2.errors.UniqueViolation:
            # Committed by another transaction after this one started: the
            # row is invisible here and the next synchronization updates it.
            _logger.info("Calmo: %s %s was created concurrently", self._name, data['uuid'])
            return self.browse()

    def _calmo_write_from_api(self, data):
        self.ensure_one()
        vals = self._calmo_vals_from_api(self.account_id, data)
        if vals:
            self._calmo_write_changes(vals)

    def _calmo_write_changes(self, vals):
        """Write only the values that differ, to keep the chatter and the
        modification date meaningful."""
        self.ensure_one()
        changes = {
            name: value for name, value in vals.items()
            if isinstance(value, list)
            or self._fields[name].convert_to_write(self[name], self) != value
        }
        if changes:
            self.write(changes)

    # ------------------------------------------------------------------
    # Records the platform no longer has
    # ------------------------------------------------------------------

    @api.model
    def _calmo_search_unlisted(self, account, uuids):
        """Return the living records of ``account`` that a full listing of
        the platform did not contain. Records without uuid were never on the
        platform and are left alone."""
        return self.search([
            ('account_id', '=', account.id),
            ('uuid', '!=', False),
            ('uuid', 'not in', list(uuids)),
        ])

    def _calmo_mark_gone(self):
        self.write({'active': False})

    def _calmo_refresh(self, gone_statuses=(404,)):
        """Read the records from the platform again. A record the platform
        answers with one of ``gone_statuses`` is marked as gone."""
        for record in self:
            try:
                data = record.account_id._client().get(record._calmo_resource_path(record.uuid)).get('data')
            except CalmoApiError as error:
                if error.status not in gone_statuses:
                    raise
                record._calmo_mark_gone()
            else:
                record._calmo_write_from_api(data or {})
