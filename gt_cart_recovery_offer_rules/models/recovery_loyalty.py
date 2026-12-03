from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .redemption import trusted


class RecoveryProgram(models.Model):
    _inherit = 'loyalty.program'

    gt_recovery_managed = fields.Boolean(readonly=True, copy=False)
    _unique_recovery_program = models.UniqueIndex('(website_id, company_id, currency_id) WHERE gt_recovery_managed')

    @api.model_create_multi
    def create(self, vals_list):
        if any(v.get('gt_recovery_managed') or self.env.context.get('default_gt_recovery_managed') for v in vals_list):
            raise AccessError('Recovery loyalty programs are maintained internally.')
        return super().create(vals_list)

    def write(self, vals):
        # Native confirmation adds partners to programs; it cannot change economics.
        if 'gt_recovery_managed' in vals or (set(vals) - {'partner_ids'} and self.filtered('gt_recovery_managed')):
            raise AccessError('Managed recovery programs cannot be changed.')
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _retain_managed_program(self):
        if self.filtered('gt_recovery_managed'):
            raise AccessError('Managed recovery programs are retained.')


class RecoveryCard(models.Model):
    _inherit = 'loyalty.card'

    @api.model_create_multi
    def create(self, vals_list):
        program_ids = [v.get('program_id', self.env.context.get('default_program_id')) for v in vals_list]
        if self.env['loyalty.program'].sudo().browse([p for p in program_ids if p]).filtered('gt_recovery_managed'):
            raise AccessError('Recovery loyalty cards are maintained internally.')
        return super().create(vals_list)

    def write(self, vals):
        if self.sudo().program_id.filtered('gt_recovery_managed') or (
                vals.get('program_id') and self.env['loyalty.program'].sudo().browse(vals['program_id']).gt_recovery_managed):
            raise AccessError('Managed recovery credentials cannot be changed.')
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _retain_managed_card(self):
        if self.sudo().program_id.filtered('gt_recovery_managed'):
            raise AccessError('Managed recovery credentials are retained.')


class RecoveryReward(models.Model):
    _inherit = 'loyalty.reward'

    @api.model_create_multi
    def create(self, vals_list):
        if not trusted(self.env) and self.env['loyalty.program'].sudo().browse([
                v.get('program_id', self.env.context.get('default_program_id')) for v in vals_list
                if v.get('program_id', self.env.context.get('default_program_id'))]).filtered('gt_recovery_managed'):
            raise AccessError('Managed recovery rewards are maintained internally.')
        return super().create(vals_list)

    def write(self, vals):
        if not trusted(self.env) and (self.sudo().program_id.filtered('gt_recovery_managed') or (
                vals.get('program_id') and self.env['loyalty.program'].sudo().browse(vals['program_id']).gt_recovery_managed)):
            raise AccessError('Managed recovery rewards cannot be changed.')
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _retain_managed_reward(self):
        if self.sudo().program_id.filtered('gt_recovery_managed'):
            raise AccessError('Managed recovery rewards are retained.')
