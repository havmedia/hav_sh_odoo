from odoo import api, fields, models


class CalmoProject(models.Model):
    _name = 'calmo.project'
    _inherit = ['mail.thread', 'calmo.mirror.mixin']
    _description = 'Calmo Cloud Project'
    _order = 'name, id'
    _calmo_api_path = 'projects'
    _calmo_panel_resource = 'projects'

    name = fields.Char(required=True, readonly=True)
    active = fields.Boolean(default=True, readonly=True)
    partner_id = fields.Many2one('res.partner', string="Customer", tracking=True, index=True)
    service_ids = fields.One2many('calmo.service', 'project_id', string="Services")
    service_count = fields.Integer(compute='_compute_service_count')
    server_ids = fields.Many2many('calmo.server', string="Servers", compute='_compute_server_ids')
    platform_created_at = fields.Datetime(string="Created on Platform", readonly=True)
    platform_updated_at = fields.Datetime(string="Updated on Platform", readonly=True)

    @api.depends('service_ids')
    def _compute_service_count(self):
        for project in self:
            project.service_count = len(project.service_ids)

    @api.depends('service_ids.server_id')
    def _compute_server_ids(self):
        for project in self:
            project.server_ids = project.service_ids.server_id

    @api.model
    def _calmo_vals_from_api(self, account, data):
        vals = {'active': True}
        if data.get('name'):
            vals['name'] = data['name']
        if 'created_at' in data:
            vals['platform_created_at'] = self._calmo_to_datetime(data['created_at'])
        if 'updated_at' in data:
            vals['platform_updated_at'] = self._calmo_to_datetime(data['updated_at'])
        return vals

    def action_view_services(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('calmo_base.action_calmo_service')
        action['domain'] = [('project_id', '=', self.id)]
        action['context'] = {'default_project_id': self.id, 'default_account_id': self.account_id.id}
        return action
