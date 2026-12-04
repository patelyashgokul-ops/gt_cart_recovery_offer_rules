import json
from odoo import fields, models
from odoo.exceptions import ValidationError


class RecoveryEvaluateWizard(models.TransientModel):
    _name = 'gt.cart.recovery.evaluate.wizard'
    _description = 'Manager cart recovery evaluation'

    order_id = fields.Many2one('sale.order', required=True)
    company_id = fields.Many2one(related='order_id.company_id')
    website_id = fields.Many2one(related='order_id.website_id')
    offer_id = fields.Many2one('gt.cart.recovery.offer', readonly=True)
    result = fields.Text(readonly=True)
    rule_id = fields.Many2one('gt.cart.recovery.rule', readonly=True)
    eligible_revenue = fields.Float(readonly=True)
    requested_discount = fields.Float(readonly=True)
    maximum_safe_discount = fields.Float(readonly=True)
    approved_discount = fields.Float(readonly=True)
    estimated_final_margin_percent = fields.Float(readonly=True)
    cancellation_reason = fields.Char()

    def _store_result(self, result):
        names = ('rule_id', 'eligible_revenue', 'requested_discount', 'maximum_safe_discount',
                 'approved_discount', 'estimated_final_margin_percent')
        self.write({name: result.get(name, False) for name in names})


    def _check_manager(self):
        self.ensure_one()
        self.check_access('write')
        self.env['gt.cart.recovery.margin.engine']._check_actor(self.order_id)

    def action_evaluate(self):
        self._check_manager()
        result = self.env['gt.cart.recovery.service']._evaluate(self.order_id)
        self._store_result(result)
        self.result = json.dumps(result, indent=2, default=str)
        return self._reopen()

    def action_generate(self):
        self._check_manager()
        result = self.env['gt.cart.recovery.service']._generate(self.order_id)
        self._store_result(result)
        self.write({'result': json.dumps(result, indent=2, default=str), 'offer_id': result.get('offer_id')})
        return self._reopen()

    def action_cancel_offer(self):
        self._check_manager()
        if not self.offer_id or self.offer_id.original_order_id != self.order_id:
            raise ValidationError('Select the matching offer.')
        reason = (self.cancellation_reason or '').strip()
        if len(reason) < 8:
            raise ValidationError('Provide a meaningful cancellation reason (at least 8 characters).')
        self.offer_id._transition('cancelled', reason)
        return self._reopen()

    def action_open_offer(self):
        self._check_manager()
        self.offer_id.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.cart.recovery.offer',
                'res_id': self.offer_id.id, 'view_mode': 'form'}

    def _reopen(self):
        return {'type': 'ir.actions.act_window', 'res_model': self._name,
                'res_id': self.id, 'view_mode': 'form', 'target': 'new'}
