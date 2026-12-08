from odoo.tests import Form, new_test_user, tagged

from odoo.addons.calmo_base.tests.common import CalmoCommon, page


@tagged('post_install', '-at_install')
class TestCalmoCrmLead(CalmoCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.Service = cls.env['calmo.service']
        cls.partner = cls.env['res.partner'].create({'name': "ACME Inc.", 'is_company': True})
        cls.lead = cls.env['crm.lead'].create({
            'name': "ERP for ACME",
            'type': 'opportunity',
            'partner_id': cls.partner.id,
        })
        cls.seller = new_test_user(
            cls.env, login='calmo_seller', groups='sales_team.group_sale_salesman_all_leads,calmo_base.group_calmo_operator',
        )
        cls.salesman = new_test_user(cls.env, login='calmo_salesman', groups='sales_team.group_sale_salesman_all_leads')

    def service(self, **values):
        return self.Service.create({
            'account_id': self.account.id,
            'name': "Demo ACME",
            'server_id': self.server.id,
            'version': '19.0',
            **values,
        })

    def test_services_of_a_lead(self):
        demo = self.service(lead_id=self.lead.id)
        deleted = self.service(lead_id=self.lead.id, uuid='service-gone', state='deleted', active=False)
        self.service(name="Unrelated")
        lead = self.lead.with_user(self.seller)
        self.assertEqual(lead.calmo_service_ids, demo)
        self.assertEqual(lead.calmo_service_count, 1)
        self.assertEqual(deleted.lead_id, self.lead)

    def test_deleting_the_lead_keeps_the_service(self):
        demo = self.service(lead_id=self.lead.id)
        self.lead.unlink()
        self.assertTrue(demo.exists())
        self.assertFalse(demo.lead_id)

    def test_action_opens_the_services_of_the_lead(self):
        action = self.lead.with_user(self.seller).action_view_calmo_services()
        self.assertEqual(action['res_model'], 'calmo.service')
        self.assertEqual(action['domain'], [('lead_id', '=', self.lead.id)])
        context = action['context']
        self.assertEqual(context['default_lead_id'], self.lead.id)
        self.assertEqual(context['default_type'], 'demo')
        self.assertEqual(context['default_name'], "ACME Inc.")
        self.assertIn("ERP for ACME", context['default_description'])

    def test_action_names_the_service_after_the_lead_without_customer(self):
        lead = self.env['crm.lead'].create({'name': "Shop Project", 'type': 'opportunity'})
        self.assertEqual(lead.action_view_calmo_services()['context']['default_name'], "Shop Project")

    def test_demo_created_from_the_lead(self):
        self.account.demo_server_id = self.server
        context = self.lead.action_view_calmo_services()['context']
        with Form(self.Service.with_user(self.seller).with_context(context)) as form:
            self.assertEqual(form.type, 'demo')
            self.assertEqual(form.lead_id, self.lead)
        service = form.record
        self.assertEqual(service.name, "ACME Inc.")
        created = {'data': self.service_data('service-new', name="ACME Inc.", type='demo', is_running=False)}
        with self.mock_api({('POST', 'service-odoo'): created}) as api:
            self.assertTrue(service.action_create_on_platform())
        payload = api.called('POST', 'service-odoo')[0][3]
        self.assertEqual(payload['type'], 'demo')
        self.assertEqual(payload['server_uuid'], 'server-1')
        self.assertIn("ERP for ACME", payload['description'])
        self.assertNotIn('lead_id', payload)
        self.assertEqual(service.state, 'requested')
        self.assertEqual(service.lead_id, self.lead)
        self.assertEqual(self.lead.calmo_service_count, 1)

    def test_automation_creates_a_demo_for_a_lead(self):
        # what the portal's automation rule does, as superuser
        self.account.demo_server_id = self.server
        service = self.Service.create({'name': self.lead.partner_name, 'type': 'demo', 'lead_id': self.lead.id})
        with self.mock_api({('POST', 'service-odoo'): {'data': self.service_data('service-new', type='demo')}}):
            self.assertTrue(service.action_create_on_platform())
        self.assertEqual(service.uuid, 'service-new')
        self.assertEqual(service.lead_id, self.lead)

    def test_sync_keeps_the_lead(self):
        demo = self.service(uuid='service-1', state='active', lead_id=self.lead.id)
        with self.mock_api({('GET', 'service-odoo'): page([self.service_data(name="Renamed")])}):
            self.account._sync_services()
        self.assertEqual(demo.name, "Renamed")
        self.assertEqual(demo.lead_id, self.lead)

    def test_merged_opportunities_keep_their_services(self):
        other = self.env['crm.lead'].create({
            'name': "ERP for ACME (duplicate)", 'type': 'opportunity', 'partner_id': self.partner.id,
        })
        demo = self.service(lead_id=self.lead.id)
        deleted = self.service(lead_id=other.id, uuid='service-gone', state='deleted', active=False)
        merged = (self.lead | other).with_user(self.seller)._merge_opportunity(max_length=None)
        self.assertEqual((demo | deleted).lead_id, merged)
        self.assertEqual(merged.calmo_service_count, 1)

    def test_lead_form_button_is_for_calmo_users(self):
        arch = self.env['crm.lead'].with_user(self.seller).get_views([(False, 'form')])['views']['form']['arch']
        self.assertIn('action_view_calmo_services', arch)
        views = self.env['crm.lead'].with_user(self.salesman).get_views([(False, 'form')])
        self.assertNotIn('action_view_calmo_services', views['views']['form']['arch'])
        self.assertNotIn('calmo_service_count', views['models']['crm.lead']['fields'])

    def test_salesman_without_calmo_access_reads_the_lead(self):
        self.service(lead_id=self.lead.id)
        lead = self.lead.with_user(self.salesman)
        self.assertEqual(lead.read(['name'])[0]['name'], "ERP for ACME")
        self.assertNotIn('calmo_service_count', lead.fields_get())
        self.assertNotIn('calmo_service_ids', lead.read()[0])

    def test_service_views_show_the_lead_to_salesmen(self):
        for user, visible in ((self.seller, True), (self.operator, False)):
            with self.subTest(user=user.login):
                views = self.Service.with_user(user).get_views([(False, 'list'), (False, 'form'), (False, 'search')])
                for view_type in ('list', 'form', 'search'):
                    self.assertEqual('lead_id' in views['views'][view_type]['arch'], visible)

    def test_operator_links_a_service_to_a_lead(self):
        demo = self.service(uuid='service-1', state='active')
        demo.with_user(self.seller).lead_id = self.lead
        self.assertEqual(self.lead.calmo_service_ids, demo)
