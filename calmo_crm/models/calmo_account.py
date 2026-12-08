from odoo import _, fields, models
from odoo.exceptions import UserError

from odoo.addons.calmo_base.lib.client import CalmoApiError

# model of the legacy module hav_hav_sh, only ever accessed dynamically
LEGACY_MODEL = 'havsh.odoo'


class CalmoAccount(models.Model):
    _inherit = 'calmo.account'

    legacy_import_available = fields.Boolean(compute='_compute_legacy_import_available')

    def _compute_legacy_import_available(self):
        self.legacy_import_available = LEGACY_MODEL in self.env

    def _calmo_legacy_records(self):
        """Return every Odoo of the legacy module that was created on the platform."""
        if LEGACY_MODEL not in self.env:
            raise UserError(_("The legacy HAV.sh module is not installed."))
        return self.env[LEGACY_MODEL].sudo().with_context(active_test=False).search(
            [('uuid', '!=', False)], order='id',
        )

    def action_import_legacy_links(self):
        """Mirror the Odoos of the legacy HAV.sh module as services of this
        account and take over their links to opportunities.

        Services imported before are left alone, so the import can be run
        again at any time.
        """
        self._calmo_check_group('calmo_base.group_calmo_manager')
        self.ensure_one()
        counts = dict.fromkeys(('matched', 'deleted', 'skipped', 'linked', 'known'), 0)
        for legacy in self._calmo_legacy_records():
            service = self.env['calmo.service'].sudo()._calmo_find(self, legacy.uuid)
            if service and service.legacy_record_id == legacy.id:
                counts['known'] += 1
                continue
            if service:
                counts['matched'] += 1
            else:
                service, outcome = self._calmo_import_legacy_service(legacy)
                counts[outcome] += 1
                if not service:
                    continue
            vals = {'legacy_record_id': legacy.id}
            lead = self._calmo_legacy_lead(legacy)
            if lead and not service.lead_id:
                vals['lead_id'] = lead.id
                counts['linked'] += 1
            service.write(vals)
            service.message_post(body=_("Imported from the legacy HAV.sh record %s.", legacy._get_html_link()))
        return self._calmo_notification(_(
            "Legacy import done. Matched: %(matched)s. Recorded as deleted: %(deleted)s. Skipped: %(skipped)s. "
            "Linked to an opportunity: %(linked)s. Imported before: %(known)s.",
            **counts,
        ))

    def _calmo_import_legacy_service(self, legacy):
        """Mirror the service of a legacy record that is not mirrored yet.

        :return: the service (or nothing) and the outcome: ``matched``,
            ``deleted`` or ``skipped``
        """
        self.ensure_one()
        Service = self.env['calmo.service'].sudo()
        try:
            data = self._client().get(f'{Service._calmo_api_path}/{legacy.uuid}').get('data') or {}
        except CalmoApiError as error:
            if error.not_found:
                return self._calmo_create_deleted_legacy_service(legacy), 'deleted'
            if error.status == 403:
                # the service exists but belongs to a team this account does not reach
                return Service, 'skipped'
            raise UserError(str(error)) from error
        # empty while the same service is being created from Odoo
        service = Service._calmo_upsert_from_api(self, [data])
        return service, 'matched' if service else 'skipped'

    def _calmo_create_deleted_legacy_service(self, legacy):
        self.ensure_one()
        Service = self.env['calmo.service'].sudo()
        known_types = Service._fields['type'].get_values(self.env)
        return Service.with_context(mail_create_nolog=True, mail_create_nosubscribe=True).create({
            'account_id': self.id,
            'uuid': legacy.uuid,
            'name': legacy.name or legacy.uuid,
            'description': legacy.description,
            'version': legacy.version,
            'type': legacy.type if legacy.type in known_types else 'other',
            'state': 'deleted',
            'active': False,
            'platform_created_at': legacy.odoo_created_at,
            'platform_updated_at': legacy.odoo_updated_at,
            'platform_deleted_at': legacy.odoo_deleted_at,
        })

    def _calmo_legacy_lead(self, legacy):
        if legacy.res_model != 'crm.lead' or not legacy.res_id:
            return self.env['crm.lead']
        return self.env['crm.lead'].sudo().browse(legacy.res_id).exists()
