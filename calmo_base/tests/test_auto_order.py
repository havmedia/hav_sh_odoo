from datetime import timedelta
from unittest.mock import patch

from freezegun import freeze_time

from odoo.exceptions import UserError, ValidationError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.calmo_base.lib.client import CalmoApiError
from odoo.addons.calmo_base.models.calmo_provisioning import CalmoProvisioning

from .common import CalmoCommon

PROVISION = ('POST', 'provisioning-templates/template-1/provision')


class Killed(BaseException):
    """The process running the scheduled action is killed."""


@tagged('post_install', '-at_install')
class TestCalmoAutoOrder(CalmoCommon):

    def queued(self, user=None, **values):
        return self.env['calmo.provisioning'].with_user(user or self.env.user).create({
            'template_id': self.template.id,
            'customer_name': "ACME Inc.",
            'auto_order': True,
            **values,
        })

    def run_cron(self):
        """Run the scheduled action. Its commits are counted, not done.

        :return: the mocks of the commit and of the failure hook
        """
        with patch.object(CalmoProvisioning, '_calmo_commit', autospec=True) as commit, \
                patch.object(CalmoProvisioning, '_calmo_on_failed', autospec=True,
                             side_effect=CalmoProvisioning._calmo_on_failed) as on_failed:
            self.env['calmo.provisioning']._cron_order_queued()
        return commit, on_failed

    def test_cron_orders_a_queued_draft_once(self):
        provisioning = self.queued(user=self.manager).sudo()
        draft = self.queued(customer_name="Not Queued", auto_order=False)
        with self.mock_api({PROVISION: {'data': self.provisioning_data(status='pending')}}) as api:
            commit, on_failed = self.run_cron()
        self.assertEqual(len(api.called(*PROVISION)), 1)
        self.assertEqual(api.calls[0][3], {'customer_name': "ACME Inc."})
        # one commit before the order is sent, one after its answer
        self.assertEqual(commit.call_count, 2)
        # who queued the draft spent the money, not the scheduled action's user
        self.assertRecordValues(provisioning, [{
            'state': 'running', 'uuid': 'provisioning-1', 'ordered_by': self.manager.id,
        }])
        self.assertTrue(any("Ordered automatically" in message.body for message in provisioning.message_ids))
        self.assertEqual(draft.state, 'draft')

        # a second run, or a duplicated one, finds nothing to order
        with self.mock_api() as api:
            commit, on_failed = self.run_cron()
        self.assertFalse(api.calls)
        self.assertFalse(commit.called)

    def test_draft_is_checked_again_before_ordering(self):
        # found by the scheduled action, then changed before it locked them
        ordered = self.queued()
        ordered.write({'uuid': 'provisioning-1', 'state': 'running'})
        taken_off = self.queued(customer_name="Taken Off")
        taken_off.auto_order = False
        with self.mock_api() as api, \
                patch.object(CalmoProvisioning, '_calmo_on_failed', autospec=True) as on_failed, \
                patch.object(CalmoProvisioning, '_calmo_commit', autospec=True) as commit:
            ordered._calmo_order_queued()
            taken_off._calmo_order_queued()
        self.assertFalse(api.calls)
        self.assertFalse(on_failed.called)
        self.assertFalse(commit.called)
        self.assertRecordValues(ordered | taken_off, [
            {'state': 'running', 'uuid': 'provisioning-1', 'last_error': False},
            {'state': 'draft', 'uuid': False, 'last_error': False},
        ])

    def test_progress_is_notified(self):
        self.queued()
        self.queued(customer_name="AB")
        cron, progress = self.env.ref('calmo_base.ir_cron_calmo_order_provisionings')._add_progress()
        with self.mock_api({PROVISION: {'data': self.provisioning_data(status='pending')}}), \
                patch.object(CalmoProvisioning, '_calmo_commit', autospec=True):
            self.env['calmo.provisioning'].with_context(ir_cron_progress_id=progress.id)._cron_order_queued()
        self.assertRecordValues(progress, [{'done': 2, 'remaining': 0}])

    def test_order_is_marked_as_sent_before_it_is_sent(self):
        provisioning = self.queued(user=self.manager).sudo()
        seen = []
        with self.mock_api({PROVISION: {'data': self.provisioning_data(status='pending')}}) as api:
            with patch.object(CalmoProvisioning, '_calmo_commit', autospec=True, side_effect=lambda record: seen.append(
                    (len(api.calls), provisioning.state, bool(provisioning.ordered_at), provisioning.ordered_by))):
                self.env['calmo.provisioning']._cron_order_queued()
        self.assertEqual(seen, [(0, 'draft', True, self.manager), (1, 'running', True, self.manager)])

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_order_of_a_killed_run_is_never_sent_again(self):
        provisioning = self.queued()

        def killed(params, json):
            raise Killed()
        # the process dies while the order is on its way: what the first
        # commit recorded is all that is left
        # (not assertRaises, which would roll back what was written)
        with self.mock_api({PROVISION: killed}) as api:
            try:
                self.run_cron()
            except Killed:
                pass
            else:
                self.fail("The order was not sent")
        self.assertEqual(len(api.calls), 1)
        self.assertRecordValues(provisioning, [{'state': 'draft', 'uuid': False}])
        self.assertTrue(provisioning.ordered_at)
        # nobody orders it again, nor hides it
        with self.assertRaisesRegex(UserError, "was sent"), self.mock_api() as api:
            provisioning.with_user(self.manager).action_order()
        with self.assertRaisesRegex(UserError, "was sent"):
            provisioning.with_user(self.manager).action_cancel()
        self.assertFalse(api.calls)

        with self.mock_api({PROVISION: {'data': self.provisioning_data(status='pending')}}) as api:
            commit, on_failed = self.run_cron()
        self.assertFalse(api.calls)
        self.assertEqual(provisioning.state, 'failed')
        self.assertIn("may have gone through", provisioning.last_error)
        self.assertEqual(on_failed.call_count, 1)

    def test_accounts_without_token_or_archived_leave_the_order_to_a_person(self):
        other = self.env['calmo.account'].create({'name': "Other", 'api_url': 'https://calmo.test'})
        template = self.env['calmo.provisioning.template'].create({
            'account_id': other.id, 'uuid': 'template-2', 'name': "Other Template",
        })
        without_token = self.queued(template_id=template.id)
        archived = self.queued()
        self.account.active = False
        with self.mock_api() as api, \
                patch.object(CalmoProvisioning, '_calmo_on_auto_order_stopped', autospec=True) as stopped:
            commit, on_failed = self.run_cron()
        self.assertFalse(api.calls)
        self.assertFalse(on_failed.called)
        self.assertEqual(stopped.call_count, 2)
        self.assertRecordValues(without_token | archived, [
            {'state': 'draft', 'auto_order': False}, {'state': 'draft', 'auto_order': False},
        ])
        self.assertIn("archived or not connected to calmo.cloud", without_token.last_error)
        self.assertTrue(any("a person decides" in message.body for message in archived.message_ids))

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_unknown_outcome_fails_and_is_never_ordered_again(self):
        provisioning = self.queued()
        lost = CalmoApiError("The platform did not answer.", unknown_outcome=True)
        with self.mock_api({PROVISION: lost}) as api:
            commit, on_failed = self.run_cron()
        self.assertEqual(len(api.calls), 1)
        self.assertRecordValues(provisioning, [{'state': 'failed', 'uuid': False}])
        self.assertIn("may have gone through", provisioning.last_error)
        self.assertEqual(on_failed.call_count, 1)

        with self.mock_api() as api:
            self.run_cron()
        self.assertFalse(api.calls)
        self.assertEqual(provisioning.state, 'failed')

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_error_after_the_order_was_sent_fails_without_retry(self):
        # a user error too: once sent, no error says that nothing was ordered
        for error in (ValueError("broken answer"), ValidationError("broken constraint")):
            with self.subTest(error=error):
                provisioning = self.queued()
                with self.mock_api({PROVISION: {'data': self.provisioning_data(status='pending')}}) as api, \
                        patch.object(CalmoProvisioning, '_calmo_vals_from_api', side_effect=error):
                    commit, on_failed = self.run_cron()
                self.assertEqual(len(api.calls), 1)
                self.assertRecordValues(provisioning, [{'state': 'failed', 'uuid': False}])
                self.assertIn(str(error.args[0]), provisioning.last_error)
                self.assertIn("may have gone through", provisioning.last_error)
                self.assertTrue(provisioning.ordered_at)
                self.assertEqual(on_failed.call_count, 1)

    def test_refused_order_fails_with_the_platform_message(self):
        provisioning = self.queued()
        refusal = CalmoApiError("Your plan includes no more servers.", status=403)
        with self.mock_api({PROVISION: refusal}):
            commit, on_failed = self.run_cron()
        self.assertRecordValues(provisioning, [{
            'state': 'failed', 'last_error': "Your plan includes no more servers.",
            'ordered_by': False, 'ordered_at': False,
        }])
        self.assertEqual(on_failed.call_count, 1)

    def test_invalid_draft_fails_without_calling_the_platform(self):
        too_short = self.queued(customer_name="AB")
        self.template.asks_for_project = True
        without_project = self.queued()
        with self.mock_api() as api:
            commit, on_failed = self.run_cron()
        self.assertFalse(api.calls)
        self.assertEqual((too_short | without_project).mapped('state'), ['failed', 'failed'])
        self.assertIn("between 3 and 255", too_short.last_error)
        self.assertIn("asks for a project", without_project.last_error)
        self.assertEqual(on_failed.call_count, 2)

    def test_archived_template_fails(self):
        provisioning = self.queued()
        self.template.active = False
        with self.mock_api() as api:
            self.run_cron()
        self.assertFalse(api.calls)
        self.assertEqual(provisioning.state, 'failed')
        self.assertIn("no longer exists", provisioning.last_error)

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_order_that_did_not_reach_the_platform_is_retried(self):
        provisioning = self.queued()
        for error in (CalmoApiError("The platform could not be reached."),
                      CalmoApiError("Service Unavailable", status=503)):
            with self.mock_api({PROVISION: error}):
                commit, on_failed = self.run_cron()
            self.assertEqual(provisioning.state, 'draft')
            self.assertIn("tried again", provisioning.last_error)
            self.assertFalse(on_failed.called)
        with self.mock_api({PROVISION: {'data': self.provisioning_data(status='pending')}}):
            self.run_cron()
        self.assertRecordValues(provisioning, [{'state': 'running', 'last_error': False}])

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_order_that_never_reaches_the_platform_is_left_to_a_person(self):
        provisioning = self.queued()
        unreachable = CalmoApiError("The platform could not be reached.")
        with self.mock_api({PROVISION: unreachable}), \
                freeze_time(provisioning.create_date + timedelta(minutes=55)):
            self.run_cron()
        self.assertRecordValues(provisioning, [{'state': 'draft', 'auto_order': True, 'ordered_at': False}])

        with self.mock_api({PROVISION: unreachable}) as api, \
                freeze_time(provisioning.create_date + timedelta(minutes=65)), \
                patch.object(CalmoProvisioning, '_calmo_on_auto_order_stopped', autospec=True) as stopped:
            commit, on_failed = self.run_cron()
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(stopped.call_count, 1)
        self.assertFalse(on_failed.called)
        # nothing was ordered: it stays a draft that a manager may order
        self.assertRecordValues(provisioning, [{'state': 'draft', 'auto_order': False, 'ordered_at': False}])
        self.assertIn("for over an hour", provisioning.last_error)
        with self.mock_api() as api:
            self.run_cron()
        self.assertFalse(api.calls)

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_unreachable_account_is_not_called_again_in_the_same_run(self):
        first = self.queued()
        second = self.queued(customer_name="Second Inc.")
        with self.mock_api({PROVISION: CalmoApiError("Too Many Attempts.", status=429)}) as api:
            self.run_cron()
        self.assertEqual(len(api.calls), 1)
        self.assertEqual((first | second).mapped('state'), ['draft', 'draft'])
        self.assertIn("Too Many Attempts.", second.last_error)
        self.assertIn("tried again", second.last_error)

    def test_one_failure_does_not_stop_the_others(self):
        first = self.queued(customer_name="AB")
        second = self.queued()
        with self.mock_api({PROVISION: {'data': self.provisioning_data(status='pending')}}) as api:
            commit, on_failed = self.run_cron()
        self.assertEqual((first | second).mapped('state'), ['failed', 'running'])
        self.assertEqual(len(api.calls), 1)
        self.assertEqual(commit.call_count, 4)

    def test_refusal_hook_cancels_the_draft(self):
        provisioning = self.queued()
        with self.mock_api() as api, \
                patch.object(CalmoProvisioning, '_calmo_auto_order_refusal', return_value="the deal fell through."), \
                patch.object(CalmoProvisioning, '_calmo_on_auto_order_cancelled', autospec=True) as cancelled:
            commit, on_failed = self.run_cron()
        self.assertFalse(api.calls)
        self.assertEqual(provisioning.state, 'cancelled')
        self.assertFalse(on_failed.called)
        cancelled.assert_called_once_with(provisioning, "the deal fell through.")
        self.assertTrue(any("Not ordered automatically: the deal fell through." in message.body
                            for message in provisioning.message_ids))

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_failing_notes_keep_the_cancellation(self):
        provisioning = self.queued()
        with self.mock_api(), \
                patch.object(CalmoProvisioning, '_calmo_auto_order_refusal', return_value="the deal fell through."), \
                patch.object(type(provisioning), 'message_post', side_effect=ValueError("chatter")), \
                patch.object(CalmoProvisioning, '_calmo_on_auto_order_cancelled', side_effect=ValueError("hook")):
            self.run_cron()
        self.assertEqual(provisioning.state, 'cancelled')

    def test_hold_hook_leaves_the_draft_to_a_person(self):
        provisioning = self.queued()
        with self.mock_api() as api, \
                patch.object(CalmoProvisioning, '_calmo_auto_order_hold', return_value="the option was turned off."):
            commit, on_failed = self.run_cron()
        self.assertFalse(api.calls)
        self.assertFalse(on_failed.called)
        self.assertRecordValues(provisioning, [{
            'state': 'draft', 'auto_order': False, 'last_error': "the option was turned off.",
        }])

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_failing_refusal_hook_fails_the_draft_without_ordering(self):
        provisioning = self.queued()
        with self.mock_api() as api, \
                patch.object(CalmoProvisioning, '_calmo_auto_order_refusal', side_effect=ValueError("hook")):
            commit, on_failed = self.run_cron()
        self.assertFalse(api.calls)
        self.assertRecordValues(provisioning, [{'state': 'failed', 'last_error': "hook"}])
        self.assertEqual(on_failed.call_count, 1)

    @mute_logger('odoo.addons.calmo_base.models.calmo_provisioning')
    def test_failing_note_keeps_the_order(self):
        provisioning = self.queued()
        with self.mock_api({PROVISION: {'data': self.provisioning_data(status='pending')}}), \
                patch.object(type(provisioning), 'message_post', side_effect=ValueError("chatter")):
            self.run_cron()
        self.assertRecordValues(provisioning, [{'state': 'running', 'uuid': 'provisioning-1'}])

    def test_trigger_schedules_the_cron(self):
        cron = self.env.ref('calmo_base.ir_cron_calmo_order_provisionings')
        Trigger = self.env['ir.cron.trigger']
        before = Trigger.search([('cron_id', '=', cron.id)])
        self.env['calmo.provisioning']._calmo_trigger_auto_order()
        self.assertEqual(len(Trigger.search([('cron_id', '=', cron.id)]) - before), 1)
        self.assertRecordValues(cron, [{
            'active': True, 'interval_number': 5, 'interval_type': 'minutes',
            'code': 'model._cron_order_queued()', 'user_id': self.env.ref('base.user_root').id,
        }])

    def test_manual_order_of_a_queued_draft(self):
        provisioning = self.queued()
        with self.mock_api({PROVISION: {'data': self.provisioning_data(status='pending')}}):
            provisioning.with_user(self.manager).action_order()
        with self.mock_api() as api:
            self.run_cron()
        self.assertFalse(api.calls)
        self.assertRecordValues(provisioning, [{'state': 'running', 'ordered_by': self.manager.id}])
