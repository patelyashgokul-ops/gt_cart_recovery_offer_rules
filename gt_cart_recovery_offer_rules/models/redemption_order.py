from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.http import request

from .redemption import trusted, internal, MESSAGE
from .recovery_rule import MANAGER


class RedemptionOrder(models.Model):
    _inherit = 'sale.order'

    gt_recovery_offer_id = fields.Many2one('gt.cart.recovery.offer', readonly=True, copy=False, ondelete='restrict', groups=MANAGER)

    def _recovery_offer(self):
        self.ensure_one()
        return self.sudo().gt_recovery_offer_id

    def _recovery_set_offer(self, offer):
        self.ensure_one()
        return super(RedemptionOrder, self.sudo()).write({'gt_recovery_offer_id': offer.id if offer else False})

    def _recovery_managed_lines(self):
        self.ensure_one()
        offer = self._recovery_offer()
        return self.order_line.filtered(lambda l: offer and l.coupon_id == offer.managed_coupon_id
                                        and l.reward_id in offer.managed_coupon_id.program_id.reward_ids)

    @api.model_create_multi
    def create(self, vals_list):
        if any(v.get('gt_recovery_offer_id') or self.env.context.get('default_gt_recovery_offer_id') for v in vals_list):
            raise AccessError('Recovery associations are maintained internally.')
        return super().create(vals_list)

    def write(self, vals):
        if 'gt_recovery_offer_id' in vals:
            raise AccessError('Recovery associations are maintained internally.')
        protected = {'partner_id', 'partner_invoice_id', 'partner_shipping_id', 'website_id', 'company_id',
                     'pricelist_id', 'currency_id', 'fiscal_position_id', 'order_line', 'applied_coupon_ids',
                     'code_enabled_rule_ids', 'coupon_point_ids', 'state'}
        if protected & vals.keys() and not trusted(self.env):
            self.check_access('write')
            for order in self.sorted('id'):
                order._recovery_lock_cart()
                offer = order._recovery_offer()
                if not offer:
                    continue
                if vals.get('state') == 'sale' and order.state != 'sale':
                    raise ValidationError('Use validated order confirmation for this recovery order.')
                if offer._protected_reservation() and protected & vals.keys():
                    # Native pending post-processing may mark a quotation sent.
                    if vals == {'state': 'sent'}:
                        continue
                    raise ValidationError('Payment is being processed. This order cannot be changed.')
                if {'applied_coupon_ids', 'code_enabled_rule_ids', 'coupon_point_ids'} & vals.keys():
                    raise ValidationError('This offer cannot be combined with another promotion.')
        return super().write(vals)

    def _try_apply_code(self, code):
        self.ensure_one()
        # A managed code is not a bearer credential, including on another cart.
        if (self._recovery_offer() or str(code).startswith('GTR-') or
                self.env['loyalty.card'].sudo().search([('code', '=', code)], limit=1).program_id.gt_recovery_managed):
            return {'error': self.env._('This offer cannot be combined with another promotion.')}
        return super()._try_apply_code(code)

    def _apply_program_reward(self, reward, coupon, **kwargs):
        if (self._recovery_offer() or reward.program_id.gt_recovery_managed or coupon.program_id.gt_recovery_managed) and not trusted(self.env):
            return {'error': self.env._('Please use your personal recovery page to apply this offer.')}
        return super()._apply_program_reward(reward, coupon, **kwargs)

    def _get_program_domain(self):
        return super()._get_program_domain() + [('gt_recovery_managed', '=', False)]

    def _get_no_effect_on_threshold_lines(self):
        lines = super()._get_no_effect_on_threshold_lines()
        if self._recovery_offer():
            lines |= self.order_line.filtered(lambda line: line.is_delivery or line.is_downpayment)
        return lines

    def _get_update_prices_lines(self):
        lines = super()._get_update_prices_lines()
        for order in self:
            lines -= order._recovery_managed_lines()
        return lines

    def _recompute_taxes(self):
        for order in self:
            if not order._recovery_offer():
                super(RedemptionOrder, order)._recompute_taxes()
                continue
            # Native checkout refreshes every line's taxes. The standard reward
            # was already allocated for precise mapped tax groups; its frozen
            # evidence must remain intact while commercial lines are refreshed.
            commercial = (order.order_line - order._recovery_managed_lines()).filtered(lambda line: not line.display_type)
            commercial.with_context(recompute_unit_price_on_tax_change=True)._compute_tax_ids()

    def _get_applied_coupon_codes(self):
        if self._recovery_offer():
            # Standard GA4 tracking must not receive the private managed code.
            return ''
        return super()._get_applied_coupon_codes()

    def _get_claimable_rewards(self, *args, **kwargs):
        if len(self) == 1 and self._recovery_offer():
            return {}
        result = super()._get_claimable_rewards(*args, **kwargs)
        return {c: r for c, r in result.items() if not c.program_id.gt_recovery_managed}

    def _update_programs_and_rewards(self):
        ordinary = self.filtered(lambda order: not order._recovery_offer())
        if ordinary:
            return super(RedemptionOrder, ordinary)._update_programs_and_rewards()
        # Managed allocations are frozen and checked before payment. Do not run
        # automatic programs which could silently remove legitimate discounts.

    def action_confirm(self):
        self.check_access('write')
        snapshots = {}
        for order in self.sorted('id'):
            order._recovery_lock_cart()
            offer = order._recovery_offer()
            if not offer or order.state == 'sale':
                continue
            reservation = offer._protected_reservation()
            if reservation:
                if not reservation.transaction_id._recovery_sync() or reservation.transaction_id.state not in ('authorized', 'done'):
                    raise ValidationError('Payment must be verified before this order can be confirmed.')
                snapshots[offer.id] = reservation.snapshot
            else:
                # Explicit backend/offline confirmation: no invented payment.
                actor_env = request.env if request else self.env
                if not actor_env.user.has_group(MANAGER):
                    raise AccessError('Recovery order confirmation requires verified payment or a Recovery Manager.')
                actor_env['gt.cart.recovery.margin.engine']._check_actor(order.with_env(actor_env))
                order.with_env(actor_env).check_access('write')
                snapshots[offer.id] = offer._validate_checkout() | {'confirmation_evidence': 'manager_offline', 'user_id': self.env.uid}
        pending = self.filtered(lambda order: not (order._recovery_offer() and order.state == 'sale'))
        result = super(RedemptionOrder, internal(pending)).action_confirm() if pending else True
        for order in self:
            offer = order._recovery_offer()
            if offer and offer.id in snapshots and order.state == 'sale':
                offer._redeem(snapshots[offer.id])
            elif not offer:
                unused = self.env['gt.cart.recovery.offer'].sudo().search([
                    ('original_order_id', '=', order.id), ('state', '=', 'active')])
                # Phase 2 retains lazy purchase closure for untouched offers.
                for pending in unused.filtered('token_issued_at'):
                    pending._transition('cancelled', 'PURCHASE_COMPLETED_WITHOUT_OFFER')
        return result

    def _action_confirm(self):
        for order in self:
            if order._recovery_offer() and not trusted(self.env):
                raise ValidationError('Use validated confirmation for this recovery order.')
        return super()._action_confirm()

    def _action_cancel(self):
        self.check_access('write')
        for order in self.sorted('id'):
            order._recovery_lock_cart()
            if order._recovery_offer() and order._recovery_offer()._protected_reservation() and order.state != 'sale':
                raise ValidationError('Payment is being processed. Review the payment before cancelling.')
        return super(RedemptionOrder, internal(self))._action_cancel()


