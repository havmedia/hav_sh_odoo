def migrate(cr, version):
    # every account has its sign-in record, created with the account from now on
    cr.execute("""
        INSERT INTO calmo_account_oauth (account_id, state, create_uid, create_date, write_uid, write_date)
        SELECT account.id, 'disconnected', 1, now() AT TIME ZONE 'UTC', 1, now() AT TIME ZONE 'UTC'
          FROM calmo_account account
         WHERE NOT EXISTS (SELECT 1 FROM calmo_account_oauth oauth WHERE oauth.account_id = account.id)
    """)
