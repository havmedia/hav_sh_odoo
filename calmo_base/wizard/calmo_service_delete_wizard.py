from odoo import _, fields, models
from odoo.exceptions import UserError


class CalmoServiceDeleteWizard(models.TransientModel):
    _name = 'calmo.service.delete.wizard'
    _inherit = ['calmo.mixin']
    _description = 'Calmo Cloud Service Deletion'

    service_id = fields.Many2one('calmo.service', string="Service", required=True, readonly=True, ondelete='cascade')
    service_name = fields.Char(related='service_id.name')
    service_url = fields.Char(related='service_id.url')
    confirmation = fields.Char(string="Service Name", help="Type the name of the service to confirm its deletion.")

    def action_confirm(self):
        self._calmo_check_group('calmo_base.group_calmo_manager')
        self.ensure_one()
        if (self.confirmation or '').strip() != self.service_id.name.strip():
            raise UserError(_("The name you typed does not match the name of the service."))
        self.service_id._calmo_delete_on_platform()
        return {'type': 'ir.actions.act_window_close'}
