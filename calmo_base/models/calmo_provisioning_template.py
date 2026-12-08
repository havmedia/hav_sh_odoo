from odoo import api, fields, models


class CalmoProvisioningTemplate(models.Model):
    _name = 'calmo.provisioning.template'
    _inherit = ['calmo.mirror.mixin']
    _description = 'Calmo Cloud Provisioning Template'
    _order = 'name, id'
    _calmo_api_path = 'provisioning-templates'
    _calmo_panel_resource = 'provisioning-templates'

    name = fields.Char(required=True, readonly=True)
    description = fields.Text(readonly=True)
    active = fields.Boolean(default=True, readonly=True)
    odoo_version = fields.Char(readonly=True)
    odoo_type = fields.Char(readonly=True)
    cloud_location = fields.Char(readonly=True)
    cloud_server_type = fields.Char(readonly=True)
    project_placement = fields.Char(
        readonly=True,
        help="What the platform does with the project of a provisioning: "
             "\"new\" creates one named after the customer, \"existing\" uses the template's project, "
             "\"ask\" expects every order to name one.",
    )
    asks_for_project = fields.Boolean(readonly=True, help="An order from this template must name its project.")

    @api.model
    def _calmo_vals_from_api(self, account, data):
        vals = {'active': True}
        if data.get('name'):
            vals['name'] = data['name']
        for key in ('description', 'odoo_version', 'odoo_type', 'cloud_location', 'cloud_server_type', 'project_placement'):
            if key in data:
                vals[key] = data[key] or False
        if 'asks_for_project' in data:
            vals['asks_for_project'] = bool(data['asks_for_project'])
        return vals
