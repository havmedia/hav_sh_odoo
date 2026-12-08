from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..lib.client import CalmoApiError


class CalmoServer(models.Model):
    _name = 'calmo.server'
    _inherit = ['mail.thread', 'calmo.mirror.mixin']
    _description = 'Calmo Cloud Server'
    _order = 'name, id'
    _calmo_api_path = 'servers'
    _calmo_panel_resource = 'servers'

    name = fields.Char(required=True, readonly=True)
    slug = fields.Char(readonly=True)
    description = fields.Text(readonly=True)
    active = fields.Boolean(default=True, readonly=True)
    ip = fields.Char(string="IP Address", readonly=True)
    port = fields.Integer(string="SSH Port", readonly=True)
    ssh_user = fields.Char(string="SSH User", readonly=True)
    is_reachable = fields.Boolean(string="Reachable", readonly=True, tracking=True)
    is_docker_installed = fields.Boolean(string="Docker Installed", readonly=True)
    database_postgres = fields.Boolean(string="PostgreSQL", readonly=True)
    database_postgres_running = fields.Boolean(string="PostgreSQL Running", readonly=True)
    proxy_traefik = fields.Boolean(string="Proxy", readonly=True)
    proxy_traefik_running = fields.Boolean(string="Proxy Running", readonly=True)
    monitoring_telegraf = fields.Boolean(string="Monitoring", readonly=True)
    monitoring_telegraf_running = fields.Boolean(string="Monitoring Running", readonly=True)
    system_only = fields.Boolean(readonly=True, help="The server never hosts an Odoo service.")
    is_ready_for_odoo = fields.Boolean(string="Ready for Odoo", readonly=True, tracking=True)
    is_compatible = fields.Boolean(string="Compatible", readonly=True)
    provision_status = fields.Char(readonly=True)
    service_ids = fields.One2many('calmo.service', 'server_id', string="Services")
    service_count = fields.Integer(compute='_compute_service_count')
    project_ids = fields.Many2many('calmo.project', string="Projects", compute='_compute_project_ids')
    partner_id = fields.Many2one(
        'res.partner', string="Customer", tracking=True, index=True,
        help="Filled from the projects on the server when they all belong to one customer.",
    )
    internal = fields.Boolean(string="Internal / not billed", tracking=True)
    platform_created_at = fields.Datetime(string="Created on Platform", readonly=True)
    platform_updated_at = fields.Datetime(string="Updated on Platform", readonly=True)

    @api.depends('service_ids')
    def _compute_service_count(self):
        for server in self:
            server.service_count = len(server.service_ids)

    @api.depends('service_ids.project_id')
    def _compute_project_ids(self):
        for server in self:
            server.project_ids = server.service_ids.project_id

    @api.model
    def _calmo_vals_from_api(self, account, data):
        vals = {'active': True}
        if data.get('name'):
            vals['name'] = data['name']
        for key, field in (
            ('slug', 'slug'), ('description', 'description'), ('ip', 'ip'),
            ('user', 'ssh_user'), ('provision_status', 'provision_status'),
        ):
            if key in data:
                vals[field] = data[key] or False
        if 'port' in data:
            vals['port'] = data['port'] if isinstance(data['port'], int) else 0
        for key in (
            'is_reachable', 'is_docker_installed', 'database_postgres', 'database_postgres_running',
            'proxy_traefik', 'proxy_traefik_running', 'monitoring_telegraf', 'monitoring_telegraf_running',
            'system_only', 'is_ready_for_odoo', 'is_compatible',
        ):
            if key in data:
                vals[key] = bool(data[key])
        if 'created_at' in data:
            vals['platform_created_at'] = self._calmo_to_datetime(data['created_at'])
        if 'updated_at' in data:
            vals['platform_updated_at'] = self._calmo_to_datetime(data['updated_at'])
        return vals

    def _calmo_fill_partner(self):
        """Take the customer from the server's projects when they agree."""
        for server in self.filtered(lambda server: not server.partner_id):
            partners = server.project_ids.partner_id
            if len(partners) == 1:
                server.partner_id = partners

    def action_refresh(self):
        self._calmo_check_group('calmo_base.group_calmo_operator')
        self.check_access('read')
        try:
            self.sudo().filtered('uuid')._calmo_refresh()
        except CalmoApiError as error:
            raise UserError(str(error)) from error
        return self._calmo_notification(_("The server data is up to date."))

    def action_view_services(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('calmo_base.action_calmo_service')
        action['domain'] = [('server_id', '=', self.id)]
        action['context'] = {'default_server_id': self.id, 'default_account_id': self.account_id.id}
        return action
