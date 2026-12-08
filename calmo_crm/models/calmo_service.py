from odoo import fields, models


class CalmoService(models.Model):
    _inherit = 'calmo.service'

    lead_id = fields.Many2one(
        'crm.lead', string="Opportunity", index=True, ondelete='set null', tracking=True,
    )
    legacy_record_id = fields.Integer(
        string="Legacy HAV.sh Record ID", readonly=True, copy=False,
        help="Set when the service was imported from the legacy HAV.sh module.",
    )
