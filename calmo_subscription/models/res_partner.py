from odoo import fields, models


class ResPartner(models.Model):
    _inherit = 'res.partner'

    calmo_hosting_count = fields.Integer(
        string="Hosting", compute='_compute_calmo_hosting_count', groups='calmo_base.group_calmo_user',
        help="Servers and Odoo services of the customer on calmo.cloud.",
    )

    def _calmo_hosting_domain(self):
        self.ensure_one()
        return [('partner_id', 'child_of', self.commercial_partner_id.id)]

    def _compute_calmo_hosting_count(self):
        Server = self.env['calmo.server']
        Service = self.env['calmo.service']
        for partner in self:
            if not partner.id:
                partner.calmo_hosting_count = 0
                continue
            domain = partner._calmo_hosting_domain()
            partner.calmo_hosting_count = Server.search_count(domain) + Service.search_count(domain)

    def action_view_calmo_hosting(self):
        """Open the customer's servers, or its services when it has no
        server of its own (e.g. demos on a shared server)."""
        self.ensure_one()
        domain = self._calmo_hosting_domain()
        xmlid = 'calmo_base.action_calmo_server' if self.env['calmo.server'].search_count(domain, limit=1) \
            else 'calmo_base.action_calmo_service'
        action = self.env['ir.actions.act_window']._for_xml_id(xmlid)
        action['domain'] = domain
        action['context'] = {'create': False}
        return action
