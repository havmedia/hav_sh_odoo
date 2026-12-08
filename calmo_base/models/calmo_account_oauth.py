from datetime import timedelta

from odoo import _, api, fields, models

from ..lib.client import CalmoApiError

# calmo.cloud issues refresh tokens for 90 days (Passport::refreshTokensExpireIn);
# the token answer does not say so
REFRESH_TOKEN_LIFETIME = timedelta(days=90)
# an access token this close to its expiry is renewed before it is used
ACCESS_TOKEN_MARGIN = timedelta(minutes=5)

OAUTH_STATES = [
    ('disconnected', "Not Connected"),
    ('pending', "Sign-in Started"),
    ('connected', "Connected"),
    ('expired', "Reconnection Needed"),
]


class CalmoAccountOauth(models.Model):
    """The sign-in of an account with calmo.cloud (OAuth device flow): one
    per account, readable by administrators only.

    It is kept apart from the account on purpose. The platform rotates the
    refresh token, so new tokens are written by a transaction of their own
    that is committed at once (``calmo.account._calmo_oauth_refresh``). A
    transaction running meanwhile that then writes its account (the last
    synchronization, the team) would fail on a row another transaction
    changed since it started (repeatable read). The transactions that use
    the tokens never write this record: only those separate transactions
    do, which lock it first.
    """
    _name = 'calmo.account.oauth'
    _description = 'Calmo Cloud Sign-in'
    _rec_name = 'account_id'

    account_id = fields.Many2one('calmo.account', required=True, ondelete='cascade', index=True, readonly=True)
    client_id = fields.Char(string="OAuth Client ID", readonly=True)
    access_token = fields.Char(readonly=True)
    refresh_token = fields.Char(readonly=True)
    access_expires_at = fields.Datetime(string="Access Token Expires", readonly=True)
    refresh_expires_at = fields.Datetime(string="Refresh Token Expires", readonly=True)
    state = fields.Selection(OAUTH_STATES, required=True, default='disconnected', readonly=True)
    connected_at = fields.Datetime(string="Connected Since", readonly=True)
    connected_scopes = fields.Char(readonly=True)

    _sql_constraints = [
        ('account_uniq', 'unique(account_id)', "An account has one sign-in."),
    ]

    def _calmo_access_token_valid(self):
        """Tell whether the access token may still be used for a while."""
        self.ensure_one()
        return bool(
            self.access_token and self.access_expires_at
            and self.access_expires_at > fields.Datetime.now() + ACCESS_TOKEN_MARGIN
        )

    @api.model
    def _calmo_values_from_token(self, answer):
        """Map an answer of the token endpoint to field values.

        The answer holds ``access_token``, ``expires_in`` (3600) and
        ``refresh_token``; calmo.cloud sends no ``scope`` (the scopes are the
        ones picked on the approval page), but one is kept if sent.
        """
        access_token = answer.get('access_token')
        if not access_token or not isinstance(access_token, str):
            raise CalmoApiError(_("The platform sent an answer that could not be read."), unknown_outcome=True)
        try:
            expires_in = int(answer.get('expires_in') or 3600)
        except (TypeError, ValueError):
            expires_in = 3600
        now = fields.Datetime.now()
        vals = {
            'access_token': access_token,
            'access_expires_at': now + timedelta(seconds=expires_in),
            'state': 'connected',
        }
        if answer.get('refresh_token'):
            vals.update(refresh_token=answer['refresh_token'], refresh_expires_at=now + REFRESH_TOKEN_LIFETIME)
        if isinstance(answer.get('scope'), str) and answer['scope'].strip():
            vals['connected_scopes'] = answer['scope'].strip()
        return vals
