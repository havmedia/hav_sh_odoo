{
    'name': 'Calmo Cloud Subscriptions',
    'summary': 'Link calmo.cloud servers to the subscriptions that pay for them',
    'description': """
Calmo Cloud Subscriptions
=========================
Links every server mirrored from calmo.cloud to the subscription line that
pays for it and shows both kinds of mismatch.

* Products: mark a product as hosting product and, optionally, give it the
  provisioning template that sets up its server.
* Servers: link a server to a subscription line. Its billing status tells
  whether it is internal, not linked, paid by a running subscription or left
  with an ended one. "Suggest Subscription" links servers whose customer has
  exactly one hosting line without a server.
* Calmo Cloud > Billing lists the servers without subscription, the servers
  with an ended subscription and the hosting lines without server.
* Confirming a new subscription prepares a draft server order for each line
  whose product has a provisioning template, and schedules an activity for
  the salesperson: the order is placed from the draft. When the server is
  ready, it is linked to the line.
* Products marked "Order automatically" (managers only) skip the draft: the
  server order is queued and placed a few minutes after the confirmation,
  so a confirmed subscription orders a paid server without a second click.
  A failure schedules an activity on the subscription.
* Confirming a renewal moves the server links to the lines of the renewal.
* Closing a subscription stops or deletes nothing: an activity asks the
  salesperson what happens to each of its servers.
""",
    'version': '18.0.1.1.1',
    'category': 'Services/Hosting',
    'author': 'HAV Media GmbH',
    'license': 'LGPL-3',
    'depends': ['calmo_base', 'sale_subscription'],
    'data': [
        'views/product_template_views.xml',
        'views/calmo_server_views.xml',
        'views/calmo_provisioning_views.xml',
        'views/sale_order_views.xml',
        'views/res_partner_views.xml',
        'views/calmo_billing_views.xml',
    ],
    'installable': True,
}
