from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .recovery_offer import OFFER_STATES
from .recovery_rule import MANAGER


EVENT_TYPES = [
    ('credential_issued', 'Credential issued'), ('credential_revoked', 'Credential revoked'),
    ('page_accessed', 'Authorized page accessed'), ('application_attempted', 'Application attempted'),
    ('offer_applied', 'Offer applied'), ('duplicate_application', 'Duplicate application prevented'),
    ('checkout_validated', 'Checkout validated'), ('checkout_rejected', 'Checkout rejected'),
    ('payment_associated', 'Payment associated'), ('payment_pending', 'Payment pending'),
    ('payment_authorized', 'Payment authorized'), ('payment_done', 'Payment completed'),
    ('payment_failed', 'Payment failed'), ('payment_exception', 'Payment reconciliation exception'),
    ('late_payment', 'Late payment completion'), ('margin_exception', 'Post-authorization margin review'),
    ('reward_removed', 'Managed reward removed'),
    ("technical_failure", "Technical Processing Failure"),
    ("evaluation", "Evaluation"), ("ineligible", "Ineligible"), ("offer_created", "Offer Created"),
    ("activated", "Activated"), ("reminder_queued", "Reminder Queued"), ("reminder_sent", "Reminder Sent"),
    ("reminder_failed", "Reminder Failed"), ("redemption_attempted", "Redemption Attempted"),
    ("redemption_rejected", "Redemption Rejected"), ("redeemed", "Redeemed"), ("expired", "Expired"),
    ("cancelled", "Cancelled"), ("purchase_detected", "Purchase Detected"),
    ('automation_configuration', 'Automation configuration'),
]


class RecoveryEvent(models.Model):
    _name = "gt.cart.recovery.event"
    _description = "Cart Recovery Event"
    _rec_name = "event_type"
    _order = "event_datetime desc, id desc"
    _check_company_auto = True

    company_id = fields.Many2one("res.company", required=True, readonly=True, ondelete="restrict")
    website_id = fields.Many2one("website", required=True, readonly=True, check_company=True, ondelete="restrict")
    offer_id = fields.Many2one("gt.cart.recovery.offer", readonly=True, check_company=True, ondelete="restrict", index=True)
    sale_order_id = fields.Many2one("sale.order", readonly=True, check_company=True, ondelete="restrict")
    rule_id = fields.Many2one("gt.cart.recovery.rule", readonly=True, check_company=True, ondelete="restrict")
    evaluation_key = fields.Char(readonly=True, groups=MANAGER)
    event_type = fields.Selection(EVENT_TYPES, required=True, readonly=True)
    event_datetime = fields.Datetime(required=True, readonly=True, default=fields.Datetime.now)
    user_id = fields.Many2one("res.users", readonly=True, ondelete="restrict")
    previous_state = fields.Selection(OFFER_STATES, readonly=True)
    new_state = fields.Selection(OFFER_STATES, readonly=True)
    reason_code = fields.Char(readonly=True)
    message = fields.Char(readonly=True)

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError(self.env._("Recovery events are recorded by internal business methods."))

    def write(self, vals):
        raise AccessError(self.env._("Recovery events cannot be changed."))

    @api.ondelete(at_uninstall=False)
    def _unlink_protected_events(self):
        raise AccessError(self.env._("Recovery events cannot be deleted."))

    @api.constrains("company_id", "website_id", "offer_id", "sale_order_id")
    def _check_event_context(self):
        for event in self:
            if not event.sale_order_id:
                if (event.event_type != 'automation_configuration' or event.offer_id or event.rule_id
                        or event.website_id.company_id != event.company_id):
                    raise ValidationError('Only website configuration events may omit a cart.')
                continue
            if (event.company_id != event.sale_order_id.company_id
                    or event.website_id != event.sale_order_id.website_id
                    or event.website_id.company_id != event.company_id
                    or (event.rule_id and event.rule_id.website_id != event.website_id)):
                raise ValidationError('The audit context must match the cart.')
            offer = event.offer_id
            if offer and (event.company_id != offer.company_id or event.website_id != offer.website_id
                    or event.sale_order_id != offer.original_order_id):
                raise ValidationError(self.env._("The recovery event must match its offer context."))

    @api.model
    def _append_evaluation_event(self, offer, event_type):
        offer = offer.with_env(self.env)
        offer.ensure_one()
        offer.check_access("read")
        allowed_types = {"evaluation", "offer_created" if offer.state == "draft" else "ineligible"}
        if (not (self.env.su or self.env.user.has_group(MANAGER))
                or offer.company_id not in self.env.companies
                or offer.state not in ("draft", "ineligible") or event_type not in allowed_types):
            raise AccessError(self.env._("Invalid recovery evaluation event."))
        ctx = {key: value for key, value in self.env.context.items() if not key.startswith("default_")}
        return super(RecoveryEvent, self.sudo().with_context(ctx)).create({
            "company_id": offer.company_id.id, "website_id": offer.website_id.id,
            "offer_id": offer.id, "sale_order_id": offer.original_order_id.id,
            "event_type": event_type, "user_id": self.env.uid,
            "new_state": offer.state if event_type != "evaluation" else False,
            "reason_code": offer.exception_reason,
            "episode_instrumented": True,
        })

    def _append_cart_result(self, order, result, offer=None):
        import hashlib
        import json
        self.env['gt.cart.recovery.margin.engine']._check_actor(order)
        if not order.website_id or order.website_id.company_id != order.company_id:
            return self.browse()
        key = hashlib.sha256(json.dumps([order._recovery_fingerprint(),
            order.gt_recovery_episode, result['reason_code'], result.get('rule_id'),
            result.get('approved_discount'), offer.id if offer else None], default=str).encode()).hexdigest()
        latest = self.search([('sale_order_id', '=', order.id), ('evaluation_key', '!=', False)], limit=1)
        self.env['gt.cart.recovery.exception']._record(order, result['reason_code'], offer=offer)
        if latest.evaluation_key == key:
            return latest
        identity = '%s:%s' % (order.id, order.gt_recovery_episode or 'initial')
        qualified = bool(result.get('rule_id') and result.get('cart_fingerprint'))
        recorded = bool(qualified and not self.search_count([
            ('abandonment_identity', '=', identity), ('abandonment_recorded', '=', True)], limit=1))
        positive = bool(qualified and result['eligible'] and result.get('approved_discount', 0) > 0
            and not self.search_count([('abandonment_identity', '=', identity), ('positive_episode', '=', True)], limit=1))
        no_discount = bool(qualified and result.get('reminder_eligible') and not self.search_count([
            ('abandonment_identity', '=', identity), ('no_discount_episode', '=', True)], limit=1))
        ctx = {k: v for k, v in self.env.context.items() if not k.startswith('default_')}
        return super(RecoveryEvent, self.sudo().with_context(ctx)).create({
            'company_id': order.company_id.id, 'website_id': order.website_id.id,
            'sale_order_id': order.id, 'offer_id': offer.id if offer else False,
            'rule_id': result.get('rule_id'), 'evaluation_key': key,
            'event_type': 'technical_failure' if result.get('outcome') == 'failure' else ('evaluation' if result['eligible'] else 'ineligible'),
            'user_id': self.env.uid, 'reason_code': result['reason_code'],
            'message': result.get('reason_message'),
            'abandonment_identity': identity if qualified else False,
            'abandonment_recorded': recorded,
            'positive_episode': positive,
            'no_discount_episode': no_discount,
            'episode_instrumented': True,
        })
