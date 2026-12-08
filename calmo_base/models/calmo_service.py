import logging
import re

from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..lib.client import CalmoApiError

_logger = logging.getLogger(__name__)

SERVICE_TYPES = [
    ('live', "Live"),
    ('test', "Test"),
    ('demo', "Demo"),
    ('copy', "Copy"),
    ('preview', "Preview"),
    ('sandbox', "Sandbox"),
    ('other', "Other"),
]
# the types the platform creates on request; the others are made by the platform itself
CREATABLE_TYPES = ('live', 'test', 'demo')
MODULE_NAME_RE = re.compile(r'^[a-z0-9_]+$')


class CalmoService(models.Model):
    _name = 'calmo.service'
    _inherit = ['mail.thread', 'calmo.mirror.mixin']
    _description = 'Calmo Cloud Odoo Service'
    _order = 'name, id'
    _calmo_api_path = 'service-odoo'
    _calmo_panel_resource = 'service-odoos'
    _calmo_platform_fields = ('uuid', 'state')

    name = fields.Char(required=True, tracking=True)
    description = fields.Text()
    active = fields.Boolean(default=True)
    state = fields.Selection([
        ('draft', "Draft"),
        ('requested', "Requested"),
        ('active', "Active"),
        ('deletion_requested', "Deletion Requested"),
        ('deleted', "Deleted"),
    ], default='draft', required=True, readonly=True, copy=False, tracking=True)
    type = fields.Selection(SERVICE_TYPES, required=True, default='demo')
    version = fields.Char(string="Odoo Version", help="For example 20.0")
    is_running = fields.Boolean(string="Running", readonly=True, copy=False, tracking=True)
    admin_user = fields.Char(string="Admin Login")
    initial_modules = fields.Char(help="Technical names of the modules to install on creation, separated by commas.")
    server_id = fields.Many2one(
        'calmo.server', string="Server", index=True, ondelete='restrict',
        domain="[('account_id', '=', account_id), ('is_ready_for_odoo', '=', True)]",
    )
    project_id = fields.Many2one(
        'calmo.project', string="Project", index=True, ondelete='restrict',
        domain="[('account_id', '=', account_id)]",
    )
    new_project_name = fields.Char(
        copy=False, help="Creates a project with this name on the platform instead of using an existing one.",
    )
    partner_id = fields.Many2one(
        'res.partner', string="Customer", related='project_id.partner_id', store=True, index=True,
    )
    hostname_ids = fields.One2many('calmo.service.hostname', 'service_id', string="Hostnames", readonly=True, copy=False)
    primary_hostname = fields.Char(compute='_compute_primary_hostname', store=True)
    url = fields.Char(string="URL", compute='_compute_url')
    is_shared = fields.Boolean(string="Shared by Another Team", readonly=True, copy=False)
    is_neutralized = fields.Boolean(string="Neutralized", readonly=True, copy=False)
    mail_catcher = fields.Boolean(readonly=True, copy=False)
    modules_upgrade_due = fields.Boolean(string="Module Upgrade Due", readonly=True, copy=False)
    odoo_image_tag = fields.Char(string="Pinned Odoo Image", readonly=True, copy=False)
    python_version = fields.Char(readonly=True, copy=False)
    backup_frequency = fields.Char(readonly=True, copy=False)
    last_backup_at = fields.Datetime(string="Last Backup", readonly=True, copy=False)
    platform_created_at = fields.Datetime(string="Created on Platform", readonly=True, copy=False)
    platform_updated_at = fields.Datetime(string="Updated on Platform", readonly=True, copy=False)
    platform_deleted_at = fields.Datetime(string="Deleted on Platform", readonly=True, copy=False)
    last_error = fields.Text(readonly=True, copy=False)

    @api.depends('hostname_ids.name', 'hostname_ids.sequence')
    def _compute_primary_hostname(self):
        for service in self:
            service.primary_hostname = service.hostname_ids.sorted('sequence')[:1].name

    @api.depends('primary_hostname')
    def _compute_url(self):
        for service in self:
            service.url = f'https://{service.primary_hostname}' if service.primary_hostname else False

    @api.constrains('initial_modules')
    def _check_initial_modules(self):
        # only what Odoo is about to send is checked: mirrored values are the platform's
        for service in self.filtered(lambda service: service.state == 'draft'):
            service._calmo_initial_modules()

    @api.ondelete(at_uninstall=False)
    def _unlink_except_on_platform(self):
        if any(service.state not in ('draft', 'deleted') for service in self):
            raise UserError(_("A service that exists on the platform cannot be deleted in Odoo. Request its deletion instead."))

    def _calmo_initial_modules(self):
        self.ensure_one()
        modules = [name.strip() for name in (self.initial_modules or '').split(',') if name.strip()]
        invalid = [name for name in modules if not MODULE_NAME_RE.match(name)]
        if invalid:
            raise ValidationError(_("These are not technical module names: %s", ', '.join(invalid)))
        return modules

    # ------------------------------------------------------------------
    # API payload -> records
    # ------------------------------------------------------------------

    @api.model
    def _calmo_vals_from_api(self, account, data):
        vals = {'active': True, 'platform_deleted_at': False}
        if data.get('name'):
            vals['name'] = data['name']
        for key, field in (
            ('description', 'description'), ('version', 'version'), ('admin_user', 'admin_user'),
            ('python_version', 'python_version'), ('odoo_image_tag', 'odoo_image_tag'),
        ):
            if key in data:
                vals[field] = data[key] or False
        if 'type' in data:
            known_types = {value for value, _label in SERVICE_TYPES}
            vals['type'] = data['type'] if data['type'] in known_types else 'other'
        for key in ('is_running', 'is_shared', 'is_neutralized', 'mail_catcher', 'modules_upgrade_due'):
            if key in data:
                vals[key] = bool(data[key])
        if 'initial_modules' in data:
            modules = data['initial_modules']
            vals['initial_modules'] = ','.join(map(str, modules)) if isinstance(modules, list) and modules else False
        if 'server_uuid' in data:
            vals['server_id'] = self.env['calmo.server']._calmo_find(account, data['server_uuid']).id
        if 'project_uuid' in data:
            Project = self.env['calmo.project']
            project = Project._calmo_find(account, data['project_uuid'])
            if data['project_uuid'] and not project:
                project = Project._calmo_upsert_from_api(account, [{
                    'uuid': data['project_uuid'],
                    'name': data.get('project_name'),
                }])
            vals['project_id'] = project.id
        if isinstance(data.get('hostnames'), list):
            vals['hostname_ids'] = [Command.clear()] + [
                Command.create({'name': name, 'sequence': sequence})
                for sequence, name in enumerate(data['hostnames']) if name
            ]
        if isinstance(data.get('backup_configurations'), list):
            configurations = [config for config in data['backup_configurations'] if isinstance(config, dict)]
            primary = next((config for config in configurations if config.get('is_primary')), {})
            backups = [self._calmo_to_datetime(config.get('last_backup_at')) for config in configurations]
            vals['backup_frequency'] = primary.get('frequency') or False
            vals['last_backup_at'] = max(filter(None, backups), default=False)
        if 'created_at' in data:
            vals['platform_created_at'] = self._calmo_to_datetime(data['created_at'])
        if 'updated_at' in data:
            vals['platform_updated_at'] = self._calmo_to_datetime(data['updated_at'])
        return vals

    @api.model
    def _calmo_create_vals_from_api(self, account, data):
        return dict(super()._calmo_create_vals_from_api(account, data), state='active')

    def _calmo_write_from_api(self, data):
        self.ensure_one()
        vals = self._calmo_vals_from_api(self.account_id, data)
        if 'hostname_ids' in vals and self.hostname_ids.sorted('sequence').mapped('name') == [
            name for name in data['hostnames'] if name
        ]:
            del vals['hostname_ids']
        # the platform has the service: it was restored, or missed by a listing
        if self.state in ('deleted', 'deletion_requested'):
            vals['state'] = 'active'
        elif self.state == 'requested':
            vals.update(self._calmo_first_deployment_vals(vals.get('is_running', self.is_running)))
        self._calmo_write_changes(vals)

    def _calmo_first_deployment_vals(self, is_running):
        """Return the values that end the state 'requested' of a service
        created from Odoo: once it runs, or once the platform has finished
        working on it without getting it to run."""
        self.ensure_one()
        if is_running:
            return {'state': 'active'}
        try:
            body = self.account_id._client().get(self._calmo_resource_path(self.uuid, 'operations'))
        except CalmoApiError as error:
            _logger.warning("Calmo: the operations of service %s could not be read: %s", self.uuid, error)
            return {}
        operations = [operation for operation in body.get('data') or [] if isinstance(operation, dict)]
        # without any operation the first deployment is still queued
        if body.get('busy') or not operations:
            return {}
        vals = {'state': 'active'}
        # newest first
        if operations[0].get('status') == 'error':
            vals['last_error'] = _(
                "The operation \"%s\" failed on the platform. Its log on the platform tells why.",
                operations[0].get('name') or _("unknown"),
            )
        return vals

    @api.model
    def _calmo_search_unlisted(self, account, uuids):
        return self.with_context(active_test=False).search([
            ('account_id', '=', account.id),
            ('uuid', '!=', False),
            ('uuid', 'not in', list(uuids)),
            ('state', 'in', ('requested', 'active', 'deletion_requested')),
        ])

    def _calmo_mark_gone(self):
        self.write({
            'state': 'deleted',
            'active': False,
            'is_running': False,
            'platform_deleted_at': fields.Datetime.now(),
        })

    # ------------------------------------------------------------------
    # Creation on the platform
    # ------------------------------------------------------------------

    def action_create_on_platform(self):
        """Create the draft services on the platform.

        Called by a user, a failure raises. Called as superuser (automation
        rule), it is recorded on the service and False is returned instead.
        """
        self._calmo_check_group('calmo_base.group_calmo_operator')
        if not self.env.su and len(self) > 1:
            # a failure raises and would roll back the services already created
            raise UserError(_("Create one service on the platform at a time."))
        created = True
        for service in self:
            try:
                service._calmo_create_on_platform()
            except (CalmoApiError, UserError) as error:
                if not self.env.su:
                    if isinstance(error, CalmoApiError):
                        raise UserError(service._calmo_creation_error(error)) from error
                    raise
                message = service._calmo_creation_error(error)
                service.last_error = message
                service.message_post(body=_("The service could not be created on the platform: %s", message))
                created = False
        return created

    def _calmo_creation_error(self, error):
        if getattr(error, 'unknown_outcome', False):
            return _(
                "%(error)s\nThe service may have been created nevertheless. "
                "Synchronize the inventory and check before trying again.",
                error=error,
            )
        return str(error)

    def _calmo_create_on_platform(self):
        self.ensure_one()
        self._calmo_lock_for_platform_call()
        if self.state != 'draft' or self.uuid:
            raise UserError(_("The service %s was already created on the platform.", self.name))
        if self.type not in CREATABLE_TYPES:
            raise UserError(_("Only live, test and demo services can be created from Odoo."))
        if self.type not in ('demo', 'test'):
            self._calmo_check_group('calmo_base.group_calmo_manager')
        account = self.account_id
        payload = self._calmo_prepare_creation(account)
        self._calmo_lock_creation(account)
        data = account._client().post(self._calmo_api_path, json=payload).get('data') or {}
        if not data.get('uuid'):
            raise CalmoApiError(_("The platform's answer names no service."), unknown_outcome=True)
        vals = self._calmo_vals_from_api(account, data)
        vals.update(
            uuid=data['uuid'],
            state='active' if data.get('is_running') else 'requested',
            new_project_name=False,
            last_error=False,
        )
        self.sudo().write(vals)

    def _calmo_prepare_creation(self, account):
        self.ensure_one()
        is_demo = self.type == 'demo'
        server = self.server_id or (is_demo and account.demo_server_id)
        version = self.version or (is_demo and account.demo_version)
        if not server or not server.uuid:
            raise UserError(_("Choose the server the service %s is created on.", self.name))
        if not version:
            raise UserError(_("Choose the Odoo version of the service %s.", self.name))
        payload = {
            'name': self.name,
            'version': version,
            'type': self.type,
            'server_uuid': server.uuid,
        }
        if self.description:
            payload['description'] = self.description
        if self.project_id:
            payload['project_uuid'] = self.project_id.uuid
        elif self.new_project_name:
            payload['new_project_name'] = self.new_project_name
        modules = self._calmo_initial_modules()
        if modules:
            payload['initial_modules'] = modules
        if self.admin_user:
            payload['admin_user'] = self.admin_user
        return payload

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    def _calmo_operate(self, operation, note):
        for service in self:
            if not service.uuid or service.state not in ('requested', 'active'):
                raise UserError(_("The service %s does not exist on the platform.", service.name))
            try:
                service.account_id._client().post(service._calmo_resource_path(service.uuid, operation))
            except CalmoApiError as error:
                if error.status == 409:
                    raise UserError(_(
                        "The service %(service)s is busy: %(error)s Try again in a moment.",
                        service=service.name, error=error,
                    )) from error
                raise UserError(str(error)) from error
            service.message_post(body=note)
        self.env['calmo.account']._calmo_trigger_sync(delay_minutes=1)

    def action_start(self):
        self._calmo_check_group('calmo_base.group_calmo_operator')
        self._calmo_operate('start', _("Start requested."))
        return self._calmo_notification(_("The start was requested."))

    def action_stop(self):
        self._calmo_check_group('calmo_base.group_calmo_operator')
        self._calmo_operate('stop', _("Stop requested."))
        return self._calmo_notification(_("The stop was requested."))

    def action_restart(self):
        self._calmo_check_group('calmo_base.group_calmo_operator')
        self._calmo_operate('restart', _("Restart requested."))
        return self._calmo_notification(_("The restart was requested."))

    def action_backup(self):
        self._calmo_check_group('calmo_base.group_calmo_operator')
        self._calmo_operate('create-backup', _("Backup requested."))
        return self._calmo_notification(_("The backup was requested."))

    def action_refresh(self):
        self._calmo_check_group('calmo_base.group_calmo_operator')
        self.check_access('read')
        try:
            self.sudo().filtered('uuid')._calmo_refresh()
        except CalmoApiError as error:
            raise UserError(str(error)) from error
        return self._calmo_notification(_("The service data is up to date."))

    def action_request_deletion(self):
        self._calmo_check_group('calmo_base.group_calmo_manager')
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _("Delete Service"),
            'res_model': 'calmo.service.delete.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {'default_service_id': self.id},
        }

    def _calmo_delete_on_platform(self):
        self.ensure_one()
        if not self.uuid or self.state not in ('requested', 'active'):
            raise UserError(_("The service %s does not exist on the platform.", self.name))
        try:
            self.account_id._client().delete(self._calmo_resource_path(self.uuid))
        except CalmoApiError as error:
            if not error.not_found:
                raise UserError(str(error)) from error
            self.sudo()._calmo_mark_gone()
        else:
            self.sudo().write({'state': 'deletion_requested', 'is_running': False})
        self.message_post(body=_("Deletion requested."))

    def action_open_url(self):
        self.ensure_one()
        if not self.url:
            raise UserError(_("The service %s has no hostname yet.", self.name))
        return {'type': 'ir.actions.act_url', 'url': self.url, 'target': 'new'}


class CalmoServiceHostname(models.Model):
    _name = 'calmo.service.hostname'
    _description = 'Calmo Cloud Service Hostname'
    _order = 'sequence, id'

    service_id = fields.Many2one('calmo.service', string="Service", required=True, index=True, ondelete='cascade')
    name = fields.Char(string="Hostname", required=True)
    sequence = fields.Integer(default=10)
