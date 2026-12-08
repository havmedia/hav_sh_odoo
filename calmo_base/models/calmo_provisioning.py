import logging
from datetime import timedelta

import psycopg2.errors

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import SQL

from ..lib.client import CalmoApiError

_logger = logging.getLogger(__name__)

# answers that tell that the platform did not act on the request: too many
# requests, maintenance mode
RETRIED_STATUSES = (429, 503)
# how long a queued draft whose order does not reach the platform is tried
# again before it is left to a person
AUTO_ORDER_PATIENCE = timedelta(hours=1)


class CalmoProvisioning(models.Model):
    _name = 'calmo.provisioning'
    _inherit = ['mail.thread', 'calmo.mirror.mixin']
    _description = 'Calmo Cloud Provisioning'
    _order = 'id desc'
    _rec_name = 'customer_name'
    _calmo_api_path = 'provisionings'
    _calmo_platform_fields = ('uuid', 'state')

    account_id = fields.Many2one(related='template_id.account_id', store=True, precompute=True, default=None)
    template_id = fields.Many2one(
        'calmo.provisioning.template', string="Template", required=True, index=True, ondelete='restrict',
    )
    customer_name = fields.Char(required=True, help="Name of the new server on the platform.")
    partner_id = fields.Many2one('res.partner', string="Customer", index=True)
    asks_for_project = fields.Boolean(related='template_id.asks_for_project')
    project_id = fields.Many2one(
        'calmo.project', string="Project", ondelete='restrict', domain="[('account_id', '=', account_id)]",
    )
    new_project_name = fields.Char(help="Creates a project with this name on the platform instead of using an existing one.")
    state = fields.Selection([
        ('draft', "Draft"),
        ('running', "Running"),
        ('completed', "Completed"),
        ('failed', "Failed"),
        ('cancelled', "Cancelled"),
    ], default='draft', required=True, readonly=True, copy=False, tracking=True)
    platform_status = fields.Char(readonly=True, copy=False)
    server_id = fields.Many2one('calmo.server', string="Server", readonly=True, copy=False, ondelete='restrict')
    service_id = fields.Many2one('calmo.service', string="Service", readonly=True, copy=False, ondelete='restrict')
    last_error = fields.Text(readonly=True, copy=False)
    started_at = fields.Datetime(readonly=True, copy=False)
    completed_at = fields.Datetime(readonly=True, copy=False)
    ordered_by = fields.Many2one('res.users', readonly=True, copy=False)
    ordered_at = fields.Datetime(readonly=True, copy=False)
    auto_order = fields.Boolean(
        string="Order Automatically", copy=False,
        help="The scheduled action \"Calmo: order queued servers\" orders this draft without further confirmation.",
    )

    # ------------------------------------------------------------------
    # API payload -> records
    # ------------------------------------------------------------------

    @api.model
    def _calmo_vals_from_api(self, account, data):
        vals = {}
        if data.get('customer_name'):
            vals['customer_name'] = data['customer_name']
        if 'status' in data:
            status = data['status']
            vals['platform_status'] = status or False
            vals['state'] = status if status in ('completed', 'failed') else 'running'
        if data.get('server_uuid'):
            vals['server_id'] = self.env['calmo.server']._calmo_find(account, data['server_uuid']).id
        if data.get('service_uuid'):
            vals['service_id'] = self.env['calmo.service']._calmo_find(account, data['service_uuid']).id
        if 'last_error' in data:
            vals['last_error'] = data['last_error'] or False
        if 'started_at' in data:
            vals['started_at'] = self._calmo_to_datetime(data['started_at'])
        if 'completed_at' in data:
            vals['completed_at'] = self._calmo_to_datetime(data['completed_at'])
        return vals

    @api.model
    def _calmo_create_vals_from_api(self, account, data):
        template = self.env['calmo.provisioning.template']._calmo_find(account, data.get('provisioning_template_uuid'))
        # a provisioning cannot be shown without its template and customer name
        if not template or not data.get('customer_name'):
            return None
        vals = super()._calmo_create_vals_from_api(account, data)
        del vals['account_id']
        return dict(vals, template_id=template.id)

    def _calmo_write_from_api(self, data):
        self._calmo_update_from_api(data)

    def _calmo_update_from_api(self, data):
        """Apply the platform's view of the provisioning and run the hook of
        the state it reaches."""
        self.ensure_one()
        previous_state = self.state
        vals = self._calmo_vals_from_api(self.account_id, data)
        if previous_state == 'running':
            # The provisioning creates its server and service itself: they
            # are mirrored right away instead of waiting for the next
            # synchronization, so that the hooks can rely on them.
            for key, field in (('server_uuid', 'server_id'), ('service_uuid', 'service_id')):
                if data.get(key) and not vals.get(field):
                    Model = self.env[self._fields[field].comodel_name]
                    record = Model._calmo_find_or_fetch(self.account_id, data[key])
                    if not record and Model._calmo_creation_in_flight(self.account_id):
                        # Not mirrored because a creation from Odoo holds
                        # the mirroring back: the next poll completes the
                        # provisioning, with the record for the hooks.
                        vals.pop('state', None)
                    vals[field] = record.id
        self._calmo_write_changes(vals)
        if self.state != previous_state:
            if self.state == 'completed':
                self._calmo_on_completed()
            elif self.state == 'failed':
                self._calmo_on_failed()

    def _calmo_mark_gone(self):
        for provisioning in self.filtered(lambda provisioning: provisioning.state == 'running'):
            provisioning.write({
                'state': 'failed',
                'last_error': _("The platform no longer knows this provisioning."),
            })
            provisioning._calmo_on_failed()

    def _calmo_on_completed(self):
        """Hook: the provisioning has just completed."""
        self.ensure_one()
        self.message_post(body=_(
            "Provisioning completed: server %(server)s, service %(service)s.",
            server=self.server_id.name or _("unknown"),
            service=self.service_id.name or _("unknown"),
        ))

    def _calmo_on_failed(self):
        """Hook: the provisioning has just failed."""
        self.ensure_one()
        self.message_post(body=_("Provisioning failed: %s", self.last_error or _("no reason given")))

    # ------------------------------------------------------------------
    # Actions
    # ------------------------------------------------------------------

    def action_order(self):
        """Order the server and its Odoo on the platform. This costs money
        and cannot be repeated safely: a record is ordered at most once."""
        self._calmo_check_group('calmo_base.group_calmo_manager')
        self.ensure_one()
        try:
            self._calmo_place_order()
        except CalmoApiError as error:
            raise UserError(str(error)) from error
        if self.state == 'failed':
            return self._calmo_notification(self.last_error, notification_type='danger')
        return self._calmo_notification(_("The server was ordered."))

    def _calmo_place_order(self):
        """Send the order of this draft to the platform.

        :raise UserError: when the draft cannot be ordered; nothing was sent
        :raise CalmoApiError: when the platform refused the order or was not
            reached; nothing was ordered
        An order whose outcome is unknown is not raised: the record is
        marked failed, so that it is never ordered again.
        """
        self.ensure_one()
        self._calmo_lock_for_platform_call()
        if self.ordered_at and not self.uuid:
            raise UserError(_(
                "The automatic order of this draft was sent, but its answer was not recorded: check the "
                "provisionings on the platform before ordering again.",
            ))
        payload = self._calmo_order_payload()
        self._calmo_send_order(payload, {'ordered_by': self.env.user.id, 'ordered_at': fields.Datetime.now()})

    def _calmo_order_payload(self):
        """Check that this draft can be ordered and return the request.

        :raise UserError: when the draft cannot be ordered
        """
        self.ensure_one()
        if self.state != 'draft' or self.uuid:
            raise UserError(_("Only a draft can be ordered. Create a new provisioning to order again."))
        template = self.template_id
        if not template.uuid or not template.active:
            raise UserError(_("The template %s no longer exists on the platform.", template.name))
        customer_name = (self.customer_name or '').strip()
        if not 3 <= len(customer_name) <= 255:
            raise UserError(_("The customer name must have between 3 and 255 characters."))
        payload = {'customer_name': customer_name}
        if template.asks_for_project:
            if self.project_id.uuid:
                payload['project_uuid'] = self.project_id.uuid
            elif self.new_project_name:
                payload['new_project_name'] = self.new_project_name
            else:
                raise UserError(_("The template %s asks for a project: choose one or name a new one.", template.name))
        return payload

    def _calmo_send_order(self, payload, order):
        """Send the checked order ``payload`` and record the platform's
        answer with the values ``order`` (who ordered, when).

        :raise CalmoApiError: when the platform refused the order or was not
            reached; nothing was ordered
        Any other error means that the outcome is unknown.
        """
        self.ensure_one()
        account = self.account_id
        template = self.template_id
        self._calmo_lock_creation(account)
        try:
            data = account._client().post(
                template._calmo_resource_path(template.uuid, 'provision'), json=payload,
            ).get('data') or {}
            if not data.get('uuid'):
                raise CalmoApiError(_("The platform's answer names no provisioning."), unknown_outcome=True)
        except CalmoApiError as error:
            if not error.unknown_outcome:
                raise
            # Nobody knows whether the server was ordered. The record must
            # not be ordered again, so the failure is stored, not raised.
            self._calmo_fail(dict(order, last_error=self._calmo_unknown_outcome_message(error)))
            return
        # From here on nothing may fail: an error would roll the uuid back
        # and leave a draft that can be ordered a second time. Linking the
        # server and the service is left to the polling.
        vals = self._calmo_vals_from_api(account, data)
        self.sudo().write(dict(vals, **order, uuid=data['uuid'], state='running'))

    @api.model
    def _calmo_unknown_outcome_message(self, error):
        return _(
            "%(error)s\nThe order may have gone through all the same: check the provisionings "
            "on the platform. This record cannot be ordered again; create a new one if "
            "nothing was ordered.",
            error=error,
        )

    def _calmo_fail(self, vals):
        """Mark the provisioning failed with ``vals`` and run the failure
        hook, which may not undo the failed state."""
        self.ensure_one()
        self.sudo().write(dict(vals, state='failed'))
        try:
            with self.env.cr.savepoint():
                self._calmo_on_failed()
        except Exception:  # noqa: BLE001 - the failed state must be kept whatever the hook does
            _logger.exception("Calmo: failure hook of provisioning %s raised", self.id)

    # ------------------------------------------------------------------
    # Automatic orders
    # ------------------------------------------------------------------
    # A draft with ``auto_order`` is ordered by the scheduled action "Calmo:
    # order queued servers", never in the transaction that created it. The
    # order goes through the same code as the manager's button, in two
    # transactions: the first one records that the order is being sent
    # (``ordered_at``) and commits, the second one sends it and records the
    # answer. A draft found with that mark and without answer was sent by a
    # run that died before it committed: its outcome is unknown, so it is
    # failed, never sent again. Every outcome but "the request did not
    # reach the platform" ends the queue entry; that one is tried again for
    # an hour, then left to a person.

    @api.model
    def _calmo_trigger_auto_order(self):
        """Run the ordering of queued drafts as soon as the current
        transaction is committed."""
        self.env.ref('calmo_base.ir_cron_calmo_order_provisionings').sudo()._trigger()

    @api.model
    def _cron_order_queued(self):
        queued = self.sudo().search([('state', '=', 'draft'), ('auto_order', '=', True)], order='id')
        # the error that postponed an order of the account in this run: its
        # other orders are not sent before the next run
        postponed = {}
        for done, provisioning in enumerate(queued, start=1):
            error = provisioning._calmo_order_queued(postponed.get(provisioning.account_id))
            if error:
                postponed[provisioning.account_id] = error
            self.env['ir.cron']._notify_progress(done=done, remaining=len(queued) - done)
            self._calmo_commit()

    def _calmo_commit(self):
        """Commit the work done on one queued draft: from here on it stands
        whatever happens to this process."""
        self.env.cr.commit()

    def _calmo_lock_queued(self, wait=False):
        """Lock this draft for its automatic order and tell whether it is
        still queued. Without ``wait``, a draft locked by someone else is
        skipped."""
        self.ensure_one()
        try:
            with self.env.cr.savepoint(flush=False):
                self.env.cr.execute(SQL(
                    "SELECT id FROM %s WHERE id = %s FOR UPDATE %s",
                    SQL.identifier(self._table), self.id, SQL() if wait else SQL("SKIP LOCKED"),
                ), log_exceptions=False)
                locked = self.env.cr.fetchone()
        except psycopg2.errors.SerializationFailure:
            # changed by a transaction that committed meanwhile: seen by the next run
            return False
        self.invalidate_recordset()
        return bool(locked) and self.state == 'draft' and self.auto_order and not self.uuid

    def _calmo_order_queued(self, postponed_by=None):
        """Order this draft if it is still queued and nobody else is
        ordering it.

        :param postponed_by: the error that kept an order of the same
            account from reaching the platform in this run: this draft is
            postponed without calling the platform
        :return: the error that kept the order from reaching the platform,
            if it was postponed
        """
        self.ensure_one()
        if not self._calmo_lock_queued():
            return None
        if self.ordered_at:
            # sent by a run that stopped before it recorded the answer
            self._calmo_fail({'last_error': self._calmo_unknown_outcome_message(
                _("The automatic order was sent, but the answer of the platform was not recorded."),
            )})
            return None
        try:
            with self.env.cr.savepoint():
                refusal = self._calmo_auto_order_refusal()
                hold = not refusal and self._calmo_auto_order_hold()
        except Exception as error:  # noqa: BLE001 - nothing was sent: a person decides
            _logger.exception("Calmo: checking the automatic order of provisioning %s failed", self.id)
            self._calmo_fail({'last_error': str(error) or type(error).__name__})
            return None
        if refusal:
            self._calmo_cancel_queued(refusal)
            return None
        if hold:
            self._calmo_stop_auto_order(hold)
            return None
        if postponed_by:
            self._calmo_postpone(postponed_by)
            return postponed_by

        # Record that the order is being sent before sending it. The commit
        # releases the row lock, which is taken again, waiting this time:
        # whoever took it meanwhile saw the mark and did not send anything.
        order = {'ordered_by': self.create_uid.id, 'ordered_at': fields.Datetime.now()}
        self.write(order)
        self._calmo_commit()
        if not self._calmo_lock_queued(wait=True) or not self.ordered_at:
            return None
        try:
            with self.env.cr.savepoint():
                payload = self._calmo_order_payload()
        except UserError as error:
            self._calmo_fail({'last_error': error.args[0], 'ordered_by': False, 'ordered_at': False})
            return None
        # Only the platform's refusals say that nothing was ordered: any
        # other error from here on leaves the outcome unknown.
        try:
            with self.env.cr.savepoint():
                self._calmo_send_order(payload, order)
        except CalmoApiError as error:
            self.write({'ordered_by': False, 'ordered_at': False})
            if error.status is None or error.status in RETRIED_STATUSES:
                # The request did not reach the platform, or the platform
                # turned it away before acting: nothing was ordered.
                _logger.warning("Calmo: automatic order of provisioning %s postponed: %s", self.id, error)
                self._calmo_postpone(error)
                return error
            self._calmo_fail({'last_error': str(error)})
        except Exception as error:  # noqa: BLE001 - whether the server was ordered is unknown
            _logger.exception("Calmo: automatic order of provisioning %s failed", self.id)
            self._calmo_fail({'last_error': self._calmo_unknown_outcome_message(str(error) or type(error).__name__)})
        else:
            if self.state == 'running':
                self._calmo_post_safely(_("Ordered automatically."))
        return None

    def _calmo_postpone(self, error):
        """Keep this draft queued after ``error`` kept its order from
        reaching the platform, for an hour after it was queued; then leave
        it to a person."""
        if fields.Datetime.now() - self.create_date < AUTO_ORDER_PATIENCE:
            self.write({'last_error': _("%s\nThe order is tried again.", error)})
        else:
            self._calmo_stop_auto_order(_(
                "%s\nThe platform did not take the order for over an hour. Nothing was ordered.", error,
            ))

    def _calmo_cancel_queued(self, reason):
        self.write({'state': 'cancelled'})
        self._calmo_post_safely(_("Not ordered automatically: %s", reason))
        try:
            with self.env.cr.savepoint():
                self._calmo_on_auto_order_cancelled(reason)
        except Exception:  # noqa: BLE001 - the draft stays cancelled whatever the hook does
            _logger.exception("Calmo: cancellation hook of provisioning %s raised", self.id)

    def _calmo_stop_auto_order(self, reason):
        """Leave this queued draft to a person: it stays a draft that a
        manager may order or cancel."""
        self.write({'auto_order': False, 'last_error': reason})
        self._calmo_post_safely(_("Not ordered automatically, a person decides: %s", reason))
        try:
            with self.env.cr.savepoint():
                self._calmo_on_auto_order_stopped(reason)
        except Exception:  # noqa: BLE001 - the draft stays out of the queue whatever the hook does
            _logger.exception("Calmo: hook of the stopped automatic order of provisioning %s raised", self.id)

    def _calmo_post_safely(self, body):
        """Post ``body`` on the record; the work it reports stands whatever
        happens to the note."""
        try:
            with self.env.cr.savepoint():
                self.message_post(body=body)
        except Exception:  # noqa: BLE001
            _logger.exception("Calmo: note on provisioning %s failed", self.id)

    def _calmo_auto_order_refusal(self):
        """Hook: return why this queued draft must not be ordered after all,
        e.g. because what pays for it has ended. The draft is then
        cancelled instead of ordered."""
        self.ensure_one()
        return False

    def _calmo_auto_order_hold(self):
        """Hook: return why this queued draft must be left to a person
        instead of being ordered automatically. It then stays a draft."""
        self.ensure_one()
        account = self.account_id.sudo()
        if not account.active or not account._calmo_is_authenticated():
            return _("the account %s is archived or not connected to calmo.cloud.", account.display_name)
        return False

    def _calmo_on_auto_order_cancelled(self, reason):
        """Hook: the queued draft was cancelled for ``reason``."""

    def _calmo_on_auto_order_stopped(self, reason):
        """Hook: the queued draft was left to a person for ``reason``."""

    def action_cancel(self):
        self._calmo_check_group('calmo_base.group_calmo_manager')
        if any(provisioning.state != 'draft' for provisioning in self):
            raise UserError(_("Only a draft can be cancelled."))
        if any(provisioning.ordered_at for provisioning in self):
            raise UserError(_(
                "The automatic order of this draft was sent: it is failed by the next run of "
                "\"Calmo: order queued servers\", so that someone checks the platform.",
            ))
        self.sudo().write({'state': 'cancelled'})

    def action_refresh(self):
        self._calmo_check_group('calmo_base.group_calmo_operator')
        self.check_access('read')
        try:
            self.sudo().filtered('uuid')._calmo_refresh()
        except CalmoApiError as error:
            raise UserError(str(error)) from error
        return self._calmo_notification(_("The provisioning is up to date."))
