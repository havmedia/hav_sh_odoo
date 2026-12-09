-- a neutralized copy must never act on the production platform
UPDATE calmo_account
   SET active = false,
       api_token = NULL,
       webhook_secret = NULL,
       webhook_key = NULL;

-- nor delete, move or rotate the webhooks the production registered on
-- calmo.cloud, nor accept deliveries signed for them; the copy registers its
-- own when it is connected
UPDATE calmo_account_webhook
   SET uuid = NULL,
       secret = NULL;

-- nor use or change the production's connected application on calmo.cloud
UPDATE calmo_account_oauth
   SET client_id = NULL,
       access_token = NULL,
       refresh_token = NULL,
       access_expires_at = NULL,
       refresh_expires_at = NULL,
       connected_at = NULL,
       connected_scopes = NULL,
       state = 'disconnected';

-- nor fetch the tokens of a sign-in being approved for the production
DELETE FROM calmo_account_connect_wizard;
