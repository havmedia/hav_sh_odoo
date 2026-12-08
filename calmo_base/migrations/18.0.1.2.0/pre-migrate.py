from odoo.tools.sql import column_exists, create_column


def migrate(cr, version):
    # the accounts that exist use their API token; new ones sign in with calmo.cloud
    if not column_exists(cr, 'calmo_account', 'auth_method'):
        create_column(cr, 'calmo_account', 'auth_method', 'varchar')
        cr.execute("UPDATE calmo_account SET auth_method = 'token'")
