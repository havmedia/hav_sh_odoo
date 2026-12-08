from odoo import _, api, fields, models


class CrmLead(models.Model):
    _inherit = 'crm.lead'

    calmo_service_ids = fields.One2many(
        'calmo.service', 'lead_id', string="Odoo Services", groups='calmo_base.group_calmo_user',
    )
    calmo_service_count = fields.Integer(
        string="Odoo Service Count", compute='_compute_calmo_service_count', groups='calmo_base.group_calmo_user',
    )

    @api.depends('calmo_service_ids')
    def _compute_calmo_service_count(self):
        counts = dict(self.env['calmo.service']._read_group(
            [('lead_id', 'in', self._origin.ids)], ['lead_id'], ['__count'],
        ))
        for lead in self:
            lead.calmo_service_count = counts.get(lead._origin, 0)

    def action_view_calmo_services(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('calmo_base.action_calmo_service')
        action['domain'] = [('lead_id', '=', self.id)]
        action['context'] = {
            'default_lead_id': self.id,
            'default_type': 'demo',
            'default_name': self.partner_name or self.partner_id.name or self.name,
            'default_description': _("Demo for the opportunity \"%s\".", self.name),
        }
        return action

    def _merge_dependences(self, opportunities):
        super()._merge_dependences(opportunities)
        # the merged opportunities are deleted: keep their services linked
        self.env['calmo.service'].sudo().with_context(active_test=False).search([
            ('lead_id', 'in', opportunities.ids),
        ]).write({'lead_id': self.id})
