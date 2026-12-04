import logging
from odoo import api, fields, models, tools
from odoo.exceptions import AccessError, ValidationError
from .recovery_rule import MANAGER
_logger = logging.getLogger(__name__)
from .margin_engine import _number


class RecoveryService(models.AbstractModel):
    _name = 'gt.cart.recovery.service'
    _description = 'Internal cart recovery evaluation service'

    def _classification(self, code):
        if code == 'ELIGIBLE':
            return 'success'
        if code in ('CART_NOT_ABANDONED', 'PAYMENT_IN_PROGRESS', 'PAYMENT_STATUS_UNKNOWN'):
            return 'temporarily_deferred'
        if code in ('TECHNICAL_PROCESSING_FAILURE', 'CURRENCY_CONVERSION_FAILED'):
            return 'technical_failure'
        if code in ('INVALID_CART', 'COMPANY_MISMATCH', 'EMPTY_CART', 'CUSTOMER_MISSING',
                    'EMAIL_MISSING', 'EMAIL_INVALID', 'UNSUPPORTED_CART_STRUCTURE',
                    'MISSING_PRODUCT_COST', 'INVALID_PRODUCT_COST', 'CART_CHANGED'):
            return 'invalid_for_current_contents'
        return 'business_rejection'

    def _outcome(self, code):
        return {'success': 'eligible', 'temporarily_deferred': 'deferred',
                'technical_failure': 'failure'}.get(self._classification(code), 'ineligible')

    def _result(self, code, **values):
        return dict(eligible=code == 'ELIGIBLE', reason_code=code, classification=self._classification(code),
                    reason_message=code.replace('_', ' ').capitalize(),
                    outcome=self._outcome(code),
                    approved_discount=0.0, **values)

    def _payment_states(self, order):
        self.env['gt.cart.recovery.margin.engine']._check_actor(order)
        # Sale transaction_ids is invoice-group restricted in Odoo 20. Read only
        # state values on this already-authorized order; never expose transaction records.
        return set(order.sudo().transaction_ids.mapped('state'))

    def _evaluate(self, order, prior_offer=None):
        order = order.with_env(self.env)
        order.ensure_one()
        engine = self.env['gt.cart.recovery.margin.engine']
        engine._check_actor(order)
        order.partner_id.check_access('read')
        if not order.website_id:
            return self._result('INVALID_CART')
        if order.website_id.company_id != order.company_id:
            return self._result('COMPANY_MISMATCH')
        if not order.website_id.gt_cart_recovery_enabled:
            return self._result('WEBSITE_DISABLED')
        if order.state == 'cancel':
            return self._result('ORDER_CANCELLED')
        if order.state != 'draft':
            return self._result('ORDER_ALREADY_CONFIRMED')
        if order.partner_id == order.website_id.user_id.partner_id:
            return self._result('CUSTOMER_MISSING')
        if not order.partner_id.email:
            return self._result('EMAIL_MISSING')
        email = tools.email_normalize(order.partner_id.email)
        if not email:
            return self._result('EMAIL_INVALID')
        # Only a boolean is exposed from the restricted blacklist model.
        if self.env['mail.blacklist'].sudo().search_count([('email', '=', email)], limit=1):
            return self._result('COMMUNICATION_OPT_OUT')
        states = self._payment_states(order)
        if states & {'authorized', 'done'}:
            return self._result('PAYMENT_ALREADY_COMPLETED')
        if states - {'draft', 'pending', 'cancel', 'error'}:
            return self._result('PAYMENT_STATUS_UNKNOWN')
        if states & {'draft', 'pending'}:
            return self._result('PAYMENT_IN_PROGRESS')
        if not order.order_line.filtered(lambda line: line.product_id and not line.display_type and not line.is_delivery):
            return self._result('EMPTY_CART')
        activity = order.gt_recovery_activity_at or order.create_date
        rules = self.env['gt.cart.recovery.rule'].search([
            ('website_id', '=', order.website_id.id), ('company_id', '=', order.company_id.id),
            ('active', '=', True)], order='sequence,id')
        if prior_offer:
            rules &= prior_offer.rule_id
        try:
            _, multiplier, _ = engine._rate_context(order.with_company(order.company_id), rate_date=fields.Date.today())
        except (ValueError, ArithmeticError, KeyError):
            return self._result('CURRENCY_CONVERSION_FAILED')
        revenue = sum((order.order_line - order._recovery_managed_lines()).filtered(lambda l: l.product_id and not l.display_type and not l.is_delivery and not l.is_downpayment).mapped('price_subtotal'))
        matching = rules.filtered(lambda r: _number(revenue) >= _number(r.minimum_cart_amount) * multiplier)
        # Abandonment is an issuance condition. A shopper returning to an issued
        # offer must not lose it solely because that interaction is recent.
        applicable = matching if prior_offer else matching.filtered(
            lambda r: activity and fields.Datetime.add(activity, hours=r.abandonment_delay_hours) <= fields.Datetime.now())
        if not applicable:
            return self._result('CART_NOT_ABANDONED' if matching else 'NO_MATCHING_RULE')
        selected = applicable[0]
        result = engine._evaluate_cart(order, prior_offer=prior_offer, selected_rule=selected, current_rates=True)
        mapping = {'approved': 'ELIGIBLE', 'missing_cost': 'MISSING_PRODUCT_COST',
                   'invalid_cost': 'INVALID_PRODUCT_COST', 'excluded_category': 'EXCLUDED_PRODUCT_CATEGORY',
                   'existing_promotion': 'EXISTING_PROMOTION', 'invalid_currency': 'CURRENCY_CONVERSION_FAILED',
                   'no_discount_available': 'NO_SAFE_DISCOUNT', 'unsupported_line': 'UNSUPPORTED_CART_STRUCTURE'}
        result['reason_code'] = mapping.get(result['reason_code'], result['reason_code'].upper())
        result['classification'] = self._classification(result['reason_code'])
        result['outcome'] = self._outcome(result['reason_code'])
        result.setdefault('rule_id', selected.id)
        result['cart_fingerprint'] = order._recovery_fingerprint()
        result['reminder_eligible'] = bool(result['reason_code'] == 'NO_SAFE_DISCOUNT' and selected.no_discount_reminder_enabled)
        if not prior_offer and result['eligible']:
            offers = self.env['gt.cart.recovery.offer'].search([('original_order_id', '=', order.id)])
            if offers.filtered(lambda o: o.state == 'active' and o.expires_at > fields.Datetime.now()):
                return self._result('ACTIVE_OFFER_EXISTS')
            if offers.filtered(lambda o: o.episode_key == (order.gt_recovery_episode or 'initial') or o.state == 'redeemed'):
                return self._result('ABANDONMENT_EPISODE_ALREADY_PROCESSED')
        return result

    def _generate(self, order):
        order = order.with_env(self.env)
        order.ensure_one()
        with self.env.cr.savepoint():
            return self._generate_locked(order)

    def _generate_locked(self, order):
        self.env['gt.cart.recovery.margin.engine']._check_actor(order)
        order.flush_recordset()
        self.env.cr.execute('SELECT id FROM sale_order WHERE id = %s FOR UPDATE', [order.id])
        self.env.cr.execute('UPDATE sale_order SET gt_recovery_lock_version = COALESCE(gt_recovery_lock_version, 0) + 1 WHERE id = %s', [order.id])
        order.invalidate_recordset()
        existing = self.env['gt.cart.recovery.offer'].search([
            ('original_order_id', '=', order.id), ('state', '=', 'active')], limit=1)
        if existing:
            result = existing._revalidate()
            if result['eligible']:
                return result | {'offer_id': existing.id, 'generated': False}
        result = self._evaluate(order)
        if not result['eligible']:
            self.env['gt.cart.recovery.event']._append_cart_result(order, result)
            return result
        self.env['gt.cart.recovery.rule'].browse(result['rule_id'])._lock_recovery_configuration()
        offer = self.env['gt.cart.recovery.offer']._create_from_cart_evaluation(order, selected_rule=self.env['gt.cart.recovery.rule'].browse(result['rule_id']), current_rates=True)
        rule = offer.rule_id
        offer._internal_update({
            'episode_key': order.gt_recovery_episode or 'initial',
            'cart_fingerprint': result['cart_fingerprint'],
            'rule_snapshot': {name: rule[name] for name in rule._numeric_fields} | {
                'active': rule.active, 'sequence': rule.sequence,
                'fixed_cap_enabled': rule.maximum_discount_amount_enabled,
                'excluded_category_ids': sorted(rule.excluded_category_ids.ids),
                'no_discount_reminder_enabled': rule.no_discount_reminder_enabled,
                'second_reminder_enabled': rule.second_reminder_enabled,
            },
        })
        offer._transition('active', 'ELIGIBLE')
        self.env['gt.cart.recovery.event']._append_cart_result(order, result, offer)
        return result | {'offer_id': offer.id, 'generated': True}

    def _process_batch(self, after_id=0, limit=50, generate=False):
        if not (self.env.su or self.env.user.has_group(MANAGER)):
            raise AccessError('Only Recovery Managers can process recovery batches.')
        if not 1 <= limit <= 200:
            raise ValueError('Batch size must be between 1 and 200')
        orders = self.env['sale.order'].search([
            ('id', '>', after_id), ('state', '=', 'draft'),
            ('website_id.gt_cart_recovery_enabled', '=', True),
            ('company_id', 'in', self.env.companies.ids)], order='id', limit=limit)
        results = []
        for order in orders:
            try:
                with self.env.cr.savepoint():
                    results.append(self._generate(order) if generate else self._evaluate(order))
            except ValidationError:
                _logger.exception('Recovery validation processing failure for cart %s', order.id)
                failure = self._result('TECHNICAL_PROCESSING_FAILURE') | {'outcome': 'failure'}
                self.env['gt.cart.recovery.event']._append_cart_result(order, failure)
                results.append(failure)
        return {'scanned': len(orders), 'next_id': orders[-1].id if orders else after_id,
                'eligible': sum(r['eligible'] for r in results),
                'existing_offers': sum('offer_id' in r and not r.get('generated') for r in results),
                'deferred': sum(r.get('outcome') == 'deferred' for r in results),
                'failures': sum(r.get('outcome') == 'failure' for r in results),
                'ineligible': sum(r.get('outcome') == 'ineligible' for r in results),
                'results': results, 'offers_generated': sum(bool(r.get('generated')) for r in results)}
