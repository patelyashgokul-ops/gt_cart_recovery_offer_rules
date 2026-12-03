"""Manager review metadata, independent of eligibility and payment authority."""
from uuid import uuid4
from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from .recovery_rule import MANAGER

# Only actionable conditions enter the desk. Normal expiry/ineligibility stays
# in append-only history. Explanations never embed raw provider/mail payloads.
REASONS = {
    'MISSING_PRODUCT_COST': ('financial', 'Product cost is missing.'),
    'INVALID_PRODUCT_COST': ('financial', 'Product cost is invalid.'),
    'CURRENCY_CONVERSION_FAILED': ('financial', 'A historical currency rate is unavailable.'),
    'FINANCIAL_ELIGIBILITY_CHANGED': ('financial', 'Current financial validation no longer permits this offer.'),
    'POST_AUTHORIZATION_MARGIN_REVIEW': ('financial', 'The frozen payment requires a margin review.'),
    'CART_CHANGED': ('cart', 'Cart contents changed after offer issuance.'),
    'EXISTING_PROMOTION': ('cart', 'An existing promotion conflicts with recovery.'),
    'UNSUPPORTED_CART_STRUCTURE': ('cart', 'The commercial line structure requires review.'),
    'PAYMENT_RECONCILIATION_EXCEPTION': ('payment', 'Payment association or amount could not be reconciled.'),
    'PROVIDER_AMOUNT_RECONCILIATION_EXCEPTION': ('payment', 'Provider amount or currency could not be verified.'),
    'STALE_PROTECTED_RESERVATION': ('payment', 'A protected payment has remained pending for at least 72 hours. Review native payment evidence before taking action.'),
    'APPLICATION_REJECTED': ('cart', 'Offer application failed validation. Review the cart before retrying.'),
    'CHECKOUT_REJECTED': ('financial', 'Checkout safety validation rejected the recovery offer.'),
    'RETRY_EXHAUSTED': ('communication', 'Known mail failure exhausted its safe retry allowance.'),
    'PERMANENT_ADDRESS_FAILURE': ('communication', 'Recipient or sender configuration requires review.'),
    'OUTCOME_UNCERTAIN': ('communication', 'Outgoing mail acceptance is uncertain. Do not blindly retry.'),
    'MISSING_MAIL': ('communication', 'The queued outgoing mail record is missing.'),
    'TECHNICAL_PROCESSING_FAILURE': ('system', 'Scheduled cart processing encountered a recoverable failure.'),
}


