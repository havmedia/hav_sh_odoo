from odoo import _, fields, models

from odoo.addons.sale_subscription.models.sale_order import SUBSCRIPTION_PROGRESS_STATE


class CalmoProvisioning(models.Model):
    _inherit = 'calmo.provisioning'

    sale_line_id = fields.Many2one(
        'sale.order.line', string="Subscription Line", index='btree_not_null', ondelete='set null', copy=False,
        domain="[('calmo_hosting', '=', True)]",
        help="The subscription line that pays for the ordered server.",
    )
    sale_order_id = fields.Many2one(related='sale_line_id.order_id', string="Subscription", store=True, index='btree_not_null')

    _sql_constraints = [
        # failed and cancelled orders do not count: the line may be ordered again
        ('sale_line_open_uniq',
         "EXCLUDE (sale_line_id WITH =) WHERE (sale_line_id IS NOT NULL AND state NOT IN ('failed', 'cancelled'))",
         "This subscription line already has a server order."),
    ]

    def _calmo_on_completed(self):
        super()._calmo_on_completed()
        line = self.sudo().sale_line_id
        if not line:
            return
        order = line.order_id
        server = self.server_id
        if server and not server.sale_line_id:
            server.sale_line_id = line
        project = self.service_id.project_id or self.project_id
        if project and not project.partner_id:
            project.partner_id = self.partner_id or order.partner_id.commercial_partner_id
        if not server:
            body = _("The server ordered for %(line)s is ready, but the platform names no server: link it by hand.",
                     line=line.display_name)
        elif server.sale_line_id == line:
            body = _("The server %(server)s ordered for %(line)s is ready and linked to the line.",
                     server=server._get_html_link(), line=line.display_name)
        else:
            body = _("The server %(server)s ordered for %(line)s is ready, but it is already linked to %(other)s.",
                     server=server._get_html_link(), line=line.display_name,
                     other=server.sudo().sale_line_id.display_name)
        order.message_post(body=body)
        # ordered before the subscription was closed or cancelled
        if order.subscription_state not in SUBSCRIPTION_PROGRESS_STATE:
            order._calmo_ask_about_servers()

    def _calmo_on_failed(self):
        super()._calmo_on_failed()
        order = self.sudo().sale_line_id.order_id
        if order:
            order._calmo_schedule_activity(
                _("Server order failed: %s", self.customer_name),
                _("The server order %(provisioning)s failed: %(error)s",
                  provisioning=self._get_html_link(), error=self.last_error or _("no reason given")),
            )

    def _calmo_auto_order_refusal(self):
        refusal = super()._calmo_auto_order_refusal()
        line = self.sudo().sale_line_id
        if refusal or not line:
            return refusal
        # cancelled or closed after the draft was queued
        if line.order_id.subscription_state not in SUBSCRIPTION_PROGRESS_STATE:
            return _("the subscription %s no longer runs.", line.order_id.name)
        # linked by hand after the draft was queued: the line is served
        if line.calmo_server_ids:
            return _("the line %(line)s already has the server %(server)s.",
                     line=line.display_name, server=', '.join(line.calmo_server_ids.mapped('name')))
        return False

    def _calmo_auto_order_hold(self):
        hold = super()._calmo_auto_order_hold()
        product = self.sudo().sale_line_id.product_id
        if hold or not product:
            return hold
        # turned off after the draft was queued, e.g. because the template is wrong
        if not product.calmo_auto_order:
            return _("the option \"Order automatically\" of %s was turned off.", product.display_name)
        return False

    def _calmo_on_auto_order_cancelled(self, reason):
        super()._calmo_on_auto_order_cancelled(reason)
        order = self.sudo().sale_line_id.order_id
        if order:
            order.message_post(body=_(
                "The queued server order %(provisioning)s was cancelled, nothing was ordered: %(reason)s",
                provisioning=self._get_html_link(), reason=reason,
            ))

    def _calmo_on_auto_order_stopped(self, reason):
        super()._calmo_on_auto_order_stopped(reason)
        order = self.sudo().sale_line_id.order_id
        if order:
            order._calmo_schedule_activity(
                _("Server not ordered automatically: %s", self.customer_name),
                _("The server order %(provisioning)s was not placed automatically: %(reason)s "
                  "Check it and order the server, or cancel it.",
                  provisioning=self._get_html_link(), reason=reason),
            )
