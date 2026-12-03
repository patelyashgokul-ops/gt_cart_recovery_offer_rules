"""Commit-separated provider preparation; native provider code, no copied gateway API."""
import json
import logging
import secrets

from odoo import api, fields, models
from odoo.exceptions import ValidationError
from odoo.http.retrying import retrying
from odoo.http import request, request_var

from .redemption import internal, MESSAGE

PREPARATION = '_gt_provider_preparation'
SUPPORTED_PROVIDERS = {'paypal', 'custom', 'demo', 'none'}
_logger = logging.getLogger(__name__)


class DeferredProviderWrites:
    """Ephemeral native-field writes; never persisted as a processing payload.

    The SQL transaction is read-only while provider APIs run. Only the inspected
    provider/transaction fields can be buffered. Unexpected writes fail closed.
    """
    def __init__(self, transaction_id, provider_id):
        self.transaction_id = transaction_id
        self.provider_id = provider_id
        self.writes = []

    def defer(self, records, values):
        permitted = {
            'payment.transaction': {'provider_reference', 'paypal_setup_token_ref', 'paypal_type',
                                    'state', 'state_message', 'last_state_change', 'is_post_processed'},
            'payment.provider': {'paypal_access_token', 'paypal_access_token_expiry'},
        }
        expected = self.transaction_id if records._name == 'payment.transaction' else self.provider_id
        if records.ids != [expected] or set(values) - permitted.get(records._name, set()):
            raise ValidationError('This payment configuration is not supported for recovery checkout.')
        # Odoo 20's verified field cache API. No dirty field or SQL write is queued.
        for name, value in values.items():
            field = records._fields[name]
            field._get_cache(records.env)[records.id] = field.convert_to_cache(value, records)
        self.writes.append((records._name, records.id, dict(values)))
        return True


def preparation_buffer(env):
    value = env.context.get(PREPARATION)
    return value if isinstance(value, DeferredProviderWrites) else None


def stream_preparation(registry, user_id, context, reservation_id, worker_key, http_request=None):
    """WSGI iterator: request/claim committed before this is evaluated.

    Each phase uses a fresh native cursor boundary. Network work is never
    retried by the database persistence retry loop, and values are returned
    directly to the browser instead of being saved in business records.
    """
    try:
        with registry.cursor() as cr:
            cr.execute('SET TRANSACTION READ ONLY')
            env = api.Environment(cr, user_id, context)
            reservation = env['gt.cart.recovery.reservation'].sudo().browse(reservation_id)
            if reservation.preparation_state != 'started' or reservation.preparation_key != worker_key:
                raise ValidationError(MESSAGE)
            tx = reservation.transaction_id
            buffer = DeferredProviderWrites(tx.id, tx.provider_id.id)
            # Native provider utilities/QWeb use request.env even after the
            # dispatch cursor has closed. Bind only this fresh read-only env
            # for preparation, then restore the dispatched request immediately.
            reset = request_var.set(http_request) if http_request else None
            previous_env = request.env if request else None
            try:
                if request:
                    request.env = env
                values = tx._recovery_provider_values(buffer)
            finally:
                if request:
                    request.env = previous_env
                if reset is not None:
                    request_var.reset(reset)
        # Network phase has ended, its cursor and read snapshot are closed.
        with registry.cursor() as cr:
            env = api.Environment(cr, user_id, context)
            retrying(lambda: env['gt.cart.recovery.reservation'].sudo().browse(reservation_id)
                     ._finish_preparation(worker_key, buffer), env)
        yield json.dumps(values, default=str).encode()
    except Exception as exc:
        _logger.warning('Recovery payment preparation failed (%s).', type(exc).__name__)
        # Neither provider responses nor exception strings belong in customer
        # output/audit. An uncertain attempt is held for reconciliation.
        with registry.cursor() as cr:
            env = api.Environment(cr, user_id, context)
            retrying(lambda: env['gt.cart.recovery.reservation'].sudo().browse(reservation_id)
                     ._preparation_exception(worker_key), env)
        yield json.dumps({'state': 'error', 'state_message':
            'Payment preparation could not be completed. Please contact the store before trying again.'}).encode()


class PreparationProvider(models.Model):
    _inherit = 'payment.provider'

    def write(self, values):
        buffer = preparation_buffer(self.env)
        if buffer:
            return buffer.defer(self, values)
        return super().write(values)

    def _paypal_fetch_access_token(self):
        # PayPal refreshes OAuth and writes its cache before making the actual
        # API request. For a provider serving recovery transactions, keep that
        # optional cache refresh in memory outside staged preparation as well:
        # native return/webhook verification must not retain a provider row lock
        # across its subsequent network request. Native auth/API logic is reused.
        self.ensure_one()
        if not preparation_buffer(self.env) and self.env['gt.cart.recovery.reservation'].sudo().search_count([
                ('transaction_id.provider_id', '=', self.id)], limit=1):
            provider = self.with_context(**{PREPARATION: DeferredProviderWrites(False, self.id)})
            return super(PreparationProvider, provider)._paypal_fetch_access_token()
        return super()._paypal_fetch_access_token()


