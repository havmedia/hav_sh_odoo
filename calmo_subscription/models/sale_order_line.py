from odoo import api, fields, models

from odoo.addons.sale_subscription.models.sale_order import SUBSCRIPTION_PROGRESS_STATE


class SaleOrderLine(models.Model):
    _inherit = 'sale.order.line'

    calmo_server_ids = fields.One2many(
        'calmo.server', 'sale_line_id', string="Servers", groups='calmo_base.group_calmo_user',
    )
    calmo_hosting = fields.Boolean(related='product_id.calmo_hosting')
    calmo_unlinked_hosting = fields.Boolean(
        string="Hosting Without Server", compute='_compute_calmo_unlinked_hosting', store=True,
        help="A hosting product of a running subscription that pays for no server.",
    )

    @api.depends(
        'product_id.calmo_hosting', 'order_id.is_subscription', 'order_id.subscription_state',
        'calmo_server_ids', 'calmo_server_ids.active',
    )
    def _compute_calmo_unlinked_hosting(self):
        for line in self:
            line.calmo_unlinked_hosting = (
                line.product_id.calmo_hosting
                and line.order_id.is_subscription
                and line.order_id.subscription_state in SUBSCRIPTION_PROGRESS_STATE
                and not line.calmo_server_ids
            )
