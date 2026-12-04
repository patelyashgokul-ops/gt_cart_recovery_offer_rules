"""Private redemption services. No browser supplied context grants authority."""
import hashlib
import hmac
import secrets

from odoo import api, fields, models, tools, Command
from odoo.exceptions import AccessError, ValidationError

from .recovery_rule import MANAGER
from .margin_engine import _number

# Identity, not truthiness, is deliberate: JSON/RPC contexts cannot forge this value.
INTERNAL = object()
INTERNAL_KEY = '_gt_recovery_internal'
MESSAGE = 'This recovery offer is no longer available. Please review your cart.'


def internal(records):
    return records.with_context(**{INTERNAL_KEY: INTERNAL})


def trusted(env):
    return env.context.get(INTERNAL_KEY) is INTERNAL


class RedemptionOffer(models.Model):
    _inherit = 'gt.cart.recovery.offer'

    # The secret digest lives in a private SQL table, not an ORM/export field.
    token_issued_at = fields.Datetime(readonly=True, copy=False)
    token_revoked_at = fields.Datetime(readonly=True, copy=False)
    first_access_at = fields.Datetime(readonly=True, copy=False)
    last_access_at = fields.Datetime(readonly=True, copy=False)
    applied_at = fields.Datetime(readonly=True, copy=False)
    redemption_attempt_count = fields.Integer(readonly=True, copy=False)
    redemption_status = fields.Selection([
        ('unused', 'Not applied'), ('applied', 'Applied'), ('validated', 'Checkout validated'),
        ('pending', 'Payment pending'), ('authorized', 'Payment authorized'),
        ('completed', 'Payment completed'), ('redeemed', 'Redeemed'),
        ('exception', 'Payment reconciliation exception'), ('invalid', 'Invalid')],
        default='unused', readonly=True, copy=False)
    managed_coupon_id = fields.Many2one('loyalty.card', readonly=True, copy=False, groups=MANAGER, ondelete='restrict')
    application_snapshot = fields.Json(readonly=True, copy=False, groups=MANAGER)
    checkout_snapshot = fields.Json(readonly=True, copy=False, groups=MANAGER)
    final_snapshot = fields.Json(readonly=True, copy=False, groups=MANAGER)
    actual_discount = fields.Float(readonly=True, copy=False, groups=MANAGER)
    margin_review_required = fields.Boolean(readonly=True, copy=False, groups=MANAGER)
    reservation_ids = fields.One2many('gt.cart.recovery.reservation', 'offer_id', readonly=True, groups=MANAGER)

    def init(self):
        super().init()
        self.env.cr.execute('''CREATE TABLE IF NOT EXISTS gt_cart_recovery_secret (
            offer_id integer PRIMARY KEY REFERENCES gt_cart_recovery_offer(id) ON DELETE CASCADE,
            digest varchar(64) NOT NULL UNIQUE)''')
        self.env.cr.execute('''CREATE TABLE IF NOT EXISTS gt_cart_recovery_email_secret (
            offer_id integer NOT NULL REFERENCES gt_cart_recovery_offer(id) ON DELETE CASCADE,
            slot varchar(6) NOT NULL CHECK(slot IN ('first','second')),
            digest varchar(64) NOT NULL UNIQUE, PRIMARY KEY(offer_id,slot))''')

    def _has_credential_digest(self, digest):
        self.env.cr.execute('''SELECT 1 FROM gt_cart_recovery_secret WHERE offer_id=%s AND digest=%s
            UNION ALL SELECT 1 FROM gt_cart_recovery_email_secret WHERE offer_id=%s AND digest=%s''',
                            [self.id, digest, self.id, digest])
        return bool(self.env.cr.fetchone()) and not self.token_revoked_at

    def _email_digest_exists(self, slot):
        self.env.cr.execute('SELECT 1 FROM gt_cart_recovery_email_secret WHERE offer_id=%s AND slot=%s', [self.id, slot])
        return bool(self.env.cr.fetchone()) and not self.token_revoked_at

    def _issue_email_token(self, slot):
        self.env['gt.cart.recovery.margin.engine']._check_actor(self.original_order_id)
        self._lock_redemption()
        if (slot not in ('first', 'second') or self.state != 'active' or self.token_revoked_at
                or self.expires_at <= fields.Datetime.now() or self._protected_reservation()):
            raise ValidationError(MESSAGE)
        if self._email_digest_exists(slot):
            raise ValidationError('The logical reminder already has a credential; reuse its mail payload.')
        raw = secrets.token_urlsafe(32)
        self.env.cr.execute('INSERT INTO gt_cart_recovery_email_secret(offer_id,slot,digest) VALUES (%s,%s,%s)',
                            [self.id, slot, hashlib.sha256(raw.encode('ascii')).hexdigest()])
        self._internal_update({'token_issued_at': fields.Datetime.now()})
        self._audit_redemption('credential_issued', 'EMAIL_CREDENTIAL_' + slot.upper(), once=True)
        return raw

    def _lock_redemption(self):
        self.ensure_one()
        self.original_order_id._recovery_lock_cart()
        self.flush_recordset()
        self.env.cr.execute('SELECT id FROM gt_cart_recovery_offer WHERE id = %s FOR UPDATE', [self.id])
        # A write fence ensures stale repeatable-read waiters restart the request.
        self.env.cr.execute('UPDATE sale_order SET gt_recovery_lock_version = gt_recovery_lock_version + 1 WHERE id = %s', [self.original_order_id.id])
        self.invalidate_recordset()
        self.original_order_id.invalidate_recordset()

    def _credential_digest(self):
        self.ensure_one()
        self.env.cr.execute('SELECT digest FROM gt_cart_recovery_secret WHERE offer_id = %s', [self.id])
        row = self.env.cr.fetchone()
        return row[0] if row else ''

    def _issue_redemption_token(self):
        """Controlled issuance for delivery code/tests only; never an RPC action."""
        self.ensure_one()
        self.env['gt.cart.recovery.margin.engine']._check_actor(self.original_order_id)
        self._lock_redemption()
        if self._protected_reservation() or self.state != 'active' or self.expires_at <= fields.Datetime.now():
            raise ValidationError(MESSAGE)
        raw = secrets.token_urlsafe(32)
        digest = hashlib.sha256(raw.encode('ascii')).hexdigest()
        self.env.cr.execute('DELETE FROM gt_cart_recovery_email_secret WHERE offer_id=%s', [self.id])
        self.env.cr.execute('''INSERT INTO gt_cart_recovery_secret (offer_id, digest) VALUES (%s, %s)
            ON CONFLICT (offer_id) DO UPDATE SET digest = EXCLUDED.digest''', [self.id, digest])
        self._internal_update({'token_issued_at': fields.Datetime.now(), 'token_revoked_at': False})
        self._audit_redemption('credential_issued', 'CREDENTIAL_ROTATED')
        return raw

    def action_revoke_credential(self):
        self.ensure_one()
        self.env['gt.cart.recovery.margin.engine']._check_actor(self.original_order_id)
        self._lock_redemption()
        self._revoke_credential()
        return False

    def _revoke_credential(self):
        if self.token_issued_at and not self.token_revoked_at:
            self.env.cr.execute('DELETE FROM gt_cart_recovery_secret WHERE offer_id = %s', [self.id])
            self.env.cr.execute('DELETE FROM gt_cart_recovery_email_secret WHERE offer_id = %s', [self.id])
            self._internal_update({'token_revoked_at': fields.Datetime.now()})
            self._audit_redemption('credential_revoked', 'CREDENTIAL_REVOKED')

    @api.model
    def _authorize_credential(self, token, website, user, cart_access_token=None):
        """Narrow lookup, then complete context checks, before returning a sudo record."""
        empty = self.sudo().browse()
        if not isinstance(token, str) or len(token) != 43:
            return empty
        try:
            digest = hashlib.sha256(token.encode('ascii')).hexdigest()
        except UnicodeError:
            return empty
        self.env.cr.execute('''SELECT offer_id, digest FROM gt_cart_recovery_secret WHERE digest = %s
            UNION ALL SELECT offer_id,digest FROM gt_cart_recovery_email_secret WHERE digest=%s''', [digest, digest])
        row = self.env.cr.fetchone()
        if not row or not hmac.compare_digest(row[1], digest):
            return empty
        offer = self.sudo().browse(row[0]).with_company(website.company_id)
        order = offer.original_order_id
        if (offer.token_revoked_at or offer.website_id != website or offer.company_id != website.company_id
                or order.website_id != website or order.company_id != offer.company_id
                or order.partner_id != offer.customer_id or order.currency_id != offer.currency_id):
            return empty
        if not user._is_public():
            if user.partner_id != offer.customer_id:
                return empty
        else:
            # Same constant-time proof as native abandoned cart restoration. Email is not proof.
            if not isinstance(cart_access_token, str) or len(cart_access_token) > 128:
                return empty
            try:
                cart_access_token.encode('ascii')
            except UnicodeError:
                return empty
            if (not cart_access_token or not order.access_token
                    or not hmac.compare_digest(str(order.access_token), str(cart_access_token))):
                return empty
            # Account holders must authenticate; a guest link never authorizes their account.
            if offer.customer_id.user_ids:
                return empty
        return offer

    def _audit_redemption(self, event_type, reason, once=False):
        from .recovery_event import RecoveryEvent
        self.env['gt.cart.recovery.exception']._record(self.original_order_id, reason, offer=self)
        events = self.env['gt.cart.recovery.event'].sudo()
        if once and events.search_count([('offer_id', '=', self.id), ('event_type', '=', event_type), ('reason_code', '=', reason)], limit=1):
            return
        super(RecoveryEvent, events).create({
            'company_id': self.company_id.id, 'website_id': self.website_id.id,
            'offer_id': self.id, 'sale_order_id': self.original_order_id.id,
            'rule_id': self.rule_id.id, 'event_type': event_type,
            'reason_code': reason, 'user_id': self.env.uid,
        })

    def _protected_reservation(self):
        return self.env['gt.cart.recovery.reservation'].sudo().search([
            ('offer_id', '=', self.id), ('state', 'in', ['pending', 'authorized', 'done', 'exception'])], limit=1)

    def _reminder_suppression(self):
        """Financial preflight; the delivery model adds activation/consent checks."""
        self.ensure_one()
        if self.state != 'active' or self.original_order_id.state not in ('draft', 'sent'):
            return 'suppressed'
        email = tools.email_normalize(self.customer_id.email or '')
        if (not self.website_id.gt_cart_recovery_enabled or not self.rule_id.active or not email
                or self.env['mail.blacklist'].sudo().search_count([('email', '=', email)], limit=1)):
            return 'suppressed'
        if self._protected_reservation():
            return 'deferred'
        if self.expires_at <= fields.Datetime.now():
            return 'suppressed'
        if self.token_revoked_at or self.original_order_id._recovery_fingerprint() != self.cart_fingerprint:
            return 'suppressed'
        result = self.env['gt.cart.recovery.service'].sudo()._evaluate(self.original_order_id.sudo(), prior_offer=self.sudo())
        return 'allowed' if result['eligible'] and _number(result['approved_discount']) >= _number(self.approved_discount) else 'suppressed'

    def _current_redemption_result(self, exclude_transaction=None):
        order = self.original_order_id
        if (self.state != 'active' or self.expires_at <= fields.Datetime.now()
                or order.state != 'draft' or not order.website_id.gt_cart_recovery_enabled
                or not self.rule_id.active or order._recovery_fingerprint() != self.cart_fingerprint):
            raise ValidationError(MESSAGE)
        transactions = order.sudo().transaction_ids
        if exclude_transaction:
            transactions -= exclude_transaction
        states = set(transactions.mapped('state'))
        if states - {'cancel', 'error'}:
            raise ValidationError('Payment is already being processed. Please review your order.')
        result = self.env['gt.cart.recovery.margin.engine'].sudo()._evaluate_cart(
            order.sudo(), prior_offer=self.sudo(), selected_rule=self.rule_id.sudo(), current_rates=True)
        if not result['eligible'] or _number(result['approved_discount']) < _number(self.approved_discount):
            raise ValidationError(MESSAGE)
        return result

    def _reward_signature(self):
        return [[l.id, l.product_id.id, l.reward_id.id, l.coupon_id.id,
                 l.product_uom_qty, l.price_unit, l.discount, sorted(l.tax_ids.ids),
                 l.price_subtotal, l.price_total, l.points_cost, l.reward_identifier_code]
                for l in self.original_order_id._recovery_managed_lines().sorted('id')]

    def _economic_snapshot(self, result):
        order = self.original_order_id
        lines = order._recovery_managed_lines()
        if (not lines or order.order_line.filtered('is_reward_line') != lines
                or order.applied_coupon_ids != self.managed_coupon_id
                or order.code_enabled_rule_ids or order.coupon_point_ids):
            raise ValidationError(MESSAGE)
        revenue, cost = _number(result['eligible_revenue']), _number(result['estimated_cost'])
        reduction = -sum((_number(line.price_subtotal) for line in lines), _number(0))
        remaining = revenue - reduction
        minimum = max(self.minimum_margin_percent, self.rule_id.minimum_margin_percent)
        # No currency tolerance can authorize an over-discount or a margin shortfall.
        if (reduction <= 0 or reduction != _number(self.approved_discount)
                or reduction > _number(result['maximum_safe_discount'])
                or remaining <= 0 or (remaining - cost) * 100 < remaining * _number(minimum)):
            raise ValidationError(MESSAGE)
        return {'revenue': float(revenue), 'cost': float(cost), 'discount': float(reduction),
                'net_revenue': float(remaining), 'profit': float(remaining - cost),
                'margin': float((remaining - cost) / remaining * 100),
                'order_total': order.amount_total, 'currency_id': order.currency_id.id,
                'order_id': order.id, 'customer_id': order.partner_id.id,
                'website_id': order.website_id.id, 'company_id': order.company_id.id,
                'fingerprint': order._recovery_fingerprint(), 'reward_signature': self._reward_signature(),
                'issued_expires_at': fields.Datetime.to_string(self.expires_at),
                'validated_at': fields.Datetime.to_string(fields.Datetime.now())}

    def _apply_redemption(self):
        """Only called following complete controller authorization, or isolated internal tests."""
        self.ensure_one()
        self._lock_redemption()
        self._internal_update({'redemption_attempt_count': self.redemption_attempt_count + 1})
        self._audit_redemption('application_attempted', 'APPLICATION_ATTEMPTED', once=True)
        try:
            with self.env.cr.savepoint():
                result = self._current_redemption_result()
                if self.applied_at:
                    self._validate_reward_snapshot()
                    self._economic_snapshot(result)
                    self._audit_redemption('duplicate_application', 'APPLICATION_IDEMPOTENT', once=True)
                    return True
                order = self.original_order_id
                if (order.applied_coupon_ids or order.code_enabled_rule_ids or order.coupon_point_ids
                        or order.order_line.filtered(lambda l: l.is_reward_line or l._is_discount_line())):
                    raise ValidationError('This offer cannot be combined with another promotion.')
                # These structures have no exact supported eligible allocation in this MVP.
                if order.order_line.filtered(lambda l: l.is_downpayment or (l.tax_ids and any(
                        t.amount_type != 'percent' or t.include_base_amount for t in l.tax_ids))):
                    raise ValidationError('This cart is not eligible for this recovery offer.')
                coupon = self._create_managed_coupon()
                self._internal_update({'managed_coupon_id': coupon.id})
                order._recovery_set_offer(self)
                internal(order).write({'applied_coupon_ids': [Command.link(coupon.id)]})
                # Parent standard loyalty application generates tax-aware reward lines.
                error = internal(order)._apply_program_reward(coupon.program_id.reward_ids, coupon)
                if error:
                    raise ValidationError(MESSAGE)
                snapshot = self._economic_snapshot(result)
                self._internal_update({'applied_at': fields.Datetime.now(), 'redemption_status': 'applied',
                                       'application_snapshot': snapshot, 'actual_discount': snapshot['discount']})
                self._audit_redemption('offer_applied', 'OFFER_APPLIED', once=True)
                return True
        except ValidationError:
            self._audit_redemption('redemption_rejected', 'APPLICATION_REJECTED', once=True)
            self._internal_update({'exception_reason': 'APPLICATION_REJECTED'})
            return False

    def _create_managed_coupon(self):
        from .recovery_loyalty import RecoveryProgram, RecoveryCard
        order = self.original_order_id
        # Serialize program creation per website. Lock always follows order -> offer.
        self.env.cr.execute('SELECT id FROM website WHERE id = %s FOR UPDATE', [self.website_id.id])
        # Force stale repeatable-read waiters to restart before program lookup.
        self.env.cr.execute('UPDATE website SET write_date = write_date WHERE id = %s', [self.website_id.id])
        programs = self.env['loyalty.program'].sudo().with_context(active_test=False)
        program = programs.search([('gt_recovery_managed', '=', True), ('website_id', '=', self.website_id.id),
                                   ('company_id', '=', self.company_id.id), ('currency_id', '=', self.currency_id.id)], limit=1)
        if not program:
            program = super(RecoveryProgram, internal(programs)).create({
                'name': 'Exclusive Cart Recovery Offer', 'active': False, 'gt_recovery_managed': True,
                'website_id': self.website_id.id, 'company_id': self.company_id.id,
                'currency_id': self.currency_id.id, 'program_type': 'coupons',
                'trigger': 'with_code', 'applies_on': 'future', 'portal_visible': False,
                'rule_ids': [Command.clear()], 'communication_plan_ids': [Command.clear()],
                'reward_ids': [Command.create({'description': 'Exclusive Cart Recovery Offer',
                    'reward_type': 'discount', 'discount_mode': 'per_point', 'discount': 1,
                    'discount_applicability': 'order', 'required_points': 0.000001, 'clear_wallet': True})],
            })
        coupon = super(RecoveryCard, self.env['loyalty.card'].sudo()).create({
            'program_id': program.id, 'partner_id': self.customer_id.id,
            'code': 'GTR-' + secrets.token_hex(32),
        })
        products = order.order_line.filtered(lambda l: l.product_id and not l.display_type and not l.is_delivery)
        gross = self.approved_discount * sum(products.mapped('price_total')) / self.eligible_revenue
        self.env['loyalty.history'].sudo().with_context(loyalty_no_mail=True).create({
            'card_id': coupon.id, 'description': 'Recovery allocation', 'issued': gross,
            'order_model': 'sale.order', 'order_id': order.id,
        })
        return coupon

    def _validate_reward_snapshot(self):
        if (not self.application_snapshot
                or self._reward_signature() != self.application_snapshot['reward_signature']):
            raise ValidationError(MESSAGE)

    def _validate_checkout(self, exclude_transaction=None, reservation=None):
        self.ensure_one()
        self._lock_redemption()
        protected = self._protected_reservation()
        if not self.applied_at or (protected and protected != reservation):
            raise ValidationError(MESSAGE)
        result = self._current_redemption_result(exclude_transaction=exclude_transaction)
        self._validate_reward_snapshot()
        snapshot = self._economic_snapshot(result)
        self._internal_update({'checkout_snapshot': snapshot, 'redemption_status': 'validated'})
        self._audit_redemption('checkout_validated', 'CHECKOUT_VALIDATED', once=True)
        return snapshot

    def _invalidate_applied(self, reason):
        self._lock_redemption()
        if self._protected_reservation():
            raise ValidationError('A payment is being processed. The order requires payment review.')
        order = self.original_order_id
        if self.applied_at:
            internal(order._recovery_managed_lines()).unlink()
            internal(order).write({'applied_coupon_ids': [Command.unlink(self.managed_coupon_id.id)]})
            order._recovery_set_offer(False)
            self._audit_redemption('reward_removed', 'MANAGED_REWARD_REMOVED', once=True)
        self._internal_update({'redemption_status': 'invalid'})
        if self.state == 'active':
            self._transition('expired' if self.expires_at <= fields.Datetime.now() else 'cancelled', reason)
        self._revoke_credential()

    def _transition(self, target, reason):
        self._lock_redemption()
        if self._protected_reservation():
            raise ValidationError('A payment is being processed. The recovery offer cannot be cancelled.')
        if target in ('cancelled', 'expired') and self.applied_at and self.original_order_id.gt_recovery_offer_id:
            order = self.original_order_id
            internal(order._recovery_managed_lines()).unlink()
            internal(order).write({'applied_coupon_ids': [Command.unlink(self.managed_coupon_id.id)]})
            order._recovery_set_offer(False)
            self._audit_redemption('reward_removed', 'MANAGED_REWARD_REMOVED', once=True)
        result = super()._transition(target, reason)
        if target in ('cancelled', 'expired'):
            self._revoke_credential()
        return result

    def _revalidate(self):
        self.env['gt.cart.recovery.margin.engine']._check_actor(self.original_order_id)
        if self._protected_reservation():
            return self.env['gt.cart.recovery.service']._result('PAYMENT_IN_PROGRESS')
        if self.applied_at and self.state == 'active':
            try:
                self._validate_checkout()
                return dict(self.checkout_snapshot, eligible=True, reason_code='ELIGIBLE', approved_discount=self.approved_discount)
            except ValidationError:
                self._invalidate_applied('CHECKOUT_REJECTED')
                return self.env['gt.cart.recovery.service']._result('CHECKOUT_REJECTED')
        return super()._revalidate()

    def _redeem(self, snapshot):
        self._lock_redemption()
        if self.state == 'redeemed':
            return
        order = self.original_order_id
        if order.state != 'sale' or not order._recovery_managed_lines():
            raise ValidationError(MESSAGE)
        self._internal_update({'state': 'redeemed', 'redemption_status': 'redeemed',
            'redeemed_at': fields.Datetime.now(), 'recovered_order_id': order.id,
            'final_snapshot': snapshot, 'actual_discount': snapshot['discount']})
        self._revoke_credential()
        self._audit_redemption('redeemed', 'SUCCESSFUL_PURCHASE', once=True)


