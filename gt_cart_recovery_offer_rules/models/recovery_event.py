from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .recovery_offer import OFFER_STATES
from .recovery_rule import MANAGER


EVENT_TYPES = [
    ("evaluation", "Evaluation"), ("ineligible", "Ineligible"), ("offer_created", "Offer Created"),
    ("activated", "Activated"), ("reminder_queued", "Reminder Queued"), ("reminder_sent", "Reminder Sent"),
    ("reminder_failed", "Reminder Failed"), ("redemption_attempted", "Redemption Attempted"),
    ("redemption_rejected", "Redemption Rejected"), ("redeemed", "Redeemed"), ("expired", "Expired"),
    ("cancelled", "Cancelled"), ("purchase_detected", "Purchase Detected"),
]


class RecoveryEvent(models.Model):
    _name = "gt.cart.recovery.event"
    _description = "Cart Recovery Event"
    _rec_name = "event_type"
    _order = "event_datetime desc, id desc"
    _check_company_auto = True

    company_id = fields.Many2one("res.company", required=True, readonly=True, ondelete="restrict")
    website_id = fields.Many2one("website", required=True, readonly=True, check_company=True, ondelete="restrict")
    offer_id = fields.Many2one("gt.cart.recovery.offer", required=True, readonly=True, check_company=True, ondelete="restrict", index=True)
    sale_order_id = fields.Many2one("sale.order", required=True, readonly=True, check_company=True, ondelete="restrict")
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
            offer = event.offer_id
            if (event.company_id != offer.company_id or event.website_id != offer.website_id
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
        })
