"""Stored projections of immutable evidence; no current price or cost lookup."""
import math

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from .recovery_rule import MANAGER


class ReportingOffer(models.Model):
    _inherit = 'gt.cart.recovery.offer'

    issued_at = fields.Datetime(compute='_compute_issue_evidence', store=True, index=True)
    issued_rule_name = fields.Char(readonly=True)
    original_order_state = fields.Selection(related='original_order_id.state', store=True, readonly=True)
    recovered_order_state = fields.Selection(related='recovered_order_id.state', store=True, readonly=True)
    website_recovery_enabled = fields.Boolean(related='website_id.gt_cart_recovery_enabled', store=True, readonly=True,
        groups='gt_cart_recovery_offer_rules.group_recovery_user')
    reminder_ids = fields.One2many('gt.cart.recovery.reminder', 'offer_id', readonly=True)
    exception_ids = fields.One2many('gt.cart.recovery.exception', 'offer_id', readonly=True, groups=MANAGER)
    financial_complete = fields.Boolean(compute='_compute_recovery_financials', store=True, groups=MANAGER)
    recovered_revenue = fields.Monetary(compute='_compute_recovery_financials', store=True, groups=MANAGER)
    recovered_cost = fields.Monetary(compute='_compute_recovery_financials', store=True, groups=MANAGER)
    recovered_profit = fields.Monetary(compute='_compute_recovery_financials', store=True, groups=MANAGER,
        string='Estimated gross product profit')
    recovered_discount = fields.Monetary(compute='_compute_recovery_financials', store=True, groups=MANAGER)
    margin_reduction = fields.Monetary(compute='_compute_recovery_financials', store=True, groups=MANAGER,
        string='Margin-specific requested discount reduction')
    fixed_cap_reduction = fields.Monetary(compute='_compute_recovery_financials', store=True, groups=MANAGER)

    @api.depends('event_ids.event_type', 'event_ids.event_datetime')
    def _compute_issue_evidence(self):
        for offer in self:
            dates = offer.event_ids.filtered(lambda e: e.event_type == 'activated').mapped('event_datetime')
            offer.issued_at = min(dates) if dates else False

    @api.depends('final_snapshot', 'state', 'requested_discount', 'approved_discount',
                 'fixed_cap_enabled', 'fixed_discount_cap', 'percentage_discount_cap')
    def _compute_recovery_financials(self):
        for offer in self:
            snap = offer.final_snapshot or {}
            complete = offer.state == 'redeemed' and all(
                isinstance(snap.get(k), (int, float)) and not isinstance(snap[k], bool)
                and math.isfinite(snap[k]) for k in ('net_revenue', 'cost', 'discount'))
            complete = bool(complete and snap.get('currency_id') == offer.currency_id.id
                            and snap.get('order_id') == offer.recovered_order_id.id
                            and snap.get('company_id') == offer.company_id.id
                            and snap.get('website_id') == offer.website_id.id
                            and snap['net_revenue'] > 0 and snap['cost'] > 0 and snap['discount'] > 0)
            offer.financial_complete = complete
            offer.recovered_revenue = snap['net_revenue'] if complete else 0
            offer.recovered_cost = snap['cost'] if complete else 0
            offer.recovered_profit = snap['net_revenue'] - snap['cost'] if complete else 0
            offer.recovered_discount = snap['discount'] if complete else 0
            # Fixed cap is allocated first. Only the additional reduction from
            # that capped request to the issued approval is margin-specific.
            requested = min(offer.requested_discount, offer.percentage_discount_cap)
            capped = min(requested, offer.fixed_discount_cap) if offer.fixed_cap_enabled else requested
            offer.fixed_cap_reduction = max(0, requested - capped) if complete else 0
            offer.margin_reduction = max(0, capped - offer.approved_discount) if complete else 0

    def _transition(self, target, reason):
        result = super()._transition(target, reason)
        if target == 'active':
            self._internal_update({'issued_rule_name': self.rule_id.name})
        self.env['gt.cart.recovery.exception']._record(self.original_order_id, reason, offer=self)
        return result

    def action_open_reminders(self):
        self.ensure_one()
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'name': 'Recovery reminders',
            'res_model': 'gt.cart.recovery.reminder', 'view_mode': 'list,form', 'domain': [('offer_id', '=', self.id)]}

    def action_open_exceptions(self):
        self.ensure_one()
        self.check_access('read')
        if not self.env.user.has_group(MANAGER):
            raise AccessError('Only Recovery Managers may review exceptions.')
        return {'type': 'ir.actions.act_window', 'name': 'Recovery exceptions',
            'res_model': 'gt.cart.recovery.exception', 'view_mode': 'list,form', 'domain': [('offer_id', '=', self.id)]}

    def _export_rows(self, fields, *, _is_toplevel_call=True):
        projections = {'recovered_revenue', 'recovered_cost', 'recovered_profit',
                       'recovered_discount', 'margin_reduction', 'fixed_cap_reduction'}
        selected = {path[0].split('@')[0] for path in fields if path} & projections
        if selected:
            for name in selected:
                self.check_field_access(self._fields[name], 'read')
            if any(record.state == 'redeemed' and not record.financial_complete for record in self):
                raise ValidationError('Financial snapshots are incomplete. Filter to Financial Complete records before exporting recovery amounts; export completeness status separately for review.')
        return super()._export_rows(fields, _is_toplevel_call=_is_toplevel_call)


