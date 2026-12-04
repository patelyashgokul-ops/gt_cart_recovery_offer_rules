from uuid import uuid4

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .recovery_rule import MANAGER


OFFER_STATES = [
    ("draft", "Draft"), ("active", "Active"), ("redeemed", "Redeemed"),
    ("expired", "Expired"), ("cancelled", "Cancelled"), ("ineligible", "Ineligible"),
]
REMINDER_STATES = [("queued", "Queued"), ("sent", "Sent"), ("failed", "Failed")]


class RecoveryOffer(models.Model):
    _name = "gt.cart.recovery.offer"
    _description = "Cart Recovery Offer"
    _rec_name = "reference"
    _order = "created_at desc, id desc"
    _check_company_auto = True

    reference = fields.Char(required=True, readonly=True, default=lambda self: uuid4().hex)
    company_id = fields.Many2one("res.company", required=True, readonly=True, ondelete="restrict")
    website_id = fields.Many2one("website", required=True, readonly=True, check_company=True, ondelete="restrict")
    rule_id = fields.Many2one("gt.cart.recovery.rule", readonly=True, check_company=True, ondelete="restrict")
    original_order_id = fields.Many2one("sale.order", required=True, readonly=True, check_company=True, ondelete="restrict", index=True)
    customer_id = fields.Many2one("res.partner", required=True, readonly=True, check_company=True, ondelete="restrict")
    currency_id = fields.Many2one("res.currency", required=True, readonly=True, ondelete="restrict")
    rule_currency_id = fields.Many2one("res.currency", required=True, readonly=True, ondelete="restrict")
    cart_fingerprint = fields.Char(readonly=True, groups=MANAGER)
    latest_result = fields.Json(readonly=True, groups=MANAGER)
    episode_key = fields.Char(readonly=True, copy=False, groups=MANAGER)
    rule_snapshot = fields.Json(readonly=True, groups=MANAGER)
    _one_offer_per_episode = models.UniqueIndex("(original_order_id, episode_key) WHERE episode_key IS NOT NULL")
    rate_context = fields.Json(readonly=True, groups=MANAGER)

    eligible_revenue = fields.Float(readonly=True, groups=MANAGER)
    estimated_cost = fields.Float(readonly=True, groups=MANAGER)
    original_gross_profit = fields.Float(readonly=True, groups=MANAGER)
    original_margin_percent = fields.Float(readonly=True, groups=MANAGER)
    minimum_margin_percent = fields.Float(readonly=True, groups=MANAGER)
    requested_discount = fields.Float(readonly=True, groups=MANAGER)
    maximum_safe_discount = fields.Float(readonly=True, groups=MANAGER,
        help='Largest recovery discount that preserves the configured estimated gross product margin, rounded down to the order currency increment. Percentage and fixed caps may reduce approval further.')
    maximum_discount_percent = fields.Float(readonly=True, groups=MANAGER)
    percentage_discount_cap = fields.Float(readonly=True, groups=MANAGER)
    fixed_cap_enabled = fields.Boolean(readonly=True, groups=MANAGER)
    fixed_discount_cap = fields.Float(readonly=True, groups=MANAGER)
    approved_discount = fields.Float(readonly=True, groups=MANAGER)
    estimated_final_revenue = fields.Float(readonly=True, groups=MANAGER)
    estimated_final_profit = fields.Float(readonly=True, groups=MANAGER)
    estimated_final_margin_percent = fields.Float(readonly=True, groups=MANAGER)

    created_at = fields.Datetime(required=True, readonly=True, default=fields.Datetime.now)
    expires_at = fields.Datetime(readonly=True)
    first_reminder_at = fields.Datetime(readonly=True)
    second_reminder_at = fields.Datetime(readonly=True)
    first_reminder_status = fields.Selection(REMINDER_STATES, readonly=True)
    second_reminder_status = fields.Selection(REMINDER_STATES, readonly=True)
    recovered_order_id = fields.Many2one("sale.order", readonly=True, check_company=True, ondelete="restrict")
    redeemed_at = fields.Datetime(readonly=True)
    cancellation_reason = fields.Char(readonly=True)
    exception_reason = fields.Char(readonly=True)
    state = fields.Selection(OFFER_STATES, required=True, default="draft", readonly=True, index=True)
    event_ids = fields.One2many("gt.cart.recovery.event", "offer_id", readonly=True)

    _unique_reference = models.Constraint("UNIQUE (reference)", "Offer references must be unique.")
    _one_active_per_cart = models.UniqueIndex("(original_order_id) WHERE state = 'active'")
    _positive_active_discount = models.Constraint(
        "CHECK (state NOT IN ('active', 'redeemed') OR "
        "(approved_discount IS NOT NULL AND approved_discount > 0 AND approved_discount < 'Infinity' "
        "AND rule_id IS NOT NULL AND expires_at IS NOT NULL AND expires_at > created_at))",
        "Active and redeemed offers require an approved discount, an expiry and a recovery rule.",
    )
    _active_discount_within_snapshot = models.Constraint(
        "CHECK (state NOT IN ('active', 'redeemed') OR ("
        "approved_discount <= requested_discount "
        "AND approved_discount <= maximum_safe_discount "
        "AND approved_discount <= percentage_discount_cap "
        "AND (NOT fixed_cap_enabled OR approved_discount <= fixed_discount_cap) "
        "AND estimated_final_revenue > 0 "
        "AND estimated_final_margin_percent >= minimum_margin_percent) IS TRUE)",
        "Active and redeemed offers must satisfy the financial snapshot limits.",
    )

    _evaluation_fields = (
        "eligible_revenue", "estimated_cost", "original_gross_profit", "original_margin_percent",
        "minimum_margin_percent", "requested_discount", "maximum_safe_discount",
        "maximum_discount_percent", "percentage_discount_cap", "fixed_cap_enabled",
        "fixed_discount_cap", "approved_discount", "estimated_final_revenue",
        "estimated_final_profit", "estimated_final_margin_percent", "rate_context", "cart_fingerprint",
    )

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(self.env._("Recovery offers can only be created by an internal cart evaluation."))

    def write(self, vals):
        raise AccessError(self.env._("Recovery offers are protected business records."))

    @api.ondelete(at_uninstall=False)
    def _unlink_protected_offers(self):
        raise AccessError(self.env._("Recovery offers are retained for audit history."))

    @api.constrains("company_id", "website_id", "rule_id", "original_order_id", "customer_id",
                    "currency_id", "rule_currency_id", "recovered_order_id")
    def _check_offer_context(self):
        for offer in self:
            order = offer.original_order_id
            if (offer.company_id != order.company_id or offer.website_id != order.website_id
                    or offer.website_id.company_id != offer.company_id or not offer.customer_id
                    or offer.customer_id != order.partner_id
                    or offer.customer_id == offer.website_id.user_id.partner_id
                    or offer.currency_id != order.currency_id
                    or offer.rule_currency_id != order.company_id.currency_id
                    or (offer.rule_id and offer.rule_id.website_id != offer.website_id)):
                raise ValidationError(self.env._("The offer must match the website cart, customer and currencies."))
            recovered = offer.recovered_order_id
            if recovered and (recovered.website_id != offer.website_id or recovered.partner_id != offer.customer_id):
                raise ValidationError(self.env._("The recovered order must match the offer website and customer."))

    @api.model
    def _create_from_cart_evaluation(self, order, *, requested_discount=None, selected_rule=None, current_rates=False):
        """Store an immutable evaluation, including eligible drafts and reasons for ineligibility."""
        engine = self.env["gt.cart.recovery.margin.engine"]
        order = order.with_env(self.env)
        order.ensure_one()
        engine._check_actor(order)
        if engine._cart_context(order) or not order.website_id.gt_cart_recovery_enabled:
            raise ValidationError(self.env._("A managed draft website cart with an identified customer is required."))
        result = engine._evaluate_cart(order, requested_discount=requested_discount, selected_rule=selected_rule, current_rates=current_rates)
        rule = self.env["gt.cart.recovery.rule"].browse(result.get("rule_id"))
        now = fields.Datetime.now()
        values = {
            "company_id": order.company_id.id, "website_id": order.website_id.id,
            "rule_id": rule.id, "original_order_id": order.id, "customer_id": order.partner_id.id,
            "currency_id": order.currency_id.id, "rule_currency_id": order.company_id.currency_id.id,
            "state": "draft" if result["eligible"] else "ineligible",
            "created_at": now,
            "expires_at": fields.Datetime.add(now, hours=rule.offer_validity_hours) if result["eligible"] else False,
            "exception_reason": False if result["eligible"] else result["reason_code"],
            **{name: result[name] for name in self._evaluation_fields if result.get(name) is not None},
        }

        # This private path elevates only the exact offer and audit inserts after the
        # actor, company, ownership and engine output have been checked.
        with self.env.cr.savepoint():
            ctx = {key: value for key, value in self.env.context.items() if not key.startswith("default_")}
            offer = super(RecoveryOffer, self.sudo().with_context(ctx)).create(values)
            audit = self.env["gt.cart.recovery.event"]
            audit._append_evaluation_event(offer, "evaluation")
            audit._append_evaluation_event(offer, "offer_created" if result["eligible"] else "ineligible")
        return offer.with_env(self.env)

    def _internal_update(self, values):
        self.env['gt.cart.recovery.margin.engine']._check_actor(self.original_order_id)
        return super(RecoveryOffer, self.sudo()).write(values)

    def _transition(self, target, reason):
        self.ensure_one()
        self.env['gt.cart.recovery.margin.engine']._check_actor(self.original_order_id)
        self.original_order_id.flush_recordset()
        self.env.cr.execute('SELECT id FROM sale_order WHERE id = %s FOR UPDATE', [self.original_order_id.id])
        self.env.cr.execute('SELECT id FROM gt_cart_recovery_offer WHERE id = %s FOR UPDATE', [self.id])
        self.invalidate_recordset()
        if not reason or not reason.strip():
            raise ValidationError('A transition reason is required.')
        allowed = {'draft': {'active', 'ineligible', 'cancelled'},
                   'active': {'expired', 'cancelled'}}
        if target not in allowed.get(self.state, set()):
            raise ValidationError('Unsupported recovery offer transition.')
        previous = self.state
        self._internal_update({'state': target, 'exception_reason': reason,
                               **({'cancellation_reason': reason} if target == 'cancelled' else {})})
        from .recovery_event import RecoveryEvent
        super(RecoveryEvent, self.env['gt.cart.recovery.event'].sudo()).create({
            'company_id': self.company_id.id, 'website_id': self.website_id.id,
            'offer_id': self.id, 'sale_order_id': self.original_order_id.id, 'rule_id': self.rule_id.id,
            'event_type': 'purchase_detected' if reason == 'PURCHASE_COMPLETED_WITHOUT_OFFER' else {'active': 'activated', 'expired': 'expired', 'cancelled': 'cancelled',
                           'ineligible': 'ineligible'}[target],
            'user_id': self.env.uid, 'reason_code': reason,
            'previous_state': previous, 'new_state': target,
            'episode_instrumented': True,
        })

    def _revalidate(self):
        self.ensure_one()
        order = self.original_order_id
        self.env['gt.cart.recovery.margin.engine']._check_actor(order)
        order.flush_recordset()
        self.env.cr.execute('SELECT id FROM sale_order WHERE id = %s FOR UPDATE', [order.id])
        order.invalidate_recordset()
        self.env.cr.execute('SELECT id FROM gt_cart_recovery_offer WHERE id = %s FOR UPDATE', [self.id])
        self.invalidate_recordset()
        service = self.env['gt.cart.recovery.service']
        if self.state != 'active':
            return service._result('OFFER_NOT_ACTIVE')
        if order.state == 'sale' or 'done' in service._payment_states(order):
            result = service._result('PURCHASE_COMPLETED_WITHOUT_OFFER')
            self._internal_update({'latest_result': result})
            self._transition('cancelled', result['reason_code'])
            return result
        if self.expires_at <= fields.Datetime.now():
            result = service._result('OFFER_EXPIRED')
            self._internal_update({'latest_result': result})
            self._transition('expired', result['reason_code'])
            return result
        if order._recovery_fingerprint() != self.cart_fingerprint:
            result = service._result('CART_CHANGED')
        else:
            result = service._evaluate(order, prior_offer=self)
        if result['eligible'] and result['approved_discount'] < self.approved_discount:
            result = service._result('FINANCIAL_ELIGIBILITY_CHANGED')
        self._internal_update({'latest_result': result})
        self.env['gt.cart.recovery.event']._append_cart_result(order, result, self)
        if not result['eligible']:
            self._transition('cancelled', result['reason_code'])
        return result

    def action_revalidate(self):
        self._revalidate()
        return False

    def action_cancel(self):
        self.ensure_one()
        self.env['gt.cart.recovery.margin.engine']._check_actor(self.original_order_id)
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.cart.recovery.evaluate.wizard',
                'view_mode': 'form', 'target': 'new',
                'context': {'default_order_id': self.original_order_id.id, 'default_offer_id': self.id}}

    def action_open_cart(self):
        self.ensure_one()
        self.env['gt.cart.recovery.margin.engine']._check_actor(self.original_order_id)
        return {'type': 'ir.actions.act_window', 'res_model': 'sale.order',
                'res_id': self.original_order_id.id, 'view_mode': 'form'}
