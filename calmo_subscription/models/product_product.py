from odoo import models


class ProductProduct(models.Model):
    _inherit = 'product.product'

    def action_calmo_open_template_on_platform(self):
        # the button of the template form is inherited by the variant form
        self.ensure_one()
        return self.product_tmpl_id.action_calmo_open_template_on_platform()