class PreparationReservation(models.Model):
    _inherit = 'gt.cart.recovery.reservation'

    preparation_state = fields.Selection([
        ('reserved', 'Reserved'), ('started', 'Provider preparation started'),
        ('ready', 'Provider preparation completed'), ('exception', 'Preparation exception')],
        default='reserved', required=True, readonly=True)
    preparation_key = fields.Char(readonly=True, copy=False, groups='base.group_no_one')
    initiated_at = fields.Datetime(readonly=True)
    prepared_at = fields.Datetime(readonly=True)

    def _preparation_write(self, values):
        from .redemption import RecoveryReservation
        return super(RecoveryReservation, self.sudo()).write(values)

    def _claim_preparation(self):
        from .redemption_payment import exact_amount
        self.ensure_one()
        offer = self.offer_id
        offer._lock_redemption()
        self.env.cr.execute('SELECT id FROM gt_cart_recovery_reservation WHERE id = %s FOR UPDATE', [self.id])
        self.invalidate_recordset()
        tx = self.transaction_id
        tx.invalidate_recordset()
        if self.preparation_state != 'reserved' or self.state != 'pending' or tx.state != 'draft':
            raise ValidationError('Payment is already being processed. Please review your order.')
        # Exactly this reserved transaction, never another attempt, can proceed.
        snapshot = offer._validate_checkout(exclude_transaction=tx, reservation=self)
        if (tx.currency_id != self.currency_id or tx.company_id != self.company_id
                or not exact_amount(tx.amount, self.amount)
                or not exact_amount(snapshot['order_total'], self.amount)):
            raise ValidationError(MESSAGE)
        if tx.provider_code not in SUPPORTED_PROVIDERS or tx.operation not in ('online_direct', 'online_redirect') or tx.tokenize:
            raise ValidationError('This payment method is not supported for this recovery offer.')
        tx._recovery_check_provider()
        key = secrets.token_hex(32)  # Internal correlation key, never a website credential.
        self._preparation_write({'preparation_state': 'started', 'preparation_key': key,
                                 'initiated_at': fields.Datetime.now()})
        return key

    def _finish_preparation(self, worker_key, buffer):
        self.ensure_one()
        self.offer_id._lock_redemption()
        self.env.cr.execute('SELECT id FROM gt_cart_recovery_reservation WHERE id = %s FOR UPDATE', [self.id])
        self.invalidate_recordset()
        if self.preparation_state != 'started' or self.preparation_key != worker_key:
            raise ValidationError(MESSAGE)
        tx = self.transaction_id
        # Never replace newer verified callback evidence with preparation data.
        if tx.state in ('draft', 'pending'):
            for model, record_id, values in buffer.writes:
                record = internal(self.env[model].sudo().browse(record_id)).with_context(payment_safe_write=True)
                record.write(values)
        self._preparation_write({'preparation_state': 'ready', 'prepared_at': fields.Datetime.now()})
        tx._recovery_sync()

    def _preparation_exception(self, worker_key):
        self.ensure_one()
        self.offer_id._lock_redemption()
        self.invalidate_recordset()
        if self.preparation_key != worker_key or self.preparation_state == 'ready':
            return
        self._preparation_write({'preparation_state': 'exception'})
        self._set_state('exception')
        self.offer_id._internal_update({'redemption_status': 'exception', 'exception_reason': 'PAYMENT_PREPARATION_EXCEPTION'})
        self.offer_id._audit_redemption('payment_exception', 'PAYMENT_PREPARATION_EXCEPTION', once=True)

    def _cancel_uninitiated(self):
        self.offer_id._lock_redemption()
        self.invalidate_recordset()
        tx = self.transaction_id
        tx.invalidate_recordset()
        if self.preparation_state != 'reserved' or tx.state != 'draft':
            return False
        internal(tx).with_context(payment_safe_write=True)._set_canceled()
        tx._recovery_sync()
        return True


class PreparationOffer(models.Model):
    _inherit = 'gt.cart.recovery.offer'

    def action_release_unstarted_payment(self):
        self.ensure_one()
        self.env['gt.cart.recovery.margin.engine']._check_actor(self.original_order_id)
        reservation = self._protected_reservation()
        if not reservation or not reservation._cancel_uninitiated():
            raise ValidationError('Only a draft payment whose provider preparation has not started can be released.')
        return False
