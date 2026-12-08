{
    'name': 'Calmo Cloud - CRM',
    'summary': 'Link the Odoo services of calmo.cloud to opportunities',
    'description': """
Calmo Cloud - CRM
=================
Links Odoo services of calmo.cloud to CRM opportunities.

* A service has an opportunity; the opportunity form shows its services in a
  smart button. A service created from there is a demo named after the
  customer and linked to the opportunity.
* When opportunities are merged, their services move to the remaining one.
* An automation rule on opportunities can create a linked demo with::

    service = env['calmo.service'].create({
        'name': record.partner_name or record.name,
        'type': 'demo',
        'lead_id': record.id,
    })
    service.action_create_on_platform()

* Migration from the legacy HAV.sh module: while that module is installed,
  Calmo Cloud > Configuration > Accounts > "Import links from legacy HAV.sh
  module" mirrors every legacy Odoo that has a uuid (as a deleted service when
  the platform no longer has it) and copies its opportunity link. Running it
  again changes nothing.
""",
    'version': '18.0.1.0.0',
    'category': 'Services/Hosting',
    'author': 'HAV Media GmbH',
    'license': 'LGPL-3',
    'depends': ['calmo_base', 'crm'],
    'data': [
        'views/calmo_service_views.xml',
        'views/calmo_account_views.xml',
        'views/crm_lead_views.xml',
    ],
    'installable': True,
}