class RecoveryReservation(models.Model):
    _name = 'gt.cart.recovery.reservation'
    _description = 'Protected recovery payment association'
    _check_company_auto = True

    offer_id = fields.Many2one('gt.cart.recovery.offer', required=True, readonly=True, ondelete='restrict')
    order_id = fields.Many2one('sale.order', required=True, readonly=True, ondelete='restrict')
    transaction_id = fields.Many2one('payment.transaction', required=True, readonly=True, ondelete='restrict')
    company_id = fields.Many2one('res.company', required=True, readonly=True)
    website_id = fields.Many2one('website', required=True, readonly=True)
    currency_id = fields.Many2one('res.currency', required=True, readonly=True)
    amount = fields.Monetary(readonly=True, required=True)
    snapshot = fields.Json(readonly=True, required=True, groups=MANAGER)
    validated_at = fields.Datetime(readonly=True, required=True)
    state = fields.Selection([('pending', 'Pending'), ('authorized', 'Authorized'), ('done', 'Done'),
                             ('failed', 'Failed'), ('exception', 'Reconciliation exception')], required=True, readonly=True)
    _unique_tx = models.Constraint('UNIQUE(transaction_id)', 'A transaction has one recovery reservation.')
    _unique_protected_offer = models.UniqueIndex("(offer_id) WHERE state IN ('pending','authorized','done','exception')")

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError('Payment associations are maintained internally.')

    def write(self, vals):
        raise AccessError('Payment associations are protected.')

    @api.ondelete(at_uninstall=False)
    def _retain_reservation(self):
        raise AccessError('Payment associations are retained for reconciliation.')

    def _set_state(self, state):
        return super(RecoveryReservation, self.sudo()).write({'state': state})
