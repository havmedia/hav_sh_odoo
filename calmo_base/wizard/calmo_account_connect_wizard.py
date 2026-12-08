from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..lib.client import CalmoApiError, CalmoOAuthError

# the answers of the token endpoint to a device code that is expired, used
# already, or deleted by calmo.cloud's cleanup
CODE_GONE_ERRORS = ('expired_token', 'invalid_grant', 'invalid_request')


class CalmoAccountConnectWizard(models.TransientModel):
    """A sign-in with calmo.cloud in progress (OAuth device flow).

    calmo.cloud gives a code that an owner or admin of the team approves on
    calmo.cloud, choosing the team and what this Odoo may do there. The
    wizard then asks once per click whether the code was approved. The
    device code, which fetches the tokens, is kept here only, for
    administrators: a transient record is deleted after a while.
    """
    _name = 'calmo.account.connect.wizard'
    _inherit = ['calmo.mixin']
    _description = 'Connect to calmo.cloud'

    account_id = fields.Many2one('calmo.account', required=True, readonly=True, ondelete='cascade')
    client_id = fields.Char(readonly=True)
    device_code = fields.Char(readonly=True)
    user_code = fields.Char(readonly=True)
    user_code_display = fields.Char(string="Code", compute='_compute_user_code_display')
    verification_uri = fields.Char(string="Address", readonly=True)
    verification_uri_complete = fields.Char(readonly=True)
    requested_at = fields.Datetime(readonly=True)
    expires_at = fields.Datetime(string="Code Expires", readonly=True)
    interval = fields.Integer(default=5, readonly=True)
    last_poll_at = fields.Datetime(readonly=True)
    state = fields.Selection(
        [('pending', "Waiting for Approval"), ('denied', "Denied"), ('expired', "Expired")],
        default='pending', required=True, readonly=True,
    )
    message = fields.Text(readonly=True)
    requested_scopes = fields.Char(related='account_id.oauth_requested_scopes')

    @api.depends('user_code')
    def _compute_user_code_display(self):
        for wizard in self:
            code = wizard.user_code or ''
            # as calmo.cloud shows it: two halves
            wizard.user_code_display = f'{code[:4]}-{code[4:]}' if len(code) == 8 else code

    def _calmo_request_code(self):
        """Ask calmo.cloud for a new code."""
        self.ensure_one()
        try:
            client_id, answer = self.account_id._calmo_oauth_start()
        except CalmoApiError as error:
            raise UserError(str(error)) from error
        try:
            expires_in = int(answer.get('expires_in') or 600)
            interval = int(answer.get('interval') or 5)
        except (TypeError, ValueError):
            expires_in, interval = 600, 5
        self.write({
            'client_id': client_id,
            'device_code': answer['device_code'],
            'user_code': answer['user_code'],
            'verification_uri': answer['verification_uri'],
            'verification_uri_complete': answer.get('verification_uri_complete') or answer['verification_uri'],
            'requested_at': fields.Datetime.now(),
            'expires_at': fields.Datetime.now() + timedelta(seconds=expires_in),
            'interval': interval,
            'last_poll_at': False,
            'state': 'pending',
            'message': False,
        })

    def _calmo_reopen(self):
        """Return the action that shows the wizard (again)."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': _("Connect to calmo.cloud"),
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def action_open_verification(self):
        self._calmo_check_group('base.group_system')
        self.ensure_one()
        return {'type': 'ir.actions.act_url', 'url': self.verification_uri_complete, 'target': 'new'}

    def action_restart(self):
        self._calmo_check_group('base.group_system')
        self.ensure_one()
        self._calmo_request_code()
        return self._calmo_reopen()

    def action_finish(self):
        """Ask calmo.cloud once whether the code was approved."""
        self._calmo_check_group('base.group_system')
        self.ensure_one()
        if self.state != 'pending':
            return self._calmo_reopen()
        now = fields.Datetime.now()
        if self.expires_at and now >= self.expires_at:
            self.write({'state': 'expired', 'message': _("The code has expired. Start again.")})
            return self._calmo_reopen()
        if self.last_poll_at and now < self.last_poll_at + timedelta(seconds=self.interval):
            # calmo.cloud answers a quicker question with "slow down"
            self.message = _("Wait a few seconds before checking again.")
            return self._calmo_reopen()
        self.last_poll_at = now
        account = self.account_id
        try:
            answer = account._calmo_oauth_client().poll(self.client_id, self.device_code)
        except CalmoOAuthError as error:
            if error.error in CODE_GONE_ERRORS and self._calmo_code_exchanged():
                return self._calmo_finish()
            self._calmo_record_poll_error(error)
            return self._calmo_reopen()
        except CalmoApiError as error:
            self.message = str(error)
            return self._calmo_reopen()
        try:
            account._calmo_oauth_connect(answer, self.client_id)
        except CalmoApiError as error:
            # the code is used up: the platform gives its tokens once
            self.write({'state': 'expired', 'device_code': False, 'message': str(error)})
            return self._calmo_reopen()
        return self._calmo_finish()

    def _calmo_code_exchanged(self):
        """Tell whether the code of the wizard was exchanged for the stored
        sign-in already: by a click whose transaction was rolled back, which
        Odoo runs again on a concurrent update, or by a double click. The
        tokens were committed then, but not the rest of the finish."""
        self.ensure_one()
        try:
            values = self.account_id._calmo_oauth_committed()
        except CalmoApiError:
            return False
        return bool(
            values['state'] == 'connected' and values['client_id'] == self.client_id
            and values['connected_at'] and self.requested_at and values['connected_at'] >= self.requested_at
        )

    def _calmo_finish(self):
        """Use the sign-in stored for the code and close the wizard."""
        self.device_code = False
        action = self.account_id._calmo_oauth_connected()
        # close the wizard once the notification is shown
        action['params']['next'] = {'type': 'ir.actions.act_window_close'}
        return action

    def _calmo_record_poll_error(self, error):
        if error.error == 'authorization_pending':
            self.message = _("Not approved yet. Approve the code on calmo.cloud, then click \"Finish\" again.")
        elif error.error == 'slow_down':
            self.write({
                'interval': self.interval + 5,
                'message': _("Wait a few seconds before checking again."),
            })
        elif error.error == 'access_denied':
            self.write({'state': 'denied', 'message': _("The sign-in was denied on calmo.cloud.")})
        elif error.error in CODE_GONE_ERRORS:
            self.write({'state': 'expired', 'message': _("The code is no longer valid. Start again.")})
        else:
            self.message = str(error)
