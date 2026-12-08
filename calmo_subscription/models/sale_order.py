from markupsafe import Markup

from odoo import _, fields, models


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    calmo_server_ids = fields.One2many(
        'calmo.server', 'sale_order_id', string="Servers", groups='calmo_base.group_calmo_user',
    )
    calmo_server_count = fields.Integer(
        string="Server Count", compute='_compute_calmo_counts', groups='calmo_base.group_calmo_user',
    )
    calmo_service_count = fields.Integer(
        string="Service Count", compute='_compute_calmo_counts', groups='calmo_base.group_calmo_user',
    )
    calmo_provisioning_ids = fields.One2many(
        'calmo.provisioning', 'sale_order_id', string="Server Orders", groups='calmo_base.group_calmo_user',
    )
    calmo_provisioning_count = fields.Integer(
        string="Server Order Count", compute='_compute_calmo_counts', groups='calmo_base.group_calmo_user',
    )

    def _compute_calmo_counts(self):
        Service = self.env['calmo.service']
        for order in self:
            order.calmo_server_count = len(order.calmo_server_ids)
            order.calmo_service_count = Service.search_count([('server_id', 'in', order.calmo_server_ids.ids)])
            order.calmo_provisioning_count = len(order.calmo_provisioning_ids)

    # ------------------------------------------------------------------
    # Subscription life cycle
    # ------------------------------------------------------------------

    def _confirm_subscription(self):
        result = super()._confirm_subscription()
        # renewals are confirmed here too; they keep the servers of their parent
        self.filtered(lambda order: not order.subscription_id)._calmo_prepare_provisionings()
        return result

    def _confirm_renewal(self):
        result = super()._confirm_renewal()
        for renewal in self:
            renewal._calmo_take_over_servers()
        return result

    def set_close(self, close_reason_id=None, renew=False):
        churned = self.filtered(lambda order: order.subscription_state == '6_churn')
        result = super().set_close(close_reason_id=close_reason_id, renew=renew)
        if not renew:
            ended = self.filtered(lambda order: order.subscription_state == '6_churn') - churned
            ended._calmo_withdraw_prepared_provisionings()
            ended._calmo_ask_about_servers()
        return result

    def _action_cancel(self):
        result = super()._action_cancel()
        self._calmo_withdraw_prepared_provisionings()
        self._calmo_ask_about_servers()
        return result

    def _calmo_schedule_activity(self, summary, note):
        """Schedule a to-do for the salesperson, unless one with the same
        summary is still open."""
        self.ensure_one()
        if self.activity_ids.filtered(lambda activity: activity.summary == summary):
            return
        self.activity_schedule(
            'mail.mail_activity_data_todo',
            summary=summary,
            note=note,
            user_id=self.user_id.id or self.env.uid,
        )

    def _calmo_prepare_provisionings(self):
        """Prepare a draft server order for each new hosting line whose
        product has a provisioning template. Nothing is ordered here:
        ordering costs money and is confirmed by a person, unless the
        product orders automatically. Its draft is then queued for the
        scheduled action, which orders it after this transaction."""
        Provisioning = self.env['calmo.provisioning'].sudo()
        Project = self.env['calmo.project'].sudo()
        for order in self.sudo():
            partner = order.partner_id.commercial_partner_id
            prepared = queued = Provisioning.browse()
            without_template = several = order.order_line.browse()
            for line in order.order_line:
                template = line.product_id.calmo_provisioning_template_id
                if not template or line.calmo_server_ids or Provisioning.search_count([
                    ('sale_line_id', '=', line.id), ('state', 'not in', ('failed', 'cancelled')),
                ], limit=1):
                    continue
                if not (template.active and template.uuid):
                    # the synchronization archives the templates the platform no longer has
                    without_template |= line
                    continue
                projects = Project.search([
                    ('account_id', '=', template.account_id.id), ('partner_id', 'child_of', partner.id),
                ])
                # an account that cannot order leaves the order to a person
                account = template.account_id
                provisioning = Provisioning.create({
                    'template_id': template.id,
                    'customer_name': partner.name,
                    'partner_id': partner.id,
                    'project_id': projects.id if len(projects) == 1 else False,
                    'new_project_name': False if len(projects) == 1 else partner.name,
                    'sale_line_id': line.id,
                    'auto_order': line.product_id.calmo_auto_order and account.active and account._calmo_is_authenticated(),
                })
                provisioning.message_post(body=_("Prepared from %s.", order._get_html_link()))
                if line.product_uom_qty > 1:
                    several |= line
                if provisioning.auto_order:
                    queued |= provisioning
                else:
                    prepared |= provisioning
            if queued:
                order.message_post(body=_(
                    "The servers are ordered automatically in a few minutes: %s",
                    Markup(', ').join(provisioning._get_html_link() for provisioning in queued),
                ))
                Provisioning._calmo_trigger_auto_order()
            if prepared:
                order._calmo_schedule_activity(
                    _("Confirm server order"),
                    _("Check the prepared server orders and order the servers: %s",
                      Markup(', ').join(provisioning._get_html_link() for provisioning in prepared)),
                )
            if several:
                # also for the automatic orders, which have no other to-do
                order._calmo_schedule_activity(
                    _("Order the remaining servers"),
                    _("Only one server order was prepared for each of these lines, which sell several "
                      "servers: %s. Prepare and order the others by hand.",
                      Markup(', ').join(several.mapped('display_name'))),
                )
            if without_template:
                order._calmo_schedule_activity(
                    _("Server order not prepared"),
                    _("The provisioning template of %s no longer exists on the platform, so no server order "
                      "was prepared: choose another template on the product and prepare the server order by hand.",
                      Markup(', ').join(without_template.product_id.mapped('display_name'))),
                )

    def _calmo_withdraw_prepared_provisionings(self):
        """Cancel the server orders that were prepared but never placed: the
        order no longer pays for them."""
        summary = _("Confirm server order")
        for order in self.sudo():
            # a draft whose automatic order was already sent is failed by the
            # scheduled action, which asks a person to check the platform
            drafts = order.calmo_provisioning_ids.filtered(
                lambda provisioning: provisioning.state == 'draft' and not provisioning.ordered_at,
            )
            if not drafts:
                continue
            drafts.action_cancel()
            order.message_post(body=_(
                "The subscription no longer runs, so the prepared server orders were cancelled: %s",
                Markup(', ').join(provisioning._get_html_link() for provisioning in drafts),
            ))
            order.activity_ids.filtered(lambda activity: activity.summary == summary).action_done()

    def _calmo_take_over_servers(self):
        """Move the server links and the open server orders from the lines of
        the renewed subscription to the matching lines of this renewal."""
        self.ensure_one()
        renewal = self.sudo()
        parent = renewal.subscription_id
        lines = renewal.order_line.filtered(lambda line: line.product_uom_qty > 0)

        def renewal_line(old_line):
            matches = lines.filtered(lambda line: line.parent_line_id == old_line)
            if len(matches) != 1:
                matches = lines.filtered(lambda line: line.product_id == old_line.product_id)
            return matches if len(matches) == 1 else lines.browse()

        moved, kept = [], []
        for old_line, servers in parent.calmo_server_ids.grouped('sale_line_id').items():
            new_line = renewal_line(old_line)
            if new_line:
                servers.sale_line_id = new_line
                moved.extend(servers)
            else:
                kept.append((old_line, servers))
        Provisioning = self.env['calmo.provisioning'].sudo()
        ordered_lines = Provisioning.search([
            ('sale_line_id', 'in', lines.ids), ('state', 'not in', ('failed', 'cancelled')),
        ]).sale_line_id
        open_provisionings = parent.calmo_provisioning_ids.filtered(
            lambda provisioning: provisioning.state in ('draft', 'running'),
        )
        for old_line, provisioning in open_provisionings.grouped('sale_line_id').items():
            new_line = renewal_line(old_line)
            # a line has at most one open server order
            if new_line and new_line not in ordered_lines:
                provisioning.sale_line_id = new_line
                ordered_lines |= new_line
                moved.extend(provisioning)
            else:
                kept.append((old_line, provisioning))

        for old_line, records in kept:
            renewal.message_post(body=_(
                "No single line of this renewal sells %(product)s: %(records)s stay linked to %(order)s.",
                product=old_line.product_id.display_name,
                records=Markup(', ').join(record._get_html_link() for record in records),
                order=parent._get_html_link(),
            ))
        if moved:
            renewal.message_post(body=_(
                "Servers and server orders moved from %(order)s: %(records)s",
                order=parent._get_html_link(),
                records=Markup(', ').join(record._get_html_link() for record in moved),
            ))

    def _calmo_ask_about_servers(self):
        """Nothing is stopped or deleted when a subscription ends: the
        salesperson decides about each of its servers."""
        for order in self.sudo():
            for server in order.calmo_server_ids:
                order._calmo_schedule_activity(
                    _("Subscription ended: decide what happens to server %s", server.name),
                    _("The subscription ended. The server %s keeps running until someone stops or deletes it.",
                      server._get_html_link()),
                )

    # ------------------------------------------------------------------
    # Smart buttons
    # ------------------------------------------------------------------

    def action_view_calmo_servers(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('calmo_base.action_calmo_server')
        action['domain'] = [('sale_order_id', '=', self.id)]
        return action

    def action_view_calmo_services(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('calmo_base.action_calmo_service')
        action['domain'] = [('server_id', 'in', self.calmo_server_ids.ids)]
        action['context'] = {'create': False}
        return action

    def action_view_calmo_provisionings(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('calmo_base.action_calmo_provisioning')
        action['domain'] = [('sale_order_id', '=', self.id)]
        action['context'] = {'create': False}
        return action