class RedemptionLine(models.Model):
    _inherit = 'sale.order.line'

    def _recovery_check_mutation(self, values=None, deleting=False):
        if trusted(self.env):
            return
        self.check_access('unlink' if deleting else 'write')
        # Native website rendering clears alerts on all lines. These metadata
        # writes do not alter commercial pricing or the managed allocation.
        noncommercial = {'name', 'sequence', 'alerts', 'qty_delivered', 'qty_delivered_method',
                         'qty_delivered_percent', 'qty_invoiced', 'qty_invoiced_posted',
                         'qty_to_invoice', 'invoice_status', 'invoice_lines', 'move_ids'}
        if not deleting and values and set(values) <= noncommercial:
            return
        for order in self.order_id.sorted('id'):
            order._recovery_lock_cart()
            offer = order._recovery_offer()
            if not offer:
                continue
            if offer._protected_reservation():
                raise ValidationError('Payment is being processed. This order cannot be changed.')
            managed = self & order._recovery_managed_lines()
            if managed and (deleting or values and set(values) - {'name', 'sequence'}):
                raise ValidationError('The recovery reward cannot be edited. Review your recovery offer.')

    @api.model_create_multi
    def create(self, vals_list):
        if not trusted(self.env):
            self.check_access('create')
            for vals in vals_list:
                order = self.env['sale.order'].browse(vals.get('order_id', self.env.context.get('default_order_id')))
                if order:
                    order.check_access('write')
                    order._recovery_lock_cart()
                    offer = order._recovery_offer()
                    if offer and (offer._protected_reservation() or vals.get('reward_id') or vals.get('coupon_id')):
                        raise ValidationError('This offer cannot be combined with another promotion.')
                reward = self.env['loyalty.reward'].sudo().browse(vals.get('reward_id'))
                coupon = self.env['loyalty.card'].sudo().browse(vals.get('coupon_id'))
                if reward.program_id.gt_recovery_managed or coupon.program_id.gt_recovery_managed:
                    raise AccessError('Managed recovery lines require authorized application.')
        return super().create(vals_list)

    def write(self, vals):
        self._recovery_check_mutation(vals)
        if not trusted(self.env):
            for key, model in [('reward_id', 'loyalty.reward'), ('coupon_id', 'loyalty.card')]:
                if vals.get(key) and self.env[model].sudo().browse(vals[key]).program_id.gt_recovery_managed:
                    raise AccessError('Managed recovery lines require authorized application.')
            if vals.get('order_id'):
                destination = self.env['sale.order'].browse(vals['order_id'])
                destination.check_access('write')
                destination._recovery_lock_cart()
                if destination._recovery_offer():
                    raise ValidationError('Lines cannot be moved into a recovery order.')
        return super().write(vals)

    def unlink(self):
        self._recovery_check_mutation(deleting=True)
        return super().unlink()