class ReportingEvent(models.Model):
    _inherit = 'gt.cart.recovery.event'

    abandonment_identity = fields.Char(readonly=True, index=True, groups=MANAGER)
    abandonment_recorded = fields.Boolean(readonly=True, index=True)
    positive_episode = fields.Boolean(readonly=True)
    no_discount_episode = fields.Boolean(readonly=True)
    episode_instrumented = fields.Boolean(readonly=True)
    currency_id = fields.Many2one(related='sale_order_id.currency_id', store=True, readonly=True)


class ReportingReminder(models.Model):
    _inherit = 'gt.cart.recovery.reminder'

    currency_id = fields.Many2one(related='sale_order_id.currency_id', store=True, readonly=True)
    cart_access_digest = fields.Char(exportable=False)

    def _export_rows(self, fields, *, _is_toplevel_call=True):
        if any(path and path[0].split('@')[0] == 'cart_access_digest' for path in fields):
            raise AccessError('Recovery access proofs cannot be exported.')
        if any(len(path) > 1 and path[0] == 'mail_id' for path in fields):
            raise AccessError('Credential-bearing recovery mail payloads cannot be exported through recovery reports.')
        return super()._export_rows(fields, _is_toplevel_call=_is_toplevel_call)


class ReportingOrder(models.Model):
    _inherit = 'sale.order'

    recovery_analytics_offer_ids = fields.One2many('gt.cart.recovery.offer', 'recovered_order_id', readonly=True)
    recovery_analytics_event_ids = fields.One2many('gt.cart.recovery.event', 'sale_order_id', readonly=True)


class RecoveryReportWizard(models.TransientModel):
    _name = 'gt.cart.recovery.report.wizard'
    _description = 'Select Recovery Report Currency'

    currency_id = fields.Many2one('res.currency', required=True, default=lambda s: s.env.company.currency_id)

    def action_open(self):
        self.ensure_one()
        if not self.env.user.has_group(MANAGER):
            raise AccessError('Financial reports require a Recovery Manager.')
        self.check_access('read')
        view = self.env.ref('gt_cart_recovery_offer_rules.recovery_revenue_pivot')
        return {'type': 'ir.actions.act_window', 'name': 'Gross recovery activity · ' + self.currency_id.name,
            'res_model': 'gt.cart.recovery.offer', 'view_mode': 'pivot,list,form',
            'views': [(view.id, 'pivot'), (False, 'list'), (False, 'form')],
            'domain': [('currency_id', '=', self.currency_id.id), ('state', '=', 'redeemed'),
                ('redemption_status', '=', 'redeemed'), ('financial_complete', '=', True)],
            'context': {'pivot_measures': ['recovered_revenue', 'recovered_profit', 'recovered_discount']}}

