from freezegun import freeze_time

from odoo import Command
from odoo.tests import new_test_user

from odoo.addons.calmo_base.tests.common import CalmoCommon
from odoo.addons.sale_subscription.tests.common_sale_subscription import TestSubscriptionCommon


class CalmoSubscriptionCommon(TestSubscriptionCommon, CalmoCommon):
    """The subscription tests run as the accounting user of a company of
    their own; the Calmo records are set up before that and shared by all
    companies."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.account.company_id = False
        # the accounting setup replaces ``cls.user``
        cls.calmo_user = cls.env['res.users'].search([('login', '=', 'calmo_user')])
        cls.seller = new_test_user(
            cls.env, login='calmo_seller', groups='sales_team.group_sale_salesman,calmo_base.group_calmo_operator',
        )
        cls.customer = cls.env['res.partner'].create({'name': "ACME Inc.", 'is_company': True})
        cls.contact = cls.env['res.partner'].create({'name': "Jane Doe", 'parent_id': cls.customer.id})
        ProductTemplate = cls.env['product.template']
        cls.hosting = ProductTemplate.create({
            'name': "Managed Odoo Server",
            'type': 'service',
            'recurring_invoice': True,
            'list_price': 90.0,
            'calmo_provisioning_template_id': cls.template.id,
        }).product_variant_id
        cls.hosting_byo = ProductTemplate.create({
            'name': "Odoo Hosting on Your Server",
            'type': 'service',
            'recurring_invoice': True,
            'list_price': 30.0,
            'calmo_hosting': True,
        }).product_variant_id
        cls.support = ProductTemplate.create({
            'name': "Support",
            'type': 'service',
            'recurring_invoice': True,
            'list_price': 50.0,
        }).product_variant_id

    def create_subscription(self, products, partner=None):
        """A subscription quotation selling one unit of each product (or
        ``(product, quantity)``)."""
        lines = []
        for product in products:
            product, quantity = product if isinstance(product, tuple) else (product, 1)
            lines.append(Command.create({'product_id': product.id, 'product_uom_qty': quantity}))
        return self.env['sale.order'].create({
            'partner_id': (partner or self.contact).id,
            'plan_id': self.plan_month.id,
            'order_line': lines,
        })

    def start_subscription(self, products, partner=None, date='2026-01-01'):
        """A confirmed and invoiced subscription, as renewals and upsells need."""
        with freeze_time(date):
            subscription = self.create_subscription(products, partner)
            subscription.action_confirm()
            subscription._create_recurring_invoice()
        return subscription

    def line_of(self, order, product):
        return order.order_line.filtered(lambda line: line.product_id == product)

    def linked_server(self, line, uuid='server-linked', **values):
        server = self.env['calmo.server'].create({
            'account_id': self.account.id,
            'uuid': uuid,
            'name': uuid,
            **values,
        })
        server.sale_line_id = line
        return server

    def activities(self, record, summary_start=''):
        return record.activity_ids.filtered(lambda activity: (activity.summary or '').startswith(summary_start))