class RecoveryException(models.Model):
    _name = 'gt.cart.recovery.exception'
    _description = 'Cart Recovery Exception'
    _rec_name = 'reference'
    _order = 'last_detected_at desc, id desc'
    _check_company_auto = True

    reference = fields.Char(default=lambda s: uuid4().hex, readonly=True, required=True)
    company_id = fields.Many2one('res.company', required=True, readonly=True)
    website_id = fields.Many2one('website', required=True, readonly=True, check_company=True)
    sale_order_id = fields.Many2one('sale.order', required=True, readonly=True, check_company=True)
    offer_id = fields.Many2one('gt.cart.recovery.offer', readonly=True, check_company=True)
    reminder_id = fields.Many2one('gt.cart.recovery.reminder', readonly=True, check_company=True)
    transaction_id = fields.Many2one('payment.transaction', compute='_compute_transaction', string='Related protected payment')
    reason_code = fields.Char(required=True, readonly=True)
    category = fields.Selection([(v, v.title()) for v in ('financial', 'cart', 'communication', 'payment', 'system')], required=True, readonly=True)
    severity = fields.Selection([('warning', 'Warning'), ('error', 'Action required')], default='error', readonly=True)
    explanation = fields.Char(required=True, readonly=True)
    recommended_resolution = fields.Char(readonly=True)
    first_detected_at = fields.Datetime(required=True, readonly=True, default=fields.Datetime.now)
    last_detected_at = fields.Datetime(required=True, readonly=True, default=fields.Datetime.now)
    occurrence_count = fields.Integer(default=1, readonly=True)
    responsible_id = fields.Many2one('res.users', string='Responsible manager')
    state = fields.Selection([('open', 'Open'), ('review', 'Under Review'), ('resolved', 'Resolved (manager acknowledgement)')], default='open', required=True, readonly=True, index=True)
    resolution_note = fields.Text()
    resolved_by = fields.Many2one('res.users', readonly=True)
    resolved_at = fields.Datetime(readonly=True)
    legacy_key = fields.Char(readonly=True, copy=False)
    _legacy_once = models.Constraint('UNIQUE(legacy_key)', 'Historical conditions are imported once.')
    _unresolved_condition = models.UniqueIndex("(sale_order_id, reason_code, COALESCE(offer_id, 0), COALESCE(reminder_id, 0)) WHERE state != 'resolved'")

    @api.depends('offer_id.reservation_ids.state')
    def _compute_transaction(self):
        for record in self:
            reservations = record.offer_id.reservation_ids.filtered(lambda r: r.state in ('pending', 'authorized', 'done', 'exception'))
            record.transaction_id = reservations[:1].transaction_id

    def init(self):
        # Existing audit evidence must remain visible when replacing the old
        # exception offer filter. Never infer technical resolution from success.
        self.env.cr.execute("SELECT to_regclass('gt_cart_recovery_event')")
        if not self.env.cr.fetchone()[0]:
            return
        self.env.cr.execute("SELECT 1 FROM information_schema.columns WHERE table_name='gt_cart_recovery_event' AND column_name='reminder_id'")
        if not self.env.cr.fetchone():
            return  # Fresh install before reminder schema; there is no old evidence.
        for code, (category, message) in REASONS.items():
            self.env.cr.execute('''INSERT INTO gt_cart_recovery_exception
                (reference, legacy_key, company_id, website_id, sale_order_id, offer_id, reminder_id,
                 reason_code, category, explanation, recommended_resolution, severity,
                 first_detected_at, last_detected_at, occurrence_count, state)
                SELECT 'history-' || MIN(e.id)::text,
                    %s || ':' || e.sale_order_id::text || ':' || COALESCE(e.offer_id,0)::text || ':' || COALESCE(e.reminder_id,0)::text,
                    e.company_id,e.website_id,e.sale_order_id,e.offer_id,e.reminder_id,
                    %s,%s,%s,%s,'warning', MIN(e.event_datetime),MAX(e.event_datetime),COUNT(*),'open'
                FROM gt_cart_recovery_event e WHERE e.reason_code=%s AND e.sale_order_id IS NOT NULL
                  AND (e.reason_code NOT IN ('APPLICATION_REJECTED','CHECKOUT_REJECTED')
                    OR NOT EXISTS (SELECT 1 FROM gt_cart_recovery_offer historical_offer
                        WHERE historical_offer.id=e.offer_id AND historical_offer.expires_at<=e.event_datetime))
                  AND NOT EXISTS (SELECT 1 FROM gt_cart_recovery_exception existing
                    WHERE existing.sale_order_id=e.sale_order_id AND existing.reason_code=e.reason_code
                      AND existing.offer_id IS NOT DISTINCT FROM e.offer_id
                      AND existing.reminder_id IS NOT DISTINCT FROM e.reminder_id)
                GROUP BY e.company_id,e.website_id,e.sale_order_id,e.offer_id,e.reminder_id
                ON CONFLICT DO NOTHING''', [code, code, category, message,
                    'Historical actionable evidence: review linked records and record a reason. Later success alone does not certify resolution.', code])

    def _manager(self):
        if not self.env.user.has_group(MANAGER):
            raise AccessError('Only Recovery Managers may manage exceptions.')
        self.check_access('read')

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError('Exceptions are recorded by recovery validation.')

    def write(self, vals):
        self._manager()
        if set(vals) - {'responsible_id', 'resolution_note'}:
            raise AccessError('Exception evidence cannot be edited.')
        if any(r.state == 'resolved' for r in self):
            raise ValidationError('Resolved history is retained. A new condition creates a new exception.')
        if vals.get('responsible_id'):
            user = self.env['res.users'].browse(vals['responsible_id'])
            if not user.has_group(MANAGER) or any(r.company_id not in user.company_ids for r in self):
                raise ValidationError('Assign an authorized Recovery Manager for this company.')
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _retain(self):
        raise AccessError('Exception evidence is retained.')

    def action_review(self):
        self._manager()
        for record in self.filtered(lambda r: r.state == 'open'):
            super(RecoveryException, record).write({'state': 'review'})

    def action_resolve(self):
        self._manager()
        for record in self:
            if record.state == 'resolved':
                continue
            if not (record.resolution_note or '').strip():
                raise ValidationError('Record the review evidence and acknowledgement reason first.')
            super(RecoveryException, record).write({'state': 'resolved', 'resolved_by': self.env.uid,
                                                    'resolved_at': fields.Datetime.now()})

    def action_revalidate(self):
        self.ensure_one()
        self._manager()
        if self.offer_id:
            self.offer_id.action_revalidate()
        else:
            self.env['gt.cart.recovery.service']._generate(self.sale_order_id)
        return False

    def action_retry_reminder(self):
        self.ensure_one()
        self._manager()
        if self.reminder_id:
            return self.reminder_id.action_retry()
        return False

    @api.model
    def _record(self, order, code, offer=None, reminder=None):
        if code not in REASONS:
            return
        if offer and code in ('APPLICATION_REJECTED', 'CHECKOUT_REJECTED'):
            if (offer.state == 'expired' or (offer.expires_at and offer.expires_at <= fields.Datetime.now())
                    or not offer.website_id.gt_cart_recovery_enabled or not offer.rule_id.active):
                return
            if code == 'APPLICATION_REJECTED' and offer.state != 'active':
                return
        # Called only by validated internal services. No RPC entry point or
        # client supplied SQL/domain. Atomic upsert avoids duplicate open cases.
        category, message = REASONS[code]
        now = fields.Datetime.now()
        self.flush_model()
        self.env.cr.execute('''INSERT INTO gt_cart_recovery_exception
            (reference, company_id, website_id, sale_order_id, offer_id, reminder_id,
             reason_code, category, explanation, recommended_resolution, severity,
             first_detected_at, last_detected_at, occurrence_count, state, create_uid, write_uid, create_date, write_date)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'error',%s,%s,1,'open',%s,%s,%s,%s)
            ON CONFLICT (sale_order_id, reason_code, COALESCE(offer_id,0), COALESCE(reminder_id,0))
            WHERE state != 'resolved' DO UPDATE SET
                last_detected_at=EXCLUDED.last_detected_at,
                occurrence_count=gt_cart_recovery_exception.occurrence_count+1,
                write_date=EXCLUDED.write_date RETURNING id''',
            [uuid4().hex, order.company_id.id, order.website_id.id, order.id,
             offer.id if offer else None, reminder.id if reminder else None, code, category, message,
             'Review linked records, correct the cause and revalidate. Acknowledgement does not prove a technical fix.',
             now, now, self.env.uid, self.env.uid, now, now])
        self.browse(self.env.cr.fetchone()[0]).invalidate_recordset()
