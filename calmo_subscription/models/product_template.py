from odoo import api, fields, models


class ProductTemplate(models.Model):
    _inherit = 'product.template'

    calmo_hosting = fields.Boolean(
        string="Hosting product", compute='_compute_calmo_hosting', store=True, readonly=False,
        help="Each unit sold pays for one server on calmo.cloud.",
    )
    calmo_provisioning_template_id = fields.Many2one(
        'calmo.provisioning.template', string="Provisioning Template", ondelete='restrict',
        help="Confirming a new subscription with this product prepares the order of a server from this template.",
    )
    calmo_auto_order = fields.Boolean(
        string="Order automatically", compute='_compute_calmo_auto_order', store=True, readonly=False, copy=False,
        help="Confirming a new subscription with this product orders a paid server from the provisioning template "
             "without further confirmation. Only Calmo Cloud managers may set this option. Turning it off "
             "leaves the orders that are queued but not placed yet to a person.",
    )
    calmo_panel_url = fields.Char(
        related='calmo_provisioning_template_id.account_id.panel_url', groups='calmo_base.group_calmo_user',
    )

    @api.depends('calmo_provisioning_template_id')
    def _compute_calmo_hosting(self):
        for product in self:
            product.calmo_hosting = product.calmo_hosting or bool(product.calmo_provisioning_template_id)

    @api.depends('calmo_provisioning_template_id')
    def _compute_calmo_auto_order(self):
        for product in self:
            product.calmo_auto_order = product.calmo_auto_order and bool(product.calmo_provisioning_template_id)

    @api.model_create_multi
    def create(self, vals_list):
        if any(vals.get('calmo_auto_order') for vals in vals_list):
            self._calmo_check_auto_order_right()
        return super().create(vals_list)

    def write(self, vals):
        # Ordering automatically spends money on behalf of every salesperson:
        # turning it on, or changing what an automatic product orders, is
        # left to the managers.
        if vals.get('calmo_auto_order') or (
            vals.get('calmo_provisioning_template_id') and any(self.mapped('calmo_auto_order'))
        ):
            self._calmo_check_auto_order_right()
        return super().write(vals)

    def _calmo_check_auto_order_right(self):
        self.env['calmo.mixin']._calmo_check_group('calmo_base.group_calmo_manager')

    def action_calmo_open_template_on_platform(self):
        self.ensure_one()
        return self.calmo_provisioning_template_id.action_open_on_platform()
