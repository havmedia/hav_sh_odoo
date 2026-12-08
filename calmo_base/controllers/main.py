from odoo import http
from odoo.http import request

MAX_BODY_SIZE = 1024 * 1024


class CalmoWebhook(http.Controller):

    @http.route(
        '/calmo/webhook/<string:key>', type='http', auth='public', methods=['POST'],
        csrf=False, save_session=False,
    )
    def calmo_webhook(self, key, **kwargs):
        """Entry point of the platform's model webhooks.

        The platform signs the exact bytes it sends. The payload itself is
        not applied: a valid call only wakes up the synchronization, which
        reads the truth from the API. A replayed or reordered delivery can
        therefore change nothing.
        """
        httprequest = request.httprequest
        if (httprequest.content_length or 0) > MAX_BODY_SIZE:
            return request.make_json_response({'error': 'payload too large'}, status=413)
        account = request.env['calmo.account'].sudo().search([('webhook_key', '=', key)], limit=1)
        if not account:
            return request.make_json_response({'error': 'not found'}, status=404)
        body = httprequest.get_data()
        if not account._calmo_verify_webhook_signature(body, httprequest.headers.get('Signature')):
            return request.make_json_response({'error': 'invalid signature'}, status=403)
        account._calmo_trigger_sync()
        return request.make_json_response({'status': 'ok'})
