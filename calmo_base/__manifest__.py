{
    'name': 'Calmo Cloud',
    'summary': 'Mirror and operate the servers and Odoo services of a calmo.cloud team',
    'description': """
Calmo Cloud
===========
Connects Odoo to the hosting platform calmo.cloud through its REST API.

* Mirrors the projects, servers, Odoo services, provisioning templates and
  provisionings of a team. The platform is the source of truth: a scheduled
  action reads the inventory every 15 minutes and records are matched by uuid.
* Starts, stops, restarts and backs up services, creates new services and
  requests their deletion.
* Orders a server with an Odoo from a provisioning template. A draft marked
  "Order Automatically" is ordered by the scheduled action "Calmo: order
  queued servers" without further confirmation.
* "Open on calmo.cloud" opens templates, servers, services and projects in
  the platform's admin panel, once the account's panel URL is set.
* The forms show what running the hosting business needs. Technical details
  (uuids, raw platform values, SSH and component details, the connection
  and the webhook) are shown in developer mode.

Setup
-----
1. Calmo Cloud > Configuration > Accounts: create an account and click
   "Connect to calmo.cloud". An owner or admin of the team approves the code
   shown on calmo.cloud; Odoo then renews its access by itself. Then
   "Synchronize Now". Only administrators sign in. In developer mode they
   can choose an API token of the team instead (Authentication: API Token)
   and change the API URL and the TLS verification. The synchronization
   fills in the team's panel URL from the platform hostnames.
2. Optional, for near real-time updates: create a model webhook on calmo.cloud
   (Developer > Webhooks) for the Server and ServiceOdoo events, with the
   account's webhook URL and secret (developer mode, administrators). A
   webhook only triggers a synchronization, its content is never applied.

Access rights: User (read), Operator (operate and create services),
Manager (delete services, order servers, configure).

Creating a demo from an automation rule
---------------------------------------
The module ships no automation. A rule executing Python code can use::

    service = env['calmo.service'].create({
        'name': record.partner_name or record.name,
        'type': 'demo',
    })
    service.action_create_on_platform()

Server and Odoo version come from the account's demo defaults. Run as
superuser, the call records a failure on the service and returns False
instead of raising.
""",
    'version': '18.0.1.2.3',
    'category': 'Services/Hosting',
    'author': 'HAV Media GmbH',
    'license': 'LGPL-3',
    'depends': ['mail'],
    'data': [
        'security/calmo_security.xml',
        'security/ir.model.access.csv',
        'data/ir_cron.xml',
        'wizard/calmo_account_connect_wizard_views.xml',
        'wizard/calmo_service_delete_wizard_views.xml',
        'views/calmo_account_views.xml',
        'views/calmo_project_views.xml',
        'views/calmo_server_views.xml',
        'views/calmo_service_views.xml',
        'views/calmo_provisioning_template_views.xml',
        'views/calmo_provisioning_views.xml',
        'views/calmo_menus.xml',
    ],
    'application': True,
    'installable': True,
}
