from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.http import request

from .redemption import RecoveryReservation, MESSAGE, trusted, internal
from .recovery_rule import MANAGER
from .margin_engine import _number


def exact_amount(left, right):
    """Frozen payments admit no sub-currency-increment over/undercharge."""
    try:
        return _number(left) == _number(right)
    except (ValueError, ArithmeticError):
        return False


class RedemptionPayment(models.Model):
    _inherit = 'payment.transaction'

    def _get_processing_values(self):
        self.ensure_one()
        if self._recovery_reservation():
            from .payment_preparation import SUPPORTED_PROVIDERS
            if self.provider_code not in SUPPORTED_PROVIDERS or self.operation == 'online_token' or self.tokenize:
                raise ValidationError('This payment method is not supported for this recovery offer.')
            if not self._recovery_sync():
                raise ValidationError(MESSAGE)
            # The initial request creates only the durable reservation. Native
            # provider processing happens in the separately claimed POST body.
            if self.provider_code != 'none' or request:
                return {'gt_recovery_prepare': True, 'transaction_id': self.id, 'state': self.state}
        return super()._get_processing_values()

    def _recovery_provider_values(self, buffer):
        from .payment_preparation import PREPARATION
        tx = internal(self).with_context(**{PREPARATION: buffer})
        return super(RedemptionPayment, tx)._get_processing_values()

    def _recovery_check_provider(self):
        self.ensure_one()
        if self.provider_code == 'none' and not request:
            return  # Inert, non-HTTP test fixtures only.
        if self.provider_code == 'none':
            raise ValidationError('This payment method is unavailable for this order.')
        offer = self.sale_order_ids._recovery_offer()
        providers = self.env['payment.provider'].sudo()._find_available_providers(
            offer.company_id.id, self.partner_id.id, self.amount,
            currency_id=self.currency_id.id, website_id=offer.website_id.id)
        methods = self.provider_id._find_available_payment_methods(
            self.partner_id.id, currency_id=self.currency_id.id)
        if (self.provider_id not in providers or not self.provider_id.is_published
                or self.payment_method_id not in methods
                or self.provider_code == 'custom' and self.payment_method_code != 'pay_on_invoice'):
            raise ValidationError('This payment method is unavailable for this order.')

    def _charge_with_token(self):
        if any(tx._recovery_reservation() for tx in self):
            raise ValidationError('Saved payment methods are unavailable for this recovery offer.')
        return super()._charge_with_token()

    def _recovery_reservation(self):
        self.ensure_one()
        return self.env['gt.cart.recovery.reservation'].sudo().search([('transaction_id', '=', self.id)], limit=1)

    def write(self, vals):
        from .payment_preparation import preparation_buffer
        buffer = preparation_buffer(self.env)
        if buffer:
            return buffer.defer(self, vals)
        protected = {'amount', 'currency_id', 'partner_id', 'provider_id', 'payment_method_id',
                     'sale_order_ids', 'operation', 'state', 'reference', 'provider_reference',
                     'source_transaction_id', 'token_id', 'tokenize', 'capture_manually'}
        if protected & vals.keys() and not trusted(self.env):
            self.check_access('write')
            for tx in self:
                if tx._recovery_reservation() or tx.sale_order_ids.filtered(lambda order: order._recovery_offer()):
                    raise AccessError('Recovery payment evidence cannot be edited directly.')
            target_ids = []
            for command in vals.get('sale_order_ids', []):
                if isinstance(command, (list, tuple)) and command:
                    if command[0] == 4:
                        target_ids.append(command[1])
                    elif command[0] == 6:
                        target_ids.extend(command[2])
            if self.env['sale.order'].sudo().browse(target_ids).filtered(lambda order: order._recovery_offer()):
                raise AccessError('Recovery payment order associations cannot be edited directly.')
        return super().write(vals)

    def action_confirm(self):
        if any(tx._recovery_reservation() for tx in self):
            raise ValidationError('Recovery payments require verified payment evidence. Manual payment-state overrides are unavailable.')
        return super().action_confirm()

    @api.model_create_multi
    def create(self, vals_list):
        # Resolve actual M2M commands with the ORM, then validate before any provider
        # processing. Creation itself performs no external payment request.
        transactions = super().create(vals_list)
        for tx in transactions:
            managed = tx.sale_order_ids.filtered(lambda order: order._recovery_offer())
            if not managed:
                continue
            if len(tx.sale_order_ids) != 1 or tx.operation in ('refund', 'validation') or tx.state != 'draft':
                raise ValidationError(MESSAGE)
            order = managed
            offer = order._recovery_offer()
            if request and request.session:
                from ..controllers.redemption import RecoveryRedemption
                if RecoveryRedemption()._session_offer() != offer:
                    raise AccessError(MESSAGE)
            elif not (self.env.su or self.env.user.has_group(MANAGER)):
                raise AccessError(MESSAGE)
            from .payment_preparation import SUPPORTED_PROVIDERS
            if tx.provider_code not in SUPPORTED_PROVIDERS or tx.operation == 'online_token' or tx.tokenize or tx.provider_reference:
                raise ValidationError('This payment method is not supported for this recovery offer.')
            tx._recovery_check_provider()
            snapshot = offer._validate_checkout(exclude_transaction=tx)
            if (tx.company_id != offer.company_id or tx.currency_id != offer.currency_id
                    or tx.partner_id != order.partner_invoice_id
                    or not exact_amount(tx.amount, snapshot['order_total'])):
                raise ValidationError('The cart has changed. Please review the final order total.')
            reservations = self.env['gt.cart.recovery.reservation'].sudo()
            super(RecoveryReservation, reservations).create({
                'offer_id': offer.id, 'order_id': order.id, 'transaction_id': tx.id,
                'company_id': offer.company_id.id, 'website_id': offer.website_id.id,
                'currency_id': offer.currency_id.id, 'amount': tx.amount,
                'snapshot': snapshot, 'validated_at': fields.Datetime.now(), 'state': 'pending',
            })
            offer._internal_update({'redemption_status': 'pending'})
            offer._audit_redemption('payment_associated', 'PAYMENT_ASSOCIATED_%s' % tx.id, once=True)
        return transactions

    def _recovery_sync(self):
        self.ensure_one()
        reservation = self._recovery_reservation()
        if not reservation:
            # A managed line without its protected association is never valid.
            return not self.sale_order_ids.filtered(lambda order: order._recovery_offer())
        offer, order = reservation.offer_id, reservation.order_id
        offer._lock_redemption()
        self.env.cr.execute('SELECT id FROM gt_cart_recovery_reservation WHERE id = %s FOR UPDATE', [reservation.id])
        reservation.invalidate_recordset()
        self.invalidate_recordset()
        if reservation.state == 'exception':
            return False
        snapshot = reservation.snapshot
        mismatch = (self.sale_order_ids != order or self.currency_id != reservation.currency_id
                    or self.company_id != reservation.company_id or self.partner_id != order.partner_invoice_id
                    or not exact_amount(self.amount, reservation.amount)
                    or order.currency_id != reservation.currency_id
                    or order.company_id != reservation.company_id or order.website_id != reservation.website_id
                    or order.partner_id != offer.customer_id
                    or not exact_amount(order.amount_total, reservation.amount)
                    or order._recovery_fingerprint() != snapshot['fingerprint']
                    or offer._reward_signature() != snapshot['reward_signature'])
        if mismatch:
            reservation._set_state('exception')
            offer._internal_update({'redemption_status': 'exception', 'exception_reason': 'PAYMENT_RECONCILIATION_EXCEPTION'})
            offer._audit_redemption('payment_exception', 'PAYMENT_RECONCILIATION_EXCEPTION', once=True)
            return False
        state = {'draft': 'pending', 'pending': 'pending', 'authorized': 'authorized',
                 'done': 'done', 'error': 'failed', 'cancel': 'failed'}.get(self.state, 'exception')
        if state != reservation.state:
            reservation._set_state(state)
            offer._audit_redemption('payment_' + ('exception' if state == 'exception' else state),
                                    'TRANSACTION_%s_%s' % (self.id, state.upper()), once=True)
        if self.state in ('authorized', 'done'):
            if fields.Datetime.now() > offer.expires_at:
                offer._audit_redemption('late_payment', 'AUTHORIZED_BEFORE_EXPIRY', once=True)
            # Fresh costs/limits are advisory for an already authorized amount.
            engine = self.env['gt.cart.recovery.margin.engine'].sudo()
            amounts = engine._cart_amounts(order.sudo(), rate_date=fields.Date.today())
            current = (engine._calculate(amounts['revenue'], amounts['cost'],
                max(offer.minimum_margin_percent, offer.rule_id.minimum_margin_percent), snapshot['discount'],
                min(offer.maximum_discount_percent, offer.rule_id.maximum_discount_percent),
                order.currency_id.rounding) if 'reason_code' not in amounts else amounts)
            if not current['eligible'] or current['approved_discount'] < snapshot['discount']:
                offer._internal_update({'margin_review_required': True})
                offer._audit_redemption('margin_exception', 'POST_AUTHORIZATION_MARGIN_REVIEW', once=True)
        if offer.state != 'redeemed':
            offer._internal_update({'redemption_status': {'pending': 'pending', 'authorized': 'authorized',
                'done': 'completed', 'failed': 'applied', 'exception': 'exception'}[state]})
        return state != 'exception'

    def _process(self, payment_data):
        # Odoo validates provider signatures before queueing data and validates
        # the provider amount inside _process. Keep that standard evidence intact.
        result = super(RedemptionPayment, internal(self) if self._recovery_reservation() else self)._process(payment_data)
        if self._recovery_reservation():
            amount_data = self._extract_amount_data(payment_data)
            reservation = self._recovery_reservation()
            if (amount_data is not None and (
                    not amount_data.get('amount') or not amount_data.get('currency_code')
                    or not exact_amount(amount_data['amount'], reservation.amount)
                    or amount_data['currency_code'] != reservation.currency_id.name)) or (
                    amount_data is None and self.state in ('authorized', 'done')
                    and self.provider_code not in ('custom', 'demo')) or (
                    self.provider_code != 'none' and reservation.preparation_state not in ('started', 'ready')):
                reservation.offer_id._lock_redemption()
                reservation._set_state('exception')
                reservation.offer_id._internal_update({'redemption_status': 'exception', 'exception_reason': 'PROVIDER_AMOUNT_RECONCILIATION_EXCEPTION'})
                reservation.offer_id._audit_redemption('payment_exception', 'PROVIDER_AMOUNT_RECONCILIATION_EXCEPTION', once=True)
            self._recovery_sync()
        return result

    def _post_process_with_lock(self):
        # Native Odoo locks the transaction here. Acquire parent business locks
        # first, consistently with application and cancellation.
        for tx in self.sorted('id'):
            reservation = tx._recovery_reservation()
            if reservation:
                reservation.offer_id._lock_redemption()
        return super()._post_process_with_lock()

    def try_lock_for_update(self, *, allow_referencing=False, limit=None):
        # payment.data._cron_process calls this before taking the native tx lock.
        # Include source transactions because captures/voids can lock them too.
        offers = (self | self.source_transaction_id).sale_order_ids.sudo().gt_recovery_offer_id
        for offer in offers.sorted(lambda item: item.original_order_id.id):
            offer._lock_redemption()
            reservation = offer._protected_reservation()
            if reservation:
                self.env.cr.execute('SELECT id FROM gt_cart_recovery_reservation WHERE id = %s FOR UPDATE', [reservation.id])
        return super().try_lock_for_update(allow_referencing=allow_referencing, limit=limit)

    def _post_process(self):
        safe = self.browse()
        for tx in self:
            if tx._recovery_sync():
                safe |= tx
        if safe:
            return super(RedemptionPayment, safe)._post_process()

    def _check_amount_and_confirm_order(self):
        safe = self.filtered(lambda tx: tx._recovery_sync())
        return super(RedemptionPayment, safe)._check_amount_and_confirm_order()
