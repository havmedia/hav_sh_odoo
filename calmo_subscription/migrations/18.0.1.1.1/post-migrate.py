from odoo import SUPERUSER_ID, api


def migrate(cr, version):
    # servers without Odoo that were linked to a subscription by hand were
    # stored as internal; recompute them with the new rule
    env = api.Environment(cr, SUPERUSER_ID, {})
    servers = env['calmo.server'].with_context(active_test=False).search([
        ('system_only', '=', True), ('sale_line_id', '!=', False), ('internal', '=', False),
    ])
    env.add_to_compute(env['calmo.server']._fields['billing_state'], servers)
    servers.flush_recordset(['billing_state'])
