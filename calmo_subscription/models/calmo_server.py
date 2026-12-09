from odoo import _, api, fields, models

from odoo.addons.sale_subscription.models.sale_order import SUBSCRIPTION_PROGRESS_STATE


class CalmoServer(models.Model):
    _inherit = 'calmo.server'

    sale_line_id = fields.Many2one(
        'sale.order.line', string="Subscription Line", tracking=True, index='btree_not_null', ondelete='set null',
        domain="[('order_id.is_subscription', '=', True), ('calmo_hosting', '=', True)]",
        help="The subscription line that pays for this server.",
    )
    sale_order_id = fields.Many2one(related='sale_line_id.order_id', string="Subscription", store=True, index='btree_not_null')
    subscription_state = fields.Selection(related='sale_order_id.subscription_state', store=True)
    billing_state = fields.Selection([
        ('internal', "Internal"),
        ('unlinked', "Without Subscription"),
        ('active', "Subscription Running"),
        ('ended', "Subscription Ended"),
    ], compute='_compute_billing_state', store=True)

    @api.depends('internal', 'system_only', 'sale_line_id', 'subscription_state')
    def _compute_billing_state(self):
        for server in self:
            # a server without Odoo (system_only) is not expected to be
            # billed, but one linked to a subscription by hand is
            if server.internal or (server.system_only and not server.sale_line_id):
                server.billing_state = 'internal'
            elif not server.sale_line_id:
                server.billing_state = 'unlinked'
            elif server.subscription_state in SUBSCRIPTION_PROGRESS_STATE:
                server.billing_state = 'active'
            else:
                server.billing_state = 'ended'

    def write(self, vals):
        result = super().write(vals)
        if vals.get('sale_line_id'):
            for server in self.filtered(lambda server: not server.partner_id):
                server.partner_id = server.sudo().sale_order_id.partner_id.commercial_partner_id
        return result

    def action_suggest_subscription(self):
        """Link each server without subscription to the hosting line without
        server of its customer, when there is exactly one."""
        self._calmo_check_group('calmo_base.group_calmo_operator')
        SaleLine = self.env['sale.order.line'].sudo()
        linked = ambiguous = without_line = without_customer = 0
        for server in self.filtered(lambda server: server.billing_state == 'unlinked'):
            if not server.partner_id:
                without_customer += 1
                continue
            lines = SaleLine.search([
                ('calmo_unlinked_hosting', '=', True),
                ('order_id.partner_id', 'child_of', server.partner_id.commercial_partner_id.id),
            ])
            if len(lines) == 1:
                server.sale_line_id = lines
                linked += 1
            elif lines:
                ambiguous += 1
            else:
                without_line += 1
        return self._calmo_notification(
            _(
                "%(linked)s linked, %(ambiguous)s ambiguous, %(without_line)s without hosting line, "
                "%(without_customer)s without customer.",
                linked=linked, ambiguous=ambiguous, without_line=without_line, without_customer=without_customer,
            ),
            notification_type='success' if linked and not (ambiguous or without_line or without_customer) else 'info',
        )
